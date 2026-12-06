"""Bind directional PHY readings from managed receivers to AP-owned station rows."""
from dataclasses import dataclass
from pathlib import Path
import time
from typing import Callable

from ....util.mac_format import unicast_mac
from .beacons import primary_channel, read_document


MAX_AGE_MS = 90_000
RADIO_BANDS = {0: "2G", 1: "5G", 3: "6G"}


def fresh_sample(row: object, now: int) -> bool:
    if not isinstance(row, dict):
        return False
    stamp, assoc, inactive = (row.get(k) for k in ("sampled_at_ms", "associated_at_ms", "inactive_ms"))
    return (type(stamp) is int and type(assoc) is int and type(inactive) is int
            and 0 < assoc <= stamp <= now and now - stamp <= MAX_AGE_MS
            and 0 <= inactive <= stamp - assoc + 1000
            and unicast_mac(row.get("mac")) is not None and unicast_mac(row.get("bssid")) is not None
            and type(row.get("frequency_mhz")) is int)


def measured_rate(rows: list[dict], direction: str, now: int, accept_since: int) -> int | None:
    options = []
    for row in rows:
        rate = row.get(direction)
        if not isinstance(rate, dict):
            continue
        since, kbps = rate.get("since_ms"), rate.get("kbps")
        if (type(since) is int and type(kbps) is int and 0 < kbps <= 50_000_000
                and max(accept_since, row["associated_at_ms"]) <= since <= row["sampled_at_ms"]
                and now - since <= MAX_AGE_MS and now - row["sampled_at_ms"] + row["inactive_ms"] <= MAX_AGE_MS):
            options.append((since, kbps))
    if options:
        newest = max(stamp for stamp, _ in options)
        values = {kbps for stamp, kbps in options if stamp == newest}
        if len(values) == 1:
            return values.pop()
    return None


@dataclass
class SeenStation:
    sampled: int
    association: tuple | None
    binding: tuple | None
    accept_since: int = 0


class ObservedStationRates:
    def __init__(self, paths: list[Path], *, now: Callable[[], float] = time.time):
        self.paths = paths
        self.now = now
        self.seen: dict[str, SeenStation] = {}

    def __call__(self, body: dict) -> None:
        now = int(self.now() * 1000)
        by_station: dict[str, list[dict]] = {}
        for path in self.paths:
            document = read_document(path)
            row = document.get("station") if document else None
            if fresh_sample(row, now):
                by_station.setdefault(unicast_mac(row["mac"]), []).append(row)
        self.seen = {mac: seen for mac, seen in self.seen.items() if now - seen.sampled <= MAX_AGE_MS}
        clients = {unicast_mac(client["mac"]): client for client in body.get("clients", [])}
        for mac in self.seen.keys() | by_station.keys():
            client = clients.get(mac)
            binding = self._binding(body, client) if client else None
            options = by_station.get(mac, [])
            latest = max((row["sampled_at_ms"] for row in options), default=0)
            current = {self._association(row) for row in options if row["sampled_at_ms"] == latest}
            identity = current.pop() if len(current) == 1 else None
            seen = self.seen.get(mac)
            if seen is None:
                seen = self.seen[mac] = SeenStation(latest, identity, binding)
            elif seen.binding != binding:
                # Dropped or changed AP-owned row. Demand new packet evidence
                # for its next appearance, even if it returns to the same BSSID.
                seen.binding = binding
                seen.accept_since = now
            if latest > seen.sampled:
                if identity != seen.association:
                    seen.accept_since = max(seen.accept_since, latest)
                seen.sampled, seen.association = latest, identity
            elif latest == seen.sampled and identity != seen.association:
                seen.association = None
            if not binding or not seen.association:
                continue
            peer, frequency, _ = seen.association
            bssid, band, configured, _ = binding
            channel = primary_channel(band, frequency)
            if bssid != peer or channel is None or configured not in ("0", "", str(channel)):
                continue
            matched = [row for row in options if self._association(row) == seen.association]
            # Omada rxRate is the wireless uplink (station TX); txRate is downlink.
            for direction, wire in (("tx", "rxR"), ("rx", "txR")):
                value = measured_rate(matched, direction, now, seen.accept_since)
                if value is not None:
                    client[wire] = value

    @staticmethod
    def _binding(body: dict, client: dict) -> tuple | None:
        band = RADIO_BANDS.get(client.get("rid"))
        ssids = body.get(f"ssidStats_{band}", [])
        if band is None or len(ssids) != 1 or not client.get("ssid") or ssids[0].get("ssid") != client["ssid"]:
            return None
        return (unicast_mac(ssids[0].get("bssid")), band,
                body.get(f"wSettings_{band}", {}).get("ch"), client["ssid"])

    @staticmethod
    def _association(row: dict) -> tuple:
        return unicast_mac(row["bssid"]), row["frequency_mhz"], row["associated_at_ms"]
