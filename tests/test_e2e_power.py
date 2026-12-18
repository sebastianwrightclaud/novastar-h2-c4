"""End-to-end scenarios: Room Off / ON, Power Off Behavior and startup rules.

SPEC.md section 5 (ON, OFF, the 300 ms ON hold, Power Off Behavior, Power On
Preset) and section 2 (OnDriverLateInit sends no state-changing command and no
ON/OFF notify unless Announce Power at Startup = Yes). Shared helpers live in
tests/test_e2e_sources.py.
"""

from __future__ import annotations

import unittest

from tests.harness import H2Sim
from tests.test_e2e_sources import (E2ECase, diag, first_ok_t, inputs, notes, writes)


class TestPowerOff(E2ECase):

    def test_off_fade_to_black_sends_black_and_notifies_after_ack(self):
        """SPEC 5 OFF, Fade to Black (default): target{black=true}, dirty -> W0409 type 0
        (Standard write polarity); OFF is notified after the ack."""
        env = self.boot()
        self.assertEqual(env.prop("Power Off Behavior"), "Fade to Black")
        t0 = env.now
        env.proxy("OFF")
        env.advance(2)
        self.assertEqual(notes(env, "OFF", t0), [], "OFF notified before the ack")
        self.wait(env, lambda: notes(env, "OFF", t0), 10000, 10, "the OFF notify")
        self.idle(env, 3000)

        self.assertEqual(writes(env, t0), [("W0409", 0)], diag(env))
        self.assertTrue(env.sim.ftb)
        off = notes(env, "OFF", t0)
        self.assertEqual(len(off), 1)
        self.assertGreaterEqual(off[0].t, first_ok_t(env, "W0409", t0))
        self.assertEqual(notes(env, "ON", t0), [])
        self.assertEqual(env.var("FTB_ACTIVE"), "1")
        self.assertTrue((env.prop("Wall State") or "").startswith("Black"), env.prop("Wall State"))

    def test_off_is_resent_even_when_already_black(self):
        """SPEC 5 OFF / PLAN 3.3: the OFF target is dirty, so a second OFF re-sends the
        black (self-heal for a wall changed outside Control4)."""
        env = self.boot()
        t0 = env.now
        env.proxy("OFF")
        self.idle(env)
        env.proxy("OFF")
        self.idle(env)
        self.assertEqual(writes(env, t0), [("W0409", 0), ("W0409", 0)], diag(env))

    def test_every_off_is_notified_after_its_ack(self):
        """SPEC 5 OFF, Fade to Black: "Notify OFF after the ack" holds for every OFF, also
        when the wall was already black (the second OFF is re-sent and acked too)."""
        env = self.boot()
        t0 = env.now
        env.proxy("OFF")
        self.idle(env)
        t1 = env.now
        env.proxy("OFF")
        self.idle(env)
        self.assertEqual(len(notes(env, "OFF", t0)), 2, "second OFF acked but not notified\n" + diag(env))
        self.assertGreaterEqual(notes(env, "OFF", t1)[0].t, first_ok_t(env, "W0409", t1))

    def test_off_recall_preset_mode(self):
        """SPEC 5 OFF, Recall Preset: recall Power Off Preset (dirty), no fade to black;
        OFF is notified after the W0605 ack."""
        env = self.boot()
        env.set_property("Power Off Behavior", "Recall Preset")
        self.set_preset_prop(env, "Power Off Preset", 6)
        self.map_slot(env, 1, 3)
        self.select(env, 1)
        self.idle(env)
        env.clear()

        t0 = env.now
        env.proxy("OFF")
        self.wait(env, lambda: notes(env, "OFF", t0), 10000, 10, "the OFF notify")
        self.idle(env, 3000)
        self.assertEqual(writes(env, t0, status=None), [("W0605", 5)], diag(env))
        self.assertEqual(env.sim.current_preset, 5)
        self.assertFalse(env.sim.ftb)
        off = notes(env, "OFF", t0)
        self.assertEqual(len(off), 1)
        self.assertGreaterEqual(off[0].t, first_ok_t(env, "W0605", t0))

    def test_do_nothing_mode_reports_only(self):
        """SPEC 5 OFF/ON, Do Nothing: no traffic at all; OFF is notified immediately and
        ON is notified without waiting for any ack (at most the 300 ms ON hold)."""
        env = self.boot()
        self.map_slot(env, 1, 3)
        env.set_property("Power Off Behavior", "Do Nothing")
        env.clear()

        t0 = env.now
        env.proxy("OFF")
        env.advance(1)
        off = notes(env, "OFF", t0)
        self.assertEqual(len(off), 1, diag(env))
        self.assertLessEqual(off[0].t, t0 + 1)
        self.idle(env, 4000)

        t1 = env.now
        env.proxy("ON")
        env.advance(400)
        on = notes(env, "ON", t1)
        self.assertEqual(len(on), 1, diag(env))
        self.assertLessEqual(on[0].t, t1 + 300)
        self.idle(env, 4000)
        self.assertNoWrites(env, t0)
        self.assertFalse(env.sim.ftb)

    def test_off_while_unblack_is_queued_ends_black(self):
        """SPEC 5 OFF: the OFF target wins over any earlier queued un-black (the reconciler
        emits only the latest target), so Watch selection followed quickly by Room Off
        leaves the wall black, and the stale un-black is never applied."""
        env = self.boot()
        self.map_slot(env, 1, 3)
        self.make_black(env)
        env.clear()

        t0 = env.now
        self.watch(env, 1)            # W0605 goes out now; the un-black waits behind it
        env.advance(40)               # the W0605 is acked, the un-black is still queued
        env.proxy("OFF")
        self.idle(env, 12000)

        self.assertTrue(env.sim.ftb, "wall must end black\n" + diag(env))
        self.assertEqual(env.sim.current_preset, 2)
        self.assertNotIn(("W0409", 1), writes(env, t0), diag(env))
        self.assertEqual(writes(env, t0)[-1], ("W0409", 0))
        self.assertEqual(notes(env, "ON", t0), [], "no un-black ack, so no ON notify")
        self.assertEqual(inputs(env, t0), ["1001"], "the recall itself was acked")

    def test_off_after_a_superseded_unblack_is_notified(self):
        """SPEC 5 OFF, Fade to Black: "Notify OFF after the ack". Watch selection (ON +
        SET_INPUT) followed quickly by Room Off: the black is re-sent (dirty) and acked,
        so OFF is notified after that ack even though the un-black never happened."""
        env = self.boot()
        self.map_slot(env, 1, 3)
        self.make_black(env)
        env.clear()

        t0 = env.now
        self.watch(env, 1)
        env.advance(40)
        env.proxy("OFF")
        self.idle(env, 12000)
        black_ack = first_ok_t(env, "W0409", t0)   # the only accepted W0409 is the black
        self.assertIsNotNone(black_ack, diag(env))
        off = notes(env, "OFF", t0)
        self.assertEqual(len(off), 1, "black acked but OFF not notified\n" + diag(env))
        self.assertGreaterEqual(off[0].t, black_ack)


class TestStandaloneOn(E2ECase):

    def _prepare(self, env, slot=1, number=3):
        self.map_slot(env, slot, number)
        self.select(env, slot)
        self.idle(env)
        self.make_black(env)
        env.clear()

    def _check_on(self, env, t0, expected):
        env.advance(299)
        self.assertEqual(writes(env, t0, status=None), [], "ON must be held 300 ms\n" + diag(env))
        self.wait(env, lambda: notes(env, "ON", t0), 15000, 10, "the ON notify")
        self.idle(env, 3000)
        self.assertEqual(writes(env, t0), expected, diag(env))
        on = notes(env, "ON", t0)
        self.assertEqual(len(on), 1, diag(env))
        self.assertGreaterEqual(on[0].t, first_ok_t(env, "W0409", t0), "ON before the un-black ack")
        self.assertFalse(env.sim.ftb)

    def test_standalone_on_rerecalls_last_input_then_unblacks(self):
        """SPEC 5 ON (stand-alone, Fade to Black): with Power On Preset = (last used),
        re-recall lastInput's mapping, then black=false (all dirty); ON after the
        un-black ack."""
        env = self.boot()
        self.assertEqual(env.prop("Power On Preset"), "(last used)")
        self._prepare(env, 1, 3)
        t0 = env.now
        env.proxy("ON")
        self._check_on(env, t0, [("W0605", 2), ("W0409", 1)])
        self.assertEqual(env.sim.current_preset, 2)

    def test_standalone_on_recalls_power_on_preset(self):
        """SPEC 5 ON (stand-alone): if Power On Preset is set, recall it (not lastInput's
        mapping), then un-black."""
        env = self.boot()
        self._prepare(env, 1, 3)
        self.set_preset_prop(env, "Power On Preset", 8)
        env.clear()
        t0 = env.now
        env.proxy("ON")
        self._check_on(env, t0, [("W0605", 7), ("W0409", 1)])
        self.assertEqual(env.sim.current_preset, 7)

    def test_standalone_on_without_last_input_only_unblacks(self):
        """SPEC 5 ON (stand-alone): with no Power On Preset and no lastInput there is
        nothing to recall; the wall is just un-blacked."""
        env = self.boot()
        self.make_black(env)
        env.clear()
        t0 = env.now
        env.proxy("ON")
        self._check_on(env, t0, [("W0409", 1)])

    def test_recall_preset_mode_on_restores_layout(self):
        """SPEC 5 ON in Recall Preset mode: Room Off loaded the Power Off Preset; a
        stand-alone ON re-recalls lastInput's mapping and un-blacks."""
        env = self.boot()
        env.set_property("Power Off Behavior", "Recall Preset")
        self.set_preset_prop(env, "Power Off Preset", 1)
        self.map_slot(env, 2, 4)
        self.select(env, 2)
        self.idle(env)
        env.proxy("OFF")
        self.idle(env)
        self.assertEqual(env.sim.current_preset, 0, diag(env))
        env.clear()

        t0 = env.now
        env.proxy("ON")
        self.wait(env, lambda: notes(env, "ON", t0), 15000, 10, "the ON notify")
        self.idle(env, 3000)
        self.assertEqual(env.sim.current_preset, 3, diag(env))
        self.assertFalse(env.sim.ftb)
        self.assertIn(("W0605", 3), writes(env, t0))


class TestStartupRules(E2ECase):

    def _black_on_slot_1(self, sim=None):
        env = self.boot(sim=sim)
        self.map_slot(env, 1, 3)
        self.select(env, 1)
        self.idle(env)
        self.make_black(env)
        return env

    def test_restart_sends_no_writes_and_no_power_notify(self):
        """SPEC 2 OnDriverLateInit: no state-changing command to the H2 and no ON/OFF
        notify when Announce Power at Startup = No (default)."""
        env = self._black_on_slot_1()
        self.assertEqual(env.prop("Announce Power at Startup"), "No")
        env2 = env.restart("DIT_STARTUP", gap_ms=60000)
        t0 = env2.now
        self.assertEqual(notes(env2, "ON") + notes(env2, "OFF"), [], "power notify at late init")
        self.warm_up(env2, clear=False)
        env2.advance(60000)
        self.assertEqual(writes(env2, t0, status=None), [], "H2 writes after a restart\n" + diag(env2))
        self.assertEqual(notes(env2, "ON"), [], diag(env2))
        self.assertTrue(env2.sim.ftb)
        env2.assert_clean()

    def test_restart_without_state_readback_is_silent(self):
        """SPEC 2 + 5: on V1.0.7 firmware (no R0401 readback) nothing at all is announced
        after a restart with Announce Power at Startup = No."""
        env = self._black_on_slot_1(sim=H2Sim(firmware="v107"))
        env2 = env.restart("DIT_STARTUP", gap_ms=5000)
        t0 = env2.now
        env2.advance(90000)
        self.assertEqual(notes(env2, "ON") + notes(env2, "OFF"), [], diag(env2))
        self.assertEqual(writes(env2, t0, status=None), [], diag(env2))

    def test_driver_update_sends_no_writes(self):
        """SPEC 2: a driver update (DIT_UPDATING) is a late init too: no writes."""
        env = self._black_on_slot_1()
        env2 = env.restart("DIT_UPDATING", gap_ms=1000)
        t0 = env2.now
        env2.advance(60000)
        self.assertEqual(writes(env2, t0, status=None), [], diag(env2))
        self.assertEqual(notes(env2, "ON"), [])

    def test_announce_power_at_startup_yes(self):
        """SPEC 2: with Announce Power at Startup = Yes the saved power state is announced
        after a restart (black wall -> OFF), still without any H2 write."""
        env = self._black_on_slot_1()
        env.set_property("Announce Power at Startup", "Yes")
        env2 = env.restart("DIT_STARTUP", gap_ms=1000)
        t0 = env2.now
        env2.advance(10000)
        self.assertGreaterEqual(len(notes(env2, "OFF")), 1, diag(env2))
        self.assertEqual(notes(env2, "ON"), [], diag(env2))
        self.assertEqual(writes(env2, t0, status=None), [])

    def test_announce_power_yes_picture_announces_on(self):
        """SPEC 2: Announce Power at Startup = Yes with the wall showing a picture -> ON."""
        env = self.boot()
        self.map_slot(env, 1, 3)
        self.watch(env, 1)
        self.idle(env)
        env.set_property("Announce Power at Startup", "Yes")
        env2 = env.restart("DIT_STARTUP", gap_ms=1000)
        env2.advance(10000)
        self.assertGreaterEqual(len(notes(env2, "ON")), 1, diag(env2))
        self.assertEqual(notes(env2, "OFF"), [], diag(env2))

    def test_restart_restores_state_and_last_input(self):
        """SPEC 2 OnDriverDestroyed persists the target and other state; LateInit loads it.
        The preset/FTB variables come back without traffic, and a later stand-alone ON
        re-recalls the persisted lastInput's mapping."""
        env = self._black_on_slot_1()
        env2 = env.restart("DIT_STARTUP", gap_ms=30000)
        self.assertEqual(env2.var("CURRENT_PRESET_NUMBER"), "3", diag(env2))
        self.assertEqual(env2.var("FTB_ACTIVE"), "1", diag(env2))
        self.warm_up(env2)
        t0 = env2.now
        env2.proxy("ON")
        self.wait(env2, lambda: notes(env2, "ON", t0), 15000, 10, "the ON notify")
        self.idle(env2, 3000)
        self.assertEqual(writes(env2, t0), [("W0605", 2), ("W0409", 1)], diag(env2))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
