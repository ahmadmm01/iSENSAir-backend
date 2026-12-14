"""Read-only smoke test for Wecon V-NET 2.0 ASEAN."""

import argparse
import getpass
import json
import re
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.vnet_client import VNetClient, VNetError, history_time, load_credentials, rows


def device_summary(device):
    return {"boxId": device.box_id, "name": device.name, "devtype": device.devtype}


def find_device(devices, station):
    matches = [d for d in devices if station.casefold() in (d.name or "").casefold()]
    if len(matches) != 1:
        print(json.dumps({"devices": [device_summary(d) for d in devices]}, indent=2))
        raise VNetError(f"Station search returned {len(matches)} matches. Run discover to see device names.")
    return matches[0]


def discover(client, station):
    devices = list(client.devices().values())
    if station is None:
        return {"devices": [device_summary(device) for device in devices]}
    device = find_device(devices, station)
    return {
        "device": device_summary(device),
        "history_tags": [
            {key: tag.get(key) for key in ("monitorId", "monitorName", "groupId")}
            for tag in client.history_tags(device)
        ],
    }


def history(client, args):
    result = client.history_page(
        args.box_id, args.group_id, args.monitor_id, args.page,
        start=args.date, end=args.date, page_size=args.page_size,
    )
    samples = [
        {
            "monitorTime": sample.get("monitorTime"),
            "monitorTime_show": sample.get("monitorTime_show"),
            "malaysia_time": history_time(sample.get("monitorTime")).isoformat(),
            "value": sample.get("value"),
        }
        for sample in (rows(result, "list") if result else [])
    ]
    return {
        "boxId": args.box_id,
        "groupId": args.group_id,
        "monitorId": args.monitor_id,
        "date": args.date.isoformat() if args.date else None,
        "page": args.page,
        "totalPage": result.get("totalPage", 0),
        "totalRecord": result.get("totalRecord", 0),
        "samples": samples,
    }


def diagnostics(client, station, group_id):
    device = find_device(list(client.devices().values()), station)
    results = {}

    def check(name, read):
        try:
            value = read()
        except VNetError as exc:
            results[name] = {"status": "error", "detail": str(exc)}
            return None
        results[name] = {"status": "ok", "result": value}
        return value

    check("device/getDeviceState", lambda: {"state": client.device_state(device).get("state")})
    groups = check("actGroup", lambda: client.realtime_groups(device))
    if group_id is None and groups:
        group_id = groups[0].get("groupId")
    if group_id is not None:
        for action, read, field in (
            ("realcfgs", client.realtime_configs, "cfgList"),
            ("realdata", client.realtime_data, "list"),
        ):
            check(action, lambda: page_summary(read(device, group_id), field))
    else:
        for action in ("realcfgs", "realdata"):
            results[action] = {"status": "skipped", "detail": "No real-time group available."}
    check("alarmdata", lambda: page_summary(client.alarms(device), "list"))
    return {"device": device_summary(device), "groupId": group_id, "operations": results}


def page_summary(result, field):
    entries = rows(result, field) if field in result else []
    return {"page_records": len(entries), "total_records": result.get("totalRecord")}


def positive_int(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def calendar_date(value):
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise argparse.ArgumentTypeError("use YYYY-MM-DD")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError("use a valid calendar date in YYYY-MM-DD format") from None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--credentials", type=Path, help="Third-party credentials file (default: prompt).")
    commands = parser.add_subparsers(dest="command", required=True)
    discovery = commands.add_parser("discover", help="List devices or discover a station's history tags.")
    discovery.add_argument("--station", help="Match part of one V-NET device name.")
    sample = commands.add_parser("history", help="Read one page of samples for a history tag.")
    for field in ("box-id", "group-id", "monitor-id"):
        sample.add_argument(f"--{field}", required=True)
    sample.add_argument("--date", type=calendar_date, help="Sample date in Malaysia time (YYYY-MM-DD).")
    sample.add_argument("--page", type=positive_int, default=1)
    sample.add_argument("--page-size", type=positive_int)
    diagnostic = commands.add_parser("diagnostics", help="Check device state, real-time and alarms.")
    diagnostic.add_argument("--station", required=True)
    diagnostic.add_argument("--group-id", help="Real-time group ID (default: first discovered group).")
    args = parser.parse_args()
    try:
        if args.credentials is not None:
            credentials = load_credentials(args.credentials)
        elif sys.stdin.isatty():
            credentials = input("V-NET third-party username: ").strip(), getpass.getpass("Password: ")
            if not all(credentials):
                raise VNetError("A third-party username and password are required.")
        else:
            raise VNetError("Run this in an interactive terminal or supply --credentials.")
        client = VNetClient(*credentials)
        if args.command == "discover":
            result = discover(client, args.station)
        elif args.command == "history":
            result = history(client, args)
        else:
            result = diagnostics(client, args.station, args.group_id)
    except (VNetError, EOFError, KeyboardInterrupt) as exc:
        print(f"V-NET test failed: {exc or 'input cancelled'}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=True, indent=2))
    return int(any(op["status"] == "error" for op in result.get("operations", {}).values()))


if __name__ == "__main__":
    sys.exit(main())
