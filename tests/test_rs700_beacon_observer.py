import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "rs700_beacon_observer.py"
BSSID = "02:01:02:03:04:05"
SECOND = "02:00:00:00:00:09"


@pytest.fixture()
def collect(tmp_path):
    cli = tmp_path / "wpa_cli"
    cli.write_text(
        "#!/bin/sh\n"
        'test "$1" = "-i" && test "$2" = "wlan0" && test "$3" = "bss" || exit 2\n'
        'test -e "$CACHE/denied" && exit 1\n'
        'cat "$CACHE/$4" 2>/dev/null || echo FAIL\n'
    )
    cli.chmod(0o700)

    def run(*bssids):
        command = [sys.executable, str(SCRIPT), "--interface", "wlan0"]
        for mac in bssids:
            command.extend(["--bssid", mac])
        return subprocess.run(
            command, capture_output=True, text=True,
            env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "CACHE": str(tmp_path)},
        )

    return run


def test_allowlist_age_zero_load_and_missing_load(collect, tmp_path):
    (tmp_path / BSSID).write_text(
        f"bssid={BSSID}\nage=137\nfreq=6295\nssid=\n"
        "ie=0001610b050100000000\nbeacon_ie=0b050300ff0000\n"
    )
    (tmp_path / SECOND).write_text(f"bssid={SECOND}\nage=14\nfreq=2412\nie=0000\n")
    start = int(time.time())
    run = collect(BSSID.upper(), SECOND, "00:01:02:03:04:05")
    finish = int(time.time())
    assert run.returncode == 0
    doc = json.loads(run.stdout)
    assert doc["version"] == 1
    assert doc["radios"].keys() == {BSSID, SECOND}
    first = doc["radios"][BSSID]
    assert first["frequency_mhz"] == 6295
    assert start - 137 <= first["observed_at"] <= finish - 137
    assert first["utilization_255"] == 0
    assert "utilization_255" not in doc["radios"][SECOND]


@pytest.mark.parametrize("response", [
    "bssid=02:00:00:00:00:09\nage=0\nfreq=6295",
    f"bssid={BSSID}\nage=-1\nfreq=6295",
    f"bssid={BSSID}\nfreq=6295",
    f"bssid={BSSID}\nage=0\nfreq=0",
])
def test_cache_entry_requires_matching_bssid_age_and_frequency(collect, tmp_path, response):
    (tmp_path / BSSID).write_text(response)
    run = collect(BSSID)
    assert run.returncode == 0
    assert json.loads(run.stdout)["radios"] == {}


@pytest.mark.parametrize(("probe", "beacon", "expected"), [
    ("0000", "0b050500d30000", 211),
    ("0b05aabb", "001", None),
    ("0b0401020304", "", None),
    ("0b0501002000000b050100210000", "", None),
])
def test_missing_or_malformed_load(collect, tmp_path, probe, beacon, expected):
    (tmp_path / BSSID).write_text(
        f"bssid={BSSID}\nage=0\nfreq=5200\nie={probe}\nbeacon_ie={beacon}\n"
    )
    run = collect(BSSID)
    assert run.returncode == 0
    assert json.loads(run.stdout)["radios"][BSSID].get("utilization_255") == expected


def test_failed_control_socket_read_emits_no_snapshot(collect, tmp_path):
    (tmp_path / "denied").touch()
    run = collect(BSSID)
    assert run.returncode != 0
    assert not run.stdout


def test_rejects_non_bssid_before_invoking_supplicant(collect):
    assert collect("FIRST").returncode == 2


def test_station_reader_tracks_independent_packet_activity(monkeypatch):
    import importlib.util
    spec = importlib.util.spec_from_file_location("observer", SCRIPT)
    observer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(observer)
    rx, tx, assoc, peer = [30], [5], [4000], [BSSID]
    extra = [""]
    now = [10.0]

    def iw(interface, *args):
        if args == ("info",):
            return "Interface wlan0\n\taddr da:00:00:00:00:01\n\ttype managed\n\tchannel 69 (6295 MHz)"
        if args == ("link",):
            return f"Connected to {peer[0]} (on wlan0)\n\tfreq: 6295.0" + extra[0]
        assert args == ("station", "get", BSSID)
        return (f"Station {BSSID} (on wlan0)\n"
                f"\trx packets:\t{rx[0]}\n\ttx packets:\t{tx[0]}\n\tinactive time:\t400 ms\n"
                f"\tassociated at [boottime]:\t{assoc[0] // 1000}.{assoc[0] % 1000:03d}s\n"
                f"\tassociated at:\t{assoc[0]} ms\n\ttx bitrate:\t2401.9 MBit/s HT\n"
                "\trx bitrate:\t2268.5 MBit/s HT\n")

    monkeypatch.setattr(observer, "iw", iw)
    monkeypatch.setattr(observer, "boot_clock", lambda: ("boot-a", int(now[0] * 1000)))
    monkeypatch.setattr(observer.time, "time", lambda: now[0])

    def step(previous, seconds, rx_delta, tx_delta):
        now[0] += seconds
        rx[0] += rx_delta
        tx[0] += tx_delta
        return observer.station_observation("wlan0", {BSSID}, previous)

    baseline = step({}, 0, 0, 0)
    assert "rx" not in baseline and "tx" not in baseline
    both = step(baseline, 30, 20, 1)
    assert both["rx"] == {"kbps": 2268500, "since_ms": 10000}
    assert both["tx"] == {"kbps": 2401900, "since_ms": 10000}
    down = step(both, 30, 2, 0)
    assert down["rx"]["since_ms"] == 40000 and down["tx"] == both["tx"]
    expired = step(down, 35, 3, 0)
    assert "rx" in expired and "tx" not in expired
    reset = step(expired, 20, -2, 2)
    assert "rx" not in reset and "tx" in reset
    assert "tx" not in step(reset, 76, 2, 2)
    assoc[0] = int(now[0] * 1000)
    new = step(reset, 10, 2, 2)
    assert "rx" not in new and "tx" not in new
    extra[0] = "\n\tfreq: 5500.0"
    assert step(new, 10, 0, 0) is None
    extra[0] = ""
    peer[0] = SECOND
    assert step(new, 10, 0, 0) is None


def test_optional_station_failure_still_publishes_beacons(tmp_path):
    (tmp_path / BSSID).write_text(f"bssid={BSSID}\nage=0\nfreq=6295")
    cli = tmp_path / "wpa_cli"
    cli.write_text('#!/bin/sh\n/bin/cat "$CACHE/$4"\n')
    cli.chmod(0o700)
    run = subprocess.run([sys.executable, str(SCRIPT), "--interface", "wlan0", "--bssid", BSSID,
                          "--station-history", str(tmp_path / "previous")],
                         capture_output=True, text=True, env={"PATH": str(tmp_path), "CACHE": str(tmp_path)})
    assert run.returncode == 0
    assert set(json.loads(run.stdout)["radios"]) == {BSSID}
    assert "station" not in json.loads(run.stdout)


def test_station_history_uses_the_kernel_association_clock(monkeypatch):
    import runpy
    observer = runpy.run_path(str(SCRIPT))["station_observation"]
    boot = "boot-a"
    boot_ms = 179_474_315
    wall_assoc = 1_795_700_511_911
    sampled = 0
    started = boot_ms + 6_000_000
    inactive, tx, rx = 0, 0, 0

    def iw(_interface, *args):
        if args == ("info",):
            return "Interface wlan0\n\taddr da:00:00:00:00:01\n\ttype managed\n\tchannel 69 (6295 MHz)"
        if args == ("link",):
            return f"Connected to {BSSID} (on wlan0)\n\tfreq: 6295.0"
        assert args == ("station", "get", BSSID)
        return (f"Station {BSSID} (on wlan0)\n"
                f"\tassociated at [boottime]:\t{boot_ms // 1000}.{boot_ms % 1000:03d}s\n"
                f"\tassociated at:\t{wall_assoc} ms\n\tinactive time:\t{inactive} ms\n"
                f"\ttx packets:\t{tx}\n\trx packets:\t{rx}\n"
                "\ttx bitrate:\t2401.9 MBit/s\n\trx bitrate:\t2268.5 MBit/s\n")

    monkeypatch.setitem(observer.__globals__, "iw", iw)
    monkeypatch.setitem(observer.__globals__, "boot_clock", lambda: (boot, started))
    monkeypatch.setattr(time, "time", lambda: sampled / 1000)
    # Normalized identity, original timestamps/idle times and packet counts from
    # the November 26 capture. Bitrates here are distinct fixture readings.
    captured = [(1795706863911, 1795700511911, 244, 2999, 206250),
                (1795706894574, 1795700511912, 904, 3005, 207284),
                (1795706925276, 1795700511911, 4, 3010, 208392)]
    previous = {}
    for i, (sampled, wall_assoc, inactive, tx, rx) in enumerate(captured):
        current = observer("wlan0", {BSSID}, previous)
        assert current["associated_at_ms"] == captured[0][1]
        assert current["reported_associated_at_ms"] == wall_assoc
        if i:
            assert current["tx"] == {"kbps": 2401900, "since_ms": previous["sampled_at_ms"]}
            assert current["rx"] == {"kbps": 2268500, "since_ms": previous["sampled_at_ms"]}
        else:
            assert "tx" not in current and "rx" not in current
        previous = current

    # Count growth cannot carry across a reboot with the same printed stamps,
    # a same-BSSID reconnect, or a version-1 snapshot without the new key.
    for cause in ("boot", "reconnect", "legacy"):
        sampled += 2000
        tx += 5
        rx += 8
        if cause == "boot":
            boot = "boot-b"
        elif cause == "reconnect":
            boot_ms += 1
        else:
            previous.pop("association_id")
        current = observer("wlan0", {BSSID}, previous)
        assert "tx" not in current and "rx" not in current
        previous = current

    # An earlier association and its replacement can share iw's printed
    # millisecond; the first packet baseline must then be unusable.
    boot_ms = started
    first = observer("wlan0", {BSSID}, previous)
    assert "association_id" not in first
    sampled += 2
    started += 2
    tx += 15
    rx += 17
    next_session = observer("wlan0", {BSSID}, first)
    assert "association_id" in next_session and "tx" not in next_session and "rx" not in next_session
