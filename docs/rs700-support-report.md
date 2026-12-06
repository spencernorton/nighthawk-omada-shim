# Read a local RS700S support archive

Install the Python distribution from a tagged checkout into an operator-owned
virtual environment. The report command uses the standard library and works
with a local wheel installed offline.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install .
.venv/bin/rs700-support-report /path/to/stock-support.zip > radio-report.json
```

The reader opens only the ZIP's recognized `mapgetcfg_status` text member and
never extracts files. It accepts stored or deflated entries, archives up to
512 MiB, a diagnostic member up to 64 MiB, up to 256 iterations and 8,192
records. It recognizes the stock RS700S V1.0.11.8 radio output. Unknown ZIP
layouts fail with a short error. An unqualified radio table is represented by
`chanim_v4: null`. The output is a historical diagnostic report.

### Select a device or capture interval

Repeat `--bssid` or `--station` to select wireless records. Each supplied MAC
becomes a positional label such as `bss_1` or `station_1`. Omitted lists use
fresh per-report pseudonyms so the same station can be followed across
iterations within that report. To include br0 forwarding observations for
a wired or wireless device, supply its MAC using `--bridge-station`. That
separate allowlist returns the learned bridge-port number, the interface when
uniquely identified in the same iteration, the local flag and the table age.
On a stock AP, an internal Ethernet interface alone cannot identify a physical
front-panel jack or its VLAN.

Use `--collected-from` and `--collected-to` together when an independent clock
recorded the collection interval. Both times require an explicit time zone.
Without that input, `collection_interval_utc` is null. A router-printed local
date can be mislabeled. The collection interval does not date a station's last
packet or describe the CHANIM accumulation window.

### Interpret the measurements

- **Station v8** reports the rate used by the last AP transmission, its lowest
  TX fallback, and the last successful AP receive in decimal kbit/s. A zero
  driver rate appears as null. A missing field is omitted. On Omada's client
  panel, AP-to-station is downlink and station-to-AP is uplink. [Broadcom
  station structure](https://github.com/Asuswrt-Merlin/asuswrt-merlin.ng/blob/676f755558798776e20efe714ee3b53fd9e2d307/release/src-rt-5.04axhnd.675x/bcmdrivers/broadcom/net/wl/impl87/main/components/wlioctl/include/wlioctl.h#L1889-L1951)
- **Radio CHANIM v4** reports percentages only for the recognized default table
  when its chanspec matches the radio's status in the same iteration. `tx`
  measures radio transmit time. Approximate decoded receive time adds the
  separately rounded in-BSS and other-BSS receive shares. `busy` comes from
  the driver's independently formatted channel-busy value. [OpenSync's
  Broadcom radio implementation](https://github.com/plume-design/opensync-platform-bcm/blob/2d263218e631b7b7fd087d5cd44ef76286640087/src/lib/bcmwl/src/bcmwl_cim.c#L85-L91)
- **Non-Wi-Fi interference** remains null. The table's uncategorized and
  no-packet counters include corrupted Wi-Fi headers and carrier-sense
  glitches. The formatter also omits the elapsed accumulation time. [Broadcom
  channel and interference record](https://android.googlesource.com/kernel/common/+/f02fac63308349b1dbde468adfd084fdb560eeae/drivers/net/wireless/bcmdhd/include/wlioctl.h#665)
