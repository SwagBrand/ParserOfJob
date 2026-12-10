from __future__ import annotations

import json
import os
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed

ROOT = Path(__file__).resolve().parent
HOST = "127.0.0.1"
PORT = int(os.getenv("PORT", "8787"))
GOOGLE_KEY = os.getenv("GOOGLE_MAPS_API_KEY", "").strip()


def request_json(url: str, *, method: str = "GET", body: dict | None = None, headers: dict | None = None) -> dict:
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(url, data=data, method=method, headers={"User-Agent": "SignalDock/1.0", "Accept": "application/json", **(headers or {})})
    with urllib.request.urlopen(request, timeout=8) as response:
        return json.loads(response.read().decode("utf-8"))


def trudvsem(query: str) -> list[dict]:
    url = "https://opendata.trudvsem.ru/api/v1/vacancies?" + urllib.parse.urlencode({"text": query, "limit": 20})
    payload = request_json(url)
    items = payload.get("items") or payload.get("vacancies") or []
    if not items and isinstance(payload.get("results"), dict):
        items = payload["results"].get("vacancies", [])
    if isinstance(items, dict):
        items = items.get("vacancy", [])
    result = []
    for entry in items[:20]:
        item = entry.get("vacancy", entry) if isinstance(entry, dict) else {}
        company = item.get("company") or {}
        if isinstance(company, dict):
            company = company.get("name", "Не указан")
        result.append({"source": "Работа России", "priority": "Высокий", "title": item.get("job-name") or item.get("name") or item.get("title") or "Вакансия", "description": item.get("requirements") or item.get("duty") or "", "city": (item.get("region") or {}).get("name", "") if isinstance(item.get("region"), dict) else "", "time": item.get("date_modify") or item.get("creation-date") or "", "url": item.get("vac_url") or item.get("url") or ""})
    return result


def google_places(query: str, page_token: str = "") -> tuple[list[dict], str]:
    if not GOOGLE_KEY:
        return [], ""
    url = "https://places.googleapis.com/v1/places:searchText"
    body = {"textQuery": query, "pageSize": 20, "languageCode": "ru"}
    if page_token:
        body["pageToken"] = page_token
    payload = request_json(url, method="POST", body=body, headers={"Content-Type": "application/json", "X-Goog-Api-Key": GOOGLE_KEY, "X-Goog-FieldMask": "nextPageToken,places.displayName,places.formattedAddress,places.googleMapsUri,places.websiteUri,places.nationalPhoneNumber,places.rating,places.userRatingCount"})
    result = []
    for place in payload.get("places", []):
        name = (place.get("displayName") or {}).get("text", "Организация")
        result.append({"source": "Google Places", "priority": "", "title": name, "description": f"Рейтинг: {place.get('rating', '—')} · отзывов: {place.get('userRatingCount', '—')}", "city": place.get("formattedAddress", ""), "time": "сейчас", "url": place.get("googleMapsUri", ""), "phone": place.get("nationalPhoneNumber", ""), "website": place.get("websiteUri", "")})
    return result, payload.get("nextPageToken", "")


def openstreetmap_search(query: str) -> list[dict]:
    # Nominatim returns a small set of geocoding matches, not an exhaustive business catalogue.
    params = urllib.parse.urlencode({"q": query, "format": "jsonv2", "addressdetails": 1, "extratags": 1, "limit": 40, "accept-language": "ru"})
    data = request_json("https://nominatim.openstreetmap.org/search?" + params)
    result = []
    for place in data:
        kind = place.get("osm_type")
        osm_id = place.get("osm_id")
        if kind not in {"node", "way", "relation"} or not isinstance(osm_id, int):
            continue
        tags = place.get("extratags") or {}
        name = place.get("name") or (place.get("display_name") or "Организация").split(",")[0]
        result.append({"source": "OpenStreetMap", "title": name, "description": place.get("type", "Объект OpenStreetMap"), "city": place.get("display_name", ""), "url": f"https://www.openstreetmap.org/{kind}/{osm_id}", "phone": tags.get("contact:phone") or tags.get("phone") or "", "website": tags.get("contact:website") or tags.get("website") or "", "telegram": tags.get("contact:telegram", ""), "whatsapp": tags.get("contact:whatsapp", ""), "vk": tags.get("contact:vk", "")})
    return result


class Handler(BaseHTTPRequestHandler):
    def send_json(self, payload: dict, status: int = 200):
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/api/search":
            query = urllib.parse.parse_qs(parsed.query).get("q", [""])[0].strip()
            source = urllib.parse.parse_qs(parsed.query).get("source", ["all"])[0]
            page_token = urllib.parse.parse_qs(parsed.query).get("pageToken", [""])[0]
            if not query:
                self.send_json({"error": "q is required"}, 400); return
            try:
                leads = []
                next_page_token = ""
                warnings = []
                tasks = {}
                with ThreadPoolExecutor(max_workers=2) as executor:
                    if source in {"all", "trudvsem"} and not page_token:
                        tasks[executor.submit(trudvsem, query)] = "Работа России"
                    if source in {"all", "places", "osm"} and not page_token:
                        tasks[executor.submit(openstreetmap_search, query)] = "OpenStreetMap"
                    if source in {"all", "places", "google"}:
                        if not GOOGLE_KEY:
                            warnings.append("Google Places не настроен")
                        else:
                            tasks[executor.submit(google_places, query, page_token)] = "Google Places"
                    for future in as_completed(tasks):
                        name = tasks[future]
                        try:
                            data = future.result()
                            if name == "Google Places":
                                places, next_page_token = data
                                leads.extend(places)
                            else:
                                leads.extend(data)
                        except Exception:
                            warnings.append(f"{name} временно недоступен")
                self.send_json({"items": leads, "count": len(leads), "nextPageToken": next_page_token, "warnings": warnings})
            except Exception as exc:
                self.send_json({"error": str(exc)}, 502)
            return
        if parsed.path == "/api/health":
            self.send_json({"ok": True, "google_configured": bool(GOOGLE_KEY)}); return
        file = ROOT / ("parser.html" if parsed.path in {"", "/"} else parsed.path.lstrip("/"))
        if file.is_file() and file.suffix in {".html", ".css", ".js", ".mp4", ".webm", ".jpg", ".png", ".webp"}:
            content_types = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8", ".js": "application/javascript; charset=utf-8", ".mp4": "video/mp4", ".webm": "video/webm", ".jpg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}
            self.send_response(200); self.send_header("Content-Type", content_types[file.suffix]); self.send_header("Content-Length", str(file.stat().st_size)); self.end_headers(); self.wfile.write(file.read_bytes()); return
        self.send_json({"error": "not found"}, 404)

    def log_message(self, *_):
        pass


if __name__ == "__main__":
    print(f"SignalDock server: http://{HOST}:{PORT}/parser.html")
    print("Google Places:", "configured" if GOOGLE_KEY else "not configured")
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
