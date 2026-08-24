"""Iteration 19: Stripe checkout flow, single-city sync plausibility, RBAC re-verification."""
import pytest
import requests

from conftest import API, BASE_URL, login, new_session


@pytest.fixture(scope="module")
def driver_client():
    tok = login({"email": "driver1@test.com", "password": "driverpw123"})["token"]
    return new_session(tok)


# ---------------- Module: order preview pricing ----------------
class TestOrderPreview:
    def test_pro_monthly_breakdown(self, admin_client):
        r = admin_client.get(f"{API}/subscription/order-preview?plan_id=pro&billing_cycle=monthly", timeout=60)
        assert r.status_code == 200, r.text[:400]
        d = r.json()
        assert d["base_price"] == 299, d
        assert d["tax"] == 53.82, d
        assert d["total"] == 352.82, d
        assert d["currency"] == "INR", d
        assert d["billing_cycle"] == "monthly"
        assert "_id" not in d

    def test_pro_annual_has_discount(self, admin_client):
        r = admin_client.get(f"{API}/subscription/order-preview?plan_id=pro&billing_cycle=annual", timeout=60)
        assert r.status_code == 200, r.text[:400]
        d = r.json()
        assert d["base_price"] > 0
        assert d["discount"] >= 0
        assert d["total"] == round(d["base_price"] + d["tax"], 2), d

    def test_free_plan_flagged_downgrade(self, admin_client):
        r = admin_client.get(f"{API}/subscription/order-preview?plan_id=free&billing_cycle=monthly", timeout=60)
        assert r.status_code == 200, r.text[:300]
        d = r.json()
        assert d["base_price"] == 0, d
        assert d.get("free_downgrade") is True, d

    def test_unknown_plan_404(self, admin_client):
        r = admin_client.get(f"{API}/subscription/order-preview?plan_id=nope&billing_cycle=monthly", timeout=60)
        assert r.status_code == 404, r.text[:200]

    def test_bad_cycle_400(self, admin_client):
        r = admin_client.get(f"{API}/subscription/order-preview?plan_id=pro&billing_cycle=weekly", timeout=60)
        assert r.status_code == 400, r.text[:200]

    def test_requires_auth(self):
        r = requests.get(f"{API}/subscription/order-preview?plan_id=pro", timeout=60)
        assert r.status_code in (401, 403), r.status_code


# ---------------- Module: Stripe checkout session ----------------
class TestStripeCheckout:
    def test_checkout_returns_stripe_url(self, admin_client):
        r = admin_client.post(f"{API}/payments/checkout", json={
            "plan_id": "pro", "billing_cycle": "monthly", "origin_url": BASE_URL,
        }, timeout=120)
        assert r.status_code == 200, r.text[:500]
        d = r.json()
        assert isinstance(d.get("checkout_url"), str), d
        assert d["checkout_url"].startswith("https://checkout.stripe.com"), d
        assert d.get("session_id"), d

    def test_checkout_status_pending(self, admin_client):
        r = admin_client.post(f"{API}/payments/checkout", json={
            "plan_id": "pro", "billing_cycle": "annual", "origin_url": BASE_URL,
        }, timeout=120)
        assert r.status_code == 200, r.text[:500]
        sid = r.json()["session_id"]
        s = admin_client.get(f"{API}/payments/status/{sid}", timeout=120)
        assert s.status_code == 200, s.text[:400]
        body = s.json()
        assert body.get("payment_status") in ("pending", "unpaid", "no_payment_required"), body
        assert "_id" not in body

    def test_checkout_bad_plan_404(self, admin_client):
        r = admin_client.post(f"{API}/payments/checkout", json={
            "plan_id": "nope", "billing_cycle": "monthly", "origin_url": BASE_URL,
        }, timeout=60)
        assert r.status_code == 404, r.text[:300]

    def test_checkout_forbidden_for_driver(self, driver_client):
        r = driver_client.post(f"{API}/payments/checkout", json={
            "plan_id": "pro", "billing_cycle": "monthly", "origin_url": BASE_URL,
        }, timeout=60)
        assert r.status_code == 403, f"driver allowed to checkout: {r.status_code} {r.text[:200]}"

    def test_checkout_requires_auth(self):
        r = requests.post(f"{API}/payments/checkout", json={
            "plan_id": "pro", "billing_cycle": "monthly", "origin_url": BASE_URL,
        }, timeout=60)
        assert r.status_code in (401, 403), r.status_code

    def test_free_downgrade_activates_without_checkout_url(self, admin_client):
        r = admin_client.post(f"{API}/payments/checkout", json={
            "plan_id": "free", "billing_cycle": "monthly", "origin_url": BASE_URL,
        }, timeout=60)
        assert r.status_code == 200, r.text[:400]
        d = r.json()
        assert d.get("activated") is True, d
        assert d.get("checkout_url") in (None, ""), d
        ent = admin_client.get(f"{API}/entitlements", timeout=60).json()
        assert ent["plan"]["id"] == "free" or ent["subscription"].get("plan_id") == "free", ent


# ---------------- Module: RBAC on admin-only subscription/rate endpoints ----------------
class TestRbacIter19:
    def test_driver_forbidden_rate_override(self, driver_client):
        r = driver_client.put(f"{API}/rates/fuel/override",
                              json={"city": "Pune", "petrol": 1.11}, timeout=60)
        assert r.status_code == 403, f"{r.status_code} {r.text[:200]}"

    def test_driver_forbidden_request_upgrade(self, driver_client):
        r = driver_client.post(f"{API}/subscription/request-upgrade",
                               json={"plan_id": "pro", "billing_cycle": "monthly"}, timeout=60)
        assert r.status_code == 403, f"{r.status_code} {r.text[:200]}"

    def test_admin_allowed_rate_override_and_upgrade(self, admin_client):
        try:
            p = admin_client.put(f"{API}/rates/fuel/override",
                                 json={"city": "Ahmedabad", "petrol": 101.01}, timeout=60)
            assert p.status_code == 200, p.text[:300]
        finally:
            admin_client.delete(f"{API}/rates/fuel/override?city=Ahmedabad", timeout=60)
        u = admin_client.post(f"{API}/subscription/request-upgrade",
                             json={"plan_id": "pro", "billing_cycle": "monthly"}, timeout=60)
        assert u.status_code == 200, u.text[:300]


# ---------------- Module: partial override merge (P0 regression) ----------------
class TestPartialOverrideMerge:
    def test_partial_petrol_override_keeps_diesel_cng(self, admin_client):
        base = admin_client.get(f"{API}/rates/fuel?city=Ahmedabad", timeout=60).json()
        base_rates = base["rates"]
        try:
            p = admin_client.put(f"{API}/rates/fuel/override",
                                 json={"city": "Ahmedabad", "petrol": 120}, timeout=60)
            assert p.status_code == 200, p.text[:300]
            d = admin_client.get(f"{API}/rates/fuel?city=Ahmedabad", timeout=60).json()
            assert d["rates"]["Petrol"] == 120, d
            assert d["rates"].get("Diesel") == base_rates.get("Diesel"), d
            assert d["rates"].get("CNG") == base_rates.get("CNG"), d
            assert d["custom"] is True, d
        finally:
            dl = admin_client.delete(f"{API}/rates/fuel/override?city=Ahmedabad", timeout=60)
            assert dl.status_code == 200, dl.text[:200]
        after = admin_client.get(f"{API}/rates/fuel?city=Ahmedabad", timeout=60).json()
        assert after.get("custom") is False, after
        assert after["rates"].get("Petrol") == base_rates.get("Petrol"), after
        assert after["rates"].get("Diesel") == base_rates.get("Diesel"), after


# ---------------- Module: per-city scraper plausibility ----------------
class TestScraperCities:
    def test_sync_delhi_mumbai_distinct_plausible(self, super_client, admin_client):
        r = super_client.post(f"{API}/super/rates/fuel/sync-cities",
                              json=["Delhi", "Mumbai"], timeout=240)
        assert r.status_code == 200, r.text[:400]
        body = r.json()
        assert body["total"] == 2 and body["synced"] >= 1, body

        delhi = admin_client.get(f"{API}/rates/fuel?city=Delhi", timeout=60).json()
        mumbai = admin_client.get(f"{API}/rates/fuel?city=Mumbai", timeout=60).json()
        dr, mr = delhi["rates"], mumbai["rates"]
        print("DELHI", dr, "MUMBAI", mr)

        # not all three equal within a city
        assert not (dr.get("Petrol") == dr.get("Diesel") == dr.get("CNG")), dr
        assert not (mr.get("Petrol") == mr.get("Diesel") == mr.get("CNG")), mr
        # plausibility band
        for label, rates in (("Delhi", dr), ("Mumbai", mr)):
            for fuel, val in rates.items():
                assert 30 <= float(val) <= 250, f"{label} {fuel}={val} out of plausible band"
        # cross-city differences
        assert dr.get("Petrol") != mr.get("Petrol"), (dr, mr)
        assert dr.get("CNG") != mr.get("CNG"), (dr, mr)
        # approximate real-world expectations
        assert 95 <= float(dr["Petrol"]) <= 110, dr
        assert 104 <= float(mr["Petrol"]) <= 118, mr
        assert 75 <= float(dr["CNG"]) <= 92, dr
        assert 78 <= float(mr["CNG"]) <= 95, mr
