"""Self-test of the test harness itself (no driver code involved).

Covers the C4 shim (clock, timers, init guard, records, JSON, persistence), the
lupa converters, the Env network plumbing on every UDP transport, a tiny fake
driver run through the full Env life cycle, and the H2 simulator's behaviours
(SPEC.md section 7), including its real-UDP CLI.
"""

import json
import os
import socket
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

from tests.harness import RUNTIMES, Env, H2Sim, RuntimeTestCase, lua_to_py, new_runtime, py_to_lua
from tests.harness.env import TOOLS_DIR, LibEnv

R0118 = '[{"cmd":"R0118","param0":0}]'


def w0605(preset, screen=0, dev=0):
    return '[{"cmd":"W0605","deviceId":%d,"screenId":%d,"presetId":%d}]' % (dev, screen, preset)


def reply_objs(replies):
    """Decode the single datagram returned by H2Sim.handle()."""
    assert len(replies) == 1, replies
    return json.loads(replies[0][1].decode("utf-8"))


# --------------------------------------------------------------------------- #
# Shim: clock and timers
# --------------------------------------------------------------------------- #

class TestShimTimers(RuntimeTestCase):

    def setUp(self):
        self.env = self.lib_env(sim=None)
        self.env.execute("log = {} ; function mark(x) log[#log + 1] = x .. '@' .. (C4:GetTime() - T0) end")
        self.env.execute("T0 = C4:GetTime()")

    def log(self):
        return lua_to_py(self.env.eval("log"), empty=list)

    def test_runtime_is_the_requested_one(self):
        version = self.env.version()
        if self.runtime == "luajit21":
            self.assertTrue(version.startswith("LuaJIT 2.1"), version)
        else:
            self.assertEqual(version, "Lua 5.1")
            self.assertIsNone(self.env.eval("jit"))

    def test_one_shot_fires_once_at_due_time(self):
        self.env.execute("C4:SetTimer(250, function(t) mark('a') end)")
        self.env.advance(249)
        self.assertEqual(self.log(), [])
        self.env.advance(1)
        self.assertEqual(self.log(), ["a@250"])
        self.env.advance(10000)
        self.assertEqual(self.log(), ["a@250"])
        self.assertEqual(self.env.active_timers(), 0)

    def test_repeating_timer_and_cancel(self):
        self.env.execute("""
            rt = C4:SetTimer(100, function(t, skips)
              mark('r' .. skips)
              if C4:GetTime() - T0 >= 300 then t:Cancel() end
            end, true)
        """)
        self.env.advance(1000)
        self.assertEqual(self.log(), ["r0@100", "r0@200", "r0@300"])
        self.assertEqual(self.env.active_timers(), 0)
        self.env.execute("rt:Cancel()")  # cancelling twice is harmless

    def test_cancel_before_fire(self):
        self.env.execute("local t = C4:SetTimer(100, function() mark('x') end); t:Cancel()")
        self.env.advance(500)
        self.assertEqual(self.log(), [])

    def test_time_order_and_creation_order_ties(self):
        self.env.execute("""
            C4:SetTimer(300, function() mark('c') end)
            C4:SetTimer(100, function() mark('a') end)
            C4:SetTimer(100, function() mark('b') end)
        """)
        self.env.advance(1000)
        self.assertEqual(self.log(), ["a@100", "b@100", "c@300"])

    def test_timers_created_by_callbacks_fire_in_the_same_advance(self):
        self.env.execute("""
            C4:SetTimer(100, function()
              mark('a')
              C4:SetTimer(50, function()
                mark('b')
                C4:SetTimer(25, function() mark('c') end)
                C4:SetTimer(500, function() mark('late') end)
              end)
            end)
            C4:SetTimer(160, function() mark('d') end)
        """)
        self.env.advance(200)
        self.assertEqual(self.log(), ["a@100", "b@150", "d@160", "c@175"])
        self.assertEqual(self.env.now - int(self.env.eval("T0")), 200)
        self.env.advance(500)
        self.assertEqual(self.log()[-1], "late@650")

    def test_callback_can_cancel_another_timer(self):
        self.env.execute("""
            victim = C4:SetTimer(200, function() mark('victim') end, true)
            C4:SetTimer(150, function() victim:Cancel(); mark('killer') end)
        """)
        self.env.advance(1000)
        self.assertEqual(self.log(), ["killer@150"])

    def test_repeating_timer_interleaves_with_one_shots(self):
        self.env.execute("""
            C4:SetTimer(100, function(t) mark('r') end, true)
            C4:SetTimer(250, function() mark('o') end)
        """)
        self.env.advance(300)
        self.assertEqual(self.log(), ["r@100", "r@200", "o@250", "r@300"])
        self.assertEqual(self.env.active_timers(), 1)

    def test_long_run_with_churning_timers(self):
        # Two simulated hours of a 1 s tick that arms and cancels one-shot timers,
        # like a poll loop with per-command timeouts.
        self.env.execute("""
            fired, ticks = 0, 0
            C4:SetTimer(1000, function()
              ticks = ticks + 1
              local timeout = C4:SetTimer(800, function() fired = fired - 1000 end)
              C4:SetTimer(5, function() timeout:Cancel(); fired = fired + 1 end)
            end, true)
        """)
        self.env.advance(2 * 3600 * 1000)
        self.assertEqual(self.env.eval("ticks"), 7200)
        self.assertEqual(self.env.eval("fired"), 7199)       # the last tick's 5 ms timer is still pending
        self.assertEqual(self.env.active_timers(), 3)
        self.env.advance(5)
        self.assertEqual(self.env.eval("fired"), 7200)
        self.assertEqual(self.env.active_timers(), 1)

    def test_host_events_are_not_driver_timers(self):
        hits = []
        self.env.schedule(0, lambda: hits.append(self.env.now))
        self.assertEqual(self.env.active_timers(), 0)
        self.env.advance(0)  # due now -> fires on advance(0)
        self.assertEqual(hits, [self.env.now])

    def test_get_time_units_and_os_time_follow_the_clock(self):
        t0 = self.env.now
        self.env.advance(61000)
        self.assertEqual(self.env.eval("C4:GetTime()"), t0 + 61000)
        self.assertEqual(self.env.eval("C4:GetTime('s')"), (t0 + 61000) // 1000)
        self.assertEqual(self.env.eval("os.time()"), (t0 + 61000) // 1000)
        self.assertEqual(self.env.eval("os.date('!%H:%M:%S')"), "08:01:01")

    def test_bad_timer_delay_is_a_violation(self):
        with self.assertRaises(Exception):
            self.env.execute("C4:SetTimer(0, function() end)")
        self.assertIn("SetTimer: delay must be a number > 0, got 0", self.env.violations())

    def test_timer_callback_errors_reach_the_test(self):
        self.env.execute("C4:SetTimer(10, function() error('boom') end)")
        with self.assertRaises(Exception) as cm:
            self.env.advance(20)
        self.assertIn("boom", str(cm.exception))
        self.assertEqual(len(self.env.lua_errors()), 1)


# --------------------------------------------------------------------------- #
# Shim: C4 API surface
# --------------------------------------------------------------------------- #

class TestShimApi(RuntimeTestCase):

    def setUp(self):
        self.env = self.lib_env(sim=None, xml_path=None)

    def test_init_guard_blocks_everything_but_addvariable_and_logs(self):
        env = self.env
        env.shim["inInit"] = True
        env.execute("""
            C4:AddVariable('ONLINE', '0', 'BOOL', true, false)
            C4:ErrorLog('e') ; C4:DebugLog('d') ; print('p')
        """)
        for code in ("C4:SetTimer(10, function() end)", "C4:UpdateProperty('X', 'y')",
                     "C4:SendToNetwork(6001, 6000, 'x')", "C4:PersistGetValue('k')",
                     "C4:JsonDecode('[]')", "C4:GetBindingAddress(6001)", "C4:FireEvent('E')"):
            with self.assertRaises(Exception, msg=code):
                env.execute(code)
        env.shim["inInit"] = False
        self.assertEqual(len(env.violations()), 7)
        self.assertTrue(all("during OnDriverInit" in v for v in env.violations()))
        env.execute("C4:SetTimer(10, function() end)")  # fine after init

    def test_dot_call_is_rejected(self):
        with self.assertRaises(Exception):
            self.env.execute("C4.GetTime()")

    def test_unknown_api_is_nil_and_noted(self):
        self.assertIsNone(self.env.eval("C4.NoSuchThing"))
        self.assertIn("NoSuchThing", self.env.missing_apis())

    def test_records(self):
        env = self.env
        env.execute("""
            C4:SendToProxy(5001, 'INPUT_CHANGED', {INPUT = '1001'}, 'NOTIFY')
            C4:SendToProxy(5001, 'ON', {})
            C4:UpdateProperty('Connection Status', 'Online')
            C4:UpdatePropertyList('Screen', '1 - Main,2 - Side', '2 - Side')
            C4:SetPropertyAttribs('Power Off Preset', 1)
            C4:FireEvent('Device Online')
            C4:SetBindingStatus(6001, 'online')
            C4:SendToDevice(200, 'SELECT_VIDEO_DEVICE', {deviceid = 42})
            C4:ErrorLog('bad thing')
        """)
        self.assertEqual([(n.cmd, n.params) for n in env.notifies()],
                         [("INPUT_CHANGED", {"INPUT": "1001"}), ("ON", {})])
        self.assertEqual(env.notify_cmds(), ["INPUT_CHANGED", "ON"])
        self.assertEqual(env.prop("Connection Status"), "Online")
        self.assertEqual(env.prop("Screen"), "2 - Side")
        self.assertEqual(env.prop_list("Screen"), ["1 - Main", "2 - Side"])
        self.assertTrue(env.prop_hidden("Power Off Preset"))
        self.assertIsNone(env.prop_hidden("Screen"))
        self.assertEqual(env.events(), ["Device Online"])
        self.assertEqual(env.binding_status(6001), "online")
        self.assertEqual(env.to_device()[0].params, {"deviceid": 42})
        self.assertEqual(env.error_logs(), ["bad thing"])
        self.assertEqual(env.violations(), [])
        env.clear()
        self.assertEqual(env.notifies(), [])
        self.assertEqual(env.prop("Screen"), "2 - Side")  # state survives clear()

    def test_property_list_current_must_be_in_list(self):
        with self.assertRaises(Exception):
            self.env.execute("C4:UpdatePropertyList('Screen', 'a,b', 'c')")
        self.assertTrue(self.env.violations())

    def test_set_property_attribs_flag(self):
        with self.assertRaises(Exception):
            self.env.execute("C4:SetPropertyAttribs('Screen', 2)")

    def test_variables(self):
        env = self.env
        env.execute("""
            C4:AddVariable('ONLINE', '0', 'BOOL', true)
            C4:AddVariable('BRIGHTNESS', '-1', 'INT', true)
            C4:AddVariable('NAME', '', 'STRING', true)
            C4:SetVariable('ONLINE', '1')
            C4:SetVariable('BRIGHTNESS', '55')
        """)
        self.assertEqual([d.name for d in env.variable_defs()], ["ONLINE", "BRIGHTNESS", "NAME"])
        self.assertEqual([d.id for d in env.variable_defs()], [1001, 1002, 1003])
        self.assertEqual(env.var("ONLINE"), "1")
        self.assertEqual(env.var("BRIGHTNESS"), "55")
        self.assertEqual(env.eval("Variables.NAME"), "")
        for bad in ("C4:SetVariable('ONLINE', 'true')", "C4:SetVariable('BRIGHTNESS', '5.5')",
                    "C4:SetVariable('BRIGHTNESS', 5)", "C4:SetVariable('NOPE', '1')"):
            with self.assertRaises(Exception, msg=bad):
                env.execute(bad)
        self.assertEqual(len(env.violations()), 4)

    def test_device_lookups(self):
        env = self.env
        self.assertEqual(env.eval("C4:GetDeviceID()"), 100)
        proxies = lua_to_py(env.eval("C4:GetBoundConsumerDevices(C4:GetDeviceID(), 5001)"))
        self.assertEqual(proxies, {101: "NovaStar H2"})
        self.assertEqual(env.eval("(next(C4:GetBoundConsumerDevices(C4:GetDeviceID(), 5001)))"), 101)
        self.assertIsNone(env.eval("C4:GetBoundProviderDevice(101, 1003)"))
        env.bind_source(3, 42, "Apple TV")
        self.assertEqual(env.eval("C4:GetBoundProviderDevice(101, 1003)"), 42)
        self.assertEqual(env.eval("C4:GetDeviceDisplayName(42)"), "Apple TV")
        env.unbind_source(3)
        self.assertIsNone(env.eval("C4:GetBoundProviderDevice(101, 1003)"))
        self.assertEqual(env.eval("C4:RoomGetId()"), 200)
        self.assertEqual(env.eval("C4:GetVersionInfo().version"), "4.2.1.0")
        self.assertEqual(env.eval("C4:GetDriverConfigInfo('version')"), "1")
        self.assertEqual(env.eval("C4:GetBindingAddress(6001)"), "192.168.1.50")

    def test_persist_is_a_deep_copy(self):
        env = self.env
        env.execute("""
            local t = { presets = { [0] = 'Full', [3] = 'Quad' }, list = {1, 2} }
            C4:PersistSetValue('cache', t)
            t.presets[0] = 'CHANGED'
            got = C4:PersistGetValue('cache')
            got.list[1] = 99
        """)
        self.assertEqual(env.eval("got.presets[0]"), "Full")
        self.assertEqual(env.persisted("cache"), {"presets": {0: "Full", 3: "Quad"}, "list": [1, 2]})
        self.assertIsNone(env.eval("C4:PersistGetValue('missing')"))
        with self.assertRaises(Exception):
            env.execute("C4:PersistSetValue('bad', {f = function() end})")
        env.execute("C4:PersistDeleteValue('cache')")
        self.assertEqual(env.persisted(), {})

    def test_print_is_captured(self):
        self.env.execute("print('hello', 42, nil)")
        self.assertEqual(self.env.prints(), ["hello\t42\tnil"])


# --------------------------------------------------------------------------- #
# JSON hooks and converters
# --------------------------------------------------------------------------- #

class TestJsonAndConverters(RuntimeTestCase):

    def setUp(self):
        self.env = self.lib_env(sim=None, xml_path=None)

    def test_json_decode_shapes_like_control4(self):
        env = self.env
        text = (r'[{"cmd":"R0600","presets":[{"name":"A","presetId":0},'
                r'{"name":"Café 😀","presetId":7}],"x":null,"0":"zero"}]')
        env.eval("function(s) t = C4:JsonDecode(s) end")(text)
        self.assertEqual(env.eval("#t"), 1)
        self.assertEqual(env.eval("t[1].presets[2].presetId"), 7)
        self.assertEqual(env.eval("t[1].presets[2].name"), "Café 😀")
        self.assertEqual(env.eval("#t[1].presets[2].name"), len("Café 😀".encode("utf-8")))
        self.assertEqual(env.eval("type(t[1].x)"), "table")       # null -> empty table
        self.assertEqual(env.eval("next(t[1].x)"), None)
        self.assertEqual(env.eval("t[1]['0']"), "zero")            # object keys stay strings
        self.assertIsNone(env.eval("t[1][0]"))
        self.assertEqual(env.eval("C4:JsonDecode('{\"n\":null}', true).n == C4SHIM.JSON_NULL"), True)

    def test_json_decode_errors(self):
        env = self.env
        self.assertEqual(env.eval("(pcall(C4.JsonDecode, C4, '[{\"cmd\":'))"), False)
        self.assertEqual(env.eval("(pcall(C4.JsonDecode, C4, '[1][2]'))"), False)  # two arrays: invalid
        env.shim["jsonErrors"] = "nil"
        value, err = env.eval("C4:JsonDecode('[{')")
        self.assertIsNone(value)
        self.assertTrue(err)

    def test_injectable_decoder_for_pure_modules(self):
        decode = self.env.eval("C4SHIM.jsonDecode")
        table = decode('[{"cmd":"W0605","ack":"Ok"}]')
        self.assertEqual(lua_to_py(table), [{"cmd": "W0605", "ack": "Ok"}])
        self.assertEqual(self.env.eval("(pcall(C4SHIM.jsonDecode, '[{'))"), False)
        self.assertEqual(self.env.calls("JsonDecode"), [])  # not a recorded C4 call

    def test_json_encode(self):
        env = self.env
        self.assertEqual(json.loads(env.eval("C4:JsonEncode({a = {1, 2, 3}, b = 'x'})")),
                         {"a": [1, 2, 3], "b": "x"})
        self.assertEqual(env.eval("C4:JsonEncode('Bar')"), '{":string:":"Bar"}')

    def test_invalid_utf8_round_trips_byte_exact(self):
        env = self.env
        env.execute("s = 'abc\\226\\130'")  # a UTF-8 sequence cut in half
        s = env.eval("s")
        self.assertEqual(env.eval("function(x) return #x end")(s), 5)
        self.assertEqual(env.eval("function(x) return x == s end")(s), True)

    def test_converters(self):
        rt = new_runtime(self.runtime)
        value = {"a": [1, {"b": None}], "c": {1: "x", 3: "y"}, "d": [], "e": "é"}
        table = py_to_lua(rt, value)
        self.assertEqual(rt.eval("function(t) return #t.a, type(t.a[2].b), t.c[3], t.e end")(table),
                         (2, "table", "y", "é"))
        back = lua_to_py(table)
        self.assertEqual(back, {"a": [1, {"b": {}}], "c": {1: "x", 3: "y"}, "d": {}, "e": "é"})
        self.assertEqual(lua_to_py(py_to_lua(rt, []), empty=list), [])
        self.assertEqual(lua_to_py(py_to_lua(rt, {"k": None}, null="nil")), {})


# --------------------------------------------------------------------------- #
# Env network plumbing
# --------------------------------------------------------------------------- #

RECEIVER = """
    got = {}
    function ReceivedFromNetwork(binding, port, data, from)
      got[#got + 1] = { via = 'net', binding = binding, port = port, data = data, from = from, len = #data }
    end
    function OnServerDataIn(handle, data, address, port, id)
      got[#got + 1] = { via = 'server', handle = handle, data = data, from = address, port = port, id = id }
    end
    status = {}
    function OnConnectionStatusChanged(binding, port, s) status[#status + 1] = binding .. ':' .. s end
    function OnServerStatusChanged(port, s, id) status[#status + 1] = 'srv' .. port .. ':' .. s end
"""


class TestEnvNetwork(RuntimeTestCase):

    def make(self, **sim_kwargs):
        self.sim = H2Sim(**sim_kwargs)
        env = self.lib_env(sim=self.sim, xml_path=None)
        env.execute(RECEIVER)
        return env

    def got(self, env):
        return lua_to_py(env.eval("got"), empty=list)

    def test_round_trip_on_the_network_binding(self):
        env = self.make()
        env.execute("C4:SendToNetwork(6001, 6000, '%s')" % R0118)
        self.assertEqual(env.sent(), [R0118])
        self.assertEqual(env.tx(), [R0118])
        env.advance(4)
        self.assertEqual(self.got(env), [])           # 5 ms latency
        env.advance(1)
        got = self.got(env)
        self.assertEqual(len(got), 1)
        self.assertEqual((got[0]["binding"], got[0]["port"], got[0]["from"]), (6001, 6000, "192.168.1.50"))
        reply = json.loads(got[0]["data"])
        self.assertEqual(reply, [{"cmd": "R0118", "deviceId": 0, "ack": "Ok", "rate": 100}])

    def test_busy_window_drops_the_second_command(self):
        env = self.make()
        env.execute("C4:SendToNetwork(6001, 6000, '%s')" % w0605(2))
        env.advance(100)
        env.execute("C4:SendToNetwork(6001, 6000, '[{\"cmd\":\"R0103\",\"param0\":0,\"param1\":0,\"param2\":0}]')")
        env.advance(300)
        self.assertEqual([json.loads(g["data"])[0]["cmd"] for g in self.got(env)], ["W0605"])
        self.assertEqual([r["status"] for r in self.sim.received], ["ok", "busy"])
        self.assertEqual(self.sim.current_preset, 2)

    def test_wrong_ip_goes_nowhere(self):
        env = self.make()
        env.shim["ip"] = "192.168.1.99"
        env.execute("C4:SendToNetwork(6001, 6000, '%s')" % R0118)
        env.advance(100)
        self.assertEqual(self.got(env), [])
        self.assertEqual(env.sent(), [])
        self.assertEqual(env.tx(), [R0118])
        self.assertIn("no H2 at 192.168.1.99", env.drops[0].reason)

    def test_reply_to_6000_needs_a_socket_on_6000(self):
        env = self.make(reply_to_source=False)
        env.execute("C4:SendToNetwork(6001, 6000, '%s')" % R0118)  # ephemeral source port
        env.advance(50)
        self.assertEqual(self.got(env), [])
        self.assertIn("no socket on controller port 6000", env.drops[-1].reason)

        env.execute("""
            C4:CreateNetworkConnection(6100, '192.168.1.50', 'UDP')
            C4:NetPortOptions(6100, 6000, 'UDP', {AUTO_CONNECT = true, MONITOR_CONNECTION = false,
              KEEP_CONNECTION = true, SUPPRESS_CONNECTION_EVENTS = true, MIRROR_UDP_PORT = true})
            C4:NetConnect(6100, 6000, 'UDP')
        """)
        env.advance(20)
        self.assertEqual(lua_to_py(env.eval("status"), empty=list), ["6100:ONLINE"])
        self.assertEqual(env.endpoint(6100).local_port, 6000)
        env.execute("C4:SendToNetwork(6100, 6000, '%s')" % R0118)
        env.advance(50)
        got = self.got(env)
        self.assertEqual((got[0]["via"], got[0]["binding"]), ("net", 6100))

    def test_dynamic_connection_needs_netconnect(self):
        env = self.make()
        env.execute("""
            C4:CreateNetworkConnection(6100, '192.168.1.50', 'UDP')
            C4:NetPortOptions(6100, 6000, 'UDP', {MIRROR_UDP_PORT = false})
            C4:SendToNetwork(6100, 6000, '%s')
        """ % R0118)
        env.advance(50)
        self.assertEqual(self.got(env), [])
        self.assertIn("not connected", env.drops[-1].reason)
        self.assertNotEqual(env.endpoint(6100).local_port, 6000)
        env.execute("C4:NetConnect(6100, 6000, 'UDP'); C4:SendToNetwork(6100, 6000, '%s')" % R0118)
        env.advance(50)
        self.assertEqual([g["binding"] for g in self.got(env)], [6100])
        env.execute("C4:NetDisconnect(6100, 6000)")
        env.advance(50)
        self.assertEqual(lua_to_py(env.eval("status"), empty=list), ["6100:ONLINE", "6100:OFFLINE"])

    def test_udp_server_socket(self):
        env = self.make(reply_to_source=False)
        self.assertEqual(env.eval("C4:CreateServer(6000, '', true, 'h2')"), True)
        env.advance(20)
        self.assertEqual(lua_to_py(env.eval("status"), empty=list), ["srv6000:ONLINE"])
        env.execute("C4:ServerSend(6000, '%s', '192.168.1.50')" % R0118)
        env.advance(10)
        got = self.got(env)
        self.assertEqual((got[0]["via"], got[0]["from"], got[0]["port"], got[0]["id"]),
                         ("server", "192.168.1.50", 6000, "h2"))
        self.assertEqual(env.eval("C4:CreateServer(6000, '', true, 'again')"), (False, "Address already in use"))

    def test_inject_foreign_datagram_and_from_parameter(self):
        env = self.make()
        env.inject('[{"cmd":"R0118","ack":"Ok","rate":100}]', from_ip="10.0.0.9")
        self.assertEqual(self.got(env)[0]["from"], "10.0.0.9")

        quiet = self.lib_env(sim=H2Sim(), xml_path=None, include_from=False)
        quiet.execute(RECEIVER)
        quiet.execute("C4:SendToNetwork(6001, 6000, '%s')" % R0118)
        quiet.advance(10)
        self.assertNotIn("from", lua_to_py(quiet.eval("got"), empty=list)[0])

    def test_truncated_unicode_reply_reaches_lua_byte_exact(self):
        names = {i: "Écran %02d — café ☕ 😀" % i for i in range(40)}
        env = self.make(presets={0: names}, truncate_at=1024)
        env.execute("C4:SendToNetwork(6001, 6000, '[{\"cmd\":\"R0600\",\"param0\":0,\"param1\":0}]')")
        env.advance(10)
        got = self.got(env)
        self.assertEqual(got[0]["len"], 1024)
        self.assertEqual(env.eval("(pcall(C4.JsonDecode, C4, got[1].data))"), False)
        full = H2Sim(presets={0: names}).handle('[{"cmd":"R0600","param0":0,"param1":0}]', 0)[0][1]
        self.assertGreater(len(full), 1024)
        self.assertEqual(env.eval("function(x) return got[1].data == x end")(full[:1024]), True)

    def test_drop_replies_and_offline(self):
        env = self.make(drop_replies=True)
        env.execute("C4:SendToNetwork(6001, 6000, '%s')" % w0605(1))
        env.advance(50)
        self.assertEqual(self.got(env), [])
        self.assertEqual(self.sim.current_preset, 1)   # executed, reply lost
        self.sim.drop_replies = False
        self.sim.offline = True
        env.execute("C4:SendToNetwork(6001, 6000, '%s')" % w0605(3))
        env.advance(500)
        self.assertEqual(self.got(env), [])
        self.assertEqual(self.sim.current_preset, 1)   # offline: nothing executed


# --------------------------------------------------------------------------- #
# Env with a (fake) driver: life cycle, helpers, restart
# --------------------------------------------------------------------------- #

FAKE_XML = """<?xml version="1.0"?>
<devicedata>
  <version>7</version>
  <name>Fake Driver</name>
  <config>
    <properties>
      <property><name>Status</name><type>STRING</type><readonly>true</readonly><default>Init</default></property>
      <property><name>Mode</name><type>LIST</type><items><item>Show</item><item>Hide</item></items><default>Show</default></property>
      <property><name>Choice</name><type>DYNAMIC_LIST</type><default>(none)</default></property>
      <property><name>Level</name><type>RANGED_INTEGER</type><minimum>1</minimum><maximum>8</maximum><default>8</default></property>
    </properties>
  </config>
  <events>
    <event><id>1</id><name>Preset Recalled</name><description>When NAME recalls a preset</description></event>
  </events>
</devicedata>
"""

FAKE_DRIVER = r"""
local pendingInput
function OnDriverInit(dit)
  C4:AddVariable("ONLINE", "0", "BOOL", true, false)
  C4:AddVariable("COUNT", "0", "INT", true, false)
  INIT = dit
end

function OnDriverLateInit(dit)
  LATE = dit
  C4:UpdateProperty("Status", "Ready " .. C4:GetDriverConfigInfo("version"))
  C4:UpdatePropertyList("Choice", "(none),1 - A,2 - B", Properties["Choice"])
  TICKS = 0
  HB = C4:SetTimer(1000, function() TICKS = TICKS + 1 end, true)
  C4:PersistSetValue("boots", (C4:PersistGetValue("boots") or 0) + 1)
end

function OnDriverDestroyed()
  if HB then HB:Cancel() end
end

function OnPropertyChanged(name)
  CHANGED = name
  if name == "Mode" then C4:SetPropertyAttribs("Status", Properties.Mode == "Hide" and 1 or 0) end
end

function ReceivedFromProxy(binding, cmd, params)
  if cmd == "SET_INPUT" then
    pendingInput = params.INPUT
    C4:SendToNetwork(6001, 6000, string.format(
      '[{"cmd":"W0605","deviceId":0,"screenId":0,"presetId":%d}]', tonumber(params.INPUT) % 1000 - 1))
  end
end

function ReceivedFromNetwork(binding, port, data, from)
  local ok, t = pcall(C4.JsonDecode, C4, data)
  if ok and type(t) == "table" and t[1] and t[1].cmd == "W0605" and t[1].ack == "Ok" then
    C4:SendToProxy(5001, "INPUT_CHANGED", { INPUT = pendingInput }, "NOTIFY")
    C4:SetVariable("COUNT", tostring(tonumber(Variables.COUNT) + 1))
    C4:FireEvent("Preset Recalled")
  end
end

function OnConnectionStatusChanged(binding, port, status) CONN = binding .. ":" .. status end

function ExecuteCommand(cmd, params)
  LAST_CMD, LAST_PARAMS = cmd, params
end

function GetCommandParamList(cmd, param)
  return { "1 - A", "2 - B" }
end
"""


class TestEnvWithFakeDriver(RuntimeTestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        (self.dir / "driver.xml").write_text(FAKE_XML, encoding="utf-8")
        (self.dir / "driver.lua").write_text(FAKE_DRIVER, encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def make(self, driver=None, **kwargs):
        path = self.dir / "driver.lua"
        if driver is not None:
            path = self.dir / "other.lua"
            path.write_text(driver, encoding="utf-8")
        kwargs.setdefault("sim", H2Sim(presets={0: {0: "A", 1: "B", 2: "C"}}))
        return self.make_env(driver_path=path, xml_path=self.dir / "driver.xml", **kwargs)

    def test_startup(self):
        env = self.make()
        self.assertEqual((env.eval("INIT"), env.eval("LATE")), ("DIT_ADDING", "DIT_ADDING"))
        self.assertEqual([(d.name, d.type, d.value) for d in env.variable_defs()],
                         [("ONLINE", "BOOL", "0"), ("COUNT", "INT", "0")])
        self.assertEqual(env.prop("Mode"), "Show")           # defaults from driver.xml
        self.assertEqual(env.prop("Level"), "8")
        self.assertEqual(env.prop("Status"), "Ready 7")       # GetDriverConfigInfo from the XML
        self.assertEqual(env.prop_list("Choice"), ["(none)", "1 - A", "2 - B"])
        self.assertEqual(env.active_timers(), 1)
        self.assertIsNone(env.eval("CONN"))
        env.advance(10)                                      # static binding auto-connects
        self.assertEqual(env.eval("CONN"), "6001:ONLINE")
        env.advance(2990)
        self.assertEqual(env.eval("TICKS"), 3)
        env.assert_clean()

    def test_proxy_to_simulator_to_notify(self):
        env = self.make()
        env.proxy("SET_INPUT", {"INPUT": 1003, "OUTPUT": 4000})
        self.assertEqual(env.sent(), ['[{"cmd":"W0605","deviceId":0,"screenId":0,"presetId":2}]'])
        self.assertEqual(env.sent_cmds(), ["W0605"])
        self.assertEqual(env.notifies(), [])
        env.advance(10)
        self.assertEqual([(n.cmd, n.params) for n in env.notifies()], [("INPUT_CHANGED", {"INPUT": "1003"})])
        self.assertEqual(env.events(), ["Preset Recalled"])
        self.assertEqual(env.var("COUNT"), "1")
        self.assertEqual(env.sim.current_preset, 2)

    def test_set_property_execute_action_param_list(self):
        env = self.make()
        env.set_property("Mode", "Hide")
        self.assertEqual(env.eval("CHANGED"), "Mode")
        self.assertTrue(env.prop_hidden("Status"))
        for name, value in (("Mode", "Nope"), ("Level", 9), ("Level", "x"), ("Status", "x"),
                            ("Choice", "3 - C"), ("Unknown", "1")):
            with self.assertRaises(ValueError, msg=(name, value)):
                env.set_property(name, value)
        env.set_property("Choice", "2 - B")
        env.execute("Recall Preset", {"Preset": "2 - B"})
        self.assertEqual(env.eval("LAST_CMD"), "Recall Preset")
        self.assertEqual(env.eval("LAST_PARAMS.Preset"), "2 - B")
        env.action("RAW_COMMAND", JSON=R0118)
        self.assertEqual(env.eval("LAST_PARAMS.ACTION"), "RAW_COMMAND")
        self.assertEqual(env.eval("LAST_PARAMS.JSON"), R0118)
        self.assertEqual(env.param_list("Recall Preset", "Preset"), ["1 - A", "2 - B"])

    def test_unknown_names_are_violations_in_driver_mode(self):
        env = self.make()
        with self.assertRaises(Exception):
            env.lua_exec("C4:UpdateProperty('No Such Property', 'x')")
        with self.assertRaises(Exception):
            env.lua_exec("C4:FireEvent('No Such Event')")
        self.assertEqual(len(env.violations()), 2)

    def test_restart_keeps_persist_properties_and_sim(self):
        env = self.make()
        env.set_property("Level", 3)
        env.advance(1000)
        env2 = env.restart(gap_ms=60000)
        self.assertEqual(env.active_timers(), 0)             # OnDriverDestroyed cancelled them
        self.assertEqual(env2.eval("LATE"), "DIT_STARTUP")
        self.assertEqual(env2.persisted("boots"), 2)
        self.assertEqual(env2.prop("Level"), "3")
        self.assertIs(env2.sim, env.sim)
        self.assertEqual(env2.now, env.now + 60000)

    def test_init_guard_catches_driver_and_top_level_code(self):
        bad_init = FAKE_DRIVER.replace('INIT = dit', 'INIT = dit ; C4:SetTimer(10, function() end)')
        env = self.make(driver=bad_init, start=False)
        with self.assertRaises(Exception):
            env.start()
        self.assertIn("C4:SetTimer() called during OnDriverInit", env.violations()[0])

        env = self.make(driver="local t = C4:GetTime()\n" + FAKE_DRIVER, start=False)
        with self.assertRaises(Exception):
            env.start()
        self.assertIn("driver load", env.violations()[0])

    def test_missing_driver_file(self):
        with self.assertRaises(FileNotFoundError):
            self.make_env(driver_path=self.dir / "nope.lua")


class TestRuntimeParametrisation(unittest.TestCase):

    def test_generated_classes(self):
        module = sys.modules[__name__]
        self.assertEqual(TestShimTimers.runtime, RUNTIMES[0])
        for rt in RUNTIMES[1:]:
            cls = getattr(module, "TestShimTimers_" + rt)
            self.assertEqual(cls.runtime, rt)
            self.assertTrue(issubclass(cls, TestShimTimers))

    def test_lib_env_works_like_a_runtime(self):
        env = Env.lib(RUNTIMES[0], sim=None)
        self.assertIsInstance(env, LibEnv)
        env.execute("x = 41")
        self.assertEqual(env.eval("x + 1"), 42)
        self.assertEqual(env.globals().x, 41)


# --------------------------------------------------------------------------- #
# H2 simulator behaviours (pure Python)
# --------------------------------------------------------------------------- #

class TestH2Sim(unittest.TestCase):

    def test_load_preset_ok(self):
        sim = H2Sim()
        replies = sim.handle(w0605(2), 0)
        self.assertEqual(replies[0][0], 5)
        self.assertEqual(reply_objs(replies), [{"cmd": "W0605", "deviceId": 0, "ack": "Ok"}])
        self.assertEqual(sim.current_preset, 2)

    def test_busy_windows_per_command(self):
        sim = H2Sim()
        self.assertTrue(sim.handle(w0605(1), 0))
        self.assertEqual(sim.handle(R0118, 299), [])               # W0605 busy 300 ms
        self.assertTrue(sim.handle(R0118, 300))
        self.assertTrue(sim.handle('[{"cmd":"W0409","deviceId":0,"screenId":0,"type":0}]', 1000))
        self.assertEqual(sim.handle(w0605(3), 1150), [])           # W0409 busy 200 ms
        self.assertEqual(sim.current_preset, 1)                     # the dropped recall never ran
        self.assertTrue(sim.handle(R0118, 1200))
        self.assertTrue(sim.handle(R0118, 1200))                    # reads: no busy window
        self.assertEqual(sim.cmds("busy"), ["R0118", "W0605"])
        custom = H2Sim(busy_ms={"W0605": 50, "R0600": 40})
        custom.handle(w0605(0), 0)
        self.assertTrue(custom.handle(R0118, 50))

    def test_errors(self):
        sim = H2Sim()
        self.assertEqual(reply_objs(sim.handle('[{"cmd":"X9999","deviceId":0}]', 0))[0]["ack"], "Error")
        self.assertEqual(reply_objs(sim.handle(w0605(4), 0))[0], {"cmd": "W0605", "deviceId": 0, "ack": "Error"})
        self.assertEqual(reply_objs(sim.handle(w0605(0, screen=3), 0))[0]["ack"], "Error")
        self.assertEqual(reply_objs(sim.handle(w0605(0, dev=1), 0))[0]["ack"], "Error")
        float_id = '[{"cmd":"W0605","deviceId":0,"screenId":0,"presetId":2.0}]'
        self.assertEqual(reply_objs(sim.handle(float_id, 0))[0]["ack"], "Error")
        self.assertIsNone(sim.current_preset)
        # an Error does not start a busy window
        self.assertTrue(sim.handle(R0118, 1))

    def test_firmware_v107_vs_v2(self):
        old, new = H2Sim(firmware="v107"), H2Sim(firmware="v2")
        for cmd in ('[{"cmd":"R0400","deviceId":0}]', '[{"cmd":"R0401","deviceId":0,"param0":0,"param1":0}]',
                    R0118):
            self.assertEqual(reply_objs(old.handle(cmd, 0))[0]["ack"], "Error", cmd)
            self.assertEqual(reply_objs(new.handle(cmd, 0))[0]["ack"], "Ok", cmd)
        self.assertEqual(reply_objs(old.handle(w0605(0), 0))[0]["ack"], "Ok")

    def test_case_insensitive_spaced_keys(self):
        sim = H2Sim()
        reply = sim.handle('[{"CMD":"w0605"," deviceid ":0,"SCREENID":0,"PresetID":5}]', 0)
        self.assertEqual(reply_objs(reply)[0]["ack"], "Ok")
        self.assertEqual(sim.current_preset, 5)

    def test_ftb_and_nested_r0401(self):
        r0401 = '[{"cmd":"R0401","deviceId":0,"param0":0,"param1":0}]'
        sim = H2Sim()
        self.assertEqual(reply_objs(sim.handle(r0401, 0))[0]["Ftb"], {"enable": 1})  # picture
        sim.handle('[{"cmd":"W0409","deviceId":0,"screenId":0,"type":0}]', 0)
        self.assertTrue(sim.ftb)
        state = reply_objs(sim.handle(r0401, 1000))[0]
        self.assertEqual(state["Ftb"], {"enable": 0})                                # 0 = black
        self.assertEqual((state["brightness"], state["Freeze"]["enable"], state["screenId"]), (100, 0, 0))
        sim.handle('[{"cmd":"W0409","deviceId":0,"screenId":0,"type":1}]', 2000)
        self.assertFalse(sim.ftb)
        self.assertEqual(reply_objs(sim.handle('[{"cmd":"W0409","deviceId":0,"screenId":0,"type":2}]', 3000))[0]["ack"],
                         "Error")
        inverted = H2Sim(ftb_read_inverted=True)
        inverted.ftb = True
        self.assertEqual(reply_objs(inverted.handle(r0401, 0))[0]["Ftb"], {"enable": 1})
        flat = H2Sim(r0401_flat=True)
        flat.ftb = True
        self.assertEqual(reply_objs(flat.handle(r0401, 0))[0]["blackout"], 0)

    def test_brightness_and_save(self):
        sim = H2Sim()
        sim.handle('[{"cmd":"W0410","deviceId":0,"screenId":0,"brightness":55}]', 0)
        self.assertEqual(sim.brightness, 55)
        sim.handle('[{"cmd":"W0417","deviceId":0,"screenId":0,"brightness":70}]', 10)
        sim.handle('[{"cmd":"W0410","deviceId":0,"screenId":0,"brightness":20}]', 20)
        self.assertEqual(sim.brightness, 20)
        sim.boot(30, ramp_ms=1)
        self.assertEqual(sim.brightness, 70)                                          # saved value survives
        self.assertEqual(reply_objs(sim.handle('[{"cmd":"W0410","deviceId":0,"screenId":0,"brightness":101}]',
                                               100))[0]["ack"], "Error")
        led_less = H2Sim(brightness_supported=False)
        self.assertEqual(reply_objs(led_less.handle('[{"cmd":"W0410","deviceId":0,"screenId":0,"brightness":5}]',
                                                    0))[0]["ack"], "Error")

    def test_r0400_screens_with_unicode_names(self):
        self.assertEqual(H2Sim(screens=2).screens, {0: "Screen 1", 1: "Screen 2"})
        self.assertEqual(H2Sim(screens=["A", "B"]).screens, {0: "A", 1: "B"})
        sim = H2Sim(screens={0: "Main Wall", 2: "Écran café ☕"})
        replies = sim.handle('[{"cmd":"R0400","deviceId":0}]', 0)
        self.assertIn("Écran café ☕".encode("utf-8"), replies[0][1])
        self.assertEqual(reply_objs(replies)[0]["screens"],
                         [{"screenId": 0, "name": "Main Wall"}, {"screenId": 2, "name": "Écran café ☕"}])

    def test_r0600_sparse_ids_unicode_and_variants(self):
        presets = {0: {17: "Night 🌙", 0: "Full", 3: "Quad \"Q\""}}
        cmd = '[{"cmd":"R0600","param0":0,"param1":0}]'
        reply = reply_objs(H2Sim(presets=presets).handle(cmd, 0))[0]
        self.assertEqual(reply["presets"], [{"name": "Full", "presetId": 0}, {"name": "Quad \"Q\"", "presetId": 3},
                                            {"name": "Night 🌙", "presetId": 17}])
        self.assertEqual(reply["screenId"], 0)
        spaced = reply_objs(H2Sim(presets=presets, spaced_keys=True).handle(cmd, 0))[0]["presets"]
        self.assertIn(" presetId ", spaced[1])
        escaped = H2Sim(presets=presets, ascii_escape=True).handle(cmd, 0)[0][1]
        self.assertIn(b"\\ud83c\\udf19", escaped)                                       # surrogate pair escape
        self.assertEqual(reply_objs(H2Sim().handle('[{"cmd":"R0600","param0":0,"param1":5}]', 0))[0]["ack"], "Error")

    def test_r0600_plain_limit_and_companion_form(self):
        sim = H2Sim(presets={0: {i: "P%d" % i for i in range(40)}}, plain_list_limit=16)
        plain = reply_objs(sim.handle('[{"cmd":"R0600","param0":0,"param1":0}]', 0))[0]["presets"]
        full = reply_objs(sim.handle('[{"cmd":"R0600","param0":0,"param1":0,"param2":1,"param3":0}]', 0))[0]
        self.assertEqual((len(plain), len(full["presets"])), (16, 40))

    def test_r0118_rate_ramp_after_boot(self):
        sim = H2Sim()
        sim.ftb = True
        sim.boot(0, offline_ms=5000, ramp_ms=20000)
        self.assertFalse(sim.ftb)                                                     # comes back un-blacked
        self.assertEqual(sim.handle(R0118, 1000), [])                                # still offline
        rates = [reply_objs(sim.handle(R0118, t))[0]["rate"] for t in (5000, 15000, 25000, 40000)]
        self.assertEqual(rates, [0, 50, 100, 100])
        sim.boot(50000, ramp_ms=10000)
        listing = reply_objs(sim.handle('[{"cmd":"R0600","param0":0,"param1":0}]', 52000))[0]
        self.assertEqual(listing["presets"], [])                                     # not ready yet
        self.assertEqual(reply_objs(sim.handle(w0605(1), 52000))[0]["ack"], "Error")
        self.assertEqual(reply_objs(sim.handle(w0605(1), 60000))[0]["ack"], "Ok")
        self.assertEqual(reply_objs(H2Sim(firmware="v107").handle(R0118, 0))[0]["ack"], "Error")

    def test_r0103_and_r0405(self):
        sim = H2Sim(signals={(1, 2): 1})
        r = reply_objs(sim.handle('[{"cmd":"R0103","param0":0,"param1":1,"param2":2}]', 0))[0]
        self.assertEqual((r["cmd"], r["slotId"], r["interfaceId"], r["iSignal"]), ("R0103", 1, 2, 1))
        self.assertEqual(reply_objs(sim.handle('[{"cmd":"R0103","param0":0,"param1":9,"param2":0}]', 0))[0]["ack"],
                         "Error")
        out = reply_objs(sim.handle('[{"cmd":"R0405","param0":0,"param1":0}]', 0))[0]
        self.assertEqual(out["mosaic"], {"row": 1, "column": 2})
        self.assertEqual(len(out["screenInterfaces"]), 2)

    def test_truncation(self):
        presets = {0: {i: "A rather long preset name number %d é" % i for i in range(60)}}
        cmd = '[{"cmd":"R0600","param0":0,"param1":0}]'
        full = H2Sim(presets=presets).handle(cmd, 0)[0][1]
        cut = H2Sim(presets=presets, truncate_at=1024).handle(cmd, 0)[0][1]
        self.assertGreater(len(full), 1024)
        self.assertEqual(cut, full[:1024])
        with self.assertRaises(ValueError):
            json.loads(cut.decode("utf-8", "replace"))
        small = H2Sim(truncate_at=1024).handle(R0118, 0)[0][1]
        self.assertEqual(json.loads(small)[0]["rate"], 100)                           # short replies intact

    def test_drop_replies_offline_space_in_ack_omit_cmd(self):
        sim = H2Sim(drop_replies=True)
        self.assertEqual(sim.handle(w0605(3), 0), [])
        self.assertEqual(sim.current_preset, 3)
        sim = H2Sim(offline=True)
        self.assertEqual(sim.handle(w0605(3), 0), [])
        self.assertIsNone(sim.current_preset)
        self.assertEqual(sim.received[0]["status"], "offline")
        spaced = H2Sim(space_in_ack=True)
        self.assertEqual(reply_objs(spaced.handle(w0605(1), 0))[0]["ack"], " Ok")
        self.assertEqual(reply_objs(spaced.handle(w0605(4), 1000))[0]["ack"], " Error")
        bare = H2Sim(omit_cmd_in_reads=True)
        listing = reply_objs(bare.handle('[{"cmd":"R0600","param0":0,"param1":0}]', 0))[0]
        self.assertNotIn("cmd", listing)
        self.assertIn("presets", listing)
        self.assertEqual(reply_objs(bare.handle(w0605(1), 0))[0]["cmd"], "W0605")      # writes keep cmd
        self.assertEqual(reply_objs(bare.handle('[{"cmd":"R0600","param0":0,"param1":9}]', 1000))[0]["cmd"],
                         "R0600")                                                      # errors keep cmd
        no_ack = H2Sim(omit_ack_in_reads=True)
        self.assertNotIn("ack", reply_objs(no_ack.handle(R0118, 0))[0])

    def test_multi_command_datagram_gets_one_reply_array(self):
        sim = H2Sim()
        raw = ('[{"cmd":"W0409","deviceId":0,"screenId":0,"type":0},'
               '{"cmd":"R0401","deviceId":0,"param0":0,"param1":0},{"cmd":"Z0000","deviceId":0}]')
        replies = sim.handle(raw, 0)
        self.assertEqual(len(replies), 1)
        objs = reply_objs(replies)
        self.assertEqual([(o["cmd"], o["ack"]) for o in objs], [("W0409", "Ok"), ("R0401", "Ok"), ("Z0000", "Error")])
        self.assertEqual(objs[1]["Ftb"], {"enable": 0})
        self.assertEqual(sim.received[0]["cmds"], ["W0409", "R0401", "Z0000"])
        concat = H2Sim(concat_arrays=True).handle(raw, 0)[0][1]
        self.assertEqual(concat.count(b"]["), 2)

    def test_records_every_payload_with_status(self):
        sim = H2Sim()
        sim.handle(w0605(1), 0)
        sim.handle(R0118, 10)          # busy
        sim.handle("not json", 400)    # malformed: no reply
        sim.offline = True
        sim.handle(R0118, 500)
        self.assertEqual([r["status"] for r in sim.received], ["ok", "busy", "malformed", "offline"])
        self.assertEqual(sim.payloads()[2], "not json")
        self.assertEqual(sim.count("R0118"), 2)
        self.assertEqual(sim.received[0]["replies"][0]["ack"], "Ok")

    def test_faults_and_custom_replies(self):
        sim = H2Sim()
        sim.add_fault("W0605", "ignore")
        self.assertEqual(sim.handle(w0605(1), 0), [])
        self.assertIsNone(sim.current_preset)
        sim.add_fault("W0605", "lose_reply")
        self.assertEqual(sim.handle(w0605(1), 1000), [])
        self.assertEqual(sim.current_preset, 1)
        sim.add_fault("W0605", "error")
        self.assertEqual(reply_objs(sim.handle(w0605(2), 2000))[0]["ack"], "Error")
        sim.add_fault(None, "delay", delay_ms=1500)
        self.assertEqual(sim.handle(R0118, 3000)[0][0], 1505)
        self.assertEqual(sim.handle(R0118, 3001)[0][0], 5)                              # one-shot
        sim.set_reply("R0103", b'[{"interfaceId":0,"iSignal":1}]')
        self.assertEqual(sim.handle('[{"cmd":"R0103","param0":0,"param1":0,"param2":0}]', 4000)[0][1],
                         b'[{"interfaceId":0,"iSignal":1}]')
        sim.set_reply("R0103", None)
        self.assertEqual(reply_objs(sim.handle('[{"cmd":"R0103","param0":0,"param1":0,"param2":0}]', 4001))[0]["cmd"],
                         "R0103")

    def test_save_and_clear_preset_change_the_list(self):
        sim = H2Sim(presets={0: {0: "A"}})
        sim.handle('[{"cmd":"W0602","deviceId":0,"screenId":0,"presetId":4,"name":"New"}]', 0)
        sim.handle('[{"cmd":"W0603","deviceId":0,"screenId":0,"presetId":0}]', 10)
        self.assertEqual(sim.presets, {0: {4: "New"}})


class TestH2SimCli(unittest.TestCase):
    """The real-UDP server: one request, one reply to the sender's address."""

    def test_cli_round_trip(self):
        try:
            client = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        except OSError as exc:  # pragma: no cover - sandbox without sockets
            self.skipTest("no UDP sockets: %s" % exc)
        presets = json.dumps({"0": {"0": "Full", "5": "Café"}})
        proc = subprocess.Popen([sys.executable, str(TOOLS_DIR / "h2sim.py"), "--bind", "127.0.0.1",
                                 "--port", "0", "--presets", presets, "--quiet"],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"))
        try:
            line = proc.stdout.readline()
            self.assertIn("h2sim listening on 127.0.0.1:", line)
            port = int(line.split(":")[-1].split()[0])
            client.settimeout(5)
            client.sendto(b'[{"cmd":"R0600","param0":0,"param1":0}]', ("127.0.0.1", port))
            data, addr = client.recvfrom(65535)
            self.assertEqual(addr[1], port)
            self.assertEqual(json.loads(data.decode("utf-8"))[0]["presets"],
                             [{"name": "Full", "presetId": 0}, {"name": "Café", "presetId": 5}])
            client.sendto(w0605(5).encode(), ("127.0.0.1", port))
            data, _ = client.recvfrom(65535)
            self.assertEqual(json.loads(data)[0]["ack"], "Ok")
        finally:
            client.close()
            proc.terminate()
            proc.communicate(timeout=5)


if __name__ == "__main__":
    unittest.main()
