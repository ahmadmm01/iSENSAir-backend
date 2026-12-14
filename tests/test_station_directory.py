import unittest
from unittest.mock import Mock, patch

from starlette.requests import Request

from app import main
from app.vnet_client import VNetError


class StationDirectoryTests(unittest.TestCase):
    def test_map_keeps_original_coordinates_and_stations_without_feeds(self):
        vnet = Mock()
        vnet.stations.return_value = dict.fromkeys(("semantan", "kechau", "bilut"))
        with patch.object(main, "vnet_data", vnet):
            response = main.get_stations()
            legacy = main.get_status(Request({"type": "http", "headers": []}))
        self.assertEqual(legacy["locations"], ["semantan", "kechau", "bilut"])
        self.assertEqual(
            [(s["id"], s["latitude"], s["longitude"], s["feedAvailable"]) for s in response["stations"]],
            [
                ("telum", 4.579, 101.370, False),
                ("semantan", 3.477, 102.093, True),
                ("lembing", 3.934, 103.087, False),
                ("bilut", 3.762, 101.832, True),
                ("kechau", 4.301, 102.052, True),
            ],
        )

    def test_failed_telemetry_does_not_remove_markers(self):
        vnet = Mock()
        vnet.stations.side_effect = VNetError("Offline")
        with patch.object(main, "vnet_data", vnet), patch.object(main, "backup_locations", return_value=()):
            response = main.get_stations()
        self.assertEqual(response["source"], "unavailable")
        self.assertEqual(len(response["stations"]), 5)
        self.assertTrue(all(station["feedAvailable"] is None for station in response["stations"]))

    def test_sftp_fallback_does_not_treat_telum_as_a_semantan_feed(self):
        with patch.object(main, "vnet_data", None):
            response = main.get_stations()
        self.assertEqual(response["source"], "sftp")
        self.assertEqual(
            {station["id"] for station in response["stations"] if station["feedAvailable"]},
            {"semantan", "kechau", "bilut"},
        )
