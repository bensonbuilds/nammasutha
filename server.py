#!/usr/bin/env python3
"""Local NammaSutha preview server with a private Google weather/AQI bridge."""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
import base64
import csv
import io
import math
import re
import shutil
import subprocess
import tempfile
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from html import unescape
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
CACHE_SECONDS = 600
cache: dict[tuple[float, float], tuple[float, dict]] = {}
METRO_FEED_URL = "https://raw.githubusercontent.com/Vonter/bmrcl-gtfs/main/gtfs/bmrcl.zip"
METRO_CACHE_SECONDS = 6 * 60 * 60
metro_cache: tuple[float, dict] | None = None
BMTC_FEED_URL = "https://raw.githubusercontent.com/Vonter/bmtc-gtfs/main/gtfs/bmtc.zip"
BMTC_CACHE_SECONDS = 12 * 60 * 60
bmtc_cache: tuple[float, dict] | None = None
bmtc_stop_time_cache: dict[str, list[dict[str, str]]] = {}
BTP_CACHE_SECONDS = 4 * 60 * 60
btp_cache: tuple[float, dict] | None = None
btp_location_cache: dict[str, dict | None] = {}
BESCOM_CACHE_SECONDS = 4 * 60 * 60
bescom_cache: tuple[float, dict] | None = None
BWSSB_CACHE_SECONDS = 4 * 60 * 60
bwssb_cache: tuple[float, dict] | None = None
BWSSB_HOME_URL = "https://bwssb.karnataka.gov.in/"
bwssb_document_area_cache: dict[str, list[dict]] = {}
BENGAWALK_BASE_URL = "https://raw.githubusercontent.com/Vonter/city-officials/main/static/blr/"
BENGAWALK_LAYERS = {
    "gbaCorporation": "boundaries_gba_corporation.json",
    "ward": "boundaries_gba_ward.json",
    "gbaZone": "boundaries_gba_zone.json",
    "gbaDivision": "boundaries_gba_division.json",
    "bescomSection": "boundaries_bescom_section.json",
    "bwssbServiceStation": "boundaries_bwssb_service_station.json",
    "policeCity": "boundaries_police_city.json",
    "policeTraffic": "boundaries_police_traffic.json",
    "policeTrafficAcp": "boundaries_police_traffic_acp.json",
    "policeTrafficDcp": "boundaries_police_traffic_dcp.json",
    "pincode": "boundaries_pincode.json",
}
BENGAWALK_CACHE_SECONDS = 24 * 60 * 60
bengawalk_cache: tuple[float, dict[str, list[dict]]] | None = None
bengawalk_officials_cache: tuple[float, list[dict]] | None = None
SOURCE_CACHE_DIR = ROOT / ".data-cache"
SOURCE_DISK_CACHE_SECONDS = 24 * 60 * 60


def load_env() -> dict[str, str]:
    """Read only simple KEY=value pairs from the private local .env file."""
    values = dict(os.environ)
    for name in (".env", ".env.local"):
        env_file = ROOT / name
        if not env_file.exists():
            continue
        for raw_line in env_file.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                values.setdefault(key.strip(), value.strip())
    return values


def request_json(url: str, *, body: dict | None = None) -> dict:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=12) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        details = error.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Google returned {error.code}: {details[:240]}") from error
    except urllib.error.URLError as error:
        raise RuntimeError("Could not reach Google data services.") from error


def request_x_json(url: str, bearer_token: str) -> dict:
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {bearer_token}"})
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        details = error.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"X API returned {error.code}: {details[:240]}") from error
    except urllib.error.URLError as error:
        raise RuntimeError("Could not reach the X API.") from error


def request_text(url: str) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": "NammaSutha civic-notice collector/0.1"})
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as error:
        raise RuntimeError(f"Official source returned {error.code}.") from error
    except urllib.error.URLError as error:
        raise RuntimeError("Could not reach the official source.") from error


def fetch_source_bytes(url: str, cache_name: str, *, timeout: int) -> bytes:
    """Use a fresh public source when available, otherwise retain the last cached snapshot."""
    cache_path = SOURCE_CACHE_DIR / cache_name
    if cache_path.exists() and time.time() - cache_path.stat().st_mtime < SOURCE_DISK_CACHE_SECONDS:
        return cache_path.read_bytes()
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            payload = response.read()
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_bytes(payload)
        except OSError:
            # A non-writable cache must not block a successful public-source response.
            pass
        return payload
    except (urllib.error.URLError, OSError):
        if cache_path.exists():
            return cache_path.read_bytes()
        raise


def normalise_weather(data: dict) -> dict:
    condition = data.get("weatherCondition", {}).get("description", {}).get("text", "Current conditions")
    temperature = data.get("temperature", {}).get("degrees")
    feels_like = data.get("feelsLikeTemperature", {}).get("degrees")
    precipitation = data.get("precipitation", {})
    chance = precipitation.get("probability", {}).get("percent")
    return {
        "condition": condition,
        "temperatureC": temperature,
        "feelsLikeC": feels_like,
        "rainChance": chance,
        "observedAt": data.get("currentTime"),
        "source": "Google Weather API",
        "type": "observed",
    }


def normalise_air_quality(data: dict) -> dict:
    indexes = data.get("indexes", [])
    index = next((item for item in indexes if item.get("code") == "uaqi"), indexes[0] if indexes else {})
    pollutants = data.get("pollutants", [])
    dominant = next((item for item in pollutants if item.get("additionalInfo", {}).get("sources")), pollutants[0] if pollutants else {})
    return {
        "value": index.get("aqi"),
        "category": index.get("category", "Unknown").replace("_", " ").title(),
        "indexName": index.get("displayName", "Universal AQI"),
        "dominantPollutant": dominant.get("displayName"),
        "observedAt": data.get("dateTime"),
        "source": "Google Air Quality API",
        "type": "modelled / observed blend",
    }


def conditions(latitude: float, longitude: float) -> dict:
    cache_key = (round(latitude, 3), round(longitude, 3))
    cached = cache.get(cache_key)
    if cached and time.time() - cached[0] < CACHE_SECONDS:
        return {**cached[1], "cached": True}

    api_key = load_env().get("GOOGLE_DATA_API_KEY", "")
    if not api_key or api_key == "paste-your-private-data-key-here":
        raise ValueError("Missing GOOGLE_DATA_API_KEY in the private .env file.")

    weather_query = urllib.parse.urlencode({
        "key": api_key,
        "location.latitude": latitude,
        "location.longitude": longitude,
        "unitsSystem": "METRIC",
        "languageCode": "en",
    })
    result: dict = {"location": {"latitude": latitude, "longitude": longitude}, "fetchedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "cached": False}
    errors: dict[str, str] = {}

    try:
        result["weather"] = normalise_weather(request_json(f"https://weather.googleapis.com/v1/currentConditions:lookup?{weather_query}"))
    except RuntimeError as error:
        errors["weather"] = str(error)

    try:
        air_url = "https://airquality.googleapis.com/v1/currentConditions:lookup?" + urllib.parse.urlencode({"key": api_key})
        result["airQuality"] = normalise_air_quality(request_json(air_url, body={
            "location": {"latitude": latitude, "longitude": longitude},
            "universalAqi": True,
            "extraComputations": ["LOCAL_AQI", "DOMINANT_POLLUTANT_CONCENTRATION"],
            "languageCode": "en",
        }))
    except RuntimeError as error:
        errors["airQuality"] = str(error)

    if errors:
        result["errors"] = errors
    if not result.get("weather") and not result.get("airQuality"):
        raise RuntimeError("Neither Google data service returned a reading. " + " ".join(errors.values()))
    cache[cache_key] = (time.time(), result)
    return result


def gtfs_time_to_seconds(value: str) -> int:
    hours, minutes, seconds = (int(part) for part in value.split(":"))
    return hours * 3600 + minutes * 60 + seconds


def haversine_meters(latitude_a: float, longitude_a: float, latitude_b: float, longitude_b: float) -> int:
    radius = 6_371_000
    latitude_delta = math.radians(latitude_b - latitude_a)
    longitude_delta = math.radians(longitude_b - longitude_a)
    a = math.sin(latitude_delta / 2) ** 2 + math.cos(math.radians(latitude_a)) * math.cos(math.radians(latitude_b)) * math.sin(longitude_delta / 2) ** 2
    return round(2 * radius * math.asin(math.sqrt(a)))


def decode_topology_arc(topology: dict, index: int) -> list[list[float]]:
    """Decode a TopoJSON delta-encoded arc into ordinary longitude/latitude points."""
    arc = topology["arcs"][index if index >= 0 else ~index]
    scale = topology.get("transform", {}).get("scale", [1, 1])
    translate = topology.get("transform", {}).get("translate", [0, 0])
    x = y = 0
    points = []
    for delta_x, delta_y in arc:
        x += delta_x
        y += delta_y
        points.append([translate[0] + x * scale[0], translate[1] + y * scale[1]])
    return list(reversed(points)) if index < 0 else points


def stitch_topology_ring(topology: dict, arc_indexes: list[int]) -> list[list[float]]:
    ring: list[list[float]] = []
    for arc_index in arc_indexes:
        arc = decode_topology_arc(topology, arc_index)
        ring.extend(arc if not ring else arc[1:])
    return ring


def topology_features(topology: dict) -> list[dict]:
    """Convert the small published boundary TopoJSON files to GeoJSON-like features."""
    objects = topology.get("objects", {})
    collection = next(iter(objects.values()), {})
    features = []
    for geometry in collection.get("geometries", []):
        kind = geometry.get("type")
        if kind == "Polygon":
            coordinates = [stitch_topology_ring(topology, ring) for ring in geometry.get("arcs", [])]
        elif kind == "MultiPolygon":
            coordinates = [
                [stitch_topology_ring(topology, ring) for ring in polygon]
                for polygon in geometry.get("arcs", [])
            ]
        else:
            continue
        features.append({"type": "Feature", "properties": geometry.get("properties", {}), "geometry": {"type": kind, "coordinates": coordinates}})
    return features


def point_in_ring(longitude: float, latitude: float, ring: list[list[float]]) -> bool:
    inside = False
    for current, previous in zip(ring, ring[-1:] + ring[:-1]):
        current_x, current_y = current
        previous_x, previous_y = previous
        crosses = (current_y > latitude) != (previous_y > latitude)
        if crosses and longitude < (previous_x - current_x) * (latitude - current_y) / (previous_y - current_y) + current_x:
            inside = not inside
    return inside


def feature_contains(feature: dict, latitude: float, longitude: float) -> bool:
    geometry = feature["geometry"]
    polygons = [geometry["coordinates"]] if geometry["type"] == "Polygon" else geometry["coordinates"]
    for polygon in polygons:
        if polygon and point_in_ring(longitude, latitude, polygon[0]) and not any(point_in_ring(longitude, latitude, hole) for hole in polygon[1:]):
            return True
    return False


def load_bengawalk_boundaries() -> dict[str, list[dict]]:
    global bengawalk_cache
    if bengawalk_cache and time.time() - bengawalk_cache[0] < BENGAWALK_CACHE_SECONDS:
        return bengawalk_cache[1]
    try:
        def fetch_layer(item: tuple[str, str]) -> tuple[str, list[dict]]:
            name, filename = item
            payload = fetch_source_bytes(BENGAWALK_BASE_URL + filename, f"bengawalk/{filename}", timeout=25)
            return name, topology_features(json.loads(payload))
        with ThreadPoolExecutor(max_workers=len(BENGAWALK_LAYERS)) as executor:
            layers = dict(executor.map(fetch_layer, BENGAWALK_LAYERS.items()))
    except (urllib.error.URLError, json.JSONDecodeError, KeyError, IndexError, TypeError) as error:
        raise RuntimeError("Bengawalk boundary data is temporarily unavailable.") from error
    bengawalk_cache = (time.time(), layers)
    return layers


def load_bengawalk_officials() -> list[dict]:
    global bengawalk_officials_cache
    if bengawalk_officials_cache and time.time() - bengawalk_officials_cache[0] < BENGAWALK_CACHE_SECONDS:
        return bengawalk_officials_cache[1]
    try:
        records = json.loads(fetch_source_bytes(BENGAWALK_BASE_URL + "officials.json", "bengawalk/officials.json", timeout=35))
    except (urllib.error.URLError, json.JSONDecodeError, TypeError) as error:
        raise RuntimeError("Bengawalk official records are temporarily unavailable.") from error
    bengawalk_officials_cache = (time.time(), records)
    return records


def normalise_area_name(value: str) -> str:
    value = value.lower().strip()
    if ":" in value:
        value = value.split(":", 1)[1]
    return "".join(character for character in value if character.isalnum())


def matched_officials(matches: dict[str, str]) -> list[dict]:
    department_hints = {
        "gbaCorporation": ("gba_corporation",),
        "ward": ("gba_ward", "bbmp_ward"),
        "bescomSection": ("bescom",),
        "bwssbServiceStation": ("bwssb",),
        "policeCity": ("police_city", "police"),
        "policeTraffic": ("police_traffic",),
        "policeTrafficAcp": ("police_traffic_acp",),
        "policeTrafficDcp": ("police_traffic_dcp",),
        "gbaZone": ("gba_zone",),
        "gbaDivision": ("gba_division",),
    }
    results = []
    records = load_bengawalk_officials()
    for match_type, area_name in matches.items():
        target = normalise_area_name(area_name)
        candidates = []
        for record in records:
            department = record.get("Department", "").lower()
            record_area = normalise_area_name(str(record.get("Area", "")))
            designation = str(record.get("Designation", ""))
            has_contact = any(record.get(field) for field in ("Name", "Phone", "E-Mail"))
            if "former" in designation.lower() or not has_contact or not record_area or not any(hint in department for hint in department_hints.get(match_type, ())):
                continue
            if record_area == target or record_area in target or target in record_area:
                name = str(record.get("Name", "")).strip()
                candidates.append({
                    "areaType": match_type,
                    "area": area_name,
                    "department": record.get("Department", ""),
                    "designation": designation,
                    "name": "" if name in {"-", "—", "N/A"} else name,
                    "phone": record.get("Phone", ""),
                    "email": record.get("E-Mail", ""),
                    "source": record.get("Source", ""),
                    "notes": record.get("Notes", ""),
                })
        results.extend(candidates[:2])
    return results


def bengawalk_matches(latitude: float, longitude: float) -> tuple[dict[str, str], list[dict]]:
    layers = load_bengawalk_boundaries()
    matches = {}
    boundary_features = []
    for layer_name, features in layers.items():
        feature = next((item for item in features if feature_contains(item, latitude, longitude)), None)
        if feature:
            name = feature.get("properties", {}).get("namecol", "Unnamed area")
            matches[layer_name] = name
            boundary_features.append({"type": "Feature", "properties": {"layer": layer_name, "name": name}, "geometry": feature["geometry"]})
    return matches, boundary_features


def bengawalk_area(latitude: float, longitude: float) -> dict:
    matches, boundary_features = bengawalk_matches(latitude, longitude)
    return {
        "location": {"latitude": latitude, "longitude": longitude},
        "matches": matches,
        "boundaries": {"type": "FeatureCollection", "features": boundary_features},
        "officials": matched_officials(matches),
        "fetchedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "source": "Bengawalk City Officials published boundary data",
        "sourceUrl": "https://github.com/Vonter/city-officials",
        "attribution": "Bengawalk City Officials data · CC BY 4.0",
    }


GBA_CORPORATION_X = {
    "Bengaluru Central City Corporation": {"handle": "@BCCCofficial", "url": "https://x.com/BCCCofficial", "label": "Bengaluru Central City Corporation"},
    "Bengaluru East City Corporation": {"handle": "@EASTCITYCORP", "url": "https://x.com/EASTCITYCORP", "label": "Bengaluru East City Corporation"},
    "Bengaluru North City Corporation": {"handle": "@BNCCofficial", "url": "https://x.com/BNCCofficial", "label": "Bengaluru North City Corporation"},
    "Bengaluru South City Corporation": {"handle": "@comm_blr_south", "url": "https://x.com/comm_blr_south", "label": "Bengaluru South City Corporation"},
    "Bengaluru West City Corporation": {"handle": "@BWCCofficial", "url": "https://x.com/BWCCofficial", "label": "Bengaluru West City Corporation"},
}

REPORT_ROUTING = {
    "garbage": {"authority_types": ("ward", "gbaCorporation"), "tags": "corporation", "summary": "your ward public-works and city-corporation sanitation responsibility"},
    "road": {"authority_types": ("ward", "gbaCorporation"), "tags": "corporation", "summary": "your ward public-works and city-corporation road-maintenance responsibility"},
    "water": {"authority_types": ("bwssbServiceStation",), "tags": "water", "summary": "the BWSSB service coverage matched to this point"},
    "power": {"authority_types": ("bescomSection",), "tags": "power", "summary": "the BESCOM electricity section matched to this point"},
    "traffic": {"authority_types": ("policeTraffic", "policeTrafficAcp", "policeTrafficDcp"), "tags": "traffic", "summary": "the Bengaluru Traffic Police area matched to this point"},
    "safety": {"authority_types": ("policeCity",), "tags": "safety", "summary": "the local police jurisdiction matched to this point"},
    "other": {"authority_types": ("ward", "gbaCorporation"), "tags": "corporation", "summary": "your ward public-works and city-corporation responsibility"},
}


def report_route(latitude: float, longitude: float, issue: str) -> dict:
    route = REPORT_ROUTING.get(issue, REPORT_ROUTING["other"])
    matches, _ = bengawalk_matches(latitude, longitude)
    authorities = [record for record in matched_officials(matches) if record["areaType"] in route["authority_types"]]
    authorities = authorities[:2]
    tags: list[dict] = []
    tag_kind = route["tags"]
    if tag_kind == "corporation":
        record = GBA_CORPORATION_X.get(matches.get("gbaCorporation", ""))
        if record:
            tags.append({**record, "verified": "Published GBA corporation social-media record"})
    elif tag_kind == "power":
        tags.append({"handle": "@NammaBESCOM", "url": "https://x.com/NammaBESCOM", "label": "BESCOM", "verified": "Official BESCOM public-post source"})
    elif tag_kind == "water":
        tags.append({"handle": "@chairmanbwssb", "url": "https://x.com/chairmanbwssb", "label": "Bangalore Water Supply and Sewerage Board", "verified": "Official BWSSB public-post source"})
    elif tag_kind == "traffic":
        tags.append({"handle": "@blrcitytraffic", "url": "https://x.com/blrcitytraffic", "label": "Bengaluru Traffic Police", "verified": "Official Bengaluru Traffic Police public-post source"})
    elif tag_kind == "safety":
        tags.append({"handle": "@BlrCityPolice", "url": "https://x.com/BlrCityPolice", "label": "Bengaluru City Police", "verified": "Official Bengaluru City Police public account"})
    return {
        "issue": issue,
        "location": {"latitude": latitude, "longitude": longitude},
        "matches": {key: matches.get(key) for key in set(route["authority_types"]) | {"gbaCorporation", "ward"} if matches.get(key)},
        "authorities": authorities,
        "tags": tags,
        "summary": route["summary"],
        "source": "Bengawalk City Officials boundaries and official public-account records",
        "fetchedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


def load_metro_feed() -> dict:
    global metro_cache
    if metro_cache and time.time() - metro_cache[0] < METRO_CACHE_SECONDS:
        return metro_cache[1]
    try:
        archive = zipfile.ZipFile(io.BytesIO(fetch_source_bytes(METRO_FEED_URL, "gtfs/bmrcl.zip", timeout=20)))
        def rows(name: str) -> list[dict[str, str]]:
            return list(csv.DictReader(io.TextIOWrapper(archive.open(name), encoding="utf-8-sig")))
        stops = rows("stops.txt")
        feed = {
            "stations": [row for row in stops if row.get("location_type") == "1"],
            "platforms": {row["stop_id"]: row.get("parent_station") for row in stops if row.get("parent_station")},
            "trips": {row["trip_id"]: row for row in rows("trips.txt")},
            "routes": {row["route_id"]: row for row in rows("routes.txt")},
            "calendar": rows("calendar.txt"),
            "calendar_dates": rows("calendar_dates.txt"),
            "stop_times": rows("stop_times.txt"),
        }
    except (urllib.error.URLError, zipfile.BadZipFile, KeyError) as error:
        raise RuntimeError("The public BMRCL schedule feed is temporarily unavailable.") from error
    metro_cache = (time.time(), feed)
    return feed


def active_services(feed: dict, service_day: date) -> set[str]:
    weekday = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")[service_day.weekday()]
    service_ids = {row["service_id"] for row in feed["calendar"] if row.get(weekday) == "1" and row["start_date"] <= service_day.strftime("%Y%m%d") <= row["end_date"]}
    for row in feed["calendar_dates"]:
        if row.get("date") == service_day.strftime("%Y%m%d"):
            if row.get("exception_type") == "1":
                service_ids.add(row["service_id"])
            elif row.get("exception_type") == "2":
                service_ids.discard(row["service_id"])
    return service_ids


def metro_schedule(latitude: float, longitude: float) -> dict:
    feed = load_metro_feed()
    station = min(feed["stations"], key=lambda row: haversine_meters(latitude, longitude, float(row["stop_lat"]), float(row["stop_lon"])))
    station_id = station["stop_id"]
    local_now = datetime.now(ZoneInfo("Asia/Kolkata"))
    service_ids = active_services(feed, local_now.date())
    now_seconds = local_now.hour * 3600 + local_now.minute * 60 + local_now.second
    departures = []
    for stop_time in feed["stop_times"]:
        if feed["platforms"].get(stop_time["stop_id"]) != station_id:
            continue
        trip = feed["trips"].get(stop_time["trip_id"])
        if not trip or trip.get("service_id") not in service_ids:
            continue
        departure_seconds = gtfs_time_to_seconds(stop_time["departure_time"])
        if departure_seconds < now_seconds:
            continue
        route = feed["routes"].get(trip.get("route_id"), {})
        departures.append({
            "seconds": departure_seconds,
            "time": stop_time["departure_time"][:5],
            "minutes": max(0, round((departure_seconds - now_seconds) / 60)),
            "platform": stop_time.get("platform_code") or stop_time["stop_id"].split("_PF")[-1],
            "headsign": stop_time.get("stop_headsign") or trip.get("trip_headsign") or "Metro service",
            "line": route.get("route_long_name") or route.get("route_short_name") or "Namma Metro",
        })
    departures.sort(key=lambda item: item["seconds"])
    unique = []
    seen = set()
    for item in departures:
        key = (item["time"], item["platform"], item["headsign"])
        if key not in seen:
            seen.add(key)
            unique.append(item)
        if len(unique) == 3:
            break
    return {
        "station": station["stop_name"],
        "location": {"latitude": float(station["stop_lat"]), "longitude": float(station["stop_lon"])},
        "distanceMeters": haversine_meters(latitude, longitude, float(station["stop_lat"]), float(station["stop_lon"])),
        "departures": unique,
        "fetchedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "source": "Unofficial BMRCL GTFS schedule, derived from BMRCL timetables",
        "type": "scheduled estimate — not live train tracking",
    }


def load_bmtc_feed() -> dict:
    global bmtc_cache
    if bmtc_cache and time.time() - bmtc_cache[0] < BMTC_CACHE_SECONDS:
        return bmtc_cache[1]
    try:
        archive_bytes = fetch_source_bytes(BMTC_FEED_URL, "gtfs/bmtc.zip", timeout=90)
        archive = zipfile.ZipFile(io.BytesIO(archive_bytes))
        def rows(name: str) -> list[dict[str, str]]:
            return list(csv.DictReader(io.TextIOWrapper(archive.open(name), encoding="utf-8-sig")))
        feed = {
            "archive_bytes": archive_bytes,
            "stops": [row for row in rows("stops.txt") if row.get("stop_lat") and row.get("stop_lon")],
            "trips": {row["trip_id"]: row for row in rows("trips.txt")},
            "routes": {row["route_id"]: row for row in rows("routes.txt")},
            "calendar": rows("calendar.txt"),
        }
    except (urllib.error.URLError, zipfile.BadZipFile, KeyError) as error:
        raise RuntimeError("The public BMTC schedule feed is temporarily unavailable.") from error
    bmtc_stop_time_cache.clear()
    bmtc_cache = (time.time(), feed)
    return feed


def bmtc_stop_times(feed: dict, stop_ids: set[str]) -> None:
    missing = stop_ids - bmtc_stop_time_cache.keys()
    if not missing:
        return
    for stop_id in missing:
        bmtc_stop_time_cache[stop_id] = []
    archive = zipfile.ZipFile(io.BytesIO(feed["archive_bytes"]))
    with archive.open("stop_times.txt") as raw:
        for row in csv.DictReader(io.TextIOWrapper(raw, encoding="utf-8-sig")):
            if row["stop_id"] in missing:
                bmtc_stop_time_cache[row["stop_id"]].append(row)


def bmtc_schedule(latitude: float, longitude: float) -> dict:
    feed = load_bmtc_feed()
    nearby = sorted(feed["stops"], key=lambda row: haversine_meters(latitude, longitude, float(row["stop_lat"]), float(row["stop_lon"])))[:3]
    stop_ids = {row["stop_id"] for row in nearby}
    bmtc_stop_times(feed, stop_ids)
    local_now = datetime.now(ZoneInfo("Asia/Kolkata"))
    active = active_services({"calendar": feed["calendar"], "calendar_dates": []}, local_now.date())
    now_seconds = local_now.hour * 3600 + local_now.minute * 60 + local_now.second
    stops = []
    for stop in nearby:
        departures = []
        for stop_time in bmtc_stop_time_cache[stop["stop_id"]]:
            trip = feed["trips"].get(stop_time["trip_id"])
            if not trip or trip.get("service_id") not in active:
                continue
            departure_seconds = gtfs_time_to_seconds(stop_time["departure_time"])
            if departure_seconds < now_seconds:
                continue
            route = feed["routes"].get(trip.get("route_id"), {})
            departures.append({
                "seconds": departure_seconds,
                "time": stop_time["departure_time"][:5],
                "minutes": max(0, round((departure_seconds - now_seconds) / 60)),
                "route": route.get("route_short_name") or route.get("route_long_name") or "BMTC",
                "headsign": stop_time.get("stop_headsign") or trip.get("trip_headsign") or "Scheduled service",
            })
        departures.sort(key=lambda item: item["seconds"])
        stops.append({
            "id": stop["stop_id"],
            "name": stop["stop_name"],
            "description": stop.get("stop_desc", ""),
            "location": {"latitude": float(stop["stop_lat"]), "longitude": float(stop["stop_lon"])},
            "distanceMeters": haversine_meters(latitude, longitude, float(stop["stop_lat"]), float(stop["stop_lon"])),
            "departures": departures[:3],
        })
    return {
        "stops": stops,
        "fetchedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "source": "Unofficial BMTC GTFS schedule, derived from Namma BMTC app data",
        "type": "scheduled estimate — not live bus tracking",
    }


def is_airport_service(route: dict[str, str], trip: dict[str, str], stop_time: dict[str, str]) -> bool:
    """Match airport services conservatively from published GTFS labels, not guessed ETAs."""
    route_labels = " ".join([
        route.get("route_short_name", ""), route.get("route_long_name", ""),
    ]).upper()
    destination = (stop_time.get("stop_headsign") or trip.get("trip_headsign") or "").upper()
    is_airport_route = "KIA" in route_labels or "AIRPORT" in route_labels or "VAYU VAJRA" in route_labels
    is_airport_bound = "AIRPORT" in destination or "KEMPEGOWDA" in destination
    return is_airport_route and is_airport_bound


def airport_schedule(latitude: float, longitude: float) -> dict:
    """Return only scheduled airport-bound services near a selected point."""
    feed = load_bmtc_feed()
    nearby = sorted(
        feed["stops"],
        key=lambda row: haversine_meters(latitude, longitude, float(row["stop_lat"]), float(row["stop_lon"])),
    )[:35]
    stop_ids = {row["stop_id"] for row in nearby}
    bmtc_stop_times(feed, stop_ids)
    local_now = datetime.now(ZoneInfo("Asia/Kolkata"))
    active = active_services({"calendar": feed["calendar"], "calendar_dates": []}, local_now.date())
    now_seconds = local_now.hour * 3600 + local_now.minute * 60 + local_now.second
    stops = []
    for stop in nearby:
        departures = []
        for stop_time in bmtc_stop_time_cache[stop["stop_id"]]:
            trip = feed["trips"].get(stop_time["trip_id"])
            if not trip or trip.get("service_id") not in active:
                continue
            route = feed["routes"].get(trip.get("route_id"), {})
            departure_seconds = gtfs_time_to_seconds(stop_time["departure_time"])
            if departure_seconds < now_seconds or not is_airport_service(route, trip, stop_time):
                continue
            departures.append({
                "seconds": departure_seconds,
                "time": stop_time["departure_time"][:5],
                "minutes": max(0, round((departure_seconds - now_seconds) / 60)),
                "route": route.get("route_short_name") or route.get("route_long_name") or "Airport bus",
                "headsign": stop_time.get("stop_headsign") or trip.get("trip_headsign") or "Kempegowda International Airport",
            })
        departures.sort(key=lambda item: item["seconds"])
        if departures:
            stops.append({
                "id": stop["stop_id"],
                "name": stop["stop_name"],
                "description": stop.get("stop_desc", ""),
                "distanceMeters": haversine_meters(latitude, longitude, float(stop["stop_lat"]), float(stop["stop_lon"])),
                "departures": departures[:3],
            })
    return {
        "stops": stops[:3],
        "fetchedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "source": "Unofficial BMTC GTFS schedule, derived from Namma BMTC app data",
        "type": "scheduled estimate — not live bus tracking",
    }


def btp_place_phrase(text: str) -> str | None:
    """Extract one conservative English place phrase from common BTP advisory wording."""
    english = text.rsplit('"Traffic advisory"', 1)[-1]
    patterns = (
        r"\b(?:at|near|on)\s+(?:the\s+)?(.+?)(?=\s+(?:towards|traffic\s+is|is\s+having)\b|[,\.])",
        r"\bnear\s+(?:the\s+)?(.+?)\s+bridge\b",
    )
    for pattern in patterns:
        match = re.search(pattern, english, flags=re.IGNORECASE)
        if match:
            candidate = re.sub(r"\s+", " ", match.group(1)).strip(" ,.-")
            if 3 <= len(candidate) <= 90:
                return candidate
    return None


def geocode_btp_place(place: str) -> dict | None:
    key = load_env().get("GOOGLE_GEOCODING_API_KEY", "")
    if not key:
        return None
    query = urllib.parse.urlencode({"address": f"{place}, Bengaluru, Karnataka, India", "key": key})
    try:
        result = request_json(f"https://maps.googleapis.com/maps/api/geocode/json?{query}")
    except RuntimeError:
        return None
    candidate = (result.get("results") or [None])[0]
    if result.get("status") != "OK" or not candidate:
        return None
    point = candidate.get("geometry", {}).get("location", {})
    latitude, longitude = point.get("lat"), point.get("lng")
    if not isinstance(latitude, (int, float)) or not isinstance(longitude, (int, float)):
        return None
    location_type = candidate.get("geometry", {}).get("location_type", "")
    if location_type not in {"ROOFTOP", "RANGE_INTERPOLATED", "GEOMETRIC_CENTER"}:
        return None
    matches, _ = bengawalk_matches(latitude, longitude)
    return {
        "label": place,
        "formattedAddress": candidate.get("formatted_address", place),
        "latitude": latitude,
        "longitude": longitude,
        "locationType": location_type,
        "matches": {key: value for key, value in matches.items() if key in {"ward", "bwssbServiceStation", "policeCity", "policeTraffic", "gbaZone"}},
    }


def btp_post_location(post_id: str, text: str) -> dict | None:
    if post_id in btp_location_cache:
        return btp_location_cache[post_id]
    place = btp_place_phrase(text)
    location = geocode_btp_place(place) if place else None
    btp_location_cache[post_id] = location
    return location


def btp_advisories() -> dict:
    """Read the official BTP public-post timeline through the documented X API."""
    global btp_cache
    if btp_cache and time.time() - btp_cache[0] < BTP_CACHE_SECONDS:
        return {**btp_cache[1], "cached": True}
    bearer_token = load_env().get("X_BEARER_TOKEN", "")
    if not bearer_token:
        raise ValueError("Missing X_BEARER_TOKEN in the private .env file.")
    account = request_x_json("https://api.x.com/2/users/by/username/blrcitytraffic", bearer_token)
    user_id = account.get("data", {}).get("id")
    if not user_id:
        raise RuntimeError("X could not resolve the Bengaluru Traffic Police account.")
    query = urllib.parse.urlencode({
        "max_results": 10,
        "exclude": "replies,retweets",
        "tweet.fields": "created_at,entities",
    })
    timeline = request_x_json(f"https://api.x.com/2/users/{user_id}/tweets?{query}", bearer_token)
    posts = []
    for index, post in enumerate(timeline.get("data", [])):
        post_id, post_text = post.get("id"), post.get("text", "").strip()
        if not post_id or not post_text:
            continue
        posts.append({
            "id": post_id,
            "text": post_text,
            "createdAt": post.get("created_at"),
            "sourceUrl": f"https://x.com/blrcitytraffic/status/{post_id}",
            "location": btp_post_location(post_id, post_text) if index < 3 else None,
        })
    result = {
        "posts": posts,
        "source": "Bengaluru Traffic Police · @blrcitytraffic",
        "sourceUrl": "https://x.com/blrcitytraffic",
        "fetchedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "type": "official public advisories from X",
        "cached": False,
    }
    btp_cache = (time.time(), result)
    return result


def bescom_power_updates() -> dict:
    """Read only outage-related posts from BESCOM's official public X timeline.

    The official planned-outage page remains the primary scheduled-work source.
    It is currently unavailable to this local collector, so it is deliberately
    represented as unavailable rather than inferred from an X post.
    """
    global bescom_cache
    if bescom_cache and time.time() - bescom_cache[0] < BESCOM_CACHE_SECONDS:
        return {**bescom_cache[1], "cached": True}
    bearer_token = load_env().get("X_BEARER_TOKEN", "")
    if not bearer_token:
        raise ValueError("Missing X_BEARER_TOKEN in the private .env file.")
    account = request_x_json("https://api.x.com/2/users/by/username/NammaBESCOM", bearer_token)
    user_id = account.get("data", {}).get("id")
    if not user_id:
        raise RuntimeError("X could not resolve the Namma BESCOM account.")
    query = urllib.parse.urlencode({
        "max_results": 20,
        "exclude": "replies,retweets",
        "tweet.fields": "created_at,entities",
    })
    timeline = request_x_json(f"https://api.x.com/2/users/{user_id}/tweets?{query}", bearer_token)
    outage_terms = re.compile(r"\b(power\s*(?:outage|cut|supply)|outage|interruption|shutdown|maintenance|line\s+work)\b", re.IGNORECASE)
    posts = []
    for post in timeline.get("data", []):
        post_id, post_text = post.get("id"), post.get("text", "").strip()
        if not post_id or not post_text or not outage_terms.search(post_text):
            continue
        posts.append({
            "id": post_id,
            "text": post_text,
            "createdAt": post.get("created_at"),
            "sourceUrl": f"https://x.com/NammaBESCOM/status/{post_id}",
        })
    result = {
        "posts": posts,
        "source": "BESCOM · @NammaBESCOM",
        "sourceUrl": "https://x.com/NammaBESCOM",
        "fetchedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "type": "official BESCOM power-related posts from X",
        "plannedSource": {
            "name": "BESCOM Planned Outages / BESCOM Works",
            "url": "https://bescom.karnataka.gov.in/320/Planned%20Outages%20-%20BESCOM%20Works/en",
            "status": "unavailable",
            "detail": "The official monthly work-list page could not be reached by the collector. No planned outage is inferred from this.",
        },
        "cached": False,
    }
    bescom_cache = (time.time(), result)
    return result


def is_recent_public_post(created_at: str | None, hours: int = 72) -> bool:
    """Keep short-lived operational notices from becoming stale status cards."""
    if not created_at:
        return False
    try:
        published = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
    except ValueError:
        return False
    return datetime.now(ZoneInfo("Asia/Kolkata")) - published.astimezone(ZoneInfo("Asia/Kolkata")) <= timedelta(hours=hours)


def vision_ocr_pdf(document_url: str) -> str:
    """OCR a short, scanned official notice locally page-by-page via Cloud Vision."""
    vision_key = load_env().get("GOOGLE_VISION_API_KEY", "")
    if not vision_key:
        raise RuntimeError("Missing GOOGLE_VISION_API_KEY in the private .env file.")
    pdf_bytes = urllib.request.urlopen(document_url, timeout=30).read()
    bundled_pdftoppm = Path("/Users/bensonbabu/.cache/codex-runtimes/codex-primary-runtime/dependencies/bin/override/pdftoppm")
    pdftoppm = shutil.which("pdftoppm") or (str(bundled_pdftoppm) if bundled_pdftoppm.exists() else "")
    if not pdftoppm:
        raise RuntimeError("PDF rendering is not available on this server.")
    with tempfile.TemporaryDirectory(prefix="nammasutha-bwssb-") as temp_dir:
        source = Path(temp_dir) / "notice.pdf"
        prefix = Path(temp_dir) / "page"
        source.write_bytes(pdf_bytes)
        subprocess.run(
            [pdftoppm, "-f", "1", "-l", "3", "-png", "-r", "180", str(source), str(prefix)],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=45,
        )
        pages = sorted(Path(temp_dir).glob("page-*.png"))
        if not pages:
            raise RuntimeError("The official PDF could not be rendered for reading.")
        requests = []
        for page in pages:
            requests.append({
                "image": {"content": base64.b64encode(page.read_bytes()).decode("ascii")},
                "features": [{"type": "DOCUMENT_TEXT_DETECTION"}],
                "imageContext": {"languageHints": ["kn", "en"]},
            })
        result = request_json(
            f"https://vision.googleapis.com/v1/images:annotate?{urllib.parse.urlencode({'key': vision_key})}",
            body={"requests": requests},
        )
    fragments = []
    for response in result.get("responses", []):
        if response.get("error"):
            raise RuntimeError(f"Vision OCR returned: {response['error'].get('message', 'unknown error')}")
        text = response.get("fullTextAnnotation", {}).get("text", "").strip()
        if text:
            fragments.append(text)
    if not fragments:
        raise RuntimeError("OCR could not read text from the official PDF.")
    return "\n".join(fragments)


def bwssb_area_candidates(ocr_text: str) -> list[str]:
    """Conservatively find comma-separated locality names under affected-area headings."""
    headings = re.compile(
        r"(?:(?:affected\s+(?:areas?|localities)|(?:ಉತ್ತರ|ಮಧ್ಯ|ದಕ್ಷಿಣ)[^\n:]{0,70}ಪ್ರದೇಶ[^\n:]*))\s*:\s*(.*?)(?=(?:\n\s*(?:affected\s+(?:areas?|localities)|(?:ಉತ್ತರ|ಮಧ್ಯ|ದಕ್ಷಿಣ)[^\n:]{0,70}ಪ್ರದೇಶ[^\n:]*))\s*:|\Z)",
        re.IGNORECASE | re.DOTALL,
    )
    candidates = []
    ignored = re.compile(r"(shutdown|water|supply|kaveri|phase|stage|date|time|hours|\d|ನೀರು|ಸರಬರಾಜು|ಭಾಗದ\s*ಪ್ರದೇಶ)", re.IGNORECASE)
    for section in headings.findall(ocr_text):
        compact = re.sub(r"^\s*\([^)]{0,40}\)\s*", "", re.sub(r"\s+", " ", section))
        for item in re.split(r"[,;|]", compact):
            candidate = item.strip(" .:-()")
            if 3 <= len(candidate) <= 60 and not ignored.search(candidate) and not candidate.upper().startswith("CE"):
                candidates.append(candidate)
    # A document may use one heading followed by line-separated localities.
    if not candidates:
        for line in ocr_text.splitlines():
            if line.count(",") >= 2:
                for item in line.split(","):
                    candidate = item.strip(" .:-()")
                    if 3 <= len(candidate) <= 60 and not ignored.search(candidate):
                        candidates.append(candidate)
    return list(dict.fromkeys(candidates))[:120]


def bwssb_document_areas(document_url: str) -> list[dict]:
    """OCR then geocode locality candidates; return only confident Bengawalk matches."""
    if document_url in bwssb_document_area_cache:
        return bwssb_document_area_cache[document_url]
    try:
        ocr_text = vision_ocr_pdf(document_url)
    except (RuntimeError, urllib.error.URLError, subprocess.SubprocessError):
        bwssb_document_area_cache[document_url] = []
        return []
    candidates = bwssb_area_candidates(ocr_text)
    with ThreadPoolExecutor(max_workers=6) as executor:
        locations = list(executor.map(geocode_btp_place, candidates))
    areas = []
    for candidate, location in zip(candidates, locations):
        if not location:
            continue
        matches = location.get("matches", {})
        if not matches.get("ward") and not matches.get("bwssbServiceStation"):
            continue
        areas.append({
            "name": candidate,
            "ward": matches.get("ward"),
            "bwssbServiceStation": matches.get("bwssbServiceStation"),
            "locationType": location.get("locationType"),
        })
    result = list({(area["name"], area.get("ward"), area.get("bwssbServiceStation")): area for area in areas}.values())
    bwssb_document_area_cache[document_url] = result
    return result


def bwssb_planned_shutdown_releases() -> dict:
    """Find current, dated water-shutdown releases on BWSSB's official site.

    Release metadata, original official links and high-confidence OCR-derived
    locality/ward matches are returned. Document wording is never paraphrased.
    """
    html = request_text(BWSSB_HOME_URL)
    anchor_pattern = re.compile(r'<a\s+href="(?P<url>[^"]*water-shutdown[^"]*)"[^>]*>\s*<span[^>]*>(?P<title>.*?)</span>', re.IGNORECASE | re.DOTALL)
    today = datetime.now(ZoneInfo("Asia/Kolkata")).date()
    releases = []
    seen = set()
    for match in anchor_pattern.finditer(html):
        release_url = unescape(match.group("url")).replace("/kn", "/en")
        title = re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", "", match.group("title")))).strip()
        date_match = re.search(r"(\d{2})-(\d{2})-(\d{4})", title)
        if not date_match or release_url in seen:
            continue
        try:
            shutdown_date = datetime.strptime(date_match.group(0), "%d-%m-%Y").date()
        except ValueError:
            continue
        if shutdown_date < today or shutdown_date > today + timedelta(days=14):
            continue
        seen.add(release_url)
        documents = []
        try:
            release_html = request_text(release_url)
            documents = list(dict.fromkeys(re.findall(r'href="(https://bwssb\.karnataka\.gov\.in/(?:uploads|storage)/[^"]+\.(?:pdf|docx?))"', release_html, flags=re.IGNORECASE)))[:3]
        except RuntimeError:
            # The release page remains useful even when a document server is slow.
            pass
        areas = bwssb_document_areas(documents[0]) if documents else []
        releases.append({
            "id": release_url,
            "title": title,
            "shutdownDate": shutdown_date.isoformat(),
            "releaseUrl": release_url,
            "documentUrls": documents,
            "areas": areas,
        })
    return {
        "releases": releases,
        "source": "BWSSB official news and press releases",
        "sourceUrl": BWSSB_HOME_URL,
        "checkedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


def bwssb_water_updates() -> dict:
    """Read current official BWSSB supply-interruption notices from public X posts."""
    global bwssb_cache
    if bwssb_cache and time.time() - bwssb_cache[0] < BWSSB_CACHE_SECONDS:
        return {**bwssb_cache[1], "cached": True}
    bearer_token = load_env().get("X_BEARER_TOKEN", "")
    if not bearer_token:
        raise ValueError("Missing X_BEARER_TOKEN in the private .env file.")
    account = request_x_json("https://api.x.com/2/users/by/username/chairmanbwssb", bearer_token)
    user_id = account.get("data", {}).get("id")
    if not user_id:
        raise RuntimeError("X could not resolve the official BWSSB account.")
    query = urllib.parse.urlencode({
        "max_results": 20,
        "exclude": "replies,retweets",
        "tweet.fields": "created_at,entities",
    })
    timeline = request_x_json(f"https://api.x.com/2/users/{user_id}/tweets?{query}", bearer_token)
    notice_terms = re.compile(
        r"(water\s+supply.{0,45}(?:interrupt|disrupt|affect)|(?:temporary|emergency).{0,45}(?:water|supply)|shutdown|"
        r"ನೀರು\s*ಪೂರೈಕೆಯಲ್ಲಿ\s*(?:ತಾತ್ಕಾಲಿಕ\s*)?ವ್ಯತ್ಯಯ|ತಾತ್ಕಾಲಿಕ\s*ವ್ಯತ್ಯಯ|ತುರ್ತು\s*(?:ನಿರ್ವಹಣಾ|ದುರಸ್ತಿ))",
        re.IGNORECASE,
    )
    posts = []
    for post in timeline.get("data", []):
        post_id, post_text, created_at = post.get("id"), post.get("text", "").strip(), post.get("created_at")
        if not post_id or not post_text or not is_recent_public_post(created_at) or not notice_terms.search(post_text):
            continue
        posts.append({
            "id": post_id,
            "text": post_text,
            "createdAt": created_at,
            "sourceUrl": f"https://x.com/chairmanbwssb/status/{post_id}",
        })
    try:
        planned = bwssb_planned_shutdown_releases()
    except RuntimeError as error:
        planned = {
            "releases": [],
            "source": "BWSSB official news and press releases",
            "sourceUrl": BWSSB_HOME_URL,
            "checkedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "error": str(error),
        }
    result = {
        "posts": posts,
        "source": "Bangalore Water Supply and Sewerage Board · @chairmanbwssb",
        "sourceUrl": "https://x.com/chairmanbwssb",
        "fetchedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "type": "official BWSSB supply-interruption notices from X",
        "help": {"phone": "1916", "url": "https://bwssb.gov.in/home"},
        "planned": planned,
        "cached": False,
    }
    bwssb_cache = (time.time(), result)
    return result


class NammaSuthaHandler(SimpleHTTPRequestHandler):
    def end_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        self.send_header("Permissions-Policy", "geolocation=(self)")
        super().end_headers()

    def send_json(self, status: int, payload: dict) -> None:
        encoded = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def do_GET(self) -> None:
        url = urllib.parse.urlparse(self.path)
        if url.path == "/healthz":
            self.send_json(HTTPStatus.OK, {"status": "ok"})
            return
        if url.path == "/":
            self.path = "/prototype.html"
            return super().do_GET()
        if url.path in {"/.env", "/.env.example", "/server.py", "/.gitignore", "/MEMORY.md"} or url.path.startswith(("/.git/", "/.data-cache/")):
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        if url.path not in {"/api/config", "/api/conditions", "/api/btp", "/api/bescom", "/api/bwssb"}:
            if url.path not in {"/api/metro", "/api/buses", "/api/airport", "/api/my-area", "/api/report-route"}:
                return super().do_GET()
        query = urllib.parse.parse_qs(url.query)
        try:
            if url.path == "/api/config":
                self.send_json(HTTPStatus.OK, {"mapsBrowserKey": load_env().get("GOOGLE_MAPS_BROWSER_KEY", "")})
                return
            if url.path == "/api/btp":
                self.send_json(HTTPStatus.OK, btp_advisories())
                return
            if url.path == "/api/bescom":
                self.send_json(HTTPStatus.OK, bescom_power_updates())
                return
            if url.path == "/api/bwssb":
                self.send_json(HTTPStatus.OK, bwssb_water_updates())
                return
            latitude = float(query["lat"][0])
            longitude = float(query["lng"][0])
            if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
                raise ValueError("Location is out of range.")
            if url.path == "/api/metro":
                payload = metro_schedule(latitude, longitude)
            elif url.path == "/api/buses":
                payload = bmtc_schedule(latitude, longitude)
            elif url.path == "/api/airport":
                payload = airport_schedule(latitude, longitude)
            elif url.path == "/api/my-area":
                payload = bengawalk_area(latitude, longitude)
            elif url.path == "/api/report-route":
                payload = report_route(latitude, longitude, query.get("issue", ["other"])[0])
            else:
                payload = conditions(latitude, longitude)
            self.send_json(HTTPStatus.OK, payload)
        except (KeyError, ValueError) as error:
            self.send_json(HTTPStatus.BAD_REQUEST if "Missing" not in str(error) else HTTPStatus.SERVICE_UNAVAILABLE, {"error": str(error)})
        except RuntimeError as error:
            self.send_json(HTTPStatus.BAD_GATEWAY, {"error": str(error)})


if __name__ == "__main__":
    os.chdir(ROOT)
    port = int(os.environ.get("PORT", "8000"))
    print(f"NammaSutha is running on http://0.0.0.0:{port}")
    ThreadingHTTPServer(("0.0.0.0", port), NammaSuthaHandler).serve_forever()
