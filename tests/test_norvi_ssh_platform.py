from __future__ import annotations

import hashlib
from typing import Any

from open_omada_device_agent.adapters.inbound.ecsp.mappers.configuration import parse_config_body
from open_omada_device_agent.adapters.outbound.norvi_ssh.client import NorviSshError, NorviSshUnsupportedCommandError
from open_omada_device_agent.adapters.outbound.norvi_ssh.platform import (
    NorviSshCommandPort,
    NorviSshPlatformPort,
    norvi_ssh_capabilities,
)
from open_omada_device_agent.adapters.outbound.norvi_ssh.telemetry import NorviTelemetryCache


class _FakeNorviClient:
    def __init__(
        self,
        *,
        snap: dict[str, Any] | None = None,
        config_lines: list[str] | None = None,
        config_show_error: Exception | None = None,
        config_show_raw: dict[str, Any] | None = None,
        apply_error: Exception | None = None,
    ) -> None:
        self.snap = snap or {
            "radios": [
                {"ifname": "wl0", "band": "2.4G", "channel": 1, "width_mhz": 20},
                {"ifname": "wl1", "band": "5G", "channel": 100, "width_mhz": 160},
                {"ifname": "wl2", "band": "6G", "channel": 69, "width_mhz": 320},
            ],
            "vaps": [
                {"ifname": "wl0", "band": "2.4G", "is_primary": True, "ssid": "ExampleNet"},
                {"ifname": "wl1", "band": "5G", "is_primary": True, "ssid": "ExampleNet"},
                {"ifname": "wl2", "band": "6G", "is_primary": True, "ssid": "ExampleNet"},
            ],
            "control_state": {
                "rate_limits": {"clients": [{"mac": "02:00:00:00:00:66", "down_kbps": 5000, "up_kbps": 2000}]}
            },
        }
        self.config_lines = list(config_lines or [])
        self.config_show_error = config_show_error
        self.config_show_raw = config_show_raw
        self.apply_error = apply_error
        self.calls: list[tuple[str, Any]] = []

    def telemetry(self) -> dict[str, Any]:
        return self.snap

    def config_show(self) -> dict[str, Any]:
        if self.config_show_error is not None:
            raise self.config_show_error
        if self.config_show_raw is not None:
            return self.config_show_raw
        return {"ok": True, "exists": bool(self.config_lines), "lines": list(self.config_lines)}

    def config_validate(self, text: str) -> dict[str, Any]:
        self.calls.append(("config_validate", text))
        return {"ok": True}

    def psk_set(self, key_name: str, secret: str) -> dict[str, Any]:
        self.calls.append(("psk_set", key_name, secret))
        return {"ok": True, "path": f"/data/norvi/keys/{key_name}"}

    def psk_del(self, key_name: str) -> dict[str, Any]:
        self.calls.append(("psk_del", key_name))
        return {"ok": True}

    def config_apply(self, text: str) -> dict[str, Any]:
        self.calls.append(("config_apply", text))
        if self.apply_error is not None:
            raise self.apply_error
        self.config_lines = text.splitlines()
        return {"ok": True}

    def led(self, mode: str, *, persist: bool = False) -> dict[str, Any]:
        self.calls.append(("led", mode, persist))
        return {"ok": True}

    def kick(self, mac: str) -> dict[str, Any]:
        self.calls.append(("kick", mac))
        return {"ok": True}

    def block(self, mac: str, *, persist: bool = False) -> dict[str, Any]:
        self.calls.append(("block", mac, persist))
        return {"ok": True}

    def unblock(self, mac: str) -> dict[str, Any]:
        self.calls.append(("unblock", mac))
        return {"ok": True}

    def ratelimit_client(self, mac: str, down: int, up: int, *, persist: bool = False) -> dict[str, Any]:
        self.calls.append(("ratelimit_client", mac, down, up, persist))
        return {"ok": True}

    def ratelimit_client_clear(self, mac: str) -> dict[str, Any]:
        self.calls.append(("ratelimit_client_clear", mac))
        return {"ok": True}


def test_matching_primary_untagged_ssid_is_clean_noop_and_tracks_id() -> None:
    client = _FakeNorviClient()
    cache = NorviTelemetryCache(client, ttl_s=10.0)
    ssid_ids: dict[tuple[str, str], int] = {}
    port = NorviSshPlatformPort(
        client,
        cache,
        ssid_ids=ssid_ids,
        primary_psk_sha256=hashlib.sha256(b"primary-psk").hexdigest(),
    )

    update = parse_config_body(
        {
            "wirelessBasic_2G": {"radioId": 0, "radioEnable": True, "channel": 0, "chanWidth": 0, "txPower": 0},
            "wirelessBasic_5G": {"radioId": 1, "radioEnable": True, "channel": 100, "chanWidth": 7, "txPower": 0},
            "ssid_2G": {"radioId": 0, "ssid": [{"id": 43925823, "ssidName": "ExampleNet", "vlanId": 0, "securityMode": 3, "pskKey": "primary-psk"}]},
            "ssid_5G": {"radioId": 1, "ssid": [{"id": 43925823, "ssidName": "ExampleNet", "vlanId": 0, "securityMode": 3, "pskKey": "primary-psk"}]},
        }
    )

    res = port.reconcile(update, norvi_ssh_capabilities())
    assert res.applied is True
    assert res.changed is False
    assert client.calls == []
    assert ssid_ids == {("2.4G", "ExampleNet"): 43925823, ("5G", "ExampleNet"): 43925823}


def test_secondary_vlan_ssids_use_generation_keys_preserve_local_lines_and_retire_old_keys() -> None:
    client = _FakeNorviClient(
        config_lines=[
            "ENABLED=1",
            "UPLINK_IF=eth0",
            "VLAN|30",
            "VAP|wl0|1|30|wpa2|0|0|ExampleNet IoT|/data/norvi/keys/omada_wl0_s1_oldgen0001",
            "LANPORT|eth4.0|30",
            "ROAM_PEER|*|02:00:01:00:00:0b|ap2|/data/norvi/keys/ft.key",
        ]
    )
    cache = NorviTelemetryCache(client, ttl_s=10.0)
    ssid_ids: dict[tuple[str, str], int] = {("2.4G", "StaleSSID"): 999}
    port = NorviSshPlatformPort(
        client,
        cache,
        ssid_ids=ssid_ids,
        primary_psk_sha256=hashlib.sha256(b"primary-key").hexdigest(),
    )

    update = parse_config_body(
        {
            "ssid_2G": {
                "radioId": 0,
                "ssid": [
                    {"id": 1, "ssidName": "ExampleNet", "vlanId": 0, "securityMode": 3, "pskKey": "primary-key"},
                    {"id": 2, "ssidName": "ExampleNet IoT", "vlanId": 30, "securityMode": 3, "pskVer": 3, "pskKey": "examplepassphrase", "fastTransition": {"enable11r": True}},
                    {"id": 3, "ssidName": "ExampleNet Guest", "vlanId": 40, "securityMode": 3, "pskVer": 3, "pskKey": "guest-secret-1234", "ssidIsolation": True},
                ],
            },
            "ssid_6G": {
                "radioId": 3,
                "ssid": [
                    {"id": 1, "ssidName": "ExampleNet", "vlanId": 0, "securityMode": 3, "pskKey": "primary-key"},
                    {"id": 2, "ssidName": "ExampleNet IoT", "vlanId": 30, "securityMode": 3, "pskVer": 4, "pmfMode": 2, "pskKey": "examplepassphrase"},
                ],
            },
        }
    )

    res = port.reconcile(update, norvi_ssh_capabilities())
    assert res.applied is True
    assert res.changed is True

    psk_calls = [c for c in client.calls if c[0] == "psk_set"]
    assert len(psk_calls) == 3
    assert all(c[1] != "omada_wl0_s1_oldgen0001" for c in psk_calls)
    assert any(c[0] == "config_validate" for c in client.calls)
    apply_calls = [c for c in client.calls if c[0] == "config_apply"]
    assert len(apply_calls) == 1
    cfg = apply_calls[0][1]
    assert "ENABLED=1\n" in cfg
    assert "VLAN|30\n" in cfg and "VLAN|40\n" in cfg
    assert "VAP|wl0|1|30|wpa2|0|0|ExampleNet IoT|/data/norvi/keys/omada_wl0_s1_" in cfg
    assert "VAP|wl0|2|40|wpa2|1|0|ExampleNet Guest|/data/norvi/keys/omada_wl0_s2_" in cfg
    assert "VAP|wl2|1|30|wpa3|0|0|ExampleNet IoT|/data/norvi/keys/omada_wl2_s1_" in cfg
    assert "ROAM|wl0.1|1|1|1|" in cfg
    assert "LANPORT|eth4.0|30" in cfg
    assert "ROAM_PEER|*|02:00:01:00:00:0b|ap2|/data/norvi/keys/ft.key" in cfg
    # Obsolete managed key retired AFTER apply; stale ssid_id purged
    assert ("psk_del", "omada_wl0_s1_oldgen0001") in client.calls
    assert ("2.4G", "StaleSSID") not in ssid_ids
    assert ssid_ids[("2.4G", "ExampleNet IoT")] == 2


def test_config_show_failure_fails_closed_without_erasing_local_config() -> None:
    client = _FakeNorviClient(config_show_error=NorviSshError("norvi-ap-ctl config-show failed (rc=255)"))
    port = NorviSshPlatformPort(client, NorviTelemetryCache(client, ttl_s=10.0), primary_psk_sha256=hashlib.sha256(b"primary-key").hexdigest())
    update = parse_config_body(
        {
            "ssid_2G": {
                "radioId": 0,
                "ssid": [
                    {"id": 1, "ssidName": "ExampleNet", "vlanId": 0, "securityMode": 3, "pskKey": "primary-key"},
                    {"id": 2, "ssidName": "IoT", "vlanId": 30, "securityMode": 3, "pskKey": "iot-pass-1234"},
                ],
            }
        }
    )
    res = port.reconcile(update, norvi_ssh_capabilities())
    assert res.applied is False
    assert res.changed is False
    assert client.calls == []

    # Malformed config-show lacking lines also fails closed
    client2 = _FakeNorviClient(config_show_raw={"ok": True, "exists": True})
    port2 = NorviSshPlatformPort(client2, NorviTelemetryCache(client2, ttl_s=10.0), primary_psk_sha256=hashlib.sha256(b"primary-key").hexdigest())
    assert port2.reconcile(update, norvi_ssh_capabilities()).applied is False
    assert client2.calls == []


def test_failed_apply_rolls_back_newly_staged_keys_and_preserves_live_keys_and_ssid_ids() -> None:
    client = _FakeNorviClient(
        config_lines=[
            "ENABLED=1",
            "VAP|wl0|1|30|wpa2|0|0|IoT|/data/norvi/keys/omada_wl0_s1_live00001",
        ],
        apply_error=NorviSshError("norvi-ap-ctl config-apply on 192.0.2.11 rejected (stage=apply)"),
    )
    ssid_ids: dict[tuple[str, str], int] = {("2.4G", "ExampleNet"): 10}
    port = NorviSshPlatformPort(client, NorviTelemetryCache(client, ttl_s=10.0), ssid_ids=ssid_ids, primary_psk_sha256=hashlib.sha256(b"primary-key").hexdigest())

    update = parse_config_body(
        {
            "ssid_2G": {
                "radioId": 0,
                "ssid": [
                    {"id": 10, "ssidName": "ExampleNet", "vlanId": 0, "securityMode": 3, "pskKey": "primary-key"},
                    {"id": 20, "ssidName": "IoT", "vlanId": 30, "securityMode": 3, "pskKey": "new-iot-secret"},
                ],
            }
        }
    )
    res = port.reconcile(update, norvi_ssh_capabilities())
    assert res.applied is False
    assert res.changed is False
    staged = [c[1] for c in client.calls if c[0] == "psk_set"]
    deleted = [c[1] for c in client.calls if c[0] == "psk_del"]
    assert len(staged) == 1
    assert staged[0] != "omada_wl0_s1_live00001"
    assert deleted == staged  # rolled back staged key only; live key untouched!
    assert ("2.4G", "IoT") not in ssid_ids


def test_radio_validation_failure_blocks_wlan_staging_and_mutation() -> None:
    client = _FakeNorviClient()
    port = NorviSshPlatformPort(client, NorviTelemetryCache(client, ttl_s=10.0))
    update = parse_config_body(
        {
            "wirelessBasic_5G": {"radioId": 1, "channel": 36},
            "ssid_2G": {
                "radioId": 0,
                "ssid": [
                    {"id": 1, "ssidName": "ExampleNet", "vlanId": 0, "securityMode": 3, "pskKey": "primary-key"},
                    {"id": 2, "ssidName": "IoT", "vlanId": 30, "securityMode": 3, "pskKey": "iot-pass-1234"},
                ],
            },
        }
    )
    res = port.reconcile(update, norvi_ssh_capabilities())
    assert res.applied is False
    assert res.changed is False
    assert client.calls == []


def test_primary_security_mismatches_and_untagged_secondary_rejected() -> None:
    client = _FakeNorviClient()
    expected_hash = hashlib.sha256(b"real-primary-psk").hexdigest()
    ssid_ids: dict[tuple[str, str], int] = {}
    port = NorviSshPlatformPort(
        client,
        NorviTelemetryCache(client, ttl_s=10.0),
        ssid_ids=ssid_ids,
        primary_psk_sha256=expected_hash,
    )
    caps = norvi_ssh_capabilities()

    # Open mode on primary rejected
    bad_open = parse_config_body(
        {"ssid_2G": {"radioId": 0, "ssid": [{"id": 1, "ssidName": "ExampleNet", "vlanId": 0, "securityMode": 0}]}}
    )
    assert port.reconcile(bad_open, caps).applied is False

    # Wrong PSK hash on primary rejected
    bad_psk = parse_config_body(
        {"ssid_2G": {"radioId": 0, "ssid": [{"id": 1, "ssidName": "ExampleNet", "vlanId": 0, "securityMode": 3, "pskKey": "wrong-psk"}]}}
    )
    assert port.reconcile(bad_psk, caps).applied is False

    # Untagged non-primary and explicit VLAN 1 rejected
    bad_untagged = parse_config_body(
        {"ssid_2G": {"radioId": 0, "ssid": [{"ssidName": "OtherUntagged", "vlanId": 0, "securityMode": 3, "pskKey": "abcdefgh"}]}}
    )
    assert port.reconcile(bad_untagged, caps).applied is False

    bad_vlan1 = parse_config_body(
        {"ssid_2G": {"radioId": 0, "ssid": [{"ssidName": "ExampleNet", "vlanId": 1, "securityMode": 3, "pskKey": "abcdefgh"}]}}
    )
    assert port.reconcile(bad_vlan1, caps).applied is False
    assert ssid_ids == {}
    assert client.calls == []


def test_led_client_operations_and_rate_limits_reconcile_via_norvi_ap_ctl() -> None:
    client = _FakeNorviClient()
    cmd_port = NorviSshCommandPort(NorviSshPlatformPort(client, NorviTelemetryCache(client, ttl_s=10.0)))
    caps = norvi_ssh_capabilities()

    update = parse_config_body(
        {
            "led": {"enable": "off", "locate": False},
            "clientOperation": [
                {"clientMac": "AA-BB-CC-DD-EE-01", "operation": 2, "wireless": True},
                {"clientMac": "AA-BB-CC-DD-EE-02", "operation": 0, "wireless": True},
                {"clientMac": "AA-BB-CC-DD-EE-03", "operation": 1, "wireless": True},
            ],
            "clientRateConfig": {
                "action": 1,
                "clientRateLimit": [{"mac": "AA-BB-CC-DD-EE-09", "down": 10000, "up": 5000}],
            },
        }
    )

    res = cmd_port.reconcile(update, caps)
    assert res.applied is True
    assert res.changed is True
    assert ("led", "off", False) in client.calls
    assert ("kick", "aa:bb:cc:dd:ee:01") in client.calls
    assert ("block", "aa:bb:cc:dd:ee:02", False) in client.calls
    assert ("unblock", "aa:bb:cc:dd:ee:03") in client.calls
    assert ("ratelimit_client_clear", "02:00:00:00:00:66") in client.calls
    assert ("ratelimit_client", "aa:bb:cc:dd:ee:09", 10000, 5000, False) in client.calls


def test_unverified_primary_psk_fails_closed_without_configured_sha256() -> None:
    client = _FakeNorviClient()
    port = NorviSshPlatformPort(client, NorviTelemetryCache(client, ttl_s=10.0))
    update = parse_config_body(
        {"ssid_2G": {"radioId": 0, "ssid": [{"id": 1, "ssidName": "ExampleNet", "vlanId": 0, "securityMode": 3, "pskKey": "arbitrary-new-psk"}]}}
    )
    res = port.reconcile(update, norvi_ssh_capabilities())
    assert res.applied is False
    assert "OMADA_NORVI_PRIMARY_PSK_SHA256" in res.error
    assert client.calls == []


def test_ambiguous_config_apply_timeout_does_not_delete_newly_active_keys() -> None:
    class _AmbiguousApplyClient(_FakeNorviClient):
        def config_apply(self, text: str) -> dict[str, Any]:
            # Simulate remote apply succeeding before the SSH reply timed out.
            self.calls.append(("config_apply", text))
            self.config_lines = text.splitlines()
            raise NorviSshError("norvi-ssh command timed out after 45.0s")

    client = _AmbiguousApplyClient(
        config_lines=["ENABLED=0"],
    )
    port = NorviSshPlatformPort(
        client,
        NorviTelemetryCache(client, ttl_s=10.0),
        primary_psk_sha256=hashlib.sha256(b"primary-key").hexdigest(),
    )
    update = parse_config_body(
        {
            "ssid_2G": {
                "radioId": 0,
                "ssid": [
                    {"id": 1, "ssidName": "ExampleNet", "vlanId": 0, "securityMode": 3, "pskKey": "primary-key"},
                    {"id": 2, "ssidName": "IoT", "vlanId": 30, "securityMode": 3, "pskKey": "iot-secret"},
                ],
            }
        }
    )
    res = port.reconcile(update, norvi_ssh_capabilities())
    assert res.applied is False
    assert [c for c in client.calls if c[0] == "psk_del"] == []


def test_ambiguous_psk_set_timeout_still_attempts_cleanup() -> None:
    class _AmbiguousPskClient(_FakeNorviClient):
        def psk_set(self, key_name: str, secret: str) -> dict[str, Any]:
            self.calls.append(("psk_set", key_name, secret))
            raise NorviSshError("norvi-ssh command timed out after 45.0s")

    client = _AmbiguousPskClient(config_lines=["ENABLED=0"])
    port = NorviSshPlatformPort(
        client,
        NorviTelemetryCache(client, ttl_s=10.0),
        primary_psk_sha256=hashlib.sha256(b"primary-key").hexdigest(),
    )
    update = parse_config_body(
        {
            "ssid_2G": {
                "radioId": 0,
                "ssid": [
                    {"id": 1, "ssidName": "ExampleNet", "vlanId": 0, "securityMode": 3, "pskKey": "primary-key"},
                    {"id": 2, "ssidName": "IoT", "vlanId": 30, "securityMode": 3, "pskKey": "iot-secret"},
                ],
            }
        }
    )
    res = port.reconcile(update, norvi_ssh_capabilities())
    assert res.applied is False
    staged = [c[1] for c in client.calls if c[0] == "psk_set"]
    deleted = [c[1] for c in client.calls if c[0] == "psk_del"]
    assert staged and deleted == staged


def test_omada63_full_initial_set_request_reconciles_cleanly_as_readonly_noop() -> None:
    snap = {
        "radios": [
            {"ifname": "wl0", "band": "2.4G", "channel": 1, "width_mhz": 20, "txpower_dbm": 26.5},
            {"ifname": "wl1", "band": "5G", "channel": 100, "width_mhz": 160, "txpower_dbm": 25.5},
            {"ifname": "wl2", "band": "6G", "channel": 69, "width_mhz": 320, "txpower_dbm": 24.5},
        ],
        "vaps": [
            {"ifname": "wl0", "band": "2.4G", "is_primary": True, "ssid": "ExampleNet"},
            {"ifname": "wl1", "band": "5G", "is_primary": True, "ssid": "ExampleNet"},
            {"ifname": "wl2", "band": "6G", "is_primary": True, "ssid": "ExampleNet"},
        ],
        "control_state": {
            "leds": {"mode": "normal"},
            "vlan_ap_enabled": False,
        },
    }
    client = _FakeNorviClient(
        snap=snap,
        config_show_error=NorviSshUnsupportedCommandError("norvi-ap-ctl config-show on 192.0.2.10 failed (rc=127)"),
    )
    cache = NorviTelemetryCache(client, ttl_s=10.0)
    ssid_ids: dict[tuple[str, str], int] = {}
    platform = NorviSshPlatformPort(
        client,
        cache,
        ssid_ids=ssid_ids,
        primary_psk_sha256=hashlib.sha256(b"primary-psk").hexdigest(),
    )
    cmd_port = NorviSshCommandPort(platform)
    caps = norvi_ssh_capabilities()

    update = parse_config_body(
        {
            "sequenceId": 14,
            "configVersion": 10,
            "wirelessBasic_2G": {"radioId": 0, "radioEnable": True, "channel": 0, "chanWidth": 4, "txPower": 25, "wirelessMode": -2},
            "wirelessBasic_5G": {"radioId": 1, "radioEnable": True, "channel": 0, "chanWidth": 6, "txPower": 25, "wirelessMode": -2},
            "wirelessBasic_6G": {"radioId": 3, "radioEnable": True, "channel": 0, "chanWidth": 8, "txPower": 23, "wirelessMode": -2},
            "ssid_2G": {"radioId": 0, "ssid": [{"id": 43925823, "ssidName": "ExampleNet", "vlanId": 0, "securityMode": 3, "pskVer": 4, "pskCipher": 3, "pmfMode": 2, "pskKey": "primary-psk", "fastTransition": {"enable11r": False}}]},
            "ssid_5G": {"radioId": 1, "ssid": [{"id": 43925823, "ssidName": "ExampleNet", "vlanId": 0, "securityMode": 3, "pskVer": 4, "pskCipher": 3, "pmfMode": 2, "pskKey": "primary-psk", "fastTransition": {"enable11r": False}}]},
            "ssid_6G": {"radioId": 3, "ssid": [{"id": 43925823, "ssidName": "ExampleNet", "vlanId": 0, "securityMode": 3, "pskVer": 4, "pskCipher": 3, "pmfMode": 2, "pskKey": "primary-psk", "fastTransition": {"enable11r": False}}]},
            "managementVlan": {"managementVlanEnable": "off"},
            "led": {"enable": "on"},
            "portalFreePolicyConfig": {"portalFreePolicy": [], "urlPortalFreePolicy": [{"host": "example.com"}]},
            "mdns": {"mdnsNum": 0, "rule": []},
            "ipGroup": {},
            "ipPortGroup": {},
            "ipv6Group": {},
            "lanSetting": {},
            "lldp": {},
            "logSetting": {},
            "macFilterGlobal": {},
            "macFilterList": {},
            "schedulerAssoc": {},
            "schedulerGlobal": {},
            "snmp": {},
            "ssh": {},
            "wirelessAdv_2G": {},
            "wirelessAdv_5G": {},
            "wirelessAdv_6G": {},
        }
    )

    assert update.unhandled_keys == ()
    assert "mdns" in update.passive_keys

    plat_res = platform.reconcile(update, caps)
    assert plat_res.applied is True
    assert plat_res.changed is False

    # Runtime LED update runs cleanly without --persist by default (compatible with --role=ops)
    cmd_res = cmd_port.reconcile(update, caps)
    assert cmd_res.applied is True
    assert cmd_res.changed is True
    assert client.calls == [("led", "on", False)]
    assert ssid_ids == {
        ("2.4G", "ExampleNet"): 43925823,
        ("5G", "ExampleNet"): 43925823,
        ("6G", "ExampleNet"): 43925823,
    }


def test_radio_validation_rejects_custom_tx_power_wrong_width_and_explicit_mode() -> None:
    client = _FakeNorviClient()
    port = NorviSshPlatformPort(client, NorviTelemetryCache(client, ttl_s=10.0))
    caps = norvi_ssh_capabilities()

    # Custom reduced TX power still rejected
    bad_txp = parse_config_body({"wirelessBasic_2G": {"radioId": 0, "txPower": 12}})
    res_txp = port.reconcile(bad_txp, caps)
    assert res_txp.applied is False
    assert "txPower=12" in res_txp.error

    # Wrong band auto width code (2.4G auto=4 sent on 5G) rejected
    bad_w = parse_config_body({"wirelessBasic_5G": {"radioId": 1, "chanWidth": 4}})
    res_w = port.reconcile(bad_w, caps)
    assert res_w.applied is False
    assert "chanWidth=4" in res_w.error

    # Fixed width mismatch (80MHz=5 on live 160MHz 5G radio) rejected
    bad_fixed = parse_config_body({"wirelessBasic_5G": {"radioId": 1, "chanWidth": 5}})
    assert port.reconcile(bad_fixed, caps).applied is False

    # Fixed width match (20MHz=2 on 2.4G, 320MHz=10 on 6G) accepted
    ok_fixed = parse_config_body(
        {
            "wirelessBasic_2G": {"radioId": 0, "chanWidth": 2},
            "wirelessBasic_6G": {"radioId": 3, "chanWidth": 10},
        }
    )
    assert port.reconcile(ok_fixed, caps).applied is True

    # Explicit wirelessMode lock rejected
    bad_mode = parse_config_body({"wirelessBasic_2G": {"radioId": 0, "wirelessMode": 1}})
    assert port.reconcile(bad_mode, caps).applied is False


def test_config_show_failure_still_fails_closed_when_vlan_ap_enabled_or_unknown() -> None:
    # Even with no secondary SSID requested, if vlan_ap_enabled=True, config-show failure must fail closed.
    snap_enabled = {
        "radios": [{"ifname": "wl0", "band": "2.4G", "channel": 1, "width_mhz": 20}],
        "vaps": [{"ifname": "wl0", "band": "2.4G", "is_primary": True, "ssid": "ExampleNet"}],
        "control_state": {"vlan_ap_enabled": True},
    }
    client_en = _FakeNorviClient(
        snap=snap_enabled,
        config_show_error=NorviSshUnsupportedCommandError("norvi-ap-ctl config-show failed (rc=127)"),
    )
    port_en = NorviSshPlatformPort(
        client_en,
        NorviTelemetryCache(client_en, ttl_s=10.0),
        primary_psk_sha256=hashlib.sha256(b"primary-key").hexdigest(),
    )
    primary_only = parse_config_body(
        {"ssid_2G": {"radioId": 0, "ssid": [{"id": 1, "ssidName": "ExampleNet", "vlanId": 0, "securityMode": 3, "pskKey": "primary-key"}]}}
    )
    assert port_en.reconcile(primary_only, norvi_ssh_capabilities()).applied is False

    # Missing vlan_ap_enabled flag also fails closed.
    snap_unknown = {
        "radios": [{"ifname": "wl0", "band": "2.4G", "channel": 1, "width_mhz": 20}],
        "vaps": [{"ifname": "wl0", "band": "2.4G", "is_primary": True, "ssid": "ExampleNet"}],
        "control_state": {},
    }
    client_unk = _FakeNorviClient(
        snap=snap_unknown,
        config_show_error=NorviSshUnsupportedCommandError("norvi-ap-ctl config-show failed (rc=127)"),
    )
    port_unk = NorviSshPlatformPort(
        client_unk,
        NorviTelemetryCache(client_unk, ttl_s=10.0),
        primary_psk_sha256=hashlib.sha256(b"primary-key").hexdigest(),
    )
    assert port_unk.reconcile(primary_only, norvi_ssh_capabilities()).applied is False

    # Secondary VAP active in telemetry also fails closed.
    snap_sec_vap = {
        "radios": [{"ifname": "wl0", "band": "2.4G", "channel": 1, "width_mhz": 20}],
        "vaps": [
            {"ifname": "wl0", "band": "2.4G", "is_primary": True, "ssid": "ExampleNet"},
            {"ifname": "wl0.1", "band": "2.4G", "is_primary": False, "ssid": "IoT"},
        ],
        "control_state": {"vlan_ap_enabled": False},
    }
    client_sv = _FakeNorviClient(
        snap=snap_sec_vap,
        config_show_error=NorviSshUnsupportedCommandError("norvi-ap-ctl config-show failed (rc=127)"),
    )
    port_sv = NorviSshPlatformPort(
        client_sv,
        NorviTelemetryCache(client_sv, ttl_s=10.0),
        primary_psk_sha256=hashlib.sha256(b"primary-key").hexdigest(),
    )
    assert port_sv.reconcile(primary_only, norvi_ssh_capabilities()).applied is False


def test_non_127_config_show_error_fails_closed_even_when_primary_only_and_disabled() -> None:
    snap_disabled = {
        "radios": [{"ifname": "wl0", "band": "2.4G", "channel": 1, "width_mhz": 20}],
        "vaps": [{"ifname": "wl0", "band": "2.4G", "is_primary": True, "ssid": "ExampleNet"}],
        "control_state": {"vlan_ap_enabled": False},
    }
    client = _FakeNorviClient(
        snap=snap_disabled,
        config_show_error=NorviSshError("norvi-ap-ctl config-show failed (rc=255)"),
    )
    port = NorviSshPlatformPort(
        client,
        NorviTelemetryCache(client, ttl_s=10.0),
        primary_psk_sha256=hashlib.sha256(b"primary-key").hexdigest(),
    )
    primary_only = parse_config_body(
        {"ssid_2G": {"radioId": 0, "ssid": [{"id": 1, "ssidName": "ExampleNet", "vlanId": 0, "securityMode": 3, "pskKey": "primary-key"}]}}
    )
    assert port.reconcile(primary_only, norvi_ssh_capabilities()).applied is False


def test_radio_validation_accepts_exact_rounded_live_tx_power_and_rejects_mismatch() -> None:
    snap = {
        "radios": [{"ifname": "wl0", "band": "2.4G", "channel": 1, "width_mhz": 20, "txpower_dbm": 20.4}],
        "vaps": [{"ifname": "wl0", "band": "2.4G", "is_primary": True, "ssid": "ExampleNet"}],
    }
    client = _FakeNorviClient(snap=snap)
    port = NorviSshPlatformPort(client, NorviTelemetryCache(client, ttl_s=10.0))
    caps = norvi_ssh_capabilities()

    assert port.reconcile(parse_config_body({"wirelessBasic_2G": {"radioId": 0, "txPower": 20}}), caps).applied is True
    assert port.reconcile(parse_config_body({"wirelessBasic_2G": {"radioId": 0, "txPower": 19}}), caps).applied is False




def test_primary_only_reconcile_preserves_local_single_ssid_steer_vaps_untouched() -> None:
    snap = {
        "radios": [{"ifname": "wl0", "band": "2.4G", "channel": 1, "width_mhz": 20}],
        "vaps": [
            {"ifname": "wl0", "band": "2.4G", "is_primary": True, "ssid": "ExampleNet"},
            {"ifname": "wl0.1", "band": "2.4G", "is_primary": False, "ssid": "ExampleNet"},
        ],
        "control_state": {"vlan_ap_enabled": True},
    }
    client = _FakeNorviClient(
        snap=snap,
        config_lines=[
            "ENABLED=1",
            "UPLINK_IF=eth0",
            "GUARD_8021Q=1",
            "WATCH_INTERVAL=15",
            "STEER_POLICY=default-trusted",
            "VLAN|30",
            "STEER_VAP|wl0|1|30|wpa23|0|0|ExampleNet|/data/norvi/keys/ge.psk",
            "STEER_MAC|02:00:00:00:10:01|30",
            "LANPORT|eth4.0|30",
        ],
    )
    port = NorviSshPlatformPort(
        client,
        NorviTelemetryCache(client, ttl_s=10.0),
        primary_psk_sha256=hashlib.sha256(b"primary-key").hexdigest(),
    )
    update = parse_config_body(
        {
            "ssid_2G": {
                "radioId": 0,
                "ssid": [
                    {
                        "id": 43925823,
                        "ssidName": "ExampleNet",
                        "operation": 1,
                        "ssidBcast": True,
                        "ssidIsolation": False,
                        "securityMode": 3,
                        "pskKey": "primary-key",
                    }
                ],
            }
        }
    )

    res = port.reconcile(update, norvi_ssh_capabilities())

    assert res.applied is True
    assert res.changed is False
    assert [c for c in client.calls if c[0] == "config_apply"] == []


def test_secondary_vap_fails_closed_on_slot_collision_with_steer_vap() -> None:
    snap = {
        "radios": [{"ifname": "wl0", "band": "2.4G", "channel": 1, "width_mhz": 20}],
        "vaps": [{"ifname": "wl0", "band": "2.4G", "is_primary": True, "ssid": "ExampleNet"}],
        "control_state": {"vlan_ap_enabled": True},
    }
    client = _FakeNorviClient(
        snap=snap,
        config_lines=[
            "ENABLED=1",
            "STEER_POLICY=default-trusted",
            "VLAN|30",
            "STEER_VAP|wl0|1|30|wpa23|0|0|ExampleNet|/data/norvi/keys/ge.psk",
            "STEER_MAC|02:00:00:00:10:01|30",
        ],
    )
    port = NorviSshPlatformPort(
        client,
        NorviTelemetryCache(client, ttl_s=10.0),
        primary_psk_sha256=hashlib.sha256(b"primary-key").hexdigest(),
    )
    update = parse_config_body(
        {
            "ssid_2G": {
                "radioId": 0,
                "ssid": [
                    {
                        "id": 43925823,
                        "ssidName": "ExampleNet",
                        "operation": 1,
                        "ssidBcast": True,
                        "ssidIsolation": False,
                        "securityMode": 3,
                        "pskKey": "primary-key",
                    },
                    {
                        "id": 99,
                        "ssidName": "Guest",
                        "operation": 1,
                        "vlanId": 40,
                        "ssidBcast": True,
                        "ssidIsolation": True,
                        "securityMode": 3,
                        "pskKey": "guestpass1234",
                    },
                ],
            }
        }
    )

    res = port.reconcile(update, norvi_ssh_capabilities())

    assert res.applied is False
    assert "conflicts with AP-local STEER_VAP/GUEST_VAP on wl0.1" in res.error
    assert [c for c in client.calls if c[0] in ("config_apply", "psk_set")] == []


def test_removing_omada_vap_preserves_steer_policy_vaps_and_macs() -> None:
    snap = {
        "radios": [{"ifname": "wl0", "band": "2.4G", "channel": 1, "width_mhz": 20}],
        "vaps": [{"ifname": "wl0", "band": "2.4G", "is_primary": True, "ssid": "ExampleNet"}],
        "control_state": {"vlan_ap_enabled": True},
    }
    client = _FakeNorviClient(
        snap=snap,
        config_lines=[
            "ENABLED=1",
            "STEER_POLICY=default-trusted",
            "VLAN|30",
            "VLAN|40",
            "VAP|wl0|2|40|wpa2|1|0|OldGuest|/data/norvi/keys/omada_wl0_s2_abc_1234",
            "STEER_VAP|wl0|1|30|wpa23|0|0|ExampleNet|/data/norvi/keys/ge.psk",
            "STEER_MAC|02:00:00:00:10:01|30",
            "LANPORT|eth4.0|30",
        ],
    )
    port = NorviSshPlatformPort(
        client,
        NorviTelemetryCache(client, ttl_s=10.0),
        primary_psk_sha256=hashlib.sha256(b"primary-key").hexdigest(),
    )
    update = parse_config_body(
        {
            "ssid_2G": {
                "radioId": 0,
                "ssid": [
                    {
                        "id": 43925823,
                        "ssidName": "ExampleNet",
                        "operation": 1,
                        "ssidBcast": True,
                        "ssidIsolation": False,
                        "securityMode": 3,
                        "pskKey": "primary-key",
                    }
                ],
            }
        }
    )

    res = port.reconcile(update, norvi_ssh_capabilities())

    assert res.applied is True
    assert res.changed is True
    applies = [c[1] for c in client.calls if c[0] == "config_apply"]
    assert len(applies) == 1
    applied = applies[0]
    assert "ENABLED=1" in applied
    assert "STEER_POLICY=default-trusted" in applied
    assert "VLAN|30" in applied
    assert "VLAN|40" not in applied
    assert "STEER_VAP|wl0|1|30|wpa23|0|0|ExampleNet|/data/norvi/keys/ge.psk" in applied
    assert "STEER_MAC|02:00:00:00:10:01|30" in applied
    assert "LANPORT|eth4.0|30" in applied
    assert "OldGuest" not in applied


def test_primary_only_preserves_default_guest_policy_guest_vap_and_trusted_macs() -> None:
    snap = {
        "radios": [{"ifname": "wl0", "band": "2.4G", "channel": 1, "width_mhz": 20}],
        "vaps": [{"ifname": "wl0", "band": "2.4G", "is_primary": True, "ssid": "ExampleNet"}],
        "control_state": {"vlan_ap_enabled": True},
    }
    client = _FakeNorviClient(
        snap=snap,
        config_lines=[
            "ENABLED=1",
            "STEER_POLICY=default-guest",
            "VLAN|30",
            "VLAN|40",
            "STEER_VAP|wl0|1|30|wpa23|0|0|ExampleNet|/data/norvi/keys/ge.psk",
            "GUEST_VAP|wl0|2|40|wpa23|1|0|ExampleNet|/data/norvi/keys/ge.psk",
            "TRUSTED_MAC|02:00:00:00:20:01",
            "STEER_MAC|02:00:00:00:10:01|30",
        ],
    )
    port = NorviSshPlatformPort(
        client,
        NorviTelemetryCache(client, ttl_s=10.0),
        primary_psk_sha256=hashlib.sha256(b"primary-key").hexdigest(),
    )
    update = parse_config_body(
        {
            "ssid_2G": {
                "radioId": 0,
                "ssid": [
                    {
                        "id": 43925823,
                        "ssidName": "ExampleNet",
                        "operation": 1,
                        "ssidBcast": True,
                        "ssidIsolation": False,
                        "securityMode": 3,
                        "pskKey": "primary-key",
                    }
                ],
            }
        }
    )

    res = port.reconcile(update, norvi_ssh_capabilities())

    assert res.applied is True
    assert res.changed is False
    assert [c for c in client.calls if c[0] in ("config_apply", "psk_set")] == []


def test_secondary_ssid_refuses_slot_collision_with_guest_vap() -> None:
    snap = {
        "radios": [{"ifname": "wl0", "band": "2.4G", "channel": 1, "width_mhz": 20}],
        "vaps": [{"ifname": "wl0", "band": "2.4G", "is_primary": True, "ssid": "ExampleNet"}],
        "control_state": {"vlan_ap_enabled": True},
    }
    client = _FakeNorviClient(
        snap=snap,
        config_lines=[
            "ENABLED=1",
            "STEER_POLICY=default-guest",
            "VLAN|40",
            "GUEST_VAP|wl0|1|40|wpa23|1|0|ExampleNet|/data/norvi/keys/ge.psk",
            "TRUSTED_MAC|02:00:00:00:20:01",
        ],
    )
    port = NorviSshPlatformPort(
        client,
        NorviTelemetryCache(client, ttl_s=10.0),
        primary_psk_sha256=hashlib.sha256(b"primary-key").hexdigest(),
    )
    update = parse_config_body(
        {
            "ssid_2G": {
                "radioId": 0,
                "ssid": [
                    {
                        "id": 43925823,
                        "ssidName": "ExampleNet",
                        "operation": 1,
                        "ssidBcast": True,
                        "ssidIsolation": False,
                        "securityMode": 3,
                        "pskKey": "primary-key",
                    },
                    {
                        "id": 43925824,
                        "ssidName": "ExtraSSID",
                        "operation": 1,
                        "ssidBcast": True,
                        "ssidIsolation": True,
                        "securityMode": 3,
                        "vlanId": 50,
                        "pskKey": "extra-secret-key",
                    },
                ],
            }
        }
    )

    res = port.reconcile(update, norvi_ssh_capabilities())

    assert res.applied is False
    assert "conflicts with AP-local STEER_VAP/GUEST_VAP on wl0.1" in res.error
    assert [c for c in client.calls if c[0] in ("config_apply", "psk_set")] == []



def test_persist_commands_opt_in_passes_persist_true_for_admin_role() -> None:
    client = _FakeNorviClient()
    cmd_port = NorviSshCommandPort(
        NorviSshPlatformPort(client, NorviTelemetryCache(client, ttl_s=10.0), persist_commands=True)
    )
    update = parse_config_body(
        {
            "led": {"enable": "off", "locate": False},
            "clientOperation": [
                {"clientMac": "AA-BB-CC-DD-EE-02", "operation": 0, "wireless": True},
            ],
            "clientRateConfig": {
                "action": 1,
                "clientRateLimit": [{"mac": "AA-BB-CC-DD-EE-09", "down": 10000, "up": 5000}],
            },
        }
    )
    res = cmd_port.reconcile(update, norvi_ssh_capabilities())
    assert res.applied is True
    assert ("led", "off", True) in client.calls
    assert ("block", "aa:bb:cc:dd:ee:02", True) in client.calls
    assert ("ratelimit_client", "aa:bb:cc:dd:ee:09", 10000, 5000, True) in client.calls
