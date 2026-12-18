# NovaStar H2 Control4 Driver: Build Spec (v1.0)

> **Design history.** This is the implementation contract the driver was built against (October 2026). File paths
> are relative to the repository root. Where this document and the code differ, the code and the
> [user guide](../../src/www/documentation.md) are current.

This is the implementation contract for v1.0. [PLAN.md](./PLAN.md) explains *why*; this file fixes *what*: names, files,
module interfaces and behaviour rules. [RESEARCH.md](./RESEARCH.md) holds the verified protocol and Control4 facts.
If this spec and the plan disagree, **this spec wins**.

## 0. Decisions (from the user, 2026-10-13)

| # | Decision |
|---|---|
| D1 | **One H2 screen, one Control4 room.** One driver instance. No shared queue, no shared-wall logic. |
| D2 | **No uibutton proxy.** TV proxy only. |
| D3 | **8 video inputs, called "Preset 1"…"Preset 8".** Each one is a *layout slot* mapped to an H2 preset. The screen is an irregular shape and shows several sources at once, so inputs = layouts. |
| D4 | **No audio.** Audio is handled upstream: room binding 7000 is `VIDEO_SELECTION` only, and `has_audio` is False. |
| D5 | **Room Off**: a Composer drop-down with "Fade to Black" (default), "Recall Preset" and "Do Nothing". |
| D6 | **H2 firmware V2.0.0.3** (newer command set likely: R0400/R0401/R0118/W040A/W0412 and the OpenAPI). **Control4 OS 4.2.1**, so OS 4 APIs are allowed: `from` in ReceivedFromNetwork, UDP `ServerSend` to an address, and DYNAMIC_LIST command parameters. |
| — | Creator/copyright `BiWire Solutions` (not yet confirmed by the user, easy to change). |
| — | v1.0 does NOT include the OpenAPI, freeze, Take/PVW, signal monitoring, test pattern or the shared-wall guard. Those are v1.1. |

## 1. Files

```
drivers/novastar-h2/
  SPEC.md PLAN.md RESEARCH.md README.md
  build.sh                      # builds dist/*.c4z from src/ (zip, driver.xml at archive root)
  dist/novastar_h2_videowall_beta.c4z
  src/
    driver.xml
    driver.lua                  # Control4 entry points + glue. require()s the lib modules
    lib/util.lua                # logging, string helpers, UTF-8 truncation, persistence wrappers
    lib/h2proto.lua             # command builders + reply parsing (pure, no C4 calls except an injected json decoder)
    lib/queue.lua               # stop-and-wait command queue (timers injected)
    lib/transport.lua           # UDP transport modes (uses C4 network APIs)
    lib/presets.lua             # preset cache, list building, mapping parse, sanitising
    lib/state.lua               # desired-state reconciler (target vs confirmed, dirty flags, pending)
    www/documentation.html      # generated from www/documentation.md by tools/mkdoc.py
    www/documentation.md
    www/icons/device_sm.png     # 16x16 @ 96 DPI
    www/icons/device_lg.png     # 32x32 @ 96 DPI
  tools/
    h2sim.py                    # H2 protocol simulator: a class for tests, plus a CLI real-UDP server on :6000
    mkdoc.py                    # markdown -> www/documentation.html (stdlib only)
    mkicons.py                  # Pillow icon generator (optional, the PNGs are committed)
  tests/
    harness/c4shim.lua          # fake C4 object + globals, in Lua (Lua 5.1 compatible)
    harness/env.py              # lupa host: loads the shim + driver, simulated clock, wires the network to H2Sim
    test_h2proto.py test_queue.py test_transport.py test_presets.py test_state.py
    test_xml_consistency.py     # driver.xml <-> Lua name consistency, XML well-formedness, id ranges
    test_e2e_*.py               # end-to-end scenarios: driver + harness + simulator
    run.sh                      # creates .venv (lupa), runs `python -m unittest discover -s tests -v`
```

**Runtime target.** The code must run on **Lua 5.1 and LuaJIT 2.1**. Tests run under both through `lupa.lua51` and
`lupa.luajit21`. That means no `goto`, no `//`, no bitwise operators, no integer/float distinctions, and nothing beyond
`string.format("%d", n)` when building integers.

**Modules.** Files are loaded with `require("lib.h2proto")` and so on. Each lib module returns a table (it does not create
globals) and receives the `C4` object and its helpers through its constructor or init function, so it can be tested in isolation.

**Globals.** Only `driver.lua` defines Control4 globals: `OnDriverInit`, `OnDriverLateInit`, `OnDriverDestroyed`,
`OnPropertyChanged`, `ExecuteCommand`, `ReceivedFromProxy`, `ReceivedFromNetwork`, `OnConnectionStatusChanged`,
`OnNetworkBindingChanged`, `OnServerDataIn`, `OnServerStatusChanged` and `GetCommandParamList`.

## 2. Control4 rules that must hold

- **`OnDriverInit`.** It may only call `C4:AddVariable` (in the fixed order of §6), `print`, `C4:ErrorLog`/`C4:DebugLog`
  and local table setup.
  - Every other C4 call (network, `SetTimer`, `UpdateProperty`, `UpdatePropertyList`, `SetPropertyAttribs`, `SetVariable`,
    `FireEvent`, `JsonDecode`/`JsonEncode`, `GetBindingAddress`, `PersistGetValue` and the rest) waits until `OnDriverLateInit`
    or later.
  - Persist calls are technically allowed earlier, but they are kept in LateInit too.
- **`OnDriverLateInit(driverInitType)`** does the following, in order:
  1. Cancel all known timers.
  2. Load the persisted state.
  3. Rebuild the DYNAMIC_LISTs from the cache.
  4. Apply property visibility.
  5. Update read-only status properties.
  6. Start the transport if an IP is known.
  7. Schedule the first heartbeat 2–5 s later.
  - It **sends no state-changing command to the H2** and **sends no ON/OFF notify**, unless `Announce Power at Startup = Yes`.
- **`OnDriverDestroyed`.** Cancels every timer and persists the target and other state.
- **Timers.** Use only `C4:SetTimer(ms, fn[, repeat])`; the returned object has `:Cancel()`. All timers are tracked in one
  table so they can be cancelled together.
- **JSON.** `C4:JsonDecode` is always wrapped in `pcall`. Outgoing commands are built by hand with `string.format("%d")`,
  never with `JsonEncode`.
- **Notifications.**
  - `C4:SendToProxy(5001, "ON"|"OFF", {}, "NOTIFY")`
  - `C4:SendToProxy(5001, "INPUT_CHANGED", {INPUT = "100N"}, "NOTIFY")`
- **Properties.**
  - Status: `C4:UpdateProperty(name, value)`.
  - Lists: `C4:UpdatePropertyList(name, "a,b,c", current)`, where `current` must be an element of the list.
  - Show/hide: `C4:SetPropertyAttribs(name, 0|1)` (0 = show, 1 = hide).
- **Variables.** `C4:SetVariable(name, value)` with string values; BOOL is "1"/"0".
- **Events.** `C4:FireEvent(name)`.
- **Persistence.** `C4:PersistSetValue(key, luaTable)` / `C4:PersistGetValue(key)`, both wrapped in `pcall`.
- **Binding status.** `C4:SetBindingStatus(6001, "online"|"offline")`.
- **Proxy device id.** `next(C4:GetBoundConsumerDevices(C4:GetDeviceID(), 5001))`. A source bound to an input is found with
  `C4:GetBoundProviderDevice(proxyId, 1000+N)` (it can be nil).
- **Room.** `C4:RoomGetId()`, and `C4:SendToDevice(roomId, "SELECT_VIDEO_DEVICE", {deviceid = id})`. Both are only used when
  `Programming Recall Selects Room Source = Yes`.
- **Logging.** One `Log(level, fmt, ...)` helper in util. `print` output only appears while `Debug Mode = On`, and errors also
  go to `C4:ErrorLog`. Debug Mode turns itself off after 10 h through a one-shot timer.

Docs to check signatures against: Snap One's DriverWorks documentation repositories on GitHub (`snap-one/docs-driverworks-api`, `docs-driverworks-xml`,
`docs-driverworks-fundamentals`).

## 3. driver.xml (FROZEN parts in bold)

- **`devicedata` metadata**: as in PLAN.md §2.2.
  - `<name>NovaStar H2 Video Wall</name>`, `<model>H2</model>`, `<manufacturer>NovaStar</manufacturer>`.
  - `<creator>BiWire Solutions</creator>`, `<version>1</version>`, `control lua_gen`, `controlmethod ip`.
  - `<small image_source="c4z">icons/device_sm.png</small>`, `<large image_source="c4z">icons/device_lg.png</large>`.
  - `<minimum_os_version>3.3.0</minimum_os_version>`.
- **Proxies**: `<proxy proxybindingid="5001" name="NovaStar H2" primary="True">tv</proxy>`, and only that one.
- **Capabilities** as in PLAN §2.2, but with `video_consumer_count 8`.
- **Connections**
  - **5001** TV, type 2.
  - **6001** "Network", type 4, `UDP` class, port 6000.
    - Port options: `auto_connect True`, `monitor_connection False`, `keep_connection True`, `suppress_connection_events True`.
  - **7000** "Room Selection - Video", type 7, `proxybindingid="5001"`, class `VIDEO_SELECTION` only.
  - **1001–1008** "Preset 1"…"Preset 8".
    - Each: type 5, consumer True, linelevel True, class `HDMI`, `proxybindingid="5001"`.
- **`<config>`** contains, in this order:
  - The power elements: `DiscreteCodes`, 0, 0, False.
  - `<documentation file="www/documentation.html"/>`.
  - `<script file="driver.lua" jit="1"/>`.
  - `properties`, `actions`, `commands`.
- **`<events>`** sits directly under `devicedata`.

### 3.1 Properties (exact names; a list after the colon means type LIST)

| Name | Type | Default / range | Notes |
|---|---|---|---|
| `Driver Version` | STRING ro | | Lua sets it from `C4:GetDriverConfigInfo("version")`. |
| `Connection Status` | STRING ro | `Not configured` | e.g. `Online 192.168.1.50 (12 ms)`, `Offline since 14:02`, `Sending - no replies (check UDP Transport)` |
| `Capabilities` | STRING ro | `Unknown` | e.g. `Screens R0400: yes · State R0401: yes · Init R0118: no` |
| `Presets Discovered` | STRING ro | `None yet` | e.g. `23 presets (screen 1) at 14:02` / `partial (12)` |
| `Current Preset` | STRING ro | `Unknown` | `3 - Quad View (assumed)` / `(confirmed)` |
| `Wall State` | STRING ro | `Unknown` | `Picture` / `Black`, plus ` (confirmed)` / ` (assumed)` |
| `Last Error` | STRING ro | `` | |
| `Setup Checklist` | STRING ro | | Items joined by ` · `, or `All good` |
| `Preset Map` | STRING ro | | `P1 [Apple TV] -> 3 - Apple TV Full · P2 [—] -> (none) …` |
| `H2 Firmware` | STRING | `` | Free text the dealer fills in. |
| `Screen` | DYNAMIC_LIST | `1` | Items `"<screenId+1> - <name>"`, or plain numbers `"1"`…`"16"`. |
| `Presets In Use` | RANGED_INTEGER | 8 (1–8) | Hides rows only. |
| `Preset 1 Layout` … `Preset 8 Layout` | DYNAMIC_LIST | `(none)` | Items `"(none)"` plus `"<n> - <name>"`. |
| `Favorites` | STRING | `` | Comma-separated 1-based H2 preset numbers. |
| `Power Off Behavior` | LIST: `Fade to Black`, `Recall Preset`, `Do Nothing` | `Fade to Black` | |
| `Power Off Preset` | DYNAMIC_LIST | `(none)` | Visible only in Recall Preset mode. |
| `Power On Preset` | DYNAMIC_LIST | `(last used)` | Items `"(last used)"` plus presets. |
| `Programming Recall Clears Blackout` | LIST: `Yes`, `No` | `Yes` | |
| `Programming Recall Selects Room Source` | LIST: `No`, `Yes` | `No` | |
| `Device ID` | RANGED_INTEGER | 0 (0–255) | |
| `Poll Interval (s)` | RANGED_INTEGER | 30 (10–300) | Heartbeat interval while online. |
| `Command Timeout (ms)` | RANGED_INTEGER | 1000 (300–3000) | |
| `Command Retries` | RANGED_INTEGER | 2 (0–3) | Applies to writes. |
| `Post-Write Settle (ms)` | RANGED_INTEGER | 100 (0–2000) | |
| `Pending Command Lifetime (min)` | RANGED_INTEGER | 10 (0–60) | 0 = off. |
| `UDP Transport` | LIST: `Network Binding`, `Dynamic - Ephemeral Port`, `Dynamic - Source Port 6000`, `Server Socket Port 6000` | `Network Binding` | |
| `Notification Mode` | LIST: `Auto`, `Confirmed`, `Optimistic` | `Auto` | |
| `After H2 Restart` | LIST: `Mark Unknown`, `Re-apply` | `Mark Unknown` | |
| `Announce Power at Startup` | LIST: `No`, `Yes` | `No` | |
| `FTB Write Polarity` | LIST: `Standard`, `Inverted` | `Standard` | Standard: black = type 0. |
| `FTB Read Polarity` | LIST: `Standard`, `Inverted` | `Standard` | Standard: `Ftb.enable` 0 = black. |
| `Max Preset Number` | RANGED_INTEGER | 128 (16–2000) | |
| `Allow Raw Commands` | LIST: `No`, `Read Only`, `All Except Destructive` | `No` | |
| `Debug Mode` | LIST: `Off`, `On` | `Off` | |

There is no IP property: the IP comes from the 6001 binding (Composer Network tab).

### 3.2 Commands (`<commands>`; they arrive in `ExecuteCommand` under their exact names)

| Command | Parameters | Behaviour |
|---|---|---|
| `Recall Preset` | `Preset` (DYNAMIC_LIST) | Value `"<n> - <name>"`; only the leading number is parsed. |
| `Recall Preset Number` | `Number` (RANGED_INTEGER 1–2000) | |
| `Stage Preset` | `Preset` (DYNAMIC_LIST) | Recalls, never un-blacks. |
| `Step Preset` | `Direction` (LIST Next, Previous) | |
| `Set Fade To Black` | `State` (LIST Black, Picture, Toggle) | |
| `Set Brightness` | `Level` (RANGED_INTEGER 0–100) | |
| `Step Brightness` | `Direction` (LIST Up, Down), `Amount` (RANGED_INTEGER 1–50) | |
| `Save Brightness` | none | |
| `Refresh Presets` | none | |

`GetCommandParamList("Recall Preset"|"Stage Preset", "Preset")` returns the array of `"<n> - <name>"` entries.

### 3.3 Actions (`<actions>`; they arrive as `ExecuteCommand("LUA_ACTION", {ACTION = <command>})`)

| Command | Display name |
|---|---|
| `REFRESH` | Refresh Presets and Screens |
| `REPROBE` | Re-probe Capabilities |
| `TEST_CONNECTION` | Test Connection |
| `IDENTIFY` | Identify Screen (FTB blink) |
| `PRINT_PRESETS` | Print Preset List |
| `PRINT_DIAGNOSTICS` | Print Diagnostics |
| `PAUSE_POLLING` | Pause Polling (2 h) |
| `RESUME_POLLING` | Resume Polling |
| `CLEAR_CACHE` | Clear Cached State |
| `RAW_COMMAND` | Send Raw Command |

`RAW_COMMAND` takes one STRING parameter, `JSON`. It is checked against `Allow Raw Commands`; `W010B`, `W0602` and `W0603`
are **always** blocked.

### 3.4 Events (`<events>`; the ids are frozen)

| id | Name |
|---|---|
| 1 | Device Online |
| 2 | Device Offline |
| 3 | Preset Recalled |
| 4 | Command Failed |
| 5 | Preset List Changed |
| 6 | Fade To Black On |
| 7 | Fade To Black Off |

The descriptions follow the pattern `When NAME …`.

## 4. Module interfaces

### util.lua

- `U.new(C4)` → `u`
- Logging: `u.log(level, fmt, ...)` with levels `"error"`, `"warn"`, `"info"`, `"debug"`; `u.setDebug(bool)`.
- Strings: `u.trim(s)`, `u.split(s, sep)`, `u.leadingInt(s)` (→ number or nil), `u.sanitizeName(s, maxChars=40)`.
  - `sanitizeName` replaces commas with spaces, collapses whitespace and truncates on UTF-8 code-point boundaries.
- Persistence (pcall-wrapped): `u.persistGet(key, default)`, `u.persistSet(key, value)`.
- Time: `u.nowMs()` returns `C4:GetTime()`.
- Timers: `u.timer(ms, fn, repeat)` (tracked; returns a handle with `:Cancel()`) and `u.cancelAllTimers()`.

### h2proto.lua (pure)

**Builders.** Each returns `{cmd=, payload=, kind="write"|"read", screenId=}`. The payload is the compact JSON string with
`[` `]` and all integers formatted with `%d`.

| Builder | Payload |
|---|---|
| `P.loadPreset(dev, screen, presetId)` | `[{"cmd":"W0605","deviceId":D,"screenId":S,"presetId":P}]` |
| `P.ftb(dev, screen, typ)` | `[{"cmd":"W0409","deviceId":D,"screenId":S,"type":T}]` |
| `P.brightness(dev, screen, lvl)` | `W0410` with `"brightness"` |
| `P.saveBrightness(dev, screen, lvl)` | `W0417` with the same body |
| `P.presetList(dev, screen, companionForm)` | `[{"cmd":"R0600","param0":D,"param1":S}]`; `companionForm` adds `"param2":1,"param3":0` |
| `P.screenList(dev)` | `[{"cmd":"R0400","deviceId":D}]` |
| `P.screenState(dev, screen)` | `[{"cmd":"R0401","deviceId":D,"param0":D,"param1":S}]` |
| `P.connector(dev, slot, conn)` | `[{"cmd":"R0103","param0":D,"param1":slot,"param2":conn}]` |
| `P.screenOutput(dev, screen)` | `[{"cmd":"R0405","param0":D,"param1":S}]` |
| `P.initStatus(dev)` | `[{"cmd":"R0118","param0":D}]` |
| `P.raw(json)` | `cmd` taken from the JSON by pattern; `kind` = `"read"` if it starts with R, else `"write"`. |

**Parsing.**

- `P.extractArrays(data)` → list of top-level `[...]` substrings, plus a `remainder` string.
  - It is a string- and escape-aware bracket-depth scanner and handles `"]["` concatenation.
- `P.decode(arrStr, jsonDecode)` → `ok, list` of normalised objects. Keys are trimmed and lowercased recursively; numbers stay
  numbers.
- `P.ackOf(obj)` → `"ok"` | `"error"` | `nil` (trimmed, lowercased).
- `P.cmdOf(obj)` → upper-case cmd or nil.
- `P.shapeOf(obj)` → the guessed cmd for replies that carry no cmd:
  - `presets` → R0600
  - `screens` → R0400
  - `ftb`/`blackout`/`freeze` → R0401
  - `isignal`/`interfacetype` → R0103
  - `rate` → R0118
  - `screeninterfaces`/`mosaic` → R0405
- Field parsers:
  - `P.parsePresets(obj)` → sorted list `{ {id=presetId, name=sanitized}, ... }`.
  - `P.parseScreens(obj)` → `{ {id, name} }`.
  - `P.parseScreenState(obj)` → `{ftbBlackRaw=0/1/nil, brightness=n|nil, freeze=0/1|nil}`.
    - Reads `ftb.enable` or `blackout` and returns the raw value; the polarity is applied by the caller.
  - `P.parseInit(obj)` → rate or nil.
- Salvage, used when decoding fails:
  - `P.salvagePresets(raw)` → list of `{id, name}` recovered from complete objects. Handles either key order, case-insensitive
    keys, `\"` and `\uXXXX` escapes (including surrogate pairs).
  - `P.salvageScreenState(raw)` → the same fields as `parseScreenState`, recovered by pattern.

### queue.lua

- `Q.new(opts)` where `opts` contains:
  - `send(payload)`, `timer(ms, fn)` (returns an object with `:Cancel()`), `now()`, `log`.
  - `timeoutMs`, `retryDelays` (`{1000, 1500, 2500}`), `lateGraceMs` (400), `gapMs` (100), `settleMs`, `pollQuietMs` (2000),
    `maxDepth` (20).
- `q:enqueue(job)` → job handle. A job has these fields:
  - `cmd`, `payload`, `class` (`"USER"` | `"POLL"`), `key` (coalesce key or nil), `retries`, `screenId`.
  - `onDone(ok, replyObj|nil, reason)`, where `reason` ∈ `"ok"`, `"error"`, `"timeout"`, `"dropped"`, `"replaced"`.
- Ordering:
  - USER jobs go before POLL jobs.
  - A new job with the same `key` replaces a pending (not in-flight) job in place; the old one ends with `onDone(false, nil, "replaced")`.
  - On overflow, the oldest POLL is dropped first; if the queue is still full, the new job is refused (`"dropped"`).
- Sending:
  - One job in flight.
  - The next send waits `gapMs` after a reply or timeout.
  - It waits `settleMs` after a USER write ack when the next job is a USER job.
  - POLL jobs wait until `pollQuietMs` after the last write ack.
- `q:onReply(obj)` → `"matched"` | `"late"` | `"stray"`.
  - A reply matches the in-flight job when its cmd matches (or, with no cmd, its `shapeOf` matches) and, if the reply echoes
    `screenid`, that matches too.
  - "error" ends the job immediately with `ok=false` and no retry. "ok", or a read reply with data and no ack, ends it with `ok=true`.
  - A reply that matches a job which timed out less than `lateGraceMs` ago, while its retry has not been sent yet, is accepted:
    the retry is cancelled and the result is `"late"` with `ok=true`.
- On timeout: retry after `retryDelays[attempt]` until `retries` is exhausted, then `onDone(false, nil, "timeout")`.
- Other methods:
  - `q:clear(reason)`
  - `q:pause(bool)` (POLL jobs only)
  - `q:stats()` → counters (sent, acked, errors, timeouts, late, stray, retries) and depth.
  - `q:history()` → the last 20 `{t, dir="tx"|"rx", cmd, ack, bytes}` entries.

### transport.lua

- `T.new(C4, u, opts)` where `opts` contains `onDatagram(data, fromIp)`, `onStatus(bool)` and `log`.
- `t:configure(mode, ip)` with mode one of the four `UDP Transport` values.
  - **Network Binding**: send with `C4:SendToNetwork(6001, 6000, payload)`. If no `ONLINE` has arrived within 5 s of configure,
    call `C4:NetConnect(6001, 6000)` once.
  - **Dynamic - Ephemeral Port** and **Dynamic - Source Port 6000**:
    - `C4:CreateNetworkConnection(6100, ip, "UDP")`
    - `C4:NetPortOptions(6100, 6000, "UDP", {AUTO_CONNECT=true, MONITOR_CONNECTION=false, KEEP_CONNECTION=true, SUPPRESS_CONNECTION_EVENTS=true, MIRROR_UDP_PORT=<false|true>})`
    - `C4:NetConnect(6100, 6000, "UDP")`
  - **Server Socket Port 6000**: `C4:CreateServer(6000, "", true, "h2")`; send with `C4:ServerSend(6000, payload, ip)`.
- `t:send(payload)` → bool.
- Inbound callbacks:
  - `t:onNetworkData(binding, port, data, from)`:
    - Accepts data only on the active binding.
    - Drops it (and counts `foreignDrops`) when `from` is present and is not the H2's IP.
    - Calls `onDatagram`.
  - `t:onServerData(handle, data, address, port)` → `onDatagram` when the address equals the IP.
  - `t:onConnectionStatus(binding, port, status)`.
- `t:recycle()` disconnects and reconnects the active socket.
- `t:stop()`.
- `t:counters()` → `{sent, received, foreignDrops}`.

### presets.lua

- `PR.new(u)` → `pr`.
- `pr:setFromDiscovery(screenId, list, complete)` → `changed` (bool). The cache is `{[id] = name}` and is persisted per screen.
- Lookups:
  - `pr:items(includeExtra)`
    - Returns display strings `"<id+1> - <name>"` sorted by number.
    - Adds the numeric fallback `"1"`…`"max(64, highestMapped, maxPresetNumber)"` when discovery is partial or missing.
    - `includeExtra` contains values that must be present: stored property values are always spliced in.
  - `pr:nameOf(number)`.
  - `pr:exists(number)` → `true` | `false` | `nil` (nil = unknown).
- Map: `pr:mapGet(slot)`, `pr:mapSet(slot, number|nil, nameAtMapping)`. The backup map is persisted under `"map"`.
- `pr:checklist()` → the issues list: missing numbers, changed names (by comparing the name stored at mapping time) and so on.

### state.lua (reconciler)

- `S.new(opts)` where `opts` contains `send(jobSpec)` (wraps queue enqueue), `notify(kind, data)`, `log`, `now`.
- Target: `{preset = n|nil, black = bool|nil, brightness = n|nil}`. Confirmed: the same fields, plus a `confirmed` source flag
  per field (`"device"` | `"ack"` | `"assumed"` | `"unknown"`).
- `s:setTarget(fields, opts)`
  - `opts.dirty` forces the re-send even when the confirmed state matches.
  - `opts.origin` ∈ `"user"`, `"program"`, `"stage"`, `"power"`.
- `s:reconcile()` emits at most one W0605, then W0409, then W0410, in that order, as USER jobs with coalesce keys
  `"preset"`, `"ftb"` and `"brightness"`. On ack it updates confirmed and calls `notify`.
- `s:onOffline()` and `s:onOnline()` handle pending replay: in Confirmed mode, unmet targets younger than `pendingLifetimeMs`
  are replayed once on online.
- `s:serialize()` / `s:restore(t)`.

## 5. Behaviour rules (the driver.lua glue)

### Proxy commands (binding 5001)

- **`SET_INPUT {INPUT}`**
  1. `n = tonumber(INPUT) % 1000`. Only 1..8 are valid; anything else is logged and ignored.
  2. A duplicate of the same n within 2 s is ignored. The duplicate filter is cleared whenever any other recall or FTB target is set.
  3. Look up `Preset n Layout`.
     - A number p: `target{preset=p, black=false}`, dirty, origin user.
     - `(none)`: `target{black=false}` only.
  4. After the preset ack (or right away for `(none)`), send `INPUT_CHANGED {INPUT=tostring(1000+n)}`, set the variables and
     persist `lastInput=n`.
- **`ON`**
  - Hold 300 ms. If a `SET_INPUT` arrives in that window, it is the SET_INPUT path above (which also un-blacks).
  - Otherwise, a stand-alone ON:
    - **Fade to Black** / **Recall Preset**: if `Power On Preset` is set, recall it; else re-recall `lastInput`'s mapping; then
      `black=false`. All of this is dirty.
    - **Do Nothing**: no traffic.
  - Notify `ON` after the un-black ack (Do Nothing: immediately).
- **`OFF`**
  - **Fade to Black**: `target{black=true}`, dirty. Notify `OFF` after the ack.
  - **Recall Preset**: recall `Power Off Preset` (dirty). Notify `OFF` after the ack.
  - **Do Nothing**: notify `OFF` immediately.
  - The OFF target wins over any earlier queued un-black (the reconciler emits only the latest target).
- **`INPUT_TOGGLE` / `PULSE_INPUT` / `TV_VIDEO`**: next mapped slot, starting from the last *requested* slot.
- **`PULSE_CH_UP` / `PULSE_CHANNEL_UP` / `PRESET_UP`** (and their DOWN versions):
  - Next or previous Favorite if Favorites is set, otherwise the next or previous mapped slot.
  - Rate-limited to 1 step per 250 ms.
- **`NUMBER_1`…`NUMBER_8`**: select that slot immediately (there are only 8 slots, so no multi-digit buffer).
- **`PROGRAM_A`…`D`**: Favorites 1–4.
- **`PASSTHROUGH`**: dispatch `tParams.PASSTHROUGH_COMMAND` again.
- **Everything else**: logged at debug level and ignored.

### Recall by number (programming, favourites, remote stepping)

- Target preset = p; `black=false` if `Programming Recall Clears Blackout = Yes` (`Stage Preset` never un-blacks).
- `INPUT_CHANGED` rule:
  - If `lastInput`'s mapping is p, report `lastInput`.
  - Otherwise report the lowest slot mapped to p.
  - Otherwise don't send `INPUT_CHANGED`.
- If `Selects Room Source = Yes` and a source is bound to that slot: `SendToDevice(roomId, "SELECT_VIDEO_DEVICE", {deviceid = <source>})`.

### FTB polarity

- Write: black = type 0 (Standard) or 1 (Inverted).
- Read: black when `ftbBlackRaw == 0` (Standard), or `== 1` (Inverted).

### Liveness, probing and status

- **Heartbeat.**
  - `R0103` (slot 0, connector 0), POLL class, 0 retries.
  - Every `Poll Interval` while online (±10 % jitter) and every 5 s while offline.
  - Any reply proves the H2 is alive, including "error" and stray replies.
- **Online/offline.**
  - Offline after 3 consecutive missed heartbeats. Online after 2 consecutive datagrams.
  - On a transition, update the `ONLINE` variable, the Connection Status property, the binding status and fire Device Online/Offline.
  - Optimistic mode suppresses all of this.
- **Outage length.** The gap is measured from the last datagram before the outage to the first after it.
  - Under 3 min: no re-probe.
  - Over 3 min: re-probe, re-run R0600, and apply `After H2 Restart`.
  - Over 10 min: full rediscovery as well.
  - Offline longer than 60 s: `t:recycle()` once per minute.
- **Probes.** Run R0400, R0401 and R0118 after the first online and on `REPROBE`.
  - "ok" → supported.
  - "error" → unsupported, except within 120 s of a reconnect, when it means retry later.
  - Timeout while other replies are arriving → strike; 3 strikes → unsupported.
- **R0118 gate.** If supported, poll R0118 every 5 s until `rate >= 100`, or until 60 s of good heartbeats have passed. Then
  run discovery.
- **Discovery.**
  - Validate the screen with R0405. This only ever warns.
  - Run R0600 with the plain form.
    - If the reply is undecodable, salvage it and mark it partial.
    - If the count is suspiciously round (16, 32, 64, 128), also run the companion form and merge.
  - Refresh every 30 min.
  - On change: fire `Preset List Changed` and redraw every DYNAMIC_LIST with the stored values spliced in.
- **R0401 state poll.** Every 60 s, only if supported.
  - The trust check: two disagreements with the driver's own confirmed `W0409` mark FTB readback as untrusted.
  - When trusted, an external FTB change updates `FTB_ACTIVE`, fires the events and notifies ON/OFF in Fade to Black mode.
  - Brightness readings are ignored for 3 s after a `W0410`.
- **Notification Mode.**
  - **Confirmed**: notify after the ack.
  - **Optimistic**: notify immediately. Nothing is held pending, and the offline events are suppressed.
  - **Auto**: Confirmed, but after 20 consecutive sends with zero datagrams received it switches to Optimistic and shows
    `Sending - no replies (check UDP Transport)`. The first datagram switches it back.
- **Brightness auto-disable.** Two "error" acks on W0410 disable the brightness commands, which then report
  `Brightness not supported on this screen`.

### Status properties

- `Setup Checklist` lists, as applicable:
  - no IP
  - offline
  - no replies
  - screen not found (R0405 error)
  - mapped slot with no bound source
  - bound source with `(none)` mapping
  - preset missing on H2
  - preset name changed
  - partial preset list
- `Preset Map` shows each slot as `P<n> [<bound source name or —>] -> <mapping>`.

## 6. Variables (`C4:AddVariable` in `OnDriverInit`, in exactly this order; all read-only)

| # | Name | Type | Initial value |
|---|---|---|---|
| 1 | `ONLINE` | BOOL | `"0"` |
| 2 | `CURRENT_PRESET_NUMBER` | INT | `"0"` |
| 3 | `CURRENT_PRESET_NAME` | STRING | `""` |
| 4 | `CURRENT_PRESET_CONFIRMED` | BOOL | `"0"` |
| 5 | `FTB_ACTIVE` | BOOL | `"0"` |
| 6 | `BRIGHTNESS` | INT | `"-1"` |
| 7 | `LAST_ERROR` | STRING | `""` |

## 7. Test harness contract

**`tests/harness/c4shim.lua`** defines a global `C4` table and the `Properties` and `Variables` globals. Records are kept in
`C4SHIM` (an inspectable table).

- **Mocked behaviour:**
  - Recorded calls: `SendToProxy`, `UpdateProperty`, `UpdatePropertyList`, `SetPropertyAttribs`, `FireEvent`.
  - Variables: `AddVariable` and `SetVariable`, which also update `Variables`.
  - Persistence: an in-memory store behind the persist calls.
  - Time: `GetTime` and `SetTimer` run on a simulated clock (`C4SHIM.now`); `C4SHIM.advance(ms)` fires due timers in order,
    including repeats.
  - JSON: `JsonDecode`/`JsonEncode` are delegated to Python through hooks the host sets.
  - Network: `SendToNetwork`, `CreateNetworkConnection`, `NetPortOptions`, `NetConnect`, `NetDisconnect`, `CreateServer` and
    `ServerSend` call `C4SHIM.netHook(...)`.
  - Binding status: `GetBindingAddress(6001)` returns `C4SHIM.ip`; `SetBindingStatus` is recorded.
  - Devices: `GetDeviceID` returns 100; `GetBoundConsumerDevices(100, 5001)` returns `{[101]="NovaStar H2"}`;
    `GetBoundProviderDevice(101, id)` reads `C4SHIM.bound[id]`; `GetDeviceDisplayName` is supported.
  - Room: `RoomGetId` returns 200; `SendToDevice` is recorded.
  - Version: `GetVersionInfo` returns `{version="4.2.1.0"}`; `GetDriverConfigInfo("version")` returns `"1"`.
  - Logging: `ErrorLog`/`DebugLog` are recorded.
- **Init guard:** while `C4SHIM.inInit` is true, any C4 call other than `AddVariable`/`ErrorLog`/`DebugLog` raises an error,
  which enforces the §2 rule.

**`tests/harness/env.py`** provides `Env(runtime="lua51"|"luajit21", sim=H2Sim(...), ip="192.168.1.50")`.

- It sets `package.path` to `src/?.lua`, loads the shim, then `driver.lua`, then calls `OnDriverInit("DIT_ADDING")` and
  `OnDriverLateInit("DIT_ADDING")`.
- **Network:** `netHook` sends payloads to `sim.handle(payload, now)`. The sim returns `[(delayMs, bytes)]`, which the env
  schedules on the simulated clock and delivers through `ReceivedFromNetwork(6001, 6000, bytes, ip)` (or the active binding or
  server path).
- **Helpers:**
  - Proxy calls: `proxy(cmd, params)` calls `ReceivedFromProxy(5001, cmd, params)`.
  - Driver calls: `execute(cmd, params)`, `action(name)` and `set_property(name, value)` (which also calls `OnPropertyChanged`).
  - Time: `advance(ms)`.
  - Read-back: `notifies()`, `events()`, `prop(name)`, `var(name)`, `sent()` (the payloads the sim received).

**`tools/h2sim.py`** provides `class H2Sim` with:

- **Settings:** `firmware="v2"|"v107"`, `screens`, `presets` (`{screen: {id: name}}`), `busy_ms` (per command type, default
  W0605 = 300, W0409 = 200, others = 0), `latency_ms` = 5, `truncate_at` = None|1024, `drop_replies` = False, `reply_to_source`
  = True, `space_in_ack` = False, `omit_cmd_in_reads` = False, `ftb_read_inverted` = False, `offline` = False.
- **Behaviour:**
  - It is busy for `busy_ms` after accepting a write, and ignores any command (no reply) while busy.
  - Unknown commands get `"ack":"Error"`. On `v107`, R0400/R0401/R0118 are unknown.
  - W0605 to a missing preset gets "Error".
  - It tracks `current_preset`, `ftb`, `brightness`.
  - R0401 returns nested `Ftb{enable}`, using 0 = black.
- **CLI:** `python tools/h2sim.py --port 6000` runs the same logic on a real UDP socket, replying to the sender's address.

## 8. Build

- `build.sh` runs `tools/mkdoc.py`, then zips `src/` → `dist/novastar_h2_videowall_beta.c4z`, keeping the file paths relative
  so `driver.xml` sits at the archive root.
- `build.sh release` writes `dist/novastar_h2_videowall.c4z` instead.
- Before zipping it checks the XML with `xmllint --noout`.
