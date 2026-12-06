#!/usr/bin/env python3
"""Print selected radios from the local wpa_supplicant BSS cache as JSON.

Repeat --bssid for each configured radio. The invoking account needs access to
the interface's control socket. This command neither scans nor associates.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path
import subprocess
import sys
import time
from uuid import UUID


def bssid_arg(value: str) -> str:
    if not re.fullmatch(r"(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}", value):
        raise argparse.ArgumentTypeError("expected a six-octet colon-separated BSSID")
    value = value.lower()
    if int(value[:2], 16) & 1 or value == "00:00:00:00:00:00":
        raise argparse.ArgumentTypeError("expected a nonzero unicast BSSID")
    return value


def bss_load(ies_hex: str) -> int | None:
    """Read the channel-utilization octet of an 802.11 BSS Load information element."""
    try:
        elements = bytes.fromhex(ies_hex)
    except ValueError:
        return None
    index = 0
    utilization = None
    while index < len(elements):
        if index + 2 > len(elements):
            return None
        kind, length = elements[index : index + 2]
        start = index + 2
        index = start + length
        if index > len(elements):
            return None
        if kind == 11:
            if length != 5 or utilization is not None:
                return None
            utilization = elements[start + 2]
    return utilization


def observation(output: str, bssid: str, now: int) -> dict[str, int] | None:
    fields = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
    if fields.get("bssid", "").lower() != bssid:
        return None
    try:
        age = int(fields["age"])
        frequency = int(fields["freq"])
    except (KeyError, ValueError):
        return None
    if not 0 <= age < now or not 2400 <= frequency <= 7125:
        return None

    result = {"observed_at": now - age, "frequency_mhz": frequency}
    for field in ("ie", "beacon_ie"):
        utilization = bss_load(fields.get(field, ""))
        if utilization is not None:
            result["utilization_255"] = utilization
            break
    return result


def iw(interface: str, *args: str) -> str:
    return subprocess.run(
        ["iw", "dev", interface, *args], check=True, capture_output=True,
        encoding="utf-8", errors="replace", timeout=2,
    ).stdout


def previous_station(path: Path) -> dict:
    try:
        with path.open("rb") as f:
            content = f.read(16385)
        doc = json.loads(content) if len(content) <= 16384 else None
    except (OSError, ValueError, RecursionError):
        return {}
    if isinstance(doc, dict) and doc.get("version") == 1 and isinstance(doc.get("station"), dict):
        return doc["station"]
    return {}


def boot_clock() -> tuple[str, int]:
    """Take a lower bound on the sample time on the same clock as nl80211."""
    boot = UUID(Path("/proc/sys/kernel/random/boot_id").read_text().strip())
    return boot.hex, time.clock_gettime_ns(time.CLOCK_BOOTTIME) // 1_000_000


def station_observation(interface: str, allowed: set[str], previous: dict) -> dict | None:
    """Read only this managed interface and its associated, allowlisted peer."""
    info = iw(interface, "info")
    addresses = re.findall(r"^\s*addr (\S+)$", info, re.M)
    channels = re.findall(r"^\s*channel \d+ \((\d+) MHz\)", info, re.M)
    if len(addresses) != 1 or len(channels) != 1 or not re.search(r"^\s*type managed$", info, re.M):
        return None
    mac = bssid_arg(addresses[0])
    link = iw(interface, "link")
    peer = re.search(r"^Connected to (\S+) \(on ", link)
    if not peer or peer[1].lower() not in allowed:
        return None
    bssid = peer[1].lower()
    freq = int(channels[0])
    if re.findall(r"^\s*freq: (\d+)(?:\.0)?$", link, re.M) != [str(freq)]:
        return None
    boot, started_ms = boot_clock()
    stats = iw(interface, "station", "get", bssid)
    if not stats.startswith(f"Station {bssid} (on {interface})\n"):
        return None
    fields = {}
    for line in stats.splitlines():
        key, separator, value = line.strip().partition(":\t")
        if separator:
            if key in fields:
                return None  # Multi-link rates require individual link identities and peer MACs.
            fields[key] = value
    # The kernel timestamps the association. A new session (even at the same
    # BSSID), any reset, or a long gap requires a new packet-counter baseline.
    assoc = int(fields["associated at"].removesuffix(" ms"))
    inactive = int(fields["inactive time"].removesuffix(" ms"))
    now = int(time.time() * 1000)
    if not 0 < assoc <= now or not 0 <= inactive <= now - assoc + 1000:
        return None
    identity = dict(mac=mac, bssid=bssid, frequency_mhz=freq)
    station = dict(identity, associated_at_ms=assoc, reported_associated_at_ms=assoc)
    match = re.fullmatch(r"(\d+)\.(\d{3})s", fields.get("associated at [boottime]", ""))
    same = False
    if match:
        boot_ms = int(match[1]) * 1000 + int(match[2])
        # iw truncates the kernel's nanoseconds to a millisecond. Two immediate
        # associations could fall in that bin; never reuse a baseline from it.
        if boot_ms < started_ms:
            session = hashlib.sha256(f"{boot}:{boot_ms}".encode()).hexdigest()
            station["association_id"] = session
            anchor = previous.get("associated_at_ms")
            same = (previous.get("association_id") == session
                    and all(previous.get(k) == v for k, v in identity.items())
                    and type(anchor) is int and 0 < anchor <= now)
            if same:
                # Keep the first wall estimate stable for existing consumers;
                # later iw estimates can round either way within the same boot.
                assoc = station["associated_at_ms"] = anchor
    stamp = previous.get("sampled_at_ms")
    recent = same and type(stamp) is int and 0 < now - stamp <= 75000
    station.update(sampled_at_ms=now, inactive_ms=inactive)
    for direction in ("tx", "rx"):
        packets = int(fields[f"{direction} packets"])
        if packets < 0:
            return None
        key = direction + "_packets"
        station[key] = packets
        old_count = previous.get(key)
        if not recent or type(old_count) is not int or not 0 <= old_count <= packets:
            continue
        rate = re.fullmatch(r"(\d{1,5})(?:\.(\d{1,3}))? MBit/s(?: .*)?",
                            fields.get(f"{direction} bitrate", ""))
        if not rate or inactive > 75000:
            continue
        kbps = int(rate[1]) * 1000 + int((rate[2] or "").ljust(3, "0"))
        if not 0 < kbps <= 50_000_000:
            continue
        # A growing direction-specific packet count proves activity after
        # the previous sample. Keep that conservative lower bound on age.
        if packets > old_count:
            station[direction] = {"kbps": kbps, "since_ms": stamp}
        elif isinstance(old := previous.get(direction), dict):
            since = old.get("since_ms")
            if (type(since) is int and 0 <= now - since <= 90000
                    and type(old.get("kbps")) is int and old["kbps"] == kbps
                    and assoc <= since <= stamp):
                station[direction] = {"kbps": kbps, "since_ms": since}
    return station


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--interface", required=True, help="local managed Wi-Fi interface")
    parser.add_argument("--bssid", required=True, action="append", type=bssid_arg)
    parser.add_argument("--station-history", type=Path, metavar="PREVIOUS_JSON",
                        help="also sample this host's own managed association using iw; use the prior output for packet history")
    args = parser.parse_args()
    radios = {}
    for bssid in dict.fromkeys(args.bssid):
        now = int(time.time())
        try:
            response = subprocess.run(
                ["wpa_cli", "-i", args.interface, "bss", bssid],
                check=True, capture_output=True, encoding="utf-8", errors="replace", timeout=3,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"Could not read the BSS cache on {args.interface}: {exc}", file=sys.stderr)
            return 1
        item = observation(response.stdout, bssid, now)
        if item is not None:
            radios[bssid] = item
    document = {"version": 1, "radios": radios}
    if args.station_history is not None:
        try:
            station = station_observation(args.interface, set(args.bssid), previous_station(args.station_history))
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, argparse.ArgumentTypeError):
            station = None
        if station is not None:
            document["station"] = station
    print(json.dumps(document, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
