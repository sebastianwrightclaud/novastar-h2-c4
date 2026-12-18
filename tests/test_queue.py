"""Unit tests for src/lib/queue.lua (SPEC.md section 4, "queue.lua").

Every test runs on Lua 5.1 and LuaJIT 2.1 (RuntimeTestCase) on the shim's simulated
clock, so all timings below are exact milliseconds relative to the test start.

Defaults under test: timeoutMs 1000, retryDelays {1000, 1500, 2500}, lateGraceMs 400,
gapMs 100, settleMs 100, pollQuietMs 2000, maxDepth 20, retries 2 (USER) / 0 (POLL).
"""

from tests.harness import H2Sim, RuntimeTestCase, lua_to_py

# Shared Lua fixtures: a queue with a recording transport, and J(...) job factories
# whose onDone calls land in `done` as {tag, ok, reason, t, reply}.
PRELUDE = r"""
Q = require("lib.queue")
T0 = C4:GetTime()
sent, done, logs = {}, {}, {}
sendResult = true
function now() return C4:GetTime() - T0 end
function mkq(o)
  o = o or {}
  o.send = o.send or function(p)
    sent[#sent + 1] = { t = now(), cmd = string.match(p, '"cmd":"(%w+)"'), payload = p }
    return sendResult
  end
  o.timer = function(ms, fn) return C4:SetTimer(ms, fn) end
  o.now = function() return C4:GetTime() end
  o.log = function(level, fmt, ...) logs[#logs + 1] = level .. ": " .. string.format(fmt, ...) end
  q = Q.new(o)
  return q
end
function J(cmd, class, key, extra)
  local j = { cmd = cmd, class = class or "USER", key = key, screenId = 0,
              payload = string.format('[{"cmd":"%s","deviceId":0,"screenId":0}]', cmd) }
  for k, v in pairs(extra or {}) do j[k] = v end
  local tag = j.tag or cmd
  j.onDone = j.onDone or function(ok, reply, reason)
    done[#done + 1] = { tag = tag, ok = ok, reason = reason, t = now(), reply = reply }
  end
  return j
end
function R(t, raw) return q:onReply(t, raw) end
"""


class QueueCase(RuntimeTestCase):
    """Base: a LibEnv with the prelude loaded and a default queue."""

    def setUp(self):
        self.env = self.lib_env(sim=None, xml_path=None)
        self.env.execute(PRELUDE)
        self.mk()

    # -- helpers ------------------------------------------------------------- #

    def mk(self, opts=""):
        self.env.execute("mkq{%s}" % opts)

    def lua(self, code):
        return self.env.execute(code)

    def ev(self, expr):
        return self.env.eval(expr)

    def at(self, t):
        """Advance the clock to t ms after the test start."""
        now = self.ev("now()")
        self.assertGreaterEqual(t, now, "clock already at %s" % now)
        self.env.advance(t - now)

    def sent(self):
        return [(s["t"], s["cmd"]) for s in lua_to_py(self.ev("sent"), empty=list)]

    def sent_payloads(self):
        return [s["payload"] for s in lua_to_py(self.ev("sent"), empty=list)]

    def done(self):
        return [(d["tag"], d["ok"], d["reason"], d["t"]) for d in lua_to_py(self.ev("done"), empty=list)]

    def stats(self):
        return lua_to_py(self.ev("q:stats()"))

    def logs(self):
        return lua_to_py(self.ev("logs"), empty=list)


# --------------------------------------------------------------------------- #
# Ordering, one in flight, gaps
# --------------------------------------------------------------------------- #

class TestQueueBasics(QueueCase):

    def test_sends_immediately_and_acks(self):
        self.lua("A = q:enqueue(J('W0605'))")
        self.assertEqual(self.sent(), [(0, "W0605")])
        self.assertEqual(self.ev("A.state"), "inflight")
        self.assertEqual(self.ev("q:inflight().cmd"), "W0605")
        self.at(50)
        self.assertEqual(self.ev("R{cmd = 'W0605', ack = 'Ok'}"), "matched")
        self.assertEqual(self.done(), [("W0605", True, "ok", 50)])
        self.assertEqual(self.ev("A.state"), "done")
        self.assertEqual(self.ev("A.reason"), "ok")
        s = self.stats()
        self.assertEqual((s["sent"], s["acked"], s["depth"], s["busy"]), (1, 1, 0, False))
        self.assertEqual(self.env.active_timers(), 0)

    def test_reply_object_is_passed_to_on_done(self):
        self.lua("q:enqueue(J('R0118', 'USER', nil, {kind = 'read'}))")
        self.lua("R{cmd = 'R0118', ack = 'Ok', rate = 42}")
        self.assertEqual(lua_to_py(self.ev("done[1].reply")), {"cmd": "R0118", "ack": "Ok", "rate": 42})

    def test_exactly_one_job_in_flight(self):
        self.lua("""
            maxInFlight = 0
            local base = mkq{}
            q:enqueue(J('W0605', 'USER', nil, {tag = 'A'}))
            q:enqueue(J('W0409', 'USER', nil, {tag = 'B'}))
            q:enqueue(J('R0103', 'POLL', nil, {tag = 'C'}))
        """)
        self.assertEqual(self.sent(), [(0, "W0605")])
        self.assertEqual(self.stats()["depth"], 2)
        self.at(5000)                                   # nobody answers
        self.assertEqual(len(self.sent()), 3)           # only the A retries so far (0, 2000, 4500)
        self.assertEqual({c for _, c in self.sent()}, {"W0605"})

    def test_settle_after_user_write_ack_applies_to_next_user_job(self):
        self.mk("settleMs = 250, gapMs = 100")
        self.lua("""
            q:enqueue(J('W0605', 'USER', nil, {tag = 'A'}))
            q:enqueue(J('W0409', 'USER', nil, {tag = 'B'}))
            q:enqueue(J('R0401', 'USER', nil, {tag = 'C'}))
        """)
        self.at(40)
        self.lua("R{cmd = 'W0605', ack = 'Ok'}")
        self.at(289)
        self.assertEqual(len(self.sent()), 1)
        self.at(290)                                    # 40 + max(gap 100, settle 250)
        self.assertEqual(self.sent()[-1], (290, "W0409"))
        self.at(300)
        self.lua("R{cmd = 'W0409', ack = 'Ok'}")
        self.at(550)                                    # USER read after a USER write ack: settle too
        self.assertEqual(self.sent()[-1], (550, "R0401"))
        self.at(560)
        self.lua("R{cmd = 'R0401', ack = 'Ok', brightness = 50}")
        self.lua("q:enqueue(J('W0410', 'USER', nil, {tag = 'D'}))")
        self.at(659)
        self.assertEqual(len(self.sent()), 3)
        self.at(660)                                    # after a read: plain gap (100)
        self.assertEqual(self.sent()[-1], (660, "W0410"))

    def test_settle_also_after_an_error_ack(self):
        self.mk("settleMs = 300")
        self.lua("q:enqueue(J('W0605', 'USER', nil, {retries = 0})) q:enqueue(J('W0409'))")
        self.at(10)
        self.lua("R{cmd = 'W0605', ack = 'Error'}")
        self.at(309)
        self.assertEqual(len(self.sent()), 1)
        self.at(310)
        self.assertEqual(self.sent()[-1], (310, "W0409"))

    def test_no_settle_after_a_timeout(self):
        self.mk("settleMs = 300")
        self.lua("q:enqueue(J('W0605', 'USER', nil, {retries = 0})) q:enqueue(J('W0409'))")
        self.at(1499)                                   # timeout 1000 + late grace 400 + gap 100
        self.assertEqual(len(self.sent()), 1)
        self.at(1500)
        self.assertEqual(self.sent()[-1], (1500, "W0409"))

    def test_user_jobs_go_before_poll_jobs(self):
        self.lua("""
            q:enqueue(J('R0103', 'POLL', nil, {tag = 'P1'}))
            q:enqueue(J('R0103', 'POLL', nil, {tag = 'P2'}))
            q:enqueue(J('W0605', 'USER', nil, {tag = 'U1'}))
            q:enqueue(J('R0400', 'USER', nil, {tag = 'U2'}))
        """)
        self.at(20)
        self.lua("R{cmd = 'R0103', ack = 'Ok', isignal = 1}")
        self.at(150)
        self.lua("R{cmd = 'W0605', ack = 'Ok'}")
        self.at(260)
        self.lua("R{cmd = 'R0400', ack = 'Ok', screens = {}}")
        self.at(5000)
        # P1 at 0; U1 20+gap; U2 150+settle; P2 waits pollQuietMs after the W0605 ack (150+2000)
        self.assertEqual(self.sent(), [(0, "R0103"), (120, "W0605"), (250, "R0400"), (2150, "R0103")])

    def test_poll_quiet_period_restarts_with_each_write_ack(self):
        self.lua("q:enqueue(J('W0605'))")
        self.at(10)
        self.lua("R{cmd = 'W0605', ack = 'Ok'}")
        self.lua("q:enqueue(J('R0103', 'POLL', nil, {tag = 'P'}))")
        self.at(1000)
        self.lua("q:enqueue(J('W0409'))")               # USER jobs are not held by the quiet period
        self.assertEqual(self.sent()[-1], (1000, "W0409"))
        self.at(1010)
        self.lua("R{cmd = 'W0409', ack = 'Ok'}")
        self.at(3009)
        self.assertEqual([c for _, c in self.sent()], ["W0605", "W0409"])
        self.at(3010)
        self.assertEqual(self.sent()[-1], (3010, "R0103"))

    def test_poll_after_poll_only_waits_the_gap(self):
        self.lua("""
            q:enqueue(J('R0103', 'POLL', nil, {tag = 'P1'}))
            q:enqueue(J('R0401', 'POLL', nil, {tag = 'P2'}))
        """)
        self.at(30)
        self.lua("R{cmd = 'R0103', ack = 'Ok'}")
        self.at(130)
        self.assertEqual(self.sent(), [(0, "R0103"), (130, "R0401")])


# --------------------------------------------------------------------------- #
# Coalescing and overflow
# --------------------------------------------------------------------------- #

class TestQueueCoalescing(QueueCase):

    def test_same_key_replaces_pending_job_in_place(self):
        self.lua("""
            q:enqueue(J('R0103', 'USER', nil, {tag = 'A'}))
            B = q:enqueue(J('W0409', 'USER', 'ftb', {tag = 'B',
                payload = '[{"cmd":"W0409","deviceId":0,"screenId":0,"type":0}]'}))
            q:enqueue(J('W0605', 'USER', 'preset', {tag = 'C'}))
            D = q:enqueue(J('W0409', 'USER', 'ftb', {tag = 'D',
                payload = '[{"cmd":"W0409","deviceId":0,"screenId":0,"type":1}]'}))
        """)
        self.assertEqual(self.done(), [("B", False, "replaced", 0)])
        self.assertEqual(self.ev("B.state"), "done")
        self.assertEqual(self.ev("D.state"), "pending")
        self.assertEqual(self.stats()["replaced"], 1)
        self.assertEqual(self.stats()["depth"], 2)
        self.lua("R{cmd = 'R0103', ack = 'Ok'}")
        self.at(110)
        self.lua("R{cmd = 'W0409', ack = 'Ok'}")
        self.at(500)
        self.assertEqual([c for _, c in self.sent()], ["R0103", "W0409", "W0605"])  # D kept B's place
        self.assertIn('"type":1', self.sent_payloads()[1])

    def test_in_flight_job_is_never_replaced(self):
        self.lua("""
            q:enqueue(J('W0409', 'USER', 'ftb', {tag = 'A'}))
            q:enqueue(J('W0409', 'USER', 'ftb', {tag = 'B'}))
        """)
        self.assertEqual(self.done(), [])
        self.at(10)
        self.lua("R{cmd = 'W0409', ack = 'Ok'}")
        self.at(110)
        self.lua("R{cmd = 'W0409', ack = 'Ok'}")
        self.assertEqual(self.done(), [("A", True, "ok", 10), ("B", True, "ok", 110)])
        self.assertEqual(self.sent(), [(0, "W0409"), (110, "W0409")])

    def test_key_match_across_classes_moves_the_job_to_its_own_class(self):
        self.lua("""
            q:enqueue(J('R0103', 'POLL', nil, {tag = 'X'}))
            q:enqueue(J('R0401', 'POLL', 'state', {tag = 'P'}))
            q:enqueue(J('R0401', 'USER', 'state', {tag = 'U'}))
        """)
        self.assertEqual(self.done(), [("P", False, "replaced", 0)])
        s = self.stats()
        self.assertEqual((s["userDepth"], s["pollDepth"]), (1, 0))

    def test_overflow_drops_oldest_poll_then_refuses(self):
        self.mk("maxDepth = 3")
        self.lua("""
            q:enqueue(J('R0103', 'USER', nil, {tag = 'X'}))
            q:enqueue(J('R0103', 'POLL', nil, {tag = 'P1'}))
            q:enqueue(J('R0401', 'POLL', nil, {tag = 'P2'}))
            q:enqueue(J('W0605', 'USER', nil, {tag = 'U1'}))
        """)
        self.assertEqual(self.done(), [])
        self.lua("q:enqueue(J('W0409', 'USER', nil, {tag = 'U2'}))")
        self.assertEqual(self.done(), [("P1", False, "dropped", 0)])
        self.lua("q:enqueue(J('W0410', 'USER', nil, {tag = 'U3'}))")
        self.assertEqual(self.done()[-1], ("P2", False, "dropped", 0))
        self.lua("U4 = q:enqueue(J('W0417', 'USER', nil, {tag = 'U4'}))")
        self.assertEqual(self.done()[-1], ("U4", False, "dropped", 0))
        self.assertEqual(self.ev("U4.state"), "done")
        self.lua("q:enqueue(J('R0118', 'POLL', nil, {tag = 'P3'}))")
        self.assertEqual(self.done()[-1], ("P3", False, "dropped", 0))
        s = self.stats()
        self.assertEqual((s["depth"], s["dropped"]), (3, 4))
        self.assertTrue(any("queue full" in line for line in self.logs()))

    def test_new_poll_on_a_full_queue_drops_the_oldest_poll(self):
        self.mk("maxDepth = 2")
        self.lua("""
            q:enqueue(J('W0605', 'USER', nil, {tag = 'X'}))
            q:enqueue(J('R0103', 'POLL', nil, {tag = 'P1'}))
            q:enqueue(J('R0401', 'POLL', nil, {tag = 'P2'}))
            q:enqueue(J('R0118', 'POLL', nil, {tag = 'P3'}))
        """)
        self.assertEqual(self.done(), [("P1", False, "dropped", 0)])
        self.assertEqual(self.stats()["pollDepth"], 2)

    def test_coalescing_on_a_full_queue_does_not_drop_anything(self):
        self.mk("maxDepth = 2")
        self.lua("""
            q:enqueue(J('W0605', 'USER', nil, {tag = 'X'}))
            q:enqueue(J('W0409', 'USER', 'ftb', {tag = 'F1'}))
            q:enqueue(J('W0410', 'USER', 'brightness', {tag = 'B1'}))
            q:enqueue(J('W0409', 'USER', 'ftb', {tag = 'F2'}))
        """)
        self.assertEqual(self.done(), [("F1", False, "replaced", 0)])


# --------------------------------------------------------------------------- #
# Timeouts, retries, late acks
# --------------------------------------------------------------------------- #

class TestQueueTimeouts(QueueCase):

    def test_retry_schedule_then_timeout(self):
        self.lua("q:enqueue(J('W0605', 'USER', nil, {retries = 3}))")
        self.at(20000)
        # timeout 1000 + 1000 -> 2000; +1000 +1500 -> 4500; +1000 +2500 -> 8000; +1000 +grace 400
        self.assertEqual(self.sent(), [(0, "W0605"), (2000, "W0605"), (4500, "W0605"), (8000, "W0605")])
        self.assertEqual(self.done(), [("W0605", False, "timeout", 9400)])
        s = self.stats()
        self.assertEqual((s["sent"], s["retries"], s["timeouts"], s["acked"]), (4, 3, 4, 0))
        self.assertEqual(self.env.active_timers(), 0)

    def test_retries_beyond_the_delay_table_reuse_the_last_delay(self):
        self.mk("retryDelays = {300}")
        self.lua("q:enqueue(J('W0605', 'USER', nil, {retries = 2}))")
        self.at(10000)
        self.assertEqual([t for t, _ in self.sent()], [0, 1300, 2600])
        self.assertEqual(self.done(), [("W0605", False, "timeout", 4000)])

    def test_default_retries_user_two_poll_zero(self):
        self.lua("q:enqueue(J('W0605')) q:enqueue(J('R0103', 'POLL'))")
        self.at(20000)
        # The POLL only waits the gap: no write was ever acked, so there is no quiet period.
        self.assertEqual(self.sent(), [(0, "W0605"), (2000, "W0605"), (4500, "W0605"), (6000, "R0103")])
        self.assertEqual(self.done(), [("W0605", False, "timeout", 5900), ("R0103", False, "timeout", 7400)])

    def test_configured_default_retries(self):
        self.mk("retries = 0")
        self.lua("q:enqueue(J('W0605'))")
        self.at(5000)
        self.assertEqual(self.sent(), [(0, "W0605")])

    def test_job_timeout_override(self):
        self.lua("q:enqueue(J('R0600', 'USER', nil, {retries = 0, timeoutMs = 2500}))")
        self.at(2899)
        self.assertEqual(self.done(), [])
        self.at(2900)
        self.assertEqual(self.done(), [("R0600", False, "timeout", 2900)])

    def test_late_ack_within_grace_is_accepted_and_cancels_the_retry(self):
        self.lua("q:enqueue(J('W0605', 'USER', nil, {retries = 2}))")
        self.at(1399)
        self.assertEqual(self.ev("R{cmd = 'W0605', ack = 'Ok'}"), "late")
        self.assertEqual(self.done(), [("W0605", True, "ok", 1399)])
        self.at(10000)
        self.assertEqual(self.sent(), [(0, "W0605")])
        s = self.stats()
        self.assertEqual((s["late"], s["timeouts"], s["acked"], s["retries"]), (1, 1, 1, 0))

    def test_reply_after_the_grace_is_stray_and_the_retry_goes_out(self):
        self.lua("q:enqueue(J('W0605', 'USER', nil, {retries = 2}))")
        self.at(1400)
        self.assertEqual(self.ev("R{cmd = 'W0605', ack = 'Ok'}"), "stray")
        self.at(2000)
        self.assertEqual(self.sent(), [(0, "W0605"), (2000, "W0605")])
        self.at(2050)
        self.assertEqual(self.ev("R{cmd = 'W0605', ack = 'Ok'}"), "matched")
        self.assertEqual(self.done(), [("W0605", True, "ok", 2050)])

    def test_late_error_ack_ends_the_job_without_retry(self):
        self.lua("q:enqueue(J('W0605', 'USER', nil, {retries = 2}))")
        self.at(1100)
        self.assertEqual(self.ev("R{cmd = 'W0605', ack = 'Error'}"), "late")
        self.at(10000)
        self.assertEqual(self.done(), [("W0605", False, "error", 1100)])
        self.assertEqual(len(self.sent()), 1)

    def test_last_attempt_also_gets_the_late_grace(self):
        self.lua("q:enqueue(J('R0103', 'POLL')) q:enqueue(J('R0401', 'POLL'))")
        self.at(1200)
        self.assertEqual(self.ev("R{cmd = 'R0103', ack = 'Ok'}"), "late")
        self.assertEqual(self.done(), [("R0103", True, "ok", 1200)])
        self.at(3000)
        self.assertEqual(self.sent(), [(0, "R0103"), (1300, "R0401")])

    def test_zero_grace_reports_timeout_at_once(self):
        self.mk("lateGraceMs = 0")
        self.lua("q:enqueue(J('R0103', 'POLL'))")
        self.at(1000)
        self.assertEqual(self.done(), [("R0103", False, "timeout", 1000)])
        self.assertEqual(self.ev("R{cmd = 'R0103', ack = 'Ok'}"), "stray")

    def test_error_ack_ends_immediately_without_retry(self):
        self.lua("q:enqueue(J('W0605', 'USER', nil, {retries = 3}))")
        self.at(50)
        self.assertEqual(self.ev("R{cmd = 'W0605', ack = 'Error'}"), "matched")
        self.at(10000)
        self.assertEqual(self.done(), [("W0605", False, "error", 50)])
        self.assertEqual(len(self.sent()), 1)
        self.assertEqual(self.stats()["errors"], 1)

    def test_retry_gives_way_to_a_newer_job_with_the_same_key(self):
        self.lua("q:enqueue(J('W0409', 'USER', 'ftb', {tag = 'A', retries = 2}))")
        self.at(1500)                                   # A timed out at 1000, retry due at 2000
        self.lua("B = q:enqueue(J('W0409', 'USER', 'ftb', {tag = 'B'}))")
        self.assertEqual(self.ev("B.state"), "pending")  # A is in flight: not replaced in place
        self.at(2000)
        self.assertEqual(self.done(), [("A", False, "replaced", 2000)])
        self.at(2100)
        self.assertEqual(self.sent(), [(0, "W0409"), (2100, "W0409")])

    def test_late_ack_still_wins_over_a_newer_same_key_job(self):
        self.lua("q:enqueue(J('W0409', 'USER', 'ftb', {tag = 'A'}))")
        self.at(1100)
        self.lua("q:enqueue(J('W0409', 'USER', 'ftb', {tag = 'B'}))")
        self.at(1200)
        self.assertEqual(self.ev("R{cmd = 'W0409', ack = 'Ok'}"), "late")
        self.at(1300)
        self.assertEqual(self.done(), [("A", True, "ok", 1200)])
        self.assertEqual(self.sent()[-1], (1300, "W0409"))  # B after the settle

    def test_send_failure_behaves_like_a_lost_datagram(self):
        self.lua("sendResult = false q:enqueue(J('W0605', 'USER', nil, {retries = 1}))")
        self.at(5000)
        self.assertEqual([t for t, _ in self.sent()], [0, 2000])
        self.assertEqual(self.done(), [("W0605", False, "timeout", 3400)])
        self.assertEqual(self.stats()["sendFailures"], 2)

    def test_send_that_raises_is_contained(self):
        self.mk("send = function(p) error('socket gone') end")
        self.lua("q:enqueue(J('R0103', 'POLL'))")
        self.at(1400)
        self.assertEqual(self.done(), [("R0103", False, "timeout", 1400)])
        self.assertTrue(any("socket gone" in line for line in self.logs()))
        self.env.assert_clean()


# --------------------------------------------------------------------------- #
# Reply matching and evaluation
# --------------------------------------------------------------------------- #

class TestQueueReplies(QueueCase):

    def one(self, job, reply):
        """Enqueue one job, feed one reply, return (match result, done entry)."""
        self.lua("done = {} sent = {} mkq{}")
        self.lua("q:enqueue(%s)" % job)
        result = self.ev("R(%s)" % reply)
        d = self.done()
        return result, (d[0][1:3] if d else None)

    def test_ack_spellings(self):
        for ack in ("'Ok'", "' Ok'", "'OK'", "'ok '"):
            self.assertEqual(self.one("J('W0605')", "{cmd = 'W0605', ack = %s}" % ack),
                             ("matched", (True, "ok")), ack)
        for ack in ("'Error'", "' error'", "'fail'"):
            self.assertEqual(self.one("J('W0605')", "{cmd = 'W0605', ack = %s}" % ack),
                             ("matched", (False, "error")), ack)

    def test_injected_ack_reader_that_returns_nil_for_unknown_acks(self):
        # h2proto's P.ackOf only knows "ok"/"error"; an unknown ack must still not pass as ok.
        self.mk("ackOf = function(o) local a = string.lower(o.ack or '') if a == 'ok' or a == 'error' then return a end end")
        self.lua("q:enqueue(J('W0605'))")
        self.assertEqual(self.ev("R{cmd = 'W0605', ack = 'Busy'}"), "matched")
        self.assertEqual(self.done(), [("W0605", False, "error", 0)])

    def test_keys_that_were_not_normalised(self):
        self.assertEqual(self.one("J('W0605')", "{Cmd = ' w0605 ', [' Ack '] = ' Ok '}"),
                         ("matched", (True, "ok")))

    def test_read_reply_with_data_and_no_ack_is_ok(self):
        self.assertEqual(self.one("J('R0600')", "{cmd = 'R0600', deviceid = 0, presets = {}}"),
                         ("matched", (True, "ok")))

    def test_read_echo_without_ack_or_data_is_an_error(self):
        self.assertEqual(self.one("J('R0401')", "{cmd = 'R0401', deviceid = 0, param0 = 0, param1 = 0}"),
                         ("matched", (False, "error")))

    def test_write_echo_without_ack_counts_as_ok(self):
        self.assertEqual(self.one("J('W0605')", "{cmd = 'W0605', deviceid = 0}"),
                         ("matched", (True, "ok")))

    def test_kind_override(self):
        # A job marked read is judged as a read even though its cmd starts with W.
        self.assertEqual(self.one("J('W0120', 'USER', nil, {kind = 'read'})", "{cmd = 'W0120'}"),
                         ("matched", (False, "error")))

    def test_cmdless_reply_needs_shape_of(self):
        self.lua("q:enqueue(J('R0600'))")
        self.assertEqual(self.ev("R{deviceid = 0, ack = 'Ok', presets = {}}"), "stray")
        self.mk("shapeOf = function(o) if o.presets then return 'r0600' end end")
        self.lua("q:enqueue(J('R0600', 'USER', nil, {tag = 'second'}))")
        self.assertEqual(self.ev("R{deviceid = 0, ack = 'Ok', presets = {{name = 'A', presetid = 0}}}"), "matched")
        self.assertEqual(self.done()[-1][:3], ("second", True, "ok"))

    def test_cmdless_reply_with_the_wrong_shape_is_stray(self):
        self.mk("shapeOf = function(o) if o.screens then return 'R0400' end end")
        self.lua("q:enqueue(J('R0600'))")
        self.assertEqual(self.ev("R{deviceid = 0, ack = 'Ok', screens = {}}"), "stray")
        self.assertEqual(self.ev("R{deviceid = 0, ack = 'Ok', rate = 100}"), "stray")
        self.assertEqual(self.done(), [])

    def test_shape_of_errors_are_ignored(self):
        self.mk("shapeOf = function(o) error('bad shape') end")
        self.lua("q:enqueue(J('R0600'))")
        self.assertEqual(self.ev("R{presets = {}}"), "stray")
        self.assertEqual(self.ev("R{cmd = 'R0600', presets = {}}"), "matched")

    def test_explicit_cmd_beats_the_shape(self):
        self.mk("shapeOf = function(o) return 'R0600' end")
        self.lua("q:enqueue(J('R0600'))")
        self.assertEqual(self.ev("R{cmd = 'R0401', presets = {}}"), "stray")

    def test_screen_id_echo_must_match(self):
        self.lua("q:enqueue(J('W0605'))")                # screenId = 0
        self.assertEqual(self.ev("R{cmd = 'W0605', ack = 'Ok', screenid = 1}"), "stray")
        self.assertEqual(self.ev("R{cmd = 'W0605', ack = 'Ok', screenId = 1}"), "stray")
        self.assertEqual(self.ev("R{cmd = 'W0605', ack = 'Ok', screenid = '0'}"), "matched")
        self.assertEqual(self.one("J('W0605')", "{cmd = 'W0605', ack = 'Ok'}"), ("matched", (True, "ok")))
        self.assertEqual(self.one("J('W0605', 'USER', nil, {screenId = 3})",
                                  "{cmd = 'W0605', ack = 'Ok', screenid = 3}"), ("matched", (True, "ok")))
        self.lua("done = {} mkq{} local j = J('R0400') j.screenId = nil q:enqueue(j)")
        self.assertEqual(self.ev("R{cmd = 'R0400', ack = 'Ok', screenid = 5}"), "matched")

    def test_stray_replies(self):
        self.assertEqual(self.ev("R{cmd = 'W0605', ack = 'Ok'}"), "stray")      # idle queue
        self.lua("q:enqueue(J('W0605'))")
        self.assertEqual(self.ev("R{cmd = 'W0409', ack = 'Ok'}"), "stray")      # wrong cmd
        self.assertEqual(self.ev("q:onReply('not a table')"), "stray")
        self.assertEqual(self.ev("q:inflight().cmd"), "W0605")
        self.assertEqual(self.ev("R{cmd = 'W0605', ack = 'Ok'}"), "matched")
        self.assertEqual(self.ev("R{cmd = 'W0605', ack = 'Ok'}"), "stray")      # duplicate
        self.assertEqual(self.stats()["stray"], 3)
        self.assertEqual(len(self.done()), 1)

    def test_custom_matchers(self):
        self.mk("matcher = function(job, o) if o.magic then return o.magic == job.cmd end end")
        self.lua("q:enqueue(J('W0605'))")
        self.assertEqual(self.ev("R{magic = 'W0409', ack = 'Ok'}"), "stray")
        self.assertEqual(self.ev("R{magic = 'W0605', ack = 'Ok'}"), "matched")
        self.lua("q:enqueue(J('W0605', 'USER', nil, {tag = 'P', match = function(o) return o.mine == true end}))")
        self.env.advance(200)
        self.assertEqual(self.ev("R{cmd = 'W0605', ack = 'Ok'}"), "stray")      # per-job match says no
        self.assertEqual(self.ev("R{mine = true, ack = 'Ok'}"), "matched")

    def test_enqueue_derives_cmd_and_kind_from_the_payload(self):
        self.lua("""
            A = q:enqueue{ payload = '[{ "cmd" : " r0401 ","deviceId":0}]' }
            B = q:enqueue{ payload = '[{"cmd":"W0409","deviceId":0,"screenId":0,"type":0}]' }
        """)
        self.assertEqual((self.ev("A.cmd"), self.ev("A.kind")), ("R0401", "read"))
        self.assertEqual((self.ev("B.cmd"), self.ev("B.kind"), self.ev("B.class")), ("W0409", "write", "USER"))
        self.assertEqual(self.ev("type(A.id)"), "number")

    def test_job_without_payload_is_dropped(self):
        self.lua("X = q:enqueue(J('W0605', 'USER', nil, {payload = ''}))")
        self.assertEqual(self.done(), [("W0605", False, "dropped", 0)])
        self.assertEqual(self.sent(), [])

    def test_requeueing_a_queued_job_is_refused(self):
        self.lua("A = q:enqueue(J('W0605')) B = q:enqueue(J('W0409')) q:enqueue(B)")
        self.assertEqual(self.stats()["depth"], 1)
        self.assertTrue(any("already queued" in line for line in self.logs()))

    def test_a_finished_job_can_be_enqueued_again(self):
        self.lua("A = q:enqueue(J('W0605'))")
        self.lua("R{cmd = 'W0605', ack = 'Ok'}")
        self.lua("q:enqueue(A)")
        self.assertEqual(self.ev("A.state"), "pending")
        self.at(100)
        self.assertEqual([t for t, _ in self.sent()], [0, 100])
        self.assertEqual(self.ev("A.attempt"), 1)


# --------------------------------------------------------------------------- #
# pause / clear / cancel / stats / history / robustness
# --------------------------------------------------------------------------- #

class TestQueueControl(QueueCase):

    def test_pause_holds_poll_jobs_only(self):
        self.lua("q:enqueue(J('R0103', 'POLL', nil, {tag = 'P0'}))")
        self.lua("q:pause(true)")
        self.assertEqual(self.ev("R{cmd = 'R0103', ack = 'Ok'}"), "matched")  # in flight continues
        self.lua("q:enqueue(J('R0103', 'POLL', nil, {tag = 'P1'}))")
        self.at(5000)
        self.assertEqual(len(self.sent()), 1)
        self.assertTrue(self.stats()["paused"])
        self.lua("q:enqueue(J('W0605', 'USER', nil, {tag = 'U'}))")
        self.assertEqual(self.sent()[-1], (5000, "W0605"))
        self.at(5010)
        self.lua("R{cmd = 'W0605', ack = 'Ok'}")
        self.at(9000)
        self.assertEqual(len(self.sent()), 2)
        self.lua("q:pause(false)")
        self.assertEqual(self.sent()[-1], (9000, "R0103"))
        self.assertFalse(self.stats()["paused"])

    def test_resume_respects_the_quiet_period(self):
        self.lua("q:pause() q:enqueue(J('W0605'))")
        self.at(10)
        self.lua("R{cmd = 'W0605', ack = 'Ok'} q:enqueue(J('R0103', 'POLL'))")
        self.at(500)
        self.lua("q:pause(false)")
        self.at(2009)
        self.assertEqual(len(self.sent()), 1)
        self.at(2010)
        self.assertEqual(self.sent()[-1], (2010, "R0103"))

    def test_clear_ends_everything(self):
        self.lua("""
            q:enqueue(J('W0605', 'USER', nil, {tag = 'A'}))
            q:enqueue(J('W0409', 'USER', nil, {tag = 'B'}))
            q:enqueue(J('R0103', 'POLL', nil, {tag = 'C'}))
        """)
        self.at(300)
        self.assertEqual(self.ev("q:clear('offline')"), 3)
        self.assertEqual(self.done(), [("A", False, "offline", 300), ("B", False, "offline", 300),
                                       ("C", False, "offline", 300)])
        self.assertEqual(self.ev("R{cmd = 'W0605', ack = 'Ok'}"), "stray")
        self.lua("q:enqueue(J('W0410', 'USER', nil, {tag = 'D'}))")
        self.at(399)
        self.assertEqual(len(self.sent()), 1)
        self.at(400)                                    # gap from the clear
        self.assertEqual(self.sent()[-1], (400, "W0410"))
        self.at(5000)
        self.assertEqual([d[0] for d in self.done()], ["A", "B", "C"])  # A's timers are gone

    def test_clear_quiet_skips_every_on_done(self):
        """Driver teardown: q:clear(reason, true) ends every job without running its
        onDone (so no callback can arm a timer after OnDriverDestroyed)."""
        self.lua("""
            q:enqueue(J('W0605', 'USER', nil, {tag = 'A',
              onDone = function() q:enqueue(J('R0103', 'POLL', nil, {tag = 'again'})) end}))
            q:enqueue(J('R0103', 'POLL', nil, {tag = 'C'}))
        """)
        self.at(50)
        self.assertEqual(self.ev("q:clear('destroyed', true)"), 2)
        self.assertEqual(self.done(), [])
        self.assertEqual(self.stats()["depth"], 0)
        self.at(5000)
        self.assertEqual(self.done(), [])
        self.assertEqual(len(self.sent()), 1)

    def test_busy_hint_applies_to_poll_and_user_jobs_but_not_after_an_error(self):
        self.mk("gapMs = 100, settleMs = 0, pollQuietMs = 0, busyHintMs = {W0605 = 400}")
        self.lua("q:enqueue(J('W0605', 'USER', nil, {tag = 'A'})) q:enqueue(J('R0103', 'POLL', nil, {tag = 'B'}))")
        self.at(10)
        self.lua("R{cmd = 'W0605', ack = 'Ok'}")
        self.at(409)
        self.assertEqual(len(self.sent()), 1)          # POLL held by the hint (gap alone: 110)
        self.at(410)
        self.assertEqual(self.sent()[-1], (410, "R0103"))
        self.lua("R{cmd = 'R0103', ack = 'Ok'} q:enqueue(J('W0605', 'USER', nil, {tag = 'C'}))")
        self.at(600)
        self.lua("R{cmd = 'W0605', ack = 'Error'} q:enqueue(J('R0103', 'USER', nil, {tag = 'D'}))")
        self.at(699)
        self.assertEqual(len(self.sent()), 3)
        self.at(700)                                    # an Error leaves the unit idle: gap only
        self.assertEqual(self.sent()[-1], (700, "R0103"))

    def test_busy_miss_is_free_once_then_retries_count(self):
        self.mk("busyMissMs = 1000, busyRetryMs = 300")
        self.lua("q:enqueue(J('W0605', 'USER', nil, {tag = 'A'})) q:enqueue(J('W0409', 'USER', nil, {tag = 'B', retries = 1}))")
        self.at(10)
        self.lua("R{cmd = 'W0605', ack = 'Ok'}")       # B goes out at 110 and is never answered
        self.at(10000)
        times = [t for t, cmd in self.sent() if cmd == "W0409"]
        # 110 sent, 1110 timeout -> free re-send at 1410; 2410 timeout -> retry 1 after 1000
        self.assertEqual(times, [110, 1410, 3410])
        self.assertEqual(self.done()[-1][:3], ("B", False, "timeout"))
        self.assertEqual(self.stats()["busyMisses"], 1)

    def test_clear_default_reason_and_reentrant_enqueue(self):
        self.lua("""
            q:enqueue(J('W0605', 'USER', nil, {tag = 'A',
              onDone = function() q:enqueue(J('R0103', 'POLL', nil, {tag = 'again'})) end}))
            q:clear()
        """)
        self.assertEqual(self.stats()["depth"], 1)
        self.assertEqual(self.stats()["dropped"], 1)

    def test_cancel(self):
        self.lua("""
            A = q:enqueue(J('W0605', 'USER', nil, {tag = 'A'}))
            B = q:enqueue(J('W0409', 'USER', 'ftb', {tag = 'B'}))
        """)
        self.assertEqual(self.ev("B:cancel('replaced')"), True)
        self.assertEqual(self.done(), [("B", False, "replaced", 0)])
        self.assertEqual(self.ev("A:cancel()"), False)   # in flight
        self.assertEqual(self.ev("B:cancel()"), False)   # already done
        self.assertEqual(self.ev("q:cancel({})"), False)
        self.assertEqual(self.stats()["depth"], 0)

    def test_stats_counts(self):
        self.lua("q:enqueue(J('W0605', 'USER', nil, {retries = 1})) q:enqueue(J('R0103', 'POLL'))")
        self.at(1100)
        self.lua("R{cmd = 'W0605', ack = 'Ok'}")         # late
        self.lua("R{cmd = 'W0605', ack = 'Ok'}")         # stray
        self.at(3200)
        self.lua("R{cmd = 'R0103', ack = 'Error'}")
        s = self.stats()
        self.assertEqual({k: s[k] for k in ("sent", "acked", "errors", "timeouts", "late", "stray", "retries")},
                         {"sent": 2, "acked": 1, "errors": 1, "timeouts": 1, "late": 1, "stray": 1, "retries": 0})
        self.assertEqual((s["depth"], s["busy"], s["paused"]), (0, False, False))

    def test_history_keeps_the_last_twenty_entries(self):
        self.lua("""
            for i = 1, 13 do
              q:enqueue(J('R0103', 'POLL', nil, {tag = 'P' .. i}))
              local raw = '[{"cmd":"R0103","ack":"Ok","i":' .. i .. '}]'
              q:onReply({cmd = 'R0103', ack = 'Ok', i = i}, raw)
              C4SHIM.advance(100)
            end
        """)
        h = lua_to_py(self.ev("q:history()"), empty=list)
        self.assertEqual(len(h), 20)
        self.assertEqual([e["dir"] for e in h], ["tx", "rx"] * 10)
        times = [e["t"] for e in h]
        self.assertEqual(times, sorted(times))
        self.assertEqual(h[-1]["note"], "matched")
        self.assertEqual(h[-1]["ack"], "ok")
        self.assertEqual(h[-1]["bytes"], len('[{"cmd":"R0103","ack":"Ok","i":13}]'))
        self.assertEqual(h[-2]["bytes"], len('[{"cmd":"R0103","deviceId":0,"screenId":0}]'))
        self.assertEqual(h[0]["cmd"], "R0103")

    def test_history_short_and_retry_and_stray_notes(self):
        self.lua("q:enqueue(J('W0605', 'USER', nil, {retries = 1}))")
        self.at(1450)
        self.lua("R{cmd = 'W0605', ack = 'Ok'}")
        self.at(2000)
        self.lua("q:record('rx', nil, nil, 1024, 'undecodable')")
        h = lua_to_py(self.ev("q:history()"), empty=list)
        self.assertEqual([(e["dir"], e.get("note")) for e in h],
                         [("tx", None), ("rx", "stray"), ("tx", "retry 1"), ("rx", "undecodable")])

    def test_on_done_errors_are_contained(self):
        self.lua("""
            q:enqueue(J('W0605', 'USER', nil, {onDone = function() error('driver bug') end}))
            q:enqueue(J('W0409', 'USER', nil, {tag = 'B'}))
        """)
        self.lua("R{cmd = 'W0605', ack = 'Ok'}")
        self.at(100)
        self.assertEqual(self.sent()[-1], (100, "W0409"))
        self.assertTrue(any(line.startswith("error: queue: onDone of W0605 failed") for line in self.logs()))

    def test_on_done_may_enqueue_reentrantly(self):
        self.lua("""
            order = {}
            q:enqueue(J('W0605', 'USER', nil, {tag = 'A', onDone = function(ok)
              order[#order + 1] = 'A'
              q:enqueue(J('W0410', 'USER', nil, {tag = 'C'}))
            end}))
            q:enqueue(J('W0409', 'USER', nil, {tag = 'B'}))
        """)
        for t, cmd in ((10, "W0605"), (120, "W0409"), (230, "W0410")):
            self.at(t)
            self.assertEqual(self.ev("R{cmd = '%s', ack = 'Ok'}" % cmd), "matched")
        self.assertEqual([c for _, c in self.sent()], ["W0605", "W0409", "W0410"])
        self.assertEqual(self.env.active_timers(), 0)

    def test_zero_gap_sends_back_to_back(self):
        self.mk("gapMs = 0, settleMs = 0")
        self.lua("q:enqueue(J('W0605')) q:enqueue(J('W0409'))")
        self.lua("R{cmd = 'W0605', ack = 'Ok'}")
        self.assertEqual(self.sent(), [(0, "W0605"), (0, "W0409")])

    def test_set_options_at_runtime(self):
        self.lua("q:setOptions{timeoutMs = 500, retryDelays = {200}, lateGraceMs = 0, bogus = 1}")
        self.lua("q:enqueue(J('W0605', 'USER', nil, {retries = 1}))")
        self.at(2000)
        self.assertEqual([t for t, _ in self.sent()], [0, 700])
        self.assertEqual(self.done(), [("W0605", False, "timeout", 1200)])
        self.assertEqual(self.ev("q.timeoutMs"), 500)

    def test_constructor_requires_send_and_timer(self):
        with self.assertRaises(Exception):
            self.lua("Q.new{ timer = function() end }")
        with self.assertRaises(Exception):
            self.lua("Q.new{ send = function() end }")

    def test_module_defines_no_globals(self):
        self.lua("""
            local before = {}
            for k in pairs(_G) do before[k] = true end
            package.loaded['lib.queue'] = nil
            require('lib.queue')
            local found = {}
            for k in pairs(_G) do if not before[k] then found[#found + 1] = k end end
            leaked = found
        """)
        self.assertEqual(lua_to_py(self.ev("leaked"), empty=list), [])

    def test_idle_queue_leaves_no_timers(self):
        self.lua("q:enqueue(J('W0605')) q:enqueue(J('R0103', 'POLL'))")
        self.at(10)
        self.lua("R{cmd = 'W0605', ack = 'Ok'}")
        self.assertEqual(self.env.active_timers(), 1)    # wake-up for the POLL (quiet period)
        self.at(2010)
        self.lua("R{cmd = 'R0103', ack = 'Ok'}")
        self.assertEqual(self.env.active_timers(), 0)


# --------------------------------------------------------------------------- #
# The queue over the harness network against the H2 simulator
# --------------------------------------------------------------------------- #

GLUE = r"""
Q = require("lib.queue")
T0 = C4:GetTime()
done, results = {}, {}
function now() return C4:GetTime() - T0 end
-- What h2proto's P.decode does: keys trimmed and lower-cased, recursively.
local function norm(v)
  if type(v) ~= "table" then return v end
  local out = {}
  for k, x in pairs(v) do
    if type(k) == "string" then k = string.lower((string.gsub(k, "^%s*(.-)%s*$", "%1"))) end
    out[k] = norm(x)
  end
  return out
end
function ReceivedFromNetwork(binding, port, data, from)
  local ok, arr = pcall(C4.JsonDecode, C4, data)
  if not ok or type(arr) ~= "table" then results[#results + 1] = 'undecodable' return end
  for _, obj in ipairs(arr) do results[#results + 1] = q:onReply(norm(obj), data) end
end
function mkq(o)
  o = o or {}
  o.send = function(p) C4:SendToNetwork(6001, 6000, p) return true end
  o.timer = function(ms, fn) return C4:SetTimer(ms, fn) end
  o.now = function() return C4:GetTime() end
  o.shapeOf = function(x) if x.presets then return 'R0600' elseif x.rate then return 'R0118' end end
  q = Q.new(o)
end
local function rec(tag) return function(ok, reply, reason) done[#done + 1] = { tag = tag, ok = ok, reason = reason, t = now() } end end
function W0605(p, tag)
  return { payload = string.format('[{"cmd":"W0605","deviceId":0,"screenId":0,"presetId":%d}]', p),
           screenId = 0, key = 'preset', onDone = rec(tag or 'W0605') }
end
function W0409(typ, tag)
  return { payload = string.format('[{"cmd":"W0409","deviceId":0,"screenId":0,"type":%d}]', typ),
           screenId = 0, key = 'ftb', onDone = rec(tag or 'W0409') }
end
function R0600(tag)
  return { payload = '[{"cmd":"R0600","param0":0,"param1":0}]', screenId = 0, class = 'POLL', onDone = rec(tag or 'R0600') }
end
function R0118(tag)
  return { payload = '[{"cmd":"R0118","param0":0}]', class = 'POLL', onDone = rec(tag or 'R0118') }
end
"""


class TestQueueWithSimulator(RuntimeTestCase):

    def make(self, settle=100, **sim_kwargs):
        self.sim = H2Sim(**sim_kwargs)
        self.env = self.lib_env(sim=self.sim, xml_path=None)
        self.env.execute(GLUE)
        self.env.execute("mkq{settleMs = %d}" % settle)
        return self.env

    def done(self):
        return [(d["tag"], d["ok"], d["reason"], d["t"]) for d in lua_to_py(self.env.eval("done"), empty=list)]

    def statuses(self):
        return [(r["cmds"][0], r["status"]) for r in self.sim.received]

    def test_short_settle_hits_the_busy_window_and_the_retry_recovers(self):
        env = self.make(settle=100)                  # H2Sim: W0605 busy 300 ms, latency 5 ms
        env.execute("q:enqueue(W0605(2)) q:enqueue(W0409(1))")
        env.advance(3000)
        self.assertEqual(self.statuses(), [("W0605", "ok"), ("W0409", "busy"), ("W0409", "ok")])
        # The W0409 went out 100 ms after the accepted W0605, so its timeout is treated as a
        # busy miss: re-sent busyRetryMs (300) after the timeout, not after retryDelays[1].
        self.assertEqual(self.done(), [("W0605", True, "ok", 5), ("W0409", True, "ok", 1410)])
        self.assertEqual((self.sim.current_preset, self.sim.ftb), (2, False))

    def test_busy_miss_disabled_uses_the_normal_retry_schedule(self):
        env = self.make(settle=100)
        env.execute("q:setOptions{busyMissMs = 0} q:enqueue(W0605(2)) q:enqueue(W0409(1))")
        env.advance(3000)
        self.assertEqual(self.done(), [("W0605", True, "ok", 5), ("W0409", True, "ok", 2110)])

    def test_busy_hint_keeps_every_next_job_out_of_the_busy_window(self):
        """Review finding: with the default settle (100 ms = gap) the un-black that follows
        every recall landed in the H2's 300 ms busy window. A per-command busy hint holds
        the next job (of any class) back after an accepted write."""
        env = self.make(settle=100)
        env.execute("q:setOptions{busyHintMs = {W0605 = 400, W0409 = 300}}")
        env.execute("q:enqueue(W0605(2)) q:enqueue(W0409(1))")
        env.advance(3000)
        self.assertEqual(self.statuses(), [("W0605", "ok"), ("W0409", "ok")])
        self.assertEqual(self.done(), [("W0605", True, "ok", 5), ("W0409", True, "ok", 410)])

    def test_busy_miss_does_not_spend_a_retry(self):
        """Review finding: with Command Retries = 0 a write that landed in the busy window
        was lost. The busy-miss re-send is free, so retries = 0 still recovers."""
        env = self.make(settle=100)
        env.execute("q:enqueue(W0605(2)) local j = W0409(1) j.retries = 0 q:enqueue(j)")
        env.advance(3000)
        self.assertEqual(self.statuses(), [("W0605", "ok"), ("W0409", "busy"), ("W0409", "ok")])
        self.assertEqual(self.done()[-1][:3], ("W0409", True, "ok"))
        self.assertFalse(self.sim.ftb)

    def test_settle_longer_than_the_busy_window_avoids_the_drop(self):
        env = self.make(settle=350)
        env.execute("q:enqueue(W0605(2)) q:enqueue(W0409(0))")
        env.advance(1000)
        self.assertEqual(self.statuses(), [("W0605", "ok"), ("W0409", "ok")])
        self.assertEqual(self.done(), [("W0605", True, "ok", 5), ("W0409", True, "ok", 360)])
        self.assertTrue(self.sim.ftb)

    def test_delayed_ack_lands_in_the_late_grace(self):
        env = self.make()
        self.sim.add_fault("W0605", "delay", delay_ms=1200)
        env.execute("q:enqueue(W0605(3))")
        env.advance(6000)
        self.assertEqual(self.sim.count("W0605"), 1)            # the retry was cancelled
        self.assertEqual(self.done(), [("W0605", True, "ok", 1205)])
        self.assertEqual(lua_to_py(env.eval("results"), empty=list), ["late"])

    def test_lost_reply_is_retried(self):
        env = self.make()
        self.sim.add_fault("W0605", "lose_reply")
        env.execute("q:enqueue(W0605(3))")
        env.advance(6000)
        self.assertEqual(self.sim.count("W0605"), 2)
        self.assertEqual(self.done(), [("W0605", True, "ok", 2005)])

    def test_missing_preset_errors_without_retry(self):
        env = self.make()
        env.execute("q:enqueue(W0605(4))")                   # DEFAULT_PRESETS has no id 4
        env.advance(6000)
        self.assertEqual(self.sim.count("W0605"), 1)
        self.assertEqual(self.done(), [("W0605", False, "error", 5)])

    def test_silent_h2_times_out_after_all_retries(self):
        env = self.make(drop_replies=True)
        env.execute("q:enqueue(W0605(3))")
        env.advance(10000)
        self.assertEqual(self.sim.count("W0605"), 3)
        self.assertEqual(self.done(), [("W0605", False, "timeout", 5900)])

    def test_quirky_replies_still_match(self):
        env = self.make(space_in_ack=True, echo_screen_id=True, omit_cmd_in_reads=True, spaced_keys=True)
        env.execute("q:enqueue(W0605(1)) q:enqueue(R0600()) q:enqueue(R0118())")
        env.advance(10000)
        self.assertEqual([d[:3] for d in self.done()],
                         [("W0605", True, "ok"), ("R0600", True, "ok"), ("R0118", True, "ok")])
        self.assertEqual(lua_to_py(env.eval("results"), empty=list), ["matched"] * 3)

    def test_reply_for_another_screen_is_stray(self):
        env = self.make(echo_screen_id=True, screens={0: "A", 1: "B"},
                        presets={0: {0: "x"}, 1: {0: "y"}})
        self.sim.set_reply("W0605", {"cmd": "W0605", "deviceId": 0, "ack": "Ok", "screenId": 1})
        env.execute("q:enqueue(W0605(1))")
        env.advance(500)
        self.assertEqual(lua_to_py(env.eval("results"), empty=list), ["stray"])
        self.assertEqual(self.done(), [])


if __name__ == "__main__":
    import unittest
    unittest.main()
