"""Capabilities and SET_REQUEST reconciliation for Norvi RS700S SSH southbound.

Safety invariants:
* Primary untagged stock SSIDs (``wl0``/``wl1``/``wl2`` on ``br0``) are never
  mutated or disrupted; matching untagged primary WLAN intents must pass strict
  security compatibility validation (rejecting open/enterprise/isolation/hidden/
  11r/mismatched-PSK mutations) before recording Omada ``ssid_id``.
* Full validation across radios and WLANs (including fail-closed ``config-show``
  read of existing AP-local directives) completes before any key staging or
  configuration apply begins.
* Secondary VLAN-tagged SSIDs (VLAN 2-4094, up to 3 per band) stage PSKs under
  fresh generation-specific key names that never overwrite live active key
  files, validate the candidate config via ``config-validate``, apply atomically
  via ``config-apply``, clean up newly staged keys on failure, and retire old
  managed keys only after apply succeeds.
* All reconciliation mutations are serialized by an internal lock.
"""
from __future__ import annotations

from collections.abc import Mapping
import hashlib
import hmac
import logging
import re
import secrets
import threading
from typing import Any

from ....application.commands import ApplyDeviceConfigurationCommand
from ....application.configuration import ApplyConfigurationResult
from ....application.contracts import PlatformCapabilities
from ....contexts.clients.domain import ClientOperationCode, ClientRateConfig
from ....contexts.wireless.domain import RadioBand, RadioConfig, WirelessNetwork
from ....shared.domain import MacAddress
from .client import NorviSshClient, NorviSshError, NorviSshUnsupportedCommandError
from .telemetry import NorviTelemetryCache

log = logging.getLogger("open_omada.norvi_ssh.platform")

_BAND_NAME: dict[RadioBand, str] = {
    RadioBand.TWO_G: "2.4G",
    RadioBand.FIVE_G: "5G",
    RadioBand.SIX_G: "6G",
}
_BAND_RADIO: dict[RadioBand, str] = {
    RadioBand.TWO_G: "wl0",
    RadioBand.FIVE_G: "wl1",
    RadioBand.SIX_G: "wl2",
}
# Omada 6.3 ChannelWidth deviceValue codes (com.tplink.smb.omada.manager.constants.a.b):
# Auto: 4 (2.4G), 6 (5G/5G2), 8 (6G), plus legacy 0.
# Fixed: 2=20MHz, 3=40MHz, 5=80MHz, 7=160MHz, 9=240MHz, 10=320MHz.
_OMADA_AUTO_WIDTH_BY_BAND: dict[RadioBand, frozenset[int]] = {
    RadioBand.TWO_G: frozenset({0, 4}),
    RadioBand.FIVE_G: frozenset({0, 6}),
    RadioBand.SIX_G: frozenset({0, 8}),
}
_OMADA_WIDTH_MHZ: dict[int, int] = {
    2: 20,
    3: 40,
    5: 80,
    7: 160,
    9: 240,
    10: 320,
}
# Omada 6.3 sends the AP's advertised maxPower in WirelessBasicConfig.txPower
# even when txPowerLevel=4 (Auto), as txPowerLevel is not an ECSP wire field.
_BAND_DEFAULT_MAX_TX_POWER: dict[RadioBand, int] = {
    RadioBand.TWO_G: 25,
    RadioBand.FIVE_G: 25,
    RadioBand.SIX_G: 23,
}
_PRESERVED_PREFIXES = (
    "LANPORT|",
    "ROAM_PEER|",
    "HAPD_EXTRA|",
    "RADIUS|",
    "STEER_VAP|",
    "GUEST_VAP|",
    "TRUSTED_MAC|",
    "STEER_MAC|",
)
_PRESERVED_KV_PREFIXES = ("UPLINK_IF=", "GUARD_8021Q=", "WATCH_INTERVAL=", "STEER_POLICY=")
_MANAGED_KEY_PATH_RE = re.compile(r"^/data/norvi/keys/(omada_[A-Za-z0-9_.-]+)$")
_MAX_SECONDARY_PER_BAND = 3


def norvi_ssh_capabilities() -> PlatformCapabilities:
    return PlatformCapabilities(
        platform="norvi-ssh",
        radio_bands=(RadioBand.TWO_G, RadioBand.FIVE_G, RadioBand.SIX_G),
        max_ssids=4,
        supports_wlan_config=True,
        supports_wpa2_psk=True,
        supports_wpa3_psk=True,
        supports_wpa_enterprise=False,
        supports_radius=False,
        supports_ssid_vlan=True,
        supports_dynamic_vlan=False,
        supports_management_vlan=False,
        supports_portal=False,
        supports_dhcp_tracking=True,
        supports_option82=False,
        supports_led_control=True,
        supports_client_operations=True,
        supports_client_rate_limits=True,
    )


def _staged_key_name(radio: str, slot: int, ssid: str, generation: str) -> str:
    digest = hashlib.sha256(ssid.encode("utf-8")).hexdigest()[:10]
    return f"omada_{radio}_s{slot}_{digest}_{generation}"


def _deterministic_mobility_domain(ssid: str) -> str:
    return hashlib.sha256(ssid.encode("utf-8")).hexdigest()[:4]


def _extract_managed_key_names(lines: list[str]) -> set[str]:
    names: set[str] = set()
    for line in lines:
        stripped = line.strip()
        if not stripped.startswith("VAP|"):
            continue
        parts = stripped.split("|")
        if len(parts) >= 9:
            match = _MANAGED_KEY_PATH_RE.fullmatch(parts[8].strip())
            if match:
                names.add(match.group(1))
    return names


def _safe_error_label(exc: Exception) -> str:
    if isinstance(exc, NorviSshError):
        return str(exc)
    return type(exc).__name__


def _validate_primary_security(
    wlan: WirelessNetwork,
    *,
    primary_psk_sha256: str | None = None,
) -> str | None:
    """Validate that an untagged primary SSID matches read-only stock WPA-PSK constraints."""
    sec = wlan.security
    label = f"primary {wlan.name!r} on {wlan.band.value}"
    if (
        sec.radius_profile_id
        or sec.radius_auth
        or sec.radius_accounting
        or sec.radius_mac_auth
    ):
        return f"RADIUS/WPA-Enterprise on {label} unsupported on norvi-ssh"
    if sec.security_mode not in (None, 3):
        return f"securityMode={sec.security_mode} on {label} unsupported on norvi-ssh"
    for field_name, value in (
        ("authType", sec.auth_type),
        ("wpaVer", sec.wpa_version),
        ("wpaCipher", sec.wpa_cipher),
    ):
        if value not in (None, 0):
            return f"{field_name}={value} on {label} unsupported on norvi-ssh"
    if sec.fast_roaming:
        return f"fastTransition.enable11r=True on {label} unsupported on norvi-ssh"
    if sec.psk_key is not None:
        if not primary_psk_sha256:
            return (
                f"unverified primary PSK on {label} unsupported on norvi-ssh "
                "(configure OMADA_NORVI_PRIMARY_PSK_SHA256 to verify read-only primary)"
            )
        got = hashlib.sha256(sec.psk_key.reveal().encode("utf-8")).hexdigest().lower()
        if not hmac.compare_digest(got, primary_psk_sha256.lower()):
            return f"primary PSK mutation on {label} unsupported on norvi-ssh"
    return None


def _resolve_secondary_security(wlan: WirelessNetwork) -> tuple[str | None, str | None]:
    """Return ``(norvi_sec, error_or_none)`` for a secondary VLAN VAP."""
    sec = wlan.security
    label = f"for {wlan.name!r} on {wlan.band.value}"
    if (
        sec.radius_profile_id
        or sec.radius_auth
        or sec.radius_accounting
        or sec.radius_mac_auth
    ):
        return None, f"RADIUS/WPA-Enterprise {label} unsupported on norvi-ssh"
    if sec.security_mode == 0:
        if wlan.band is RadioBand.SIX_G:
            return None, f"open securityMode=0 on 6G {label} unsupported (WPA3-SAE required)"
        if sec.psk_key is not None:
            return None, f"pskKey with securityMode=0 {label} invalid"
        return "open", None
    if sec.security_mode == 3:
        if sec.psk_key is None or not sec.psk_key.reveal():
            return None, f"missing pskKey for WPA-PSK {label}"
        psk_ver = sec.psk_version
        pmf = sec.pmf_mode
        if wlan.band is RadioBand.SIX_G:
            if psk_ver not in (None, 0, 3, 4, 5) or pmf == 0:
                return None, f"6G SSID {label} requires WPA3-SAE with PMF"
            return "wpa3", None
        if psk_ver == 4 or pmf == 2:
            return "wpa3", None
        if psk_ver == 5 or pmf == 1:
            return "wpa23", None
        return "wpa2", None
    return None, f"securityMode={sec.security_mode} {label} unsupported on norvi-ssh"


class NorviSshPlatformPort:
    """Reconcile Omada SET_REQUEST platform and device-command intents via ``norvi-ap-ctl``."""

    def __init__(
        self,
        client: NorviSshClient,
        cache: NorviTelemetryCache,
        *,
        ssid_ids: dict[tuple[str, str], int] | None = None,
        primary_psk_sha256: str | None = None,
        persist_commands: bool = False,
    ) -> None:
        self._client = client
        self._cache = cache
        self._ssid_ids = ssid_ids if ssid_ids is not None else {}
        self._primary_psk_sha256 = primary_psk_sha256
        self._persist_commands = bool(persist_commands)
        self._lock = threading.RLock()

    def reconcile(
        self,
        update: ApplyDeviceConfigurationCommand,
        capabilities: PlatformCapabilities,
    ) -> ApplyConfigurationResult:
        """Reconcile platform configuration (radios, WLANs/VLANs, management VLAN, portal)."""
        with self._lock:
            errors: list[str] = []

            mv = update.management_vlan
            if mv is not None and mv.enabled and mv.vlan_id not in (None, 0, 1):
                errors.append("management vlan unsupported on norvi-ssh")
            if update.portal_configs:
                errors.append("captive portal unsupported on norvi-ssh")
            if update.portal_free_policy is not None and (
                update.portal_free_policy.layer2_rules or update.portal_free_policy.url_rules
            ):
                if any(w.portal.enabled for w in update.wlans):
                    errors.append("portalFreePolicyConfig unsupported on norvi-ssh")

            if errors:
                return ApplyConfigurationResult(False, changed=False, error="; ".join(errors))

            needs_snap = bool(update.radios or update.wlans)
            snap = self._cache.snapshot() if needs_snap else None

            # Validate ALL platform sections completely before staging keys or applying changes.
            if update.radios:
                errors.extend(self._validate_radios(update.radios, snap))
            if errors:
                return ApplyConfigurationResult(False, changed=False, error="; ".join(errors))

            changed = False
            if update.wlans:
                wlan_res = self._reconcile_wlans(update.wlans, snap)
                changed = wlan_res.changed
                if not wlan_res.applied:
                    errors.append(wlan_res.error)

            if changed:
                self._cache.invalidate()

            clean_errors = [e for e in errors if e]
            return ApplyConfigurationResult(
                applied=not clean_errors,
                changed=changed,
                error="; ".join(clean_errors),
            )

    def reconcile_commands(
        self,
        update: ApplyDeviceConfigurationCommand,
        capabilities: PlatformCapabilities,
    ) -> ApplyConfigurationResult:
        """Reconcile command-like intents (LED, client kick/block/unblock, client rate limits)."""
        with self._lock:
            errors: list[str] = []
            if update.client_configs:
                errors.append("portal clientConfig unsupported on norvi-ssh")
            if update.wifi_control_led is not None:
                if update.wifi_control_led.enabled is False or update.wifi_control_led.is_pressed:
                    errors.append("wifiControlLed mutation unsupported on norvi-ssh")
            if errors:
                return ApplyConfigurationResult(False, changed=False, error="; ".join(errors))

            changed = False
            snap = self._cache.snapshot() if update.client_rate_config is not None else None

            if update.led is not None:
                led_res = self._reconcile_led(update)
                changed = changed or led_res.changed
                if not led_res.applied:
                    errors.append(led_res.error)

            if update.client_operations:
                op_res = self._reconcile_client_operations(update)
                changed = changed or op_res.changed
                if not op_res.applied:
                    errors.append(op_res.error)

            if update.client_rate_config is not None:
                rate_res = self._reconcile_client_rates(update.client_rate_config, snap)
                changed = changed or rate_res.changed
                if not rate_res.applied:
                    errors.append(rate_res.error)

            if changed:
                self._cache.invalidate()

            clean_errors = [e for e in errors if e]
            return ApplyConfigurationResult(
                applied=not clean_errors,
                changed=changed,
                error="; ".join(clean_errors),
            )

    def _validate_radios(
        self,
        radios: tuple[RadioConfig, ...],
        snap: Mapping[str, Any] | None,
    ) -> list[str]:
        errors: list[str] = []
        live_by_band: dict[str, Mapping[str, Any]] = {}
        if snap and isinstance(snap.get("radios"), list):
            for r in snap["radios"]:
                if isinstance(r, Mapping) and isinstance(r.get("band"), str):
                    live_by_band[r["band"]] = r

        for radio in radios:
            band_name = _BAND_NAME.get(radio.band)
            if band_name is None:
                errors.append(f"radio band {radio.band.value} unsupported on norvi-ssh")
                continue
            live = live_by_band.get(band_name, {})
            if radio.enabled is False:
                errors.append(f"radioEnable=False on {band_name} unsupported on norvi-ssh")
            if radio.channel not in (None, 0):
                live_ch = live.get("channel")
                if live_ch != radio.channel:
                    errors.append(
                        f"channel={radio.channel} on {band_name} unsupported on norvi-ssh "
                        f"(live channel is {live_ch})"
                    )
            if radio.channel_width is not None:
                auto_widths = _OMADA_AUTO_WIDTH_BY_BAND.get(radio.band, frozenset({0}))
                if radio.channel_width not in auto_widths:
                    expected_w = _OMADA_WIDTH_MHZ.get(radio.channel_width)
                    live_w = live.get("width_mhz")
                    if expected_w is None or live_w != expected_w:
                        errors.append(
                            f"chanWidth={radio.channel_width} on {band_name} unsupported on norvi-ssh"
                        )
            if radio.tx_power not in (None, 0):
                default_max = _BAND_DEFAULT_MAX_TX_POWER.get(radio.band)
                live_txp_raw = live.get("txpower_dbm")
                live_txp = (
                    int(round(live_txp_raw))
                    if isinstance(live_txp_raw, (int, float))
                    and not isinstance(live_txp_raw, bool)
                    else None
                )
                if radio.tx_power != default_max and (
                    live_txp is None or radio.tx_power != live_txp
                ):
                    errors.append(
                        f"txPower={radio.tx_power} on {band_name} unsupported on norvi-ssh"
                    )
            if radio.channel_limit:
                errors.append(f"channelLimit=True on {band_name} unsupported on norvi-ssh")
            if radio.wireless_mode not in (None, 0, -2):
                errors.append(
                    f"wirelessMode={radio.wireless_mode} on {band_name} unsupported on norvi-ssh"
                )
        return errors

    def _read_existing_config_fail_closed(self) -> tuple[list[str] | None, str | None, bool]:
        """Read ``/data/norvi/vlan-ap.conf`` via ``config-show``; fail closed on any error.

        Returns ``(lines_or_none, error_or_none, is_unsupported_cmd)``.
        """
        try:
            existing = self._client.config_show()
        except NorviSshUnsupportedCommandError as exc:
            return None, f"cannot read existing norvi-vlan-ap config: {_safe_error_label(exc)}", True
        except Exception as exc:
            return None, f"cannot read existing norvi-vlan-ap config: {_safe_error_label(exc)}", False
        if not isinstance(existing, Mapping) or existing.get("ok") is not True:
            return None, "malformed config-show response; refusing to overwrite local config", False
        exists = existing.get("exists")
        if exists is False:
            return [], None, False
        if exists is not True:
            return None, "missing 'exists' flag in config-show response; refusing to overwrite", False
        raw_lines = existing.get("lines")
        if not isinstance(raw_lines, list) or not all(isinstance(x, str) for x in raw_lines):
            return None, "invalid 'lines' list in config-show response; refusing to overwrite", False
        return list(raw_lines), None, False

    def _cleanup_staged_keys(self, staged_keys: list[str]) -> None:
        for key_name in staged_keys:
            try:
                self._client.psk_del(key_name)
            except Exception:
                log.warning("norvi-ssh rollback failed to remove staged key %s", key_name)

    def _commit_ssid_ids(
        self,
        reconciled_bands: set[str],
        matched_ids: list[tuple[str, str, int]],
    ) -> None:
        for key in list(self._ssid_ids):
            if key[0] in reconciled_bands:
                self._ssid_ids.pop(key, None)
        for band_name, ssid_name, sid in matched_ids:
            self._ssid_ids[(band_name, ssid_name)] = sid

    def _reconcile_wlans(
        self,
        wlans: tuple[WirelessNetwork, ...],
        snap: Mapping[str, Any] | None,
    ) -> ApplyConfigurationResult:
        primary_by_band: dict[str, str] = {}
        if snap and isinstance(snap.get("vaps"), list):
            for vap in snap["vaps"]:
                if (
                    isinstance(vap, Mapping)
                    and vap.get("is_primary") is True
                    and isinstance(vap.get("band"), str)
                    and isinstance(vap.get("ssid"), str)
                ):
                    primary_by_band[vap["band"]] = vap["ssid"]

        errors: list[str] = []
        secondary_by_band: dict[RadioBand, list[tuple[WirelessNetwork, str]]] = {}
        matched_ids: list[tuple[str, str, int]] = []
        reconciled_bands: set[str] = set()

        for wlan in wlans:
            band_name = _BAND_NAME.get(wlan.band)
            label = f"for {wlan.name!r} on {wlan.band.value}"
            if band_name is None:
                errors.append(f"SSID band {wlan.band.value} unsupported on norvi-ssh")
                continue
            reconciled_bands.add(band_name)
            if wlan.operation not in (None, 1):
                errors.append(f"WLAN operation={wlan.operation} {label} unsupported on norvi-ssh")
                continue
            if wlan.portal.enabled:
                errors.append(f"captive portal {label} unsupported on norvi-ssh")
                continue
            if wlan.vlan.dynamic_vlan_mode not in (None, 0):
                errors.append(f"dynamic VLAN {label} unsupported on norvi-ssh")
                continue
            if wlan.vlan.vlan_pool_ids:
                errors.append(f"VLAN pools {label} unsupported on norvi-ssh")
                continue
            if wlan.vlan.dhcp_option82 is not None and wlan.vlan.dhcp_option82.enabled:
                errors.append(f"DHCP Option 82 {label} unsupported on norvi-ssh")
                continue

            vid = wlan.vlan.vlan_id
            if vid == 1:
                errors.append(
                    f"explicit VLAN 1 {label} unsupported on norvi-ssh "
                    "(use untagged for primary or VLAN 2-4094 for secondary)"
                )
                continue

            # Primary untagged SSID (stock primary on br0) — validate strictly, never mutate
            if vid in (None, 0):
                live_primary = primary_by_band.get(band_name)
                if live_primary is None or wlan.name != live_primary:
                    errors.append(
                        f"untagged SSID {wlan.name!r} on {band_name} does not match stock "
                        f"primary {live_primary!r}; secondary SSIDs require VLAN 2-4094"
                    )
                    continue
                if wlan.client_isolation:
                    errors.append(f"ssidIsolation=True on primary {label} unsupported on norvi-ssh")
                    continue
                if wlan.broadcast is False:
                    errors.append(f"hidden primary SSID {label} unsupported on norvi-ssh")
                    continue
                sec_err = _validate_primary_security(
                    wlan, primary_psk_sha256=self._primary_psk_sha256
                )
                if sec_err is not None:
                    errors.append(sec_err)
                    continue
                if wlan.ssid_id is not None:
                    matched_ids.append((band_name, wlan.name, int(wlan.ssid_id)))
                continue

            # Secondary VLAN-tagged VAP (2..4094)
            sec_mode, sec_err = _resolve_secondary_security(wlan)
            if sec_err is not None or sec_mode is None:
                errors.append(sec_err or f"invalid security {label}")
                continue
            secondary_by_band.setdefault(wlan.band, []).append((wlan, sec_mode))
            if wlan.ssid_id is not None:
                matched_ids.append((band_name, wlan.name, int(wlan.ssid_id)))

        for band, items in secondary_by_band.items():
            if len(items) > _MAX_SECONDARY_PER_BAND:
                errors.append(
                    f"{_BAND_NAME[band]} has {len(items)} secondary VLAN SSIDs "
                    f"(max {_MAX_SECONDARY_PER_BAND} per radio on BCM6813)"
                )

        if errors:
            return ApplyConfigurationResult(False, changed=False, error="; ".join(errors))

        has_secondary = any(secondary_by_band.values())
        control_state = snap.get("control_state") if isinstance(snap, Mapping) else None
        live_vlan_ap_enabled = (
            control_state.get("vlan_ap_enabled")
            if isinstance(control_state, Mapping)
            else None
        )
        live_vaps = snap.get("vaps") if isinstance(snap, Mapping) else None
        live_has_only_primary_vaps = (
            isinstance(live_vaps, list)
            and bool(live_vaps)
            and all(isinstance(v, Mapping) and v.get("is_primary") is True for v in live_vaps)
        )

        # Fail closed if existing AP-local configuration cannot be read reliably before
        # any mutation or disable check. When Omada requests only the stock primary SSID
        # and live telemetry explicitly confirms VLAN-AP mode is disabled with zero
        # secondary VAPs active, tolerate an unavailable config-show (e.g. v1.0.1-omada
        # rc=127) as a read-only no-op without modifying /data/norvi/vlan-ap.conf.
        existing_lines, read_err, is_unsupported_cmd = self._read_existing_config_fail_closed()
        if read_err is not None or existing_lines is None:
            if (
                is_unsupported_cmd
                and not has_secondary
                and live_vlan_ap_enabled is False
                and live_has_only_primary_vaps
            ):
                log.warning(
                    "norvi-ssh config-show unsupported on AP firmware (%s), but no secondary "
                    "VLAN SSIDs are requested and persisted telemetry confirms vlan_ap_enabled=false "
                    "with primary-only VAPs; completing read-only primary reconciliation without "
                    "touching AP config",
                    read_err,
                )
                self._commit_ssid_ids(reconciled_bands, matched_ids)
                return ApplyConfigurationResult(True, changed=False)
            return ApplyConfigurationResult(False, changed=False, error=read_err or "config read failed")

        preserved_kv: dict[str, str] = {
            "UPLINK_IF": "eth0",
            "GUARD_8021Q": "1",
            "WATCH_INTERVAL": "15",
        }
        preserved_extra: list[str] = []
        existing_enabled = False
        for raw_line in existing_lines:
            stripped = raw_line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if stripped == "ENABLED=1":
                existing_enabled = True
            elif stripped.startswith(_PRESERVED_KV_PREFIXES) and "=" in stripped:
                k, v = stripped.split("=", 1)
                preserved_kv[k] = v
            elif stripped.startswith(_PRESERVED_PREFIXES):
                preserved_extra.append(stripped)

        has_local_vlan_state = any(
            line.startswith(("LANPORT|", "STEER_VAP|", "GUEST_VAP|")) for line in preserved_extra
        )
        has_existing_managed_vaps = any(
            line.strip().startswith("VAP|") for line in existing_lines
        )

        if not has_secondary and not has_local_vlan_state and not existing_enabled:
            self._commit_ssid_ids(reconciled_bands, matched_ids)
            return ApplyConfigurationResult(True, changed=False)

        # Preserve AP-local declarative single-SSID MAC-steering and LANPORT configs
        # untouched when Omada requests primary-only WLANs and no Omada-managed VAPs
        # need removal.
        if (
            not has_secondary
            and existing_enabled
            and has_local_vlan_state
            and not has_existing_managed_vaps
        ):
            self._commit_ssid_ids(reconciled_bands, matched_ids)
            return ApplyConfigurationResult(True, changed=False)

        steer_slots_used: set[tuple[str, int]] = set()
        vlans: set[int] = set()
        for line in preserved_extra:
            parts = line.split("|")
            if line.startswith("LANPORT|") and len(parts) >= 3 and parts[2].isdigit():
                vlans.add(int(parts[2]))
            elif line.startswith("STEER_MAC|") and len(parts) >= 3 and parts[2].isdigit():
                vlans.add(int(parts[2]))
            elif line.startswith(("STEER_VAP|", "GUEST_VAP|")) and len(parts) >= 4:
                if parts[2].isdigit():
                    steer_slots_used.add((parts[1], int(parts[2])))
                if parts[3].isdigit():
                    vlans.add(int(parts[3]))

        for band in (RadioBand.TWO_G, RadioBand.FIVE_G, RadioBand.SIX_G):
            radio = _BAND_RADIO[band]
            for slot, (wlan, _sec_mode) in enumerate(secondary_by_band.get(band, ()), start=1):
                if (radio, slot) in steer_slots_used:
                    return ApplyConfigurationResult(
                        False,
                        changed=False,
                        error=(
                            f"secondary SSID {wlan.name!r} on {radio}.{slot} conflicts with "
                            f"AP-local STEER_VAP/GUEST_VAP on {radio}.{slot}"
                        ),
                    )

        old_managed_keys = _extract_managed_key_names(existing_lines)
        generation = secrets.token_hex(4)
        staged_keys: list[str] = []

        vap_lines: list[str] = []
        roam_lines: list[str] = []
        for band in (RadioBand.TWO_G, RadioBand.FIVE_G, RadioBand.SIX_G):
            radio = _BAND_RADIO[band]
            for slot, (wlan, sec_mode) in enumerate(secondary_by_band.get(band, ()), start=1):
                assert wlan.vlan.vlan_id is not None
                vid = int(wlan.vlan.vlan_id)
                vlans.add(vid)
                key_path = "-"
                if sec_mode != "open":
                    assert wlan.security.psk_key is not None
                    key_name = _staged_key_name(radio, slot, wlan.name, generation)
                    # Track before remote call so an ambiguous timeout still cleans up any created file.
                    staged_keys.append(key_name)
                    try:
                        staged = self._client.psk_set(key_name, wlan.security.psk_key.reveal())
                    except Exception as exc:
                        self._cleanup_staged_keys(staged_keys)
                        return ApplyConfigurationResult(
                            False,
                            changed=False,
                            error=f"psk-set failed for {wlan.name!r}: {_safe_error_label(exc)}",
                        )
                    key_path = str(staged.get("path") or f"/data/norvi/keys/{key_name}")
                isolate = 1 if wlan.client_isolation else 0
                hidden = 1 if wlan.broadcast is False else 0
                vap_lines.append(
                    f"VAP|{radio}|{slot}|{vid}|{sec_mode}|{isolate}|{hidden}|{wlan.name}|{key_path}"
                )
                if wlan.security.fast_roaming:
                    md = _deterministic_mobility_domain(wlan.name)
                    roam_lines.append(f"ROAM|{radio}.{slot}|1|1|1|{md}|0")

        enabled_flag = 1 if (has_secondary or has_local_vlan_state) else 0
        out_lines = [
            f"ENABLED={enabled_flag}",
            f"UPLINK_IF={preserved_kv['UPLINK_IF']}",
            f"GUARD_8021Q={preserved_kv['GUARD_8021Q']}",
            f"WATCH_INTERVAL={preserved_kv['WATCH_INTERVAL']}",
        ]
        if "STEER_POLICY" in preserved_kv:
            out_lines.append(f"STEER_POLICY={preserved_kv['STEER_POLICY']}")
        for vid in sorted(vlans):
            out_lines.append(f"VLAN|{vid}")
        out_lines.extend(vap_lines)
        out_lines.extend(roam_lines)
        out_lines.extend(preserved_extra)
        rendered = "\n".join(out_lines) + "\n"

        existing_norm = "\n".join(
            line.strip()
            for line in existing_lines
            if line.strip() and not line.strip().startswith("#")
        )
        new_norm = "\n".join(out_lines)
        if existing_norm == new_norm and not has_secondary:
            self._commit_ssid_ids(reconciled_bands, matched_ids)
            return ApplyConfigurationResult(True, changed=False)

        # Validate complete candidate configuration before applying; roll back staged keys cleanly.
        try:
            self._client.config_validate(rendered)
        except Exception as exc:
            self._cleanup_staged_keys(staged_keys)
            return ApplyConfigurationResult(
                False,
                changed=False,
                error=f"norvi-ap-ctl config-validate failed: {_safe_error_label(exc)}",
            )

        try:
            self._client.config_apply(rendered)
        except Exception as exc:
            # Outcome of config-apply may be ambiguous (e.g. dropped SSH reply after apply succeeded).
            # Re-read live config before deleting any staged key so active keys are never removed.
            live_lines, live_err, _ = self._read_existing_config_fail_closed()
            if live_err is None and live_lines is not None:
                live_keys = _extract_managed_key_names(live_lines)
                unreferenced = [k for k in staged_keys if k not in live_keys]
                self._cleanup_staged_keys(unreferenced)
            else:
                log.warning(
                    "norvi-ssh config-apply failed and live config could not be re-read; "
                    "retaining staged keys to avoid deleting potentially active credentials"
                )
            return ApplyConfigurationResult(
                False,
                changed=False,
                error=f"norvi-ap-ctl config-apply failed: {_safe_error_label(exc)}",
            )

        # Commit ssid_ids and retire obsolete managed keys ONLY after config-apply succeeded.
        self._commit_ssid_ids(reconciled_bands, matched_ids)
        staged_set = set(staged_keys)
        for obsolete in sorted(old_managed_keys - staged_set):
            try:
                self._client.psk_del(obsolete)
            except Exception:
                log.warning("norvi-ssh failed to retire obsolete key %s", obsolete)

        return ApplyConfigurationResult(True, changed=True)

    def _reconcile_led(self, update: ApplyDeviceConfigurationCommand) -> ApplyConfigurationResult:
        led = update.led
        if led is None:
            return ApplyConfigurationResult(True, changed=False)
        try:
            if led.locate is True:
                self._client.led("locate")
                return ApplyConfigurationResult(True, changed=True)
            if led.enabled is False:
                self._client.led("off", persist=self._persist_commands)
                return ApplyConfigurationResult(True, changed=True)
            if led.enabled is True:
                self._client.led("on", persist=self._persist_commands)
                return ApplyConfigurationResult(True, changed=True)
            if led.locate is False:
                self._client.led("restore")
                return ApplyConfigurationResult(True, changed=True)
        except Exception as exc:
            return ApplyConfigurationResult(
                False, changed=False, error=f"LED update failed: {_safe_error_label(exc)}"
            )
        return ApplyConfigurationResult(True, changed=False)

    def _reconcile_client_operations(
        self,
        update: ApplyDeviceConfigurationCommand,
    ) -> ApplyConfigurationResult:
        changed = False
        for op in update.client_operations:
            if op.wireless is False:
                return ApplyConfigurationResult(
                    False, changed=changed, error="wired client operations unsupported on norvi-ssh"
                )
            try:
                mac = MacAddress(op.client_mac).value
            except ValueError:
                return ApplyConfigurationResult(
                    False, changed=changed, error=f"invalid client MAC: {op.client_mac!r}"
                )
            code = op.operation_code
            try:
                if code is ClientOperationCode.RECONNECT:
                    self._client.kick(mac)
                    changed = True
                elif code is ClientOperationCode.BLOCK:
                    self._client.block(mac, persist=self._persist_commands)
                    changed = True
                elif code is ClientOperationCode.UNBLOCK:
                    self._client.unblock(mac)
                    changed = True
                else:
                    return ApplyConfigurationResult(
                        False,
                        changed=changed,
                        error=f"client operation {op.operation!r} unsupported on norvi-ssh",
                    )
            except Exception as exc:
                return ApplyConfigurationResult(
                    False,
                    changed=changed,
                    error=f"client operation failed for {mac}: {_safe_error_label(exc)}",
                )
        return ApplyConfigurationResult(True, changed=changed)

    def _reconcile_client_rates(
        self,
        rate_config: ClientRateConfig,
        snap: Mapping[str, Any] | None,
    ) -> ApplyConfigurationResult:
        current_macs: set[str] = set()
        if snap and isinstance(snap.get("control_state"), Mapping):
            rl = snap["control_state"].get("rate_limits")
            if isinstance(rl, Mapping) and isinstance(rl.get("clients"), list):
                for item in rl["clients"]:
                    if isinstance(item, Mapping) and isinstance(item.get("mac"), str):
                        try:
                            current_macs.add(MacAddress(item["mac"]).value)
                        except ValueError:
                            pass

        desired: dict[str, tuple[int, int]] = {}
        for limit in rate_config.limits:
            try:
                mac = MacAddress(limit.mac).value
            except ValueError:
                return ApplyConfigurationResult(
                    False, changed=False, error=f"invalid rate-limit MAC: {limit.mac!r}"
                )
            down = limit.down or 0
            up = limit.up or 0
            if down < 0 or up < 0:
                return ApplyConfigurationResult(
                    False, changed=False, error=f"negative rate limit for {mac}"
                )
            if rate_config.action != 0 and (down > 0 or up > 0):
                desired[mac] = (down, up)

        changed = False
        try:
            to_clear = (
                {MacAddress(lim.mac).value for lim in rate_config.limits}
                if rate_config.action == 0
                else (current_macs - set(desired))
            )
            for mac in sorted(to_clear):
                self._client.ratelimit_client_clear(mac)
                changed = True
            for mac, (down, up) in sorted(desired.items()):
                self._client.ratelimit_client(mac, down, up, persist=self._persist_commands)
                changed = True
        except Exception as exc:
            return ApplyConfigurationResult(
                False,
                changed=changed,
                error=f"client rate-limit update failed: {_safe_error_label(exc)}",
            )
        return ApplyConfigurationResult(True, changed=changed)


class NorviSshCommandPort:
    """Adapter exposing ``reconcile_commands`` as a ``ConfigurationPort`` for ``command_ports``."""

    def __init__(self, platform_port: NorviSshPlatformPort) -> None:
        self._platform_port = platform_port

    def reconcile(
        self,
        update: ApplyDeviceConfigurationCommand,
        capabilities: PlatformCapabilities,
    ) -> ApplyConfigurationResult:
        return self._platform_port.reconcile_commands(update, capabilities)
