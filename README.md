# bdh-app-flights

Flight tracker app for [BlackDiamondHub](https://github.com/blackdiamondhub/BlackDiamondHub).

Find a flight by number (`AS342`) or by route and date (`SEA → SFO`). Then track it to see:

- gates, delays and progress;
- the aircraft's live position while it's in the air.

For a route search you can type a city, an airport name or a code (IATA or ICAO). Suggestions appear as you type. The destination is filled in with the hub's nearest major airport. Lookups use a bundled copy of the [OurAirports](https://ourairports.com/data/) list, so they cost no AeroAPI calls. `tools/` regenerates it.

Changes can be announced in two ways:

- **Screen popups with a chime.** Turn these on or off per flight.
- **Phone notifications.** These go through Home Assistant `notify.*` services.

Data comes from [FlightAware AeroAPI](https://www.flightaware.com/aeroapi/). The Personal tier includes $5 of free usage a month.

## Settings

| Setting | Purpose |
|---|---|
| `aeroapi_key` | AeroAPI key (secret). Without it, searches are disabled. |
| `monthly_budget` | Lookups stop once this many dollars have been spent in a UTC calendar month. Default `5`. |
| `chime` | Chime played with flight popups. |
| `notify_targets` | Comma-separated HA notify services, e.g. `mobile_app_pixel_8`. |
| `notify_delay` | Toggle phone notifications for delays. |
| `notify_gate` | Toggle phone notifications for gate changes. |
| `notify_progress` | Toggle phone notifications for takeoff and landing. |
| `notify_cancel` | Toggle phone notifications for cancellations and diversions. |
| `calendar_autoadd` | Add flights from my calendar (see below). Default on. |

## Flights from your calendar (beta)

Flights reads the `calendar.upcoming/1` dataset that the Calendar app publishes for the calendars you share with other apps. The admin approves this as the permission `reads:calendar.upcoming/1` ("Read your upcoming calendar events") when installing Flights. Flights finds flight numbers in event titles and tracks each one it can confirm on FlightAware. Popups and phone notifications are on for these flights.

- **Titles it understands:** `PUW ➤ SEA Alaska Flight 2152`, `Flight to Seattle (AS 2152)`, `AS2152 PUW-SEA`, `Alaska Airlines 2152`, `UA 123 SFO → JFK`, `Delta 123`, `Flight ASA2152`. The airline can be a common airline name, an IATA code or an ICAO code. A route is used only when both ends are known airport codes. A title with no flight number is never a match.
- **How a flight is confirmed:** one lookup by flight number over the event start ±12 h (UTC). Exactly one result must depart within ±3 h of the event start and, when the title gives a route, fly that route. Lookups are cached per flight number and day.
- **Removing a flight:** a calendar flight you stop tracking isn't added again, even if the event's time is edited. This lasts until 7 days after departure. A different flight number on the same event (a rebooking) is added.
- **Limits:** at most 10 calendar lookups a day and 10 calendar flights at once. Calendar lookups stop at 80 % of `monthly_budget`, so the rest is kept for manual searches and polling. Errors back off, and the backoff is saved across restarts. A flight that can't be confirmed is retried after 1 day, then 3 days, then given up.
- **When it checks:** on start, whenever Calendar publishes, and every 30 minutes (the manifest's `wake_every`).
- **Where to look:** Settings → Flights → Calendar shows what was found and why lookups are paused. Admins see banners in the app when calendar reading is off, when Calendar isn't installed, when no calendar is shared, or when no phone notification target is set.

Only the matched flight and its source key (provider, event id and occurrence) are stored. Event titles aren't kept.

## Polling and cost

Each tracked flight is polled on a schedule that tightens as departure approaches:

| When | Poll interval |
|---|---|
| More than a day out | Once, 24 h before departure |
| Up to 2 h before departure | Hourly |
| From 2 h before until 20 min before | Every 10 min |
| Within 20 min of departure, and while taxiing | Every 5 min |
| In the air | Every 10 min |
| Within 30 min of touchdown | Every 5 min |
| Within 15 min of touchdown, and after landing until the plane is at the gate (max 45 min) | Every minute |

Polling stops once the flight is at the gate or is cancelled. Arrival times on the card are gate arrival times, as on FlightAware.

Finished flights drop off the list on their own: 10 minutes after touchdown, 12 hours after a cancelled or diverted flight's departure time, and 24 hours after the departure time of a flight that never took off.

The app sleeps between flights like other on-demand apps. It holds itself awake from 2 hours before a flight departs until it lands (or 30 minutes past its expected arrival), and has the hub wake it for the polls before that.

The app keeps a spend ledger and stays under AeroAPI's rate limit. Every call is counted against `monthly_budget`.

## Development

Tests run in the hub checkout:

```
python manage.py test flights --settings=BlackDiamondHub.settings_test --exclude-tag=selenium
```
