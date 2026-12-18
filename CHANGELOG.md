# Changelog

All notable changes to the NovaStar H2 Control4 driver. The driver's integer `<version>` (shown in Composer as
*Driver Version*) is listed next to each release.

## [1.0.0] - 2026-12-18 (driver version 1)

First public release. The driver code is the same as beta 1, and has been field-tested on a NovaStar H2 with
firmware V2.0.0.3 and Control4 OS 4.2.1.

- Released as `novastar_h2_videowall.c4z`. Beta builds keep the separate `_beta` file name.
- The user guide now links to the project page, releases and issue tracker.
- Added the public README, developer guide, protocol notes, contributing guide and MIT licence.

## 1.0.0-beta.1 - 2026-10-13 (driver version 1)

First bench beta.

- TV-proxy video endpoint with 8 video inputs, **Preset 1-8**, each mapped to an H2 preset (`W0605`) through
  drop-downs filled from the H2's preset list (`R0600`).
- Room Off drop-down: Fade to Black (default), Recall Preset or Do Nothing. ON + source selection are merged so
  the new layout loads before the picture fades up.
- One-in-flight UDP command queue: timeouts, spaced retries, late-ack grace, busy-window handling. Desired-state
  reconciler with pending replay after outages.
- Heartbeat and online/offline status. Checks at connect time for the optional commands (`R0400`, `R0401`,
  `R0118`) and falls back to the V1.0.7 command set when they are missing. Fade-to-black read-back with a trust
  check. H2 restart handling.
- Programming commands (Recall/Stage/Step Preset, Fade To Black, Brightness), Favorites and remote keys, events,
  variables, status properties, Setup Checklist, Preset Map, and dealer actions (Test Connection, Identify Screen,
  diagnostics, guarded raw command).
- Test harness (fake Control4 API on Lua 5.1 and LuaJIT 2.1) and H2 protocol simulator, with 1,113 tests.

[1.0.0]: https://github.com/sebastianwrightclaud/novastar-h2-c4/releases/tag/v1.0.0
