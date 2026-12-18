# NovaStar H-Series UDP Control Protocol: Notes

These are practical notes on the control protocol of the NovaStar H-series video wall splicers (H2, H5, H9, H15,
H20). They describe how this driver uses the protocol and what was learned while building it. They summarise:

- NovaStar's published *H Series Video Wall Splicers Control Protocol* (V1.0.7, 2021);
- behaviour seen in several independent open-source integrations;
- field testing on an H2 running firmware V2.0.0.3.

Nothing here is official NovaStar documentation. Firmware changes over time, so check against your own unit.

Confidence tags: **[doc]** = in NovaStar's protocol document · **[seen]** = used by working implementations or
confirmed in testing · **[inferred]** = our reading, not confirmed.

## Transport

- **UDP to port 6000** on the H2 [doc]. RS-232 (9600 8N1 per the document) also exists; this driver uses IP only.
- **One command per datagram.** The payload is a JSON array of one object [doc]:

  ```json
  [{"cmd":"W0605","deviceId":0,"screenId":0,"presetId":0}]
  ```

  The document allows several `{}` objects in one array. Don't send them that way [seen]:
  - NovaStar's own code notes that batched sub-commands may only apply one;
  - one request gets one reply, so you can't tell which object an acknowledgement belongs to.
- **Replies go back to the sender's source port** [seen]. A normal UDP client socket on a random local port receives them.
- **There is no TCP JSON API.** Newer firmware also has HTTP APIs (see the end of this page).
- **Commands are case-insensitive** [doc]. Key order and whitespace don't matter [seen].

## Replies

```json
[{"cmd":"W0605","deviceId":0,"ack":"Ok"}]
[{"cmd":"W0605","deviceId":0,"ack":"Error"}]
```

- `"ack":"Ok"` means success. Read commands also return data in the same object [doc].
- `"ack":"Error"` means the command was malformed, a screen or preset ID doesn't exist, or (according to the document)
  the command isn't supported [doc].
- The document's examples have typos: `" Ok"` with a leading space, and keys like `" presetId "`. Compare ack values
  trimmed and case-insensitively, and normalise keys [seen].
- Some documented read replies leave out `cmd`. Match those by their shape, for example a `presets` array means an `R0600`
  reply [doc].
- Match every reply to the command you are waiting for using the echoed `cmd` (and `screenId` when it is echoed).
  Discard late replies, or one meant for a command that timed out gets credited to the next one [seen].

## The busy rule (important)

The H2 **executes one command at a time and silently ignores anything that arrives while it's busy**. There is no
reply, not even an error [doc]. NovaStar suggests a 1 s timeout.

What this driver does about it [seen]:

- Keeps **one command in flight**, with a 1 s timeout and spaced retries (1.0 / 1.5 / 2.5 s).
- Waits at least **400 ms after an acknowledged preset recall (`W0605`)** and **300 ms after a fade (`W0409`)** before
  the next command. If a command sent soon after one of those times out anyway, it is sent once more without using a
  retry.
- Accepts a reply that arrives up to 400 ms after a timeout, and cancels that command's retry.
- Keeps polling light: a tiny heartbeat every 30 s, and no polling for 2 s after any write. Polls sent too often
  would make the H2 drop commands from your other controllers.

## Numbering

- `deviceId` is **0** for a single unit [doc].
- `screenId` and `presetId` are **0-based**: "preset 1" in the H2 web UI is `presetId 0` [doc][seen].
- Presets belong to a screen, and preset IDs **can have gaps** (delete preset 3 and the IDs go 0, 1, 3, 4). Always
  key on the ID, never on a position in the list [seen].

## Commands used by this driver

| Code | Purpose | Request body (besides `cmd`) | In V1.0.7 doc |
|---|---|---|---|
| `W0605` | Load (recall) a preset | `deviceId`, `screenId`, `presetId` | yes |
| `W0409` | Fade to black (FTB) | `deviceId`, `screenId`, `type` (**0 = black, 1 = picture**) | yes |
| `W0410` | Set screen brightness | `deviceId`, `screenId`, `brightness` (0–100) | yes |
| `W0417` | Save screen brightness | same as W0410 | yes |
| `R0600` | List a screen's presets → `presets: [{presetId, name}]` | `param0` = device, `param1` = screen | yes |
| `R0103` | Connector info → `interfaceType`, `iSignal` (small reply; used as the heartbeat) | `param0` = device, `param1` = slot, `param2` = connector 0–3 | yes |
| `R0405` | Screen output info (used to check that a screen exists) | `param0`, `param1` = screen | yes |
| `R0400` | List screens → `screens: [{screenId, name}]` | `deviceId` | **no** (newer firmware) |
| `R0401` | Screen state: `Ftb.enable` (**0 = black**), `Freeze.enable`, `brightness`, … | `param0`, `param1` = screen | **no** (newer firmware) |
| `R0118` | Start-up status → `rate` (100 = ready) | `param0` | **no** (newer firmware) |

Notes:

- **Fade-to-black polarity is inverted** in both directions: writing `type 0` means black, and reading `Ftb.enable 0`
  means black [doc][seen]. Some third-party code reads a flat `blackout` field instead of the nested `Ftb.enable`.
  The driver accepts both and only trusts the read-back once it has matched one of its own acknowledged fades.
- **A preset recall does not lift fade to black** [inferred]. After a recall, send `W0409 type 1` if the wall
  should show a picture.
- **Brightness** is documented only for screens driven by LED sending cards. Other outputs may answer `Error`.
- **`R0600`** returns names and IDs only; there is no "active" flag. Some integrations add `"param2":1,"param3":0`. The
  driver sends the plain form, and adds this extended form only when the plain form returns a suspiciously round count
  (16, 32, 64 or 128).
- **Large replies.** `R0100` (full device details) and `R0600` (with many presets) can be well over 1 KB. A Control4
  report suggests a UDP datagram may reach Lua cut at 1024 bytes [inferred]. The driver never polls `R0100`. It also
  rebuilds whole entries from a cut-off `R0600` or `R0401` reply.
- **Newer commands.** Firmware that lacks one is documented to answer `Error`. The driver checks for these at connect time
  and also treats repeated silence as "not supported". It never relies on them for basic control.

## Commands deliberately not used

| Code | Why not |
|---|---|
| `W010B` | Factory reset. The driver's raw-command action always blocks it. |
| `W0602` / `W0603` | Save / clear preset. Always blocked, so a typo can't overwrite a layout. |
| `W0502`–`W0508` | Layer open, close, move, flip and source switch. Not needed when everything is done with presets. `W0506` (switch layer source; `inputId = slot × 4 + connector`) could add direct routing later. |

## What the protocol cannot do

- **Report the current preset over UDP.** None of the examined implementations has such a command, NovaStar's own
  included. (`R0506`, current source per layer, used by some integrations on newer firmware, is a partial substitute.)
- **Power or standby.** No command was found; power is the H2's rocker switch.
- **Push changes.** The H2 only ever answers requests, so all state has to be polled.

## HTTP APIs on newer firmware

Firmware from about V1.6 onwards also has HTTP interfaces. **This driver doesn't use them yet.**

- **OpenAPI** on port 8000 (`POST /open/api/<module>/<action>`). Create a project in the H2 web UI under
  *Settings → OpenAPI Management* to get its `pId`. In unencrypted mode the signature is
  `Base64(lowercase-hex(MD5(timeStamp + pId)))`.
  - `preset/readPlay {deviceId, screenId}` returns the **currently playing preset** (−1 = none).
- The **web-UI API** on port 80 has the same `preset/readPlay`, behind a login token.

It isn't yet known whether `readPlay` reflects presets recalled over UDP. That would need testing before the driver
could use it for current-preset feedback, which is the most-wanted next feature.
