from fastapi import FastAPI, APIRouter, HTTPException, Depends, Request, UploadFile, File, Body
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from dotenv import load_dotenv
from starlette.middleware.cors import CORSMiddleware
from motor.motor_asyncio import AsyncIOMotorClient
from pathlib import Path

ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / ".env")

import asyncio
import os
import uuid
import base64
import json
import logging
import re
import mimetypes
from datetime import datetime, timezone, timedelta
from typing import List, Optional, Literal

import requests
import bcrypt
import jwt as pyjwt
from pydantic import BaseModel, Field, EmailStr

# ---------- DB ----------
mongo_url = os.environ["MONGO_URL"]
client = AsyncIOMotorClient(mongo_url)
db = client[os.environ["DB_NAME"]]

JWT_SECRET = os.environ["JWT_SECRET"]
JWT_ALGO = "HS256"
JWT_TTL_HOURS = 24 * 7

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("fueltrack")

# ---------- Object Storage (Emergent | Local | S3) ----------
STORAGE_URL = "https://integrations.emergentagent.com/objstore/api/v1/storage"
EMERGENT_KEY = os.environ.get("EMERGENT_LLM_KEY", "")
APP_NAME = "fueltrack"
_storage_key: Optional[str] = None

# STORAGE_BACKEND: "emergent" (default) | "local" | "s3"
STORAGE_BACKEND = os.environ.get("STORAGE_BACKEND", "emergent").strip().lower()
LOCAL_STORAGE_DIR = os.environ.get("LOCAL_STORAGE_DIR", "/app/backend/uploads").strip()

# S3-compatible (works with AWS S3, MinIO, Cloudflare R2, DO Spaces, etc.)
S3_ENDPOINT = os.environ.get("S3_ENDPOINT", "").strip()  # e.g. https://s3.amazonaws.com
S3_REGION = os.environ.get("S3_REGION", "us-east-1").strip()
S3_BUCKET = os.environ.get("S3_BUCKET", "").strip()
S3_ACCESS_KEY = os.environ.get("S3_ACCESS_KEY", "").strip()
S3_SECRET_KEY = os.environ.get("S3_SECRET_KEY", "").strip()

_s3_client = None


def _get_s3_client():
    global _s3_client
    if _s3_client is not None:
        return _s3_client
    try:
        import boto3
        from botocore.client import Config as BotoConfig
        _s3_client = boto3.client(
            "s3",
            endpoint_url=S3_ENDPOINT or None,
            region_name=S3_REGION,
            aws_access_key_id=S3_ACCESS_KEY or None,
            aws_secret_access_key=S3_SECRET_KEY or None,
            config=BotoConfig(signature_version="s3v4"),
        )
        return _s3_client
    except Exception as e:
        logger.warning("S3 client init failed: %s", e)
        return None


def init_storage() -> Optional[str]:
    """Legacy Emergent storage-key bootstrap. Only used when STORAGE_BACKEND=emergent."""
    global _storage_key
    if _storage_key:
        return _storage_key
    if not EMERGENT_KEY:
        return None
    try:
        r = requests.post(f"{STORAGE_URL}/init", json={"emergent_key": EMERGENT_KEY}, timeout=30)
        r.raise_for_status()
        _storage_key = r.json().get("storage_key")
        return _storage_key
    except Exception as e:
        logger.warning("Storage init failed: %s", e)
        return None


def _effective_backend() -> str:
    """Pick the effective backend at call time. If STORAGE_BACKEND=emergent
    but Emergent is unreachable (no key), silently fall back to local disk
    so self-hosted deployments never see a 503."""
    if STORAGE_BACKEND == "local":
        return "local"
    if STORAGE_BACKEND == "s3":
        return "s3"
    # emergent (default) — auto-degrade to local when key/API unavailable
    if not EMERGENT_KEY:
        return "local"
    if init_storage() is None:
        return "local"
    return "emergent"


def put_object(path: str, data: bytes, content_type: str) -> dict:
    backend = _effective_backend()
    if backend == "local":
        return _put_local(path, data, content_type)
    if backend == "s3":
        return _put_s3(path, data, content_type)
    try:
        return _put_emergent(path, data, content_type)
    except HTTPException:
        # Emergent unavailable at runtime — fall back to local so uploads keep working
        logger.warning("Emergent storage unavailable, falling back to local disk for %s", path)
        return _put_local(path, data, content_type)


def get_object(path: str) -> tuple:
    backend = _effective_backend()
    if backend == "local":
        return _get_local(path)
    if backend == "s3":
        return _get_s3(path)
    try:
        return _get_emergent(path)
    except HTTPException:
        # Try local disk in case object was written there during a fallback
        try:
            return _get_local(path)
        except HTTPException:
            raise


# --- Local filesystem backend ---
def _safe_local_path(path: str) -> Path:
    # Prevent directory traversal
    clean = os.path.normpath("/" + path).lstrip("/")
    if ".." in clean.split(os.sep):
        raise HTTPException(400, "Invalid path")
    base = Path(LOCAL_STORAGE_DIR).resolve()
    full = (base / clean).resolve()
    if not str(full).startswith(str(base)):
        raise HTTPException(400, "Invalid path")
    return full


def _put_local(path: str, data: bytes, content_type: str) -> dict:
    full = _safe_local_path(path)
    full.parent.mkdir(parents=True, exist_ok=True)
    full.write_bytes(data)
    # Store content-type alongside (sibling .ct file) so we can serve it back
    (full.parent / f".{full.name}.ct").write_text(content_type)
    return {"path": path}


def _get_local(path: str) -> tuple:
    full = _safe_local_path(path)
    if not full.exists():
        raise HTTPException(404, "File not found")
    ct_file = full.parent / f".{full.name}.ct"
    ct = ct_file.read_text().strip() if ct_file.exists() else (mimetypes.guess_type(str(full))[0] or "application/octet-stream")
    return full.read_bytes(), ct


# --- S3-compatible backend ---
def _put_s3(path: str, data: bytes, content_type: str) -> dict:
    s3 = _get_s3_client()
    if not s3 or not S3_BUCKET:
        raise HTTPException(503, "S3 storage not configured")
    s3.put_object(Bucket=S3_BUCKET, Key=path, Body=data, ContentType=content_type)
    return {"path": path}


def _get_s3(path: str) -> tuple:
    s3 = _get_s3_client()
    if not s3 or not S3_BUCKET:
        raise HTTPException(503, "S3 storage not configured")
    try:
        obj = s3.get_object(Bucket=S3_BUCKET, Key=path)
    except Exception as e:
        raise HTTPException(404, f"File not found: {e}")
    return obj["Body"].read(), obj.get("ContentType", "application/octet-stream")


# --- Emergent backend (original) ---
def _put_emergent(path: str, data: bytes, content_type: str) -> dict:
    key = init_storage()
    if not key:
        raise HTTPException(503, "Object storage unavailable")
    r = requests.put(
        f"{STORAGE_URL}/objects/{path}",
        headers={"X-Storage-Key": key, "Content-Type": content_type},
        data=data,
        timeout=120,
    )
    if r.status_code == 403:
        global _storage_key
        _storage_key = None
        key = init_storage()
        r = requests.put(
            f"{STORAGE_URL}/objects/{path}",
            headers={"X-Storage-Key": key, "Content-Type": content_type},
            data=data,
            timeout=120,
        )
    r.raise_for_status()
    return r.json()


def _get_emergent(path: str) -> tuple:
    key = init_storage()
    if not key:
        raise HTTPException(503, "Object storage unavailable")
    r = requests.get(f"{STORAGE_URL}/objects/{path}", headers={"X-Storage-Key": key}, timeout=60)
    if r.status_code == 403:
        global _storage_key
        _storage_key = None
        key = init_storage()
        r = requests.get(f"{STORAGE_URL}/objects/{path}", headers={"X-Storage-Key": key}, timeout=60)
    r.raise_for_status()
    return r.content, r.headers.get("Content-Type", "application/octet-stream")

# ---------- App ----------
app = FastAPI(title="FuelTrack API")
api = APIRouter(prefix="/api")
bearer_scheme = HTTPBearer(auto_error=False)


# ---------- Utils ----------
def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.isoformat()


def hash_password(pw: str) -> str:
    return bcrypt.hashpw(pw.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_password(pw: str, hashed: str) -> bool:
    return bcrypt.checkpw(pw.encode("utf-8"), hashed.encode("utf-8"))


def create_token(user_id: str, email: str, role: str, account_id: Optional[str] = None) -> str:
    payload = {
        "sub": user_id,
        "email": email,
        "role": role,
        "account_id": account_id,
        "exp": now_utc() + timedelta(hours=JWT_TTL_HOURS),
        "iat": now_utc(),
    }
    return pyjwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGO)


# ---------- Role helpers (Phase 1: 6-role RBAC) ----------
# Roles:
#   super_admin      — platform-wide (no account_id)
#   account_owner    — legacy "admin" — full account control incl. billing + members
#   account_admin    — full account control except billing + destructive ops
#   driver           — logs fuel/charging, submits service requests (legacy "user")
#   viewer           — read-only across account
#   accountant       — read + export + expenses only
ACCOUNT_ADMIN_ROLES = {"account_owner", "account_admin"}
ACCOUNT_STAFF_ROLES = {"account_owner", "account_admin", "driver", "viewer", "accountant"}


def is_account_admin(user: dict) -> bool:
    return user.get("role") in ACCOUNT_ADMIN_ROLES


def is_super_admin(user: dict) -> bool:
    return user.get("role") == "super_admin"


def account_id_of(user: dict) -> Optional[str]:
    return user.get("account_id")


def scope(user: dict, extra: Optional[dict] = None) -> dict:
    """Return a Mongo filter scoped to the user's tenant. Super admins bypass."""
    base: dict = {}
    if not is_super_admin(user):
        aid = account_id_of(user)
        if aid:
            base["account_id"] = aid
        else:
            # Fail-closed: a non-super user with no account_id must never
            # match any tenant-scoped document.
            base["account_id"] = "__no_tenant__"
    if extra:
        base.update(extra)
    return base


async def get_current_user(
    creds: Optional[HTTPAuthorizationCredentials] = Depends(bearer_scheme),
) -> dict:
    if creds is None:
        raise HTTPException(401, "Not authenticated")
    try:
        payload = pyjwt.decode(creds.credentials, JWT_SECRET, algorithms=[JWT_ALGO])
    except pyjwt.ExpiredSignatureError:
        raise HTTPException(401, "Token expired")
    except pyjwt.InvalidTokenError:
        raise HTTPException(401, "Invalid token")
    if payload.get("mfa_pending"):
        raise HTTPException(401, "MFA verification required")
    user = await db.users.find_one({"id": payload["sub"]})
    if not user:
        raise HTTPException(401, "User not found")
    if user.get("status", "active") != "active":
        raise HTTPException(403, "Account not active")
    user.pop("_id", None)
    user.pop("password_hash", None)
    user.pop("mfa_totp_secret", None)
    if not user.get("account_id"):
        user["account_id"] = payload.get("account_id")
    # Convenience booleans for the frontend
    user["is_admin"] = user.get("role") in ACCOUNT_ADMIN_ROLES or user.get("role") == "super_admin"
    user["is_super_admin"] = user.get("role") == "super_admin"
    # Expose the effective permissions list (Item 8) and profile prefs (Items 3/10)
    try:
        import upgrade as _up  # noqa
        user["permissions"] = _up._effective_perms(user)
    except Exception:
        user["permissions"] = []
    user.setdefault("preferred_city", None)
    user.setdefault("appearance_theme", "dark")
    user.setdefault("appearance_font", "Manrope")
    user.setdefault("assigned_vehicle_ids", user.get("assigned_vehicle_ids") or [])
    return user


async def get_user_from_token(token: str) -> Optional[dict]:
    """Lightweight lookup for query-param auth (used by <img src>)."""
    try:
        payload = pyjwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGO])
    except pyjwt.InvalidTokenError:
        return None
    if payload.get("mfa_pending"):
        return None
    u = await db.users.find_one({"id": payload["sub"]})
    if not u or u.get("status", "active") != "active":
        return None
    u.pop("_id", None)
    u.pop("password_hash", None)
    u.pop("mfa_totp_secret", None)
    if not u.get("account_id"):
        u["account_id"] = payload.get("account_id")
    return u


async def require_admin(user: dict = Depends(get_current_user)) -> dict:
    """Legacy admin gate — now allows account_owner, account_admin, or super_admin."""
    if not (is_account_admin(user) or is_super_admin(user)):
        raise HTTPException(403, "Admin access required")
    return user


async def require_super_admin(user: dict = Depends(get_current_user)) -> dict:
    if not is_super_admin(user):
        raise HTTPException(403, "Super admin access required")
    return user


# ---------- Models ----------
class RegisterIn(BaseModel):
    name: str
    email: EmailStr
    password: str


class LoginIn(BaseModel):
    email: EmailStr
    password: str


class SignupIn(BaseModel):
    account_name: str
    name: str
    email: EmailStr
    password: str
    accept_terms: bool = False
    accept_privacy: bool = False
    marketing_opt_in: bool = False


class VehicleIn(BaseModel):
    number: str
    name: str
    fuel_type: Literal["Petrol", "Diesel", "CNG", "EV", "CNG+Petrol", "Electric", "Hybrid", "PHEV"] = "Petrol"
    powertrain: Literal["Petrol", "Diesel", "CNG", "Hybrid", "PHEV", "Electric"] = "Petrol"
    initial_odometer: float = 0
    service_interval_km: float = 10000
    service_interval_months: int = 6
    # Ownership / TCO inputs (all optional — safe to omit)
    purchase_price: Optional[float] = None
    purchase_date: Optional[str] = None
    insurance_annual: Optional[float] = None
    depreciation_pct_annual: Optional[float] = 15.0
    battery_capacity_kwh: Optional[float] = None  # for EV/PHEV


class VehicleOut(VehicleIn):
    id: str
    created_at: str


class RefuelIn(BaseModel):
    vehicle_id: str
    odometer: float
    litres: float
    rate: float  # price per litre
    amount: float  # total amount
    station: Optional[str] = None
    fuel_type: Optional[str] = None
    refuelled_at: Optional[str] = None  # ISO string; server sets to now() if missing
    notes: Optional[str] = None


class RefuelOut(RefuelIn):
    id: str
    user_id: str
    created_at: str
    km_since_last: Optional[float] = None
    mileage: Optional[float] = None  # km/l on this fillup
    cost_per_km: Optional[float] = None
    receipt_path: Optional[str] = None
    receipt_type: Optional[str] = None


# ---------- Auth Routes ----------
@api.post("/auth/signup")
async def signup(data: SignupIn):
    """Public multi-tenant signup. Creates a new account and an owner user."""
    email = data.email.lower().strip()
    if not data.accept_terms or not data.accept_privacy:
        raise HTTPException(400, "Please accept Terms of Use and Privacy Policy")
    if len(data.password) < 6:
        raise HTTPException(400, "Password must be at least 6 characters")
    if await db.users.find_one({"email": email}):
        raise HTTPException(400, "Email already registered")

    now = iso(now_utc())
    account_id = str(uuid.uuid4())
    user_id = str(uuid.uuid4())

    account_doc = {
        "id": account_id,
        "name": (data.account_name.strip() or f"{data.name.strip()}'s Garage")[:120],
        "owner_user_id": user_id,
        "plan_id": "free",
        "commercial": False,
        "status": "active",
        "billing_email": email,
        "marketing_opt_in": bool(data.marketing_opt_in),
        "legal_accepted_at": now,
        "legal_accepted_terms_version": "v1",
        "legal_accepted_privacy_version": "v1",
        "created_at": now,
        "updated_at": now,
    }
    user_doc = {
        "id": user_id,
        "account_id": account_id,
        "email": email,
        "name": data.name.strip(),
        "role": "account_owner",
        "status": "active",
        "password_hash": hash_password(data.password),
        "created_at": now,
    }
    await db.accounts.insert_one(account_doc)
    await db.users.insert_one(user_doc)

    token = create_token(user_id, email, "account_owner", account_id)
    user_doc.pop("_id", None)
    user_doc.pop("password_hash", None)
    user_doc["is_admin"] = True
    user_doc["is_super_admin"] = False
    account_doc.pop("_id", None)
    return {"token": token, "user": user_doc, "account": account_doc}


@api.post("/auth/register")
async def register(data: RegisterIn):
    """Legacy invite-request flow for the original single-tenant deployment.
    Prefer /auth/signup for new customers. Requests are always attached to
    the Default Account and remain pending until an admin approves."""
    email = data.email.lower().strip()
    if await db.users.find_one({"email": email}):
        raise HTTPException(400, "Email already registered")
    user_id = str(uuid.uuid4())
    doc = {
        "id": user_id,
        "account_id": "default",
        "email": email,
        "name": data.name.strip(),
        "role": "driver",
        "status": "pending",
        "password_hash": hash_password(data.password),
        "created_at": iso(now_utc()),
    }
    await db.users.insert_one(doc)
    doc.pop("_id", None)
    doc.pop("password_hash", None)
    return {
        "token": None,
        "user": doc,
        "message": "Registration received. An admin will approve your account shortly.",
    }


@api.post("/auth/login")
async def login(data: LoginIn):
    email = data.email.lower().strip()
    user = await db.users.find_one({"email": email})
    if not user or not verify_password(data.password, user["password_hash"]):
        raise HTTPException(401, "Invalid email or password")
    status = user.get("status", "active")
    if status == "pending":
        raise HTTPException(403, "Your account is awaiting admin approval.")
    if status == "suspended":
        raise HTTPException(403, "Your account has been suspended. Contact an admin.")
    # If MFA is enabled, mint a short-lived "mfa_pending" token; require /auth/mfa/verify
    if user.get("mfa_enabled") and user.get("mfa_totp_secret"):
        tmp_payload = {
            "sub": user["id"],
            "email": user["email"],
            "role": user["role"],
            "mfa_pending": True,
            "exp": now_utc() + timedelta(minutes=5),
            "iat": now_utc(),
        }
        tmp = pyjwt.encode(tmp_payload, JWT_SECRET, algorithm=JWT_ALGO)
        return {"mfa_required": True, "tmp_token": tmp}
    token = create_token(user["id"], user["email"], user["role"], user.get("account_id"))
    user.pop("_id", None)
    user.pop("password_hash", None)
    user["is_admin"] = user.get("role") in ACCOUNT_ADMIN_ROLES or user.get("role") == "super_admin"
    user["is_super_admin"] = user.get("role") == "super_admin"
    return {"token": token, "user": user}


@api.get("/auth/me")
async def me(user: dict = Depends(get_current_user)):
    return user


@api.post("/auth/logout")
async def logout(user: dict = Depends(get_current_user)):
    return {"ok": True}


class ChangePasswordIn(BaseModel):
    current_password: str
    new_password: str


@api.post("/auth/change-password")
async def change_password(data: ChangePasswordIn, user: dict = Depends(get_current_user)):
    if len(data.new_password) < 6:
        raise HTTPException(400, "Password must be at least 6 characters")
    doc = await db.users.find_one({"id": user["id"]})
    if not doc or not verify_password(data.current_password, doc["password_hash"]):
        raise HTTPException(400, "Current password is incorrect")
    await db.users.update_one({"id": user["id"]}, {"$set": {"password_hash": hash_password(data.new_password)}})
    return {"ok": True}


class ForgotPasswordIn(BaseModel):
    email: EmailStr
    reason: Optional[str] = None


@api.post("/auth/forgot-password")
async def forgot_password(data: ForgotPasswordIn):
    email = data.email.lower().strip()
    user = await db.users.find_one({"email": email})
    # Always return ok to avoid email enumeration, but only insert if user exists
    if user:
        # If there's an active pending request for this email, skip duplicate
        existing = await db.password_resets.find_one({"email": email, "status": "pending"})
        if not existing:
            await db.password_resets.insert_one({
                "id": str(uuid.uuid4()),
                "email": email,
                "user_id": user["id"],
                "account_id": user.get("account_id"),
                "reason": (data.reason or "").strip()[:500] or None,
                "status": "pending",
                "created_at": iso(now_utc()),
            })
    return {"ok": True, "message": "If an account exists, an admin will review your reset request."}


# ---------- Admin User Management ----------
class AdminCreateUserIn(BaseModel):
    name: str
    email: EmailStr
    password: str
    role: Literal["user", "admin", "driver", "account_admin", "viewer", "accountant"] = "driver"
    account_id: Optional[str] = None


class AdminSetPasswordIn(BaseModel):
    new_password: str


def _user_scope(admin: dict, extra: Optional[dict] = None) -> dict:
    """Filter for the users collection scoped to the caller's tenant.
    Super admins see everyone."""
    base: dict = {}
    if not is_super_admin(admin):
        aid = admin.get("account_id")
        base["account_id"] = aid if aid else "__no_tenant__"
    if extra:
        base.update(extra)
    return base


@api.get("/admin/users")
async def list_users(admin: dict = Depends(require_admin)):
    docs = await db.users.find(
        _user_scope(admin), {"_id": 0, "password_hash": 0, "mfa_totp_secret": 0}
    ).sort("created_at", -1).to_list(1000)
    return docs


@api.post("/admin/users")
async def admin_create_user(data: AdminCreateUserIn, admin: dict = Depends(require_admin)):
    email = data.email.lower().strip()
    if await db.users.find_one({"email": email}):
        raise HTTPException(400, "Email already registered")
    if len(data.password) < 6:
        raise HTTPException(400, "Password must be at least 6 characters")
    aid = admin.get("account_id")
    if is_super_admin(admin):
        aid = (data.account_id or "").strip() or None
        if not aid:
            raise HTTPException(400, "account_id is required when creating a user as super_admin")
        if not await db.accounts.find_one({"id": aid}):
            raise HTTPException(400, "Target account does not exist")
    elif not aid:
        raise HTTPException(400, "Admin has no tenant to attach the user to")
    # Normalise legacy roles from the old single-tenant API
    role_in = data.role
    if role_in == "admin":
        role_in = "account_admin"
    elif role_in == "user":
        role_in = "driver"
    user_id = str(uuid.uuid4())
    doc = {
        "id": user_id,
        "account_id": aid,
        "email": email,
        "name": data.name.strip(),
        "role": role_in,
        "status": "active",
        "password_hash": hash_password(data.password),
        "created_at": iso(now_utc()),
    }
    await db.users.insert_one(doc)
    doc.pop("_id", None)
    doc.pop("password_hash", None)
    return doc


@api.post("/admin/users/{uid}/approve")
async def admin_approve_user(uid: str, admin: dict = Depends(require_admin)):
    r = await db.users.update_one(_user_scope(admin, {"id": uid, "status": "pending"}), {"$set": {"status": "active"}})
    if r.matched_count == 0:
        raise HTTPException(404, "Pending user not found")
    return {"ok": True}


@api.post("/admin/users/{uid}/suspend")
async def admin_suspend_user(uid: str, admin: dict = Depends(require_admin)):
    if uid == admin["id"]:
        raise HTTPException(400, "You cannot suspend yourself")
    r = await db.users.update_one(_user_scope(admin, {"id": uid}), {"$set": {"status": "suspended"}})
    if r.matched_count == 0:
        raise HTTPException(404, "User not found")
    return {"ok": True}


@api.post("/admin/users/{uid}/activate")
async def admin_activate_user(uid: str, admin: dict = Depends(require_admin)):
    r = await db.users.update_one(_user_scope(admin, {"id": uid}), {"$set": {"status": "active"}})
    if r.matched_count == 0:
        raise HTTPException(404, "User not found")
    return {"ok": True}


@api.delete("/admin/users/{uid}")
async def admin_delete_user(uid: str, admin: dict = Depends(require_admin)):
    if uid == admin["id"]:
        raise HTTPException(400, "You cannot delete yourself")
    r = await db.users.delete_one(_user_scope(admin, {"id": uid}))
    if r.deleted_count == 0:
        raise HTTPException(404, "User not found")
    return {"ok": True}


@api.post("/admin/users/{uid}/password")
async def admin_set_user_password(uid: str, data: AdminSetPasswordIn, admin: dict = Depends(require_admin)):
    if len(data.new_password) < 6:
        raise HTTPException(400, "Password must be at least 6 characters")
    r = await db.users.update_one(
        _user_scope(admin, {"id": uid}),
        {"$set": {"password_hash": hash_password(data.new_password)}},
    )
    if r.matched_count == 0:
        raise HTTPException(404, "User not found")
    return {"ok": True}


def _reset_scope(admin: dict, extra: Optional[dict] = None) -> dict:
    """password_resets collection is scoped by account_id (added at insert
    time) with a fallback lookup by member emails for legacy rows."""
    base: dict = dict(extra or {})
    if is_super_admin(admin):
        return base
    aid = admin.get("account_id")
    if not aid:
        base["account_id"] = "__no_tenant__"
    else:
        base["account_id"] = aid
    return base


@api.get("/admin/password-resets")
async def list_password_resets(admin: dict = Depends(require_admin)):
    docs = await db.password_resets.find(_reset_scope(admin), {"_id": 0}).sort("created_at", -1).to_list(500)
    return docs


class FulfillResetIn(BaseModel):
    new_password: str


@api.post("/admin/password-resets/{rid}/fulfill")
async def fulfill_password_reset(rid: str, data: FulfillResetIn, admin: dict = Depends(require_admin)):
    if len(data.new_password) < 6:
        raise HTTPException(400, "Password must be at least 6 characters")
    req = await db.password_resets.find_one(_reset_scope(admin, {"id": rid}))
    if not req or req.get("status") != "pending":
        raise HTTPException(404, "Reset request not found or already handled")
    await db.users.update_one(
        _user_scope(admin, {"id": req["user_id"]}),
        {"$set": {"password_hash": hash_password(data.new_password), "status": "active"}},
    )
    await db.password_resets.update_one(_reset_scope(admin, {"id": rid}), {"$set": {"status": "fulfilled", "fulfilled_at": iso(now_utc()), "fulfilled_by": admin["id"]}})
    return {"ok": True}


@api.post("/admin/password-resets/{rid}/dismiss")
async def dismiss_password_reset(rid: str, admin: dict = Depends(require_admin)):
    r = await db.password_resets.update_one(_reset_scope(admin, {"id": rid, "status": "pending"}), {"$set": {"status": "dismissed", "fulfilled_at": iso(now_utc()), "fulfilled_by": admin["id"]}})
    if r.matched_count == 0:
        raise HTTPException(404, "Pending reset not found")
    return {"ok": True}


# ---------- Vehicles (admin can CRUD; users can list) ----------
@api.get("/vehicles", response_model=List[VehicleOut])
async def list_vehicles(user: dict = Depends(get_current_user)):
    docs = await db.vehicles.find(scope(user), {"_id": 0}).sort("created_at", -1).to_list(1000)
    return docs


@api.post("/vehicles", response_model=VehicleOut)
async def create_vehicle(data: VehicleIn, admin: dict = Depends(require_admin)):
    number = data.number.strip().upper()
    aid = admin["account_id"]
    if await db.vehicles.find_one({"number": number, "account_id": aid}):
        raise HTTPException(400, "Vehicle number already exists")
    await _enforce_vehicle_limit(admin)
    doc = data.model_dump()
    doc["number"] = number
    doc["id"] = str(uuid.uuid4())
    doc["account_id"] = aid
    doc["created_at"] = iso(now_utc())
    await db.vehicles.insert_one(doc)
    doc.pop("_id", None)
    return doc


@api.put("/vehicles/{vid}", response_model=VehicleOut)
async def update_vehicle(vid: str, data: VehicleIn, admin: dict = Depends(require_admin)):
    number = data.number.strip().upper()
    aid = admin["account_id"]
    existing = await db.vehicles.find_one(scope(admin, {"id": vid}))
    if not existing:
        raise HTTPException(404, "Vehicle not found")
    dup = await db.vehicles.find_one({"number": number, "account_id": aid, "id": {"$ne": vid}})
    if dup:
        raise HTTPException(400, "Another vehicle already uses this number")
    update = data.model_dump()
    update["number"] = number
    await db.vehicles.update_one(scope(admin, {"id": vid}), {"$set": update})
    doc = await db.vehicles.find_one(scope(admin, {"id": vid}), {"_id": 0})
    return doc


@api.delete("/vehicles/{vid}")
async def delete_vehicle(vid: str, admin: dict = Depends(require_admin)):
    aid = admin["account_id"]
    r = await db.vehicles.delete_one(scope(admin, {"id": vid}))
    if r.deleted_count == 0:
        raise HTTPException(404, "Vehicle not found")
    await db.refuels.delete_many({"vehicle_id": vid, "account_id": aid})
    await db.charging_sessions.delete_many({"vehicle_id": vid, "account_id": aid})
    await db.service_requests.delete_many({"vehicle_id": vid, "account_id": aid})
    await db.service_bills.delete_many({"vehicle_id": vid, "account_id": aid})
    await db.service_logs.delete_many({"vehicle_id": vid, "account_id": aid})
    await db.vehicle_documents.delete_many({"vehicle_id": vid, "account_id": aid})
    return {"ok": True}


# ---------- Fuel Prices (Ahmedabad defaults) ----------
DEFAULT_FUEL_PRICES = {
    "Petrol": 96.63,
    "Diesel": 92.15,
    "CNG": 79.21,
    "EV": 0.0,  # cost per km / not per litre; keep 0 for now
}


def _scrape_price(url: str, city: Optional[str] = None) -> Optional[float]:
    """Scrape a per-litre fuel price for the given city from goodreturns.in.

    Strategy:
      1. Look for a `<td><a ...>{city}</a></td><td>&#x20b9;PRICE</td>` row —
         this is how the state/city tables on these pages are structured, so
         we can pull the right city even from a shared national page (CNG).
      2. Prefer the `<title>` tag — the per-city goodreturns pages always
         include the current price in the title (e.g. "Petrol Price in
         Mumbai, Petrol Rate Today (24th Aug, 2026), Rs. 111.21/Ltr").
      3. Fall back to the first plausible `₹X.YY` value on the page.

    We validate the value is inside a sane band (30-250 INR/litre) so we
    never store an unrelated number (₹10.12 cess, ₹941 LPG, etc.) as a
    real fuel rate. If the requested URL redirects away from the city
    slug (e.g. goodreturns dropping /petrol-price-in-bengaluru.html to
    /petrol-price.html), we abandon so we don't return the national
    ticker's number as this city's price.
    """
    def _plausible(v: float) -> bool:
        return 30.0 <= v <= 250.0

    try:
        r = requests.get(url, headers={"User-Agent": "Mozilla/5.0 FuelTrack"}, timeout=15)
        r.raise_for_status()
        # Detect a redirect away from the requested city slug (goodreturns
        # falls back to the country-wide page when it doesn't recognise
        # a city name — e.g. "Bengaluru" vs "Bangalore").
        if city:
            slug = city.lower().replace(" ", "-")
            requested_looks_city_specific = f"-in-{slug}." in url.lower()
            arrived_at_city = f"-in-{slug}." in r.url.lower()
            if requested_looks_city_specific and not arrived_at_city:
                # Only trust a table-row match here; ignore titles/tickers.
                city_esc = re.escape(city.strip())
                row_pat = re.compile(
                    r'<td[^>]*>\s*<a[^>]*>\s*' + city_esc + r'\s*</a>\s*</td>\s*'
                    r'<td[^>]*>\s*(?:&#x20b9;|₹|Rs\.?\s*)\s*([0-9]{2,3}(?:\.[0-9]{1,2})?)',
                    re.IGNORECASE,
                )
                m = row_pat.search(r.text)
                if m:
                    v = float(m.group(1))
                    if _plausible(v):
                        return v
                return None
        html = r.text
        if city:
            # Table-row extraction — matches both `<a title="City">City</a>` and
            # its href variants (e.g. `/petrol-price-in-delhi-s10.html`).
            city_esc = re.escape(city.strip())
            row_pat = re.compile(
                r'<td[^>]*>\s*<a[^>]*>\s*' + city_esc + r'\s*</a>\s*</td>\s*'
                r'<td[^>]*>\s*(?:&#x20b9;|₹|Rs\.?\s*)\s*([0-9]{2,3}(?:\.[0-9]{1,2})?)',
                re.IGNORECASE,
            )
            m = row_pat.search(html)
            if m:
                v = float(m.group(1))
                if _plausible(v):
                    return v
        # Title-based extraction — reliable when the URL itself is city-specific
        tm = re.search(r'<title[^>]*>([^<]+)</title>', html, re.IGNORECASE)
        if tm:
            title = tm.group(1)
            tval = re.search(r'(?:Rs\.?\s*|₹)\s*([0-9]{2,3}(?:\.[0-9]{1,2})?)', title)
            if tval:
                v = float(tval.group(1))
                if _plausible(v):
                    return v
        # Generic fallback — first plausible ₹XX.YY on the page
        for m in re.finditer(r'(?:&#x20b9;|₹|Rs\.?\s*)\s*([0-9]{2,3}(?:\.[0-9]{1,2})?)', html):
            v = float(m.group(1))
            if _plausible(v):
                return v
    except Exception as e:
        logger.warning("scrape %s failed: %s", url, e)
    return None


# City-name aliases for goodreturns.in slugs (they still use the pre-rename
# names for some cities). Keys are our canonical city names, values are the
# extra slugs we should try on redirect.
_GOODRETURNS_ALIASES = {
    "Bengaluru": ["bangalore"],
    "Gurugram":  ["gurgaon"],
    "Kochi":     ["cochin"],
    "Mumbai":    ["new-mumbai"],
    "Delhi":     ["new-delhi"],
}


def _sync_fuel_prices_sync(city: str = "Ahmedabad") -> dict:
    """Blocking scrape helper — call inside run_in_executor from async code."""
    city_slug = city.lower().replace(" ", "-")
    aliases = [city_slug] + _GOODRETURNS_ALIASES.get(city, [])

    def _urls_for(prefix: str, extra: Optional[str] = None) -> List[str]:
        urls = [f"https://www.goodreturns.in/{prefix}-in-{s}.html" for s in aliases]
        if extra:
            urls.append(extra)
        return urls

    sources = {
        "Petrol": _urls_for("petrol-price"),
        "Diesel": _urls_for("diesel-price"),
        "CNG":    _urls_for("cng-price", extra="https://www.goodreturns.in/cng-price.html"),
    }
    out = {}
    for fuel, urls in sources.items():
        for url in urls:
            p = _scrape_price(url, city=city)
            if p is not None:
                out[fuel] = p
                break
    return out


async def sync_fuel_prices(city: str = "Ahmedabad") -> dict:
    loop = asyncio.get_running_loop()
    scraped = await loop.run_in_executor(None, _sync_fuel_prices_sync, city)
    now = iso(now_utc())
    if not scraped:
        await db.settings.update_one(
            {"key": "fuel_prices"},
            {"$set": {"last_sync_at": now, "last_sync_status": "no data — sources unreachable"}},
            upsert=False,
        )
        return {"ok": False, "prices": {}, "last_sync_at": now, "last_sync_status": "no data"}
    # IMPORTANT: do NOT merge the previous global doc into the response — that
    # caused cross-city carry-over values (e.g. Mumbai CNG bleeding into Delhi)
    # to be persisted as "estimated: false". Only the keys we actually scraped
    # for THIS city are considered fresh.
    await db.settings.update_one(
        {"key": "fuel_prices"},
        {"$set": {
            "key": "fuel_prices",
            "value": scraped,
            "city": city,
            "last_sync_at": now,
            "last_sync_status": f"synced {len(scraped)} of 3",
            "sync_source": "goodreturns.in",
        }},
        upsert=True,
    )
    return {
        "ok": True,
        "prices": scraped,
        "synced": list(scraped.keys()),
        "last_sync_at": now,
        "last_sync_status": f"synced {len(scraped)} of 3",
        "sync_source": "goodreturns.in",
    }


@api.get("/settings/fuel-prices")
async def get_fuel_prices(user: dict = Depends(get_current_user)):
    doc = await db.settings.find_one({"key": "fuel_prices"}, {"_id": 0})
    prices = (doc or {}).get("value") or DEFAULT_FUEL_PRICES
    return {
        "city": (doc or {}).get("city", "Ahmedabad"),
        "prices": prices,
        "updated_at": (doc or {}).get("updated_at"),
        "last_sync_at": (doc or {}).get("last_sync_at"),
        "last_sync_status": (doc or {}).get("last_sync_status"),
        "sync_source": (doc or {}).get("sync_source"),
    }


class FuelPricesIn(BaseModel):
    prices: dict
    city: Optional[str] = "Ahmedabad"


@api.put("/settings/fuel-prices")
async def set_fuel_prices(data: FuelPricesIn, admin: dict = Depends(require_admin)):
    allowed = {"Petrol", "Diesel", "CNG", "EV"}
    clean = {}
    for k, v in (data.prices or {}).items():
        if k not in allowed:
            continue
        try:
            clean[k] = float(v)
        except (TypeError, ValueError):
            continue
    await db.settings.update_one(
        {"key": "fuel_prices"},
        {"$set": {"key": "fuel_prices", "value": clean, "city": data.city or "Ahmedabad", "updated_at": iso(now_utc()), "updated_by": admin["id"]}},
        upsert=True,
    )
    return {"ok": True, "prices": clean}


@api.post("/settings/fuel-prices/sync")
async def sync_fuel_prices_now(admin: dict = Depends(require_admin)):
    doc = await db.settings.find_one({"key": "fuel_prices"})
    city = (doc or {}).get("city", "Ahmedabad")
    return await sync_fuel_prices(city)


@api.post("/super/rates/fuel/sync-cities")
async def sync_top_cities_fuel(sa: dict = Depends(require_super_admin), cities: Optional[List[str]] = Body(default=None)):
    """Refresh the global city_fuel_prices collection for the given (or default) list of cities."""
    default_cities = [
        "Ahmedabad", "Bengaluru", "Chennai", "Delhi", "Gurugram", "Hyderabad",
        "Kolkata", "Mumbai", "Noida", "Pune", "Jaipur", "Surat", "Lucknow",
    ]
    targets = cities or default_cities
    summary: List[dict] = []
    for c in targets:
        try:
            r = await sync_fuel_prices(c)
            rates = r.get("prices") or {}
            filtered = {k: v for k, v in rates.items() if k in ("Petrol", "Diesel", "CNG")}
            if filtered:
                await db.city_fuel_prices.update_one(
                    {"account_id": None, "city": c},
                    {"$set": {
                        "account_id": None,
                        "city": c,
                        "rates": filtered,
                        "source": "goodreturns.in",
                        "effective_date": r.get("last_sync_at"),
                        "updated_at": r.get("last_sync_at"),
                        "estimated": False,
                    }},
                    upsert=True,
                )
                summary.append({"city": c, "ok": True, "rates": filtered})
            else:
                summary.append({"city": c, "ok": False, "reason": "no data"})
        except Exception as e:
            summary.append({"city": c, "ok": False, "reason": str(e)})
    return {"synced": len([x for x in summary if x.get("ok")]), "total": len(summary), "results": summary}


# ---------- Refuels ----------
async def _enrich_refuel(r: dict) -> dict:
    """Attach km_since_last, mileage, cost_per_km using prior refuel of same vehicle."""
    prev = await db.refuels.find_one(
        {
            "vehicle_id": r["vehicle_id"],
            "refuelled_at": {"$lt": r["refuelled_at"]},
        },
        sort=[("refuelled_at", -1)],
    )
    if prev:
        km = r["odometer"] - prev["odometer"]
        r["km_since_last"] = round(km, 2) if km >= 0 else None
        if r.get("litres") and km > 0:
            r["mileage"] = round(km / r["litres"], 2)
        if r.get("amount") and km > 0:
            r["cost_per_km"] = round(r["amount"] / km, 2)
    else:
        # first refuel: try initial_odometer
        veh = await db.vehicles.find_one({"id": r["vehicle_id"]})
        if veh and veh.get("initial_odometer") is not None:
            km = r["odometer"] - veh["initial_odometer"]
            if km > 0:
                r["km_since_last"] = round(km, 2)
                if r.get("litres"):
                    r["mileage"] = round(km / r["litres"], 2)
                if r.get("amount"):
                    r["cost_per_km"] = round(r["amount"] / km, 2)
    return r


@api.post("/refuels", response_model=RefuelOut)
async def create_refuel(data: RefuelIn, user: dict = Depends(get_current_user)):
    aid = user["account_id"]
    veh = await db.vehicles.find_one({"id": data.vehicle_id, "account_id": aid})
    if not veh:
        raise HTTPException(400, "Vehicle not found")
    # Item 6: block pure-EV vehicles from Refuel entry
    pt = (veh.get("powertrain") or veh.get("fuel_type") or "").lower()
    if pt in ("electric", "ev"):
        raise HTTPException(400, "EV vehicles cannot log a refuel — use Add Charging instead")
    # Item 8: driver assigned-vehicle enforcement
    if not user.get("is_admin"):
        assigned = user.get("assigned_vehicle_ids") or []
        if assigned and data.vehicle_id not in assigned:
            raise HTTPException(403, "You are not assigned to this vehicle")
        try:
            import upgrade as _up  # noqa
            if not _up.has_perm(user, "add_fuel"):
                raise HTTPException(403, "You are not permitted to log a refuel")
        except HTTPException:
            raise
        except Exception:
            pass
    when_iso = data.refuelled_at or iso(now_utc())
    doc = data.model_dump()
    doc["refuelled_at"] = when_iso
    doc["id"] = str(uuid.uuid4())
    doc["account_id"] = aid
    doc["user_id"] = user["id"]
    doc["receipt_path"] = None
    doc["created_at"] = iso(now_utc())
    await db.refuels.insert_one(doc)
    doc.pop("_id", None)
    doc = await _enrich_refuel(doc)
    return doc


class RefuelPatch(BaseModel):
    vehicle_id: Optional[str] = None
    odometer: Optional[float] = None
    litres: Optional[float] = None
    rate: Optional[float] = None
    amount: Optional[float] = None
    station: Optional[str] = None
    fuel_type: Optional[str] = None
    refuelled_at: Optional[str] = None
    notes: Optional[str] = None


@api.put("/refuels/{rid}", response_model=RefuelOut)
async def update_refuel(rid: str, data: RefuelPatch, admin: dict = Depends(require_admin)):
    aid = admin["account_id"]
    doc = await db.refuels.find_one(scope(admin, {"id": rid}))
    if not doc:
        raise HTTPException(404, "Refuel not found")
    patch = {k: v for k, v in data.model_dump().items() if v is not None}
    if "vehicle_id" in patch:
        if not await db.vehicles.find_one({"id": patch["vehicle_id"], "account_id": aid}):
            raise HTTPException(400, "Vehicle not found")
    if patch:
        await db.refuels.update_one(scope(admin, {"id": rid}), {"$set": patch})
    doc = await db.refuels.find_one(scope(admin, {"id": rid}), {"_id": 0})
    doc = await _enrich_refuel(doc)
    return doc


@api.get("/refuels", response_model=List[RefuelOut])
async def list_refuels(
    vehicle_id: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    limit: int = 200,
    user: dict = Depends(get_current_user),
):
    q: dict = dict(scope(user))
    if vehicle_id:
        q["vehicle_id"] = vehicle_id
    if date_from or date_to:
        r = {}
        if date_from:
            r["$gte"] = date_from
        if date_to:
            r["$lte"] = date_to + "T23:59:59Z" if len(date_to) == 10 else date_to
        q["refuelled_at"] = r
    docs = (
        await db.refuels.find(q, {"_id": 0})
        .sort("refuelled_at", -1)
        .to_list(limit)
    )
    enriched = [await _enrich_refuel(d) for d in docs]
    return enriched


@api.delete("/refuels/{rid}")
async def delete_refuel(rid: str, user: dict = Depends(get_current_user)):
    doc = await db.refuels.find_one(scope(user, {"id": rid}))
    if not doc:
        raise HTTPException(404, "Refuel not found")
    # Only admin or the refuel's owner can delete
    if not is_account_admin(user) and not is_super_admin(user) and doc.get("user_id") != user["id"]:
        raise HTTPException(403, "Not allowed")
    await db.refuels.delete_one(scope(user, {"id": rid}))
    return {"ok": True}


# ---------- Receipts (object storage) ----------
_ALLOWED_MIME = {"image/jpeg", "image/png", "image/webp"}
_ALLOWED_MIME_DOCS = {"image/jpeg", "image/png", "image/webp", "application/pdf"}
_DOC_EXT = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "application/pdf": "pdf"}


@api.post("/refuels/{rid}/receipt")
async def upload_receipt(rid: str, file: UploadFile = File(...), user: dict = Depends(get_current_user)):
    doc = await db.refuels.find_one(scope(user, {"id": rid}))
    if not doc:
        raise HTTPException(404, "Refuel not found")
    if not is_account_admin(user) and not is_super_admin(user) and doc.get("user_id") != user["id"]:
        raise HTTPException(403, "Not allowed")
    ct = (file.content_type or "").lower()
    if ct not in _ALLOWED_MIME:
        raise HTTPException(400, "Only JPEG, PNG or WEBP images are allowed")
    data = await file.read()
    if len(data) > 8 * 1024 * 1024:
        raise HTTPException(400, "File too large (max 8MB)")
    ext = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}[ct]
    path = f"{APP_NAME}/receipts/{doc.get('user_id') or 'unknown'}/{uuid.uuid4()}.{ext}"
    result = put_object(path, data, ct)
    stored_path = result.get("path", path)
    await db.refuels.update_one(scope(user, {"id": rid}), {"$set": {"receipt_path": stored_path, "receipt_type": ct}})
    return {"ok": True, "receipt_path": stored_path}


@api.delete("/refuels/{rid}/receipt")
async def delete_receipt(rid: str, user: dict = Depends(get_current_user)):
    doc = await db.refuels.find_one(scope(user, {"id": rid}))
    if not doc:
        raise HTTPException(404, "Refuel not found")
    if not is_account_admin(user) and not is_super_admin(user) and doc.get("user_id") != user["id"]:
        raise HTTPException(403, "Not allowed")
    # Soft-delete: just clear the pointer (storage has no delete API)
    await db.refuels.update_one(scope(user, {"id": rid}), {"$set": {"receipt_path": None, "receipt_type": None}})
    return {"ok": True}


from fastapi import Response, Query


@api.get("/files/{path:path}")
async def get_file(
    path: str,
    auth: Optional[str] = Query(None),
    creds: Optional[HTTPAuthorizationCredentials] = Depends(bearer_scheme),
):
    token = None
    if creds is not None:
        token = creds.credentials
    elif auth:
        token = auth
    user = await get_user_from_token(token) if token else None
    if not user:
        raise HTTPException(401, "Not authenticated")
    # Ensure the requested path is referenced by an existing refuel or service bill within tenant
    ref = await db.refuels.find_one(scope(user, {"receipt_path": path}))
    ref_type = None
    if ref:
        ref_type = ref.get("receipt_type")
    else:
        ref = await db.service_bills.find_one(scope(user, {"bill_path": path}))
        if ref:
            ref_type = ref.get("bill_type")
    if not ref:
        doc = await db.vehicle_documents.find_one(scope(user, {"file_path": path}))
        if doc:
            ref = doc
            ref_type = doc.get("file_type")
    if not ref:
        raise HTTPException(404, "File not found")
    if not is_account_admin(user) and not is_super_admin(user) and ref.get("user_id") is not None and ref.get("user_id") != user["id"]:
        raise HTTPException(403, "Not allowed")
    content, content_type = get_object(path)
    return Response(content=content, media_type=ref_type or content_type)


# ---------- OCR ----------
class OcrOut(BaseModel):
    amount: Optional[float] = None
    rate: Optional[float] = None
    litres: Optional[float] = None
    station: Optional[str] = None
    fuel_type: Optional[str] = None
    refuelled_at: Optional[str] = None
    raw: Optional[str] = None


def _extract_json_block(text: str) -> Optional[dict]:
    """Extract the first {...} JSON block from LLM output."""
    if not text:
        return None
    # try fenced code
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    if m:
        try:
            return json.loads(m.group(1))
        except json.JSONDecodeError:
            pass
    # find first balanced-looking {...}
    m = re.search(r"\{.*\}", text, re.DOTALL)
    if m:
        try:
            return json.loads(m.group(0))
        except json.JSONDecodeError:
            pass
    return None


async def _run_vision_ocr(system: str, prompt: str, b64_image: str, session_prefix: str = "ocr", mime_type: str = "image/jpeg") -> str:
    """Run vision OCR using Emergent LLM key first; fall back to direct Google Gemini
    when the Emergent proxy is unavailable or GOOGLE_API_KEY is explicitly configured.
    Returns raw text response from the model.
    """
    emergent_key = os.environ.get("EMERGENT_LLM_KEY", "").strip()
    google_key = os.environ.get("GOOGLE_API_KEY", "").strip() or os.environ.get("GEMINI_API_KEY", "").strip()

    emergent_error: Optional[Exception] = None
    # emergentintegrations ImageContent only supports images — skip for PDF
    if emergent_key and mime_type != "application/pdf":
        try:
            from emergentintegrations.llm.chat import LlmChat, UserMessage, ImageContent
            chat = LlmChat(
                api_key=emergent_key,
                session_id=f"{session_prefix}-{uuid.uuid4()}",
                system_message=system,
            ).with_model("gemini", "gemini-3-flash-preview")
            img = ImageContent(image_base64=b64_image)
            msg = UserMessage(text=prompt, file_contents=[img])
            reply = await chat.send_message(msg)
            return reply if isinstance(reply, str) else str(reply)
        except Exception as e:
            emergent_error = e
            logger.warning("Emergent OCR failed, will try Google fallback if configured: %s", e)

    if google_key:
        try:
            from google import genai
            from google.genai import types as genai_types
            client = genai.Client(api_key=google_key)
            image_bytes = base64.b64decode(b64_image)
            response = await asyncio.to_thread(
                client.models.generate_content,
                model=os.environ.get("GEMINI_MODEL", "gemini-flash-latest"),
                contents=[
                    genai_types.Part.from_bytes(data=image_bytes, mime_type=mime_type),
                    f"{system}\n\n{prompt}",
                ],
                config=genai_types.GenerateContentConfig(temperature=0.1),
            )
            return response.text or ""
        except Exception as e:
            logger.exception("Google Gemini direct OCR failed")
            raise HTTPException(502, f"OCR failed (Google fallback): {e}")

    # No key at all
    if emergent_error:
        raise HTTPException(502, f"OCR failed: {emergent_error}")
    raise HTTPException(503, "OCR not configured: set EMERGENT_LLM_KEY or GOOGLE_API_KEY")


@api.post("/ocr/receipt", response_model=OcrOut)
async def ocr_receipt(
    file: UploadFile = File(...), user: dict = Depends(get_current_user)
):
    raw_bytes = await file.read()
    if not raw_bytes:
        raise HTTPException(400, "Empty file")
    b64 = base64.b64encode(raw_bytes).decode("utf-8")

    system = (
        "You are an OCR extraction assistant for Indian fuel pump receipts. "
        "Return ONLY a compact JSON object with these keys (use null if unknown): "
        "amount (total INR paid, number), rate (price per litre INR, number), "
        "litres (volume in litres, number), station (fuel station / brand name, string), "
        "fuel_type (one of Petrol|Diesel|CNG|EV, string), "
        "refuelled_at (ISO 8601 datetime like 2025-04-12T18:32:00, string). "
        "Do not include currency symbols or units — numbers only. No commentary."
    )
    prompt = "Extract the required fields from this fuel receipt image."
    try:
        text = await _run_vision_ocr(system, prompt, b64, session_prefix="ocr")
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("OCR call failed")
        raise HTTPException(502, f"OCR failed: {e}")

    parsed = _extract_json_block(text) or {}
    out = OcrOut(
        amount=_to_float(parsed.get("amount")),
        rate=_to_float(parsed.get("rate")),
        litres=_to_float(parsed.get("litres")),
        station=_to_str(parsed.get("station")),
        fuel_type=_to_str(parsed.get("fuel_type")),
        refuelled_at=_to_str(parsed.get("refuelled_at")),
        raw=text[:2000],
    )
    return out


def _to_float(v):
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    try:
        s = str(v).replace(",", "").replace("₹", "").strip()
        return float(s)
    except (TypeError, ValueError):
        return None


def _to_str(v):
    if v is None:
        return None
    s = str(v).strip()
    return s or None


# ---------- Charging Sessions (EV / PHEV) ----------
class ChargingSessionIn(BaseModel):
    vehicle_id: str
    session_at: Optional[str] = None  # ISO datetime; defaults to now()
    odometer: float
    kwh: float
    cost: float
    location_type: Literal["home", "public"] = "home"
    provider: Optional[str] = None
    start_soc: Optional[float] = None
    end_soc: Optional[float] = None
    notes: Optional[str] = None


class ChargingSessionOut(ChargingSessionIn):
    id: str
    user_id: str
    created_at: str
    km_since_last: Optional[float] = None
    cost_per_kwh: Optional[float] = None
    cost_per_km: Optional[float] = None
    kwh_per_100km: Optional[float] = None


async def _enrich_charging(c: dict) -> dict:
    prev = await db.charging_sessions.find_one(
        {"vehicle_id": c["vehicle_id"], "session_at": {"$lt": c["session_at"]}},
        sort=[("session_at", -1)],
    )
    # Also consider prior refuel odometer for a mixed-fuel PHEV
    prev_ref = await db.refuels.find_one(
        {"vehicle_id": c["vehicle_id"], "refuelled_at": {"$lt": c["session_at"]}},
        sort=[("refuelled_at", -1)],
    )
    prev_odo = None
    if prev:
        prev_odo = prev.get("odometer")
    if prev_ref and (prev_odo is None or (prev_ref.get("odometer") or 0) > prev_odo):
        prev_odo = prev_ref.get("odometer")
    if prev_odo is None:
        veh = await db.vehicles.find_one({"id": c["vehicle_id"]})
        prev_odo = (veh or {}).get("initial_odometer")
    km = None
    if prev_odo is not None:
        km = max(0.0, (c.get("odometer") or 0) - prev_odo)
        c["km_since_last"] = round(km, 2) if km >= 0 else None
    if c.get("kwh"):
        c["cost_per_kwh"] = round((c.get("cost") or 0) / c["kwh"], 2) if c["kwh"] > 0 else None
        if km and km > 0:
            c["kwh_per_100km"] = round((c["kwh"] / km) * 100, 2)
    if km and km > 0 and c.get("cost"):
        c["cost_per_km"] = round(c["cost"] / km, 2)
    return c


@api.post("/charging", response_model=ChargingSessionOut)
async def create_charging_session(data: ChargingSessionIn, user: dict = Depends(get_current_user)):
    aid = user["account_id"]
    veh = await db.vehicles.find_one({"id": data.vehicle_id, "account_id": aid})
    if not veh:
        raise HTTPException(400, "Vehicle not found")
    # Item 6: only EV / PHEV / Hybrid vehicles can log charging
    pt = (veh.get("powertrain") or veh.get("fuel_type") or "").lower()
    if pt not in ("electric", "phev", "hybrid"):
        raise HTTPException(400, "Only EV / PHEV / Hybrid vehicles can log charging sessions")
    if not user.get("is_admin"):
        assigned = user.get("assigned_vehicle_ids") or []
        if assigned and data.vehicle_id not in assigned:
            raise HTTPException(403, "You are not assigned to this vehicle")
        try:
            import upgrade as _up  # noqa
            if not _up.has_perm(user, "add_charging"):
                raise HTTPException(403, "You are not permitted to log a charging session")
        except HTTPException:
            raise
        except Exception:
            pass
    when_iso = data.session_at or iso(now_utc())
    doc = data.model_dump()
    doc["session_at"] = when_iso
    doc["id"] = str(uuid.uuid4())
    doc["account_id"] = aid
    doc["user_id"] = user["id"]
    doc["created_at"] = iso(now_utc())
    await db.charging_sessions.insert_one(doc)
    doc.pop("_id", None)
    return await _enrich_charging(doc)


@api.get("/charging", response_model=List[ChargingSessionOut])
async def list_charging_sessions(
    vehicle_id: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    limit: int = 200,
    user: dict = Depends(get_current_user),
):
    q: dict = dict(scope(user))
    if vehicle_id:
        q["vehicle_id"] = vehicle_id
    if date_from or date_to:
        r: dict = {}
        if date_from:
            r["$gte"] = date_from
        if date_to:
            r["$lte"] = (date_to + "T23:59:59Z") if len(date_to) == 10 else date_to
        q["session_at"] = r
    docs = await db.charging_sessions.find(q, {"_id": 0}).sort("session_at", -1).to_list(limit)
    return [await _enrich_charging(d) for d in docs]


class ChargingPatch(BaseModel):
    vehicle_id: Optional[str] = None
    session_at: Optional[str] = None
    odometer: Optional[float] = None
    kwh: Optional[float] = None
    cost: Optional[float] = None
    location_type: Optional[Literal["home", "public"]] = None
    provider: Optional[str] = None
    start_soc: Optional[float] = None
    end_soc: Optional[float] = None
    notes: Optional[str] = None


@api.put("/charging/{cid}", response_model=ChargingSessionOut)
async def update_charging_session(cid: str, data: ChargingPatch, user: dict = Depends(get_current_user)):
    doc = await db.charging_sessions.find_one(scope(user, {"id": cid}))
    if not doc:
        raise HTTPException(404, "Charging session not found")
    if not is_account_admin(user) and not is_super_admin(user) and doc.get("user_id") != user["id"]:
        raise HTTPException(403, "Not allowed")
    patch = {k: v for k, v in data.model_dump().items() if v is not None}
    if patch:
        await db.charging_sessions.update_one(scope(user, {"id": cid}), {"$set": patch})
    doc = await db.charging_sessions.find_one(scope(user, {"id": cid}), {"_id": 0})
    return await _enrich_charging(doc)


@api.delete("/charging/{cid}")
async def delete_charging_session(cid: str, user: dict = Depends(get_current_user)):
    doc = await db.charging_sessions.find_one(scope(user, {"id": cid}))
    if not doc:
        raise HTTPException(404, "Charging session not found")
    if not is_account_admin(user) and not is_super_admin(user) and doc.get("user_id") != user["id"]:
        raise HTTPException(403, "Not allowed")
    await db.charging_sessions.delete_one(scope(user, {"id": cid}))
    return {"ok": True}



# ---------- Service Requests ----------
class ServiceRequestIn(BaseModel):
    vehicle_id: str
    kind: Literal["routine", "repair"] = "repair"
    odometer: float
    reason: Optional[str] = None
    title: Optional[str] = None
    description: Optional[str] = None
    estimated_cost: Optional[float] = 0
    estimated_date: Optional[str] = None
    urgency: Literal["low", "normal", "high"] = "normal"


class ServiceRequestUpdate(BaseModel):
    admin_note: Optional[str] = None


async def _send_web_push(user_id: str, payload: dict) -> None:
    """Fire-and-forget web push to all of the user's active subscriptions."""
    priv = os.environ.get("VAPID_PRIVATE_KEY", "").strip()
    if not priv:
        return
    contact = os.environ.get("VAPID_CONTACT", "mailto:admin@fueltrack.app").strip()
    try:
        from pywebpush import webpush, WebPushException
    except Exception:
        return
    try:
        subs = await db.push_subscriptions.find({"user_id": user_id}, {"_id": 0}).to_list(50)
    except Exception:
        subs = []
    for sub in subs:
        try:
            await asyncio.to_thread(
                webpush,
                subscription_info=sub["subscription"],
                data=json.dumps(payload),
                vapid_private_key=priv,
                vapid_claims={"sub": contact},
            )
        except Exception as e:
            # Clean up expired/invalid subscriptions
            status = getattr(e, "response", None)
            code = getattr(status, "status_code", None) if status else None
            if code in (404, 410):
                try:
                    await db.push_subscriptions.delete_one({"endpoint": sub.get("endpoint")})
                except Exception:
                    pass
            logger.warning("web push failed for user %s: %s", user_id, e)


async def _push_notification(user_id: str, kind: str, title: str, body: str, link: Optional[str] = None):
    # Look up recipient's account for tenant scoping
    recipient = await db.users.find_one({"id": user_id}, {"_id": 0, "account_id": 1})
    account_id = (recipient or {}).get("account_id")
    try:
        await db.notifications.insert_one({
            "id": str(uuid.uuid4()),
            "account_id": account_id,
            "user_id": user_id,
            "kind": kind,
            "title": title,
            "body": body,
            "link": link,
            "read": False,
            "created_at": iso(now_utc()),
        })
    except Exception as e:
        logger.warning("notification insert failed: %s", e)
    # Fire web push (best-effort, non-blocking)
    try:
        asyncio.create_task(_send_web_push(user_id, {"title": title, "body": body, "link": link, "kind": kind}))
    except Exception as e:
        logger.warning("web push dispatch failed: %s", e)


@api.post("/service-requests")
async def create_service_request(data: ServiceRequestIn, user: dict = Depends(get_current_user)):
    if not await db.vehicles.find_one(scope(user, {"id": data.vehicle_id})):
        raise HTTPException(400, "Vehicle not found")
    if data.kind == "repair" and not (data.reason and data.reason.strip()):
        raise HTTPException(400, "Reason for repair is required")
    doc = data.model_dump()
    # Sensible defaults so downstream logic keeps working
    if data.kind == "routine":
        doc["title"] = doc.get("title") or "Routine service"
        doc["description"] = doc.get("description") or "Routine service"
    else:
        r = (data.reason or "").strip()
        doc["title"] = doc.get("title") or (r[:80] if r else "Repair")
        doc["description"] = doc.get("description") or r or "Repair"
    doc["estimated_cost"] = float(doc.get("estimated_cost") or 0)
    doc["id"] = str(uuid.uuid4())
    doc["account_id"] = user["account_id"]
    doc["user_id"] = user["id"]
    doc["user_name"] = user.get("name") or user.get("email")
    doc["status"] = "pending"
    doc["created_at"] = iso(now_utc())
    doc["decided_at"] = None
    doc["decided_by"] = None
    doc["admin_note"] = None
    await db.service_requests.insert_one(doc)
    async for admin in db.users.find({"role": {"$in": ["account_owner", "account_admin"]}, "account_id": user["account_id"]}, {"_id": 0, "id": 1}):
        cost_note = f" (~₹{int(doc['estimated_cost'])})" if doc["estimated_cost"] else ""
        await _push_notification(
            admin["id"],
            "service_request",
            f"New {data.kind} request",
            f"{doc['user_name']} requested {data.kind} for {doc['title']}{cost_note} @ {int(data.odometer)} km",
            f"/service?req={doc['id']}",
        )
    doc.pop("_id", None)
    return doc


@api.get("/service-requests")
async def list_service_requests(
    vehicle_id: Optional[str] = None,
    status: Optional[str] = None,
    user: dict = Depends(get_current_user),
):
    q: dict = dict(scope(user))
    if not is_account_admin(user) and not is_super_admin(user):
        q["user_id"] = user["id"]
    if vehicle_id:
        q["vehicle_id"] = vehicle_id
    if status:
        q["status"] = status
    docs = await db.service_requests.find(q, {"_id": 0}).sort("created_at", -1).to_list(1000)
    return docs


@api.post("/service-requests/{rid}/approve")
async def approve_service_request(
    rid: str,
    data: ServiceRequestUpdate = Body(default_factory=ServiceRequestUpdate),
    admin: dict = Depends(require_admin),
):
    doc = await db.service_requests.find_one(scope(admin, {"id": rid}))
    if not doc:
        raise HTTPException(404, "Service request not found")
    if doc.get("status") != "pending":
        raise HTTPException(400, "Only pending requests can be approved")
    await db.service_requests.update_one(
        scope(admin, {"id": rid}),
        {"$set": {"status": "approved", "decided_at": iso(now_utc()), "decided_by": admin["id"], "admin_note": data.admin_note}},
    )
    await _push_notification(
        doc["user_id"],
        "service_approved",
        "Service request approved",
        f"Your request '{doc['title']}' was approved. Proceed with the service.",
        "/service",
    )
    return {"ok": True}


@api.post("/service-requests/{rid}/reject")
async def reject_service_request(
    rid: str,
    data: ServiceRequestUpdate = Body(default_factory=ServiceRequestUpdate),
    admin: dict = Depends(require_admin),
):
    doc = await db.service_requests.find_one(scope(admin, {"id": rid}))
    if not doc:
        raise HTTPException(404, "Service request not found")
    if doc.get("status") != "pending":
        raise HTTPException(400, "Only pending requests can be rejected")
    await db.service_requests.update_one(
        scope(admin, {"id": rid}),
        {"$set": {"status": "rejected", "decided_at": iso(now_utc()), "decided_by": admin["id"], "admin_note": data.admin_note}},
    )
    await _push_notification(
        doc["user_id"],
        "service_rejected",
        "Service request rejected",
        f"Your request '{doc['title']}' was rejected."
        + (f" Note: {data.admin_note}" if data.admin_note else ""),
        "/service",
    )
    return {"ok": True}


@api.post("/service-requests/{rid}/complete")
async def complete_service_request(rid: str, user: dict = Depends(get_current_user)):
    doc = await db.service_requests.find_one(scope(user, {"id": rid}))
    if not doc:
        raise HTTPException(404, "Not found")
    if not is_account_admin(user) and not is_super_admin(user) and doc.get("user_id") != user["id"]:
        raise HTTPException(403, "Not allowed")
    if doc.get("status") != "approved":
        raise HTTPException(400, "Only approved requests can be marked completed")
    await db.service_requests.update_one(scope(user, {"id": rid}), {"$set": {"status": "completed", "completed_at": iso(now_utc())}})
    return {"ok": True}


@api.delete("/service-requests/{rid}")
async def delete_service_request(rid: str, user: dict = Depends(get_current_user)):
    doc = await db.service_requests.find_one(scope(user, {"id": rid}))
    if not doc:
        raise HTTPException(404, "Not found")
    if not is_account_admin(user) and not is_super_admin(user) and (doc.get("user_id") != user["id"] or doc.get("status") != "pending"):
        raise HTTPException(403, "Not allowed")
    await db.service_requests.delete_one(scope(user, {"id": rid}))
    return {"ok": True}


# ---------- Service Bills ----------
class ServiceBillItem(BaseModel):
    description: str
    cost: float


class ServiceBillIn(BaseModel):
    vehicle_id: str
    date: str  # YYYY-MM-DD or ISO datetime
    total_amount: float
    remarks: Optional[str] = None
    vendor: Optional[str] = None
    items: Optional[List[ServiceBillItem]] = None
    service_request_id: Optional[str] = None
    service_log_id: Optional[str] = None


class ServiceBillPatch(BaseModel):
    vehicle_id: Optional[str] = None
    date: Optional[str] = None
    total_amount: Optional[float] = None
    remarks: Optional[str] = None
    vendor: Optional[str] = None
    items: Optional[List[ServiceBillItem]] = None
    service_request_id: Optional[str] = None
    service_log_id: Optional[str] = None


@api.post("/service-bills")
async def create_service_bill(data: ServiceBillIn, user: dict = Depends(get_current_user)):
    aid = user["account_id"]
    if not await db.vehicles.find_one({"id": data.vehicle_id, "account_id": aid}):
        raise HTTPException(400, "Vehicle not found")
    doc = data.model_dump()
    doc["id"] = str(uuid.uuid4())
    doc["account_id"] = aid
    doc["user_id"] = user["id"]
    doc["created_at"] = iso(now_utc())
    doc["bill_path"] = None
    doc["bill_type"] = None
    if doc.get("items"):
        doc["items"] = [dict(i) for i in doc["items"]]
    await db.service_bills.insert_one(doc)
    doc.pop("_id", None)
    return doc


@api.get("/service-bills")
async def list_service_bills(
    vehicle_id: Optional[str] = None,
    user: dict = Depends(get_current_user),
):
    q: dict = dict(scope(user))
    if vehicle_id:
        q["vehicle_id"] = vehicle_id
    docs = await db.service_bills.find(q, {"_id": 0}).sort("date", -1).to_list(1000)
    return docs


@api.put("/service-bills/{bid}")
async def update_service_bill(bid: str, data: ServiceBillPatch, user: dict = Depends(get_current_user)):
    doc = await db.service_bills.find_one(scope(user, {"id": bid}))
    if not doc:
        raise HTTPException(404, "Bill not found")
    if not is_account_admin(user) and not is_super_admin(user) and doc.get("user_id") != user["id"]:
        raise HTTPException(403, "Not allowed")
    patch = {k: v for k, v in data.model_dump().items() if v is not None}
    if "items" in patch and patch["items"] is not None:
        patch["items"] = [dict(i) for i in patch["items"]]
    if patch.get("vehicle_id") and not await db.vehicles.find_one(scope(user, {"id": patch["vehicle_id"]})):
        raise HTTPException(400, "Vehicle not found")
    await db.service_bills.update_one(scope(user, {"id": bid}), {"$set": patch})
    doc = await db.service_bills.find_one(scope(user, {"id": bid}), {"_id": 0})
    return doc


@api.delete("/service-bills/{bid}")
async def delete_service_bill(bid: str, user: dict = Depends(get_current_user)):
    doc = await db.service_bills.find_one(scope(user, {"id": bid}))
    if not doc:
        raise HTTPException(404, "Bill not found")
    if not is_account_admin(user) and not is_super_admin(user) and doc.get("user_id") != user["id"]:
        raise HTTPException(403, "Not allowed")
    await db.service_bills.delete_one(scope(user, {"id": bid}))
    return {"ok": True}


@api.post("/service-bills/{bid}/receipt")
async def upload_service_bill_image(bid: str, file: UploadFile = File(...), user: dict = Depends(get_current_user)):
    doc = await db.service_bills.find_one(scope(user, {"id": bid}))
    if not doc:
        raise HTTPException(404, "Bill not found")
    if not is_account_admin(user) and not is_super_admin(user) and doc.get("user_id") != user["id"]:
        raise HTTPException(403, "Not allowed")
    ct = (file.content_type or "").lower()
    if ct not in _ALLOWED_MIME:
        raise HTTPException(400, "Only JPEG, PNG or WEBP images are allowed")
    data = await file.read()
    if len(data) > 8 * 1024 * 1024:
        raise HTTPException(400, "File too large (max 8MB)")
    ext = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}[ct]
    path = f"{APP_NAME}/service-bills/{doc.get('user_id') or 'unknown'}/{uuid.uuid4()}.{ext}"
    result = put_object(path, data, ct)
    stored = result.get("path", path)
    await db.service_bills.update_one(scope(user, {"id": bid}), {"$set": {"bill_path": stored, "bill_type": ct}})
    return {"ok": True, "bill_path": stored}


class BillOcrOut(BaseModel):
    vehicle_number: Optional[str] = None
    date: Optional[str] = None
    total_amount: Optional[float] = None
    vendor: Optional[str] = None
    items: List[dict] = []
    remarks: Optional[str] = None
    raw: Optional[str] = None


@api.post("/service-bills/ocr", response_model=BillOcrOut)
async def ocr_service_bill(file: UploadFile = File(...), user: dict = Depends(get_current_user)):
    raw_bytes = await file.read()
    if not raw_bytes:
        raise HTTPException(400, "Empty file")
    b64 = base64.b64encode(raw_bytes).decode("utf-8")

    system = (
        "You are an OCR assistant for vehicle service/repair bills from Indian garages. "
        "Return ONLY a JSON object with these keys (use null if unknown): "
        "vehicle_number (Indian plate like GJ01AB1234, string), "
        "date (YYYY-MM-DD, string), "
        "total_amount (grand total INR, number, no currency or commas), "
        "vendor (garage/service center name, string), "
        "items (array of {description: string, cost: number}), "
        "remarks (any short summary/note if useful). "
        "Do not include currency symbols or units. No commentary."
    )
    prompt = "Extract the required fields from this vehicle service/repair bill image."
    try:
        text = await _run_vision_ocr(system, prompt, b64, session_prefix="bill-ocr")
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Service-bill OCR failed")
        raise HTTPException(502, f"OCR failed: {e}")

    parsed = _extract_json_block(text) or {}
    items_in = parsed.get("items") or []
    items = []
    if isinstance(items_in, list):
        for it in items_in:
            if not isinstance(it, dict):
                continue
            desc = _to_str(it.get("description")) or _to_str(it.get("item")) or ""
            cost = _to_float(it.get("cost"))
            if desc:
                items.append({"description": desc, "cost": cost or 0.0})
    return BillOcrOut(
        vehicle_number=_to_str(parsed.get("vehicle_number")),
        date=_to_str(parsed.get("date")),
        total_amount=_to_float(parsed.get("total_amount")),
        vendor=_to_str(parsed.get("vendor")),
        items=items,
        remarks=_to_str(parsed.get("remarks")),
        raw=text[:2000],
    )


@api.get("/reports/vehicle-service-summary/{vehicle_id}")
async def vehicle_service_summary(vehicle_id: str, user: dict = Depends(get_current_user)):
    if not await db.vehicles.find_one(scope(user, {"id": vehicle_id})):
        raise HTTPException(404, "Vehicle not found")
    bills = await db.service_bills.find(scope(user, {"vehicle_id": vehicle_id}), {"_id": 0}).to_list(5000)
    reqs = await db.service_requests.find(scope(user, {"vehicle_id": vehicle_id}), {"_id": 0}).to_list(5000)
    logs = await db.service_logs.find(scope(user, {"vehicle_id": vehicle_id}), {"_id": 0}).to_list(5000)
    refuels = await db.refuels.find(scope(user, {"vehicle_id": vehicle_id}), {"_id": 0}).sort("refuelled_at", 1).to_list(5000)
    total_service = sum((b.get("total_amount", 0) or 0) for b in bills)
    total_fuel = sum((r.get("amount", 0) or 0) for r in refuels)
    total_km = 0
    if len(refuels) >= 2:
        total_km = max(0, refuels[-1]["odometer"] - refuels[0]["odometer"])
    routine_count = sum(1 for lg in logs if lg.get("kind") == "routine")
    repair_count = sum(1 for lg in logs if lg.get("kind") == "repair")
    return {
        "vehicle_id": vehicle_id,
        "bill_count": len(bills),
        "total_service_amount": round(total_service, 2),
        "total_fuel_amount": round(total_fuel, 2),
        "total_amount": round(total_service + total_fuel, 2),
        "total_km": round(total_km, 2),
        "tco_per_km": round((total_service + total_fuel) / total_km, 2) if total_km > 0 else None,
        "request_count": len(reqs),
        "pending_requests": len([r for r in reqs if r.get("status") == "pending"]),
        "approved_requests": len([r for r in reqs if r.get("status") == "approved"]),
        "routine_count": routine_count,
        "repair_count": repair_count,
    }


# ---------- Notifications ----------
@api.get("/notifications")
async def list_notifications(unread_only: bool = False, user: dict = Depends(get_current_user)):
    q: dict = {"user_id": user["id"]}
    if unread_only:
        q["read"] = False
    docs = await db.notifications.find(q, {"_id": 0}).sort("created_at", -1).limit(100).to_list(100)
    return docs


@api.post("/notifications/{nid}/read")
async def read_notification(nid: str, user: dict = Depends(get_current_user)):
    r = await db.notifications.update_one({"id": nid, "user_id": user["id"]}, {"$set": {"read": True}})
    if r.matched_count == 0:
        raise HTTPException(404, "Notification not found")
    return {"ok": True}


@api.post("/notifications/read-all")
async def read_all_notifications(user: dict = Depends(get_current_user)):
    await db.notifications.update_many({"user_id": user["id"], "read": False}, {"$set": {"read": True}})
    return {"ok": True}


# ---------- Legal Pages (public + super-admin editable) ----------
@api.get("/legal/{slug}")
async def get_legal_page(slug: str):
    doc = await db.legal_pages.find_one({"slug": slug}, {"_id": 0})
    if not doc:
        raise HTTPException(404, "Legal page not found")
    return doc


@api.get("/legal")
async def list_legal_pages():
    docs = await db.legal_pages.find({}, {"_id": 0}).sort("slug", 1).to_list(50)
    return docs


class LegalPageUpdate(BaseModel):
    title: Optional[str] = None
    content_md: Optional[str] = None


@api.patch("/admin/legal/{slug}")
async def update_legal_page(slug: str, data: LegalPageUpdate, user: dict = Depends(require_super_admin)):
    upd: dict = {"updated_at": iso(now_utc()), "updated_by": user["id"]}
    if data.title is not None:
        upd["title"] = data.title.strip()
    if data.content_md is not None:
        upd["content_md"] = data.content_md
    r = await db.legal_pages.update_one({"slug": slug}, {"$set": upd})
    if r.matched_count == 0:
        raise HTTPException(404, "Legal page not found")
    doc = await db.legal_pages.find_one({"slug": slug}, {"_id": 0})
    return doc


# ---------- Operator / Legal Config (super-admin editable) ----------
@api.get("/legal/config/operator")
async def get_operator_config():
    doc = await db.settings.find_one({"key": "operator"}, {"_id": 0})
    return (doc or {}).get("value") or {}


@api.patch("/admin/legal/config/operator")
async def update_operator_config(data: dict = Body(...), user: dict = Depends(require_super_admin)):
    allowed = {"legal_entity", "registered_address", "support_email", "grievance_contact", "jurisdiction", "effective_date"}
    val = {k: str(v).strip() for k, v in data.items() if k in allowed and v is not None}
    await db.settings.update_one({"key": "operator"}, {"$set": {"value": val, "updated_at": iso(now_utc())}}, upsert=True)
    return val


# ---------- Account (self-service) ----------
@api.get("/account")
async def get_my_account(user: dict = Depends(get_current_user)):
    if not user.get("account_id"):
        return {}
    doc = await db.accounts.find_one({"id": user["account_id"]}, {"_id": 0})
    return doc or {}


class AccountUpdate(BaseModel):
    name: Optional[str] = None
    billing_email: Optional[EmailStr] = None
    phone: Optional[str] = None
    gstin: Optional[str] = None
    address: Optional[str] = None
    marketing_opt_in: Optional[bool] = None


@api.patch("/account")
async def update_my_account(data: AccountUpdate, user: dict = Depends(require_admin)):
    upd = {k: v for k, v in data.model_dump(exclude_none=True).items()}
    upd["updated_at"] = iso(now_utc())
    await db.accounts.update_one({"id": user["account_id"]}, {"$set": upd})
    return await db.accounts.find_one({"id": user["account_id"]}, {"_id": 0})


@api.get("/account/export")
async def export_my_account(user: dict = Depends(require_admin)):
    """Self-service DPDP-aware data export for the current account."""
    aid = user["account_id"]
    if not aid:
        raise HTTPException(400, "No account")
    account = await db.accounts.find_one({"id": aid}, {"_id": 0})
    users = await db.users.find({"account_id": aid}, {"_id": 0, "password_hash": 0}).to_list(500)
    vehicles = await db.vehicles.find({"account_id": aid}, {"_id": 0}).to_list(5000)
    refuels = await db.refuels.find({"account_id": aid}, {"_id": 0}).to_list(50000)
    service_requests = await db.service_requests.find({"account_id": aid}, {"_id": 0}).to_list(50000)
    service_bills = await db.service_bills.find({"account_id": aid}, {"_id": 0}).to_list(50000)
    service_logs = await db.service_logs.find({"account_id": aid}, {"_id": 0}).to_list(50000)
    vehicle_documents = await db.vehicle_documents.find({"account_id": aid}, {"_id": 0}).to_list(5000)
    notifications = await db.notifications.find({"account_id": aid}, {"_id": 0}).to_list(2000)
    return {
        "exported_at": iso(now_utc()),
        "account": account,
        "users": users,
        "vehicles": vehicles,
        "refuels": refuels,
        "service_requests": service_requests,
        "service_bills": service_bills,
        "service_logs": service_logs,
        "vehicle_documents": vehicle_documents,
        "notifications": notifications,
    }


class DeleteAccountIn(BaseModel):
    confirm_email: str
    reason: Optional[str] = None


@api.post("/account/delete")
async def delete_my_account(data: DeleteAccountIn, user: dict = Depends(require_admin)):
    """Only account_owner may permanently close their account."""
    if user.get("role") != "account_owner":
        raise HTTPException(403, "Only the Account Owner may close this account")
    aid = user["account_id"]
    if not aid or aid == "default":
        raise HTTPException(400, "The Default Account cannot be deleted from the UI")
    # Verify the owner's email as a safety confirmation
    if data.confirm_email.strip().lower() != user["email"].lower():
        raise HTTPException(400, "Confirmation email does not match your login email")
    # Collect member emails BEFORE wiping users so we can clean up their password_resets
    member_emails = [u["email"].lower() async for u in db.users.find({"account_id": aid}, {"_id": 0, "email": 1}) if u.get("email")]
    # Wipe every tenant document
    for coll in (
        db.refuels, db.service_requests, db.service_bills, db.service_logs,
        db.vehicle_documents, db.notifications, db.push_subscriptions,
        db.vehicles, db.invitations, db.users, db.subscriptions,
    ):
        await coll.delete_many({"account_id": aid})
    if member_emails:
        await db.password_resets.delete_many({"email": {"$in": member_emails}})
    await db.accounts.delete_one({"id": aid})
    # Log the event for compliance
    await db.audit_events.insert_one({
        "id": str(uuid.uuid4()),
        "account_id": aid,
        "actor_user_id": user["id"],
        "action": "account_deleted",
        "target_collection": "accounts",
        "target_id": aid,
        "details": {"reason": (data.reason or "").strip()[:500]},
        "created_at": iso(now_utc()),
    })
    return {"ok": True, "message": "Your account and all its data have been permanently deleted."}


# ---------- Members / Invitations ----------
_INVITE_ROLES = ("account_admin", "driver", "viewer", "accountant")


class InviteIn(BaseModel):
    email: EmailStr
    name: Optional[str] = None
    role: Literal["account_admin", "driver", "viewer", "accountant"] = "driver"
    vehicle_ids: Optional[List[str]] = None  # None = all vehicles


class AcceptInviteIn(BaseModel):
    token: str
    password: str
    name: Optional[str] = None


@api.get("/members")
async def list_members(user: dict = Depends(require_admin)):
    aid = user["account_id"]
    members = await db.users.find({"account_id": aid}, {"_id": 0, "password_hash": 0}).sort("created_at", -1).to_list(500)
    return members


@api.post("/members/invite")
async def invite_member(data: InviteIn, user: dict = Depends(require_admin)):
    aid = user["account_id"]
    email = data.email.lower().strip()
    if await db.users.find_one({"email": email}):
        raise HTTPException(400, "This email already belongs to a user")
    await _enforce_member_limit(user)
    # Rescind any prior pending invite for this email
    await db.invitations.delete_many({"account_id": aid, "email": email, "accepted": {"$ne": True}})
    token = base64.urlsafe_b64encode(os.urandom(24)).rstrip(b"=").decode("ascii")
    now = iso(now_utc())
    expires = iso(now_utc() + timedelta(days=7))
    doc = {
        "id": str(uuid.uuid4()),
        "account_id": aid,
        "email": email,
        "name": (data.name or "").strip() or None,
        "role": data.role,
        "vehicle_ids": data.vehicle_ids or [],  # empty list means all vehicles in account
        "invited_by": user["id"],
        "token": token,
        "expires_at": expires,
        "accepted": False,
        "created_at": now,
    }
    await db.invitations.insert_one(doc)
    doc.pop("_id", None)
    # Return the invitation URL so the inviter can copy/share (email delivery TODO)
    invite_url = f"/invite/{token}"
    return {**doc, "invite_url": invite_url}


@api.get("/invitations/{token}")
async def preview_invitation(token: str):
    inv = await db.invitations.find_one({"token": token}, {"_id": 0})
    if not inv or inv.get("accepted") or (inv.get("expires_at") and inv["expires_at"] < iso(now_utc())):
        raise HTTPException(404, "Invitation not found or expired")
    account = await db.accounts.find_one({"id": inv["account_id"]}, {"_id": 0, "id": 1, "name": 1})
    return {
        "email": inv["email"],
        "name": inv.get("name"),
        "role": inv["role"],
        "account_name": (account or {}).get("name"),
    }


@api.post("/invitations/accept")
async def accept_invitation(data: AcceptInviteIn):
    inv = await db.invitations.find_one({"token": data.token})
    if not inv or inv.get("accepted") or (inv.get("expires_at") and inv["expires_at"] < iso(now_utc())):
        raise HTTPException(400, "Invitation not found or expired")
    if len(data.password) < 6:
        raise HTTPException(400, "Password must be at least 6 characters")
    if await db.users.find_one({"email": inv["email"]}):
        raise HTTPException(400, "This email is already registered")
    user_id = str(uuid.uuid4())
    doc = {
        "id": user_id,
        "account_id": inv["account_id"],
        "email": inv["email"],
        "name": (data.name or inv.get("name") or inv["email"].split("@")[0]).strip(),
        "role": inv["role"],
        "status": "active",
        "invited_by": inv.get("invited_by"),
        "vehicle_ids": inv.get("vehicle_ids") or [],
        "password_hash": hash_password(data.password),
        "created_at": iso(now_utc()),
    }
    await db.users.insert_one(doc)
    await db.invitations.update_one(
        {"id": inv["id"]},
        {"$set": {"accepted": True, "accepted_at": iso(now_utc()), "user_id": user_id}},
    )
    token = create_token(user_id, inv["email"], inv["role"], inv["account_id"])
    doc.pop("_id", None)
    doc.pop("password_hash", None)
    doc["is_admin"] = inv["role"] in ACCOUNT_ADMIN_ROLES
    doc["is_super_admin"] = False
    return {"token": token, "user": doc}


class MemberUpdate(BaseModel):
    role: Optional[Literal["account_admin", "driver", "viewer", "accountant"]] = None
    name: Optional[str] = None
    status: Optional[Literal["active", "suspended"]] = None
    vehicle_ids: Optional[List[str]] = None


@api.patch("/members/{user_id}")
async def update_member(user_id: str, data: MemberUpdate, user: dict = Depends(require_admin)):
    aid = user["account_id"]
    target = await db.users.find_one({"id": user_id, "account_id": aid})
    if not target:
        raise HTTPException(404, "Member not found")
    if target.get("role") == "account_owner":
        raise HTTPException(400, "The Account Owner cannot be modified from here")
    upd = {k: v for k, v in data.model_dump(exclude_none=True).items()}
    if upd:
        await db.users.update_one({"id": user_id, "account_id": aid}, {"$set": upd})
    doc = await db.users.find_one({"id": user_id, "account_id": aid}, {"_id": 0, "password_hash": 0})
    return doc


@api.delete("/members/{user_id}")
async def remove_member(user_id: str, user: dict = Depends(require_admin)):
    aid = user["account_id"]
    target = await db.users.find_one({"id": user_id, "account_id": aid})
    if not target:
        raise HTTPException(404, "Member not found")
    if target.get("role") == "account_owner":
        raise HTTPException(400, "The Account Owner cannot be removed")
    await db.users.delete_one({"id": user_id, "account_id": aid})
    return {"ok": True}


# ---------- Plans & Subscriptions (Phase 2 — entitlements) ----------
DEFAULT_PLANS = [
    {
        "id": "free",
        "name": "Free",
        "price_monthly": 0, "price_annual": 0, "currency": "INR", "tax_pct": 0, "trial_days": 0,
        "vehicle_limit": 1, "member_limit": 5, "commercial_ok": False,
        "ai_ocr_limit": 30, "ai_ask_limit": 20, "storage_mb": 200,
        "export_enabled": True, "reports_enabled": True,
        "feature_flags": {
            "ev_charging": True, "component_tracking": False, "vehicle_health": False,
            "ai_ask": True, "ai_insights": False, "ai_annual_summary": False,
            "tco_analytics": True, "timeline_view": True, "green_km_saved": True,
            "themes": True, "advanced_dashboard": False,
        },
        "is_default": True, "active": True,
    },
    {
        "id": "pro",
        "name": "RayFuel Pro",
        "price_monthly": 299, "price_annual": 2999, "currency": "INR", "tax_pct": 18, "trial_days": 14,
        "vehicle_limit": 5, "member_limit": 20, "commercial_ok": False,
        "ai_ocr_limit": 500, "ai_ask_limit": 300, "storage_mb": 2048,
        "export_enabled": True, "reports_enabled": True,
        "feature_flags": {
            "ev_charging": True, "component_tracking": True, "vehicle_health": True,
            "ai_ask": True, "ai_insights": True, "ai_annual_summary": True,
            "tco_analytics": True, "timeline_view": True, "green_km_saved": True,
            "themes": True, "advanced_dashboard": True,
        },
        "is_default": False, "active": True,
    },
    {
        "id": "business",
        "name": "RayFuel Business",
        "price_monthly": 999, "price_annual": 9999, "currency": "INR", "tax_pct": 18, "trial_days": 30,
        "vehicle_limit": 50, "member_limit": 20, "commercial_ok": True,
        "ai_ocr_limit": 5000, "ai_ask_limit": 3000, "storage_mb": 10240,
        "export_enabled": True, "reports_enabled": True,
        "feature_flags": {
            "ev_charging": True, "component_tracking": True, "vehicle_health": True,
            "ai_ask": True, "ai_insights": True, "ai_annual_summary": True,
            "tco_analytics": True, "timeline_view": True, "green_km_saved": True,
            "themes": True, "advanced_dashboard": True, "fleet_reports": True,
        },
        "is_default": False, "active": True,
    },
]


class PlanIn(BaseModel):
    id: str
    name: str
    price_monthly: float = 0
    price_annual: float = 0
    currency: str = "INR"
    tax_pct: float = 0
    trial_days: int = 0
    vehicle_limit: int = 1
    member_limit: int = 5
    commercial_ok: bool = False
    ai_ocr_limit: int = 30
    ai_ask_limit: int = 20
    storage_mb: int = 200
    export_enabled: bool = True
    reports_enabled: bool = True
    feature_flags: dict = {}
    is_default: bool = False
    active: bool = True


@api.get("/plans")
async def list_public_plans():
    return await db.plans.find({"active": True}, {"_id": 0}).sort("price_monthly", 1).to_list(50)


@api.get("/super/plans")
async def list_all_plans(_: dict = Depends(require_super_admin)):
    return await db.plans.find({}, {"_id": 0}).sort("price_monthly", 1).to_list(50)


@api.post("/super/plans")
async def create_or_update_plan(data: PlanIn, sa: dict = Depends(require_super_admin)):
    doc = data.model_dump()
    doc["updated_at"] = iso(now_utc())
    doc["updated_by"] = sa["id"]
    await db.plans.update_one({"id": doc["id"]}, {"$set": doc}, upsert=True)
    await _audit(sa, "plan_upsert", "plans", doc["id"], {"name": doc["name"]})
    return await db.plans.find_one({"id": doc["id"]}, {"_id": 0})


@api.delete("/super/plans/{plan_id}")
async def delete_plan(plan_id: str, sa: dict = Depends(require_super_admin)):
    if plan_id == "free":
        raise HTTPException(400, "The Free plan cannot be deleted")
    subs = await db.subscriptions.count_documents({"plan_id": plan_id, "status": {"$in": ["active", "trialing"]}})
    if subs:
        raise HTTPException(400, f"{subs} active subscriptions still use this plan")
    await db.plans.delete_one({"id": plan_id})
    await _audit(sa, "plan_delete", "plans", plan_id, {})
    return {"ok": True}


async def _get_subscription(account_id: str) -> dict:
    sub = await db.subscriptions.find_one({"account_id": account_id}, {"_id": 0})
    if sub:
        return sub
    # No subscription yet — return an implicit Free row
    return {"account_id": account_id, "plan_id": "free", "status": "active", "provider": "implicit"}


async def _get_plan_for_account(account_id: str) -> dict:
    sub = await _get_subscription(account_id)
    plan = await db.plans.find_one({"id": sub.get("plan_id", "free")}, {"_id": 0})
    return plan or await db.plans.find_one({"id": "free"}, {"_id": 0}) or {}


async def _enforce_vehicle_limit(user: dict):
    if is_super_admin(user):
        return
    aid = user["account_id"]
    plan = await _get_plan_for_account(aid)
    limit = int(plan.get("vehicle_limit") or 1)
    count = await db.vehicles.count_documents({"account_id": aid})
    if count >= limit:
        raise HTTPException(402, f"Your {plan.get('name', 'plan')} allows {limit} vehicle(s). Upgrade to add more.")


async def _enforce_member_limit(user: dict):
    if is_super_admin(user):
        return
    aid = user["account_id"]
    plan = await _get_plan_for_account(aid)
    limit = int(plan.get("member_limit") or 5)
    count = await db.users.count_documents({"account_id": aid})
    pending = await db.invitations.count_documents({"account_id": aid, "accepted": {"$ne": True}})
    if count + pending >= limit:
        raise HTTPException(402, f"Your {plan.get('name', 'plan')} allows {limit} members (including pending invites). Upgrade to invite more.")


@api.get("/entitlements")
async def get_entitlements(user: dict = Depends(get_current_user)):
    all_plans = await db.plans.find({"active": True}, {"_id": 0}).sort("price_monthly", 1).to_list(50)
    if is_super_admin(user):
        return {"plan": {"id": "super_admin"}, "subscription": {"status": "active"}, "usage": {}, "all_plans": all_plans}
    aid = user["account_id"]
    plan = await _get_plan_for_account(aid)
    sub = await _get_subscription(aid)
    usage = {
        "vehicles": await db.vehicles.count_documents({"account_id": aid}),
        "members": await db.users.count_documents({"account_id": aid}),
        "pending_invites": await db.invitations.count_documents({"account_id": aid, "accepted": {"$ne": True}}),
        "refuels_total": await db.refuels.count_documents({"account_id": aid}),
    }
    # Compute derived fields used by the frontend Manage Subscription page.
    days_remaining = None
    if sub.get("current_period_end"):
        try:
            end = datetime.fromisoformat(str(sub["current_period_end"]).replace("Z", "+00:00"))
            delta = end - now_utc()
            days_remaining = max(0, delta.days)
        except Exception:
            days_remaining = None
    return {
        "plan": plan,
        "subscription": {**sub, "days_remaining": days_remaining},
        "usage": usage,
        "all_plans": all_plans,
    }


class SubUpgradeIn(BaseModel):
    plan_id: str
    billing_cycle: Optional[Literal["monthly", "annual"]] = "monthly"


@api.post("/subscription/request-upgrade")
async def request_upgrade(data: SubUpgradeIn, admin: dict = Depends(require_admin)):
    plan = await db.plans.find_one({"id": data.plan_id}, {"_id": 0})
    if not plan:
        raise HTTPException(404, "Plan not found")
    aid = admin["account_id"]
    doc = {
        "id": str(uuid.uuid4()),
        "account_id": aid,
        "requested_by": admin["id"],
        "plan_id": data.plan_id,
        "plan_name": plan.get("name"),
        "billing_cycle": data.billing_cycle,
        "status": "pending",
        "created_at": iso(now_utc()),
    }
    await db.subscription_requests.insert_one(doc)
    await _audit(admin, "subscription.upgrade_requested", "subscription_requests", doc["id"],
                 {"plan_id": data.plan_id, "billing_cycle": data.billing_cycle})
    return {"ok": True, "request_id": doc["id"], "status": "pending"}


# ---------- Audit + Super Admin console ----------
async def _audit(actor: dict, action: str, target_collection: str, target_id: Optional[str] = None, details: Optional[dict] = None, account_id: Optional[str] = None) -> None:
    try:
        await db.audit_events.insert_one({
            "id": str(uuid.uuid4()),
            "account_id": account_id or actor.get("account_id"),
            "actor_user_id": actor.get("id"),
            "actor_email": actor.get("email"),
            "action": action,
            "target_collection": target_collection,
            "target_id": target_id,
            "details": details or {},
            "created_at": iso(now_utc()),
        })
    except Exception as e:
        logger.warning("audit write failed: %s", e)


@api.get("/super/stats")
async def super_stats(sa: dict = Depends(require_super_admin)):
    now = now_utc()
    since_month = now - timedelta(days=30)
    existing_account_ids = {a["id"] async for a in db.accounts.find({}, {"_id": 0, "id": 1})}
    active_subs = 0
    async for s in db.subscriptions.find(
        {"status": {"$in": ["active", "trialing"]}, "plan_id": {"$ne": "free"}}, {"_id": 0, "account_id": 1}
    ):
        if s.get("account_id") in existing_account_ids:
            active_subs += 1
    plans = {p["id"]: p for p in await db.plans.find({}, {"_id": 0}).to_list(50)}
    mrr = 0
    async for s in db.subscriptions.find({"status": "active", "plan_id": {"$ne": "free"}}, {"_id": 0}):
        if s.get("account_id") not in existing_account_ids:
            continue
        p = plans.get(s["plan_id"], {})
        mrr += p.get("price_monthly") or 0
    return {
        "accounts_total": await db.accounts.count_documents({}),
        "accounts_active": await db.accounts.count_documents({"status": "active"}),
        "accounts_suspended": await db.accounts.count_documents({"status": "suspended"}),
        "accounts_new_30d": await db.accounts.count_documents({"created_at": {"$gte": iso(since_month)}}),
        "users_total": await db.users.count_documents({}),
        "users_super": await db.users.count_documents({"role": "super_admin"}),
        "vehicles_total": await db.vehicles.count_documents({}),
        "refuels_total": await db.refuels.count_documents({}),
        "refuels_30d": await db.refuels.count_documents({"created_at": {"$gte": iso(since_month)}}),
        "documents_total": await db.vehicle_documents.count_documents({}),
        "notifications_30d": await db.notifications.count_documents({"created_at": {"$gte": iso(since_month)}}),
        "active_paid_subscriptions": active_subs,
        "monthly_recurring_revenue": round(mrr, 2),
        "audit_events_30d": await db.audit_events.count_documents({"created_at": {"$gte": iso(since_month)}}),
    }


@api.get("/super/accounts")
async def super_list_accounts(q: Optional[str] = None, sa: dict = Depends(require_super_admin)):
    filt: dict = {}
    if q:
        filt = {"$or": [
            {"name": {"$regex": q, "$options": "i"}},
            {"billing_email": {"$regex": q, "$options": "i"}},
        ]}
    accounts = await db.accounts.find(filt, {"_id": 0}).sort("created_at", -1).to_list(500)
    for a in accounts:
        a["user_count"] = await db.users.count_documents({"account_id": a["id"]})
        a["vehicle_count"] = await db.vehicles.count_documents({"account_id": a["id"]})
        a["refuel_count"] = await db.refuels.count_documents({"account_id": a["id"]})
        sub = await db.subscriptions.find_one({"account_id": a["id"]}, {"_id": 0})
        a["subscription"] = sub or {"plan_id": a.get("plan_id") or "free", "status": "active", "provider": "implicit"}
    return accounts


@api.get("/super/accounts/{aid}")
async def super_get_account(aid: str, sa: dict = Depends(require_super_admin)):
    account = await db.accounts.find_one({"id": aid}, {"_id": 0})
    if not account:
        raise HTTPException(404, "Account not found")
    users = await db.users.find({"account_id": aid}, {"_id": 0, "password_hash": 0}).to_list(500)
    vehicles = await db.vehicles.find({"account_id": aid}, {"_id": 0}).to_list(500)
    subscription = await _get_subscription(aid)
    plan = await db.plans.find_one({"id": subscription["plan_id"]}, {"_id": 0})
    await _audit(sa, "super_view_account", "accounts", aid, {}, account_id=aid)
    return {"account": account, "users": users, "vehicles": vehicles, "subscription": subscription, "plan": plan}


class AccountStatusIn(BaseModel):
    status: Literal["active", "suspended"]


@api.post("/super/accounts/{aid}/status")
async def super_change_account_status(aid: str, data: AccountStatusIn, sa: dict = Depends(require_super_admin)):
    if aid == "default" and data.status == "suspended":
        raise HTTPException(400, "The Default Account cannot be suspended")
    r = await db.accounts.update_one({"id": aid}, {"$set": {"status": data.status, "updated_at": iso(now_utc())}})
    if r.matched_count == 0:
        raise HTTPException(404, "Account not found")
    # Also suspend/reactivate every user in the account so they cannot log in
    user_status = "suspended" if data.status == "suspended" else "active"
    await db.users.update_many({"account_id": aid}, {"$set": {"status": user_status}})
    await _audit(sa, f"account_{data.status}", "accounts", aid, {}, account_id=aid)
    return {"ok": True, "status": data.status}


class AssignPlanIn(BaseModel):
    plan_id: str
    status: Literal["active", "trialing", "past_due", "canceled"] = "active"
    trial_ends_at: Optional[str] = None
    current_period_end: Optional[str] = None
    provider: Literal["manual", "stripe", "razorpay", "play", "apple"] = "manual"
    provider_ref: Optional[str] = None


@api.post("/super/accounts/{aid}/subscription")
async def super_assign_subscription(aid: str, data: AssignPlanIn, sa: dict = Depends(require_super_admin)):
    if not await db.accounts.find_one({"id": aid}):
        raise HTTPException(404, "Account not found")
    if not await db.plans.find_one({"id": data.plan_id}):
        raise HTTPException(400, "Unknown plan")
    now = iso(now_utc())
    doc = {
        "id": str(uuid.uuid4()),
        "account_id": aid,
        "plan_id": data.plan_id,
        "status": data.status,
        "current_period_start": now,
        "current_period_end": data.current_period_end,
        "trial_ends_at": data.trial_ends_at,
        "provider": data.provider,
        "provider_ref": data.provider_ref,
        "updated_at": now,
    }
    await db.subscriptions.update_one({"account_id": aid}, {"$set": doc}, upsert=True)
    await db.accounts.update_one({"id": aid}, {"$set": {"plan_id": data.plan_id, "updated_at": now}})
    await _audit(sa, "assign_plan", "subscriptions", aid, {"plan_id": data.plan_id, "status": data.status}, account_id=aid)
    return doc


@api.get("/super/audit")
async def super_audit_events(
    limit: int = 100,
    account_id: Optional[str] = None,
    action: Optional[str] = None,
    _: dict = Depends(require_super_admin),
):
    q: dict = {}
    if account_id:
        q["account_id"] = account_id
    if action:
        q["action"] = action
    events = await db.audit_events.find(q, {"_id": 0}).sort("created_at", -1).to_list(max(1, min(500, limit)))
    return events


@api.post("/super/impersonate/{aid}")
async def super_impersonate(aid: str, sa: dict = Depends(require_super_admin)):
    account = await db.accounts.find_one({"id": aid})
    if not account:
        raise HTTPException(404, "Account not found")
    owner = await db.users.find_one({"id": account.get("owner_user_id")})
    if not owner:
        # Fall back to any account_owner in that account
        owner = await db.users.find_one({"account_id": aid, "role": "account_owner"}) or await db.users.find_one({"account_id": aid})
    if not owner:
        raise HTTPException(404, "No owner user exists for that account")
    token = create_token(owner["id"], owner["email"], owner["role"], aid)
    await _audit(sa, "impersonate", "accounts", aid, {"as_user_id": owner["id"], "as_email": owner["email"]}, account_id=aid)
    return {"token": token, "as_email": owner["email"], "account_name": account.get("name")}


# ---------- MFA (TOTP) for Super Admin ----------
class MfaEnableIn(BaseModel):
    code: str


class MfaVerifyIn(BaseModel):
    tmp_token: str
    code: str


@api.get("/admin/mfa/setup")
async def mfa_setup(user: dict = Depends(require_super_admin)):
    """Generate a new TOTP secret (not persisted until verified)."""
    import pyotp
    secret = pyotp.random_base32()
    otpauth = pyotp.totp.TOTP(secret).provisioning_uri(name=user["email"], issuer_name="FuelTrack")
    return {"secret": secret, "otpauth_url": otpauth}


@api.post("/admin/mfa/enable")
async def mfa_enable(data: dict = Body(...), user: dict = Depends(require_super_admin)):
    import pyotp
    secret = (data or {}).get("secret") or ""
    code = (data or {}).get("code") or ""
    if not secret or not code:
        raise HTTPException(400, "secret and code are required")
    if not pyotp.TOTP(secret).verify(code, valid_window=1):
        raise HTTPException(400, "Invalid verification code")
    await db.users.update_one({"id": user["id"]}, {"$set": {"mfa_totp_secret": secret, "mfa_enabled": True}})
    await _audit(user, "mfa_enable", "users", user["id"], {})
    return {"ok": True}


@api.post("/admin/mfa/disable")
async def mfa_disable(data: MfaEnableIn, user: dict = Depends(require_super_admin)):
    stored = await db.users.find_one({"id": user["id"]}, {"mfa_totp_secret": 1})
    secret = (stored or {}).get("mfa_totp_secret")
    if not secret:
        raise HTTPException(400, "MFA is not enabled")
    import pyotp
    if not pyotp.TOTP(secret).verify(data.code, valid_window=1):
        raise HTTPException(400, "Invalid verification code")
    await db.users.update_one({"id": user["id"]}, {"$unset": {"mfa_totp_secret": ""}, "$set": {"mfa_enabled": False}})
    await _audit(user, "mfa_disable", "users", user["id"], {})
    return {"ok": True}


@api.post("/auth/mfa/verify")
async def mfa_verify(data: MfaVerifyIn):
    try:
        payload = pyjwt.decode(data.tmp_token, JWT_SECRET, algorithms=[JWT_ALGO])
    except pyjwt.InvalidTokenError:
        raise HTTPException(401, "Invalid session token")
    if not payload.get("mfa_pending"):
        raise HTTPException(400, "This session does not require MFA")
    user = await db.users.find_one({"id": payload["sub"]})
    if not user:
        raise HTTPException(401, "User not found")
    secret = user.get("mfa_totp_secret") or ""
    import pyotp
    if not secret or not pyotp.TOTP(secret).verify(data.code, valid_window=1):
        raise HTTPException(401, "Invalid MFA code")
    token = create_token(user["id"], user["email"], user["role"], user.get("account_id"))
    user.pop("_id", None); user.pop("password_hash", None); user.pop("mfa_totp_secret", None)
    user["is_admin"] = user.get("role") in ACCOUNT_ADMIN_ROLES or user.get("role") == "super_admin"
    user["is_super_admin"] = user.get("role") == "super_admin"
    return {"token": token, "user": user}


# ---------- Web Push Subscriptions ----------
class PushSubscriptionIn(BaseModel):
    endpoint: str
    keys: dict


@api.get("/push/vapid-public-key")
async def push_vapid_public_key():
    pub = os.environ.get("VAPID_PUBLIC_KEY", "").strip()
    if not pub:
        raise HTTPException(503, "Web push not configured")
    return {"key": pub}


@api.post("/push/subscribe")
async def push_subscribe(data: PushSubscriptionIn, user: dict = Depends(get_current_user)):
    if not data.endpoint or not data.keys:
        raise HTTPException(400, "Invalid subscription payload")
    doc = {
        "account_id": user["account_id"],
        "user_id": user["id"],
        "endpoint": data.endpoint,
        "subscription": {"endpoint": data.endpoint, "keys": data.keys},
        "created_at": iso(now_utc()),
    }
    await db.push_subscriptions.update_one(
        {"endpoint": data.endpoint},
        {"$set": doc},
        upsert=True,
    )
    return {"ok": True}


@api.post("/push/unsubscribe")
async def push_unsubscribe(data: dict = Body(...), user: dict = Depends(get_current_user)):
    endpoint = (data or {}).get("endpoint")
    if not endpoint:
        raise HTTPException(400, "endpoint required")
    await db.push_subscriptions.delete_one({"endpoint": endpoint, "user_id": user["id"]})
    return {"ok": True}


@api.post("/push/test")
async def push_test(user: dict = Depends(get_current_user)):
    await _push_notification(
        user["id"],
        "test",
        "FuelTrack push test",
        "If you see this notification, browser push is working correctly.",
        link="/",
    )
    return {"ok": True}


# ---------- Vehicle Documents (RC / Insurance / PUC) ----------
class DocumentOut(BaseModel):
    id: str
    vehicle_id: str
    doc_type: Literal["rc", "insurance", "puc"]
    file_path: Optional[str] = None
    file_type: Optional[str] = None
    ocr_summary: Optional[str] = None
    ocr_fields: Optional[dict] = None
    uploaded_by: Optional[str] = None
    uploaded_at: Optional[str] = None
    reminder_last_sent_at: Optional[str] = None


RC_SCHEMA = (
    "You are an OCR assistant for Indian Vehicle Registration Certificates (RC). "
    "Return ONLY a JSON object with these keys (use null if unknown): "
    "registration_number (Indian plate, uppercased string like GJ01AB1234), "
    "owner_name (string), chassis_number (string), engine_number (string), "
    "fuel_type (Petrol|Diesel|CNG|EV|CNG+Petrol|Hybrid), "
    "vehicle_class (string), maker (string), model (string), colour (string), "
    "manufacture_year (integer YYYY), registration_date (YYYY-MM-DD), "
    "expiry_date (YYYY-MM-DD), fitness_valid_upto (YYYY-MM-DD), "
    "summary (a 2-3 sentence human-readable summary of the RC). "
    "Do not include commentary outside the JSON."
)

INSURANCE_SCHEMA = (
    "You are an OCR assistant for Indian vehicle insurance policy documents. "
    "Return ONLY a JSON object with these keys (use null if unknown): "
    "policy_number (string), insurer (insurance company name, string), "
    "insured_name (policy holder name, string), "
    "registration_number (vehicle plate, string), "
    "policy_start (YYYY-MM-DD), policy_end (YYYY-MM-DD), "
    "premium (number in INR, no currency or commas), "
    "coverage_type (Comprehensive|Third-party|Own-damage|Other), "
    "idv (insured declared value in INR, number), "
    "summary (a 2-3 sentence human-readable summary including insurer, coverage type, key dates and premium). "
    "Do not include commentary outside the JSON."
)

PUC_SCHEMA = (
    "You are an OCR assistant for Indian Pollution Under Control (PUC) certificates. "
    "Return ONLY a JSON object with these keys (use null if unknown): "
    "certificate_number (PUC certificate serial, string), "
    "registration_number (vehicle plate like GJ01AB1234, string), "
    "testing_center (name and address of PUC testing centre, string), "
    "fuel_type (Petrol|Diesel|CNG|EV|LPG), "
    "issue_date (YYYY-MM-DD — the test / issue date), "
    "valid_upto (YYYY-MM-DD — critical: expiry date of the PUC certificate), "
    "co_pct (CO percentage as number if printed), "
    "hc_ppm (HC in ppm as number if printed), "
    "co2_pct (CO2 percentage as number if printed), "
    "smoke_density (smoke density HSU or K value as number if printed), "
    "operator_name (name of tester / operator, string), "
    "summary (a 2-3 sentence human-readable summary noting the vehicle, testing center, and validity). "
    "Do not include commentary outside the JSON."
)


# doc_type → (schema, prompt, expiry_field, reminder_kind)
DOC_META_BE = {
    "rc": (RC_SCHEMA, "Extract the required fields from this Vehicle Registration Certificate image.", None, None),
    "insurance": (INSURANCE_SCHEMA, "Extract the required fields from this vehicle insurance policy image.", "policy_end", "insurance_reminder"),
    "puc": (PUC_SCHEMA, "Extract the required fields from this Pollution Under Control (PUC) certificate image.", "valid_upto", "puc_reminder"),
}


async def _ocr_document(doc_type: str, raw_bytes: bytes, mime_type: str = "image/jpeg") -> dict:
    b64 = base64.b64encode(raw_bytes).decode("utf-8")
    meta = DOC_META_BE.get(doc_type)
    if not meta:
        raise HTTPException(400, "Unsupported doc_type")
    system, prompt, _, _ = meta
    text = await _run_vision_ocr(system, prompt, b64, session_prefix=f"doc-{doc_type}", mime_type=mime_type)
    parsed = _extract_json_block(text) or {}
    return parsed if isinstance(parsed, dict) else {}


@api.get("/vehicles/{vid}/documents", response_model=List[DocumentOut])
async def list_vehicle_documents(vid: str, user: dict = Depends(get_current_user)):
    if not await db.vehicles.find_one(scope(user, {"id": vid})):
        raise HTTPException(404, "Vehicle not found")
    docs = await db.vehicle_documents.find(scope(user, {"vehicle_id": vid}), {"_id": 0}).sort("uploaded_at", -1).to_list(200)
    return docs


@api.post("/vehicles/{vid}/documents/upload", response_model=DocumentOut)
async def upload_vehicle_document(
    vid: str,
    doc_type: Literal["rc", "insurance", "puc"],
    file: UploadFile = File(...),
    user: dict = Depends(get_current_user),
):
    if not await db.vehicles.find_one(scope(user, {"id": vid})):
        raise HTTPException(404, "Vehicle not found")
    ct = (file.content_type or "").lower()
    if ct not in _ALLOWED_MIME_DOCS:
        raise HTTPException(400, "Only JPEG, PNG, WEBP or PDF documents are allowed")
    data = await file.read()
    if not data:
        raise HTTPException(400, "Empty file")
    if len(data) > 15 * 1024 * 1024:
        raise HTTPException(400, "File too large (max 15MB)")
    ext = _DOC_EXT[ct]
    path = f"{APP_NAME}/vehicle-docs/{vid}/{doc_type}-{uuid.uuid4()}.{ext}"
    put_result = put_object(path, data, ct)
    stored_path = put_result.get("path", path)

    # Run OCR (best-effort — document is saved even if OCR fails)
    parsed: dict = {}
    summary: Optional[str] = None
    try:
        parsed = await _ocr_document(doc_type, data, mime_type=ct)
        summary = _to_str(parsed.pop("summary", None)) if isinstance(parsed, dict) else None
    except HTTPException as e:
        logger.warning("Document OCR failed (%s): %s", doc_type, e.detail)
    except Exception as e:
        logger.warning("Document OCR failed (%s): %s", doc_type, e)

    # Keep full history — newest is treated as active by uploaded_at ordering.
    doc = {
        "id": str(uuid.uuid4()),
        "account_id": user["account_id"],
        "vehicle_id": vid,
        "doc_type": doc_type,
        "file_path": stored_path,
        "file_type": ct,
        "ocr_summary": summary,
        "ocr_fields": parsed,
        "uploaded_by": user["id"],
        "uploaded_at": iso(now_utc()),
        "reminder_last_sent_at": None,
    }
    await db.vehicle_documents.insert_one(doc)
    doc.pop("_id", None)
    return doc


class DocumentUpdate(BaseModel):
    ocr_fields: Optional[dict] = None
    ocr_summary: Optional[str] = None


@api.patch("/documents/{doc_id}", response_model=DocumentOut)
async def update_document(doc_id: str, data: DocumentUpdate, user: dict = Depends(get_current_user)):
    doc = await db.vehicle_documents.find_one(scope(user, {"id": doc_id}), {"_id": 0})
    if not doc:
        raise HTTPException(404, "Document not found")
    upd: dict = {}
    if data.ocr_fields is not None:
        upd["ocr_fields"] = data.ocr_fields
    if data.ocr_summary is not None:
        upd["ocr_summary"] = data.ocr_summary
    if upd:
        await db.vehicle_documents.update_one(scope(user, {"id": doc_id}), {"$set": upd})
    return {**doc, **upd}


@api.delete("/documents/{doc_id}")
async def delete_document(doc_id: str, user: dict = Depends(get_current_user)):
    doc = await db.vehicle_documents.find_one(scope(user, {"id": doc_id}), {"_id": 0})
    if not doc:
        raise HTTPException(404, "Document not found")
    await db.vehicle_documents.delete_one(scope(user, {"id": doc_id}))
    return {"ok": True}


async def _run_document_reminders() -> dict:
    """Iterate insurance + PUC documents. For each vehicle, use the LATEST document
    of that type (by uploaded_at) — if its expiry field is within 30 days
    and reminder_last_sent_at is either null or >= 2 days ago, notify all admins
    plus the uploader with an in-app notification + web push."""
    today = datetime.now(timezone.utc).date()
    admins = await db.users.find({"role": "admin", "status": "active"}, {"_id": 0}).to_list(200)
    admin_ids = [a["id"] for a in admins]
    reminded = 0
    checked = 0
    for doc_type, (_, _, expiry_field, kind) in DOC_META_BE.items():
        if not expiry_field:
            continue
        # Grab all vehicles that have at least one doc of this type
        vehicle_ids = await db.vehicle_documents.distinct("vehicle_id", {"doc_type": doc_type})
        for vid in vehicle_ids:
            latest = await db.vehicle_documents.find_one(
                {"vehicle_id": vid, "doc_type": doc_type},
                sort=[("uploaded_at", -1)],
            )
            if not latest:
                continue
            checked += 1
            fields = latest.get("ocr_fields") or {}
            expiry_raw = fields.get(expiry_field) if isinstance(fields, dict) else None
            if not expiry_raw:
                continue
            try:
                expiry_date = datetime.fromisoformat(str(expiry_raw)[:10]).date()
            except Exception:
                continue
            days_left = (expiry_date - today).days
            if days_left > 30 or days_left < -1:
                continue
            last = latest.get("reminder_last_sent_at")
            if last:
                try:
                    last_date = datetime.fromisoformat(str(last).replace("Z", "+00:00")).date()
                    if (today - last_date).days < 2:
                        continue
                except Exception:
                    pass
            veh = await db.vehicles.find_one({"id": vid}, {"_id": 0}) or {}
            veh_label = veh.get("number") or veh.get("name") or "your vehicle"
            label = "Insurance" if doc_type == "insurance" else "PUC"
            if days_left >= 0:
                title = f"{label} renewal reminder — {veh_label}"
                body = f"{label} expires in {days_left} day{'s' if days_left != 1 else ''} on {expiry_raw}."
            else:
                title = f"{label} EXPIRED — {veh_label}"
                body = f"{label} expired on {expiry_raw}. Please renew immediately."
            recipients = set(admin_ids)
            if latest.get("uploaded_by"):
                recipients.add(latest["uploaded_by"])
            for uid in recipients:
                await _push_notification(uid, kind, title, body, link=f"/vehicles/{vid}")
            await db.vehicle_documents.update_one(
                {"id": latest["id"]},
                {"$set": {"reminder_last_sent_at": iso(now_utc())}},
            )
            reminded += 1
    return {"reminded": reminded, "checked": checked}


# Backwards-compat alias for the older endpoint name
async def _run_insurance_reminders() -> dict:
    return await _run_document_reminders()


@api.post("/insurance/reminders/run")
async def run_insurance_reminders_now(user: dict = Depends(get_current_user)):
    if not is_account_admin(user) and not is_super_admin(user):
        raise HTTPException(403, "Admin only")
    return await _run_document_reminders()


@api.post("/documents/reminders/run")
async def run_document_reminders_now(user: dict = Depends(get_current_user)):
    if not is_account_admin(user) and not is_super_admin(user):
        raise HTTPException(403, "Admin only")
    return await _run_document_reminders()


@api.get("/documents/expiring")
async def documents_expiring(user: dict = Depends(get_current_user)):
    """Return latest insurance + PUC docs whose expiry is within 60 days (past or future)."""
    today = datetime.now(timezone.utc).date()
    out = []
    for doc_type, (_, _, expiry_field, _) in DOC_META_BE.items():
        if not expiry_field:
            continue
        vehicle_ids = await db.vehicle_documents.distinct("vehicle_id", scope(user, {"doc_type": doc_type}))
        for vid in vehicle_ids:
            d = await db.vehicle_documents.find_one(
                scope(user, {"vehicle_id": vid, "doc_type": doc_type}),
                sort=[("uploaded_at", -1)],
            )
            if not d:
                continue
            fields = d.get("ocr_fields") or {}
            expiry_raw = fields.get(expiry_field) if isinstance(fields, dict) else None
            if not expiry_raw:
                continue
            try:
                expiry_date = datetime.fromisoformat(str(expiry_raw)[:10]).date()
            except Exception:
                continue
            days_left = (expiry_date - today).days
            if days_left > 60:
                continue
            veh = await db.vehicles.find_one({"id": vid}, {"_id": 0}) or {}
            out.append({
                "document_id": d["id"],
                "doc_type": doc_type,
                "vehicle_id": vid,
                "vehicle_number": veh.get("number"),
                "vehicle_name": veh.get("name"),
                "expiry_field": expiry_field,
                "expiry_date": expiry_raw,
                "days_left": days_left,
                # Type-specific extras for pretty rendering
                "insurer": fields.get("insurer") if doc_type == "insurance" else None,
                "policy_number": fields.get("policy_number") if doc_type == "insurance" else None,
                "testing_center": fields.get("testing_center") if doc_type == "puc" else None,
                "certificate_number": fields.get("certificate_number") if doc_type == "puc" else None,
            })
    out.sort(key=lambda x: x["days_left"])
    return out


@api.get("/documents/status")
async def documents_status(user: dict = Depends(get_current_user)):
    """Fleet-wide document status. For each vehicle returns the LATEST RC, Insurance
    and PUC (or nulls) with expiry evaluation."""
    today = datetime.now(timezone.utc).date()
    vehicles = await db.vehicles.find(scope(user), {"_id": 0}).sort("number", 1).to_list(1000)
    result = []
    for v in vehicles:
        vid = v["id"]
        row: dict = {
            "vehicle_id": vid,
            "vehicle_number": v.get("number"),
            "vehicle_name": v.get("name"),
            "documents": {},
        }
        for doc_type, (_, _, expiry_field, _) in DOC_META_BE.items():
            latest = await db.vehicle_documents.find_one(
                scope(user, {"vehicle_id": vid, "doc_type": doc_type}),
                sort=[("uploaded_at", -1)],
            )
            if not latest:
                row["documents"][doc_type] = {"present": False}
                continue
            fields = latest.get("ocr_fields") or {}
            entry = {
                "present": True,
                "document_id": latest["id"],
                "uploaded_at": latest.get("uploaded_at"),
                "summary": latest.get("ocr_summary"),
            }
            # Type-specific highlight fields
            if doc_type == "rc":
                entry["registration_number"] = fields.get("registration_number")
                entry["owner_name"] = fields.get("owner_name")
                entry["expiry_date"] = fields.get("expiry_date")
                entry["fitness_valid_upto"] = fields.get("fitness_valid_upto")
            elif doc_type == "insurance":
                entry["policy_number"] = fields.get("policy_number")
                entry["insurer"] = fields.get("insurer")
            elif doc_type == "puc":
                entry["certificate_number"] = fields.get("certificate_number")
                entry["testing_center"] = fields.get("testing_center")
            # Expiry evaluation (uses schema-defined expiry_field where present)
            if expiry_field:
                raw = fields.get(expiry_field)
                entry["expiry_field"] = expiry_field
                entry["expiry_date"] = raw
                if raw:
                    try:
                        expiry_date = datetime.fromisoformat(str(raw)[:10]).date()
                        entry["days_left"] = (expiry_date - today).days
                    except Exception:
                        entry["days_left"] = None
                else:
                    entry["days_left"] = None
            row["documents"][doc_type] = entry
        # Compute a per-vehicle severity so the frontend can filter easily
        sev = "ok"
        for dt in ("insurance", "puc"):
            d = row["documents"].get(dt, {})
            if not d.get("present"):
                sev = _worst(sev, "missing")
            elif d.get("days_left") is None:
                sev = _worst(sev, "unknown")
            elif d["days_left"] < 0:
                sev = _worst(sev, "expired")
            elif d["days_left"] <= 30:
                sev = _worst(sev, "warn")
        if not row["documents"].get("rc", {}).get("present"):
            sev = _worst(sev, "missing")
        row["severity"] = sev
        result.append(row)
    # Group summary counts
    counts = {"total": len(result), "ok": 0, "warn": 0, "expired": 0, "missing": 0, "unknown": 0}
    for r in result:
        counts[r["severity"]] = counts.get(r["severity"], 0) + 1
    return {"rows": result, "counts": counts}


_SEV_ORDER = {"ok": 0, "unknown": 1, "missing": 2, "warn": 3, "expired": 4}


def _worst(a: str, b: str) -> str:
    return a if _SEV_ORDER.get(a, 0) >= _SEV_ORDER.get(b, 0) else b


# Legacy endpoint kept for older client versions
@api.get("/insurance/expiring")
async def insurance_expiring(user: dict = Depends(get_current_user)):
    all_docs = await documents_expiring(user)
    # Return in the old shape for insurance-only consumers
    return [
        {
            "document_id": d["document_id"],
            "vehicle_id": d["vehicle_id"],
            "vehicle_number": d["vehicle_number"],
            "vehicle_name": d["vehicle_name"],
            "policy_end": d["expiry_date"],
            "days_left": d["days_left"],
            "insurer": d.get("insurer"),
            "policy_number": d.get("policy_number"),
        }
        for d in all_docs
        if d["doc_type"] == "insurance"
    ]


# ---------- Service Logs (quick log of routine service or repair) ----------
class ServiceLogIn(BaseModel):
    vehicle_id: str
    kind: Literal["routine", "repair"]
    odometer: float
    title: Optional[str] = None
    date: Optional[str] = None  # ISO or YYYY-MM-DD; server defaults to now
    # Item 7: structured fields
    workshop: Optional[str] = None
    components: Optional[List[str]] = None
    labour_amount: Optional[float] = None
    parts_amount: Optional[float] = None
    total_amount: Optional[float] = None
    warranty_months: Optional[int] = None
    next_service_due_km: Optional[float] = None
    next_service_due_date: Optional[str] = None
    notes: Optional[str] = None


@api.post("/service-logs")
async def create_service_log(data: ServiceLogIn, user: dict = Depends(get_current_user)):
    aid = user["account_id"]
    veh = await db.vehicles.find_one({"id": data.vehicle_id, "account_id": aid})
    if not veh:
        raise HTTPException(400, "Vehicle not found")
    # Enforce assigned vehicles for non-admin
    if not user.get("is_admin"):
        assigned = user.get("assigned_vehicle_ids") or []
        if assigned and data.vehicle_id not in assigned:
            raise HTTPException(403, "You are not assigned to this vehicle")
        try:
            import upgrade as _up  # noqa
            needed = "log_repair" if data.kind == "repair" else "log_service"
            if not _up.has_perm(user, needed):
                raise HTTPException(403, f"You are not permitted to {needed.replace('_', ' ')}")
        except HTTPException:
            raise
        except Exception:
            pass
    if data.kind == "repair" and not (data.title and data.title.strip()):
        raise HTTPException(400, "Repair title is required")
    doc = data.model_dump()
    doc["id"] = str(uuid.uuid4())
    doc["account_id"] = aid
    doc["user_id"] = user["id"]
    doc["date"] = data.date or iso(now_utc())
    if data.kind == "routine" and not doc.get("title"):
        doc["title"] = "Routine service"
    doc["created_at"] = iso(now_utc())
    await db.service_logs.insert_one(doc)
    doc.pop("_id", None)
    return doc


@api.get("/service-logs")
async def list_service_logs(
    vehicle_id: Optional[str] = None,
    kind: Optional[str] = None,
    user: dict = Depends(get_current_user),
):
    q: dict = dict(scope(user))
    if not is_account_admin(user) and not is_super_admin(user):
        q["user_id"] = user["id"]
    if vehicle_id:
        q["vehicle_id"] = vehicle_id
    if kind:
        q["kind"] = kind
    docs = await db.service_logs.find(q, {"_id": 0}).sort("date", -1).to_list(2000)
    return docs


@api.delete("/service-logs/{lid}")
async def delete_service_log(lid: str, user: dict = Depends(get_current_user)):
    doc = await db.service_logs.find_one(scope(user, {"id": lid}))
    if not doc:
        raise HTTPException(404, "Not found")
    if not is_account_admin(user) and not is_super_admin(user) and doc.get("user_id") != user["id"]:
        raise HTTPException(403, "Not allowed")
    await db.service_logs.delete_one(scope(user, {"id": lid}))
    return {"ok": True}


# ---------- Service Reminders ----------
def _months_between(iso_a: str, iso_b: str) -> float:
    try:
        a = datetime.fromisoformat(iso_a.replace("Z", "+00:00"))
        b = datetime.fromisoformat(iso_b.replace("Z", "+00:00"))
        return (b - a).days / 30.4375
    except Exception:
        return 0.0


@api.get("/reports/service-reminders")
async def service_reminders(user: dict = Depends(get_current_user)):
    vehicles = await db.vehicles.find(scope(user), {"_id": 0}).to_list(1000)
    now_iso = iso(now_utc())
    out = []
    for v in vehicles:
        last_fuel = await db.refuels.find_one(scope(user, {"vehicle_id": v["id"]}), sort=[("refuelled_at", -1)])
        # Consider either an explicit service_log OR an approved/completed routine service_request
        last_routine_log = await db.service_logs.find_one(
            scope(user, {"vehicle_id": v["id"], "kind": "routine"}), sort=[("date", -1)]
        )
        last_routine_req = await db.service_requests.find_one(
            scope(user, {"vehicle_id": v["id"], "kind": "routine", "status": {"$in": ["approved", "completed"]}}),
            sort=[("created_at", -1)],
        )
        # Pick the one with the larger odometer (most recent service by mileage)
        candidates = []
        if last_routine_log: candidates.append({"odometer": last_routine_log.get("odometer"), "date": last_routine_log.get("date")})
        if last_routine_req: candidates.append({"odometer": last_routine_req.get("odometer"), "date": last_routine_req.get("created_at")})
        last_routine = max(candidates, key=lambda c: c.get("odometer") or 0) if candidates else None
        interval_km = v.get("service_interval_km") or 10000
        interval_months = v.get("service_interval_months") or 6
        current_odo = (last_fuel or {}).get("odometer") or v.get("initial_odometer") or 0
        last_service_odo = (last_routine or {}).get("odometer") or v.get("initial_odometer") or 0
        km_since = max(0, current_odo - last_service_odo)
        months_since = _months_between((last_routine or {}).get("date") or v.get("created_at") or now_iso, now_iso)
        due_km = interval_km - km_since
        due_months = interval_months - months_since
        overdue = km_since >= interval_km or months_since >= interval_months
        soon = (not overdue) and (due_km <= interval_km * 0.15 or due_months <= 0.5)
        out.append({
            "vehicle_id": v["id"],
            "number": v["number"],
            "name": v["name"],
            "current_odometer": current_odo,
            "last_service_odometer": last_service_odo,
            "last_service_date": (last_routine or {}).get("date"),
            "km_since_service": round(km_since, 2),
            "months_since_service": round(months_since, 2),
            "interval_km": interval_km,
            "interval_months": interval_months,
            "km_remaining": round(due_km, 2),
            "months_remaining": round(due_months, 2),
            "status": "overdue" if overdue else ("due_soon" if soon else "ok"),
        })
    return out


# ---------- Vehicle unified timeline (fuel + service) ----------
@api.get("/reports/vehicle-timeline/{vehicle_id}")
async def vehicle_timeline(
    vehicle_id: str,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    sort: Literal["odometer", "date"] = "odometer",
    user: dict = Depends(get_current_user),
):
    if not await db.vehicles.find_one(scope(user, {"id": vehicle_id})):
        raise HTTPException(404, "Vehicle not found")
    range_q: dict = {}
    if date_from or date_to:
        r: dict = {}
        if date_from:
            r["$gte"] = date_from
        if date_to:
            r["$lte"] = (date_to + "T23:59:59Z") if len(date_to) == 10 else date_to
        range_q = r
    refuels_q = {"vehicle_id": vehicle_id}
    logs_q = {"vehicle_id": vehicle_id}
    bills_q = {"vehicle_id": vehicle_id}
    if range_q:
        refuels_q["refuelled_at"] = range_q
        logs_q["date"] = range_q
        bills_q["date"] = range_q
    refuels = await db.refuels.find(scope(user, refuels_q), {"_id": 0}).to_list(5000)
    logs = await db.service_logs.find(scope(user, logs_q), {"_id": 0}).to_list(5000)
    bills = await db.service_bills.find(scope(user, bills_q), {"_id": 0}).to_list(5000)
    charging_q = {"vehicle_id": vehicle_id}
    if range_q:
        charging_q["session_at"] = range_q
    charging = await db.charging_sessions.find(scope(user, charging_q), {"_id": 0}).to_list(5000)
    # Also include documents (RC, insurance, PUC) on the timeline
    docs_q = {"vehicle_id": vehicle_id}
    if range_q:
        docs_q["uploaded_at"] = range_q
    documents = await db.vehicle_documents.find(scope(user, docs_q), {"_id": 0}).to_list(2000)
    # Include approved/completed service_requests as timeline events (new-style logs)
    req_q = {"vehicle_id": vehicle_id, "status": {"$in": ["approved", "completed"]}}
    if range_q:
        req_q["created_at"] = range_q
    reqs = await db.service_requests.find(scope(user, req_q), {"_id": 0}).to_list(5000)

    events = []
    for r in refuels:
        events.append({
            "kind": "fuel",
            "date": r.get("refuelled_at"),
            "odometer": r.get("odometer"),
            "amount": r.get("amount") or 0,
            "title": f"{(r.get('litres') or 0):.2f} L @ ₹{(r.get('rate') or 0):.2f}",
            "detail": r.get("station"),
            "fuel_type": r.get("fuel_type"),
            "id": r.get("id"),
        })
    for lg in logs:
        events.append({
            "kind": lg.get("kind"),  # "routine" or "repair"
            "date": lg.get("date"),
            "odometer": lg.get("odometer"),
            "amount": 0,
            "title": lg.get("title") or ("Routine service" if lg.get("kind") == "routine" else "Repair"),
            "detail": None,
            "id": lg.get("id"),
        })
    for r in reqs:
        events.append({
            "kind": r.get("kind") or "repair",
            "date": r.get("created_at"),
            "odometer": r.get("odometer"),
            "amount": 0,
            "title": r.get("title") or ("Routine service" if r.get("kind") == "routine" else "Repair"),
            "detail": r.get("reason"),
            "id": r.get("id"),
        })
    for b in bills:
        events.append({
            "kind": "bill",
            "date": b.get("date"),
            "odometer": None,
            "amount": b.get("total_amount") or 0,
            "title": b.get("vendor") or "Service bill",
            "detail": (b.get("items") or [None])[0] if b.get("items") else None,
            "items_count": len(b.get("items") or []),
            "id": b.get("id"),
        })
    for c in charging:
        events.append({
            "kind": "charging",
            "date": c.get("session_at"),
            "odometer": c.get("odometer"),
            "amount": c.get("cost") or 0,
            "title": f"{(c.get('kwh') or 0):.1f} kWh · {c.get('location_type', 'home').title()}",
            "detail": c.get("provider"),
            "id": c.get("id"),
        })
    for d in documents:
        events.append({
            "kind": "document",
            "date": d.get("uploaded_at"),
            "odometer": None,
            "amount": 0,
            "title": (d.get("doc_type") or "doc").upper() + " uploaded",
            "detail": d.get("ocr_summary"),
            "id": d.get("id"),
        })
    # Sort
    if sort == "odometer":
        events.sort(key=lambda e: (e.get("odometer") is None, e.get("odometer") or 0, e.get("date") or ""))
    else:
        events.sort(key=lambda e: e.get("date") or "")

    total_fuel = sum((r.get("amount") or 0) for r in refuels)
    total_charging = sum((c.get("cost") or 0) for c in charging)
    total_service = sum((b.get("total_amount") or 0) for b in bills)
    total_amount = total_fuel + total_charging + total_service
    # km driven within window (combine refuel + charging odometer readings)
    all_odo = [(r.get("refuelled_at") or "", r.get("odometer") or 0) for r in refuels]
    all_odo += [(c.get("session_at") or "", c.get("odometer") or 0) for c in charging]
    veh_for_km = await db.vehicles.find_one(scope(user, {"id": vehicle_id}), {"_id": 0, "initial_odometer": 1}) or {}
    total_km = _km_from_odometers(all_odo, veh_for_km.get("initial_odometer"))
    return {
        "vehicle_id": vehicle_id,
        "events": events,
        "totals": {
            "fuel": round(total_fuel, 2),
            "charging": round(total_charging, 2),
            "service": round(total_service, 2),
            "total": round(total_amount, 2),
            "km": round(total_km, 2),
            "refuel_count": len(refuels),
            "charging_count": len(charging),
            "log_count": len(logs),
            "bill_count": len(bills),
            "cost_per_km": round(total_amount / total_km, 2) if total_km > 0 else None,
        },
    }


# ---------- Multi-vehicle unified timeline (main-nav Timeline page) ----------
def _visible_vehicle_ids(user: dict, all_ids: List[str]) -> Optional[List[str]]:
    """Return the subset of vehicle IDs a sub-user is allowed to see.

    - Super admins and admins: all vehicles under their tenant (returns None
      so callers know "no additional filter").
    - Non-admins with `assigned_vehicle_ids`: only those.
    - Non-admins without any assignment: no restriction (same as admin,
      matches historical behaviour).
    """
    if is_super_admin(user) or user.get("is_admin"):
        return None
    assigned = user.get("assigned_vehicle_ids") or []
    if not assigned:
        return None
    return [v for v in all_ids if v in assigned]


@api.get("/reports/timeline")
async def unified_timeline(
    vehicle_id: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    limit: int = 500,
    user: dict = Depends(get_current_user),
):
    """Unified chronological history across every vehicle the caller can see.

    Query params:
      - vehicle_id (optional): scope to a single vehicle. If unset -> all
        vehicles the caller is authorised for.
      - date_from / date_to (ISO): inclusive window.
      - limit: cap the response (default 500, hard max 2000).
    """
    limit = max(1, min(limit, 2000))

    # 1) Resolve visible vehicles for this caller
    veh_scope: dict = {}
    if vehicle_id:
        veh_scope["id"] = vehicle_id
    all_vehicles = await db.vehicles.find(
        scope(user, veh_scope), {"_id": 0, "id": 1, "number": 1, "name": 1, "fuel_type": 1, "powertrain": 1}
    ).to_list(2000)
    if vehicle_id and not all_vehicles:
        raise HTTPException(404, "Vehicle not found")
    all_ids = [v["id"] for v in all_vehicles]
    restricted = _visible_vehicle_ids(user, all_ids)
    if restricted is not None:
        all_vehicles = [v for v in all_vehicles if v["id"] in restricted]
        all_ids = [v["id"] for v in all_vehicles]
    if not all_ids:
        return {"events": [], "vehicles": [], "totals": {"count": 0}}

    veh_map = {v["id"]: v for v in all_vehicles}

    # 2) Build window filter
    range_q: dict = {}
    if date_from or date_to:
        r: dict = {}
        if date_from:
            r["$gte"] = date_from
        if date_to:
            r["$lte"] = (date_to + "T23:59:59Z") if len(date_to) == 10 else date_to
        range_q = r

    def _q(base_key: str) -> dict:
        q = {"vehicle_id": {"$in": all_ids}}
        if range_q:
            q[base_key] = range_q
        return scope(user, q)

    refuels = await db.refuels.find(_q("refuelled_at"), {"_id": 0}).to_list(limit * 3)
    charging = await db.charging_sessions.find(_q("session_at"), {"_id": 0}).to_list(limit * 3)
    logs = await db.service_logs.find(_q("date"), {"_id": 0}).to_list(limit * 3)
    reqs = await db.service_requests.find(
        {**_q("created_at"), "status": {"$in": ["approved", "in_progress", "completed", "pending"]}},
        {"_id": 0},
    ).to_list(limit * 3)
    bills = await db.service_bills.find(_q("date"), {"_id": 0}).to_list(limit * 3)
    documents = await db.vehicle_documents.find(_q("uploaded_at"), {"_id": 0}).to_list(limit * 3)

    def _veh_info(vid: str) -> dict:
        v = veh_map.get(vid) or {}
        return {
            "id": vid,
            "number": v.get("number"),
            "name": v.get("name"),
            "fuel_type": v.get("fuel_type"),
            "powertrain": v.get("powertrain"),
        }

    events: List[dict] = []
    for r in refuels:
        events.append({
            "kind": "fuel",
            "record_type": "refuel",
            "id": r.get("id"),
            "vehicle": _veh_info(r.get("vehicle_id")),
            "date": r.get("refuelled_at"),
            "odometer": r.get("odometer"),
            "amount": r.get("amount") or 0,
            "quantity": r.get("litres"),
            "quantity_unit": "L",
            "rate": r.get("rate"),
            "fuel_type": r.get("fuel_type"),
            "title": f"Refuel · {(r.get('litres') or 0):.2f} L",
            "subtitle": r.get("station") or None,
            "ai_alert": r.get("wear_alert") or None,
        })
    for c in charging:
        events.append({
            "kind": "charging",
            "record_type": "charging",
            "id": c.get("id"),
            "vehicle": _veh_info(c.get("vehicle_id")),
            "date": c.get("session_at"),
            "odometer": c.get("odometer"),
            "amount": c.get("cost") or c.get("amount") or 0,
            "quantity": c.get("kwh"),
            "quantity_unit": "kWh",
            "location_type": c.get("location_type"),
            "provider": c.get("provider"),
            "title": f"EV Charge · {(c.get('kwh') or 0):.1f} kWh",
            "subtitle": (c.get("location_type") or "home").title() + (f" · {c.get('provider')}" if c.get("provider") else ""),
        })
    for lg in logs:
        kind = lg.get("kind") or "routine"
        events.append({
            "kind": kind,  # routine | repair
            "record_type": "service_log",
            "id": lg.get("id"),
            "vehicle": _veh_info(lg.get("vehicle_id")),
            "date": lg.get("date"),
            "odometer": lg.get("odometer"),
            "amount": (lg.get("total") or lg.get("labour") or 0),
            "category": lg.get("category"),
            "title": lg.get("title") or ("Routine Service" if kind == "routine" else "Repair"),
            "subtitle": lg.get("category") or lg.get("workshop") or None,
            "components": lg.get("components") or lg.get("parts_list") or None,
        })
    for r in reqs:
        kind = r.get("kind") or "repair"
        events.append({
            "kind": kind,
            "record_type": "service_request",
            "id": r.get("id"),
            "vehicle": _veh_info(r.get("vehicle_id")),
            "date": r.get("created_at"),
            "odometer": r.get("odometer"),
            "amount": r.get("approved_amount") or r.get("quoted_amount") or 0,
            "status": r.get("status"),
            "category": r.get("category"),
            "title": r.get("title") or ("Service Request" if kind == "routine" else "Repair Request"),
            "subtitle": (r.get("status") or "pending").replace("_", " ").title() + (f" · {r.get('reason')}" if r.get("reason") else ""),
        })
    for b in bills:
        events.append({
            "kind": "bill",
            "record_type": "service_bill",
            "id": b.get("id"),
            "vehicle": _veh_info(b.get("vehicle_id")),
            "date": b.get("date"),
            "odometer": b.get("odometer"),
            "amount": b.get("total_amount") or 0,
            "vendor": b.get("vendor"),
            "items_count": len(b.get("items") or []),
            "category": b.get("category"),
            "title": f"Bill · {b.get('vendor') or 'Workshop'}",
            "subtitle": (b.get("items") or [{}])[0].get("name") if b.get("items") else None,
            "ai_alert": b.get("anomaly") or None,
        })
    for d in documents:
        events.append({
            "kind": "document",
            "record_type": "vehicle_document",
            "id": d.get("id"),
            "vehicle": _veh_info(d.get("vehicle_id")),
            "date": d.get("uploaded_at"),
            "odometer": None,
            "amount": 0,
            "doc_type": d.get("doc_type"),
            "title": f"{(d.get('doc_type') or 'Doc').upper()} uploaded",
            "subtitle": d.get("ocr_summary") or d.get("filename"),
        })

    # 3) Sort newest first (date desc) and cap
    events.sort(key=lambda e: (e.get("date") or ""), reverse=True)
    events = events[:limit]

    totals = {
        "count": len(events),
        "refuel": sum(1 for e in events if e["kind"] == "fuel"),
        "charging": sum(1 for e in events if e["kind"] == "charging"),
        "service": sum(1 for e in events if e["kind"] in ("routine", "repair") and e["record_type"] in ("service_log", "service_request")),
        "bill": sum(1 for e in events if e["kind"] == "bill"),
        "document": sum(1 for e in events if e["kind"] == "document"),
    }
    return {
        "events": events,
        "vehicles": [
            {"id": v["id"], "number": v.get("number"), "name": v.get("name"), "fuel_type": v.get("fuel_type")}
            for v in all_vehicles
        ],
        "totals": totals,
    }


@api.get("/reports/timeline-event/{record_type}/{event_id}")
async def timeline_event_detail(
    record_type: str,
    event_id: str,
    user: dict = Depends(get_current_user),
):
    """Return the full underlying record for a single timeline card."""
    coll_map = {
        "refuel": "refuels",
        "charging": "charging_sessions",
        "service_log": "service_logs",
        "service_request": "service_requests",
        "service_bill": "service_bills",
        "vehicle_document": "vehicle_documents",
    }
    coll_name = coll_map.get(record_type)
    if not coll_name:
        raise HTTPException(400, f"Unknown record_type: {record_type}")
    doc = await db[coll_name].find_one(scope(user, {"id": event_id}), {"_id": 0})
    if not doc:
        raise HTTPException(404, "Record not found")
    # Enforce assigned-vehicle scope for sub-users
    vid = doc.get("vehicle_id")
    if vid and not user.get("is_admin") and not is_super_admin(user):
        assigned = user.get("assigned_vehicle_ids") or []
        if assigned and vid not in assigned:
            raise HTTPException(403, "You are not assigned to this vehicle")
    # Attach vehicle info for the detail panel
    vehicle = None
    if vid:
        v = await db.vehicles.find_one(scope(user, {"id": vid}), {"_id": 0}) or {}
        if v:
            vehicle = {
                "id": v.get("id"),
                "number": v.get("number"),
                "name": v.get("name"),
                "fuel_type": v.get("fuel_type"),
                "powertrain": v.get("powertrain"),
            }
    return {"record_type": record_type, "record": doc, "vehicle": vehicle}


# ---------- Routine service analytics ----------
@api.get("/reports/routine-analysis/{vehicle_id}")
async def routine_analysis(vehicle_id: str, user: dict = Depends(get_current_user)):
    if not await db.vehicles.find_one(scope(user, {"id": vehicle_id})):
        raise HTTPException(404, "Vehicle not found")
    logs = await db.service_logs.find(
        scope(user, {"vehicle_id": vehicle_id, "kind": "routine"}), {"_id": 0}
    ).to_list(2000)
    reqs = await db.service_requests.find(
        scope(user, {"vehicle_id": vehicle_id, "kind": "routine", "status": {"$in": ["approved", "completed"]}}),
        {"_id": 0},
    ).to_list(2000)
    # Normalize into {odometer, date}
    combined = []
    for lg in logs:
        combined.append({"odometer": lg.get("odometer") or 0, "date": lg.get("date")})
    for r in reqs:
        combined.append({"odometer": r.get("odometer") or 0, "date": r.get("created_at")})
    combined.sort(key=lambda x: x["odometer"])
    if len(combined) < 2:
        return {"vehicle_id": vehicle_id, "count": len(combined), "avg_km_between": None, "intervals": [], "logs": combined}
    intervals = []
    for i in range(1, len(combined)):
        km = combined[i]["odometer"] - combined[i - 1]["odometer"]
        if km >= 0:
            intervals.append({"from_odo": combined[i - 1]["odometer"], "to_odo": combined[i]["odometer"], "km": round(km, 2), "date": combined[i]["date"]})
    avg = round(sum(x["km"] for x in intervals) / len(intervals), 2) if intervals else None
    return {"vehicle_id": vehicle_id, "count": len(combined), "avg_km_between": avg, "intervals": intervals, "logs": combined}


# ---------- Reports ----------
def _period_start(period: str) -> datetime:
    today = datetime.now(timezone.utc)
    if period == "day":
        return today.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "week":
        return (today - timedelta(days=7)).replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "month":
        return (today - timedelta(days=30)).replace(hour=0, minute=0, second=0, microsecond=0)
    return today - timedelta(days=365 * 10)


@api.get("/reports/summary")
async def report_summary(
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    user: dict = Depends(get_current_user),
):
    now = now_utc()
    year_start = now.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
    starts = {
        "day": now.replace(hour=0, minute=0, second=0, microsecond=0),
        "week": (now - timedelta(days=7)),
        "month": (now - timedelta(days=30)),
        "year": year_start,
    }
    totals = {}
    for k, s in starts.items():
        docs = await db.refuels.find(
            scope(user, {"refuelled_at": {"$gte": iso(s)}}), {"_id": 0, "amount": 1, "litres": 1}
        ).to_list(50000)
        totals[k] = {
            "amount": round(sum(d.get("amount", 0) or 0 for d in docs), 2),
            "litres": round(sum(d.get("litres", 0) or 0 for d in docs), 2),
            "count": len(docs),
        }

    # Range filter for per-vehicle aggregate + station spend + daily
    range_q: dict = {}
    if date_from or date_to:
        r: dict = {}
        if date_from:
            r["$gte"] = date_from
        if date_to:
            r["$lte"] = (date_to + "T23:59:59Z") if len(date_to) == 10 else date_to
        range_q["refuelled_at"] = r

    # Range totals
    range_docs = await db.refuels.find(scope(user, range_q), {"_id": 0, "amount": 1, "litres": 1}).to_list(50000) if range_q else None
    range_total = None
    if range_docs is not None:
        range_total = {
            "amount": round(sum(d.get("amount", 0) or 0 for d in range_docs), 2),
            "litres": round(sum(d.get("litres", 0) or 0 for d in range_docs), 2),
            "count": len(range_docs),
        }

    vehicles = await db.vehicles.find(scope(user), {"_id": 0}).to_list(1000)
    per_vehicle = []
    for v in vehicles:
        vq = {"vehicle_id": v["id"]}
        if range_q:
            vq.update(range_q)
        refuels = (
            await db.refuels.find(scope(user, vq), {"_id": 0})
            .sort("refuelled_at", 1)
            .to_list(5000)
        )
        total_amount_all = sum(r.get("amount", 0) or 0 for r in refuels)
        if len(refuels) >= 2:
            first_od = refuels[0]["odometer"]
            last_od = refuels[-1]["odometer"]
            total_km = max(0, last_od - first_od)
            litres_used = sum((r.get("litres", 0) or 0) for r in refuels[1:])
            amount_used = sum((r.get("amount", 0) or 0) for r in refuels[1:])
        else:
            total_km = 0
            litres_used = 0
            amount_used = 0
        total_litres = sum(r.get("litres", 0) or 0 for r in refuels)
        avg_mileage = round(total_km / litres_used, 2) if litres_used > 0 else None
        cost_per_km = round(amount_used / total_km, 2) if total_km > 0 else None
        total_amount = total_amount_all
        per_vehicle.append({
            "id": v["id"],
            "number": v["number"],
            "name": v["name"],
            "fuel_type": v.get("fuel_type"),
            "total_amount": round(total_amount, 2),
            "total_litres": round(total_litres, 2),
            "total_km": round(total_km, 2),
            "avg_mileage": avg_mileage,
            "cost_per_km": cost_per_km,
            "refuel_count": len(refuels),
        })
    with_mileage = [p for p in per_vehicle if p["avg_mileage"] is not None]
    worst_vehicle = min(with_mileage, key=lambda p: p["avg_mileage"]) if with_mileage else None
    best_vehicle = max(with_mileage, key=lambda p: p["avg_mileage"]) if with_mileage else None
    # daily spend
    if range_q:
        docs_daily = await db.refuels.find(scope(user, range_q), {"_id": 0, "amount": 1, "refuelled_at": 1}).sort("refuelled_at", 1).to_list(50000)
    else:
        thirty = now - timedelta(days=30)
        docs_daily = await db.refuels.find(
            scope(user, {"refuelled_at": {"$gte": iso(thirty)}}), {"_id": 0, "amount": 1, "refuelled_at": 1}
        ).sort("refuelled_at", 1).to_list(50000)
    daily: dict = {}
    for d in docs_daily:
        day = d["refuelled_at"][:10]
        daily[day] = daily.get(day, 0) + (d.get("amount", 0) or 0)
    daily_series = [{"date": k, "amount": round(v, 2)} for k, v in sorted(daily.items())]
    station_agg: dict = {}
    all_refuels = await db.refuels.find(scope(user, range_q if range_q else {}), {"_id": 0, "station": 1, "amount": 1}).to_list(50000)
    for r in all_refuels:
        st = (r.get("station") or "Unknown").strip() or "Unknown"
        station_agg[st] = station_agg.get(st, 0) + (r.get("amount", 0) or 0)
    station_series = sorted(
        [{"station": k, "amount": round(v, 2)} for k, v in station_agg.items()],
        key=lambda x: x["amount"],
        reverse=True,
    )[:10]
    return {
        "totals": totals,
        "range_total": range_total,
        "per_vehicle": per_vehicle,
        "worst_vehicle": worst_vehicle,
        "best_vehicle": best_vehicle,
        "daily_spend": daily_series,
        "station_spend": station_series,
    }


@api.get("/reports/economy/{vehicle_id}")
async def economy_trend(
    vehicle_id: str,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    user: dict = Depends(get_current_user),
):
    q: dict = {"vehicle_id": vehicle_id}
    if date_from or date_to:
        r: dict = {}
        if date_from:
            r["$gte"] = date_from
        if date_to:
            r["$lte"] = (date_to + "T23:59:59Z") if len(date_to) == 10 else date_to
        q["refuelled_at"] = r
    refuels = (
        await db.refuels.find(scope(user, q), {"_id": 0})
        .sort("refuelled_at", 1)
        .to_list(5000)
    )
    trend = []
    prev = None
    for r in refuels:
        km = None
        mileage = None
        cost_per_km = None
        if prev is not None:
            km = r["odometer"] - prev["odometer"]
            if km > 0 and r.get("litres"):
                mileage = round(km / r["litres"], 2)
            if km > 0 and r.get("amount"):
                cost_per_km = round(r["amount"] / km, 2)
        trend.append({
            "date": r["refuelled_at"][:10],
            "odometer": r["odometer"],
            "km": km,
            "mileage": mileage,
            "cost_per_km": cost_per_km,
            "amount": r.get("amount"),
        })
        prev = r

    # Rolling period averages relative to now
    now = now_utc()

    async def _avg_over_days(days: int):
        since = iso(now - timedelta(days=days))
        docs = (
            await db.refuels.find(
                scope(user, {"vehicle_id": vehicle_id, "refuelled_at": {"$gte": since}}),
                {"_id": 0},
            )
            .sort("refuelled_at", 1)
            .to_list(5000)
        )
        if len(docs) < 2:
            return None
        first_od = docs[0]["odometer"]
        last_od = docs[-1]["odometer"]
        km = max(0, last_od - first_od)
        litres = sum((d.get("litres", 0) or 0) for d in docs[1:])
        amount = sum((d.get("amount", 0) or 0) for d in docs[1:])
        mileage = round(km / litres, 2) if litres > 0 else None
        cpk = round(amount / km, 2) if km > 0 else None
        return {"km": round(km, 2), "litres": round(litres, 2), "amount": round(amount, 2), "mileage": mileage, "cost_per_km": cpk, "count": len(docs)}

    averages = {
        "week": await _avg_over_days(7),
        "month": await _avg_over_days(30),
        "year": await _avg_over_days(365),
    }
    return {"vehicle_id": vehicle_id, "trend": trend, "averages": averages}


@api.get("/reports/weekly-recap")
async def weekly_recap(user: dict = Depends(get_current_user)):
    now = now_utc()
    # Last completed week: Monday-Sunday preceding the current week; simple approach = last 7 days
    since = now - timedelta(days=7)
    docs = await db.refuels.find(
        scope(user, {"refuelled_at": {"$gte": iso(since)}}), {"_id": 0}
    ).sort("refuelled_at", 1).to_list(10000)
    if not docs:
        return {
            "empty": True,
            "period_start": iso(since),
            "period_end": iso(now),
            "total_amount": 0,
            "total_litres": 0,
            "refuel_count": 0,
        }
    total_amount = sum(d.get("amount", 0) or 0 for d in docs)
    total_litres = sum(d.get("litres", 0) or 0 for d in docs)
    # per-vehicle km + mileage in window
    by_vehicle: dict = {}
    for d in docs:
        by_vehicle.setdefault(d["vehicle_id"], []).append(d)
    per_v = []
    for vid, rs in by_vehicle.items():
        veh = await db.vehicles.find_one(scope(user, {"id": vid}))
        rs.sort(key=lambda x: x["refuelled_at"])
        # Need at least 2 in the window to derive km; otherwise attempt using the prior refuel just before the window
        if len(rs) < 2:
            prior = await db.refuels.find_one(
                scope(user, {"vehicle_id": vid, "refuelled_at": {"$lt": rs[0]["refuelled_at"]}}),
                sort=[("refuelled_at", -1)],
            )
            if prior:
                rs.insert(0, prior)
        if len(rs) < 2:
            continue
        km = max(0, rs[-1]["odometer"] - rs[0]["odometer"])
        litres_used = sum((r.get("litres", 0) or 0) for r in rs[1:])
        amount_used = sum((r.get("amount", 0) or 0) for r in rs[1:])
        mileage = round(km / litres_used, 2) if litres_used > 0 else None
        per_v.append({
            "id": vid,
            "number": veh["number"] if veh else "—",
            "name": veh["name"] if veh else "—",
            "km": round(km, 2),
            "litres": round(litres_used, 2),
            "amount": round(amount_used, 2),
            "mileage": mileage,
        })
    with_m = [p for p in per_v if p["mileage"] is not None]
    best = max(with_m, key=lambda p: p["mileage"]) if with_m else None
    worst = min(with_m, key=lambda p: p["mileage"]) if with_m else None
    total_km = sum(p["km"] for p in per_v)
    # station-wise
    stations: dict = {}
    for d in docs:
        st = (d.get("station") or "Unknown").strip() or "Unknown"
        stations[st] = stations.get(st, 0) + (d.get("amount", 0) or 0)
    top_station = max(stations.items(), key=lambda kv: kv[1]) if stations else None
    biggest = max(docs, key=lambda d: d.get("amount", 0) or 0)
    return {
        "empty": False,
        "period_start": iso(since),
        "period_end": iso(now),
        "refuel_count": len(docs),
        "total_amount": round(total_amount, 2),
        "total_litres": round(total_litres, 2),
        "total_km": round(total_km, 2),
        "per_vehicle": per_v,
        "best_vehicle": best,
        "worst_vehicle": worst,
        "top_station": {"station": top_station[0], "amount": round(top_station[1], 2)} if top_station else None,
        "biggest_fillup": {
            "amount": biggest.get("amount"),
            "litres": biggest.get("litres"),
            "station": biggest.get("station"),
            "refuelled_at": biggest.get("refuelled_at"),
        },
    }


# ---------- Ownership Costs (Operating vs full TCO) ----------
def _months_since(iso_str: Optional[str], now: datetime) -> float:
    if not iso_str:
        return 0.0
    s = iso_str.strip()
    # date-only (YYYY-MM-DD) -> treat as midnight UTC
    if len(s) == 10 and s[4] == "-" and s[7] == "-":
        try:
            d = datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except ValueError:
            return 0.0
    else:
        try:
            d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            return 0.0
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
    return max(0.0, (now - d).days / 30.4375)


def _km_from_odometers(events: list[tuple[str, float]], initial_odometer: Optional[float] = None) -> float:
    """Return km driven from a list of (iso_date, odometer_reading) events.
    Uses max−min so mis-typed or out-of-order readings don't collapse to 0.
    Falls back to (max_odo − initial_odometer) when there is only one event
    but the vehicle has a starting odometer set."""
    odos = [o for _, o in events if o is not None and o >= 0]
    if len(odos) >= 2:
        km = max(odos) - min(odos)
        if km > 0:
            return km
    if odos and initial_odometer is not None and initial_odometer >= 0:
        return max(0.0, max(odos) - float(initial_odometer))
    return 0.0



@api.get("/reports/ownership-costs/{vehicle_id}")
async def ownership_costs(vehicle_id: str, user: dict = Depends(get_current_user)):
    """Split ownership costs into Operating (fuel + charging + service) and
    full TCO (adds amortised insurance + depreciation) for a single vehicle."""
    veh = await db.vehicles.find_one(scope(user, {"id": vehicle_id}), {"_id": 0})
    if not veh:
        raise HTTPException(404, "Vehicle not found")
    refuels = await db.refuels.find(scope(user, {"vehicle_id": vehicle_id}), {"_id": 0}).sort("refuelled_at", 1).to_list(50000)
    charging = await db.charging_sessions.find(scope(user, {"vehicle_id": vehicle_id}), {"_id": 0}).sort("session_at", 1).to_list(50000)
    bills = await db.service_bills.find(scope(user, {"vehicle_id": vehicle_id}), {"_id": 0}).to_list(50000)

    total_fuel = round(sum((r.get("amount") or 0) for r in refuels), 2)
    total_charging = round(sum((c.get("cost") or 0) for c in charging), 2)
    total_service = round(sum((b.get("total_amount") or 0) for b in bills), 2)

    # km driven — from combined odometer readings (max-min with initial fallback)
    odo_events: list[tuple[str, float]] = []
    for r in refuels:
        odo_events.append((r.get("refuelled_at") or "", r.get("odometer") or 0))
    for c in charging:
        odo_events.append((c.get("session_at") or "", c.get("odometer") or 0))
    total_km = _km_from_odometers(odo_events, veh.get("initial_odometer"))

    operating = round(total_fuel + total_charging + total_service, 2)
    ownership_months = _months_since(veh.get("purchase_date") or veh.get("created_at"), now_utc())
    # Round months once so downstream numbers stay internally consistent with
    # what the API returns to the client (avoids "insurance = 51318 but months*rate = 51400").
    months_rounded = round(ownership_months, 1)
    years_owned = months_rounded / 12.0
    insurance_annual = float(veh.get("insurance_annual") or 0)
    insurance_amortised = round(insurance_annual * years_owned, 2)
    purchase_price = float(veh.get("purchase_price") or 0)
    depr_pct = float(veh.get("depreciation_pct_annual") or 15.0)
    depreciation = round(purchase_price * (depr_pct / 100.0) * years_owned, 2) if purchase_price else 0.0

    tco_total = round(operating + insurance_amortised + depreciation, 2)
    operating_per_km = round(operating / total_km, 2) if total_km > 0 else None
    tco_per_km = round(tco_total / total_km, 2) if total_km > 0 else None
    return {
        "vehicle_id": vehicle_id,
        "km": round(total_km, 2),
        "months_owned": months_rounded,
        "operating": {
            "fuel": total_fuel,
            "charging": total_charging,
            "service": total_service,
            "total": operating,
            "cost_per_km": operating_per_km,
        },
        "tco": {
            "operating": operating,
            "insurance_amortised": insurance_amortised,
            "depreciation": depreciation,
            "total": tco_total,
            "cost_per_km": tco_per_km,
        },
        "inputs": {
            "purchase_price": purchase_price or None,
            "purchase_date": veh.get("purchase_date"),
            "insurance_annual": insurance_annual or None,
            "depreciation_pct_annual": depr_pct,
        },
    }


# ---------- Green km saved (EV emissions savings) ----------
@api.get("/reports/green-km-saved")
async def green_km_saved(user: dict = Depends(get_current_user)):
    """Compute km driven on electric power per EV vehicle and the estimated
    petrol litres + CO2 kg saved vs. an average petrol car (18 km/l, 2.31 kg CO2/L).
    Also returns the equivalent fuel-cost saved using the tenant's stored petrol rate."""
    vehicles = await db.vehicles.find(scope(user), {"_id": 0}).to_list(1000)
    ev_vehicles = [v for v in vehicles if (v.get("powertrain") or v.get("fuel_type")) in ("Electric", "PHEV", "Hybrid", "EV")]
    if not ev_vehicles:
        return {"vehicles": [], "totals": {"km": 0, "kwh": 0, "co2_kg_saved": 0, "litres_saved": 0, "money_saved": 0}}
    # Reference petrol rate + baseline
    settings = await db.settings.find_one({"key": "fuel_prices"}, {"_id": 0})
    petrol_rate = float(((settings or {}).get("value") or DEFAULT_FUEL_PRICES).get("Petrol") or 100)
    BASELINE_KMPL = 18.0
    KG_CO2_PER_LITRE = 2.31
    KG_CO2_PER_KWH = 0.82  # India grid average (worst case)
    out = []
    for v in ev_vehicles:
        sessions = await db.charging_sessions.find(scope(user, {"vehicle_id": v["id"]}), {"_id": 0}).sort("session_at", 1).to_list(5000)
        total_kwh = sum((s.get("kwh") or 0) for s in sessions)
        refs = await db.refuels.find(scope(user, {"vehicle_id": v["id"]}), {"_id": 0}).sort("refuelled_at", 1).to_list(5000)
        odo = [(s.get("session_at") or "", s.get("odometer") or 0) for s in sessions] + [(r.get("refuelled_at") or "", r.get("odometer") or 0) for r in refs]
        km = _km_from_odometers(odo, v.get("initial_odometer"))
        litres_would = km / BASELINE_KMPL if km > 0 else 0
        co2_petrol = litres_would * KG_CO2_PER_LITRE
        co2_actual = total_kwh * KG_CO2_PER_KWH
        co2_saved = max(0.0, co2_petrol - co2_actual)
        raw_money = litres_would * petrol_rate - sum((s.get("cost") or 0) for s in sessions)
        money_saved = round(max(0.0, raw_money), 2)
        out.append({
            "vehicle_id": v["id"],
            "number": v.get("number"),
            "name": v.get("name"),
            "powertrain": v.get("powertrain") or v.get("fuel_type"),
            "km": round(km, 2),
            "kwh": round(total_kwh, 2),
            "litres_saved": round(litres_would, 2),
            "co2_kg_saved": round(co2_saved, 2),
            "money_saved": money_saved,
        })
    totals = {
        "km": round(sum(x["km"] for x in out), 2),
        "kwh": round(sum(x["kwh"] for x in out), 2),
        "co2_kg_saved": round(sum(x["co2_kg_saved"] for x in out), 2),
        "litres_saved": round(sum(x["litres_saved"] for x in out), 2),
        "money_saved": round(sum(x["money_saved"] for x in out), 2),
    }
    return {"vehicles": out, "totals": totals, "petrol_rate": petrol_rate, "baseline_kmpl": BASELINE_KMPL}


# ---------- AI helper (Claude Sonnet 5 via EMERGENT_LLM_KEY) ----------
async def _ai_chat(system: str, prompt: str, session_prefix: str = "ai") -> str:
    """Send a single turn (no history) to Claude Sonnet 5 via the Emergent LLM key.
    Returns raw text. Used for structured JSON insight tasks and grounded QA."""
    key = os.environ.get("EMERGENT_LLM_KEY", "").strip()
    if not key:
        raise HTTPException(503, "AI is not configured (missing EMERGENT_LLM_KEY)")
    try:
        from emergentintegrations.llm.chat import LlmChat, UserMessage
    except Exception as e:
        raise HTTPException(503, f"AI library unavailable: {e}")
    chat = LlmChat(
        api_key=key,
        session_id=f"{session_prefix}-{uuid.uuid4()}",
        system_message=system,
    ).with_model("anthropic", "claude-sonnet-5")
    reply = await chat.send_message(UserMessage(text=prompt))
    return reply if isinstance(reply, str) else str(reply)


async def _check_ai_ask_limit(user: dict) -> None:
    if is_super_admin(user):
        return
    plan = await _get_plan_for_account(user["account_id"])
    limit = int(plan.get("ai_ask_limit") or 0)
    if limit <= 0:
        raise HTTPException(402, f"Your {plan.get('name', 'plan')} does not include AI Ask. Upgrade to enable.")
    # count month-to-date usage
    month_start = now_utc().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    used = await db.ai_usage.count_documents({
        "account_id": user["account_id"],
        "kind": "ask",
        "created_at": {"$gte": iso(month_start)},
    })
    if used >= limit:
        raise HTTPException(402, f"AI Ask limit reached ({limit}/month). Upgrade for more.")


async def _require_feature(user: dict, flag_key: str, name: str) -> dict:
    """Raise 402 unless the caller's plan has feature_flags[flag_key] enabled.
    Returns the resolved plan doc for callers that also want limits."""
    if is_super_admin(user):
        return await _get_plan_for_account(user.get("account_id")) or {}
    plan = await _get_plan_for_account(user["account_id"])
    if not (plan.get("feature_flags") or {}).get(flag_key):
        raise HTTPException(402, f"{name} is not included in the {plan.get('name', 'current')} plan. Upgrade to enable.")
    return plan


async def _check_ai_monthly_cap(user: dict, kind: str) -> None:
    """Share the ai_ask_limit budget across all AI kinds (ask/insights/annual)."""
    if is_super_admin(user):
        return
    plan = await _get_plan_for_account(user["account_id"])
    limit = int(plan.get("ai_ask_limit") or 0)
    if limit <= 0:
        raise HTTPException(402, "AI is not included in your plan.")
    month_start = now_utc().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    used = await db.ai_usage.count_documents({
        "account_id": user["account_id"],
        "created_at": {"$gte": iso(month_start)},
    })
    if used >= limit:
        raise HTTPException(402, f"AI usage limit reached ({limit}/month). Upgrade for more.")


async def _log_ai_usage(user: dict, kind: str, tokens_in: int = 0, tokens_out: int = 0) -> None:
    try:
        await db.ai_usage.insert_one({
            "id": str(uuid.uuid4()),
            "account_id": user.get("account_id"),
            "user_id": user["id"],
            "kind": kind,
            "tokens_in": tokens_in,
            "tokens_out": tokens_out,
            "created_at": iso(now_utc()),
        })
    except Exception as e:
        logger.warning("ai_usage insert failed: %s", e)


def _serialise_context(records: dict, max_records_per_kind: int = 25) -> str:
    """Compact-serialise tenant records into a prompt block. Truncates each list."""
    lines = []
    for k, docs in records.items():
        if not docs:
            continue
        lines.append(f"## {k.upper()} ({len(docs)})")
        for d in docs[:max_records_per_kind]:
            d = {kk: vv for kk, vv in d.items() if kk not in {"_id", "account_id", "user_id", "created_at", "receipt_path", "bill_path", "file_path", "ocr_fields"} and vv is not None}
            lines.append(json.dumps(d, default=str, ensure_ascii=False)[:400])
        if len(docs) > max_records_per_kind:
            lines.append(f"... ({len(docs) - max_records_per_kind} more truncated)")
    return "\n".join(lines) or "(no records)"


async def _gather_vehicle_context(user: dict, vehicle_id: Optional[str] = None) -> tuple[dict, list[dict]]:
    """Fetch tenant-scoped records + return (context_dict, records_used[] for citation)."""
    q_v = scope(user, {"id": vehicle_id}) if vehicle_id else scope(user)
    vehicles = await db.vehicles.find(q_v, {"_id": 0}).to_list(50 if not vehicle_id else 1)
    if not vehicles:
        return {}, []
    vids = [v["id"] for v in vehicles]
    refuels = await db.refuels.find(scope(user, {"vehicle_id": {"$in": vids}}), {"_id": 0}).sort("refuelled_at", -1).limit(50).to_list(50)
    charging = await db.charging_sessions.find(scope(user, {"vehicle_id": {"$in": vids}}), {"_id": 0}).sort("session_at", -1).limit(50).to_list(50)
    bills = await db.service_bills.find(scope(user, {"vehicle_id": {"$in": vids}}), {"_id": 0}).sort("date", -1).limit(50).to_list(50)
    logs = await db.service_logs.find(scope(user, {"vehicle_id": {"$in": vids}}), {"_id": 0}).sort("date", -1).limit(50).to_list(50)
    reqs = await db.service_requests.find(scope(user, {"vehicle_id": {"$in": vids}}), {"_id": 0}).sort("created_at", -1).limit(50).to_list(50)
    documents = await db.vehicle_documents.find(scope(user, {"vehicle_id": {"$in": vids}}), {"_id": 0}).sort("uploaded_at", -1).limit(30).to_list(30)
    ctx = {"vehicles": vehicles, "refuels": refuels, "charging": charging, "service_bills": bills, "service_logs": logs, "service_requests": reqs, "documents": documents}
    # records_used for citation
    records_used = []
    for kind, docs in ctx.items():
        for d in docs[:5]:
            records_used.append({"kind": kind, "id": d.get("id"), "date": d.get("refuelled_at") or d.get("session_at") or d.get("date") or d.get("created_at") or d.get("uploaded_at"), "amount": d.get("amount") or d.get("cost") or d.get("total_amount")})
    return ctx, records_used


class AskIn(BaseModel):
    question: str
    vehicle_id: Optional[str] = None


@api.post("/ai/ask")
async def ai_ask(data: AskIn, user: dict = Depends(get_current_user)):
    await _check_ai_ask_limit(user)
    question = (data.question or "").strip()
    if not question:
        raise HTTPException(400, "Question is required")
    ctx, records_used = await _gather_vehicle_context(user, data.vehicle_id)
    if not ctx.get("vehicles"):
        raise HTTPException(404, "No vehicle records available to ground the answer")
    ctx_block = _serialise_context(ctx)
    system = (
        "You are RayFuel's fleet analyst. Answer the user's question STRICTLY using the JSON records "
        "provided in the CONTEXT block below. If the records do not contain enough information, say "
        "'I don't have enough data to answer that yet.' Never invent numbers. Prefer bullet points "
        "and short sentences. Currency is INR (₹). Fuel efficiency is km/l unless the vehicle is EV. "
        "End every answer with a one-line takeaway."
    )
    prompt = f"CONTEXT (all belong to the user's tenant):\n{ctx_block}\n\nQUESTION: {question}"
    try:
        text = await _ai_chat(system, prompt, session_prefix="ask")
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Ask RayFuel failed")
        raise HTTPException(502, f"AI request failed: {e}")
    # Persist the turn for history
    turn = {
        "id": str(uuid.uuid4()),
        "account_id": user["account_id"],
        "user_id": user["id"],
        "vehicle_id": data.vehicle_id,
        "question": question,
        "answer": text,
        "records_used": records_used,
        "created_at": iso(now_utc()),
    }
    await db.ai_conversations.insert_one(turn)
    await _log_ai_usage(user, "ask")
    turn.pop("_id", None)
    return turn


@api.get("/ai/history")
async def ai_history(vehicle_id: Optional[str] = None, limit: int = 20, user: dict = Depends(get_current_user)):
    q: dict = dict(scope(user))
    if vehicle_id:
        q["vehicle_id"] = vehicle_id
    docs = await db.ai_conversations.find(q, {"_id": 0}).sort("created_at", -1).limit(limit).to_list(limit)
    return list(reversed(docs))


async def _ask_rayfuel_callable(question: str, vehicle_id: Optional[str], user: dict):
    """Function-form wrapper around POST /ai/ask so upgrade.py voice endpoint can reuse it."""
    return await ai_ask(AskIn(question=question, vehicle_id=vehicle_id), user)


@api.get("/ai/insights/{vehicle_id}")
async def ai_vehicle_insights(vehicle_id: str, user: dict = Depends(get_current_user)):
    """Structured JSON insights per vehicle: anomalies, repeated repairs, wear
    hints, duplicate refuels, cost trend + a plain-english health explanation."""
    if not await db.vehicles.find_one(scope(user, {"id": vehicle_id})):
        raise HTTPException(404, "Vehicle not found")
    await _require_feature(user, "ai_insights", "AI Insights")
    await _check_ai_monthly_cap(user, "insights")
    ctx, records_used = await _gather_vehicle_context(user, vehicle_id)
    ctx_block = _serialise_context(ctx, max_records_per_kind=40)
    system = (
        "You are RayFuel's diagnostic engine. Analyse ONLY the JSON records provided and return a "
        "SINGLE minified JSON object (no markdown fences, no commentary) with exactly these keys:\n"
        "  health_score (integer 0-100),\n"
        "  health_explanation (<=2 short sentences),\n"
        "  mileage_anomalies (array of {date, km_per_l, note}),\n"
        "  duplicate_refuels (array of {ids: [..], reason}),\n"
        "  repeated_repairs (array of {component, count, months_between, note}),\n"
        "  premature_wear (array of {component, evidence}),\n"
        "  cost_trend (one of 'improving','stable','worsening') and cost_trend_note,\n"
        "  service_interval_suggestion (string).\n"
        "Use empty arrays if there is no signal. Never invent components not present in the data."
    )
    prompt = f"CONTEXT:\n{ctx_block}"
    try:
        text = await _ai_chat(system, prompt, session_prefix="insights")
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Insights failed")
        raise HTTPException(502, f"AI request failed: {e}")
    parsed = _extract_json_block(text) or {}
    parsed["vehicle_id"] = vehicle_id
    parsed["records_used"] = records_used
    await _log_ai_usage(user, "insights")
    return parsed


@api.get("/ai/annual-summary/{vehicle_id}")
async def ai_annual_summary(vehicle_id: str, year: Optional[int] = None, user: dict = Depends(get_current_user)):
    if not await db.vehicles.find_one(scope(user, {"id": vehicle_id})):
        raise HTTPException(404, "Vehicle not found")
    await _require_feature(user, "ai_annual_summary", "AI Annual Summary")
    await _check_ai_monthly_cap(user, "annual")
    y = int(year or now_utc().year)
    ys, ye = f"{y}-01-01", f"{y}-12-31T23:59:59Z"
    refuels = await db.refuels.find(scope(user, {"vehicle_id": vehicle_id, "refuelled_at": {"$gte": ys, "$lte": ye}}), {"_id": 0}).to_list(50000)
    charging = await db.charging_sessions.find(scope(user, {"vehicle_id": vehicle_id, "session_at": {"$gte": ys, "$lte": ye}}), {"_id": 0}).to_list(50000)
    bills = await db.service_bills.find(scope(user, {"vehicle_id": vehicle_id, "date": {"$gte": ys, "$lte": ye}}), {"_id": 0}).to_list(50000)
    logs = await db.service_logs.find(scope(user, {"vehicle_id": vehicle_id, "date": {"$gte": ys, "$lte": ye}}), {"_id": 0}).to_list(50000)
    ctx = {"refuels": refuels, "charging": charging, "service_bills": bills, "service_logs": logs}
    ctx_block = _serialise_context(ctx, max_records_per_kind=60)
    system = (
        "You are RayFuel's annual reviewer. Read the JSON records for a SINGLE calendar year and "
        "return short (<= 6 sentence) plain-english recap in markdown covering: total km, fuel/charging spend, "
        "service spend, average km/l (or kWh/100km), most-repaired component if any, and one thing the owner "
        "could improve next year. Never invent numbers not visible in the data."
    )
    prompt = f"YEAR: {y}\nCONTEXT:\n{ctx_block}"
    try:
        text = await _ai_chat(system, prompt, session_prefix="annual")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(502, f"AI request failed: {e}")
    await _log_ai_usage(user, "annual_summary")
    return {"vehicle_id": vehicle_id, "year": y, "markdown": text, "records_used": len(refuels) + len(charging) + len(bills) + len(logs)}




# ---------- Startup ----------
@app.on_event("startup")
async def on_start():
    await db.users.create_index("email", unique=True)
    await db.users.create_index("id", unique=True)
    await db.vehicles.create_index("id", unique=True)
    # Drop legacy global-unique number index if present, replace with compound (account_id, number)
    try:
        await db.vehicles.drop_index("number_1")
    except Exception:
        pass
    await db.vehicles.create_index([("account_id", 1), ("number", 1)], unique=True)
    await db.refuels.create_index("id", unique=True)
    await db.refuels.create_index([("vehicle_id", 1), ("refuelled_at", -1)])
    await db.charging_sessions.create_index("id", unique=True)
    await db.charging_sessions.create_index([("account_id", 1), ("vehicle_id", 1), ("session_at", -1)])
    await db.ai_conversations.create_index("id", unique=True)
    await db.ai_conversations.create_index([("account_id", 1), ("created_at", -1)])
    await db.ai_usage.create_index([("account_id", 1), ("created_at", -1)])
    await db.password_resets.create_index("id", unique=True)
    await db.password_resets.create_index("email")
    await db.settings.create_index("key", unique=True)
    await db.service_requests.create_index("id", unique=True)
    await db.service_requests.create_index([("vehicle_id", 1), ("created_at", -1)])
    await db.service_requests.create_index([("user_id", 1), ("created_at", -1)])
    await db.service_bills.create_index("id", unique=True)
    await db.service_bills.create_index([("vehicle_id", 1), ("date", -1)])
    await db.notifications.create_index("id", unique=True)
    await db.notifications.create_index([("user_id", 1), ("read", 1), ("created_at", -1)])
    await db.service_logs.create_index("id", unique=True)
    await db.service_logs.create_index([("vehicle_id", 1), ("date", -1)])
    await db.service_logs.create_index([("vehicle_id", 1), ("kind", 1), ("odometer", 1)])
    await db.vehicle_documents.create_index("id", unique=True)
    await db.vehicle_documents.create_index([("vehicle_id", 1), ("doc_type", 1)])
    await db.push_subscriptions.create_index("endpoint", unique=True)
    await db.push_subscriptions.create_index("user_id")
    # Phase 0 — multi-tenant collections
    await db.accounts.create_index("id", unique=True)
    await db.accounts.create_index("owner_user_id")
    await db.invitations.create_index("id", unique=True)
    await db.invitations.create_index("token", unique=True)
    await db.invitations.create_index([("account_id", 1), ("email", 1)])
    await db.legal_pages.create_index("slug", unique=True)
    await db.audit_events.create_index([("account_id", 1), ("created_at", -1)])
    await db.audit_events.create_index([("actor_user_id", 1), ("created_at", -1)])
    await db.plans.create_index("id", unique=True)
    await db.subscriptions.create_index("account_id", unique=True)
    # Seed default plans: insert once, then refresh feature_flags on every startup
    # so newly-added feature flags land on existing tenants without wiping super-admin edits.
    for p in DEFAULT_PLANS:
        p = {**p, "updated_at": iso(now_utc())}
        await db.plans.update_one({"id": p["id"]}, {"$setOnInsert": p}, upsert=True)
        # Merge new feature flags into existing plans without overwriting super-admin-tweaked keys
        existing = await db.plans.find_one({"id": p["id"]}, {"_id": 0, "feature_flags": 1})
        merged = dict(p["feature_flags"])
        merged.update((existing or {}).get("feature_flags") or {})
        # Ensure new flags default to the value from DEFAULT_PLANS if missing
        for k, v in p["feature_flags"].items():
            merged.setdefault(k, v)
        await db.plans.update_one({"id": p["id"]}, {"$set": {"feature_flags": merged}})
    # seed default fuel prices
    if not await db.settings.find_one({"key": "fuel_prices"}):
        await db.settings.insert_one({
            "key": "fuel_prices",
            "value": DEFAULT_FUEL_PRICES,
            "city": "Ahmedabad",
            "updated_at": iso(now_utc()),
        })
    # backfill status="active" on any legacy user missing it
    await db.users.update_many({"status": {"$exists": False}}, {"$set": {"status": "active"}})
    # ---------- Phase 0 migration: legacy admin/user roles → new 6-role model ----------
    # Bring existing role="admin" up to "account_owner", role="user" down to "driver"
    await db.users.update_many({"role": "admin"}, {"$set": {"role": "account_owner"}})
    await db.users.update_many({"role": "user"}, {"$set": {"role": "driver"}})
    # ---------- Phase 0 migration: default Account for all legacy data ----------
    default_account = await db.accounts.find_one({"id": "default"})
    if not default_account:
        # Pick a plausible owner: the first account_owner if any, else any user
        owner = await db.users.find_one({"role": "account_owner"}) or await db.users.find_one({})
        owner_id = owner["id"] if owner else None
        await db.accounts.insert_one({
            "id": "default",
            "name": "Default Account",
            "owner_user_id": owner_id,
            "plan_id": "free",
            "commercial": False,
            "status": "active",
            "billing_email": (owner or {}).get("email"),
            "marketing_opt_in": False,
            "legal_accepted_at": iso(now_utc()),
            "created_at": iso(now_utc()),
            "updated_at": iso(now_utc()),
        })
        logger.info("Seeded Default Account with owner=%s", owner_id)
    # Backfill account_id on every legacy document
    _COLLS_TO_SCOPE = [
        db.users, db.vehicles, db.refuels, db.service_requests, db.service_bills,
        db.service_logs, db.vehicle_documents, db.notifications, db.push_subscriptions,
        db.password_resets,
    ]
    for coll in _COLLS_TO_SCOPE:
        await coll.update_many({"account_id": {"$exists": False}}, {"$set": {"account_id": "default"}})
    # ---------- Seed legal pages (blank editable placeholders) ----------
    LEGAL_SLUGS = [
        ("terms", "Terms of Use"),
        ("privacy", "Privacy Policy"),
        ("billing", "Subscription, Billing & Cancellation"),
        ("refund", "Refund Policy"),
        ("cookies", "Cookie Policy"),
        ("data-deletion", "Data Deletion & Account Closure"),
        ("ai-disclaimer", "AI & Vehicle Health Disclaimer"),
        ("aup", "Acceptable Use Policy"),
        ("grievance", "Grievance & Contact"),
        ("location", "Location Permission Notice"),
        ("marketing", "Marketing Consent"),
        ("invited-member", "Invited Member Terms"),
    ]
    for slug, title in LEGAL_SLUGS:
        if not await db.legal_pages.find_one({"slug": slug}):
            await db.legal_pages.insert_one({
                "slug": slug,
                "title": title,
                "content_md": "",
                "version": "v1",
                "updated_at": iso(now_utc()),
                "updated_by": None,
            })
    # ---------- Seed operator/legal configuration ----------
    if not await db.settings.find_one({"key": "operator"}):
        await db.settings.insert_one({
            "key": "operator",
            "value": {
                "legal_entity": "",
                "registered_address": "",
                "support_email": "",
                "grievance_contact": "",
                "jurisdiction": "India",
                "effective_date": iso(now_utc())[:10],
            },
            "updated_at": iso(now_utc()),
        })
    # init object storage (best-effort)
    try:
        init_storage()
    except Exception as e:
        logger.warning("Storage init failed at startup: %s", e)
    # kick off daily fuel-price sync loop (best-effort)
    TOP_FUEL_SYNC_CITIES = [
        "Ahmedabad", "Bengaluru", "Chennai", "Delhi", "Gurugram", "Hyderabad",
        "Kolkata", "Mumbai", "Noida", "Pune", "Jaipur", "Surat", "Lucknow",
    ]

    async def _daily_sync_loop():
        # First sync 60s after boot so app is ready; then every 24h
        await asyncio.sleep(60)
        while True:
            try:
                # Legacy single-city sync (kept for /settings/fuel-prices consumers)
                doc = await db.settings.find_one({"key": "fuel_prices"})
                city = (doc or {}).get("city", "Ahmedabad")
                res = await sync_fuel_prices(city)
                logger.info("Daily fuel sync: %s", res.get("last_sync_status"))
                # City-aware sync — populate the global city_fuel_prices collection
                # so /rates/fuel returns accurate per-city rates without falling
                # back to a mis-labelled default.
                for city_name in TOP_FUEL_SYNC_CITIES:
                    try:
                        r = await sync_fuel_prices(city_name)
                        rates = r.get("prices") or {}
                        if rates:
                            await db.city_fuel_prices.update_one(
                                {"account_id": None, "city": city_name},
                                {"$set": {
                                    "account_id": None,
                                    "city": city_name,
                                    "rates": {k: v for k, v in rates.items() if k in ("Petrol", "Diesel", "CNG")},
                                    "source": "goodreturns.in",
                                    "effective_date": r.get("last_sync_at"),
                                    "updated_at": r.get("last_sync_at"),
                                    "estimated": False,
                                }},
                                upsert=True,
                            )
                    except Exception as ce:
                        logger.warning("City sync for %s failed: %s", city_name, ce)
                    await asyncio.sleep(1.5)  # gentle rate limit
            except Exception as e:
                logger.warning("Daily fuel sync failed: %s", e)
            await asyncio.sleep(24 * 3600)
    asyncio.create_task(_daily_sync_loop())

    # kick off document renewal reminder loop — checks daily; alerts on alternate
    # days for insurance and PUC documents whose expiry is within 30 days
    async def _insurance_reminder_loop():
        await asyncio.sleep(90)  # small delay after boot
        while True:
            try:
                await _run_document_reminders()
            except Exception as e:
                logger.warning("Document reminder run failed: %s", e)
            await asyncio.sleep(24 * 3600)
    asyncio.create_task(_insurance_reminder_loop())
    # seed admin (legacy env-driven admin becomes the Default Account owner)
    admin_email = os.environ.get("ADMIN_EMAIL", "admin@fueltrack.app").lower()
    admin_pw = os.environ.get("ADMIN_PASSWORD", "admin123")
    existing = await db.users.find_one({"email": admin_email})
    if not existing:
        admin_id = str(uuid.uuid4())
        await db.users.insert_one({
            "id": admin_id,
            "account_id": "default",
            "email": admin_email,
            "name": "Admin",
            "role": "account_owner",
            "status": "active",
            "password_hash": hash_password(admin_pw),
            "created_at": iso(now_utc()),
        })
        await db.accounts.update_one({"id": "default"}, {"$set": {"owner_user_id": admin_id, "billing_email": admin_email}})
        logger.info("Seeded admin user %s", admin_email)
    else:
        # Ensure admin is active + is account_owner + belongs to default account
        update = {"status": "active", "role": "account_owner", "account_id": "default"}
        if not verify_password(admin_pw, existing["password_hash"]):
            update["password_hash"] = hash_password(admin_pw)
        await db.users.update_one({"email": admin_email}, {"$set": update})
        await db.accounts.update_one({"id": "default"}, {"$set": {"owner_user_id": existing["id"], "billing_email": admin_email}})

    # ---------- Seed a Super Admin (platform-wide) ----------
    sa_email = os.environ.get("SUPER_ADMIN_EMAIL", "").lower().strip()
    sa_pw = os.environ.get("SUPER_ADMIN_PASSWORD", "")
    if sa_email and sa_pw:
        existing_sa = await db.users.find_one({"email": sa_email})
        if not existing_sa:
            await db.users.insert_one({
                "id": str(uuid.uuid4()),
                "account_id": None,
                "email": sa_email,
                "name": "Super Admin",
                "role": "super_admin",
                "status": "active",
                "password_hash": hash_password(sa_pw),
                "created_at": iso(now_utc()),
            })
            logger.info("Seeded super admin %s", sa_email)
        else:
            await db.users.update_one({"email": sa_email}, {"$set": {"role": "super_admin", "status": "active", "account_id": None}})


@app.on_event("shutdown")
async def on_stop():
    client.close()


# ---------- RayFuel v2 upgrade endpoints ----------
import upgrade as _upgrade  # noqa: E402
_upgrade.build_router(
    api=api,
    db=db,
    scope=scope,
    get_current_user=get_current_user,
    require_admin=require_admin,
    require_super_admin=require_super_admin,
    EMERGENT_KEY=EMERGENT_KEY,
    ask_rayfuel_fn=_ask_rayfuel_callable,
)


# ---------- Mobile APK download ----------
from fastapi.responses import FileResponse as _FileResponse

APK_DEBUG_PATH   = "/app/dist/RayFuel-debug.apk"
APK_RELEASE_PATH = "/app/dist/RayFuel-release.apk"
AAB_RELEASE_PATH = "/app/dist/RayFuel-release.aab"


def _artifact_meta(path: str) -> dict | None:
    if not os.path.exists(path):
        return None
    st = os.stat(path)
    return {
        "filename": os.path.basename(path),
        "size_bytes": st.st_size,
        "size_mb": round(st.st_size / (1024 * 1024), 2),
    }


@api.get("/mobile/apk-info")
async def apk_info():
    """Returns metadata for the available RayFuel mobile artifacts."""
    release = _artifact_meta(APK_RELEASE_PATH)
    debug   = _artifact_meta(APK_DEBUG_PATH)
    aab     = _artifact_meta(AAB_RELEASE_PATH)

    # For the in-app "Download APK" button we prefer the signed release build
    # if it exists, falling back to the debug build.
    if release:
        primary = {**release, "download_url": "/api/mobile/apk", "channel": "release"}
    elif debug:
        primary = {**debug, "download_url": "/api/mobile/apk", "channel": "debug"}
    else:
        return {"available": False}

    return {
        "available": True,
        "package": "com.rayfuel.app",
        "version": "1.0.1",
        **primary,
        "artifacts": {
            "release_apk": ({**release, "download_url": "/api/mobile/apk?channel=release"} if release else None),
            "release_aab": ({**aab,     "download_url": "/api/mobile/aab"}                  if aab     else None),
            "debug_apk":   ({**debug,   "download_url": "/api/mobile/apk?channel=debug"}   if debug   else None),
        },
    }


@api.get("/mobile/apk")
async def apk_download(channel: str = "release"):
    """Serves a RayFuel APK for direct install on Android devices.

    channel=release (default) → signed release APK (Play-Store-ready)
    channel=debug             → debug APK (sideload only)
    """
    path = APK_RELEASE_PATH if channel == "release" else APK_DEBUG_PATH
    # Auto-fallback to the debug APK if the requested one is not built yet.
    if not os.path.exists(path):
        fallback = APK_DEBUG_PATH if channel == "release" else APK_RELEASE_PATH
        if os.path.exists(fallback):
            path = fallback
        else:
            raise HTTPException(status_code=404, detail="APK not built yet")
    filename = os.path.basename(path)
    return _FileResponse(
        path,
        media_type="application/vnd.android.package-archive",
        filename=filename,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@api.get("/mobile/aab")
async def aab_download():
    """Serves the signed Android App Bundle for Google Play Console upload."""
    if not os.path.exists(AAB_RELEASE_PATH):
        raise HTTPException(status_code=404, detail="AAB not built yet")
    return _FileResponse(
        AAB_RELEASE_PATH,
        media_type="application/octet-stream",
        filename="RayFuel-release.aab",
        headers={"Content-Disposition": 'attachment; filename="RayFuel-release.aab"'},
    )


# ---------- Stripe Payments (v3.1 Items 3–6) ----------
# Uses emergentintegrations Flow B with the pre-injected STRIPE_API_KEY.
try:
    from emergentintegrations.payments.stripe.checkout import (
        StripeCheckout, CheckoutSessionRequest,
    )
    _stripe_available = True
except Exception:
    _stripe_available = False


class CheckoutIn(BaseModel):
    plan_id: str
    billing_cycle: Literal["monthly", "annual"] = "monthly"
    origin_url: str


def _plan_price_inr(plan: dict, cycle: str) -> float:
    if cycle == "annual":
        return float(plan.get("price_annual") or 0)
    return float(plan.get("price_monthly") or 0)


def _price_breakdown(plan: dict, cycle: str) -> dict:
    price = _plan_price_inr(plan, cycle)
    tax_pct = float(plan.get("tax_pct") or 0.0)
    monthly = float(plan.get("price_monthly") or 0)
    annual  = float(plan.get("price_annual") or 0)
    discount = 0.0
    if cycle == "annual" and monthly > 0 and annual > 0:
        discount = max(0.0, monthly * 12 - annual)
    tax = round(price * tax_pct / 100.0, 2)
    total = round(price + tax, 2)
    return {
        "plan_id": plan.get("id"),
        "plan_name": plan.get("name") or plan.get("id"),
        "billing_cycle": cycle,
        "base_price": round(price, 2),
        "discount": round(discount, 2),
        "tax_pct": tax_pct,
        "tax": tax,
        "total": total,
        "currency": plan.get("currency") or "INR",
    }


@api.get("/subscription/order-preview")
async def order_preview(plan_id: str, billing_cycle: str = "monthly", user: dict = Depends(get_current_user)):
    if billing_cycle not in ("monthly", "annual"):
        raise HTTPException(400, "billing_cycle must be monthly or annual")
    plan = await db.plans.find_one({"id": plan_id, "active": True}, {"_id": 0})
    if not plan:
        raise HTTPException(404, "Plan not found")
    aid = user.get("account_id")
    current = await _get_plan_for_account(aid) if aid else None
    breakdown = _price_breakdown(plan, billing_cycle)
    breakdown["current_plan"] = {"id": (current or {}).get("id"), "name": (current or {}).get("name")}
    if breakdown["base_price"] <= 0:
        breakdown["free_downgrade"] = True
    return breakdown


@api.post("/payments/checkout")
async def create_payment_checkout(data: CheckoutIn, admin: dict = Depends(require_admin)):
    if not _stripe_available:
        raise HTTPException(503, "Payments module unavailable")
    plan = await db.plans.find_one({"id": data.plan_id, "active": True}, {"_id": 0})
    if not plan:
        raise HTTPException(404, "Plan not found")
    breakdown = _price_breakdown(plan, data.billing_cycle)
    if breakdown["total"] <= 0:
        await _activate_subscription(admin["account_id"], plan, data.billing_cycle,
                                     paid_via="direct", session_id=None, amount=0)
        return {"checkout_url": None, "activated": True}

    origin = data.origin_url.rstrip("/")
    checkout = StripeCheckout(
        api_key=os.environ["STRIPE_API_KEY"],
        webhook_url=f"{origin}/api/webhook/stripe",
    )
    req = CheckoutSessionRequest(
        amount=float(breakdown["total"]),
        currency=breakdown["currency"].lower(),
        success_url=f"{origin}/payment/success?session_id={{CHECKOUT_SESSION_ID}}",
        cancel_url=f"{origin}/payment/cancel",
        metadata={
            "account_id": str(admin["account_id"]),
            "user_id": str(admin["id"]),
            "plan_id": plan["id"],
            "billing_cycle": data.billing_cycle,
        },
    )
    session = await checkout.create_checkout_session(req)
    await db.payment_transactions.insert_one({
        "id": str(uuid.uuid4()),
        "session_id": session.session_id,
        "account_id": admin["account_id"],
        "user_id": admin["id"],
        "plan_id": plan["id"],
        "plan_name": plan.get("name"),
        "billing_cycle": data.billing_cycle,
        "base_price": breakdown["base_price"],
        "discount": breakdown["discount"],
        "tax": breakdown["tax"],
        "amount": breakdown["total"],
        "currency": breakdown["currency"],
        "status": "initiated",
        "payment_status": "pending",
        "created_at": iso(now_utc()),
        "updated_at": iso(now_utc()),
    })
    return {"checkout_url": session.url, "session_id": session.session_id}


async def _activate_subscription(account_id: str, plan: dict, cycle: str, *,
                                 paid_via: str, session_id: Optional[str], amount: float):
    """Activate a subscription for an account and mirror entitlements."""
    start = now_utc()
    days = 30 if cycle == "monthly" else 365
    end = start + timedelta(days=days)
    sub_doc = {
        "account_id": account_id,
        "plan_id": plan["id"],
        "billing_cycle": cycle,
        "status": "active",
        "current_period_start": iso(start),
        "current_period_end": iso(end),
        "amount": amount,
        "paid_via": paid_via,
        "payment_session_id": session_id,
        "updated_at": iso(start),
    }
    await db.subscriptions.update_one(
        {"account_id": account_id},
        {"$set": sub_doc,
         "$setOnInsert": {"id": str(uuid.uuid4()), "created_at": iso(start), "first_activated_at": iso(start)}},
        upsert=True,
    )
    await db.plan_change_history.insert_one({
        "id": str(uuid.uuid4()),
        "account_id": account_id,
        "plan_id": plan["id"],
        "billing_cycle": cycle,
        "amount": amount,
        "at": iso(start),
        "via": paid_via,
    })


@api.get("/payments/status/{session_id}")
async def payments_status(session_id: str):
    """Poll payment status — activates the subscription when Stripe confirms."""
    if not _stripe_available:
        raise HTTPException(503, "Payments unavailable")
    record = await db.payment_transactions.find_one({"session_id": session_id}, {"_id": 0})
    if not record:
        raise HTTPException(404, "Order not found")
    if record.get("payment_status") != "paid":
        try:
            checkout = StripeCheckout(api_key=os.environ["STRIPE_API_KEY"], webhook_url="")
            status = await checkout.get_checkout_status(session_id)
            if status.payment_status == "paid" or status.status == "complete":
                await db.payment_transactions.update_one(
                    {"session_id": session_id, "payment_status": {"$ne": "paid"}},
                    {"$set": {"status": "completed", "payment_status": "paid", "updated_at": iso(now_utc())}},
                )
                plan = await db.plans.find_one({"id": record["plan_id"]}, {"_id": 0})
                if plan:
                    await _activate_subscription(
                        record["account_id"], plan, record["billing_cycle"],
                        paid_via="stripe", session_id=session_id, amount=record["amount"],
                    )
                record = await db.payment_transactions.find_one({"session_id": session_id}, {"_id": 0})
        except Exception as e:
            logger.warning("Stripe status poll failed for %s: %s", session_id, e)
    return {
        "session_id": record["session_id"],
        "status": record["status"],
        "payment_status": record["payment_status"],
        "plan_id": record.get("plan_id"),
        "billing_cycle": record.get("billing_cycle"),
        "amount": record.get("amount"),
    }


@api.post("/webhook/stripe")
async def stripe_webhook(request: Request):
    if not _stripe_available:
        raise HTTPException(503, "Payments unavailable")
    body = await request.body()
    sig = request.headers.get("Stripe-Signature", "")
    checkout = StripeCheckout(api_key=os.environ["STRIPE_API_KEY"], webhook_url="")
    try:
        result = await checkout.handle_webhook(body, sig)
    except Exception as e:
        logger.warning("Stripe webhook verify failed: %s", e)
        raise HTTPException(400, "Invalid webhook")
    sid = getattr(result, "session_id", None) or ""
    if not sid:
        return {"status": "ignored"}
    record = await db.payment_transactions.find_one({"session_id": sid})
    if not record:
        return {"status": "ignored"}
    if result.payment_status == "paid" and record.get("payment_status") != "paid":
        await db.payment_transactions.update_one(
            {"session_id": sid},
            {"$set": {"status": "completed", "payment_status": "paid", "updated_at": iso(now_utc())}},
        )
        plan = await db.plans.find_one({"id": record["plan_id"]}, {"_id": 0})
        if plan:
            await _activate_subscription(
                record["account_id"], plan, record["billing_cycle"],
                paid_via="stripe", session_id=sid, amount=record["amount"],
            )
    return {"status": "ok"}


app.include_router(api)

app.add_middleware(
    CORSMiddleware,
    allow_credentials=True,
    allow_origins=os.environ.get("CORS_ORIGINS", "*").split(","),
    allow_methods=["*"],
    allow_headers=["*"],
)
