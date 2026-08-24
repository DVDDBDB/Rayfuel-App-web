# FuelTrack — Product Requirements

## Original problem statement
> "Is it possible for you to create an app which can read the fuel pump receipts if properly learnt and then automatically update the amount and the rate of fuel and also give an option of the dropdown of the vehicle number and the odometer and the automatically calculate and analyse the details such as the time of the refuelling and also the number of kms since the last refuelling and also the fuel economy by calculating the average amount spent divided by the total kilometers vehicle has run. Also want the total spent on fuel in a week, month and day and also total spent on a particular car. Also need to have the report of which is the most poorly run vehicle."

## User choices
- OCR: Gemini 3 Flash via Emergent LLM key
- Auth: JWT email/password
- Vehicle mgmt: Admin-only (regular users can only log refuels)
- Currency: INR (₹)
- Reports: daily/weekly/monthly spend + per-vehicle + fuel economy trend + cost per km + station-wise spend + worst vehicle

## Architecture
- **Backend** — FastAPI + Motor/MongoDB. All routes prefixed `/api`. JWT Bearer (`Authorization: Bearer <token>`) issued on register/login (7-day expiry). Admin seeded on startup from `.env`.
- **Frontend** — React + Tailwind + shadcn/ui + Recharts. Dark tactical theme (Cabinet Grotesk / Manrope / JetBrains Mono via Fontshare). Token stored in `localStorage["ft_token"]`.
- **AI** — `emergentintegrations.LlmChat` → Gemini `gemini-3-flash-preview` for receipt OCR (returns strict JSON schema).

## Personas
- **Admin** — Manages the vehicle roster + logs refuels + reads all reports.
- **Regular user** (family / driver) — Logs refuels for existing vehicles + reads dashboards.

## Core features implemented (28 Feb 2026 → 28 Jul 2026 timestamp env)
- ✅ JWT auth (register / login / me / logout) with bcrypt hashing + admin seeding
- ✅ RBAC — Vehicles CRUD is admin-only; refuels are user-scoped
- ✅ Vehicles: number-plate (unique, upper-cased), name, fuel_type (Petrol/Diesel/CNG/EV), initial odometer
- ✅ Refuels: vehicle dropdown, odometer, litres, rate, amount, station, fuel_type, refuelled_at, notes
- ✅ Derived metrics per refuel: `km_since_last`, `mileage` (km/l), `cost_per_km`
- ✅ Receipt OCR (`POST /api/ocr/receipt`, multipart image) → auto-fills amount/rate/litres/station/fuel_type/refuelled_at; also derives missing 3rd of {amount, rate, litres} locally
- ✅ Reports summary — day/week/month totals, per-vehicle aggregate (avg km/l, ₹/km, total km & spend), worst_vehicle, best_vehicle, 30-day daily spend, station-wise spend
- ✅ Economy trend per vehicle (`/api/reports/economy/{vehicle_id}`)
- ✅ Dashboard bento grid (4 stat cards + spend chart + worst/best/vehicle callouts + recent refuels)
- ✅ Reports page with per-vehicle bar chart, per-vehicle table, fuel economy trend (dual line: km/l vs ₹/km), station-wise horizontal bar chart, and prominent "Most Poorly Run Vehicle" callout
- ✅ Sonner toasts, empty states, animated fade-up entry
- ✅ 100% test agent pass — backend 19/19 pytest, frontend E2E all green

## Test credentials
See `/app/memory/test_credentials.md`.

## Iteration 25 backlog (24 Feb 2026)
- 🟡 **P1 backend** — `create_payment_checkout` uses client-supplied `origin_url` to build success/cancel/webhook URLs; validate against an allowlist derived from env config to prevent webhook redirection abuse.
- 🟡 **P2 backend** — `_price_breakdown` returns 2-decimal precision (tax 53.82 / total 352.82) but the frontend renders integers (₹54 / ₹353); align UI decimals with the charged amount.
- 🟡 **P2 backend** — Expose `usage.ai_used` and `usage.storage_mb` in `/api/entitlements` so Manage Subscription tiles stop rendering empty placeholders.
- 🟡 **P2 backend** — Reject unknown keys in `PATCH /api/user/preferences` (Pydantic `extra="forbid"`), it currently returns `ok:true` for typos.
- 🟡 **P2 backend** — `GET /api/rates/fuel` as super_admin still matches the global city_fuel_prices doc because `scope(super_admin) == {}`; add explicit `account_id` filter on the override lookup.
- 🟡 **P3 backend** — Split `server.py` (~4774 lines) + `upgrade.py` (~783 lines) into per-domain routers (payments / rates / subscription / service).
- 🟡 **P3 frontend** — Hunt down the `<span> inside <option>` React hydration warning (source not in source tree — likely a bundled dep or old asset).
- 🟡 **P1 feature — "RayFuel Report Card"**: monthly background job that emails a per-tenant AI summary (efficiency, spend, wear) on the 1st.

## Prioritized backlog
- P1: Split server.py into routers (auth / admin / refuels / receipts / reports)
- P2: Pagination on `/admin/users` and `/admin/password-resets`
- P2: Family drivers per vehicle + driver-wise leaderboard
- P2: Fuel price alerts (spike notifications)
- P3: (done) PWA + offline receipt capture with sync


## Iteration 25 (24 Feb 2026) — Unified Timeline + revamped + Log menu
- ✅ **`GET /api/reports/timeline`** — multi-vehicle chronological history endpoint that fans out across `refuels`, `charging_sessions`, `service_logs`, `service_requests`, `service_bills`, and `vehicle_documents`. Respects tenant scope plus `assigned_vehicle_ids` for sub-users (drivers only see their assigned vehicles). Supports optional `vehicle_id`, `date_from`, `date_to`, `limit` (default 500, max 2000). Response includes per-event `vehicle` metadata, `record_type`, `quantity`, `amount`, `ai_alert`, and `category`.
- ✅ **`GET /api/reports/timeline-event/{record_type}/{event_id}`** — returns the full underlying record for a single card, including line items, OCR text, receipt URLs and component lists. Enforces the same account + assigned-vehicle scope so sub-users can't read foreign records via a guessed ID.
- ✅ **`/timeline` page** (`/app/frontend/src/pages/Timeline.jsx`) — new dedicated page with (1) `All Vehicles ▼` selector auto-populated from the caller's authorised fleet, (2) `All / Refuels / Charging / Service / Repairs / Bills / Documents` filter chips, (3) totals strip, (4) vertical-rail card list, (5) empty-state, (6) auto-refresh on window focus so brand-new refuels/charges/bills appear without a manual reload. Every card is clickable and opens a full-record modal.
- ✅ **`TimelineEventDetail` slide-over** (`/app/frontend/src/components/TimelineEventDetail.jsx`) — modal that fetches the underlying record and renders vehicle info, quick stats (date/odometer/amount/quantity), record-specific details (refuel, charging, service log, service request, service bill, document), line items, components, receipt attachment links, OCR extract, and any AI alert. Closes on ESC or overlay click.
- ✅ **Main-header nav** — `Timeline` now sits between `Garage` and `Add` in the desktop header. Mobile bottom bar swapped `Insights` → `Timeline` (Insights remains available from the desktop nav + Home page).
- ✅ **`+ Log` menu overhaul** (`/app/frontend/src/pages/AddHub.jsx`):
  - Removed **Log Service** and **Log Repair** (structured forms) as requested.
  - Kept/renamed: **Add Refuel** → `/new`, **Add Charging** → `/new/charging`, **Upload Service / Repair Bill** → `/log/upload-bill`, **Upload Document** → `/documents`.
  - Added **Service / Repair Request** → `/service` (existing approvals-driven Service page) — gated by `log_service OR log_repair` so drivers who can log either activity see the request card.
- ✅ **Verified end-to-end** (Playwright + curl): admin sees all 6 fleet vehicles + 26 events; kind-chip filter isolates card types; vehicle-picker scopes to a single vehicle (9 events for BM-0D09E); driver `driver1@test.com` sees only their 1 assigned vehicle and empty timeline; card click opens the detail modal with the full record. All 35 backend regression tests remain green.


- ✅ **Partial fuel-rate override MERGE fix** — `upgrade.py::rates_fuel` now layers the tenant override on top of the base city rate so `PUT /rates/fuel/override {city, petrol: 120}` no longer wipes Diesel/CNG for the tenant. Base is resolved from `city_fuel_prices` (global) → legacy `settings.fuel_prices` → empty.
- ✅ **Per-city scraper hardened** — `_scrape_price` now (1) rejects a redirect away from the requested city slug (Bengaluru → country page), (2) uses `<td><a>City</a></td><td>&#x20b9;PRICE</td>` table extraction, (3) reads the `<title>` value for city-specific pages (Rs. 111.21/Ltr etc.), (4) validates 30-250 INR band, and (5) tries goodreturns aliases (Bengaluru→bangalore, Gurugram→gurgaon, Kochi→cochin). Delhi now 102.12/95.2/83.09, Mumbai 111.21/97.83/86.00 — no more cross-city 111.21 leakage.
- ✅ **`sync_fuel_prices` no longer merges** the previous global settings doc into the response; only scraped keys are persisted per city with `estimated:false`, missing keys are simply absent instead of being carried over from another city.
- ✅ **Per-fuel URL fallback list** — CNG now tries the city-specific slug first (`cng-price-in-{city}.html`) then falls back to the national multi-city table.
- ✅ **Stripe Checkout (Emergent Flow B)** — `POST /api/payments/checkout` returns a `checkout_url` at `checkout.stripe.com/c/pay/cs_test_...`; `GET /api/subscription/order-preview?plan_id=pro&billing_cycle=monthly` returns base 299 / tax 53.82 / total 352.82; `GET /api/payments/status/{session_id}` activates the subscription on webhook success; free downgrade returns `activated:true` with no checkout URL. `STRIPE_API_KEY=sk_test_emergent` (Emergent-managed test mode) — never ask the user for a key.
- ✅ **Plan branding fixed** — DB plans renamed from `FuelTrack Pro/Business` to `RayFuel Pro/Business`; Login page hero swapped from FUELTRACK to RAYFUEL wordmark and copy.
- ✅ **Light theme contrast** — `Settings.jsx TabBtn` uses `var(--text-primary)` / `var(--text-secondary)` instead of hardcoded `text-white`; `FormInput` uses `var(--input-bg)` / `var(--input-border)` / `var(--input-fg)` so the Change-Password inputs render white-with-dark-text under Light appearance; `MobileAppPanel` and `CitySelector` migrated to CSS variables so they stop being dark blocks on a white page. Verified: `[data-testid="cp-current"]` reads `rgb(255,255,255)` bg / `rgb(15,15,15)` fg with `data-appearance="light"`.
- ✅ **LockedFeature wired** — `Insights.jsx` renders `LockedFeature` for `ai_ask`, `ai_insights`, `ai_annual_summary`. Go-Pro links updated to `/profile?tab=subscription#manage-subscription` so the hash survives the `/settings → /profile` redirect.
- ✅ **RBAC UI + backend** — `/rates/fuel/override` and `/subscription/request-upgrade` remain `require_admin`; the Settings tabs for Manage Subscription and Fuel & Energy are now hidden for non-admin roles (drivers no longer see the panels they can't use).
- ✅ **Appearance no longer leaks on logout** — `AuthContext.logout()` calls `resetAppearance()` which strips the light-mode CSS vars so the next user starts from theme dark.
- ✅ **LogService total auto-fill** — dirty-flag pattern (`totalDirty`) recomputes when labour/parts change until the user manually edits Total; entering Labour=1200 + Parts=3400 now writes Total=4600.
- ✅ **Testing** — 37/37 across `test_iter18_v3.py` (20) and `test_iter19_stripe.py` (17) green; frontend flows verified end-to-end (light theme, LockedFeature, Stripe redirect, single-city sync, appearance-on-logout, LogService dirty flag).


- ✅ Hardened every by-ID endpoint against cross-tenant IDOR:
  refuels/service-bills/service-logs/service-requests/documents/vehicles PUT/DELETE + related list/report queries now route through `scope(user, {...})`
- ✅ MFA challenge (`mfa_pending`) tokens rejected by BOTH `get_current_user` and `get_user_from_token` (the query-param /files auth path)
- ✅ Compound unique index `(account_id, number)` on `vehicles`; global `number_1` dropped — duplicate plates across tenants no longer 500
- ✅ Economy report averages, weekly-recap, service-reminders, vehicle-timeline now tenant-scoped
- ✅ `/api/account/delete` also removes tenant `subscriptions` + all member `password_resets`; `/api/super/stats` MRR excludes orphan subs
- ✅ Legacy `/api/admin/*` user-management + password-reset block fully tenant-scoped via new `_user_scope` / `_reset_scope` helpers (no more cross-tenant password takeover, list/suspend/delete/approve)
- ✅ `scope()` is now fail-closed (`__no_tenant__` sentinel) — a non-super user with no `account_id` sees nothing
- ✅ `/api/auth/register` (legacy) and `/api/auth/forgot-password` stamp `account_id` at insert time
- ✅ `POST /admin/users` as super_admin now requires an explicit target `account_id` (no more orphan users)
- ✅ Backend test coverage: 118/118 (`test_multitenant`, `test_tenant_security`, `test_tenant_security2`, `test_same_tenant_regression`, `test_iter13_patches`, `test_iter14_admin_scope`, `test_iter14_edge`, `test_mfa`, `test_mfa_queryauth`)

## Iteration 18 (20 Aug 2026) — Multi-tenant SaaS foundation (Phase 0 + 1)
### Tenant model
- ✅ New `accounts` collection. Every existing document (users, vehicles, refuels, service_*, vehicle_documents, notifications, push_subscriptions) got an `account_id` field via automatic startup migration.
- ✅ **Default Account** created and all legacy data assigned to it. The seeded admin becomes the Default Account's `account_owner`.
- ✅ JWT payload now carries `account_id` alongside `sub`, `email`, `role`. Login/signup both mint tenant-scoped tokens.

## Iteration 23 (26 Feb 2026) — Bespoke RayFuel launcher icon + splash
- ✅ **Bespoke mark** — bold "R" monogram in Cabinet-Grotesk-inspired Noto Sans Display Black on the Command Orange plate, with a subtle diagonal ray accent evoking motion/telemetry. Source `/app/frontend/public/brand/rayfuel-icon.svg` + rasterized 1024 layers (`rayfuel-foreground-1024.png`, `rayfuel-background-1024.png`, `rayfuel-icon-{square,round}-1024.png`).
- ✅ **Adaptive icon** properly split into foreground (transparent, R + rays) and background (solid `#FF5A1F`) layers, plus square + round legacy launchers for pre-Android 8. All mipmap densities regenerated (`mdpi/hdpi/xhdpi/xxhdpi/xxxhdpi`). Verified inside the signed release APK via `aapt dump resources`.
- ✅ **PWA icons refreshed** — `icon-192.png`, `icon-512.png`, `icon-maskable-512.png`, and `favicon.ico` all now use the new R mark so the browser tab, Chrome install-to-home-screen, and native app match.
- ✅ **Branded splash** — Ink-black `#0B0B0B` background, centered RayFuel plate + "RAYFUEL" wordmark + "EVERY DROP. EVERY KILOMETRE. MEASURED." tagline. Installed as `res/drawable/splash.png` + `drawable-port` + `drawable-land`.
- ✅ **Modern Android 12+ splash theme** — `AppTheme.NoActionBarLaunch` extended with `windowSplashScreenBackground` (ink black), `windowSplashScreenAnimatedIcon` (foreground R), and `windowSplashScreenIconBackgroundColor` (Command Orange). Falls back to the drawable on older Android.
- ✅ **Capacitor plugin config** — `plugins.SplashScreen` in `capacitor.config.json` set to fade out after 1.2s over the same `#0B0B0B` background so the transition to the app is seamless.
- ✅ **Rebuilt all 3 signed artifacts** — Release APK 4.7 MB, Release AAB 4.4 MB (Play-Store upload), Debug APK 6.8 MB. Signature unchanged (SHA-256 `E049…5B21`).


- ✅ **Release keystore** generated once at `/app/dist/keystore/rayfuel-release.jks` — 2048-bit RSA, SHA384withRSA, validity 10,000 days (until 2054-01-06), DN `CN=RayFuel, OU=Mobile Apps, O=Raybotix Digital, L=Ahmedabad, ST=Gujarat, C=IN`, SHA-256 `E0:49:59:A3:2A:E7:C5:BD:F6:96:01:C1:17:E1:BC:3F:FB:6D:09:A6:D8:40:5F:A3:7F:F0:4C:77:64:30:5B:21`. Credentials stored at `/app/dist/keystore/CREDENTIALS.txt` (chmod 600).
- ✅ **Gradle signing wired** — `android/app/build.gradle` reads `signingConfigs.release` from the git-ignored `android/keystore.properties`; falls back to the debug config when the file isn't present so `assembleDebug` still works anywhere.
- ✅ **Signed artifacts** at `/app/dist/`: `RayFuel-release.apk` (4.4 MB, Play-Store-ready sideload), `RayFuel-release.aab` (4.2 MB, upload to Play Console), `RayFuel-debug.apk` (6.9 MB, dev sideload). Signature verified with `apksigner verify --print-certs`.
- ✅ **Backend endpoints** updated: `GET /api/mobile/apk-info` (metadata for all channels), `GET /api/mobile/apk?channel=release|debug` (defaults to release), `GET /api/mobile/aab` (Play Store bundle).
- ✅ **Settings → Profile** panel exposes a "Download APK" and a "Download AAB" button; shows the channel + signed indicator; hides itself inside the native Capacitor app.
- ✅ **build script** `/app/scripts/build-apk.sh {debug|release|all}` produces every artifact with one command; documented in `/app/scripts/README-mobile.md` including Play Console publishing instructions.
- ⚠️ **User must back up** `/app/dist/keystore/rayfuel-release.jks` and `CREDENTIALS.txt` — losing them means updates cannot be published to the same Play Store listing. Both keystore paths are git-ignored.


- ✅ **Capacitor 7 shell** wrapping the existing React web build — same UI, same theme, same features, no code rewrite. Config at `/app/frontend/capacitor.config.json` (`appId: com.rayfuel.app`, `appName: RayFuel`, `webDir: build`, `androidScheme: https`).
- ✅ **Android platform** at `/app/frontend/android/` — targetSdk 35, minSdk 23, adaptive launcher icons generated from `public/icon-maskable-512.png`, colors themed to RayFuel command orange `#FF5A1F`, permissions: INTERNET, ACCESS_NETWORK_STATE, CAMERA, READ_MEDIA_IMAGES.
- ✅ **Working debug APK** at `/app/dist/RayFuel-debug.apk` (~6.9 MB) — bundles the web assets so it works offline for the shell and hits the deployed backend for data.
- ✅ **iOS platform** at `/app/frontend/ios/` scaffolded via `npx cap add ios`. Actual `.ipa` still needs Xcode/macOS to archive.
- ✅ **Public download endpoints** (`GET /api/mobile/apk-info`, `GET /api/mobile/apk`) — returns the APK with `Content-Disposition: attachment` + correct `application/vnd.android.package-archive` MIME.
- ✅ **Settings → Profile** gained a `MobileAppPanel` tile with a Download APK button. Auto-hides inside the native app (`window.Capacitor?.isNativePlatform`).
- ✅ **Toolchain (ARM64 pod)** — installed JDK 21 (Temurin), Android SDK cmdline-tools + platform-tools + platforms;android-34 + build-tools;34.0.0. `qemu-user-static` + aapt2 shim at `/root/android-shims/aapt2` so x86_64 build-tools run on ARM64. Documented in `/app/scripts/README-mobile.md`.
- ✅ **Rebuild** with a single command: `bash /app/scripts/build-apk.sh`.


- ✅ EV / PHEV / Hybrid powertrain on Vehicle; new **charging_sessions** collection with full CRUD + tenant-scoped indexes; delete-vehicle cascades to charging.
- ✅ **Vehicle Timeline** now merges Refuels + Charging + Services + Bills + Documents in one chronological table with a colour-coded event badge and per-kind range totals.
- ✅ **Ownership Costs** (`/api/reports/ownership-costs/{id}`) splits Operating (fuel + charging + service) vs full TCO (adds amortised insurance + straight-line depreciation from purchase_price/purchase_date/insurance_annual/depreciation_pct_annual). Frontend `OwnershipCostsCard` on VehicleDetail with Operating ⇆ TCO toggle.
- ✅ **Green km saved** (`/api/reports/green-km-saved`) — km, kWh, litres saved, kg CO₂ saved, ₹ saved per EV against a 18 km/l petrol baseline. Widget shown on Dashboard + Insights.
- ✅ **Ask RayFuel** — `/api/ai/ask` grounded natural-language chat powered by **Claude Sonnet 5** via `emergentintegrations`; every answer cites `records_used[]` and stores the turn in `ai_conversations` (tenant-scoped). Frontend chat with a *View records used* expander is available on Dashboard, Insights and per-vehicle.
- ✅ **AI vehicle insights** (`/api/ai/insights/{id}`) returns a strict JSON blob with health_score, health_explanation, mileage_anomalies, duplicate_refuels, repeated_repairs, premature_wear, cost_trend + service_interval_suggestion.
- ✅ **AI annual summary** (`/api/ai/annual-summary/{id}?year=Y`) produces a plain-english markdown recap of the year.
- ✅ **Subscription model** — extended `feature_flags`: `ai_ask`, `ai_insights`, `ai_annual_summary`, `ev_charging`, `tco_analytics`, `timeline_view`, `green_km_saved`, `themes`, `advanced_dashboard`, `fleet_reports`. Free / Pro / Business plans seeded and editable by super admin. `/ai/insights` + `/ai/annual-summary` gated behind their flags; a shared monthly cap (`ai_ask_limit`) meters ask + insights + annual across the whole month.
- ✅ **Themes** — new `ThemeContext` + `ThemeSwitcher` shipping four dark themes (Command Orange, Midnight Blueprint, Forest Sport, Crimson Track). Persisted in localStorage.
- ✅ **5-tab navigation** — Home / Garage / Add / Insights / Profile, with a lifted centre FAB on mobile and a redesigned Layout that lives on CSS variables so themes can re-skin the shell.
- ✅ **AddHub** — one hub screen for Refuel / Charging / Service / Bill / Document, EV entry gated by `ev_charging`.
- ✅ **Interactive Dashboard** — new View Reports + Insights CTAs and a persistent Log button; Green km saved + Ask RayFuel embedded.
- ✅ Bug fixes from iteration_15 review — TCO no longer zeroes on `<input type=date>` values, green-km never shows a negative saving, Daylight theme (broken contrast) replaced by Crimson.
- ✅ **Testing**: 149/149 backend tests green (`test_iter15_features`, `test_iter15_ai_cap`, `test_iter16_verify` + all iter11-14 regression suites). Frontend flows validated via Playwright screenshots.

- ✅ Every response from `/auth/me` and login exposes `is_admin` + `is_super_admin` booleans so the frontend never has to enumerate role strings.
- ✅ **6-role RBAC**: `super_admin`, `account_owner`, `account_admin`, `driver`, `viewer`, `accountant` (legacy `admin` → `account_owner`; legacy `user` → `driver`). `require_admin` now recognises owner + admin + super_admin.
- ✅ New helper `scope(user, extra)` — one-line tenant-filter injection. Applied to all high-risk queries: `/vehicles`, `/refuels`, `/service-requests`, `/service-bills`, `/service-logs`, `/vehicle-documents`, `/reports/summary`, `/reports/economy`, `/reports/vehicle-service-summary`, `/reports/vehicle-timeline`, `/reports/routine-analysis`, `/reports/service-reminders`, `/documents/expiring`, `/documents/status`.
- ✅ Verified isolation: a new signup sees 0 rows across every endpoint even though the DB holds 6 legacy vehicles and 88 L of legacy fuel data.

### Public signup + invitations
- ✅ `POST /api/auth/signup` — creates account + owner user + JWT in one shot. Requires acceptance of Terms + Privacy.
- ✅ `POST /api/members/invite` — Account Owner/Admin only. Issues a 7-day token; frontend copies the link to clipboard.
- ✅ `GET /api/invitations/{token}` — public preview showing account name, invited role.
- ✅ `POST /api/invitations/accept` — invitee sets password, joins tenant, receives JWT. New user is created scoped to the inviter's account.
- ✅ `GET /api/members`, `PATCH /api/members/{id}`, `DELETE /api/members/{id}` — manage roles / suspend / remove. Account Owner protected from modification/removal.

### Legal pages
- ✅ 12 slugs seeded (blank, editable): `terms`, `privacy`, `billing`, `refund`, `cookies`, `data-deletion`, `ai-disclaimer`, `aup`, `grievance`, `location`, `marketing`, `invited-member`.
- ✅ Public `GET /api/legal/{slug}` and `GET /api/legal`; Super Admin `PATCH /api/admin/legal/{slug}`.
- ✅ Operator config (`legal_entity`, `registered_address`, `support_email`, `grievance_contact`, `jurisdiction`, `effective_date`) editable by Super Admin, rendered as legal-page footer.
- ✅ Frontend `/legal/:slug` renders Markdown safely (headings, lists, links, emphasis) with a "not published yet" placeholder + support-email fallback.

### Self-service DPDP workflows
- ✅ `GET /api/account/export` — downloads a full JSON of every tenant document.
- ✅ `POST /api/account/delete` — owner-only, requires typing the owner's email to confirm; hard-deletes all tenant data and writes an `audit_events` row.

### Frontend
- ✅ New pages: `/signup` (public), `/invite/:token` (public), `/legal/:slug` (public).
- ✅ Settings gained new tabs: **Profile** (change password + push), **Account** (billing details, data export, danger zone / close account), **Members** (invitation flow, role editor, suspend/remove).
- ✅ Login page now points to `/signup` instead of the legacy `/register`.
- ✅ Layout, ProtectedRoute, Refuels, Service, Dashboard updated to use `user.is_admin` (works for all admin-tier roles).

### Super Admin
- ✅ New `super_admin` role with no `account_id`. Bootstrapped via `SUPER_ADMIN_EMAIL` / `SUPER_ADMIN_PASSWORD` env vars (defaults: superadmin@fueltrack.app / super123).
- ✅ `require_super_admin` gate applied to legal editors and operator config.

### Verified end-to-end via Playwright + curl
- Public signup → tenant + owner created; JWT includes account_id.
- Legacy admin migration: `admin@fueltrack.app` promoted to `account_owner` on Default Account, sees all legacy data.
- New tenant Rakesh: signup → members panel → invite driver → driver accepts → both users see the same (empty) tenant, zero legacy data.
- Dashboard for Rakesh reports ₹0 across day/week/month/year — no leakage.
- `/account/export` for Rakesh yields 2 users, 1 vehicle, 0 refuels (his own data only).

## Iteration 17 (11 Aug 2026) — Storage auto-fallback + PDF documents
- ✅ **Storage auto-fallback** — new `_effective_backend()` helper: when `STORAGE_BACKEND=emergent` but the Emergent Object Storage API is unreachable (no `EMERGENT_LLM_KEY` or `init_storage()` returns null), uploads/reads silently degrade to local disk. Also catches runtime 503s from Emergent and falls back on-the-fly. Result: self-hosted deployments (e.g. Hostinger) never see the "Object storage unavailable" error again.
- ✅ **PDF document uploads** — RC / Insurance / PUC now accept `application/pdf` alongside JPEG/PNG/WEBP. Max size raised to 15 MB. Gemini vision OCR passes the correct `mime_type` so it can read the PDF directly.
  - `_run_vision_ocr` gained a `mime_type` parameter (defaults to `image/jpeg`). PDF path skips the Emergent library (its `ImageContent` is image-only) and goes straight to the Google Gemini direct path if a `GOOGLE_API_KEY` is available.
- ✅ **ReceiptViewer** upgraded — auto-detects PDFs via content-type, shows a distinctive orange PDF thumb, opens PDFs in a full-screen iframe with an "Open in new tab" link.
- ✅ Verified: PDF upload returns 200 with correct `.pdf` file_path; VehicleDetail renders the PDF thumb in the Insurance card; auto-fallback confirmed via unit-style test (`_effective_backend()` = `local` when key empty).

## Iteration 16 (11 Aug 2026) — Fleet Documents Report
- ✅ **`GET /api/documents/status`** — new endpoint returning every vehicle plus its latest RC / Insurance / PUC with `days_left`, key highlight fields (registration_number, insurer, testing_center etc.) and a computed per-vehicle severity: `ok | warn | expired | missing | unknown`. Includes summary counts.
- ✅ **New `/documents` page (`FleetDocuments.jsx`)** — fleet-compliance dashboard for owners/admins:
  - 5 summary tiles: Total · All Good · Renewal Due · Expired · Missing Docs
  - Filter chips: All / Needs attention / Expired / Missing / All Good
  - Desktop: sortable table (Vehicle · RC · Insurance · PUC · Open)
  - Mobile: stacked cards with 3-column pill grid
  - Colour-coded pills — green (valid / on file), orange (renew ≤30d), red (expired), grey (missing) — with subtitle showing insurer/testing centre and expiry date
- ✅ Nav integration: **Docs** entry added to desktop top nav + **Fleet Documents** entry in mobile More sheet.
- ✅ Verified in preview — filters work, mixed-state rows render (renewing insurance next to missing PUC/RC on same vehicle), all pills tap through to the vehicle detail.

## Iteration 15 (11 Aug 2026) — PUC support · Document history · Manual editing
- ✅ **PUC as third doc type** — new OCR schema extracts certificate_number, registration_number, testing_center, fuel_type, issue_date, valid_upto, co_pct, hc_ppm, co2_pct, smoke_density, operator_name. Verified against a real Haryana PUC image: all 11 fields returned including CO 0.007%, HC 20 ppm, CO₂ 13.6%.
- ✅ **Document history preserved** — no more auto-delete. Every upload is appended; the newest per doc_type is auto-tagged **ACTIVE**, older versions collapse behind a "Show history" toggle marked **ARCHIVED**. Perfect for year-over-year comparisons.
- ✅ **Manual field editing** — each document card now has an Edit/Save/Cancel flow. Every OCR field (and the summary) is editable inline via `PATCH /api/documents/{doc_id}`. Save persists to Mongo and refreshes the display.
- ✅ **Unified reminder loop** — `_run_document_reminders()` handles both insurance (`policy_end`) and PUC (`valid_upto`) with the same 30-days / alternate-day cadence. Reminder text auto-labels "Insurance" vs "PUC". Notification kind: `insurance_reminder` or `puc_reminder`.
- ✅ **`GET /api/documents/expiring`** — combined feed for the Dashboard card. Legacy `/api/insurance/expiring` still returns insurance-only for older clients.
- ✅ Dashboard card renamed to **DOCUMENT RENEWALS**; each row shows the correct icon (Shield for insurance, Leaf for PUC), subtitle (insurer or testing centre), and expiry countdown.

## Iteration 14 (11 Aug 2026) — Vehicle Documents (RC + Insurance) with AI OCR + push
- ✅ **Vehicle Documents** — new `/api/vehicles/{vid}/documents/upload` accepts RC or Insurance images, calls Gemini vision with a doc-type-specific schema, saves parsed structured fields + a 2-3 line human summary. Latest-only per doc-type (replace on new upload).
  - RC fields extracted: registration_number, owner_name, chassis, engine, fuel_type, class, maker, model, colour, mfg year, registration_date, expiry_date, fitness_valid_upto
  - Insurance fields extracted: policy_number, insurer, insured_name, registration_number, policy_start, policy_end, premium, coverage_type, idv
- ✅ **Insurance renewal reminders** — daily background task; every 2 days within a 30-day window before `policy_end` (and up to 1 day after) it inserts an in-app notification + web push. `reminder_last_sent_at` prevents duplicate alerts.
- ✅ **Dashboard `Insurance Attention` card** — renders when any policy is <=30 days or expired.
- ✅ **Browser push notifications (VAPID)** — new endpoints `/api/push/vapid-public-key`, `/api/push/subscribe`, `/api/push/unsubscribe`, `/api/push/test`. Service worker gains `push` + `notificationclick` handlers. Settings → Account → **Push Alerts** panel lets users enable / test / disable.
- ✅ Verified end-to-end via Playwright + real Gemini call: RC upload extracted 13 fields for a Honda CB Shine RC image. Reminder loop notified admin: *"Insurance renewal reminder — SR10-549CC · Policy expires in 15 days on 2026-08-26."*
- ⚙️ Added env: `VAPID_PUBLIC_KEY`, `VAPID_PRIVATE_KEY`, `VAPID_CONTACT`. Added deps: `pywebpush`, `py-vapid`, `http-ece`.

## Iteration 13 (10 Aug 2026) — Portable storage + bottom tab bar
- ✅ **Bottom Tab Bar (mobile)** — Replaced hamburger with a fixed 5-tab bottom nav (Home · Refuels · **[+]** center FAB · Reports · More). Center FAB is elevated in orange for one-thumb refuel logging. "More" opens a bottom sheet with Service, Vehicles (admin), Settings, Sign out. Respects `env(safe-area-inset-bottom)` for iOS notch.
- ✅ **Pluggable object storage** — Refactored `put_object`/`get_object` in `server.py` to support three backends via `STORAGE_BACKEND` env var:
  - `emergent` (default) — original Emergent Object Storage
  - `local` — writes to `LOCAL_STORAGE_DIR` (default `/app/backend/uploads`), with directory-traversal guard and sibling `.ct` files preserving content-type
  - `s3` — S3-compatible (AWS S3, MinIO, Cloudflare R2, DO Spaces) via `boto3` — configured with `S3_ENDPOINT`, `S3_REGION`, `S3_BUCKET`, `S3_ACCESS_KEY`, `S3_SECRET_KEY`
- ✅ Verified: Emergent backend still returns 200 on upload; local backend put/get round-trip works; traversal payloads safely contained inside base dir.
- ✅ Desktop layout unaffected — top nav preserved, bottom tab bar hidden `md:hidden`.

## Iteration 12 (08 Aug 2026) — Google Gemini direct fallback + mobile nav
- ✅ **Mobile hamburger navigation** — Refuels/Reports/Service/Vehicles/Settings were previously unreachable on phones (`hidden md:flex` with no mobile alternative). Added a full-width mobile menu panel with all destinations + New Refuel CTA + Sign-out. Verified on 390×844 viewport.
- ✅ **OCR provider fallback** — Extracted a shared `_run_vision_ocr()` helper. Emergent LLM key is still the primary path; if it fails (invalid key / depleted balance) OR is unset, and `GOOGLE_API_KEY` is configured, the app falls back to calling Google Gemini directly via `google-genai` SDK (model configurable via `GEMINI_MODEL`, defaults to `gemini-flash-latest`). Applies to both receipt OCR and service-bill OCR.
- ✅ `.env` now includes `GOOGLE_API_KEY=""` placeholder.

## Iteration 11 (08 Aug 2026) — PWA installability verified
- ✅ Registered service worker in `src/index.js` (was missing in previous session despite handoff claiming otherwise)
- ✅ Verified via Playwright: `navigator.serviceWorker.getRegistrations()` returns 1 active registration at scope `/`
- ✅ Manifest reachable at `/manifest.json` with 3 icons (192/512/maskable-512), theme `#FF5A1F`, standalone display
- ✅ App shell (`/`, `/index.html`, `/manifest.json`) precached; API/POST requests bypass cache; navigations use network-first
- ✅ Console log confirms: `[PWA] Service worker registered: <scope>`

## Iteration 7 (03 Aug 2026) — Quick logs, TCO, timeline, reminders
- ✅ **Quick Routine log** — vehicle + odometer only (auto-titled "Routine service")
- ✅ **Quick Repair log** — vehicle + odometer + title only
- ✅ New Logs tab on Service page with vehicle + kind filters
- ✅ **Service Reminders** on Dashboard — computed from latest fuel odometer + last routine service log against per-vehicle interval (default 10,000 km / 6 months, editable per vehicle)
- ✅ **TCO ₹/km** stat tile (fuel + service ÷ km) on Vehicle Detail
- ✅ **Unified Timeline** on Vehicle Detail with date range picker (sorted by odometer) — merges fuel refuels, service logs and bills into one view with per-range totals
- ✅ **Routine cadence analysis** — avg km between routine services per vehicle
- ✅ **Bill ↔ Request matching** — dropdown in NewBillForm lists approved/completed requests for the selected vehicle; `service_request_id` persisted on the bill
- ✅ **Inline validation** in Quick Log for missing repair title
- ⚠️ Attempted OCR upgrade to Gemini 3.1 Pro; the preview endpoint returned 404 so reverted to the verified `gemini-3-flash-preview` for service bills
- ⏸ **Router refactor of server.py** — deferred (high effort, low user-visible value). Server is 1862 lines; still functionally healthy
- ✅ 53/54 backend pytest + all target frontend flows green

## Iteration 6 (03 Aug 2026) — Service requests, bill OCR, vehicle service history
- ✅ Driver service-request lifecycle: pending → approved / rejected → completed. Admin approves/rejects with optional note; driver notified in-app.
- ✅ **In-app notifications** — bell in header with unread badge; new-request notifies all admins; approve/reject notifies the driver.
- ✅ **Service bills** with Gemini 3 Flash OCR — camera-first upload extracts vehicle number, date, vendor, line items and total; falls back to manual entry with editable line items.
- ✅ Bills stored in Emergent object storage; served through the same `/api/files/{path}` proxy with owner/admin authz.
- ✅ Vehicle Detail now shows **SERVICE & REPAIR** stat tile + service history table with items breakdown + inline receipt viewer.
- ✅ Post-review fixes: `GET /service-bills` now scopes by user for non-admins (privacy); `approve`/`reject` accept empty POST body; notifications insert is failure-tolerant.
- ✅ 44/44 backend pytest + 100% frontend flows.

## Iteration 5 (28 Jul 2026) — Refuel range filter, Auto Sync, Recap, Economy averages
- ✅ Refuels page has a shared **date range picker** (7D/30D/90D/1Y/YTD/All/Custom) alongside the vehicle filter — combine to see one car's fills over any period
- ✅ **Auto fuel-price sync** — daily background task scrapes goodreturns.in for the configured city; admin can trigger manually via **Sync Now** in Settings → Fuel Prices; live-verified against Ahmedabad rates (Petrol/Diesel/CNG)
- ✅ **Weekly Recap card** on Dashboard (in-app, no email service required) — totals, best/worst mileage vehicle, top station, biggest fill-up
- ✅ **1W / 1M / 1Y period averages** for fuel economy on the Reports vehicle chart
- ✅ `GET /api/reports/economy/{id}` and `/api/refuels` accept `date_from`/`date_to`; new `GET /api/reports/weekly-recap`
- ✅ 37/37 backend pytest + 100% frontend flows (post cosmetic fix on sync response schema)

## Iteration 4 (28 Jul 2026) — Camera-first refuel, prevailing rates, dual-fuel
- ✅ Camera-first New Refuel: **Take Photo** (capture="environment") and **Choose from Photos** buttons
- ✅ Streamlined manual form: only Vehicle, Odometer, Date/Time, Total Amount are required; rate & litres are collapsed and auto
- ✅ Prevailing fuel prices per city (Ahmedabad defaults seeded) — auto-fills rate on New Refuel
- ✅ Admin **Fuel Prices** tab under Settings — edit Petrol/Diesel/CNG/EV rates
- ✅ Fuel type auto-locked from vehicle registration; dual-fuel `CNG+Petrol` vehicles get a per-refuel picker (Petrol or CNG)
- ✅ Live-computed litres from `amount ÷ rate`; user can still override by expanding the RATE & LITRES panel
- ✅ 100% test pass — 28/28 backend pytest + all frontend flows

## Iteration 3 (28 Jul 2026) — Admin, Auth, Reports, Vault
- ✅ Signup approval flow — new registrations land as `status=pending`, admin approves in Settings → Users
- ✅ Admin adds users directly (Settings → Users → Add User)
- ✅ Admin can set any user's password (admin/users/{id}/password)
- ✅ Change-password self-service (Settings → Account)
- ✅ Forgot-password flow (Login → /forgot → admin queue in Settings → Password Resets → fulfill/dismiss)
- ✅ Admin can PUT (edit) any refuel via RefuelEditModal; users can only delete their own; admin can delete any
- ✅ Date-range picker on Reports with 7D / 30D / 90D / 1Y / YTD / Custom presets
- ✅ "This Year" tile on Dashboard + `range_total` in report summary
- ✅ Receipt Vault — upload image at `/refuels/{id}/receipt`, stored in Emergent object storage; ReceiptViewer thumbnail + full-size modal in Refuels & VehicleDetail tables
- ✅ 100% test agent pass — 20/20 backend pytest, 12/12 Playwright flows
