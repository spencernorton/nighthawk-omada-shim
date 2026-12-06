import json

import pytest

from open_omada_device_agent.ap_config import parse_config_body
from open_omada_device_agent.domain import RadioBand
from open_omada_device_agent.openwrt import CommandResult, OpenWrtUciAdapter
from open_omada_device_agent.platform_capabilities import PlatformCapabilities


class NetifdRunner:
    def __init__(self, devices):
        self.devices = devices
        self.probes = []
        self.writes = []

    def run(self, args, *, input_text=None):
        if args[0] != "ubus":
            self.writes.append((args, input_text))
            return CommandResult(0)
        assert list(args[:-1]) == ["ubus", "-t", "3", "call", "network.device", "status"]
        name = json.loads(args[-1])["name"]
        self.probes.append(name)
        state = self.devices.get(name)
        if isinstance(state, CommandResult):
            return state
        if state is None:
            # netifd returns INVALID_ARGUMENT for status on an unknown device.
            return CommandResult(254)
        return CommandResult(0, json.dumps(state))


def apply(runner, vids, max_ssids=8):
    entries = [{"index": n, "ssidName": f"test{n}", "vlanId": vid} for n, vid in enumerate(vids, start=1)]
    update = parse_config_body({"ssid_2G": {"radioId": 0, "ssid": entries}})
    caps = PlatformCapabilities(platform="openwrt", radio_bands=(RadioBand.TWO_G,), max_ssids=max_ssids,
                                supports_wlan_config=True, supports_ssid_vlan=True)
    return OpenWrtUciAdapter(runner).reconcile(update, caps)


FLAT = {"type": "bridge", "bridge-attributes": {"vlan_filtering": False}, "bridge-members": ["lan1"]}
PREPARED = {"type": "bridge", "bridge-attributes": {"vlan_filtering": True}, "bridge-vlans": [{"id": 37}]}


@pytest.mark.parametrize("target", [None, {"type": "VLAN"}, {"type": "8021q", "vid": 37, "parent": "br-lan"}])
def test_flat_implicit_vlan_rejects_entire_request_before_writes(target):
    runner = NetifdRunner({"br-lan": FLAT, "br-lan.37": target})
    result = apply(runner, [0, 37, 37])
    assert not result.applied and not result.changed
    assert "br-lan.37" in result.error
    assert runner.probes == ["br-lan.37", "br-lan"]
    assert not runner.writes


@pytest.mark.parametrize("devices", [
    {"br-lan": PREPARED},
    {"br-lan": {**PREPARED, "bridge-vlans": [{"id": 213}]}},  # VLAN may be local to the AP.
    {"br-lan": FLAT, "br-lan.37": {"type": "bridge", "up": False}},
    {"br-lan.37": {"type": "bridge", "up": True}},
    {"br-lan": FLAT, "br-lan.37": {"type": "8021q", "vid": 37, "parent": "other-bridge"}, "other-bridge": PREPARED},
])
def test_prepared_or_independently_defined_target_remains_supported(devices):
    runner = NetifdRunner(devices)
    result = apply(runner, [0, 37, 37])
    assert result.applied and result.changed
    assert len(set(runner.probes)) == len(runner.probes)
    assert [cmd for cmd, _ in runner.writes] == [["uci", "-q", "batch"], ["wifi", "reload"]]
    assert "br-lan.37" in runner.writes[0][1]


@pytest.mark.parametrize(("filtering", "table"), [(True, []), (False, [{"id": 37}])])
def test_both_filtering_and_netifd_vlan_hotplug_are_required(filtering, table):
    bridge = {"type": "bridge", "bridge-attributes": {"vlan_filtering": filtering}, "bridge-vlans": table}
    runner = NetifdRunner({"br-lan": bridge})
    result = apply(runner, [0, 37])
    assert not result.applied and not result.changed and "br-lan.37" in result.error
    assert not runner.writes


def test_each_requested_vlan_is_checked_before_modifying_a_mixed_configuration():
    runner = NetifdRunner({"br-lan": FLAT, "br-lan.37": {"type": "bridge"}})
    result = apply(runner, [0, 37, 213])
    assert not result.applied and not result.changed and "br-lan.213" in result.error
    assert runner.probes == ["br-lan.37", "br-lan.213", "br-lan"]
    assert not runner.writes


@pytest.mark.parametrize("status", [CommandResult(249, stderr="sensitive diagnostic"),
                                    CommandResult(0, "[]"), CommandResult(0, "malformed"),
                                    {"type": "bridge", "bridge-attributes": None}])
def test_failed_status_does_not_write_or_echo_command_output(status):
    runner = NetifdRunner({"br-lan": status})
    result = apply(runner, [37])
    assert not result.applied and not result.changed
    assert result.error == "cannot read netifd device status to check SSID VLAN mapping"
    assert not runner.writes


def test_untagged_or_capacity_omitted_vlan_does_not_probe_devices():
    runner = NetifdRunner({})
    result = apply(runner, [0, 37], max_ssids=1)
    assert result.applied and result.changed
    assert not runner.probes


def test_explicit_dot1q_requires_a_readable_parent_and_uses_its_actual_filtering():
    for parent in (None, "plain-parent"):
        runner = NetifdRunner({
            "br-lan": PREPARED,
            "br-lan.37": {"type": "8021q", "vid": 37, "parent": parent},
            "plain-parent": FLAT,
        })
        result = apply(runner, [37])
        assert not result.applied and not result.changed and not runner.writes


def test_8021q_over_plain_ethernet_cannot_add_wireless_members():
    runner = NetifdRunner({"br-lan.37": {"type": "8021q", "vid": 37, "parent": "eth0"}, "eth0": {"type": "Network device"}})
    result = apply(runner, [37])
    assert not result.applied and not result.changed and not runner.writes


@pytest.mark.parametrize("actual_vid", [213, None, True])
def test_explicit_dot1q_must_report_the_requested_numeric_vid(actual_vid):
    runner = NetifdRunner({"br-lan.37": {"type": "8021q", "vid": actual_vid, "parent": "prepared"}})
    result = apply(runner, [37])
    assert not result.applied and not result.changed
    assert "requested VID" in result.error and not runner.writes


@pytest.mark.parametrize("kind", ["Network device", "8021ad"])
def test_non_hotplug_target_cannot_accept_a_wireless_member(kind):
    runner = NetifdRunner({"br-lan.37": {"type": kind}, "br-lan": PREPARED})
    result = apply(runner, [37])
    assert not result.applied and not result.changed and not runner.writes
