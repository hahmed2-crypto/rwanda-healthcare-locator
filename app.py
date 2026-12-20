# Rwanda Healthcare Locator - backend.
#
# Connects the web dashboard to the Geoapify Places and Geocoding APIs and
# the World Bank Open Data API, to locate health facilities across Rwanda.
#
# Design notes:
#   - Every external call goes through a small in-memory TTL cache. Facility
#     data barely changes within minutes and World Bank figures change once a
#     year, so caching keeps the app fast and protects the Geoapify free quota.
#   - All user input is validated before it reaches an external API.
#   - Coordinates from "Use my location" must fall inside Rwanda.

import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import requests
from dotenv import load_dotenv
from flask import Flask, jsonify, render_template, request

load_dotenv()

app = Flask(__name__)

GEOAPIFY_API_KEY = os.getenv("GEOAPIFY_API_KEY")
SERVER_NAME = os.getenv("SERVER_NAME", "Local-Server")

HTTP_TIMEOUT = 8            # seconds, per external request
SEARCH_RADIUS_M = 12000     # facilities within 12 km of the search point
RESULT_LIMIT = 30

FACILITY_CACHE_TTL = 10 * 60        # 10 minutes
GEOCODE_CACHE_TTL = 24 * 60 * 60    # 1 day
STATS_CACHE_TTL = 12 * 60 * 60      # 12 hours

# Rough bounding box around Rwanda, with a small margin for border towns.
RWANDA_BOUNDS = {"lat_min": -2.90, "lat_max": -1.00, "lon_min": 28.80, "lon_max": 30.95}

# Letters (any language), spaces and common place-name punctuation, max 60.
CITY_PATTERN = re.compile(r"^[^\W\d_](?:[^\W_]|[\s\-'.,()])*$", re.UNICODE)
CITY_MAX_LENGTH = 60

Rwandan_cities = {
    "kigali": {"lat": -1.9441, "lon": 30.0619, "label": "Kigali City"},
    "kimironko": {"lat": -1.9367, "lon": 30.1256, "label": "Kimironko, Kigali"},
    "nyarugenge": {"lat": -1.9536, "lon": 30.0588, "label": "Nyarugenge, Kigali"},
    "bumbogo": {"lat": -1.9114, "lon": 30.1456, "label": "Bumbogo (ALU area)"},
    "huye": {"lat": -2.5967, "lon": 29.7394, "label": "Huye (Butare)"},
    "musanze": {"lat": -1.4998, "lon": 29.6349, "label": "Musanze"},
    "rubavu": {"lat": -1.6763, "lon": 29.2608, "label": "Rubavu (Gisenyi)"},
}

Category_map = {
    "all": "healthcare.hospital,healthcare.clinic_or_praxis,healthcare.pharmacy",
    "hospital": "healthcare.hospital",
    "clinic": "healthcare.clinic_or_praxis",
    "pharmacy": "healthcare.pharmacy",
}

HEALTH_INDICATORS = {
    "SP.DYN.LE00.IN": {"label": "Life expectancy at birth", "unit": "years"},
    "SH.IMM.MEAS": {"label": "Measles immunisation, children 12-23 months", "unit": "%"},
    "SH.MLR.INCD.P3": {"label": "Malaria incidence", "unit": "per 1,000 at risk"},
}


class TTLCache:
    """A small thread-safe cache whose entries expire after a set time.

    Each gunicorn worker keeps its own copy, which is fine here: the goal is
    to avoid repeating identical external calls, not to share state.
    """

    def __init__(self, max_entries=256):
        self._data = {}
        self._lock = threading.Lock()
        self._max_entries = max_entries

    def get(self, key):
        with self._lock:
            entry = self._data.get(key)
            if entry is None:
                return None
            expires_at, value = entry
            if expires_at < time.monotonic():
                del self._data[key]
                return None
            return value

    def set(self, key, value, ttl):
        with self._lock:
            if len(self._data) >= self._max_entries:
                # Drop the entry closest to expiry to make room.
                oldest = min(self._data, key=lambda k: self._data[k][0])
                del self._data[oldest]
            self._data[key] = (time.monotonic() + ttl, value)

    def clear(self):
        with self._lock:
            self._data.clear()


cache = TTLCache()


class UpstreamError(Exception):
    """An external API failed; carries the message and status for the client."""

    def __init__(self, message, status):
        super().__init__(message)
        self.message = message
        self.status = status


def api_error(message, status):
    return jsonify({"error": message}), status


def in_rwanda(lat, lon):
    b = RWANDA_BOUNDS
    return b["lat_min"] <= lat <= b["lat_max"] and b["lon_min"] <= lon <= b["lon_max"]


def geoapify_get(url, params):
    """Call Geoapify and turn every failure into a clear UpstreamError."""
    try:
        res = requests.get(url, params={**params, "apiKey": GEOAPIFY_API_KEY}, timeout=HTTP_TIMEOUT)
    except requests.exceptions.Timeout:
        raise UpstreamError("The facility directory took too long to respond. Please try again.", 504)
    except requests.exceptions.RequestException:
        raise UpstreamError("Could not reach the facility directory right now.", 502)

    if res.status_code == 429:
        raise UpstreamError("Too many searches right now. Wait a moment and try again.", 429)
    if res.status_code in (401, 403):
        app.logger.error("Geoapify rejected the API key (HTTP %s)", res.status_code)
        raise UpstreamError("The facility directory is unavailable. Please try again later.", 502)
    if not res.ok:
        raise UpstreamError("The facility directory returned an error.", 502)
    return res.json()


def resolve_city(city_key):
    """Return (lat, lon, label) for a preset area or a free-text town in Rwanda."""
    if city_key in Rwandan_cities:
        info = Rwandan_cities[city_key]
        return info["lat"], info["lon"], info["label"]

    cache_key = ("geocode", city_key)
    cached = cache.get(cache_key)
    if cached:
        return cached

    data = geoapify_get(
        "https://api.geoapify.com/v1/geocode/search",
        {"text": f"{city_key}, Rwanda", "filter": "countrycode:rw", "limit": 1},
    )
    features = data.get("features") or []
    if not features:
        raise UpstreamError(f"No place in Rwanda matches '{city_key}'. Check the spelling or try a nearby town.", 404)

    lon, lat = features[0]["geometry"]["coordinates"][:2]
    label = features[0]["properties"].get("formatted", city_key.title())
    result = (lat, lon, label)
    cache.set(cache_key, result, GEOCODE_CACHE_TTL)
    return result


def classify(categories):
    if "healthcare.hospital" in categories:
        return "Hospital"
    if "healthcare.pharmacy" in categories:
        return "Pharmacy"
    return "Clinic"


def tidy_name(name, facility_type):
    """Clean up a facility name for display without changing the source data."""
    if not name:
        return f"Unnamed {facility_type.lower()}"
    name = re.sub(r"\s+", " ", name).strip()
    # Common misspelling in the map data for this region.
    name = re.sub(r"\bEmmergency\b", "Emergency", name, flags=re.IGNORECASE)
    return name


def to_facility(feature):
    props = feature.get("properties", {})
    raw = (props.get("datasource") or {}).get("raw") or {}
    contact = props.get("contact") or {}
    facility_type = classify(props.get("categories", []))

    phone = contact.get("phone") or raw.get("phone") or raw.get("contact:phone")
    website = props.get("website") or raw.get("website") or raw.get("contact:website")
    if website and not website.startswith(("http://", "https://")):
        website = "https://" + website

    return {
        "name": tidy_name(props.get("name"), facility_type),
        "type": facility_type,
        "address": props.get("formatted") or "Address unavailable",
        "district": props.get("suburb") or props.get("district") or props.get("city") or "Rwanda",
        "distance_km": round((props.get("distance") or 0) / 1000, 2),
        "lat": props.get("lat"),
        "lon": props.get("lon"),
        "phone": phone,
        "website": website,
        "opening_hours": props.get("opening_hours") or raw.get("opening_hours"),
        "emergency": raw.get("emergency") == "yes",
    }


def find_facilities(lat, lon, facility_type):
    # Round to about 100 m so nearby searches share a cache entry.
    cache_key = ("places", round(lat, 3), round(lon, 3), facility_type)
    cached = cache.get(cache_key)
    if cached is not None:
        return cached

    data = geoapify_get(
        "https://api.geoapify.com/v2/places",
        {
            "categories": Category_map[facility_type],
            "filter": f"circle:{lon},{lat},{SEARCH_RADIUS_M}",
            "bias": f"proximity:{lon},{lat}",
            "limit": RESULT_LIMIT,
        },
    )
    facilities = [to_facility(f) for f in data.get("features", [])]
    facilities.sort(key=lambda f: f["distance_km"])
    cache.set(cache_key, facilities, FACILITY_CACHE_TTL)
    return facilities


def fetch_indicator(code):
    url = f"https://api.worldbank.org/v2/country/RWA/indicator/{code}"
    res = requests.get(url, params={"format": "json", "per_page": 10}, timeout=HTTP_TIMEOUT)
    res.raise_for_status()
    payload = res.json()
    if not (isinstance(payload, list) and len(payload) > 1 and payload[1]):
        return None
    latest = next((e for e in payload[1] if e.get("value") is not None), None)
    if not latest:
        return None
    meta = HEALTH_INDICATORS[code]
    return {
        "code": code,
        "indicator": meta["label"],
        "unit": meta["unit"],
        "year": latest.get("date"),
        "value": round(float(latest["value"]), 1),
    }


@app.after_request
def add_headers(response):
    response.headers["X-Served-By"] = SERVER_NAME
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Permissions-Policy"] = "geolocation=(self), camera=(), microphone=()"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; img-src 'self' data:; style-src 'self'; "
        "script-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'"
    )
    return response


@app.route("/")
def index():
    # The "Served by" badge is a load-balancer detail for the team; it stays hidden
    # for visitors and shows only when the page is opened with ?debug=1.
    show_badge = "debug" in request.args
    return render_template("index.html", server_name=SERVER_NAME, cities=Rwandan_cities, show_badge=show_badge)


# The service worker must be served from the site root to control the whole app,
# and it must never be cached by the browser, or updates would not reach viewers.
@app.route("/service-worker.js")
def service_worker():
    response = app.send_static_file("service-worker.js")
    response.headers["Service-Worker-Allowed"] = "/"
    response.headers["Cache-Control"] = "no-cache"
    return response


@app.route("/manifest.webmanifest")
def web_manifest():
    response = app.send_static_file("manifest.webmanifest")
    response.mimetype = "application/manifest+json"
    return response


@app.route("/api/facilities", methods=["GET"])
def get_facilities():
    if not GEOAPIFY_API_KEY:
        app.logger.error("GEOAPIFY_API_KEY is not set")
        return api_error("The facility directory is not configured on this server.", 500)

    facility_type = request.args.get("type", "all").strip().lower()
    if facility_type not in Category_map:
        return api_error("Choose hospitals, clinics, pharmacies or all facilities.", 400)

    lat_arg, lon_arg = request.args.get("lat"), request.args.get("lon")

    try:
        if lat_arg is not None or lon_arg is not None:
            # "Use my location": coordinates from the browser.
            try:
                lat, lon = float(lat_arg), float(lon_arg)
            except (TypeError, ValueError):
                return api_error("Your location could not be read. Try searching by town instead.", 400)
            if not in_rwanda(lat, lon):
                return api_error("Your location appears to be outside Rwanda. Search by town instead.", 400)
            resolved_location = "your location"
        else:
            city_key = request.args.get("city", "kigali").strip().lower()
            if not city_key or len(city_key) > CITY_MAX_LENGTH or not CITY_PATTERN.match(city_key):
                return api_error("Enter a town or district name using letters only.", 400)
            lat, lon, resolved_location = resolve_city(city_key)

        facilities = find_facilities(lat, lon, facility_type)
    except UpstreamError as err:
        return api_error(err.message, err.status)

    response = jsonify({
        "server": SERVER_NAME,
        "location": resolved_location,
        "center": {"lat": lat, "lon": lon},
        "count": len(facilities),
        "facilities": facilities,
    })
    response.headers["Cache-Control"] = "private, max-age=120"
    return response


@app.route("/api/health-stats", methods=["GET"])
def get_health_stats():
    cached = cache.get(("stats",))
    if cached is None:
        # The three indicators are independent, so fetch them at the same time.
        results = []
        with ThreadPoolExecutor(max_workers=len(HEALTH_INDICATORS)) as pool:
            futures = {pool.submit(fetch_indicator, code): code for code in HEALTH_INDICATORS}
            for future, code in futures.items():
                try:
                    stat = future.result()
                    if stat:
                        results.append(stat)
                except (requests.exceptions.RequestException, ValueError, KeyError):
                    app.logger.warning("World Bank indicator %s failed", code)

        if not results:
            return api_error("National health statistics are unavailable right now.", 502)

        order = list(HEALTH_INDICATORS)
        results.sort(key=lambda s: order.index(s["code"]))
        cached = results
        # Only cache a complete set, so a partial failure is retried next time.
        if len(results) == len(HEALTH_INDICATORS):
            cache.set(("stats",), cached, STATS_CACHE_TTL)

    response = jsonify({"server": SERVER_NAME, "stats": cached})
    response.headers["Cache-Control"] = "public, max-age=3600"
    return response


@app.route("/api/health")
def health_check():
    # Health metadata for load balancer monitoring.
    return jsonify({
        "status": "healthy",
        "server": SERVER_NAME,
        "preset_locations": len(Rwandan_cities),
        "directory_configured": bool(GEOAPIFY_API_KEY),
    })


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", 5000)), debug=os.getenv("FLASK_DEBUG") == "1")
