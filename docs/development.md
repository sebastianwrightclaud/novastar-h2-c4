# Developer Guide

How the NovaStar H2 Control4 driver is built, tested and released. For installation and use, read the
[user guide](../src/www/documentation.md). For the device protocol, read the [protocol notes](./protocol.md).

## Repository layout

```
build.sh                    builds dist/*.c4z from src/
src/                        zipped as-is: driver.xml ends up at the archive root
  driver.xml                proxy, connections, properties, commands, actions, events
  driver.lua                Control4 entry points and glue (the only file that defines globals)
  lib/util.lua              logging, string helpers, UTF-8-safe truncation, timers, persistence
  lib/h2proto.lua           H2 command builders and reply parsing (pure; no Control4 calls)
  lib/queue.lua             one-in-flight command queue: timeouts, retries, priorities, coalescing
  lib/transport.lua         the four UDP transport modes (network binding, dynamic, mirrored, server socket)
  lib/presets.lua           preset cache, drop-down lists, input→preset mapping
  lib/state.lua             desired-state reconciler (target vs confirmed, pending replay)
  www/documentation.md      the user guide (edit this)
  www/documentation.html    generated from the .md by tools/mkdoc.py; shown in Composer
  www/icons/                device_sm.png 16x16 and device_lg.png 32x32, both 96 DPI
tools/
  mkdoc.py                  Markdown -> self-contained HTML (standard library only)
  mkicons.py                icon generator (Pillow); the PNGs are committed
  h2sim.py                  H2 protocol simulator (test class + real UDP server)
tests/                      unit, consistency and end-to-end tests (Lua 5.1 and LuaJIT 2.1 via lupa)
  harness/c4shim.lua        fake Control4 API: properties, variables, events, timers on a simulated clock, network
  harness/env.py            loads the shim + driver into lupa and wires the network to the simulator
docs/                       protocol notes, this guide, and design/ (original research, plan and build spec)
dist/                       built release .c4z
```

## How it works

```
 Control4 TV proxy ──ReceivedFromProxy──▶ driver.lua ──setTarget──▶ state.lua (reconciler)
   ON / OFF / SET_INPUT                     │                         │  emits W0605 → W0409 → W0410
                                            │                         ▼
 Composer properties / programming ─────────┘                    queue.lua (one in flight,
                                                                 timeouts, retries, busy waits)
                                                                      │ payload
                                                                      ▼
                     ReceivedFromNetwork ◀── transport.lua ◀── UDP :6000 ── NovaStar H2
                     h2proto.lua parses ──▶ queue matches the reply ──▶ state confirms ──▶ notify Control4
```

- **Proxy commands.** These come from Director (Watch selection, Room Off, remote keys). `driver.lua` turns them into a
  *target*: the preset, black or picture, and brightness.
  - ON is held for 300 ms so it can merge with the `SET_INPUT` that normally follows.
  - A duplicate `SET_INPUT` within 2 s is ignored.
- **The reconciler (`state.lua`).** It compares the target with what the H2 last confirmed and sends what is needed, in a
  fixed order: preset first, then fade, then brightness.
  - User actions mark fields *dirty*, so they are always re-sent. That's how a wall changed from the H2's web UI
    gets put right.
  - The latest target wins. A Room Off that arrives behind a queued un-black ends with the wall black.
- **The queue (`queue.lua`).** It enforces the H2's "one command at a time, silently ignore the rest" rule:
  - one job in flight, with user jobs ahead of polls;
  - coalescing keys, so a newer request replaces an unsent older one;
  - timeouts, spaced retries and late-ack grace;
  - busy-window waits after recalls and fades.
- **Notifications.** Control4 is told after the H2 acknowledges (`INPUT_CHANGED`, `ON`, `OFF`). In *Optimistic* mode
  (set by hand, or automatically when no reply ever arrives) it is told straight away.
- **Liveness and probing.**
  - A small `R0103` heartbeat every 30 s; offline after 3 misses.
  - The optional commands (`R0400`, `R0401`, `R0118`) are checked for after connecting.
  - The preset list (`R0600`) is read on connect and every 30 min.
- **Startup.** `OnDriverInit` only adds variables. `OnDriverLateInit` restores saved state and starts the transport. It
  never sends a state-changing command to the H2 and never announces power, so a controller reboot is invisible.

[`docs/design/SPEC.md`](./design/SPEC.md) has every rule in detail. Its header explains how it relates to the current code.

## Requirements

- bash, Python 3, `zip` and `xmllint` (`libxml2-utils` on Debian/Ubuntu, `libxml2` on macOS/Homebrew).
- For the tests: [lupa](https://pypi.org/project/lupa/), which provides Lua 5.1 and LuaJIT 2.1 inside Python.
  `tests/run.sh` installs it into `.venv/` for you.
- Only for regenerating icons: Pillow.

## Running the tests

```sh
tests/run.sh                                     # creates .venv with lupa, runs everything on lua51 and luajit21
RUNTIMES=lua51 tests/run.sh                      # one runtime only
PYTHON=/path/to/python tests/run.sh              # use an existing interpreter that has lupa
python -m unittest tests.test_xml_consistency -v # one module
```

The suite has more than 1,100 tests:

| Tests | What they cover |
|---|---|
| `test_util`, `test_h2proto`, `test_presets`, `test_queue`, `test_transport`, `test_state` | Unit tests for each library module. |
| `test_xml_consistency` | `driver.xml` structure, IDs and classes, plus every property, command, action and event name matching between the XML and the Lua. |
| `test_e2e_*`, `test_driver_smoke` | The real driver plus the fake Control4 API plus the H2 simulator: source selection, power, resilience (busy H2, offline, reboot, cut-off replies), feedback, setup. |
| `test_harness_selftest` | The harness and simulator themselves. |

The fake Control4 API is strict on purpose. Calling a Control4 function other than `AddVariable` or logging during
`OnDriverInit`, setting a drop-down to a value that isn't in its list, or using a property or event name that isn't in
`driver.xml` all fail the test.

## Bench testing with the simulator

`tools/h2sim.py` answers like an H2, on a real UDP socket:

```sh
python3 tools/h2sim.py --port 6000                                # newer firmware, a few sample presets
python3 tools/h2sim.py --firmware v107                            # V1.0.7 command set only
python3 tools/h2sim.py --presets '{"0": {"0": "Apple TV Full", "2": "Quad View"}}'
python3 tools/h2sim.py --busy W0605=800 --truncate-at 1024        # a slower H2, cut-off replies
python3 tools/h2sim.py --help                                     # every option
```

Run it on a PC on the same network as a Control4 controller, set the driver's Network IP to that PC, and you can
commission the driver without a real H2.

## Building

```sh
./build.sh release    # dist/novastar_h2_videowall.c4z       (public release builds)
./build.sh            # dist/novastar_h2_videowall_beta.c4z  (bench/beta builds)
```

The script:

1. Regenerates `www/documentation.html`.
2. Checks `driver.xml` with `xmllint --noout`.
3. Zips `src/`, leaving out dotfiles, so `driver.xml` sits at the archive root.
4. Prints the archive listing.

It stops with an error if `driver.lua` or a `lib/` module is missing. Set `PYTHON=/path/to/python` to choose the
interpreter.

A `.c4z` is a plain zip. Control4's DriverEditor and DriverPackager aren't needed. The driver is unencrypted, so the
Lua window in Composer stays usable for field debugging.

## Regenerating assets

```sh
python3 tools/mkdoc.py            # src/www/documentation.md -> documentation.html
python3 tools/mkdoc.py --check    # exit 1 if the HTML is stale (a test checks this too)
python3 tools/mkicons.py          # needs Pillow
```

Edit `documentation.md`, never the generated HTML.

## Releasing

1. Increment `<version>` and update `<modified>` in `src/driver.xml`.
2. Add a row to the version history in `src/www/documentation.md`, and an entry to `CHANGELOG.md`.
3. Run `tests/run.sh`, then `./build.sh release`, and commit `dist/novastar_h2_videowall.c4z`.
4. Tag `vX.Y.Z` and attach the `.c4z` to a GitHub release.

### Compatibility rules (installed projects depend on these)

Composer identifies a driver by its **file name** and keeps project data keyed by these names and IDs. **Never change,
after a release:**

- the file name `novastar_h2_videowall.c4z`;
- the proxy list (adding, removing or retyping a proxy corrupts existing projects);
- connection IDs, types and classes (they may only be *added*: video inputs 1009–1099 and network bindings 6100+ are
  reserved for that);
- property names and their list values, command, action and parameter names, and event IDs;
- the order of the variables (new variables go at the end).
