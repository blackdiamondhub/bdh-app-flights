import datetime as dt
import json
import logging
import time

from bdh_sdk import is_admin
from django.http import Http404, JsonResponse
from django.shortcuts import redirect, render
from django.views.decorators.clickjacking import xframe_options_sameorigin
from django.views.decorators.http import require_GET, require_POST

from . import aeroapi, airports, calsync, homepage, store, worker

log = logging.getLogger(__name__)
CONTROLS = ("remove", "refresh", "popups_on", "popups_off")
REFRESH_MIN = 120  # a manual refresh more often than this just returns what we have


def _body(request):
    try:
        data = json.loads(request.body or b"{}")
    except ValueError:
        data = None
    return data if isinstance(data, dict) else {}


def _error(msg, status=400):
    return JsonResponse({"error": str(msg)}, status=status)


def _calendar(request, now):
    """Calendar banners for admins (the setup is theirs to fix), else None."""
    if not is_admin(request):
        return None
    try:
        s = calsync.status(now)
    except Exception:
        log.warning("flights: calendar status failed", exc_info=True)
        return None
    banners = []
    if s["state"] == "declined":
        banners.append({"kind": "info", "text": "Flights can't read your calendar, so it won't add the flights in it. "
                        "Allow calendar reading for Flights to turn it on.",
                        "link": calsync.PERMISSIONS_URL, "cta": "Apps settings"})
    elif s["state"] == "no_provider":
        banners.append({"kind": "info", "text": "Install Calendar to have the flights in your calendar tracked "
                        "automatically.", "link": calsync.INSTALL_URL, "cta": "Install Calendar"})
    elif s["state"] == "granted" and s["enabled"] and not s.get("events"):
        banners.append({"kind": "info", "text": "No calendar is shared with other apps yet. Turn on "
                        "“Share with other apps” for a calendar in Calendar's settings and its flights "
                        "will be tracked here.", "link": calsync.CALENDAR_SETTINGS_URL, "cta": "Calendar settings"})
    if s["state"] == "granted" and s["enabled"] and not worker.notify_targets():
        banners.append({"kind": "warn", "text": "Calendar flights pop up on the screens, but no phone notifications "
                        "are set up.", "link": calsync.SETTINGS_URL, "cta": "Flights settings"})
    return {"state": s["state"], "enabled": s["enabled"], "banners": banners}


def _state(request=None):
    now = time.time()
    out = {"now": now, "max": store.MAX_FLIGHTS, "has_key": bool(aeroapi.api_key()),
           "usage": aeroapi.level(now), "home": airports.home(),
           "flights": [store.snapshot(f, now) for f in store.flights()]}
    if request is not None:
        out["calendar"] = _calendar(request, now)
    return out


def _ago(seconds):
    if seconds < 90:
        return "just now"
    if seconds < 3600:
        return f"{round(seconds / 60)} min ago"
    return f"{round(seconds / 3600)} h ago"


def usage_page(request):
    if not is_admin(request):
        raise Http404
    now = time.time()
    if request.method == "POST":
        aeroapi.usage(now, force=True)
        return redirect("flights_usage")
    has_key = bool(aeroapi.api_key())
    u = aeroapi.usage(now) if has_key else {"ok": False}
    total, real = aeroapi.spent(now) if has_key else (store.budget(now)["spent"], False)
    limit = store.budget_limit()
    d = dt.datetime.fromtimestamp(now, dt.timezone.utc)
    reset = (d.replace(day=28) + dt.timedelta(days=4)).replace(day=1)
    return render(request, "flights/settings_usage.html", {
        "active": store.APP, "has_key": has_key, "real": real, "stale": u.get("stale"),
        "ago": _ago(now - u["fetched_at"]) if u.get("fetched_at") else "",
        "total": total, "calls": u.get("calls", 0), "parts": u.get("parts", []), "limit": limit,
        "pct": min(100, round(100 * total / limit, 1)) if limit else 100,
        "level": aeroapi.level(now) if has_key else aeroapi.OK,
        "month": d.strftime("%B"), "reset": f"{reset.strftime('%b')} {reset.day}",
    })


PAUSED = {"no_key": "Add a FlightAware API key to look calendar flights up.",
          "budget": f"Paused: this month's FlightAware spend is over {round(calsync.BUDGET_FLOOR * 100)}% of the limit.",
          "daily": f"Paused until tomorrow (UTC): {calsync.MAX_LOOKUPS_DAY} calendar lookups a day.",
          "error": "Paused after a FlightAware error; it tries again soon.",
          "rate": "FlightAware asked us to slow down; it tries again soon.",
          "full": f"Already tracking {store.MAX_AUTO} flights from calendars; remove one to add more."}


def calendar_page(request):
    if not is_admin(request):
        raise Http404
    if request.method == "POST":
        calsync.request()
        worker.poke()
        return redirect("flights_calendar")
    now = time.time()
    s = calsync.status(now)
    paused = s.get("paused") or ""
    if not paused:
        try:
            paused = calsync.paused(now) if s["state"] == "granted" else ""
        except Exception:
            paused = ""
    return render(request, "flights/settings_calendar.html", {
        "active": store.APP, "s": s, "calendar": _calendar(request, now),
        "paused": PAUSED.get(paused, ""), "lookups": s["lookups"], "max_lookups": s["max_lookups"],
        "auto": s["auto"], "max_auto": s["max_auto"], "has_targets": bool(worker.notify_targets()),
        "providers": ", ".join(s.get("providers") or []),
        "last_run": _ago(now - s["last_run"]) if s.get("last_run") else "",
        "settings_url": calsync.SETTINGS_URL,
    })


def index(request):
    return render(request, "flights/index.html", {"state": _state(request)})


@xframe_options_sameorigin
def popup(request, flight_id):
    try:
        f = store.get(flight_id)
    except LookupError:
        raise Http404("no such flight") from None
    return render(request, "flights/popup.html", {"flight": store.snapshot(f, time.time())})


@require_GET
def state(request):
    return JsonResponse(_state(request))


@require_GET
def airport_search(request):
    return JsonResponse({"airports": airports.search(request.GET.get("q", "")[:60])})


@require_POST
def search(request):
    data = _body(request)
    now = time.time()
    try:
        found = aeroapi.search(data.get("mode") or "ident", ident=data.get("ident"), origin=data.get("origin"),
                               destination=data.get("destination"), date=data.get("date"), now=now)
    except ValueError as exc:
        return _error(exc)
    except aeroapi.ApiError as exc:
        return _error(exc, status=502)
    key = store.cache_search(found, now)
    results = []
    for n, cand in enumerate(found):
        snap = store.snapshot(cand, now)
        snap["ref"] = f"{key}:{n}"
        results.append(snap)
    return JsonResponse({"results": results, "usage": aeroapi.level(now)})


@require_POST
def track(request):
    data = _body(request)
    try:
        cand = store.candidate(data.get("ref"))
        store.track(cand, popups=bool(data.get("popups")))
    except (LookupError, ValueError) as exc:
        return _error(exc)
    worker.poke()
    return JsonResponse(_state(request))


@require_POST
def control(request, flight_id, act):
    if act not in CONTROLS:
        raise Http404("unknown action")
    try:
        if act == "remove":
            homepage.remove(flight_id)
        elif act in ("popups_on", "popups_off"):
            store.set_popups(flight_id, act == "popups_on")
        else:
            f = store.get(flight_id)
            if time.time() - (f.get("last_poll") or 0) >= REFRESH_MIN:
                worker.refresh(f)
    except LookupError:
        raise Http404("no such flight") from None
    return JsonResponse(_state(request))


@require_GET
def position(request, flight_id):
    try:
        f = store.get(flight_id)
    except LookupError:
        raise Http404("no such flight") from None
    if store.phase(f) != store.AIR or not f.get("fa_flight_id"):
        return JsonResponse({"position": None})
    cached, pos = store.cached_position(flight_id)
    if not cached:
        try:
            pos = aeroapi.position(f["fa_flight_id"])
        except aeroapi.ApiError as exc:
            return _error(exc, status=502)
        store.save_position(flight_id, pos)
    return JsonResponse({"position": pos})
