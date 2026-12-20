"""Tests for the Flask backend. External APIs are mocked, so these run
offline and never use the real Geoapify quota."""

from unittest import mock

import pytest
import requests

import app as locator


class FakeResponse:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status
        self.ok = 200 <= status < 300

    def json(self):
        return self._payload

    def raise_for_status(self):
        if not self.ok:
            raise requests.exceptions.HTTPError(response=self)


def place(name, category, distance, **extra):
    props = {
        "name": name,
        "categories": [category],
        "formatted": f"{name}, Kigali, Rwanda",
        "suburb": "Nyarugenge",
        "distance": distance,
        "lat": -1.95,
        "lon": 30.06,
    }
    props.update(extra)
    return {"type": "Feature", "properties": props}


PLACES = {
    "features": [
        place("Far Hospital", "healthcare.hospital", 5000),
        place("Near Pharmacy", "healthcare.pharmacy", 140, contact={"phone": "+250 788 000 000"}),
        place("Mid Clinic", "healthcare.clinic_or_praxis", 900, website="example.rw"),
        place("Ivuriro  Emmergency Care", "healthcare.pharmacy", 180),
    ]
}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(locator, "GEOAPIFY_API_KEY", "test-key")
    locator.cache.clear()
    locator.app.config["TESTING"] = True
    with locator.app.test_client() as c:
        yield c
    locator.cache.clear()


# ---------- pages and headers ----------

def test_index_renders_preset_areas_with_values(client):
    html = client.get("/").get_data(as_text=True)
    # Regression: options used to render with an empty value.
    assert 'data-city="kigali"' in html
    assert 'data-city="huye"' in html
    assert 'data-city=""' not in html


def test_badge_hidden_unless_debug(client):
    assert 'class="server-badge" title="Active Backend Server" hidden' in client.get("/").get_data(as_text=True)
    assert 'title="Active Backend Server" hidden' not in client.get("/?debug=1").get_data(as_text=True)


def test_security_headers_present(client):
    res = client.get("/")
    assert res.headers["X-Content-Type-Options"] == "nosniff"
    assert "default-src 'self'" in res.headers["Content-Security-Policy"]
    assert "geolocation=(self)" in res.headers["Permissions-Policy"]


def test_service_worker_served_from_root(client):
    res = client.get("/service-worker.js")
    assert res.status_code == 200
    assert res.headers["Service-Worker-Allowed"] == "/"


# ---------- facilities ----------

def test_facilities_sorted_cleaned_and_enriched(client):
    with mock.patch.object(locator.requests, "get", return_value=FakeResponse(PLACES)):
        data = client.get("/api/facilities?city=kigali&type=all").get_json()

    names = [f["name"] for f in data["facilities"]]
    assert names[0] == "Near Pharmacy"                     # nearest first
    assert "Ivuriro Emergency Care" in names               # typo and spacing tidied
    types = {f["name"]: f["type"] for f in data["facilities"]}
    assert types["Mid Clinic"] == "Clinic"                 # matches the frontend filter
    by_name = {f["name"]: f for f in data["facilities"]}
    assert by_name["Near Pharmacy"]["phone"] == "+250 788 000 000"
    assert by_name["Mid Clinic"]["website"] == "https://example.rw"


def test_facility_results_are_cached(client):
    with mock.patch.object(locator.requests, "get", return_value=FakeResponse(PLACES)) as get:
        client.get("/api/facilities?city=kigali&type=all")
        client.get("/api/facilities?city=kigali&type=all")
    assert get.call_count == 1


@pytest.mark.parametrize("city", ["", "x" * 61, "<script>", "123", "kigali; drop"])
def test_rejects_bad_city_input(client, city):
    with mock.patch.object(locator.requests, "get") as get:
        res = client.get("/api/facilities", query_string={"city": city})
    assert res.status_code == 400
    get.assert_not_called()                                # never reaches Geoapify


def test_accepts_real_place_names(client):
    geo = {"features": [{"geometry": {"coordinates": [29.9, -2.0]}, "properties": {"formatted": "Muhanga"}}]}
    with mock.patch.object(locator.requests, "get", side_effect=[FakeResponse(geo), FakeResponse(PLACES)]):
        res = client.get("/api/facilities?city=Muhanga&type=all")
    assert res.status_code == 200
    assert res.get_json()["location"] == "Muhanga"


def test_rejects_unknown_type(client):
    assert client.get("/api/facilities?city=kigali&type=spa").status_code == 400


def test_location_search_inside_rwanda(client):
    with mock.patch.object(locator.requests, "get", return_value=FakeResponse(PLACES)):
        res = client.get("/api/facilities?lat=-1.95&lon=30.06&type=all")
    assert res.status_code == 200
    assert res.get_json()["location"] == "your location"


@pytest.mark.parametrize("lat,lon", [("51.5", "-0.12"), ("abc", "30"), ("-1.95", "")])
def test_location_search_rejects_bad_coordinates(client, lat, lon):
    with mock.patch.object(locator.requests, "get") as get:
        res = client.get("/api/facilities", query_string={"lat": lat, "lon": lon})
    assert res.status_code == 400
    get.assert_not_called()


def test_unknown_town_returns_404(client):
    with mock.patch.object(locator.requests, "get", return_value=FakeResponse({"features": []})):
        res = client.get("/api/facilities?city=atlantis")
    assert res.status_code == 404


@pytest.mark.parametrize("status,expected", [(429, 429), (401, 502), (500, 502)])
def test_upstream_errors_mapped(client, status, expected):
    with mock.patch.object(locator.requests, "get", return_value=FakeResponse({}, status=status)):
        assert client.get("/api/facilities?city=kigali").status_code == expected


def test_upstream_timeout(client):
    with mock.patch.object(locator.requests, "get", side_effect=requests.exceptions.Timeout):
        assert client.get("/api/facilities?city=kigali").status_code == 504


def test_missing_api_key(client, monkeypatch):
    monkeypatch.setattr(locator, "GEOAPIFY_API_KEY", None)
    assert client.get("/api/facilities?city=kigali").status_code == 500


# ---------- health statistics ----------

def worldbank(value):
    return FakeResponse([{"page": 1}, [{"date": "2024", "value": None}, {"date": "2023", "value": value}]])


def test_health_stats_use_correct_urls_and_latest_value(client):
    calls = []

    def fake_get(url, **kwargs):
        calls.append(url)
        return worldbank(67.84)

    with mock.patch.object(locator.requests, "get", side_effect=fake_get):
        data = client.get("/api/health-stats").get_json()

    assert all("/indicator/" in url for url in calls)      # regression: missing slash
    assert len(data["stats"]) == 3
    assert data["stats"][0]["year"] == "2023"              # skips the empty newest year
    assert data["stats"][0]["value"] == 67.8


def test_health_stats_partial_failure_still_returns_rest(client):
    def fake_get(url, **kwargs):
        if "SH.MLR" in url:
            raise requests.exceptions.ConnectionError
        return worldbank(90)

    with mock.patch.object(locator.requests, "get", side_effect=fake_get):
        res = client.get("/api/health-stats")
    assert res.status_code == 200
    assert len(res.get_json()["stats"]) == 2


def test_health_stats_all_fail(client):
    with mock.patch.object(locator.requests, "get", side_effect=requests.exceptions.ConnectionError):
        assert client.get("/api/health-stats").status_code == 502


# ---------- cache ----------

def test_ttl_cache_expires(monkeypatch):
    c = locator.TTLCache()
    now = [100.0]
    monkeypatch.setattr(locator.time, "monotonic", lambda: now[0])
    c.set("k", "v", ttl=10)
    assert c.get("k") == "v"
    now[0] = 111.0
    assert c.get("k") is None
