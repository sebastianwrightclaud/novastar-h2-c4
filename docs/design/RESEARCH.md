# NovaStar H2 → Control4 Driver: Verified Research Fact Sheet

> **Design history.** This document was written while the driver was being designed (October 2026). It is kept
> for anyone who wants to understand *why* the driver works the way it does. The code, the
> [user guide](../../src/www/documentation.md) and [SPEC.md](./SPEC.md) describe what was actually built.

Companion to [PLAN.md](./PLAN.md). Sources: the official NovaStar "H Series Video Wall Splicers Control Protocol
V1.0.7" (user-supplied PDF) and 8 research threads, each re-checked by an independent verifier against primary sources
(protocol text, Control4/Snap One docs and sample drivers, and real implementations on GitHub).

Confidence tags: [V] = verified in primary source/code; [I] = inference; [U] = unverified/needs hardware test.

## A. NovaStar H2 control facts

Transport
- [V] UDP to port 6000, one JSON array per datagram: `[{"cmd":"W0605","deviceId":0,"screenId":0,"presetId":0}]`. Also RS-232 (9600 8N1 per V1.0.7; QSC plugin defaults 115200).
- [I] Replies go back to the sender's SOURCE port (every working client — NovaStar's own Companion module, QSC Q-SYS plugin, C#, Python — binds an ephemeral port and receives replies on it; H2-tested Companion fork filters remote.port==6000). A Control4 static UDP <connection> (ephemeral source port) should therefore work. [U] confirm on hardware. Note: Control4's production-proven UDP request/reply code (Snap One SSDP module, finitelabs TP-Link driver) uses DYNAMIC connections (C4:CreateNetworkConnection + NetPortOptions + NetConnect 'UDP'); static-XML UDP receive is less proven, so keep the dynamic mode as a switchable fallback.
- [V] No TCP JSON transport exists. ("tcp_h_series" Q-SYS plugin = company initials; it's UDP.)
- [V] Splicer executes ONE command at a time; commands received while busy are silently ignored (no reply). NovaStar recommends a 1 s timeout. One request → one response packet.
- [V] Responses: `[{"cmd":"W0605","deviceId":0,"ack":"Ok"}]` / `"ack":"Error"` (bad/unsupported cmd or nonexistent screen/preset — Error-on-unsupported is documented but not yet observed on an H2 [U]). Read replies carry cmd+ack+data. Match replies by echoed `cmd`; compare ack trimmed+case-insensitive (doc shows " Ok" typo). Parse every element of the reply array.
- [V] Don't batch several {} in one packet: NovaStar's own code notes batched sub-commands may only apply one; and you can't correlate per-sub-command acks.
- [V] JSON whitespace/key order don't matter (clients vary). [I] Build command strings by hand with string.format("%d") to avoid any float formatting from C4:JsonEncode.
- [U] Possible ~1024-byte truncation of UDP datagrams in Control4 ReceivedFromNetwork (2021 forum report). R0100 and R0600 replies can exceed 1 KB. Need hardware test; design a fallback.

Commands — V1.0.7 (documented)
- W0605 load preset {deviceId, screenId, presetId}. presetId 0-based (web UI "preset 1" = 0), per-screen, may be SPARSE → always key on presetId, never list position.
- R0600 preset enum {param0 deviceId, param1 screenId} → presets[{name, presetId}]. (Companion sends extra param2:1,param3:0 — meaning unknown, maybe paging.)
- W0409 FTB {deviceId, screenId, type}: type 0 = FTB ON (black), 1 = FTB OFF (picture). Polarity confirmed by doc + NovaStar code + HA + others.
- W0410 brightness 0-100 / W0417 save brightness — doc says only "for screens loaded by LED 4K sending cards".
- W0506 switch layer source {deviceId, screenId, layerId, inputId, interfaceType, cropId:255}. Newer firmware/NovaStar code sends extended fields (sourceType, slotId, templateId, streamId). inputId = slotId*4 + connector (0-3) (verified by QSC plugin).
- R0500 layer enum; R0100 device details (status 0 busy / 1 ready, temps, fans, slotList with per-connector iSignal) — LARGE reply; R0102 slot info; R0103 connector info {param0,param1 slot,param2 connector} → interfaceType, iSignal (0 none/1 connected/2 disconnected) — SMALL reply; R0405 screen output info; W040E screen color; W0602 save preset / W0603 clear preset; W010B factory reset (dangerous).
- NOT in V1.0.7: any "read current preset", any power/standby, freeze, test pattern, screen list.

Commands — newer firmware (not in V1.0.7; used by NovaStar's Companion module and QSC's signed H-series plugin; H2 support likely but [U])
- R0400 screen list → screens[{screenId,name}] (QSC + Companion).
- R0401 screen details {param0,param1 screen} → brightness, Ftb{enable} (0 = black, inverted), Freeze{enable}, Bkg, Osd, audio{volume,isMute}, outputMode.screenInterfaces[].outputId. FTB readback over UDP H2-tested by one 2026 repo. Field names vary across clients → parse defensively.
- W040A screen freeze {screenId, enable 1/0} (W041A seen in one AMX lib — ambiguous); W0509 layer freeze.
- W0303 test pattern per OUTPUT {outputId, testPattern (65535=off; 0 black,1 red,2 green,3 blue,4 white,5/6 bars,7 chess...), bright, grid, speed}; R0301 output details.
- R0506 current source on a layer {param0,param1 screen,param2 layer} → inputId (QSC) — UDP-only way to infer what's on screen.
- R0118 init status (rate 100 = ready); W0120 heartbeat (Companion every 3 s).
- W0412 PGM/PVW/Take {screenId, enNonTime 0=live/1=PVW, manualPlay 1=take}. In Pre-Edit/PVW mode a preset may load to preview only [U].
- R0620/W0625 preset collections (multi-screen recall); W041C screen volume/mute (only with audio cards); W0700 global blackout; W040B BKG; W040C OSD; W0411 clear screen.
- Unsupported commands return ack "Error" → driver can PROBE capabilities at startup and degrade gracefully.

HTTP APIs (firmware ≥ ~V1.6, 2023; current H2 firmware ~V2.2)
- Official NovaStar H-Series OpenAPI: POST http://<ip>:8000/open/api/<module>/<action>, envelope {body, sign, pId, timeStamp(ms string)}; dealer creates a "project"/pId under web UI Settings > OpenAPI Management. Unencrypted mode: sign = Base64(lowercase-hex(MD5(timeStamp + pId))) → feasible in Control4 Lua (C4:Hash MD5 HEX → string.lower → C4:Base64Encode; C4:GetTime() for ms). Encrypted mode needs DES-ECB (risky in C4).
- **preset/readPlay {deviceId, screenId} → {presetId} (-1 = none)** = one of only two known ways to read the currently playing preset (the other is the web-UI API below). Also preset/play, preset/readList, screen/readList, screen/readDetail, screen/ftb {type,time}, screen/writeBrightness, screen/writeFreeze, main/initStatus (softwareVersion), device/readDetail.
- Web-UI API (port 80, /api/user/login with DES-encrypted admin creds → token; /api/preset/readPlay) is H2-hardware-tested by one repo; OpenAPI path untested on H2 hardware but used by HA integration (lists H2).
- Quirks: some builds return key "status " with trailing space; status 15/13 = bad pId/project; 912 = booting; response data under "body" or "data".
- [U] Whether readPlay reflects presets recalled over UDP W0605 (2022 report: web UI didn't refresh after UDP recalls; HTTP recalls did). If not, recall via OpenAPI preset/play when OpenAPI is configured.
- The device never pushes unsolicited messages; all state must be polled.

H2 hardware
- 2U, 4 input-card slots + 2 output-card slots (slot 3 can hold MVR card instead of input), up to 16 input connectors, 32 layers, up to 2000 presets, multiple screens possible (count not published; discover).
- No power/standby; power = rocker switch. Presets store layer layout, NOT FTB [I]. Default IP 192.168.0.10, web login admin/admin [U].
- deviceId 0 for a single unit (QSC reads it from R0100).

Existing integrations (market)
- Control4: 4Drivers "NovaStar LED Processors" (DriverCentral, ~$120, H-series = preset load only); Intrinsic Dev "Just Video Walls H-Series" (free via JVW rep, one-way: FTB as power, presets, brightness; for JVW-branded H-series). Neither gives current-preset feedback or a true endpoint/input model.
- RTI "Novastar H Series (Lite)" (H2-developed, UDP/RS232, 8 screens × 8 presets).
- Others: NovaStar Companion module (UDP), QSC Q-SYS plugin (UDP, H5-tested), Home Assistant HACS (OpenAPI; media_player: on/off=FTB, source=preset, current source=readPlay), C# AV-Coders (power = on/off preset recall), AMX MUSE Python.

## B. Control4 DriverWorks facts

TV proxy = video endpoint
- `<proxy proxybindingid="5001" name="..." primary="True">tv</proxy>`; connection 5001 type 2 class TV.
- Room binding MUST be id 7000 (type 7, consumer False, class VIDEO_SELECTION [+AUDIO_SELECTION/AUDIO_VOLUME if it has audio]) for Composer auto-binding. Use proxybindingid 5001 (doc example's 5000 is a typo).
- Video inputs: type 5, consumer True, class HDMI (etc.), ids 1000-1099 (keep ≤ x099: inputs above x099 don't fire TV proxy events/variables/conditionals). Declared STATICALLY (AddDynamicBinding doesn't work for video). Updates may only ADD connections, never remove/retype → fix input count in v1.
- Proxies cannot be added/removed/retyped in a later driver update (project corruption) → decide any extra proxies (e.g. uibutton) before first release.
- Room source selection → Director pathing sends ON + SET_INPUT {INPUT=<consumer binding id string>, OUTPUT...} (order undocumented; tolerate either; ON may be repeated). Room Off → OFF (unless dealer set power management "always on").
- Notifications: C4:SendToProxy(5001,"ON"/"OFF",{},"NOTIFY"); INPUT_CHANGED {INPUT="1001"}. TV proxy has NO ONLINE_CHANGED. Unsolicited notifications don't change room source (pathing not run in reverse) but DO update proxy variables/events/conditionals (Current Input, power events).
- Command names to alias: INPUT_TOGGLE/PULSE_INPUT, PULSE_CH_UP/PULSE_CHANNEL_UP, CLOSED_CAPTION(ED), PASSTHROUGH {PASSTHROUGH_COMMAND}. Treat unknown as logged no-op. Also SET_PRESET/PRESET_UP/PRESET_DOWN, NUMBER_0..9, PROGRAM_A..D could map to presets.
- Capabilities (suggested): has_discrete_input_select True; has_toad_input_select True if INPUT_TOGGLE cycles presets; has_audio False; all volume/mute/tone/channel False; requires_channel_after_input False; video_consumer_count = #inputs; video_provider_count 0. `<power_management_method>DiscreteCodes</power_management_method>`, power_delay 0, power_command_needed False (AlwaysOn would suppress OFF).
- No native "custom buttons" on TV proxy. Preset UX options: (a) inputs mapped to presets (sources bound to H2 inputs appear in Watch); (b) UI Button proxy(s) ("Experience buttons", placeable in Watch; SELECT event; ICON_CHANGED state; optional HTML WebView via <web_view_url> controller://driver/<c4z>/www/... with JS API → one button could open a preset grid) — must be decided in v1; fixed pool if one-per-preset; (c) companion per-preset drivers auto-added via C4:AddDevice + C4:Bind (OS 3.2+, dealer-triggered Action; e.g. virtual video sources bound to H2 inputs → Watch tiles); (d) universal minidrivers RF_MINI_APP (overkill); (e) programming commands with DYNAMIC_LIST params (OS 3.3+) used by keypads/Custom Buttons agent.
- Snap One TV template (drivers-template-code-public) implements the whole contract with retry timers; LICENSE says derivative works owned by Wirepath → re-implement patterns rather than copy. snap-one/drivers-common-public (maintained) handlers.lua conflicts with template entry points; pick one framework.

Networking / APIs
- Static UDP connection: `<connection><id>6001</id><facing>6</facing><connectionname>Network</connectionname><type>4</type><consumer>True</consumer><audiosource>False</audiosource><videosource>False</videosource><linelevel>True</linelevel><classes><class><classname>UDP</classname><ports><port><number>6000</number><auto_connect>True</auto_connect><monitor_connection>False</monitor_connection><keep_connection>True</keep_connection><suppress_connection_events>True</suppress_connection_events></port></ports></class></classes></connection>` — IP set on Composer Network tab; OnNetworkBindingChanged; C4:GetBindingAddress. No NetConnect needed for static UDP per docs. Alternative: dynamic C4:CreateNetworkConnection + NetPortOptions + NetConnect(…,'UDP') with an IP property.
- monitor_connection False (UDP device sends nothing unsolicited → would flap). OnConnectionStatusChanged ONLINE ≠ device alive → app-level heartbeat; C4:SetBindingStatus to reflect.
- ReceivedFromNetwork(idBinding, nPort, strData[, from (OS4)]). HTTP for OpenAPI: C4:url() / urlPost (drivers-common-public url helpers) — HTTP async.
- Timers: C4:SetTimer(ms, fn, repeat) (2.7+). JSON: C4:JsonEncode/JsonDecode (wrap decode in pcall). Persist: C4:PersistSetValue/GetValue (2.10+).
- OnDriverInit: only AddVariable + pure setup. Everything else (network, timers, UpdateProperty, SetPropertyAttribs, UpdatePropertyList, FireEvent, JsonDecode) in OnDriverLateInit+.
- Properties can't be created at runtime: declare max "Input N Preset" in XML, hide/show with C4:SetPropertyAttribs(name, 0 show / 1 hide). DYNAMIC_LIST via C4:UpdatePropertyList(name, "a,b,c", current) — comma-delimited (sanitize names), not persisted (rebuild each init).
- Events in XML <events>, C4:FireEvent; variables C4:AddVariable in OnDriverInit (stable order); commands in XML <commands> → ExecuteCommand; DYNAMIC_LIST command params need GetCommandParamList (OS 3.3+). Actions → ExecuteCommand("LUA_ACTION", {ACTION=...}).
- OS floor: 2.10 for persist/SetBindingStatus; 3.2 for DIT; 3.3 for DYNAMIC_LIST command params. Target OS 3.3+.
- Packaging: .c4z = plain zip with driver.xml at root; build on Linux with zip or Snap One DriverPackager dp3 (python3 + lxml; M2Crypto only for encryption). Encryption `<script encryption="2" file="driver.lua" jit="1"/>`; encrypted drivers lock Lua window unless C4:AllowExecute(true). Docs: www/documentation.md + renderer, or doc.rtf; icons www/icons/device_sm.png 16px, device_lg.png 32px @96DPI; experience icons 70/90/300/512/1024.
- Certification needs SDDP (H2 lacks it) → ship uncertified; install via Composer "Add or Update Driver or Agent"; keep filename stable.
