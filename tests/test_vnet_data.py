import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from app.vnet_client import Device, VNetClient, VNetError, signed_header
from app.vnet_data import VNetData
from app.vnet_quota import VNetQuota


# A Malaysia-time sample with milliseconds that the historical join must preserve.
FIRST = 1797206400123
SECOND = FIRST + 120_000
DAY = date(2026, 12, 14)


def history_page(value, timestamp=FIRST, pages=1, index=1):
    return {
        "list": [{"monitorTime": timestamp, "value": value}],
        "totalPage": pages,
        "totalRecord": pages,
        "currentPage": index,
    }


class ClientTests(unittest.TestCase):
    def test_signed_login_and_session_retry(self):
        # Expected signature from the vendor's worked login example.
        example = {
            "alias": "3af2a002690b4becbd3d4fbced0d2df3",
            "password": "9fa4250f6d70b341199f6dace528120f",
        }
        self.assertEqual(
            signed_header(example, 1750818494344)["sign"],
            "d3071131ae5c7ab032fca3c623101e89",
        )
        client = VNetClient("test-alias", "test-password")
        with patch.object(client, "_send", side_effect=[
            {"sid": "first"},
            VNetError("expired", "403"),
            {"sid": "second"},
            {"list": []},
            {"list": []},
        ]) as send:
            client.devices()
            client.devices()
        self.assertEqual([call.args[0] for call in send.call_args_list], [
            "sign/login", "device/getList", "sign/login", "device/getList", "device/getList",
        ])
        self.assertEqual(send.call_args.args[2], "second")

    def test_both_documented_and_live_device_formats(self):
        client = VNetClient("test-alias", "test-password")
        with patch.object(client, "_read", return_value={"list": [
            {"children": [{"id": 1, "name": "First", "boxType": 0, "code": "a"}]},
            {"boxList": [{"boxId": 2, "boxName": "Second", "devType": 0, "machineCode": "b"}]},
        ]}):
            self.assertEqual(client.devices(), {
                "1": Device("1", "First", 0, "a"),
                "2": Device("2", "Second", 0, "b"),
            })

    def test_map_coordinates_are_parsed_in_longitude_latitude_order(self):
        client = VNetClient("test-alias", "test-password")
        fields = {
            "1": "102.09256624897135,3.476669281051174",
            "2": "",
            "3": "105,91",
            "4": "NaN,3",
            "5": "no map",
            "6": "100,2,3",
        }
        entries = [{"boxId": key, "devType": 0, "map": value} for key, value in fields.items()]
        with patch.object(client, "_read", return_value={
            "list": [{"boxList": entries}],
            "boxList": [{"id": "1", "boxType": 0}],
        }):
            devices = client.devices()
        self.assertEqual(devices["1"].coordinates, (3.476669281051174, 102.09256624897135))
        self.assertTrue(all(devices[key].coordinates is None for key in ("2", "3", "4", "5", "6")))

    def test_duplicate_devices_retain_known_gateway_status(self):
        client = VNetClient("test-alias", "test-password")
        with patch.object(client, "_read", return_value={
            "list": [{"boxList": [
                {"boxId": "1", "devType": 0, "state": 1},
                {"boxId": "2", "devType": 0, "state": 1},
                {"boxId": "3", "devType": 0},
            ]}],
            "boxList": [
                {"id": "1", "boxType": 0},
                {"id": "2", "boxType": 0, "state": "0"},
                {"id": "3", "boxType": 0, "state": "1"},
            ],
        }):
            devices = client.devices()
        self.assertEqual({key: device.gateway_status for key, device in devices.items()}, {
            "1": "online", "2": "offline", "3": "online",
        })


class VNetDataTests(unittest.TestCase):
    def setUp(self):
        self.client = Mock()
        self.client.devices.return_value = {
            "10007321": Device("10007321", "Renamed Semantan", 0, None, gateway_status="online"),
            "10027609": Device("10027609", "Telum", 0, None, (4.5792, 101.3703)),
        }
        self.client.history_tags.side_effect = lambda device: ([
            {"monitorName": "PH_SENSOR", "monitorId": 1, "groupId": 3},
            {"monitorName": "DO SENSOR", "monitorId": 2, "groupId": 3},
            {"monitorName": "TSS_VALUE", "monitorId": 4, "groupId": 3},
        ] if device.box_id == "10007321" else [])
        self.service = VNetData(self.client)
        self.station = self.service.stations()["semantan"]

    def test_directory_uses_device_id_and_refreshes_after_outage(self):
        self.assertEqual(list(self.service.stations()), ["semantan"])
        self.assertEqual(self.station.device.name, "Renamed Semantan")
        self.assertEqual(self.service.cached_coordinates(), {"10027609": (4.5792, 101.3703)})
        self.assertEqual(self.service.cached_gateway_statuses()["10007321"], "online")
        self.client.devices.assert_called_once()
        self.service._directory_until = 0
        self.client.devices.side_effect = VNetError("upstream offline")
        self.assertEqual(list(self.service.stations()), ["semantan"])
        self.assertEqual(self.service.cached_coordinates(), {"10027609": (4.5792, 101.3703)})
        self.assertEqual(self.service.cached_gateway_statuses(), {})
        self.service._directory_until = 0
        self.client.devices.side_effect = None
        self.client.devices.return_value = {}
        self.assertEqual(self.service.stations(), {})
        self.assertEqual(self.service.cached_coordinates(), {})

    def test_latest_joins_older_pages_and_ignores_invalid_rows(self):
        self.client.history_page.side_effect = [
            history_page("0", SECOND, pages=2),
            history_page("0", SECOND, pages=2),
            history_page("6.54", pages=2, index=2),
            history_page("6.61", pages=2, index=2),
        ]
        latest = self.service.latest("semantan", self.station)
        self.assertEqual((latest["pH_Sensor"], latest["DO_Sensor"]), (6.54, 6.61))
        self.assertTrue(latest["timestamp"].endswith(".123000+08:00"))
        self.assertIsNone(latest["TDS_Sensor"])
        self.assertEqual(self.service.latest("semantan", self.station), latest)
        self.assertEqual(self.client.history_page.call_count, 4)

    def test_realtime_cache_preserves_quota_failure(self):
        self.client.realtime_groups.side_effect = VNetError("Quota reached", "429")
        for _ in range(2):
            with self.assertRaises(VNetError) as error:
                self.service.realtime("semantan")
            self.assertEqual(error.exception.code, "429")
        self.client.realtime_groups.assert_called_once()

    def test_active_realtime_refreshes_at_ten_minutes_without_changing_dashboard_ttl(self):
        self.client.realtime_groups.return_value = [{"groupId": 1}]
        self.client.realtime_data.side_effect = [
            {"list": [{"monitorName": "DO SENSOR", "value": "0.00"}]},
            {"list": [{"monitorName": "DO SENSOR", "value": "0.20"}]},
        ]
        with patch("app.vnet_data.time.monotonic", return_value=1) as clock:
            first = self.service.realtime("semantan", refresh=True)
            for minute in range(1, 10):
                clock.return_value = 1 + minute * 60
                self.assertEqual(self.service.realtime("semantan", refresh=True), first)
            clock.return_value = 601
            self.assertEqual(self.service.realtime("semantan"), first)
            second = self.service.realtime("semantan", refresh=True)
            self.assertEqual(second["preview"]["oxygen"], "0.20")
            self.assertEqual(self.service.realtime("semantan", refresh=True), second)
        self.assertEqual(self.client.realtime_data.call_count, 2)

    def test_history_loads_all_pages_and_keeps_exact_timestamp(self):
        self.client.history_page.side_effect = [
            history_page("6.54", SECOND, pages=2),
            history_page("6.55", pages=2, index=2),
            history_page("6.61", SECOND),
        ]
        records = self.service.history("semantan", self.station, DAY, DAY)
        self.assertEqual(len(records), 2)
        self.assertLess(records[0]["timestamp"], records[1]["timestamp"])
        self.assertEqual((records[0]["pH_Sensor"], records[0]["DO_Sensor"]), (6.55, None))
        self.assertEqual(records[1]["DO_Sensor"], 6.61)
        self.assertEqual(self.service.history("semantan", self.station, DAY, DAY), records)
        self.assertEqual(self.client.history_page.call_count, 3)

    def test_history_never_caches_an_incomplete_response(self):
        self.client.history_page.side_effect = [
            history_page("6.54", SECOND, pages=2),
            {},
            {},
            {},
        ]
        with self.assertRaises(VNetError):
            self.service.history("semantan", self.station, DAY, DAY)
        self.assertEqual(self.service.history("semantan", self.station, DAY, DAY), [])
        self.assertEqual(self.client.history_page.call_count, 4)

    def test_overlapping_history_only_requests_the_missing_date(self):
        self.client.history_page.side_effect = [
            history_page("6.54"), history_page("6.61"), {}, {},
        ]
        self.service.history("semantan", self.station, DAY, DAY)
        next_day = DAY + timedelta(days=1)
        result = self.service.history("semantan", self.station, DAY, next_day)
        self.assertEqual(len(result), 1)
        self.assertEqual(self.client.history_page.call_count, 4)
        for call in self.client.history_page.call_args_list[-2:]:
            self.assertEqual((call.kwargs["start"], call.kwargs["end"]), (next_day, next_day))

    def test_simultaneous_dashboard_reloads_share_the_latest_read(self):
        self.client.history_page.side_effect = [history_page("6.54"), history_page("6.61")]
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(
                lambda _: self.service.latest("semantan", self.station), range(16),
            ))
        self.assertEqual(self.client.history_page.call_count, 2)
        self.assertTrue(all(record == results[0] for record in results))

    def test_latest_serves_timestamped_cache_when_refresh_hits_budget(self):
        self.client.history_page.side_effect = [
            history_page("6.54"), history_page("6.61"), VNetError("Limited", "429"),
        ]
        record = self.service.latest("semantan", self.station)
        self.service._latest_cache["semantan"] = self.station, 0, record
        self.assertEqual(self.service.latest("semantan", self.station), record)
        self.assertEqual(self.service.latest("semantan", self.station), record)
        self.assertEqual(self.client.history_page.call_count, 3)


class QuotaTests(unittest.TestCase):
    def test_daily_and_monthly_budget_survive_reopening(self):
        with TemporaryDirectory() as directory, patch("app.vnet_quota.datetime") as clock:
            path = Path(directory) / "quota.sqlite3"
            clock.now.return_value.date.return_value = DAY
            VNetQuota(path, 1, 2).reserve()
            with self.assertRaisesRegex(VNetError, "budget reached"):
                VNetQuota(path, 1, 2).reserve()
            clock.now.return_value.date.return_value = DAY + timedelta(days=1)
            VNetQuota(path, 1, 2).reserve()
            clock.now.return_value.date.return_value = DAY + timedelta(days=2)
            with self.assertRaisesRegex(VNetError, "budget reached"):
                VNetQuota(path, 1, 2).reserve()
            clock.now.return_value.date.return_value = date(2027, 1, 1)
            VNetQuota(path, 1, 2).reserve()

    def test_quota_stops_calls_before_the_network(self):
        reserve = Mock(side_effect=VNetError("Limited", "429"))
        client = VNetClient("test-alias", "test-password", reserve_request=reserve)
        with patch.object(client._opener, "open") as open_request:
            with self.assertRaises(VNetError):
                client.devices()
            open_request.assert_not_called()


if __name__ == "__main__":
    unittest.main()
