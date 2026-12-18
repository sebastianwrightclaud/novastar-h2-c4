# NovaStar H2 Video Wall

Control4 driver for the NovaStar H2 video wall processor. Driver version 1 (release 1.0.0), by BiWire Solutions.
Free and open source (MIT licence): <https://github.com/sebastianwrightclaud/novastar-h2-c4>

<!-- TOC -->

## Overview

This driver makes one NovaStar H2 **screen** a **video endpoint** in one Control4 room. Picking a source in the
room's Watch menu changes the wall by **recalling an H2 preset** over the network.

The wall is treated as a set of **layouts**, not as a TV with physical inputs. The screen can be an irregular
shape and can show several sources at the same time, so:

- The driver has **8 video inputs, named Preset 1 to Preset 8**. Each one is a *layout slot*.
- In Composer you map each slot to an **H2 preset** (a layout saved on the H2: which sources appear where).
- You bind a source (an Apple TV, a cable box, or a placeholder for a multi-source layout) to a slot. When a user
  selects that source, Control4 selects the slot and the driver recalls its H2 preset.
- **Room Off fades the wall to black** by default, because the H2 has no standby. A drop-down in Composer can change
  this to "recall an off preset" or "do nothing".

The driver also provides:

- Preset names read live from the H2, so you choose presets by name instead of typing numbers.
- Programming commands: recall a preset by name or number, stage a preset while black, step through favorites,
  fade to black, brightness.
- Online/offline detection, events and variables for programming.
- Commissioning tools: Test Connection, Identify Screen, a Setup Checklist and diagnostics.

The driver does **not** carry audio. Audio is handled upstream (AVR, amplifier or audio matrix), so the room's audio
is set up as usual and is independent of the wall.

## Requirements

| Item | Requirement |
|---|---|
| NovaStar H2 | Firmware V2.0.0.3 (the target for this release). Optional features are probed at connect time and turned off if the firmware does not support them. |
| Control4 OS | Built for OS 4.x, targeting **OS 4.2.1**. The driver declares OS 3.3.0 as its minimum; the Server Socket transport needs OS 4 or later. |
| Composer Pro | The version that matches the controller's OS. |
| IP address | A **static IP** or DHCP reservation for the H2. The H2 has no discovery protocol, so its address must not change. |
| Network | **UDP port 6000** open between the Control4 controller and the H2 (check firewalls and VLAN rules). |
| H2 presets | One preset saved in the H2 web UI for every layout Control4 should recall. |

## Prepare the H2

Do this in the H2 web UI before setting up Control4.

1. Set a static IP address (or reserve one in DHCP) and write it down.
2. Build the screen and save one **preset** for every layout you want, for example "Apple TV Full", "Quad View" or
   "Game Day". The driver numbers presets **the same way as the H2 web UI**: preset 1 is the first preset.
3. Put the screen in **Live** mode, not Pre-Edit (preview) mode. In Pre-Edit mode a recalled preset may only load
   into the preview and the wall will not change.
4. Turn off any H2 **preset playlists, scheduled presets and scheduled brightness**, so the H2 and Control4 do not
   fight over the wall.
5. If the H2 has more than one screen, note which screen this room watches.

## Install the driver

1. Download [`novastar_h2_videowall.c4z`](https://github.com/sebastianwrightclaud/novastar-h2-c4/raw/main/dist/novastar_h2_videowall.c4z) from the project's `dist` folder on GitHub (tagged versions are
   on the [Releases page](https://github.com/sebastianwrightclaud/novastar-h2-c4/releases)). In Composer Pro, open
   **Driver → Add or Update Driver or Agent** and choose the file.
   - Bench (beta) builds are named `novastar_h2_videowall_beta.c4z`. The different file name means a beta can never
     replace an installed release driver, and the other way round.

   The driver is not Control4-certified (certification needs SDDP discovery, which the H2 lacks), so it is always
   installed this way.
2. In **System Design**, search **My Drivers** for "NovaStar H2 Video Wall" and add it to the room that watches the
   wall. One driver controls one H2 screen in one room.
3. **Connections → Network**: find the driver's **Network** connection and enter the H2's IP address.
4. Check that the room uses the wall as its video endpoint. Composer binds the driver's **Room Selection - Video**
   connection to the room automatically when you add the driver to the room.
5. **Connections → Control/AV**: bind each source's video output to one of the driver's **Preset 1** to **Preset 8**
   inputs (see [Inputs and presets](#inputs-and-presets)).
6. On the driver's **Properties** tab, choose the **Screen** and map each **Preset N Layout** to an H2 preset.
7. Check that **Setup Checklist** says *All good*, then **Refresh Navigators**.

## Inputs and presets

| Control4 side | H2 side |
|---|---|
| Video input **Preset N** (connection 100N) | The H2 preset chosen in **Preset N Layout** |
| A source bound to Preset N | A Watch tile that recalls that layout |
| Room Off | Fade to black (or the Power Off Preset) |

### Typical setups

- **One source, its own layout.** Bind the Apple TV's video output to **Preset 1** and set **Preset 1 Layout** to the
  H2 preset that places the Apple TV where you want it on the screen.
- **Several sources at once** (quad view, picture-in-picture, a sports wall). Control4 needs a source device for every
  Watch tile. Add a placeholder video source (for example a generic video source driver renamed "Wall - Quad View"),
  bind it to a spare Preset input, and map that input to the quad layout preset. Selecting "Wall - Quad View" in
  Watch recalls the layout. The real sources stay cabled to the H2's input cards as usual.
- **An upstream HDMI matrix does the switching.** Set the slot's layout to `(none)`. Selecting it only lifts fade to
  black and reports the input; the wall's layout is left alone.

The Control4 binding only tells Control4 which Watch tile belongs to which layout slot. It does not change how the
sources are physically cabled into the H2.

### Preset properties

- **Screen**: the H2 screen this driver controls. The list is read from the H2 (screen names on newer firmware,
  otherwise numbers 1 to 16). Presets belong to a screen, so check every Preset Layout again after changing it.
  Changing it also clears what the driver learned about the old screen (wall state, brightness support,
  screen status read-back) and reads the new screen's presets as soon as the H2 is reachable.
- **Presets In Use** (1 to 8, default 8): how many Preset Layout rows to show. It only hides rows; it never blocks a
  selection.
- **Preset 1 Layout** to **Preset 8 Layout**: a drop-down of the H2's presets, shown as `number - name` with the same
  numbers as the H2 web UI. `(none)` means "do not recall anything, only lift fade to black".
  - Only the number is used. A mapping survives a preset rename, and you can set mappings while the H2 is offline.
  - If the preset list cannot be read (the H2 has never been online, or the list was too large to read completely),
    the drop-down offers plain numbers up to **Max Preset Number** (at least 64).
  - If a mapped preset disappears from the H2 or is renamed, the **Setup Checklist** says so.
- The preset list is read when the H2 comes online, every 30 minutes, and when you run the
  **Refresh Presets and Screens** action. Run that action after you add or rename presets on the H2.

## Power and Room Off

The H2 has no standby or power-off command. **Power Off Behavior** (drop-down) chooses what Room Off does:

| Power Off Behavior | Room Off | Power on without a source selection |
|---|---|---|
| **Fade to Black** (default) | Fades the wall to black. | Recalls the Power On Preset (or the last used layout), then fades up. |
| **Recall Preset** | Recalls the **Power Off Preset** (for example a logo or idle layout). | Recalls the Power On Preset (or the last used layout), then fades up. |
| **Do Nothing** | Reports Off to Control4; nothing is sent to the wall. | Reports On; nothing is sent to the wall. |

- **Selecting a source always lifts fade to black.** The preset is recalled first and the picture fades up second,
  so the new layout appears without flashing the old one. Control4 normally sends power-on and the source selection
  together; the driver waits 300 ms after a power-on so the two are handled as one.
- **Power On Preset**: `(last used)` (default) re-recalls the layout of the last selected Preset input.
- **Power Off Preset** is only shown when Power Off Behavior is Recall Preset.
- If Room Off and a new selection overlap, the most recent request wins.
- **Restarts are silent.** A controller reboot or driver update sends nothing to the wall. Set
  **Announce Power at Startup** to Yes only if you want the saved On/Off state reported to Control4 at startup;
  the default (No) stops "when the wall turns off" programming from running on every reboot.
- Fade to black keeps the H2 and the LED cabinets powered. For a real overnight power-down, put them on a
  Control4-controlled power device or relay (outside this driver).

## Favorites and remote keys

**Favorites** is a comma-separated list of H2 preset numbers, for example `3,4,7,9`. It does not have to match the
Preset inputs: favorites can recall any preset on the screen.

Commands sent to the wall's TV device (from a remote set to control the display, a Navigator or programming) are
handled like this:

| Key or command | What it does |
|---|---|
| Input / Toggle Input | Next mapped Preset input. |
| Channel Up / Down, Preset Up / Down | Next or previous Favorite. With no Favorites set, the next or previous mapped Preset input. At most one step every 250 ms, so a held key does not skip through layouts. |
| Number keys 1 to 8 | Preset input 1 to 8. |
| A, B, C, D | Favorites 1 to 4. |
| Volume, menu and anything else | Ignored. |

**Recalling by number** (favorites, programming, remote keys) changes the wall but not the room's selected source,
because Control4 does not run source selection in reverse. The driver reports a matching input as the TV's current
input:

1. If the preset is the layout of the last selected Preset input, that input is reported.
2. Otherwise, the lowest-numbered Preset input mapped to that preset is reported.
3. If no input is mapped to it, the current input is left unchanged and only the preset variables update.

To make programming recalls also change the room's source, set **Programming Recall Selects Room Source** to Yes. The
room then selects the source bound to the matching Preset input.

## Programming

### Commands

Found under the driver's device-specific commands in Composer programming.

| Command | Parameters | What it does |
|---|---|---|
| **Recall Preset** | Preset (drop-down of the H2's presets) | Recalls the preset. Also lifts fade to black when **Programming Recall Clears Blackout** is Yes (default). |
| **Recall Preset Number** | Number (1 to 2000, H2 web UI numbering) | The same, by number. |
| **Stage Preset** | Preset | Recalls the preset but never lifts fade to black. Use it to prepare a layout before fading up. |
| **Step Preset** | Next / Previous | Next or previous Favorite, or mapped Preset input when no Favorites are set. |
| **Set Fade To Black** | Black / Picture / Toggle | Fades the wall to black or back to picture. |
| **Set Brightness** | Level (0 to 100) | Sets the screen brightness. |
| **Step Brightness** | Direction (Up / Down), Amount (1 to 50) | Raises or lowers the brightness. |
| **Save Brightness** | none | Saves the current brightness on the H2. |
| **Refresh Presets** | none | Reads the preset list from the H2 again. |

Programming stores the preset as `number - name`, and only the number is used, so renaming a preset on the H2 does not
break programming.

Brightness only works on screens whose outputs support it (NovaStar documents it for LED sending-card outputs). After
two errors from the H2, the brightness commands turn themselves off and report
*Brightness not supported on this screen*. Changing **Screen** or running **Re-probe Capabilities** turns them on
again.

### Events

| Event | Fires when |
|---|---|
| Device Online | The H2 starts answering again. |
| Device Offline | The H2 stops answering (3 missed heartbeats). |
| Preset Recalled | The H2 acknowledges a preset recall (in Optimistic mode: as soon as it is sent). |
| Command Failed | A command was rejected by the H2 or got no reply after its retries. |
| Preset List Changed | The preset list read from the H2 differs from the saved one. |
| Fade To Black On | The wall fades to black. |
| Fade To Black Off | The wall fades back to picture. |

Device Online and Device Offline are not fired in Optimistic notification mode. The TV device's own power and input
events and variables are also kept up to date.

### Variables

| Variable | Type | Meaning |
|---|---|---|
| `ONLINE` | Boolean | 1 while the H2 is answering. |
| `CURRENT_PRESET_NUMBER` | Number | Last recalled preset (H2 web UI numbering), 0 if unknown. |
| `CURRENT_PRESET_NAME` | String | Name of that preset. |
| `CURRENT_PRESET_CONFIRMED` | Boolean | 1 if the H2 confirmed the recall, 0 if it is assumed. |
| `FTB_ACTIVE` | Boolean | 1 while the wall is faded to black. |
| `BRIGHTNESS` | Number | Last known brightness (0 to 100), -1 if unknown. |
| `LAST_ERROR` | String | Text of the most recent error. |

### Actions

On the driver's **Actions** tab in Composer.

| Action | What it does |
|---|---|
| Refresh Presets and Screens | Reads the screen list and preset list from the H2 again. |
| Re-probe Capabilities | Checks again which optional commands the H2 firmware supports. |
| Test Connection | Sends a test command and reports the round-trip time, or that commands are sent but no replies come back. |
| Identify Screen (FTB blink) | Blinks the wall through fade to black so you can see which screen is controlled, then restores it. |
| Print Preset List | Prints the preset list to the Lua output window. |
| Print Diagnostics | Prints the last 20 packets, the command queue counters and the capability results. |
| Pause Polling (2 h) | Stops background polling for maintenance. It resumes by itself after 2 hours. |
| Resume Polling | Resumes background polling now. |
| Clear Cached State | Clears the driver's cached H2 data (preset list and saved wall state). Use it after replacing or factory-resetting the H2, then run Refresh Presets and Screens. |
| Send Raw Command | Sends one H2 protocol command, for support use (see below). |

**Send Raw Command** takes one H2 JSON command, for example `[{"cmd":"R0103","param0":0,"param1":0,"param2":0}]`.
It only works when **Allow Raw Commands** permits it:

- **No** (default): blocked.
- **Read Only**: only read commands (codes starting with R).
- **All Except Destructive**: reads and writes.

Factory reset (`W010B`) and preset save/clear (`W0602`, `W0603`) are **always** blocked.

## Status and Setup Checklist

These read-only properties show what the driver knows.

| Property | Shows |
|---|---|
| Driver Version | The driver version. |
| Connection Status | For example `Online 192.168.1.50 (12 ms)`, `Offline since 14:02`, or `Sending - no replies (check UDP Transport)`. |
| Capabilities | Which optional H2 commands the firmware supports (screen list, screen status, start-up status). |
| Presets Discovered | For example `23 presets (screen 1) at 14:02`, or `partial (12)` if the list could not be read completely. |
| Current Preset | For example `3 - Quad View (assumed)`. See [Known limitations](#known-limitations). |
| Wall State | `Picture` or `Black`, marked `(confirmed)` when the H2 acknowledged it or read it back, or `(assumed)` otherwise. `Unknown` until the driver has sent its first fade to black or picture. |
| Last Error | The most recent error. |
| Setup Checklist | Problems found, joined by `·`, or `All good`. |
| Preset Map | Each slot, its bound source and its layout, for example `P1 [Apple TV] -> 3 - Apple TV Full`. |
| H2 Firmware | Free text for your records. Type the firmware version shown in the H2 web UI. |

The **Setup Checklist** can list:

- no IP address set on the Network tab;
- the H2 is offline;
- commands are sent but no replies come back;
- the selected screen was not found on the H2;
- a Preset input has a layout but no source bound to it;
- a Preset input has a source bound but its layout is `(none)`;
- a mapped preset is missing on the H2;
- a mapped preset was renamed on the H2 since it was mapped;
- the preset list is partial.

## Advanced properties

Leave these at their defaults unless support asks you to change them.

| Property | Default | Purpose |
|---|---|---|
| Device ID | 0 | H2 device ID. 0 for a single H2. |
| Poll Interval (s) | 30 | Heartbeat interval while online (10 to 300). While offline the driver checks every 5 s. |
| Command Timeout (ms) | 1000 | How long to wait for each reply (300 to 3000). |
| Command Retries | 2 | Retries for unanswered write commands (0 to 3). The H2 silently ignores commands that arrive while it is busy. |
| Post-Write Settle (ms) | 100 | Pause after an acknowledged write before the next one (0 to 2000). After a preset recall or a fade the driver always waits at least 400 / 300 ms, because the H2 ignores commands while it is busy; a command that is still ignored is sent once more without using up a retry. |
| Pending Command Lifetime (min) | 10 | While the H2 is offline or booting, keep the last requested state this long and apply it when the H2 comes back (0 = off). |
| UDP Transport | Network Binding | How UDP is sent and received. See [No replies](#no-replies-check-udp-transport). |
| Notification Mode | Auto | When Control4 is told about changes. See [Notification Mode](#notification-mode). |
| After H2 Restart | Mark Unknown | After an outage longer than 3 minutes, or when the H2 reports it is still starting up after a shorter dropout (a quick reboot): **Mark Unknown** marks the wall state unknown and sends nothing; **Re-apply** re-sends Control4's last source and blackout state. |
| Announce Power at Startup | No | See [Power and Room Off](#power-and-room-off). |
| FTB Write Polarity | Standard | Field fix if Black and Picture are swapped when the driver fades the wall. |
| FTB Read Polarity | Standard | Field fix if the wall state read back from the H2 is swapped. |
| Max Preset Number | 128 | Size of the numbered fallback list (16 to 2000). Raise it if your preset numbers go higher. |
| Allow Raw Commands | No | See [Actions](#actions). |
| Debug Mode | Off | Prints detailed logs to the Lua output window. Turns itself off after 10 hours. |

## Troubleshooting

Start with the **Setup Checklist** and **Connection Status**, then run the **Test Connection** action.

### No replies (check UDP Transport)

Connection Status shows `Sending - no replies (check UDP Transport)` when the driver sends commands but nothing comes
back. The wall may still respond (in Auto mode the driver switches to Optimistic so control keeps working), but
status, preset names and feedback need replies.

1. Check the IP address on the Network tab and that the controller can reach the H2 (same subnet, or UDP port 6000
   allowed between VLANs).
2. Run **Test Connection**.
3. Change **UDP Transport** one step at a time, running Test Connection after each change:
   1. **Network Binding** (default): uses the Network connection from the Network tab.
   2. **Dynamic - Ephemeral Port**: the driver opens its own UDP socket on a random local port.
   3. **Dynamic - Source Port 6000**: the same, but sending from local port 6000, for an H2 that replies to port 6000
      only. Use it for one driver per controller.
   4. **Server Socket Port 6000**: listens on port 6000 on the controller (needs OS 4 or later).
4. Keep the first mode that shows `Online` and leave the others alone.

### Notification Mode

- **Confirmed**: Control4 is told about a change (power, input, preset) only after the H2 acknowledges it. If the H2
  is offline, the request is kept and applied when it comes back (see Pending Command Lifetime).
- **Optimistic**: Control4 is told immediately, nothing is held for later, and Device Online/Offline are not fired.
  Use it only if replies can never reach the controller.
- **Auto** (default): Confirmed, but after 20 sends in a row with no reply at all it switches to Optimistic and shows
  `Sending - no replies (check UDP Transport)`. The first reply switches it back, and anything Control4 was told
  in the meantime is sent to the H2 again. Once replies have arrived over the current UDP Transport and IP address,
  Auto stays Confirmed: a silent H2 is then treated as off or unreachable (`No reply from <ip> yet`), not as a
  broken reply path, so commands are kept and applied when it answers.

### The H2 shows offline

- The driver marks the H2 offline after 3 missed heartbeats and checks every 5 s while it is offline.
- Check the H2's power and network cable, and that its IP address has not changed.
- After an H2 restart the driver waits for the H2 to finish starting before reading presets. On firmware that
  reports its start-up status, it also asks after every short dropout, so a quick reboot is recognised and commands
  made meanwhile are applied once the H2 is ready.

### The wall does not change, or shows the wrong layout

- Make sure the screen is in **Live** mode, not Pre-Edit.
- Check that **Screen** is the screen this room watches, and that **Device ID** is 0 for a single H2.
- Check **Preset Map** and the Setup Checklist for missing or renamed presets.
- Make sure H2 preset playlists and schedules are off.
- Changes made in the H2 web UI, on the front panel or by another control system are not visible to Control4. The
  next source selection in Control4 always re-sends the layout and puts the wall right.

### Preset drop-downs are empty, numbered or partial

- Run **Refresh Presets and Screens** while the H2 is online.
- `partial (n)` in Presets Discovered means the reply was cut short. The named entries that could be read are listed
  and the rest are offered as numbers; mapping by number still works. Raise **Max Preset Number** if your presets go
  beyond 128.

### Fade to black is the wrong way round

If Room Off makes the wall show a picture and selecting a source blacks it, set **FTB Write Polarity** to Inverted.
If **Wall State** reads back the opposite of what the wall shows, set **FTB Read Polarity** to Inverted.

The driver only trusts the H2's screen status once a reading has matched one of its own acknowledged fades. Until
then, and after any mismatch, changes made outside Control4 are not reported. After two mismatches the read-back is
switched off and the Setup Checklist says so. Changing either polarity setting, or running **Re-probe
Capabilities**, starts the check again.

### Getting logs

1. Set **Debug Mode** to On (it turns itself off after 10 hours).
2. Open the driver's **Lua** tab in Composer to watch the output.
3. Run **Print Diagnostics** and **Print Preset List**, and copy the output for support.

Use **Pause Polling (2 h)** while you work on the H2 so the driver's background polling does not get in the way.

## Known limitations

- **The current preset cannot be read back over UDP.** No known H2 UDP command reports which preset is showing.
  Current Preset and `CURRENT_PRESET_NUMBER` show what Control4 last recalled, marked *confirmed* when the H2
  acknowledged it and *assumed* otherwise.
- **Changes made outside Control4 are not seen.** If someone changes the preset from the H2 web UI, the front panel
  or another control system, Control4 does not know. The exception is fade to black: on firmware that reports screen
  status, the driver checks it every minute, notices an outside change and updates Control4 (once the read-back has
  been verified, see [Fade to black is the wrong way round](#fade-to-black-is-the-wrong-way-round)). Selecting a
  source in Control4 always re-sends the layout.
- **8 layout slots.** Each Watch tile uses one Preset input. Programming, favorites and remote keys can still recall
  any preset on the screen.
- **One screen per driver.** Add another driver instance for another screen.
- **No standby.** "Off" means fade to black (or an off preset). A real power-down needs a power device.
- **No audio.** Audio is handled upstream.
- **Brightness** only works on outputs that support it.
- **Not certified, no auto-update.** Install and update with Add or Update Driver or Agent.

## Version history

| Version | Date | Notes |
|---|---|---|
| 1 (release 1.0.0) | 2026-12-18 | First public release. Same driver code as beta 1, field-tested on an H2 with firmware V2.0.0.3 and Control4 OS 4.2.1. |
| 1 (beta 1) | 2026-10-13 | First bench beta: 8 Preset inputs, live preset discovery, Fade to Black / Recall Preset / Do Nothing Room Off, programming commands, events, variables, status properties and commissioning tools. |

## Support

Report problems and ideas on the project's
[issue tracker](https://github.com/sebastianwrightclaud/novastar-h2-c4/issues). Please include the H2's firmware
version, the Control4 OS version, the **Connection Status** and **Capabilities** properties, and the output of
**Print Diagnostics**.

The driver is provided as is, without warranty. NovaStar and Control4 are trademarks of their owners; this project
is not affiliated with or endorsed by NovaStar, Control4 or Snap One.
