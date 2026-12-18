"""Unit tests for src/lib/transport.lua (SPEC.md section 4, "transport.lua").

The module runs inside a LibEnv: the C4 shim records every API call (exact
arguments), and the harness network model routes datagrams to the H2 simulator and
back through the Control4 entry points (ReceivedFromNetwork, OnServerDataIn,
OnConnectionStatusChanged, OnServerStatusChanged), which the glue below forwards
to the transport exactly as driver.lua does. Lua 5.1 and LuaJIT 2.1.
"""

import json

from tests.harness import H2Sim, RuntimeTestCase, lua_to_py

IP = "192.168.1.50"
R0118 = '[{"cmd":"R0118","param0":0}]'
REPLY = '[{"cmd":"R0118","ack":"Ok","rate":100}]'

GLUE = r"""
T = require("lib.transport")
T0 = C4:GetTime()
got, status, logs = {}, {}, {}
function now() return C4:GetTime() - T0 end
U = {
  timer = function(ms, fn, rep) return C4:SetTimer(ms, fn, rep) end,
  log = function(level, fmt, ...) logs[#logs + 1] = level .. ": " .. string.format(fmt, ...) end,
}
function mkt(opts)
  opts = opts or {}
  opts.onDatagram = function(data, from) got[#got + 1] = { t = now(), data = data, from = from } end
  opts.onStatus = function(on) status[#status + 1] = on end
  t = T.new(C4, U, opts)
  return t
end
-- The driver's Control4 entry points forward to the transport.
function ReceivedFromNetwork(b, p, d, from) t:onNetworkData(b, p, d, from) end
function OnConnectionStatusChanged(b, p, s) t:onConnectionStatus(b, p, s) end
function OnServerDataIn(h, d, a, p, id) t:onServerData(h, d, a, p, id) end
function OnServerStatusChanged(p, s, id) t:onServerStatus(p, s, id) end
R0118 = '[{"cmd":"R0118","param0":0}]'
mkt()
"""

BINDING = "Network Binding"
EPHEMERAL = "Dynamic - Ephemeral Port"
SOURCE6000 = "Dynamic - Source Port 6000"
SERVER = "Server Socket Port 6000"


class TransportCase(RuntimeTestCase):

    def make(self, **sim_kwargs):
        include_from = sim_kwargs.pop("include_from", True)
        self.sim = H2Sim(**sim_kwargs)
        self.env = self.lib_env(sim=self.sim, xml_path=None, ip=IP, include_from=include_from)
        self.env.execute(GLUE)
        return self.env

    def setUp(self):
        self.make()

    # -- helpers ------------------------------------------------------------- #

    def lua(self, code):
        return self.env.execute(code)

    def ev(self, expr):
        return self.env.eval(expr)

    def configure(self, mode, ip=IP):
        return self.ev("t:configure(%r, %r)" % (mode, ip))

    def send(self, payload=R0118):
        return self.ev("t:send(%r)" % payload)

    def got(self):
        return lua_to_py(self.ev("got"), empty=list)

    def status(self):
        return lua_to_py(self.ev("status"), empty=list)

    def counters(self):
        return lua_to_py(self.ev("t:counters()"))

    def args(self, api):
        """Argument lists of every C4:<api> call so far."""
        return [lua_to_py(c["args"], empty=list) for c in self.env.calls(api)]

    def net_ops(self):
        names = {"SendToNetwork", "CreateNetworkConnection", "NetPortOptions", "NetConnect",
                 "NetDisconnect", "CreateServer", "DestroyServer", "ServerSend"}
        return [c["name"] for c in self.env.calls() if c["name"] in names]

    def logs(self):
        return lua_to_py(self.ev("logs"), empty=list)

    def round_trip(self):
        """Send R0118 and wait for the simulator's reply; returns the new datagrams."""
        before = len(self.got())
        self.assertTrue(self.send())
        self.env.advance(20)
        return self.got()[before:]


# --------------------------------------------------------------------------- #
# Network Binding (static 6001)
# --------------------------------------------------------------------------- #

class TestNetworkBinding(TransportCase):

    def test_round_trip(self):
        self.assertTrue(self.configure(BINDING))
        self.assertTrue(self.send())
        self.assertEqual(self.args("SendToNetwork"), [[6001, 6000, R0118]])
        self.assertEqual(self.env.sent(), [R0118])
        self.env.advance(5)
        got = self.got()
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["from"], IP)
        self.assertEqual(json.loads(got[0]["data"])[0]["rate"], 100)
        c = self.counters()
        self.assertEqual((c["sent"], c["received"], c["foreignDrops"]), (1, 1, 0))

    def test_netconnect_fallback_once_when_no_online_within_5s(self):
        self.configure(BINDING)
        self.env.advance(4999)
        self.assertEqual(self.args("NetConnect"), [])
        self.env.advance(1)
        self.assertEqual(self.args("NetConnect"), [[6001, 6000, "UDP"]])
        self.env.advance(10)                            # the controller reports the socket
        self.assertEqual(self.status(), [True])
        self.assertTrue(self.ev("t.socketOnline"))
        self.env.advance(120000)
        self.assertEqual(len(self.args("NetConnect")), 1)
        self.assertEqual(self.counters()["fallbackConnects"], 1)
        self.assertEqual(self.env.active_timers(), 0)

    def test_online_within_5s_cancels_the_fallback(self):
        self.configure(BINDING)
        self.env.advance(1000)
        self.env.call("OnConnectionStatusChanged", 6001, 6000, "ONLINE")
        self.assertEqual(self.status(), [True])
        self.assertEqual(self.env.active_timers(), 0)
        self.env.advance(10000)
        self.assertEqual(self.args("NetConnect"), [])

    def test_online_before_configure_needs_no_fallback(self):
        self.env.call("OnConnectionStatusChanged", 6001, 6000, "ONLINE")
        self.assertEqual(self.status(), [])             # nothing configured yet
        self.configure(BINDING)
        self.assertTrue(self.ev("t.socketOnline"))
        self.assertEqual(self.env.active_timers(), 0)
        self.env.advance(10000)
        self.assertEqual(self.args("NetConnect"), [])

    def test_fallback_fires_even_after_an_offline(self):
        self.configure(BINDING)
        self.env.call("OnConnectionStatusChanged", 6001, 6000, "OFFLINE")
        self.assertEqual(self.status(), [False])
        self.env.advance(5000)
        self.assertEqual(self.args("NetConnect"), [[6001, 6000, "UDP"]])

    def test_status_of_other_bindings_is_not_reported(self):
        self.configure(BINDING)
        self.env.call("OnConnectionStatusChanged", 6100, 6000, "ONLINE")
        self.assertEqual(self.status(), [])

    def test_foreign_sender_is_dropped_and_counted(self):
        self.configure(BINDING)
        self.env.inject(REPLY, from_ip="10.0.0.9", binding=6001)
        self.assertEqual(self.got(), [])
        self.assertEqual(self.counters()["foreignDrops"], 1)
        self.env.inject(REPLY, from_ip=IP, binding=6001)
        self.assertEqual(len(self.got()), 1)
        self.assertEqual(self.counters()["received"], 1)

    def test_missing_from_is_accepted(self):
        self.make(include_from=False)
        self.configure(BINDING)
        got = self.round_trip()
        self.assertEqual([g["from"] for g in got], [IP])

    def test_hostname_disables_the_source_filter(self):
        self.configure(BINDING, "h2-wall.local")
        self.env.inject(REPLY, from_ip=IP, binding=6001)
        self.assertEqual(len(self.got()), 1)
        self.assertEqual(self.counters()["foreignDrops"], 0)

    def test_recycle_reconnects_the_binding(self):
        self.configure(BINDING)
        self.env.call("OnConnectionStatusChanged", 6001, 6000, "ONLINE")
        self.assertTrue(self.ev("t:recycle()"))
        self.assertEqual(self.net_ops(), ["NetDisconnect", "NetConnect"])
        self.assertEqual(self.args("NetDisconnect"), [[6001, 6000]])
        self.assertEqual(self.args("NetConnect"), [[6001, 6000, "UDP"]])
        self.env.advance(10)
        self.assertEqual(self.status(), [True, False, True])
        self.assertEqual(len(self.round_trip()), 1)
        self.assertEqual(self.counters()["recycles"], 1)

    def test_stop_leaves_the_static_binding_alone(self):
        self.configure(BINDING)
        self.lua("t:stop()")
        self.assertEqual(self.net_ops(), [])
        self.assertEqual(self.env.active_timers(), 0)   # fallback timer cancelled
        self.assertFalse(self.send())
        self.assertFalse(self.ev("t:recycle()"))
        self.env.inject(REPLY, binding=6001)
        self.assertEqual(self.got(), [])
        self.assertEqual(self.counters()["ignored"], 1)


# --------------------------------------------------------------------------- #
# Dynamic connections (6100)
# --------------------------------------------------------------------------- #

DYNAMIC_OPTS = {"AUTO_CONNECT": True, "MONITOR_CONNECTION": False, "KEEP_CONNECTION": True,
                "SUPPRESS_CONNECTION_EVENTS": True}


class TestDynamicModes(TransportCase):

    def test_ephemeral_port_exact_calls_and_round_trip(self):
        self.assertTrue(self.configure(EPHEMERAL))
        self.assertEqual(self.net_ops(), ["CreateNetworkConnection", "NetPortOptions", "NetConnect"])
        self.assertEqual(self.args("CreateNetworkConnection"), [[6100, IP, "UDP"]])
        self.assertEqual(self.args("NetPortOptions"),
                         [[6100, 6000, "UDP", dict(DYNAMIC_OPTS, MIRROR_UDP_PORT=False)]])
        self.assertEqual(self.args("NetConnect"), [[6100, 6000, "UDP"]])
        ep = self.env.endpoint(6100)
        self.assertNotEqual(ep.local_port, 6000)
        self.assertTrue(ep.connected)
        self.env.advance(10)
        self.assertEqual(self.status(), [True])
        got = self.round_trip()
        self.assertEqual(self.args("SendToNetwork"), [[6100, 6000, R0118]])
        self.assertEqual([g["from"] for g in got], [IP])
        self.env.advance(10000)
        self.assertEqual(len(self.args("NetConnect")), 1)   # no 6001 fallback in this mode

    def test_source_port_6000_mirrors_the_port(self):
        self.make(reply_to_source=False)                # an H2 that answers to port 6000
        self.configure(SOURCE6000)
        self.assertEqual(self.args("NetPortOptions"),
                         [[6100, 6000, "UDP", dict(DYNAMIC_OPTS, MIRROR_UDP_PORT=True)]])
        self.assertEqual(self.env.endpoint(6100).local_port, 6000)
        self.assertEqual(len(self.round_trip()), 1)

    def test_ephemeral_port_misses_replies_sent_to_port_6000(self):
        self.make(reply_to_source=False)
        self.configure(EPHEMERAL)
        self.assertEqual(self.round_trip(), [])
        self.assertIn("no socket on controller port 6000", self.env.drops[-1].reason)

    def test_data_on_the_static_binding_is_ignored(self):
        self.configure(EPHEMERAL)
        self.env.inject(REPLY, binding=6001)
        self.assertEqual(self.got(), [])
        self.assertEqual(self.counters()["ignored"], 1)
        self.env.call("OnConnectionStatusChanged", 6001, 6000, "ONLINE")
        self.assertEqual(self.status(), [])

    def test_recycle_recreates_the_connection(self):
        self.configure(EPHEMERAL)
        self.lua("t:recycle()")
        self.assertEqual(self.net_ops(), ["CreateNetworkConnection", "NetPortOptions", "NetConnect",
                                          "NetDisconnect", "CreateNetworkConnection", "NetPortOptions",
                                          "NetConnect"])
        self.assertEqual(self.args("NetDisconnect"), [[6100, 6000]])
        self.env.advance(10)
        self.assertEqual(len(self.round_trip()), 1)

    def test_ip_change_recreates_the_connection(self):
        self.configure(EPHEMERAL)
        self.assertTrue(self.configure(EPHEMERAL, "192.168.1.77"))
        self.assertEqual(self.args("NetDisconnect"), [[6100, 6000]])
        self.assertEqual(self.args("CreateNetworkConnection"), [[6100, IP, "UDP"], [6100, "192.168.1.77", "UDP"]])
        self.assertEqual(self.env.endpoint(6100).address, "192.168.1.77")

    def test_stop_disconnects(self):
        self.configure(SOURCE6000)
        self.lua("t:stop()")
        self.assertEqual(self.args("NetDisconnect"), [[6100, 6000]])
        self.assertFalse(self.send())
        self.lua("t:stop()")                            # idempotent
        self.assertEqual(len(self.args("NetDisconnect")), 1)


# --------------------------------------------------------------------------- #
# Server socket (UDP 6000)
# --------------------------------------------------------------------------- #

class TestServerSocket(TransportCase):

    def test_exact_calls_and_round_trip(self):
        self.make(reply_to_source=False)
        self.assertTrue(self.configure(SERVER))
        self.assertEqual(self.args("CreateServer"), [[6000, "", True, "h2"]])
        self.assertTrue(self.ev("t.serverUp"))
        self.env.advance(10)
        self.assertEqual(self.status(), [True])
        got = self.round_trip()
        self.assertEqual(self.args("ServerSend"), [[6000, R0118, IP]])
        self.assertEqual([g["from"] for g in got], [IP])
        self.assertEqual(self.args("SendToNetwork"), [])
        self.assertEqual(self.counters()["received"], 1)

    def test_also_works_when_the_h2_replies_to_the_source_port(self):
        self.configure(SERVER)                          # source port of a server socket is 6000
        self.assertEqual(len(self.round_trip()), 1)

    def test_port_in_use_is_retried_every_5s(self):
        self.lua("C4:CreateServer(6000, '', true, 'other')")
        self.assertTrue(self.configure(SERVER))
        self.assertFalse(self.ev("t.serverUp"))
        self.assertEqual(self.status(), [False])
        self.assertFalse(self.send())
        self.assertTrue(any("CreateServer(6000) failed" in line for line in self.logs()))
        self.env.advance(5000)
        self.assertEqual(len(self.args("CreateServer")), 3)   # 'other' + two attempts
        self.lua("C4:DestroyServer(6000)")
        self.env.advance(5000)
        self.assertTrue(self.ev("t.serverUp"))
        self.assertEqual(len(self.args("CreateServer")), 4)
        self.env.advance(10)
        self.assertEqual(self.status(), [False, True])  # 'other' events are not ours
        self.assertEqual(len(self.round_trip()), 1)
        self.env.advance(30000)
        self.assertEqual(len(self.args("CreateServer")), 4)
        self.assertEqual(self.env.active_timers(), 0)

    def test_foreign_and_unrelated_server_data(self):
        self.configure(SERVER)
        handle = self.env.servers()[0].handle
        self.env.call("OnServerDataIn", handle, REPLY, "10.0.0.9", 6000, "h2")
        self.assertEqual(self.counters()["foreignDrops"], 1)
        self.env.call("OnServerDataIn", handle, REPLY, IP, 6000, "other")
        self.assertEqual(self.counters()["ignored"], 1)
        self.env.call("OnServerDataIn", handle, REPLY, IP, 6000)  # no identifier (pre-3.3.1)
        self.assertEqual(len(self.got()), 1)

    def test_network_data_is_ignored_in_server_mode(self):
        self.configure(SERVER)
        self.env.call("ReceivedFromNetwork", 6001, 6000, REPLY, IP)
        self.assertEqual(self.got(), [])
        self.assertEqual(self.counters()["ignored"], 1)

    def test_server_status_for_other_identifiers_is_ignored(self):
        self.configure(SERVER)
        self.env.call("OnServerStatusChanged", 6000, "OFFLINE", "other")
        self.env.call("OnServerStatusChanged", 7000, "OFFLINE", "h2")
        self.env.advance(10)
        self.assertEqual(self.status(), [True])

    def test_recycle_and_stop(self):
        self.configure(SERVER)
        self.lua("t:recycle()")
        self.assertEqual(self.net_ops(), ["CreateServer", "DestroyServer", "CreateServer"])
        self.assertEqual(self.args("DestroyServer"), [[6000]])
        self.assertEqual(len(self.round_trip()), 1)
        self.lua("t:stop()")
        self.assertEqual(self.args("DestroyServer"), [[6000], [6000]])
        self.assertEqual(self.env.servers(), [])
        self.assertFalse(self.send())

    def test_server_data_ignored_in_other_modes(self):
        self.configure(BINDING)
        self.env.call("OnServerDataIn", 9001, REPLY, IP, 6000, "h2")
        self.assertEqual(self.got(), [])
        self.assertEqual(self.counters()["ignored"], 1)


# --------------------------------------------------------------------------- #
# configure() life cycle and robustness
# --------------------------------------------------------------------------- #

class TestTransportLifecycle(TransportCase):

    def test_reconfiguring_with_the_same_values_is_a_no_op(self):
        self.configure(EPHEMERAL)
        self.assertFalse(self.configure(EPHEMERAL))
        self.assertEqual(len(self.args("CreateNetworkConnection")), 1)

    def test_mode_switch_tears_down_the_previous_socket(self):
        self.configure(EPHEMERAL)
        self.configure(SERVER)
        self.assertEqual(self.net_ops(), ["CreateNetworkConnection", "NetPortOptions", "NetConnect",
                                          "NetDisconnect", "CreateServer"])
        self.configure(BINDING)
        self.assertEqual(self.net_ops()[-1], "DestroyServer")
        self.assertEqual(len(self.round_trip()), 1)
        self.assertEqual(self.args("SendToNetwork")[-1][0], 6001)

    def test_empty_ip_leaves_the_transport_idle(self):
        self.assertTrue(self.configure(BINDING, ""))
        self.assertFalse(self.ev("t.active"))
        self.assertFalse(self.send())
        self.assertEqual(self.net_ops(), [])
        self.assertEqual(self.env.active_timers(), 0)
        self.assertIn("idle", self.ev("t:describe()"))
        self.configure(EPHEMERAL, "  ")
        self.assertEqual(self.net_ops(), [])

    def test_ip_is_trimmed(self):
        self.configure(BINDING, " %s " % IP)
        self.assertEqual(self.ev("t.ip"), IP)
        self.assertEqual(len(self.round_trip()), 1)

    def test_unknown_mode_falls_back_to_network_binding(self):
        self.configure("Carrier Pigeon")
        self.assertEqual(self.ev("t.mode"), BINDING)
        self.assertTrue(any(line.startswith("warn:") and "Carrier Pigeon" in line for line in self.logs()))

    def test_send_rejects_non_strings_and_counts_api_errors(self):
        self.configure(BINDING)
        self.assertFalse(self.ev("t:send(nil)"))
        self.assertFalse(self.ev("t:send({})"))
        self.lua("""
            local hook = C4SHIM.netHook
            C4SHIM.netHook = function(op, ...)
              if op == 'SendToNetwork' then error('network stack down') end
              return hook(op, ...)
            end
        """)
        self.assertFalse(self.send())
        self.assertEqual(self.counters()["sendErrors"], 1)
        self.assertEqual(self.counters()["sent"], 0)
        self.assertTrue(any("C4:SendToNetwork failed" in line for line in self.logs()))

    def test_describe(self):
        self.configure(BINDING)
        self.assertEqual(self.ev("t:describe()"), "Network Binding to 192.168.1.50:6000 (socket not confirmed)")
        self.env.call("OnConnectionStatusChanged", 6001, 6000, "ONLINE")
        self.assertEqual(self.ev("t:describe()"), "Network Binding to 192.168.1.50:6000 (socket online)")
        self.configure(SERVER)
        self.assertIn("server created", self.ev("t:describe()"))

    def test_constants(self):
        self.assertEqual(lua_to_py(self.ev("T.MODES"), empty=list), [BINDING, EPHEMERAL, SOURCE6000, SERVER])
        self.assertEqual((self.ev("T.STATIC_BINDING"), self.ev("T.DYNAMIC_BINDING"), self.ev("T.H2_PORT")),
                         (6001, 6100, 6000))

    def test_uses_util_log_and_timer_by_default(self):
        self.lua("t = T.new(C4, U, {})")              # no callbacks at all
        self.configure(BINDING)
        self.assertEqual(self.env.active_timers(), 1)  # fallback timer via U.timer
        self.env.inject(REPLY, binding=6001)           # no onDatagram: must not fail
        self.assertTrue(any(line.startswith("info: transport: Network Binding") for line in self.logs()))

    def test_no_contract_violations_and_no_globals(self):
        for mode in (BINDING, EPHEMERAL, SOURCE6000, SERVER):
            self.configure(mode)
            self.round_trip()
            self.lua("t:recycle()")
            self.env.advance(5000)
        self.lua("t:stop()")
        self.env.assert_clean()
        self.lua("""
            local before = {}
            for k in pairs(_G) do before[k] = true end
            package.loaded['lib.transport'] = nil
            require('lib.transport')
            local found = {}
            for k in pairs(_G) do if not before[k] then found[#found + 1] = k end end
            leaked = found
        """)
        self.assertEqual(lua_to_py(self.ev("leaked"), empty=list), [])


if __name__ == "__main__":
    import unittest
    unittest.main()
