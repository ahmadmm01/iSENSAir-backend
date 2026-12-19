"""Map authorized V-NET devices and historical tags to iSENSAir readings."""

import math
import time
from collections import OrderedDict, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from itertools import groupby
from threading import Lock

from app.csv_service import is_valid_row
from app.stations import STATIONS
from app.vnet_client import MALAYSIA_TIME, Device, VNetClient, VNetError, history_time, rows


SENSOR_TAGS = {
    "BOD_SENSOR": "BOD_Sensor",
    "DO_SENSOR": "DO_Sensor",
    "COD_SENSOR": "COD_Sensor",
    "NH4-N_SENSOR": "NH_Sensor",
    "TDS_SENSOR": "TDS_Sensor",
    "ORP_SENSOR": "ORP_Sensor",
    "PH": "pH_Sensor",
    "PH_SENSOR": "pH_Sensor",
}
ROW_FIELDS = (
    "Tr_Sensor", "BOD_Sensor", "DO_Sensor", "COD_Sensor", "NH_Sensor", "TDS_Sensor",
    "CT_Sensor", "ORP_Sensor", "pH_Sensor", "Battery_Voltage", "Battery_SOC",
    "Charging_Current", "Charging_Power", "Pv_Power", "ChargeSet_SOC", "Fault_Code",
    "Inverter_State", "Valve_State", "Pump_State",
)
DIRECTORY_TTL = 60 * 60
TAGS_TTL = 24 * 60 * 60
LATEST_TTL = 60 * 60
REALTIME_TTL = 60 * 60
REALTIME_REFRESH_TTL = 10 * 60
PAGE_SIZE = 100
LATEST_LOOKBACK_PAGES = 12


@dataclass(frozen=True)
class Tag:
    monitor_id: str
    group_id: str


@dataclass(frozen=True)
class Station:
    device: Device
    tags: dict[str, Tag]


@dataclass
class HistoryPage:
    samples: list[tuple[datetime, float | None]]
    total_pages: int
    total_records: int | None


def _sensor_tags(entries: list) -> dict[str, Tag]:
    matches = defaultdict(set)
    for entry in entries:
        name = "_".join(str(entry.get("monitorName", "")).upper().split())
        field = SENSOR_TAGS.get(name)
        if field and entry.get("monitorId") is not None and entry.get("groupId") is not None:
            matches[field].add(Tag(str(entry["monitorId"]), str(entry["groupId"])))
    return {field: next(iter(tags)) for field, tags in matches.items() if len(tags) == 1}


def _number(value) -> float | None:
    try:
        value = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return value if math.isfinite(value) else None


def _put_samples(readings, station, field, samples):
    for timestamp, value in samples:
        if timestamp not in readings:
            readings[timestamp] = {
                **dict.fromkeys(ROW_FIELDS),
                "timestamp": timestamp.isoformat(),
                "device_id": station.device.box_id,
            }
        if readings[timestamp][field] is None:
            readings[timestamp][field] = value


class VNetData:
    def __init__(self, client: VNetClient):
        self._client = client
        self._directory_lock = Lock()
        self._stations = None
        self._devices: dict[str, Device] = {}
        self._map_coordinates: dict[str, tuple[float, float]] = {}
        self._gateway_statuses: dict[str, str] = {}
        self._directory_until = 0.0
        self._tags_cache = {}
        self._station_locks = {station.id: Lock() for station in STATIONS}
        self._latest_cache = {}
        self._latest_errors = {}
        self._realtime_cache = {}
        self._realtime_errors = {}
        self._history_cache = {station.id: OrderedDict() for station in STATIONS}

    def stations(self) -> dict[str, Station]:
        with self._directory_lock:
            if self._stations is not None and time.monotonic() < self._directory_until:
                return self._stations
            try:
                try:
                    devices = self._client.devices()
                except VNetError:
                    self._gateway_statuses = {}
                    raise
                self._devices = devices
                self._gateway_statuses = {box_id: device.gateway_status for box_id, device in devices.items()}
                # A device can have a valid map pin before it has any history tags.
                self._map_coordinates = {
                    box_id: device.coordinates
                    for box_id, device in devices.items()
                    if device.coordinates is not None
                }
                stations = {}
                for station in STATIONS:
                    if station.box_id not in devices:
                        continue
                    device = devices[station.box_id]
                    try:
                        key = (device.box_id, device.devtype)
                        cached = self._tags_cache.get(key)
                        if cached and time.monotonic() < cached[0]:
                            tags = cached[1]
                        else:
                            tags = _sensor_tags(self._client.history_tags(device))
                            ttl = TAGS_TTL if tags else DIRECTORY_TTL
                            self._tags_cache[key] = (time.monotonic() + ttl, tags)
                    except VNetError as exc:
                        if exc.code != "403":
                            raise
                        continue
                    if tags:
                        stations[station.id] = Station(device, tags)
            except VNetError:
                if self._stations is None:
                    raise
                self._directory_until = time.monotonic() + 30
                return self._stations
            self._stations = stations
            self._directory_until = time.monotonic() + DIRECTORY_TTL
            return stations

    def cached_coordinates(self) -> dict[str, tuple[float, float]]:
        with self._directory_lock:
            return self._map_coordinates.copy()

    def cached_gateway_statuses(self) -> dict[str, str]:
        with self._directory_lock:
            return self._gateway_statuses.copy()

    def _page(
        self,
        station: Station,
        tag: Tag,
        index: int,
        start: date | None = None,
        end: date | None = None,
    ) -> HistoryPage:
        data = self._client.history_page(
            station.device.box_id, tag.group_id, tag.monitor_id, index,
            start=start, end=end, page_size=PAGE_SIZE,
        )
        if not data or str(data.get("totalRecord")) == "0":
            return HistoryPage([], 0, 0)
        try:
            total_pages = int(data["totalPage"])
            current_page = int(data.get("currentPage", index))
            total_records = int(data["totalRecord"]) if "totalRecord" in data else None
        except (KeyError, TypeError, ValueError, OverflowError):
            raise VNetError("V-NET returned invalid history pagination.") from None
        if total_pages < 0 or current_page != index:
            raise VNetError("V-NET returned inconsistent history pagination.")
        samples = [
            (history_time(entry.get("monitorTime")), _number(entry.get("value")))
            for entry in rows(data, "list")
        ]
        if (0 < index <= total_pages and not samples) or (samples and total_pages < index):
            raise VNetError("V-NET returned an incomplete history page.")
        samples.sort(key=lambda sample: sample[0], reverse=True)
        return HistoryPage(samples, total_pages, total_records)

    def latest(self, location: str, station: Station, *, allow_stale: bool = True) -> dict | None:
        with self._station_locks[location]:
            cached = self._latest_cache.get(location)
            if cached and cached[0] == station:
                if time.monotonic() < cached[1]:
                    return cached[2]
            else:
                cached = None
            failure = self._latest_errors.get(location)
            try:
                if failure and failure[0] == station and time.monotonic() < failure[1]:
                    raise VNetError(*failure[2])
                row = self._load_latest(station)
            except VNetError as exc:
                if not failure or failure[0] != station or time.monotonic() >= failure[1]:
                    self._latest_errors[location] = station, time.monotonic() + 60, (str(exc), exc.code)
                if allow_stale and cached and cached[2] is not None:
                    return cached[2]
                raise
            self._latest_errors.pop(location, None)
            self._latest_cache[location] = station, time.monotonic() + LATEST_TTL, row
            return row

    def cached_latest(self, location: str, station: Station) -> dict | None:
        with self._station_locks[location]:
            cached = self._latest_cache.get(location)
            return cached[2] if cached and cached[0] == station else None

    def realtime(self, location: str, *, refresh: bool = False) -> dict | None:
        station = next(station for station in STATIONS if station.id == location)
        try:
            self.stations()
        except VNetError:
            if station.box_id not in self._devices:
                raise
        device = self._devices.get(station.box_id)
        if device is None:
            return None

        with self._station_locks[location]:
            cached = self._realtime_cache.get(location)
            ttl = REALTIME_REFRESH_TTL if refresh else REALTIME_TTL
            if cached and cached[0] == device and time.monotonic() - cached[1] < ttl:
                return cached[2]
            error = self._realtime_errors.get(location)
            if error and error[0] == device and time.monotonic() < error[1]:
                raise VNetError(*error[2])

            try:
                groups = self._client.realtime_groups(device)
                readings = []
                for group in groups:
                    if group.get("groupId") is None:
                        continue
                    data = self._client.realtime_data(device, group["groupId"])
                    for entry in rows(data, "list") if data else []:
                        name = entry.get("monitorName")
                        value = entry.get("value")
                        if isinstance(name, str) and name.strip():
                            readings.append({
                                "name": name,
                                "value": str(value) if value is not None and str(value).strip() else None,
                            })
            except VNetError as exc:
                self._realtime_errors[location] = device, time.monotonic() + REALTIME_REFRESH_TTL, (str(exc), exc.code)
                raise
            result = {
                "source": "vnet",
                "kind": "realtime",
                "sampledAt": None,
                "fetchedAt": datetime.now(MALAYSIA_TIME).isoformat(),
                "readings": readings,
                "preview": {
                    "pH": next((item["value"] for item in readings if item["name"].upper() in {"PH_SENSOR", "PH_VALUE"}), None),
                    "oxygen": next((item["value"] for item in readings if item["name"].upper() in {"DO_SENSOR", "DO SENSOR"}), None),
                },
            } if readings else None
            self._realtime_errors.pop(location, None)
            self._realtime_cache[location] = device, time.monotonic(), result
            return result

    def _load_latest(self, station: Station) -> dict | None:
        readings = {}
        pending = dict(station.tags)
        for index in range(1, LATEST_LOOKBACK_PAGES + 1):
            pages = {field: self._page(station, tag, index) for field, tag in pending.items()}
            for field, page in pages.items():
                _put_samples(readings, station, field, page.samples)
            newest = max(
                (timestamp for timestamp, row in readings.items() if is_valid_row(row)), default=None,
            )
            pending = {
                field: pending[field] for field, page in pages.items()
                if index < page.total_pages and (newest is None or page.samples[-1][0] > newest)
            }
            if not pending:
                return readings[newest] if newest is not None else None
        raise VNetError("V-NET latest reading could not be resolved within the lookback limit.")

    def history(self, location: str, station: Station, start: date, end: date) -> list[dict]:
        with self._station_locks[location]:
            cache = self._history_cache[location]
            days = [start + timedelta(days=offset) for offset in range((end - start).days + 1)]
            now = time.monotonic()
            fresh = {day for day in days if day in cache and cache[day][0] == station and now < cache[day][1]}
            today = datetime.now(MALAYSIA_TIME).date()
            for hit, span in groupby(days, key=fresh.__contains__):
                if hit:
                    continue
                missing = list(span)
                records = self._load_history(station, missing[0], missing[-1])
                for day in missing:
                    ttl = LATEST_TTL if day >= today else TAGS_TTL
                    cache[day] = station, time.monotonic() + ttl, records.get(day, [])
            result = []
            for day in days:
                result.extend(cache[day][2])
                cache.move_to_end(day)
            while len(cache) > 62:
                cache.popitem(last=False)
            return result

    def _load_history(self, station: Station, start: date, end: date) -> dict[date, list[dict]]:
        readings = {}
        for field, tag in station.tags.items():
            first = self._page(station, tag, 1, start, end)
            previous = first
            loaded = len(first.samples)
            _put_samples(readings, station, field, first.samples)
            for index in range(2, first.total_pages + 1):
                page = self._page(station, tag, index, start, end)
                if (
                    page.total_pages != first.total_pages or not page.samples
                    or page.total_records != first.total_records
                    or page.samples[0][0] > previous.samples[-1][0]
                ):
                    raise VNetError("V-NET history changed while loading pages.")
                _put_samples(readings, station, field, page.samples)
                loaded += len(page.samples)
                previous = page
            if first.total_records is not None and loaded != first.total_records:
                raise VNetError("V-NET history did not return every expected record.")
        result = defaultdict(list)
        for timestamp in sorted(readings):
            day = timestamp.date()
            row = readings[timestamp]
            if start <= day <= end and any(row[field] is not None for field in station.tags):
                result[day].append(row)
        return result
