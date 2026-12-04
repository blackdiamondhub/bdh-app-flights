"""Track the flights in your calendar (the ``calendar.upcoming/1`` contract).

Calendar publishes upcoming events from the calendars the admin chose to share;
this reads them (with the admin-approved ``reads:calendar.upcoming/1``
permission), finds flight numbers in the titles (``calparse``), checks each
against FlightAware and tracks the one flight that matches, with popups on.

Rules (BlackDiamondHub docs/app-data-sharing-design.md §6.3):

* Runs on start, when Calendar publishes (``contracts.on_change``) and every
  ``EVERY`` seconds; unchanged datasets cost one cheap ``if_rev`` call.
* A candidate is skipped when auto-add is off, it was dismissed (someone
  removed the flight), it's already tracked, it leaves in the past or more
  than 30 days out, or it's backing off.
* Resolving is the only paid step: one lookup over the event start ± 12 h
  (UTC), cached per flight number and day. Exactly one result must leave
  within ± 3 h of the event start and, when the title names the route, fly it.
* Caps: ``MAX_LOOKUPS_DAY`` lookups a day, ``store.MAX_AUTO`` calendar flights
  at once, and no lookups once the month's spend reaches ``BUDGET_FLOOR`` of
  the limit. Unresolved candidates back off 1 day, then 3, then give up;
  FlightAware errors pause every lookup (30 min, doubling to a day). All of
  it is persisted, so restarts don't retry early.
* A tracked flight stays when its event changes or goes away.

Event text is never stored: only the matched flight and its source key.
"""
import datetime as dt
import logging
import threading
import time

from bdh_sdk.settings import app_setting

from . import aeroapi, airports, calparse, store

log = logging.getLogger(__name__)

CONTRACT = "calendar.upcoming/1"
CALENDAR_APP = "hub_calendar"
# Hub pages the banners link to.
PERMISSIONS_URL = "/settings/apps/flights/manage/"
INSTALL_URL = f"/settings/apps/store/{CALENDAR_APP}/"
CALENDAR_SETTINGS_URL = f"/settings/app/{CALENDAR_APP}/"
SETTINGS_URL = "/settings/app/flights/"
EVERY = 1800
MAX_LOOKUPS_DAY = 10
BUDGET_FLOOR = 0.8
WINDOW = 12 * 3600
MATCH = 3 * 3600
AHEAD = 30 * 86400
RETRY = (86400, 3 * 86400)  # unresolved: wait these, then give up on that flight
CACHE_TTL = 6 * 3600
FRESH = 15 * 60  # a cached result older than this isn't "live" data any more
ERROR_WAIT = 1800
ERROR_WAIT_MAX = 86400
STATUS_TTL = 60

# Status values beyond contracts' granted / declined / no_provider.
UNAVAILABLE = "unavailable"

_run_lock = threading.Lock()
_status_lock = threading.Lock()
_status = {}
_pending = threading.Event()
_last_run = [None]
_subscription = [None]


def enabled():
    value = app_setting(store.APP, "calendar_autoadd", True)
    if isinstance(value, str):
        return value.strip().lower() not in ("0", "false", "off", "no", "")
    return bool(value)


# --- triggers -------------------------------------------------------------------

def subscribe(poke=None):
    """Reconcile when a provider publishes (only reaches a running app)."""
    if _subscription[0] is not None:
        return _subscription[0]
    try:
        from bdh_sdk import contracts

        def changed(provider, name):
            _pending.set()
            if poke:
                poke()

        _subscription[0] = contracts.on_change(CONTRACT, changed)
    except Exception:
        log.warning("flights: couldn't subscribe to calendar changes", exc_info=True)
    return _subscription[0]


def request():
    """Ask for a reconcile at the worker's next turn."""
    _pending.set()


def due(now=None):
    now = time.time() if now is None else now
    return _pending.is_set() or _last_run[0] is None or now - _last_run[0] >= EVERY


def next_due(now=None):
    now = time.time() if now is None else now
    return now if due(now) else _last_run[0] + EVERY


def reset():
    """Forget in-memory state (tests)."""
    _pending.clear()
    _last_run[0] = None
    _subscription[0] = None
    with _status_lock:
        _status.clear()


# --- status for the pages ---------------------------------------------------------

def _set_status(**kw):
    with _status_lock:
        _status.update(kw)


def status(now=None, refresh=True):
    """What the pages show: ``state`` (granted / declined / no_provider /
    unavailable), ``events`` shared, ``providers``, ``enabled``, ``auto``
    (calendar flights tracked), ``lookups`` today, ``paused`` (why lookups are
    stopped, or ""), ``checked`` (epoch). Free: it never looks anything up on
    FlightAware."""
    now = time.time() if now is None else now
    with _status_lock:
        fresh = _status.get("checked") is not None and 0 <= now - _status["checked"] < STATUS_TTL
    if refresh and not fresh:
        _read(now)
    with _status_lock:
        out = dict(_status)
    out.setdefault("state", UNAVAILABLE)
    out.update(enabled=enabled(), auto=store.auto_count(), lookups=_lookups_today(now),
               max_lookups=MAX_LOOKUPS_DAY, max_auto=store.MAX_AUTO)
    return out


def _read(now):
    """``(state, datasets)`` from the hub, recording them for :func:`status`."""
    from bdh_sdk import contracts
    try:
        state = contracts.state(CONTRACT)
        datasets = contracts.open_all(CONTRACT) if state == contracts.GRANTED else []
    except Exception as exc:
        log.warning("flights: couldn't read shared calendars (%s)", exc)
        _set_status(state=UNAVAILABLE, checked=now, error=str(exc))
        return UNAVAILABLE, None
    _set_status(state=state, checked=now, error="",
                events=sum(len(ds.data.get("events") or []) for ds in datasets),
                providers=sorted({ds.provider_title for ds in datasets}))
    return state, datasets


# --- bookkeeping ------------------------------------------------------------------

def _day(now):
    return dt.datetime.fromtimestamp(now, dt.timezone.utc).date().isoformat()


def _lookups_today(now):
    got = store.calendar_state("lookups")
    return int(got.get("n", 0)) if got.get("day") == _day(now) else 0


def _count_lookup(now):
    store.set_calendar_state("lookups", {"day": _day(now), "n": _lookups_today(now) + 1})


def _attempt_key(ident, start):
    return f"{ident}@{_day(start)}"


def _failed(key, start, now, why):
    a = store.calendar_state("attempts")
    n = int((a.get(key) or {}).get("n", 0)) + 1
    retry = now + RETRY[n - 1] if n <= len(RETRY) else None
    a[key] = {"n": n, "next": retry, "until": start + store.DISMISS_KEEP, "why": why}
    store.set_calendar_state("attempts", a)
    log.info("flights: calendar %s unresolved (%s); %s", key, why,
             f"retrying in {RETRY[n - 1] // 86400} d" if retry else "giving up")


def _waiting(key, now):
    a = store.calendar_state("attempts").get(key)
    return bool(a) and (a.get("next") is None or a["next"] > now)


def _error_backoff(now, error):
    b = store.calendar_state("backoff")
    n = int(b.get("n", 0)) + 1
    wait = min(ERROR_WAIT * 2 ** (n - 1), ERROR_WAIT_MAX)
    store.set_calendar_state("backoff", {"n": n, "until": now + wait, "error": str(error)[:200]})
    log.warning("flights: calendar lookup failed (%s); pausing lookups %d min", error, wait // 60)


def _clear_backoff():
    if store.calendar_state("backoff"):
        store.set_calendar_state("backoff", {})


def paused(now):
    """Why lookups can't run now, or ""."""
    if not aeroapi.api_key():
        return "no_key"
    limit = store.budget_limit()
    if limit <= 0:
        return "budget"
    try:
        spent, _ = aeroapi.spent(now)
    except Exception:
        spent = store.budget(now)["spent"]
    if spent >= BUDGET_FLOOR * limit - 1e-9:
        return "budget"
    if _lookups_today(now) >= MAX_LOOKUPS_DAY:
        return "daily"
    b = store.calendar_state("backoff")
    if b.get("until") and b["until"] > now:
        return "error"
    return ""


def _cached(ident, start, now):
    c = store.calendar_state("cache").get(_attempt_key(ident, start))
    if c and c.get("expires", 0) > now and c["start"] <= start - MATCH and c["end"] >= start + MATCH:
        fresh = now - c.get("at", 0) < FRESH
        return [dict(r, live=bool(r.get("live")) and fresh) for r in c.get("results") or []]
    return None


def _cache(ident, start, results, now):
    cache = store.calendar_state("cache")
    cache[_attempt_key(ident, start)] = {"start": start - WINDOW, "end": start + WINDOW, "at": now,
                                         "expires": now + CACHE_TTL, "results": results}
    store.set_calendar_state("cache", cache)


# --- resolving --------------------------------------------------------------------

def _same_airport(code, a):
    a = a or {}
    known = airports.get(code)
    return code in (a.get("code"), a.get("icao")) or bool(known and known["icao"] and known["icao"] == a.get("icao"))


def pick(results, match, start):
    """The one result that is this event's flight, or None."""
    found = []
    for r in results:
        dep = r.get("sched_out") or r.get("est_out")
        if dep is None or abs(dep - start) > MATCH:
            continue
        if match.origin and not (_same_airport(match.origin, r.get("origin"))
                                 and _same_airport(match.destination, r.get("destination"))):
            continue
        found.append(r)
    return found[0] if len(found) == 1 else None


# --- reconcile --------------------------------------------------------------------

def _candidates(datasets, now):
    """(start, match, source) for each future timed event that names a flight."""
    out = []
    for ds in datasets:
        for ev in (ds.data or {}).get("events") or []:
            if not isinstance(ev, dict) or ev.get("all_day"):
                continue
            start = store.parse_time(ev.get("start"))
            if start is None or start <= now or start > now + AHEAD:
                continue
            m = calparse.parse(ev.get("title"), ev.get("location"))
            if m is None:
                continue
            src = {"provider": ds.provider, "id": str(ev.get("id") or ""), "occurrence": str(ev.get("occurrence") or "")}
            out.append((start, m, src))
    out.sort(key=lambda c: c[0])
    return out


def reconcile(now=None):
    """One pass. Returns the flights added; never raises."""
    if not _run_lock.acquire(blocking=False):
        return []
    try:
        _pending.clear()
        now = time.time() if now is None else now
        _last_run[0] = now
        return _reconcile(now)
    except Exception:
        log.exception("flights: calendar pass failed")
        return []
    finally:
        _run_lock.release()


def _reconcile(now):
    state, datasets = _read(now)
    store.prune_calendar(now)
    if datasets is None or not enabled():
        _set_status(paused="", last_run=now)
        return []
    added, stop = [], ""
    for start, m, src in _candidates(datasets, now):
        key = store.source_key(src)
        if store.dismissed(m.ident, start, key) or store.tracking(m.ident, start, key):
            continue
        akey = _attempt_key(m.ident, start)
        if _waiting(akey, now):
            continue
        if store.auto_count() >= store.MAX_AUTO or len(store.flights()) >= store.MAX_FLIGHTS:
            stop = "full"
            break
        results = _cached(m.ident, start, now)
        if results is None:
            stop = paused(now)
            if stop:
                break
            _count_lookup(now)
            try:
                results = aeroapi.by_ident(m.ident, start - WINDOW, start + WINDOW, now)
            except ValueError as exc:  # not a flight number FlightAware takes
                _failed(akey, start, now, str(exc))
                continue
            except aeroapi.RateLimited:
                stop = "rate"
                break
            except aeroapi.NoKey:
                stop = "no_key"
                break
            except aeroapi.BudgetExhausted:
                stop = "budget"
                break
            except Exception as exc:
                _error_backoff(now, exc)
                stop = "error"
                break
            _clear_backoff()
            _cache(m.ident, start, results, now)
        cand = pick(results, m, start)
        if cand is None:
            _failed(akey, start, now, "no single matching flight")
            continue
        try:
            f = store.auto_track(cand, src, now)
        except ValueError as exc:
            log.info("flights: not adding %s from the calendar: %s", m.ident, exc)
            continue
        log.info("flights: added %s from the calendar", store.flight_key(f))
        added.append(f)
    _set_status(paused=stop, last_added=len(added), last_run=now)
    return added
