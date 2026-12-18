# NovaStar H2 Control4 Driver: Research and Plan

> **Design history.** This document was written while the driver was being designed (October 2026). It is kept
> for anyone who wants to understand *why* the driver works the way it does. The code, the
> [user guide](../../src/www/documentation.md) and [SPEC.md](./SPEC.md) describe what was actually built.

**Goal:** a Control4 DriverWorks driver (`.c4z`) that makes a NovaStar H2 video wall processor act as a
**video endpoint** in a Control4 room. Choosing a source changes the wall by **recalling an H2 preset**, and all
control runs **over IP**.

Status: research and design are done. **Nothing is built yet.** Section 10 lists the decisions to make before the first build.

Confidence tags used throughout:

- **[V]** verified against a primary source: the NovaStar protocol PDF, Control4 docs, or working code.
- **[I]** inference.
- **[U]** needs a test on real hardware.

---

## 0. Summary

| | |
|---|---|
| **Control link** | JSON over **UDP port 6000**, one command per packet; replies go back to the sender's port [I – every working client relies on this; bench Gate 1 confirms]. There is no TCP JSON command API (the HTTP APIs are covered in §1.2). |
| **Change input** | Each Control4 video input (Input 1–16) is mapped to an H2 **preset** with `W0605`. Watch-menu selection → Control4 `SET_INPUT` → preset recall [V]. |
| **Power** | No power or standby command was found in V1.0.7 or any implementation examined [I]. Control4 ON/OFF is mapped to **Fade-to-Black** (`W0409`), or optionally to an "off" preset. |
| **Biggest limitation** | No known UDP command reads **which preset is showing** [I]. The driver tracks what it last sent. True readback needs one of the H2's HTTP APIs, planned for v1.1. |
| **Biggest device rule** | The H2 runs **one command at a time** and silently ignores anything sent while it is busy [V]. The driver needs a strict one-at-a-time queue with timeouts and retries. |
| **Things to freeze in v1** | Control4 does not allow proxies to be added or removed, or connections removed or retyped, after release. So the proxy list (TV only, or TV + Experience button), the input count and the room binding's audio classes must be decided **before the first install**. |
| **Already on the market** | 4Drivers "NovaStar LED Processors" (~$120, H-series = preset loading only) and Intrinsic Dev "Just Video Walls" (one-way). Neither gives a proper video-endpoint input model or state feedback. |

---

## 1. Research findings

### 1.1 How the H2 is controlled (NovaStar Control Protocol V1.0.7 + working code)

- **Transport.** UDP to port 6000. Each datagram is a JSON array, for example
  `[{"cmd":"W0605","deviceId":0,"screenId":0,"presetId":0}]` [V].
- **Replies** come back to the sender's source port [I]. NovaStar's own Companion module, QSC's Q-SYS plugin, C# and
  Python clients all bind a random local port and receive replies on it. One 2026 project reports this working on an H2,
  but no packet capture exists, so bench Gate 1 confirms it. RS-232 is also available (9600 8N1), but IP is the target here.
- **One command at a time** [V]. Commands that arrive while the splicer is busy are dropped with no reply. NovaStar recommends a 1 s timeout.
- **Reply format.** `[{"cmd":"W0605","deviceId":0,"ack":"Ok"}]`, or `"ack":"Error"` for a bad or unsupported command, or a screen/preset that doesn't exist [V].
  - The PDF shows `" Ok"` with a leading space. That is a typo. Compare trimmed and case-insensitive.
  - Match each reply to its request using the echoed `cmd`.
- **Never batch.** Send one `{}` per packet. NovaStar's own code notes that batched sub-commands may only apply one [V].
- **Numbering.**
  - `presetId` starts at 0: web UI "preset 1" = `presetId 0` [V].
  - Presets belong to a screen, and IDs **can have gaps**, so always key on the ID, never on list position [V].
  - `deviceId` is 0 for a single unit [V].

**Commands this driver uses**

| Code | Purpose | In V1.0.7? | Notes |
|---|---|---|---|
| `W0605` | Load preset `{deviceId, screenId, presetId}` | yes [V] | Core "change input" command. |
| `R0600` | List presets `{param0 dev, param1 screen}` → `[{name, presetId}]` | yes [V] | Fills the property drop-downs. Reply can be large. |
| `W0409` | Fade-to-black `{screenId, type}` | yes [V] | **type 0 = BLACK, 1 = picture**. Inverted polarity, confirmed by 3 sources. |
| `W0410` / `W0417` | Set / save brightness 0–100 | yes [V] | The PDF says it only applies to screens on LED sending cards. |
| `R0103` | Connector info → `iSignal` | yes [V] | Small reply. Used for the heartbeat and input signal status. |
| `R0405` | Screen output info | yes [V] | Checks that the configured screen exists. The reply grows with the number of outputs. |
| `W0506` | Switch a layer's source | yes [V] | `inputId = slot*4 + connector` [V]. Planned for v2. |
| `R0400` | List screens with names | newer firmware [U] | Used by QSC and Companion. Probed at startup. |
| `R0401` | Screen state: FTB, freeze, brightness | newer firmware [U] | `Ftb.enable` **0 = black**. Gives real FTB feedback where supported. Medium-size reply (grows with outputs). |
| `R0506` | Current source on a layer | newer firmware [U] | Partial "what's on screen" readback over UDP (QSC). Planned for v2. |
| `R0118` / `W0120` | Init status / heartbeat | newer firmware [U] | Used to wait for an H2 that is still booting. |
| `W040A` | Screen freeze | newer firmware [U] | Optional extra. |
| `W0412` | Live/Preview mode, Take | newer firmware [U] | Only needed if the screen runs in Pre-Edit mode. |
| `W0303` | Test pattern (per output) | newer firmware [U] | Commissioning tool. |

The V1.0.7 PDF says a command the firmware doesn't support replies `"ack":"Error"`. No one has observed this on an H2 yet
[U – documented; bench test], and the PDF contradicts itself in one place. The driver uses this to **probe** for the newer
commands and falls back to the V1.0.7 set when they are missing. Probes also handle **silence**: if a probe times out 3 times
while other commands in the same period are acked, it is marked unsupported (see §3.5).

**Not possible over UDP:**

- No "which preset is playing" read [I]. None of the examined code has one, NovaStar's own included. The newer protocol revisions
  (V1.0.19/1.0.20) aren't public, so one can't be ruled out. `R0506` (current source per layer) gives a partial readback.
- No power or standby command [I]. None was found in V1.0.7 or any examined code. Power is the rocker switch on the H2. One
  datasheet summary mentions a "Standby Mode", with no command documented for it.
- The device never pushes changes, so all state has to be polled [V].

### 1.2 The HTTP OpenAPI (newer firmware, about V1.6 and later)

- **Endpoint.** `POST http://<ip>:8000/open/api/<module>/<action>`.
- **Request body.** `{body, sign, pId, timeStamp}`.
- **Setup.** The dealer creates a "project" in the H2 web UI under **Settings → OpenAPI Management** to get a `pId`.
- **Signing.** In unencrypted mode, `sign = Base64(lowercase-hex(MD5(timeStamp + pId)))`. Control4 Lua can compute this with
  `C4:Hash` and `C4:Base64Encode`.
- **Key call.** `preset/readPlay {deviceId, screenId}` → `{presetId}` (−1 = none). Together with the web-UI API below, this is
  one of **only two known ways to read the current preset**.
- **Second path: the web-UI API** on port 80. Log in at `/api/user/login` to get a token, then call `/api/preset/readPlay`.
  - This is the only readback path tested on an H2 (one 2026 project).
  - The login encrypts the credentials with DES, which Control4's `C4:Encrypt` may not support [U]. That makes the OpenAPI the
    preferred path for Control4.
- **Hardware status [U].** The OpenAPI path hasn't been verified on an H2 yet.
  - It is still unknown whether `readPlay` reflects presets recalled over UDP (by this driver or another controller). One 2022 report
    says UDP recalls didn't refresh the web UI.
  - If `readPlay` ignores UDP recalls, recall through the OpenAPI's `preset/play` instead.

### 1.3 Control4 side (DriverWorks docs, Control4's own templates and drivers)

- **Endpoint contract.** A video endpoint uses the **TV proxy** [V].
  - Room source selection makes Director send `ON` + `SET_INPUT {INPUT="1001"}`. The value is the driver's own input binding ID.
  - The driver confirms with `INPUT_CHANGED` [V].
  - Room Off sends `OFF` [I]. The only source is a forum post, and it depends on the dealer's power-management setting.
    Bench Gate 5 tests it, because the whole Fade-to-Black power model depends on it.
- **Binding rules.**
  - The room binding must be ID **7000** for auto-binding [V].
  - Video inputs must use IDs **1000–1099** and be declared up front [V]. Video bindings can't be created at runtime.
  - Proxies can **never** be added, removed or retyped after release. Connections can only be **added** [V].
- **Changes made outside Control4.** A change pushed from the device (for example someone changes the preset in the NovaStar web UI)
  **does not** change the room's selected source [V]. It does appear to update the TV proxy's variables and events [I].
- **Startup order.** Almost every API must wait until `OnDriverLateInit`. Only `AddVariable` belongs in `OnDriverInit` [V].
- **Packaging.** A `.c4z` is a plain zip with `driver.xml` at the root. It can be built on Linux with `zip` or with Snap One's
  `dp3` DriverPackager. The Windows DriverEditor isn't needed [V].
- **Certification.** Control4 certification requires SDDP, which the H2 lacks. So this driver ships uncertified and is installed with
  Composer Pro → *Add or Update Driver or Agent* [V].

[`RESEARCH.md`](./RESEARCH.md) condenses the facts from 8 research threads, each re-checked by an independent verifier,
with a confidence tag on every item.

---

## 2. Architecture

### 2.1 Identity and file layout

```
drivers/novastar-h2/
├── PLAN.md                    ← this file
├── RESEARCH.md                ← condensed verified facts
├── src/                       ← zipped as-is into the .c4z
│   ├── driver.xml
│   ├── driver.lua             ← entry points + dispatch tables
│   ├── lib/                   ← transport.lua, queue.lua, h2proto.lua, state.lua, presets.lua, util.lua
│   └── www/
│       ├── documentation.md   (+ Snap One markdown renderer in www/documentation/)
│       └── icons/device_sm.png (16px), device_lg.png (32px), experience_*.png
├── tests/                     ← Lua unit tests with a fake C4 API (runs without hardware)
├── tools/h2sim.py             ← H2 simulator: UDP 6000, "busy" drops, 1024-byte cut-off, Error injection
└── build.sh                   ← zips src/ → novastar_h2_videowall.c4z (+ _beta variant)
```

- **Filename.** `novastar_h2_videowall.c4z`. It must never change, because Composer identifies drivers by filename.
- **Beta builds.** Bench builds use `novastar_h2_videowall_beta.c4z`, so an experiment can never end up in a customer project.
- **Code.** Written from scratch. Snap One's TV template license claims ownership of derivative works, so the patterns are re-implemented, not copied.
- **Encryption.** v1 ships **unencrypted** so the Lua window stays usable for field debugging. Encryption (`encryption="2"`) can be turned on later.

### 2.2 Proxy and connections (FROZEN at v1.0)

```xml
<devicedata>
  <copyright>Copyright 2026 BiWire Solutions</copyright>
  <creator>BiWire Solutions</creator>
  <manufacturer>NovaStar</manufacturer>
  <name>NovaStar H2 Video Wall</name>
  <model>H2</model>
  <created>MM/DD/YYYY HH:MM</created>
  <modified>MM/DD/YYYY HH:MM</modified>
  <version>1</version>
  <control>lua_gen</control>
  <controlmethod>ip</controlmethod>
  <driver>DriverWorks</driver>
  <small image_source="c4z">icons/device_sm.png</small>
  <large image_source="c4z">icons/device_lg.png</large>
  <composer_categories><category>Audio/Video</category></composer_categories>

  <proxies qty="1">
    <proxy proxybindingid="5001" name="NovaStar H2" primary="True">tv</proxy>
  </proxies>

  <capabilities>
    <has_discrete_input_select>True</has_discrete_input_select>
    <has_toad_input_select>False</has_toad_input_select>  <!-- INPUT_TOGGLE still handled in Lua -->
    <has_audio>False</has_audio>
    <has_discrete_volume_control>False</has_discrete_volume_control>
    <has_up_down_volume_control>False</has_up_down_volume_control>
    <has_discrete_mute_control>False</has_discrete_mute_control>
    <has_toggle_mute_control>False</has_toggle_mute_control>
    <has_discrete_channel_select>False</has_discrete_channel_select>
    <has_channel_up_down>False</has_channel_up_down>
    <requires_channel_after_input>False</requires_channel_after_input>
    <video_consumer_count>16</video_consumer_count>
    <video_provider_count>0</video_provider_count>
    <audio_consumer_count>0</audio_consumer_count>
    <audio_provider_count>0</audio_provider_count>
  </capabilities>

  <connections>
    <!-- 5001: TV proxy -->
    <connection><id>5001</id><facing>6</facing><connectionname>TV</connectionname><type>2</type>
      <consumer>False</consumer><audiosource>False</audiosource><videosource>False</videosource><linelevel>False</linelevel>
      <classes><class><classname>TV</classname></class></classes></connection>

    <!-- 6001: UDP to H2 port 6000; dealer sets the IP on Composer's Network tab -->
    <connection><id>6001</id><facing>6</facing><connectionname>Network</connectionname><type>4</type>
      <consumer>True</consumer><audiosource>False</audiosource><videosource>False</videosource><linelevel>True</linelevel>
      <classes><class><classname>UDP</classname><ports><port><number>6000</number>
        <auto_connect>True</auto_connect><monitor_connection>False</monitor_connection>
        <keep_connection>True</keep_connection><suppress_connection_events>True</suppress_connection_events>
      </port></ports></class></classes></connection>

    <!-- 7000: room binding (ID 7000 is mandatory for auto-binding; proxybindingid 5001, not the doc's 5000 typo) -->
    <connection proxybindingid="5001"><id>7000</id><facing>6</facing><connectionname>Room Selection - Video</connectionname>
      <type>7</type><consumer>False</consumer><audiosource>False</audiosource><videosource>True</videosource><linelevel>True</linelevel>
      <classes><class><classname>VIDEO_SELECTION</classname></class></classes></connection>

    <!-- 1001..1016: "Input 1".."Input 16" = preset slots -->
    <connection proxybindingid="5001"><id>1001</id><facing>6</facing><connectionname>Input 1</connectionname>
      <type>5</type><consumer>True</consumer><audiosource>False</audiosource><videosource>False</videosource><linelevel>True</linelevel>
      <classes><class><classname>HDMI</classname></class></classes></connection>
    <!-- … through 1016 -->
  </connections>

  <config>
    <power_management_method>DiscreteCodes</power_management_method>  <!-- [I] AlwaysOn likely stops Room Off reaching us -->
    <power_command_delay>0</power_command_delay>
    <power_delay>0</power_delay>                <!-- [I] non-zero may hold back SET_INPUT after ON -->
    <power_command_needed>False</power_command_needed>   <!-- values match the Pulse-Eight TV sink; semantics checked in Gate 5 -->
    <documentation file="www/documentation/index.html"/>
    <script file="driver.lua" jit="1"/>
    <properties>…</properties>
    <actions>…</actions>
    <commands>…</commands>
  </config>

  <events>…</events>   <!-- directly under devicedata, as in Control4's sample drivers -->
</devicedata>
```

Why the XML is laid out this way:

- **One proxy (TV).** Every later UX feature (preset tiles, an Experience-button grid) can ship as a **companion driver** or as added
  connections, so the main driver never needs a proxy change. **Exception:** if you want the Experience-button preset grid *inside this
  driver*, a `uibutton` proxy on 5002 has to be added now. See decision D2.
- **16 inputs.** These are logical preset slots, not the H2's physical connectors.
  - More can be added later (1017–1099) because connections are add-only. Bench Gate 3 confirms that before v1.0 freezes.
    If the add-only test fails, ship 32.
  - Every Watch tile, including the v2 per-preset tiles, uses one input. So the input count caps how many presets can have tiles
    (decision D3).
- **7000 with `VIDEO_SELECTION` only.** This assumes the wall is silent, so the room's audio goes to its AVR or speakers. Classes
  can't change after release, so two checks happen before v1.0:
  - Decision D4: if the H2 outputs audio (audio cards, `W041C` volume/mute), freeze `VIDEO_SELECTION` + `AUDIO_SELECTION` +
    `AUDIO_VOLUME` instead, and set `has_audio` and the volume capabilities to match.
  - Bench Gate 2: if Watch selection misbehaves with `VIDEO_SELECTION` only, add `AUDIO_SELECTION` *before* v1.0 ships.
- **`has_toad_input_select` = False.** This avoids advertising a toggle that changes the wall without changing the room's selected
  source. `INPUT_TOGGLE` is still handled.

---

## 3. Behaviour

### 3.1 Inputs → presets

- **One driver instance = one H2 screen = one Control4 video endpoint.**
- **Input N Preset** (one property per input, a drop-down). It picks which H2 preset `W0605` recalls when Control4 selects that input.
  - Entries look like `"<number> - <name>"`, where number = `presetId + 1` to match the web UI. The list is filled from `R0600`.
  - The driver only ever reads the **leading number**. So a mapping survives preset renames, an empty list after a reboot, and
    setup while the H2 is offline.
- **Backup copy of the mappings.**
  - The full input→preset-number map is also saved with `C4:PersistSetValue`.
  - On every rebuild, the stored value is put back into the list. Control4 requires the current value to be in the list, and it doesn't
    save list items itself.
- **Missing or reused presets.**
  - A number that's no longer on the H2 shows as `"5 - (missing on H2)"`.
  - The driver also stores the preset's *name* at mapping time. If preset 5 later has a different name, the Setup Checklist flags
    *"Input 3: preset 5 changed (was 'Apple TV Full')"*.
- **"(none)" mapping.** The input doesn't recall anything; it only un-blacks and reports the input. Use this when an upstream HDMI matrix
  does the switching and the wall layout is fixed.
- **Inputs In Use** (1–16) **only hides property rows**. It never rejects a `SET_INPUT`.
- **Screen.** A drop-down filled from `R0400` names on newer firmware, or numbered 1–16 otherwise.
  - The configured screen is checked with `R0405`. A problem shows a warning but never blocks control.
  - Changing the screen flags every mapping for review, because presets belong to a screen.
- **Typical setup.**
  - Bind each real source's HDMI output (Apple TV, cable box) to an H2 Input and map that Input to its full-wall preset.
  - For layouts with several sources (quad, PiP, "Game Day"), bind a placeholder source named, for example, "Wall – Quad View" to a spare
    Input, so it shows up as a Watch tile.

### 3.2 Power

The H2 has no standby, so **Power Off Behavior** (property) chooses:

| Mode | Room Off / OFF does | ON does |
|---|---|---|
| **Fade to Black** (default) | `W0409 type 0` (black) | `W0409 type 1` (picture), always re-sent, which also repairs a black screen set from outside Control4 |
| **Recall Preset** | recall *Power Off Preset* (logo / idle layout) | un-black if needed, then the stand-alone ON rule below |
| **Do Nothing** | report OFF only, no traffic | report ON only |

- **ON + SET_INPUT together.** ON is held for 300 ms so it can merge with the `SET_INPUT` that normally comes with it. Then the order is
  **preset first, un-black second**, so the new layout fades in without flashing the old one.
- **SET_INPUT un-blacks.** Recalling a preset doesn't lift FTB [I], so the un-black is queued automatically.
- **Stand-alone ON** (no `SET_INPUT` within the 300 ms hold, for example from a scene or the device power button), in any mode
  except Do Nothing:
  - If **Power On Preset** is set, recall it.
  - Otherwise re-recall the last selected input's preset.
  - Then un-black.
- **Programming recalls.** These also lift the blackout (**Programming Recall Clears Blackout**, default Yes). A separate
  **Stage Preset** command loads a preset while the wall stays black.
- **Real power-down.** FTB keeps the H2 and LED cabinets powered. For real overnight power-off, put them on a Control4-controlled power
  device or relay (recommended, outside this driver).

### 3.3 Desired-state reconciler

Every Control4 event (Watch selection, Room Off, programming, remote key) updates a **target**:
`{preset, black/picture, brightness}`.

- A single reconciler compares the target with **what the H2 last confirmed** and sends commands in a fixed order:
  `W0605` → `W0409` → `W0410`.
- **User events always re-send.** `SET_INPUT`, ON and programming recalls mark the preset and FTB fields *dirty*. Dirty fields are always
  sent, even if the confirmed state already matches; only the 2 s duplicate filter suppresses them.
  - This is the self-heal: a wall changed from the NovaStar web UI or front panel is put right on the next selection.
  - The plain target-vs-confirmed diff is used only for retries, pending replay and merging queued commands.
- **Why a reconciler.** Deciding at queue time goes wrong. Example: Room Off is still in flight when a new source is selected. The wall
  should end on the new source, not black.
- **Pending commands.** In Confirmed mode, if the H2 is offline or booting, the unmet target is kept as pending for **Pending Command
  Lifetime** (default 10 min). It is applied once when the H2 comes back. In Optimistic mode nothing is held (§3.4).
  - Example: the H2's power is on a timer, and the room turns on before it has booted. The wall still ends up on the right source.
- **Persistence.** The target is saved in `OnDriverDestroyed`, so a driver update doesn't lose it.

### 3.4 Transport and command queue

- **Sending.** Command strings are built by hand with `string.format("%d")`, which avoids any JSON float quirks. One object per datagram.
- **Strict stop-and-wait.** One command in flight at a time.
  - Each send has a 1 s timeout (adjustable).
  - Retries are spaced 1.0 s / 1.5 s / 2.5 s, so they cover the 1–3 s gaps seen in the field.
  - A **late-ack grace** of 300–500 ms means an "Ok" that arrives just after the timeout is accepted and the retry is cancelled.
- **Reply matching.**
  - Match on the echoed `cmd`, and on `screenId` when it is echoed.
  - Read replies that leave out `cmd` are matched by their shape.
  - Late or unexpected replies are dropped. They still count as proof the H2 is alive.
  - Each received datagram is parsed on its own, all keys are normalised (trim + lowercase), and every element of the array is handled.
- **Priorities.** User commands always go ahead of background polls. Polls wait 2 s after any write. Queue depth is capped and the oldest
  polls are dropped first.
- **Post-Write Settle (ms)** (Advanced, default 100). This gap is applied between consecutive user writes, such as the recall → un-black
  pair. The default is set from the bench measurement of how long the H2 stays busy after a `W0605` ack.
- **Duplicates.** A duplicate `SET_INPUT` within 2 s is ignored. The filter is cleared whenever any other recall or FTB is queued.
- **UDP Transport** (Advanced property). The reply path can be switched from Composer without a new driver build:
  1. Network-tab binding 6001 (default if bench Gate 1 passes).
  2. Dynamic connection on a random local port. Control4's proven UDP request/reply code uses this.
  3. Dynamic with source port 6000 (`MIRROR_UDP_PORT`), in case the H2 replies to a fixed port.
     - Likely usable by only one instance per controller [I].
     - If Gate 1 forces this mode on a multi-screen site, the single-socket Processor driver (§6 item 16) moves into v1.
  4. OS 4+ server-socket fallback (`C4:CreateServer` / `C4:ServerSend`).
- **Notification Mode** (Advanced: Confirmed / Optimistic / **Auto**).
  - In Confirmed mode, Control4 is only told about a change after the H2 answers "Ok".
  - **Auto:** heartbeats and user commands both count as sends. If more than 20 sends in a row get zero replies (about 10 min of
    heartbeats alone, sooner with use), the driver switches to Optimistic and shows *"Sending – no replies (check UDP Transport)"*.
    The wall keeps working even if the reply path is broken.
  - **In Optimistic mode** (set by hand or by Auto):
    - User commands are always sent and never held as pending.
    - Notifications go out immediately.
    - ONLINE / Device Offline / Command Failed are suppressed, and Connection Status shows the "no replies" state instead.
    - If any reply arrives, Auto returns to Confirmed.

### 3.5 Online status, probing, feedback

- **Heartbeat.**
  - Every 30 s (±10 % jitter) while online, every 5 s while offline, with a random 2–5 s delay at startup.
  - Always uses `R0103` (tiny reply). An "Error" reply still proves the H2 is alive.
- **State polling.** `R0401` (FTB/brightness) is polled separately, every 60 s, where supported. Its reply grows with the number of
  outputs. If it is cut off, the driver recovers `Ftb`/`brightness` by text match where possible; otherwise it treats the H2 as alive
  with FTB unknown.
- **Online/offline switching.**
  - Offline after 3 missed heartbeats. Online again after 2 good replies.
  - The gap is measured from the last good reply before the outage to the first one after it:
    - Under 3 min: no re-probe.
    - Over 3 min: the probes and preset list are re-run, and the outage counts as a possible **H2 restart**.
    - Over 10 min (for example a firmware update): full rediscovery.
  - If the H2 is offline for more than 60 s, the socket is re-created. Field reports show the receive path can die while sends keep working.
- **After a reconnect.** The driver waits for the H2 to finish booting with `R0118`, where supported.
  - The wait has an exit: it ends after 60 s of good `R0103` replies, or straight away if `R0118` is unsupported. It can't stall on
    firmware that lacks the command.
  - For 120 s after reconnecting, an "Error" on a probe means "try later", not "unsupported". An "Error" on a recall or FTB command is
    retried once after 5 s.
- **Probe outcomes.**
  - "Ok": supported.
  - "Error" (outside the reconnect window): unsupported.
  - Timeout while other commands are acked: counts toward "unsupported" (3 strikes).
  - Timeout while everything else times out too: offline, so nothing is learned.
- **FTB feedback with `R0401`.** Parsed defensively; both field-name variants are accepted.
  - **Trust check:** the reading has to agree with the driver's own confirmed `W0409`. Two disagreements stop the driver relying on it.
  - **FTB Write Polarity** and **FTB Read Polarity** are separate hidden Advanced settings for field fixes.
- **Optimistic (not readable over UDP):**
  - The current preset (saved, and re-sent on every source selection).
  - FTB and brightness when `R0401` is missing.
- **Startup.** A Director or driver restart **sends nothing to the wall**. It restores variables only.
  - Power state is announced at startup only from a trusted `R0401` reading, or if **Announce Power at Startup** is turned on.
  - This stops "When wall turns off…" programming from firing on every controller reboot.
- **After H2 Restart** (option). Applies to the outages over 3 min, or `R0118` reporting < 100.
  - **Mark Unknown** (default): `CURRENT_PRESET_CONFIRMED` and Wall State become unknown, FTB is reported only from a trusted
    `R0401`, and nothing is sent.
  - **Re-apply**: re-sends Control4's last source and blackout state.

### 3.6 Preset discovery

- `R0600` runs per screen: on connect, on a screen change, on the **Refresh Presets** action, and every 30 min.
- **Cache.** The preset list is saved, so the drop-downs rebuild at boot without the H2.
- **Name clean-up.**
  - Commas are replaced, because Control4 lists are comma-separated.
  - Names are cut to 40 characters on character boundaries, not bytes, so Chinese names survive.
  - Escaped characters are decoded.
- **Large lists.** The ~1024-byte UDP cut-off is a suspected risk [U]. If the `R0600` reply is cut off:
  - Every complete entry that can be recovered is kept, and the list is marked "partial (n)".
  - The rest is filled with plain numbers 1…max(64, highest mapped, **Max Preset Number** = 128).
  - The plain form of the request might return a paged list on newer firmware. If its count is suspiciously round, the driver also tries
    the Companion form with `param2:1, param3:0` and merges the results.

### 3.7 Remote keys and navigation

| Proxy command(s) | Action |
|---|---|
| `INPUT_TOGGLE`, `PULSE_INPUT`, `TV_VIDEO` | Next mapped input. |
| `PULSE_CH_UP`, `PULSE_CHANNEL_UP`, `PRESET_UP` (and the DOWN versions) | Next or previous **Favorite**, or mapped input. Rate-limited to about 1 step per 250 ms so a held key doesn't skip ten layouts. |
| `NUMBER_0..9` (+ENTER or a 1.5 s pause) | Input N. |
| `PROGRAM_A..D` | Favorites 1–4. |
| `PASSTHROUGH` | Unwrapped, then dispatched again. |
| Volume, channel, menu and anything unknown | Logged and ignored. |

**Favorites** is a list of 1-based **preset numbers**, for example `3,4,7,9`.

**What the driver reports when it recalls a preset by number** (a favorite, a programming recall or a remote key):

1. If the preset is mapped to the last selected input, it reports that input in `INPUT_CHANGED`.
2. Otherwise, if it is mapped to other inputs, it reports the lowest-numbered one.
3. If it isn't mapped to any input, Current Input is left unchanged and only the driver's preset variables update.

These only change the wall, not the room's selected source, because Control4 doesn't run pathing in reverse. An optional setting,
**Programming Recall Selects Room Source** (default Off, see §4), can push the room to the matching source with `SELECT_VIDEO_DEVICE` [U].

---

## 4. Programming surface

**Commands** (Composer programming, keypads, Custom Buttons agent, scenes, schedules)

| Command | Parameters | Notes |
|---|---|---|
| Recall Preset | Preset (live drop-down of H2 preset names, OS 3.3+) | Lifts blackout by default. |
| Recall Preset Number | 1–2000 | Works on any OS version. |
| Stage Preset | Preset | Loads the preset and stays black. |
| Step Preset | Next / Previous | Steps through Favorites or mapped inputs. |
| Set Fade To Black | Black / Picture / Toggle | |
| Set Brightness / Step Brightness / Save Brightness | 0–100 | Turns itself off after 2 Errors (non-LED outputs). |
| Refresh Presets | | |

**Actions** (Composer → Actions tab)

- Refresh Presets & Screens
- Re-probe Capabilities
- **Test Connection**: shows round-trip time and recognises *"sends work, zero replies"*.
- **Identify Screen**: blinks FTB, then restores the screen.
- Print Preset List
- Print Diagnostics: the last 20 packets, queue stats and capability flags.
- Pause Polling (maintenance mode, auto-resumes after 2 h)
- Clear Cached State
- **Send Raw Command**: off by default, and always blocks factory reset `W010B` and preset save/clear `W0602`/`W0603`.

**Events.** Device Online, Device Offline, Preset Recalled, Command Failed, Preset List Changed, Fade To Black On,
Fade To Black Off. Planned for v1.1: External Preset Change, Source Signal Lost/Restored.

**Variables** (fixed order; new ones can only be added at the end):

| Variable | Notes |
|---|---|
| `ONLINE` | |
| `CURRENT_PRESET_NUMBER` | |
| `CURRENT_PRESET_NAME` | |
| `CURRENT_PRESET_CONFIRMED` | Read from the device vs. assumed. |
| `FTB_ACTIVE` | |
| `BRIGHTNESS` | |
| `LAST_ERROR` | |

The TV proxy also provides its own power and Current Input variables, events and conditionals, which this driver keeps up to date.

**Properties**

- **Status** (read-only):
  - Driver Version
  - Connection Status
  - Capabilities (probe results; firmware version comes from the OpenAPI in v1.1)
  - H2 Firmware (free text the dealer fills in from the web UI)
  - Presets Discovered
  - Current Preset
  - Wall State (`confirmed` / `assumed`)
  - Last Error
  - **Setup Checklist**: no IP, offline, no screen, a bound input with no preset, a preset missing or changed on the H2, zero replies
  - **Input Map**: `In1 [Apple TV] → 3 - Apple TV Full`
- **Setup:**
  - Screen
  - Inputs In Use
  - Input 1…16 Preset
  - Favorites (`3,4,7,9`)
  - Power Off Behavior
  - Power Off Preset
  - Power On Preset
  - Programming Recall Clears Blackout
  - Programming Recall Selects Room Source
- **Advanced:**
  - Device ID
  - Poll Interval
  - Command Timeout
  - Command Retries
  - Post-Write Settle (ms)
  - Pending Command Lifetime
  - UDP Transport
  - Notification Mode
  - After H2 Restart
  - Announce Power at Startup
  - FTB Write Polarity
  - FTB Read Polarity
  - Max Preset Number
  - Allow Raw Commands
  - Debug Mode (switches itself off after 10 h)

There is no IP property: the IP lives on Composer's Network tab.

**Stable from v1.0.** Renaming any of these in an update would break dealer settings or existing Composer programming, so they never change:

- Event IDs.
- Property names and their list values.
- Command, action and parameter names.
- Variable order.

Reserved ID ranges: inputs 1017–1099, and runtime network bindings 6100+.

---

## 5. How end users pick presets

| Where | v1.0 | Later |
|---|---|---|
| **Watch menu** (touchscreens, app, remotes) | Every source bound to an H2 input appears as a tile. Layout presets appear through placeholder sources. | v2: once the dealer has installed the companion driver, the action **Create Preset Sources** adds one "preset source" device per chosen preset (`C4:AddDevice` + `C4:Bind`), so each becomes a tile. Every tile uses one H2 input, so the number of tiles is capped by the frozen input count (D3). |
| **Experience button** | — (unless D2 = include it) | A companion `uibutton` driver: one "Video Wall" button opening a **preset grid** (HTML web view) with the active preset highlighted. Or put it inside this driver now (D2). |
| **Keypads / Custom Buttons / scenes** | "Recall Preset" with a drop-down of real preset names | |
| **Remote** | Favorites on CH/PRESET up/down, number keys, A–D | |

---

## 6. What else should be included

**Must have (in the v1 plan above):**

1. Fade-to-black power model with a configurable Room Off behaviour. Without it, Room Off leaves the wall lit.
2. Automatic un-black on source selection, in the right order (preset, then picture).
3. Live preset discovery. Dealers pick preset names instead of typing 0-based IDs, which is error-prone.
4. Online/offline detection with events. UDP has no connection state of its own.
5. Pending-command replay for an H2 that is booting or powered on a timer.
6. Startup probing, so one driver works across H2 firmware versions.
7. Commissioning tools: Test Connection, Identify Screen, Setup Checklist, diagnostics.
8. Built-in documentation. The driver can't be certified, so its own docs are the dealer's only guide.

**Should have (v1.1, no proxy changes needed):**

9. **True current-preset feedback through the OpenAPI** (`preset/readPlay`).
   - It should catch changes made from the NovaStar web UI or the front panel.
   - Whether it also sees presets recalled over UDP, including by another control system, is a bench test [U].
   - Needs an OpenAPI project created on the H2 (D7).
10. **Brightness scenes** (day/night, event mode). Only on LED sending-card outputs.
11. **Source signal monitoring** (`R0103` per mapped connector) → *"Apple TV has no signal"* push alerts, with an optional fallback preset.
12. **Live/Take handling** (`W0412`) if the H2 screen runs in Pre-Edit mode. Otherwise recalls may only reach the preview.
13. Freeze (`W040A`) and test patterns (`W0303`) for presentations and commissioning.
14. **Shared-wall guard.** When several rooms see the wall, Room Off in one room only blacks the wall if no other room is still watching
    it (from Control4 room variables).

**Could have (v2):**

15. Preset-source companion driver (one Watch tile per chosen preset, capped by spare inputs) and/or the Experience-button preset grid.
16. One "H2 Processor" driver with a single shared queue, for sites with 3 or more screens on one H2. It avoids the one-command-at-a-time
    clashes between instances and can be added later as a new connection. It moves into v1 if bench Gate 1 forces transport mode 3 on a
    multi-screen site.
17. Preset collections (`R0620/W0625`) for multi-screen scenes; direct layer-source routing (`W0506` + `R0506`).
18. H2 health alerts (temperatures, fans, power supply) from `R0100`, once the large-reply issue is confirmed safe.

**Outside the driver (setup checklist items):**

- Static IP or DHCP reservation for the H2. There is no discovery protocol.
- UDP 6000 open between controller and H2 if they are on different VLANs.
- Put the screen in **Live** mode.
- Turn off any H2 preset playlists and scheduled brightness, so the H2 and Control4 don't fight.
- Optionally, a controllable power device for the H2 and cabinets.

---

## 7. Roadmap

| Phase | Contents | Gate |
|---|---|---|
| **0 – Bench beta** (`_beta.c4z`) | Transport + queue + probe + diagnostics + minimal TV endpoint (ON/OFF/SET_INPUT) | Run the bench tests in §8 on a real controller + H2. They lock the XML. |
| **1.0 – Release** | Everything in §2–§5 | XML frozen (proxy list, 7000 classes, input count), plus the names listed as stable in §4. |
| **1.1** | OpenAPI current-preset feedback, brightness scenes, signal monitoring, Live/Take, freeze, test pattern, shared-wall guard | Lua/properties/commands only. |
| **2.0** | Preset-source companion (Watch tiles), Experience-button grid companion, H2 Processor driver for multi-screen, collections, layer routing | Companion drivers + added connections only. |

Hardware-free testing runs throughout. **Lua unit tests** use a fake C4 API, with test data covering the PDF quirks (`" Ok"`,
`" presetId "`, missing `cmd`, sparse IDs, cut-off replies). A **Python H2 simulator** reproduces the busy-drops and 1024-byte
cut-offs. The `.c4z` is packaged with `zip` / `dp3`, and all of this can run in CI.

---

## 8. Bench tests (need a Control4 controller + the H2)

**Gates.** These must pass before v1.0, because they lock the XML.

1. **Reply path.** Does `ReceivedFromNetwork` get the H2's replies on the Network-tab binding? If not, try the dynamic modes in turn and
   make the one that works the default.
2. **Room binding.** Does Watch selection work with `VIDEO_SELECTION` only on 7000? Test a room with an AVR, a room with no audio, a
   source with no audio path, and a placeholder source. If any of these fail, add `AUDIO_SELECTION`.
3. **Input expansion.** Update a beta project from 16 to 17 inputs. Does Input 17 appear and bind, and do the existing bindings survive?
   If not, freeze 32 inputs.
4. **Proxy list.** If D2 = include an Experience button, check that TV + uibutton work together in one driver.
5. **Power path.** Does Room Off reach the driver as `OFF` with `DiscreteCodes`? Does a non-zero `power_delay` hold back `SET_INPUT`?
   This doesn't lock the XML, but the whole Fade-to-Black model depends on it.

**Measurements.** These only tune defaults; none of them change the XML.

| Test | What to measure or check |
|---|---|
| Proxy behaviour | Order and timing of ON / SET_INPUT / OFF, the full `SET_INPUT` key set, duplicates, and Room Off. |
| Ack format | Exact ack text; whether read replies include `cmd`/`ack`. |
| `R0600` | Size with 20+ long-named presets; cut-off; sparse IDs; plain vs Companion form. |
| `W0605` | Round-trip time, and whether the H2 is still busy right after the ack (sets the Post-Write Settle default). Is "Error" returned for a missing preset? |
| FTB | Polarity. Does recalling a preset while black stay black? |
| Firmware probes | Firmware version; `R0400`/`R0401`/`R0118` support; whether an unsupported command really replies "Error" or stays silent; exact `R0401` JSON shape and size. |
| Pre-Edit mode | Behaviour of a recall when the screen is in Pre-Edit mode. |
| Brightness | `W0410` on your output cards. |
| Coexistence | Web UI open at the same time; two driver instances pressing at once; several instances on the same IP. |
| Resilience | H2 power cycle, controller reboot (no writes to the wall), 2 min network unplug, H2 on a timed power outlet (pending replay). |
| OpenAPI (v1.1 prep) | Does `readPlay` reflect presets recalled over UDP? |

---

## 9. Main risks

| Risk | Mitigation |
|---|---|
| The H2's UDP replies may not reach the driver [U] | Gate 1; switchable UDP Transport; Auto notification mode keeps control working without replies. |
| The current preset is invisible over UDP [I] | Saved state, re-sent on every selection, documented; HTTP readback in v1.1; `R0506` layer readback in v2. |
| The H2 drops commands while busy [V] | One-at-a-time queue, timeouts, spaced retries, late-ack grace, light polling (30 s), polls back off after writes. |
| Large replies cut at 1024 bytes [U] | Never poll `R0100`; tiny heartbeat (`R0103`); recover partial `R0600`/`R0401`/`R0405` replies; numeric fallback; OpenAPI `readList` in v1.1. |
| Newer commands missing on your firmware [U] | Probe ("Error" or 3 timeouts = unsupported), fall back to V1.0.7, re-probe after a long outage; the `R0118` wait has a timeout exit. |
| Proxies/connections can't change later [V] | Bench gates before v1.0; beta filename; everything later goes in as companions or added connections. |
| Multiple screens collide on one H2 | Jitter + retries in v1; single-queue Processor driver in v2 if there are 3 or more screens, or in v1 if Gate 1 forces transport mode 3. |
| Room Off on a shared wall | "Do Nothing" option now; shared-wall guard in v1.1. |

---

## 10. Decisions needed from you

> **Resolved 2026-10-13** (details in [SPEC.md](./SPEC.md) §0):
>
> - One screen, one room.
> - No Experience-button proxy.
> - **8 inputs named "Preset 1–8"**, each mapped to an H2 layout preset.
> - No audio.
> - Room Off is a drop-down (Fade to Black default).
> - H2 firmware V2.0.0.3, Control4 OS 4.2.1.
> - D7–D12 are still open, but none of them blocks the v1.0 build.

1. **D1 – Screens and rooms.** How many screens are configured on the H2, and which Control4 room(s) watch each one? Is any wall
   visible from more than one room, and are any rooms linked? With more than one screen, if bench Gate 1 forces the source-port-6000
   transport, the shared Processor driver has to come into v1.
2. **D2 – Experience button.** Should the main driver include a **uibutton (Experience button) proxy** for an on-screen preset grid?
   This **can't be added later**.
   - Recommended: **No**. Ship the grid later as a companion driver, because touchscreen web-view support on the newest
     Control4 OS (X4) isn't documented.
   - Choose **Yes** if a one-button preset grid in v1 matters more.
3. **D3 – Input count.** Freeze 16 inputs (expandable later if bench Gate 3 passes) or 32 up front? Every Watch tile uses an input,
   including the v2 per-preset tiles. If you want many presets as tiles, or Gate 3 fails, 32 is the safer freeze.
4. **D4 – Audio.** Does any audio come out of the H2 (audio cards)? If yes, the room binding must be frozen with `AUDIO_SELECTION` +
   `AUDIO_VOLUME` as well, and the audio capabilities turned on.
5. **D5 – Room Off.** Fade to black (default), recall an off/logo preset, or do nothing?
6. **D6 – Presets.** Roughly how many presets are there, and are they mostly "one source full-screen" or multi-source layouts? Is there an
   HDMI matrix upstream of the H2?
7. **D7 – Firmware and OpenAPI.** What firmware does the H2's web UI show? Would you create an OpenAPI project (pId) on the H2 to get
   real current-preset feedback (v1.1)?
8. **D8 – Control4 OS version** (3.3 / 3.4 / 4.x) and **Composer Pro access**. A test controller or project is needed for the bench beta.
9. **D9 – Other controllers.** Will anything else control the H2 at the same time (NovaStar web UI, VICP, another control system)?
10. **D10 – Brightness.** Do you want brightness control or day/night scenes? Are the outputs LED sending cards?
11. **D11 – Distribution.** Single site and unencrypted (easy to debug), or a product to encrypt and sell (for example through
    DriverCentral)? Also confirm the creator name `BiWire Solutions` for the driver metadata.
12. **D12 – Repository.** Keep the driver in this website repo under `drivers/novastar-h2/`, or move it to its own repo?

---

## 11. Sources

- **NovaStar.** *H Series Video Wall Splicers Control Protocol V1.0.7* (user-supplied PDF, 2021).
- **Working code.** These implementations were read in full:
  - [bitfocus/companion-module-novastar-splicer](https://github.com/bitfocus/companion-module-novastar-splicer) (maintained by NovaStar).
  - [QSC PixelFlex H-Series Q-SYS plugin](https://github.com/carlosmoshudev/Q-SYS-Public).
  - [kman1898 fork](https://github.com/kman1898/companion-module-novastar-splicer) (protocol V1.0.19/1.0.20).
  - [smokey-live H2-tested fork](https://github.com/smokey-live/Companion-Novastar-Splicer-Extended).
  - [tedr91/HA-novastar-h](https://github.com/tedr91/HA-novastar-h) (OpenAPI).
  - [AV-Coders C#](https://github.com/AV-Coders/c-sharp-device-library), [AMX MUSE Python](https://github.com/sosoalso/amx-muse-python-lib),
    [OpenAVC](https://github.com/open-avc/openavc-drivers) (simulator-only, so lowest weight).
- **Control4 / Snap One.**
  - [docs-driverworks](https://github.com/snap-one/docs-driverworks): fundamentals, API, XML and TV/uibutton proxy guides.
  - [drivers-template-code-public](https://github.com/snap-one/drivers-template-code-public) and
    [drivers-common-public](https://github.com/snap-one/drivers-common-public).
  - Control4's Sharp TV driver and the Pulse-Eight TV-sink driver, used as real-world references.
- **Market.** DriverCentral (4Drivers NovaStar LED Processors), Intrinsic Dev (Just Video Walls H-Series), RTI driver store
  (Novastar H Series Lite). These were seen through search summaries only, because their hosts were blocked from the research environment.
