"""Read-only clock: local time in the PC's configured zone, UTC, and conversion to other places.

Local zone: Windows stores a Windows zone name ("Central Standard Time"); `tzlocal` maps it to IANA with the
CLDR windowsZones table. If that mapping fails the result says so (`timezone_resolved: false`) and reports the
OS offset instead of silently substituting a zone.

Places are resolved deterministically from the IANA database shipped in `tzdata` (no phrase lists):
  1. an IANA zone id ("Asia/Tokyo") or alias ("UTC", "Japan", "US/Eastern" — themselves IANA links),
  2. a city that names a zone ("Tokyo", "new york", "Sao Paulo"),
  3. a country from iso3166.tab / zone.tab ("Japan", "Pakistan", "United States", "UK", "JP"):
     one zone -> resolved; several -> `ambiguous` with each candidate's current time,
  4. otherwise `resolved: false` with close-name suggestions (difflib), never a guess.
"""

from __future__ import annotations

import difflib
import functools
import unicodedata
from datetime import UTC, datetime, timedelta, tzinfo
from importlib import resources
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

MAX_CANDIDATES = 8


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    return " ".join(s.replace("_", " ").replace("-", " ").lower().split())


def _tab(name: str) -> list[list[str]]:
    text = resources.files("tzdata").joinpath("zoneinfo", name).read_text(encoding="utf-8")
    return [line.split("\t") for line in text.splitlines() if line and not line.startswith("#")]


@functools.cache
def _index() -> tuple[dict[str, str], dict[str, list[str]], dict[str, str]]:
    """(normalized city -> zone, country code -> zones, normalized country name/code -> code)."""
    zones = {z for z in available_timezones() if "/" in z and not z.startswith(("Etc/", "SystemV/"))}
    cities: dict[str, str] = {}
    for z in sorted(zones, key=len):  # prefer the shorter, canonical id on clashes
        cities.setdefault(_norm(z.rsplit("/", 1)[-1]), z)
    by_country: dict[str, list[str]] = {}
    for row in _tab("zone.tab"):
        by_country.setdefault(row[0], []).append(row[2])
    names: dict[str, str] = {}
    for code, name in (r[:2] for r in _tab("iso3166.tab")):
        names[_norm(code)] = code
        names[_norm(name)] = code
        if "(" in name:  # "Britain (UK)" -> also "britain", "uk"
            head, _, inner = name.partition("(")
            names.setdefault(_norm(head), code)
            names.setdefault(_norm(inner.rstrip(")")), code)
    return cities, by_country, names


def local_zone() -> tuple[tzinfo, str, bool]:
    """(tzinfo, IANA name or OS label, resolved?)."""
    try:
        import tzlocal
        name = tzlocal.get_localzone_name()
        if name:
            return ZoneInfo(name), name, True
    except Exception:  # noqa: BLE001, S110 — fall through to the OS offset, reported as unresolved
        pass
    tz = datetime.now().astimezone().tzinfo or UTC
    return tz, str(datetime.now(tz).tzname()), False


def _offset(d: timedelta | None) -> str:
    if d is None:
        return "+00:00"
    sign = "-" if d < timedelta(0) else "+"
    m = abs(int(d.total_seconds())) // 60
    return f"{sign}{m // 60:02d}:{m % 60:02d}"


def describe(now_utc: datetime, tz: tzinfo, label: str, local_date: str | None = None) -> dict[str, Any]:
    t = now_utc.astimezone(tz)
    out: dict[str, Any] = {
        "timezone": label, "iso": t.isoformat(timespec="seconds"), "date": t.date().isoformat(),
        "weekday": t.strftime("%A"), "time_24h": t.strftime("%H:%M"),
        "time_12h": t.strftime("%I:%M %p").lstrip("0"), "utc_offset": _offset(t.utcoffset()),
        "abbreviation": t.tzname(), "dst": bool(t.dst()),
    }
    if local_date is not None and out["date"] != local_date:
        out["day_vs_local"] = "next day" if out["date"] > local_date else "previous day"
    return out


def resolve_place(place: str) -> dict[str, Any]:
    """-> {"zone": id} | {"ambiguous": [ids], "country": code} | {"unknown": True, "suggestions": [...]}."""
    raw = place.strip()
    for cand in (raw, raw.replace(" ", "_"), "/".join(p.capitalize() for p in raw.replace(" ", "_").split("/"))):
        try:
            ZoneInfo(cand)
        except (ZoneInfoNotFoundError, ValueError):
            continue
        return {"zone": cand}
    cities, by_country, names = _index()
    key = _norm(raw)
    if key in cities:
        return {"zone": cities[key]}
    if key in names:
        code = names[key]
        zs = by_country.get(code, [])
        if len(zs) == 1:
            return {"zone": zs[0], "country": code}
        if zs:
            return {"ambiguous": zs, "country": code}
    pool = list(cities) + list(names)
    sugg = difflib.get_close_matches(key, pool, n=5, cutoff=0.75)
    return {"unknown": True, "suggestions": [cities.get(s) or s for s in sugg]}


def current_time(location: str | None = None, now_utc: datetime | None = None) -> dict[str, Any]:
    now = now_utc or datetime.now(UTC)
    tz, label, ok = local_zone()
    local = describe(now, tz, label)
    out: dict[str, Any] = {"local": local, "timezone_resolved": ok,
                           "utc": now.astimezone(UTC).isoformat(timespec="seconds")}
    if not ok:
        out["note"] = "local IANA zone could not be determined; times use the OS offset"
    if location:
        r = resolve_place(location)
        if "zone" in r:
            out["location"] = {"query": location, "resolved": True,
                               **describe(now, ZoneInfo(r["zone"]), r["zone"], local["date"])}
        elif "ambiguous" in r:
            seen: dict[str, str] = {}  # one representative zone per distinct current UTC offset
            for z in r["ambiguous"]:
                seen.setdefault(_offset(now.astimezone(ZoneInfo(z)).utcoffset()), z)
            out["location"] = {
                "query": location, "resolved": False, "ambiguous": True, "country": r["country"],
                "zone_count": len(r["ambiguous"]), "distinct_offsets": len(seen),
                "candidates": [describe(now, ZoneInfo(z), z, local["date"])
                               for z in list(seen.values())[:MAX_CANDIDATES]],
                "note": "this place spans several time zones; ask which city, or give the main ones"}
        else:
            out["location"] = {"query": location, "resolved": False, "suggestions": r["suggestions"],
                               "note": "unknown place; do not guess a time zone"}
    return out
