"""Dashboard view – fetches data from the Flask API and renders metrics."""

import logging
import os
import re
from datetime import datetime, timezone as datetime_timezone
from statistics import median
from urllib.parse import urlencode

import requests
from django.conf import settings
from django.http import Http404
from django.shortcuts import redirect, render
from django.contrib.auth.decorators import login_required
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import UserCreationForm
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST, require_safe


from medical_advice_filter import DISCLAIMER, HEALTHCARE_REDIRECTS

logger = logging.getLogger(__name__)
ALLOWED_REQUEST_STATUSES = ("new", "in progress", "completed")
OUTSTANDING_REQUEST_STATUSES = ("new", "in progress")
MIN_WAIT_OBSERVATIONS = 5

# Base URL for the Flask backend API (readable via DJANGO_FLASK_API_URL env var).
API_BASE = os.environ.get(
    "DJANGO_FLASK_API_URL",
    getattr(settings, "FLASK_API_URL", "http://127.0.0.1:5000/api"),
)


@require_http_methods(["GET", "HEAD", "POST"])
def register(request):
    if request.user.is_authenticated:
        return redirect("dashboard:public_home")

    form = UserCreationForm(request.POST if request.method == "POST" else None)
    if form.is_valid():
        try:
            with transaction.atomic():
                form.save()
        except IntegrityError:
            if not get_user_model().objects.filter(
                username=form.cleaned_data["username"]
            ).exists():
                raise
            form.add_error("username", "A user with that username already exists.")
        else:
            return redirect("dashboard:public_login")

    return render(request, "dashboard/public_account.html", {
        "form": form,
        "registering": True,
    })


@login_required(login_url="dashboard:public_login")
def public_home(request):
    # Staff who used the public login still need a route into the dashboard.
    if request.user.groups.filter(name="Heat Shield Staff").exists():
        return redirect("dashboard:index")
    return render(request, "dashboard/public_account.html")


class FlaskApiAuthError(Exception):
    """Flask rejected the dashboard staff token (HTTP 401/403)."""

    def __init__(self, status_code):
        self.status_code = status_code
        super().__init__(f"Flask API returned HTTP {status_code}")


class FlaskApiNotFound(Exception):
    """Flask reported that the requested resource does not exist (HTTP 404)."""


class FlaskApiUnavailable(Exception):
    """Flask was unreachable, timed out, or returned a server error."""


def _get_json(path, *, token=None):
    """Fetch JSON from the Flask API.

    Staff read routes require a Bearer token (GDPR / production).
    Authentication failures raise ``FlaskApiAuthError`` so views can show
    403 instead of a misleading 404. Missing resources raise
    ``FlaskApiNotFound``. Upstream outages raise ``FlaskApiUnavailable``.
    """
    headers = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        params = {"include": "first_started_at"} if path == "/requests" else None
        resp = requests.get(
            f"{API_BASE}{path}",
            params=params,
            headers=headers or None,
            timeout=5,
        )
        if resp.status_code == 200:
            return resp.json()
        if resp.status_code in (401, 403):
            logger.warning(
                "Flask API denied %s%s (status %s)",
                API_BASE,
                path,
                resp.status_code,
            )
            raise FlaskApiAuthError(resp.status_code)
        if resp.status_code == 404:
            raise FlaskApiNotFound(
                f"Flask API resource not found at {API_BASE}{path}"
            )
        logger.warning(
            "Flask API unavailable at %s%s (status %s)",
            API_BASE,
            path,
            resp.status_code,
        )
        raise FlaskApiUnavailable(
            f"Flask API returned HTTP {resp.status_code} for {path}"
        )
    except (FlaskApiAuthError, FlaskApiNotFound, FlaskApiUnavailable):
        raise
    except (requests.RequestException, ValueError) as exc:
        logger.warning("Flask API unreachable at %s%s", API_BASE, path)
        raise FlaskApiUnavailable(
            f"Flask API unreachable at {API_BASE}{path}"
        ) from exc

def _requests_path(status="", priority="", area="", category="", q=""):
    """Build /requests path with optional Flask filter query params (US07b)."""
    params = {}
    for key, value in (
        ("status", status),
        ("priority", priority),
        ("area", area),
        ("category", category),
        ("q", q),
    ):
        if isinstance(value, str) and value.strip():
            params[key] = value.strip()
    if not params:
        return "/requests"
    return f"/requests?{urlencode(params)}"


def _get_request_list(path, *, token=None):
    try:
        rows = _get_json(path, token=token)
    except (FlaskApiNotFound, FlaskApiUnavailable):
        return None
    if not isinstance(rows, list) or any(
        not isinstance(row, dict) or type(row.get("id")) is not int or row["id"] < 1
        for row in rows
    ):
        return None
    return rows


def _normalise_request_area(row):
    """Trim the API's plain-text area, leaving escaping to the template."""
    area = row.get("area")
    return area.strip() if isinstance(area, str) else ""


def _support_demand(rows):
    """Count the full queue by case-insensitive area and request category."""
    groups = {}
    for row in rows:
        area = _normalise_request_area(row)
        category = row.get("category")
        status = row.get("status")
        if (
            not area
            or not isinstance(category, str) or not category.strip()
            or status not in ALLOWED_REQUEST_STATUSES
        ):
            return None

        category = category.strip()
        key = (area.casefold(), category)
        group = groups.setdefault(
            key, {"area": area, "category": category, "total": 0, "outstanding": 0}
        )
        group["total"] += 1
        group["outstanding"] += status in OUTSTANDING_REQUEST_STATUSES
    return [groups[key] for key in sorted(groups)]


def _wait_minutes(row, now):
    created = row.get("created_at")
    started = row.get("first_started_at")
    if not all(
        isinstance(value, str) and len(value) >= 19 and value[10] in (" ", "T")
        for value in (created, started)
    ):
        return None
    try:
        created = datetime.fromisoformat(created)
        started = datetime.fromisoformat(started)
        # Existing creation timestamps have no offset but were written in UTC.
        if created.utcoffset() is None:
            created = created.replace(tzinfo=datetime_timezone.utc)
        if started.utcoffset() is not None and created <= started <= now:
            return (started - created).total_seconds() / 60
    except (ValueError, OverflowError):
        pass
    return None


def _waiting_times(rows, now):
    """Report historical time to first processing for areas with new requests."""
    groups = {}
    for row in rows:
        area = _normalise_request_area(row)
        status = row.get("status")
        if not area or status not in ALLOWED_REQUEST_STATUSES:
            return None
        group = groups.setdefault(
            area.casefold(), {"area": area, "pending": 0, "observations": []}
        )
        group["pending"] += status == "new"
        minutes = _wait_minutes(row, now)
        if minutes is not None:
            group["observations"].append(minutes)

    estimates = []
    for _, group in sorted(groups.items()):
        if group["pending"]:
            observations = group["observations"]
            estimates.append({
                "area": group["area"],
                "pending": group["pending"],
                "sample_size": len(observations),
                "minutes": median(observations) if len(observations) >= MIN_WAIT_OBSERVATIONS else None,
            })
    return estimates


def _centre_occupancy(rows):
    if not isinstance(rows, list):
        return None

    centres = []
    for row in rows:
        if not isinstance(row, dict):
            return None
        capacity = row.get("capacity")
        available = row.get("spaces_available")
        if (
            type(capacity) is not int or capacity <= 0
            or type(available) is not int or not 0 <= available <= capacity
        ):
            return None

        occupied = capacity - available
        status = row.get("status")
        status = status.casefold() if isinstance(status, str) else ""
        if status == "open" and available == 0:
            status = "full"
        centres.append({
            **row,
            "status": status if status in ("open", "full", "closed") else "unknown",
            "occupied": occupied,
            "utilisation_pct": round(occupied / capacity * 100, 1),
        })
    return centres


def _dashboard_refresh_seconds():
    value = settings.DASHBOARD_REFRESH_SECONDS
    if type(value) is int or isinstance(value, str):
        try:
            seconds = int(value)
        except ValueError:
            pass
        else:
            if 5 <= seconds <= 3600:
                return seconds
    return 30


@never_cache
@login_required
@require_safe
def index(request):
    """Render the searchable Heat Shield dashboard for authorised staff."""
    if not request.user.groups.filter(
        name="Heat Shield Staff"
    ).exists():
        raise PermissionDenied(
            "You are not authorised to access the Heat Shield dashboard."
        )
    # US07b filter / search inputs (GET form on the dashboard).
    status = request.GET.get("status", "")
    priority = request.GET.get("priority", "")
    area = request.GET.get("area", "")
    search_query = request.GET.get("q", "")
    filters_active = any(
        isinstance(value, str) and value.strip()
        for value in (status, priority, area, search_query)
    )
    # Metrics stay based on the full queue (US07a behaviour).
    api_token = get_staff_api_token(request.user)
    try:
        all_requests = _get_request_list("/requests", token=api_token)
        demand = None if all_requests is None else _support_demand(all_requests)
        now = timezone.now()
        waiting_times = (
            None if all_requests is None else _waiting_times(all_requests, now)
        )
        data_unavailable = demand is None or waiting_times is None
        if all_requests is None:
            all_requests = []

        # Queue: reuse the full list when no Flask filters are set (avoid a
        # second fetch). Free-text ``q`` is a Flask API filter.
        api_filters = any(
            isinstance(value, str) and value.strip()
            for value in (status, priority, area, search_query)
        )
        if api_filters:
            queue_path = _requests_path(
                status=status, priority=priority, area=area, q=search_query
            )
            requests_data = _get_request_list(queue_path, token=api_token)
            if requests_data is None:
                data_unavailable = True
                requests_data = []
        else:
            requests_data = list(all_requests)

        # Count requests by status (from full dataset).
        total_requests = len(all_requests)
        new_count = sum(1 for r in all_requests if r.get("status") == "new")
        in_progress_count = sum(
            1 for r in all_requests if r.get("status") == "in progress"
        )
        completed_count = sum(
            1 for r in all_requests if r.get("status") == "completed"
        )
        outstanding_count = new_count + in_progress_count

        # Fetch cooling centres from Flask API (staff-only reads).
        try:
            centres = _centre_occupancy(
                _get_json("/centres", token=api_token)
            )
        except (FlaskApiNotFound, FlaskApiUnavailable):
            centres = None
        centres_unavailable = centres is None
        if centres_unavailable:
            data_unavailable = True
            centres = []
        try:
            ai_status = _get_json("/llm/status", token=api_token)
        except (FlaskApiNotFound, FlaskApiUnavailable):
            # Dashboard stays up when AI status cannot be checked.
            ai_status = None
    except FlaskApiAuthError as exc:
        raise PermissionDenied(
            "Staff API credentials were rejected by the support service."
        ) from exc

    if not isinstance(ai_status, dict) or ai_status.get("mode") not in ("mock", "live"):
        ai_notice_reason = "unknown"
    elif ai_status.get("mode") != "live" or ai_status.get("availability") == "not_configured":
        ai_notice_reason = "not_configured"
    elif ai_status.get("availability") == "unavailable":
        ai_notice_reason = "unavailable"
    elif ai_status.get("availability") == "available":
        ai_notice_reason = None
    else:
        ai_notice_reason = "unverified"

    total_capacity = sum(centre["capacity"] for centre in centres)
    total_available = sum(centre["spaces_available"] for centre in centres)
    total_occupied = total_capacity - total_available
    overall_utilisation = (
        round((total_occupied / total_capacity * 100), 1) if total_capacity > 0 else 0.0
    )

    context = {
        "total_requests": total_requests,
        "outstanding_count": outstanding_count,
        "new_count": new_count,
        "in_progress_count": in_progress_count,
        "completed_count": completed_count,
        "requests_data": requests_data,
        "demand": demand,
        "demand_unavailable": demand is None,
        "waiting_times": waiting_times,
        "waiting_times_unavailable": waiting_times is None,
        "min_wait_observations": MIN_WAIT_OBSERVATIONS,
        "centres": centres,
        "centres_unavailable": centres_unavailable,
        "ai_manual_mode": ai_notice_reason is not None,
        "ai_notice_reason": ai_notice_reason,
        "total_capacity": total_capacity,
        "total_occupied": total_occupied,
        "total_available": total_available,
        "overall_utilisation_pct": overall_utilisation,
        "refresh_seconds": _dashboard_refresh_seconds(),
        "data_unavailable": data_unavailable,
        "updated_at": now,
        # US07b form state
        "filter_status": status,
        "filter_priority": priority,
        "filter_area": area,
        "search_query": search_query,
        "filters_active": filters_active,
    }

    return render(request, "dashboard/index.html", context)


def get_staff_api_token(user):
    """Retrieve a staff-specific API credential from the environment."""

    if not user.is_authenticated or not user.is_active:
        return None

    if not user.groups.filter(
        name="Heat Shield Staff"
    ).exists():
        return None

    # Require canonical usernames to avoid ambiguous mappings.
    username = getattr(user, "username", None)
    if not isinstance(username, str) or not re.fullmatch(
        r"[a-z][a-z0-9_]{0,79}", username
    ):
        return None

    variable_name = (
        f"HEATSHIELD_API_TOKEN_{username.upper()}"
    )

    return os.environ.get(variable_name)


TRIAGE_FIELDS = ("summary", "category", "priority", "rationale", "support_option")
TRIAGE_CATEGORIES = ("welfare", "cooling", "practical-assistance", "medical")
TRIAGE_PRIORITIES = ("low", "medium", "high", "critical")
TRIAGE_LIMITATIONS = {
    "external_calls_disabled": "External AI calls are disabled. Review this fallback before applying any decision.",
    "rate_limit": "The provider rate limit was reached. A fallback was used.",
    "timeout": "The AI provider timed out. A fallback was used.",
    "provider_error": "The AI provider was unavailable. A fallback was used.",
    "invalid_provider_response": "The provider response could not be validated. A rule-based fallback was used.",
}


def _triage_api(token, method, path, payload=None):
    try:
        response = requests.request(
            method, f"{API_BASE}{path}", json=payload,
            headers={"Authorization": f"Bearer {token}"}, timeout=15,
        )
        status = response.status_code
        if status in (200, 201):
            return response.json(), status, None
        if status == 422:
            blocked = response.json()
            if (
                isinstance(blocked, dict) and blocked.get("blocked") is True
                and blocked.get("filter") == "medical_advice" and blocked.get("source") == "triage"
            ):
                # Use the trusted local guidance, never links supplied by an API response.
                return {"disclaimer": DISCLAIMER, "redirects": HEALTHCARE_REDIRECTS}, 422, (
                    "AI processing was blocked for this request. You can write a staff assessment."
                )
        if status == 409:
            conflict = response.json()
            if isinstance(conflict, dict) and conflict.get("code") == "request_review_stale":
                return None, 409, "The confirmed request changed or has no recorded review version. Open the request and save a new assessment."
        messages = {
            400: "The assessment is invalid or incomplete. Review the required fields before applying it.",
            403: "Staff API authorisation was rejected.",
            404: "The request or draft could not be found.",
            409: "The draft changed or is no longer open. Review the latest version before trying again.",
            422: "AI processing was blocked for this request. You can write a staff assessment.",
        }
        if status == 401:
            status = 403
        return None, status, messages.get(status, "The triage service is unavailable. Try again when it is available.")
    except (requests.RequestException, ValueError):
        logger.warning("Unable to read the triage API response")
        return None, 503, "The triage service is unavailable. Try again when it is available."


def _valid_triage_listing(drafts, request_id):
    if not isinstance(drafts, list):
        return False
    ids = set()
    for draft in drafts:
        if (
            not isinstance(draft, dict)
            or type(draft.get("id")) is not int or draft["id"] <= 0 or draft["id"] in ids
            or type(draft.get("revision")) is not int or draft["revision"] < 0
            or draft.get("request_id", request_id) != request_id
            or type(draft.get("request_review_current", True)) is not bool
            or draft.get("original_snapshot_state") not in (None, "available", "missing", "unreadable")
            or draft.get("status") not in ("pending_review", "approved", "rejected", "abandoned")
        ):
            return False
        ids.add(draft["id"])
        original = draft.get("original_recommendation")
        if original is not None and (
            not isinstance(original, dict)
            or not isinstance(original.get("fallback_reason"), (str, type(None)))
            or not isinstance(original.get("missing_fields", []), list)
            or any(not isinstance(field, str) for field in original.get("missing_fields", []))
        ):
            return False
    return True


def _triage_action(request, request_id, drafts, token):
    action = request.POST.get("action")
    root = f"/requests/{request_id}/triage"
    fields = {field: request.POST.get(field, "") for field in TRIAGE_FIELDS}
    if action == "generate":
        return _triage_api(token, "POST", root)
    if action == "manual":
        return _triage_api(token, "POST", f"{root}/assessments", fields)
    draft = next((row for row in drafts if str(row["id"]) == request.POST.get("draft_id")), None)
    if draft is None or action not in ("save", "approve", "reject", "abandon"):
        return None, 400, "Select a valid draft and review action."
    if request.POST.get("revision") != str(draft["revision"]):
        return None, 409, "The draft changed. Review the latest version before trying again."
    payload = {"revision": draft["revision"]}
    path = f"/triage-drafts/{draft['id']}"
    if action == "save":
        payload.update(fields)
        if request.POST.get("info_confirmed") == "on":
            payload.update(incomplete=False, missing_fields=[])
        return _triage_api(token, "PATCH", path, payload)
    return _triage_api(token, "POST", f"{path}/{action}", payload)

def _duplicate_staff_token(user):
    if not user.is_active or not user.groups.filter(name="Heat Shield Staff").exists():
        raise PermissionDenied("You are not authorised to review duplicate requests.")
    return get_staff_api_token(user)


DUPLICATE_API_UNAVAILABLE = "The duplicate review service is unavailable."


def _duplicate_api(token, path, payload=None):
    if not token:
        return None, "Staff API authorisation is unavailable.", 503
    try:
        url = f"{API_BASE}{path}"
        headers = {"Authorization": f"Bearer {token}"}
        response = (requests.get(url, headers=headers, timeout=5) if payload is None
                    else requests.post(url, headers=headers, json=payload, timeout=5))
        if response.status_code == 200:
            return response.json(), None, 200
        if response.status_code in (400, 404, 409):
            error = response.json().get("error")
            if isinstance(error, str):
                return None, error, response.status_code
        if response.status_code in (401, 403):
            return None, "Staff API authorisation was rejected.", 403
    except (requests.RequestException, ValueError, AttributeError):
        logger.warning("Duplicate review API request failed")
    return None, DUPLICATE_API_UNAVAILABLE, 503


def _duplicate_has_id(row, key="id"):
    return isinstance(row, dict) and type(row.get(key)) is int and row[key] > 0


def _valid_duplicate_submissions(rows):
    return isinstance(rows, list) and all(
        _duplicate_has_id(row)
        and isinstance(row.get("bookings", []), list)
        and all(_duplicate_has_id(booking) for booking in row.get("bookings", []))
        for row in rows
    )


def _valid_duplicate_queue(queue):
    return isinstance(queue, list) and all(
        _duplicate_has_id(flag)
        and _valid_duplicate_submissions(flag.get("requests"))
        and all(_valid_duplicate_submissions(row.get("originals", [])) for row in flag["requests"])
        for flag in queue
    )


def _duplicate_history_data(token, request_id):
    history, error, status = _duplicate_api(token, f"/requests/{request_id}/duplicate-history")
    if status == 200 and (
        not _duplicate_has_id(history, "canonical_id")
        or not _valid_duplicate_submissions(history.get("requests"))
    ):
        return None, DUPLICATE_API_UNAVAILABLE, 503
    return history, error, status


@never_cache
@login_required
@require_http_methods(["GET", "HEAD", "POST"])
def triage_review(request, request_id):
    if not request.user.is_active or not request.user.groups.filter(name="Heat Shield Staff").exists():
        raise PermissionDenied("You are not authorised to review triage assessments.")
    token = get_staff_api_token(request.user)
    drafts, error, status = [], None, 200
    medical_block = None
    request_retired = False
    if token is None:
        error, status = "Staff API authorisation is unavailable.", 503
    else:
        listing, status, error = _triage_api(token, "GET", f"/requests/{request_id}/triage/drafts")
        drafts = listing.get("drafts") if isinstance(listing, dict) else None
        if error is None and (
            not _valid_triage_listing(drafts, request_id)
            or listing.get("request_id", request_id) != request_id
            or type(listing.get("request_retired", False)) is not bool
        ):
            drafts, status, error = [], 503, "The triage service returned an unavailable draft list."
        if error is None:
            request_retired = listing.get("request_retired", False)
        if error is None and request.method == "POST":
            result, status, error = _triage_action(request, request_id, drafts, token)
            if status == 422 and request.POST.get("action") == "generate":
                medical_block = result
            if error is None:
                return redirect("dashboard:triage_review", request_id=request_id)
    for draft in drafts or []:
        original = draft.get("original_recommendation") or {}
        draft["limitation"] = TRIAGE_LIMITATIONS.get(original.get("fallback_reason"))
        draft["status_label"] = draft["status"].replace("_", " ")
    return render(request, "dashboard/triage_review.html", {
        "request_id": request_id, "drafts": drafts or [], "error": error,
        "categories": TRIAGE_CATEGORIES, "priorities": TRIAGE_PRIORITIES,
        "medical_block": medical_block, "request_retired": request_retired,
    }, status=status)


@never_cache
@login_required
@require_http_methods(["GET", "HEAD", "POST"])
def duplicates(request):
    token = _duplicate_staff_token(request.user)
    error, status = None, 200
    if request.method == "POST":
        action = request.POST.get("decision")
        try:
            flag_id = int(request.POST.get("flag_id", ""))
            if flag_id < 1 or action not in ("accept", "reject"):
                raise ValueError
            payload = ({"canonical_id": int(request.POST.get("canonical_id", "")),
                        "review_token": request.POST.get("review_token")}
                       if action == "accept" else {"reason": request.POST.get("reason")})
        except ValueError:
            error, status = "Select a valid duplicate review action and request.", 400
        else:
            decision, error, status = _duplicate_api(token, f"/duplicate-flags/{flag_id}/{action}", payload)
            if status == 200:
                if action == "reject":
                    return redirect("dashboard:duplicates")
                if _duplicate_has_id(decision, "canonical_id") and decision["canonical_id"] == payload["canonical_id"]:
                    return redirect("dashboard:duplicate_history", request_id=decision["canonical_id"])
                error, status = DUPLICATE_API_UNAVAILABLE, 503
    queue, queue_error, queue_status = _duplicate_api(token, "/duplicate-flags")
    if queue_status == 200 and not _valid_duplicate_queue(queue):
        queue, queue_error, queue_status = [], DUPLICATE_API_UNAVAILABLE, 503
    return render(request, "dashboard/duplicates.html", {
        "flags": queue or [],
        "error": error or queue_error,
    }, status=status if error else queue_status)


@never_cache
@login_required
@require_safe
def duplicate_history(request, request_id):
    token = _duplicate_staff_token(request.user)
    history, error, status = _duplicate_history_data(token, request_id)
    return render(request, "dashboard/duplicate_history.html", {
        "history": history, "error": error,
    }, status=status)


@never_cache
@login_required
@require_POST
def cancel_duplicate_booking(request, request_id, booking_id):
    token = _duplicate_staff_token(request.user)
    _, error, status = _duplicate_api(
        token, f"/requests/{request_id}/duplicate-history/bookings/{booking_id}/cancel",
        {"reason": request.POST.get("reason")},
    )
    if status == 200:
        return redirect("dashboard:duplicate_history", request_id=request_id)
    history, _, _ = _duplicate_history_data(token, request_id)
    return render(request, "dashboard/duplicate_history.html", {
        "history": history, "error": error,
    }, status=status)


def update_request_status(user, request_id, new_status):
    """Update a support request through the authenticated Flask API."""

    if new_status not in ALLOWED_REQUEST_STATUSES:
        return False, "Invalid request status."

    token = get_staff_api_token(user)

    if not token:
        return False, "Staff API authorisation is unavailable."

    try:
        response = requests.patch(
            f"{API_BASE}/requests/{request_id}",
            json={"status": new_status},
            headers={"Authorization": f"Bearer {token}"},
            timeout=5,
        )

    except requests.RequestException:
        logger.exception("Flask API status update failed")
        return False, "Unable to contact the support request service."

    if response.status_code == 200:
        return True, "Request status updated successfully."

    if response.status_code in (401, 403):
        return False, "You are not authorised to update this request."

    if response.status_code == 404:
        return False, "Support request not found."

    if response.status_code == 400:
        return False, "The requested status was rejected."
    if response.status_code == 409:
        return False, "This request is no longer active. Use its linked submission history to find the active request."

    return False, "Unable to update the request."


@never_cache
@login_required
@require_http_methods(["GET", "HEAD", "POST"])
def request_detail(request, request_id):
    """Display and update a support request for authorised staff."""

    if not request.user.groups.filter(
        name="Heat Shield Staff"
    ).exists():
        raise PermissionDenied(
            "You are not authorised to manage support requests."
        )

    error_message = None
    service_unavailable = False
    response_status = 200

    if request.method == "POST":
        new_status = request.POST.get("status", "").strip()

        success, message = update_request_status(
            request.user,
            request_id,
            new_status,
        )

        if success:
            return redirect(
                "dashboard:request_detail",
                request_id=request_id,
            )

        error_message = message

    try:
        support_request = _get_json(
            f"/requests/{request_id}",
            token=get_staff_api_token(request.user),
        )
    except FlaskApiAuthError as exc:
        raise PermissionDenied(
            "Staff API credentials were rejected by the support service."
        ) from exc
    except FlaskApiNotFound as exc:
        raise Http404("Support request not found") from exc
    except FlaskApiUnavailable:
        # Upstream outage / timeout / 5xx — distinct from a missing request.
        service_unavailable = True
        response_status = 503
        support_request = {"id": request_id}
        if error_message is None:
            error_message = (
                "The support service is temporarily unavailable. "
                "Refresh to try again."
            )
    else:
        if not isinstance(support_request, dict):
            raise Http404("Support request not found")

    context = {
        "support_request": support_request,
        "allowed_statuses": ALLOWED_REQUEST_STATUSES,
        "error_message": error_message,
        "service_unavailable": service_unavailable,
    }

    return render(
        request,
        "dashboard/request_detail.html",
        context,
        status=response_status,
    )
