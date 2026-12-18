#!/usr/bin/env python3
"""NovaStar H-series (H2) UDP protocol simulator.

Two ways to use it:

* As a class in tests: ``H2Sim(...).handle(payload, now_ms)`` returns the list of
  ``(delay_ms, reply_bytes)`` datagrams the H2 would send back. The test harness
  (tests/harness/env.py) schedules those on its simulated clock.
* As a real UDP server for bench work without hardware::

      python tools/h2sim.py --port 6000 --firmware v2 --presets presets.json

  It runs the same logic and replies to the sender's address (or to port 6000 of
  the sender with ``--reply-to-6000``).

Behaviour modelled (SPEC.md section 7, RESEARCH.md section A):

* One command at a time: after an accepted command the unit is busy for
  ``busy_ms[cmd]`` (default W0605 = 300 ms, W0409 = 200 ms, others 0) and silently
  ignores anything that arrives in that window (no reply at all).
* Unknown commands, bad parameters, a missing screen or preset all answer
  ``"ack":"Error"``. Firmware ``"v107"`` only knows the V1.0.7 command set, so
  R0400/R0401/R0118 (and the other newer codes) answer Error there.
* State: current preset, fade-to-black and brightness per screen. R0401 reports
  FTB as nested ``Ftb.enable`` with 0 = black (``ftb_read_inverted`` flips it).
* R0118 reports an init ``rate`` that ramps 0 -> 100 after :meth:`H2Sim.boot`.
  While the rate is below 100 the preset list reads empty and W0605 errors.
* Fault knobs: ``truncate_at`` (cut every reply to N bytes), ``drop_replies``
  (commands execute but replies are lost), ``offline`` (nothing answers),
  ``space_in_ack`` (``" Ok"``), ``omit_cmd_in_reads`` (read replies carry no
  ``cmd``), ``reply_to_source=False`` (reply to port 6000 instead of the source
  port), plus per-command one-shot faults via :meth:`H2Sim.add_fault`.
* A datagram holding several ``{}`` sub-commands gets one reply array with one
  object per sub-command.

Every received datagram is recorded in ``H2Sim.received`` (including ignored ones).

Standard library only, so the CLI runs on any Python 3.8+.
"""

from __future__ import annotations

import argparse
import heapq
import json
import select
import socket
import sys
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

# --------------------------------------------------------------------------- #
# Command sets
# --------------------------------------------------------------------------- #

#: Commands documented in the public V1.0.7 protocol PDF that the sim answers.
V107_COMMANDS = frozenset({
    "W0605",  # load preset
    "R0600",  # preset enumeration
    "W0602",  # save preset
    "W0603",  # clear preset
    "W0409",  # fade to black (type 0 = black, 1 = picture)
    "W0410",  # brightness
    "W0417",  # save brightness
    "R0100",  # device details (large reply)
    "R0103",  # connector info (small reply, used as heartbeat)
    "R0405",  # screen output info
    "W010B",  # factory reset (acked, flagged, otherwise harmless here)
})

#: Commands only newer firmware answers (seen in NovaStar's Companion module and
#: the QSC Q-SYS plugin). V2.0.0.3 on the user's H2 is assumed to have them.
V2_EXTRA_COMMANDS = frozenset({
    "R0400",  # screen list
    "R0401",  # screen details (Ftb, Freeze, brightness, outputMode)
    "R0118",  # init status (rate 0..100)
    "W0120",  # heartbeat
    "W040A",  # screen freeze
})

FIRMWARE_COMMANDS = {
    "v107": V107_COMMANDS,
    "v2": V107_COMMANDS | V2_EXTRA_COMMANDS,
}

DEFAULT_BUSY_MS = {"W0605": 300, "W0409": 200}

DEFAULT_SCREENS = {0: "Main Wall"}

#: Sparse ids (4 and 6 are missing) and a non-ASCII name on purpose.
DEFAULT_PRESETS = {
    0: {
        0: "Full Wall",
        1: "Quad View",
        2: "Apple TV Full",
        3: "Side by Side",
        5: "Signage",
        7: "Café Mode",
    }
}

#: Commands whose replies count as "read" replies (``omit_cmd_in_reads`` etc).
READ_PREFIX = "R"


class _CmdError(Exception):
    """Raised by a command handler to answer ``"ack":"Error"``."""


class _RawReply(object):
    """A verbatim datagram from :meth:`H2Sim.set_reply` (bypasses JSON encoding)."""

    def __init__(self, data: Any) -> None:
        self.data = data if isinstance(data, bytes) else str(data).encode("utf-8")


def _now_ms() -> float:
    return time.monotonic() * 1000.0


def _norm_keys(obj: Any) -> Any:
    """Trim and lower-case every object key, recursively (the H2 is case-insensitive)."""
    if isinstance(obj, dict):
        return {str(k).strip().lower(): _norm_keys(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_norm_keys(v) for v in obj]
    return obj


def normalize_screens(screens: Any) -> Dict[int, str]:
    """Accept ``{screenId: name}``, a list of names (ids 0..n-1) or a count."""
    if isinstance(screens, int) and not isinstance(screens, bool):
        return {i: "Screen %d" % (i + 1) for i in range(screens)}
    if isinstance(screens, (list, tuple)):
        return {i: str(name) for i, name in enumerate(screens)}
    return {int(k): str(v) for k, v in dict(screens or {}).items()}


def normalize_presets(presets: Any) -> Dict[int, Dict[int, str]]:
    """Accept ``{screen: {id: name}}``, ``{screen: [{"presetId":..,"name":..}]}`` or a
    flat ``{id: name}`` (meaning screen 0); keys may be strings (JSON files)."""
    if presets is None:
        return {}
    presets = dict(presets)
    if presets and all(isinstance(v, str) for v in presets.values()):
        presets = {0: presets}
    out: Dict[int, Dict[int, str]] = {}
    for screen, entries in presets.items():
        table: Dict[int, str] = {}
        if isinstance(entries, list):
            for e in entries:
                e = _norm_keys(e)
                table[int(e["presetid"])] = str(e.get("name", ""))
        else:
            for pid, name in dict(entries or {}).items():
                table[int(pid)] = str(name)
        out[int(screen)] = table
    return out


class H2Sim:
    """Simulated NovaStar H2 speaking the UDP JSON protocol.

    Parameters mirror SPEC.md section 7; everything is a plain attribute and may be
    changed mid-test (for example ``sim.offline = True``).

    SPEC knobs: ``firmware`` ("v2" | "v107"), ``screens`` ({id: name}, a list of
    names or a count), ``presets`` ({screen: {presetId: name}}), ``busy_ms`` (dict
    per command merged over the defaults, or one number for every command),
    ``latency_ms`` (number or {cmd: ms}), ``truncate_at``, ``drop_replies``,
    ``reply_to_source``, ``space_in_ack``, ``omit_cmd_in_reads``,
    ``ftb_read_inverted``, ``offline``.

    Extras: ``ip``/``port`` (where the env routes datagrams), ``reply_port`` (used
    when ``reply_to_source`` is False), ``device_id``, ``brightness`` (initial),
    ``brightness_supported`` (False: W0410/W0417 answer Error), ``omit_ack_in_reads``,
    ``spaced_keys`` (doc-style ``" presetId "`` keys), ``r0401_flat`` (flat
    ``blackout`` field instead of nested ``Ftb``), ``echo_screen_id`` (write acks
    echo ``screenId``), ``plain_list_limit`` (R0600 without ``param2:1`` returns at
    most N presets), ``strict_ints`` (``3.0`` is an Error), ``check_device_id``,
    ``ascii_escape`` (``\\uXXXX`` escapes), ``pretty`` (indented replies),
    ``concat_arrays`` (multi-command replies as ``[..][..]``), ``signals``
    ({(slot, connector): iSignal}) and ``clock`` (ms source for calls without now).
    """

    def __init__(
        self,
        firmware: str = "v2",
        screens: Optional[Dict[int, str]] = None,
        presets: Optional[Dict[int, Dict[int, str]]] = None,
        busy_ms: Any = None,
        latency_ms: Any = 5,
        truncate_at: Optional[int] = None,
        drop_replies: bool = False,
        reply_to_source: bool = True,
        space_in_ack: bool = False,
        omit_cmd_in_reads: bool = False,
        ftb_read_inverted: bool = False,
        offline: bool = False,
        *,
        ip: str = "192.168.1.50",
        port: int = 6000,
        reply_port: int = 6000,
        device_id: int = 0,
        brightness: int = 100,
        brightness_supported: bool = True,
        omit_ack_in_reads: bool = False,
        spaced_keys: bool = False,
        r0401_flat: bool = False,
        echo_screen_id: bool = False,
        plain_list_limit: Optional[int] = None,
        strict_ints: bool = True,
        check_device_id: bool = True,
        ascii_escape: bool = False,
        pretty: bool = False,
        concat_arrays: bool = False,
        signals: Optional[Dict[Tuple[int, int], int]] = None,
        clock: Optional[Callable[[], float]] = None,
    ) -> None:
        if firmware not in FIRMWARE_COMMANDS:
            raise ValueError("firmware must be one of %s" % sorted(FIRMWARE_COMMANDS))
        self.firmware = firmware
        self.screens: Dict[int, str] = normalize_screens(DEFAULT_SCREENS if screens is None else screens)
        self.presets: Dict[int, Dict[int, str]] = normalize_presets(
            DEFAULT_PRESETS if presets is None else presets)
        for sid in self.presets:  # a preset table implies the screen exists
            self.screens.setdefault(sid, "Screen %d" % (sid + 1))

        busy = dict(DEFAULT_BUSY_MS)
        if isinstance(busy_ms, (int, float)):
            busy = {"*": busy_ms}
        elif busy_ms:
            busy.update({str(k).upper(): v for k, v in dict(busy_ms).items()})
        self.busy_ms: Dict[str, float] = busy
        self.latency_ms = latency_ms
        self.truncate_at = truncate_at
        self.drop_replies = drop_replies
        self.reply_to_source = reply_to_source
        self.space_in_ack = space_in_ack
        self.omit_cmd_in_reads = omit_cmd_in_reads
        self.omit_ack_in_reads = omit_ack_in_reads
        self.ftb_read_inverted = ftb_read_inverted
        self.offline = offline

        self.ip = ip
        self.port = port
        self.reply_port = reply_port
        self.device_id = device_id
        self.brightness_supported = brightness_supported
        self.spaced_keys = spaced_keys
        self.r0401_flat = r0401_flat
        self.echo_screen_id = echo_screen_id
        self.plain_list_limit = plain_list_limit
        self.strict_ints = strict_ints
        self.check_device_id = check_device_id
        self.ascii_escape = ascii_escape
        self.pretty = pretty
        self.concat_arrays = concat_arrays
        self.signals: Dict[Tuple[int, int], int] = dict(signals or {(0, 0): 1})

        # Per-screen device state.
        self._state: Dict[int, Dict[str, Any]] = {}
        for sid in self.screens:
            self._screen(sid)["brightness"] = brightness
            self._screen(sid)["saved_brightness"] = brightness
        self.focus_screen: int = min(self.screens) if self.screens else 0

        self.busy_until: float = float("-inf")
        self.boot_count = 0
        self._boot_offline_until: float = float("-inf")
        self._ramp_start: float = float("-inf")
        self._ramp_ms: float = 1.0
        self._partial_until_ready = True
        self.factory_resets = 0

        self.faults: List[Dict[str, Any]] = []
        self.custom_replies: Dict[str, Any] = {}
        self.received: List[Dict[str, Any]] = []
        self._clock = clock

    # ------------------------------------------------------------------ #
    # State accessors
    # ------------------------------------------------------------------ #

    def _screen(self, sid: int) -> Dict[str, Any]:
        st = self._state.get(sid)
        if st is None:
            st = {"preset": None, "ftb": False, "brightness": 100,
                  "saved_brightness": 100, "freeze": False}
            self._state[sid] = st
        return st

    def state(self, screen: Optional[int] = None) -> Dict[str, Any]:
        """The live state dict of ``screen`` (default: the focus screen)."""
        return self._screen(self.focus_screen if screen is None else screen)

    # The three tracked values refer to the focus screen: the screen addressed by
    # the most recent write (initially the lowest screen id). With one screen
    # (the common case) that is simply "the wall".
    @property
    def current_preset(self) -> Optional[int]:
        return self.state()["preset"]

    @current_preset.setter
    def current_preset(self, value: Optional[int]) -> None:
        self.state()["preset"] = value

    @property
    def ftb(self) -> bool:
        """True while the screen is faded to black."""
        return bool(self.state()["ftb"])

    @ftb.setter
    def ftb(self, value: bool) -> None:
        self.state()["ftb"] = bool(value)

    @property
    def brightness(self) -> int:
        return self.state()["brightness"]

    @brightness.setter
    def brightness(self, value: int) -> None:
        self.state()["brightness"] = int(value)

    @property
    def freeze(self) -> bool:
        return bool(self.state()["freeze"])

    # ------------------------------------------------------------------ #
    # Clock, boot and faults
    # ------------------------------------------------------------------ #

    def attach_clock(self, clock: Callable[[], float]) -> None:
        """Use ``clock()`` (ms) whenever a method is called without ``now``."""
        self._clock = clock

    def _now(self, now: Optional[float]) -> float:
        if now is not None:
            return now
        return self._clock() if self._clock else _now_ms()

    def boot(self, now: Optional[float] = None, offline_ms: float = 0,
             ramp_ms: float = 20000, partial_until_ready: bool = True) -> None:
        """Simulate an H2 restart at ``now``.

        For ``offline_ms`` nothing answers. Then R0118 ``rate`` ramps linearly from 0
        to 100 over ``ramp_ms``; while it is below 100 (and ``partial_until_ready``)
        R0600 returns an empty list and W0605 answers Error. Presets survive the
        restart, the picture comes back un-blacked, unsaved brightness reverts to
        the last W0417 value and any busy window is cleared.
        """
        now = self._now(now)
        self.boot_count += 1
        self.busy_until = float("-inf")
        self._boot_offline_until = now + offline_ms
        self._ramp_start = now + offline_ms
        self._ramp_ms = max(1.0, float(ramp_ms))
        self._partial_until_ready = partial_until_ready
        for st in self._state.values():
            st["ftb"] = False
            st["freeze"] = False
            st["brightness"] = st["saved_brightness"]

    def init_rate(self, now: Optional[float] = None) -> int:
        now = self._now(now)
        if now < self._ramp_start:
            return 0
        return int(max(0, min(100, 100.0 * (now - self._ramp_start) / self._ramp_ms)))

    def ready(self, now: Optional[float] = None) -> bool:
        return self.init_rate(now) >= 100

    def add_fault(self, cmd: Optional[str] = None, kind: str = "ignore", count: int = 1,
                  delay_ms: float = 0) -> None:
        """Queue a one-shot fault for the next ``count`` datagrams whose first command
        is ``cmd`` (any command when None).

        kind:
          * ``"ignore"``     - behave as if busy: no state change, no reply.
          * ``"lose_reply"`` - execute the command but lose the reply.
          * ``"error"``      - answer ``"ack":"Error"`` without executing.
          * ``"delay"``      - execute and reply ``delay_ms`` later than normal.
        """
        if kind not in ("ignore", "lose_reply", "error", "delay"):
            raise ValueError("unknown fault kind %r" % kind)
        self.faults.append({"cmd": cmd.upper() if cmd else None, "kind": kind,
                            "count": int(count), "delay_ms": delay_ms})

    def set_reply(self, cmd: str, reply: Any) -> None:
        """Override the reply for ``cmd``.

        ``reply`` may be bytes/str (sent verbatim as the whole datagram), a dict (one
        reply object, ``cmd`` is not added), or a callable ``f(cmd_obj, sim, now)``
        returning any of those (or None for "no reply"). Pass None to remove.
        """
        if reply is None:
            self.custom_replies.pop(cmd.upper(), None)
        else:
            self.custom_replies[cmd.upper()] = reply

    # ------------------------------------------------------------------ #
    # Log helpers
    # ------------------------------------------------------------------ #

    def payloads(self) -> List[str]:
        """Every received datagram as text, in arrival order (ignored ones too)."""
        return [r["payload"] for r in self.received]

    def cmds(self, status: Optional[str] = None) -> List[str]:
        """Command codes received, flattened, in order. ``status`` filters on the
        record status (``"ok"``, ``"busy"``, ``"offline"``, ``"fault"``, ``"malformed"``)."""
        out: List[str] = []
        for r in self.received:
            if status is None or r["status"] == status:
                out.extend(r["cmds"])
        return out

    def count(self, cmd: str, status: Optional[str] = None) -> int:
        return self.cmds(status).count(cmd.upper())

    def clear_log(self) -> None:
        self.received = []

    # ------------------------------------------------------------------ #
    # Datagram handling
    # ------------------------------------------------------------------ #

    def handle(self, payload: Any, now: Optional[float] = None,
               src: Optional[Tuple[str, int]] = None) -> List[Tuple[float, bytes]]:
        """Process one received datagram; return ``[(delay_ms, reply_bytes), ...]``."""
        now = self._now(now)
        raw = payload if isinstance(payload, (bytes, bytearray)) else str(payload).encode(
            "utf-8", "surrogateescape")
        text = bytes(raw).decode("utf-8", "replace")
        rec: Dict[str, Any] = {"t": now, "payload": text, "src": src, "cmds": [],
                               "status": "ok", "replies": []}
        self.received.append(rec)

        try:
            parsed = json.loads(text)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            parsed = [parsed]
        if isinstance(parsed, list):
            rec["cmds"] = [self._cmd_name(o) for o in parsed]

        if self.offline or now < self._boot_offline_until:
            rec["status"] = "offline"
            return []
        if now < self.busy_until:
            rec["status"] = "busy"
            return []
        if not isinstance(parsed, list) or not parsed or not all(isinstance(o, dict) for o in parsed):
            rec["status"] = "malformed"  # unparseable: the H2 gives no reply
            return []

        fault = self._take_fault(rec["cmds"][0])
        if fault and fault["kind"] == "ignore":
            rec["status"] = "fault"
            return []

        replies: List[Any] = []
        busy = 0.0
        for obj in parsed:
            cmd = self._cmd_name(obj)
            if fault and fault["kind"] == "error":
                reply = self._error(cmd)
            else:
                reply = self._execute(cmd, obj, now)
                if self._ack_ok(reply):
                    busy = max(busy, self._busy_for(cmd))
            if reply is not None:
                replies.append(reply)
        self.busy_until = now + busy if busy > 0 else self.busy_until
        rec["replies"] = replies

        if fault and fault["kind"] == "lose_reply":
            rec["status"] = "fault"
            return []
        if self.drop_replies or not replies:
            return []

        data = self._encode(replies)
        if self.truncate_at is not None and len(data) > self.truncate_at:
            data = data[: self.truncate_at]
        delay = self._latency_for(rec["cmds"][0])
        if fault and fault["kind"] == "delay":
            delay += fault["delay_ms"]
        return [(delay, data)]

    # -- internals -------------------------------------------------------- #

    @staticmethod
    def _cmd_name(obj: Any) -> str:
        if isinstance(obj, dict):
            for k, v in obj.items():
                if str(k).strip().lower() == "cmd":
                    return str(v).strip().upper()
        return ""

    def _take_fault(self, cmd: str) -> Optional[Dict[str, Any]]:
        for f in self.faults:
            if f["cmd"] is None or f["cmd"] == cmd:
                f["count"] -= 1
                if f["count"] <= 0:
                    self.faults.remove(f)
                return f
        return None

    def _busy_for(self, cmd: str) -> float:
        if "*" in self.busy_ms:
            return float(self.busy_ms["*"])
        return float(self.busy_ms.get(cmd, 0))

    def _latency_for(self, cmd: str) -> float:
        if isinstance(self.latency_ms, dict):
            return float(self.latency_ms.get(cmd, self.latency_ms.get("*", 5)))
        return float(self.latency_ms)

    def _ack(self, ok: bool) -> str:
        word = "Ok" if ok else "Error"
        return " " + word if self.space_in_ack else word

    @staticmethod
    def _ack_ok(reply: Any) -> bool:
        if not isinstance(reply, dict):
            return False
        ack = reply.get("ack")
        return ack is None or str(ack).strip().lower() == "ok"

    def _error(self, cmd: str) -> Dict[str, Any]:
        return {"cmd": cmd, "deviceId": self.device_id, "ack": self._ack(False)}

    def _ok(self, cmd: str, **fields: Any) -> Dict[str, Any]:
        """Build a success reply. Read replies honour the omit_* knobs."""
        is_read = cmd.startswith(READ_PREFIX)
        out: Dict[str, Any] = {}
        if not (is_read and self.omit_cmd_in_reads):
            out["cmd"] = cmd
        out["deviceId"] = self.device_id
        if not (is_read and self.omit_ack_in_reads):
            out["ack"] = self._ack(True)
        out.update(fields)
        return out

    def _encode(self, replies: List[Any]) -> bytes:
        raws = [r for r in replies if isinstance(r, _RawReply)]
        if raws:  # a set_reply() override replaces the whole datagram
            return b"".join(r.data for r in raws)

        def dump(value: Any) -> str:
            if self.pretty:
                return json.dumps(value, ensure_ascii=self.ascii_escape, indent=2)
            return json.dumps(value, ensure_ascii=self.ascii_escape, separators=(",", ":"))

        if self.concat_arrays and len(replies) > 1:
            text = "".join(dump([r]) for r in replies)
        else:
            text = dump(replies)
        return text.encode("utf-8")

    def _get_int(self, obj: Dict[str, Any], *names: str, required: bool = True,
                 default: Optional[int] = None) -> Optional[int]:
        for name in names:
            if name in obj:
                value = obj[name]
                if isinstance(value, bool):
                    raise _CmdError("boolean where an integer is expected")
                if isinstance(value, float):
                    if self.strict_ints or value != int(value):
                        raise _CmdError("float %r where an integer is expected" % value)
                    value = int(value)
                if not isinstance(value, int):
                    raise _CmdError("non-integer %r" % (value,))
                return value
        if required:
            raise _CmdError("missing %s" % "/".join(names))
        return default

    def _check_device(self, obj: Dict[str, Any], *names: str) -> None:
        dev = self._get_int(obj, *names, required=False)
        if self.check_device_id and dev is not None and dev != self.device_id:
            raise _CmdError("wrong device id %d" % dev)

    def _check_screen(self, sid: int) -> None:
        if sid not in self.screens:
            raise _CmdError("no screen %d" % sid)

    def _execute(self, cmd: str, obj: Dict[str, Any], now: float) -> Any:
        if cmd in self.custom_replies:
            custom = self.custom_replies[cmd]
            if callable(custom):
                custom = custom(obj, self, now)
            return _RawReply(custom) if isinstance(custom, (bytes, str)) else custom
        if cmd not in FIRMWARE_COMMANDS[self.firmware]:
            return self._error(cmd)
        handler = getattr(self, "_cmd_" + cmd, None)
        if handler is None:
            return self._error(cmd)
        try:
            return handler(_norm_keys(obj), now)
        except _CmdError:
            return self._error(cmd)

    # ------------------------------------------------------------------ #
    # Command handlers (keys already trimmed + lower-cased)
    # ------------------------------------------------------------------ #

    def _write_screen(self, o: Dict[str, Any]) -> int:
        self._check_device(o, "deviceid")
        sid = self._get_int(o, "screenid")
        self._check_screen(sid)
        return sid

    def _write_ack(self, cmd: str, sid: int) -> Dict[str, Any]:
        self.focus_screen = sid
        if self.echo_screen_id:
            return self._ok(cmd, screenId=sid)
        return self._ok(cmd)

    def _cmd_W0605(self, o, now):  # load preset
        sid = self._write_screen(o)
        pid = self._get_int(o, "presetid")
        if pid not in self.presets.get(sid, {}):
            raise _CmdError("no preset %d on screen %d" % (pid, sid))
        if self._partial_until_ready and not self.ready(now):
            raise _CmdError("still initialising")
        self._screen(sid)["preset"] = pid
        return self._write_ack("W0605", sid)

    def _cmd_W0602(self, o, now):  # save preset (name optional)
        sid = self._write_screen(o)
        pid = self._get_int(o, "presetid")
        name = o.get("name")
        self.presets.setdefault(sid, {})[pid] = str(name) if name is not None else "Preset %d" % (pid + 1)
        return self._write_ack("W0602", sid)

    def _cmd_W0603(self, o, now):  # clear preset
        sid = self._write_screen(o)
        pid = self._get_int(o, "presetid")
        if pid not in self.presets.get(sid, {}):
            raise _CmdError("no preset %d" % pid)
        del self.presets[sid][pid]
        if self._screen(sid)["preset"] == pid:
            self._screen(sid)["preset"] = None
        return self._write_ack("W0603", sid)

    def _cmd_W0409(self, o, now):  # FTB: type 0 = black, 1 = picture
        sid = self._write_screen(o)
        typ = self._get_int(o, "type")
        if typ not in (0, 1):
            raise _CmdError("bad FTB type %d" % typ)
        self._screen(sid)["ftb"] = typ == 0
        return self._write_ack("W0409", sid)

    def _brightness_value(self, o: Dict[str, Any]) -> int:
        level = self._get_int(o, "brightness")
        if not self.brightness_supported or not 0 <= level <= 100:
            raise _CmdError("brightness rejected")
        return level

    def _cmd_W0410(self, o, now):  # brightness
        sid = self._write_screen(o)
        self._screen(sid)["brightness"] = self._brightness_value(o)
        return self._write_ack("W0410", sid)

    def _cmd_W0417(self, o, now):  # save brightness
        sid = self._write_screen(o)
        level = self._brightness_value(o)
        self._screen(sid)["brightness"] = level
        self._screen(sid)["saved_brightness"] = level
        return self._write_ack("W0417", sid)

    def _cmd_W040A(self, o, now):  # screen freeze
        sid = self._write_screen(o)
        enable = self._get_int(o, "enable")
        self._screen(sid)["freeze"] = bool(enable)
        return self._write_ack("W040A", sid)

    def _cmd_W0120(self, o, now):  # heartbeat
        self._check_device(o, "deviceid")
        return self._ok("W0120")

    def _cmd_W010B(self, o, now):  # factory reset: acknowledged and counted only
        self._check_device(o, "deviceid")
        self.factory_resets += 1
        return self._ok("W010B")

    def _cmd_R0600(self, o, now):  # preset enumeration
        self._check_device(o, "param0", "deviceid")
        sid = self._get_int(o, "param1", "screenid")
        self._check_screen(sid)
        companion = self._get_int(o, "param2", required=False) == 1
        items = sorted(self.presets.get(sid, {}).items())
        if self._partial_until_ready and not self.ready(now):
            items = []
        if self.plain_list_limit is not None and not companion:
            items = items[: self.plain_list_limit]
        entries = []
        for idx, (pid, name) in enumerate(items):
            id_key = " presetId " if (self.spaced_keys and idx % 2 == 1) else "presetId"
            entries.append({"name": name, id_key: pid})
        return self._ok("R0600", screenId=sid, presets=entries)

    def _cmd_R0400(self, o, now):  # screen list
        self._check_device(o, "deviceid", "param0")
        screens = [{"screenId": sid, "name": name} for sid, name in sorted(self.screens.items())]
        return self._ok("R0400", screens=screens)

    def _cmd_R0401(self, o, now):  # screen details
        self._check_device(o, "param0", "deviceid")
        sid = self._get_int(o, "param1", "screenid")
        self._check_screen(sid)
        st = self._screen(sid)
        black = bool(st["ftb"])
        # Standard firmware: Ftb.enable 0 = black (inverted vs. the natural reading).
        enable = (1 if black else 0) if self.ftb_read_inverted else (0 if black else 1)
        outputs = [{"outputId": i} for i in range(2)] + [{"outputId": 255}]
        if self.r0401_flat:
            return self._ok("R0401", screenId=sid, brightness=st["brightness"],
                            blackout=enable, screenFrz=1 if st["freeze"] else 0,
                            outputMode={"screenInterfaces": outputs})
        return self._ok(
            "R0401", screenId=sid, brightness=st["brightness"],
            Ftb={"enable": enable}, Freeze={"enable": 1 if st["freeze"] else 0},
            Bkg={"bkgId": 0, "enable": 0}, Osd={"enable": 0},
            audio={"volume": 0, "isMute": 1},
            outputMode={"screenInterfaces": outputs},
            usedImageQualityMode=0, usedEyeCare=0)

    def _cmd_R0118(self, o, now):  # init status
        self._check_device(o, "param0", "deviceid")
        return self._ok("R0118", rate=self.init_rate(now))

    def _cmd_R0103(self, o, now):  # connector info
        self._check_device(o, "param0", "deviceid")
        slot = self._get_int(o, "param1")
        conn = self._get_int(o, "param2")
        if not (0 <= slot <= 5 and 0 <= conn <= 3):
            raise _CmdError("no connector %d/%d" % (slot, conn))
        iface_key = "interfaceId " if self.spaced_keys else "interfaceId"
        return self._ok("R0103", **{iface_key: conn, "slotId": slot, "interfaceType": 4,
                                    "iSignal": self.signals.get((slot, conn), 0),
                                    "functionType": 1})

    def _cmd_R0405(self, o, now):  # screen output info
        self._check_device(o, "param0", "deviceid")
        sid = self._get_int(o, "param1", "screenid")
        self._check_screen(sid)
        interfaces = []
        for i in range(2):
            interfaces.append({"interfaceId": i, "outputId": i, "x": 1920 * i, "y": 0,
                               "cropx": 0, "cropy": 0, "width": 1920, "height": 1080,
                               "resolution": {"width": 1920, "height": 1080, "refresh": 6000}})
        return self._ok("R0405", screenId=sid, mosaic={"row": 1, "column": 2},
                        size={"width": 3840, "height": 1080}, screenInterfaces=interfaces)

    def _cmd_R0100(self, o, now):  # device details (deliberately large)
        self._check_device(o, "param0", "deviceid")
        slots = []
        for slot in range(6):
            slots.append({
                "slotId": slot, "cardType": 1 if slot < 4 else 2, "status": 1,
                "interfaces": [{"interfaceId": c, "interfaceType": 4,
                                "iSignal": self.signals.get((slot, c), 0)} for c in range(4)],
            })
        return self._ok("R0100", status=1 if self.ready(now) else 0, modelId=4098,
                        name="H2", temperature=41, fans=[{"id": 0, "speed": 2400}],
                        slotList=slots)


# --------------------------------------------------------------------------- #
# CLI: real UDP server
# --------------------------------------------------------------------------- #

def _load_json_arg(value: Optional[str]) -> Any:
    """A JSON literal or the path of a JSON file."""
    if value is None:
        return None
    text = value.strip()
    if text.startswith("{") or text.startswith("["):
        return json.loads(text)
    with open(value, "r", encoding="utf-8") as fh:
        return json.load(fh)


def _parse_busy(items: Iterable[str]) -> Dict[str, float]:
    out: Dict[str, float] = {}
    for item in items:
        cmd, _, ms = item.partition("=")
        out[cmd.strip().upper()] = float(ms)
    return out


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="NovaStar H2 UDP protocol simulator")
    p.add_argument("--bind", default="0.0.0.0", help="address to listen on (default 0.0.0.0)")
    p.add_argument("--port", type=int, default=6000, help="UDP port (default 6000; 0 = any)")
    p.add_argument("--firmware", choices=sorted(FIRMWARE_COMMANDS), default="v2")
    p.add_argument("--presets", help="JSON file (or literal): {screen: {presetId: name}}")
    p.add_argument("--screens", help="JSON file (or literal): {screenId: name}")
    p.add_argument("--device-id", type=int, default=0)
    p.add_argument("--latency", type=float, default=5, help="reply latency in ms")
    p.add_argument("--busy", action="append", default=[], metavar="CMD=MS",
                   help="busy window per command, e.g. --busy W0605=300 (repeatable)")
    p.add_argument("--truncate-at", type=int, default=None, help="cut replies to N bytes")
    p.add_argument("--drop-replies", action="store_true")
    p.add_argument("--reply-to-6000", action="store_true",
                   help="reply to port 6000 of the sender instead of its source port")
    p.add_argument("--space-in-ack", action="store_true")
    p.add_argument("--omit-cmd-in-reads", action="store_true")
    p.add_argument("--ftb-read-inverted", action="store_true")
    p.add_argument("--no-brightness", action="store_true", help="W0410/W0417 answer Error")
    p.add_argument("--boot-ramp", type=float, default=0,
                   help="start as if just booted, R0118 ramping over this many ms")
    p.add_argument("--quiet", action="store_true")
    return p


def serve(sim: H2Sim, bind: str, port: int, quiet: bool = False,
          stop_after: Optional[float] = None) -> None:
    """Serve ``sim`` on a real UDP socket until interrupted."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((bind, port))
    host, real_port = sock.getsockname()[:2]
    print("h2sim listening on %s:%d (firmware %s)" % (host, real_port, sim.firmware), flush=True)

    pending: List[Tuple[float, int, bytes, Tuple[str, int]]] = []
    seq = 0
    started = _now_ms()
    try:
        while True:
            now = _now_ms()
            if stop_after is not None and now - started > stop_after:
                break
            while pending and pending[0][0] <= now:
                _, _, data, dst = heapq.heappop(pending)
                sock.sendto(data, dst)
                if not quiet:
                    print("tx %s:%d %s" % (dst[0], dst[1], data.decode("utf-8", "replace")), flush=True)
            timeout = 0.5
            if pending:
                timeout = max(0.0, (pending[0][0] - now) / 1000.0)
            ready, _, _ = select.select([sock], [], [], timeout)
            if not ready:
                continue
            data, addr = sock.recvfrom(65535)
            now = _now_ms()
            replies = sim.handle(data, now, src=(addr[0], addr[1]))
            rec = sim.received[-1]
            if not quiet:
                print("rx %s:%d [%s] %s" % (addr[0], addr[1], rec["status"],
                                            data.decode("utf-8", "replace")), flush=True)
            dst = (addr[0], addr[1]) if sim.reply_to_source else (addr[0], sim.reply_port)
            for delay, reply in replies:
                seq += 1
                heapq.heappush(pending, (now + delay, seq, reply, dst))
    except KeyboardInterrupt:
        pass
    finally:
        sock.close()


def main(argv: Optional[List[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    sim = H2Sim(
        firmware=args.firmware,
        screens=_load_json_arg(args.screens),
        presets=_load_json_arg(args.presets),
        busy_ms=_parse_busy(args.busy) or None,
        latency_ms=args.latency,
        truncate_at=args.truncate_at,
        drop_replies=args.drop_replies,
        reply_to_source=not args.reply_to_6000,
        space_in_ack=args.space_in_ack,
        omit_cmd_in_reads=args.omit_cmd_in_reads,
        ftb_read_inverted=args.ftb_read_inverted,
        device_id=args.device_id,
        brightness_supported=not args.no_brightness,
    )
    if args.boot_ramp > 0:
        sim.boot(ramp_ms=args.boot_ramp)
    serve(sim, args.bind, args.port, quiet=args.quiet)
    return 0


if __name__ == "__main__":
    sys.exit(main())
