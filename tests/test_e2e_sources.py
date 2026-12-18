"""End-to-end scenarios: source selection and preset recall (SPEC.md section 5).

Every test runs the real ``src/driver.lua`` on the C4 shim, wired to the H2
simulator, on both Lua runtimes. Tests only use the public surface of the
harness (``Env.proxy`` / ``execute`` / ``action`` / ``set_property`` / ``advance``
and the read-back helpers) plus the simulator's own state; they never reach into
driver.lua internals.

This module also holds the shared e2e helpers (``E2ECase`` and friends) that the
other ``test_e2e_*.py`` files import, so the five files stay consistent.

Default simulator presets (sparse ids 4 and 6 are missing on purpose)::

    presetId 0 "Full Wall"     -> "1 - Full Wall"
    presetId 1 "Quad View"     -> "2 - Quad View"
    presetId 2 "Apple TV Full" -> "3 - Apple TV Full"
    presetId 3 "Side by Side"  -> "4 - Side by Side"
    presetId 5 "Signage"       -> "6 - Signage"
    presetId 7 "Cafe Mode"     -> "8 - Cafe Mode" (with an e-acute)
"""

from __future__ import annotations

import json
import re
import unittest
from typing import Any, Callable, Dict, List, Optional

from tests.harness import DRIVER_LUA, Env, H2Sim, Record, RuntimeTestCase

# --------------------------------------------------------------------------- #
# Shared e2e helpers (imported by the other test_e2e_*.py modules)
# --------------------------------------------------------------------------- #

NO_REPLIES = "Sending - no replies (check UDP Transport)"
SEP = " · "                      # " · " joins Setup Checklist / Preset Map items
DEFAULT_ITEMS = ["1 - Full Wall", "2 - Quad View", "3 - Apple TV Full", "4 - Side by Side",
                 "6 - Signage", "8 - Café Mode"]
ROUND_COUNTS = (16, 32, 64, 128)


def decode_objs(text: Any) -> List[Dict[str, Any]]:
    """One datagram's JSON as a list of objects with trimmed, lower-cased keys
    ([] when it does not decode, e.g. a truncated reply)."""
    try:
        value = json.loads(text)
    except (TypeError, ValueError):
        return []
    if isinstance(value, dict):
        value = [value]
    if not isinstance(value, list):
        return []
    return [{str(k).strip().lower(): v for k, v in o.items()} for o in value if isinstance(o, dict)]


def h2_cmds(env: Env, since: Optional[float] = None, prefix: str = "",
            status: Optional[str] = None) -> List[Record]:
    """Commands the simulated H2 received: [{t, cmd, obj, status}] in arrival order.

    ``status`` filters on the simulator's record status ("ok" = accepted, "busy" =
    ignored while busy, "offline", "fault", "malformed")."""
    out = []
    for rec in env.sim.received:
        if since is not None and rec["t"] < since:
            continue
        if status is not None and rec["status"] != status:
            continue
        for obj in decode_objs(rec["payload"]):
            cmd = str(obj.get("cmd", "")).strip().upper()
            if cmd.startswith(prefix.upper()):
                out.append(Record(t=rec["t"], cmd=cmd, obj=obj, status=rec["status"]))
    return out


def sig(c: Record) -> tuple:
    """Compact signature of a write: ("W0605", presetId), ("W0409", type), ..."""
    o = c.obj
    if c.cmd == "W0605":
        return (c.cmd, o.get("presetid"))
    if c.cmd == "W0409":
        return (c.cmd, o.get("type"))
    if c.cmd in ("W0410", "W0417"):
        return (c.cmd, o.get("brightness"))
    return (c.cmd,)


def writes(env: Env, since: Optional[float] = None, status: Optional[str] = "ok") -> List[tuple]:
    """Signatures of the write commands the H2 received (accepted ones by default)."""
    return [sig(c) for c in h2_cmds(env, since, "W", status)]


def count(env: Env, cmd: str, since: Optional[float] = None, status: Optional[str] = None) -> int:
    return len([c for c in h2_cmds(env, since, cmd, status) if c.cmd == cmd.upper()])


def replies(env: Env, cmd: Optional[str] = None, since: Optional[float] = None) -> List[Record]:
    """Datagrams delivered to the driver, per object: [{t, cmd, ack, obj}]."""
    out = []
    for rec in env.rx_log:
        if since is not None and rec["t"] < since:
            continue
        for obj in decode_objs(rec["payload"]):
            c = str(obj.get("cmd", "")).strip().upper()
            if cmd is None or c == cmd.upper():
                out.append(Record(t=rec["t"], cmd=c, ack=str(obj.get("ack", "")).strip().lower(), obj=obj))
    return out


def first_ok_t(env: Env, cmd: str, since: Optional[float] = None) -> Optional[float]:
    """Time the driver received the first "Ok" for ``cmd`` (None if never)."""
    for r in replies(env, cmd, since):
        if r.ack == "ok":
            return r.t
    return None


def notes(env: Env, cmd: str, since: Optional[float] = None) -> List[Record]:
    """NOTIFY messages to the TV proxy for ``cmd`` (optionally from ``since``)."""
    return [n for n in env.notifies(cmd) if since is None or n.t >= since]


def inputs(env: Env, since: Optional[float] = None) -> List[str]:
    """INPUT values of the INPUT_CHANGED notifies, in order."""
    return [str((n.params or {}).get("INPUT")) for n in notes(env, "INPUT_CHANGED", since)]


def leading_int(value: Optional[str]) -> Optional[int]:
    m = re.match(r"^\s*(\d+)", value or "")
    return int(m.group(1)) if m else None


def has_named_items(env: Env, prop: str = "Preset 1 Layout") -> bool:
    return any(re.match(r"^\d+ - ", item) for item in (env.prop_list(prop) or []))


def diag(env: Env) -> str:
    """A compact state dump for failure messages."""
    lines = ["now=%s" % env.now]
    for name in ("Connection Status", "Capabilities", "Presets Discovered", "Current Preset",
                 "Wall State", "Last Error", "Setup Checklist"):
        lines.append("%s = %r" % (name, env.prop(name)))
    lines.append("vars = %r" % env.vars())
    lines.append("events = %r" % env.events()[-12:])
    lines.append("notifies = %r" % [(n.t, n.cmd, n.params) for n in env.notifies()][-12:])
    if env.sim is not None:
        lines.append("sim: preset=%r ftb=%r brightness=%r" % (env.sim.current_preset, env.sim.ftb,
                                                               env.sim.brightness))
        for rec in env.sim.received[-15:]:
            lines.append("  h2<- t=%s %-7s %s" % (rec["t"], rec["status"], rec["payload"][:140]))
    for err in (env.lua_errors() + env.violations())[-5:]:
        lines.append("ERROR: " + err[:600])
    for err in env.error_logs()[-5:]:
        lines.append("ErrorLog: " + err[:300])
    return "\n".join(lines)


class E2ECase(RuntimeTestCase):
    """Base class: boots the driver against an H2Sim and offers scenario helpers.

    Skips every test while src/driver.lua does not exist yet.
    """

    maxDiff = None

    def setUp(self) -> None:
        super().setUp()
        if not DRIVER_LUA.exists():
            self.skipTest("src/driver.lua not written yet")

    # -- boot ----------------------------------------------------------------- #

    def boot(self, sim: Optional[H2Sim] = None, props: Optional[Dict[str, Any]] = None,
             warm: bool = True, clear: bool = True, **kwargs: Any) -> Env:
        """Start the driver (OnDriverInit + OnDriverLateInit) and, with ``warm``, run
        the clock until the H2 is online and the preset list is discovered."""
        env = self.make_env(sim=H2Sim() if sim is None else sim,
                            properties=dict(props) if props else None, **kwargs)
        if warm:
            self.warm_up(env, clear=clear)
        return env

    def warm_up(self, env: Env, clear: bool = True, discovery: bool = True,
                timeout_ms: int = 240000) -> None:
        """Run until ONLINE = 1 (and named presets are in the lists), let the startup
        probes drain, check nothing went wrong, then forget all records."""
        def ready() -> bool:
            if env.var("ONLINE") != "1":
                return False
            if not discovery:
                return True
            return env.prop("Presets Discovered") not in (None, "", "None yet") and has_named_items(env)
        self.wait(env, ready, timeout_ms, 50, "the driver to come online and discover presets")
        env.advance(3000)
        env.assert_clean()
        if clear:
            env.clear()

    # -- waiting -------------------------------------------------------------- #

    def wait(self, env: Env, pred: Callable[[], bool], timeout_ms: float = 10000,
             step_ms: float = 50, what: str = "condition") -> None:
        if not env.run_until(pred, timeout_ms, step_ms):
            self.fail("timed out after %d ms waiting for %s\n%s" % (timeout_ms, what, diag(env)))

    def idle(self, env: Env, ms: float = 7000) -> None:
        """Let queued commands (including busy-window retries) finish."""
        env.advance(ms)

    # -- configuration -------------------------------------------------------- #

    def item(self, env: Env, prop: str, number: int) -> str:
        """The current DYNAMIC_LIST item of ``prop`` whose leading number is ``number``."""
        items = env.prop_list(prop) or []
        for it in items:
            if leading_int(it) == number:
                return it
        self.fail("no item numbered %d in %r: %r\n%s" % (number, prop, items, diag(env)))

    def map_slot(self, env: Env, slot: int, number: Optional[int]) -> str:
        """Set "Preset <slot> Layout" in Composer to preset ``number`` (None = "(none)")."""
        prop = "Preset %d Layout" % slot
        value = "(none)" if number is None else self.item(env, prop, number)
        env.set_property(prop, value)
        return value

    def set_preset_prop(self, env: Env, prop: str, number: int) -> str:
        value = self.item(env, prop, number)
        env.set_property(prop, value)
        return value

    # -- Director actions ------------------------------------------------------ #

    def select(self, env: Env, slot: int) -> None:
        """Director's SET_INPUT for video input ``slot`` (binding 1000 + slot)."""
        env.proxy("SET_INPUT", {"INPUT": str(1000 + slot), "OUTPUT": "4000"})

    def watch(self, env: Env, slot: int) -> None:
        """A Watch-menu selection: ON, then SET_INPUT 20 ms later."""
        env.proxy("ON")
        env.advance(20)
        self.select(env, slot)

    def make_black(self, env: Env) -> None:
        """Put the wall in fade-to-black with Room Off (Fade to Black mode) and settle."""
        env.proxy("OFF")
        self.idle(env)
        self.assertTrue(env.sim.ftb, "precondition: wall black\n" + diag(env))

    # -- assertions -------------------------------------------------------------- #

    def assertNoWrites(self, env: Env, since: Optional[float] = None, msg: str = "") -> None:
        self.assertEqual(writes(env, since, status=None), [], (msg + "\n" + diag(env)).strip())


# --------------------------------------------------------------------------- #
# Watch selection, SET_INPUT, duplicates, (none)
# --------------------------------------------------------------------------- #

class TestWatchSelection(E2ECase):

    def test_on_plus_set_input_recalls_then_unblacks_and_reports(self):
        """SPEC 5 ON/SET_INPUT: ON is held 300 ms; a SET_INPUT inside the hold takes the
        SET_INPUT path: target{preset=p, black=false} is sent as W0605 then W0409 type 1
        (Standard polarity: picture = 1). INPUT_CHANGED {INPUT="100N"} goes out after the
        W0605 ack, and ON is notified after the un-black ack."""
        env = self.boot()
        self.map_slot(env, 1, 3)
        self.make_black(env)
        env.clear()

        t0 = env.now
        self.watch(env, 1)
        self.wait(env, lambda: notes(env, "ON"), 15000, 20, "the ON notify")
        self.idle(env, 3000)

        self.assertEqual(writes(env, t0), [("W0605", 2), ("W0409", 1)], diag(env))
        self.assertEqual(env.sim.current_preset, 2)
        self.assertFalse(env.sim.ftb)

        preset_ack = first_ok_t(env, "W0605", t0)
        unblack_ack = first_ok_t(env, "W0409", t0)
        self.assertIsNotNone(preset_ack)
        self.assertIsNotNone(unblack_ack)
        changed = notes(env, "INPUT_CHANGED", t0)
        self.assertEqual([n.params.get("INPUT") for n in changed], ["1001"])
        self.assertGreaterEqual(changed[0].t, preset_ack, "INPUT_CHANGED before the W0605 ack")
        on = notes(env, "ON", t0)
        self.assertEqual(len(on), 1, diag(env))
        self.assertGreaterEqual(on[0].t, unblack_ack, "ON notified before the un-black ack")
        self.assertEqual(notes(env, "OFF", t0), [])
        self.assertIn("Preset Recalled", env.events())
        env.assert_clean()

    def test_on_hold_does_not_trigger_standalone_recall(self):
        """SPEC 5 ON: with a SET_INPUT inside the 300 ms hold there is no stand-alone ON
        (no re-recall of lastInput's mapping): exactly one W0605, for the new slot."""
        env = self.boot()
        self.map_slot(env, 1, 3)
        self.map_slot(env, 2, 6)
        self.select(env, 1)                       # lastInput = 1 (preset 3)
        self.idle(env)
        self.make_black(env)
        env.clear()

        t0 = env.now
        self.watch(env, 2)
        self.idle(env)
        presets = [w for w in writes(env, t0, status=None) if w[0] == "W0605"]
        self.assertEqual(sorted(set(presets)), [("W0605", 5)], diag(env))
        self.assertEqual(env.sim.current_preset, 5)
        self.assertEqual(inputs(env, t0), ["1002"])

    def test_set_input_before_on_still_ends_on_the_selected_layout(self):
        """SPEC 5 ON/SET_INPUT (order tolerance): if Director sends SET_INPUT first and ON
        right after, the wall still ends on the selected layout, un-blacked."""
        env = self.boot()
        self.map_slot(env, 1, 3)
        self.map_slot(env, 2, 4)
        self.select(env, 1)
        self.idle(env)
        self.make_black(env)
        env.clear()

        self.select(env, 2)
        env.advance(20)
        env.proxy("ON")
        self.idle(env, 9000)
        self.assertEqual(env.sim.current_preset, 3, diag(env))
        self.assertFalse(env.sim.ftb, diag(env))
        self.assertEqual(inputs(env)[-1:], ["1002"])

    def test_set_input_variables_and_current_preset(self):
        """SPEC 5 SET_INPUT step 4 and section 6: after the preset ack the driver sets
        its preset variables (number is 1-based like the H2 web UI) and Current Preset."""
        env = self.boot()
        self.map_slot(env, 4, 3)
        self.select(env, 4)
        self.idle(env)
        self.assertEqual(env.var("CURRENT_PRESET_NUMBER"), "3", diag(env))
        self.assertEqual(env.var("CURRENT_PRESET_NAME"), "Apple TV Full")
        self.assertTrue((env.prop("Current Preset") or "").startswith("3 - Apple TV Full"),
                        env.prop("Current Preset"))
        self.assertEqual(inputs(env), ["1004"])


class TestSetInputFilters(E2ECase):

    def test_duplicate_within_2s_is_ignored(self):
        """SPEC 5 SET_INPUT step 2: a duplicate of the same n within 2 s is ignored; after
        2 s the same selection is sent again (user selections always re-send)."""
        env = self.boot()
        self.map_slot(env, 1, 3)
        env.clear()

        t0 = env.now
        self.select(env, 1)
        env.advance(500)
        self.select(env, 1)                       # duplicate inside 2 s
        env.advance(1000)
        self.assertEqual(count(env, "W0605", t0), 1, diag(env))

        env.advance(1200)                         # > 2 s after both earlier requests
        t1 = env.now
        self.select(env, 1)
        self.idle(env)
        self.assertEqual(count(env, "W0605", t1, status="ok"), 1, diag(env))
        self.assertEqual(count(env, "W0605", t0, status="ok"), 2)
        self.assertEqual(env.sim.current_preset, 2)

    def test_duplicate_filter_cleared_by_another_ftb_target(self):
        """SPEC 5 SET_INPUT step 2: the duplicate filter is cleared whenever any other
        recall or FTB target is set, so SET_INPUT 1 -> OFF -> SET_INPUT 1 (all within
        2 s) re-sends the recall and the wall ends on the layout, un-blacked."""
        env = self.boot()
        self.map_slot(env, 1, 3)
        env.clear()

        t0 = env.now
        self.select(env, 1)
        env.advance(300)
        env.proxy("OFF")                          # Fade to Black: FTB target
        env.advance(300)
        self.select(env, 1)
        self.idle(env, 12000)
        self.assertEqual(count(env, "W0605", t0, status="ok"), 2, diag(env))
        self.assertEqual(env.sim.current_preset, 2)
        self.assertFalse(env.sim.ftb, diag(env))

    def test_duplicate_filter_cleared_by_another_recall(self):
        """SPEC 5 SET_INPUT step 2: a programming recall in between also clears the
        duplicate filter."""
        env = self.boot()
        self.map_slot(env, 1, 3)
        env.clear()

        t0 = env.now
        self.select(env, 1)
        env.advance(300)
        env.execute("Recall Preset Number", {"Number": "6"})
        env.advance(300)
        self.select(env, 1)
        self.idle(env, 12000)
        self.assertEqual(env.sim.current_preset, 2, diag(env))
        self.assertGreaterEqual(count(env, "W0605", t0, status="ok"), 2)

    def test_none_mapping_unblacks_only(self):
        """SPEC 5 SET_INPUT step 3: a "(none)" slot sets target{black=false} only (no
        W0605), and INPUT_CHANGED is sent right away (not after an ack)."""
        env = self.boot()
        self.map_slot(env, 1, 3)
        self.select(env, 1)
        self.idle(env)
        self.make_black(env)
        self.assertEqual(env.prop("Preset 2 Layout"), "(none)")
        env.clear()

        t0 = env.now
        self.select(env, 2)
        env.advance(1)                            # replies take 5 ms in the simulator
        self.assertEqual(inputs(env, t0), ["1002"], "INPUT_CHANGED not sent right away\n" + diag(env))
        self.idle(env)
        self.assertEqual(writes(env, t0), [("W0409", 1)], diag(env))
        self.assertEqual(env.sim.current_preset, 2)  # untouched
        self.assertFalse(env.sim.ftb)
        changed = notes(env, "INPUT_CHANGED", t0)
        unblack_ack = first_ok_t(env, "W0409", t0)
        self.assertLessEqual(changed[0].t, unblack_ack)

    def test_out_of_range_inputs_are_ignored(self):
        """SPEC 5 SET_INPUT step 1: n = INPUT % 1000; only 1..8 are valid, anything else
        is logged and ignored (no traffic, no notify, no error)."""
        env = self.boot()
        for slot in range(1, 9):
            self.map_slot(env, slot, 1)
        env.clear()
        for value in ("1009", "1000", "2010", "abc", ""):
            env.proxy("SET_INPUT", {"INPUT": value})
            env.advance(50)
        self.idle(env, 3000)
        self.assertNoWrites(env)
        self.assertEqual(inputs(env), [])
        env.assert_clean()

    def test_unknown_proxy_commands_are_ignored(self):
        """SPEC 5 proxy commands: everything else is logged at debug level and ignored."""
        env = self.boot()
        self.map_slot(env, 1, 3)
        env.clear()
        for cmd in ("PULSE_VOL_UP", "MUTE_TOGGLE", "MENU", "CLOSED_CAPTIONED", "NUMBER_0",
                    "NUMBER_9", "PROGRAM_E", "SET_CHANNEL"):
            env.proxy(cmd, {"CHANNEL": "5"})
            env.advance(50)
        self.idle(env, 3000)
        self.assertNoWrites(env)
        self.assertEqual(env.notifies(), [])
        env.assert_clean()


# --------------------------------------------------------------------------- #
# Remote keys: toggle, numbers, passthrough, favorites, program keys
# --------------------------------------------------------------------------- #

class TestRemoteKeys(E2ECase):

    def boot_mapped(self) -> Env:
        """Slots 1 -> preset 1, 3 -> preset 3, 4 -> preset 4 (slot 2 stays (none))."""
        env = self.boot()
        self.map_slot(env, 1, 1)
        self.map_slot(env, 3, 3)
        self.map_slot(env, 4, 4)
        self.select(env, 1)
        self.idle(env)
        env.clear()
        return env

    def test_input_toggle_steps_mapped_slots_from_last_requested(self):
        """SPEC 5 INPUT_TOGGLE / PULSE_INPUT / TV_VIDEO: next mapped slot, starting from
        the last *requested* slot (so two quick presses move two slots), wrapping."""
        env = self.boot_mapped()
        env.proxy("INPUT_TOGGLE")                 # 1 -> 3 (slot 2 is (none))
        env.advance(10)
        env.proxy("INPUT_TOGGLE")                 # 3 -> 4 (from the requested slot)
        self.idle(env, 9000)
        self.assertEqual(env.sim.current_preset, 3, diag(env))
        self.assertEqual(inputs(env)[-1:], ["1004"])

        env.proxy("PULSE_INPUT")                  # 4 -> wraps to 1
        self.idle(env)
        self.assertEqual(env.sim.current_preset, 0, diag(env))
        self.assertEqual(inputs(env)[-1:], ["1001"])

        env.proxy("TV_VIDEO")                     # 1 -> 3
        self.idle(env)
        self.assertEqual(env.sim.current_preset, 2, diag(env))
        self.assertEqual(inputs(env)[-1:], ["1003"])

    def test_number_keys_select_a_slot(self):
        """SPEC 5 NUMBER_1..NUMBER_8: select that slot immediately (no digit buffer)."""
        env = self.boot_mapped()
        t0 = env.now
        env.proxy("NUMBER_3")
        self.idle(env)
        self.assertEqual(env.sim.current_preset, 2, diag(env))
        self.assertEqual(inputs(env, t0), ["1003"])
        self.assertEqual([w for w in writes(env, t0) if w[0] == "W0605"], [("W0605", 2)])

    def test_passthrough_dispatches_the_inner_command(self):
        """SPEC 5 PASSTHROUGH: tParams.PASSTHROUGH_COMMAND is dispatched again."""
        env = self.boot_mapped()
        env.proxy("PASSTHROUGH", {"PASSTHROUGH_COMMAND": "NUMBER_4"})
        self.idle(env)
        self.assertEqual(env.sim.current_preset, 3, diag(env))
        self.assertEqual(inputs(env)[-1:], ["1004"])

    def test_favorites_channel_up_down_with_rate_limit(self):
        """SPEC 5 PULSE_CH_UP/PULSE_CHANNEL_UP/PRESET_UP (+DOWN): next/previous Favorite
        when Favorites is set; rate-limited to 1 step per 250 ms."""
        env = self.boot()
        self.map_slot(env, 1, 2)
        self.select(env, 1)                       # current preset 2: not a favorite
        self.idle(env)
        env.set_property("Favorites", "3,6,8")
        env.clear()

        t0 = env.now
        env.proxy("PULSE_CH_UP")                  # -> 3
        env.advance(50)
        env.proxy("PULSE_CH_UP")                  # inside 250 ms: ignored
        self.idle(env)
        self.assertEqual(env.sim.current_preset, 2, diag(env))
        self.assertNotIn(("W0605", 5), writes(env, t0, status=None), "rate limit not applied")

        env.proxy("PULSE_CHANNEL_UP")             # -> 6
        self.idle(env)
        self.assertEqual(env.sim.current_preset, 5, diag(env))

        env.proxy("PRESET_UP")                    # -> 8
        self.idle(env)
        self.assertEqual(env.sim.current_preset, 7, diag(env))

        env.proxy("PULSE_CH_DOWN")                # -> 6
        self.idle(env)
        self.assertEqual(env.sim.current_preset, 5, diag(env))

        env.proxy("PRESET_DOWN")                  # -> 3
        self.idle(env)
        self.assertEqual(env.sim.current_preset, 2, diag(env))
        self.assertFalse(env.sim.ftb)

    def test_channel_up_without_favorites_steps_mapped_slots(self):
        """SPEC 5 PULSE_CH_UP without Favorites: next mapped slot (rate-limited)."""
        env = self.boot_mapped()                  # slots 1,3,4 mapped; on slot 1
        env.proxy("PULSE_CH_UP")                  # -> slot 3
        self.idle(env)
        self.assertEqual(env.sim.current_preset, 2, diag(env))
        self.assertEqual(inputs(env)[-1:], ["1003"])
        env.proxy("PULSE_CH_UP")                  # -> slot 4
        self.idle(env)
        self.assertEqual(env.sim.current_preset, 3, diag(env))
        self.assertEqual(inputs(env)[-1:], ["1004"])
        env.proxy("PULSE_CH_DOWN")                # -> slot 3
        self.idle(env)
        self.assertEqual(env.sim.current_preset, 2, diag(env))

    def test_program_keys_recall_favorites_one_to_four(self):
        """SPEC 5 PROGRAM_A..D: Favorites 1-4 (recall by number, so they also lift the
        blackout with the default Programming Recall Clears Blackout = Yes)."""
        env = self.boot()
        env.set_property("Favorites", "3, 6,8")
        self.make_black(env)
        env.clear()

        t0 = env.now
        env.proxy("PROGRAM_B")                    # favorite 2 = preset 6
        self.idle(env)
        self.assertEqual(env.sim.current_preset, 5, diag(env))
        self.assertFalse(env.sim.ftb, diag(env))
        self.assertEqual(writes(env, t0), [("W0605", 5), ("W0409", 1)])

        env.proxy("PROGRAM_A")                    # favorite 1 = preset 3
        self.idle(env)
        self.assertEqual(env.sim.current_preset, 2, diag(env))

        t1 = env.now
        env.proxy("PROGRAM_D")                    # no 4th favorite: nothing
        self.idle(env, 3000)
        self.assertNoWrites(env, t1)
        env.assert_clean()

    def test_step_preset_command_uses_favorites(self):
        """SPEC 3.2 Step Preset (Next/Previous): steps through Favorites like CH up/down."""
        env = self.boot()
        env.set_property("Favorites", "2,4")
        env.execute("Recall Preset Number", {"Number": "2"})
        self.idle(env)
        env.execute("Step Preset", {"Direction": "Next"})
        self.idle(env)
        self.assertEqual(env.sim.current_preset, 3, diag(env))
        env.execute("Step Preset", {"Direction": "Previous"})
        self.idle(env)
        self.assertEqual(env.sim.current_preset, 1, diag(env))


# --------------------------------------------------------------------------- #
# Programming recalls
# --------------------------------------------------------------------------- #

class TestProgrammingRecall(E2ECase):

    def test_recall_preset_clears_blackout_by_default(self):
        """SPEC 3.2 Recall Preset + SPEC 5 recall by number: only the leading number of
        "<n> - <name>" is parsed; black=false with Programming Recall Clears Blackout =
        Yes (default), sent as W0605 then W0409 type 1."""
        env = self.boot()
        self.make_black(env)
        env.clear()
        t0 = env.now
        env.execute("Recall Preset", {"Preset": "3 - Apple TV Full"})
        self.idle(env)
        self.assertEqual(writes(env, t0), [("W0605", 2), ("W0409", 1)], diag(env))
        self.assertEqual(env.sim.current_preset, 2)
        self.assertFalse(env.sim.ftb)
        self.assertIn("Preset Recalled", env.events())

    def test_recall_preset_parses_only_the_leading_number(self):
        """SPEC 3.2 Recall Preset: the value's name part is ignored (survives renames)."""
        env = self.boot()
        env.execute("Recall Preset", {"Preset": "4 - Some Old Name"})
        self.idle(env)
        self.assertEqual(env.sim.current_preset, 3, diag(env))

    def test_recall_preset_without_clearing_blackout(self):
        """SPEC 5 recall by number: with Programming Recall Clears Blackout = No the
        recall leaves the wall black (no W0409 type 1)."""
        env = self.boot()
        env.set_property("Programming Recall Clears Blackout", "No")
        self.make_black(env)
        env.clear()
        t0 = env.now
        env.execute("Recall Preset", {"Preset": "2 - Quad View"})
        self.idle(env)
        self.assertEqual(writes(env, t0, status=None), [("W0605", 1)], diag(env))
        self.assertEqual(env.sim.current_preset, 1)
        self.assertTrue(env.sim.ftb)

    def test_stage_preset_never_unblacks(self):
        """SPEC 3.2 Stage Preset: recalls, never un-blacks (even with Clears Blackout =
        Yes)."""
        env = self.boot()
        self.assertEqual(env.prop("Programming Recall Clears Blackout"), "Yes")
        self.make_black(env)
        env.clear()
        t0 = env.now
        env.execute("Stage Preset", {"Preset": "6 - Signage"})
        self.idle(env)
        self.assertEqual(writes(env, t0, status=None), [("W0605", 5)], diag(env))
        self.assertEqual(env.sim.current_preset, 5)
        self.assertTrue(env.sim.ftb)

    def test_recall_preset_number(self):
        """SPEC 3.2 Recall Preset Number: 1-based number -> presetId number-1."""
        env = self.boot()
        t0 = env.now
        env.execute("Recall Preset Number", {"Number": "8"})
        self.idle(env)
        self.assertEqual([w for w in writes(env, t0) if w[0] == "W0605"], [("W0605", 7)], diag(env))
        self.assertEqual(env.sim.current_preset, 7)

    def test_input_changed_rule_for_recall_by_number(self):
        """SPEC 5 INPUT_CHANGED rule: report lastInput if its mapping is p; otherwise the
        lowest slot mapped to p; otherwise send no INPUT_CHANGED."""
        env = self.boot()
        self.map_slot(env, 1, 1)
        self.map_slot(env, 5, 3)
        self.map_slot(env, 2, 3)
        self.select(env, 1)                       # lastInput = 1 (preset 1)
        self.idle(env)
        env.clear()

        t0 = env.now
        env.execute("Recall Preset Number", {"Number": "3"})
        self.idle(env)
        self.assertEqual(inputs(env, t0), ["1002"], "lowest slot mapped to 3\n" + diag(env))

        self.select(env, 5)                       # lastInput = 5 (also preset 3)
        self.idle(env)
        t1 = env.now
        env.execute("Recall Preset", {"Preset": "3 - Apple TV Full"})
        self.idle(env)
        self.assertEqual(inputs(env, t1), ["1005"], "lastInput's mapping is p\n" + diag(env))

        t2 = env.now
        env.execute("Recall Preset Number", {"Number": "6"})  # not mapped anywhere
        self.idle(env)
        self.assertEqual(env.sim.current_preset, 5)
        self.assertEqual(inputs(env, t2), [], diag(env))

    def test_recall_selects_room_source_when_enabled(self):
        """SPEC 5 recall by number: with Programming Recall Selects Room Source = Yes and
        a source bound to the reported slot, SendToDevice(room, "SELECT_VIDEO_DEVICE",
        {deviceid = source}); with No (default) nothing is sent to the room."""
        env = self.boot(bound={2: (501, "Apple TV")})
        self.map_slot(env, 2, 3)
        env.clear()

        env.execute("Recall Preset Number", {"Number": "3"})
        self.idle(env)
        self.assertEqual([d for d in env.to_device() if d.cmd == "SELECT_VIDEO_DEVICE"], [])

        env.set_property("Programming Recall Selects Room Source", "Yes")
        env.execute("Recall Preset Number", {"Number": "3"})
        self.idle(env)
        sel = [d for d in env.to_device() if d.cmd == "SELECT_VIDEO_DEVICE"]
        self.assertEqual(len(sel), 1, diag(env))
        self.assertEqual(sel[0].device, 200)
        self.assertEqual(str(sel[0].params.get("deviceid")), "501")

        env.clear()
        env.execute("Recall Preset Number", {"Number": "6"})  # no slot mapped to 6
        self.idle(env)
        self.assertEqual([d for d in env.to_device() if d.cmd == "SELECT_VIDEO_DEVICE"], [])

    def test_get_command_param_list(self):
        """SPEC 3.2: GetCommandParamList("Recall Preset"|"Stage Preset", "Preset") returns
        the "<n> - <name>" entries of the discovered presets, in number order."""
        env = self.boot()
        self.assertEqual(env.param_list("Recall Preset", "Preset"), DEFAULT_ITEMS)
        self.assertEqual(env.param_list("Stage Preset", "Preset"), DEFAULT_ITEMS)
        self.assertEqual(env.param_list("Set Brightness", "Level"), [])
        env.assert_clean()


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
