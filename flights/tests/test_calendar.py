"""Calendar auto-tracking: the title parser, the resolver, and reconciling the
``calendar.upcoming/1`` contract through a fake hub broker (§5.3 install order,
§6.3 rules of docs/app-data-sharing-design.md in BlackDiamondHub)."""
import base64
import datetime as dt
import time
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from bdh_sdk import contracts
from flights import aeroapi, calparse, calsync, homepage, store
from flights.tests.tests import H, T0, Fresh, fa, response

CONTRACT = "calendar.upcoming/1"
CAL = "hub_calendar"
SHARE = "calendar-upcoming"
ES = T0 + 30 * H  # event start: inside FlightAware's live window
DAY = 86400


def iso(ts):
    return aeroapi.iso(ts)


def event(title, start=ES, id="f4:EV1", occurrence="", location="", all_day=False, length=2 * H):
    return {"id": id, "occurrence": occurrence, "title": title, "start": iso(start), "end": iso(start + length),
            "all_day": all_day, "location": location}


class ParserTests(SimpleTestCase):
    """Table-driven: (title, location) -> (airline, number, origin, destination) or None."""

    MATCHES = (
        # Google (from Gmail), Outlook, Apple, TripIt and hand-typed styles.
        ("PUW ➤ SEA Alaska Flight 2152", "Pullman/Moscow Regional Airport", ("AS", "2152", "PUW", "SEA")),
        ("Flight to Seattle (AS 2152)", "", ("AS", "2152", "", "")),
        ("AS2152 PUW-SEA", "", ("AS", "2152", "PUW", "SEA")),
        ("Alaska Airlines 2152", "", ("AS", "2152", "", "")),
        ("UA 123 SFO → JFK", "", ("UA", "123", "SFO", "JFK")),
        ("Delta 123", "", ("DL", "123", "", "")),
        ("DL123", "", ("DL", "123", "", "")),
        ("Flight AS2152", "", ("AS", "2152", "", "")),
        ("Flight: ASA2152", "", ("AS", "2152", "", "")),
        ("AS 0342", "", ("AS", "342", "", "")),
        ("Air Canada 123 YVR to YYZ", "", ("AC", "123", "YVR", "YYZ")),
        ("WestJet 456 (YKA → YVR)", "", ("WS", "456", "YKA", "YVR")),
        ("Southwest Airlines flight 1234 SEA -> OAK", "", ("WN", "1234", "SEA", "OAK")),
        ("United Airlines Flight #789", "", ("UA", "789", "", "")),
        ("Flight: AS 2152 - PUW to SEA", "", ("AS", "2152", "PUW", "SEA")),
        ("AS2152 Pullman to Seattle", "", ("AS", "2152", "", "")),
        ("Trip home", "Alaska Flight 2152, PUW", ("AS", "2152", "", "")),
        ("ZZQ ➤ SEA Alaska Flight 2152", "", ("AS", "2152", "", "")),  # unknown airport: no route
        ("✈ Delta 1234", "", ("DL", "1234", "", "")),
    )
    NO_MATCH = (
        ("Flight club", ""), ("Dinner at 7", ""), ("Room 2152", ""), ("Flight to Seattle", ""),
        ("Flight 2152", ""), ("Delta 5", ""), ("United 2026 kickoff", ""), ("Alaska trip", ""),
        ("Meeting 10:30", ""), ("Swiss 10:30 lunch", ""), ("American 20% off", ""), ("Spirit week 5k", ""),
        ("AS2152 and DL123", ""), ("XX 123", ""), ("Pick up at 3 pm", ""), ("", ""), (None, None),
        ("Dinner", "Room 2152"),
    )

    def test_matches(self):
        for title, location, want in self.MATCHES:
            m = calparse.parse(title, location)
            self.assertIsNotNone(m, title)
            self.assertEqual((m.airline, m.number, m.origin, m.destination), want, title)

    def test_no_false_positives(self):
        for title, location in self.NO_MATCH:
            self.assertIsNone(calparse.parse(title, location), title)

    def test_ident(self):
        self.assertEqual(calparse.parse("Alaska Flight 2152").ident, "AS2152")


class ResolverTests(SimpleTestCase):
    def result(self, dep, o="SEA", d="SFO", **kw):
        r = {"ident": "AS342", "sched_out": dep, "origin": {"code": o, "icao": "K" + o},
             "destination": {"code": d, "icao": "K" + d}}
        r.update(kw)
        return r

    def test_exactly_one_within_three_hours(self):
        m = calparse.Match("AS", "342")
        self.assertEqual(calsync.pick([self.result(ES + 2 * H)], m, ES)["sched_out"], ES + 2 * H)
        self.assertIsNone(calsync.pick([self.result(ES + 4 * H)], m, ES))
        self.assertIsNone(calsync.pick([self.result(ES - H), self.result(ES + H)], m, ES))
        self.assertIsNone(calsync.pick([], m, ES))
        self.assertEqual(calsync.pick([self.result(ES - 10 * H), self.result(ES)], m, ES)["sched_out"], ES)

    def test_route_must_match_both_ends(self):
        m = calparse.Match("AS", "342", "SEA", "SFO")
        self.assertIsNotNone(calsync.pick([self.result(ES)], m, ES))
        self.assertIsNone(calsync.pick([self.result(ES, d="LAX")], m, ES))
        self.assertIsNone(calsync.pick([self.result(ES, o="PDX")], m, ES))
        icao_only = self.result(ES)
        icao_only["origin"] = {"code": "KSEA", "icao": "KSEA"}
        self.assertIsNotNone(calsync.pick([icao_only], m, ES))
        # Two legs of a multi-stop flight number: the route picks one.
        legs = [self.result(ES), self.result(ES + 2 * H, o="SFO", d="LAX")]
        self.assertEqual(calsync.pick(legs, m, ES)["sched_out"], ES)


class CalendarBase(Fresh, TestCase):
    """Flights (and Calendar, when installed) on a FakeBroker."""

    def setUp(self):
        super().setUp()
        from bdh_sdk import settings, storage
        from bdh_sdk.testing import FakeBroker

        from flights.plugin import spec

        saved = (settings._store, storage._backend)

        def restore():
            settings.set_store(saved[0])
            storage.set_state_backend(saved[1])
        calsync.reset()
        contracts._reset()
        self.addCleanup(calsync.reset)
        self.addCleanup(contracts._reset)
        self.broker = FakeBroker.for_plugin(spec, install=True)
        self.broker.contract_publish_interval = 0
        self.broker.app_titles[CAL] = "Calendar"
        self.broker.start()
        self.addCleanup(restore)
        self.addCleanup(self.broker.stop)
        store.reset_cache()
        patch.object(aeroapi, "api_key", return_value="k").start()
        self.get = patch("flights.aeroapi.requests.get", return_value=response(body={"flights": []})).start()

    # --- Calendar, the provider ---

    def install_calendar(self):
        self.broker.set_manifest_shares(CAL, [{"name": SHARE, "type": "application/json",
                                               "title": "Upcoming events", "contract": CONTRACT}])

    def uninstall_calendar(self):
        self.broker.share_manifests.pop(CAL, None)
        self.broker.share_revisions.pop((CAL, SHARE), None)

    def publish(self, *events):
        body = contracts.encode(CONTRACT, {"generated": iso(T0), "events": list(events)})
        me, self.broker.app_id = self.broker.app_id, CAL
        try:
            sha = self.broker._share("shares.put_blob", {"mime": "application/json",
                                                         "data_b64": base64.b64encode(body).decode()})["sha256"]
            self.broker._share("shares.publish", {"name": SHARE, "main": sha})
        finally:
            self.broker.app_id = me

    # --- FlightAware ---

    def answer(self, *flights):
        self.get.return_value = response(body={"flights": list(flights)})

    def answer_by_ident(self, table):
        """``{"AS342": [aeroapi flight, ...]}`` keyed by the flight number in the URL."""
        def get(url, **kw):
            return response(body={"flights": table.get(url.rsplit("/", 1)[-1], [])})
        self.get.side_effect = get

    def calls(self):
        return self.get.call_count

    def run_pass(self, now=T0):
        return calsync.reconcile(now)

    def state(self):
        return calsync.status(refresh=False)["state"]


class ReconcileTests(CalendarBase):
    def setUp(self):
        super().setUp()
        self.install_calendar()

    def test_real_world_alaska_2152(self):
        now = store.parse_time("2026-12-03T17:00:00Z")
        self.get.return_value = response(body={"scheduled": [
            {"ident_iata": "AS2152", "ident_icao": "ASA2152", "origin_iata": "PUW", "destination_iata": "SEA",
             "scheduled_out": "2026-12-18T18:53:00Z", "scheduled_in": "2026-12-18T20:16:00Z"},
            {"ident_iata": "AS2152", "ident_icao": "ASA2152", "origin_iata": "PUW", "destination_iata": "SEA",
             "scheduled_out": "2026-12-19T04:00:00Z", "scheduled_in": "2026-12-19T05:20:00Z"}]})
        self.publish({"id": "f4:30E67AC2-B26E-4AAF-ABD8-34E874A504FF", "occurrence": "",
                      "title": "PUW ➤ SEA Alaska Flight 2152", "start": "2026-12-18T18:53:00Z",
                      "end": "2026-12-18T20:16:00Z", "all_day": False,
                      "location": "Pullman/Moscow Regional Airport"})
        (f,) = calsync.reconcile(now)
        self.assertEqual((f["ident"], f["origin"]["code"], f["destination"]["code"]), ("AS2152", "PUW", "SEA"))
        self.assertEqual(store.flight_key(f), "AS2152@2026-12-18")
        self.assertTrue(f["popups"])
        self.assertEqual(f["source"], {"provider": CAL, "id": "f4:30E67AC2-B26E-4AAF-ABD8-34E874A504FF",
                                       "occurrence": ""})
        self.assertNotIn("title", f)
        # One schedules lookup over the event start +- 12 h in UTC, not the hub's day.
        self.assertEqual(self.calls(), 1)
        url = self.get.call_args.args[0]
        self.assertIn("/schedules/2026-12-18T06:53:00Z/2026-12-19T06:53:00Z", url)
        params = self.get.call_args.kwargs["params"]
        self.assertEqual((params["airline"], params["flight_number"]), ("AS", "2152"))
        snap = store.snapshot(store.get(f["id"]), now)
        self.assertTrue(snap["from_calendar"])
        self.assertNotIn("source", snap)

    def test_live_window_lookup_and_single_lookup_for_duplicates(self):
        self.answer(fa(ES - 3 * H))
        self.publish(event("Alaska Flight 342 SEA ➤ SFO"),
                     event("AS342", id="f4:OTHER-FEED"),
                     event("Alaska Flight 342", id="local:7"))
        (f,) = self.run_pass()
        self.assertEqual(self.calls(), 1)
        url, params = self.get.call_args.args[0], self.get.call_args.kwargs["params"]
        self.assertTrue(url.endswith("/flights/AS342"))
        self.assertEqual((params["start"], params["end"]), (iso(ES - 12 * H), iso(ES + 12 * H)))
        self.assertEqual(len(store.flights()), 1)
        self.assertEqual(f["source"]["id"], "f4:EV1")
        self.assertEqual(self.run_pass(T0 + 60), [])
        self.assertEqual(self.calls(), 1)

    def test_unchanged_dataset_is_not_downloaded_again(self):
        self.publish(event("Dinner"))
        self.run_pass()
        self.run_pass(T0 + 60)
        self.assertEqual(len(self.broker.ops("shares.open")), 1)
        self.publish(event("Lunch"))
        self.run_pass(T0 + 120)
        self.assertEqual(len(self.broker.ops("shares.open")), 2)

    def test_skips_all_day_past_far_and_unmatched_events(self):
        self.publish(event("Alaska Flight 342", start=dt.datetime(2027, 1, 16, tzinfo=dt.timezone.utc).timestamp(),
                           all_day=True, length=DAY),
                     event("Alaska Flight 342", start=T0 - H, id="past"),
                     event("Alaska Flight 342", start=T0 + 31 * DAY, id="far"),
                     event("Flight club", id="club"), event("Room 2152", id="room"))
        self.assertEqual(self.run_pass(), [])
        self.assertEqual(self.calls(), 0)

    def test_switched_off(self):
        self.broker.settings[("flights", "calendar_autoadd")] = False
        self.answer(fa(ES - 3 * H))
        self.publish(event("Alaska Flight 342"))
        self.assertEqual(self.run_pass(), [])
        self.assertEqual(self.calls(), 0)
        self.assertFalse(calsync.status(refresh=False)["enabled"])

    def test_ambiguous_or_wrong_route_is_unresolved(self):
        self.answer(fa(ES - 4 * H), fa(ES - 2 * H))  # two within 3 h
        self.publish(event("Alaska Flight 342"))
        self.assertEqual(self.run_pass(), [])
        self.answer(fa(ES - 3 * H))
        calsync.reset()
        self.publish(event("AS342 SEA-LAX", id="other"))
        self.assertEqual(self.run_pass(T0 + 7 * H), [])
        self.assertEqual(store.flights(), [])

    def test_unresolved_backs_off_one_day_then_three_then_gives_up(self):
        start = T0 + 5 * DAY
        self.publish(event("Alaska Flight 342", start=start))
        self.get.return_value = response(body={"scheduled": []})
        for at, calls in ((T0, 1), (T0 + H, 1), (T0 + DAY + 1, 2), (T0 + 2 * DAY, 2),
                          (T0 + 4 * DAY + 2, 3), (T0 + 4 * DAY + 3 * H, 3)):
            self.run_pass(at)
            self.assertEqual(self.calls(), calls, at)
        store.reset_cache()  # attempts are persisted
        calsync.reset()
        self.run_pass(T0 + 4 * DAY + 4 * H)
        self.assertEqual(self.calls(), 3)

    def test_flights_added_by_hand_are_left_alone(self):
        self.tracked(ES - 3 * H)
        self.answer(fa(ES - 3 * H))
        self.publish(event("Alaska Flight 342"))
        self.assertEqual(self.run_pass(), [])
        self.assertEqual(self.calls(), 0)
        self.assertEqual(store.auto_count(), 0)

    def test_event_changed_or_deleted_keeps_the_flight(self):
        self.answer(fa(ES - 3 * H))
        self.publish(event("Alaska Flight 342"))
        self.run_pass()
        self.publish(event("Lunch"))
        self.run_pass(T0 + 60)
        self.assertEqual([f["ident"] for f in store.flights()], ["AS342"])


class DismissalTests(CalendarBase):
    def setUp(self):
        super().setUp()
        self.install_calendar()
        patch("bdh_sdk.alerts.dismiss").start()
        patch("flights.worker.poke").start()
        self.answer_by_ident({"AS342": [fa(ES - 3 * H)],
                              "AS343": [fa(ES - 3 * H, ident_iata="AS343", fa_flight_id="ASA343-1")]})

    def test_removed_flight_is_not_added_again(self):
        self.publish(event("Alaska Flight 342"))
        (f,) = self.run_pass()
        homepage.remove(f["id"])
        (d,) = store.calendar_state("dismissals")
        self.assertEqual((d["flight"], d["source"]), ("AS342@2027-01-16", f"{CAL}|f4:EV1|"))
        calls = self.calls()
        self.assertEqual(self.run_pass(T0 + 60), [])
        # The event's time edited: same event occurrence, so still dismissed.
        self.publish(event("Alaska Flight 342", start=ES + 2 * H))
        self.assertEqual(self.run_pass(T0 + 120), [])
        # The same flight in another calendar: same flight key.
        self.publish(event("AS342", id="f4:ANOTHER"))
        self.assertEqual(self.run_pass(T0 + 180), [])
        self.assertEqual(self.calls(), calls)
        # Survives a restart.
        store.reset_cache()
        calsync.reset()
        self.assertEqual(self.run_pass(T0 + 240), [])
        self.assertEqual(store.flights(), [])

    def test_rebooking_on_the_same_event_is_added(self):
        self.publish(event("Alaska Flight 342"))
        (f,) = self.run_pass()
        homepage.remove(f["id"])
        self.publish(event("Alaska Flight 343"))
        (g,) = self.run_pass(T0 + 60)
        self.assertEqual(g["ident"], "AS343")

    def test_dismissal_rechecked_when_tracking(self):
        """A removal that lands while a lookup is in flight still wins."""
        self.publish(event("Alaska Flight 342"))
        (f,) = self.run_pass()
        homepage.remove(f["id"])
        with self.assertRaises(ValueError):
            store.auto_track(aeroapi.from_flight(fa(ES - 3 * H)), {"provider": CAL, "id": "x", "occurrence": ""},
                             T0)

    def test_dismissals_are_pruned_a_week_after_departure(self):
        self.publish(event("Alaska Flight 342"))
        (f,) = self.run_pass()
        homepage.remove(f["id"])
        store.prune_calendar(ES + 7 * DAY - 1)
        self.assertEqual(len(store.calendar_state("dismissals")), 1)
        store.prune_calendar(ES + 7 * DAY + 1)
        self.assertEqual(store.calendar_state("dismissals"), [])

    def test_removing_a_manual_flight_writes_no_dismissal(self):
        f = self.tracked()
        homepage.remove(f["id"])
        self.assertEqual(store.calendar_state("dismissals"), [])


class CapTests(CalendarBase):
    def setUp(self):
        super().setUp()
        self.install_calendar()
        patch.object(aeroapi, "RATE", 100).start()

    def test_at_most_ten_lookups_a_day(self):
        self.publish(*[event(f"Alaska Flight {100 + n}", id=f"e{n}") for n in range(12)])
        self.run_pass()
        self.assertEqual(self.calls(), calsync.MAX_LOOKUPS_DAY)
        self.assertEqual(calsync.status(T0, refresh=False)["paused"], "daily")
        self.run_pass(T0 + H)
        self.assertEqual(self.calls(), 10)
        self.run_pass(T0 + 17 * H)  # the next UTC day
        self.assertEqual(self.calls(), 12)

    def test_at_most_ten_calendar_flights(self):
        table = {f"AS{100 + n}": [fa(ES - 3 * H, ident_iata=f"AS{100 + n}", fa_flight_id=f"x{n}")] for n in range(12)}
        self.answer_by_ident(table)
        self.publish(*[event(f"Alaska Flight {100 + n}", id=f"e{n}") for n in range(12)])
        self.run_pass()
        self.assertEqual(store.auto_count(), store.MAX_AUTO)
        self.assertEqual(self.calls(), store.MAX_AUTO)
        self.assertEqual(calsync.status(T0, refresh=False)["paused"], "full")

    def test_stops_at_80_percent_of_the_budget(self):
        store.spend(0.8 * store.budget_limit(), T0)
        self.answer(fa(ES - 3 * H))
        self.publish(event("Alaska Flight 342"))
        self.assertEqual(self.run_pass(), [])
        self.assertEqual(self.calls(), 0)
        self.assertEqual(calsync.status(T0, refresh=False)["paused"], "budget")

    def test_errors_pause_lookups_and_the_pause_is_persisted(self):
        self.get.return_value = response(500)
        self.publish(event("Alaska Flight 342"), event("Alaska Flight 343", id="e2"))
        self.assertEqual(self.run_pass(), [])
        self.assertEqual(self.calls(), 1)
        self.assertEqual(calsync.status(T0, refresh=False)["paused"], "error")
        store.reset_cache()
        calsync.reset()
        self.run_pass(T0 + 60)
        self.assertEqual(self.calls(), 1)
        self.answer(fa(ES - 3 * H))
        self.run_pass(T0 + calsync.ERROR_WAIT + 1)
        self.assertEqual(self.calls(), 3)
        self.assertEqual(store.calendar_state("backoff"), {})

    def test_failures_never_raise(self):
        with patch.object(calsync, "_reconcile", side_effect=RuntimeError("boom")), \
                self.assertLogs("flights.calsync", "ERROR"):
            self.assertEqual(calsync.reconcile(T0), [])
        with patch.object(contracts, "state", side_effect=RuntimeError("hub down")):
            self.assertEqual(calsync.reconcile(T0), [])
        self.assertEqual(self.state(), calsync.UNAVAILABLE)


class InstallOrderTests(CalendarBase):
    """§5.3: the read names the contract, so install order doesn't matter."""

    def setUp(self):
        super().setUp()
        self.answer_by_ident({"AS342": [fa(ES - 3 * H)],
                              "AS343": [fa(ES - 3 * H, ident_iata="AS343", fa_flight_id="ASA343-1")]})

    def test_a_b_flights_first_then_calendar(self):
        self.assertEqual(self.run_pass(), [])
        self.assertEqual(self.state(), contracts.NO_PROVIDER)
        self.install_calendar()  # installed, nothing published yet
        self.run_pass(T0 + 60)
        s = calsync.status(refresh=False)
        self.assertEqual((s["state"], s["events"]), (contracts.GRANTED, 0))
        self.publish(event("Alaska Flight 342"))
        (f,) = self.run_pass(T0 + 120)
        self.assertEqual(f["ident"], "AS342")
        self.assertEqual(calsync.status(refresh=False)["providers"], ["Calendar"])

    def test_a_prime_declined(self):
        self.broker.revoke_read("flights", CONTRACT)
        self.install_calendar()
        self.publish(event("Alaska Flight 342"))
        self.assertEqual(self.run_pass(), [])
        self.assertEqual(self.state(), contracts.DECLINED)
        self.assertEqual(self.calls(), 0)

    def test_e_f_calendar_uninstalled_and_reinstalled(self):
        self.install_calendar()
        self.publish(event("Alaska Flight 342"))
        self.run_pass()
        self.uninstall_calendar()
        self.assertEqual(self.run_pass(T0 + 60), [])
        self.assertEqual(self.state(), contracts.NO_PROVIDER)
        self.assertEqual(len(store.flights()), 1)  # what was derived stays
        self.install_calendar()  # no re-approval
        self.publish(event("Alaska Flight 342"), event("Alaska Flight 343", id="e2"))
        (g,) = self.run_pass(T0 + 120)
        self.assertEqual(g["ident"], "AS343")
        self.assertEqual(self.calls(), 2)

    def test_h_read_revoked(self):
        self.install_calendar()
        self.publish(event("Alaska Flight 342"))
        self.run_pass()
        self.broker.revoke_read("flights", CONTRACT)
        self.publish(event("Alaska Flight 342"), event("Alaska Flight 343", id="e2"))
        self.assertEqual(self.run_pass(T0 + 60), [])
        self.assertEqual(self.state(), contracts.DECLINED)
        self.assertEqual([f["ident"] for f in store.flights()], ["AS342"])
        self.broker.grant_read("flights", CONTRACT)  # turned back on
        (g,) = self.run_pass(T0 + 120)
        self.assertEqual(g["ident"], "AS343")


class TriggerTests(SimpleTestCase):
    def setUp(self):
        calsync.reset()
        self.addCleanup(calsync.reset)

    def test_on_change_requests_a_pass_and_pokes_the_worker(self):
        handlers = []
        poke = patch("flights.worker.poke").start()
        self.addCleanup(patch.stopall)
        with patch.object(contracts, "on_change", side_effect=lambda c, h: handlers.append((c, h)) or "sub"):
            self.assertEqual(calsync.subscribe(poke), "sub")
            self.assertEqual(calsync.subscribe(poke), "sub")  # once
        (contract, handler), = handlers
        self.assertEqual(contract, CONTRACT)
        calsync._last_run[0] = T0
        self.assertFalse(calsync.due(T0 + 60))
        handler(CAL, SHARE)
        poke.assert_called_once()
        self.assertTrue(calsync.due(T0 + 60))

    def test_due_on_start_and_every_half_hour(self):
        self.assertTrue(calsync.due(T0))
        calsync._last_run[0] = T0
        self.assertEqual(calsync.next_due(T0), T0 + 1800)
        self.assertTrue(calsync.due(T0 + 1800))


class CalendarViewTests(CalendarBase):
    def setUp(self):
        super().setUp()
        self.admin = patch("flights.views.is_admin", return_value=True).start()

    def banners(self):
        calsync.reset()
        return self.client.get(reverse("flights_state")).json()["calendar"]["banners"]

    def test_banners(self):
        (b,) = self.banners()
        self.assertEqual((b["cta"], b["link"]), ("Install Calendar", calsync.INSTALL_URL))
        self.install_calendar()
        (b, warn) = self.banners()
        self.assertIn("Share with other apps", b["text"])
        self.assertEqual((warn["kind"], warn["link"]), ("warn", calsync.SETTINGS_URL))  # no phone target
        patch("flights.worker.notify_targets", return_value=["mobile_app_pixel"]).start()
        (b,) = self.banners()
        self.assertIn("Share with other apps", b["text"])
        self.publish(event("Dinner"))
        self.assertEqual(self.banners(), [])
        self.broker.revoke_read("flights", CONTRACT)
        (b,) = self.banners()
        self.assertEqual((b["cta"], b["link"]), ("Apps settings", calsync.PERMISSIONS_URL))
        self.admin.return_value = False
        self.assertIsNone(self.client.get(reverse("flights_state")).json()["calendar"])

    def test_settings_page(self):
        url = reverse("flights_calendar")
        self.install_calendar()
        self.publish(event("Dinner"), event("Lunch", id="e2"))
        page = self.client.get(url)
        self.assertContains(page, "Flights from your calendar")
        self.assertContains(page, "2 upcoming events")
        self.assertContains(page, "no phone notifications")
        with patch.object(calsync, "request") as req:
            self.assertRedirects(self.client.post(url), url, fetch_redirect_response=False)
        req.assert_called_once()
        self.admin.return_value = False
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_card_mark(self):
        self.install_calendar()
        self.answer(fa(time.time() + 27 * H))
        self.publish(event("Alaska Flight 342", start=time.time() + 30 * H))
        calsync.reconcile()
        (f,) = self.client.get(reverse("flights_state")).json()["flights"]
        self.assertTrue(f["from_calendar"])
        self.assertNotIn("source", f)
