"""Report selected telemetry from a local NETGEAR RS700S support ZIP."""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import stat
import struct
import sys
from typing import BinaryIO, Iterator
from zipfile import BadZipFile, ZIP_DEFLATED, ZIP_STORED, ZipFile
import zlib

from .. import __version__


MEMBERS = {
    "mapgetcfg_status",
    "tmp/mapgetcfg_status",
    "./mapgetcfg_status",
    "./tmp/mapgetcfg_status",
}
MAX_ARCHIVE, MAX_MEMBER, MAX_LINE = 512 << 20, 64 << 20, 16384
MAX_RECORDS, MAX_ITERATIONS = 8192, 256
MAC = r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}"
CHANNEL = r"(?:[256]g)?[0-9]{1,3}(?:/[0-9]{1,3}(?:-[12])?|[lu])?"
ITERATION = re.compile(r"={8,}\s+Iteration\s*:\s*([0-9]{1,4})\s+={8,}", re.I)
COMMAND = re.compile(
    r"# wl -i (wl[0-2](?:\.[1-7])?|eth[0-9]{1,2}) (status|sta_info all|chanim_stats)"
)
BSSID = re.compile(r"BSSID:\s*(" + MAC + r")(?=\s|$)", re.I)
STATUS_CHANNEL = re.compile(r"(?:^|\s)Channel:\s*(" + CHANNEL + r")(?=\s|$)", re.I)
STATION = re.compile(r"\[VER ([0-9]{1,3})\]\s+STA\s+(" + MAC + r"):?", re.I)
TX = re.compile(r"rate of last tx pkt:\s*([0-9]{1,8}) kbps\s*-\s*([0-9]{1,8}) kbps", re.I)
RX = re.compile(r"rate of last rx pkt:\s*([0-9]{1,8}) kbps", re.I)
V4_COLUMNS = "chspec tx inbss obss nocat nopkt doze txop goodtx badtx glitch badplcp knoise idle busy timestamps".split()
BRIDGE_PORT = re.compile(
    r"(eth[0-9]{1,2}(?:\.[0-9]{1,4})?|wl[0-2](?:\.[1-7])?|wds[0-9.]{1,12}|vlan[0-9]{1,4})\s+\(([0-9]{1,4})\)"
)
BRIDGE_ROW = re.compile(
    r"([0-9]{1,4})\s+(" + MAC + r")\s+(yes|no)\s+([0-9]{1,8}(?:\.[0-9]{1,3})?)", re.I
)


class ReportError(ValueError):
    """A bounded, public-facing error with no archive contents or user-supplied identities."""


class Labels:
    def __init__(self, kind: str, allowed, key: bytes):
        self.kind = kind
        self.key = key
        self.allowed = {}
        for index, value in enumerate(allowed, 1):
            mac = value.lower().replace("-", ":")
            if not self.valid(mac) or mac in self.allowed:
                raise ReportError("Each allowlist entry must be a distinct unicast MAC address.")
            self.allowed[mac] = f"{kind}_{index}"

    @staticmethod
    def valid(mac: str) -> bool:
        return (
            bool(re.fullmatch(MAC, mac)) and mac != "00:00:00:00:00:00" and not int(mac[:2], 16) & 1
        )

    def get(self, mac: str) -> str | None:
        mac = mac.lower()
        if not self.valid(mac):
            return None
        if self.allowed:
            return self.allowed.get(mac)
        digest = hmac.new(self.key, (self.kind + ":" + mac).encode(), hashlib.sha256).hexdigest()
        return self.kind + "_" + digest[:16]


def check_directory(stream: BinaryIO) -> None:
    """Bound the central directory before allocating ZipInfo records. ZIP64 is unnecessary here."""
    size = stream.seek(0, os.SEEK_END)
    if not 22 <= size <= MAX_ARCHIVE:
        raise ReportError("Unsupported ZIP size.")
    stream.seek(max(0, size - 65557))
    tail = stream.read(min(size, 65557))
    end = tail.rfind(b"PK\x05\x06")
    if end < 0 or end + 22 > len(tail):
        raise ReportError("Unsupported ZIP directory.")
    _, disk, cdisk, entries, total, span, offset, comment = struct.unpack_from(
        "<4s4H2IH", tail, end
    )
    if (
        disk
        or cdisk
        or entries != total
        or total > 2048
        or span > 1 << 20
        or end + 22 + comment != len(tail)
        or offset + span != size - 22 - comment
    ):
        raise ReportError("Unsupported ZIP directory.")
    # ZipFile checks the ZIP64 locator immediately before the ordinary end record.
    if size - 22 - comment >= 20:
        stream.seek(size - 22 - comment - 20)
        if stream.read(4) == b"PK\x06\x07":
            raise ReportError("ZIP64 is unsupported.")


def lines(stream: BinaryIO) -> Iterator[str]:
    while raw := stream.readline(MAX_LINE + 1):
        if len(raw) > MAX_LINE:
            while raw and not raw.endswith(b"\n"):
                raw = stream.readline(MAX_LINE + 1)
            yield "#"  # Abandon this section if a heading or record exceeded the limit.
        else:
            yield raw.decode("ascii", errors="replace").strip()


@dataclass
class Radio:
    bssids: set[str] = field(default_factory=set)
    channels: set[str] = field(default_factory=set)
    stations: dict = field(default_factory=dict)
    airtime: list = field(default_factory=list)
    unsupported_station_records: int = 0


@dataclass
class Iteration:
    number: int
    radios: dict[str, Radio] = field(default_factory=dict)
    ports: dict[int, set[str]] = field(default_factory=dict)
    forwarding: list = field(default_factory=list)


def recognized_channel(text: str) -> bool:
    parts = re.fullmatch(r"([256]g)?([0-9]{1,3})(?:/([0-9]{1,3})(-[12])?|([lu]))?", text)
    if parts is None:
        return False
    prefix, primary, width, variant, sideband = parts.groups()
    channel = int(primary)
    band = prefix or ("2g" if channel <= 14 else "5g")
    width = int(width) if width else (40 if sideband else 20)
    if band == "2g":
        return 1 <= channel <= 14 and width in (20, 40) and variant is None
    if band == "5g":
        return 32 <= channel <= 177 and width in (20, 40, 80, 160) and variant is None
    primary_ok = channel == 2 and width == 20 or 1 <= channel <= 233 and channel % 4 == 1
    return primary_ok and width in (20, 40, 80, 160, 320) and (variant is None or width == 320)


def percent_fields(parts: list[str]) -> dict | None:
    if len(parts) != len(V4_COLUMNS) or not recognized_channel(parts[0]):
        return None
    if not all(re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]{1,5})?", s) for s in (*parts[1:10], parts[14])):
        return None
    values = [float(s) for s in (*parts[1:10], parts[14])]
    # With acc_ms==0, the stock formatter can print a row of placeholder zeros.
    # Zero TX is meaningful when other fields demonstrate an active sample.
    if any(v > 100 for v in values) or not any(values):
        return None
    if not (
        all(re.fullmatch(r"[0-9]{1,10}", parts[i]) for i in (10, 11, 13, 15))
        and re.fullmatch(r"-?[0-9]{1,3}", parts[12])
    ):
        return None
    tx, inbss, obss = values[:3]
    decoded = round(inbss + obss, 5)
    return {
        "chanspec": parts[0],
        "ap_tx_percent": tx,
        "in_bss_rx_percent": inbss,
        "other_bss_rx_percent": obss,
        "decoded_rx_percent_approx": decoded if decoded <= 100 else None,
        "channel_busy_percent": values[-1],
        "non_wifi_interference_percent": None,
        "accumulation_window_ms": None,
    }


def station_rate(value: str) -> int | None:
    rate = int(value)
    return rate if 0 < rate <= 50_000_000 else None


def read_sections(
    stream: BinaryIO, station_labels: Labels, bridge_labels: Labels
) -> list[Iteration]:
    turns = []
    turn = radio = station = None
    section = ""
    version = ""
    table = False
    records = 0
    for line in lines(stream):
        match = ITERATION.fullmatch(line)
        if match:
            if len(turns) >= MAX_ITERATIONS:
                raise ReportError("Too many diagnostic iterations.")
            turn = Iteration(int(match[1]))
            turns.append(turn)
            section = ""
            continue
        if turn is None:
            continue
        if line.startswith("#"):
            station = None
            version = ""
            table = False
            section = ""
            if match := COMMAND.fullmatch(line):
                face, section = match.groups()
                radio = turn.radios.setdefault(face, Radio())
            elif bridge_labels.allowed and line in ("# brctl showstp br0", "# brctl showmacs br0"):
                section = line
            continue
        if section == "status":
            if (match := BSSID.match(line)) and len(radio.bssids) < 2:
                radio.bssids.add(match[1].lower())
            if (
                len(radio.channels) < 2
                and line.startswith(("Channel:", "Mode:", "RSSI:"))
                and (match := STATUS_CHANNEL.search(line))
            ):
                radio.channels.add(match[1].lower())
        elif section == "sta_info all":
            if line.lower().startswith(("[ver", "sta ")):
                station = None
                match = STATION.fullmatch(line)
                if match:
                    label = station_labels.get(match[2])
                    if label and int(match[1]) == 8:
                        station = {}
                        # Duplicate records for this station cannot supply one coherent frame pair.
                        if label in radio.stations:
                            radio.stations[label] = station = None
                        else:
                            radio.stations[label] = station
                        records += 1
                    elif label:
                        radio.unsupported_station_records += 1
            elif station is not None:
                if match := TX.fullmatch(line):
                    station["ap_to_station_last_tx_kbps"] = station_rate(match[1])
                    station["lowest_fallback_tx_kbps"] = station_rate(match[2])
                elif match := RX.fullmatch(line):
                    station["station_to_ap_last_rx_kbps"] = station_rate(match[1])
        elif section == "chanim_stats":
            if line.lower().startswith(("version:", "us version:", "sorry,", "wl:")):
                version = "4" if re.fullmatch(r"version:\s*4", line, re.I) else ""
                table = False
            elif line.lower().startswith(("chspec ", "chanspec ", "chspec\t", "chanspec\t")):
                table = version == "4" and line.lower().split() == V4_COLUMNS
            elif table and (row := percent_fields(line.lower().split())):
                radio.airtime.append(row)
                records += 1
        elif section == "# brctl showstp br0" and (match := BRIDGE_PORT.fullmatch(line)):
            turn.ports.setdefault(int(match[2]), set()).add(match[1])
            records += 1
        elif section == "# brctl showmacs br0" and (match := BRIDGE_ROW.fullmatch(line)):
            label = bridge_labels.get(match[2])
            if label:
                turn.forwarding.append(
                    {
                        "station": label,
                        "port": int(match[1]),
                        "local": match[3].lower() == "yes",
                        "entry_age_s": float(match[4]),
                    }
                )
                records += 1
        if records > MAX_RECORDS:
            raise ReportError("Too many diagnostic records.")
    return turns


def report(stream: BinaryIO, *, bssids=(), stations=(), bridge_stations=()) -> dict:
    key = secrets.token_bytes(32)
    bss = Labels("bss", bssids, key)
    sta = Labels("station", stations, key)
    bridge = Labels("bridge_station", bridge_stations, key)
    check_directory(stream)
    with ZipFile(stream) as archive:
        members = [m for m in archive.infolist() if m.orig_filename in MEMBERS and not m.is_dir()]
        if len(members) != 1:
            raise ReportError("Expected exactly one known mapgetcfg_status member.")
        member = members[0]
        if (
            member.file_size > MAX_MEMBER
            or member.flag_bits & 1
            or member.compress_type not in (ZIP_STORED, ZIP_DEFLATED)
        ):
            raise ReportError("Unsupported diagnostic member.")
        with archive.open(member) as selected:
            turns = read_sections(selected, sta, bridge)
    if not turns:
        raise ReportError("No recognized diagnostic iteration.")
    out = {"schema": 1, "collection_interval_utc": None, "radios": []}
    if bridge.allowed:
        out["bridge"] = []
    for turn in turns:
        for face, radio in turn.radios.items():
            if len(radio.bssids) != 1 or len(radio.channels) != 1:
                continue
            label = bss.get(next(iter(radio.bssids)))
            if label is None:
                continue
            channel = next(iter(radio.channels))
            if not recognized_channel(channel):
                continue
            rows = [r for r in radio.airtime if r["chanspec"] == channel]
            out["radios"].append(
                {
                    "iteration": turn.number,
                    "interface": face,
                    "bssid": label,
                    "chanspec": channel,
                    "chanim_v4": rows[0] if len(rows) == 1 else None,
                    "station_info_v8": [
                        {"station": name, **s}
                        for name, s in radio.stations.items()
                        if s is not None
                    ],
                    "unsupported_station_records": radio.unsupported_station_records,
                }
            )
        for item in turn.forwarding:
            names = turn.ports.get(item["port"], set())
            out["bridge"].append(
                {
                    "iteration": turn.number,
                    **item,
                    "interface": next(iter(names)) if len(names) == 1 else None,
                }
            )
    return out


def utc_window(start: str | None, end: str | None) -> dict | None:
    if start is None and end is None:
        return None
    if start is None or end is None:
        raise ReportError("Supply both collection times.")

    def parse(value):
        try:
            moment = datetime.fromisoformat(value)
            if moment.utcoffset() is None:
                raise ValueError
            return moment.astimezone(timezone.utc)
        except (ValueError, OverflowError):
            raise ReportError(
                "Collection times must be ISO 8601 with an explicit time zone."
            ) from None

    first, last = parse(start), parse(end)
    if last < first:
        raise ReportError("Collection end precedes its start.")
    return {"start": first.isoformat(), "end": last.isoformat(), "source": "operator"}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--version", action="version", version=f"rs700-support-report {__version__}"
    )
    parser.add_argument("archive", type=Path)
    parser.add_argument(
        "--bssid", action="append", default=[], help="select a radio BSSID; repeatable"
    )
    parser.add_argument(
        "--station", action="append", default=[], help="select a wireless station; repeatable"
    )
    parser.add_argument(
        "--bridge-station", action="append", default=[], help="include br0 forwarding for this MAC"
    )
    parser.add_argument("--collected-from", help="independently known start time with zone")
    parser.add_argument("--collected-to", help="independently known end time with zone")
    args = parser.parse_args(argv)
    try:
        interval = utc_window(args.collected_from, args.collected_to)
        with os.fdopen(os.open(args.archive, os.O_RDONLY | os.O_NONBLOCK), "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ReportError("The input must be a local regular file.")
            result = report(
                stream,
                bssids=args.bssid,
                stations=args.station,
                bridge_stations=args.bridge_station,
            )
        result["collection_interval_utc"] = interval
        print(json.dumps(result, indent=2))
        return 0
    except ReportError as exc:
        print(f"rs700-support-report: {exc}", file=sys.stderr)
    except (OSError, ValueError, EOFError, BadZipFile, zlib.error, NotImplementedError):
        print("rs700-support-report: could not read the local support ZIP.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
