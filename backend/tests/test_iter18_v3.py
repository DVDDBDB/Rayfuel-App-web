"""Iteration 18: v3 upgrade + iter17 defect regression tests."""
import base64
import io
import uuid
from datetime import datetime, timezone

import pytest
import requests

from conftest import API, LEGACY_ADMIN, RAKESH, SUPER_ADMIN, login, new_session


def _png_blank(size=200):
    try:
        from PIL import Image
    except Exception:
        pytest.skip("PIL not available")
    img = Image.new("RGB", (size, size), "white")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


# ---------------- Module: dashboard roll-up field names (iter17 defect #1) ----------------
class TestRollUpFields:
    def test_rollup_includes_service_and_repair(self, admin_client):
        vehicles = admin_client.get(f"{API}/vehicles", timeout=60)
        assert vehicles.status_code == 200, vehicles.text[:300]
        vlist = vehicles.json()
        assert len(vlist) > 0, "no vehicles for admin account"
        vid = vlist[0]["id"]

        before = admin_client.get(f"{API}/dashboard/roll-up", timeout=60)
        assert before.status_code == 200, before.text[:300]
        b = before.json()["month_spend"]

        created = []
        today = datetime.now(timezone.utc).date().isoformat()
        r1 = admin_client.post(f"{API}/service-logs", json={
            "vehicle_id": vid, "kind": "routine", "odometer": 99001,
            "title": "TEST_iter18 routine", "date": today,
            "labour_amount": 800, "parts_amount": 1200, "total_amount": 2000,
        }, timeout=60)
        assert r1.status_code == 200, r1.text[:300]
        created.append(r1.json().get("id"))

        r2 = admin_client.post(f"{API}/service-logs", json={
            "vehicle_id": vid, "kind": "repair", "odometer": 99002,
            "title": "TEST_iter18 repair", "date": today, "total_amount": 3500,
        }, timeout=60)
        assert r2.status_code == 200, r2.text[:300]
        created.append(r2.json().get("id"))

        try:
            after = admin_client.get(f"{API}/dashboard/roll-up", timeout=60)
            assert after.status_code == 200
            a = after.json()["month_spend"]
            assert a["service"] - b["service"] == pytest.approx(2000, abs=1), a
            assert a["repair"] - b["repair"] == pytest.approx(3500, abs=1), a
            assert a["total"] - b["total"] == pytest.approx(5500, abs=1), a
            kinds = {e["kind"] for e in after.json()["recent_events"]}
            assert "service" in kinds or "repair" in kinds, after.json()["recent_events"]
        finally:
            for lid in created:
                if lid:
                    admin_client.delete(f"{API}/service-logs/{lid}", timeout=60)

    def test_service_log_total_persisted(self, admin_client):
        vid = admin_client.get(f"{API}/vehicles", timeout=60).json()[0]["id"]
        r = admin_client.post(f"{API}/service-logs", json={
            "vehicle_id": vid, "kind": "routine", "odometer": 99500,
            "title": "TEST_iter18 total", "labour_amount": 1200,
            "parts_amount": 3400, "total_amount": 4600,
        }, timeout=60)
        assert r.status_code == 200, r.text[:300]
        lid = r.json()["id"]
        try:
            logs = admin_client.get(f"{API}/service-logs?vehicle_id={vid}", timeout=60).json()
            doc = next(x for x in logs if x["id"] == lid)
            assert doc["total_amount"] == 4600, doc
        finally:
            admin_client.delete(f"{API}/service-logs/{lid}", timeout=60)


# ---------------- Module: OCR guardrail (iter17 defect #2) ----------------
class TestOcrGuardrail:
    def test_blank_png_returns_empty_parsed(self, admin_token):
        files = {"image": ("blank.png", _png_blank(200), "image/png")}
        r = requests.post(f"{API}/service-bills/scan", files=files,
                          headers={"Authorization": f"Bearer {admin_token}"}, timeout=180)
        assert r.status_code == 200, r.text[:300]
        parsed = r.json().get("parsed")
        assert parsed == {} or not any(
            parsed.get(k) for k in ("vendor_name", "total", "line_items", "invoice_number")
        ), f"OCR hallucinated data for blank image: {parsed}"


# ---------------- Module: city-aware fuel rates (iter17 defect #3) ----------------
class TestFuelRatesCity:
    def test_fallback_flag_for_unsynced_city(self, admin_client):
        r = admin_client.get(f"{API}/rates/fuel?city=Ahmedabad", timeout=60)
        assert r.status_code == 200, r.text[:300]
        d = r.json()
        assert d["city"] == "Ahmedabad"
        # Either a real synced city doc (estimated False) or an honest fallback
        if d["estimated"]:
            assert "fallback" in d["source"], d
        else:
            assert d["source"] == "goodreturns.in" or d["source"] == "manual", d

    def test_super_sync_cities_and_real_rates(self, super_client, admin_client):
        r = super_client.post(f"{API}/super/rates/fuel/sync-cities",
                              json=["Mumbai", "Delhi"], timeout=180)
        assert r.status_code == 200, r.text[:400]
        body = r.json()
        assert body["total"] == 2, body
        assert isinstance(body["results"], list) and len(body["results"]) == 2
        assert body["synced"] >= 1, body

        g = admin_client.get(f"{API}/rates/fuel?city=Mumbai", timeout=60)
        assert g.status_code == 200
        d = g.json()
        assert d["city"] == "Mumbai"
        assert d["estimated"] is False, d
        assert d["source"] == "goodreturns.in", d
        assert d["rates"].get("Petrol"), d

    def test_sync_cities_forbidden_for_non_super(self, admin_client):
        r = admin_client.post(f"{API}/super/rates/fuel/sync-cities", json=["Pune"], timeout=60)
        assert r.status_code == 403, f"{r.status_code} {r.text[:200]}"


# ---------------- Module: fuel rate manual override (NEW) ----------------
class TestFuelRateOverride:
    def test_override_then_reset(self, admin_client):
        payload = {"city": "Ahmedabad", "petrol": 111.11, "diesel": 99.99, "cng": 77.77}
        p = admin_client.put(f"{API}/rates/fuel/override", json=payload, timeout=60)
        assert p.status_code == 200, p.text[:300]
        g = admin_client.get(f"{API}/rates/fuel?city=Ahmedabad", timeout=60).json()
        assert g["custom"] is True, g
        assert g["source"] == "manual", g
        assert g["rates"]["Petrol"] == 111.11, g
        assert g["rates"]["Diesel"] == 99.99, g

        d = admin_client.delete(f"{API}/rates/fuel/override?city=Ahmedabad", timeout=60)
        assert d.status_code == 200, d.text[:300]
        g2 = admin_client.get(f"{API}/rates/fuel?city=Ahmedabad", timeout=60).json()
        assert g2.get("custom") is False, g2
        assert g2["source"] != "manual", g2

    def test_override_tenant_isolation(self, admin_client, rakesh_client):
        try:
            p = rakesh_client.put(f"{API}/rates/fuel/override",
                                  json={"city": "Ahmedabad", "petrol": 55.5}, timeout=60)
            assert p.status_code == 200, p.text[:300]
            rg = rakesh_client.get(f"{API}/rates/fuel?city=Ahmedabad", timeout=60).json()
            assert rg["rates"]["Petrol"] == 55.5, rg
            ag = admin_client.get(f"{API}/rates/fuel?city=Ahmedabad", timeout=60).json()
            assert ag.get("custom") is not True, f"admin leaked rakesh override: {ag}"
            assert ag["rates"].get("Petrol") != 55.5, ag
        finally:
            rakesh_client.delete(f"{API}/rates/fuel/override?city=Ahmedabad", timeout=60)

    def test_override_unknown_city_400(self, admin_client):
        r = admin_client.put(f"{API}/rates/fuel/override",
                             json={"city": "Gotham", "petrol": 10}, timeout=60)
        assert r.status_code == 400, r.text[:200]

    def test_override_requires_at_least_one_rate(self, admin_client):
        r = admin_client.put(f"{API}/rates/fuel/override", json={"city": "Ahmedabad"}, timeout=60)
        assert r.status_code == 400, r.text[:200]


# ---------------- Module: strict permission validation (iter17 defect #4) ----------------
class TestPermsStrict:
    def test_unknown_permission_key_422(self, admin_client):
        members = admin_client.get(f"{API}/members", timeout=60)
        assert members.status_code == 200, members.text[:300]
        me = admin_client.get(f"{API}/auth/me", timeout=60).json()
        target = next((m for m in members.json() if m["id"] != me["id"]), None)
        if not target:
            pytest.skip("no second member in default account")
        r = admin_client.patch(f"{API}/members/{target['id']}/permissions",
                               json={"permissions": ["view_vehicle", "bogus"]}, timeout=60)
        assert r.status_code == 422, f"{r.status_code} {r.text[:300]}"
        assert "bogus" in r.text


# ---------------- Module: vehicles Electric fuel_type (iter17 defect #6) ----------------
class TestElectricVehicle:
    def test_list_vehicles_with_electric_fuel_type(self, admin_client):
        """VehicleOut Literal must accept Electric/Hybrid/PHEV (iter17 -> 500)."""
        import os

        from dotenv import dotenv_values
        from pymongo import MongoClient

        benv = dotenv_values("/app/backend/.env")
        mongo_url = os.environ.get("MONGO_URL") or benv.get("MONGO_URL")
        db_name = os.environ.get("DB_NAME") or benv.get("DB_NAME")
        cli = MongoClient(mongo_url)
        db = cli[db_name]
        me = admin_client.get(f"{API}/auth/me", timeout=60).json()
        aid = me.get("account_id")
        vid = str(uuid.uuid4())
        db.vehicles.insert_one({
            "id": vid, "account_id": aid, "user_id": me["id"],
            "name": "TEST_iter18 EV", "number": f"TEST{uuid.uuid4().hex[:6].upper()}",
            "make": "Tata", "model": "Nexon EV", "fuel_type": "Electric",
            "powertrain": "Electric", "battery_capacity_kwh": 40,
            "initial_odometer": 100,
            "created_at": datetime.now(timezone.utc).isoformat(),
        })
        try:
            lst = admin_client.get(f"{API}/vehicles", timeout=60)
            assert lst.status_code == 200, lst.text[:400]
            found = next((v for v in lst.json() if v["id"] == vid), None)
            assert found, "Electric vehicle missing from /vehicles list"
            assert found["fuel_type"] == "Electric"
        finally:
            db.vehicles.delete_one({"id": vid})
            cli.close()


# ---------------- Module: entitlements + subscription upgrade request (NEW) ----------------
class TestEntitlementsV3:
    def test_entitlements_has_all_plans_and_days_remaining(self, admin_client):
        r = admin_client.get(f"{API}/entitlements", timeout=60)
        assert r.status_code == 200, r.text[:300]
        d = r.json()
        assert isinstance(d.get("all_plans"), list) and len(d["all_plans"]) >= 1, d
        for p in d["all_plans"]:
            assert "id" in p and "name" in p
            assert "_id" not in p
        assert "days_remaining" in d["subscription"], d["subscription"]

    def test_request_upgrade_pending(self, admin_client):
        plans = admin_client.get(f"{API}/entitlements", timeout=60).json()["all_plans"]
        pid = next((p["id"] for p in plans if p["id"] != "free"), plans[0]["id"])
        r = admin_client.post(f"{API}/subscription/request-upgrade",
                              json={"plan_id": pid, "billing_cycle": "annual"}, timeout=60)
        assert r.status_code == 200, r.text[:300]
        d = r.json()
        assert d["status"] == "pending", d
        assert d.get("request_id")

    def test_request_upgrade_bad_plan_404(self, admin_client):
        r = admin_client.post(f"{API}/subscription/request-upgrade",
                              json={"plan_id": "nope-plan", "billing_cycle": "monthly"}, timeout=60)
        assert r.status_code == 404, r.text[:200]

    def test_plans_have_pricing_fields(self, admin_client):
        plans = admin_client.get(f"{API}/entitlements", timeout=60).json()["all_plans"]
        for p in plans:
            assert "price_monthly" in p, p
            assert "price_annual" in p or "price_yearly" in p, p


# ---------------- Module: iteration-18 REPORTED DEFECTS (expected to fail until fixed) ----------------
class TestIter18Defects:
    def test_partial_override_should_merge_city_rates(self, admin_client):
        """DEFECT: overriding only Petrol wipes Diesel/CNG from the response."""
        try:
            admin_client.put(f"{API}/rates/fuel/override",
                             json={"city": "Ahmedabad", "petrol": 120}, timeout=60)
            d = admin_client.get(f"{API}/rates/fuel?city=Ahmedabad", timeout=60).json()
            assert d["rates"].get("Petrol") == 120
            assert d["rates"].get("Diesel"), f"Diesel lost after partial override: {d}"
            assert d["rates"].get("CNG"), f"CNG lost after partial override: {d}"
        finally:
            admin_client.delete(f"{API}/rates/fuel/override?city=Ahmedabad", timeout=60)

    def test_non_admin_should_not_set_tenant_fuel_override(self):
        """DEFECT: a driver can change tenant-wide fuel rates."""
        tok = login({"email": "driver1@test.com", "password": "driverpw123"})["token"]
        cli = new_session(tok)
        try:
            r = cli.put(f"{API}/rates/fuel/override", json={"city": "Pune", "petrol": 1.11}, timeout=60)
            assert r.status_code == 403, f"driver allowed to override rates: {r.status_code}"
        finally:
            cli.delete(f"{API}/rates/fuel/override?city=Pune", timeout=60)

    def test_non_admin_should_not_request_upgrade(self):
        """DEFECT: a driver can raise subscription upgrade requests."""
        tok = login({"email": "driver1@test.com", "password": "driverpw123"})["token"]
        r = new_session(tok).post(f"{API}/subscription/request-upgrade",
                                  json={"plan_id": "pro", "billing_cycle": "monthly"}, timeout=60)
        assert r.status_code == 403, f"driver allowed to request upgrade: {r.status_code}"

    def test_scraped_city_rates_should_differ_per_city(self, admin_client):
        """DEFECT: goodreturns scraper returns 111.21 for CNG in every city and for
        all three fuels in Delhi, yet the API reports estimated=false."""
        d = admin_client.get(f"{API}/rates/fuel?city=Delhi", timeout=60).json()["rates"]
        assert not (d.get("Petrol") == d.get("Diesel") == d.get("CNG")), \
            f"Delhi rates all identical (bad scrape): {d}"
