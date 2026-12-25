"""Rebuild places.tsv.gz, the place list that search looks through before it asks any server.

    pip install geonamescache
    git clone https://github.com/audiala/open-data && git clone https://github.com/Flightmussy/detourmap-places
    git clone https://github.com/davidmegginson/ourairports-data
    python packaging/places.py <folder with those three clones>

Sources: GeoNames (CC BY 4.0), Audiala (CC BY 4.0), Detourmap (CC0), OurAirports (public domain).
"""
import csv
import gzip
import json
import math
import sys
from pathlib import Path

import geonamescache

src, out = Path(sys.argv[1]), Path(__file__).parent.parent / "places.tsv.gz"
geo = geonamescache.GeonamesCache(min_city_population=1000)
rows, seen = [], set()  # (score, name, region, lat, lon)
cities, in_country = {}, {}  # name -> where the bigger ones are; (name, country) -> where all of them are


def rows_of(path):
    with open(src / path, encoding="utf-8", newline="") as f:
        yield from csv.DictReader(f)


def add_landmark(score: float, name: str, region: str, lat, lon) -> None:
    """Some "landmarks" are whole cities, placed carelessly. The real city entry is better."""
    if not any(math.dist((float(lat), float(lon)), at) < 1 for at in cities.get(name.lower(), [])):
        add(score, name, region, lat, lon)


def add(score: float, name: str, region: str, lat, lon) -> None:
    name, lat, lon = " ".join(name.split()), float(lat), float(lon)
    key = (name.lower(), round(lat, 1), round(lon, 1))
    if name and key not in seen:
        seen.add(key)
        rows.append((score, name, region, lat, lon))


# The score puts places people mean first: a city's by its size, a landmark's by how many Wikipedias cover it.
fame = lambda languages: 3.2 + 1.9 * math.log10(max(1, languages))
for c in geo.get_cities().values():
    if c["population"] >= 1000:
        state = f"{c['admin1code']}, " if c["countrycode"] == "US" else ""
        add(math.log10(c["population"]), c["name"], state + c["countrycode"], c["latitude"], c["longitude"])
        in_country.setdefault((c["name"].lower(), c["countrycode"]), []).append((c["latitude"], c["longitude"]))
        if c["population"] >= 15000:
            cities.setdefault(c["name"].lower(), []).append((c["latitude"], c["longitude"]))
for p in rows_of("open-data/data/audiala-places.csv"):
    where = in_country.get((p["city_en"].lower(), p["country_iso2"]))
    if where and not any(math.dist((float(p["latitude"]), float(p["longitude"])), at) < 1 for at in where):
        continue  # nowhere near the city it says it's in, so the position is wrong
    city = f"{p['city_en']}, " if p["city_en"] and p["city_en"] != p["name_en"] else ""
    add_landmark(fame(int(p["sitelinks"] or 0)), p["name_en"], city + p["country_iso2"], p["latitude"], p["longitude"])
for p in rows_of("detourmap-places/data/places.csv"):
    if int(p["fame_rank"]) <= 15000:
        add_landmark(7.5 - 0.75 * math.log10(int(p["fame_rank"])), p["name"], p["iso"], p["latitude"], p["longitude"])
for a in rows_of("ourairports-data/airports.csv"):
    if a["iata_code"] and a["scheduled_service"] == "yes" and a["type"] in ("large_airport", "medium_airport"):
        city = f"{a['municipality']}, " if a["municipality"] else ""
        score = 5.6 if a["type"] == "large_airport" else 4.4
        add(score, f"{a['name']} ({a['iata_code']})", city + a["iso_country"], a["latitude_deg"], a["longitude_deg"])

rows.sort(key=lambda r: -r[0])
states = {code: s["name"] for code, s in geo.get_us_states().items()}
lines = [json.dumps({"states": states}, separators=(",", ":"))]
lines += [f"{name}\t{region}\t{lat:.5f}\t{lon:.5f}" for _, name, region, lat, lon in rows]
out.write_bytes(gzip.compress("\n".join(lines).encode(), 9, mtime=0))
print(f"{len(rows)} places, {out.stat().st_size / 1e6:.1f} MB")
