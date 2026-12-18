"""Unit tests for src/lib/util.lua (SPEC.md section 4, util.lua).

Runs on every runtime in RUNTIMES (Lua 5.1 and LuaJIT 2.1) through the harness's
lib mode: the C4 shim, simulated clock and persist store, no driver.
"""

import unittest

from tests.harness import RuntimeTestCase, lua_to_py


def utf8(text):
    """Python text -> the exact UTF-8 bytes a Lua string would hold."""
    return text.encode("utf-8")


class UtilCase(RuntimeTestCase):
    """Common set-up: a lib env with U (module) and u (instance bound to C4)."""

    def setUp(self):
        self.env = self.lib_env(sim=None, xml_path=None)
        self.env.execute("U = require('lib.util'); u = U.new(C4)")
        self.U = self.env.eval("U")
        self.u = self.env.eval("u")

    def tearDown(self):
        self.env.assert_clean()

    def lua(self, expr):
        return self.env.eval(expr)


# --------------------------------------------------------------------------- #
# Pure string helpers
# --------------------------------------------------------------------------- #

class TestTrimSplit(UtilCase):

    def test_trim(self):
        trim = self.U.trim
        self.assertEqual(trim("  a b  "), "a b")
        self.assertEqual(trim("\t\r\n x \v\f"), "x")
        self.assertEqual(trim(""), "")
        self.assertEqual(trim("   "), "")
        self.assertEqual(trim("x"), "x")
        self.assertEqual(self.lua("U.trim(nil)"), "")
        self.assertEqual(self.lua("U.trim(42)"), "42")

    def test_trim_keeps_utf8_continuation_bytes(self):
        # "à" is C3 A0: 0xA0 must never be treated as a (Latin-1) space.
        self.assertEqual(self.U.trim(utf8(" à ")), "à")
        self.assertEqual(self.U.trim(utf8("\u00a0x")), "\u00a0x")

    def test_trim_long_whitespace_is_fast_and_correct(self):
        s = "a" + " " * 50000 + "b" + " " * 50000
        self.assertEqual(self.U.trim(s), "a" + " " * 50000 + "b")

    def test_split(self):
        split = lambda *a: lua_to_py(self.U.split(*a), empty=list)
        self.assertEqual(split("a,b,c"), ["a", "b", "c"])
        self.assertEqual(split("a,,b,"), ["a", "", "b", ""])
        self.assertEqual(split(" 3, 4 ,7"), [" 3", " 4 ", "7"])
        self.assertEqual(split(""), [])
        self.assertEqual(lua_to_py(self.lua("U.split(nil)"), empty=list), [])
        self.assertEqual(split("abc"), ["abc"])

    def test_split_separator_is_plain_text(self):
        split = lambda *a: lua_to_py(self.U.split(*a), empty=list)
        self.assertEqual(split("a.b.c", "."), ["a", "b", "c"])
        self.assertEqual(split("a%b", "%"), ["a", "b"])
        self.assertEqual(split("a - b - c", " - "), ["a", "b", "c"])
        self.assertEqual(split("a,b", ""), ["a", "b"])   # empty separator -> ","


class TestLeadingInt(UtilCase):

    def test_values(self):
        li = self.U.leadingInt
        self.assertEqual(li("3 - Quad View"), 3)
        self.assertEqual(li("12"), 12)
        self.assertEqual(li("  7 - x"), 7)
        self.assertEqual(li("128abc"), 128)
        self.assertEqual(li("0"), 0)
        self.assertEqual(li("007 - Bond"), 7)
        self.assertIsNone(li("(none)"))
        self.assertIsNone(li("(last used)"))
        self.assertIsNone(li(""))
        self.assertIsNone(li("-5"))
        self.assertIsNone(li("x3"))

    def test_hex_and_exponents_are_not_numbers_here(self):
        li = self.U.leadingInt
        self.assertEqual(li("0x10"), 0)
        self.assertEqual(li("1e3 - x"), 1)

    def test_number_and_nil_arguments(self):
        self.assertEqual(self.lua("U.leadingInt(5)"), 5)
        self.assertEqual(self.lua("U.leadingInt(5.9)"), 5)
        self.assertIsNone(self.lua("U.leadingInt(-1)"))
        self.assertIsNone(self.lua("U.leadingInt(0/0)"))
        self.assertIsNone(self.lua("U.leadingInt(nil)"))
        self.assertIsNone(self.lua("U.leadingInt({})"))


class TestSanitizeName(UtilCase):

    def san(self, value, *args):
        return self.U.sanitizeName(value, *args)

    def test_commas_and_whitespace(self):
        self.assertEqual(self.san("Apple TV, Full"), "Apple TV Full")
        self.assertEqual(self.san(",,a,,b,,"), "a b")
        self.assertEqual(self.san("  Quad \t\n  View  "), "Quad View")
        self.assertEqual(self.san("a\0b\x7fc\x01d"), "a b c d")
        self.assertEqual(self.san(""), "")
        self.assertEqual(self.san(" , \t"), "")
        self.assertEqual(self.lua("U.sanitizeName(nil)"), "")
        self.assertEqual(self.lua("U.sanitizeName(12)"), "12")

    def test_truncates_to_40_characters_by_default(self):
        self.assertEqual(self.san("x" * 60), "x" * 40)
        self.assertEqual(self.san("x" * 40), "x" * 40)
        self.assertEqual(self.san("x" * 39), "x" * 39)

    def test_truncates_on_code_point_boundaries(self):
        cjk = "大屏幕预设" * 10                        # 50 three-byte characters
        out = self.san(utf8(cjk))
        self.assertEqual(out, cjk[:40])
        self.assertEqual(len(utf8(out)), 120)
        emoji = "😀" * 45                              # four-byte characters
        self.assertEqual(self.san(utf8(emoji)), "😀" * 40)
        mixed = "Café Mode " + "é" * 40
        self.assertEqual(self.san(utf8(mixed)), mixed[:40])

    def test_custom_limit_and_trailing_space_after_cut(self):
        self.assertEqual(self.san("Quad View Left", 5), "Quad")    # cut lands after a space
        self.assertEqual(self.san(utf8("ééé"), 2), "éé")
        self.assertEqual(self.san("abc", 0), "")
        self.assertEqual(self.san("abc", -3), "")

    def test_invalid_utf8_is_dropped(self):
        # A name cut in the middle of a character, stray continuation bytes,
        # overlong forms and surrogates never reach a Control4 list.
        self.assertEqual(self.san(b"Caf\xc3"), "Caf")
        self.assertEqual(self.san(b"a\x80b\xbfc"), "abc")
        self.assertEqual(self.san(b"\xc0\xafx\xe0\x80\x80y"), "xy")
        self.assertEqual(self.san(b"s\xed\xa0\x80t"), "st")
        self.assertEqual(self.san(b"\xf4\x90\x80\x80z\xf5\x80\x80\x80"), "z")
        self.assertEqual(self.san(b"\xff\xfe" + utf8("ok")), "ok")

    def test_idempotent(self):
        samples = ["  a,,b  c ", "x" * 80, "大屏幕预设" * 12, "Quad View Left", "é" * 39 + " z"]
        for s in samples:
            once = self.san(utf8(s))
            self.assertEqual(self.san(utf8(once)), once, s)

    def test_utf8_helpers(self):
        self.assertEqual(self.U.utf8Len(utf8("aé大😀")), 4)
        self.assertEqual(self.U.utf8Len(b"a\xffb"), 2)
        self.assertEqual(self.lua("U.utf8Len(nil)"), 0)
        out, n = self.U.utf8Truncate(utf8("aé大😀b"), 3)
        self.assertEqual((out, n), ("aé大", 3))
        out, n = self.U.utf8Truncate(utf8("ab"), 10)
        self.assertEqual((out, n), ("ab", 2))
        seq = self.U.utf8SeqLen
        self.assertEqual(seq(b"a", 1), 1)
        self.assertEqual(seq(utf8("é"), 1), 2)
        self.assertEqual(seq(utf8("大"), 1), 3)
        self.assertEqual(seq(utf8("😀"), 1), 4)
        for bad in (b"\x80", b"\xc1\x81", b"\xe0\x9f\x80", b"\xed\xa0\x80", b"\xf0\x8f\x80\x80",
                    b"\xf4\x90\x80\x80", b"\xf8", b"\xe4\xb8"):
            self.assertIsNone(seq(bad, 1), bad)


# --------------------------------------------------------------------------- #
# Instance: logging, persistence, time, timers
# --------------------------------------------------------------------------- #

class TestLogging(UtilCase):

    def test_quiet_unless_debug_but_errors_always_reach_errorlog(self):
        self.u.log("info", "hello %d", 1)
        self.u.log("debug", "dbg")
        self.u.log("warn", "careful")
        self.assertEqual(self.env.prints(), [])
        self.u.log("error", "bad %s", "thing")
        self.assertEqual(self.env.error_logs(), ["NovaStar H2: bad thing"])
        self.assertEqual(self.env.prints(), [])

    def test_debug_mode_prints_every_level(self):
        self.assertFalse(self.u.isDebug())
        self.u.setDebug(True)
        self.assertTrue(self.u.isDebug())
        for level in ("error", "warn", "info", "debug"):
            self.u.log(level, "%s message", level)
        prints = self.env.prints()
        self.assertEqual(len(prints), 4)
        for line, tag in zip(prints, ("ERROR", "WARN", "INFO", "DEBUG")):
            self.assertIn("[NovaStar H2] %s: %s message" % (tag, tag.lower()), line)
        self.assertRegex(prints[0], r"^\d\d:\d\d:\d\d ")
        self.assertEqual(len(self.env.error_logs()), 1)
        self.u.setDebug(False)
        self.u.log("info", "silent")
        self.assertEqual(len(self.env.prints()), 4)

    def test_bad_format_never_raises(self):
        self.u.setDebug(True)
        self.assertEqual(self.u.log("info", "100% done"), "100% done")      # no args: verbatim
        msg = self.u.log("info", "%d presets", "many")                     # wrong type
        self.assertIn("many", msg)
        msg = self.u.log("info", "%s and %s", "one")                       # missing arg
        self.assertIn("one", msg)
        self.assertEqual(self.lua("u.log('info', nil)"), "nil")
        self.assertEqual(self.lua("u.log('info', 'v=%s', nil)"), "v=nil")

    def test_log_is_allowed_during_driver_init(self):
        # OnDriverInit may only call print and ErrorLog/DebugLog: util.new and
        # u.log must stay inside that rule.
        self.env.execute("""
            C4SHIM.inInit = true
            local u2 = require('lib.util').new(C4)
            u2.setDebug(true)
            u2.log('error', 'during init %d', 1)
            u2.log('info', 'info during init')
            C4SHIM.inInit = false
        """)
        self.assertEqual(self.env.violations(), [])
        self.assertEqual(self.env.error_logs(), ["NovaStar H2: during init 1"])


class TestPersistence(UtilCase):

    def test_round_trip_and_default(self):
        self.assertEqual(self.u.persistGet("missing", "dflt"), "dflt")
        self.assertIsNone(self.lua("u.persistGet('missing')"))
        self.assertTrue(self.lua("u.persistSet('k', {a = 1, list = {1, 2}, s = 'x'})"))
        self.assertEqual(lua_to_py(self.lua("u.persistGet('k')")), {"a": 1, "list": [1, 2], "s": "x"})
        self.assertEqual(self.env.persisted("k"), {"a": 1, "list": [1, 2], "s": "x"})
        self.assertTrue(self.u.persistSet("n", 5))
        self.assertEqual(self.u.persistGet("n", 0), 5)
        self.assertTrue(self.lua("u.persistSet('b', false)"))
        self.assertIs(self.lua("u.persistGet('b', true)"), False)   # false is a value, not "missing"

    def test_nil_deletes(self):
        self.u.persistSet("k", "v")
        self.assertTrue(self.lua("u.persistSet('k', nil)"))
        self.assertEqual(self.u.persistGet("k", "gone"), "gone")
        self.assertIsNone(self.env.persisted("k"))

    def test_failures_are_contained(self):
        self.env.execute("""
            rawset(C4, 'PersistGetValue', function() error('db locked') end)
            rawset(C4, 'PersistSetValue', function() error('db full') end)
            rawset(C4, 'PersistDeleteValue', function() error('db gone') end)
        """)
        self.assertEqual(self.u.persistGet("k", "dflt"), "dflt")
        self.assertFalse(self.u.persistSet("k", "v"))
        self.assertFalse(self.lua("u.persistSet('k', nil)"))


class TestTimeAndTimers(UtilCase):

    def setUp(self):
        super().setUp()
        self.env.execute("fired = {} ; function mark(x) fired[#fired + 1] = x .. '@' .. (C4:GetTime() - T0) end")
        self.env.execute("T0 = C4:GetTime()")

    def fired(self):
        return lua_to_py(self.lua("fired"), empty=list)

    def test_now_follows_the_clock(self):
        t0 = self.u.nowMs()
        self.assertEqual(t0, self.env.now)
        self.env.advance(1234)
        self.assertEqual(self.u.nowMs(), t0 + 1234)

    def test_one_shot_fires_once_and_is_untracked(self):
        self.env.execute("h = u.timer(100, function(handle) mark('a'); same = (handle == h) end)")
        self.assertEqual(self.u.timerCount(), 1)
        self.env.advance(99)
        self.assertEqual(self.fired(), [])
        self.env.advance(1)
        self.assertEqual(self.fired(), ["a@100"])
        self.assertTrue(self.lua("same"))
        self.assertEqual(self.u.timerCount(), 0)
        self.assertEqual(self.env.active_timers(), 0)
        self.env.execute("h:Cancel(); h:Cancel()")   # harmless after firing
        self.env.advance(1000)
        self.assertEqual(self.fired(), ["a@100"])

    def test_repeating_timer_gets_skips_and_cancels_itself(self):
        self.env.execute("""
            n = 0
            h = u.timer(50, function(handle, skips)
              n = n + 1
              mark('r' .. tostring(skips))
              if n == 3 then handle:Cancel() end
            end, true)
        """)
        self.env.advance(1000)
        self.assertEqual(self.fired(), ["r0@50", "r0@100", "r0@150"])
        self.assertEqual(self.u.timerCount(), 0)
        self.assertEqual(self.env.active_timers(), 0)

    def test_cancel_before_fire(self):
        self.env.execute("h = u.timer(100, function() mark('x') end); h:Cancel()")
        self.env.advance(500)
        self.assertEqual(self.fired(), [])
        self.assertEqual(self.u.timerCount(), 0)

    def test_cancel_all_timers(self):
        self.env.execute("""
            u.timer(100, function() mark('a') end)
            u.timer(200, function() mark('b') end, true)
            u.timer(300, function() mark('c') end)
        """)
        self.env.advance(150)
        self.assertEqual(self.fired(), ["a@100"])
        self.assertEqual(self.u.timerCount(), 2)
        self.assertEqual(self.u.cancelAllTimers(), 2)
        self.env.advance(5000)
        self.assertEqual(self.fired(), ["a@100"])
        self.assertEqual(self.env.active_timers(), 0)
        self.assertEqual(self.u.cancelAllTimers(), 0)

    def test_callback_may_cancel_all_including_itself(self):
        self.env.execute("""
            u.timer(100, function() mark('rep'); u.cancelAllTimers() end, true)
            u.timer(500, function() mark('never') end)
        """)
        self.env.advance(2000)
        self.assertEqual(self.fired(), ["rep@100"])
        self.assertEqual(self.env.active_timers(), 0)

    def test_timers_created_in_callbacks_are_tracked(self):
        self.env.execute("""
            u.timer(100, function() mark('outer'); u.timer(100, function() mark('inner') end) end)
        """)
        self.env.advance(150)
        self.assertEqual(self.u.timerCount(), 1)
        self.env.advance(100)
        self.assertEqual(self.fired(), ["outer@100", "inner@200"])
        self.assertEqual(self.u.timerCount(), 0)

    def test_zero_or_bad_delay_is_clamped(self):
        # C4:SetTimer requires a delay > 0; the shim flags anything else.
        self.env.execute("u.timer(0, function() mark('z') end); u.timer(nil, function() mark('n') end)")
        self.env.advance(1)
        self.assertEqual(sorted(self.fired()), ["n@1", "z@1"])
        self.assertEqual(self.env.violations(), [])

    def test_missing_callback_is_rejected_up_front(self):
        self.env.execute("ok, err = pcall(u.timer, 100, nil)")
        self.assertFalse(self.lua("ok"))
        self.assertIn("callback", self.lua("err"))
        self.assertEqual(self.u.timerCount(), 0)
        self.assertEqual(self.env.active_timers(), 0)

    def test_failing_one_shot_is_still_untracked(self):
        self.env.shim["raiseErrors"] = False
        self.env.execute("u.timer(10, function() error('boom') end)")
        self.env.advance(10)
        self.assertEqual(self.u.timerCount(), 0)
        errors = self.env.lua_errors()
        self.assertEqual(len(errors), 1)
        self.assertIn("boom", errors[0])
        self.env.shim.luaErrors = self.env.lua.table()   # expected; keep tearDown clean


class TestModuleHygiene(UtilCase):

    def test_no_globals_and_no_c4_calls_on_load(self):
        self.env.execute("""
            package.loaded['lib.util'] = nil
            leaked = {}
            before = {}
            for k in pairs(_G) do before[k] = true end
            C4SHIM.inInit = true            -- any C4 call would be a violation
            local U = require('lib.util')
            local inst = U.new(C4)
            C4SHIM.inInit = false
            for k in pairs(_G) do if not before[k] then leaked[#leaked + 1] = k end end
        """)
        self.assertEqual(lua_to_py(self.lua("leaked"), empty=list), [])
        self.assertEqual(self.env.violations(), [])

    def test_instance_exposes_spec_api(self):
        for name in ("log", "setDebug", "trim", "split", "leadingInt", "sanitizeName",
                     "persistGet", "persistSet", "nowMs", "timer", "cancelAllTimers"):
            self.assertEqual(self.lua("type(u.%s)" % name), "function", name)


if __name__ == "__main__":
    unittest.main()
