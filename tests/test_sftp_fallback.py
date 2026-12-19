import csv
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fastapi import HTTPException
from starlette.requests import Request

from app import main
from app.vnet_client import VNetError


class SftpFallbackTests(unittest.TestCase):
    def setUp(self):
        main.backup_cache.clear()
        self.addCleanup(main.backup_cache.clear)
        self.vnet = Mock()
        self.vnet.stations.return_value = {"semantan": object(), "telum": object()}
        self.vnet.cached_latest.return_value = None
        self.enterContext(patch.object(main, "vnet_data", self.vnet))
        self.enterContext(patch.multiple(
            main.settings, SFTP_HOST="test", SFTP_USERNAME="test", SFTP_PASSWORD="test",
        ))

    def test_latest_prefers_vnet_then_falls_back_on_an_empty_result(self):
        self.vnet.latest.return_value = {"timestamp": "2026-12-14T09:00:00+08:00"}
        backup = main.latest_response("semantan", {"timestamp": "2026-12-13T09:00:00+08:00"}, "sftp")
        with patch.object(main, "read_sftp_latest", return_value=backup) as read:
            self.assertEqual(main.get_latest("semantan")["source"], "vnet")
            read.assert_not_called()
            self.vnet.latest.return_value = None
            result = main.get_latest("semantan")
            self.assertEqual(result["source"], "sftp")
            self.assertTrue(result["fallback"])
            self.assertEqual(result["sampledAt"], backup["sampledAt"])
            read.assert_called_once_with("semantan")

    def test_realtime_zero_wins_and_does_not_fill_missing_tags_from_history(self):
        realtime = {
            "kind": "realtime",
            "source": "vnet",
            "sampledAt": None,
            "readings": [{"name": "DO SENSOR", "value": "0.00"}, {"name": "PH_SENSOR", "value": None}],
        }
        self.vnet.realtime.return_value = realtime
        with patch.object(main, "read_sftp_latest") as read:
            self.assertEqual(main.get_realtime("telum"), realtime)
            self.vnet.latest.assert_not_called()
            read.assert_not_called()

    def test_empty_and_failed_realtime_do_not_fall_back_to_history(self):
        self.vnet.realtime.return_value = None
        with patch.object(main, "read_sftp_latest") as read:
            with self.assertRaises(HTTPException) as missing:
                main.get_realtime("semantan")
            self.assertEqual(missing.exception.status_code, 404)
            self.vnet.realtime.side_effect = VNetError("Quota reached", "429")
            with self.assertRaises(VNetError) as error:
                main.get_realtime("semantan")
            self.assertEqual(error.exception.code, "429")
            self.vnet.latest.assert_not_called()
            read.assert_not_called()

    def test_empty_vnet_history_uses_only_sftp_for_the_requested_range(self):
        self.vnet.history.return_value = []
        row = {"timestamp": "2026-09-14T09:00:00+08:00", "DO_Sensor": 0.0}
        backup = main.history_response("semantan", "2026-09-14", "2026-09-14", [row], "sftp", [])
        with patch.object(main, "read_sftp_history", return_value=backup):
            result = main.get_by_date_range("semantan", "2026-09-14", "2026-09-14")
        self.assertEqual(result["data"], [row])
        self.assertEqual(result["source"], "sftp")
        self.assertTrue(result["fallback"])

    def test_unlinked_telum_cannot_fall_back_to_semantan_in_either_mode(self):
        self.vnet.stations.return_value = {}
        self.vnet.realtime.return_value = None
        with patch.object(main, "read_sftp_latest") as latest, patch.object(main, "read_sftp_history") as history:
            for backend in (self.vnet, None):
                with patch.object(main, "vnet_data", backend):
                    with self.assertRaises(HTTPException) as missing_latest:
                        main.get_latest("telum")
                    self.assertEqual(missing_latest.exception.status_code, 404)
                    with self.assertRaises(HTTPException) as missing_history:
                        main.get_by_date_range("telum", "2026-09-14", "2026-09-14")
                    self.assertEqual(missing_history.exception.status_code, 404)
            latest.assert_not_called()
            history.assert_not_called()

    def test_quota_falls_back_and_reloads_share_sftp_response(self):
        self.vnet.latest.side_effect = VNetError("Budget reached", "429")
        with patch.object(main, "read_sftp_latest", return_value={
            "source": "sftp", "latest": {"timestamp": "2026-12-14T09:00:00"},
        }) as read:
            self.assertEqual(main.get_latest("semantan")["source"], "sftp")
            self.assertEqual(main.get_latest("semantan")["source"], "sftp")
            read.assert_called_once_with("semantan")

    def test_old_sftp_sample_does_not_replace_newer_cached_vnet_sample(self):
        self.vnet.latest.side_effect = VNetError("Outage")
        self.vnet.cached_latest.return_value = {"timestamp": "2026-12-14T09:00:00+08:00"}
        with patch.object(main, "read_sftp_latest", return_value={
            "source": "sftp", "latest": {"timestamp": "2026-09-14T09:00:00"},
        }):
            result = main.get_latest("semantan")
        self.assertEqual(result["source"], "vnet")
        self.assertTrue(result["stale"])

    def test_sftp_latest_and_history_include_malaysia_offset(self):
        self.vnet.latest.side_effect = VNetError("Outage")
        self.vnet.history.side_effect = VNetError("Outage")
        filename = "SemantanDataLogger_20260914.csv"

        def download_csv(location, name, path):
            self.assertEqual((location, name), ("semantan", filename))
            with open(path, "w", newline="", encoding="utf-8") as stream:
                writer = csv.writer(stream)
                writer.writerow(["Timestamp", "Device ID", *[""] * 19])
                writer.writerow(["14/09/2026, 13:54:22", "Semantan", "6.5", *[""] * 18])

        with patch.object(main.sftp_client, "download_file", side_effect=download_csv), patch.object(
            main.sftp_client, "list_files", return_value=[SimpleNamespace(filename=filename)],
        ):
            latest = main.get_latest("semantan")
            history = main.get_by_date_range("semantan", "2026-09-14", "2026-09-14")

        self.assertEqual(latest["source"], "sftp")
        self.assertEqual(history["source"], "sftp")
        self.assertEqual(latest["latest"]["timestamp"], "2026-09-14T13:54:22+08:00")
        self.assertEqual(history["data"], [latest["latest"]])

    def test_directory_and_history_use_backup_on_upstream_failure(self):
        self.vnet.stations.side_effect = VNetError("Outage")
        request = Request({"type": "http", "headers": []})
        directory = main.get_status(request)
        self.assertEqual(directory["source"], "sftp")
        self.assertEqual(directory["locations"], ["semantan", "kechau", "bilut"])
        with patch.object(main, "read_sftp_history", return_value={"source": "sftp"}) as read:
            history = main.get_by_date_range("semantan", "2026-09-17", "2026-09-18")
            self.assertEqual(history["source"], "sftp")
            self.assertEqual(read.call_args.args[:3], ("semantan", "2026-09-17", "2026-09-18"))

    def test_unavailable_or_unsafe_backup_preserves_the_original_failure(self):
        self.vnet.latest.side_effect = VNetError("Budget reached", "429")
        with patch.object(main, "read_sftp_latest", side_effect=OSError("offline")) as read:
            with self.assertRaises(VNetError):
                main.get_latest("telum")
            read.assert_not_called()
            with self.assertRaises(VNetError) as error:
                main.get_latest("semantan")
            self.assertEqual(error.exception.code, "429")
            read.assert_called_once_with("semantan")
