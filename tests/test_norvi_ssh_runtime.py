from __future__ import annotations

from dataclasses import replace
import hashlib
import json
from pathlib import Path
import pytest

from open_omada_device_agent.adapters.inbound.ecsp.mappers.configuration import parse_config_body
from open_omada_device_agent.adapters.outbound.norvi_ssh.client import CommandOutput
from open_omada_device_agent.bootstrap.runtime import _build_norvi_ssh_runtime
from open_omada_device_agent.bootstrap.settings import AgentSettings


def _base_settings(tmp_path: Path) -> AgentSettings:
    key = tmp_path / "id_ed25519"
    kh = tmp_path / "known_hosts"
    key.write_text("dummy-key\n")
    kh.write_text("[192.0.2.11]:2222 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAA\n")
    return replace(
        AgentSettings.from_environment(),
        controller_host="192.0.2.8",
        mac="02:00:00:00:00:02",
        device_name="Nighthawk-AP-2",
        model="EAP770",
        model_version="2.0",
        hardware_version="2.0",
        firmware_version="1.0.11.8-norvi-v1.0.1-omada",
        device_ip="192.0.2.11",
        state_file=tmp_path / "agent-state.json",
        southbound="norvi-ssh",
        norvi_ssh_host="192.0.2.11",
        norvi_ssh_port=2222,
        norvi_ssh_user="admin",
        norvi_ssh_key_file=key,
        norvi_ssh_known_hosts=kh,
        norvi_ssh_ttl=0.0,
        norvi_ssh_stale_ttl=60.0,
        norvi_ssh_control_path=None,
        norvi_primary_psk_sha256=hashlib.sha256(b"x").hexdigest(),
    )


def test_norvi_ssh_settings_validation(tmp_path: Path) -> None:
    s = _base_settings(tmp_path)
    s.validate()

    with pytest.raises(RuntimeError, match="OMADA_NORVI_SSH_HOST"):
        replace(s, norvi_ssh_host="").validate()
    with pytest.raises(RuntimeError, match="OMADA_NORVI_SSH_KEY_FILE"):
        replace(s, norvi_ssh_key_file=tmp_path / "missing").validate()
    with pytest.raises(RuntimeError, match="OMADA_NORVI_SSH_KNOWN_HOSTS"):
        replace(s, norvi_ssh_known_hosts=tmp_path / "missing_kh").validate()


def test_build_norvi_ssh_runtime_builds_inform_and_executes_combined_set_request_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = _base_settings(tmp_path)
    calls: list[str] = []

    sample = {
        "schema_version": 1,
        "system": {
            "uptime_s": 321,
            "mem_used_pct": 42,
            "cpu_jiffies": {"total": 5000, "idle": 4000},
        },
        "ports": [
            {"ifname": "eth0", "role": "uplink", "link_up": True, "speed_mbps": 2500, "duplex": "full", "rx_bytes": 1000, "tx_bytes": 2000}
        ],
        "radios": [
            {"ifname": "wl0", "band": "2.4G", "channel": 5, "width_mhz": 20, "txpower_dbm": 25.0,
             "chanim": {"tx_pct": 3, "rx_pct": 10, "nocat_pct": 1, "nopkt_pct": 1, "noise_dbm": -88, "idle_pct": 85, "busy_pct": 15},
             "cca": {"dur_ms": 1600, "ibss_pct": 5, "obss_pct": 5, "interf_pct": 2}},
            {"ifname": "wl1", "band": "5G", "channel": 40, "width_mhz": 160, "txpower_dbm": 25.0,
             "chanim": {"tx_pct": 1, "rx_pct": 2, "nocat_pct": 0, "nopkt_pct": 0, "noise_dbm": -90, "idle_pct": 97, "busy_pct": 3},
             "cca": {"dur_ms": 1600, "ibss_pct": 1, "obss_pct": 1, "interf_pct": 0}},
            {"ifname": "wl2", "band": "6G", "channel": 69, "width_mhz": 320, "txpower_dbm": 23.0,
             "chanim": {"tx_pct": 1, "rx_pct": 1, "nocat_pct": 0, "nopkt_pct": 0, "noise_dbm": -86, "idle_pct": 98, "busy_pct": 2},
             "cca": {"dur_ms": None, "ibss_pct": None, "obss_pct": None, "interf_pct": None}},
        ],
        "vaps": [
            {"ifname": "wl0", "band": "2.4G", "is_primary": True, "ssid": "ExampleNet", "bssid": "02:00:00:00:00:19", "vlan_id": 1, "clients": 1},
            {"ifname": "wl1", "band": "5G", "is_primary": True, "ssid": "ExampleNet", "bssid": "02:00:00:00:00:18", "vlan_id": 1, "clients": 0},
            {"ifname": "wl2", "band": "6G", "is_primary": True, "ssid": "ExampleNet", "bssid": "02:00:00:00:00:15", "vlan_id": 1, "clients": 0},
        ],
        "wireless_clients": [
            {"mac": "aa:bb:cc:dd:ee:01", "band": "2.4G", "ssid": "ExampleNet", "vlan_id": 1, "rssi_dbm": -50, "snr_db": 38,
             "connected_s": 60, "tx_bytes": 5000, "rx_bytes": 1000, "tx_packets": 10, "rx_packets": 5, "tx_rate_kbps": 144400, "rx_rate_kbps": 72200}
        ],
        "control_state": {"rate_limits": {"clients": []}},
    }

    def fake_runner(argv, stdin_text, timeout):
        cmd = argv[-1]
        calls.append(cmd)
        if cmd == "/usr/sbin/norvi-ap-ctl telemetry":
            return CommandOutput(0, json.dumps(sample), "")
        if cmd == "/usr/sbin/norvi-ap-ctl config-show":
            return CommandOutput(0, json.dumps({"ok": True, "exists": False, "lines": []}), "")
        return CommandOutput(0, json.dumps({"ok": True}), "")

    monkeypatch.setattr(
        "open_omada_device_agent.adapters.outbound.norvi_ssh.client._default_runner",
        fake_runner,
    )

    runtime = _build_norvi_ssh_runtime(s)
    assert runtime.capabilities.platform == "norvi-ssh"
    assert runtime.capabilities.supports_ssid_vlan is True
    assert runtime.capabilities.supports_led_control is True
    assert runtime.capabilities.supports_client_operations is True
    assert runtime.capabilities.supports_client_rate_limits is True
    assert runtime.capabilities.max_ssids == 4
    comps = runtime.device_profile.components_v2()
    assert comps["led"] == "1.0"
    assert comps["clientRateLimit"] == "1.0"
    assert comps["clientInform"] == "2.0"

    body = runtime.inform.build(need_reply=False, uptime=10)
    assert body["deviceInfo"]["upTime"] == "0 days 00:05:21"
    assert body["deviceInfo"]["memUti"] == 42
    assert body["lanInfo"]["rate"] == "2500"
    assert body["uplinkPortStatus"][0]["speed"] == 2500
    assert body["wSettings_2G"]["ch"] == "5"
    assert body["clients"][0]["txR"] == 144400
    assert body["clients"][0]["rxR"] == 72200

    # Combined platform (wlans) + command (led) SET_REQUEST executes led EXACTLY once
    calls.clear()
    combined = parse_config_body(
        {
            "ssid_2G": {"radioId": 0, "ssid": [{"id": 99, "ssidName": "ExampleNet", "vlanId": 0, "securityMode": 3, "pskKey": "x"}]},
            "led": {"enable": "off"},
        }
    )
    res = runtime.configuration.execute(combined)
    assert res.applied is True
    assert res.changed is True
    assert calls.count("/usr/sbin/norvi-ap-ctl led off") == 1
