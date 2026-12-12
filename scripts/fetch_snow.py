#!/usr/bin/env python3
"""
Fetches hourly SNOTEL data for one or more stations and computes, per station:
  - snowfall totals over the last 12h / 24h / 48h / 7 days: the sum of every hour-to-hour
    INCREASE in snow depth, ignoring wiggles smaller than NOISE_DEPTH_IN and ignoring all decreases
  - high / low observed air temperature over each of those windows
  - current total snow depth
  - current snow water equivalent (SWE), the most recent reading in the hourly data
  - snow density (%) for the last 12h and 24h only: change in snow water equivalent
    divided by snowfall, both measured as the sum of hourly increases

The "7 day" window uses the oldest data point the report returns (the report
covers about 6 days 23 hours), so it never comes back empty just because the
data stops an hour short of a full 168 hours.

Writes the result to data.json in the repo root, which index.html reads.
Add new stations by adding an entry to the STATIONS list below.
"""

import json
import re
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

# To add a new station: find its triplet (id:state:SNTL) and elevation from
# https://wcc.sc.egov.usda.gov/nwcc/yearcount?network=sntl&state=&counttype=statelist
# then add a line here. Latitude/longitude are looked up automatically from NRCS;
# you can also set "lat" and "lon" on a station to override them. "key" becomes the tab id -- keep it short, lowercase, hyphenated.
STATIONS = [
    {"key": "tony-grove", "name": "Tony Grove Lake", "triplet": "823:ut:SNTL", "elevation_ft": 8450},
    {"key": "chalk-creek-1", "name": "Chalk Creek #1", "triplet": "392:ut:SNTL", "elevation_ft": 9160},
    {"key": "farmington", "name": "Farmington", "triplet": "474:ut:SNTL", "elevation_ft": 7920},
    {"key": "snowbird", "name": "Snowbird", "triplet": "766:ut:SNTL", "elevation_ft": 9170},
    {"key": "trial-lake", "name": "Trial Lake", "triplet": "828:ut:SNTL", "elevation_ft": 9970},
    {"key": "togwotee-pass", "name": "Togwotee Pass", "triplet": "822:wy:SNTL", "elevation_ft": 9590},
    {"key": "midway-valley", "name": "Midway Valley", "triplet": "626:ut:SNTL", "elevation_ft": 9830},
    # "name" is the tab label; "snotel_name" (optional) is the official station name shown in the description.
    {"key": "bird-ranch", "name": "Bird Ranch", "snotel_name": "Blind Bull Sum", "triplet": "353:wy:SNTL", "elevation_ft": 8880},
    {"key": "bear-river", "name": "Bear River RS", "triplet": "992:ut:SNTL", "elevation_ft": 8510},
    {"key": "grand-targhee", "name": "Grand Targhee", "triplet": "1082:wy:SNTL", "elevation_ft": 9260},
]

OUTPUT_PATH = "data.json"


def csv_url(triplet):
    return (
        "https://wcc.sc.egov.usda.gov/reportGenerator/view_csv/customSingleStationReport/"
        f"hourly/{triplet}/-192,0/WTEQ::value,SNWD::value,PREC::value,TOBS::value"
    )


def fetch_csv(url, attempts=4, timeout=40):
    """Fetch the NRCS CSV, retrying with a pause between tries (their server sometimes returns 502/504)."""
    last = None
    for i in range(attempts):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "wheretobrap-snow-bot/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read().decode("utf-8", errors="replace")
        except Exception as e:  # noqa: BLE001
            last = e
            if i < attempts - 1:
                time.sleep(4 * (i + 1))
    raise last


def parse_float(s):
    s = s.strip()
    return float(s) if s else None


def parse_rows(csv_text):
    rows = []
    for line in csv_text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or line.startswith("Date,"):
            continue
        parts = line.split(",")
        if len(parts) < 5:
            continue
        try:
            dt = datetime.strptime(parts[0], "%Y-%m-%d %H:%M")
        except ValueError:
            continue
        rows.append(
            {
                "dt": dt,
                "wteq": parse_float(parts[1]),
                "snwd": parse_float(parts[2]),
                "prec": parse_float(parts[3]),
                "tobs": parse_float(parts[4]),
            }
        )
    rows.sort(key=lambda r: r["dt"])
    return rows


def despike_depth(rows):
    """Some sensors report a lone 0 in depth (seen around midnight) between two
    real readings. Treat a single isolated 0 as missing so it can't fake a
    big snowfall or a big loss."""
    for i in range(1, len(rows) - 1):
        cur, prev, nxt = rows[i]["snwd"], rows[i - 1]["snwd"], rows[i + 1]["snwd"]
        if cur == 0 and prev and nxt:
            rows[i]["snwd"] = None
    return rows


def latest_value(rows, field):
    for r in reversed(rows):
        if r[field] is not None:
            return r[field], r["dt"]
    return None, None


def baseline_value(rows, start_dt, field):
    """Last reading at or before start_dt; if there is none, the first reading after it."""
    best = None
    for r in rows:
        if r["dt"] <= start_dt and r[field] is not None:
            best = r[field]
        if r["dt"] > start_dt:
            break
    if best is not None:
        return best
    for r in rows:
        if r["dt"] >= start_dt and r[field] is not None:
            return r[field]
    return None


def high_low(rows, start_dt, end_dt, field):
    vals = [r[field] for r in rows if r[field] is not None and start_dt <= r["dt"] <= end_dt]
    if not vals:
        return None, None
    return max(vals), min(vals)


def round_or_none(x, n=1):
    return None if x is None else round(x, n)


# Sensor wiggle filter. SNOTEL depth is whole inches and bounces +/-1 in hour to hour, so a
# rise only counts once depth is at least this far above its most recent low. (Tested: 2 in is NOT
# enough, ordinary +/-1 in noise still piled up ~50 in over a quiet week; 3 in filters it out.)
NOISE_DEPTH_IN = 3.0
NOISE_SWE_IN = 0.3


def gain_chain(rows, field, threshold):
    """Walk ALL readings once, oldest to newest, and return every counted gain as
    (time, low it rose from, new value). A reading at or below the running reference lowers the
    reference (settling, wind, melt are never subtracted). A reading above it counts only once it is
    at least `threshold` above the reference; then the reference moves up to that reading.
    Every window total is sliced from this one chain, so a longer window can never be smaller than a
    shorter one."""
    ref = None
    steps = []
    for r in rows:
        v = r[field]
        if v is None:
            continue
        if ref is None or v <= ref:
            ref = v
        elif v - ref >= threshold - 1e-9:
            steps.append((r["dt"], ref, v))
            ref = v
    return steps


def positive_gain(rows, start_dt, field, threshold):
    if baseline_value(rows, start_dt, field) is None:
        return None
    return sum(new - old for t, old, new in gain_chain(rows, field, threshold) if t > start_dt)


def gain_steps(rows, start_dt, field, threshold):
    base = baseline_value(rows, start_dt, field)
    if base is None:
        return None, []
    return base, [x for x in gain_chain(rows, field, threshold) if x[0] > start_dt]


def period_stats(rows, latest_dt, hours, current_depth, current_swe, with_density=False):
    # Never reach back past the oldest data point we actually have.
    start_dt = max(latest_dt - timedelta(hours=hours), rows[0]["dt"])

    gain = positive_gain(rows, start_dt, "snwd", NOISE_DEPTH_IN)
    snowfall = None if gain is None else round(gain, 1)

    high, low = high_low(rows, start_dt, latest_dt, "tobs")
    out = {
        "snowfall_in": snowfall,
        "high_f": round_or_none(high),
        "low_f": round_or_none(low),
    }

    if with_density:
        density = None
        swe_gain = positive_gain(rows, start_dt, "wteq", NOISE_SWE_IN)
        # Water gained divided by snow gained, using the same hour-to-hour increases.
        if gain is not None and swe_gain is not None and gain > 0 and swe_gain > 0:
            density = round(swe_gain / gain * 100, 1)
        out["snow_density_pct"] = density

    return out


# ---------------------------------------------------------------------------
# Station coordinates (from NRCS) and NOAA / National Weather Service forecast
# ---------------------------------------------------------------------------
UA = "brap.report snow report (personal project)"
AWDB_URL = "https://wcc.sc.egov.usda.gov/awdbRestApi/services/v1/stations?stationTriplets={}&activeOnly=true"
NWS_POINTS_URL = "https://api.weather.gov/points/{lat:.4f},{lon:.4f}"
NWS_PAGE_URL = "https://forecast.weather.gov/MapClick.php?lat={lat:.4f}&lon={lon:.4f}"


def fetch_json(url, retries=2, timeout=12):
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/geo+json, application/json"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8", errors="replace"))
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(1)
    raise last


def fetch_coords(stations):
    """Look up latitude/longitude for every station from NRCS. Returns {TRIPLET: (lat, lon)}."""
    triplets = ",".join(s["triplet"].upper() for s in stations)
    try:
        rows = fetch_json(AWDB_URL.format(triplets))
    except Exception as e:  # noqa: BLE001
        print(f"WARNING: couldn't look up station coordinates: {e}", file=sys.stderr)
        return {}
    out = {}
    for r in rows if isinstance(rows, list) else []:
        trip = str(r.get("stationTriplet", "")).upper()
        if r.get("latitude") is not None and r.get("longitude") is not None:
            out[trip] = (float(r["latitude"]), float(r["longitude"]))
    return out


SNOW_NOTE_RE = re.compile(r"(New (?:snow|total daytime snow|total nighttime snow)[^.]*?(?:accumulation|amounts?)[^.]*\.)", re.I)


def snow_note(text):
    m = SNOW_NOTE_RE.search(text or "")
    return m.group(1).strip() if m else None


FORECAST_BUDGET_SECONDS = 150
_forecast_started = time.time()


def fetch_forecast(lat, lon):
    """NOAA/NWS 7-day forecast (14 half-day periods) for a point."""
    if time.time() - _forecast_started > FORECAST_BUDGET_SECONDS:
        return {"status": "error", "error": "Skipped: forecast time budget used up", "url": NWS_PAGE_URL.format(lat=lat, lon=lon)}
    try:
        point = fetch_json(NWS_POINTS_URL.format(lat=lat, lon=lon))
        props = point["properties"]
        fc = fetch_json(props["forecast"])
        periods = []
        for p in fc["properties"]["periods"][:14]:
            pop = (p.get("probabilityOfPrecipitation") or {}).get("value")
            periods.append(
                {
                    "name": p.get("name"),
                    "is_day": bool(p.get("isDaytime")),
                    "temp_f": p.get("temperature") if p.get("temperatureUnit", "F") == "F" else None,
                    "short": p.get("shortForecast"),
                    "precip_pct": pop,
                    "wind": " ".join(x for x in [p.get("windDirection"), p.get("windSpeed")] if x) or None,
                    "icon": p.get("icon"),
                    "snow_note": snow_note(p.get("detailedForecast")),
                }
            )
        return {
            "status": "ok",
            "periods": periods,
            "updated": fc["properties"].get("updateTime") or fc["properties"].get("generatedAt"),
            "url": NWS_PAGE_URL.format(lat=lat, lon=lon),
        }
    except Exception as e:  # noqa: BLE001
        print(f"ERROR fetching NOAA forecast for {lat},{lon}: {e}", file=sys.stderr)
        return {"status": "error", "error": str(e), "url": NWS_PAGE_URL.format(lat=lat, lon=lon)}


def fetch_station(station):
    meta = {
        "name": station["name"],
        "triplet": station["triplet"],
        "elevation_ft": station["elevation_ft"],
    }
    if station.get("snotel_name"):
        meta["snotel_name"] = station["snotel_name"]
    if station.get("lat") is not None and station.get("lon") is not None:
        meta["latitude"] = round(station["lat"], 4)
        meta["longitude"] = round(station["lon"], 4)
    try:
        csv_text = fetch_csv(csv_url(station["triplet"]))
        rows = despike_depth(parse_rows(csv_text))
        if not rows:
            raise ValueError("No data rows parsed from SNOTEL response")

        latest_dt = rows[-1]["dt"]
        current_depth, current_depth_dt = latest_value(rows, "snwd")
        current_swe, current_swe_dt = latest_value(rows, "wteq")

        periods = {
            "last_12h": period_stats(rows, latest_dt, 12, current_depth, current_swe, with_density=True),
            "last_24h": period_stats(rows, latest_dt, 24, current_depth, current_swe, with_density=True),
            "last_48h": period_stats(rows, latest_dt, 48, current_depth, current_swe),
            "last_7d": period_stats(rows, latest_dt, 24 * 7, current_depth, current_swe),
        }

        start7 = max(latest_dt - timedelta(hours=24 * 7), rows[0]["dt"])
        base7, steps7 = gain_steps(rows, start7, "snwd", NOISE_DEPTH_IN)
        math7d = {
            "start": start7.strftime("%Y-%m-%d %H:%M"),
            "end": latest_dt.strftime("%Y-%m-%d %H:%M"),
            "threshold_in": NOISE_DEPTH_IN,
            "start_depth_in": base7,
            "end_depth_in": current_depth,
            "steps": [
                {"t": t.strftime("%Y-%m-%d %H:%M"), "from": old, "to": new, "gain": round(new - old, 1)}
                for t, old, new in steps7
            ],
        }

        return {
            "station": meta,
            "math_7d": math7d,
            "as_of": latest_dt.strftime("%Y-%m-%d %H:%M"),
            "current_snow_depth_in": round_or_none(current_depth),
            "current_snow_depth_as_of": current_depth_dt.strftime("%Y-%m-%d %H:%M")
            if current_depth_dt
            else None,
            "current_swe_in": round_or_none(current_swe),
            "current_swe_as_of": current_swe_dt.strftime("%Y-%m-%d %H:%M") if current_swe_dt else None,
            "periods": periods,
            "updated_utc": datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
            "forecast": fetch_forecast(station["lat"], station["lon"])
            if station.get("lat") is not None and station.get("lon") is not None
            else {"status": "error", "error": "No coordinates for this station"},
            "status": "ok",
        }

    except Exception as e:
        print(f"ERROR fetching/parsing {station['name']}: {e}", file=sys.stderr)
        return {"station": meta, "status": "error", "error": str(e)}


def main():
    coords = fetch_coords(STATIONS)
    for station in STATIONS:
        if station.get("lat") is None and station["triplet"].upper() in coords:
            station["lat"], station["lon"] = coords[station["triplet"].upper()]

    # Last good data, so a bad NRCS day doesn't wipe the site.
    previous = {}
    try:
        with open(OUTPUT_PATH) as f:
            previous = json.load(f).get("stations", {})
    except Exception:  # noqa: BLE001
        pass

    # Fetch a few stations at once so retries don't add up one after another.
    results = {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = {s["key"]: pool.submit(fetch_station, s) for s in STATIONS}
        for key, fut in futures.items():
            results[key] = fut.result()

    stations_data = {}
    for station in STATIONS:
        key = station["key"]
        entry = results[key]
        prev = previous.get(key)
        if entry.get("status") != "ok" and prev and prev.get("status") == "ok":
            prev = dict(prev)
            prev["stale"] = True
            prev["stale_error"] = entry.get("error")
            # keep today's forecast info out of it; the old forecast is still the latest we have
            entry = prev
        stations_data[key] = entry

    data = {
        "stations": stations_data,
        "station_order": [s["key"] for s in STATIONS],
        "fetched_at_utc": datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
    }

    with open(OUTPUT_PATH, "w") as f:
        json.dump(data, f, indent=2)

    print(json.dumps(data, indent=2))


if __name__ == "__main__":
    main()
