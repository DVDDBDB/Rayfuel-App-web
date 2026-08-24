"""Iteration 17 — RayFuel v2 17-point upgrade backend sweep."""
import base64
import io
import os

import pytest
import requests
from dotenv import dotenv_values

_env = dotenv_values("/app/frontend/.env")
BASE = (os.environ.get("REACT_APP_BACKEND_URL") or _env.get("REACT_APP_BACKEND_URL")).rstrip("/")
API = f"{BASE}/api"

CREDS = {
    "admin": ("admin@fueltrack.app", "admin123"),
    "rakesh": ("rakesh@test.com", "pass1234"),
    "driver": ("driver1@test.com", "driverpw123"),
    "super": ("superadmin@fueltrack.app", "super123"),
}


def _login(which):
    email, pw = CREDS[which]
    r = requests.post(f"{API}/auth/login", json={"email": email, "password": pw}, timeout=30)
    if r.status_code != 200:
        pytest.fail(f"login {which} failed {r.status_code}: {r.text[:300]}")
    body = r.json()
    tok = body.get("token") or body.get("access_token")
    assert tok, f"no token in login response: {body}"
    return tok


@pytest.fixture(scope="session")
def admin_h():
    return {"Authorization": f"Bearer {_login('admin')}"}


@pytest.fixture(scope="session")
def rakesh_h():
    return {"Authorization": f"Bearer {_login('rakesh')}"}


@pytest.fixture(scope="session")
def driver_h():
    return {"Authorization": f"Bearer {_login('driver')}"}


# ---------------- Cities ----------------
class TestCities:
    def test_city_search(self, admin_h):
        r = requests.get(f"{API}/cities/search", params={"q": "mum"}, headers=admin_h, timeout=30)
        assert r.status_code == 200, r.text[:300]
        names = [c["name"] for c in r.json()["cities"]]
        assert "Mumbai" in names, names

    def test_city_search_empty_returns_list(self, admin_h):
        r = requests.get(f"{API}/cities/search", headers=admin_h, timeout=30)
        assert r.status_code == 200
        assert len(r.json()["cities"]) > 0

    def test_reverse_geocode(self, admin_h):
        r = requests.get(f"{API}/cities/reverse-geocode", params={"lat": 19.05, "lng": 72.90},
                         headers=admin_h, timeout=30)
        assert r.status_code == 200, r.text[:300]
        assert r.json()["city"]["name"] == "Mumbai", r.json()

    def test_requires_auth(self):
        r = requests.get(f"{API}/cities/search", params={"q": "mum"}, timeout=30)
        assert r.status_code in (401, 403), r.status_code


# ---------------- Preferences ----------------
class TestPreferences:
    def test_get_prefs_shape(self, admin_h):
        r = requests.get(f"{API}/user/preferences", headers=admin_h, timeout=30)
        assert r.status_code == 200, r.text[:300]
        d = r.json()
        for k in ("preferred_city", "appearance_theme", "appearance_font", "permissions"):
            assert k in d, d
        assert len(d["permissions"]) == 16, f"expected 16 perms for admin, got {len(d['permissions'])}"

    def test_patch_prefs_persists_and_auth_me(self, admin_h):
        r = requests.patch(f"{API}/user/preferences", headers=admin_h, timeout=30,
                           json={"preferred_city": "Mumbai", "appearance_theme": "dark",
                                 "appearance_font": "Inter"})
        assert r.status_code == 200, r.text[:300]
        g = requests.get(f"{API}/user/preferences", headers=admin_h, timeout=30).json()
        assert g["preferred_city"] == "Mumbai"
        assert g["appearance_theme"] == "dark"
        assert g["appearance_font"] == "Inter"
        me = requests.get(f"{API}/auth/me", headers=admin_h, timeout=30)
        assert me.status_code == 200, me.text[:300]
        mb = me.json()
        assert mb.get("preferred_city") == "Mumbai", mb
        assert mb.get("appearance_font") == "Inter", mb

    def test_patch_prefs_invalid_city(self, admin_h):
        r = requests.patch(f"{API}/user/preferences", headers=admin_h, timeout=30,
                           json={"preferred_city": "Gotham"})
        assert r.status_code == 400, r.status_code

    def test_driver_can_patch_own_prefs(self, driver_h):
        r = requests.patch(f"{API}/user/preferences", headers=driver_h, timeout=30,
                           json={"preferred_city": "Pune", "appearance_theme": "light"})
        assert r.status_code == 200, r.text[:300]
        g = requests.get(f"{API}/user/preferences", headers=driver_h, timeout=30).json()
        assert g["preferred_city"] == "Pune"


# ---------------- Rates ----------------
class TestRates:
    def test_fuel_rates(self, admin_h):
        r = requests.get(f"{API}/rates/fuel", params={"city": "Ahmedabad"}, headers=admin_h, timeout=30)
        assert r.status_code == 200, r.text[:300]
        d = r.json()
        assert "source" in d and "estimated" in d, d
        assert any(k in d for k in ("rates", "petrol", "Petrol")), d

    def test_ev_home_rate(self, admin_h):
        r = requests.get(f"{API}/rates/ev-home", params={"city": "Delhi"}, headers=admin_h, timeout=30)
        assert r.status_code == 200, r.text[:300]
        d = r.json()
        assert d.get("discom") == "BSES Rajdhani", d
        assert d.get("kwh_rate") == 6.5, d
        assert d.get("source") and d.get("effective_date"), d

    def test_ev_public_rates(self, admin_h):
        r = requests.get(f"{API}/rates/ev-public", headers=admin_h, timeout=30)
        assert r.status_code == 200, r.text[:300]
        d = r.json()
        arr = d if isinstance(d, list) else d.get("operators") or d.get("rates")
        assert isinstance(arr, list) and len(arr) > 0, d
        ops = [(o.get("operator") or o.get("name") or "") for o in arr]
        assert any("Tata Power" in o for o in ops), ops
        assert any("Ather" in o for o in ops), ops
        assert any("Statiq" in o for o in ops), ops
        assert all(("ac_kwh" in o and "dc_kwh" in o) for o in arr), arr[:2]


# ---------------- Vehicle price estimate & completeness ----------------
class TestVehicleHelpers:
    def test_price_estimate(self, admin_h):
        r = requests.post(f"{API}/vehicles/price-estimate", headers=admin_h, timeout=30,
                          json={"make": "Tata", "model": "Nexon", "fuel": "Petrol",
                                "purchase_date": "2022-05-01"})
        assert r.status_code == 200, r.text[:300]
        d = r.json()
        assert d.get("estimated") is True, d
        assert d.get("on_road_at_purchase"), d
        assert d.get("note"), d

    def test_price_estimate_unknown_model(self, admin_h):
        r = requests.post(f"{API}/vehicles/price-estimate", headers=admin_h, timeout=30,
                          json={"make": "Zzz", "model": "Nope", "fuel": "Petrol"})
        assert r.status_code in (200, 404), r.status_code

    def test_completeness(self, admin_h):
        vs = requests.get(f"{API}/vehicles", headers=admin_h, timeout=30)
        assert vs.status_code == 200, f"GET /vehicles failed: {vs.status_code} {vs.text[:400]}"
        vid = vs.json()[0]["id"]
        r = requests.get(f"{API}/vehicles/{vid}/completeness", headers=admin_h, timeout=30)
        assert r.status_code == 200, r.text[:300]
        d = r.json()
        assert isinstance(d["completeness_pct"], int)
        assert isinstance(d["missing"], list)
        for m in d["missing"]:
            assert m.get("why"), m

    def test_completeness_cross_tenant(self, rakesh_h, admin_h):
        vs = requests.get(f"{API}/vehicles", headers=admin_h, timeout=30).json()
        vid = vs[0]["id"]
        r = requests.get(f"{API}/vehicles/{vid}/completeness", headers=rakesh_h, timeout=30)
        assert r.status_code == 404, f"tenant leak: {r.status_code} {r.text[:200]}"


# ---------------- AI ----------------
class TestAI:
    def test_suggested_questions(self, admin_h):
        r = requests.get(f"{API}/ai/suggested-questions", headers=admin_h, timeout=30)
        assert r.status_code == 200, r.text[:300]
        q = r.json()["questions"]
        assert isinstance(q, list) and len(q) > 0, q

    def test_ask_voice_no_500(self, admin_h):
        audio = base64.b64encode(b"\x1a\x45\xdf\xa3" + os.urandom(2048)).decode()
        r = requests.post(f"{API}/ai/ask-voice", headers=admin_h, timeout=180,
                          json={"audio_b64": audio, "mime_type": "audio/webm"})
        assert r.status_code != 500, f"500 from ask-voice: {r.text[:400]}"
        assert r.status_code in (200, 400, 502), f"{r.status_code}: {r.text[:300]}"

    def test_ask_voice_empty_audio(self, admin_h):
        r = requests.post(f"{API}/ai/ask-voice", headers=admin_h, timeout=60,
                          json={"audio_b64": "", "mime_type": "audio/webm"})
        assert r.status_code == 400, r.status_code


# ---------------- Dashboard roll-up ----------------
class TestRollup:
    def test_rollup(self, admin_h):
        r = requests.get(f"{API}/dashboard/roll-up", headers=admin_h, timeout=60)
        assert r.status_code == 200, r.text[:400]
        d = r.json()
        for k in ("month_spend", "cost_per_km", "recent_events", "next_service", "permissions"):
            assert k in d, f"missing {k} in {list(d.keys())}"
        assert isinstance(d["recent_events"], list)


# ---------------- Members / permissions ----------------
class TestMemberPerms:
    def test_catalog(self, admin_h):
        r = requests.get(f"{API}/members/permissions", headers=admin_h, timeout=30)
        assert r.status_code == 200, r.text[:300]
        d = r.json()
        assert len(d["permissions"]) == 16, len(d["permissions"])
        assert isinstance(d["defaults_by_role"], dict) and d["defaults_by_role"]

    def test_patch_own_tenant_member(self, rakesh_h):
        ms = requests.get(f"{API}/members", headers=rakesh_h, timeout=30)
        assert ms.status_code == 200, ms.text[:300]
        members = ms.json()
        target = next((m for m in members if m.get("email") == "driver1@test.com"), None)
        assert target, f"driver1 not found in rakesh members: {members}"
        r = requests.patch(f"{API}/members/{target['id']}/permissions", headers=rakesh_h, timeout=30,
                           json={"permissions": ["add_fuel", "add_charging", "view_vehicle", "bogus_perm"],
                                 "assigned_vehicle_ids": []})
        assert r.status_code == 200, r.text[:300]
        # verify persisted
        again = requests.get(f"{API}/members", headers=rakesh_h, timeout=30).json()
        t2 = next(m for m in again if m["id"] == target["id"])
        if "permissions" in t2:
            assert set(t2["permissions"]) == {"add_fuel", "add_charging", "view_vehicle"}, t2["permissions"]
            assert "bogus_perm" not in t2["permissions"]
        # restore role defaults so the shared fixture account is left usable
        cat = requests.get(f"{API}/members/permissions", headers=rakesh_h, timeout=30).json()
        requests.patch(f"{API}/members/{target['id']}/permissions", headers=rakesh_h, timeout=30,
                       json={"permissions": cat["defaults_by_role"]["driver"],
                             "assigned_vehicle_ids": []})

    def test_cross_tenant_patch_blocked(self, admin_h, rakesh_h):
        members = requests.get(f"{API}/members", headers=rakesh_h, timeout=30).json()
        target = next(m for m in members if m.get("email") == "driver1@test.com")
        r = requests.patch(f"{API}/members/{target['id']}/permissions", headers=admin_h, timeout=30,
                           json={"permissions": ["view_vehicle"]})
        assert r.status_code == 404, f"TENANT LEAK: {r.status_code} {r.text[:300]}"

    def test_driver_cannot_patch_perms(self, driver_h, rakesh_h):
        members = requests.get(f"{API}/members", headers=rakesh_h, timeout=30).json()
        target = next(m for m in members if m.get("email") == "driver1@test.com")
        r = requests.patch(f"{API}/members/{target['id']}/permissions", headers=driver_h, timeout=30,
                           json={"permissions": ["view_vehicle"]})
        assert r.status_code == 403, f"expected 403, got {r.status_code} {r.text[:200]}"


# ---------------- Powertrain gates ----------------
# Free-plan vehicle cap blocks POST /api/vehicles, so seed test vehicles directly
# into Mongo (TEST_ prefixed, removed on teardown).
def _seed_vehicle(name, number, fuel_type, powertrain, odo):
    import uuid
    from datetime import datetime, timezone
    from pymongo import MongoClient
    env = dotenv_values("/app/backend/.env")
    cl = MongoClient(env["MONGO_URL"])
    db = cl[env["DB_NAME"]]
    u = db.users.find_one({"email": "admin@fueltrack.app"})
    vid = str(uuid.uuid4())
    db.vehicles.insert_one({
        "id": vid, "account_id": u["account_id"], "user_id": u["id"],
        "number": number, "name": name, "fuel_type": fuel_type, "powertrain": powertrain,
        "initial_odometer": odo, "service_interval_km": 10000, "service_interval_months": 6,
        "created_at": datetime.now(timezone.utc).isoformat(),
    })
    return vid, db


@pytest.fixture(scope="class")
def ev_vehicle():
    vid, db = _seed_vehicle("TEST_EV", "TEST-EV-17", "EV", "Electric", 1000)
    yield vid
    db.charging_sessions.delete_many({"vehicle_id": vid})
    db.vehicles.delete_one({"id": vid})


@pytest.fixture(scope="class")
def ice_vehicle():
    vid, db = _seed_vehicle("TEST_ICE", "TEST-ICE-17", "Petrol", "Petrol", 5000)
    yield vid
    db.refuels.delete_many({"vehicle_id": vid})
    db.vehicles.delete_one({"id": vid})


class TestPowertrainGates:
    def test_ev_cannot_refuel(self, admin_h, ev_vehicle):
        r = requests.post(f"{API}/refuels", headers=admin_h, timeout=30,
                          json={"vehicle_id": ev_vehicle, "odometer": 1200, "litres": 10,
                                "rate": 100, "amount": 1000})
        assert r.status_code == 400, f"{r.status_code}: {r.text[:300]}"
        assert "EV vehicles cannot log a refuel" in r.text, r.text[:300]

    def test_ice_cannot_charge(self, admin_h, ice_vehicle):
        r = requests.post(f"{API}/charging", headers=admin_h, timeout=30,
                          json={"vehicle_id": ice_vehicle, "odometer": 5200, "kwh": 20,
                                "cost": 160, "location_type": "home"})
        assert r.status_code == 400, f"{r.status_code}: {r.text[:400]}"
        assert "charging sessions" in r.text, r.text[:300]

    def test_ev_can_charge(self, admin_h, ev_vehicle):
        r = requests.post(f"{API}/charging", headers=admin_h, timeout=30,
                          json={"vehicle_id": ev_vehicle, "odometer": 1300, "kwh": 20,
                                "cost": 160, "location_type": "home"})
        assert r.status_code in (200, 201), f"{r.status_code}: {r.text[:400]}"

    def test_ice_can_refuel(self, admin_h, ice_vehicle):
        r = requests.post(f"{API}/refuels", headers=admin_h, timeout=30,
                          json={"vehicle_id": ice_vehicle, "odometer": 5300, "litres": 10,
                                "rate": 100, "amount": 1000})
        assert r.status_code in (200, 201), f"{r.status_code}: {r.text[:400]}"

    def test_vehicle_list_still_serializes_with_ev(self, admin_h, ev_vehicle):
        r = requests.get(f"{API}/vehicles", headers=admin_h, timeout=30)
        assert r.status_code == 200, f"GET /vehicles broke: {r.status_code} {r.text[:400]}"


# ---------------- Service logs ----------------
class TestServiceLogs:
    def test_structured_service_log(self, admin_h):
        vs = requests.get(f"{API}/vehicles", headers=admin_h, timeout=30).json()
        vid = vs[0]["id"]
        payload = {
            "vehicle_id": vid, "kind": "routine", "odometer": 41234, "workshop": "TEST_Workshop",
            "components": ["engine_oil", "brake_pads"], "labour_amount": 500,
            "parts_amount": 2500, "total_amount": 3000, "warranty_months": 6,
            "next_service_due_km": 51234, "next_service_due_date": "2027-01-01",
            "notes": "TEST_note", "date": "2026-07-01",
        }
        r = requests.post(f"{API}/service-logs", headers=admin_h, timeout=30, json=payload)
        assert r.status_code in (200, 201), f"{r.status_code}: {r.text[:500]}"
        d = r.json()
        for k in ("workshop", "labour_amount", "parts_amount", "total_amount",
                  "warranty_months", "next_service_due_km", "notes"):
            assert k in d, f"field {k} not echoed back: {list(d.keys())}"
        assert d["workshop"] == "TEST_Workshop"
        assert d["total_amount"] == 3000
        assert d.get("components") == ["engine_oil", "brake_pads"], d.get("components")


# ---------------- Bill scan ----------------
class TestBillScan:
    def test_scan_returns_200_with_parsed(self, admin_h):
        png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAoAAAAKCAYAAACNMs+9AAAAFUlEQVR42mP8z8BQz0BFwDiqk"
            "boUAwCkPwMBBSGKUwAAAABJRU5ErkJggg==")
        files = {"image": ("bill.png", io.BytesIO(png), "image/png")}
        r = requests.post(f"{API}/service-bills/scan", headers=admin_h, files=files, timeout=180)
        assert r.status_code == 200, f"{r.status_code}: {r.text[:400]}"
        assert "parsed" in r.json(), r.json()
