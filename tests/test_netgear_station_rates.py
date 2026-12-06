import json
from dataclasses import replace

import pytest

from open_omada_device_agent.adapters.outbound.netgear.station_rates import ObservedStationRates
from open_omada_device_agent.bootstrap import runtime
from open_omada_device_agent.bootstrap.settings import AgentSettings
from test_netgear_client_ownership import AP_TWO, AP_ONE, PHONE, Router, station


BSSID = "02:00:00:00:00:9c"
OTHER = "02:00:00:00:00:bc"


def sample(**updates):
    return dict(dict(mac=PHONE, bssid=BSSID, associated_at_ms=1000,
                     frequency_mhz=6295, inactive_ms=50, sampled_at_ms=100000,
                     rx={"since_ms": 70000, "kbps": 2268500},
                     tx={"since_ms": 70000, "kbps": 2401900}), **updates)


def write(path, row=None):
    document = {"version": 1, "radios": {}}
    if row is not None:
        document["station"] = row
    path.write_text(json.dumps(document))


def inform(mac=PHONE, rid=3, ssid="Home", channel="69"):
    return {"clients": [{"mac": mac, "rid": rid, "ssid": ssid}],
            "ssidStats_6G": [{"bssid": BSSID, "ssid": "Home"}],
            "wSettings_6G": {"ch": channel}}


def test_live_directions_age_independently_and_absent_second_receiver_preserves_values(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    write(a, sample(rx={"since_ms": 10000, "kbps": 2268500}))
    write(b)
    now = [100.0]
    enrich = ObservedStationRates([a, b], now=lambda: now[0])
    def run():
        body = inform()
        enrich(body)
        return {k:v for k,v in body["clients"][0].items() if k in ("rxR", "txR")}
    assert run() == {"rxR": 2401900, "txR": 2268500}
    now[0] += 1
    assert run() == {"rxR": 2401900}
    a.write_text("{bad")
    assert run() == {}
    write(a, sample())
    now[0] += 90
    assert run() == {}


@pytest.mark.parametrize("changes", [
    {"mac": OTHER}, {"bssid": OTHER}, {"frequency_mhz": 5500}, {"frequency_mhz": 6275},
    {"sampled_at_ms": 100001}, {"inactive_ms": 90001}, {"associated_at_ms": -1},
    {"tx": {"since_ms": True, "kbps": 200}, "rx": {"since_ms": 100001, "kbps": 100}},
    {"tx": {"since_ms": 70000, "kbps": 0}, "rx": {"since_ms": 70000, "kbps": 100.5}},
])
def test_mismatched_invalid_or_stale_supplement_is_omitted(tmp_path, changes):
    path = tmp_path / "receiver"
    write(path, sample(**changes))
    body = inform()
    ObservedStationRates([path], now=lambda: 100)(body)
    assert not {"rxR", "txR"} & body["clients"][0].keys()


def test_newer_roam_and_equal_time_disagreement_exclude_older_valid_data(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    write(a, sample())
    enrich = ObservedStationRates([a, b], now=lambda: 110)
    for newest in (sample(bssid=OTHER), sample(bssid=OTHER, sampled_at_ms=110000),
                   sample(associated_at_ms=105000, sampled_at_ms=110000, rx=None, tx=None)):
        write(b, newest)
        body = inform()
        enrich(body)
        assert not {"rxR", "txR"} & body["clients"][0].keys()
    # Disappearing new receiver must not bring back the older association.
    write(b)
    body = inform()
    enrich(body)
    assert not {"rxR", "txR"} & body["clients"][0].keys()
    enrich = ObservedStationRates([a, b], now=lambda: 110)
    write(b, sample(tx={"since_ms": 70000, "kbps": 123}))
    body = inform()
    enrich(body)
    assert body["clients"][0]["txR"] == 2268500
    assert "rxR" not in body["clients"][0]


def test_opt_in_needs_physical_identity_and_a_receiver():
    settings = replace(AgentSettings.from_environment(), controller_host="example",
                       netgear_station_phy=True, netgear_physical_mac=None)
    with pytest.raises(RuntimeError, match="requires a physical AP MAC"):
        settings.validate()
    with pytest.raises(RuntimeError, match="receiver file"):
        replace(settings, netgear_physical_mac=AP_ONE).validate()


def test_runtime_projects_only_measured_rates_for_owned_station_and_expires(tmp_path, monkeypatch):
    import time
    from open_omada_device_agent.adapters.outbound.netgear.soap import BandState

    class HomeRouter(Router):
        def band_state(self, band):
            return BandState(band, "Home", True, True, "69" if band == "6G" else "1", "", "",
                             BSSID if band == "6G" else AP_ONE)

    other = "da:00:00:00:00:02"
    router = HomeRouter([replace(station(band="6G", ssid="Home"), link_rate_mbps=2345),
                         replace(station(other, band="6G", ssid="Home"), link_rate_mbps=866)])
    path = tmp_path / "receiver"
    now = int(time.time()*1000)
    measured = sample(associated_at_ms=now-600000, sampled_at_ms=now-100,
                      rx={"since_ms": now-30100, "kbps": 2268500},
                      tx={"since_ms": now-30100, "kbps": 2401900})
    write(path, measured)
    settings = replace(AgentSettings.from_environment(), controller_host="example", device_ip="192.0.2.1",
                       netgear_station_phy=True, netgear_physical_mac=AP_ONE, netgear_beacon_file=path,
                       netgear_client_ttl=0, netgear_stale_ttl=0, netgear_host="router", model="EAP783",
                       netgear_password="test", southbound="netgear")
    monkeypatch.setattr(runtime, "NetgearSoapClient", lambda *_args: router)
    agent = runtime.build_runtime(settings)
    def rows():
        return {r["mac"]: {k: r[k] for k in ("rxR", "txR") if k in r}
                for r in agent.inform.build(need_reply=True, uptime=3).get("clients", [])}

    phone = PHONE.upper().replace(":", "-")
    assert rows() == {phone: {"rxR": 2401900, "txR": 2268500}, other.upper().replace(":", "-"): {}}
    write(path)
    assert rows()[phone] == {}
    write(path, measured)
    router.rows = [station(ap=AP_TWO, band="6G")]
    assert phone not in rows()
    router.rows = [station(ap=AP_ONE, band="5G")]
    assert rows()[phone] == {}
    router.rows = [station(ap=AP_ONE, band="6G", ssid="Guest")]
    assert rows()[phone] == {}

    router.rows = [station(ap=AP_ONE, band="6G")]
    assert rows()[phone] == {}
