from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from collections import OrderedDict
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
import time
from datetime import datetime, timedelta
import logging
import re
import os
from paramiko import SSHException

from app.sftp_client import SFTPClient
from app.csv_service import parse_csv, is_valid_row
from app.config import BACKEND_DIR, settings
from app.stations import STATIONS
from app.vnet_client import MALAYSIA_TIME, VNetClient, VNetError, load_credentials
from app.vnet_data import VNetData
from app.vnet_quota import VNetQuota

app = FastAPI(title="iSENSAir Data Logger API")
favicon_path = os.path.join(os.path.dirname(__file__), "favicon.ico")

origins = os.getenv("ALLOWED_ORIGINS", "").split(",")

app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

def create_vnet_data():
    if settings.DATA_SOURCE == "sftp":
        return None
    if settings.DATA_SOURCE != "vnet":
        raise RuntimeError("ISENSAIR_DATA_SOURCE must be sftp or vnet.")
    if settings.VNET_ALIAS or settings.VNET_PASSWORD:
        if not settings.VNET_ALIAS or not settings.VNET_PASSWORD:
            raise RuntimeError("Set both VNET_ALIAS and VNET_PASSWORD.")
        credentials = settings.VNET_ALIAS, settings.VNET_PASSWORD
    elif settings.VNET_CREDENTIALS_FILE:
        credentials = load_credentials(BACKEND_DIR / settings.VNET_CREDENTIALS_FILE)
    else:
        raise RuntimeError("Set V-NET credentials before starting the vnet data source.")
    quota = VNetQuota(
        BACKEND_DIR / settings.VNET_QUOTA_FILE,
        int(settings.VNET_DAILY_LIMIT),
        int(settings.VNET_MONTHLY_LIMIT),
    )
    return VNetData(VNetClient(*credentials, reserve_request=quota.reserve))


vnet_data = create_vnet_data()
sftp_client = SFTPClient()
logger = logging.getLogger(__name__)
# Telum's legacy SFTP entry redirects to Semantan, so it is excluded here.
SFTP_BACKUP_LOCATIONS = ("semantan", "kechau", "bilut")
backup_lock = Lock()
backup_cache = OrderedDict()


def backup_locations():
    if all((settings.SFTP_HOST, settings.SFTP_USERNAME, settings.SFTP_PASSWORD)):
        return SFTP_BACKUP_LOCATIONS
    return ()


def sftp_backup(location, key, read):
    if location not in backup_locations():
        return None
    with backup_lock:
        cached = backup_cache.get(key)
        if cached and time.monotonic() < cached[0]:
            return cached[1]
        try:
            result = read()
        except (OSError, SSHException, UnicodeError) as exc:
            logger.warning("SFTP backup unavailable for %s: %s", location, type(exc).__name__)
            result = None
        except HTTPException as exc:
            if exc.status_code != 404:
                raise
            result = None
        backup_cache[key] = (time.monotonic() + 60, result)
        backup_cache.move_to_end(key)
        if len(backup_cache) > 32:
            backup_cache.popitem(last=False)
        return result


def reading_time(record):
    value = datetime.fromisoformat(record["timestamp"])
    return value.replace(tzinfo=MALAYSIA_TIME) if value.tzinfo is None else value


@app.exception_handler(VNetError)
async def handle_vnet_error(_request: Request, exc: VNetError):
    logger.warning("V-NET data unavailable: %s", exc)
    if exc.code == "429":
        return JSONResponse(status_code=429, content={"detail": "V-NET request budget reached"})
    return JSONResponse(status_code=503, content={"detail": "V-NET data temporarily unavailable"})


def validate_location(location: str):
    if location not in settings.LOCATIONS:
        raise HTTPException(status_code=400, detail="Invalid location")


def validate_station(location: str):
    if not any(station.id == location for station in STATIONS):
        raise HTTPException(status_code=400, detail="Invalid location")


def extract_date_from_filename(filename: str, prefix: str):
    """
    Extract YYYYMMDD dari nama file.
    Example:
    SemantanDataLogger_20260224.csv
    """

    pattern = f"^{prefix}(\\d{{8}})\\.csv$"
    match = re.match(pattern, filename)

    if not match:
        return None

    return match.group(1)


def available_feeds():
    if vnet_data is None:
        return list(settings.LOCATIONS), "sftp"
    try:
        # Keep the legacy directory order for existing consumers of GET /.
        stations = vnet_data.stations()
        locations = [location for location in settings.LOCATIONS if location in stations]
        locations.extend(location for location in stations if location not in settings.LOCATIONS)
        return locations, "vnet"
    except VNetError:
        fallback = list(backup_locations())
        if not fallback:
            raise
        return fallback, "sftp"


@app.get("/stations")
def get_stations():
    try:
        locations, source = available_feeds()
        supported = set(locations)
        if source == "vnet":
            supported.update(backup_locations())
    except VNetError:
        source = "unavailable"
        supported = set()
    # Telum's legacy SFTP path is an alias to Semantan, not a station feed.
    if source == "sftp":
        supported.discard("telum")
    coordinates = vnet_data.cached_coordinates() if vnet_data is not None else {}
    gateway_statuses = vnet_data.cached_gateway_statuses() if vnet_data is not None else {}
    stations = []
    for station in STATIONS:
        vnet_pin = coordinates.get(station.box_id)
        latitude, longitude = vnet_pin if vnet_pin is not None else (station.latitude, station.longitude)
        stations.append(
            {
                "id": station.id,
                "name": station.name,
                "tag": station.tag,
                "gatewayId": station.box_id,
                "gatewayStatus": gateway_statuses.get(station.box_id, "unknown"),
                "latitude": latitude,
                "longitude": longitude,
                "coordinateSource": "vnet" if vnet_pin is not None else "catalog",
                "feedAvailable": None if source == "unavailable" else station.id in supported,
            }
        )
    return {"stations": stations, "source": source, "realtimeEnabled": vnet_data is not None}


# ===============================
# STATUS
# ===============================


@app.get("/")
def get_status(request: Request):
        accept_header = request.headers.get("accept", "")
        locations, source = available_feeds()

        if "text/html" in accept_header:
                return HTMLResponse(
                        """
                        <!doctype html>
                        <html lang="en">
                            <head>
                                <meta charset="utf-8" />
                                <meta name="viewport" content="width=device-width, initial-scale=1" />
                                <title>iSENSAir Data Logger API</title>
                                <link rel="icon" href="/favicon.ico" type="image/x-icon" />
                            </head>
                            <body>
                                <pre>{"status": "ok", "locations": %s}</pre>
                            </body>
                        </html>
                        """
                        % locations,
                        media_type="text/html",
                )

        return {"status": "ok", "locations": locations, "source": source}


@app.get("/favicon.ico", include_in_schema=False)
def get_favicon():
    return FileResponse(
        favicon_path,
        media_type="image/x-icon",
        headers={"Cache-Control": "no-store, max-age=0"},
    )


# ===============================
# LATEST
# ===============================


@app.get("/latest")
def get_latest(location: str = Query(..., example="semantan")):
    validate_station(location)
    if vnet_data is None:
        if location in SFTP_BACKUP_LOCATIONS:
            return read_sftp_latest(location)
        raise HTTPException(status_code=404, detail="No historical feed")

    failure = None
    cached = None
    station = None
    try:
        station = vnet_data.stations().get(location)
        record = vnet_data.latest(location, station, allow_stale=False) if station else None
        if record is not None:
            return latest_response(location, record, "vnet")
    except VNetError as exc:
        failure = exc
        cached = vnet_data.cached_latest(location, station) if station else None

    backup = sftp_backup(location, ("latest", location), lambda: read_sftp_latest(location))
    if backup and (cached is None or reading_time(backup["latest"]) > reading_time(cached)):
        return {**backup, "fallback": True}
    if cached is not None:
        return latest_response(location, cached, "vnet", stale=True)
    if failure is not None:
        raise failure
    raise HTTPException(status_code=404, detail="No historical sample")


def latest_response(location, record, source, *, file="", stale=False):
    return {
        "location": location,
        "file": file,
        "latest": record,
        "kind": "historical",
        "source": source,
        "sampledAt": record["timestamp"],
        "servedAt": datetime.now(MALAYSIA_TIME).isoformat(),
        "stale": stale,
    }


@app.get("/realtime")
def get_realtime(location: str = Query(..., examples=["bilut"]), refresh: bool = False):
    if vnet_data is None or not any(station.id == location for station in STATIONS):
        raise HTTPException(status_code=404, detail="Real-time feed unavailable")
    result = vnet_data.realtime(location, refresh=refresh)
    if result is None:
        raise HTTPException(status_code=404, detail="Real-time feed unavailable")
    return result


def read_sftp_latest(location):
    validate_location(location)

    prefix = settings.LOCATIONS[location]["prefix"]

    files = sftp_client.list_files(location)

    dated_files = []

    for f in files:
        date_str = extract_date_from_filename(f.filename, prefix)
        if date_str:
            dated_files.append((f.filename, date_str))

    if not dated_files:
        raise HTTPException(status_code=404, detail="No valid log files found")

    # Sort berdasarkan tanggal di nama file (descending)
    sorted_files = sorted(dated_files, key=lambda x: x[1], reverse=True)

    for filename, _ in sorted_files:

        with TemporaryDirectory() as directory:
            path = str(Path(directory) / "reading.csv")
            try:
                sftp_client.download_file(location, filename, path)
            except FileNotFoundError:
                continue

            data = parse_csv(path)

        for row in reversed(data):
            if is_valid_row(row):
                return latest_response(location, row, "sftp", file=filename)

    raise HTTPException(status_code=404, detail="No valid data found in any file")


# ===============================
# BY DATE RANGE
# ===============================


@app.get("/by-date-range")
def get_by_date_range(
    location: str = Query(..., example="semantan"),
    start: str = Query(..., example="2026-02-23"),
    end: str = Query(..., example="2026-02-24"),
):

    validate_station(location)

    try:
        start_date = datetime.strptime(start, "%Y-%m-%d")
        end_date = datetime.strptime(end, "%Y-%m-%d")
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid date format")

    if start_date > end_date:
        raise HTTPException(
            status_code=400, detail="Start date must be before end date"
        )

    if (end_date - start_date).days > 30:
        raise HTTPException(status_code=400, detail="Maximum range is 30 days")

    if vnet_data is not None:
        failure = None
        try:
            station = vnet_data.stations().get(location)
            records = vnet_data.history(location, station, start_date.date(), end_date.date()) if station else []
            if records:
                return history_response(location, start, end, records, "vnet", [])
        except VNetError as exc:
            failure = exc

        backup = sftp_backup(
            location, ("history", location, start_date, end_date),
            lambda: read_sftp_history(location, start, end, start_date, end_date),
        )
        if backup is not None:
            return {**backup, "fallback": True}
        if failure is not None:
            raise failure
        raise HTTPException(status_code=404, detail="No data found in range")

    if location in SFTP_BACKUP_LOCATIONS:
        return read_sftp_history(location, start, end, start_date, end_date)
    raise HTTPException(status_code=404, detail="No historical feed")


def read_sftp_history(location, start, end, start_date, end_date):
    prefix = settings.LOCATIONS[location]["prefix"]

    all_data = []
    files_used = []

    current_date = start_date

    while current_date <= end_date:

        formatted = current_date.strftime("%Y%m%d")
        filename = f"{prefix}{formatted}.csv"

        with TemporaryDirectory() as directory:
            path = str(Path(directory) / "reading.csv")
            try:
                sftp_client.download_file(location, filename, path)
            except FileNotFoundError:
                current_date += timedelta(days=1)
                continue

            parsed = parse_csv(path)
            all_data.extend(parsed)
            files_used.append(filename)

        current_date += timedelta(days=1)

    if not all_data:
        raise HTTPException(status_code=404, detail="No data found in range")

    return history_response(location, start, end, all_data, "sftp", files_used)


def history_response(location, start, end, records, source, files_used):
    return {
        "location": location,
        "start": start,
        "end": end,
        "files_used": files_used,
        "total_rows": len(records),
        "data": records,
        "kind": "historical",
        "source": source,
        "servedAt": datetime.now(MALAYSIA_TIME).isoformat(),
    }
