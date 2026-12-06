from __future__ import annotations

import json
from pathlib import Path
import stat
import tempfile
import pytest

from open_omada_device_agent.adapters.outbound.norvi_ssh.client import (
    CommandOutput,
    NorviSshClient,
    NorviSshError,
    NorviSshUnsupportedCommandError,
)


def _client(
    recorded: list[tuple[list[str], str | None, float]],
    reply: CommandOutput,
    *,
    host: str = "192.0.2.11",
    **kwargs,
):
    def fake_runner(argv, stdin_text, timeout):
        recorded.append((list(argv), stdin_text, timeout))
        return reply

    return NorviSshClient(
        host,
        identity_file=kwargs.pop("identity_file", Path("/keys/id_ed25519")),
        known_hosts_file=kwargs.pop("known_hosts_file", Path("/keys/known_hosts")),
        runner=fake_runner,
        **kwargs,
    )


def test_ssh_command_enforces_exclusive_pinning_and_isolated_control_socket() -> None:
    calls: list[tuple[list[str], str | None, float]] = []
    with tempfile.TemporaryDirectory(prefix="nssh_", dir="/tmp") as td:
        cm_dir = Path(td) / "cm"
        client_a = _client(
            calls,
            CommandOutput(0, json.dumps({"schema_version": 1, "system": {}}), ""),
            host="192.0.2.11",
            control_path=cm_dir,
        )
        client_b = _client(
            calls,
            CommandOutput(0, json.dumps({"schema_version": 1, "system": {}}), ""),
            host="192.0.2.10",
            control_path=cm_dir,
        )
        client_other_pin = _client(
            calls,
            CommandOutput(0, json.dumps({"schema_version": 1, "system": {}}), ""),
            host="192.0.2.11",
            known_hosts_file=Path("/keys/other_known_hosts"),
            control_path=cm_dir,
        )

        assert (cm_dir.stat().st_mode & 0o777) == 0o700
        assert client_a.control_socket is not None
        assert client_b.control_socket is not None
        assert client_other_pin.control_socket is not None
        assert client_a.control_socket != client_b.control_socket
        assert client_a.control_socket != client_other_pin.control_socket

        data = client_a.telemetry()
        assert data["schema_version"] == 1
        argv, stdin_text, timeout = calls[0]
        assert stdin_text is None
        assert timeout == 12.0
        assert argv[:3] == ["ssh", "-F", "/dev/null"]
        assert "StrictHostKeyChecking=yes" in argv
        assert "UserKnownHostsFile=/keys/known_hosts" in argv
        assert "GlobalKnownHostsFile=/dev/null" in argv
        assert "KnownHostsCommand=none" in argv
        assert "VerifyHostKeyDNS=no" in argv
        assert "ForwardAgent=no" in argv
        assert "ForwardX11=no" in argv
        assert "ClearAllForwardings=yes" in argv
        assert "BatchMode=yes" in argv
        assert "IdentitiesOnly=yes" in argv
        assert "ControlMaster=auto" in argv
        assert f"ControlPath={client_a.control_socket}" in argv
        assert argv[-3:] == ["--", "admin@192.0.2.11", "/usr/sbin/norvi-ap-ctl telemetry"]


def test_multiplexing_disabled_when_control_dir_is_symlink_without_mutating_target_mode(
    tmp_path: Path,
) -> None:
    target = tmp_path / "real"
    target.mkdir(mode=0o755)
    target.chmod(0o755)
    link = tmp_path / "symlink_cm"
    link.symlink_to(target)
    calls: list[tuple[list[str], str | None, float]] = []
    client = _client(calls, CommandOutput(0, '{"ok":true}', ""), control_path=link)
    assert client.control_socket is None
    assert (target.stat().st_mode & 0o777) == 0o755  # never followed symlink to chmod target
    client.health()
    assert "ControlMaster=auto" not in calls[0][0]
    assert stat.S_ISLNK(link.lstat().st_mode)


def test_psk_set_passes_secret_only_on_stdin_and_never_in_argv() -> None:
    calls: list[tuple[list[str], str | None, float]] = []
    client = _client(
        calls,
        CommandOutput(0, json.dumps({"ok": True, "path": "/data/norvi/keys/omada_iot"}), ""),
    )

    secret = "super-secret-passphrase-value"
    res = client.psk_set("omada_iot", secret)

    assert res["path"] == "/data/norvi/keys/omada_iot"
    argv, stdin_text, timeout = calls[0]
    assert timeout == 45.0
    assert secret not in " ".join(argv)
    assert argv[-1] == "/usr/sbin/norvi-ap-ctl psk-set omada_iot"
    assert stdin_text == secret + "\n"


def test_remote_diagnostics_never_leak_echoed_secrets_into_exceptions() -> None:
    calls: list[tuple[list[str], str | None, float]] = []
    secret = "TOP_SECRET_PASSPHRASE_999"

    with pytest.raises(NorviSshError) as exc1:
        _client(calls, CommandOutput(1, f"bad line {secret}", f"stderr {secret}")).psk_set("k", secret)
    assert secret not in str(exc1.value)
    assert "rc=1" in str(exc1.value)

    with pytest.raises(NorviSshError) as exc2:
        _client(
            calls,
            CommandOutput(0, json.dumps({"ok": False, "stage": "validate", "error": f"leaked {secret}"}), ""),
        ).config_apply("ENABLED=1\n")
    assert secret not in str(exc2.value)
    assert "stage=validate" in str(exc2.value)


def test_input_validation_rejects_injection_and_malformed_tokens() -> None:
    calls: list[tuple[list[str], str | None, float]] = []
    client = _client(calls, CommandOutput(0, '{"ok":true}', ""))

    with pytest.raises(ValueError):
        NorviSshClient("-oProxyCommand=bad", identity_file=Path("/k"), known_hosts_file=Path("/kh"))
    with pytest.raises(ValueError):
        client.psk_set("../escape", "validpassphrase")
    with pytest.raises(ValueError):
        client.psk_set("ok_name", "line1\nline2")
    with pytest.raises(ValueError):
        client.led("off; id")
    with pytest.raises(ValueError):
        client.kick("not-a-mac")
    with pytest.raises(ValueError):
        client.ratelimit_client("aa:bb:cc:dd:ee:ff", -1, 1000)
    assert calls == []


def test_control_commands_normalize_mac_and_pass_expected_args() -> None:
    calls: list[tuple[list[str], str | None, float]] = []
    client = _client(calls, CommandOutput(0, '{"ok":true}', ""))

    client.led("off", persist=True)
    client.kick("AA-BB-CC-DD-EE-FF")
    client.block("AA:BB:CC:DD:EE:FF")
    client.block("AA:BB:CC:DD:EE:FF", persist=True)
    client.unblock("aa-bb-cc-dd-ee-ff")
    client.ratelimit_client("AA-BB-CC-DD-EE-FF", 10000, 5000)
    client.ratelimit_client("AA-BB-CC-DD-EE-FF", 10000, 5000, persist=True)
    client.ratelimit_client_clear("AA-BB-CC-DD-EE-FF")

    assert [c[0][-1] for c in calls] == [
        "/usr/sbin/norvi-ap-ctl led off --persist",
        "/usr/sbin/norvi-ap-ctl kick aa:bb:cc:dd:ee:ff",
        "/usr/sbin/norvi-ap-ctl block aa:bb:cc:dd:ee:ff",
        "/usr/sbin/norvi-ap-ctl block aa:bb:cc:dd:ee:ff --persist",
        "/usr/sbin/norvi-ap-ctl unblock aa:bb:cc:dd:ee:ff",
        "/usr/sbin/norvi-ap-ctl ratelimit-client aa:bb:cc:dd:ee:ff 10000 5000",
        "/usr/sbin/norvi-ap-ctl ratelimit-client aa:bb:cc:dd:ee:ff 10000 5000 --persist",
        "/usr/sbin/norvi-ap-ctl ratelimit-client-clear aa:bb:cc:dd:ee:ff",
    ]


def test_rc127_raises_unsupported_command_error_while_other_rc_raises_base_error() -> None:
    calls: list[tuple[list[str], str | None, float]] = []
    with pytest.raises(NorviSshUnsupportedCommandError):
        _client(calls, CommandOutput(127, "", "cmd_config_show: not found")).config_show()
    with pytest.raises(NorviSshError) as exc_info:
        _client(calls, CommandOutput(255, "", "connection lost")).config_show()
    assert not isinstance(exc_info.value, NorviSshUnsupportedCommandError)
