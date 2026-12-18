"""Unit tests for src/lib/state.lua (SPEC.md section 4, "state.lua (reconciler)").

Two layers, both on Lua 5.1 and LuaJIT 2.1:

* TestState*: the reconciler alone. `send` is a fake that records each job spec and
  returns a handle the test completes by hand (fin(i, ok, reason)), so every
  branch (acks, errors, timeouts, replaced, pending replay) is driven explicitly.
* TestStateWithQueue: the reconciler on the real lib/queue.lua, sending over the
  harness network to the H2 simulator, checking what the wall actually ends up
  showing ("latest target wins", W0605 -> W0409 -> W0410 order, replay).
"""

import json

from tests.harness import H2Sim, RuntimeTestCase, lua_to_py

BUILDERS = r"""
build = {
  preset = function(n) return { cmd = "W0605", kind = "write", screenId = 0,
    payload = string.format('[{"cmd":"W0605","deviceId":0,"screenId":0,"presetId":%d}]', n - 1) } end,
  ftb = function(black) return { cmd = "W0409", kind = "write", screenId = 0,
    payload = string.format('[{"cmd":"W0409","deviceId":0,"screenId":0,"type":%d}]', black and 0 or 1) } end,
  brightness = function(l) return { cmd = "W0410", kind = "write", screenId = 0,
    payload = string.format('[{"cmd":"W0410","deviceId":0,"screenId":0,"brightness":%d}]', l) } end,
}
"""

PRELUDE = r"""
S = require("lib.state")
T0 = C4:GetTime()
function now() return C4:GetTime() - T0 end
jobs, notes, logs = {}, {}, {}
-- Fake queue: records the spec, returns a handle with state/cancel like lib/queue's.
function fakeSend(spec)
  local h = { spec = spec, state = "pending" }
  h.cancel = function(self, reason)
    if self.state ~= "pending" then return false end
    self.state = "done"
    spec.onDone(false, nil, reason or "dropped")
    return true
  end
  jobs[#jobs + 1] = h
  return h
end
""" + BUILDERS + r"""
function mks(o)
  o = o or {}
  o.send = o.send or fakeSend
  o.notify = o.notify or function(kind, data) notes[#notes + 1] = { kind = kind, data = data, t = now() } end
  o.build = o.build or build
  o.now = function() return C4:GetTime() end
  o.log = function(level, fmt, ...) logs[#logs + 1] = level .. ": " .. string.format(fmt, ...) end
  s = S.new(o)
  return s
end
-- Complete fake job i like the queue would: ok, "error" (with an Error reply) or a reason.
function fin(i, ok, reason)
  local h = jobs[i]
  h.state = "done"
  local reply = nil
  if ok then reply = { cmd = h.spec.cmd, ack = "Ok" }
  elseif reason == "error" then reply = { cmd = h.spec.cmd, ack = "Error" } end
  h.spec.onDone(ok, reply, reason or (ok and "ok" or "timeout"))
end
function fly(i) jobs[i].state = "inflight" end
mks()
"""


def job_value(spec):
    """The value a job carries, read back from its payload."""
    obj = json.loads(spec["payload"])[0]
    if spec["cmd"] == "W0605":
        return obj["presetId"] + 1
    if spec["cmd"] == "W0409":
        return obj["type"] == 0          # True = black
    return obj["brightness"]


class StateCase(RuntimeTestCase):

    def setUp(self):
        self.env = self.lib_env(sim=None, xml_path=None)
        self.env.execute(PRELUDE)

    def mk(self, opts=""):
        self.env.execute("jobs, notes = {}, {} mks{%s}" % opts)

    def lua(self, code):
        return self.env.execute(code)

    def ev(self, expr):
        return self.env.eval(expr)

    def jobs(self):
        """[(key, value, state)] for every job the reconciler emitted."""
        out = []
        for h in lua_to_py(self.ev("jobs"), empty=list):
            spec = h["spec"]
            out.append((spec["key"], job_value(spec), h["state"]))
        return out

    def specs(self):
        return [h["spec"] for h in lua_to_py(self.ev("jobs"), empty=list)]

    def notes(self, *fields):
        """[(kind, value)] or [(kind, <fields>...)] for every notification."""
        out = []
        for n in lua_to_py(self.ev("notes"), empty=list):
            data = n["data"]
            if fields:
                out.append((n["kind"],) + tuple(data.get(f) for f in fields))
            else:
                out.append((n["kind"], data.get("value")))
        return out

    def note_data(self, i=-1):
        return lua_to_py(self.ev("notes"), empty=list)[i]["data"]

    def set(self, fields, opts="dirty = true"):
        return lua_to_py(self.ev("s:setTarget(%s, {%s})" % (fields, opts)), empty=list)

    def snap(self):
        return lua_to_py(self.ev("s:snapshot()"))

    def logs(self):
        return lua_to_py(self.ev("logs"), empty=list)

    def advance(self, ms):
        self.env.advance(ms)


# --------------------------------------------------------------------------- #
# Emission
# --------------------------------------------------------------------------- #

class TestStateEmission(StateCase):

    def test_order_keys_and_job_shape(self):
        emitted = self.set("{brightness = 40, black = false, preset = 3}")
        self.assertEqual(emitted, ["preset", "ftb", "brightness"])
        self.assertEqual(self.jobs(), [("preset", 3, "pending"), ("ftb", False, "pending"),
                                       ("brightness", 40, "pending")])
        specs = self.specs()
        self.assertEqual([s["cmd"] for s in specs], ["W0605", "W0409", "W0410"])
        self.assertEqual({s["class"] for s in specs}, {"USER"})
        self.assertEqual({s["screenId"] for s in specs}, {0})
        self.assertNotIn("retries", specs[0])            # left to the driver / queue default

    def test_retries_option_is_copied_to_jobs(self):
        self.mk("retries = function() return 3 end")
        self.set("{preset = 1}")
        self.assertEqual(self.specs()[0]["retries"], 3)
        self.mk("retries = 0")
        self.set("{preset = 1}")
        self.assertEqual(self.specs()[0]["retries"], 0)

    def test_clean_target_equal_to_confirmed_is_not_sent(self):
        self.set("{preset = 3}")
        self.lua("fin(1, true)")
        self.assertEqual(self.set("{preset = 3}", ""), [])
        self.assertEqual(self.set("{preset = 3}", "dirty = true"), ["preset"])

    def test_clean_unmet_target_is_sent(self):
        self.assertEqual(self.set("{brightness = 50}", ""), ["brightness"])

    def test_same_value_already_queued_is_not_duplicated(self):
        self.set("{preset = 3}")
        self.assertEqual(self.set("{preset = 3}"), [])   # dirty, but the queued job carries it
        self.assertEqual(self.ev("s.dirty.preset"), None)
        self.lua("fly(1)")
        self.assertEqual(self.set("{preset = 3}"), [])   # in flight: still carried
        self.assertEqual(self.set("{preset = 4}"), ["preset"])
        self.assertEqual(lua_to_py(self.ev("s:reconcile()"), empty=list), [])

    def test_clean_target_is_sent_when_a_queued_job_carries_another_value(self):
        self.set("{preset = 3}")
        self.lua("fin(1, true)")                         # confirmed 3
        self.set("{preset = 5}")                         # job 2 queued
        self.assertEqual(self.set("{preset = 3}", ""), ["preset"])   # back to 3: must override job 2
        self.lua("fin(2, true) fin(3, true)")
        self.assertEqual(self.ev("s.confirmed.preset"), 3)
        self.assertEqual(self.notes(), [("preset", 3), ("preset", 3)])

    def test_defer_and_explicit_reconcile(self):
        self.assertEqual(self.set("{preset = 3, black = false}", "dirty = true, defer = true"), [])
        self.assertEqual(self.jobs(), [])
        self.assertEqual(lua_to_py(self.ev("s:reconcile()"), empty=list), ["preset", "ftb"])
        self.assertEqual(lua_to_py(self.ev("s:reconcile()"), empty=list), [])

    def test_invalid_targets_are_ignored(self):
        for fields in ("{preset = 0}", "{preset = 2.5}", "{preset = -1}", "{preset = 'x'}",
                       "{black = 'true'}", "{black = 1}", "{brightness = 'loud'}", "{brightness = 0/0}"):
            self.assertEqual(self.set(fields), [], fields)
        self.assertEqual(self.jobs(), [])
        self.assertTrue(any(line.startswith("warn: state: ignoring invalid") for line in self.logs()))
        self.assertEqual(self.set("{preset = '4', brightness = 150.4}"), ["preset", "brightness"])
        self.assertEqual(self.jobs(), [("preset", 4, "pending"), ("brightness", 100, "pending")])
        self.assertEqual(self.set("{brightness = -3}"), ["brightness"])
        self.assertEqual(self.jobs()[-1][1], 0)

    def test_builder_problems_are_logged_not_raised(self):
        self.mk("build = { preset = function() error('no screen') end, ftb = build.ftb }")
        self.assertEqual(self.set("{preset = 3, black = true, brightness = 20}"), ["ftb"])
        lines = "\n".join(self.logs())
        self.assertIn("building preset 3 failed", lines)
        self.assertIn("no builder for brightness", lines)
        self.env.assert_clean()

    def test_send_that_raises_counts_as_dropped(self):
        self.mk("send = function() error('queue gone') end")
        self.set("{black = true}")
        self.assertEqual(self.notes("reason"), [("failed", "dropped")])
        self.assertEqual(lua_to_py(self.ev("s:pending()"), empty=list), ["black"])
        self.assertFalse(self.ev("s:busy()"))

    def test_synchronous_refusal_inside_send(self):
        # lib/queue calls onDone(false, nil, "dropped") before enqueue returns when full.
        self.mk("send = function(spec) spec.onDone(false, nil, 'dropped') return spec end")
        self.set("{preset = 2}")
        self.assertEqual(self.notes("field", "reason"), [("failed", "preset", "dropped")])
        self.assertFalse(self.ev("s:busy()"))


# --------------------------------------------------------------------------- #
# Ordering and "latest target wins"
# --------------------------------------------------------------------------- #

class TestStateOrdering(StateCase):

    def test_pending_ftb_is_moved_behind_a_new_preset(self):
        self.set("{black = true}", "dirty = true, origin = 'power'")
        self.assertEqual(self.set("{preset = 6, black = false}"), ["preset", "ftb"])
        self.assertEqual(self.jobs(), [("ftb", True, "done"), ("preset", 6, "pending"), ("ftb", False, "pending")])
        self.assertEqual(self.notes(), [])               # "replaced" is silent

    def test_pending_ftb_with_unchanged_value_is_moved_too(self):
        self.set("{black = false}")
        self.assertEqual(self.set("{preset = 2}"), ["preset", "ftb"])
        self.assertEqual(self.jobs(), [("ftb", False, "done"), ("preset", 2, "pending"), ("ftb", False, "pending")])

    def test_pending_brightness_is_moved_behind_ftb(self):
        self.set("{brightness = 30}")
        self.assertEqual(self.set("{black = true}"), ["ftb", "brightness"])
        self.assertEqual([j[0] for j in self.jobs() if j[2] == "pending"], ["ftb", "brightness"])

    def test_jobs_already_in_flight_are_left_alone(self):
        self.set("{black = true}")
        self.lua("fly(1)")
        self.assertEqual(self.set("{preset = 5}"), ["preset"])
        self.assertEqual(self.jobs(), [("ftb", True, "inflight"), ("preset", 5, "pending")])

    def test_earlier_field_jobs_stay_where_they_are(self):
        self.set("{preset = 2}")
        self.assertEqual(self.set("{brightness = 10}"), ["brightness"])
        self.assertEqual(self.jobs(), [("preset", 2, "pending"), ("brightness", 10, "pending")])

    def test_off_after_queued_unblack_only_sends_black(self):
        # With the real queue the second ftb job coalesces into the first one's slot;
        # here the fake records both and the first is reported "replaced".
        self.set("{preset = 3, black = false}")
        self.lua("fly(1)")
        self.set("{black = true}", "dirty = true, origin = 'power'")
        self.lua("jobs[2].spec.onDone(false, nil, 'replaced')")
        self.lua("fin(1, true) fin(3, true)")
        self.assertEqual(self.notes("value", "origin"), [("preset", 3, "user"), ("ftb", True, "power")])
        self.assertEqual(self.ev("s.confirmed.black"), True)


# --------------------------------------------------------------------------- #
# Completion: acks, errors, timeouts
# --------------------------------------------------------------------------- #

class TestStateCompletion(StateCase):

    def test_ack_updates_confirmed_and_notifies(self):
        self.set("{preset = 3, black = false}", "dirty = true, origin = 'user', context = {slot = 2}")
        self.advance(40)
        self.lua("fin(1, true)")
        self.assertEqual(self.ev("s.confirmed.preset"), 3)
        self.assertEqual(self.ev("s.source.preset"), "ack")
        data = self.note_data()
        self.assertEqual({k: data[k] for k in ("field", "key", "value", "preset", "source", "origin", "context")},
                         {"field": "preset", "key": "preset", "value": 3, "preset": 3, "source": "ack",
                          "origin": "user", "context": {"slot": 2}})
        self.assertEqual(data["reply"], {"cmd": "W0605", "ack": "Ok"})
        self.lua("fin(2, true)")
        data = self.note_data()
        self.assertEqual((data["field"], data["key"], data["black"], data["value"]), ("black", "ftb", False, False))
        self.assertEqual(self.ev("s.source.black"), "ack")
        self.assertFalse(self.ev("s:busy()"))

    def test_brightness_ack(self):
        self.set("{brightness = 65}", "origin = 'program'")
        self.lua("fin(1, true)")
        self.assertEqual(self.notes("brightness", "origin"), [("brightness", 65, "program")])

    def test_superseded_ack_is_recorded_silently(self):
        self.set("{preset = 3}")
        self.lua("fly(1)")
        self.set("{preset = 5}")
        self.lua("fin(1, true)")
        self.assertEqual(self.notes(), [])
        self.assertEqual(self.ev("s.confirmed.preset"), 3)
        self.lua("fin(2, true)")
        self.assertEqual(self.notes(), [("preset", 5)])

    def test_latest_context_is_reported_when_the_value_repeats(self):
        self.set("{preset = 4}", "dirty = true, context = {slot = 1}")
        self.set("{preset = 4}", "dirty = true, context = {slot = 7}")   # carried by job 1
        self.lua("fin(1, true)")
        self.assertEqual(self.note_data()["context"], {"slot": 7})

    def test_error_drops_the_target_and_reports_failed(self):
        self.set("{preset = 7}", "dirty = true, context = 'slot 4'")
        self.lua("fin(1, false, 'error')")
        data = self.note_data()
        self.assertEqual((data["field"], data["key"], data["value"], data["reason"], data["context"]),
                         ("preset", "preset", 7, "error", "slot 4"))
        self.assertEqual(data["reply"], {"cmd": "W0605", "ack": "Error"})
        self.assertIsNone(self.ev("s.target.preset"))
        self.assertEqual(lua_to_py(self.ev("s:reconcile()"), empty=list), [])
        self.assertEqual(lua_to_py(self.ev("s:onOnline()"), empty=list), [])
        self.assertEqual(len(self.jobs()), 1)

    def test_timeout_keeps_the_target_pending(self):
        self.set("{black = true}")
        self.lua("fin(1, false, 'timeout')")
        self.assertEqual(self.notes("field", "reason"), [("failed", "black", "timeout")])
        self.assertTrue(self.ev("s.target.black"))
        self.assertTrue(self.ev("s:isPending('black')"))
        self.assertEqual(lua_to_py(self.ev("s:pending()"), empty=list), ["black"])
        self.assertEqual(self.snap()["pending"], {"black": True})

    def test_superseded_failure_is_silent(self):
        self.set("{black = true}")
        self.lua("fly(1)")
        self.set("{black = false}")
        self.lua("fin(1, false, 'timeout')")
        self.assertEqual(self.notes(), [])
        self.lua("fin(2, true)")
        self.assertEqual(self.notes(), [("ftb", False)])

    def test_replaced_reason_is_ignored(self):
        self.set("{black = true}")
        self.lua("jobs[1].spec.onDone(false, nil, 'replaced')")
        self.assertEqual(self.notes(), [])
        self.assertEqual(lua_to_py(self.ev("s:pending()"), empty=list), [])
        self.assertTrue(self.ev("s.target.black"))

    def test_late_duplicate_completion_is_ignored(self):
        self.set("{preset = 2}")
        self.lua("fin(1, true) fin(1, false, 'timeout')")
        self.assertEqual(self.notes(), [("preset", 2)])

    def test_notify_errors_are_contained(self):
        self.mk("notify = function() error('driver bug') end")
        self.set("{preset = 2}")
        self.lua("fin(1, true)")
        self.assertEqual(self.ev("s.confirmed.preset"), 2)
        self.assertTrue(any("notify(preset) failed" in line for line in self.logs()))


# --------------------------------------------------------------------------- #
# Pending replay and lifetime
# --------------------------------------------------------------------------- #

class TestStatePending(StateCase):

    def fail_preset(self, value=3):
        self.set("{preset = %d}" % value)
        self.lua("fin(#jobs, false, 'timeout')")

    def test_replayed_once_on_online(self):
        self.fail_preset()
        self.lua("s:onOffline()")
        self.assertFalse(self.ev("s.online"))
        self.advance(60000)
        self.assertEqual(lua_to_py(self.ev("s:onOnline()"), empty=list), ["preset"])
        self.assertEqual(self.jobs()[-1], ("preset", 3, "pending"))
        self.lua("fin(2, false, 'timeout')")
        self.lua("s:onOffline()")
        self.assertEqual(lua_to_py(self.ev("s:onOnline()"), empty=list), [])   # only once
        self.assertEqual(len(self.jobs()), 2)
        self.assertTrue(self.ev("s:isPending('preset')"))

    def test_successful_replay_notifies(self):
        self.fail_preset()
        self.lua("s:onOnline()")
        self.lua("fin(2, true)")
        self.assertEqual(self.notes(), [("failed", 3), ("preset", 3)])
        self.assertEqual(lua_to_py(self.ev("s:pending()"), empty=list), [])

    def test_new_target_resets_the_replay_flag(self):
        self.fail_preset(3)
        self.lua("s:onOnline() fin(2, false, 'timeout')")
        self.fail_preset(4)
        self.assertEqual(lua_to_py(self.ev("s:onOnline()"), empty=list), ["preset"])

    def test_no_replay_while_a_job_is_outstanding(self):
        self.fail_preset()
        self.set("{brightness = 5}")                     # re-sends the unmet preset too (diff)
        self.assertEqual([j[0] for j in self.jobs()], ["preset", "preset", "brightness"])
        self.assertEqual(lua_to_py(self.ev("s:onOnline()"), empty=list), [])

    def test_expired_pending_is_dropped_on_online(self):
        self.fail_preset()
        self.advance(600000)                             # default lifetime: 10 min
        self.assertEqual(lua_to_py(self.ev("s:onOnline()"), empty=list), [])
        self.assertIsNone(self.ev("s.target.preset"))
        self.assertTrue(any("expired" in line for line in self.logs()))

    def test_just_inside_the_lifetime_is_replayed(self):
        self.fail_preset()
        self.advance(599999)
        self.assertEqual(lua_to_py(self.ev("s:onOnline()"), empty=list), ["preset"])

    def test_lifetime_zero_disables_replay_but_not_sending(self):
        self.mk("pendingLifetimeMs = 0")
        self.assertEqual(self.set("{brightness = 40}", ""), ["brightness"])   # fresh targets still go out
        self.lua("fin(1, false, 'timeout')")
        self.assertEqual(lua_to_py(self.ev("s:onOnline()"), empty=list), [])
        self.assertIsNone(self.ev("s.target.brightness"))

    def test_lifetime_function_and_setter(self):
        self.mk("pendingLifetimeMs = function() return LIFE end")
        self.lua("LIFE = 1000")
        self.fail_preset()
        self.advance(1500)
        self.assertEqual(lua_to_py(self.ev("s:onOnline()"), empty=list), [])
        self.lua("s:setPendingLifetime(5000)")
        self.fail_preset(5)
        self.advance(1500)
        self.assertEqual(lua_to_py(self.ev("s:onOnline()"), empty=list), ["preset"])

    def test_unmet_target_is_resent_by_a_later_reconcile_within_the_lifetime(self):
        self.fail_preset()
        self.assertEqual(self.set("{brightness = 50}"), ["preset", "brightness"])

    def test_expired_unmet_target_is_dropped_by_a_later_reconcile(self):
        self.fail_preset()
        self.advance(600000)
        self.assertEqual(self.set("{brightness = 50}"), ["brightness"])
        self.assertIsNone(self.ev("s.target.preset"))

    def test_on_online_in_optimistic_mode_never_replays(self):
        self.fail_preset()
        self.lua("s:setMode('Optimistic')")
        self.assertEqual(lua_to_py(self.ev("s:onOnline()"), empty=list), [])


# --------------------------------------------------------------------------- #
# Modes, external state, persistence
# --------------------------------------------------------------------------- #

class TestStateModes(StateCase):

    def test_optimistic_notifies_immediately_and_holds_nothing(self):
        self.mk("mode = 'Optimistic'")
        self.assertEqual(self.ev("s:mode()"), "Optimistic")
        self.set("{preset = 3, black = false}", "dirty = true, origin = 'user'")
        self.assertEqual(self.notes("value", "source"), [("preset", 3, "assumed"), ("ftb", False, "assumed")])
        self.assertEqual(len(self.jobs()), 2)            # still sent
        self.lua("fin(1, true)")
        self.assertEqual(len(self.notes()), 2)           # no second notification
        self.assertEqual(self.ev("s.source.preset"), "ack")
        self.lua("fin(2, false, 'timeout')")
        self.assertEqual(len(self.notes()), 2)           # no "failed" either
        self.assertEqual((self.ev("s.confirmed.black"), self.ev("s.source.black")), (False, "assumed"))
        self.assertEqual(lua_to_py(self.ev("s:pending()"), empty=list), [])
        self.assertEqual(self.set("{brightness = 10}"), ["brightness"])   # nothing unmet is re-sent

    def test_optimistic_still_reports_explicit_errors(self):
        self.mk("mode = 'Optimistic'")
        self.set("{preset = 9}")
        self.lua("fin(1, false, 'error')")
        self.assertEqual(self.notes("reason")[-1], ("failed", "error"))

    def test_switching_to_optimistic_announces_waiting_targets(self):
        self.set("{preset = 3}")
        self.lua("fin(1, true)")
        self.set("{black = true}")
        self.lua("s:setMode('Optimistic')")
        self.assertEqual(self.notes("value", "source"), [("preset", 3, "ack"), ("ftb", True, "assumed")])
        self.lua("fin(2, true)")
        self.assertEqual(len(self.notes()), 2)
        self.lua("s:setMode('Optimistic') s:setMode('Confirmed')")
        self.assertEqual(len(self.notes()), 2)
        self.assertEqual(self.ev("s:mode()"), "Confirmed")
        self.lua("s:setMode('Auto')")                    # resolved by the driver; treated as Confirmed
        self.assertEqual(self.ev("s:mode()"), "Confirmed")

    def test_device_reading_is_adopted_by_an_idle_field(self):
        self.set("{black = false}")
        self.lua("fin(1, true)")
        changed = lua_to_py(self.ev("s:confirm({black = true})"))
        self.assertEqual(changed, {"black": True})
        self.assertEqual((self.ev("s.confirmed.black"), self.ev("s.source.black")), (True, "device"))
        self.assertTrue(self.ev("s.target.black"))
        self.assertEqual(self.ev("s.origin.black"), "device")
        self.assertEqual(self.set("{brightness = 50}"), ["brightness"])   # no un-black behind the user's back
        self.assertEqual(lua_to_py(self.ev("s:confirm({black = true})")), {})

    def test_device_reading_does_not_override_queued_or_pending_targets(self):
        self.set("{black = false}")
        self.lua("s:confirm({black = true})")
        self.assertFalse(self.ev("s.target.black"))      # job 1 still carries the user's value
        self.lua("fin(1, true)")
        self.assertEqual((self.ev("s.confirmed.black"), self.ev("s.source.black")), (False, "ack"))
        self.assertEqual(self.notes(), [("ftb", False)])
        self.set("{black = false}")
        self.lua("fin(2, false, 'timeout') s:confirm({black = true})")
        self.assertFalse(self.ev("s.target.black"))      # pending: replay wins
        self.assertEqual(lua_to_py(self.ev("s:onOnline()"), empty=list), ["black"])

    def test_confirm_without_adopt_and_with_other_sources(self):
        self.set("{brightness = 40}")
        self.lua("fin(1, true)")
        self.lua("s:confirm({brightness = 70}, {adopt = false, source = 'assumed'})")
        self.assertEqual((self.ev("s.target.brightness"), self.ev("s.confirmed.brightness"),
                          self.ev("s.source.brightness")), (40, 70, "assumed"))
        self.assertEqual(lua_to_py(self.ev("s:confirm({preset = 'x', brightness = 170})")), {"brightness": True})
        self.assertEqual(self.ev("s.confirmed.brightness"), 100)
        self.assertEqual(lua_to_py(self.ev("s:confirm('nope')")), {})

    def test_mark_unknown_keeps_values_and_sends_nothing(self):
        self.set("{preset = 3, black = false}")
        self.lua("fin(1, true) fin(2, true)")
        self.lua("s:markUnknown()")
        self.assertEqual(lua_to_py(self.ev("s.source")), {"preset": "unknown", "black": "unknown",
                                                         "brightness": "unknown"})
        self.assertEqual(self.ev("s.confirmed.preset"), 3)
        self.assertEqual(lua_to_py(self.ev("s:reconcile()"), empty=list), [])
        self.assertEqual(self.set("{preset = 3}", ""), [])
        self.lua("s:markUnknown({'preset', 'bogus'})")
        self.assertEqual(lua_to_py(self.ev("s:reapply()"), empty=list), ["preset", "ftb"])

    def test_reassert_resends_only_targets_assumed_since(self):
        """Review fix (Auto mode): leaving auto-Optimistic re-sends what was only assumed
        after the switch; acked fields and older targets are left alone."""
        self.mk("mode = 'Optimistic'")
        self.set("{brightness = 40}")
        self.lua("fin(1, true)")                      # acked: source "ack"
        self.advance(1000)
        self.lua("since = C4:GetTime()")
        self.set("{preset = 3, black = false}")
        self.lua("fin(2, false, 'timeout') fin(3, false, 'timeout')")   # assumed
        self.assertEqual(lua_to_py(self.ev("s.source")),
                         {"preset": "assumed", "black": "assumed", "brightness": "ack"})
        self.lua("s:setMode('Confirmed')")
        self.assertEqual(self.ev("s:reassert(since)"), 2)
        self.assertEqual(self.jobs()[3:], [("preset", 3, "pending"), ("ftb", False, "pending")])
        self.assertEqual(self.ev("s:reassert(since)"), 0)   # already carried by queued jobs
        self.assertEqual(self.ev("s:reassert(nil)"), 0)

    def test_clear_target(self):
        self.set("{preset = 3, black = true}", "defer = true")
        self.lua("s:clearTarget({'preset'})")
        self.assertEqual(lua_to_py(self.ev("s:reconcile()"), empty=list), ["ftb"])
        self.lua("s:clearTarget()")
        self.assertEqual(self.snap()["target"], {})

    def test_snapshot(self):
        self.set("{preset = 3, black = true}")
        self.lua("fin(1, true)")
        snap = self.snap()
        self.assertEqual(snap["target"], {"preset": 3, "black": True})
        self.assertEqual(snap["confirmed"], {"preset": 3})
        self.assertEqual(snap["outstanding"], {"black": True})
        self.assertEqual(snap["source"], {"preset": "ack", "black": "unknown", "brightness": "unknown"})
        self.assertEqual(snap["mode"], "Confirmed")
        self.assertEqual(snap["dirty"], {})
        self.lua("s:markUnknown() s.dirty.preset = true")
        self.assertEqual(self.snap()["dirty"], {"preset": True})
        self.assertTrue(self.ev("s:busy()"))


class TestStatePersistence(StateCase):

    def build_history(self):
        self.set("{preset = 3}", "dirty = true, context = {slot = 2, name = 'Apple TV'}")
        self.lua("fin(1, true)")
        self.set("{black = true}", "dirty = true, origin = 'power', context = function() end")
        self.lua("fin(2, false, 'timeout')")
        self.lua("s:confirm({brightness = 70})")

    def test_round_trip_through_persist(self):
        self.build_history()
        self.lua("C4:PersistSetValue('state', s:serialize())")
        self.advance(30000)
        self.lua("jobs, notes = {}, {} s2 = S.new{ send = fakeSend, build = build, now = function() return C4:GetTime() end,"
                 " notify = function(k, d) notes[#notes + 1] = { kind = k, data = d } end }")
        self.assertTrue(self.ev("s2:restore(C4:PersistGetValue('state'))"))
        self.assertEqual(lua_to_py(self.ev("s2.target")), {"preset": 3, "black": True})
        self.assertEqual(lua_to_py(self.ev("s2.confirmed")), {"preset": 3, "brightness": 70})
        self.assertEqual(lua_to_py(self.ev("s2.source")), {"preset": "assumed", "black": "unknown",
                                                          "brightness": "assumed"})
        self.assertEqual(lua_to_py(self.ev("s2.context.preset")), {"slot": 2, "name": "Apple TV"})
        self.assertIsNone(self.ev("s2.context.black"))   # functions are not persisted
        self.assertEqual(self.ev("s2.origin.black"), "power")
        self.assertEqual(self.jobs(), [])                # restore sends nothing...
        self.assertEqual(self.notes(), [])               # ...and announces nothing
        self.assertEqual(lua_to_py(self.ev("s2:pending()"), empty=list), ["black"])
        self.assertEqual(lua_to_py(self.ev("s2:onOnline()"), empty=list), ["black"])
        self.assertEqual(self.jobs(), [("ftb", True, "pending")])
        self.lua("fin(1, true)")
        self.assertEqual(self.notes("value", "origin"), [("ftb", True, "power")])

    def test_restored_pending_target_respects_its_original_age(self):
        self.build_history()
        self.lua("saved = s:serialize()")
        self.advance(600000)
        self.lua("jobs = {} s2 = S.new{ send = fakeSend, build = build, now = function() return C4:GetTime() end }")
        self.lua("s2:restore(saved)")
        self.assertEqual(lua_to_py(self.ev("s2:onOnline()"), empty=list), [])
        self.assertEqual(self.jobs(), [])

    def test_serialize_is_plain_data(self):
        self.build_history()
        data = lua_to_py(self.ev("s:serialize()"))
        self.assertEqual(data["version"], 1)
        self.assertEqual(data["target"], {"preset": 3, "black": True})
        self.assertEqual(data["source"], {"preset": "ack", "black": "unknown", "brightness": "device"})
        json.dumps(data)                                 # nothing but strings, numbers, booleans

    def test_restore_rejects_garbage(self):
        self.assertFalse(self.ev("s:restore(nil)"))
        self.assertFalse(self.ev("s:restore('x')"))
        self.assertTrue(self.ev("s:restore({target = {preset = -1, black = 'yes', brightness = 'abc'},"
                                " source = {preset = 'bogus'}, confirmed = 5})"))
        self.assertEqual(self.snap()["target"], {})
        self.assertEqual(self.snap()["source"], {"preset": "unknown", "black": "unknown",
                                                 "brightness": "unknown"})
        self.assertTrue(self.ev("s:restore({target = {preset = 2, black = false}})"))
        self.assertEqual(lua_to_py(self.ev("s:pending()"), empty=list), ["preset", "black"])


class TestStateModule(StateCase):

    def test_constructor_requires_send(self):
        with self.assertRaises(Exception):
            self.lua("S.new{}")

    def test_constants(self):
        self.assertEqual(lua_to_py(self.ev("S.FIELDS"), empty=list), ["preset", "black", "brightness"])
        self.assertEqual(lua_to_py(self.ev("S.KEYS")), {"preset": "preset", "black": "ftb",
                                                       "brightness": "brightness"})

    def test_module_defines_no_globals(self):
        self.lua("""
            local before = {}
            for k in pairs(_G) do before[k] = true end
            package.loaded['lib.state'] = nil
            require('lib.state')
            local found = {}
            for k in pairs(_G) do if not before[k] then found[#found + 1] = k end end
            leaked = found
        """)
        self.assertEqual(lua_to_py(self.ev("leaked"), empty=list), [])


# --------------------------------------------------------------------------- #
# Reconciler + real queue + H2 simulator
# --------------------------------------------------------------------------- #

GLUE = r"""
Q = require("lib.queue")
S = require("lib.state")
T0 = C4:GetTime()
function now() return C4:GetTime() - T0 end
notes = {}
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
  if ok and type(arr) == "table" then
    for _, obj in ipairs(arr) do q:onReply(norm(obj), data) end
  end
end
""" + BUILDERS + r"""
function setup(settle, mode)
  q = Q.new{ send = function(p) C4:SendToNetwork(6001, 6000, p) return true end,
             timer = function(ms, fn) return C4:SetTimer(ms, fn) end,
             now = function() return C4:GetTime() end, settleMs = settle }
  s = S.new{ send = function(spec) return q:enqueue(spec) end, build = build, mode = mode,
             now = function() return C4:GetTime() end,
             notify = function(kind, data) notes[#notes + 1] = { kind = kind, value = data.value,
                                                                 reason = data.reason, t = now() } end }
end
function heartbeat()
  q:enqueue{ payload = '[{"cmd":"R0103","param0":0,"param1":0,"param2":0}]', class = 'POLL', retries = 0 }
end
"""


class TestStateWithQueue(RuntimeTestCase):
    """What the wall ends up showing. H2Sim busy windows: W0605 300 ms, W0409 200 ms."""

    def make(self, settle=350, mode="Confirmed", **sim_kwargs):
        self.sim = H2Sim(**sim_kwargs)
        self.env = self.lib_env(sim=self.sim, xml_path=None)
        self.env.execute(GLUE)
        self.env.execute("setup(%d, %r)" % (settle, mode))
        return self.env

    def wire(self):
        """[(cmd, value)] the simulator received, in order (value: preset no. / black / level)."""
        out = []
        for rec in self.sim.received:
            obj = json.loads(rec["payload"])[0]
            cmd = obj["cmd"]
            if cmd == "W0605":
                out.append((cmd, obj["presetId"] + 1))
            elif cmd == "W0409":
                out.append((cmd, obj["type"] == 0))
            elif cmd == "W0410":
                out.append((cmd, obj["brightness"]))
            else:
                out.append((cmd, None))
        return out

    def notes(self):
        return [(n["kind"], n.get("value"), n.get("reason")) for n in
                lua_to_py(self.env.eval("notes"), empty=list)]

    def test_selecting_a_source_on_a_black_wall_loads_then_unblacks(self):
        env = self.make()
        self.sim.ftb = True
        env.execute("s:setTarget({preset = 3, black = false}, {dirty = true})")
        env.advance(2000)
        self.assertEqual(self.wire(), [("W0605", 3), ("W0409", False)])
        self.assertEqual((self.sim.current_preset, self.sim.ftb), (2, False))
        self.assertEqual(self.notes(), [("preset", 3, None), ("ftb", False, None)])
        self.assertEqual([r["status"] for r in self.sim.received], ["ok", "ok"])

    def test_room_off_after_a_queued_unblack_only_blacks(self):
        env = self.make()
        env.execute("s:setTarget({preset = 3, black = false}, {dirty = true})")
        env.execute("s:setTarget({black = true}, {dirty = true, origin = 'power'})")
        env.advance(3000)
        self.assertEqual(self.wire(), [("W0605", 3), ("W0409", True)])
        self.assertTrue(self.sim.ftb)
        self.assertEqual(self.notes(), [("preset", 3, None), ("ftb", True, None)])

    def test_room_off_while_the_unblack_is_in_flight_ends_black(self):
        env = self.make()
        env.execute("s:setTarget({black = false}, {dirty = true})")
        env.advance(1)
        env.execute("s:setTarget({black = true}, {dirty = true})")
        env.advance(3000)
        self.assertEqual(self.wire(), [("W0409", False), ("W0409", True)])
        self.assertTrue(self.sim.ftb)
        self.assertEqual(self.notes(), [("ftb", True, None)])     # the stale un-black ack is silent

    def test_new_source_while_room_off_waits_behind_a_poll(self):
        env = self.make()
        env.execute("heartbeat()")                                # R0103 in flight
        env.execute("s:setTarget({black = true}, {dirty = true, origin = 'power'})")
        env.execute("s:setTarget({preset = 6, black = false}, {dirty = true})")
        env.advance(3000)
        self.assertEqual(self.wire(), [("R0103", None), ("W0605", 6), ("W0409", False)])
        self.assertEqual((self.sim.current_preset, self.sim.ftb), (5, False))
        self.assertEqual(self.notes(), [("preset", 6, None), ("ftb", False, None)])

    def test_brightness_goes_last(self):
        env = self.make()
        env.execute("heartbeat()")
        env.execute("s:setTarget({brightness = 30}, {dirty = true})")
        env.execute("s:setTarget({preset = 2, black = false}, {dirty = true})")
        env.advance(3000)
        self.assertEqual(self.wire(), [("R0103", None), ("W0605", 2), ("W0409", False), ("W0410", 30)])
        self.assertEqual(self.sim.brightness, 30)

    def test_missing_preset_is_reported_and_not_retried(self):
        env = self.make()
        env.execute("s:setTarget({preset = 5, black = false}, {dirty = true})")   # presetId 4 is missing
        env.advance(8000)
        self.assertEqual(self.wire(), [("W0605", 5), ("W0409", False)])
        self.assertEqual(self.notes(), [("failed", 5, "error"), ("ftb", False, None)])
        env.execute("s:onOffline() s:onOnline()")
        env.advance(3000)
        self.assertEqual(len(self.sim.received), 2)

    def test_pending_commands_replay_when_the_h2_returns(self):
        env = self.make(offline=True)
        env.execute("s:setTarget({preset = 3, black = false}, {dirty = true})")
        env.advance(15000)
        self.assertEqual(self.notes(), [("failed", 3, "timeout"), ("failed", False, "timeout")])
        self.assertEqual(self.sim.cmds(), ["W0605"] * 3 + ["W0409"] * 3)
        env.execute("s:onOffline()")
        self.sim.offline = False
        self.assertEqual(lua_to_py(env.eval("s:onOnline()"), empty=list), ["preset", "black"])
        env.advance(3000)
        self.assertEqual(self.wire()[-2:], [("W0605", 3), ("W0409", False)])
        self.assertEqual((self.sim.current_preset, self.sim.ftb), (2, False))
        self.assertEqual(self.notes()[-2:], [("preset", 3, None), ("ftb", False, None)])

    def test_optimistic_mode_with_no_replies(self):
        env = self.make(mode="Optimistic", drop_replies=True)
        env.execute("s:setTarget({preset = 3, black = false}, {dirty = true})")
        self.assertEqual(self.notes(), [("preset", 3, None), ("ftb", False, None)])
        env.advance(15000)
        self.assertEqual(len(self.notes()), 2)                    # no failures reported
        self.assertEqual((self.sim.current_preset, self.sim.ftb), (2, False))
        before = len(self.sim.received)
        env.execute("s:setTarget({brightness = 50}, {dirty = true})")
        env.advance(10000)
        self.assertEqual({c for c, _ in self.wire()[before:]}, {"W0410"})   # nothing else re-sent

    def test_unsupported_brightness_fails_cleanly(self):
        env = self.make(brightness_supported=False)
        env.execute("s:setTarget({brightness = 50}, {dirty = true})")
        env.advance(3000)
        self.assertEqual(self.notes(), [("failed", 50, "error")])
        self.assertEqual(self.sim.count("W0410"), 1)
        env.assert_clean()


#: The three modules wired the way driver.lua composes them, with the real util.lua
#: (tracked timers, logging) and h2proto.lua (builders, decoding, reply readers).
FULL_STACK = r"""
U = require("lib.util")
P = require("lib.h2proto")
Q = require("lib.queue")
T = require("lib.transport")
S = require("lib.state")
u = U.new(C4)
notes, stray = {}, 0
local function jsonDecode(s) return C4:JsonDecode(s) end
transport = T.new(C4, u, { onDatagram = function(data, from)
  local objects = P.parseDatagram(data, jsonDecode)
  for _, obj in ipairs(objects) do
    if q:onReply(obj, data) == "stray" then stray = stray + 1 end
  end
end })
q = Q.new{ send = function(p) return transport:send(p) end, timer = u.timer, now = u.nowMs, log = u.log,
           shapeOf = P.shapeOf, cmdOf = P.cmdOf, ackOf = P.ackOf, settleMs = 350 }
DEV, SCREEN, INVERTED = 0, 0, false
s = S.new{ send = function(spec) spec.retries = 2 return q:enqueue(spec) end, log = u.log, now = u.nowMs,
           build = { preset = function(n) return P.loadPreset(DEV, SCREEN, n - 1) end,
                     ftb = function(black) return P.ftb(DEV, SCREEN, P.ftbTypeFor(black, INVERTED)) end,
                     brightness = function(l) return P.brightness(DEV, SCREEN, l) end },
           notify = function(kind, data) notes[#notes + 1] = { kind = kind, value = data.value,
                                                                reason = data.reason } end }
function ReceivedFromNetwork(b, p, d, from) transport:onNetworkData(b, p, d, from) end
function OnConnectionStatusChanged(b, p, st) transport:onConnectionStatus(b, p, st) end
transport:configure("Network Binding", C4:GetBindingAddress(6001))
"""


class TestFullStackWiring(RuntimeTestCase):
    """util + transport + queue + h2proto + state against a quirky simulator."""

    def setUp(self):
        from tests.harness import SRC_DIR
        for name in ("util.lua", "h2proto.lua"):
            if not (SRC_DIR / "lib" / name).exists():
                self.skipTest("src/lib/%s not written yet" % name)
        self.sim = H2Sim(space_in_ack=True, omit_cmd_in_reads=True, spaced_keys=True, echo_screen_id=True)
        self.sim.ftb = True
        self.env = self.lib_env(sim=self.sim, xml_path=None)
        self.env.execute(FULL_STACK)

    def test_source_selection_and_discovery_through_every_module(self):
        env = self.env
        env.execute("s:setTarget({preset = 3, black = false}, {dirty = true, origin = 'user'})")
        env.execute("local j = P.presetList(DEV, SCREEN) j.class = 'POLL' q:enqueue(j)")
        env.advance(5000)
        self.assertEqual(self.sim.cmds(), ["W0605", "W0409", "R0600"])
        self.assertEqual([r["status"] for r in self.sim.received], ["ok", "ok", "ok"])
        self.assertEqual((self.sim.current_preset, self.sim.ftb), (2, False))
        notes = [(n["kind"], n.get("value")) for n in lua_to_py(env.eval("notes"), empty=list)]
        self.assertEqual(notes, [("preset", 3), ("ftb", False)])
        stats = lua_to_py(env.eval("q:stats()"))
        self.assertEqual((stats["acked"], stats["errors"], stats["timeouts"], stats["stray"]), (3, 0, 0, 0))
        self.assertEqual(lua_to_py(env.eval("transport:counters()"))["received"], 3)
        self.assertEqual(env.eval("stray"), 0)
        # Every timer went through util's tracker; only the transport's 5 s NetConnect
        # fallback was still pending, and it has fired by now.
        self.assertEqual(env.eval("u.timerCount()"), 0)
        self.assertEqual([lua_to_py(c["args"], empty=list) for c in env.calls("NetConnect")], [[6001, 6000, "UDP"]])
        env.assert_clean()

    def test_inverted_ftb_polarity_and_cancel_all_timers(self):
        env = self.env
        env.execute("INVERTED = true")
        env.execute("s:setTarget({black = true}, {dirty = true, origin = 'power'})")
        env.advance(10)
        self.assertEqual(json.loads(self.sim.payloads()[-1])[0]["type"], 1)   # inverted: black = 1
        self.assertFalse(self.sim.ftb)                   # the sim itself uses standard polarity
        env.execute("s:setTarget({preset = 2}, {dirty = true})")
        self.assertGreater(env.eval("u.timerCount()"), 0)
        env.execute("u.cancelAllTimers() q:clear('destroyed') transport:stop()")
        self.assertEqual(env.active_timers(), 0)
        env.assert_clean()


if __name__ == "__main__":
    import unittest
    unittest.main()
