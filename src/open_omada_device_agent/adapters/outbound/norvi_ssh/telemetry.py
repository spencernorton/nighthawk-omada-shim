"""Map ``norvi-ap-ctl telemetry`` JSON snapshots to Omada 6.3 ECSP inform models."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import logging
import threading
import time
from typing import Any

from ....contexts.clients.domain import ClientRadioBand, WirelessClientState
from ....projections.inform import LanObservation
from ....shared.domain import MacAddress
from ....util.mac_format import to_omada
from ....util.uptime import parse_ecsp_uptime
from .client import NorviSshClient

log = logging.getLogger("open_omada.norvi_ssh.telemetry")

_CLIENT_BANDS: dict[str, ClientRadioBand] = {
    "2.4G": ClientRadioBand.TWO_G,
    "5G": ClientRadioBand.FIVE_G,
    "6G": ClientRadioBand.SIX_G,
}
_BAND_SUFFIX: dict[str, str] = {
    "2.4G": "2G",
    "5G": "5G",
    "6G": "6G",
}
_DUPLEX_MAP: dict[str, int] = {
    "full": 2,
    "half": 1,
}


def _int_or_none(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(round(value))
    return None


def _pos_int_or_none(value: Any) -> int | None:
    num = _int_or_none(value)
    return num if num is not None and num > 0 else None


def _nonneg_int_or_none(value: Any) -> int | None:
    num = _int_or_none(value)
    return num if num is not None and num >= 0 else None


def _clamp_pct(value: int) -> int:
    return max(0, min(100, int(value)))


def _max_tx_rate_mbps(band: str, width_mhz: int | None) -> int:
    width = width_mhz or 0
    if band == "2.4G":
        return 1376 if width >= 40 else 688
    if band == "5G":
        if width >= 160:
            return 5765
        if width >= 80:
            return 2882
        return 1441
    if band == "6G":
        if width >= 320:
            return 11529
        if width >= 160:
            return 5765
        return 2882
    return 688


class NorviTelemetryCache:
    """Single-source cached reader for ``norvi-ap-ctl telemetry`` with bounded stale fallback."""

    def __init__(
        self,
        client: NorviSshClient,
        *,
        ttl_s: float = 8.0,
        stale_ttl_s: float = 90.0,
        now: Callable[[], float] = time.monotonic,
    ) -> None:
        self._client = client
        self._ttl_s = max(0.0, float(ttl_s))
        self._stale_ttl_s = max(0.0, float(stale_ttl_s))
        self._now = now
        self._lock = threading.RLock()
        self._cached: dict[str, Any] | None = None
        self._cached_at = 0.0
        self._prev_cpu: tuple[int, int] | None = None
        self._last_cpu_pct: int | None = None

    def invalidate(self) -> None:
        with self._lock:
            self._cached = None
            self._cached_at = 0.0

    def snapshot(self) -> dict[str, Any] | None:
        with self._lock:
            now = self._now()
            if self._cached is not None and self._ttl_s > 0.0 and (now - self._cached_at) < self._ttl_s:
                return self._cached
            try:
                fresh = self._client.telemetry()
            except Exception as exc:
                age = max(0.0, self._now() - self._cached_at)
                if self._cached is not None and self._stale_ttl_s > 0.0 and age < self._stale_ttl_s:
                    log.warning(
                        "norvi-ssh telemetry failed (%s); serving cached snapshot (age=%.1fs)",
                        exc,
                        age,
                    )
                    return self._cached
                log.warning("norvi-ssh telemetry failed: %s", exc)
                return None
            self._update_cpu(fresh)
            self._cached = fresh
            self._cached_at = self._now()
            return fresh

    def _update_cpu(self, data: Mapping[str, Any]) -> None:
        system = data.get("system")
        if not isinstance(system, Mapping):
            return
        jiffies = system.get("cpu_jiffies")
        if not isinstance(jiffies, Mapping):
            return
        total = _nonneg_int_or_none(jiffies.get("total"))
        idle = _nonneg_int_or_none(jiffies.get("idle"))
        if total is None or idle is None:
            return
        prev = self._prev_cpu
        self._prev_cpu = (total, idle)
        if prev is None:
            return
        d_total = total - prev[0]
        d_idle = idle - prev[1]
        if d_total > 0 and 0 <= d_idle <= d_total:
            self._last_cpu_pct = _clamp_pct(round(100.0 * (d_total - d_idle) / d_total))

    def uptime_seconds(self) -> int | None:
        snap = self.snapshot()
        if not snap:
            return None
        system = snap.get("system")
        if not isinstance(system, Mapping):
            return None
        return _nonneg_int_or_none(system.get("uptime_s"))

    def memory_utilization(self) -> int | None:
        snap = self.snapshot()
        if not snap:
            return None
        system = snap.get("system")
        if not isinstance(system, Mapping):
            return None
        pct = _nonneg_int_or_none(system.get("mem_used_pct"))
        return _clamp_pct(pct) if pct is not None else None

    def cpu_utilization(self) -> int | None:
        self.snapshot()
        return self._last_cpu_pct


def _uplink_port(snap: Mapping[str, Any]) -> Mapping[str, Any] | None:
    ports = snap.get("ports")
    if not isinstance(ports, list):
        return None
    for entry in ports:
        if isinstance(entry, Mapping) and (
            entry.get("role") == "uplink" or entry.get("ifname") == "eth0"
        ):
            return entry
    return None


class NorviLanSource:
    """Provide real negotiated uplink speed, duplex, and link state from ``eth0``."""

    def __init__(self, cache: NorviTelemetryCache, fallback: LanObservation) -> None:
        self._cache = cache
        self._fallback = fallback

    def __call__(self) -> LanObservation:
        snap = self._cache.snapshot()
        if not snap:
            return self._fallback
        uplink = _uplink_port(snap)
        if uplink is None:
            return self._fallback
        speed = _nonneg_int_or_none(uplink.get("speed_mbps"))
        link_up = uplink.get("link_up")
        duplex_str = str(uplink.get("duplex") or "").strip().lower()
        duplex = _DUPLEX_MAP.get(duplex_str, self._fallback.duplex if speed else 0)
        if speed is None:
            return self._fallback
        return LanObservation(
            rate=float(speed),
            duplex=duplex,
            port=self._fallback.port,
            link_up=bool(link_up) if isinstance(link_up, bool) else speed > 0,
        )


@dataclass(frozen=True)
class _UplinkSample:
    ts: float
    rx: int
    tx: int
    uptime: int


class NorviUplinkTraffic:
    """Emit monotonic ``lanTraffic`` byte totals from ``eth0`` with reboot/reset guards."""

    def __init__(
        self,
        cache: NorviTelemetryCache,
        *,
        max_gap_s: float = 90.0,
        now: Callable[[], float] = time.monotonic,
    ) -> None:
        self._cache = cache
        self._max_gap_s = max(10.0, float(max_gap_s))
        self._now = now
        self._previous: _UplinkSample | None = None
        self._cleared = False

    def __call__(self, port: str, uptime_text: str) -> dict[str, Any] | None:
        snap = self._cache.snapshot()
        now = self._now()
        if not snap:
            if not self._cleared and (
                self._previous is None or (now - self._previous.ts) > self._max_gap_s
            ):
                self._previous = None
                self._cleared = True
                return {"port": port}
            return None
        uplink = _uplink_port(snap)
        if uplink is None:
            return None
        rx = _nonneg_int_or_none(uplink.get("rx_bytes"))
        tx = _nonneg_int_or_none(uplink.get("tx_bytes"))
        if rx is None or tx is None:
            return None
        try:
            uptime = parse_ecsp_uptime(uptime_text)
        except ValueError:
            return None
        if uptime <= 0:
            return None
        prev = self._previous
        if prev is not None and rx == prev.rx and tx == prev.tx and uptime == prev.uptime:
            return None
        reset = prev is None and not self._cleared
        if prev is not None:
            elapsed = now - prev.ts
            reset = (
                rx < prev.rx
                or tx < prev.tx
                or elapsed > self._max_gap_s
                or uptime < prev.uptime
                or abs((uptime - prev.uptime) - elapsed) > 30
            )
        self._previous = _UplinkSample(now, rx, tx, uptime)
        self._cleared = reset
        if reset:
            # Clear controller's baseline so rebooted/reset counters are never divided by uptime.
            return {"port": port}
        return {"port": port, "rx": rx, "tx": tx}


def _radio_airtime(radio: Mapping[str, Any]) -> tuple[dict[str, int] | None, int | None]:
    """Return ``(split_dict_or_none, aggregate_busy_or_none)`` from CHANIM v4 and CCA."""
    chanim = radio.get("chanim") if isinstance(radio.get("chanim"), Mapping) else {}
    cca = radio.get("cca") if isinstance(radio.get("cca"), Mapping) else {}

    c_tx = _nonneg_int_or_none(chanim.get("tx_pct"))
    c_rx = _nonneg_int_or_none(chanim.get("rx_pct"))
    c_nocat = _nonneg_int_or_none(chanim.get("nocat_pct"))
    c_nopkt = _nonneg_int_or_none(chanim.get("nopkt_pct"))
    c_idle = _nonneg_int_or_none(chanim.get("idle_pct"))
    c_busy = _nonneg_int_or_none(chanim.get("busy_pct"))
    c_noise = _int_or_none(chanim.get("noise_dbm"))

    cca_dur = _pos_int_or_none(cca.get("dur_ms"))
    cca_ibss = _nonneg_int_or_none(cca.get("ibss_pct"))
    cca_obss = _nonneg_int_or_none(cca.get("obss_pct"))
    cca_interf = _nonneg_int_or_none(cca.get("interf_pct"))

    chanim_populated = (
        c_tx is not None
        and c_rx is not None
        and c_busy is not None
        and (
            (c_idle is not None and c_idle > 0)
            or c_busy > 0
            or (c_noise is not None and c_noise < 0)
        )
    )
    if chanim_populated:
        assert c_tx is not None and c_rx is not None and c_busy is not None
        tx_uti = _clamp_pct(c_tx)
        rx_uti = _clamp_pct(c_rx)
        if cca_interf is not None:
            inter_raw = cca_interf
        else:
            inter_raw = (c_nocat or 0) + (c_nopkt or 0)
        inter_uti = _clamp_pct(min(inter_raw, max(0, 100 - tx_uti - rx_uti)))
        busy_uti = _clamp_pct(max(c_busy, tx_uti + rx_uti + inter_uti))
        return (
            {
                "txUti": tx_uti,
                "rxUti": rx_uti,
                "interUti": inter_uti,
                "busyUti": busy_uti,
            },
            busy_uti,
        )

    if cca_dur is not None and (cca_ibss is not None or cca_obss is not None or cca_interf is not None):
        busy_uti = _clamp_pct((cca_ibss or 0) + (cca_obss or 0) + (cca_interf or 0))
        return None, busy_uti

    return None, None


class NorviWirelessInform:
    """Build Omada 6.3 ``wSettings_*`` and ``ssidStats_*`` from ``norvi-ap-ctl telemetry``."""

    def __init__(
        self,
        cache: NorviTelemetryCache,
        *,
        bands: tuple[str, ...] = ("2.4G", "5G", "6G"),
        ssid_ids: dict[tuple[str, str], int] | None = None,
    ) -> None:
        self._cache = cache
        self._bands = bands
        self._ssid_ids = ssid_ids if ssid_ids is not None else {}

    def __call__(self) -> dict[str, Any]:
        snap = self._cache.snapshot()
        if not snap:
            return {}
        radios = snap.get("radios")
        vaps = snap.get("vaps")
        if not isinstance(radios, list):
            return {}
        vap_list = vaps if isinstance(vaps, list) else []

        radios_by_band: dict[str, Mapping[str, Any]] = {}
        for radio in radios:
            if isinstance(radio, Mapping) and isinstance(radio.get("band"), str):
                radios_by_band[radio["band"]] = radio

        vaps_by_band: dict[str, list[Mapping[str, Any]]] = {}
        for vap in vap_list:
            if isinstance(vap, Mapping) and isinstance(vap.get("band"), str):
                vaps_by_band.setdefault(vap["band"], []).append(vap)

        airtime_by_band: dict[str, tuple[dict[str, int] | None, int | None]] = {}
        active_bands: list[str] = []
        for band in self._bands:
            radio = radios_by_band.get(band)
            if radio is not None:
                active_bands.append(band)
                airtime_by_band[band] = _radio_airtime(radio)

        # Omada 6.3 selects split-channel mode for the whole AP when any radio reports
        # txUti/rxUti/interUti. Emit split mode only if ALL active radios have real split
        # stats; otherwise emit aggregate-only busyUti if all active radios have a measured busy%.
        all_split = bool(active_bands) and all(
            airtime_by_band[band][0] is not None for band in active_bands
        )
        all_aggregate = (
            not all_split
            and bool(active_bands)
            and all(airtime_by_band[band][1] is not None for band in active_bands)
        )

        payload: dict[str, Any] = {}
        ids_now = dict(self._ssid_ids)
        for band in active_bands:
            suffix = _BAND_SUFFIX[band]
            radio = radios_by_band[band]
            band_vaps = vaps_by_band.get(band, [])
            ch = _pos_int_or_none(radio.get("channel"))
            width = _pos_int_or_none(radio.get("width_mhz"))
            txp_raw = radio.get("txpower_dbm")
            txp = _int_or_none(txp_raw)
            if txp is None:
                txp = 23 if band == "6G" else 25
            max_rate = _max_tx_rate_mbps(band, width)
            sta_num = sum(
                _nonneg_int_or_none(v.get("clients")) or 0
                for v in band_vaps
            )
            w_settings: dict[str, Any] = {
                "ch": str(ch) if ch is not None else "0",
                "bw": f"{width or (20 if band == '2.4G' else 160)}MHz",
                "txPower": f"{txp}dBm",
                "rdMode": "11be",
                "txR": f"{max_rate}.0Mbps",
                "staNum": sta_num,
            }
            split, agg = airtime_by_band[band]
            if all_split and split is not None:
                w_settings.update(split)
            elif all_aggregate and agg is not None:
                w_settings["busyUti"] = agg
            else:
                w_settings.update({"txUti": 0, "rxUti": 0, "interUti": 0, "busyUti": 0})
            payload[f"wSettings_{suffix}"] = w_settings

            ssid_rows: list[dict[str, Any]] = []
            for vap in band_vaps:
                ssid = str(vap.get("ssid") or "")
                bssid = str(vap.get("bssid") or "")
                if not ssid or not bssid:
                    continue
                try:
                    formatted_bssid = to_omada(bssid)
                except ValueError:
                    continue
                ssid_rows.append(
                    {
                        "id": int(ids_now.get((band, ssid), 0)),
                        "ssid": ssid,
                        "bssid": formatted_bssid,
                        "clntNum": _nonneg_int_or_none(vap.get("clients")) or 0,
                    }
                )
            if ssid_rows:
                payload[f"ssidStats_{suffix}"] = ssid_rows
        return payload


class NorviClientSource:
    """Map ``wireless_clients`` from ``norvi-ap-ctl telemetry`` to ``WirelessClientState``.

    Note on Omada direction semantics (verified against Controller 6.3):
    * ``client_stats_payload`` maps ``WirelessClientState.rx_bytes`` -> ``down``
      (AP->STA download) and ``tx_bytes`` -> ``up`` (STA->AP upload).
    * ``tx_rate`` -> ``txR`` (downlink PHY kbps) and ``rx_rate`` -> ``rxR``
      (uplink PHY kbps).
    * Wired LAN clients are intentionally excluded because Omada 6.3
      ``ApClientImage`` aborts the inform batch if an EAP reports a client
      without a ``rid``.
    """

    def __init__(self, cache: NorviTelemetryCache) -> None:
        self._cache = cache

    def __call__(self) -> tuple[WirelessClientState, ...]:
        snap = self._cache.snapshot()
        if not snap:
            return ()
        raw_clients = snap.get("wireless_clients")
        if not isinstance(raw_clients, list):
            return ()
        by_mac: dict[str, WirelessClientState] = {}
        for item in raw_clients:
            if not isinstance(item, Mapping):
                continue
            raw_mac = item.get("mac")
            if not isinstance(raw_mac, str):
                continue
            try:
                mac = MacAddress(raw_mac).value
            except ValueError:
                continue
            radio = _CLIENT_BANDS.get(str(item.get("band") or ""))
            if radio is None:
                continue
            ssid = str(item.get("ssid") or "").strip() or None
            ipv4 = str(item.get("ip") or "").strip() or None
            vid = _pos_int_or_none(item.get("vlan_id"))
            rssi = _int_or_none(item.get("rssi_dbm"))
            snr = _nonneg_int_or_none(item.get("snr_db"))
            ap_tx_bytes = _nonneg_int_or_none(item.get("tx_bytes"))
            ap_rx_bytes = _nonneg_int_or_none(item.get("rx_bytes"))
            ap_tx_pkts = _nonneg_int_or_none(item.get("tx_packets"))
            ap_rx_pkts = _nonneg_int_or_none(item.get("rx_packets"))
            down_kbps = _pos_int_or_none(item.get("tx_rate_kbps")) or _pos_int_or_none(
                item.get("median_tx_kbps")
            )
            up_kbps = _pos_int_or_none(item.get("rx_rate_kbps")) or _pos_int_or_none(
                item.get("median_rx_kbps")
            )
            assoc_s = _nonneg_int_or_none(item.get("connected_s"))
            by_mac[mac] = WirelessClientState(
                mac=mac,
                wireless=True,
                ipv4=ipv4,
                ssid=ssid,
                radio=radio,
                rssi=rssi,
                snr=snr,
                vlan_id=vid,
                rx_bytes=ap_tx_bytes,
                tx_bytes=ap_rx_bytes,
                rx_packets=ap_tx_pkts,
                tx_packets=ap_rx_pkts,
                tx_rate=down_kbps,
                rx_rate=up_kbps,
                association_time=assoc_s,
            )
        return tuple(by_mac[m] for m in sorted(by_mac))
