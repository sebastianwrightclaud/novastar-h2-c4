"""End-to-end scenarios: an unreliable H2 and an unreliable network.

SPEC.md section 4 (queue: busy drops, retries, late-ack grace, Error acks) and
section 5 (heartbeat, online/offline, outage length, pending replay, Notification
Mode, UDP Transport). Shared helpers live in tests/test_e2e_sources.py.
"""

from __future__ import annotations

import unittest

from tests.harness import H2Sim
from tests.test_e2e_sources import (NO_REPLIES, E2ECase, count, diag, first_ok_t, h2_cmds, inputs,
                                    notes, writes)

LIVENESS = {"Poll Interval (s)": "10", "Notification Mode": "Confirmed"}


class TestQueueResilience(E2ECase):

    def test_busy_window_is_retried_until_success(self):
        """SPEC 4 queue + SPEC 7 sim: a command sent while the H2 is busy gets no reply; it
        times out and is retried after retryDelays, the retry succeeds, INPUT_CHANGED
        follows the eventual ack and nothing is reported as failed."""
        env = self.boot()
        self.map_slot(env, 1, 3)
        env.clear()
        env.sim.busy_until = env.now + 800        # e.g. someone just used the web UI
        t0 = env.now
        self.select(env, 1)
        self.wait(env, lambda: inputs(env, t0), 15000, 10, "INPUT_CHANGED after the retry")
        self.idle(env)

        attempts = [c for c in h2_cmds(env, t0, "W0605")]
        self.assertGreaterEqual(len(attempts), 2, diag(env))
        self.assertEqual(attempts[0].status, "busy")
        self.assertEqual(count(env, "W0605", t0, "ok"), 1)
        ok_t = [c.t for c in attempts if c.status == "ok"][0]
        self.assertGreaterEqual(ok_t - attempts[0].t, 1000, "retried before the Command Timeout")
        self.assertEqual(env.sim.current_preset, 2)
        self.assertFalse(env.sim.ftb)
        self.assertGreaterEqual(notes(env, "INPUT_CHANGED", t0)[0].t, first_ok_t(env, "W0605", t0))
        self.assertNotIn("Command Failed", env.events())

    def test_unblack_dropped_by_post_recall_busy_window_recovers(self):
        """SPEC 4 queue + SPEC 7 sim: the H2 stays busy 300 ms after a W0605; an un-black
        sent inside that window (default Post-Write Settle 100 ms) is retried and the
        wall still ends un-blacked, with ON notified after the eventual ack."""
        env = self.boot()
        self.map_slot(env, 1, 3)
        self.make_black(env)
        env.clear()
        t0 = env.now
        self.watch(env, 1)
        self.wait(env, lambda: notes(env, "ON", t0), 15000, 10, "the ON notify")
        self.assertFalse(env.sim.ftb, diag(env))
        self.assertEqual(writes(env, t0), [("W0605", 2), ("W0409", 1)])
        self.assertNotIn("Command Failed", env.events())

    def test_post_write_settle_avoids_the_busy_window(self):
        """SPEC 3.1/4: Post-Write Settle (ms) is the gap after an acked USER write before
        the next USER job; at 400 ms (> the 300 ms W0605 busy time) the un-black is
        accepted first time."""
        env = self.boot()
        env.set_property("Post-Write Settle (ms)", "400")
        self.map_slot(env, 1, 3)
        self.make_black(env)
        env.clear()
        t0 = env.now
        self.watch(env, 1)
        self.idle(env)
        self.assertEqual(writes(env, t0, status=None), [("W0605", 2), ("W0409", 1)], diag(env))
        acks = h2_cmds(env, t0, "W")
        self.assertGreaterEqual(acks[1].t - acks[0].t, 400)

    def test_late_ack_within_grace_is_accepted_without_retry(self):
        """SPEC 4 queue: a reply that arrives less than lateGraceMs (400) after the timeout,
        while the retry has not been sent, is accepted as late: no retry, success."""
        env = self.boot()
        self.map_slot(env, 1, 3)
        env.clear()
        env.sim.add_fault("W0605", "delay", delay_ms=1200)   # reply ~1205 ms (timeout 1000)
        t0 = env.now
        self.select(env, 1)
        self.idle(env, 8000)
        self.assertEqual(count(env, "W0605", t0), 1, "the late ack must cancel the retry\n" + diag(env))
        self.assertEqual(env.sim.current_preset, 2)
        changed = notes(env, "INPUT_CHANGED", t0)
        self.assertEqual([n.params.get("INPUT") for n in changed], ["1001"])
        self.assertGreaterEqual(changed[0].t, t0 + 1000)
        self.assertNotIn("Command Failed", env.events())

    def test_command_timeout_property_applies_at_runtime(self):
        """SPEC 3.1 Command Timeout (ms): a 1.5 s reply is in time once the timeout is
        2000 ms (one send, normal success)."""
        env = self.boot()
        env.set_property("Command Timeout (ms)", "2000")
        self.map_slot(env, 1, 3)
        env.clear()
        env.sim.add_fault("W0605", "delay", delay_ms=1500)
        t0 = env.now
        self.select(env, 1)
        self.idle(env, 8000)
        self.assertEqual(count(env, "W0605", t0), 1, diag(env))
        self.assertEqual(inputs(env, t0), ["1001"])

    def test_error_ack_fires_command_failed_and_no_input_changed(self):
        """SPEC 4 queue: an "Error" ack ends the job immediately with ok=false and no retry.
        SPEC 3.4/5: Command Failed fires, Last Error is set and no INPUT_CHANGED is sent
        for the failed recall."""
        env = self.boot()
        env.advance(125000)                       # well past any reconnect window
        self.map_slot(env, 1, 3)
        env.clear()
        env.sim.add_fault("W0605", "error")
        t0 = env.now
        self.select(env, 1)
        self.idle(env, 10000)
        self.assertEqual(count(env, "W0605", t0), 1, "an Error ack is not retried\n" + diag(env))
        self.assertIn("Command Failed", env.events())
        self.assertEqual(inputs(env, t0), [])
        self.assertNotIn("Preset Recalled", env.events())
        self.assertIsNone(env.sim.current_preset)
        self.assertNotEqual(env.prop("Last Error") or "", "")
        self.assertNotEqual(env.var("LAST_ERROR") or "", "")

    def test_retries_exhausted_reports_failure(self):
        """SPEC 4 queue: on timeout retry after retryDelays (1000, 1500 ms) until retries
        are exhausted. Command Retries = 2 means 3 attempts, then Command Failed; with
        Command Retries = 0 a single attempt."""
        for retries, attempts in (("2", 3), ("0", 1)):
            with self.subTest(retries=retries):
                env = self.boot(props={"Notification Mode": "Confirmed", "Command Retries": retries})
                self.map_slot(env, 1, 3)
                env.clear()
                env.sim.add_fault("W0605", "ignore", count=50)
                t0 = env.now
                self.select(env, 1)
                self.wait(env, lambda: "Command Failed" in env.events(), 20000, 10, "Command Failed")
                sends = [c.t for c in h2_cmds(env, t0, "W0605")]
                self.assertEqual(len(sends), attempts, diag(env))
                if attempts == 3:
                    self.assertGreaterEqual(sends[1] - sends[0], 1900)   # timeout + 1000
                    self.assertGreaterEqual(sends[2] - sends[1], 2400)   # timeout + 1500
                self.assertEqual(inputs(env, t0), [])


class TestLiveness(E2ECase):

    def test_offline_after_three_missed_heartbeats_and_online_after_two_datagrams(self):
        """SPEC 5 liveness: offline after 3 consecutive missed R0103 heartbeats, online
        after 2 consecutive datagrams. Each transition updates ONLINE, Connection Status
        and the 6001 binding status and fires Device Online / Device Offline once."""
        env = self.boot(props=LIVENESS, clear=False)
        self.assertEqual(env.events().count("Device Online"), 1, diag(env))
        self.assertNotIn("Device Offline", env.events())
        self.assertEqual(env.binding_status(6001), "online")
        self.assertTrue((env.prop("Connection Status") or "").startswith("Online"), diag(env))
        env.clear()

        env.sim.offline = True
        def missed():
            return count(env, "R0103", status="offline")
        self.wait(env, lambda: missed() >= 2, 60000, 50, "two missed heartbeats")
        env.advance(1500)                         # the 2nd heartbeat times out (+ late grace)
        self.assertEqual(env.var("ONLINE"), "1", "offline after only two misses\n" + diag(env))
        self.assertNotIn("Device Offline", env.events())
        self.wait(env, lambda: env.var("ONLINE") == "0", 60000, 10, "ONLINE = 0")
        self.assertEqual(missed(), 3, diag(env))
        self.assertEqual(env.events().count("Device Offline"), 1)
        self.assertEqual(env.binding_status(6001), "offline")
        self.assertTrue((env.prop("Connection Status") or "").startswith("Offline"), diag(env))
        self.assertRegex(env.prop("Setup Checklist") or "", r"(?i)offline")

        env.advance(20000)                        # still offline: no repeated event
        self.assertEqual(env.events().count("Device Offline"), 1)
        env.clear()
        env.sim.offline = False
        self.wait(env, lambda: len(env.rx_log) >= 1, 30000, 10, "the first reply")
        self.assertEqual(env.var("ONLINE"), "0", "online after a single datagram\n" + diag(env))
        self.wait(env, lambda: len(env.rx_log) >= 2, 30000, 10, "the second reply")
        self.assertEqual(env.var("ONLINE"), "1", diag(env))
        self.assertEqual(env.events().count("Device Online"), 1)
        self.assertNotIn("Device Offline", env.events())
        self.assertEqual(env.binding_status(6001), "online")
        self.assertTrue((env.prop("Connection Status") or "").startswith("Online"), diag(env))

    def test_error_replies_prove_the_h2_is_alive(self):
        """SPEC 5 heartbeat: any reply proves the H2 is alive, including "error"."""
        env = self.boot(props=LIVENESS)
        env.sim.set_reply("R0103", {"cmd": "R0103", "deviceId": 0, "ack": "Error"})
        env.advance(90000)
        self.assertEqual(env.var("ONLINE"), "1", diag(env))
        self.assertNotIn("Device Offline", env.events())

    def test_pending_target_replayed_when_h2_returns_within_lifetime(self):
        """SPEC 4 state + SPEC 5: in Confirmed mode a target that could not be applied while
        the H2 was offline is kept pending and replayed once when it comes back within
        Pending Command Lifetime (default 10 min); INPUT_CHANGED follows the real ack."""
        env = self.boot(props=LIVENESS)
        self.map_slot(env, 1, 3)
        env.clear()
        env.sim.offline = True
        self.wait(env, lambda: env.var("ONLINE") == "0", 90000, 50, "ONLINE = 0")

        t0 = env.now
        self.select(env, 1)
        env.advance(15000)
        self.assertIsNone(env.sim.current_preset)
        self.assertEqual(inputs(env, t0), [], "INPUT_CHANGED without an ack\n" + diag(env))

        env.sim.offline = False
        self.wait(env, lambda: env.var("ONLINE") == "1", 60000, 50, "ONLINE = 1")
        self.wait(env, lambda: env.sim.current_preset == 2 and not env.sim.ftb, 30000, 50,
                  "the pending recall and un-black to be replayed")
        self.wait(env, lambda: inputs(env, t0) == ["1001"], 10000, 50, "INPUT_CHANGED 1001")
        self.idle(env, 10000)
        self.assertEqual(count(env, "W0605", t0, "ok"), 1, "replayed more than once\n" + diag(env))

    def test_pending_target_dropped_after_lifetime(self):
        """SPEC 4 state: only targets younger than Pending Command Lifetime are replayed;
        an older one is dropped when the H2 returns."""
        props = dict(LIVENESS)
        props["Pending Command Lifetime (min)"] = "1"
        env = self.boot(props=props)
        self.map_slot(env, 1, 3)
        env.clear()
        env.sim.offline = True
        self.wait(env, lambda: env.var("ONLINE") == "0", 90000, 50, "ONLINE = 0")

        t0 = env.now
        self.select(env, 1)
        env.advance(90000)                        # > 1 min lifetime, < 3 min outage
        t1 = env.now
        env.sim.offline = False
        self.wait(env, lambda: env.var("ONLINE") == "1", 60000, 50, "ONLINE = 1")
        env.advance(30000)
        self.assertEqual(writes(env, t1, status=None), [], "expired target replayed\n" + diag(env))
        self.assertIsNone(env.sim.current_preset)
        self.assertEqual(inputs(env, t0), [])


class TestNotificationModes(E2ECase):

    def test_auto_switches_to_optimistic_without_replies_and_back(self):
        """SPEC 5 Notification Mode Auto: Confirmed, but after 20 consecutive sends with zero
        datagrams received it switches to Optimistic and shows "Sending - no replies (check
        UDP Transport)"; notifications then go out immediately and commands still reach
        the wall. The first datagram switches it back to Confirmed."""
        env = self.boot(sim=H2Sim(drop_replies=True), warm=False)
        self.assertEqual(env.prop("Notification Mode"), "Auto")
        self.wait(env, lambda: env.prop("Connection Status") == NO_REPLIES, 600000, 250,
                  "the no-replies status")
        self.assertGreaterEqual(len(env.tx()), 20)
        self.assertEqual(env.rx_log, [])

        self.map_slot(env, 1, 3)                  # numeric fallback list: "3"
        env.clear()
        t0 = env.now
        self.select(env, 1)
        env.advance(20)
        self.assertEqual(inputs(env, t0), ["1001"], "Optimistic: notify immediately\n" + diag(env))
        self.idle(env, 4000)
        self.assertEqual(env.sim.current_preset, 2, "commands must still be sent\n" + diag(env))
        self.assertFalse(env.sim.ftb)

        env.sim.drop_replies = False
        self.wait(env, lambda: len(env.rx_log) >= 1, 60000, 10, "the first datagram")
        self.assertNotEqual(env.prop("Connection Status"), NO_REPLIES, diag(env))
        self.wait(env, lambda: env.var("ONLINE") == "1", 60000, 50, "ONLINE = 1")
        self.idle(env, 5000)
        self.map_slot(env, 2, 4)
        t1 = env.now
        self.select(env, 2)
        env.advance(2)
        self.assertEqual(inputs(env, t1), [], "Confirmed again: INPUT_CHANGED waits for the ack")
        self.wait(env, lambda: inputs(env, t1), 15000, 10, "INPUT_CHANGED 1002")
        self.assertGreaterEqual(notes(env, "INPUT_CHANGED", t1)[0].t, first_ok_t(env, "W0605", t1))

    def test_optimistic_mode_notifies_immediately_and_suppresses_offline_events(self):
        """SPEC 5 Notification Mode Optimistic: notify immediately (before any ack); the
        offline transition (events) is suppressed."""
        env = self.boot(props={"Poll Interval (s)": "10"})
        env.set_property("Notification Mode", "Optimistic")
        env.clear()
        t0 = env.now
        env.proxy("OFF")
        env.advance(1)                            # the ack takes 5 ms
        self.assertEqual(len(notes(env, "OFF", t0)), 1, diag(env))
        self.idle(env)
        self.assertTrue(env.sim.ftb)

        env.sim.offline = True
        env.advance(120000)
        self.assertNotIn("Device Offline", env.events(), diag(env))


class TestOutageLength(E2ECase):

    def _outage(self, env, offline_ms, during=None):
        """Take the H2 off the network until the driver reports offline, keep it away
        ``offline_ms`` longer, optionally change its state, bring it back and wait for
        ONLINE = 1. Returns the time it came back."""
        env.sim.offline = True
        self.wait(env, lambda: env.var("ONLINE") == "0", 90000, 50, "ONLINE = 0")
        env.advance(offline_ms)
        if during is not None:
            during(env.sim)
        env.sim.offline = False
        back = env.now
        self.wait(env, lambda: env.var("ONLINE") == "1", 60000, 50, "ONLINE = 1")
        return back

    def _selected(self, props):
        env = self.boot(props=props)
        self.map_slot(env, 1, 3)
        self.select(env, 1)
        self.idle(env)
        env.clear()
        return env

    def test_short_outage_does_not_reprobe_or_resend(self):
        """SPEC 5 outage length: under 3 min there is no re-probe and nothing is sent to
        the wall."""
        env = self._selected(LIVENESS)
        back = self._outage(env, 30000)
        env.advance(20000)
        self.assertEqual(count(env, "R0400", back), 0, diag(env))
        self.assertEqual(writes(env, back, status=None), [])

    def test_long_outage_reprobes_and_marks_unknown(self):
        """SPEC 5 outage length: over 3 min -> re-probe, re-run R0600 and apply After H2
        Restart; Mark Unknown (default) sends nothing to the wall."""
        env = self._selected(LIVENESS)
        self.assertEqual(env.prop("After H2 Restart"), "Mark Unknown")
        back = self._outage(env, 200000, during=lambda sim: setattr(sim, "current_preset", 0))
        env.advance(40000)
        self.assertGreaterEqual(count(env, "R0400", back), 1, "no re-probe\n" + diag(env))
        self.assertGreaterEqual(count(env, "R0600", back), 1, "no preset re-read\n" + diag(env))
        self.assertEqual(writes(env, back, status=None), [], diag(env))
        self.assertEqual(env.var("CURRENT_PRESET_CONFIRMED"), "0")
        self.assertEqual(env.sim.current_preset, 0)

    def test_long_outage_with_reapply_resends_source_and_blackout(self):
        """SPEC 5 outage length + After H2 Restart = Re-apply: the last source and blackout
        state are re-sent (W0605 before W0409) after an outage over 3 min."""
        props = dict(LIVENESS)
        props["After H2 Restart"] = "Re-apply"
        env = self._selected(props)

        def restarted(sim):
            sim.current_preset = 0
            sim.ftb = True

        back = self._outage(env, 200000, during=restarted)
        env.advance(40000)
        sent = writes(env, back)
        self.assertIn(("W0605", 2), sent, diag(env))
        self.assertIn(("W0409", 1), sent, diag(env))
        self.assertLess(sent.index(("W0605", 2)), sent.index(("W0409", 1)))
        self.assertEqual(env.sim.current_preset, 2)
        self.assertFalse(env.sim.ftb)

    def test_socket_recycled_once_per_minute_while_offline(self):
        """SPEC 5: offline longer than 60 s -> t:recycle() once per minute."""
        env = self.boot(props=LIVENESS)
        env.sim.offline = True
        self.wait(env, lambda: env.var("ONLINE") == "0", 90000, 50, "ONLINE = 0")
        t_off = env.now
        env.advance(200000)
        recycles = [e for e in env.net_events if e.t >= t_off and e.op in ("NetDisconnect", "DestroyServer")]
        self.assertGreaterEqual(len(recycles), 2, diag(env))
        self.assertLessEqual(len(recycles), 4, diag(env))
        env.sim.offline = False
        self.wait(env, lambda: env.var("ONLINE") == "1", 60000, 50, "ONLINE = 1 after recycling")


class TestUdpTransport(E2ECase):

    def _round_trip(self, env):
        self.map_slot(env, 1, 3)
        env.clear()
        t0 = env.now
        self.select(env, 1)
        self.wait(env, lambda: inputs(env, t0), 10000, 10, "INPUT_CHANGED")
        self.idle(env, 3000)
        self.assertEqual(env.sim.current_preset, 2, diag(env))
        env.assert_clean()

    def test_every_udp_transport_mode_round_trips(self):
        """SPEC 4 transport: all four UDP Transport modes reach the H2 and receive its
        replies (Network Binding on 6001, dynamic connections on 6100, the UDP server
        socket on 6000)."""
        expected = {
            "Network Binding": ("SendToNetwork", 6001, None),
            "Dynamic - Ephemeral Port": ("SendToNetwork", 6100, None),
            "Dynamic - Source Port 6000": ("SendToNetwork", 6100, 6000),
            "Server Socket Port 6000": ("ServerSend", None, 6000),
        }
        for mode, (via, binding, src_port) in expected.items():
            with self.subTest(mode=mode):
                env = self.boot()
                if mode != env.prop("UDP Transport"):
                    env.set_property("UDP Transport", mode)
                    env.advance(6000)
                self._round_trip(env)
                tx = env.tx_log
                self.assertTrue(tx)
                self.assertEqual({r["via"] for r in tx}, {via}, tx[-3:])
                if binding is not None:
                    self.assertEqual({r["binding"] for r in tx}, {binding})
                if src_port is not None:
                    self.assertEqual({r["src_port"] for r in tx}, {src_port})

    def test_h2_replying_to_port_6000_is_fixed_by_switching_transport(self):
        """SPEC 3.1 UDP Transport / PLAN 3.4: if the H2 replies to port 6000 instead of the
        source port, Network Binding hears nothing; switching to a port-6000 mode
        restores replies without a driver change."""
        for mode in ("Dynamic - Source Port 6000", "Server Socket Port 6000"):
            with self.subTest(mode=mode):
                env = self.boot(sim=H2Sim(reply_to_source=False), warm=False)
                env.advance(15000)
                self.assertEqual(env.rx_log, [])
                self.assertNotEqual(env.var("ONLINE"), "1")
                env.set_property("UDP Transport", mode)
                self.warm_up(env)
                self._round_trip(env)


class TestMaintenance(E2ECase):

    def test_pause_and_resume_polling(self):
        """SPEC 3.3 actions + SPEC 4 queue (pause is POLL only): PAUSE_POLLING stops the
        background reads while user commands still work; RESUME_POLLING restarts them."""
        env = self.boot(props={"Poll Interval (s)": "10"})
        self.map_slot(env, 1, 3)
        env.action("PAUSE_POLLING")
        env.advance(3000)                         # a poll already in flight may finish
        env.clear()
        env.advance(10 * 60000)
        self.assertEqual(h2_cmds(env, None, "R"), [], diag(env))
        self.assertEqual(env.var("ONLINE"), "1", "pausing must not look like an outage")
        self.select(env, 1)
        self.idle(env)
        self.assertEqual(env.sim.current_preset, 2, diag(env))

        env.clear()
        env.action("RESUME_POLLING")
        env.advance(40000)
        self.assertGreaterEqual(count(env, "R0103"), 1, diag(env))

    def test_pause_polling_resumes_by_itself_after_two_hours(self):
        """SPEC 3.3 PAUSE_POLLING: "Pause Polling (2 h)" resumes on its own."""
        env = self.boot(props={"Poll Interval (s)": "10"})
        env.action("PAUSE_POLLING")
        env.advance(3000)
        env.clear()
        env.advance(110 * 60000)
        self.assertEqual(count(env, "R0103"), 0, diag(env))
        env.advance(12 * 60000)
        self.assertGreaterEqual(count(env, "R0103"), 1, diag(env))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
