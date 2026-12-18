"""End-to-end scenarios: capabilities, state readback, FTB polarity, brightness.

SPEC.md section 5 (probes, R0401 state poll and its trust check, FTB polarity,
brightness auto-disable) and the related commands of section 3.2. Shared helpers
live in tests/test_e2e_sources.py.
"""

from __future__ import annotations

import re
import unittest

from tests.harness import H2Sim
from tests.test_e2e_sources import (E2ECase, count, diag, h2_cmds, notes, writes)

FTB_EVENTS = ("Fade To Black On", "Fade To Black Off")


def ftb_events(env):
    return [e for e in env.events() if e in FTB_EVENTS]


class FeedbackCase(E2ECase):

    def next_r0401(self, env, timeout_ms=90000):
        """Advance until the next R0401 state poll has been answered and handled."""
        before = count(env, "R0401")
        self.wait(env, lambda: count(env, "R0401") > before, timeout_ms, 100, "the next R0401 poll")
        env.advance(500)


class TestCapabilities(FeedbackCase):

    def test_v2_probes_report_supported(self):
        """SPEC 5 probes: R0400, R0401 and R0118 run after the first online; "ok" means
        supported and Capabilities shows it. The Screen list uses R0400 names."""
        env = self.boot()
        caps = env.prop("Capabilities") or ""
        for code in ("R0400", "R0401", "R0118"):
            self.assertRegex(caps, r"(?i)%s:\s*yes" % code, caps)
        self.assertIn("1 - Main Wall", env.prop_list("Screen") or [])
        status = env.prop("Connection Status") or ""
        self.assertTrue(status.startswith("Online"), status)
        self.assertIn("192.168.1.50", status)

    def test_v107_unsupported_commands_and_control_still_works(self):
        """SPEC 5 probes: on V1.0.7 firmware R0400/R0401/R0118 answer Error and end up
        unsupported (an Error inside the 120 s reconnect window only means "retry later");
        Capabilities shows it, R0401 is no longer polled, the Screen list falls back to
        plain numbers and recall + fade to black keep working."""
        env = self.boot(sim=H2Sim(firmware="v107"))

        def all_no():
            caps = env.prop("Capabilities") or ""
            return all(re.search(r"(?i)%s:\s*no" % c, caps) for c in ("R0400", "R0401", "R0118"))
        self.wait(env, all_no, 300000, 500, "Capabilities to show R0400/R0401/R0118 unsupported")
        env.advance(5000)
        t0 = env.now
        env.advance(240000)
        self.assertEqual(count(env, "R0401", t0), 0, "R0401 polled although unsupported")
        screens = env.prop_list("Screen") or []
        self.assertIn("1", screens)
        self.assertIn("16", screens)
        self.assertFalse([s for s in screens if " - " in s], screens)

        self.map_slot(env, 1, 3)
        self.make_black(env)
        env.clear()
        t1 = env.now
        self.watch(env, 1)
        self.wait(env, lambda: notes(env, "ON", t1), 15000, 10, "the ON notify")
        self.assertEqual(writes(env, t1), [("W0605", 2), ("W0409", 1)], diag(env))
        self.assertEqual([n.params.get("INPUT") for n in notes(env, "INPUT_CHANGED", t1)], ["1001"])
        self.assertFalse(env.sim.ftb)

    def test_reprobe_action_runs_the_probes_again(self):
        """SPEC 5 probes: they run after the first online and on REPROBE."""
        env = self.boot()
        env.action("REPROBE")
        env.advance(15000)
        for code in ("R0400", "R0401", "R0118"):
            self.assertGreaterEqual(count(env, code), 1, code + "\n" + diag(env))
        self.assertNoWrites(env)

    def test_test_connection_action_talks_to_the_h2(self):
        """SPEC 3.3 TEST_CONNECTION: sends a request to the H2 (and only reads)."""
        env = self.boot()
        env.action("TEST_CONNECTION")
        env.advance(3000)
        self.assertTrue(h2_cmds(env, None, "R"), diag(env))
        self.assertNoWrites(env)
        self.assertTrue((env.prop("Connection Status") or "").startswith("Online"))


class TestFtbReadback(FeedbackCase):

    def test_trusted_readback_reports_external_changes(self):
        """SPEC 5 R0401 state poll: when FTB readback is trusted, an external FTB change
        updates FTB_ACTIVE, fires Fade To Black On/Off and (Fade to Black mode) notifies
        ON/OFF. Readback never writes to the H2."""
        env = self.boot()
        env.proxy("OFF")
        self.idle(env)
        self.next_r0401(env)                      # agrees with our own confirmed W0409
        env.clear()

        env.sim.ftb = False                       # someone un-blacked it in the web UI
        self.next_r0401(env)
        self.assertEqual(env.var("FTB_ACTIVE"), "0", diag(env))
        self.assertEqual(ftb_events(env), ["Fade To Black Off"])
        self.assertEqual(len(notes(env, "ON")), 1, diag(env))
        self.assertEqual(notes(env, "OFF"), [])
        wall = env.prop("Wall State") or ""
        self.assertTrue(wall.startswith("Picture"), wall)
        self.assertIn("confirmed", wall)

        env.clear()
        env.sim.ftb = True                        # and blacked it again
        self.next_r0401(env)
        self.assertEqual(env.var("FTB_ACTIVE"), "1", diag(env))
        self.assertEqual(ftb_events(env), ["Fade To Black On"])
        self.assertEqual(len(notes(env, "OFF")), 1, diag(env))
        self.assertEqual(notes(env, "ON"), [])
        self.assertNoWrites(env)

    def test_unchanged_readback_is_silent(self):
        """SPEC 5 R0401: a reading that matches the known state changes nothing."""
        env = self.boot()
        env.proxy("OFF")
        self.idle(env)
        env.clear()
        self.next_r0401(env)
        self.next_r0401(env)
        self.assertEqual(ftb_events(env), [])
        self.assertEqual(env.notifies(), [])
        self.assertEqual(env.var("FTB_ACTIVE"), "1")

    def test_two_disagreements_make_readback_untrusted(self):
        """SPEC 5 trust check: two disagreements with the driver's own confirmed W0409
        mark FTB readback as untrusted; afterwards readings no longer drive FTB_ACTIVE,
        the FTB events or ON/OFF notifies. (The simulated unit reports Ftb.enable with
        the opposite polarity while FTB Read Polarity stays Standard.)"""
        env = self.boot(sim=H2Sim(ftb_read_inverted=True))
        env.proxy("OFF")                          # own W0409 black ...
        self.idle(env)
        self.next_r0401(env)                      # ... read back as picture: disagreement 1
        env.proxy("ON")                           # stand-alone ON: dirty un-black ...
        self.idle(env)
        self.assertFalse(env.sim.ftb, diag(env))
        self.next_r0401(env)                      # ... read back as black: disagreement 2
        env.clear()

        self.next_r0401(env)
        self.next_r0401(env)
        self.assertEqual(ftb_events(env), [], diag(env))
        self.assertEqual(notes(env, "ON") + notes(env, "OFF"), [])
        self.assertEqual(env.var("FTB_ACTIVE"), "0", "untrusted readings must not be applied")
        self.assertTrue((env.prop("Wall State") or "").startswith("Picture"), env.prop("Wall State"))

    def test_read_polarity_inverted_matches_an_inverted_unit(self):
        """SPEC 5 FTB polarity (read): Inverted reads black when Ftb.enable == 1; with a
        unit that reports it that way the readback is trusted and external changes are
        reported."""
        env = self.boot(sim=H2Sim(ftb_read_inverted=True), props={"FTB Read Polarity": "Inverted"})
        env.proxy("OFF")
        self.idle(env)
        self.next_r0401(env)
        env.clear()
        env.sim.ftb = False
        self.next_r0401(env)
        self.assertEqual(env.var("FTB_ACTIVE"), "0", diag(env))
        self.assertEqual(ftb_events(env), ["Fade To Black Off"])
        self.assertEqual(len(notes(env, "ON")), 1)

    def test_r0401_flat_blackout_field_is_understood(self):
        """SPEC 4 parseScreenState: the flat "blackout" field is read like Ftb.enable."""
        env = self.boot(sim=H2Sim(r0401_flat=True))
        env.proxy("OFF")
        self.idle(env)
        self.next_r0401(env)
        env.clear()
        env.sim.ftb = False
        self.next_r0401(env)
        self.assertEqual(env.var("FTB_ACTIVE"), "0", diag(env))
        self.assertEqual(ftb_events(env), ["Fade To Black Off"])

    def test_write_polarity_inverted(self):
        """SPEC 5 FTB polarity (write): Standard sends black as type 0; Inverted sends black
        as type 1 and picture as type 0 (for OFF, Set Fade To Black and the SET_INPUT
        un-black alike)."""
        env = self.boot(props={"FTB Write Polarity": "Inverted"})
        self.map_slot(env, 1, 3)
        # The Standard-polarity simulator reads every inverted write back as the opposite
        # state; pause the state poll so readback cannot interfere with what is sent.
        env.action("PAUSE_POLLING")
        env.advance(3000)
        env.clear()
        t0 = env.now
        env.proxy("OFF")
        self.idle(env)
        env.execute("Set Fade To Black", {"State": "Picture"})
        self.idle(env)
        env.execute("Set Fade To Black", {"State": "Black"})
        self.idle(env)
        self.select(env, 1)
        self.idle(env)
        ftb = [w for w in writes(env, t0) if w[0] == "W0409"]
        self.assertEqual(ftb, [("W0409", 1), ("W0409", 0), ("W0409", 1), ("W0409", 0)], diag(env))


class TestFadeToBlackCommand(FeedbackCase):

    def test_set_fade_to_black_black_picture_toggle(self):
        """SPEC 3.2 Set Fade To Black (Black, Picture, Toggle): W0409 type 0 / 1 (Standard);
        FTB_ACTIVE, Wall State and the Fade To Black On/Off events follow the ack."""
        env = self.boot()
        t0 = env.now
        env.execute("Set Fade To Black", {"State": "Black"})
        self.idle(env)
        self.assertTrue(env.sim.ftb)
        self.assertEqual(env.var("FTB_ACTIVE"), "1")
        self.assertTrue((env.prop("Wall State") or "").startswith("Black"), env.prop("Wall State"))
        self.assertEqual(ftb_events(env), ["Fade To Black On"])

        env.execute("Set Fade To Black", {"State": "Toggle"})
        self.idle(env)
        self.assertFalse(env.sim.ftb)
        self.assertEqual(env.var("FTB_ACTIVE"), "0")
        self.assertEqual(ftb_events(env), ["Fade To Black On", "Fade To Black Off"])

        env.execute("Set Fade To Black", {"State": "Toggle"})
        self.idle(env)
        self.assertTrue(env.sim.ftb)
        env.execute("Set Fade To Black", {"State": "Picture"})
        self.idle(env)
        self.assertFalse(env.sim.ftb)
        self.assertEqual([w for w in writes(env, t0) if w[0] == "W0409"],
                         [("W0409", 0), ("W0409", 1), ("W0409", 0), ("W0409", 1)], diag(env))

    def test_identify_blinks_and_restores(self):
        """SPEC 3.3 IDENTIFY ("Identify Screen (FTB blink)"): the wall blinks to black and
        is restored to its previous state afterwards."""
        env = self.boot()
        t0 = env.now
        env.action("IDENTIFY")
        env.advance(30000)
        sent = writes(env, t0)
        self.assertIn(("W0409", 0), sent, diag(env))
        self.assertEqual(sent[-1], ("W0409", 1))
        self.assertFalse(env.sim.ftb)


class TestBrightness(FeedbackCase):

    def test_set_step_and_save_brightness(self):
        """SPEC 3.2 Set Brightness (0-100), Step Brightness (Up/Down, Amount) and Save
        Brightness: W0410 / W0417 with the level; BRIGHTNESS follows the ack; steps are
        clamped to 0-100."""
        env = self.boot()
        t0 = env.now
        env.execute("Set Brightness", {"Level": "40"})
        self.idle(env)
        self.assertEqual(env.sim.brightness, 40)
        self.assertEqual(env.var("BRIGHTNESS"), "40")

        env.execute("Step Brightness", {"Direction": "Up", "Amount": "15"})
        self.idle(env)
        self.assertEqual(env.sim.brightness, 55)
        env.execute("Step Brightness", {"Direction": "Down", "Amount": "50"})
        self.idle(env)
        self.assertEqual(env.sim.brightness, 5)
        env.execute("Step Brightness", {"Direction": "Down", "Amount": "50"})
        self.idle(env)
        self.assertEqual(env.sim.brightness, 0)
        self.assertEqual(env.var("BRIGHTNESS"), "0")
        env.execute("Step Brightness", {"Direction": "Up", "Amount": "30"})
        self.idle(env)
        env.execute("Save Brightness")
        self.idle(env)
        self.assertEqual(env.sim.state()["saved_brightness"], 30)
        self.assertEqual(writes(env, t0), [("W0410", 40), ("W0410", 55), ("W0410", 5), ("W0410", 0),
                                           ("W0410", 30), ("W0417", 30)], diag(env))

    def test_two_brightness_errors_disable_brightness(self):
        """SPEC 5 brightness auto-disable: two "error" acks on W0410 disable the brightness
        commands, which then report "Brightness not supported on this screen" instead of
        sending."""
        env = self.boot(sim=H2Sim(brightness_supported=False), props={"Debug Mode": "On"})
        env.advance(125000)
        env.clear()
        t0 = env.now
        env.execute("Set Brightness", {"Level": "50"})
        self.idle(env)
        self.assertIn("Command Failed", env.events())
        env.execute("Set Brightness", {"Level": "60"})
        self.idle(env)
        self.assertEqual(count(env, "W0410", t0), 2, diag(env))

        t1 = env.now
        env.execute("Set Brightness", {"Level": "70"})
        env.execute("Step Brightness", {"Direction": "Up", "Amount": "10"})
        env.execute("Save Brightness")
        self.idle(env)
        self.assertEqual(count(env, "W0410", t1) + count(env, "W0417", t1), 0, diag(env))
        reported = "\n".join([env.prop("Last Error") or "", env.var("LAST_ERROR") or ""]
                             + env.error_logs() + env.prints())
        self.assertIn("Brightness not supported on this screen", reported)

    def test_external_brightness_change_is_read_back(self):
        """SPEC 5 R0401 state poll: brightness readings update BRIGHTNESS."""
        env = self.boot()
        env.sim.brightness = 70
        self.next_r0401(env)
        self.assertEqual(env.var("BRIGHTNESS"), "70", diag(env))
        self.assertNoWrites(env)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
