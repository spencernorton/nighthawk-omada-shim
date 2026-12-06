from __future__ import annotations

import copy
from typing import Any

from open_omada_device_agent.adapters.outbound.norvi_ssh.telemetry import (
    NorviClientSource,
    NorviLanSource,
    NorviTelemetryCache,
    NorviUplinkTraffic,
    NorviWirelessInform,
)
from open_omada_device_agent.adapters.outbound.openwrt.client_observations import client_stats_payload
from open_omada_device_agent.projections.inform import LanObservation
from open_omada_device_agent.util.uptime import format_ecsp_uptime


def _sample_telemetry() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "ts": 1796218463,
        "system": {
            "model": "RS700S",
            "firmware": "1.0.11.8-norvi-v1.0.1-omada",
            "physical_mac": "02:00:00:00:00:a1",
            "mgmt_ip": "192.0.2.10",
            "uptime_s": 500,
            "cpu_jiffies": {"total": 10000, "idle": 8000},
            "mem_used_pct": 45,
        },
        "ports": [
            {
                "ifname": "eth0",
                "role": "uplink",
                "state": "up",
                "link_up": True,
                "speed_mbps": 10000,
                "duplex": "full",
                "rx_bytes": 1_000_000,
                "tx_bytes": 500_000,
            },
            {
                "ifname": "eth3.0",
                "role": "lan3",
                "state": "up",
                "link_up": True,
                "speed_mbps": 1000,
                "duplex": "full",
                "rx_bytes": 123,
                "tx_bytes": 456,
            },
        ],
        "wired_lan_clients": [
            {"mac": "02:00:00:00:30:01", "ip": "192.0.2.68", "ifname": "eth3.0", "lan_port": 3, "vlan_id": 1}
        ],
        "radios": [
            {
                "ifname": "wl0",
                "band": "2.4G",
                "radio_id": 0,
                "channel": 1,
                "width_mhz": 20,
                "txpower_dbm": 26.5,
                "noise_dbm": -86,
                "chanim": {"tx_pct": 5, "rx_pct": 12, "nocat_pct": 2, "nopkt_pct": 1, "noise_dbm": -86, "idle_pct": 80, "busy_pct": 20},
                "cca": {"dur_ms": 1600, "ibss_pct": 10, "obss_pct": 4, "interf_pct": 3},
            },
            {
                "ifname": "wl1",
                "band": "5G",
                "radio_id": 1,
                "channel": 100,
                "width_mhz": 160,
                "txpower_dbm": 25.5,
                "noise_dbm": -87,
                "chanim": {"tx_pct": 2, "rx_pct": 3, "nocat_pct": 0, "nopkt_pct": 0, "noise_dbm": -87, "idle_pct": 95, "busy_pct": 5},
                "cca": {"dur_ms": 1600, "ibss_pct": 2, "obss_pct": 1, "interf_pct": 1},
            },
            {
                "ifname": "wl2",
                "band": "6G",
                "radio_id": 3,
                "channel": 69,
                "width_mhz": 320,
                "txpower_dbm": 24.5,
                "noise_dbm": -81,
                "chanim": {"tx_pct": 2, "rx_pct": 3, "nocat_pct": 1, "nopkt_pct": 2, "noise_dbm": -81, "idle_pct": 92, "busy_pct": 8},
                "cca": {"dur_ms": None, "ibss_pct": None, "obss_pct": None, "interf_pct": None},
            },
        ],
        "vaps": [
            {"ifname": "wl0", "band": "2.4G", "ssid": "ExampleNet", "bssid": "02:00:00:00:00:a0", "vlan_id": 1, "clients": 1},
            {"ifname": "wl0.1", "band": "2.4G", "ssid": "ExampleNet IoT", "bssid": "02:00:01:00:00:a1", "vlan_id": 30, "clients": 1},
            {"ifname": "wl1", "band": "5G", "ssid": "ExampleNet", "bssid": "02:00:00:00:00:9f", "vlan_id": 1, "clients": 0},
            {"ifname": "wl2", "band": "6G", "ssid": "ExampleNet", "bssid": "02:00:00:00:00:9c", "vlan_id": 1, "clients": 1},
        ],
        "wireless_clients": [
            {
                "mac": "02:00:00:00:30:02",
                "vap": "wl2",
                "band": "6G",
                "radio_id": 3,
                "ssid": "ExampleNet",
                "vlan_id": 1,
                "ip": "192.0.2.99",
                "rssi_dbm": -53,
                "snr_db": 31,
                "connected_s": 420,
                "tx_bytes": 3_000_000,
                "rx_bytes": 1_200_000,
                "tx_packets": 3500,
                "rx_packets": 1100,
                "tx_rate_kbps": 2268470,
                "rx_rate_kbps": 2161760,
            },
            {
                "mac": "aa:bb:cc:dd:ee:01",
                "vap": "wl0.1",
                "band": "2.4G",
                "radio_id": 0,
                "ssid": "ExampleNet IoT",
                "vlan_id": 30,
                "ip": "198.51.100.55",
                "rssi_dbm": -61,
                "snr_db": 25,
                "connected_s": 95,
                "tx_bytes": 50_000,
                "rx_bytes": 12_000,
                "tx_packets": 200,
                "rx_packets": 80,
                "tx_rate_kbps": 0,
                "median_tx_kbps": 65000,
                "rx_rate_kbps": 54000,
            },
        ],
    }


class _FakeClient:
    def __init__(self, snapshots: list[dict[str, Any] | Exception]) -> None:
        self._snapshots = list(snapshots)
        self.calls = 0

    def telemetry(self) -> dict[str, Any]:
        idx = min(self.calls, len(self._snapshots) - 1)
        self.calls += 1
        item = self._snapshots[idx]
        if isinstance(item, Exception):
            raise item
        return copy.deepcopy(item)


def test_cache_computes_cpu_delta_and_serves_bounded_stale_fallback() -> None:
    s1 = _sample_telemetry()
    s2 = _sample_telemetry()
    s2["system"]["cpu_jiffies"] = {"total": 11000, "idle": 8750}  # 25% busy over 1000 jiffies
    s2["system"]["uptime_s"] = 510
    now = [100.0]
    client = _FakeClient([s1, s2, RuntimeError("ssh transient timeout")])
    cache = NorviTelemetryCache(client, ttl_s=5.0, stale_ttl_s=60.0, now=lambda: now[0])

    assert cache.uptime_seconds() == 500
    assert cache.memory_utilization() == 45
    assert cache.cpu_utilization() is None  # first sample establishes baseline
    assert client.calls == 1  # cached within ttl_s

    now[0] = 106.0
    assert cache.cpu_utilization() == 25
    assert cache.uptime_seconds() == 510
    assert client.calls == 2

    # Transient SSH error within stale_ttl_s returns last good snapshot
    now[0] = 120.0
    assert cache.uptime_seconds() == 510
    assert client.calls == 3

    # Beyond stale_ttl_s expires cleanly
    now[0] = 200.0
    assert cache.snapshot() is None


def test_wireless_inform_emits_split_chanim_and_multi_vap_ssids() -> None:
    cache = NorviTelemetryCache(_FakeClient([_sample_telemetry()]), ttl_s=10.0)
    inform = NorviWirelessInform(
        cache,
        ssid_ids={("2.4G", "ExampleNet"): 101, ("2.4G", "ExampleNet IoT"): 202},
    )

    body = inform()

    w2 = body["wSettings_2G"]
    assert w2["ch"] == "1"
    assert w2["bw"] == "20MHz"
    assert w2["txPower"] == "26dBm"
    assert w2["txR"] == "688.0Mbps"
    assert w2["staNum"] == 2
    assert (w2["txUti"], w2["rxUti"], w2["interUti"], w2["busyUti"]) == (5, 12, 3, 20)

    w6 = body["wSettings_6G"]
    assert w6["bw"] == "320MHz"
    assert w6["txR"] == "11529.0Mbps"
    assert w6["interUti"] == 3  # chanim nocat(1) + nopkt(2) when 6G cca is null

    ssids_2g = body["ssidStats_2G"]
    assert len(ssids_2g) == 2
    assert ssids_2g[0] == {"id": 101, "ssid": "ExampleNet", "bssid": "02-00-00-00-00-A0", "clntNum": 1}
    assert ssids_2g[1] == {"id": 202, "ssid": "ExampleNet IoT", "bssid": "02-00-01-00-00-A1", "clntNum": 1}


def test_wireless_inform_falls_back_to_aggregate_only_when_any_radio_lacks_chanim_split() -> None:
    snap = _sample_telemetry()
    # Reproduce AP1 wl0 where chanim is all 0s while CCA has real stats
    snap["radios"][0]["chanim"] = {
        "tx_pct": 0, "rx_pct": 0, "nocat_pct": 0, "nopkt_pct": 0,
        "noise_dbm": 0, "idle_pct": 0, "busy_pct": 0,
    }
    snap["radios"][0]["cca"] = {"dur_ms": 1602, "ibss_pct": 15, "obss_pct": 4, "interf_pct": 5}
    cache = NorviTelemetryCache(_FakeClient([snap]), ttl_s=10.0)
    body = NorviWirelessInform(cache)()

    assert body["wSettings_2G"]["busyUti"] == 24
    assert body["wSettings_5G"]["busyUti"] == 6
    assert body["wSettings_6G"]["busyUti"] == 8
    for suffix in ("2G", "5G", "6G"):
        for key in ("txUti", "rxUti", "interUti"):
            assert key not in body[f"wSettings_{suffix}"]


def test_client_source_maps_directional_rates_vlans_and_excludes_wired_clients() -> None:
    cache = NorviTelemetryCache(_FakeClient([_sample_telemetry()]), ttl_s=10.0)
    clients = NorviClientSource(cache)()
    assert len(clients) == 2  # wired client 02:00:00:00:30:01 excluded

    projected = {row["mac"]: row for row in client_stats_payload(clients)}
    sta6 = projected["02-00-00-00-30-02"]
    assert sta6["rid"] == 3
    assert sta6["vlan"] == 1
    assert "vid" not in sta6
    assert sta6["down"] == 3_000_000  # AP tx_bytes -> client download
    assert sta6["up"] == 1_200_000    # AP rx_bytes -> client upload
    assert sta6["txR"] == 2268470     # downlink PHY kbps
    assert sta6["rxR"] == 2161760     # uplink PHY kbps
    assert sta6["aTime"] == 420
    assert sta6["rssi"] == -53 and sta6["snr"] == 31

    sta_iot = projected["AA-BB-CC-DD-EE-01"]
    assert sta_iot["vlan"] == 30
    assert "vid" not in sta_iot
    assert sta_iot["ssid"] == "ExampleNet IoT"
    assert sta_iot["txR"] == 65000  # median_tx_kbps fallback when last tx_rate_kbps is 0
    assert sta_iot["rxR"] == 54000


def test_lan_source_and_uplink_traffic_reset_safely_on_start_and_reboot() -> None:
    s1 = _sample_telemetry()
    s2 = _sample_telemetry()
    s2["system"]["uptime_s"] = 510
    s2["ports"][0]["rx_bytes"] = 2_000_000
    s2["ports"][0]["tx_bytes"] = 900_000
    s3 = _sample_telemetry()
    s3["system"]["uptime_s"] = 30  # AP rebooted!
    s3["ports"][0]["rx_bytes"] = 10_000
    s3["ports"][0]["tx_bytes"] = 5_000

    now = [100.0]
    cache = NorviTelemetryCache(_FakeClient([s1, s2, s3]), ttl_s=0.0, now=lambda: now[0])
    lan = NorviLanSource(cache, LanObservation(1000.0, 2, "LAN"))
    obs = lan()
    assert obs == LanObservation(10000.0, 2, "LAN", True)

    traffic = NorviUplinkTraffic(cache, now=lambda: now[0])
    cache2 = NorviTelemetryCache(_FakeClient([s1, s2, s3]), ttl_s=0.0, now=lambda: now[0])
    traffic = NorviUplinkTraffic(cache2, now=lambda: now[0])

    # First read sends baseline reset without lifetime counters
    assert traffic("LAN", format_ecsp_uptime(500)) == {"port": "LAN"}
    now[0] = 110.0
    assert traffic("LAN", format_ecsp_uptime(510)) == {"port": "LAN", "rx": 2_000_000, "tx": 900_000}
    now[0] = 120.0
    # Reboot triggers clean reset instead of dividing counters by new uptime
    assert traffic("LAN", format_ecsp_uptime(30)) == {"port": "LAN"}
