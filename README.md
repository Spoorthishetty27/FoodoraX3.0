# FoodoraX — Speak. Connect. Share.

FoodoraX is a surplus food redistribution platform connecting verified restaurants, hotels, bakeries, supermarkets, and college canteens with **verified NGOs** through dual-channel OTP onboarding, Express 2-Hour NGO certificate verification, live GPS/Leaflet location pinning, transparent rule-based NGO matching, partial meal claiming, and hashed OTP handover verification.

---

## 1. Key Platform Workflows

1. **Dual-OTP Registration & Strict Password Policy**
   - Separate multi-step wizards for NGOs (`/register/ngo`) and Food Donors (`/register/donor`) plus standard registration (`/register`).
   - Strict password rule enforced on both UI and server (`8-15` chars, `>= 1` uppercase letter, `>= 1` digit, `>= 1` special character).
2. **Express 2-Hour NGO Certificate Verification**
   - Certificate upload (`<= 5 MB` PDF/PNG/JPG), live 2-hour SLA countdown timer + 3-stage verification tracker on `/ngo/dashboard` (auto-switches to `"Under final human review"` when timer expires).
3. **Unified OTP Login & Two-Step Admin 2FA**
   - Role-based OTP sign-in (`/login`) for NGOs & Food Donors via Email or Phone `+91`.
   - Separate 2-step Administrator portal (`/admin/login`: email + password followed by phone OTP) gating `/admin/verifications`.
4. **Partial Meal Claiming & Live Map / GPS**
   - Verified NGOs can claim exact meal counts from open batches (`total_meals` / `remaining_meals`), releasing unused meals back on cancellation.
   - Live Leaflet + OpenStreetMap location picker (`/api/geo/reverse`, `/api/geo/search`) and privacy-protected `/map` markers.

---

## 2. How to Run in VS Code (Windows)

**Important:** Open the exact project folder in VS Code so the `.venv` virtual environment and `.vscode/launch.json` settings apply:

1. In VS Code, click **File -> Open Folder...** and select:
   `C:\Users\Spoorthi shetty\.gemini\antigravity\scratch\FoodoraX`
2. Press **`F5`** (or open **Run and Debug -> `FoodoraX: Run Website (127.0.0.1:5000)`**), **OR** run in the VS Code PowerShell terminal using `.venv`:

```powershell
.\.venv\Scripts\python.exe app.py
```

3. Open your browser to **`http://127.0.0.1:5000`**.

> [!NOTE]
> Running bare `python app.py` outside `.venv` fails with `ModuleNotFoundError: No module named 'flask_wtf'` if global Python lacks dependencies. Always use `.\.venv\Scripts\python.exe` (pre-configured in `.vscode/settings.json`).

### First-Time Database / Admin Setup (already initialized in `instance/foodorax.db`)

```powershell
.\.venv\Scripts\python.exe -m flask --app app db upgrade
.\.venv\Scripts\python.exe -m flask --app app create-admin --name "Platform Admin" --email "admin@foodorax.org" --phone "9123456789"
```

### Run Automated Tests (`pytest`)

```powershell
.\.venv\Scripts\python.exe -m pytest -v
```

---

## 3. Project File Structure

```text
FoodoraX/
├── .vscode/
│   ├── launch.json               # VS Code F5 Website & Pytest launch configs
│   └── settings.json             # Auto-selects .venv\Scripts\python.exe
├── app.py                        # Flask app factory, CLI commands, blueprints
├── config.py                     # Development / Testing / Production config
├── requirements.txt              # Python dependencies
├── .env.example                  # Environment variable template
├── database/
│   ├── __init__.py
│   ├── database.py               # SQLAlchemy + Flask-Migrate setup
│   └── models.py                 # All ORM tables, constraints, password validator
├── migrations/                   # Alembic schema revisions
├── modules/
│   ├── __init__.py
│   ├── address_service.py        # Geocoding, Nominatim reverse/search, Haversine
│   ├── analytics.py              # Donor, NGO, Admin analytics
│   ├── authentication.py         # Login, RBAC, @admin_required, strict passwords
│   ├── collections.py            # Handover OTP scheduling & verification
│   ├── donations.py              # Donation CRUD & atomic partial meal claiming
│   ├── food_safety.py            # Food safety disclaimers & human review flags
│   ├── matching.py               # Weighted NGO matching & atomic acceptance
│   ├── ngo_verification.py       # Document uploads & admin audit logs
│   ├── notifications.py          # User-scoped notifications
│   └── onboarding.py             # Dual-OTP, Express 2-hr SLA, Unified OTP & Admin 2FA
├── routes/
│   ├── __init__.py
│   ├── admin_routes.py           # /api/admin/*
│   ├── analytics_routes.py       # /api/analytics/*
│   ├── auth_routes.py            # /api/auth/* (login, register, OTP, admin 2FA)
│   ├── collection_routes.py      # /api/collections/*
│   ├── donation_routes.py        # /api/donations/* & /api/claims/*
│   ├── location_routes.py        # /api/locations/* & /api/geo/*
│   ├── matching_routes.py        # /api/matching/*
│   ├── ngo_routes.py             # /api/ngo/* (/api/ngo/verify-status)
│   ├── notification_routes.py    # /api/notifications/*
│   └── pages.py                  # Web HTML routes (/, /login, /register/*, /donor/*, /ngo/*, /admin/*)
├── static/
│   ├── css/style.css             # Monkeytype dark matte palette & Roboto Mono
│   ├── images/hero-community-meals.svg
│   └── js/
│       ├── location_picker.js    # Interactive Leaflet pin + Live GPS + Nominatim
│       ├── main.js               # Navigation toggle & UI helpers
│       ├── map.js                # Main OpenStreetMap view & donation markers
│       └── password_validation.js# Real-time strict password checklist
├── templates/
│   ├── admin/
│   │   ├── approvals.html        # Admin Verification Queue & Genuineness Checklist
│   │   └── login.html            # Two-Step Admin 2FA Sign-In
│   ├── base.html                 # Shared layout & navbar
│   ├── index.html                # Landing page & Donor->Matching->NGO flowchart
│   ├── login.html                # Unified OTP Login (NGO / Donor)
│   ├── register.html             # Unified registration form
│   ├── register_ngo.html         # 4-step NGO Express Onboarding wizard
│   ├── register_donor.html       # 4-step Donor Onboarding wizard with GPS map
│   ├── ngo_dashboard.html        # Express 2-hr SLA countdown + Partial meal claiming
│   ├── donor_dashboard.html      # Donor Hub & Meal Batch Allocation Breakdown
│   ├── donation.html             # Create/edit donation form (Prepared Time + GPS pin)
│   ├── donation_detail.html      # Donation & partial claim breakdown view
│   ├── donations_list.html       # Surplus feed & donation history
│   ├── collection_detail.html    # Pickup scheduling & OTP verification
│   ├── map.html                  # Interactive map & nearby verified NGOs
│   ├── notifications.html        # Notification feed
│   ├── impact.html               # Platform & role impact metrics
│   ├── admin_dashboard.html      # Legacy admin metrics & verification dashboard
│   ├── admin_ngo_detail.html     # NGO document inspection detail
│   └── error.html                # 400 / 403 / 404 / 500 template
└── tests/                        # 46 automated pytest tests
```
