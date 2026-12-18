"""Smoke tests for src/driver.lua: the Control4 glue running on the C4 shim against H2Sim.

Covers the start-up contract (OnDriverInit / OnDriverLateInit, SPEC sections 2 and 6), the
SET_INPUT round trip, OFF/ON per Power Off Behavior, and a few regression guards for the
glue (pending replay, After H2 Restart, restart persistence, raw commands, globals).

Each test runs once per Lua runtime (RUNTIMES, default Lua 5.1 and LuaJIT 2.1). The
heartbeat has +-10 % jitter from math.random, whose sequence differs between the runtimes,
so the tests wait for conditions (run_until) instead of assuming exact timings.

Run: tests/run.sh -k driver_smoke
"""

import json
import unittest

from tests.harness.env import DRIVER_LUA, Env, H2Sim, RuntimeTestCase

VARIABLES = [
    ("ONLINE", "0", "BOOL"),
    ("CURRENT_PRESET_NUMBER", "0", "INT"),
    ("CURRENT_PRESET_NAME", "", "STRING"),
    ("CURRENT_PRESET_CONFIRMED", "0", "BOOL"),
    ("FTB_ACTIVE", "0", "BOOL"),
    ("BRIGHTNESS", "-1", "INT"),
    ("LAST_ERROR", "", "STRING"),
]

ENTRY_POINTS = {
    "OnDriverInit", "OnDriverLateInit", "OnDriverDestroyed", "OnPropertyChanged", "ExecuteCommand",
    "ReceivedFromProxy", "ReceivedFromNetwork", "OnConnectionStatusChanged", "OnNetworkBindingChanged",
    "OnServerDataIn", "OnServerStatusChanged", "GetCommandParamList",
}

INIT_ALLOWED = {"AddVariable", "ErrorLog", "DebugLog"}


def received(sim, cmd=None, status=None):
    """Datagrams the simulator received, as (record, first object) pairs."""
    out = []
    for rec in sim.received:
        if status is not None and rec["status"] != status:
            continue
        try:
            obj = json.loads(rec["payload"])[0]
        except (ValueError, IndexError, KeyError):
            continue
        if cmd is None or str(obj.get("cmd", "")).upper() == cmd:
            out.append((rec, obj))
    return out


def writes(sim):
    """Every write command (W....) the simulator received."""
    return [c for c in sim.cmds() if c.startswith("W")]


class DriverCase(RuntimeTestCase):
    def online_env(self, sim=None, **kwargs):
        """A driver that is online, probed and has read its preset list."""
        env = self.make_env(sim=sim or H2Sim(), **kwargs)
        ok = env.run_until(lambda: env.var("ONLINE") == "1"
                           and env.prop("Presets Discovered") != "None yet", timeout_ms=20000)
        self.assertTrue(ok, "driver did not come online: %s" % env.prop("Connection Status"))
        env.advance(3000)                      # let the post-discovery polls settle
        return env

    def tearDown(self):
        env = getattr(self, "env", None)
        if env is not None:
            env.assert_clean()
            self.assertEqual(env.error_logs(), [])


class TestInitAndLateInit(DriverCase):
    def test_on_driver_init_only_adds_the_variables_in_order(self):
        env = self.make_env(start=False)
        env.shim.loadDriver(str(DRIVER_LUA))
        env.shim["inInit"] = True                 # the shim's init guard (any other C4 call raises)
        try:
            env.call("OnDriverInit", "DIT_ADDING")
        finally:
            env.shim["inInit"] = False
        self.assertTrue(set(c["name"] for c in env.calls()) <= INIT_ALLOWED, env.calls())
        defs = [(d["name"], d["value"], d["type"]) for d in env.variable_defs()]
        self.assertEqual(defs, VARIABLES)
        self.assertTrue(all(d["readOnly"] and not d["hidden"] for d in env.variable_defs()))
        env.call("OnDriverLateInit", "DIT_ADDING")
        env.assert_clean()

    def test_late_init_builds_everything_but_sends_no_command(self):
        self.env = env = self.make_env()
        start = env.now
        # Status, lists and visibility exist right after LateInit, before any traffic.
        self.assertEqual(env.prop("Driver Version"), "1")
        self.assertEqual(env.prop("Connection Status"), "Connecting to 192.168.1.50")
        self.assertEqual(env.prop("Capabilities"), "Unknown")
        self.assertEqual(env.prop("Presets Discovered"), "None yet")
        layout = env.prop_list("Preset 1 Layout")
        self.assertEqual(layout[:3], ["(none)", "1", "2"])           # numeric fallback until discovery
        self.assertEqual(layout[-1], "128")                          # Max Preset Number
        self.assertEqual(env.prop_list("Power On Preset")[0], "(last used)")
        self.assertEqual(env.prop_list("Screen"), [str(i) for i in range(1, 17)])
        self.assertEqual([env.prop_hidden("Preset %d Layout" % n) for n in range(1, 9)], [False] * 8)
        self.assertTrue(env.prop_hidden("Power Off Preset"))          # Fade to Black mode
        self.assertEqual(env.tx(), [])
        self.assertEqual(env.notifies(), [])
        self.assertEqual(env.events(), [])

        # The first heartbeat (R0103) goes out 2-5 s after LateInit.
        env.run_until(lambda: env.tx_log, timeout_ms=6000)
        first = env.tx_log[0]
        self.assertGreaterEqual(first["t"] - start, 2000)
        self.assertLessEqual(first["t"] - start, 5000)
        self.assertEqual(json.loads(first["payload"]), [{"cmd": "R0103", "param0": 0, "param1": 0, "param2": 0}])

        # Online after two replies, then probes and discovery; still no write and no power notify.
        env.run_until(lambda: env.prop("Presets Discovered") != "None yet", timeout_ms=15000)
        env.advance(5000)
        self.assertEqual(env.var("ONLINE"), "1")
        self.assertEqual(env.binding_status(6001), "online")
        self.assertEqual(env.events(), ["Device Online"])
        self.assertEqual(writes(env.sim), [])
        self.assertEqual(env.notifies(), [])
        self.assertTrue(set(["R0400", "R0401", "R0118", "R0405", "R0600"]) <= set(env.sent_cmds()))
        self.assertEqual(env.prop("Capabilities"), "Screens R0400: yes \u00b7 State R0401: yes \u00b7 Init R0118: yes")
        self.assertRegex(env.prop("Presets Discovered"), r"^6 presets \(screen 1\) at \d\d:\d\d$")
        self.assertEqual(env.prop_list("Preset 1 Layout"),
                         ["(none)", "1 - Full Wall", "2 - Quad View", "3 - Apple TV Full", "4 - Side by Side",
                          "6 - Signage", "8 - Caf\u00e9 Mode"])
        self.assertEqual(env.prop_list("Screen"), ["1 - Main Wall", "1"])  # stored value spliced in
        self.assertEqual(env.param_list("Recall Preset", "Preset")[0], "1 - Full Wall")
        # R0401 answered, but its FTB reading is not adopted until it has agreed with one
        # of the driver's own acknowledged W0409s (the polarity of Ftb.enable is unknown).
        self.assertEqual(env.prop("Wall State"), "Unknown")
        self.assertEqual(env.var("FTB_ACTIVE"), "0")
        self.assertEqual(env.prop("Setup Checklist"), "All good")
        self.assertTrue(env.prop("Connection Status").startswith("Online 192.168.1.50 ("))

    def test_no_ip_means_no_traffic_and_a_checklist_item(self):
        self.env = env = self.make_env(ip="")
        env.advance(15000)
        self.assertEqual(env.tx(), [])
        self.assertEqual(env.prop("Connection Status"), "Not configured")
        self.assertIn("No IP address", env.prop("Setup Checklist"))
        self.assertEqual(env.binding_status(6001), "offline")
        env.set_ip("192.168.1.50")
        self.assertTrue(env.run_until(lambda: env.var("ONLINE") == "1", timeout_ms=10000))

    def test_only_the_entry_points_are_global(self):
        bare = self.make_env(start=False, sim=None)
        before = set(bare.lua.eval("(function() local t = {} for k in pairs(_G) do t[#t + 1] = k end return t end)()").values())
        self.env = env = self.make_env()
        after = set(env.lua.eval("(function() local t = {} for k in pairs(_G) do t[#t + 1] = k end return t end)()").values())
        self.assertEqual(after - before, ENTRY_POINTS)

    def test_restart_is_silent_and_restores_state(self):
        env = self.online_env()
        env.set_property("Preset 1 Layout", "3 - Apple TV Full")
        env.proxy("ON")
        env.proxy("SET_INPUT", {"INPUT": "1001"})
        env.advance(6000)
        env.proxy("OFF")
        env.advance(4000)
        self.assertEqual(env.notify_cmds(), ["INPUT_CHANGED", "ON", "OFF"])
        sim = env.sim
        sim.clear_log()
        self.env = env2 = env.restart("DIT_STARTUP", gap_ms=30000)
        # Variables and lists come back from persistence before any traffic.
        self.assertEqual(env2.var("CURRENT_PRESET_NUMBER"), "3")
        self.assertEqual(env2.var("CURRENT_PRESET_NAME"), "Apple TV Full")
        self.assertEqual(env2.var("CURRENT_PRESET_CONFIRMED"), "0")       # assumed after a restart
        self.assertEqual(env2.var("FTB_ACTIVE"), "1")
        self.assertEqual(env2.prop("Current Preset"), "3 - Apple TV Full (assumed)")
        self.assertEqual(env2.prop("Preset 1 Layout"), "3 - Apple TV Full")
        self.assertIn("3 - Apple TV Full", env2.prop_list("Preset 1 Layout"))   # from the cache
        env2.advance(30000)
        self.assertEqual(writes(sim), [])                                  # nothing sent to the wall
        self.assertEqual(env2.notifies(), [])                              # no ON/OFF/INPUT_CHANGED
        self.assertEqual(env2.events(), ["Device Online"])
        self.assertEqual(env2.prop("Wall State"), "Black (confirmed)")      # R0401 agrees

    def test_announce_power_at_startup(self):
        env = self.online_env()
        env.proxy("OFF")
        env.advance(4000)
        env.set_property("Announce Power at Startup", "Yes")
        self.env = env2 = env.restart("DIT_STARTUP")
        self.assertEqual(env2.notify_cmds(), ["OFF"])

    def test_destroy_cancels_every_timer(self):
        self.env = env = self.online_env()
        self.assertGreater(env.active_timers(), 0)
        env.destroy()
        self.assertEqual(env.active_timers(), 0)
        self.assertIn("state", env.persisted())
        self.assertIn("driver", env.persisted())


class TestSetInput(DriverCase):
    def setUp(self):
        self.env = env = self.online_env()
        env.set_property("Preset 1 Layout", "3 - Apple TV Full")
        env.set_property("Preset 2 Layout", "(none)")
        env.clear()

    def test_on_then_set_input_round_trip(self):
        env, sim = self.env, self.env.sim
        env.proxy("ON")
        env.advance(40)
        env.proxy("SET_INPUT", {"INPUT": "1001", "OUTPUT": "2000"})
        self.assertEqual(env.notifies(), [])                    # nothing before the H2 acks
        self.assertTrue(env.run_until(lambda: len(env.notifies()) == 2, timeout_ms=8000))

        # Preset first (presetId = number - 1), then un-black (standard polarity: picture = 1).
        ok = [obj for _, obj in received(sim, status="ok")]
        self.assertEqual(ok[0], {"cmd": "W0605", "deviceId": 0, "screenId": 0, "presetId": 2})
        self.assertEqual(ok[1], {"cmd": "W0409", "deviceId": 0, "screenId": 0, "type": 1})
        self.assertEqual((sim.current_preset, sim.ftb), (2, False))

        # INPUT_CHANGED after the W0605 ack, ON after the W0409 ack.
        changed, on = env.notifies()
        self.assertEqual((changed["cmd"], changed["params"], changed["binding"]), ("INPUT_CHANGED", {"INPUT": "1001"}, 5001))
        self.assertEqual(on["cmd"], "ON")
        w0605 = received(sim, "W0605", "ok")[0][0]
        w0409 = received(sim, "W0409", "ok")[-1][0]
        self.assertGreaterEqual(changed["t"], w0605["t"] + sim.latency_ms)
        self.assertGreaterEqual(on["t"], w0409["t"] + sim.latency_ms)

        self.assertEqual(env.var("CURRENT_PRESET_NUMBER"), "3")
        self.assertEqual(env.var("CURRENT_PRESET_NAME"), "Apple TV Full")
        self.assertEqual(env.var("CURRENT_PRESET_CONFIRMED"), "1")
        self.assertEqual(env.var("FTB_ACTIVE"), "0")
        self.assertEqual(env.prop("Current Preset"), "3 - Apple TV Full (confirmed)")
        # Fresh install: the wall state was unknown (the startup R0401 reading is not
        # trusted before it has been verified), so the acked un-black is a change.
        self.assertEqual(env.events(), ["Preset Recalled", "Fade To Black Off"])
        self.assertEqual(env.persisted("driver")["lastInput"], 1)

    def test_settled_sequence_has_no_retries(self):
        env, sim = self.env, self.env.sim
        env.set_property("Post-Write Settle (ms)", "350")       # longer than the sim's W0605 busy window
        env.proxy("SET_INPUT", {"INPUT": "1001"})
        env.advance(3000)
        self.assertEqual(writes(sim), ["W0605", "W0409"])
        self.assertEqual([r["status"] for r, _ in received(sim) if r["cmds"][0].startswith("W")], ["ok", "ok"])

    def test_none_mapping_only_unblacks_and_reports_at_once(self):
        env, sim = self.env, self.env.sim
        sim.ftb = True
        env.proxy("SET_INPUT", {"INPUT": "1002"})
        self.assertEqual(env.notify_cmds(), ["INPUT_CHANGED"])  # at once, before any ack
        self.assertEqual(env.notifies("INPUT_CHANGED")[0]["params"], {"INPUT": "1002"})
        env.advance(3000)
        self.assertEqual(writes(sim), ["W0409"])
        self.assertFalse(sim.ftb)

    def test_duplicate_within_two_seconds_is_ignored(self):
        env, sim = self.env, self.env.sim
        env.proxy("SET_INPUT", {"INPUT": "1001"})
        env.advance(500)
        env.proxy("SET_INPUT", {"INPUT": "1001"})
        env.advance(4000)
        self.assertEqual(sim.cmds("ok").count("W0605"), 1)
        self.assertEqual(len(env.notifies("INPUT_CHANGED")), 1)
        env.proxy("SET_INPUT", {"INPUT": "1001"})              # > 2 s later: sent again (self-heal)
        env.advance(4000)
        self.assertEqual(sim.cmds("ok").count("W0605"), 2)

    def test_inputs_outside_the_eight_slots_are_ignored(self):
        env = self.env
        for value in ("1009", "1000", "abc"):
            env.proxy("SET_INPUT", {"INPUT": value})
        env.advance(3000)
        self.assertEqual(writes(env.sim), [])
        self.assertEqual(env.notifies(), [])

    def test_optimistic_mode_reports_immediately(self):
        env = self.env
        env.set_property("Notification Mode", "Optimistic")
        env.proxy("SET_INPUT", {"INPUT": "1001"})
        self.assertEqual(env.notify_cmds(), ["INPUT_CHANGED", "ON"])
        self.assertEqual(env.var("CURRENT_PRESET_CONFIRMED"), "0")
        env.advance(4000)
        self.assertEqual(env.sim.current_preset, 2)


class TestPower(DriverCase):
    def setUp(self):
        self.env = env = self.online_env()
        env.set_property("Preset 1 Layout", "3 - Apple TV Full")
        env.set_property("Preset 2 Layout", "2 - Quad View")
        env.proxy("ON")
        env.proxy("SET_INPUT", {"INPUT": "1001"})
        self.assertTrue(env.run_until(lambda: "ON" in env.notify_cmds(), timeout_ms=8000))
        env.advance(3000)
        env.clear()

    def test_off_fades_to_black_and_on_restores_the_last_input(self):
        env, sim = self.env, self.env.sim
        env.proxy("OFF")
        self.assertEqual(env.notifies(), [])
        self.assertTrue(env.run_until(lambda: env.notify_cmds() == ["OFF"], timeout_ms=5000))
        self.assertEqual(received(sim, "W0409", "ok")[-1][1]["type"], 0)    # standard polarity: black = 0
        self.assertTrue(sim.ftb)
        self.assertEqual(env.var("FTB_ACTIVE"), "1")
        self.assertEqual(env.events(), ["Fade To Black On"])
        self.assertEqual(env.prop("Wall State"), "Black (confirmed)")

        env.clear()
        env.proxy("ON")                                           # stand-alone: no SET_INPUT follows
        env.advance(200)
        self.assertEqual(env.tx(), [])                            # held 300 ms for a SET_INPUT
        self.assertTrue(env.run_until(lambda: "ON" in env.notify_cmds(), timeout_ms=8000))
        self.assertEqual([o["presetId"] for _, o in received(sim, "W0605", "ok")], [2])  # lastInput's layout
        self.assertFalse(sim.ftb)
        self.assertEqual(env.notify_cmds(), ["INPUT_CHANGED", "ON"])
        self.assertEqual(env.notifies("INPUT_CHANGED")[0]["params"], {"INPUT": "1001"})
        self.assertEqual(env.events(), ["Preset Recalled", "Fade To Black Off"])

    def test_on_with_set_input_in_the_hold_window_is_one_selection(self):
        env, sim = self.env, self.env.sim
        env.set_property("Power On Preset", "8 - Caf\u00e9 Mode")
        env.proxy("OFF")
        env.advance(3000)
        env.clear()
        env.proxy("ON")
        env.advance(250)
        env.proxy("SET_INPUT", {"INPUT": "1002"})
        env.advance(6000)
        self.assertEqual([o["presetId"] for _, o in received(sim, "W0605")], [1])   # Power On Preset unused
        self.assertEqual(env.notify_cmds(), ["INPUT_CHANGED", "ON"])

    def test_power_on_preset_is_used_for_a_standalone_on(self):
        env, sim = self.env, self.env.sim
        env.set_property("Power On Preset", "8 - Caf\u00e9 Mode")
        env.proxy("ON")
        env.advance(6000)
        self.assertEqual([o["presetId"] for _, o in received(sim, "W0605", "ok")], [7])
        self.assertEqual(env.notifies("INPUT_CHANGED"), [])        # preset 8 is not mapped to a slot

    def test_off_wins_over_a_queued_unblack(self):
        env, sim = self.env, self.env.sim                       # the wall is on (setUp)
        env.proxy("ON")
        env.proxy("SET_INPUT", {"INPUT": "1002"})
        env.advance(10)                                           # W0605 in flight, un-black queued
        env.proxy("OFF")
        env.advance(6000)
        self.assertTrue(sim.ftb)
        self.assertEqual(sim.current_preset, 1)
        self.assertEqual(env.notify_cmds(), ["INPUT_CHANGED", "OFF"])
        types = [o["type"] for _, o in received(sim, "W0409")]
        self.assertEqual(types, [0] * len(types))                # the un-black was never sent

    def test_every_power_request_is_answered(self):
        env, sim = self.env, self.env.sim
        env.proxy("OFF")
        env.advance(3000)
        env.proxy("ON")
        env.proxy("SET_INPUT", {"INPUT": "1002"})
        env.advance(10)
        env.proxy("OFF")                                          # before the un-black was acked
        env.advance(6000)
        env.proxy("OFF")                                          # already black: re-sent and answered
        env.advance(4000)
        self.assertTrue(sim.ftb)
        self.assertEqual(env.notify_cmds(), ["OFF", "INPUT_CHANGED", "OFF", "OFF"])

    def test_recall_preset_mode(self):
        env, sim = self.env, self.env.sim
        env.set_property("Power Off Behavior", "Recall Preset")
        self.assertFalse(env.prop_hidden("Power Off Preset"))
        self.assertIn("Power Off Preset not set", env.prop("Setup Checklist"))
        env.set_property("Power Off Preset", "6 - Signage")
        env.proxy("OFF")
        env.advance(3000)
        self.assertEqual(writes(sim), ["W0605"])
        self.assertEqual((sim.current_preset, sim.ftb), (5, False))
        self.assertEqual(env.notify_cmds(), ["OFF"])              # no INPUT_CHANGED for the off preset

    def test_do_nothing_mode_sends_no_traffic(self):
        env = self.env
        env.set_property("Power Off Behavior", "Do Nothing")
        env.proxy("OFF")
        env.advance(500)
        env.proxy("ON")
        env.advance(3000)
        self.assertEqual(writes(env.sim), [])
        self.assertEqual(env.notify_cmds(), ["OFF", "ON"])

    def test_inverted_write_polarity(self):
        env, sim = self.env, self.env.sim
        env.set_property("FTB Write Polarity", "Inverted")
        env.proxy("OFF")
        env.advance(3000)
        self.assertEqual(received(sim, "W0409")[-1][1]["type"], 1)


class TestRecovery(DriverCase):
    def test_failed_command_is_replayed_when_the_h2_answers_again(self):
        self.env = env = self.online_env()
        sim = env.sim
        sim.offline = True
        env.proxy("OFF")                                          # all three attempts are lost
        env.advance(8000)
        self.assertEqual(env.events(), ["Device Online", "Command Failed"])
        self.assertIn("kept pending", env.prop("Last Error"))
        self.assertEqual(env.notifies(), [])
        sim.offline = False
        self.assertTrue(env.run_until(lambda: env.notify_cmds() == ["OFF"], timeout_ms=70000))
        self.assertTrue(sim.ftb)

    def test_pending_off_survives_a_driver_restart(self):
        env = self.online_env()
        sim = env.sim
        sim.offline = True
        env.proxy("OFF")
        env.advance(8000)
        self.env = env2 = env.restart("DIT_UPDATING", gap_ms=5000)
        sim.offline = False
        self.assertTrue(env2.run_until(lambda: env2.notify_cmds() == ["OFF"], timeout_ms=30000))
        self.assertTrue(sim.ftb)

    def test_reapply_after_an_h2_restart(self):
        self.env = env = self.online_env()
        sim = env.sim
        env.set_property("After H2 Restart", "Re-apply")
        env.set_property("Preset 1 Layout", "3 - Apple TV Full")
        env.proxy("SET_INPUT", {"INPUT": "1001"})
        env.advance(6000)
        env.proxy("OFF")
        env.advance(4000)
        sim.offline = True
        env.advance(240000)                                       # > 3 min outage
        self.assertEqual(env.var("ONLINE"), "0")
        sim.offline = False
        sim.boot(env.now, ramp_ms=10000)                          # comes back un-blacked, booting
        env.advance(40000)
        self.assertEqual((sim.current_preset, sim.ftb), (2, True))  # Control4's state re-applied
        self.assertEqual(env.var("ONLINE"), "1")

    def test_mark_unknown_after_an_h2_restart(self):
        self.env = env = self.online_env()
        sim = env.sim
        env.set_property("Preset 1 Layout", "3 - Apple TV Full")
        env.proxy("SET_INPUT", {"INPUT": "1001"})
        env.advance(6000)
        sim.offline = True
        env.advance(240000)
        sim.offline = False
        sim.boot(env.now, ramp_ms=10000)
        sim.clear_log()
        env.advance(40000)
        self.assertEqual(writes(sim), [])
        self.assertEqual(env.var("CURRENT_PRESET_CONFIRMED"), "0")
        self.assertEqual(env.prop("Current Preset"), "3 - Apple TV Full (assumed)")


class TestActionsAndCommands(DriverCase):
    def setUp(self):
        self.env = self.online_env()
        self.env.clear()

    def test_raw_command_allow_and_block_rules(self):
        env, sim = self.env, self.env.sim
        read = '[{"cmd":"R0103","param0":0,"param1":0,"param2":0}]'
        env.action("RAW_COMMAND", JSON=read)                       # Allow Raw Commands = No
        env.set_property("Allow Raw Commands", "Read Only")
        env.action("RAW_COMMAND", JSON='[{"cmd":"W0409","deviceId":0,"screenId":0,"type":0}]')
        env.action("RAW_COMMAND", JSON=read)
        env.advance(1000)
        env.set_property("Allow Raw Commands", "All Except Destructive")
        env.action("RAW_COMMAND", JSON='[{"cmd":"R0400","deviceId":0},{"cmd":"w010b","deviceId":0}]')
        env.action("RAW_COMMAND", JSON='{"cmd":"W0602","deviceId":0,"screenId":0,"presetId":1}')
        env.action("RAW_COMMAND", JSON='[{"cmd":"W0409","deviceId":0,"screenId":0,"type":0}]')
        env.advance(2000)
        self.assertEqual(writes(sim), ["W0409"])
        self.assertNotIn("R0400", sim.cmds())                    # the batched datagram was refused whole
        self.assertEqual(sim.factory_resets, 0)
        prints = env.prints()
        self.assertTrue(any("disabled" in p for p in prints))
        self.assertTrue(any("only read commands" in p for p in prints))
        self.assertTrue(any("Raw R0103 reply" in p for p in prints))
        self.assertEqual(sum("always blocked" in p for p in prints), 2)

    def test_test_connection_reports_the_round_trip(self):
        env = self.env
        env.action("TEST_CONNECTION")
        env.advance(1000)
        self.assertTrue(any("replied in" in p for p in env.prints()), env.prints())

    def test_test_connection_without_replies_suggests_another_transport(self):
        self.env = env = self.make_env(sim=H2Sim(offline=True))
        env.action("TEST_CONNECTION")
        env.advance(3000)
        self.assertIn("UDP Transport to 'Dynamic - Ephemeral Port'", env.prop("Last Error"))

    def test_recall_by_number_reports_the_mapped_input(self):
        env = self.env
        env.bind_source(3, 303, "Wall - Quad View")
        env.set_property("Preset 3 Layout", "2 - Quad View")
        env.set_property("Programming Recall Selects Room Source", "Yes")
        env.execute("Recall Preset", {"Preset": "2 - Quad View"})
        env.advance(4000)
        self.assertEqual(env.sim.current_preset, 1)
        self.assertEqual(env.notifies("INPUT_CHANGED")[0]["params"], {"INPUT": "1003"})
        self.assertEqual([(d["device"], d["cmd"], d["params"]) for d in env.to_device()],
                         [(200, "SELECT_VIDEO_DEVICE", {"deviceid": 303})])
        env.clear()
        env.execute("Stage Preset", {"Preset": "6 - Signage"})       # unmapped, never un-blacks
        env.advance(3000)
        self.assertEqual(writes(env.sim), ["W0605"])
        self.assertEqual(env.notifies(), [])
        self.assertEqual(env.var("CURRENT_PRESET_NAME"), "Signage")

    def test_presets_in_use_hides_rows(self):
        env = self.env
        env.set_property("Presets In Use", "3")
        self.assertEqual([env.prop_hidden("Preset %d Layout" % n) for n in range(1, 9)],
                         [False] * 3 + [True] * 5)


if __name__ == "__main__":
    unittest.main()
