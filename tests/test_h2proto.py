"""Unit tests for src/lib/h2proto.lua (SPEC.md section 4, h2proto.lua).

Covers the command builders (byte-exact payloads, accepted by the H2 simulator),
the datagram splitter, decoding with key normalisation, reply classification,
the field parsers (both R0401 shapes), salvage of truncated replies (swept over
every cut position), raw commands, and round trips through tools/h2sim.py with
its protocol-quirk knobs. Runs on Lua 5.1 and LuaJIT 2.1.
"""

import json
import unittest

from tests.harness import H2Sim, RuntimeTestCase, lua_to_py

REPLACEMENT = "�"


def utf8(text):
    return text.encode("utf-8")


class ProtoCase(RuntimeTestCase):

    def setUp(self):
        self.env = self.lib_env(sim=None, xml_path=None)
        self.env.execute("""
            P = require('lib.h2proto')
            DEC = C4SHIM.jsonDecode                                   -- raises on bad JSON
            DEC_NIL = function(s) local ok, v = PYHOST.jsonDecode(s, false)
                                  if ok then return v end return nil, v end  -- nil, err style
            C4DEC = function(s) return C4:JsonDecode(s) end           -- what driver.lua passes
        """)
        self.P = self.env.eval("P")
        self.t = 1000000          # simulator clock (ms), moved on per command

    def tearDown(self):
        self.env.assert_clean()

    # -- helpers -------------------------------------------------------------

    def py(self, value, empty=dict):
        return lua_to_py(value, empty=empty)

    def call(self, name, *args, empty=dict):
        return self.py(self.P[name](*args), empty=empty)

    def lua_obj(self, obj):
        return self.env.to_lua(obj)

    def decode(self, text, decoder="DEC"):
        ok, value = self.P.decode(text, self.env.eval(decoder))
        return ok, (self.py(value, empty=list) if ok else value)

    def decode_one(self, text):
        """The single object in a decoded reply, as Python data."""
        ok, objs = self.decode(text)
        self.assertTrue(ok, objs)
        self.assertEqual(len(objs), 1)
        return objs[0]

    def decode_lua(self, text):
        """The single object in a decoded reply, as the Lua table P.decode built."""
        ok, objs = self.P.decode(text, self.env.eval("DEC"))
        self.assertTrue(ok, objs)
        self.assertEqual(len(objs), 1)
        return objs[1]

    def sim_reply(self, sim, payload):
        """Send payload to the simulator, return the reply datagram (bytes)."""
        self.t += 10000
        replies = sim.handle(payload, self.t)
        self.assertEqual(len(replies), 1, "no reply to %s" % payload)
        return replies[0][1]

    def sim_obj(self, sim, payload):
        """Simulator reply, split + decoded with h2proto, as ONE normalised Lua object."""
        data = self.sim_reply(sim, payload)
        arrays, remainder = self.P.extractArrays(data)
        self.assertEqual(remainder, "")
        objs = []
        for i in range(1, len(arrays) + 1):
            ok, lst = self.P.decode(arrays[i], self.env.eval("DEC"))
            self.assertTrue(ok, lst)
            objs.extend(lst[j] for j in range(1, len(lst) + 1))
        self.assertEqual(len(objs), 1)
        return objs[0]

    def build(self, name, *args):
        return self.call(name, *args)


# --------------------------------------------------------------------------- #
# Builders
# --------------------------------------------------------------------------- #

class TestBuilders(ProtoCase):

    EXPECTED = [
        (("loadPreset", 0, 0, 3), "W0605", "write", 0,
         '[{"cmd":"W0605","deviceId":0,"screenId":0,"presetId":3}]'),
        (("loadPreset", 2, 1, 127), "W0605", "write", 1,
         '[{"cmd":"W0605","deviceId":2,"screenId":1,"presetId":127}]'),
        (("ftb", 0, 0, 0), "W0409", "write", 0,
         '[{"cmd":"W0409","deviceId":0,"screenId":0,"type":0}]'),
        (("ftb", 0, 3, 1), "W0409", "write", 3,
         '[{"cmd":"W0409","deviceId":0,"screenId":3,"type":1}]'),
        (("brightness", 0, 0, 75), "W0410", "write", 0,
         '[{"cmd":"W0410","deviceId":0,"screenId":0,"brightness":75}]'),
        (("saveBrightness", 1, 2, 40), "W0417", "write", 2,
         '[{"cmd":"W0417","deviceId":1,"screenId":2,"brightness":40}]'),
        (("presetList", 0, 0), "R0600", "read", 0,
         '[{"cmd":"R0600","param0":0,"param1":0}]'),
        (("presetList", 0, 2, True), "R0600", "read", 2,
         '[{"cmd":"R0600","param0":0,"param1":2,"param2":1,"param3":0}]'),
        (("presetList", 0, 1, False), "R0600", "read", 1,
         '[{"cmd":"R0600","param0":0,"param1":1}]'),
        (("screenList", 0), "R0400", "read", None,
         '[{"cmd":"R0400","deviceId":0}]'),
        (("screenState", 0, 1), "R0401", "read", 1,
         '[{"cmd":"R0401","deviceId":0,"param0":0,"param1":1}]'),
        (("screenState", 5, 0), "R0401", "read", 0,
         '[{"cmd":"R0401","deviceId":5,"param0":5,"param1":0}]'),
        (("connector", 0, 0, 0), "R0103", "read", None,
         '[{"cmd":"R0103","param0":0,"param1":0,"param2":0}]'),
        (("connector", 0, 3, 2), "R0103", "read", None,
         '[{"cmd":"R0103","param0":0,"param1":3,"param2":2}]'),
        (("screenOutput", 0, 4), "R0405", "read", 4,
         '[{"cmd":"R0405","param0":0,"param1":4}]'),
        (("initStatus", 0), "R0118", "read", None,
         '[{"cmd":"R0118","param0":0}]'),
    ]

    def test_exact_payloads(self):
        for args, cmd, kind, screen, payload in self.EXPECTED:
            job = self.build(*args)
            self.assertEqual(job["payload"], payload, args)
            self.assertEqual(job["cmd"], cmd, args)
            self.assertEqual(job["kind"], kind, args)
            self.assertEqual(job.get("screenId"), screen, args)

    def test_payloads_are_compact_json_with_integers_only(self):
        for args, _cmd, _kind, _screen, _payload in self.EXPECTED:
            text = self.build(*args)["payload"]
            data = json.loads(text)
            self.assertIsInstance(data, list)
            self.assertEqual(len(data), 1, "one object per datagram")
            for key, value in data[0].items():
                if key != "cmd":
                    self.assertIs(type(value), int, (args, key))
            self.assertNotIn(" ", text)
            self.assertNotIn(".", text)

    def test_numbers_are_rounded_never_formatted_as_floats(self):
        self.assertEqual(self.build("loadPreset", 0.0, 0.0, 3.0)["payload"],
                         '[{"cmd":"W0605","deviceId":0,"screenId":0,"presetId":3}]')
        self.assertEqual(self.build("loadPreset", 0, 0, 2.6)["payload"],
                         '[{"cmd":"W0605","deviceId":0,"screenId":0,"presetId":3}]')
        self.assertEqual(self.build("loadPreset", "1", " 2 ", "4")["payload"],
                         '[{"cmd":"W0605","deviceId":1,"screenId":2,"presetId":4}]')
        self.assertEqual(self.build("brightness", 0, 0, 49.5)["payload"],
                         '[{"cmd":"W0410","deviceId":0,"screenId":0,"brightness":50}]')
        self.assertEqual(self.build("loadPreset", 0, 0, -2.5)["payload"],
                         '[{"cmd":"W0605","deviceId":0,"screenId":0,"presetId":-3}]')

    def test_device_and_screen_default_to_zero(self):
        self.assertEqual(self.env.eval("P.loadPreset(nil, nil, 1).payload"),
                         '[{"cmd":"W0605","deviceId":0,"screenId":0,"presetId":1}]')
        self.assertEqual(self.env.eval("P.screenList().payload"), '[{"cmd":"R0400","deviceId":0}]')
        self.assertEqual(self.env.eval("P.connector().payload"),
                         '[{"cmd":"R0103","param0":0,"param1":0,"param2":0}]')
        self.assertEqual(self.env.eval("P.screenState(nil, 'x').payload"),
                         '[{"cmd":"R0401","deviceId":0,"param0":0,"param1":0}]')

    def test_brightness_is_clamped(self):
        self.assertIn('"brightness":0}', self.build("brightness", 0, 0, -5)["payload"])
        self.assertIn('"brightness":100}', self.build("brightness", 0, 0, 150)["payload"])
        self.assertIn('"brightness":100}', self.build("saveBrightness", 0, 0, 1e9)["payload"])

    def test_ftb_type_is_zero_or_one(self):
        self.assertIn('"type":0}', self.build("ftb", 0, 0, "0")["payload"])
        self.assertIn('"type":1}', self.build("ftb", 0, 0, 7)["payload"])
        self.assertIn('"type":0}', self.build("ftb", 0, 0, 0.2)["payload"])

    def test_required_values_raise(self):
        for expr, needle in (("P.loadPreset(0, 0, nil)", "loadPreset"),
                             ("P.loadPreset(0, 0, 'abc')", "presetId"),
                             ("P.loadPreset(0, 0, 0/0)", "presetId"),
                             ("P.ftb(0, 0)", "ftb"),
                             ("P.brightness(0, 0, nil)", "brightness"),
                             ("P.saveBrightness(0, 0, {})", "saveBrightness")):
            self.env.execute("ok, err = pcall(function() return %s end)" % expr)
            self.assertFalse(self.env.eval("ok"), expr)
            self.assertIn(needle, self.env.eval("err"), expr)

    def test_every_builder_is_accepted_by_the_simulator(self):
        sim = H2Sim(strict_ints=True, check_device_id=True)
        for args in (("loadPreset", 0, 0, 2), ("ftb", 0, 0, 0), ("ftb", 0, 0, 1),
                     ("brightness", 0, 0, 60), ("saveBrightness", 0, 0, 60),
                     ("presetList", 0, 0), ("presetList", 0, 0, True), ("screenList", 0),
                     ("screenState", 0, 0), ("connector", 0, 0, 0), ("screenOutput", 0, 0),
                     ("initStatus", 0)):
            obj = self.sim_obj(sim, self.build(*args)["payload"])
            self.assertEqual(self.P.ackOf(obj), "ok", args)
            self.assertEqual(self.P.cmdOf(obj), self.build(*args)["cmd"], args)
        self.assertEqual(sim.current_preset, 2)
        self.assertEqual(sim.brightness, 60)

    def test_cmd_constants(self):
        cmds = self.py(self.env.eval("P.CMD"))
        self.assertEqual(cmds["LOAD_PRESET"], "W0605")
        self.assertEqual(cmds["SCREEN_STATE"], "R0401")
        self.assertEqual(len(set(cmds.values())), len(cmds))


class TestFtbPolarity(ProtoCase):

    def test_write_type(self):
        f = self.P.ftbTypeFor
        self.assertEqual(f(True, False), 0)     # Standard: black = type 0
        self.assertEqual(f(False, False), 1)
        self.assertEqual(f(True, True), 1)      # Inverted
        self.assertEqual(f(False, True), 0)
        self.assertEqual(self.env.eval("P.ftbTypeFor(true)"), 0)

    def test_read_black(self):
        b = self.P.isBlack
        self.assertIs(b(0, False), True)        # Standard: Ftb.enable 0 = black
        self.assertIs(b(1, False), False)
        self.assertIs(b(1, True), True)
        self.assertIs(b(0, True), False)
        self.assertIsNone(b(None, False))
        self.assertIsNone(b(2, False))

    def test_round_trip_through_simulator(self):
        for inverted_read in (False, True):
            sim = H2Sim(ftb_read_inverted=inverted_read)
            for black in (True, False):
                self.sim_obj(sim, self.build("ftb", 0, 0, self.P.ftbTypeFor(black, False))["payload"])
                self.assertEqual(sim.ftb, black)
                state = self.py(self.P.parseScreenState(
                    self.sim_obj(sim, self.build("screenState", 0, 0)["payload"])))
                self.assertIs(self.P.isBlack(state["ftbBlackRaw"], inverted_read), black)


# --------------------------------------------------------------------------- #
# extractArrays
# --------------------------------------------------------------------------- #

class TestExtractArrays(ProtoCase):

    def split(self, data):
        arrays, remainder = self.P.extractArrays(data)
        items = [arrays[i] for i in range(1, len(arrays) + 1)]
        self.assertEqual(arrays["remainder"], remainder)
        return items, remainder

    def test_single_and_concatenated(self):
        self.assertEqual(self.split('[{"a":1}]'), (['[{"a":1}]'], ""))
        self.assertEqual(self.split('[{"a":1}][{"b":2}][3]'), (['[{"a":1}]', '[{"b":2}]', "[3]"], ""))
        self.assertEqual(self.split('[1]\n[2]'), (["[1]", "[2]"], ""))

    def test_brackets_and_escapes_inside_strings(self):
        data = r'[{"n":"a]b[c{d}","m":"q\"]["}][{"x":"\\"}]'
        self.assertEqual(self.split(data), ([r'[{"n":"a]b[c{d}","m":"q\"]["}]', r'[{"x":"\\"}]'], ""))
        data = r'[{"n":"\\\"]"}]'
        self.assertEqual(self.split(data), ([data], ""))

    def test_junk_and_stray_closers_are_skipped(self):
        self.assertEqual(self.split('garbage]}[1]xx[2]  tail'), (["[1]", "[2]"], ""))
        self.assertEqual(self.split('  \r\n'), ([], ""))
        self.assertEqual(self.split('no json at all'), ([], ""))

    def test_bare_object_is_wrapped(self):
        self.assertEqual(self.split('{"cmd":"W0605","ack":"Ok"}'), (['[{"cmd":"W0605","ack":"Ok"}]'], ""))
        self.assertEqual(self.split('{"a":[1]}[2]'), (['[{"a":[1]}]', "[2]"], ""))

    def test_nested_containers_stay_whole(self):
        data = '[[1,[2]],{"a":[3,{"b":[]}]}]'
        self.assertEqual(self.split(data), ([data], ""))

    def test_truncated_remainder(self):
        self.assertEqual(self.split('[{"a":1},{"b":'), ([], '[{"a":1},{"b":'))
        self.assertEqual(self.split('[1][2,'), (["[1]"], "[2,"))
        self.assertEqual(self.split('[{"n":"x]'), ([], '[{"n":"x]'))
        self.assertEqual(self.split('[{"n":"x\\'), ([], '[{"n":"x\\'))
        self.assertEqual(self.split('[{"n":"x\\"]'), ([], '[{"n":"x\\"]'))
        self.assertEqual(self.split('junk[1]junk['), (["[1]"], "["))

    def test_non_string_and_empty_input(self):
        for expr in ("P.extractArrays('')", "P.extractArrays(nil)", "P.extractArrays(42)"):
            self.env.execute("a, r = %s" % expr)
            self.assertEqual(self.env.eval("#a"), 0, expr)
            self.assertEqual(self.env.eval("r"), "", expr)
            self.assertEqual(self.env.eval("a.remainder"), "", expr)

    def test_multibyte_text_is_byte_exact(self):
        data = utf8('[{"name":"大屏幕 Café 😀"}][{"name":"]"}]')
        items, rem = self.split(data)
        self.assertEqual(items, ['[{"name":"大屏幕 Café 😀"}]', '[{"name":"]"}]'])
        self.assertEqual(rem, "")

    def test_cut_mid_character_keeps_bytes(self):
        data = utf8('[1][{"name":"大')[:-1]
        items, rem = self.split(data)
        self.assertEqual(items, ["[1]"])
        self.assertEqual(rem.encode("utf-8", "surrogateescape"), utf8('[{"name":"大')[:-1])

    def test_pretty_and_concatenated_simulator_replies(self):
        sim = H2Sim(pretty=True, concat_arrays=True)
        data = self.sim_reply(sim, '[{"cmd":"R0118","param0":0},{"cmd":"R0400","deviceId":0}]')
        items, rem = self.split(data)
        self.assertEqual(rem, "")
        self.assertEqual(len(items), 2)
        self.assertEqual([json.loads(i)[0]["cmd"] for i in items], ["R0118", "R0400"])


# --------------------------------------------------------------------------- #
# decode
# --------------------------------------------------------------------------- #

class TestDecode(ProtoCase):

    def test_keys_normalised_recursively_values_untouched(self):
        obj = self.decode_one('[{" Cmd ":"R0600"," ACK ":" Ok","Presets":[{" presetId ":1,"NAME":" A "}],'
                              '"OutputMode":{"ScreenInterfaces":[{"OutputId":255}]},"Rate":12.5}]')
        self.assertEqual(obj, {"cmd": "R0600", "ack": " Ok",
                               "presets": [{"presetid": 1, "name": " A "}],
                               "outputmode": {"screeninterfaces": [{"outputid": 255}]},
                               "rate": 12.5})
        self.assertEqual(self.env.eval("type(select(2, P.decode('[{\"a\":1}]', DEC))[1].a)"), "number")

    def test_exact_key_wins_a_collision(self):
        # Whatever order the decoder hands the keys over in, the key that was
        # already normal ("presetid") beats a spaced/cased variant.
        for text in ('[{" presetid ":2,"presetid":1}]', '[{"presetid":1," presetid ":2}]',
                     '[{"PresetId":2,"presetid":1}]'):
            self.assertEqual(self.decode_one(text), {"presetid": 1}, text)

    def test_bad_json_returns_false_with_any_decoder_style(self):
        for decoder in ("DEC", "DEC_NIL"):
            ok, err = self.decode('[{"cmd":"R0600",', decoder)
            self.assertFalse(ok, decoder)
            self.assertIsInstance(err, str)
            self.assertTrue(err)
        self.env.shim["jsonErrors"] = "nil"
        ok, err = self.decode('[{"cmd":', "C4DEC")
        self.assertFalse(ok)
        self.env.shim["jsonErrors"] = "raise"
        ok, err = self.decode('[{"cmd":', "C4DEC")
        self.assertFalse(ok)

    def test_with_c4_jsondecode(self):
        ok, objs = self.decode('[{"cmd":"W0605","deviceId":0,"ack":"Ok"}]', "C4DEC")
        self.assertTrue(ok)
        self.assertEqual(objs, [{"cmd": "W0605", "deviceid": 0, "ack": "Ok"}])

    def test_shapes_of_decoded_values(self):
        self.assertEqual(self.decode("[]"), (True, []))
        self.assertEqual(self.decode('{"Ack":"Ok"}'), (True, [{"ack": "Ok"}]))
        self.assertEqual(self.decode('[1,"x",{"A":1},[2]]'), (True, [{"a": 1}, [2]]))
        self.env.execute("ok, err = P.decode('5', DEC)")
        self.assertFalse(self.env.eval("ok"))
        self.env.execute("ok, err = P.decode(nil, DEC)")
        self.assertFalse(self.env.eval("ok"))
        self.env.execute("ok, err = P.decode('[]', nil)")
        self.assertFalse(self.env.eval("ok"))
        self.assertIn("decoder", self.env.eval("err"))

    def test_deep_nesting_does_not_crash(self):
        text = '[' + '{"A":' * 60 + '1' + '}' * 60 + ']'
        ok, objs = self.decode(text)
        self.assertTrue(ok)
        self.assertIn("a", objs[0])

    def test_parse_datagram(self):
        self.env.execute("""
            objs, bad = P.parseDatagram('[{"cmd":"W0605","ack":"Ok"}][{"cmd":"R0118","rate":100}]'
                                        .. '[{"cmd":"x",][{"cmd":"R0600","presets":[{"name"', DEC)
        """)
        objs = self.py(self.env.eval("objs"), empty=list)
        bad = self.py(self.env.eval("bad"), empty=list)
        self.assertEqual([o["cmd"] for o in objs], ["W0605", "R0118"])
        self.assertEqual(len(bad), 1)   # '[{"cmd":"x",][{"cmd"...' never closes: one remainder
        self.assertTrue(bad[0].startswith('[{"cmd":"x"'))


# --------------------------------------------------------------------------- #
# Classification
# --------------------------------------------------------------------------- #

class TestClassification(ProtoCase):

    def test_ack_of(self):
        ack = lambda o: self.P.ackOf(self.lua_obj(o))
        self.assertEqual(ack({"ack": "Ok"}), "ok")
        self.assertEqual(ack({"ack": " Ok"}), "ok")          # V1.0.7 PDF typo
        self.assertEqual(ack({"ack": "OK \n"}), "ok")
        self.assertEqual(ack({"ack": "Error"}), "error")
        self.assertEqual(ack({"ack": " error "}), "error")
        self.assertEqual(ack({" Ack ": " Ok"}), "ok")        # un-normalised object
        self.assertIsNone(ack({"ack": "Busy"}))
        self.assertIsNone(ack({"ack": 1}))
        self.assertIsNone(ack({"cmd": "R0600"}))
        self.assertIsNone(self.P.ackOf(None))
        self.assertIsNone(self.P.ackOf("Ok"))

    def test_cmd_of(self):
        cmd = lambda o: self.P.cmdOf(self.lua_obj(o))
        self.assertEqual(cmd({"cmd": "r0600"}), "R0600")
        self.assertEqual(cmd({"cmd": " W0605 "}), "W0605")
        self.assertEqual(cmd({" CMD ": "w0409"}), "W0409")
        self.assertIsNone(cmd({"cmd": ""}))
        self.assertIsNone(cmd({"cmd": "  "}))
        self.assertIsNone(cmd({"cmd": 605}))
        self.assertIsNone(cmd({"ack": "Ok"}))
        self.assertIsNone(self.P.cmdOf(None))

    def test_is_read(self):
        self.assertTrue(self.P.isRead("R0600"))
        self.assertTrue(self.P.isRead(" r0103"))
        self.assertFalse(self.P.isRead("W0605"))
        self.assertFalse(self.P.isRead(None))

    def test_shape_of_simulator_replies_without_cmd(self):
        sim = H2Sim(omit_cmd_in_reads=True)
        for args, expected in ((("presetList", 0, 0), "R0600"), (("screenList", 0), "R0400"),
                               (("screenState", 0, 0), "R0401"), (("connector", 0, 0, 0), "R0103"),
                               (("initStatus", 0), "R0118"), (("screenOutput", 0, 0), "R0405")):
            obj = self.sim_obj(sim, self.build(*args)["payload"])
            self.assertIsNone(self.P.cmdOf(obj), args)
            self.assertEqual(self.P.shapeOf(obj), expected, args)
        sim.r0401_flat = True
        obj = self.sim_obj(sim, self.build("screenState", 0, 0)["payload"])
        self.assertEqual(self.P.shapeOf(obj), "R0401")

    def test_shape_of_edge_cases(self):
        shape = lambda o: self.P.shapeOf(self.lua_obj(o))
        self.assertEqual(shape({"blackout": 0}), "R0401")
        self.assertEqual(shape({"freeze": {"enable": 1}}), "R0401")
        self.assertEqual(shape({"screenFrz": 0}), "R0401")
        self.assertEqual(shape({"interfaceType": 4}), "R0103")
        self.assertEqual(shape({" iSignal ": 1}), "R0103")
        self.assertEqual(shape({"mosaic": {"row": 1}}), "R0405")
        self.assertEqual(shape({"screens": []}), "R0400")
        self.assertEqual(shape({"presets": [], "screenid": 0}), "R0600")
        self.assertEqual(shape({"rate": 50}), "R0118")
        self.assertIsNone(shape({"deviceid": 0, "ack": "Ok"}))
        self.assertIsNone(shape({"slotlist": [{"interfaces": [{"isignal": 1}]}]}))   # R0100
        self.assertIsNone(self.P.shapeOf(None))
        # R0401 carries outputMode.screenInterfaces nested: it must not read as R0405.
        self.assertEqual(shape({"brightness": 1, "ftb": {"enable": 1},
                                "outputmode": {"screeninterfaces": []}}), "R0401")


# --------------------------------------------------------------------------- #
# Field parsers
# --------------------------------------------------------------------------- #

class TestParsePresets(ProtoCase):

    def parse(self, obj):
        return self.py(self.P.parsePresets(obj), empty=list)

    def test_simulator_default_list_sparse_ids(self):
        for knobs in ({}, {"spaced_keys": True}, {"ascii_escape": True}, {"pretty": True},
                      {"space_in_ack": True, "omit_cmd_in_reads": True}):
            sim = H2Sim(**knobs)
            obj = self.sim_obj(sim, self.build("presetList", 0, 0)["payload"])
            self.assertEqual(self.parse(obj), [
                {"id": 0, "name": "Full Wall"}, {"id": 1, "name": "Quad View"},
                {"id": 2, "name": "Apple TV Full"}, {"id": 3, "name": "Side by Side"},
                {"id": 5, "name": "Signage"}, {"id": 7, "name": "Café Mode"}], knobs)

    def test_sorting_cleaning_and_bad_entries(self):
        obj = self.decode_lua(json.dumps([{"presets": [
            {"presetId": 10, "name": "Ten, with comma"},
            {"presetId": 2, "name": "  two   spaced "},
            {"presetId": "3", "name": "string id"},
            {"presetId": -1, "name": "negative"},
            {"presetId": 1.5, "name": "fraction"},
            {"presetId": "x", "name": "word"},
            {"presetId": True, "name": "bool"},
            {"name": "no id"},
            {"presetId": 2, "name": "duplicate"},
            {"presetId": 4, "name": None},
            {"presetId": 5, "name": 123},
            {"presetId": 6, "name": "N" * 60},
            "not an object",
        ]}]))
        self.assertEqual(self.parse(obj), [
            {"id": 2, "name": "two spaced"}, {"id": 3, "name": "string id"},
            {"id": 4, "name": ""}, {"id": 5, "name": "123"}, {"id": 6, "name": "N" * 40},
            {"id": 10, "name": "Ten with comma"}])

    def test_missing_and_empty(self):
        self.assertIsNone(self.P.parsePresets(self.lua_obj({"cmd": "R0600", "ack": "Error"})))
        self.assertEqual(self.parse(self.decode_lua('[{"presets":[]}]')), [])
        self.assertEqual(self.parse(self.decode_lua('[{"presets":null}]')), [])
        self.assertIsNone(self.P.parsePresets(None))

    def test_unicode_names_truncated_on_character_boundaries(self):
        name = "大屏幕预设布局" * 7     # 49 CJK characters
        obj = self.decode_lua(json.dumps([{"presets": [{"presetId": 0, "name": name}]}]))
        self.assertEqual(self.parse(obj), [{"id": 0, "name": name[:40]}])


class TestParseScreens(ProtoCase):

    def test_from_simulator(self):
        sim = H2Sim(screens={0: "Main Wall", 3: "Lobby, East", 1: "大屏幕"})
        obj = self.sim_obj(sim, self.build("screenList", 0)["payload"])
        self.assertEqual(self.py(self.P.parseScreens(obj), empty=list), [
            {"id": 0, "name": "Main Wall"}, {"id": 1, "name": "大屏幕"}, {"id": 3, "name": "Lobby East"}])

    def test_bad_entries_and_missing(self):
        obj = self.decode_lua('[{"screens":[{"screenId":2,"name":"B"},{"name":"no id"},'
                              '{"screenId":2,"name":"dup"},{"ScreenID":"0","Name":null}]}]')
        self.assertEqual(self.py(self.P.parseScreens(obj), empty=list),
                         [{"id": 0, "name": ""}, {"id": 2, "name": "B"}])
        self.assertIsNone(self.P.parseScreens(self.lua_obj({"ack": "Ok"})))


class TestParseScreenState(ProtoCase):

    def state(self, obj):
        return self.py(self.P.parseScreenState(obj))

    def test_nested_shape_from_simulator(self):
        sim = H2Sim(brightness=80)
        self.assertEqual(self.state(self.sim_obj(sim, self.build("screenState", 0, 0)["payload"])),
                         {"ftbBlackRaw": 1, "freeze": 0, "brightness": 80})   # picture: enable 1
        sim.ftb = True
        sim.state()["freeze"] = True
        self.assertEqual(self.state(self.sim_obj(sim, self.build("screenState", 0, 0)["payload"])),
                         {"ftbBlackRaw": 0, "freeze": 1, "brightness": 80})   # black: enable 0

    def test_flat_shape_from_simulator(self):
        sim = H2Sim(r0401_flat=True, brightness=35)
        sim.ftb = True
        self.assertEqual(self.state(self.sim_obj(sim, self.build("screenState", 0, 0)["payload"])),
                         {"ftbBlackRaw": 0, "freeze": 0, "brightness": 35})

    def test_value_variants(self):
        st = lambda o: self.state(self.lua_obj(o))
        self.assertEqual(st({"ftb": {"enable": True}, "freeze": {"enable": False}}),
                         {"ftbBlackRaw": 1, "freeze": 0})
        self.assertEqual(st({"ftb": {"enable": "0"}, "screenfrz": "1", "brightness": "75"}),
                         {"ftbBlackRaw": 0, "freeze": 1, "brightness": 75})
        self.assertEqual(st({"ftb": 0, "brightness": 75.4}), {"ftbBlackRaw": 0, "brightness": 75})
        self.assertEqual(st({"ftb": {"enable": 2}, "brightness": -1}), {})      # unknown -> nil
        self.assertEqual(st({"ftb": {}, "blackout": 1}), {"ftbBlackRaw": 1})     # Ftb null -> {}
        self.assertEqual(st({"Ftb": {" Enable ": 0}}), {"ftbBlackRaw": 0})       # un-normalised
        self.assertEqual(st({"brightness": {"value": 40}}), {"brightness": 40})
        self.assertEqual(st({"brightness": "abc", "blackout": "x"}), {})
        self.assertEqual(st({}), {})
        self.assertEqual(self.py(self.P.parseScreenState(None)), {})

    def test_nested_takes_precedence_over_flat(self):
        self.assertEqual(self.state(self.lua_obj({"ftb": {"enable": 0}, "blackout": 1})),
                         {"ftbBlackRaw": 0})


class TestParseInit(ProtoCase):

    def test_values(self):
        init = lambda o: self.P.parseInit(self.lua_obj(o))
        self.assertEqual(init({"rate": 100}), 100)
        self.assertEqual(init({"rate": " 55 "}), 55)
        self.assertEqual(init({"Rate": 7}), 7)
        self.assertIsNone(init({"rate": "x"}))
        self.assertIsNone(init({"ack": "Ok"}))

    def test_boot_ramp_from_simulator(self):
        sim = H2Sim()
        sim.boot(now=0, ramp_ms=10000)
        rates = []
        for t in (0, 2500, 5000, 20000):
            self.t = t - 10000
            rates.append(self.P.parseInit(self.sim_obj(sim, self.build("initStatus", 0)["payload"])))
        self.assertEqual(rates, [0, 25, 50, 100])


# --------------------------------------------------------------------------- #
# Salvage
# --------------------------------------------------------------------------- #

LONG_PRESETS = {
    0: "Full Wall",
    1: 'Quote "inside" and \\ backslash',
    2: "Café Mode, comma",
    4: "大屏幕预设布局",
    5: "Emoji 😀 face",
    9: "Slash / and \t tab",
    12: "x" * 50,
    13: "",
}


def expected_presets(presets):
    """What parsePresets/salvagePresets must return for a {id: name} map."""
    out = []
    for pid in sorted(presets):
        name = presets[pid].replace(",", " ").replace("\t", " ")
        name = " ".join(name.split())[:40].strip()
        out.append({"id": pid, "name": name})
    return out


class TestSalvagePresets(ProtoCase):

    def salvage(self, raw):
        return self.py(self.P.salvagePresets(raw), empty=list)

    def test_complete_reply_matches_parse(self):
        for knobs in ({}, {"ascii_escape": True}, {"spaced_keys": True}, {"pretty": True}):
            sim = H2Sim(presets={0: LONG_PRESETS}, **knobs)
            data = self.sim_reply(sim, self.build("presetList", 0, 0)["payload"])
            self.assertEqual(self.salvage(data), expected_presets(LONG_PRESETS), knobs)

    def test_every_truncation_point_yields_only_correct_complete_entries(self):
        full = {e["id"]: e for e in expected_presets(LONG_PRESETS)}
        for knobs in ({}, {"ascii_escape": True}, {"spaced_keys": True}):
            sim = H2Sim(presets={0: LONG_PRESETS}, **knobs)
            data = self.sim_reply(sim, self.build("presetList", 0, 0)["payload"])
            previous = 0
            for cut in range(len(data) + 1):
                got = self.salvage(data[:cut])
                for entry in got:
                    self.assertEqual(entry, full[entry["id"]], (knobs, cut))
                self.assertGreaterEqual(len(got), previous, (knobs, cut))
                previous = len(got)
            self.assertEqual(previous, len(full), knobs)

    def test_either_key_order_and_key_spelling(self):
        raw = ('[{"cmd":"R0600","presets":[{"presetId":1,"name":"A"},{"name":"B","presetId":2},'
               '{" PresetID ":3,"NAME":"C"},{"Name":"D"," presetId ":4}')
        self.assertEqual(self.salvage(raw), [{"id": 1, "name": "A"}, {"id": 2, "name": "B"},
                                             {"id": 3, "name": "C"}, {"id": 4, "name": "D"}])

    def test_escapes(self):
        raw = (r'[{"presets":[{"presetId":0,"name":"q\"uote\\ \/ \n\tx"},'
               r'{"presetId":1,"name":"Café 大"},'
               r'{"presetId":2,"name":"pair 😀!"},'
               r'{"presetId":3,"name":"lone \ud83dx"},'
               r'{"presetId":4,"name":"low \ude00y"},'
               r'{"presetId":5,"name":"bad \u12G4"},'
               r'{"presetId":6,"name":"A\u00"}]}]')
        self.assertEqual(self.salvage(raw), [
            {"id": 0, "name": 'q"uote\\ / x'},
            {"id": 1, "name": "Café 大"},
            {"id": 2, "name": "pair 😀!"},
            {"id": 3, "name": "lone " + REPLACEMENT + "x"},
            {"id": 4, "name": "low " + REPLACEMENT + "y"},
            {"id": 5, "name": "bad " + REPLACEMENT + "12G4"},
            {"id": 6, "name": "A" + REPLACEMENT + "00"},
        ])

    def test_cut_inside_escapes_drops_only_that_entry(self):
        base = r'[{"presets":[{"presetId":0,"name":"ok"},{"presetId":1,"name":"x\ud83d\ude00 \"q\""}]}]'
        start = base.index('{"presetId":1')
        end = base.index("}", start)          # the closing brace of entry 1
        for cut in range(start, end + 1):     # every cut inside entry 1 (escapes included)
            self.assertEqual(self.salvage(base[:cut]), [{"id": 0, "name": "ok"}], base[:cut])
        self.assertEqual(self.salvage(base[:end + 1]),
                         [{"id": 0, "name": "ok"}, {"id": 1, "name": 'x😀 "q"'}])

    def test_raw_utf8_and_invalid_bytes(self):
        raw = utf8('[{"presets":[{"presetId":0,"name":"大屏幕"},') + \
            b'{"presetId":1,"name":"GBK \xb4\xf3\xc6\xc1 bytes"},' + utf8('{"presetId":2,"name":"ok"}]}]')
        got = self.salvage(raw)
        self.assertEqual([e["id"] for e in got], [0, 1, 2])
        self.assertEqual(got[0]["name"], "大屏幕")
        self.assertTrue(got[1]["name"].startswith("GBK"))
        self.assertTrue(got[1]["name"].endswith("bytes"))
        got[1]["name"].encode("utf-8")      # valid UTF-8 (no surrogate escapes left)

    def test_entries_with_nested_fields_and_odd_cases(self):
        raw = ('[{"presets":[{"presetId":4,"name":"N","layers":[{"id":1},{"layerId":2}]},'
               '{"presetId":5},{"presetId":4,"name":"dup"},{"id":9,"name":"not a preset id"},'
               '{"presetId":-2,"name":"neg"},{"presetId":"7","name":"str"},{"presetId":8,"name":"cut')
        self.assertEqual(self.salvage(raw), [{"id": 4, "name": "N"}, {"id": 5, "name": ""},
                                             {"id": 7, "name": "str"}])

    def test_concatenated_and_garbage_input(self):
        raw = '[{"cmd":"W0605","ack":"Ok"}][{"presets":[{"presetId":3,"name":"C"}]}]'
        self.assertEqual(self.salvage(raw), [{"id": 3, "name": "C"}])
        self.assertEqual(self.salvage("garbage"), [])
        self.assertEqual(self.salvage(""), [])
        self.assertEqual(self.py(self.env.eval("P.salvagePresets(nil)"), empty=list), [])
        self.assertEqual(self.salvage('[{"presets":[{"presetId":1,"name":"a"} {"presetId":2}]}]'),
                         [{"id": 1, "name": "a"}])        # syntax error: stop, keep what was complete

    def test_truncated_simulator_reply_end_to_end(self):
        presets = {i: "Layout number %d with a long descriptive name" % (i + 1) for i in range(40)}
        sim = H2Sim(presets={0: presets}, truncate_at=1024)
        data = self.sim_reply(sim, self.build("presetList", 0, 0)["payload"])
        self.assertEqual(len(data), 1024)
        arrays, remainder = self.P.extractArrays(data)
        self.assertEqual(len(arrays), 0)
        self.assertEqual(remainder.encode("utf-8", "surrogateescape"), data)
        got = self.salvage(remainder)
        self.assertGreater(len(got), 5)
        self.assertLess(len(got), 40)
        self.assertEqual(got, expected_presets({i: presets[i] for i in range(len(got))}))


class TestSalvageScreenState(ProtoCase):

    def salvage(self, raw):
        return self.py(self.P.salvageScreenState(raw))

    def test_complete_replies_match_parse(self):
        for flat in (False, True):
            sim = H2Sim(r0401_flat=flat, brightness=64)
            sim.ftb = True
            data = self.sim_reply(sim, self.build("screenState", 0, 0)["payload"])
            self.assertEqual(self.salvage(data), {"ftbBlackRaw": 0, "freeze": 0, "brightness": 64}, flat)

    def test_every_truncation_point_gives_correct_or_missing_fields(self):
        for flat in (False, True):
            for black in (False, True):
                sim = H2Sim(r0401_flat=flat, brightness=75)
                sim.ftb = black
                data = self.sim_reply(sim, self.build("screenState", 0, 0)["payload"])
                full = {"ftbBlackRaw": 0 if black else 1, "freeze": 0, "brightness": 75}
                for cut in range(len(data) + 1):
                    got = self.salvage(data[:cut])
                    for key, value in got.items():
                        self.assertEqual(value, full[key], (flat, black, cut, data[:cut]))

    def test_number_touching_the_end_is_ignored(self):
        self.assertEqual(self.salvage('[{"brightness":7'), {})
        self.assertEqual(self.salvage('[{"brightness":75,'), {"brightness": 75})
        self.assertEqual(self.salvage('[{"brightness":75}'), {"brightness": 75})
        self.assertEqual(self.salvage('[{"Ftb":{"enable":0'), {})
        self.assertEqual(self.salvage('[{"Ftb":{"enable":0}'), {"ftbBlackRaw": 0})
        self.assertEqual(self.salvage('[{"blackout":tr'), {})

    def test_other_objects_do_not_leak_into_fields(self):
        self.assertEqual(self.salvage('[{"Bkg":{"enable":1},"Osd":{"enable":0},"Ftb":{"bkgId":3,"en'), {})
        self.assertEqual(self.salvage('[{"Osd":{"brightness":5},"brightness":'), {})
        self.assertEqual(self.salvage('[{"outputMode":{"freeze":1},"Freeze":{"enable":1},'),
                         {"freeze": 1})

    def test_first_object_with_state_wins(self):
        raw = '[{"cmd":"W0605","ack":"Ok"}][{"cmd":"R0401","Ftb":{"enable":1},"brightness":20,"x":'
        self.assertEqual(self.salvage(raw), {"ftbBlackRaw": 1, "brightness": 20})

    def test_garbage(self):
        self.assertEqual(self.salvage("nothing"), {})
        self.assertEqual(self.salvage(""), {})
        self.assertEqual(self.py(self.env.eval("P.salvageScreenState(nil)")), {})

    def test_salvage_objects(self):
        self.env.execute("""list, complete = P.salvageObjects('[{"A":1},{"b":{"C":[1,2]}}][{"d":"x","e":12')""")
        self.assertEqual(self.py(self.env.eval("list"), empty=list),
                         [{"a": 1}, {"b": {"c": [1, 2]}}, {"d": "x"}])   # "x" is a complete string
        self.assertFalse(self.env.eval("complete"))
        self.env.execute("""list, complete = P.salvageObjects('[{"a":1}]')""")
        self.assertTrue(self.env.eval("complete"))


# --------------------------------------------------------------------------- #
# Raw commands
# --------------------------------------------------------------------------- #

class TestRaw(ProtoCase):

    def raw(self, text):
        return self.py(self.P.raw(text))

    def test_bare_object_is_wrapped_and_cmd_extracted(self):
        job = self.raw('  {"cmd":"r0400","deviceId":0}  ')
        self.assertEqual(job["payload"], '[{"cmd":"r0400","deviceId":0}]')   # verbatim, wrapped
        self.assertEqual(job["cmd"], "R0400")
        self.assertEqual(job["cmds"], ["R0400"])
        self.assertEqual(job["kind"], "read")

    def test_write_and_screen_id(self):
        job = self.raw('[{"cmd":"W0605","deviceId":0,"screenId":2,"presetId":1}]')
        self.assertEqual((job["cmd"], job["kind"], job["screenId"]), ("W0605", "write", 2))
        self.assertEqual(job["payload"], '[{"cmd":"W0605","deviceId":0,"screenId":2,"presetId":1}]')

    def test_every_cmd_is_reported(self):
        job = self.raw('[{"cmd":"R0400"},{" Cmd ":" w010b "}]')
        self.assertEqual(job["cmds"], ["R0400", "W010B"])
        self.assertEqual(job["cmd"], "R0400")
        self.assertEqual(job["kind"], "write")              # not read-only any more
        job = self.raw(r'[{"cmd":"W0603","screenId":0,"presetId":1}]')
        self.assertEqual(job["cmds"], ["W0603"])            # escaped key still found
        job = self.raw('[{"x":{"cmd":"W0602"}},{"cmd":"R0103"}]')
        self.assertEqual(job["cmds"], ["W0602", "R0103"])
        job = self.raw('[{"cmd":"R0600"},{"cmd":"R0401"}]')
        self.assertEqual(job["kind"], "read")

    def test_typographic_quotes_are_straightened(self):
        job = self.raw(utf8('{\u201ccmd\u201d:\u201cR0400\u201d,\u201cdeviceId\u201d:0}'))
        self.assertEqual(job["payload"], '[{"cmd":"R0400","deviceId":0}]')
        self.assertEqual((job["cmd"], job["kind"]), ("R0400", "read"))

    def test_malformed_or_empty(self):
        job = self.raw('not json')
        self.assertNotIn("cmd", job)
        self.assertEqual(job["kind"], "write")
        self.assertEqual(job["cmds"], {})
        job = self.raw('[{"deviceId":0}]')
        self.assertNotIn("cmd", job)
        job = self.raw('[{"cmd":""}]')
        self.assertNotIn("cmd", job)
        job = self.py(self.env.eval("P.raw(nil)"))
        self.assertEqual(job["payload"], "")
        self.assertNotIn("cmd", job)


# --------------------------------------------------------------------------- #
# Error replies and full round trips through the simulator
# --------------------------------------------------------------------------- #

class TestSimulatorRoundTrips(ProtoCase):

    def test_error_replies(self):
        sim = H2Sim(firmware="v107", space_in_ack=True)
        for payload, cmd in ((self.build("screenList", 0)["payload"], "R0400"),
                             (self.build("screenState", 0, 0)["payload"], "R0401"),
                             (self.build("loadPreset", 0, 0, 99)["payload"], "W0605"),
                             (self.build("loadPreset", 0, 7, 0)["payload"], "W0605"),
                             (self.env.eval("P.raw('{\"cmd\":\"W9999\"}').payload"), "W9999")):
            obj = self.sim_obj(sim, payload)
            self.assertEqual(self.P.ackOf(obj), "error", payload)
            self.assertEqual(self.P.cmdOf(obj), cmd, payload)

    def test_write_acks_with_quirks(self):
        for knobs in ({}, {"space_in_ack": True}, {"echo_screen_id": True}):
            sim = H2Sim(**knobs)
            obj = self.sim_obj(sim, self.build("loadPreset", 0, 0, 5)["payload"])
            self.assertEqual((self.P.ackOf(obj), self.P.cmdOf(obj)), ("ok", "W0605"), knobs)
            self.assertIsNone(self.P.shapeOf(obj))

    def test_reads_without_ack(self):
        sim = H2Sim(omit_ack_in_reads=True, omit_cmd_in_reads=True)
        obj = self.sim_obj(sim, self.build("initStatus", 0)["payload"])
        self.assertIsNone(self.P.ackOf(obj))
        self.assertEqual(self.P.shapeOf(obj), "R0118")
        self.assertEqual(self.P.parseInit(obj), 100)

    def test_heartbeat_reply(self):
        sim = H2Sim(spaced_keys=True)
        obj = self.py(self.sim_obj(sim, self.build("connector", 0, 0, 0)["payload"]))
        self.assertEqual(obj["interfaceid"], 0)       # "interfaceId " from the V1.0.7 doc
        self.assertEqual(obj["isignal"], 1)

    def test_batched_datagram(self):
        sim = H2Sim(concat_arrays=True)
        data = self.sim_reply(sim, '[{"cmd":"R0118","param0":0},{"cmd":"R0400","deviceId":0}]')
        self.env.execute("objs, bad = nil, nil")
        objs, bad = self.P.parseDatagram(data, self.env.eval("DEC"))
        objs = self.py(objs, empty=list)
        self.assertEqual([o["cmd"] for o in objs], ["R0118", "R0400"])
        self.assertEqual(self.py(bad, empty=list), [])


# --------------------------------------------------------------------------- #
# Module hygiene
# --------------------------------------------------------------------------- #

class TestHygiene(ProtoCase):

    def test_no_globals_and_no_c4_calls(self):
        self.env.execute("""
            package.loaded['lib.h2proto'] = nil
            package.loaded['lib.util'] = nil
            leaked = {}
            local before = {}
            for k in pairs(_G) do before[k] = true end
            C4SHIM.inInit = true
            local P2 = require('lib.h2proto')
            P2.loadPreset(0, 0, 1)
            P2.salvagePresets('[{"presets":[{"presetId":1,"name":"a"}]}]')
            P2.raw('{"cmd":"R0400"}')
            P2.extractArrays('[1][2')
            C4SHIM.inInit = false
            for k in pairs(_G) do if not before[k] then leaked[#leaked + 1] = k end end
        """)
        self.assertEqual(self.py(self.env.eval("leaked"), empty=list), [])
        self.assertEqual(self.env.violations(), [])
        self.assertEqual(self.env.calls(), [])

    def test_spec_api_present(self):
        for name in ("loadPreset", "ftb", "brightness", "saveBrightness", "presetList", "screenList",
                     "screenState", "connector", "screenOutput", "initStatus", "raw", "extractArrays",
                     "decode", "ackOf", "cmdOf", "shapeOf", "parsePresets", "parseScreens",
                     "parseScreenState", "parseInit", "salvagePresets", "salvageScreenState"):
            self.assertEqual(self.env.eval("type(P.%s)" % name), "function", name)


if __name__ == "__main__":
    unittest.main()
