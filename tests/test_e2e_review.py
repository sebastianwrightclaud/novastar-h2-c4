"""End-to-end regression tests for the independent review of the v1.0 driver.

Each test replays a reviewer scenario that went wrong before the fix (the finding is
named in the docstring), on both Lua runtimes, through the public harness surface
only. The last class covers SPEC section 5 rules that had no driver-level test
(companion R0600, probe strikes, brightness ignore window, 30-minute refresh, full
rediscovery after a long outage). Shared helpers live in tests/test_e2e_sources.py.
"""

from __future__ import annotations

import re
import unittest

from tests.harness import H2Sim
from tests.test_e2e_sources import (NO_REPLIES, E2ECase, count, diag, first_ok_t, h2_cmds, inputs,
                                    notes, writes)

FTB_EVENTS = ("Fade To Black On", "Fade To Black Off")
FAST_POLL = {"Poll Interval (s)": "10"}


def ftb_events(env):
    return [e for e in env.events() if e in FTB_EVENTS]


def power(env, since=None):
    """ON/OFF notifies to the TV proxy, in order."""
    return [n.cmd for n in env.notifies() if n.cmd in ("ON", "OFF") and (since is None or n.t >= since)]


class ReviewCase(E2ECase):

    def next_r0401(self, env, timeout_ms=90000):
        """Advance until the next R0401 has been answered and handled."""
        before = count(env, "R0401")
        self.wait(env, lambda: count(env, "R0401") > before, timeout_ms, 100, "the next R0401")
        env.advance(500)

    def online(self, env, timeout_ms=60000):
        self.wait(env, lambda: env.var("ONLINE") == "1", timeout_ms, 10, "ONLINE = 1")

    def offline(self, env, timeout_ms=200000):
        self.wait(env, lambda: env.var("ONLINE") == "0", timeout_ms, 50, "ONLINE = 0")


# --------------------------------------------------------------------------- #
# Finding: FTB trust check protected nothing until the 2nd disagreement
# --------------------------------------------------------------------------- #

class TestFtbTrust(ReviewCase):

    def test_unverified_startup_reading_is_not_adopted(self):
        """Review (protocol, high): with a unit whose Ftb.enable polarity is the opposite
        of the setting, the startup R0401 reading was adopted as "Black (confirmed)" and,
        after the first disagreement, the next poll was taken as an outside change: the
        TV proxy got OFF 51 s after the user turned the room on. Readings are now only
        adopted after one of them agreed with the driver's own acknowledged W0409."""
        env = self.boot(sim=H2Sim(ftb_read_inverted=True))
        self.assertEqual(env.prop("Wall State"), "Unknown", diag(env))
        self.assertEqual(env.var("FTB_ACTIVE"), "0")
        self.map_slot(env, 1, 3)
        t0 = env.now
        self.watch(env, 1)
        env.advance(180000)
        self.assertFalse(env.sim.ftb)
        self.assertEqual(power(env, t0), ["ON"], diag(env))
        self.assertNotIn("Fade To Black On", env.events())
        self.assertEqual(env.var("FTB_ACTIVE"), "0")

    def test_room_off_on_an_inverted_unit_is_reported_once(self):
        """Review (protocol, high): Room OFF on such a unit notified OFF, then a false ON
        51 s later, and "Fade To Black On" never fired. Now OFF only, and the event fires."""
        env = self.boot(sim=H2Sim(ftb_read_inverted=True))
        t0 = env.now
        env.proxy("OFF")
        env.advance(180000)
        self.assertTrue(env.sim.ftb)
        self.assertEqual(power(env, t0), ["OFF"], diag(env))
        self.assertEqual(ftb_events(env), ["Fade To Black On"])
        self.assertEqual(env.var("FTB_ACTIVE"), "1")
        self.assertTrue((env.prop("Wall State") or "").startswith("Black"), env.prop("Wall State"))

    def test_one_disagreement_suspends_outside_change_reports_until_a_check_agrees(self):
        """Review (protocol, high): after ANY disagreement no outside change is reported
        until a later verification agrees again; then reporting resumes."""
        env = self.boot()
        env.proxy("OFF")
        self.idle(env)                            # verification agrees: trusted
        env.proxy("ON")                           # stand-alone ON: our own un-black ...
        env.advance(320)
        self.assertFalse(env.sim.ftb, diag(env))
        env.sim.ftb = True                        # ... blacked from the web UI before the check
        self.next_r0401(env)                      # disagreement 1: suspect
        env.clear()
        self.next_r0401(env)
        self.next_r0401(env)
        self.assertEqual(ftb_events(env), [], diag(env))
        self.assertEqual(power(env), [])
        self.assertEqual(env.var("FTB_ACTIVE"), "0", "a suspect reading must not be applied")

        env.proxy("OFF")                          # own W0409 black, read back as black: trusted again
        self.idle(env)
        env.clear()
        env.sim.ftb = False
        self.next_r0401(env)
        self.assertEqual(ftb_events(env), ["Fade To Black Off"], diag(env))
        self.assertEqual(power(env), ["ON"])
        self.assertNoWrites(env)


# --------------------------------------------------------------------------- #
# Finding: post-write settle shorter than the H2 busy window
# --------------------------------------------------------------------------- #

class TestBusyWindow(ReviewCase):

    def test_recall_and_unblack_never_hit_the_busy_window(self):
        """Review (protocol, high): with the default Post-Write Settle (100 ms) the
        un-black after every W0605 landed in the simulated 300 ms busy window and only
        got through on the retry ~2 s later. The per-command busy hint now spaces them."""
        env = self.boot()
        self.map_slot(env, 1, 3)
        self.make_black(env)
        env.clear()
        t0 = env.now
        self.watch(env, 1)
        self.wait(env, lambda: notes(env, "ON", t0), 1000, 10, "the ON notify within 1 s")
        self.idle(env)
        self.assertEqual(h2_cmds(env, t0, status="busy"), [], diag(env))
        self.assertEqual(writes(env, t0), [("W0605", 2), ("W0409", 1)])

        t1 = env.now
        env.execute("Recall Preset Number", {"Number": "6"})   # Clears Blackout = Yes: W0409 too
        self.idle(env)
        self.assertEqual(h2_cmds(env, t1, status="busy"), [], diag(env))
        self.assertEqual(writes(env, t1), [("W0605", 5), ("W0409", 1)])

    def test_unblack_survives_a_longer_busy_window_with_zero_retries(self):
        """Review (protocol, high): with Command Retries = 0 an un-black ignored by a busy
        H2 was lost (Command Failed, wall black until the next heartbeat). A timeout right
        after an accepted write now gets one free re-send."""
        env = self.boot(sim=H2Sim(busy_ms={"W0605": 700}), props={"Command Retries": "0"})
        self.map_slot(env, 1, 3)
        self.make_black(env)
        env.clear()
        t0 = env.now
        self.watch(env, 1)
        self.wait(env, lambda: notes(env, "ON", t0), 5000, 10, "the ON notify")
        self.assertFalse(env.sim.ftb)
        self.assertEqual(count(env, "W0409", t0, "busy"), 1, diag(env))
        self.assertNotIn("Command Failed", env.events())


# --------------------------------------------------------------------------- #
# Findings: probe strikes while offline; R0401 probed on a wrong screen
# --------------------------------------------------------------------------- #

class TestProbes(ReviewCase):

    def test_probe_timeouts_while_the_h2_goes_away_are_not_strikes(self):
        """Review (protocol, medium): probes open when the H2 dropped off were all marked
        unsupported (and persisted) because D.online stays true for ~90 s. A timeout now
        only counts once another reply proves the H2 is answering."""
        env = self.boot(warm=False)
        self.online(env)                          # the probes were just queued
        env.sim.offline = True
        self.offline(env)
        caps = env.prop("Capabilities") or ""
        self.assertNotRegex(caps, r"R0401: no|R0118: no", caps)
        persisted = (env.persisted("driver") or {}).get("caps") or {}
        self.assertNotIn(False, list(persisted.values()), persisted)

        env.advance(60000)
        env.sim.offline = False
        self.online(env)

        def all_yes():
            c = env.prop("Capabilities") or ""
            return all(re.search(r"%s: yes" % k, c) for k in ("R0400", "R0401", "R0118"))
        self.wait(env, all_yes, 120000, 100, "all probes supported")
        t1 = env.now
        env.advance(130000)
        self.assertGreaterEqual(count(env, "R0401", t1), 2, "R0401 state polling must run\n" + diag(env))

    def test_r0401_error_on_a_missing_screen_is_not_unsupported(self):
        """Review (protocol, medium): R0401 was probed on the configured (wrong) Screen, so
        its Error was persisted as "R0401 not supported" and never re-probed. It is now
        probed on a screen the H2 has, and FTB readback works once Screen is fixed."""
        sim = H2Sim(screens={1: "Main Wall"}, presets={1: {0: "Full", 1: "Quad", 2: "Apple TV"}})
        env = self.boot(sim=sim, warm=False)
        env.advance(200000)
        self.assertNotIn("State R0401: no", env.prop("Capabilities") or "", diag(env))
        self.assertIn("Screen 1 not found on the H2", env.prop("Setup Checklist") or "")

        item = [i for i in env.prop_list("Screen") if i.startswith("2")][0]
        env.set_property("Screen", item)
        env.advance(120000)
        self.assertIn("State R0401: yes", env.prop("Capabilities") or "", diag(env))
        env.proxy("OFF")                          # own W0409 on the right screen: verified
        self.idle(env)
        env.clear()
        sim.state(1)["ftb"] = False               # un-blacked outside Control4
        self.next_r0401(env)
        self.assertEqual(env.var("FTB_ACTIVE"), "0", diag(env))
        self.assertEqual(ftb_events(env), ["Fade To Black Off"])
        self.assertTrue((env.prop("Wall State") or "").startswith("Picture"))


# --------------------------------------------------------------------------- #
# Findings: quick H2 reboots (no R0118 gate, no After H2 Restart)
# --------------------------------------------------------------------------- #

class TestQuickReboot(ReviewCase):

    def test_selection_during_a_quick_reboot_is_applied_once_ready(self):
        """Review (protocol, medium): after an H2 reboot shorter than 3 min the pending
        recall was replayed into the init ramp, got Error and was dropped. The driver now
        asks R0118 first and waits for the H2 to be ready."""
        for offline_ms in (45000, 75000):
            with self.subTest(offline_ms=offline_ms):
                env = self.boot()
                self.map_slot(env, 1, 3)
                self.map_slot(env, 2, 6)
                self.select(env, 1)
                env.advance(600000)               # online for 10 min
                env.clear()
                t0 = env.now
                env.sim.boot(offline_ms=offline_ms, ramp_ms=30000)
                env.advance(offline_ms - 5000)
                self.watch(env, 2)
                env.advance(240000)
                self.assertEqual(env.sim.current_preset, 5, diag(env))
                self.assertFalse(env.sim.ftb)
                self.assertEqual(inputs(env, t0), ["1002"])
                self.assertEqual(power(env, t0), ["ON"])
                early = [c.t for c in h2_cmds(env, t0, "W0605", "ok") if env.sim.init_rate(c.t) < 100]
                self.assertEqual(early, [], "W0605 sent into the init ramp\n" + diag(env))

    def test_quick_reboot_with_reapply_restores_the_black_wall(self):
        """Review (behaviour, medium): a reboot under 3 min was never seen as a restart,
        so After H2 Restart = Re-apply did nothing, the wall came back lit and the room
        was told ON. R0118 now detects it and the black is re-applied."""
        for offline_ms in (70000, 150000):
            with self.subTest(offline_ms=offline_ms):
                env = self.boot(props={"After H2 Restart": "Re-apply"})
                env.advance(60000)
                env.proxy("OFF")
                self.idle(env, 10000)
                env.clear()
                t0 = env.now
                env.sim.boot(offline_ms=offline_ms, ramp_ms=20000)   # comes back un-blacked
                env.advance(offline_ms + 300000)
                self.assertTrue(env.sim.ftb, diag(env))
                self.assertEqual(power(env, t0), [])
                self.assertNotIn("Fade To Black Off", env.events())
                self.assertEqual(env.var("FTB_ACTIVE"), "1")
                self.assertIn(("W0409", 0), writes(env, t0))

    def test_quick_reboot_with_mark_unknown_marks_the_state_unknown(self):
        """Review (behaviour, medium): the default After H2 Restart = Mark Unknown applies
        to a quick reboot too (R0118 < 100): the preset is no longer "confirmed" and
        nothing is sent to the wall."""
        env = self.boot()
        self.map_slot(env, 1, 3)
        self.select(env, 1)
        self.idle(env)
        self.assertEqual(env.var("CURRENT_PRESET_CONFIRMED"), "1")
        env.advance(60000)
        env.clear()
        t0 = env.now
        env.sim.boot(offline_ms=70000, ramp_ms=20000)
        env.advance(70000 + 300000)
        self.assertEqual(env.var("CURRENT_PRESET_CONFIRMED"), "0", diag(env))
        self.assertIn("(assumed)", env.prop("Current Preset") or "")
        self.assertNoWrites(env, t0)


# --------------------------------------------------------------------------- #
# Finding: salvage gave a cut-off read reply to a write
# --------------------------------------------------------------------------- #

class TestSalvage(ReviewCase):

    def test_truncated_late_r0600_does_not_confirm_a_write(self):
        """Review (protocol, low): a late, cut-off R0600 reply without cmd arrived while a
        W0605 was in flight and was matched to it, so a W0605 the busy H2 had ignored was
        reported as done. The fragment is now identified by its shape and is stray."""
        presets = {0: {i: "Layout number %02d with a long descriptive name" % i for i in range(40)}}
        sim = H2Sim(presets=presets)
        env = self.boot(sim=sim)
        self.map_slot(env, 1, 3)
        env.advance(5000)
        env.clear()
        sim.omit_cmd_in_reads = True
        sim.truncate_at = 1024
        sim.latency_ms = {"R0600": 1505, "*": 5}
        sim.busy_ms["R0600"] = 1600
        t0 = env.now
        env.action("REFRESH")
        env.run_until(lambda: any(c.cmd == "R0600" for c in h2_cmds(env, t0)), 5000, 1)
        tr = [c.t for c in h2_cmds(env, t0) if c.cmd == "R0600"][0]
        env.advance(2000 + 1400 - (env.now - tr) - 50)
        self.select(env, 1)                       # its W0605 goes out while the H2 is busy
        env.advance(12000)
        self.assertEqual(env.sim.current_preset, 2, diag(env))
        changed = notes(env, "INPUT_CHANGED", t0)
        self.assertEqual([n.params.get("INPUT") for n in changed], ["1001"])
        ok_t = first_ok_t(env, "W0605", t0)
        self.assertIsNotNone(ok_t)
        self.assertGreaterEqual(changed[0].t, ok_t, "INPUT_CHANGED before the real W0605 ack")


# --------------------------------------------------------------------------- #
# Findings: OnDriverDestroyed armed timers; OnDriverLateInit re-entry
# --------------------------------------------------------------------------- #

class TestLifecycle(ReviewCase):

    def test_destroy_with_jobs_queued_arms_nothing(self):
        """Review (control4 + behaviour, low): clearing the queue in OnDriverDestroyed ran
        the job callbacks after the timers were cancelled; a probe callback armed a new
        15 s timer and 38 SetTimer calls followed. Destroy now arms nothing."""
        for when in ("probes queued", "after REPROBE"):
            with self.subTest(when=when):
                env = self.boot(warm=(when == "after REPROBE"))
                if when == "probes queued":
                    self.online(env)
                else:
                    env.action("REPROBE")
                n = len(env.calls())
                env.destroy()
                during = [c.name for c in env.calls()[n:]]
                self.assertNotIn("SetTimer", during)
                self.assertNotIn("FireEvent", during)
                self.assertNotIn("UpdatePropertyList", during)
                self.assertEqual(env.active_timers(), 0)
                self.assertIn("driver", env.persisted())
                env.clear()
                env.advance(180000)
                self.assertEqual(env.calls("SetTimer"), [])
                self.assertEqual(env.sent(), [])

    def test_late_init_again_in_the_same_lua_state_keeps_the_heartbeat(self):
        """Review (behaviour, low): a second OnDriverLateInit kept the old heartbeat job
        (stuck "inflight"), so heartbeats stopped and an H2 outage was never noticed."""
        env = self.boot(warm=False)
        self.online(env)
        env.advance(30000)
        n0 = count(env, "R0103")
        env.run_until(lambda: count(env, "R0103") > n0, 60000, 1)   # a heartbeat is in flight
        env.call("OnDriverLateInit", "DIT_UPDATING")
        t0 = env.now
        env.advance(120000)
        self.assertGreaterEqual(count(env, "R0103", t0), 3, diag(env))
        self.assertEqual(env.var("ONLINE"), "1")
        env.sim.offline = True
        env.advance(300000)
        self.assertEqual(env.var("ONLINE"), "0", diag(env))
        self.assertIn("Device Offline", env.events())
        self.assertTrue((env.prop("Connection Status") or "").startswith("Offline"))
        env.assert_clean()


# --------------------------------------------------------------------------- #
# Finding: Auto mode went Optimistic when the H2 was simply off after a restart
# --------------------------------------------------------------------------- #

class TestAutoMode(ReviewCase):

    def test_director_restart_with_the_h2_off_stays_confirmed(self):
        """Review (behaviour, high): after a Director restart with the H2 powered off,
        Auto switched to Optimistic within ~100 s; the morning ON + SET_INPUT was then
        assumed, never re-sent, and the room was told OFF when the H2 came back. A reply
        path that has worked before is no longer doubted."""
        env = self.boot()
        self.map_slot(env, 1, 3)
        env.proxy("OFF")
        self.idle(env, 8000)
        env.sim.offline = True
        env.advance(300000)
        env = env.restart("DIT_STARTUP", gap_ms=1000)
        env.advance(300000)
        self.assertNotEqual(env.prop("Connection Status"), NO_REPLIES, diag(env))
        self.assertNotIn(NO_REPLIES, env.prop("Setup Checklist") or "")
        t0 = env.now
        self.watch(env, 1)
        env.advance(30000)
        self.assertEqual(inputs(env, t0), [], "Confirmed: nothing reported before the H2 answers")
        env.sim.offline = False
        env.advance(240000)
        self.assertEqual(env.sim.current_preset, 2, diag(env))
        self.assertFalse(env.sim.ftb)
        self.assertEqual(power(env, t0), ["ON"])
        self.assertEqual(inputs(env, t0), ["1001"])

    def test_commands_assumed_while_no_replies_are_resent_when_replies_start(self):
        """Review (behaviour, high): leaving auto-Optimistic re-sent nothing. Targets that
        were only assumed while no replies arrived are now re-sent once the H2 is ready."""
        env = self.boot(sim=H2Sim(offline=True), warm=False)
        self.wait(env, lambda: env.prop("Connection Status") == NO_REPLIES, 600000, 250, "no-replies status")
        self.map_slot(env, 1, 3)
        t0 = env.now
        self.select(env, 1)
        env.advance(20)
        self.assertEqual(inputs(env, t0), ["1001"], "Optimistic: reported at once")
        env.advance(10000)
        self.assertIsNone(env.sim.current_preset)
        env.sim.offline = False
        self.online(env)
        self.wait(env, lambda: env.sim.current_preset == 2 and not env.sim.ftb, 120000, 100,
                  "the assumed recall and un-black to be re-sent")
        self.assertEqual(set(inputs(env, t0)), {"1001"})
        self.assertNotIn("OFF", power(env, t0))


# --------------------------------------------------------------------------- #
# Finding: a "(none)" slot raced with an earlier recall
# --------------------------------------------------------------------------- #

class TestSelectionRace(ReviewCase):

    def _env(self, props=None):
        env = self.boot(props=props)
        self.map_slot(env, 3, None)
        self.map_slot(env, 4, 6)
        env.clear()
        return env

    def test_none_slot_after_a_pending_recall_wins(self):
        """Review (behaviour, medium): H2 offline, Preset 4 then Preset 3 = "(none)": the
        replayed W0605 for Preset 4 later reported INPUT_CHANGED 1004 and lastInput 4."""
        env = self._env(FAST_POLL)
        env.sim.offline = True
        self.offline(env, 90000)
        t0 = env.now
        self.select(env, 4)
        env.advance(3000)
        self.select(env, 3)
        env.advance(3000)
        env.sim.offline = False
        self.online(env)
        env.advance(30000)
        self.assertEqual(inputs(env, t0), ["1003"], diag(env))
        self.assertEqual(env.persisted("driver")["lastInput"], 3)

    def test_none_slot_after_a_retrying_recall_by_number_wins(self):
        """Review (behaviour, medium): Recall Preset Number 6 retrying on a busy H2, then
        Preset 3 = "(none)": the late recall ack reported INPUT_CHANGED 1004."""
        env = self._env()
        env.sim.add_fault("W0605", kind="ignore", count=2)
        t0 = env.now
        env.execute("Recall Preset Number", {"Number": "6"})
        env.advance(300)
        self.select(env, 3)
        env.advance(15000)
        self.assertEqual(inputs(env, t0), ["1003"], diag(env))
        self.assertEqual(env.persisted("driver")["lastInput"], 3)


# --------------------------------------------------------------------------- #
# Findings: Screen / Device ID changes
# --------------------------------------------------------------------------- #

class TestScreenChange(ReviewCase):

    def test_screen_change_drops_the_old_screens_brightness_verdict(self):
        """Review (behaviour, medium): two brightness Errors on a wrong Screen disabled
        brightness; after fixing Screen it stayed disabled (no W0410 sent)."""
        sim = H2Sim(screens={0: "Main", 1: "Lobby"})
        env = self.boot(sim=sim, props={"Screen": "3"}, warm=False)
        self.online(env, 30000)
        env.advance(90000)
        for level in ("40", "50"):
            env.execute("Set Brightness", {"Level": level})
            env.advance(8000)
        self.assertIn("Brightness: no", env.prop("Capabilities") or "", diag(env))
        env.set_property("Screen", "1 - Main")
        self.assertEqual(env.var("CURRENT_PRESET_CONFIRMED"), "0")
        self.assertEqual(env.prop("Wall State"), "Unknown")
        env.advance(20000)
        t0 = env.now
        env.execute("Set Brightness", {"Level": "60"})
        env.advance(8000)
        self.assertEqual([w for w in writes(env, t0) if w[0] == "W0410"], [("W0410", 60)], diag(env))
        self.assertEqual(sim.state(0)["brightness"], 60)
        self.assertNotIn("Brightness: no", env.prop("Capabilities") or "")

    def test_screen_change_while_offline_reads_presets_when_the_h2_returns(self):
        """Review (behaviour, low): Screen changed while offline + an outage under 3 min:
        the new screen's presets were not read for 30 min. Now read on return."""
        sim = H2Sim(screens={0: "Main", 1: "Lobby"}, presets={0: {0: "Full Wall"}, 1: {0: "Lobby A", 1: "Lobby B"}})
        env = self.boot(sim=sim, props=FAST_POLL)
        sim.offline = True
        self.offline(env, 90000)
        env.set_property("Screen", "2 - Lobby")
        env.advance(20000)
        sim.offline = False
        t0 = env.now
        self.online(env)
        env.advance(60000)
        sent = [c.obj for c in h2_cmds(env, t0, "R0600")]
        self.assertTrue(any(o.get("param1") == 1 for o in sent), diag(env))
        self.assertRegex(env.prop("Presets Discovered") or "", r"\(screen 2\)")
        self.assertIn("1 - Lobby A", env.prop_list("Preset 1 Layout") or [])

    def test_device_id_change_while_offline_reprobes_when_the_h2_returns(self):
        """Review (behaviour, low): a Device ID change while offline ran no probes or
        discovery after a short outage."""
        env = self.boot(props=FAST_POLL)
        env.sim.offline = True
        self.offline(env, 90000)
        env.set_property("Device ID", "3")
        env.sim.device_id = 3
        env.advance(20000)
        env.sim.offline = False
        t0 = env.now
        self.online(env)
        env.advance(60000)
        r0400 = [c.obj for c in h2_cmds(env, t0, "R0400")]
        self.assertTrue(r0400 and all(o.get("deviceid") == 3 for o in r0400), diag(env))
        self.assertGreaterEqual(len(r0400), 2, "probe and screen read")
        self.assertGreaterEqual(count(env, "R0600", t0), 1)


# --------------------------------------------------------------------------- #
# Finding (tests): SPEC 5 rules that had no driver-level test
# --------------------------------------------------------------------------- #

class TestSpecCoverage(ReviewCase):

    def test_round_preset_count_runs_the_companion_form_and_merges(self):
        """SPEC 5 discovery: a suspiciously round count (16) also runs the companion form
        (param2 = 1) and the results are merged."""
        presets = {0: {i: "Layout %02d" % i for i in range(40)}}
        env = self.boot(sim=H2Sim(presets=presets, plain_list_limit=16), clear=False)
        objs = [c.obj for c in h2_cmds(env, None, "R0600")]
        self.assertTrue(any(o.get("param2") == 1 for o in objs), objs)
        self.assertRegex(env.prop("Presets Discovered") or "", r"^40 presets \(screen 1\)")
        self.assertEqual(len(env.prop_list("Preset 1 Layout") or []), 41)   # "(none)" + 40

    def test_silent_probe_strikes_out_after_three_timeouts(self):
        """SPEC 5 probes: a timeout while other replies arrive is a strike; 3 strikes mean
        unsupported, and an unsupported R0401 is not polled."""
        sim = H2Sim()
        sim.set_reply("R0401", lambda obj, s, now: None)     # never answered
        env = self.boot(sim=sim, warm=False)
        self.wait(env, lambda: "State R0401: no" in (env.prop("Capabilities") or ""), 300000, 500,
                  "R0401 to strike out")
        caps = env.prop("Capabilities")
        self.assertIn("Screens R0400: yes", caps)
        self.assertIn("Init R0118: yes", caps)
        self.assertEqual(env.var("ONLINE"), "1")
        t1 = env.now
        env.advance(180000)
        self.assertEqual(count(env, "R0401", t1), 0)

    def test_brightness_reading_is_ignored_for_3_s_after_a_write(self):
        """SPEC 5: R0401 brightness readings are ignored for 3 s after a W0410."""
        env = self.boot()

        def r0401(obj, sim, now):                 # a unit that reports a stale brightness
            st = sim.state(0)
            return {"cmd": "R0401", "deviceId": 0, "ack": "Ok", "screenId": 0, "brightness": 100,
                    "Ftb": {"enable": 0 if st["ftb"] else 1}}
        env.sim.set_reply("R0401", r0401)
        t0 = env.now
        env.execute("Set Brightness", {"Level": "40"})
        env.execute("Set Fade To Black", {"State": "Black"})   # its ack triggers an R0401 read
        self.wait(env, lambda: count(env, "R0401", t0) >= 1, 6000, 10, "the R0401 after the writes")
        env.advance(200)
        w0410 = h2_cmds(env, t0, "W0410")[-1].t
        r0401_t = h2_cmds(env, t0, "R0401")[0].t
        self.assertLess(r0401_t - w0410, 3000)
        self.assertEqual(env.var("BRIGHTNESS"), "40", diag(env))
        self.next_r0401(env)                      # a minute later the reading counts
        self.assertEqual(env.var("BRIGHTNESS"), "100")

    def test_presets_are_refreshed_every_30_minutes(self):
        """SPEC 5 discovery: refresh every 30 min (POLL, read only)."""
        env = self.boot()
        t0 = env.now
        env.advance(29 * 60000)
        self.assertEqual(count(env, "R0600", t0), 0)
        env.advance(2 * 60000)
        self.assertGreaterEqual(count(env, "R0600", t0), 1, diag(env))
        self.assertNoWrites(env, t0)

    def test_outage_over_10_min_also_rereads_the_screen_list(self):
        """SPEC 5 outage length: over 3 min the probes run again (one R0400, the probe);
        over 10 min a full rediscovery also reads the screen list (a second R0400)."""
        for extra_ms, expected in ((200000, 1), (660000, 2)):
            with self.subTest(extra_ms=extra_ms):
                env = self.boot(props=FAST_POLL)
                env.sim.offline = True
                self.offline(env, 90000)
                env.advance(extra_ms)
                env.sim.offline = False
                t0 = env.now
                self.online(env)
                env.advance(90000)
                self.assertEqual(count(env, "R0400", t0), expected, diag(env))
                self.assertGreaterEqual(count(env, "R0600", t0), 1)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
