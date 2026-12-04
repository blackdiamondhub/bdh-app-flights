"""Find a flight in a calendar event's title (or location).

Handles the titles Google, Outlook, Apple and TripIt put on flight events:
"PUW ➤ SEA Alaska Flight 2152", "Flight to Seattle (AS 2152)", "AS2152 PUW-SEA",
"Alaska Airlines 2152", "UA 123 SFO → JFK", "Delta 123", "Flight AS2152".

A flight needs an airline (a known name, IATA or ICAO code) and a number; a
route is optional and only counts when both ends are known airport codes.
Nothing is guessed: no number, an unknown code or two different flights in one
title means no match. Runs offline; the result is checked against FlightAware
before anything is tracked.
"""
import re
from dataclasses import dataclass

from . import airports

# Airline names (as people and calendar tools write them) -> IATA code.
AIRLINES = {
    "alaska": "AS", "hawaiian": "HA", "delta": "DL", "united": "UA", "american": "AA",
    "southwest": "WN", "jetblue": "B6", "jet blue": "B6", "spirit": "NK", "frontier": "F9",
    "allegiant": "G4", "sun country": "SY", "breeze": "MX", "avelo": "XP",
    "air canada": "AC", "westjet": "WS", "west jet": "WS", "porter": "PD", "flair": "F8",
    "air transat": "TS", "aeromexico": "AM", "aeroméxico": "AM", "volaris": "Y4",
    "british airways": "BA", "virgin atlantic": "VS", "aer lingus": "EI", "icelandair": "FI",
    "lufthansa": "LH", "air france": "AF", "klm": "KL", "swiss": "LX", "iberia": "IB",
    "condor": "DE", "turkish airlines": "TK", "emirates": "EK", "qatar airways": "QR",
    "japan airlines": "JL", "all nippon": "NH", "korean air": "KE", "cathay pacific": "CX",
    "singapore airlines": "SQ", "eva air": "BR", "qantas": "QF", "air new zealand": "NZ",
    "fiji airways": "FJ", "philippine airlines": "PR", "copa": "CM", "avianca": "AV",
    "latam": "LA", "scandinavian": "SK", "finnair": "AY", "norse atlantic": "N0",
    "ryanair": "FR", "easyjet": "U2",
}
# Names that are also everyday words: written bare ("Delta 123", no "Airlines" or
# "Flight"), they need a number of two or more digits that isn't a year.
COMMON_WORDS = {"alaska", "delta", "united", "american", "southwest", "spirit", "frontier", "breeze",
                "porter", "flair", "swiss", "condor", "copa", "sun country", "allegiant", "hawaiian"}
# IATA codes accepted on their own ("AS 2152"): the carriers above plus a few regionals.
CODES = set(AIRLINES.values()) | {"QX", "OO", "YX", "9E", "MQ", "OH", "ZW", "G7", "C5", "PT", "YV", "QK", "WG", "TS"}
# ICAO codes people paste from FlightAware ("ASA2152") -> IATA.
ICAO = {"ASA": "AS", "HAL": "HA", "DAL": "DL", "UAL": "UA", "AAL": "AA", "SWA": "WN", "JBU": "B6",
        "NKS": "NK", "FFT": "F9", "AAY": "G4", "SCX": "SY", "ACA": "AC", "WJA": "WS", "POE": "PD",
        "BAW": "BA", "VIR": "VS", "DLH": "LH", "AFR": "AF", "KLM": "KL", "UAE": "EK", "QTR": "QR"}

_NAMES = "|".join(sorted((re.escape(n).replace(r"\ ", r"\s+") for n in AIRLINES), key=len, reverse=True))
_NOT_A_TIME = r"(?![\w:]|[.,]\d|\s*(?:a\.?m\b|p\.?m\b|%|°))"
NAME_RE = re.compile(
    rf"(?<![\w])(?P<name>{_NAMES})"
    r"(?P<suffix>(?:\s+(?:airlines?|air\s+lines|airways|air))?(?:\s+(?:flight|flt)\.?)?(?:\s*(?:#|no\.))?)"
    rf"\s*0*(?P<num>\d{{1,4}}){_NOT_A_TIME}",
    re.IGNORECASE)
CODE_RE = re.compile(rf"(?<![A-Za-z0-9])(?P<code>[A-Z]{{3}}|[A-Z][A-Z0-9]|[0-9][A-Z])\s?-?\s?0*(?P<num>\d{{1,4}}){_NOT_A_TIME}")
_ARROW = r"(?:➤|➜|➔|➝|→|⟶|⇒|->|=>|>|–|—|-|✈\ufe0f?|to)"
ROUTE_RE = re.compile(rf"(?<![A-Za-z0-9])(?P<o>[A-Z]{{3}})\s*{_ARROW}\s*(?P<d>[A-Z]{{3}})(?![A-Za-z0-9])")
_MORE_ROUTE = re.compile(rf"\s*{_ARROW}\s*[A-Z]{{3}}(?![A-Za-z0-9])")
_CUE = re.compile(r"\bflight\b|✈", re.IGNORECASE)


@dataclass(frozen=True)
class Match:
    airline: str  # IATA code
    number: str
    origin: str = ""  # IATA airport codes, when the title gives the route
    destination: str = ""

    @property
    def ident(self):
        return f"{self.airline}{self.number}"


def _idents(text, cue):
    found = []
    for m in NAME_RE.finditer(text):
        name = " ".join(m.group("name").lower().split())
        num = str(int(m.group("num")))
        if not int(num):
            continue
        bare = not m.group("suffix").strip()
        year = len(num) == 4 and num[:2] in ("19", "20")
        if bare and year and not cue:
            continue
        if bare and name in COMMON_WORDS and len(num) < 2:
            continue
        found.append((AIRLINES[name], num))
    for m in CODE_RE.finditer(text):
        code = m.group("code")
        code = ICAO.get(code, "") if len(code) == 3 else code if code in CODES else ""
        num = str(int(m.group("num")))
        if code and int(num):
            found.append((code, num))
    return found


def _route(text):
    routes = []
    for m in ROUTE_RE.finditer(text):
        if _MORE_ROUTE.match(text, m.end()):
            return None  # a multi-stop chain: don't pick a leg
        o, d = m.group("o"), m.group("d")
        a, b = airports.get(o), airports.get(d)
        if o != d and a and b and a["code"] == o and b["code"] == d:
            routes.append((o, d))
    return routes[0] if len(set(routes)) == 1 else None


def parse(title, location=""):
    """A :class:`Match` for the flight in an event, or None."""
    title, location = str(title or "")[:200], str(location or "")[:200]
    route = _route(title)
    cue = bool(route or _CUE.search(title))
    idents = set(_idents(title, cue))
    if not idents:
        route = route or _route(location)
        idents = set(_idents(location, bool(route or _CUE.search(location))))
    if len(idents) != 1:
        return None
    (airline, number), = idents
    o, d = route or ("", "")
    return Match(airline, number, o, d)
