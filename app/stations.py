"""Stable station identities and backup coordinates maintained by iSENSAir."""

from dataclasses import dataclass


@dataclass(frozen=True)
class MonitoringStation:
    id: str
    name: str
    tag: str
    box_id: str
    latitude: float
    longitude: float


STATIONS = (
    MonitoringStation("telum", "Ulu Telom", "@Sg_Ulu Telom Station", "10027609", 4.579, 101.370),
    MonitoringStation("semantan", "Semantan River", "@Sg_Semantan _Station", "10007321", 3.477, 102.093),
    MonitoringStation("lembing", "Sungai Lembing", "@Sg_Lembing_Station1", "9576", 3.934, 103.087),
    MonitoringStation("bilut", "Bilut River", "SG_BILUT_STATION", "6151", 3.762, 101.832),
    MonitoringStation("kechau", "Kechau River", "SG_KECHAU_ST", "6131", 4.301, 102.052),
)
