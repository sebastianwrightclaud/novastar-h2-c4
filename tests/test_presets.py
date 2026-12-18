"""Unit tests for src/lib/presets.lua (SPEC.md section 4, presets.lua).

Covers the per-screen preset cache and its persistence, DYNAMIC_LIST items
(numeric sort, numeric fallback, splicing of stored values, missing presets),
lookups, the slot map with name-at-mapping change detection, the Setup
Checklist items, and the h2proto -> presets pipeline fed by the H2 simulator.
Runs on Lua 5.1 and LuaJIT 2.1.
"""

import unittest

from tests.harness import H2Sim, RuntimeTestCase, lua_to_py

SIM_ITEMS = ["1 - Full Wall", "2 - Quad View", "3 - Apple TV Full", "4 - Side by Side",
             "6 - Signage", "8 - Café Mode"]


def numbers(lo, hi):
    return [str(n) for n in range(lo, hi + 1)]


class PresetsCase(RuntimeTestCase):

    def setUp(self):
        self.env = self.lib_env(sim=None, xml_path=None)
        self.boot()

    def tearDown(self):
        self.env.assert_clean()

    def boot(self):
        """(Re)create U/u/P/PR/pr in the current env (as driver.lua would)."""
        self.env.execute("""
            U = require('lib.util'); u = U.new(C4)
            P = require('lib.h2proto'); PR = require('lib.presets')
            pr = PR.new(u)
        """)
        self.pr = self.env.eval("pr")
        self.PR = self.env.eval("PR")

    def restart(self):
        """A fresh runtime that only shares the persist store (a Director restart)."""
        persisted = self.env.persisted()
        self.env.assert_clean()
        self.env = self.lib_env(sim=None, xml_path=None, persist=persisted)
        self.boot()

    # -- helpers ---------------------------------------------------------------

    def m(self, name, *args):
        return self.pr[name](self.pr, *[self.lua(a) for a in args])

    def lua(self, value):
        if isinstance(value, (dict, list, tuple)):
            return self.env.to_lua(value)
        return value

    def py(self, value, empty=dict):
        return lua_to_py(value, empty=empty)

    def discover(self, screen, presets, complete=True):
        """setFromDiscovery with {presetId: name}; returns (changed, diff)."""
        entries = [{"id": pid, "name": name} for pid, name in presets.items()]
        changed, diff = self.m("setFromDiscovery", screen, entries, complete)
        return changed, self.py(diff, empty=list)

    def items(self, extra=None):
        return self.py(self.m("items", extra), empty=list)

    def checklist(self, opts=None):
        issues, records = self.m("checklist", opts)
        return self.py(issues, empty=list), self.py(records, empty=list)


# --------------------------------------------------------------------------- #
# Construction and hygiene
# --------------------------------------------------------------------------- #

class TestConstruction(PresetsCase):

    def test_new_touches_nothing_until_first_use(self):
        self.env.execute("""
            leaked = {}
            package.loaded['lib.presets'] = nil
            local before = {}
            for k in pairs(_G) do before[k] = true end
            C4SHIM.inInit = true                     -- OnDriverInit rules: no C4 calls
            local PR2 = require('lib.presets')
            pr2 = PR2.new(require('lib.util').new(C4))
            C4SHIM.inInit = false
            for k in pairs(_G) do if not before[k] then leaked[#leaked + 1] = k end end
        """)
        self.assertEqual(self.py(self.env.eval("leaked"), empty=list), ["pr2"])
        self.assertEqual(self.env.violations(), [])
        self.assertEqual(self.env.calls(), [])
        self.env.eval("pr2:items()")
        self.assertIn("PersistGetValue", [c["name"] for c in self.env.calls()])

    def test_constants(self):
        self.assertEqual(self.PR.NONE, "(none)")
        self.assertEqual(self.PR.LAST_USED, "(last used)")
        self.assertEqual(self.PR.MISSING, "(missing on H2)")
        self.assertEqual(self.PR.cacheKey(2), "presets.2")


# --------------------------------------------------------------------------- #
# Discovery
# --------------------------------------------------------------------------- #

class TestDiscovery(PresetsCase):

    def test_first_discovery_and_numeric_sort(self):
        presets = {i: "Layout %d" % (i + 1) for i in range(12)}
        changed, diff = self.discover(0, presets)
        self.assertTrue(changed)
        self.assertEqual(diff["added"], list(range(12)))
        self.assertEqual(self.items(), ["%d - Layout %d" % (n, n) for n in range(1, 13)])

    def test_rediscovery_rename_remove_add(self):
        self.discover(0, {0: "A", 1: "B", 2: "C"})
        self.assertEqual(self.discover(0, {0: "A", 1: "B", 2: "C"}), (False, {"added": [], "removed": [],
                                                                             "renamed": [], "any": False}))
        changed, diff = self.discover(0, {0: "A", 1: "B2", 3: "D"})
        self.assertTrue(changed)
        self.assertEqual((diff["added"], diff["removed"], diff["renamed"]), ([3], [2], [1]))
        self.assertEqual(self.items(), ["1 - A", "2 - B2", "4 - D"])

    def test_partial_merges_and_turns_on_the_fallback(self):
        self.discover(0, {0: "A", 1: "B"})
        changed, diff = self.discover(0, {1: "B2", 5: "F"}, complete=False)
        self.assertTrue(changed)
        self.assertEqual((diff["added"], diff["removed"], diff["renamed"]), ([5], [], [1]))
        items = self.items()
        self.assertEqual(items[:3], ["1 - A", "2 - B2", "3"])
        self.assertIn("6 - F", items)
        self.assertNotIn("6", items)
        self.assertEqual(len(items), 128)
        info = self.py(self.m("info"))
        self.assertEqual((info["count"], info["complete"], info["discovered"]), (3, False, True))

    def test_complete_flag_alone_counts_as_a_change(self):
        self.discover(0, {0: "A"}, complete=False)
        changed, diff = self.discover(0, {0: "A"}, complete=True)
        self.assertTrue(changed)
        self.assertFalse(diff["any"])
        self.assertEqual(self.items(), ["1 - A"])

    def test_empty_list_never_wipes_a_populated_cache(self):
        self.discover(0, {0: "A", 2: "C"})
        changed, _ = self.discover(0, {}, complete=True)
        self.assertFalse(changed)
        self.assertEqual(self.items(), ["1 - A", "3 - C"])
        self.assertTrue(self.py(self.m("info"))["complete"])
        changed, _ = self.discover(0, {}, complete=False)
        self.assertTrue(changed)                        # partial: fallback numbers appear
        self.assertEqual(self.items()[:3], ["1 - A", "2", "3 - C"])

    def test_empty_first_answer_keeps_the_fallback(self):
        changed, _ = self.discover(0, {}, complete=True)
        self.assertFalse(changed)
        info = self.py(self.m("info"))
        self.assertEqual((info["discovered"], info["complete"], info["count"]), (True, False, 0))
        self.assertEqual(self.items(), numbers(1, 128))

    def test_names_are_sanitised(self):
        self.discover(0, {0: "Apple TV, Full", 1: "  ", 2: "x" * 60, 3: "a\tb\nc", 4: "大屏幕预设" * 10})
        self.assertEqual(self.items(), ["1 - Apple TV Full", "2 - Preset 2", "3 - " + "x" * 40,
                                        "4 - a b c", "5 - " + ("大屏幕预设" * 10)[:40]])
        for item in self.items():
            self.assertNotIn(",", item)

    def test_map_form_duplicates_and_bad_entries(self):
        changed, _ = self.m("setFromDiscovery", 0, {0: "Zero", 4: "Four"}, True)
        self.assertTrue(changed)
        self.assertEqual(self.items(), ["1 - Zero", "5 - Four"])
        self.m("setFromDiscovery", 0, [{"id": 1, "name": "first"}, {"id": 1, "name": "second"},
                                       {"id": -1, "name": "neg"}, {"name": "no id"},
                                       {"id": 2.5, "name": "frac"}, {"id": "3", "name": "str"}], True)
        self.assertEqual(self.items(), ["2 - first", "4 - str"])

    def test_persisted_per_screen_with_string_keys(self):
        self.discover(0, {0: "A", 7: "H"})
        self.discover(2, {1: "Other"}, complete=False)
        stored = self.env.persisted("presets.0")
        self.assertEqual(stored["names"], {"0": "A", "7": "H"})
        self.assertIs(stored["complete"], True)
        self.assertEqual(stored["t"], self.env.now)
        self.assertEqual(self.env.persisted("presets.2")["names"], {"1": "Other"})
        self.assertIs(self.env.persisted("presets.2")["complete"], False)
        index = self.env.persisted("presets.index")
        self.assertEqual(index["screen"], 2)
        self.assertEqual(index["screens"], {"0": True, "2": True})

    def test_simulator_pipeline(self):
        sim = H2Sim(spaced_keys=True, space_in_ack=True)
        payload = self.env.eval("P.presetList(0, 0).payload")
        self.env.g.DATA = sim.handle(payload, 0)[0][1]
        self.env.execute("""
            local objs = P.parseDatagram(DATA, C4SHIM.jsonDecode)
            assert(P.ackOf(objs[1]) == 'ok' and P.cmdOf(objs[1]) == 'R0600')
            changed = pr:setFromDiscovery(0, P.parsePresets(objs[1]), true)
        """)
        self.assertTrue(self.env.eval("changed"))
        self.assertEqual(self.items(), SIM_ITEMS)

    def test_truncated_simulator_reply_pipeline(self):
        presets = {i: "Layout number %d with a long name" % (i + 1) for i in range(40)}
        sim = H2Sim(presets={0: presets}, truncate_at=1024)
        self.env.g.DATA = sim.handle(self.env.eval("P.presetList(0, 0).payload"), 0)[0][1]
        self.env.execute("""
            local objs, bad = P.parseDatagram(DATA, C4SHIM.jsonDecode)
            assert(#objs == 0 and #bad == 1)
            salvaged = P.salvagePresets(bad[1])
            changed = pr:setFromDiscovery(0, salvaged, false)
        """)
        found = self.env.eval("#salvaged")
        self.assertGreater(found, 5)
        items = self.items()
        self.assertEqual(items[:found], ["%d - Layout number %d with a long name" % (n, n)
                                         for n in range(1, found + 1)])
        self.assertEqual(items[found:], numbers(found + 1, 128))
        issues, _ = self.checklist()
        self.assertEqual(issues, ["Preset list partial (%d found)" % found])


# --------------------------------------------------------------------------- #
# Items
# --------------------------------------------------------------------------- #

class TestItems(PresetsCase):

    def test_fallback_without_discovery(self):
        self.assertEqual(self.items(), numbers(1, 128))
        self.assertTrue(self.m("setMaxPresetNumber", 16))
        self.assertEqual(self.items(), numbers(1, 64))           # never below 64
        self.assertFalse(self.m("setMaxPresetNumber", 16))
        self.m("setMaxPresetNumber", 300)
        self.assertEqual(self.items(), numbers(1, 300))
        self.m("setMaxPresetNumber", 16)
        self.m("mapSet", 3, 500)
        self.assertEqual(self.items(), numbers(1, 500))          # highest mapped wins
        self.assertFalse(self.m("setMaxPresetNumber", "abc"))

    def test_complete_list_has_no_bare_numbers_and_flags_missing_mappings(self):
        self.discover(0, {0: "A", 7: "H"})
        self.m("mapSet", 1, 9)
        self.m("mapSet", 2, 1)
        self.assertEqual(self.items(), ["1 - A", "8 - H", "9 - (missing on H2)"])

    def test_extras_are_spliced_in_sorted_and_deduplicated(self):
        self.discover(0, {0: "A", 2: "C New"})
        extra = ["3 - C Old", "(none)", "(last used)", "", "1 - A", "200 - Far away", "3 - C Old", "2"]
        self.assertEqual(self.items(extra),
                         ["1 - A", "2", "3 - C New", "3 - C Old", "200 - Far away"])
        self.assertEqual(self.items("3 - C Old"), ["1 - A", "3 - C New", "3 - C Old"])
        self.assertEqual(self.items([]), ["1 - A", "3 - C New"])

    def test_extras_with_the_fallback(self):
        items = self.items(["5 - Old name", "5"])
        self.assertEqual(items[3:6], ["4", "5", "5 - Old name"])
        self.assertEqual(len(items), 129)

    def test_extras_keep_their_order_for_one_number(self):
        self.discover(0, {0: "A"})
        self.assertEqual(self.items(["2 - zeta", "2 - alpha"]), ["1 - A", "2 - zeta", "2 - alpha"])

    def test_items_are_unique_and_comma_free(self):
        self.discover(0, {i: "Name, %d" % i for i in range(30)}, complete=False)
        items = self.items(["31 - x", "(none)"])
        self.assertEqual(len(items), len(set(items)))
        self.assertFalse([i for i in items if "," in i])

    def test_large_list(self):
        self.discover(0, {i: "P%d" % i for i in range(2000)})
        items = self.items()
        self.assertEqual(len(items), 2000)
        self.assertEqual(items[0], "1 - P0")
        self.assertEqual(items[9], "10 - P9")
        self.assertEqual(items[-1], "2000 - P1999")


# --------------------------------------------------------------------------- #
# Lookups
# --------------------------------------------------------------------------- #

class TestLookups(PresetsCase):

    def test_exists_name_and_display_through_the_states(self):
        self.assertIsNone(self.m("exists", 3))                    # nothing known
        self.assertIsNone(self.m("nameOf", 3))
        self.assertEqual(self.m("displayOf", 3), "3")
        self.discover(0, {2: "Apple TV Full"}, complete=False)
        self.assertIs(self.m("exists", 3), True)
        self.assertIsNone(self.m("exists", 4))                    # partial: unknown
        self.assertEqual(self.m("nameOf", 3), "Apple TV Full")
        self.assertEqual(self.m("displayOf", 3), "3 - Apple TV Full")
        self.assertEqual(self.m("displayOf", 4), "4")
        self.discover(0, {2: "Apple TV Full"}, complete=True)
        self.assertIs(self.m("exists", 4), False)
        self.assertEqual(self.m("displayOf", 4), "4 - (missing on H2)")
        self.assertEqual(self.m("nameOf", "3"), "Apple TV Full")

    def test_invalid_numbers(self):
        self.discover(0, {0: "A"})
        for bad in (0, -1, 1.5, "x", None):
            self.assertIsNone(self.m("nameOf", bad), bad)
            self.assertIsNone(self.m("exists", bad), bad)
            self.assertIsNone(self.m("displayOf", bad), bad)

    def test_list_and_info(self):
        self.discover(1, {5: "F", 0: "A"})
        self.assertEqual(self.py(self.m("list"), empty=list), [
            {"number": 1, "id": 0, "name": "A", "text": "1 - A"},
            {"number": 6, "id": 5, "name": "F", "text": "6 - F"}])
        info = self.py(self.m("info"))
        self.assertEqual(info, {"screenId": 1, "count": 2, "discovered": True, "complete": True,
                                "t": self.env.now})


# --------------------------------------------------------------------------- #
# Screens and restart
# --------------------------------------------------------------------------- #

class TestScreensAndRestart(PresetsCase):

    def test_caches_are_per_screen(self):
        self.discover(0, {0: "Zero A"})
        self.discover(1, {0: "One A", 1: "One B"})
        self.assertEqual(self.m("screen"), 1)
        self.assertEqual(self.items(), ["1 - One A", "2 - One B"])
        self.assertTrue(self.m("setScreen", 0))
        self.assertEqual(self.items(), ["1 - Zero A"])
        self.assertFalse(self.m("setScreen", 0))
        self.assertFalse(self.m("setScreen", "bad"))
        self.m("setScreen", 5)
        self.assertEqual(self.items(), numbers(1, 128))           # never discovered

    def test_restart_restores_cache_screen_and_map(self):
        self.discover(0, {0: "Zero"})
        self.discover(1, {0: "A", 2: "C"})
        self.m("mapSet", 1, 3)
        self.m("mapSet", 2, 9)
        before = self.items(["9 - Old"])
        self.restart()
        self.assertEqual(self.m("screen"), 1)
        self.assertEqual(self.items(["9 - Old"]), before)
        self.assertEqual(self.m("mapGet", 1), (3, "C"))
        self.assertEqual(self.m("mapGet", 2), (9, None))         # no name known at mapping time
        self.assertIs(self.m("exists", 2), False)
        self.m("setScreen", 0)
        self.assertEqual(self.items(), ["1 - Zero", "3 - (missing on H2)", "9 - (missing on H2)"])

    def test_corrupt_persisted_data_is_ignored(self):
        self.env.shim.persist["presets.index"] = "garbage"
        self.env.shim.persist["presets.0"] = self.env.to_lua({"names": "nope"})
        self.env.shim.persist["map"] = self.env.to_lua({"x": {"n": 3}, "2": {"n": "abc"}, "3": 7,
                                                        "4": {"n": 5, "name": 12}})
        self.boot()
        self.assertEqual(self.items(), numbers(1, 128))
        self.assertIsNone(self.m("mapGet", 2))
        self.assertIsNone(self.m("mapGet", 3))
        self.assertEqual(self.m("mapGet", 4), (5, None))

    def test_persistence_failures_do_not_break_anything(self):
        self.env.execute("""
            rawset(C4, 'PersistGetValue', function() error('db locked') end)
            rawset(C4, 'PersistSetValue', function() error('db full') end)
        """)
        self.boot()
        self.assertEqual(self.discover(0, {0: "A"})[0], True)
        self.assertTrue(self.m("mapSet", 1, 1))
        self.assertEqual(self.items(), ["1 - A"])
        self.assertEqual(self.m("mapGet", 1), (1, "A"))


# --------------------------------------------------------------------------- #
# Slot map
# --------------------------------------------------------------------------- #

class TestMap(PresetsCase):

    def test_set_get_and_persist(self):
        self.discover(0, {2: "Apple TV Full", 3: "Quad"})
        self.assertIsNone(self.m("mapGet", 1))
        self.assertTrue(self.m("mapSet", 1, 3))
        self.assertEqual(self.m("mapGet", 1), (3, "Apple TV Full"))
        self.assertFalse(self.m("mapSet", 1, 3))                  # unchanged
        self.assertTrue(self.m("mapSet", 2, 4, "Quad As Picked"))
        self.assertEqual(self.env.persisted("map"), {"1": {"n": 3, "name": "Apple TV Full"},
                                                     "2": {"n": 4, "name": "Quad As Picked"}})
        self.assertTrue(self.m("mapSet", 2, None))
        self.assertIsNone(self.m("mapGet", 2))
        self.assertEqual(self.env.persisted("map"), {"1": {"n": 3, "name": "Apple TV Full"}})
        self.assertFalse(self.m("mapSet", 2, None))
        self.assertEqual(self.m("highestMapped"), 3)

    def test_name_at_mapping_rules(self):
        self.discover(0, {2: "Apple TV Full"})
        self.m("mapSet", 1, 3)
        self.discover(0, {2: "Apple TV 4K"})                      # renamed on the H2
        self.assertFalse(self.m("mapSet", 1, 3))                  # same number, no name: keep old
        self.assertEqual(self.m("mapGet", 1), (3, "Apple TV Full"))
        self.assertTrue(self.m("mapSet", 1, 3, "Apple TV 4K"))    # re-picked: acknowledged
        self.assertEqual(self.m("mapGet", 1), (3, "Apple TV 4K"))
        self.m("mapSet", 1, 3, "(missing on H2)")                 # marker is not a name
        self.assertEqual(self.m("mapGet", 1), (3, "Apple TV 4K"))
        self.m("mapSet", 1, 3, "Apple, TV  4K ")                  # sanitised like a list item
        self.assertEqual(self.m("mapGet", 1), (3, "Apple TV 4K"))

    def test_invalid_slots_and_numbers(self):
        self.assertFalse(self.m("mapSet", 0, 3))
        self.assertFalse(self.m("mapSet", "x", 3))
        self.assertFalse(self.m("mapSet", None, 3))
        self.assertIsNone(self.env.persisted("map"))
        self.m("mapSet", 1, 3)
        self.assertTrue(self.m("mapSet", 1, 0))                   # 0 is not a preset number: "(none)"
        self.assertIsNone(self.m("mapGet", 1))
        self.assertIsNone(self.m("mapGet", "bad"))

    def test_mapping_before_discovery_adopts_the_name(self):
        self.m("mapSet", 1, 3)
        self.assertEqual(self.m("mapGet", 1), (3, None))
        self.discover(0, {2: "Apple TV Full"})
        self.assertEqual(self.m("mapGet", 1), (3, "Apple TV Full"))
        self.assertEqual(self.env.persisted("map"), {"1": {"n": 3, "name": "Apple TV Full"}})
        self.discover(0, {2: "Renamed"})
        issues, _ = self.checklist()
        self.assertEqual(issues, ["Preset 1 Layout: H2 preset 3 changed (was 'Apple TV Full', now 'Renamed')"])

    def test_map_set_accepts_the_property_value(self):
        self.discover(0, {2: "Apple TV 4K", 4: "Quad"})
        self.assertTrue(self.m("mapSet", 1, "3 - Apple TV Full"))     # stale text: name as picked
        self.assertEqual(self.m("mapGet", 1), (3, "Apple TV Full"))
        self.assertTrue(self.m("mapSet", 2, "5"))                     # bare number: cached name
        self.assertEqual(self.m("mapGet", 2), (5, "Quad"))
        self.assertTrue(self.m("mapSet", 3, "9 - (missing on H2)"))   # marker: no name
        self.assertEqual(self.m("mapGet", 3), (9, None))
        self.assertTrue(self.m("mapSet", 1, "(none)"))
        self.assertIsNone(self.m("mapGet", 1))
        self.assertTrue(self.m("mapSet", 4, "3 - Apple TV 4K", "Explicit"))   # explicit name wins
        self.assertEqual(self.m("mapGet", 4), (3, "Explicit"))
        self.assertEqual(self.m("nameOf", "5 - whatever"), "Quad")
        self.assertIs(self.m("exists", "9 - (missing on H2)"), False)
        self.assertEqual(self.m("displayOf", "3 - Apple TV Full"), "3 - Apple TV 4K")
        self.assertIsNone(self.m("nameOf", "(none)"))

    def test_parse_item_feeds_map_set(self):
        self.discover(0, {2: "Apple TV Full"})
        self.env.execute("""
            local n, name = PR.parseItem('3 - Apple TV Full')
            pr:mapSet(4, n, name)
        """)
        self.assertEqual(self.m("mapGet", 4), (3, "Apple TV Full"))


# --------------------------------------------------------------------------- #
# Checklist
# --------------------------------------------------------------------------- #

class TestChecklist(PresetsCase):

    def test_undiscovered_and_all_good(self):
        issues, records = self.checklist()
        self.assertEqual(issues, ["Preset list not read from the H2 yet"])
        self.assertEqual(records[0]["kind"], "undiscovered")
        self.discover(0, {0: "A", 2: "C"})
        self.m("mapSet", 1, 1)
        self.m("mapSet", 2, 3)
        self.assertEqual(self.checklist(), ([], []))

    def test_missing_and_changed(self):
        self.discover(0, {0: "A", 2: "Apple TV Full"})
        self.m("mapSet", 1, 3)
        self.m("mapSet", 2, 9)
        self.m("mapSet", 3, 1)
        self.discover(0, {0: "A", 2: "Apple TV 4K"})
        issues, records = self.checklist()
        self.assertEqual(issues, [
            "Preset 1 Layout: H2 preset 3 changed (was 'Apple TV Full', now 'Apple TV 4K')",
            "Preset 2 Layout: H2 preset 9 missing",
        ])
        self.assertEqual(records[0], {"kind": "changed", "slot": 1, "number": 3, "was": "Apple TV Full",
                                      "now": "Apple TV 4K", "text": issues[0]})
        self.assertEqual(records[1], {"kind": "missing", "slot": 2, "number": 9, "text": issues[1]})
        self.m("mapSet", 1, 3, "Apple TV 4K")                     # dealer re-picks the entry
        self.assertEqual(self.checklist()[0], ["Preset 2 Layout: H2 preset 9 missing"])

    def test_partial_list_reports_no_missing_presets(self):
        self.discover(0, {0: "A", 1: "B", 2: "C"}, complete=False)
        self.m("mapSet", 1, 50)                                   # unknown, not "missing"
        issues, records = self.checklist()
        self.assertEqual(issues, ["Preset list partial (3 found)"])
        self.assertEqual(records[0]["kind"], "partial")
        self.assertEqual(records[0]["count"], 3)

    def test_slots_in_use_limit(self):
        self.discover(0, {0: "A"})
        self.m("mapSet", 5, 9)
        self.assertEqual(len(self.checklist()[0]), 1)
        self.assertEqual(self.checklist({"slots": 4}), ([], []))
        self.assertEqual(len(self.checklist({"slots": 8})[0]), 1)

    def test_screen_change_flags_mappings_for_review(self):
        self.discover(0, {0: "Full Wall", 1: "Quad"})
        self.m("mapSet", 1, 1)
        self.m("mapSet", 2, 2)
        self.discover(1, {0: "Lobby Full", 1: "Quad"})
        issues, _ = self.checklist()
        self.assertEqual(issues, ["Preset 1 Layout: H2 preset 1 changed (was 'Full Wall', now 'Lobby Full')"])


# --------------------------------------------------------------------------- #
# Clearing, parseItem, display
# --------------------------------------------------------------------------- #

class TestClearAndParseItem(PresetsCase):

    def test_clear(self):
        self.discover(0, {0: "A"})
        self.discover(1, {0: "B"})
        self.m("mapSet", 1, 1)
        self.m("clear")
        self.assertIsNone(self.env.persisted("presets.0"))
        self.assertIsNone(self.env.persisted("presets.1"))
        self.assertEqual(self.items(), numbers(1, 128))
        self.assertEqual(self.m("mapGet", 1), (1, "B"))           # map kept (mapped on screen 1)
        self.restart()
        self.assertEqual(self.items(), numbers(1, 128))
        self.m("clear", True)
        self.assertIsNone(self.m("mapGet", 1))
        self.assertIsNone(self.env.persisted("map"))

    def test_parse_item(self):
        parse = self.PR.parseItem
        self.assertEqual(parse("3 - Quad View"), (3, "Quad View"))
        self.assertEqual(parse("3"), (3, None))
        self.assertEqual(parse("  12 - x - y "), (12, "x - y"))
        self.assertEqual(parse("3 -"), (3, None))
        self.assertEqual(parse("3-Quad"), (3, "Quad"))
        self.assertEqual(parse("5 - (missing on H2)"), (5, None))
        self.assertEqual(parse("8 - Café Mode"), (8, "Café Mode"))
        self.assertEqual(parse(4), (4, None))
        self.assertIsNone(parse("(none)"))
        self.assertIsNone(parse("(last used)"))
        self.assertIsNone(parse("0 - zero"))
        self.assertIsNone(parse(""))
        self.assertIsNone(parse(None))

    def test_display(self):
        self.assertEqual(self.PR.display(3, "Quad"), "3 - Quad")
        self.assertEqual(self.PR.display(3), "3")
        self.assertEqual(self.PR.display(3, ""), "3")

    def test_items_round_trip_through_parse_item(self):
        self.discover(0, {0: "A - with dash", 4: "Café"}, complete=False)
        for item in self.items():
            n, name = self.PR.parseItem(item)
            self.assertEqual(self.m("displayOf", n), item)
            if name is not None:
                self.assertEqual(self.m("nameOf", n), name)


if __name__ == "__main__":
    unittest.main()
