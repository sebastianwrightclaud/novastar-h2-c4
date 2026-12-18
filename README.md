# NovaStar H2 Control4 Driver

**A free, open-source Control4 driver for the NovaStar H2 video wall processor (LED splicer).** It makes an H2 screen a
normal **video endpoint** in a Control4 room. Picking a source in the Watch menu **recalls an H2 preset (layout)**
over the network, and Room Off **fades the wall to black**.

[![Tests](https://github.com/sebastianwrightclaud/novastar-h2-c4/actions/workflows/tests.yml/badge.svg)](https://github.com/sebastianwrightclaud/novastar-h2-c4/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](./LICENSE)
![Control4 OS 3.3+ (tested on 4.2.1)](https://img.shields.io/badge/Control4%20OS-3.3%2B%20(tested%204.2.1)-2f6fd6)
![NovaStar H2 firmware V2.0.0.3](https://img.shields.io/badge/NovaStar%20H2-V2.0.0.3-444)
![Control: IP (UDP 6000)](https://img.shields.io/badge/control-IP%20%2F%20UDP%206000-555)

**[⬇ Download `novastar_h2_videowall.c4z`](https://github.com/sebastianwrightclaud/novastar-h2-c4/raw/main/dist/novastar_h2_videowall.c4z)** ·
[User guide](./src/www/documentation.md) · [Protocol notes](./docs/protocol.md) · [Developer guide](./docs/development.md) ·
[Changelog](./CHANGELOG.md)

---

## Why this driver

A NovaStar H2 drives LED walls that are often irregular in shape and show **several sources at once**. A "TV with
HDMI inputs" model doesn't fit that. This driver treats the wall as a set of **layouts**:

- The driver gives Control4 **8 video inputs, named Preset 1 to Preset 8**. Each one is a layout slot.
- In Composer you map each slot to an **H2 preset**, chosen by name from a drop-down the driver reads live from the H2.
- Bind a source (Apple TV, cable box, or a placeholder for a multi-source layout) to a slot. Selecting that source
  in Watch recalls its layout on the wall.

It isn't just a preset trigger. It is a full Control4 video endpoint, with online status, a confirmation for every
command, and dealer setup tools.

## Features

- **Video endpoint (TV proxy).** It works with Control4 rooms, Watch, Room Off and the room's power programming like any
  display.
- **Presets as inputs.** 8 Preset inputs, each mapped to an H2 preset by name. A mapping keeps working if the preset is
  renamed.
- **Room Off is a drop-down:** *Fade to Black* (default), *Recall Preset* (a logo or idle layout) or *Do Nothing*.
- **Flash-free source changes.** The new layout loads first and the picture fades up second.
- **Programming commands:** Recall Preset (drop-down of real preset names), Recall Preset Number, Stage Preset (load
  while black), Step Preset, Set Fade To Black, and Set, Step and Save Brightness.
- **Favorites and remote keys:** Channel/Preset Up and Down, number keys and A–D recall favourite layouts.
- **Events and variables:** Device Online/Offline, Preset Recalled, Command Failed, Preset List Changed and Fade To Black
  On/Off; `ONLINE`, `CURRENT_PRESET_NUMBER`/`NAME`, `FTB_ACTIVE`, `BRIGHTNESS` and more.
- **Reliable over UDP.** The H2 silently ignores commands that arrive while it's busy. The driver handles this with a
  one-command-at-a-time queue, timeouts, spaced retries and an application-level heartbeat.
- **Handles different firmware.** It checks at connect time which optional H2 commands the firmware supports and uses
  them only when they're there, so it works on older H-series firmware as well as on V2.x.
- **Commissioning tools:** Test Connection, Identify Screen (blinks the wall), a live *Setup Checklist*, a *Preset Map*,
  diagnostics and debug logging that switches itself off.
- **Silent restarts.** A controller reboot or driver update never changes what's on the wall.

## Compatibility

| | |
|---|---|
| **Processor** | NovaStar **H2**. Field-tested on firmware **V2.0.0.3**. Other H-series units (H5, H9, H15, H20) use the same control protocol and will probably work, but nobody has tested them yet. Reports are welcome. |
| **Control4** | OS **3.3.0 or later**; built and field-tested on **OS 4.2.1**. |
| **Control** | IP only: **UDP port 6000** between the controller and the H2. The H2 needs a static IP or DHCP reservation. |
| **Audio** | None. Audio is expected to be handled upstream (AVR, amp or audio matrix). |
| **Scope** | One driver = one H2 screen in one room. Add another driver for another screen. |

## Quick start

1. **On the H2** (web UI):
   - Give it a static IP.
   - Save one preset for every layout you want.
   - Put the screen in **Live** mode, not Pre-Edit.
   - Turn off any H2 preset playlists or schedules.
2. **Download** [`novastar_h2_videowall.c4z`](https://github.com/sebastianwrightclaud/novastar-h2-c4/raw/main/dist/novastar_h2_videowall.c4z) (it's in [`dist/`](./dist); tagged versions are on the
   [Releases page](https://github.com/sebastianwrightclaud/novastar-h2-c4/releases)).
3. **Composer Pro.** Open **Driver → Add or Update Driver or Agent**, choose the file, then add **NovaStar H2 Video Wall**
   to the room.
4. **Connections → Network.** Enter the H2's IP address.
5. **Connections → Control/AV.** Bind your sources to **Preset 1 … Preset 8**.
6. **Properties.**
   - Pick the **Screen**.
   - Map each **Preset N Layout** to an H2 preset.
   - Check that **Setup Checklist** says *All good*, then refresh Navigators.

The full [user guide](./src/www/documentation.md) covers setup, power behaviour, programming, every property,
troubleshooting and known limitations. The same guide is built into the driver and appears on its **Documentation** tab
in Composer.

## Known limitations

- **The driver can't read back which preset is on screen.** No known H2 UDP command reports the current preset. The driver
  shows what Control4 last recalled, marked *confirmed* when the H2 acknowledged it. Changes made from the H2's web UI,
  its front panel or another control system aren't visible to Control4; the next source selection puts the wall right.
- **No standby.** The H2 has no power command, so "off" means fade to black (or an off preset). For a real power-down,
  use a controllable power device.
- **8 layout slots** for Watch tiles. Programming, favorites and remote keys can still recall any preset.
- **Not Control4-certified.** Certification needs SDDP discovery, which the H2 doesn't have. You install and update the
  driver yourself with *Add or Update Driver or Agent*.

## For developers

The driver is plain Lua 5.1 and XML, with no external dependencies. The repository includes a full test setup that runs
without hardware:

- A **fake Control4 API** (`tests/harness/c4shim.lua`) with a simulated clock, run under **Lua 5.1 and LuaJIT 2.1** via
  [lupa](https://pypi.org/project/lupa/).
- A **NovaStar H2 protocol simulator** (`tools/h2sim.py`). It models busy windows, cut-off replies, old and new firmware,
  and boot-up. It can also run as a real UDP server for bench testing.
- **More than 1,100 tests**: unit, XML↔Lua consistency, and end-to-end scenarios.

```sh
tests/run.sh            # creates .venv with lupa and runs every test on both runtimes
./build.sh release      # dist/novastar_h2_videowall.c4z (needs python3, zip, xmllint)
python3 tools/h2sim.py --port 6000   # a fake H2 on your network for bench testing
```

See the [developer guide](./docs/development.md) for the architecture and release rules. See the
[protocol notes](./docs/protocol.md) for what we learned about the H-series UDP control protocol.
[`docs/design/`](./docs/design) has the original research, plan and build spec.

## Contributing and support

Bug reports, test results on other H-series models or firmware, and pull requests are welcome. Read
[CONTRIBUTING.md](./CONTRIBUTING.md) first. When reporting a problem, please include:

- the H2 firmware version and the Control4 OS version;
- the driver's **Connection Status** and **Capabilities** properties;
- the output of the **Print Diagnostics** action.

Open an [issue](https://github.com/sebastianwrightclaud/novastar-h2-c4/issues) to report one.

## License and disclaimer

[MIT](./LICENSE) © 2026 BiWire Solutions. Provided as is, without warranty: test it on your system before relying on it.

NovaStar, Control4 and Snap One are trademarks of their respective owners. This project is independent and is not
affiliated with, endorsed by or supported by NovaStar, Control4 or Snap One. The control protocol details come from
NovaStar's published *H Series Video Wall Splicers Control Protocol* and from testing.
