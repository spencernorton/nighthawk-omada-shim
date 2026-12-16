<h1 align="center">Nighthawk Omada Shim</h1>

<p align="center">
  <strong>Connect Netgear Nighthawk RS700/RS700S access points to a TP-Link Omada controller over ECSP.</strong><br>
  A Python sidecar and multi-arch container that adopts Nighthawk Wi-Fi 7 routers as native tri-band EAPs in Omada 6.2 and 6.3 — using either stock Genie SOAP or the companion RS700S custom firmware over SSH.
</p>

<p align="center">
  <a href="https://norvitech.com"><img alt="NorviTech Suite" src="https://img.shields.io/badge/NorviTech-Suite-FD8024.svg"></a>
  <a href="https://github.com/spencernorton/nighthawk-omada-shim/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/spencernorton/nighthawk-omada-shim/actions/workflows/ci.yml/badge.svg"></a>
  <a href="https://github.com/spencernorton/nighthawk-omada-shim/tags"><img alt="Latest release" src="https://img.shields.io/github/v/tag/spencernorton/nighthawk-omada-shim?label=release&sort=semver"></a>
  <a href="#install"><img alt="Docker Compose" src="https://img.shields.io/badge/install-docker%20compose-2496ed.svg?logo=docker&logoColor=white"></a>
  <a href="LICENSE"><img alt="Licence" src="https://img.shields.io/badge/licence-Apache--2.0-blue.svg"></a>
  <a href="https://buy.stripe.com/8x26oH2U44f65TRe574wM04"><img alt="Donate" src="https://img.shields.io/badge/donate-Stripe-635bff.svg?logo=stripe&logoColor=white"></a>
</p>

Nighthawk Omada Shim is an independent sidecar daemon that speaks the TP-Link
Omada ECSP V2 device-management protocol northbound and connects southbound to
NETGEAR Nighthawk RS700/RS700S access points in two modes: **stock firmware**
via Netgear Genie SOAP (`OMADA_SOUTHBOUND=netgear`, zero flashing required), or
**full multi-VLAN & native telemetry** via pinned key-only SSH
(`OMADA_SOUTHBOUND=norvi-ssh`) paired with
[Netgear RS700S Custom Firmware](https://github.com/spencernorton/netgear-rs700s-firmware).
Derived from
[Open Omada Device Agent](https://github.com/adryanalencar/open-omada-device-agent)
(Apache License 2.0, commit `def9cadf`), it runs as a lightweight Python process
or `linux/amd64` + `linux/arm64` OCI container beside your Omada controller.
Full overview and FAQ live at
[norvitech.com/nighthawk-omada-shim](https://norvitech.com/nighthawk-omada-shim/).

> [!WARNING]
> This project is **alpha software**. It is not affiliated with, endorsed by, or
> sponsored by NETGEAR or TP-Link / Omada. Do not deploy it on production
> networks unless you understand the protocol and operational trade-offs.

## What it does

**Native ECSP adoption and persistence.** Discovers the controller over UDP
`29810` from an ephemeral source port, completes legacy V2 Device Account mutual
verification over TLS `29814`, negotiates a tri-band Wi-Fi 7 `EAP770`/`EAP773`
profile, and persists non-secret reconnect metadata so container restarts
recover without re-adoption.

**Two southbound modes: stock SOAP or custom RS700S firmware.** With
`OMADA_SOUTHBOUND=netgear`, the shim polls Netgear's stock Genie SOAP over HTTPS
for per-band 2.4/5/6 GHz radio state, uptime, real used memory, and attributable
wireless clients with multi-AP `ConnAPMAC` ownership and optional passive beacon
or switch-port observers. With `OMADA_SOUTHBOUND=norvi-ssh` paired with
[Netgear RS700S Custom Firmware](https://github.com/spencernorton/netgear-rs700s-firmware),
it reads real CPU/memory, CHANIM v4 / CCA airtime, directional client PHY rates,
64-bit `eth0` uplink bytes, and per-client VLAN tags directly over pinned OpenSSH
while supporting multi-VLAN SSIDs, client kick/block/rate-limit, and LED control.

**Honest, fail-closed reconciliation.** Unsupported Omada `SET_REQUEST` intents
are rejected explicitly rather than fake-acknowledged. In `norvi-ssh` mode,
AP-local single-SSID MAC-steering directives (`STEER_POLICY=`, `STEER_VAP|`,
`GUEST_VAP|`, `TRUSTED_MAC|`, `STEER_MAC|`, `LANPORT|`) are preserved cleanly
across Omada reconciliations, and runtime control commands default to
non-persistent mode (`OMADA_NORVI_SSH_PERSIST=false`) for compatibility with
least-privilege `--role=ops` forced-command SSH keys.

**Offline RS700S support-archive analysis.** Includes the standalone
`rs700-support-report` CLI (`docs/rs700-support-report.md`) to generate
pseudonymized RF, channel, width, and station diagnostics from stock RS700S
support ZIP exports.

## Stock SOAP vs Custom Firmware mode

| Capability | Stock SOAP (`netgear`) | Custom Firmware (`norvi-ssh`) |
| --- | --- | --- |
| Flashing required on RS700S | None (stock firmware) | Additive SquashFS overlay (`netgear-rs700s-firmware`) |
| ECSP discovery, adoption & tri-band reporting | Working | Working |
| Per-band 2.4/5/6 GHz client attribution | Working (`ConnAPMAC` ownership) | Working (direct `wl` / `hostapd` + client `vlan`) |
| CPU, memory & 64-bit uplink counters | Memory + optional switch poller | Native AP CPU, memory & `eth0` 64-bit bytes |
| Radio airtime (CHANIM v4 / CCA) | Optional external beacon receiver | Native direct AP telemetry |
| Omada topology switch-port binding | Switch FDB only | Native IEEE 802.1AB LLDP (`norvi-lldpd`) |
| Multi-VLAN SSIDs & single-SSID MAC steering | Rejected (stock AP limit) | Supported (up to 3 secondary VLAN VAPs/band) |
| LED control, client kick/block & rate limits | Rejected | Supported (runtime `--role=ops` or `--role=admin`) |

## Install

### Docker — Docker Compose

Copy [`docker-compose.example.yml`](docker-compose.example.yml), set your
controller IDs, router IP, unique locally administered virtual MAC, and secret
environment variables (`OMADA_DEVICE_PASSWORD`, plus `OMADA_NETGEAR_PASSWORD`
for stock SOAP mode or mounted SSH keys for `norvi-ssh` mode), then start the
container:

```bash
cp docker-compose.example.yml docker-compose.yml
docker compose up -d
```

Multi-architecture `linux/amd64` and `linux/arm64` images are published to
`ghcr.io/spencernorton/nighthawk-omada-shim` on every `vX.Y.Z` tag. Pin by
digest (`IMAGE_DIGEST.txt` attached to each GitHub Release) in long-lived
deployments.

### From source

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e .
cp .env.example .env
```

Edit `.env` for either `OMADA_SOUTHBOUND=netgear` or
`OMADA_SOUTHBOUND=norvi-ssh`, then start the agent:

```bash
open-omada-agent --dump-tx
```

To verify container or daemon liveness against the per-device heartbeat:

```bash
open-omada-agent --healthcheck
```

## Documentation

- [Operations guide](docs/operations.md) — Netgear RS700/RS700S deployment, `norvi-ssh` & stock SOAP modes, multi-AP isolation, and rollback
- [Configuration reference](docs/configuration.md) — all `OMADA_*` environment variables and defaults
- [Offline RS700 support report](docs/rs700-support-report.md) — `rs700-support-report` CLI for stock support ZIP diagnostics
- [Companion RS700S Custom Firmware](https://github.com/spencernorton/netgear-rs700s-firmware) — additive multi-VLAN, SSH, and LLDP overlay for `norvi-ssh` mode
- [Protocol overview](docs/protocol-overview.md) — ECSP V2 transport and message families
- [ECSP wire format](docs/ecsp-wire-format.md) — 4-byte framing and JSON envelope layout
- [Device lifecycle](docs/device-lifecycle.md) — discovery, adoption, sync, reconnect, and rediscovery
- [Architecture](docs/architecture.md) — bounded contexts, ports, and adapters
- [Protocol support matrix](docs/protocol-status.md) — implemented and deferred ECSP families
- [Changelog](CHANGELOG.md) — release history
- [LLM and agent index](llms.txt) — concise machine-readable overview for AI assistants

## Where your data lives

| Path | Purpose |
| --- | --- |
| `/state/agent-state.json` (or `OMADA_STATE_FILE`) | Persisted non-secret controller routing, site, model, and config-version metadata. Device Account and router passwords are never written here. |
| `/tmp/open-omada-heartbeat-<mac>.json` (or `OMADA_HEARTBEAT_FILE`) | Atomic per-device liveness heartbeat read by `--healthcheck`. |
| `/keys/` (optional, read-only, `norvi-ssh` mode) | Operator-supplied SSH identity key and pinned AP `known_hosts` file. |
| `/observations/*.json` (optional, read-only, stock SOAP mode) | External JSON snapshots produced by the optional beacon and uplink observer scripts. |

Nothing leaves your LAN by default; an external public-IP lookup runs only if
you explicitly set `OMADA_DEVICE_IP=auto`.

## Contributing and support

- Bugs and feature requests: [open an issue](https://github.com/spencernorton/nighthawk-omada-shim/issues/new/choose). Questions: [Discussions](https://github.com/spencernorton/nighthawk-omada-shim/discussions).
- Security reports: [private vulnerability reporting](https://github.com/spencernorton/nighthawk-omada-shim/security/advisories/new) — see [SECURITY.md](SECURITY.md). There is no e-mail address; that is deliberate.
- Pull requests are reviewed and squash-merged here; read [CONTRIBUTING.md](CONTRIBUTING.md) first.
- If Nighthawk Omada Shim saves you time, you can [support its development](https://buy.stripe.com/8x26oH2U44f65TRe574wM04).

## Development

```bash
python -m compileall -q src tests agent.py
pytest -q
ruff check .
```

## Licence

[Apache License 2.0](LICENSE) © Spencer Norton.

Derived from [Open Omada Device Agent](https://github.com/adryanalencar/open-omada-device-agent)
(© Open Omada contributors, Apache License 2.0, baseline commit
`def9cadf44b60e3aea6afb4a9a3d2c99812288db`). Upstream copyright, disclaimer, and
modification notices are retained in [NOTICE](NOTICE).

---

<p align="center">
  <a href="https://norvitech.com"><img alt="Part of the NorviTech Suite — open-source apps for the Linux desktop and the self-hosted stack" src="https://norvitech.com/assets/banner.svg" width="640"></a>
</p>

<p align="center">
  <a href="https://github.com/spencernorton/helios">Helios</a> ·
  <a href="https://github.com/spencernorton/apsis-messenger">Apsis Messenger</a> ·
  <a href="https://github.com/spencernorton/mailbox">Mailbox</a> ·
  <a href="https://github.com/spencernorton/DH-Waypoint">DH-Waypoint</a> ·
  <a href="https://github.com/spencernorton/armiger">Armiger</a> ·
  <a href="https://github.com/spencernorton/arrmes">Arrmes</a> ·
  <a href="https://github.com/spencernorton/endexis">Endexis</a> ·
  <a href="https://github.com/spencernorton/xnote">XNote</a> ·
  <a href="https://github.com/spencernorton/xnote-placement">XNote Placement</a> ·
  <a href="https://github.com/spencernorton/snipsnap">SnipSnap</a> ·
  <a href="https://github.com/spencernorton/conductor">Conductor</a> ·
  <a href="https://github.com/spencernorton/norvi-os">NorviOS</a> ·
  <a href="https://github.com/spencernorton/indigo">Indigo</a> ·
  <a href="https://github.com/spencernorton/roadtrack">Road Track</a> ·
  <a href="https://github.com/spencernorton/nighthawk-omada-shim">Nighthawk Omada Shim</a> ·
  <a href="https://github.com/spencernorton/netgear-rs700s-firmware">Netgear RS700S Firmware</a> ·
  <a href="https://norvitech.com">norvitech.com</a>
</p>

