"""
RayFuel v2 upgrade endpoints.

This module is mounted onto the main `api` router in server.py.
It adds:
  * Cities dataset + search + reverse geocoding
  * City-aware fuel & EV rate lookups (with source + effective_date audit)
  * Purchase-price estimator (Item 14)
  * Voice-based Ask RayFuel using Gemini audio transcription (Item 9)
  * Vehicle profile completeness scorer (Item 15)
  * Granular member permissions (Item 8) with API-level enforcement helper
  * User preferences: preferred_city, appearance theme + typography (Items 3 + 10)

Everything is tenant-scoped through server.scope(user).
"""
from __future__ import annotations

import base64
import json
import math
import os
import re
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional, Literal, Any, Dict

from fastapi import APIRouter, HTTPException, Depends, UploadFile, File, Form, Body
from pydantic import BaseModel, Field


DATA_DIR = Path(__file__).parent / "data"

_cities: List[Dict[str, Any]] = []
_ev_home_rates: Dict[str, Any] = {}
_ev_public_rates: Dict[str, Any] = {}
_vehicle_prices: Dict[str, Any] = {}


def _load_json(name: str) -> Any:
    fp = DATA_DIR / name
    if not fp.exists():
        return None
    with fp.open("r", encoding="utf-8") as f:
        return json.load(f)


def _load_all() -> None:
    global _cities, _ev_home_rates, _ev_public_rates, _vehicle_prices
    _cities = _load_json("cities.json") or []
    _ev_home_rates = _load_json("ev_home_rates.json") or {}
    _ev_public_rates = _load_json("ev_public_rates.json") or {}
    _vehicle_prices = _load_json("vehicle_prices.json") or {}


_load_all()


# ---------- Permission model (Item 8) ----------
PERMISSIONS = [
    "view_vehicle", "add_fuel", "add_charging",
    "upload_fuel_receipt", "log_service", "log_repair", "upload_invoice",
    "view_expenses", "view_tco", "view_health", "ask_rayfuel",
    "edit_records", "delete_records",
    "view_documents", "export_reports", "manage_members",
]

# Default permission bundles per role — used when a member has no explicit perms.
DEFAULT_PERMS_BY_ROLE: Dict[str, List[str]] = {
    "account_owner": PERMISSIONS,                      # all
    "account_admin": PERMISSIONS,                      # all
    "accountant": [
        "view_vehicle", "view_expenses", "view_tco", "view_health",
        "view_documents", "export_reports", "ask_rayfuel",
    ],
    "driver": [
        "view_vehicle", "add_fuel", "add_charging",
        "upload_fuel_receipt", "log_service", "log_repair", "upload_invoice",
        "view_expenses", "view_health", "ask_rayfuel",
    ],
    "viewer": [
        "view_vehicle", "view_expenses", "view_health", "view_documents", "ask_rayfuel",
    ],
}


def _effective_perms(user: dict) -> List[str]:
    if user.get("role") == "super_admin":
        return list(PERMISSIONS)
    explicit = user.get("permissions")
    if isinstance(explicit, list) and explicit:
        return [p for p in explicit if p in PERMISSIONS]
    return list(DEFAULT_PERMS_BY_ROLE.get(user.get("role", "driver"), []))


def has_perm(user: dict, perm: str) -> bool:
    return perm in _effective_perms(user)


# ---------- Helpers ----------
def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _find_city(name: str) -> Optional[dict]:
    if not name:
        return None
    n = name.strip().lower()
    for c in _cities:
        if c["name"].lower() == n:
            return c
    return None


def _haversine(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


# ---------- Models ----------
class UserPrefsIn(BaseModel):
    preferred_city: Optional[str] = None
    appearance_theme: Optional[Literal["system", "light", "dark"]] = None
    appearance_font: Optional[Literal["Inter", "Manrope", "Plus Jakarta Sans"]] = None


class MemberPermsIn(BaseModel):
    permissions: List[str]
    assigned_vehicle_ids: Optional[List[str]] = None


class PriceEstimateIn(BaseModel):
    make: str
    model: str
    variant: Optional[str] = None
    fuel: Optional[str] = None
    purchase_date: Optional[str] = None
    purchase_city: Optional[str] = None
    depreciation_pct_annual: Optional[float] = 15.0


class VoiceAskIn(BaseModel):
    audio_b64: str
    mime_type: Optional[str] = "audio/webm"
    vehicle_id: Optional[str] = None


class FuelRateOverrideIn(BaseModel):
    city: str
    petrol: Optional[float] = None
    diesel: Optional[float] = None
    cng:    Optional[float] = None


# ---------- Router builder ----------
def build_router(*, api, db, scope, get_current_user, require_admin, require_super_admin,
                 EMERGENT_KEY: str, ask_rayfuel_fn=None) -> None:
    """Register upgrade endpoints on the given api router.

    We accept the shared symbols from server.py rather than re-importing to
    avoid circular imports and to reuse the same DB client instance.
    """

    # ---------- Cities ----------
    @api.get("/cities/search")
    async def cities_search(q: str = "", limit: int = 25, user: dict = Depends(get_current_user)):
        q = (q or "").strip().lower()
        if not q:
            base = sorted(_cities, key=lambda c: (c["tier"], c["name"]))
            return {"cities": base[:limit]}
        matches = [c for c in _cities if q in c["name"].lower() or q in c["state"].lower()]
        return {"cities": matches[:limit]}

    @api.get("/cities/reverse-geocode")
    async def reverse_geocode(lat: float, lng: float, user: dict = Depends(get_current_user)):
        if not _cities:
            raise HTTPException(500, "City dataset not loaded")
        best = min(_cities, key=lambda c: _haversine(lat, lng, c["lat"], c["lng"]))
        dist = _haversine(lat, lng, best["lat"], best["lng"])
        return {"city": best, "distance_km": round(dist, 2)}

    # ---------- User preferences (Items 3 + 10) ----------
    @api.get("/user/preferences")
    async def get_prefs(user: dict = Depends(get_current_user)):
        return {
            "preferred_city": user.get("preferred_city"),
            "appearance_theme": user.get("appearance_theme", "dark"),
            "appearance_font": user.get("appearance_font", "Manrope"),
            "permissions": _effective_perms(user),
            "assigned_vehicle_ids": user.get("assigned_vehicle_ids") or [],
        }

    @api.patch("/user/preferences")
    async def patch_prefs(data: UserPrefsIn, user: dict = Depends(get_current_user)):
        upd: dict = {}
        if data.preferred_city is not None:
            city = _find_city(data.preferred_city)
            if data.preferred_city and not city:
                raise HTTPException(400, f"Unknown city: {data.preferred_city}")
            upd["preferred_city"] = city["name"] if city else None
        if data.appearance_theme is not None:
            upd["appearance_theme"] = data.appearance_theme
        if data.appearance_font is not None:
            upd["appearance_font"] = data.appearance_font
        if not upd:
            return {"ok": True, "updated": {}}
        upd["updated_at"] = _iso_now()
        await db.users.update_one({"id": user["id"]}, {"$set": upd})
        return {"ok": True, "updated": upd}

    # ---------- Member permissions (Item 8) ----------
    @api.get("/members/permissions")
    async def list_perm_catalog(user: dict = Depends(get_current_user)):
        return {
            "permissions": PERMISSIONS,
            "defaults_by_role": DEFAULT_PERMS_BY_ROLE,
        }

    @api.patch("/members/{member_id}/permissions")
    async def set_member_perms(member_id: str, data: MemberPermsIn, admin: dict = Depends(require_admin)):
        # Ensure the target user is in the same account
        target = await db.users.find_one(scope(admin, {"id": member_id}))
        if not target:
            raise HTTPException(404, "Member not found")
        # Reject unknown permission keys (Item 8: don't silently drop)
        unknown = [p for p in data.permissions if p not in PERMISSIONS]
        if unknown:
            raise HTTPException(422, f"Unknown permissions: {', '.join(unknown)}")
        cleaned = list(dict.fromkeys(data.permissions))  # de-dupe, preserve order
        upd: dict = {"permissions": cleaned, "updated_at": _iso_now()}
        if data.assigned_vehicle_ids is not None:
            upd["assigned_vehicle_ids"] = [str(v) for v in data.assigned_vehicle_ids]
        await db.users.update_one({"id": member_id}, {"$set": upd})
        return {"ok": True}

    # ---------- Fuel rate lookup (Item 4) ----------
    @api.get("/rates/fuel")
    async def rates_fuel(city: str = "", user: dict = Depends(get_current_user)):
        c = _find_city(city or user.get("preferred_city") or "Ahmedabad")
        if not c:
            raise HTTPException(400, f"Unknown city: {city}")

        # Resolve the *base* rates for this city (global scraped -> legacy scraped -> {})
        base_rates: Dict[str, Any] = {}
        base_source: Optional[str] = None
        base_effective_date: Optional[str] = None
        base_estimated = True

        globalr = await db.city_fuel_prices.find_one(
            {"account_id": None, "city": c["name"]}, {"_id": 0}
        )
        if globalr and globalr.get("rates"):
            base_rates = dict(globalr["rates"])
            base_source = globalr.get("source") or "goodreturns.in"
            base_effective_date = globalr.get("effective_date") or globalr.get("updated_at")
            base_estimated = bool(globalr.get("estimated", False))
        else:
            fp = await db.settings.find_one({"key": "fuel_prices"}, {"_id": 0}) or {}
            stored_city = (fp.get("city") or "").strip()
            rates = fp.get("value") or {}
            same_city = stored_city.lower() == c["name"].lower() if stored_city else False
            if same_city and rates:
                base_rates = dict(rates)
                base_source = "goodreturns.in"
                base_effective_date = fp.get("updated_at")
                base_estimated = False
            elif rates:
                # Legacy doc is for a different city — still expose it but flag as estimated
                base_rates = dict(rates)
                base_source = f"goodreturns.in (fallback: {stored_city or 'default'})"
                base_effective_date = fp.get("updated_at")
                base_estimated = True

        # 1. Tenant-specific custom rate for this city layers ON TOP of the
        # base rates (partial overrides must not zero-out the other fuels).
        # Super admins have no account_id -> scope() returns {} -> avoid
        # matching the global doc as an "override".
        override = None
        if user.get("account_id"):
            override = await db.city_fuel_prices.find_one(
                {**scope(user), "city": c["name"]}, {"_id": 0}
            )
        if override:
            merged = dict(base_rates)
            for k, v in (override.get("rates") or {}).items():
                if v is not None:
                    merged[k] = v
            return {
                "city": c["name"],
                "rates": merged,
                "source": override.get("source") or "manual",
                "effective_date": override.get("effective_date") or override.get("updated_at"),
                "estimated": bool(override.get("estimated", False)) and base_estimated,
                "custom": True,
                "cng_operator": c.get("cng_op"),
            }

        return {
            "city": c["name"],
            "rates": base_rates,
            "source": base_source,
            "effective_date": base_effective_date,
            "estimated": base_estimated or not base_rates,
            "custom": False,
            "cng_operator": c.get("cng_op"),
        }

    # ---------- Fuel rate manual override / reset (Item 2 v3) ----------
    @api.put("/rates/fuel/override")
    async def override_fuel_rate(data: FuelRateOverrideIn, admin: dict = Depends(require_admin)):
        c = _find_city(data.city)
        if not c:
            raise HTTPException(400, f"Unknown city: {data.city}")
        # Merge partial overrides on top of any existing tenant override so
        # missing keys don't silently zero-out the other fuels.
        existing = await db.city_fuel_prices.find_one(
            {**scope(admin), "city": c["name"]}, {"_id": 0}
        ) or {}
        rates: Dict[str, float] = dict(existing.get("rates") or {})
        for k, v in {"Petrol": data.petrol, "Diesel": data.diesel, "CNG": data.cng}.items():
            if v is not None:
                rates[k] = float(v)
        if not rates:
            raise HTTPException(400, "Provide at least one rate to override")
        doc = {
            **scope(admin),
            "city": c["name"],
            "rates": rates,
            "source": "manual",
            "effective_date": _iso_now(),
            "custom": True,
            "estimated": False,
        }
        await db.city_fuel_prices.update_one(
            {**scope(admin), "city": c["name"]},
            {"$set": doc},
            upsert=True,
        )
        return {"ok": True, "rates": rates}

    @api.delete("/rates/fuel/override")
    async def reset_fuel_rate(city: str, admin: dict = Depends(require_admin)):
        c = _find_city(city)
        if not c:
            raise HTTPException(400, f"Unknown city: {city}")
        await db.city_fuel_prices.delete_one({**scope(admin), "city": c["name"]})
        return {"ok": True}

    # ---------- EV rate lookup (Item 5) ----------
    @api.get("/rates/ev-home")
    async def rates_ev_home(city: str = "", user: dict = Depends(get_current_user)):
        c = _find_city(city or user.get("preferred_city") or "Ahmedabad")
        if not c:
            raise HTTPException(400, f"Unknown city: {city}")
        discom = c.get("discom")
        override = await db.city_ev_home_rates.find_one({"city": c["name"]}, {"_id": 0})
        if override:
            return {
                "city": c["name"],
                "discom": override.get("discom") or discom,
                "kwh_rate": override.get("kwh_rate"),
                "source": override.get("source") or "operator-provided",
                "effective_date": override.get("effective_date"),
                "estimated": bool(override.get("estimated", False)),
            }
        rate = (_ev_home_rates.get("rates") or {}).get(discom)
        meta = _ev_home_rates.get("_meta", {})
        return {
            "city": c["name"],
            "discom": discom,
            "kwh_rate": rate,
            "source": meta.get("source"),
            "effective_date": meta.get("effective_date"),
            "estimated": rate is None,
        }

    @api.get("/rates/ev-public")
    async def rates_ev_public(operator: Optional[str] = None, user: dict = Depends(get_current_user)):
        meta = _ev_public_rates.get("_meta", {})
        ops = _ev_public_rates.get("operators", [])
        if operator:
            key = operator.strip().lower()
            match = next(
                (o for o in ops if o["key"] == key or o["name"].lower() == key),
                None,
            )
            if not match:
                raise HTTPException(404, "Operator not found")
            return {"operator": match, "source": meta.get("source"), "effective_date": meta.get("effective_date")}
        return {
            "operators": ops,
            "source": meta.get("source"),
            "effective_date": meta.get("effective_date"),
        }

    # ---------- Vehicle price estimator (Item 14) ----------
    def _lookup_price(make: str, model: str, fuel: Optional[str]) -> Optional[dict]:
        make_l = make.strip().lower()
        model_l = model.strip().lower()
        fuel_l = (fuel or "").strip().lower()
        pool: List[dict] = (_vehicle_prices.get("vehicles") or []) + (_vehicle_prices.get("two_wheelers") or [])
        for row in pool:
            if row["make"].lower() == make_l and row["model"].lower() == model_l:
                if not fuel_l or row["fuel"].lower() == fuel_l:
                    return row
        # If fuel didn't match, return any make+model match
        for row in pool:
            if row["make"].lower() == make_l and row["model"].lower() == model_l:
                return row
        return None

    def _on_road_uplift(price: float) -> float:
        uplift = _vehicle_prices.get("_meta", {}).get("on_road_uplift", {})
        if price < 1_000_000:
            pct = uplift.get("lt_10L", 0.12)
        elif price < 2_000_000:
            pct = uplift.get("10L_20L", 0.18)
        else:
            pct = uplift.get("gt_20L", 0.22)
        return pct

    @api.post("/vehicles/price-estimate")
    async def price_estimate(data: PriceEstimateIn, user: dict = Depends(get_current_user)):
        row = _lookup_price(data.make, data.model, data.fuel)
        if not row:
            return {
                "estimated": True,
                "ex_showroom": None,
                "on_road": None,
                "source": None,
                "note": "Model not found in our price catalog. Please enter manually.",
            }
        current_price = float(row["price"])
        uplift = _on_road_uplift(current_price)
        est_on_road_now = current_price * (1 + uplift)

        # Depreciate to purchase date
        est_ex_showroom = current_price
        years_ago = 0.0
        if data.purchase_date:
            try:
                pd = datetime.fromisoformat(data.purchase_date.replace("Z", "+00:00"))
                delta = datetime.now(timezone.utc) - pd.replace(tzinfo=pd.tzinfo or timezone.utc)
                years_ago = max(0.0, delta.days / 365.25)
            except Exception:
                years_ago = 0.0
        dep_rate = float(data.depreciation_pct_annual or 15.0) / 100.0
        # Reverse-compound the current price to arrive at the "as-new" price
        # of that model when it was purchased.  Cap at reasonable bounds.
        factor = max(0.20, (1 - dep_rate) ** min(20.0, years_ago))
        est_ex_showroom_then = est_ex_showroom * factor
        est_on_road_then = est_ex_showroom_then * (1 + uplift)

        meta = _vehicle_prices.get("_meta", {})
        return {
            "estimated": True,
            "match": {"make": row["make"], "model": row["model"], "fuel": row["fuel"]},
            "current_ex_showroom": round(current_price, -2),
            "current_on_road_est": round(est_on_road_now, -2),
            "ex_showroom_at_purchase": round(est_ex_showroom_then, -2),
            "on_road_at_purchase": round(est_on_road_then, -2),
            "years_owned": round(years_ago, 2),
            "depreciation_pct_annual": data.depreciation_pct_annual,
            "purchase_city": data.purchase_city,
            "source": meta.get("source"),
            "effective_date": meta.get("effective_date"),
            "note": "Estimate only. Upload the purchase invoice to record the confirmed value.",
        }

    # ---------- Vehicle profile completeness (Item 15) ----------
    @api.get("/vehicles/{vid}/completeness")
    async def vehicle_completeness(vid: str, user: dict = Depends(get_current_user)):
        v = await db.vehicles.find_one(scope(user, {"id": vid}), {"_id": 0})
        if not v:
            raise HTTPException(404, "Vehicle not found")
        fields = [
            ("make",              "make",              "Improves AI accuracy"),
            ("model",             "model",             "Improves TCO estimate"),
            ("variant",           "variant",           "Improves purchase-price estimate"),
            ("registration_date", "registration_date", "Enables age-based insights"),
            ("purchase_date",     "purchase_date",     "Required for TCO"),
            ("purchase_price",    "purchase_price",    "Required for TCO"),
            ("insurance_annual",  "insurance_annual",  "Improves TCO"),
            ("service_interval_km", "service_interval_km", "Improves maintenance predictions"),
            ("home_city",         "home_city",         "Improves rate suggestions"),
            ("battery_capacity_kwh", "battery_capacity_kwh", "Required for EV km/kWh"),
        ]
        # Only require battery capacity for EV/PHEV
        pt = (v.get("powertrain") or v.get("fuel_type") or "").lower()
        is_electric = pt in ("electric", "phev")
        active = [f for f in fields if f[0] != "battery_capacity_kwh" or is_electric]
        filled = 0
        missing: List[dict] = []
        for key, label, benefit in active:
            val = v.get(key)
            if val is None or val == "" or val == 0:
                missing.append({"key": key, "label": label, "why": benefit})
            else:
                filled += 1
        pct = round(filled * 100.0 / max(1, len(active)))
        return {"vehicle_id": vid, "completeness_pct": pct, "filled": filled, "total": len(active), "missing": missing}

    # ---------- Voice ask (Item 9) ----------
    @api.post("/ai/ask-voice")
    async def ai_ask_voice(data: VoiceAskIn, user: dict = Depends(get_current_user)):
        """
        Transcribe an audio recording via Gemini (Emergent LLM key), then feed
        the transcript to the existing /ai/ask flow. Falls back gracefully if
        Gemini is not reachable.
        """
        if not data.audio_b64:
            raise HTTPException(400, "audio_b64 is required")

        # Transcribe via Emergent LLM key -> Gemini audio input
        transcript = await _transcribe_audio_gemini(data.audio_b64, data.mime_type or "audio/webm")
        if not transcript:
            raise HTTPException(502, "Could not transcribe audio. Please try again or type your question.")

        # Reuse the existing ask flow when available
        if ask_rayfuel_fn is not None:
            answer_payload = await ask_rayfuel_fn(question=transcript, vehicle_id=data.vehicle_id, user=user)
            answer_payload["transcript"] = transcript
            return answer_payload
        # Should not happen — server.py wires this in.
        return {"transcript": transcript, "answer": "AI ask handler is not wired."}

    # ---------- Suggested question chips (Item 9) ----------
    @api.get("/ai/suggested-questions")
    async def suggested_questions(user: dict = Depends(get_current_user)):
        has_veh = await db.vehicles.count_documents(scope(user)) > 0
        has_ref = await db.refuels.count_documents(scope(user)) > 0
        has_srv = await db.service_bills.count_documents(scope(user)) > 0
        has_ev  = await db.charging_sessions.count_documents(scope(user)) > 0
        year_now = datetime.now(timezone.utc).year
        base: List[str] = []
        if has_ref or has_ev:
            base.append("How much did I spend this month?")
            base.append("How has my mileage changed?")
        if has_veh:
            base.append("Why did my Health Score change?")
            base.append("Which vehicle costs me the most?")
            base.append("When is my next service?")
        if has_srv:
            base.append("Any repeated repairs?")
            base.append("Show my highest repair expenses.")
            base.append("Any early component wear?")
        if has_ref and datetime.now(timezone.utc).month >= 3:
            base.append(f"Compare this year vs {year_now - 1}")
        if not base:
            base = ["Add a vehicle to unlock personalised insights."]
        return {"questions": base[:9]}

    # ---------- Roll-up dashboard (Item 1) ----------
    @api.get("/dashboard/roll-up")
    async def dashboard_roll_up(vehicle_id: Optional[str] = None, user: dict = Depends(get_current_user)):
        """Single denormalised payload that powers the redesigned Home page."""
        base_flt = scope(user)
        veh_flt = dict(base_flt)
        if vehicle_id:
            veh_flt["id"] = vehicle_id
        vehicles = await db.vehicles.find(veh_flt, {"_id": 0}).to_list(500)
        # Driver users only see their assigned vehicles
        if not user.get("is_admin") and user.get("assigned_vehicle_ids"):
            allowed = set(user["assigned_vehicle_ids"])
            vehicles = [v for v in vehicles if v["id"] in allowed]

        # Current month window (UTC)
        now = datetime.now(timezone.utc)
        month_start = datetime(now.year, now.month, 1, tzinfo=timezone.utc).isoformat()

        # Real collection fields (see server.py + iter_17 report):
        #   refuels          -> refuelled_at, amount
        #   charging_sessions-> session_at,   cost
        #   service_bills    -> date,         total_amount, bill_type
        #   service_logs     -> date,         total_amount, kind=routine|repair
        r_flt = {**base_flt, "refuelled_at": {"$gte": month_start}}
        c_flt = {**base_flt, "session_at":   {"$gte": month_start}}
        sb_flt = {**base_flt, "date":        {"$gte": month_start}}
        sl_flt = {**base_flt, "date":        {"$gte": month_start}}
        if vehicle_id:
            r_flt["vehicle_id"] = vehicle_id
            c_flt["vehicle_id"] = vehicle_id
            sb_flt["vehicle_id"] = vehicle_id
            sl_flt["vehicle_id"] = vehicle_id

        refuel_docs = await db.refuels.find(r_flt, {"_id": 0}).to_list(2000)
        charge_docs = await db.charging_sessions.find(c_flt, {"_id": 0}).to_list(2000)
        bill_docs   = await db.service_bills.find(sb_flt, {"_id": 0}).to_list(2000)
        log_docs    = await db.service_logs.find(sl_flt, {"_id": 0}).to_list(2000)

        fuel_spend   = sum(float(r.get("amount") or 0) for r in refuel_docs)
        charge_spend = sum(float(c.get("cost") or c.get("amount") or 0) for c in charge_docs)

        def _amt(d):
            return float(d.get("total_amount") or d.get("total") or 0)

        # Distinguish routine service vs repair based on the `kind`/`bill_type` marker
        def _is_repair(d):
            k = (d.get("kind") or d.get("bill_type") or "").lower()
            return k == "repair" or k == "breakdown"

        repair_spend = 0.0
        maintenance_spend = 0.0
        for d in bill_docs + log_docs:
            amt = _amt(d)
            if _is_repair(d):
                repair_spend += amt
            else:
                maintenance_spend += amt

        total_spend = fuel_spend + charge_spend + maintenance_spend + repair_spend

        # Aggregate km + cost per km across all listed vehicles (month)
        month_km = 0.0
        for r in refuel_docs:
            month_km += float(r.get("km_since_last") or 0)
        cost_per_km = round(total_spend / month_km, 2) if month_km > 0 else None

        # Latest timeline events (across all types) — 10 most recent
        events: List[dict] = []
        for r in refuel_docs[-25:]:
            events.append({
                "kind": "fuel", "amount": float(r.get("amount") or 0),
                "vehicle_id": r.get("vehicle_id"), "at": r.get("refuelled_at"),
                "note": r.get("station") or r.get("fuel_type") or "Refuel",
            })
        for c in charge_docs[-25:]:
            events.append({
                "kind": "charge", "amount": float(c.get("cost") or c.get("amount") or 0),
                "vehicle_id": c.get("vehicle_id"), "at": c.get("session_at"),
                "note": c.get("provider") or c.get("location") or "Charging",
            })
        for b in bill_docs[-25:]:
            events.append({
                "kind": "repair" if _is_repair(b) else "service",
                "amount": _amt(b),
                "vehicle_id": b.get("vehicle_id"), "at": b.get("date"),
                "note": b.get("vendor") or b.get("workshop") or "Service bill",
            })
        for s in log_docs[-25:]:
            events.append({
                "kind": "repair" if _is_repair(s) else "service",
                "amount": _amt(s),
                "vehicle_id": s.get("vehicle_id"), "at": s.get("date"),
                "note": s.get("title") or s.get("workshop") or ("Repair" if _is_repair(s) else "Service"),
            })
        events.sort(key=lambda e: e.get("at") or "", reverse=True)
        events = events[:10]

        # Locate next service due — nearest vehicle by service_interval_km
        next_service = None
        for v in vehicles:
            latest_ref = await db.refuels.find_one(
                scope(user, {"vehicle_id": v["id"]}),
                sort=[("refuelled_at", -1)],
            )
            latest_srv = await db.service_logs.find_one(
                scope(user, {"vehicle_id": v["id"], "kind": {"$in": ["routine", "service"]}}),
                sort=[("date", -1)],
            )
            last_km = float((latest_srv or {}).get("odometer") or 0)
            current_km = float((latest_ref or {}).get("odometer") or v.get("initial_odometer") or 0)
            interval = float(v.get("service_interval_km") or 10000)
            if interval <= 0:
                continue
            due_at_km = (last_km or current_km) + interval
            km_left = due_at_km - current_km
            candidate = {
                "vehicle_id": v["id"],
                "vehicle_number": v.get("number"),
                "vehicle_name": v.get("name"),
                "due_at_km": due_at_km,
                "current_km": current_km,
                "km_left": round(km_left, 0),
                "overdue": km_left < 0,
            }
            if next_service is None or km_left < next_service["km_left"]:
                next_service = candidate

        # AI alerts pull-through: use insights collection if present
        alerts = await db.ai_alerts.find(scope(user), {"_id": 0}).sort([("created_at", -1)]).to_list(5)

        return {
            "period": {"start": month_start, "end": _iso_now()},
            "vehicle_count": len(vehicles),
            "month_spend": {
                "total": round(total_spend, 2),
                "fuel": round(fuel_spend, 2),
                "charging": round(charge_spend, 2),
                "service": round(maintenance_spend, 2),
                "repair": round(repair_spend, 2),
            },
            "month_km": round(month_km, 0),
            "cost_per_km": cost_per_km,
            "recent_events": events,
            "next_service": next_service,
            "ai_alerts": alerts,
            "permissions": _effective_perms(user),
        }

    # ---------- OCR helper for bill-upload → review ----------
    @api.post("/service-bills/scan")
    async def scan_service_bill(image: UploadFile = File(...), user: dict = Depends(get_current_user)):
        if not has_perm(user, "upload_invoice"):
            raise HTTPException(403, "You are not permitted to upload invoices")
        data = await image.read()
        b64 = base64.b64encode(data).decode("ascii")
        parsed = await _run_service_bill_ocr(b64, image.content_type or "image/jpeg")
        return {"parsed": parsed, "estimated": True, "source": "gemini-3-flash"}


# ---------- Gemini audio transcription helper (private) ----------
async def _transcribe_audio_gemini(audio_b64: str, mime_type: str) -> Optional[str]:
    key = os.environ.get("EMERGENT_LLM_KEY") or ""
    if not key:
        return None
    # Fallback path: talk directly to Google Gemini if a GOOGLE_API_KEY is set.
    # The Emergent LLM key handles multimodal (audio+text) with Gemini Flash.
    try:
        from emergentintegrations.llm.chat import LlmChat, UserMessage, FileContentWithMimeType
    except Exception:
        return None

    # Write audio bytes to a temp file (emergentintegrations requires a path)
    audio_bytes = base64.b64decode(audio_b64)
    tmp_path = f"/tmp/rayfuel_voice_{uuid.uuid4().hex}"
    ext = ".webm" if "webm" in mime_type else ".m4a" if "m4a" in mime_type else ".wav"
    tmp_path += ext
    with open(tmp_path, "wb") as f:
        f.write(audio_bytes)

    try:
        chat = LlmChat(api_key=key, session_id=str(uuid.uuid4()), system_message=(
            "You are a transcription engine. Return ONLY the verbatim spoken text "
            "from the audio, without any commentary. If unintelligible, return an "
            "empty string."
        ))
        chat.with_model("gemini", "gemini-3-flash-preview")
        content = FileContentWithMimeType(file_path=tmp_path, mime_type=mime_type)
        resp = await chat.send_message(UserMessage(text="Transcribe this recording:", file_contents=[content]))
        text = (str(resp).strip() if resp is not None else "")
        return text[:2000] if text else None
    except Exception:
        return None
    finally:
        try:
            os.remove(tmp_path)
        except Exception:
            pass


# ---------- Service bill OCR helper (private) ----------
async def _run_service_bill_ocr(image_b64: str, mime_type: str) -> dict:
    """Parse a service/repair invoice into structured fields.

    Includes a strict "no invoice found" escape hatch so a blank/plain image
    does not become a fabricated financial record.
    """
    key = os.environ.get("EMERGENT_LLM_KEY") or ""
    if not key:
        return {}
    try:
        from emergentintegrations.llm.chat import LlmChat, UserMessage, ImageContent
    except Exception:
        return {}
    prompt = (
        "You will be shown an image. First decide: is this actually a photograph "
        "of a legible vehicle-service or repair invoice/receipt? If NOT (blank, "
        "unrelated photo, illegible, hand scribble, screenshot of a different app), "
        "return EXACTLY this JSON and nothing else: "
        '{"is_invoice": false}. '
        "If YES, extract these fields as strict JSON: "
        '{"is_invoice": true, "vendor_name", "vendor_address", "invoice_number", '
        '"billed_at" (ISO date), "vehicle_number", "odometer_km", '
        '"subtotal", "tax", "total", '
        '"line_items": [{"description", "quantity", "unit_price", "total"}], '
        '"labour_total", "parts_total", "warranty_months", '
        '"next_service_due_km", "notes"}. '
        "Use null for any field you cannot read from the image. "
        "Do NOT guess or fabricate numbers or vendor names. "
        "Return ONLY the JSON object."
    )
    try:
        chat = LlmChat(api_key=key, session_id=str(uuid.uuid4()), system_message=(
            "You are a strict JSON extractor. When the input image is not a "
            "legible service invoice you must return only "
            '{"is_invoice": false}. Never invent data.'
        ))
        chat.with_model("gemini", "gemini-3-flash-preview")
        img = ImageContent(image_base64=image_b64)
        resp = await chat.send_message(UserMessage(text=prompt, file_contents=[img]))
        raw = str(resp)
        m = re.search(r"\{[\s\S]*\}", raw)
        if not m:
            return {}
        parsed = json.loads(m.group(0))
        # Reject the payload if the model says it isn't an invoice, or if none
        # of the anchor fields (vendor + total) are present.
        if parsed.get("is_invoice") is False:
            return {}
        if not (parsed.get("vendor_name") or parsed.get("total") or parsed.get("line_items")):
            return {}
        parsed.pop("is_invoice", None)
        return parsed
    except Exception:
        return {}
