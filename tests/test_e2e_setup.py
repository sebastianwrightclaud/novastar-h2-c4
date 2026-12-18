"""End-to-end scenarios: Composer setup, preset discovery and commissioning tools.

SPEC.md section 2 (OnDriverInit / OnDriverLateInit), 3.1 (properties), 3.3
(actions, RAW_COMMAND), 5 (discovery, Setup Checklist, Preset Map) and 6
(variables). Shared helpers live in tests/test_e2e_sources.py.
"""

from __future__ import annotations

import re
import unittest

from tests.harness import H2Sim
from tests.test_e2e_sources import (DEFAULT_ITEMS, ROUND_COUNTS, SEP, E2ECase, count, diag, h2_cmds,
                                    inputs, leading_int, writes)

SLOT_RE = r"\b(P|Preset ){slot}\b"
LAYOUT_PROPS = ["Preset %d Layout" % n for n in range(1, 9)]


def slot_re(slot):
    return SLOT_RE.format(slot=slot)


class TestInitAndDefaults(E2ECase):

    def test_variables_in_fixed_order_and_driver_version(self):
        """SPEC 6: OnDriverInit adds exactly these read-only variables, in this order, with
        these types and initial values. SPEC 3.1: Driver Version comes from
        GetDriverConfigInfo("version"). SPEC 2: the init guard is respected."""
        env = self.boot(warm=False)
        defs = [(d.name, d.type, d.value) for d in env.variable_defs()]
        self.assertEqual(defs, [
            ("ONLINE", "BOOL", "0"),
            ("CURRENT_PRESET_NUMBER", "INT", "0"),
            ("CURRENT_PRESET_NAME", "STRING", ""),
            ("CURRENT_PRESET_CONFIRMED", "BOOL", "0"),
            ("FTB_ACTIVE", "BOOL", "0"),
            ("BRIGHTNESS", "INT", "-1"),
            ("LAST_ERROR", "STRING", ""),
        ])
        self.assertTrue(all(d.readOnly for d in env.variable_defs()))
        self.assertEqual(env.prop("Driver Version"), "1")
        env.assert_clean()

    def test_no_writes_at_first_start(self):
        """SPEC 2: OnDriverLateInit (and the startup that follows it) sends no
        state-changing command to the H2 and no ON/OFF notify."""
        env = self.boot(warm=False)
        self.assertEqual(env.notifies(), [])
        env.advance(60000)
        self.assertEqual(writes(env, status=None), [], diag(env))
        self.assertEqual(env.notifies("ON") + env.notifies("OFF"), [])
        self.assertEqual(env.var("ONLINE"), "1", diag(env))
        env.assert_clean()

    def test_first_heartbeat_two_to_five_seconds_after_late_init(self):
        """SPEC 2 OnDriverLateInit step 7: the first heartbeat is scheduled 2-5 s later."""
        env = self.boot(warm=False)
        t0 = env.now
        env.advance(1990)
        self.assertEqual(h2_cmds(env), [], "traffic before the first heartbeat is due")
        env.advance(3100)
        first = h2_cmds(env)
        self.assertTrue(first, diag(env))
        self.assertEqual(first[0].cmd, "R0103")
        self.assertGreaterEqual(first[0].t - t0, 2000)
        self.assertLessEqual(first[0].t - t0, 5000)

    def test_no_ip_then_ip_set_on_the_network_tab(self):
        """SPEC 3.1 (no IP property; the IP comes from the 6001 binding) + SPEC 5 Setup
        Checklist "no IP": nothing is sent without an address; setting the address on the
        Network tab (OnNetworkBindingChanged) starts the transport."""
        env = self.boot(ip="", warm=False)
        env.advance(20000)
        self.assertEqual(env.tx(), [])
        self.assertTrue((env.prop("Connection Status") or "").startswith("Not configured"),
                        env.prop("Connection Status"))
        self.assertRegex(env.prop("Setup Checklist") or "", r"\bIP\b")

        env.set_ip("192.168.1.50")
        self.warm_up(env)
        self.assertNotRegex(env.prop("Setup Checklist") or "", r"\bIP\b")
        self.assertEqual(env.prop("Setup Checklist"), "All good")

    def test_debug_mode_turns_itself_off_after_10_hours(self):
        """SPEC 2 logging: Debug Mode turns itself off after 10 h (one-shot timer)."""
        env = self.boot(props={"Poll Interval (s)": "300"})
        env.set_property("Debug Mode", "On")
        env.advance(int(9.5 * 3600000))
        self.assertEqual(env.prop("Debug Mode"), "On")
        env.advance(int(0.6 * 3600000))
        self.assertEqual(env.prop("Debug Mode"), "Off", diag(env))

    def test_every_action_and_command_runs_cleanly(self):
        """SPEC 3.2/3.3: every command and action name of driver.xml is handled without a
        Lua error; the diagnostic actions never write to the H2."""
        env = self.boot()
        for name in ("REFRESH", "REPROBE", "TEST_CONNECTION", "PRINT_PRESETS", "PRINT_DIAGNOSTICS",
                     "PAUSE_POLLING", "RESUME_POLLING"):
            env.action(name)
            env.advance(5000)
        self.assertNoWrites(env)
        env.assert_clean()

        for cmd, params in (("Recall Preset", {"Preset": "2 - Quad View"}),
                            ("Recall Preset Number", {"Number": "3"}),
                            ("Stage Preset", {"Preset": "4 - Side by Side"}),
                            ("Step Preset", {"Direction": "Next"}),
                            ("Step Preset", {"Direction": "Previous"}),
                            ("Set Fade To Black", {"State": "Toggle"}),
                            ("Set Brightness", {"Level": "80"}),
                            ("Step Brightness", {"Direction": "Down", "Amount": "5"}),
                            ("Save Brightness", {}),
                            ("Refresh Presets", {})):
            env.execute(cmd, params)
            self.idle(env, 4000)
        env.action("CLEAR_CACHE")
        env.advance(5000)
        env.assert_clean()


class TestSetupChecklist(E2ECase):

    def test_all_good_after_discovery(self):
        """SPEC 3.1 Setup Checklist: "All good" when nothing applies."""
        env = self.boot()
        self.assertEqual(env.prop("Setup Checklist"), "All good", diag(env))

    def test_slot_and_binding_mismatches(self):
        """SPEC 5 Setup Checklist: "mapped slot with no bound source" and "bound source
        with (none) mapping" are listed for the slots concerned and clear when fixed."""
        env = self.boot(bound={2: (502, "Cable Box")})
        checklist = env.prop("Setup Checklist") or ""
        self.assertRegex(checklist, slot_re(2), "bound source with a (none) mapping")
        self.assertNotRegex(checklist, slot_re(1))

        self.map_slot(env, 1, 3)                  # mapped, nothing bound
        env.advance(1000)
        checklist = env.prop("Setup Checklist") or ""
        self.assertRegex(checklist, slot_re(1), "mapped slot without a bound source")

        self.map_slot(env, 2, 4)                  # the bound slot now has a mapping
        self.map_slot(env, 1, None)
        env.advance(1000)
        self.assertEqual(env.prop("Setup Checklist"), "All good", diag(env))

    def test_screen_not_found(self):
        """SPEC 5 discovery: R0405 validates the screen and only ever warns ("screen not
        found" in the Setup Checklist); control is never blocked."""
        env = self.boot(props={"Screen": "2"}, warm=False)   # the H2 only has screen 1

        def flagged():
            return re.search(r"(?i)screen.*not found|not found.*screen", env.prop("Setup Checklist") or "")
        self.wait(env, flagged, 120000, 100, "the screen-not-found checklist item")
        self.assertGreaterEqual(count(env, "R0405"), 1)
        t0 = env.now
        env.execute("Recall Preset Number", {"Number": "1"})
        self.idle(env)
        sent = [c for c in h2_cmds(env, t0, "W0605")]
        self.assertTrue(sent, "a screen warning must not block control\n" + diag(env))
        self.assertEqual(sent[0].obj.get("screenid"), 1)

    def test_missing_and_changed_presets_after_refresh(self):
        """SPEC 5 discovery "on change": Preset List Changed fires and every DYNAMIC_LIST is
        redrawn with the stored values spliced in; the checklist lists "preset missing on
        H2" and "preset name changed" for the mapped slots."""
        env = self.boot()
        self.map_slot(env, 1, 3)                  # "3 - Apple TV Full"
        self.map_slot(env, 2, 6)                  # "6 - Signage"
        env.clear()
        env.sim.presets[0][2] = "Apple TV 4K"     # renamed in the H2 web UI
        del env.sim.presets[0][5]                 # deleted
        env.sim.presets[0][9] = "New Layout"      # added

        env.action("REFRESH")
        self.wait(env, lambda: "Preset List Changed" in env.events(), 30000, 50, "Preset List Changed")
        env.advance(3000)
        self.assertEqual(env.events().count("Preset List Changed"), 1)
        for prop in LAYOUT_PROPS + ["Power Off Preset", "Power On Preset"]:
            items = env.prop_list(prop) or []
            self.assertIn("10 - New Layout", items, prop)
            self.assertIn("3 - Apple TV 4K", items, prop)
            self.assertIn(env.prop(prop), items, prop + ": stored value not spliced in")
        self.assertEqual(leading_int(env.prop("Preset 1 Layout")), 3)
        self.assertEqual(leading_int(env.prop("Preset 2 Layout")), 6)
        recall = env.param_list("Recall Preset", "Preset")
        self.assertIn("10 - New Layout", recall)
        self.assertNotIn("6 - Signage", recall)

        checklist = env.prop("Setup Checklist") or ""
        self.assertRegex(checklist, r"(?i)missing", diag(env))
        self.assertRegex(checklist, r"(?i)changed", diag(env))
        self.assertRegex(checklist, slot_re(1))
        self.assertRegex(checklist, slot_re(2))

    def test_refresh_without_change_fires_no_event(self):
        """SPEC 5 discovery: Preset List Changed fires only on change."""
        env = self.boot()
        env.execute("Refresh Presets")
        self.idle(env, 10000)
        self.assertGreaterEqual(count(env, "R0600"), 1, diag(env))
        self.assertNotIn("Preset List Changed", env.events())
        self.assertEqual(env.prop_list("Preset 1 Layout"), ["(none)"] + DEFAULT_ITEMS)

    def test_preset_map(self):
        """SPEC 5 status: Preset Map shows each slot as "P<n> [<bound source name or —>] ->
        <mapping>", joined by " · "."""
        env = self.boot(bound={1: (501, "Apple TV")})
        self.map_slot(env, 1, 3)
        env.advance(1000)
        pm = env.prop("Preset Map") or ""
        self.assertIn("P1 [Apple TV] -> 3 - Apple TV Full", pm)
        self.assertIn("P2 [—] -> (none)", pm)
        parts = pm.split(SEP)
        self.assertTrue(parts[0].startswith("P1 ["), pm)
        self.assertTrue(parts[1].startswith("P2 ["), pm)


class TestPresetLists(E2ECase):

    def test_sparse_preset_ids(self):
        """SPEC 4 presets / PLAN 1.1: preset ids can have gaps; lists show "<id+1> -
        <name>" sorted by number with no invented entries for a complete list, and a recall
        always uses the real presetId."""
        env = self.boot()
        self.assertEqual(env.prop_list("Preset 1 Layout"), ["(none)"] + DEFAULT_ITEMS)
        self.assertEqual(env.prop_list("Power On Preset"), ["(last used)"] + DEFAULT_ITEMS)
        self.assertEqual(env.prop_list("Power Off Preset"), ["(none)"] + DEFAULT_ITEMS)
        self.map_slot(env, 1, 8)
        self.map_slot(env, 2, 6)
        t0 = env.now
        self.select(env, 1)
        self.idle(env)
        self.assertEqual(env.sim.current_preset, 7)
        self.select(env, 2)
        self.idle(env)
        self.assertEqual(env.sim.current_preset, 5)
        self.assertEqual([w for w in writes(env, t0) if w[0] == "W0605"], [("W0605", 7), ("W0605", 5)])

    def test_unicode_and_commas_in_preset_names(self):
        """SPEC 4 sanitizeName: commas become spaces, whitespace collapses, names are cut to
        40 characters on UTF-8 code-point boundaries; escaped JSON names are decoded."""
        names = {0: "Café, Bar", 1: "大屏幕全景模式",
                 2: "Ω" * 45, 3: "  Spaces   and\ttabs  ", 4: 'Quote "Q" & ü'}
        env = self.boot(sim=H2Sim(presets={0: names}, ascii_escape=True))
        expected = ["1 - Café Bar", "2 - 大屏幕全景模式",
                    "3 - " + "Ω" * 40, "4 - Spaces and tabs", '5 - Quote "Q" & ü']
        items = env.prop_list("Preset 1 Layout") or []
        self.assertEqual(items, ["(none)"] + expected)
        for it in items:
            it.encode("utf-8")                    # raises on a split multi-byte character
        self.assertEqual(env.param_list("Recall Preset", "Preset"), expected)

        self.map_slot(env, 1, 1)
        self.select(env, 1)
        self.idle(env)
        self.assertEqual(env.sim.current_preset, 0)
        self.assertEqual(env.var("CURRENT_PRESET_NAME"), "Café Bar")

    def test_truncated_preset_list_is_salvaged_with_numeric_fallback(self):
        """SPEC 5 discovery: an undecodable (cut at 1024 bytes) R0600 reply is salvaged and
        marked partial; complete entries keep their names, the rest of 1..max(64, highest
        mapped, Max Preset Number) is offered as plain numbers, and the checklist says
        "partial preset list"."""
        names = {i: "Layout %02d Long Descriptive Name" % (i + 1) for i in range(40)}
        probe = H2Sim(presets={0: names}, truncate_at=1024)
        raw = probe.handle('[{"cmd":"R0600","param0":0,"param1":0}]', 0)[0][1].decode("utf-8", "replace")
        complete = [int(m.group(1)) for m in re.finditer(r'"presetId":(\d+)\}', raw)]
        self.assertTrue(10 < len(complete) < 40 and len(complete) not in ROUND_COUNTS, complete)

        env = self.boot(sim=H2Sim(presets={0: names}, truncate_at=1024))
        items = env.prop_list("Preset 1 Layout") or []
        for pid in complete:
            self.assertIn("%d - %s" % (pid + 1, names[pid]), items)
        for pid in range(max(complete) + 1, 40):
            self.assertNotIn("%d - %s" % (pid + 1, names[pid]), items)
            self.assertIn(str(pid + 1), items)
        self.assertIn("128", items)
        self.assertNotIn("129", items)
        self.assertRegex(env.prop("Presets Discovered") or "", r"(?i)partial", diag(env))
        self.assertRegex(env.prop("Setup Checklist") or "", r"(?i)partial", diag(env))

        self.map_slot(env, 1, 2)                  # a salvaged name
        self.map_slot(env, 2, 35)                 # a numeric fallback entry
        self.assertEqual(env.prop("Preset 2 Layout"), "35")
        self.select(env, 2)
        self.idle(env)
        self.assertEqual(env.sim.current_preset, 34, diag(env))
        self.assertEqual(inputs(env)[-1:], ["1002"])

        env.set_property("Max Preset Number", "200")
        env.advance(1000)
        self.assertIn("200", env.prop_list("Preset 3 Layout") or [])

    def test_lists_rebuilt_from_cache_while_the_h2_is_unreachable(self):
        """SPEC 2 OnDriverLateInit step 3: the DYNAMIC_LISTs are rebuilt from the cache, so
        Composer shows the H2's preset names after a restart even while it is off."""
        env = self.boot()
        self.map_slot(env, 1, 3)
        env.sim.offline = True
        env2 = env.restart("DIT_STARTUP", gap_ms=1000)
        self.assertEqual(env2.prop_list("Preset 1 Layout"), ["(none)"] + DEFAULT_ITEMS, diag(env2))
        self.assertEqual(env2.prop("Preset 1 Layout"), "3 - Apple TV Full")
        self.assertEqual(env2.param_list("Recall Preset", "Preset"), DEFAULT_ITEMS)
        env2.assert_clean()

    def test_presets_in_use_hides_rows_but_never_blocks(self):
        """SPEC 3.1 Presets In Use: hides Preset N Layout rows only; it never rejects a
        SET_INPUT for a hidden slot."""
        env = self.boot()
        self.map_slot(env, 5, 3)
        env.set_property("Presets In Use", "3")
        for n in range(1, 9):
            self.assertEqual(bool(env.prop_hidden("Preset %d Layout" % n)), n > 3, n)
        self.select(env, 5)
        self.idle(env)
        self.assertEqual(env.sim.current_preset, 2, diag(env))
        self.assertEqual(inputs(env)[-1:], ["1005"])
        env.set_property("Presets In Use", "8")
        self.assertFalse(any(env.prop_hidden(p) for p in LAYOUT_PROPS))

    def test_power_off_preset_visible_only_in_recall_preset_mode(self):
        """SPEC 3.1 Power Off Preset: visible only in Recall Preset mode."""
        env = self.boot()
        self.assertTrue(env.prop_hidden("Power Off Preset"))
        env.set_property("Power Off Behavior", "Recall Preset")
        self.assertFalse(env.prop_hidden("Power Off Preset"))
        env.set_property("Power Off Behavior", "Do Nothing")
        self.assertTrue(env.prop_hidden("Power Off Preset"))
        env.set_property("Power Off Behavior", "Fade to Black")
        self.assertTrue(env.prop_hidden("Power Off Preset"))


class TestScreensAndDevice(E2ECase):

    def test_screen_list_names_and_screen_change(self):
        """SPEC 3.1 Screen: items "<screenId+1> - <name>" from R0400; changing the screen
        re-reads that screen's presets and every command then uses its screenId."""
        sim = H2Sim(screens={0: "Left Wall", 1: "Right Wall"},
                    presets={0: {0: "L One", 1: "L Two"}, 1: {0: "R One", 3: "R Four"}})
        env = self.boot(sim=sim)
        screens = env.prop_list("Screen") or []
        self.assertIn("1 - Left Wall", screens)
        self.assertIn("2 - Right Wall", screens)
        self.assertIn("2 - L Two", env.prop_list("Preset 1 Layout") or [])

        env.set_property("Screen", "2 - Right Wall")
        self.wait(env, lambda: "4 - R Four" in (env.prop_list("Preset 1 Layout") or []), 60000, 50,
                  "the screen-2 preset list")
        self.assertNotIn("2 - L Two", env.prop_list("Preset 1 Layout"))
        self.map_slot(env, 1, 4)
        t0 = env.now
        self.select(env, 1)
        self.idle(env)
        sent = [c for c in h2_cmds(env, t0, "W0605", "ok")]
        self.assertEqual([(c.obj.get("screenid"), c.obj.get("presetid")) for c in sent], [(1, 3)], diag(env))
        self.assertEqual(sim.state(1)["preset"], 3)
        self.assertIsNone(sim.state(0)["preset"])

    def test_device_id_is_used_in_every_command(self):
        """SPEC 3.1 Device ID: the H2 device id used in every command."""
        env = self.boot(sim=H2Sim(device_id=3), props={"Device ID": "3"})
        self.map_slot(env, 1, 3)
        t0 = env.now
        self.select(env, 1)
        self.idle(env)
        self.assertEqual(env.sim.current_preset, 2, diag(env))
        for c in h2_cmds(env, t0, "W"):
            self.assertEqual(c.obj.get("deviceid"), 3, c)


class TestRawCommand(E2ECase):

    READ = '[{"cmd":"R0100","param0":0}]'
    WRITE = '[{"cmd":"W0605","deviceId":0,"screenId":0,"presetId":3}]'
    DESTRUCTIVE = (
        '[{"cmd":"W010B","deviceId":0}]',
        '[{"cmd":"W0602","deviceId":0,"screenId":0,"presetId":9,"name":"x"}]',
        '[{"cmd":"W0603","deviceId":0,"screenId":0,"presetId":0}]',
        '[{"cmd":"R0100","param0":0},{"cmd":"W010B","deviceId":0}]',   # batched behind a read
        '[{"cmd":"w010b","deviceId":0}]',                                # lower case
        '{"cmd":"W0603","deviceId":0,"screenId":0,"presetId":1}',       # bare object
        '[{" cmd ":"W010B","deviceId":0}]',                              # spaced key
        '[{"CMD":"W0602","deviceId":0,"screenId":0,"presetId":2}]',      # upper-case key
    )

    def raw(self, env, payload):
        env.action("RAW_COMMAND", JSON=payload)
        env.advance(3000)

    def destructive_sent(self, env):
        return [p for p in env.tx() if re.search(r"(?i)w010b|w0602|w0603", p)]

    def test_raw_commands_are_off_by_default(self):
        """SPEC 3.3 RAW_COMMAND: checked against Allow Raw Commands (default No)."""
        env = self.boot()
        self.assertEqual(env.prop("Allow Raw Commands"), "No")
        self.raw(env, self.READ)
        self.raw(env, self.WRITE)
        self.assertNotIn("R0100", env.sent_cmds())
        self.assertNoWrites(env)
        env.assert_clean()

    def test_read_only_allows_reads_only(self):
        """SPEC 3.3 RAW_COMMAND with Allow Raw Commands = Read Only."""
        env = self.boot()
        env.set_property("Allow Raw Commands", "Read Only")
        self.raw(env, self.READ)
        self.assertIn("R0100", env.sent_cmds(), diag(env))
        self.raw(env, self.WRITE)
        self.assertNoWrites(env)
        for payload in self.DESTRUCTIVE:
            self.raw(env, payload)
        self.assertEqual(self.destructive_sent(env), [])

    def test_destructive_commands_are_always_blocked(self):
        """SPEC 3.3 RAW_COMMAND: W010B, W0602 and W0603 are always blocked, however they
        are written (batched, lower case, bare object, spaced or upper-case key), even
        with All Except Destructive; other writes go through."""
        env = self.boot()
        env.set_property("Allow Raw Commands", "All Except Destructive")
        self.raw(env, self.WRITE)
        self.idle(env, 3000)
        self.assertEqual(env.sim.current_preset, 3, diag(env))
        presets_before = dict(env.sim.presets[0])
        for payload in self.DESTRUCTIVE:
            self.raw(env, payload)
        self.assertEqual(self.destructive_sent(env), [], diag(env))
        self.assertEqual(env.sim.factory_resets, 0)
        self.assertEqual(env.sim.presets[0], presets_before)
        env.assert_clean()


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
