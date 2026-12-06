import io
import json
from pathlib import Path
import struct
from zipfile import ZIP_DEFLATED, ZipFile

import pytest

from open_omada_device_agent.diagnostics import support_archive as reader


FIXTURE = (Path(__file__).parent / "fixtures/netgear-support/mapgetcfg_status.txt").read_text()
BSSID = "02:00:00:00:a0:03"
WIRELESS = "02:00:00:00:c0:22"
WIRED = "02:00:00:00:00:41"


def archive(body=FIXTURE, name="tmp/mapgetcfg_status", extra=None):
    stream = io.BytesIO()
    with ZipFile(stream, "w", compression=ZIP_DEFLATED) as bundle:
        bundle.writestr(name, body)
        if extra:
            bundle.writestr(*extra)
    return stream


def test_default_uses_per_report_labels_and_retains_only_qualified_measurements():
    first = reader.report(archive())
    second = reader.report(archive())
    assert first["collection_interval_utc"] is None and "bridge" not in first
    assert [r["chanspec"] for r in first["radios"]] == ["1", "100/160", "6g69/320-2"]
    radio = first["radios"][-1]
    assert radio["bssid"] != second["radios"][-1]["bssid"]
    row = radio["chanim_v4"]
    assert (
        row["ap_tx_percent"],
        row["decoded_rx_percent_approx"],
        row["channel_busy_percent"],
    ) == (7, 6, 15)
    assert row["non_wifi_interference_percent"] is None and row["accumulation_window_ms"] is None
    (sta,) = radio["station_info_v8"]
    assert (
        sta["ap_to_station_last_tx_kbps"],
        sta["lowest_fallback_tx_kbps"],
        sta["station_to_ap_last_rx_kbps"],
    ) == (2268500, 432300, 2401900)
    for sensitive in (BSSID, WIRELESS, WIRED, "private-fixture-ssid", "987654", "10:11:12"):
        assert sensitive not in json.dumps(first)


def test_allowlisted_output_and_per_iteration_bridge_scope(monkeypatch):
    opened = []
    original = ZipFile.open
    stream = archive(extra=("backup.cfg", "private-fixture-secret"))

    def observe(self, info, *args, **kwargs):
        opened.append(info.filename)
        return original(self, info, *args, **kwargs)

    monkeypatch.setattr(ZipFile, "open", observe)
    report = reader.report(stream, bssids=[BSSID], stations=[WIRELESS], bridge_stations=[WIRED])
    assert opened == ["tmp/mapgetcfg_status"]
    (radio,) = report["radios"]
    assert (radio["bssid"], radio["station_info_v8"][0]["station"]) == ("bss_1", "station_1")
    assert report["bridge"] == [
        {
            "iteration": 1,
            "station": "bridge_station_1",
            "port": 4,
            "local": False,
            "entry_age_s": 0.12,
            "interface": "eth4.0",
        }
    ]


@pytest.mark.parametrize(
    "modified",
    [
        FIXTURE.replace("version: 4", "us version: 4"),
        FIXTURE.replace("version: 4", "version: 5"),
        FIXTURE.replace("chspec tx inbss", "chspec unknown inbss"),
        FIXTURE.replace("6g69/320-2 7 4 2", "6g37/320-2 7 4 2"),
        FIXTURE.replace("6g69/320-2 7 4 2", "6g69/320-2 200 4 2"),
        FIXTURE.replace("7 4 2 1 2 0 84 3 0 1 0 -87 89 15", "0 0 0 0 0 0 0 0 0 0 0 -87 0 0"),
        FIXTURE.replace("6g69/320-2 7 4 2", "6g69/320-2 7 4"),
    ],
)
def test_unknown_table_format_and_unverified_channel_are_not_interpreted(modified):
    (radio,) = reader.report(archive(modified), bssids=[BSSID])["radios"]
    assert radio["chanim_v4"] is None


def test_record_boundaries_unrecognized_station_versions_and_missing_zero_rates():
    old = FIXTURE.replace("[VER 8] STA " + WIRELESS, "[VER 7] STA " + WIRELESS)
    (radio,) = reader.report(archive(old), bssids=[BSSID])["radios"]
    assert radio["unsupported_station_records"] == 1 and not radio["station_info_v8"]
    partial = FIXTURE.replace("2268500 kbps - 432300 kbps", "0 kbps - 0 kbps")
    partial = partial.replace(
        "rate of last rx pkt: 2401900", "[VER x] STA broken:\nrate of last rx pkt: 2401900"
    )
    (radio,) = reader.report(archive(partial), bssids=[BSSID])["radios"]
    (sta,) = radio["station_info_v8"]
    assert sta["ap_to_station_last_tx_kbps"] is None and "station_to_ap_last_rx_kbps" not in sta
    ambiguous = FIXTURE.replace("BSSID: " + BSSID, "BSSID: 02:00:00:00:00:99\nBSSID: " + BSSID)
    assert reader.report(archive(ambiguous), bssids=[BSSID])["radios"] == []


def test_same_port_different_iterations_does_not_misattribute_forwarding():
    next_turn = "\n======== Iteration : 2 ========\n# brctl showmacs br0\n4 " + WIRED + " no 1.00\n"
    report = reader.report(archive(FIXTURE + next_turn), bridge_stations=[WIRED])
    assert [r["interface"] for r in report["bridge"]] == ["eth4.0", None]


def test_refuses_duplicate_members_traversal_encryption_and_limits(monkeypatch):
    for stream in [
        archive(name="../mapgetcfg_status"),
        archive(extra=("mapgetcfg_status", "")),
        io.BytesIO(b"invalid"),
    ]:
        with pytest.raises(reader.ReportError):
            reader.report(stream)
    raw = bytearray(archive().getvalue())
    directory = raw.index(b"PK\x01\x02")
    struct.pack_into("<H", raw, directory + 8, 1)
    with pytest.raises(reader.ReportError):
        reader.report(io.BytesIO(raw))
    monkeypatch.setattr(reader, "MAX_MEMBER", 123)
    with pytest.raises(reader.ReportError):
        reader.report(archive())


def test_cli_collection_window_and_errors_are_safe(tmp_path, capsys):
    path = tmp_path / "operator-private-name.zip"
    path.write_bytes(archive().getvalue())
    opts = [
        str(path),
        "--collected-from",
        "2026-11-26T07:36:10-07:00",
        "--collected-to",
        "2026-11-26T14:36:34Z",
    ]
    assert reader.main(opts) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["collection_interval_utc"] == {
        "start": "2026-11-26T14:36:10+00:00",
        "end": "2026-11-26T14:36:34+00:00",
        "source": "operator",
    }
    for args in (
        [str(path), "--collected-to", "2026-11-26"],
        [str(path), "--station", "02:invalid"],
        [str(tmp_path / "missing-private-name.zip")],
        [*opts[:-1], "2026-11-26T01:00:00Z"],
    ):
        assert reader.main(args) == 1
        out = capsys.readouterr()
        assert not out.out and "private-name" not in out.err and "02:invalid" not in out.err


@pytest.mark.parametrize("channel", ["0", "999/160", "5g52/320", "6g3/80", "6g69/80-2", "1/200"])
def test_illegal_channel_does_not_bind_stations_or_rf(channel):
    document = archive(FIXTURE.replace("6g69/320-2", channel))
    assert reader.report(document, bssids=[BSSID])["radios"] == []
