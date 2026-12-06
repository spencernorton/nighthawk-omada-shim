"""Hardened OpenSSH transport for invoking ``norvi-ap-ctl`` on RS700S APs.

Design guarantees:
* Exclusive host-key pinning (``-F /dev/null``, ``GlobalKnownHostsFile=/dev/null``,
  ``KnownHostsCommand=none``, ``VerifyHostKeyDNS=no``, ``StrictHostKeyChecking=yes``,
  explicit ``UserKnownHostsFile``) and key-only auth (``BatchMode=yes``,
  ``IdentitiesOnly=yes``).
* Optional OpenSSH ``ControlMaster`` multiplexing isolated per
  ``(host, port, username, identity_file, known_hosts_file)`` inside a verified
  ``0700`` private directory (automatically disabled if permissions cannot be
  guaranteed).
* Secrets (WPA passphrases, declarative configs) travel strictly over ``stdin``;
  raw remote stdout/stderr and error strings are never copied into exceptions or
  controller-visible diagnostics.
* Every argument token is validated against strict allowlists before building
  the remote ``/usr/sbin/norvi-ap-ctl`` invocation.
"""
from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import threading
from typing import Any

from ....shared.domain import MacAddress

_SAFE_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.:-]{0,252}$")
_SAFE_USER_RE = re.compile(r"^[A-Za-z0-9_.-]{1,32}$")
_SAFE_KEY_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_SAFE_IFACE_RE = re.compile(r"^wl[0-2](?:\.[1-3])?$")

_ALLOWED_LED_MODES = frozenset({"on", "off", "locate", "restore", "status"})
_ALLOWED_REJECT_STAGES = frozenset({"validate", "apply", "auth", "lock", "runtime", "input"})


class NorviSshError(RuntimeError):
    """Raised when an SSH ``norvi-ap-ctl`` invocation fails or returns invalid JSON."""


class NorviSshUnsupportedCommandError(NorviSshError):
    """Raised when remote ``norvi-ap-ctl`` exits 127 (subcommand handler absent)."""


@dataclass(frozen=True)
class CommandOutput:
    returncode: int
    stdout: str
    stderr: str


SshRunner = Callable[[Sequence[str], str | None, float], CommandOutput]


def _default_runner(argv: Sequence[str], stdin_text: str | None, timeout: float) -> CommandOutput:
    try:
        completed = subprocess.run(
            list(argv),
            input=stdin_text,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise NorviSshError(f"norvi-ssh command timed out after {timeout:.1f}s") from exc
    except OSError as exc:
        raise NorviSshError(f"failed to execute ssh binary: {type(exc).__name__}") from exc
    return CommandOutput(completed.returncode, completed.stdout, completed.stderr)


def _validate_host(host: str) -> str:
    value = host.strip()
    if not value or not _SAFE_HOST_RE.fullmatch(value):
        raise ValueError(f"invalid SSH host: {host!r}")
    return value


def _validate_user(username: str) -> str:
    value = username.strip()
    if not value or not _SAFE_USER_RE.fullmatch(value):
        raise ValueError(f"invalid SSH username: {username!r}")
    return value


def _validate_key_name(name: str) -> str:
    if not _SAFE_KEY_NAME_RE.fullmatch(name) or name in {".", ".."} or ".." in name:
        raise ValueError(f"invalid norvi key name: {name!r}")
    return name


def _validate_nonneg_int(value: int, *, label: str, maximum: int = 10_000_000) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= maximum:
        raise ValueError(f"{label} must be an integer in [0, {maximum}], got {value!r}")
    return value


def _secure_control_socket_path(
    base_dir: Path,
    *,
    host: str,
    port: int,
    username: str,
    identity_file: Path,
    known_hosts_file: Path,
) -> Path | None:
    """Create/verify a private 0700 directory without following symlinks and return a per-destination socket template."""
    try:
        try:
            os.mkdir(base_dir, 0o700)
        except FileExistsError:
            pass
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(base_dir, flags)
        try:
            st = os.fstat(fd)
            if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
                return None
            if (st.st_mode & 0o077) != 0:
                os.fchmod(fd, 0o700)
                st = os.fstat(fd)
                if (st.st_mode & 0o077) != 0:
                    return None
        finally:
            os.close(fd)
    except OSError:
        return None
    scope = "\0".join(
        (
            host,
            str(port),
            username,
            str(identity_file),
            str(known_hosts_file),
        )
    )
    digest = hashlib.sha256(scope.encode("utf-8")).hexdigest()[:16]
    # Keep Unix domain socket path comfortably below Linux's 108-byte sun_path limit.
    candidate = base_dir / f"c-{digest}-%C"
    if len(str(candidate)) > 96:
        candidate = base_dir / f"c-{digest}"
    if len(str(candidate)) > 96:
        return None
    return candidate


class NorviSshClient:
    """Typed client for ``/usr/sbin/norvi-ap-ctl`` over pinned OpenSSH."""

    def __init__(
        self,
        host: str,
        *,
        port: int = 2222,
        username: str = "admin",
        identity_file: Path,
        known_hosts_file: Path,
        ssh_binary: str = "ssh",
        connect_timeout_s: int = 5,
        read_timeout_s: float = 12.0,
        write_timeout_s: float = 45.0,
        control_path: Path | None = None,
        control_persist_s: int = 120,
        runner: SshRunner | None = None,
    ) -> None:
        self._host = _validate_host(host)
        if isinstance(port, bool) or not (1 <= int(port) <= 65535):
            raise ValueError(f"invalid SSH port: {port!r}")
        self._port = int(port)
        self._username = _validate_user(username)
        self._identity_file = Path(identity_file)
        self._known_hosts_file = Path(known_hosts_file)
        self._ssh_binary = ssh_binary
        self._connect_timeout_s = max(1, int(connect_timeout_s))
        self._read_timeout_s = max(1.0, float(read_timeout_s))
        self._write_timeout_s = max(1.0, float(write_timeout_s))
        self._control_socket: Path | None = (
            _secure_control_socket_path(
                Path(control_path),
                host=self._host,
                port=self._port,
                username=self._username,
                identity_file=self._identity_file,
                known_hosts_file=self._known_hosts_file,
            )
            if control_path is not None
            else None
        )
        self._control_persist_s = max(10, int(control_persist_s))
        self._runner = runner or _default_runner
        self._lock = threading.RLock()

    @property
    def host(self) -> str:
        return self._host

    @property
    def control_socket(self) -> Path | None:
        return self._control_socket

    def _build_argv(self, remote_command: str) -> list[str]:
        argv = [
            self._ssh_binary,
            "-F",
            "/dev/null",
            "-p",
            str(self._port),
            "-i",
            str(self._identity_file),
            "-o",
            "BatchMode=yes",
            "-o",
            "IdentitiesOnly=yes",
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            f"UserKnownHostsFile={self._known_hosts_file}",
            "-o",
            "GlobalKnownHostsFile=/dev/null",
            "-o",
            "KnownHostsCommand=none",
            "-o",
            "VerifyHostKeyDNS=no",
            "-o",
            "ForwardAgent=no",
            "-o",
            "ForwardX11=no",
            "-o",
            "ClearAllForwardings=yes",
            "-o",
            f"ConnectTimeout={self._connect_timeout_s}",
            "-o",
            "ServerAliveInterval=5",
            "-o",
            "ServerAliveCountMax=2",
        ]
        if self._control_socket is not None:
            argv.extend(
                [
                    "-o",
                    "ControlMaster=auto",
                    "-o",
                    f"ControlPersist={self._control_persist_s}",
                    "-o",
                    f"ControlPath={self._control_socket}",
                ]
            )
        argv.extend(["--", f"{self._username}@{self._host}", remote_command])
        return argv

    def _run_json(
        self,
        subcommand: str,
        *args: str,
        stdin_text: str | None = None,
        write: bool = False,
    ) -> dict[str, Any]:
        remote_command = " ".join(("/usr/sbin/norvi-ap-ctl", subcommand, *args))
        timeout = self._write_timeout_s if write else self._read_timeout_s
        argv = self._build_argv(remote_command)
        with self._lock:
            result = self._runner(argv, stdin_text, timeout)
        if result.returncode != 0:
            # Never copy raw remote stderr/stdout into exceptions so echoed secrets cannot leak.
            err_cls = (
                NorviSshUnsupportedCommandError
                if result.returncode == 127
                else NorviSshError
            )
            raise err_cls(
                f"norvi-ap-ctl {subcommand} on {self._host} failed (rc={result.returncode})"
            )
        raw = result.stdout.strip()
        if not raw:
            raise NorviSshError(f"norvi-ap-ctl {subcommand} on {self._host} returned empty output")
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise NorviSshError(
                f"norvi-ap-ctl {subcommand} on {self._host} returned invalid JSON"
            ) from exc
        if not isinstance(parsed, dict):
            raise NorviSshError(
                f"norvi-ap-ctl {subcommand} on {self._host} returned non-object JSON"
            )
        if parsed.get("ok") is False:
            stage = parsed.get("stage")
            if isinstance(stage, str) and stage in _ALLOWED_REJECT_STAGES:
                raise NorviSshError(
                    f"norvi-ap-ctl {subcommand} on {self._host} rejected (stage={stage})"
                )
            raise NorviSshError(f"norvi-ap-ctl {subcommand} on {self._host} rejected")
        return parsed

    def telemetry(self) -> dict[str, Any]:
        return self._run_json("telemetry")

    def health(self) -> dict[str, Any]:
        return self._run_json("health")

    def version(self) -> dict[str, Any]:
        return self._run_json("version")

    def config_show(self) -> dict[str, Any]:
        return self._run_json("config-show")

    def config_validate(self, config_text: str) -> dict[str, Any]:
        return self._run_json("config-validate", stdin_text=config_text, write=False)

    def config_apply(self, config_text: str) -> dict[str, Any]:
        return self._run_json("config-apply", stdin_text=config_text, write=True)

    def psk_set(self, key_name: str, secret: str) -> dict[str, Any]:
        safe_name = _validate_key_name(key_name)
        if "\n" in secret or "\r" in secret or not secret:
            raise ValueError("secret value must be a single non-empty line")
        return self._run_json("psk-set", safe_name, stdin_text=secret + "\n", write=True)

    def psk_del(self, key_name: str) -> dict[str, Any]:
        safe_name = _validate_key_name(key_name)
        return self._run_json("psk-del", safe_name, write=True)

    def led(self, mode: str, *, persist: bool = False) -> dict[str, Any]:
        normalized = mode.strip().lower()
        if normalized not in _ALLOWED_LED_MODES:
            raise ValueError(f"unsupported LED mode: {mode!r}")
        if persist and normalized in {"on", "off"}:
            return self._run_json("led", normalized, "--persist", write=True)
        return self._run_json("led", normalized, write=True)

    def kick(self, mac: str) -> dict[str, Any]:
        norm = MacAddress(mac).value
        return self._run_json("kick", norm, write=True)

    def block(self, mac: str, *, persist: bool = False) -> dict[str, Any]:
        norm = MacAddress(mac).value
        if persist:
            return self._run_json("block", norm, "--persist", write=True)
        return self._run_json("block", norm, write=True)

    def unblock(self, mac: str) -> dict[str, Any]:
        norm = MacAddress(mac).value
        return self._run_json("unblock", norm, write=True)

    def ratelimit_client(
        self, mac: str, down_kbps: int, up_kbps: int, *, persist: bool = False
    ) -> dict[str, Any]:
        norm = MacAddress(mac).value
        down = _validate_nonneg_int(down_kbps, label="down_kbps")
        up = _validate_nonneg_int(up_kbps, label="up_kbps")
        if persist:
            return self._run_json(
                "ratelimit-client", norm, str(down), str(up), "--persist", write=True
            )
        return self._run_json("ratelimit-client", norm, str(down), str(up), write=True)

    def ratelimit_client_clear(self, mac: str) -> dict[str, Any]:
        norm = MacAddress(mac).value
        return self._run_json("ratelimit-client-clear", norm, write=True)

    def ratelimit_vap(self, ifname: str, down_kbps: int, up_kbps: int) -> dict[str, Any]:
        if not _SAFE_IFACE_RE.fullmatch(ifname):
            raise ValueError(f"invalid VAP interface: {ifname!r}")
        down = _validate_nonneg_int(down_kbps, label="down_kbps")
        up = _validate_nonneg_int(up_kbps, label="up_kbps")
        return self._run_json("ratelimit-vap", ifname, str(down), str(up), write=True)
