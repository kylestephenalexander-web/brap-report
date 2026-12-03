#!/usr/bin/env python3
"""
Fetches hourly SNOTEL data for one or more stations and computes, per station:
  - snowfall totals over the last 12h / 24h / 48h / 7 days (change in snow depth)
  - high / low observed air temperature over each of those windows
  - current total snow depth
  - snow density (%) for the last 12h and 24h only: change in snow water equivalent
    divided by change in snow depth

The "7 day" window uses the oldest data point the report returns (the report
covers about 6 days 23 hours), so it never comes back empty just because the
data stops an hour short of a full 168 hours.

Writes the result to data.json in the repo root, which index.html reads.
Add new stations by adding an entry to the STATIONS list below.
"""

import json
import sys
import urllib.request
from datetime import datetime, timedelta

# To add a new station: find its triplet (id:state:SNTL) and elevation from
# https://wcc.sc.egov.usda.gov/nwcc/yearcount?network=sntl&state=&counttype=statelist
# then add a line here. "key" becomes the tab id -- keep it short, lowercase, hyphenated.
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


def fetch_csv(url):
    req = urllib.request.Request(url, headers={"User-Agent": "wheretobrap-snow-bot/1.0"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.read().decode("utf-8", errors="replace")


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


def period_stats(rows, latest_dt, hours, current_depth, current_swe, with_density=False):
    # Never reach back past the oldest data point we actually have.
    start_dt = max(latest_dt - timedelta(hours=hours), rows[0]["dt"])

    start_depth = baseline_value(rows, start_dt, "snwd")
    snowfall = None
    if start_depth is not None and current_depth is not None:
        snowfall = max(0.0, round(current_depth - start_depth, 1))

    high, low = high_low(rows, start_dt, latest_dt, "tobs")
    out = {
        "snowfall_in": snowfall,
        "high_f": round_or_none(high),
        "low_f": round_or_none(low),
    }

    if with_density:
        density = None
        start_swe = baseline_value(rows, start_dt, "wteq")
        if (
            start_depth is not None
            and current_depth is not None
            and start_swe is not None
            and current_swe is not None
        ):
            d_depth = current_depth - start_depth
            d_swe = current_swe - start_swe
            # Only meaningful when the pack actually grew in both depth and water.
            if d_depth > 0 and d_swe > 0:
                density = round(d_swe / d_depth * 100, 1)
        out["snow_density_pct"] = density

    return out


def fetch_station(station):
    meta = {
        "name": station["name"],
        "triplet": station["triplet"],
        "elevation_ft": station["elevation_ft"],
    }
    if station.get("snotel_name"):
        meta["snotel_name"] = station["snotel_name"]
    try:
        csv_text = fetch_csv(csv_url(station["triplet"]))
        rows = despike_depth(parse_rows(csv_text))
        if not rows:
            raise ValueError("No data rows parsed from SNOTEL response")

        latest_dt = rows[-1]["dt"]
        current_depth, current_depth_dt = latest_value(rows, "snwd")
        current_swe, _ = latest_value(rows, "wteq")

        periods = {
            "last_12h": period_stats(rows, latest_dt, 12, current_depth, current_swe, with_density=True),
            "last_24h": period_stats(rows, latest_dt, 24, current_depth, current_swe, with_density=True),
            "last_48h": period_stats(rows, latest_dt, 48, current_depth, current_swe),
            "last_7d": period_stats(rows, latest_dt, 24 * 7, current_depth, current_swe),
        }

        return {
            "station": meta,
            "as_of": latest_dt.strftime("%Y-%m-%d %H:%M"),
            "current_snow_depth_in": round_or_none(current_depth),
            "current_snow_depth_as_of": current_depth_dt.strftime("%Y-%m-%d %H:%M")
            if current_depth_dt
            else None,
            "periods": periods,
            "status": "ok",
        }

    except Exception as e:
        print(f"ERROR fetching/parsing {station['name']}: {e}", file=sys.stderr)
        return {"station": meta, "status": "error", "error": str(e)}


def main():
    stations_data = {}
    for station in STATIONS:
        stations_data[station["key"]] = fetch_station(station)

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
