"""Signed, read-only requests to the Wecon V-NET 2.0 ASEAN service."""

import hashlib
import json
import re
import time
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from threading import Lock
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener


BASE_URL = "https://api.asean.v-iec.com/m16/we-data/"
# Fixed protocol parameter published in section 2.1 of the Wecon manual.
SIGNING_KEY = "5cee621329f24e5cbdc43daa959ce9a1"
SIGNING_FIELDS = {"cuid": "123456789", "lan": "zh", "mt": "255", "pid": "1", "sv": "1.0"}
MALAYSIA_TIME = timezone(timedelta(hours=8))
SESSION_SECONDS = 12 * 60 * 60


class VNetError(Exception):
    def __init__(self, message: str, code: str | None = None):
        super().__init__(message)
        self.code = code


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def md5(value: str) -> str:
    return hashlib.md5(value.encode("utf-8"), usedforsecurity=False).hexdigest()


def signed_header(params: dict, timestamp: int, sid: str | None = None) -> dict:
    fields = {**SIGNING_FIELDS, "ts": timestamp}
    if sid:
        fields["sid"] = sid
    values = {**fields, **params}
    canonical = "&".join(f"{key}={values[key]}" for key in sorted(values))
    return {"dap": "", **fields, "sign": md5(f"{canonical}&key={SIGNING_KEY}")}


def load_credentials(path: Path) -> tuple[str, str]:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        raise VNetError("Could not read the V-NET credentials file.") from None
    block = re.split(r"\r?\n[ \t]*\r?\n", text.strip(), maxsplit=1)[0].splitlines()
    if not block or not re.search(r"third[ -]*party", block[0], re.IGNORECASE):
        raise VNetError("The credentials file must identify the account as third-party.")
    fields = {}
    for line in block[1:]:
        label, separator, value = line.partition(":")
        if separator:
            fields[label.strip().lower()] = value.strip()
    alias, password = fields.get("user name"), fields.get("password")
    if not alias or not password:
        raise VNetError("A third-party username and password are required.")
    return alias, password


def rows(result: dict, field: str) -> list:
    entries = result.get(field)
    if not isinstance(entries, list) or any(not isinstance(item, dict) for item in entries):
        raise VNetError(f"Unexpected '{field}' structure in V-NET response.")
    return entries


@dataclass(frozen=True)
class Device:
    box_id: str
    name: str | None
    devtype: int
    machine_code: str | None
    coordinates: tuple[float, float] | None = field(default=None, compare=False)
    gateway_status: str = field(default="unknown", compare=False)


def _map_coordinates(value: object) -> tuple[float, float] | None:
    if not isinstance(value, str):
        return None
    try:
        longitude, latitude = map(float, value.split(","))
    except ValueError:
        return None
    if -90 <= latitude <= 90 and -180 <= longitude <= 180:
        return latitude, longitude
    return None


def _nested_devices(entries):
    for entry in entries:
        if "boxId" in entry:
            box_id, name, devtype, machine_code = (
                entry["boxId"], entry.get("boxName"), entry.get("devType"), entry.get("machineCode"),
            )
        elif "id" in entry and (str(entry.get("type")) == "1" or "boxType" in entry):
            box_id, name, devtype, machine_code = (
                entry["id"], entry.get("name"), entry.get("boxType"), entry.get("code"),
            )
        else:
            box_id = None
        if box_id is not None and str(devtype) in {"0", "1"}:
            status = {"1": "online", "0": "offline"}.get(str(entry.get("state")), "unknown")
            yield Device(str(box_id), name, int(devtype), machine_code, _map_coordinates(entry.get("map")), status)
        for field in ("children", "boxList"):
            if field in entry and entry[field] is not None:
                yield from _nested_devices(rows(entry, field))


def history_time(value) -> datetime:
    # The ASEAN response uses a 13-digit Unix timestamp in milliseconds.
    if not re.fullmatch(r"[0-9]{13}", str(value)):
        raise VNetError("V-NET history record is missing a valid measurement timestamp.")
    return datetime.fromtimestamp(int(value) // 1000, MALAYSIA_TIME) + timedelta(
        milliseconds=int(value) % 1000
    )


class VNetClient:
    def __init__(self, alias: str, password: str, *, reserve_request=None):
        self._alias = alias
        self._password_digest = md5(password)
        self._opener = build_opener(_NoRedirect())
        self._sid = None
        self._expires_at = 0.0
        self._session_lock = Lock()
        self._reserve_request = reserve_request

    def _send(self, action: str, params: dict, sid: str | None = None) -> dict:
        if self._reserve_request is not None:
            self._reserve_request()
        timestamp = time.time_ns() // 1_000_000
        url = BASE_URL + action
        if params:
            url += "?" + urlencode(params)
        request = Request(
            url,
            method="POST",
            headers={
                "Accept": "application/json",
                "wcommon": json.dumps(signed_header(params, timestamp, sid)),
            },
        )
        try:
            with self._opener.open(request, timeout=20) as response:
                payload = json.load(response)
        except HTTPError as exc:
            raise VNetError(f"{action}: HTTP {exc.code}.", str(exc.code)) from None
        except (URLError, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise VNetError(f"{action}: connection failed ({type(reason).__name__}).") from None
        except ValueError:
            raise VNetError(f"{action}: response was not valid JSON.") from None

        if not isinstance(payload, dict):
            raise VNetError(f"{action}: unexpected response shape.")
        code = str(payload.get("code", ""))
        if code != "200":
            code = code if re.fullmatch(r"[0-9]{3,6}", code) else "unknown"
            raise VNetError(f"{action}: V-NET returned code {code}.", code)
        result = payload.get("result")
        if not isinstance(result, dict):
            raise VNetError(f"{action}: unexpected result shape.")
        return result

    def _session(self, rejected: str | None = None) -> str:
        with self._session_lock:
            if self._sid and self._sid != rejected and time.monotonic() < self._expires_at:
                return self._sid
            login = self._send("sign/login", {"alias": self._alias, "password": self._password_digest})
            sid = login.get("sid")
            if not isinstance(sid, str) or not sid:
                raise VNetError("Login returned no session ID.")
            self._sid, self._expires_at = sid, time.monotonic() + SESSION_SECONDS - 60
            return sid

    def _read(self, action: str, **params) -> dict:
        sid = self._session()
        try:
            return self._send(action, params, sid)
        except VNetError as exc:
            if exc.code != "403":
                raise
        return self._send(action, params, self._session(rejected=sid))

    def devices(self) -> dict[str, Device]:
        result = self._read("device/getList")
        entries = rows(result, "list")
        if "boxList" in result and result["boxList"] is not None:
            entries = [*entries, *rows(result, "boxList")]
        devices = {}
        for device in _nested_devices(entries):
            previous = devices.get(device.box_id)
            if previous is not None:
                if device.coordinates is None:
                    device = replace(device, coordinates=previous.coordinates)
                if device.gateway_status == "unknown":
                    device = replace(device, gateway_status=previous.gateway_status)
            devices[device.box_id] = device
        return devices

    def device_state(self, device: Device) -> dict:
        if not device.machine_code:
            raise VNetError("V-NET did not provide the matching machine code.")
        return self._read("device/getDeviceState", machineCode=device.machine_code)

    def realtime_groups(self, device: Device) -> list:
        return rows(self._read("actGroup", boxId=device.box_id), "list")

    def realtime_configs(self, device: Device, group_id) -> dict:
        return self._read(
            "realcfgs", boxId=device.box_id, groupId=group_id, devtype=device.devtype,
        )

    def realtime_data(self, device: Device, group_id) -> dict:
        return self._read(
            "realdata", boxId=device.box_id, groupId=group_id, devtype=device.devtype,
        )

    def history_tags(self, device: Device) -> list:
        result = self._read("monitors", boxId=device.box_id, devtype=device.devtype)
        return rows(result, "list") if result else []

    def history_page(
        self,
        box_id: str,
        group_id: str,
        monitor_id: str,
        page: int,
        *,
        start: date | None = None,
        end: date | None = None,
        page_size: int | None = None,
    ) -> dict:
        params = {"boxId": box_id, "groupId": group_id, "monitorId": monitor_id, "pageIndex": page}
        if start is not None and end is not None:
            params.update(
                monitorBeginTime=f"{start} 00:00:00.000",
                monitorEndTime=f"{end} 23:59:59.999",
            )
        if page_size is not None:
            params["pageSize"] = page_size
        return self._read("historydata", **params)

    def alarms(self, device: Device) -> dict:
        return self._read("alarmdata", boxId=device.box_id, devtype=device.devtype, pageIndex=1)
