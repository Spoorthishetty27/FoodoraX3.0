"""HTML page routes for authentication and role-protected dashboards."""

from flask import Blueprint, current_app, flash, jsonify, redirect, render_template, request, send_file, session, url_for
from flask_login import current_user, login_required, login_user, logout_user

from database.models import (
    Address,
    Collection,
    Donation,
    DonorProfile,
    FOOD_CATEGORIES,
    MealClaim,
    NGOProfile,
    Organisation,
    QUANTITY_UNITS,
    User,
    VERIFICATION_STATUSES,
)
from modules.address_service import (
    LocationError,
    get_authorized_map_data,
    get_primary_address,
    save_or_update_organisation_address,
)
from modules.analytics import (
    get_admin_impact_analytics,
    get_donor_analytics,
    get_ngo_analytics,
)
from modules.authentication import (
    AuthError,
    admin_required,
    authenticate_user,
    dashboard_endpoint_for_role,
    is_safe_redirect_url,
    limiter,
    register_user_and_organisation,
    roles_required,
)
from modules.collections import (
    CollectionError,
    confirm_distribution_and_complete,
    get_collection_for_user,
    list_collections_for_user,
    record_collection_failure,
    schedule_pickup_and_generate_otp,
    serialize_collection,
    verify_otp_and_collect,
)
from modules.donations import (
    DonationError,
    cancel_donation,
    cancel_meal_claim,
    claim_partial_meals,
    create_donation,
    get_donation_for_user,
    get_donor_dashboard_summary,
    list_donations_for_user,
    serialize_donation,
    update_donation,
)
from modules.food_safety import SAFETY_DISCLAIMER, VALID_STORAGE_CONDITIONS
from modules.matching import (
    MatchingError,
    accept_match,
    find_matches_for_donation,
    get_recommendations_for_donation,
    list_ngo_opportunities,
    reject_match,
)
from modules.ngo_verification import (
    ALLOWED_DOC_TYPES,
    NGOVerificationError,
    VALID_NGO_TYPES,
    VERIFICATION_MESSAGES,
    admin_decide_ngo,
    get_ngo_application,
    get_ngo_document_path,
    get_ngo_login_status_error,
    list_ngo_applications,
    register_ngo_application,
    serialize_ngo_application,
    submit_corrected_documents,
)
from modules.notifications import (
    NotificationError,
    get_unread_count,
    list_notifications_for_user,
    mark_all_notifications_read,
    mark_notification_read,
    serialize_notification,
)
from modules.onboarding import (
    OnboardingError,
    admin_approve_entity,
    admin_flag_entity,
    admin_reject_entity,
    get_ngo_sla_status,
    get_verification_doc_path,
    register_donor_onboarding,
    register_ngo_onboarding,
    static_admin_login,
)

pages_bp = Blueprint("pages", __name__)


@pages_bp.get("/")
def index():
    """Impact-Canvas architectural landing page backed by real FoodoraX SQLite data."""
    start_date = (request.args.get("start_date") or "").strip() or None
    end_date = (request.args.get("end_date") or "").strip() or None

    analytics = get_admin_impact_analytics(start_date=start_date, end_date=end_date)
    platform_metrics = {
        "verified_ngos": analytics["total_verified_ngos"],
        "registered_donors": analytics["total_registered_donors"],
        "available_donations": Donation.query.filter(
            Donation.status.in_(("Available", "Matched")),
            Donation.remaining_meals > 0,
        ).count(),
        "completed_donations": analytics["completed_donations"],
    }

    active_rows = (
        Donation.query.filter(
            Donation.status.in_(("Available", "Matched")),
            Donation.remaining_meals > 0,
        )
        .order_by(Donation.created_at.desc())
        .limit(14)
        .all()
    )

    live_listings = []
    area_totals: dict[str, int] = {}
    for d in active_rows:
        addr = d.pickup_address or (
            Address.query.filter_by(organisation_id=d.donor_org_id).first()
            if d.donor_org_id
            else None
        )
        area_name = (addr.area_locality if addr and addr.area_locality else (addr.city if addr else "Local Zone"))
        pin = d.pincode or (addr.pin_code if addr else "")
        meals_left = int(d.remaining_meals if d.remaining_meals is not None else d.total_meals or 0)
        area_totals[area_name] = area_totals.get(area_name, 0) + meals_left
        donor_type = (d.donor_organisation.donor_category if d.donor_organisation and d.donor_organisation.donor_category else "Verified Donor")
        donor_name = (d.donor_organisation.name if d.donor_organisation else "Verified Partner")
        live_listings.append(
            {
                "id": d.id,
                "food_name": d.food_name,
                "food_category": d.food_category,
                "quantity": d.quantity,
                "quantity_unit": d.quantity_unit,
                "total_meals": int(d.total_meals or meals_left or 1),
                "remaining_meals": meals_left,
                "donor_name": donor_name,
                "donor_type": donor_type,
                "area": area_name,
                "pincode": pin,
                "status": d.status,
            }
        )

    cat_totals: dict[str, float] = {}
    for d in Donation.query.filter(Donation.status != "Cancelled").all():
        cat_key = d.food_category or "prepared_meal"
        cat_totals[cat_key] = cat_totals.get(cat_key, 0.0) + float(d.quantity or 0.0)
    max_cat = max(cat_totals.values(), default=1.0) or 1.0
    category_breakdown = [
        {
            "category": k.replace("_", " ").title(),
            "raw_category": k,
            "quantity": round(v, 1),
            "pct": min(100, round((v / max_cat) * 100)),
        }
        for k, v in sorted(cat_totals.items(), key=lambda item: -item[1])[:5]
    ]

    max_area = max(area_totals.values(), default=1) or 1
    area_breakdown = [
        {
            "area": k,
            "servings": v,
            "pct": min(100, round((v / max_area) * 100)),
        }
        for k, v in sorted(area_totals.items(), key=lambda item: -item[1])[:6]
    ]

    return render_template(
        "index.html",
        platform_metrics=platform_metrics,
        analytics=analytics,
        live_listings=live_listings,
        category_breakdown=category_breakdown,
        area_breakdown=area_breakdown,
        start_date=start_date or "",
        end_date=end_date or "",
    )


@pages_bp.route("/register", methods=["GET", "POST"])
@limiter.limit("10 per minute", methods=["POST"])
def register_page():
    """Render and process donor/NGO registration form."""
    if current_user.is_authenticated:
        return redirect(url_for(dashboard_endpoint_for_role(current_user.role)))

    if request.method == "POST":
        role = request.form.get("role", "").strip().lower()
        form_payload = {
            "role": role,
            "full_name": request.form.get("full_name", ""),
            "email": request.form.get("email", ""),
            "phone": request.form.get("phone", ""),
            "password": request.form.get("password", ""),
            "preferred_language": request.form.get("preferred_language", "en"),
            "organisation_name": request.form.get("organisation_name", ""),
            "donor_category": request.form.get("donor_category", ""),
            "registration_number": request.form.get("registration_number", ""),
            "ngo_type": request.form.get("ngo_type", "trust"),
            "website": request.form.get("website", ""),
            "description": request.form.get("description", ""),
            "street_address": request.form.get("street_address", ""),
            "area_locality": request.form.get("area_locality", ""),
            "city": request.form.get("city", ""),
            "state": request.form.get("state", ""),
            "pin_code": request.form.get("pin_code", ""),
            "country": request.form.get("country", "India"),
            "max_capacity_portions": request.form.get("max_capacity_portions", ""),
        }
        if role == "ngo":
            files = request.files.getlist("documents")
            try:
                register_ngo_application(form_payload, files=files)
            except NGOVerificationError as err:
                flash(err.message, "error")
                return (
                    render_template(
                        "register.html",
                        form_data=form_payload,
                        ngo_types=VALID_NGO_TYPES,
                    ),
                    err.status_code,
                )
            flash(
                "Thank you for submitting your NGO registration and supporting certificate(s). "
                "Your certificates will be verified manually by our team, and your NGO will be "
                "officially registered under FoodoraX after the verification is completed.",
                "success",
            )
            return redirect(url_for("pages.login_page"))

        try:
            register_user_and_organisation(form_payload)
        except AuthError as err:
            flash(err.message, "error")
            return (
                render_template(
                    "register.html",
                    form_data=form_payload,
                    ngo_types=VALID_NGO_TYPES,
                ),
                err.status_code,
            )

        flash("Account created successfully. Please sign in to continue.", "success")
        return redirect(url_for("pages.login_page"))

    initial_role = request.args.get("role", "").strip().lower()
    initial_data = {"role": initial_role} if initial_role in {"donor", "ngo"} else {}
    return render_template(
        "register.html",
        form_data=initial_data,
        ngo_types=VALID_NGO_TYPES,
    )


@pages_bp.route("/login", methods=["GET", "POST"])
@limiter.limit("15 per minute", methods=["POST"])
def login_page():
    """Render and process login form."""
    if current_user.is_authenticated:
        return redirect(url_for(dashboard_endpoint_for_role(current_user.role)))

    if request.method == "POST":
        email = request.form.get("email", "")
        password = request.form.get("password", "")
        remember = request.form.get("remember") == "on"
        next_url = request.form.get("next") or request.args.get("next")

        try:
            user = authenticate_user(email=email, password=password)
        except AuthError as err:
            flash(err.message, "error")
            return render_template("login.html", email=email), err.status_code

        login_user(user, remember=remember)
        if user.role == "ngo":
            status_issue = get_ngo_login_status_error(user.organisation)
            if status_issue is not None:
                category = "info" if status_issue[0] in {"ngo_pending_verification", "ngo_under_review"} else "error"
                flash(status_issue[1], category)
            else:
                flash(f"Welcome back, {user.full_name}.", "success")
        else:
            flash(f"Welcome back, {user.full_name}.", "success")

        if is_safe_redirect_url(next_url):
            return redirect(next_url)
        return redirect(url_for(dashboard_endpoint_for_role(user.role)))

    return render_template("login.html", email="")


@pages_bp.post("/logout")
@login_required
def logout_page():
    """Log out the current user via CSRF-protected POST."""
    logout_user()
    session.pop("is_admin", None)
    session.pop("role", None)
    flash("You have been signed out safely.", "success")
    return redirect(url_for("pages.login_page"))


@pages_bp.get("/dashboard")
@login_required
def dashboard_redirect():
    """Redirect authenticated user to their role-specific dashboard."""
    return redirect(url_for(dashboard_endpoint_for_role(current_user.role)))


@pages_bp.route("/register/ngo", methods=["GET", "POST"])
@pages_bp.route("/join-ngo", methods=["GET", "POST"])
def register_ngo_page():
    """Multi-step Express 2-Hour SLA & Dual-OTP NGO onboarding wizard."""
    if current_user.is_authenticated:
        return redirect(url_for(dashboard_endpoint_for_role(current_user.role)))

    verified = session.get("verified_otps") or {}
    if request.method == "POST":
        if "additional_doc" not in request.files or not request.files["additional_doc"].filename:
            flash("Uploading a supporting document (PAN/Govt ID/Trust Deed) is required.", "error")
            return redirect(request.url)

        cert_file = request.files.get("certificate_doc") or request.files.get("documents")
        addl_file = request.files["additional_doc"]
        try:
            _user, org, ngo_profile = register_ngo_onboarding(
                request.form.to_dict(flat=True),
                cert_file=cert_file,
                supporting_file=addl_file,
            )
            return render_template(
                "register_ngo.html",
                submitted=True,
                ngo_profile=ngo_profile,
                organisation=org,
                form_data={},
                email_verified=False,
                phone_verified=False,
            ), 201
        except OnboardingError as err:
            flash(err.message, "error")
            return (
                render_template(
                    "register_ngo.html",
                    submitted=False,
                    form_data=request.form,
                    email_verified=bool(verified.get("email")),
                    phone_verified=bool(verified.get("phone")),
                ),
                err.status_code,
            )

    return render_template(
        "register_ngo.html",
        submitted=False,
        form_data={},
        email_verified=bool(verified.get("email")),
        phone_verified=bool(verified.get("phone")),
    )


@pages_bp.route("/register/donor", methods=["GET", "POST"])
def register_donor_page():
    """Multi-step Dual-OTP, Map Picker & Business Proof Food Donor onboarding wizard."""
    if current_user.is_authenticated:
        return redirect(url_for(dashboard_endpoint_for_role(current_user.role)))

    map_config = {
        "tile_url": current_app.config.get("MAP_TILE_URL", "https://tile.openstreetmap.org/{z}/{x}/{y}.png"),
        "attribution": current_app.config.get("MAP_ATTRIBUTION", "&copy; OpenStreetMap contributors"),
        "default_lat": float(current_app.config.get("MAP_DEFAULT_LAT", 12.9716)),
        "default_lon": float(current_app.config.get("MAP_DEFAULT_LON", 77.5946)),
    }

    verified = session.get("verified_otps") or {}
    if request.method == "POST":
        proof_file = request.files.get("business_proof_doc") or request.files.get("documents")
        try:
            _user, org, donor_profile = register_donor_onboarding(
                request.form.to_dict(flat=True),
                proof_file=proof_file,
            )
            return render_template(
                "register_donor.html",
                submitted=True,
                donor_profile=donor_profile,
                organisation=org,
                map_config=map_config,
                form_data={},
                email_verified=False,
                phone_verified=False,
            ), 201
        except OnboardingError as err:
            flash(err.message, "error")
            return (
                render_template(
                    "register_donor.html",
                    submitted=False,
                    map_config=map_config,
                    form_data=request.form,
                    email_verified=bool(verified.get("email")),
                    phone_verified=bool(verified.get("phone")),
                ),
                err.status_code,
            )

    return render_template(
        "register_donor.html",
        submitted=False,
        map_config=map_config,
        form_data={},
        email_verified=bool(verified.get("email")),
        phone_verified=bool(verified.get("phone")),
    )


@pages_bp.route("/admin/login", methods=["GET", "POST"])
def admin_login_page():
    """Static Admin Authentication validating against configured ADMIN_EMAIL and ADMIN_PASSWORD."""
    if session.get("is_admin") is True or (
        current_user.is_authenticated and current_user.role == "admin"
    ):
        return redirect(url_for("pages.admin_verifications_page"))

    if request.method == "POST":
        payload = request.get_json(silent=True) if request.is_json else request.form
        email = str((payload or {}).get("email", ""))
        password = str((payload or {}).get("password", ""))
        try:
            res = static_admin_login(email=email, password=password)
        except OnboardingError as err:
            if request.is_json:
                return jsonify({"error": {"code": err.code, "message": err.message}}), err.status_code
            flash(err.message, "error")
            return render_template("admin/login.html", email=email), 401
        if request.is_json:
            return jsonify(res), 200
        return redirect(url_for("pages.admin_verifications_page"))

    return render_template("admin/login.html", email="")


@pages_bp.get("/donor/dashboard")
@pages_bp.get("/donor/hub", endpoint="donor_hub")
@roles_required("donor")
def donor_dashboard():
    """Donor workspace (protected for role='donor')."""
    org = current_user.organisation
    summary = (
        get_donor_dashboard_summary(org.id)
        if org is not None
        else {
            "total_donations": 0,
            "available_donations": 0,
            "accepted_donations": 0,
            "completed_donations": 0,
            "recent_donations": [],
        }
    )
    donor_profile = DonorProfile.query.filter_by(user_id=current_user.id).first()
    batch_breakdown = [
        serialize_donation(d, viewer_user=current_user)
        for d in summary["recent_donations"]
    ]
    analytics = get_donor_analytics(org.id) if org is not None else {}
    collections = [serialize_collection(c) for c in list_collections_for_user(current_user)[:5]]
    return render_template(
        "donor_dashboard.html",
        organisation=org,
        donor_profile=donor_profile,
        summary=summary,
        batch_breakdown=batch_breakdown,
        analytics=analytics,
        collections=collections,
        donations=summary["recent_donations"],
    )


@pages_bp.route("/ngo/dashboard", methods=["GET", "POST"])
@roles_required("ngo")
def ngo_dashboard():
    """NGO workspace showing Express 2-Hr SLA countdown, partial meal claiming, and collections."""
    org = current_user.organisation
    if request.method == "POST":
        files = request.files.getlist("documents")
        notes = request.form.get("notes")
        doc_type = request.form.get("document_type", "other")
        try:
            submit_corrected_documents(
                current_user, files=files, notes=notes, document_type=doc_type
            )
            flash(
                "Your verification certificate(s) have been submitted for manual review. "
                "Your NGO will be officially registered under FoodoraX after the verification is completed.",
                "success",
            )
        except NGOVerificationError as err:
            flash(err.message, "error")
        return redirect(url_for("pages.ngo_dashboard"))

    ngo_profile = NGOProfile.query.filter_by(user_id=current_user.id).first()
    sla_status = get_ngo_sla_status(org, ngo_profile)
    status_issue = get_ngo_login_status_error(org)
    opportunities = []
    open_batches = []
    my_claims = []
    collections = []
    analytics = {}
    if org is not None and org.is_eligible_for_matching:
        try:
            opportunities = list_ngo_opportunities(current_user)
            available_donations, ngo_addr = list_donations_for_user(current_user)
            open_batches = [
                serialize_donation(d, viewer_user=current_user, viewer_ngo_address=ngo_addr)
                for d in available_donations
                if (d.remaining_meals if d.remaining_meals is not None else 1) > 0
            ]
            my_claims = (
                MealClaim.query.filter_by(ngo_org_id=org.id)
                .order_by(MealClaim.claimed_at.desc())
                .all()
            )
            collections = [serialize_collection(c) for c in list_collections_for_user(current_user)]
            analytics = get_ngo_analytics(org.id)
        except (MatchingError, CollectionError, DonationError):
            pass

    return render_template(
        "ngo_dashboard.html",
        organisation=org,
        ngo_profile=ngo_profile,
        sla_status=sla_status,
        ngo_details=serialize_ngo_application(org, include_audit=True) if org else None,
        status_message=status_issue[1] if status_issue else None,
        allowed_doc_types=ALLOWED_DOC_TYPES,
        opportunities=opportunities,
        open_batches=open_batches,
        my_claims=my_claims,
        collections=collections,
        analytics=analytics,
    )


@pages_bp.get("/admin/dashboard")
@admin_required
def admin_dashboard():
    """Administrator workspace (protected by admin_required)."""
    status_filter = request.args.get("status", "").strip() or None
    try:
        ngo_list = list_ngo_applications(status_filter=status_filter)
    except NGOVerificationError as err:
        flash(err.message, "error")
        ngo_list = list_ngo_applications()
        status_filter = None

    stats = {
        "total_users": User.query.count(),
        "total_donors": Organisation.query.filter_by(org_type="donor").count(),
        "total_ngos": Organisation.query.filter_by(org_type="ngo").count(),
        "pending_ngos": Organisation.query.filter(
            Organisation.org_type == "ngo",
            Organisation.verification_status.in_(("PENDING_VERIFICATION", "UNDER_REVIEW")),
        ).count(),
        "verified_ngos": Organisation.query.filter_by(
            org_type="ngo", verification_status="VERIFIED"
        ).count(),
        "total_donations": Donation.query.count(),
    }
    return render_template(
        "admin_dashboard.html",
        stats=stats,
        ngo_list=ngo_list,
        status_filter=status_filter,
        verification_statuses=VERIFICATION_STATUSES,
    )


@pages_bp.get("/admin/verifications")
@admin_required
def admin_verifications_page():
    """Unified Admin Review Panel for NGOs and Food Donors."""
    tab = request.args.get("tab", "pending_ngos")
    filter_state = request.args.get("filter", "pending")

    ngos = NGOProfile.query.order_by(NGOProfile.submitted_at.desc()).all()
    donors = DonorProfile.query.order_by(DonorProfile.created_at.desc()).all()
    legacy_ngos = (
        Organisation.query.filter_by(org_type="ngo")
        .order_by(Organisation.created_at.desc())
        .all()
    )

    if filter_state == "pending":
        filtered_ngos = [n for n in ngos if n.verification_status in {"pending", "pending_approval", "pending_verification", "needs_info"}]
        filtered_donors = [d for d in donors if d.verification_status in {"pending", "pending_approval", "pending_verification", "needs_info"}]
    elif filter_state == "verified":
        filtered_ngos = [n for n in ngos if n.verification_status == "approved"]
        filtered_donors = [d for d in donors if d.verification_status == "approved"]
    elif filter_state == "rejected":
        filtered_ngos = [n for n in ngos if n.verification_status == "rejected"]
        filtered_donors = [d for d in donors if d.verification_status == "rejected"]
    else:
        filtered_ngos = ngos
        filtered_donors = donors

    return render_template(
        "admin/verifications.html",
        tab=tab,
        filter_state=filter_state,
        ngo_profiles=filtered_ngos,
        donor_profiles=filtered_donors,
        legacy_ngos=legacy_ngos,
    )


@pages_bp.post("/admin/approve-ngo/<int:ngo_id>")
@admin_required
def admin_express_approve_ngo(ngo_id: int):
    """Instant/demo approval endpoint for Express 2-Hour SLA NGO onboarding."""
    try:
        admin_approve_entity(current_user, "ngo", ngo_id, notes="Express 2-hour verification approved.")
        flash("NGO verified and claiming rights activated.", "success")
    except OnboardingError as err:
        flash(err.message, "error")
    if request.is_json:
        return jsonify({"success": True}), 200
    return redirect(request.referrer or url_for("pages.admin_verifications_page"))


@pages_bp.post("/admin/approve/<entity_type>/<int:entity_id>")
@admin_required
def admin_approve_entity_route(entity_type: str, entity_id: int):
    """Approve an NGO or Food Donor application."""
    notes = request.form.get("notes") or (request.get_json(silent=True) or {}).get("notes")
    try:
        admin_approve_entity(current_user, entity_type, entity_id, notes=notes)
        flash(f"{entity_type.upper()} approved successfully.", "success")
    except OnboardingError as err:
        if request.is_json:
            return jsonify({"error": {"code": err.code, "message": err.message}}), err.status_code
        flash(err.message, "error")
    if request.is_json:
        return jsonify({"success": True}), 200
    return redirect(request.referrer or url_for("pages.admin_verifications_page"))


@pages_bp.post("/admin/reject/<entity_type>/<int:entity_id>")
@admin_required
def admin_reject_entity_route(entity_type: str, entity_id: int):
    """Reject an NGO or Food Donor application with feedback."""
    reason = request.form.get("rejection_reason") or request.form.get("reason") or (
        (request.get_json(silent=True) or {}).get("rejection_reason")
        or (request.get_json(silent=True) or {}).get("reason")
        or ""
    )
    try:
        admin_reject_entity(current_user, entity_type, entity_id, reason=reason)
        flash(f"{entity_type.upper()} application rejected.", "info")
    except OnboardingError as err:
        if request.is_json:
            return jsonify({"error": {"code": err.code, "message": err.message}}), err.status_code
        flash(err.message, "error")
    if request.is_json:
        return jsonify({"success": True}), 200
    return redirect(request.referrer or url_for("pages.admin_verifications_page"))


@pages_bp.post("/admin/ngos/<int:ngo_id>/flag")
@admin_required
def admin_flag_ngo_route(ngo_id: int):
    """Flag an NGO application as needing clarification."""
    notes = request.form.get("notes", "")
    try:
        admin_flag_entity(current_user, "ngo", ngo_id, notes=notes)
        flash("NGO flagged for clarification.", "info")
    except OnboardingError as err:
        flash(err.message, "error")
    return redirect(request.referrer or url_for("pages.admin_verifications_page"))


@pages_bp.get("/admin/verification-doc/<path:stored_filename>")
@admin_required
def admin_view_verification_doc(stored_filename: str):
    """Serve uploaded verification documents exclusively to authenticated admins."""
    try:
        path = get_verification_doc_path(stored_filename)
    except OnboardingError as err:
        flash(err.message, "error")
        return redirect(url_for("pages.admin_verifications_page"))
    return send_file(path, as_attachment=False)


@pages_bp.get("/admin/ngos/<int:ngo_id>")
@admin_required
def admin_ngo_detail_page(ngo_id: int):
    """Inspect a single NGO application, documents, and verification audit history."""
    try:
        org = get_ngo_application(ngo_id)
    except NGOVerificationError as err:
        flash(err.message, "error")
        return redirect(url_for("pages.admin_dashboard"))
    return render_template(
        "admin_ngo_detail.html",
        ngo=serialize_ngo_application(org, include_audit=True),
    )


@pages_bp.post("/admin/ngos/<int:ngo_id>/decision")
@admin_required
def admin_ngo_decision_page(ngo_id: int):
    """Process an admin verification action (under_review, approve, reject, request_documents, suspend)."""
    decision = request.form.get("decision", "")
    notes = request.form.get("notes", "")
    try:
        org = admin_decide_ngo(
            admin_user=current_user,
            ngo_org_id=ngo_id,
            decision=decision,
            notes=notes,
        )
        flash(f"NGO status updated to {org.verification_status}.", "success")
    except NGOVerificationError as err:
        flash(err.message, "error")
    return redirect(url_for("pages.admin_ngo_detail_page", ngo_id=ngo_id))


@pages_bp.get("/admin/ngos/<int:ngo_id>/documents/<int:doc_id>")
@admin_required
def admin_ngo_document_download(ngo_id: int, doc_id: int):
    """Admin-only protected download/preview of uploaded NGO documents."""
    try:
        doc, path = get_ngo_document_path(ngo_id, doc_id)
    except NGOVerificationError as err:
        flash(err.message, "error")
        return redirect(url_for("pages.admin_ngo_detail_page", ngo_id=ngo_id))
    return send_file(
        path,
        mimetype=doc.mime_type,
        as_attachment=False,
        download_name=doc.original_filename,
    )


@pages_bp.route("/map", methods=["GET", "POST"])
@login_required
def map_page():
    """Address management, interactive Leaflet map, and nearby verified NGOs."""
    org = current_user.organisation
    if request.method == "POST":
        if org is None:
            flash("Only Donor or NGO organisations have a pickup/collection address.", "error")
            return redirect(url_for("pages.map_page"))

        payload = {
            "building_or_org_name": request.form.get("building_or_org_name", ""),
            "street_address": request.form.get("street_address", ""),
            "area_locality": request.form.get("area_locality", ""),
            "landmark": request.form.get("landmark", ""),
            "city": request.form.get("city", ""),
            "state": request.form.get("state", ""),
            "pin_code": request.form.get("pin_code", ""),
            "country": request.form.get("country", "India"),
        }
        try:
            _address, geocode_result = save_or_update_organisation_address(org, payload)
        except LocationError as err:
            flash(err.message, "error")
            map_data = get_authorized_map_data(current_user)
            return render_template("map.html", map_data=map_data, form_data=payload), err.status_code

        if geocode_result["status"] == "resolved":
            flash("Address saved and geocoded internally.", "success")
        else:
            flash(
                geocode_result.get("error")
                or "Address saved, but coordinates could not be resolved yet.",
                "error",
            )
        return redirect(url_for("pages.map_page"))

    map_data = get_authorized_map_data(current_user)
    return render_template(
        "map.html",
        map_data=map_data,
        form_data=map_data.get("own_address") or {},
    )


def _extract_donation_form_payload(form) -> dict:
    payload = {
        "food_name": form.get("food_name", ""),
        "food_category": form.get("food_category", ""),
        "description": form.get("description", ""),
        "quantity": form.get("quantity", ""),
        "total_meals": form.get("total_meals", ""),
        "quantity_unit": form.get("quantity_unit", ""),
        "storage_conditions": form.get("storage_conditions", ""),
        "pickup_deadline": form.get("pickup_deadline", ""),
        "additional_instructions": form.get("additional_instructions", ""),
        "contact_name": form.get("contact_name", ""),
        "contact_phone": form.get("contact_phone", ""),
        "latitude": form.get("latitude", ""),
        "longitude": form.get("longitude", ""),
        "formatted_address": form.get("formatted_address", ""),
        "pincode": form.get("pincode", ""),
        "landmark_notes": form.get("landmark_notes", ""),
        "location_accuracy_meters": form.get("location_accuracy_meters", ""),
    }
    if form.get("address_mode") == "new":
        payload["address"] = {
            "building_or_org_name": form.get("building_or_org_name", ""),
            "street_address": form.get("street_address", ""),
            "area_locality": form.get("area_locality", ""),
            "landmark": form.get("landmark", ""),
            "city": form.get("city", ""),
            "state": form.get("state", ""),
            "pin_code": form.get("pin_code", ""),
            "country": form.get("country", "India"),
        }
    return payload


@pages_bp.get("/donations")
@login_required
def donations_list_page():
    """Donation history (Donor/Admin) or available surplus feed (verified NGO)."""
    try:
        donations, ngo_addr = list_donations_for_user(current_user)
        serialized = [
            serialize_donation(d, viewer_user=current_user, viewer_ngo_address=ngo_addr)
            for d in donations
        ]
        verification_blocked = False
    except DonationError as err:
        serialized = []
        verification_blocked = err.code == "ngo_not_verified"
        if not verification_blocked:
            flash(err.message, "error")

    return render_template(
        "donations_list.html",
        donations=serialized,
        verification_blocked=verification_blocked,
    )


@pages_bp.route("/donations/new", methods=["GET", "POST"])
@roles_required("donor")
def create_donation_page():
    """Create a surplus food donation with food safety and postal pickup address."""
    org = current_user.organisation
    saved_address = get_primary_address(org.id) if org else None
    map_config = {
        "tile_url": current_app.config.get("MAP_TILE_URL", "https://tile.openstreetmap.org/{z}/{x}/{y}.png"),
        "attribution": current_app.config.get("MAP_ATTRIBUTION", "&copy; OpenStreetMap contributors"),
        "default_lat": float(current_app.config.get("MAP_DEFAULT_LAT", 12.9716)),
        "default_lon": float(current_app.config.get("MAP_DEFAULT_LON", 77.5946)),
    }

    if request.method == "POST":
        payload = _extract_donation_form_payload(request.form)
        try:
            donation = create_donation(current_user, payload)
        except DonationError as err:
            flash(err.message, "error")
            return (
                render_template(
                    "donation.html",
                    mode="create",
                    form_data=request.form,
                    saved_address=saved_address,
                    map_config=map_config,
                    food_categories=FOOD_CATEGORIES,
                    quantity_units=QUANTITY_UNITS,
                    storage_conditions=VALID_STORAGE_CONDITIONS,
                    safety_disclaimer=SAFETY_DISCLAIMER,
                ),
                err.status_code,
            )

        flash("Surplus food donation created and listed as Available.", "success")
        return redirect(url_for("pages.donation_detail_page", donation_id=donation.id))

    return render_template(
        "donation.html",
        mode="create",
        form_data={},
        saved_address=saved_address,
        map_config=map_config,
        food_categories=FOOD_CATEGORIES,
        quantity_units=QUANTITY_UNITS,
        storage_conditions=VALID_STORAGE_CONDITIONS,
        safety_disclaimer=SAFETY_DISCLAIMER,
    )


@pages_bp.get("/donations/<int:donation_id>")
@login_required
def donation_detail_page(donation_id: int):
    """Display full donation details, safety warnings, matching results, and collection tracking."""
    try:
        donation, ngo_addr = get_donation_for_user(current_user, donation_id)
    except DonationError as err:
        return (
            render_template(
                "error.html",
                status_code=err.status_code,
                title="Donation Unavailable",
                message=err.message,
            ),
            err.status_code,
        )

    recommendations = []
    if current_user.role in {"donor", "admin"}:
        try:
            recommendations = get_recommendations_for_donation(current_user, donation_id)
        except MatchingError:
            recommendations = []

    collection_obj = Collection.query.filter_by(donation_id=donation_id).first()
    collection_data = None
    if collection_obj is not None:
        try:
            collection_data = serialize_collection(get_collection_for_user(current_user, collection_obj.id))
        except CollectionError:
            collection_data = None

    return render_template(
        "donation_detail.html",
        donation=serialize_donation(
            donation, viewer_user=current_user, viewer_ngo_address=ngo_addr
        ),
        recommendations=recommendations,
        collection=collection_data,
    )


@pages_bp.route("/donations/<int:donation_id>/edit", methods=["GET", "POST"])
@roles_required("donor", "admin")
def edit_donation_page(donation_id: int):
    """Edit an eligible donation."""
    try:
        donation, _ = get_donation_for_user(current_user, donation_id)
    except DonationError as err:
        flash(err.message, "error")
        return redirect(url_for("pages.donations_list_page"))

    if request.method == "POST":
        payload = _extract_donation_form_payload(request.form)
        payload.pop("address", None)
        try:
            update_donation(current_user, donation_id, payload)
        except DonationError as err:
            flash(err.message, "error")
            return (
                render_template(
                    "donation.html",
                    mode="edit",
                    donation=donation,
                    form_data=request.form,
                    saved_address=donation.pickup_address,
                    food_categories=FOOD_CATEGORIES,
                    quantity_units=QUANTITY_UNITS,
                    storage_conditions=VALID_STORAGE_CONDITIONS,
                    safety_disclaimer=SAFETY_DISCLAIMER,
                ),
                err.status_code,
            )

        flash("Donation updated successfully.", "success")
        return redirect(url_for("pages.donation_detail_page", donation_id=donation_id))

    initial = {
        "food_name": donation.food_name,
        "food_category": donation.food_category,
        "description": donation.description or "",
        "quantity": donation.quantity,
        "quantity_unit": donation.quantity_unit,
        "storage_conditions": donation.storage_conditions or "",
        "pickup_deadline": donation.pickup_deadline.strftime("%Y-%m-%dT%H:%M")
        if donation.pickup_deadline
        else "",
        "additional_instructions": donation.additional_instructions or "",
        "contact_name": donation.contact_name,
        "contact_phone": donation.contact_phone,
    }
    return render_template(
        "donation.html",
        mode="edit",
        donation=donation,
        form_data=initial,
        saved_address=donation.pickup_address,
        food_categories=FOOD_CATEGORIES,
        quantity_units=QUANTITY_UNITS,
        storage_conditions=VALID_STORAGE_CONDITIONS,
        safety_disclaimer=SAFETY_DISCLAIMER,
    )


@pages_bp.post("/donations/<int:donation_id>/cancel")
@roles_required("donor", "admin")
def cancel_donation_page(donation_id: int):
    """Cancel an eligible donation via CSRF-protected POST."""
    try:
        cancel_donation(current_user, donation_id)
    except DonationError as err:
        flash(err.message, "error")
        return redirect(url_for("pages.donation_detail_page", donation_id=donation_id))

    flash("Donation cancelled.", "success")
    return redirect(url_for("pages.donation_detail_page", donation_id=donation_id))


@pages_bp.post("/donations/<int:donation_id>/claim")
@roles_required("ngo")
def claim_meals_page(donation_id: int):
    """Claim partial or full meals from an active donation batch."""
    meals_requested = request.form.get("meals_requested", "")
    try:
        donation, claim = claim_partial_meals(current_user, donation_id, meals_requested)
        flash(
            f"Claimed {claim.claimed_meals} meal(s) from '{donation.food_name}'. "
            f"{donation.remaining_meals} meal(s) remaining in batch.",
            "success",
        )
    except DonationError as err:
        flash(err.message, "error")
    return redirect(request.referrer or url_for("pages.ngo_dashboard"))


@pages_bp.post("/claims/<int:claim_id>/cancel")
@roles_required("ngo")
def cancel_claim_page(claim_id: int):
    """Cancel a reserved meal claim and return meals to the pool."""
    try:
        donation, _claim = cancel_meal_claim(current_user, claim_id)
        flash(
            f"Claim cancelled. '{donation.food_name}' now has {donation.remaining_meals} meal(s) available.",
            "info",
        )
    except DonationError as err:
        flash(err.message, "error")
    return redirect(url_for("pages.ngo_dashboard"))


@pages_bp.post("/donations/<int:donation_id>/find-matches")
@roles_required("donor", "admin")
def find_matches_page(donation_id: int):
    try:
        res = find_matches_for_donation(donation_id, actor_user=current_user)
        count = len(res["recommendations"])
        if count:
            flash(f"Found {count} ranked verified NGO recommendation(s).", "success")
        else:
            flash("No eligible verified NGOs matched the current radius, category, and capacity filters.", "error")
    except MatchingError as err:
        flash(err.message, "error")
    return redirect(url_for("pages.donation_detail_page", donation_id=donation_id))


@pages_bp.post("/matches/<int:match_id>/accept")
@roles_required("ngo")
def accept_match_page(match_id: int):
    try:
        _match, col = accept_match(current_user, match_id)
        flash("Donation accepted! Schedule pickup and confirm handover OTP below.", "success")
        return redirect(url_for("pages.collection_detail_page", collection_id=col.id))
    except MatchingError as err:
        flash(err.message, "error")
        return redirect(url_for("pages.ngo_dashboard"))


@pages_bp.post("/matches/<int:match_id>/reject")
@roles_required("ngo")
def reject_match_page(match_id: int):
    reason = request.form.get("reason", "")
    try:
        reject_match(current_user, match_id, reason=reason)
        flash("Match recommendation declined; alternative matching checked.", "success")
    except MatchingError as err:
        flash(err.message, "error")
    return redirect(url_for("pages.ngo_dashboard"))


@pages_bp.get("/collections/<int:collection_id>")
@login_required
def collection_detail_page(collection_id: int):
    try:
        col = get_collection_for_user(current_user, collection_id)
    except CollectionError as err:
        return (
            render_template(
                "error.html",
                status_code=err.status_code,
                title="Collection Unavailable",
                message=err.message,
            ),
            err.status_code,
        )
    return render_template("collection_detail.html", collection=serialize_collection(col))


@pages_bp.post("/collections/<int:collection_id>/schedule")
@roles_required("donor", "ngo", "admin")
def schedule_collection_page(collection_id: int):
    try:
        _col, raw_otp = schedule_pickup_and_generate_otp(
            current_user,
            collection_id=collection_id,
            scheduled_pickup_at=request.form.get("scheduled_pickup_at"),
            notes=request.form.get("notes"),
            generate_otp=True,
        )
        if raw_otp:
            flash(f"Pickup scheduled. Handover OTP (share only at physical handover): {raw_otp}", "success")
    except CollectionError as err:
        flash(err.message, "error")
    return redirect(url_for("pages.collection_detail_page", collection_id=collection_id))


@pages_bp.post("/collections/<int:collection_id>/verify-otp")
@roles_required("donor", "ngo", "admin")
def verify_collection_otp_page(collection_id: int):
    qty_raw = request.form.get("collected_quantity")
    try:
        verify_otp_and_collect(
            current_user,
            collection_id=collection_id,
            raw_otp=request.form.get("otp", ""),
            collected_quantity=float(qty_raw) if qty_raw else None,
            notes=request.form.get("notes"),
        )
        flash("Handover OTP verified! Collection marked Collected.", "success")
    except (CollectionError, ValueError) as err:
        flash(getattr(err, "message", str(err)), "error")
    return redirect(url_for("pages.collection_detail_page", collection_id=collection_id))


@pages_bp.post("/collections/<int:collection_id>/fail")
@roles_required("donor", "ngo", "admin")
def fail_collection_page(collection_id: int):
    try:
        record_collection_failure(
            current_user,
            collection_id=collection_id,
            reason=request.form.get("reason", ""),
        )
        flash("Collection failure recorded.", "success")
    except CollectionError as err:
        flash(err.message, "error")
    return redirect(url_for("pages.collection_detail_page", collection_id=collection_id))


@pages_bp.post("/collections/<int:collection_id>/distribute")
@roles_required("ngo", "admin")
def distribute_collection_page(collection_id: int):
    try:
        confirm_distribution_and_complete(
            current_user,
            collection_id=collection_id,
            distributed_quantity=request.form.get("distributed_quantity", ""),
            notes=request.form.get("notes"),
            mark_completed=True,
        )
        flash("Distribution confirmed and donation completed!", "success")
    except CollectionError as err:
        flash(err.message, "error")
    return redirect(url_for("pages.collection_detail_page", collection_id=collection_id))


@pages_bp.route("/notifications", methods=["GET", "POST"])
@login_required
def notifications_page():
    if request.method == "POST":
        action = request.form.get("action")
        if action == "read_all":
            mark_all_notifications_read(current_user)
            flash("All notifications marked as read.", "success")
        elif request.form.get("notification_id"):
            try:
                mark_notification_read(current_user, int(request.form["notification_id"]))
            except (NotificationError, ValueError) as err:
                flash(getattr(err, "message", str(err)), "error")
        return redirect(url_for("pages.notifications_page"))

    items = [serialize_notification(n) for n in list_notifications_for_user(current_user)]
    return render_template(
        "notifications.html",
        notifications=items,
        unread_count=get_unread_count(current_user),
    )


@pages_bp.get("/impact")
def impact_page():
    start_date = request.args.get("start_date") or None
    end_date = request.args.get("end_date") or None
    role_analytics = {}
    if current_user.is_authenticated:
        if current_user.role == "donor" and current_user.organisation:
            role_analytics = get_donor_analytics(current_user.organisation.id)
        elif (
            current_user.role == "ngo"
            and current_user.organisation
            and current_user.organisation.is_eligible_for_matching
        ):
            role_analytics = get_ngo_analytics(current_user.organisation.id)

    platform_analytics = get_admin_impact_analytics(start_date=start_date, end_date=end_date)
    return render_template(
        "impact.html",
        platform=platform_analytics,
        role_analytics=role_analytics,
        start_date=start_date or "",
        end_date=end_date or "",
    )
