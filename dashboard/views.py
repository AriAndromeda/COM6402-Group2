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
from django.views.decorators.http import require_http_methods, require_safe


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
    return render(request, "dashboard/public_account.html")


def _get_json(path):
    """Fetch JSON from the Flask API, or return None on failure."""
    try:
        params = {"include": "first_started_at"} if path == "/requests" else None
        resp = requests.get(f"{API_BASE}{path}", params=params, timeout=5)
        if resp.status_code == 200:
            return resp.json()
    except (requests.RequestException, ValueError):
        logger.warning("Flask API unreachable at %s%s", API_BASE, path)
    return None

def _requests_path(status="", priority="", area="", category=""):
    """Build /requests path with optional Flask filter query params (US07b)."""
    params = {}
    for key, value in (
        ("status", status),
        ("priority", priority),
        ("area", area),
        ("category", category),
    ):
        if isinstance(value, str) and value.strip():
            params[key] = value.strip()
    if not params:
        return "/requests"
    return f"/requests?{urlencode(params)}"


def _apply_search(requests_data, query):
    """Filter requests whose description contains the search text (case-insensitive)."""
    if not isinstance(query, str) or not query.strip():
        return requests_data
    needle = query.strip().lower()
    return [
        row
        for row in requests_data
        if needle in str(row.get("description", "")).lower()
        or needle == str(row.get("id", ""))
    ]


def _get_request_list(path):
    rows = _get_json(path)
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
    all_requests = _get_request_list("/requests")
    demand = None if all_requests is None else _support_demand(all_requests)
    now = timezone.now()
    waiting_times = None if all_requests is None else _waiting_times(all_requests, now)
    data_unavailable = demand is None or waiting_times is None
    if all_requests is None:
        all_requests = []

    # Queue: reuse the full list when no Flask filters are set (avoid a second fetch).
    api_filters = any(
        isinstance(value, str) and value.strip()
        for value in (status, priority, area)
    )
    if api_filters:
        queue_path = _requests_path(status=status, priority=priority, area=area)
        requests_data = _get_request_list(queue_path)
        if requests_data is None:
            data_unavailable = True
            requests_data = []
    else:
        requests_data = list(all_requests)

    # Optional free-text search is applied in-process after the API result.
    requests_data = _apply_search(requests_data, search_query)

    # Count requests by status (from full dataset).
    total_requests = len(all_requests)
    new_count = sum(1 for r in all_requests if r.get("status") == "new")
    in_progress_count = sum(
        1 for r in all_requests if r.get("status") == "in progress"
    )
    completed_count = sum(1 for r in all_requests if r.get("status") == "completed")
    outstanding_count = new_count + in_progress_count

    # Fetch cooling centres from Flask API.
    centres = _centre_occupancy(_get_json("/centres"))
    centres_unavailable = centres is None
    if centres_unavailable:
        data_unavailable = True
        centres = []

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
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,79}", user.username):
        return None

    variable_name = (
        f"HEATSHIELD_API_TOKEN_{user.username.upper()}"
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


@never_cache
@login_required
@require_http_methods(["GET", "HEAD", "POST"])
def triage_review(request, request_id):
    if not request.user.is_active or not request.user.groups.filter(name="Heat Shield Staff").exists():
        raise PermissionDenied("You are not authorised to review triage assessments.")
    token = get_staff_api_token(request.user)
    drafts, error, status = [], None, 200
    if token is None:
        error, status = "Staff API authorisation is unavailable.", 503
    else:
        listing, status, error = _triage_api(token, "GET", f"/requests/{request_id}/triage/drafts")
        drafts = listing.get("drafts") if isinstance(listing, dict) else None
        if error is None and (
            not _valid_triage_listing(drafts, request_id)
            or listing.get("request_id", request_id) != request_id
        ):
            drafts, status, error = [], 503, "The triage service returned an unavailable draft list."
        if error is None and request.method == "POST":
            _, status, error = _triage_action(request, request_id, drafts, token)
            if error is None:
                return redirect("dashboard:triage_review", request_id=request_id)
    for draft in drafts or []:
        original = draft.get("original_recommendation") or {}
        draft["limitation"] = TRIAGE_LIMITATIONS.get(original.get("fallback_reason"))
        draft["status_label"] = draft["status"].replace("_", " ")
    return render(request, "dashboard/triage_review.html", {
        "request_id": request_id, "drafts": drafts or [], "error": error,
        "categories": TRIAGE_CATEGORIES, "priorities": TRIAGE_PRIORITIES,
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

    return False, "Unable to update the request."


@login_required
def request_detail(request, request_id):
    """Display and update a support request for authorised staff."""

    if not request.user.groups.filter(
        name="Heat Shield Staff"
    ).exists():
        raise PermissionDenied(
            "You are not authorised to manage support requests."
        )

    error_message = None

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

    support_request = _get_json(f"/requests/{request_id}")

    if not isinstance(support_request, dict):
        raise Http404("Support request not found")

    context = {
        "support_request": support_request,
        "allowed_statuses": ALLOWED_REQUEST_STATUSES,
        "error_message": error_message,
    }

    return render(
        request,
        "dashboard/request_detail.html",
        context,
    )
