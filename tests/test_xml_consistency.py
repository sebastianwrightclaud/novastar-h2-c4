"""driver.xml checks against SPEC.md section 3, plus driver.xml <-> Lua name consistency.

XML checks (always run):
  - well-formed (ElementTree, and xmllint when installed), element placement as in Control4's samples
  - metadata, the single TV proxy, capabilities (video_consumer_count == number of 100x inputs)
  - connection ids, types, classes and port options
  - every SPEC property / command / action / event with its exact name, type, default, range and items
  - sort_order all-or-none (Composer ignores sorting if one entry lacks it) and unique
  - documentation and icon files referenced by the XML exist; icons are 16/32 px PNGs at 96 DPI

Lua checks (skipped while src/driver.lua does not exist yet):
  - every property name the Lua references (Properties["..."], C4:UpdateProperty("..."), helpers) is in the XML
  - every XML property, command, command parameter, action and event name is used by the Lua
  - GetCommandParamList exists when commands have DYNAMIC_LIST parameters

Run: python -m unittest discover -s tests -v   (from the repository root)
"""

import glob
import os
import re
import shutil
import struct
import subprocess
import sys
import unittest
import xml.etree.ElementTree as ET

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src")
XML_PATH = os.path.join(SRC, "driver.xml")
LUA_MAIN = os.path.join(SRC, "driver.lua")

# --------------------------------------------------------------------------- SPEC data (SPEC.md section 3)

STATUS_RO = ["Driver Version", "Connection Status", "Capabilities", "Presets Discovered", "Current Preset",
             "Wall State", "Last Error", "Setup Checklist", "Preset Map"]


def _p(name, ptype, default=None, readonly=False, minimum=None, maximum=None, items=None):
    return {"name": name, "type": ptype, "default": default, "readonly": readonly,
            "min": minimum, "max": maximum, "items": items}


# default None = SPEC gives no default (not checked).
SPEC_PROPERTIES = [
    _p("Driver Version", "STRING", readonly=True),
    _p("Connection Status", "STRING", "Not configured", readonly=True),
    _p("Capabilities", "STRING", "Unknown", readonly=True),
    _p("Presets Discovered", "STRING", "None yet", readonly=True),
    _p("Current Preset", "STRING", "Unknown", readonly=True),
    _p("Wall State", "STRING", "Unknown", readonly=True),
    _p("Last Error", "STRING", "", readonly=True),
    _p("Setup Checklist", "STRING", readonly=True),
    _p("Preset Map", "STRING", readonly=True),
    _p("H2 Firmware", "STRING", ""),
    _p("Screen", "DYNAMIC_LIST", "1"),
    _p("Presets In Use", "RANGED_INTEGER", "8", minimum=1, maximum=8),
] + [_p("Preset %d Layout" % n, "DYNAMIC_LIST", "(none)") for n in range(1, 9)] + [
    _p("Favorites", "STRING", ""),
    _p("Power Off Behavior", "LIST", "Fade to Black", items=["Fade to Black", "Recall Preset", "Do Nothing"]),
    _p("Power Off Preset", "DYNAMIC_LIST", "(none)"),
    _p("Power On Preset", "DYNAMIC_LIST", "(last used)"),
    _p("Programming Recall Clears Blackout", "LIST", "Yes", items=["Yes", "No"]),
    _p("Programming Recall Selects Room Source", "LIST", "No", items=["No", "Yes"]),
    _p("Device ID", "RANGED_INTEGER", "0", minimum=0, maximum=255),
    _p("Poll Interval (s)", "RANGED_INTEGER", "30", minimum=10, maximum=300),
    _p("Command Timeout (ms)", "RANGED_INTEGER", "1000", minimum=300, maximum=3000),
    _p("Command Retries", "RANGED_INTEGER", "2", minimum=0, maximum=3),
    _p("Post-Write Settle (ms)", "RANGED_INTEGER", "100", minimum=0, maximum=2000),
    _p("Pending Command Lifetime (min)", "RANGED_INTEGER", "10", minimum=0, maximum=60),
    _p("UDP Transport", "LIST", "Network Binding",
       items=["Network Binding", "Dynamic - Ephemeral Port", "Dynamic - Source Port 6000", "Server Socket Port 6000"]),
    _p("Notification Mode", "LIST", "Auto", items=["Auto", "Confirmed", "Optimistic"]),
    _p("After H2 Restart", "LIST", "Mark Unknown", items=["Mark Unknown", "Re-apply"]),
    _p("Announce Power at Startup", "LIST", "No", items=["No", "Yes"]),
    _p("FTB Write Polarity", "LIST", "Standard", items=["Standard", "Inverted"]),
    _p("FTB Read Polarity", "LIST", "Standard", items=["Standard", "Inverted"]),
    _p("Max Preset Number", "RANGED_INTEGER", "128", minimum=16, maximum=2000),
    _p("Allow Raw Commands", "LIST", "No", items=["No", "Read Only", "All Except Destructive"]),
    _p("Debug Mode", "LIST", "Off", items=["Off", "On"]),
]

# Properties the Lua is not required to reference (free text kept for the dealer's records).
LUA_OPTIONAL_PROPERTIES = {"H2 Firmware"}


def _param(name, ptype, minimum=None, maximum=None, items=None):
    return {"name": name, "type": ptype, "min": minimum, "max": maximum, "items": items}


SPEC_COMMANDS = {
    "Recall Preset": [_param("Preset", "DYNAMIC_LIST")],
    "Recall Preset Number": [_param("Number", "RANGED_INTEGER", 1, 2000)],
    "Stage Preset": [_param("Preset", "DYNAMIC_LIST")],
    "Step Preset": [_param("Direction", "LIST", items=["Next", "Previous"])],
    "Set Fade To Black": [_param("State", "LIST", items=["Black", "Picture", "Toggle"])],
    "Set Brightness": [_param("Level", "RANGED_INTEGER", 0, 100)],
    "Step Brightness": [_param("Direction", "LIST", items=["Up", "Down"]), _param("Amount", "RANGED_INTEGER", 1, 50)],
    "Save Brightness": [],
    "Refresh Presets": [],
}

SPEC_ACTIONS = {  # command -> (display name, params)
    "REFRESH": ("Refresh Presets and Screens", []),
    "REPROBE": ("Re-probe Capabilities", []),
    "TEST_CONNECTION": ("Test Connection", []),
    "IDENTIFY": ("Identify Screen (FTB blink)", []),
    "PRINT_PRESETS": ("Print Preset List", []),
    "PRINT_DIAGNOSTICS": ("Print Diagnostics", []),
    "PAUSE_POLLING": ("Pause Polling (2 h)", []),
    "RESUME_POLLING": ("Resume Polling", []),
    "CLEAR_CACHE": ("Clear Cached State", []),
    "RAW_COMMAND": ("Send Raw Command", [_param("JSON", "STRING")]),
}

SPEC_EVENTS = {1: "Device Online", 2: "Device Offline", 3: "Preset Recalled", 4: "Command Failed",
               5: "Preset List Changed", 6: "Fade To Black On", 7: "Fade To Black Off"}

INPUT_IDS = list(range(1001, 1009))

CONFIG_ORDER = ["power_management_method", "power_command_delay", "power_delay", "power_command_needed",
                "documentation", "script", "properties", "actions", "commands"]

# Control4 binding id ranges by connection type (fundamentals, Connections overview).
ID_RANGES = {2: (5000, 5999), 4: (6000, 6999), 5: (1000, 1099), 7: (7000, 7999)}


# --------------------------------------------------------------------------- helpers


def load_xml():
    return ET.parse(XML_PATH).getroot()


def text(el, tag, default=None):
    child = el.find(tag)
    if child is None:
        return default
    return (child.text or "").strip()


def is_true(value):
    return str(value).strip().lower() == "true"


def element_children(el):
    """Child elements only (ElementTree drops comments by default, but be explicit)."""
    return [c for c in list(el) if isinstance(c.tag, str)]


def png_info(path):
    """(width, height, dpi_x, dpi_y) from a PNG's IHDR and pHYs chunks, using only the standard library."""
    with open(path, "rb") as f:
        data = f.read()
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("%s is not a PNG" % path)
    pos, width, height, dpi = 8, None, None, (None, None)
    while pos + 8 <= len(data):
        length, ctype = struct.unpack(">I4s", data[pos:pos + 8])
        body = data[pos + 8:pos + 8 + length]
        if ctype == b"IHDR":
            width, height = struct.unpack(">II", body[:8])
        elif ctype == b"pHYs":
            ppx, ppy, unit = struct.unpack(">IIB", body[:9])
            if unit == 1:  # pixels per metre
                dpi = (ppx * 0.0254, ppy * 0.0254)
        elif ctype == b"IEND":
            break
        pos += 12 + length
    return width, height, dpi[0], dpi[1]


# --------------------------------------------------------------------------- Lua source scanning

_LONG_OPEN = re.compile(r"\[(=*)\[")
_LUA_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "\\": "\\", '"': '"', "'": "'", "a": "\a", "b": "\b",
                "f": "\f", "v": "\v", "\n": "\n"}


def _lua_unescape(raw):
    out, i = [], 0
    while i < len(raw):
        ch = raw[i]
        if ch == "\\" and i + 1 < len(raw):
            nxt = raw[i + 1]
            m = re.match(r"\d{1,3}", raw[i + 1:])
            if m:
                out.append(chr(int(m.group(0)) % 256))
                i += 1 + len(m.group(0))
                continue
            out.append(_LUA_ESCAPES.get(nxt, nxt))
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def scan_lua(src):
    """Return (code with comments removed, list of string literal values) for Lua 5.1 source."""
    code, strings = [], []
    i, n = 0, len(src)
    while i < n:
        ch = src[i]
        if ch == "-" and src.startswith("--", i):
            m = _LONG_OPEN.match(src, i + 2)
            if m:
                close = "]" + m.group(1) + "]"
                j = src.find(close, m.end())
                i = n if j < 0 else j + len(close)
                code.append(" ")
            else:
                j = src.find("\n", i)
                i = n if j < 0 else j
            continue
        if ch in "\"'":
            j, buf = i + 1, []
            while j < n and src[j] != ch and src[j] != "\n":
                if src[j] == "\\" and j + 1 < n:
                    buf.append(src[j:j + 2])
                    j += 2
                    continue
                buf.append(src[j])
                j += 1
            strings.append(_lua_unescape("".join(buf)))
            code.append(src[i:j + 1])
            i = j + 1
            continue
        if ch == "[":
            m = _LONG_OPEN.match(src, i)
            if m:
                close = "]" + m.group(1) + "]"
                j = src.find(close, m.end())
                j = n if j < 0 else j
                strings.append(src[m.end():j])
                code.append(src[i:j + len(close)])
                i = j + len(close)
                continue
        code.append(ch)
        i += 1
    return "".join(code), strings


def load_lua_sources():
    files = [LUA_MAIN] + sorted(glob.glob(os.path.join(SRC, "lib", "*.lua")))
    code_parts, strings = [], []
    for path in files:
        if os.path.isfile(path):
            with open(path, "r", encoding="utf-8") as f:
                code, lits = scan_lua(f.read())
            code_parts.append(code)
            strings.extend(lits)
    return "\n".join(code_parts), strings


_STR = r"(?:\"((?:[^\"\\\n]|\\.)*)\"|'((?:[^'\\\n]|\\.)*)')"


def lua_property_references(code):
    """Property names referenced through string literals in the (comment-free) Lua code."""
    names = set()
    patterns = [
        # Properties["X"] and any table whose name mentions "prop" indexed by a literal, e.g. PROPERTY_HANDLERS["X"]
        re.compile(r"\b\w*[Pp][Rr][Oo][Pp]\w*\s*\[\s*" + _STR + r"\s*\]"),
        # C4:UpdateProperty("X", ...), C4:UpdatePropertyList("X", ...), C4:SetPropertyAttribs("X", ...),
        # and driver helpers such as setProp("X", ...) whose first argument is a complete literal.
        re.compile(r"([\w.:]*[Pp][Rr][Oo][Pp]\w*)\s*\(\s*" + _STR + r"\s*[,)]"),
    ]
    for pat in patterns:
        for m in pat.finditer(code):
            groups = m.groups()
            if len(groups) == 3:  # call pattern: (func, dq, sq)
                func = groups[0]
                if func.split(":")[-1].split(".")[-1] in ("GetProjectProperty", "GetDeviceProperty"):
                    continue
                value = groups[1] if groups[1] is not None else groups[2]
            else:
                value = groups[0] if groups[0] is not None else groups[1]
            names.add(_lua_unescape(value))
    return names


# --------------------------------------------------------------------------- XML tests


class XmlStructureTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = load_xml()

    def test_well_formed_with_xmllint(self):
        if not shutil.which("xmllint"):
            self.skipTest("xmllint not installed")
        res = subprocess.run(["xmllint", "--noout", XML_PATH], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(res.returncode, 0, res.stderr.decode("utf-8", "replace"))

    def test_root_and_metadata(self):
        r = self.root
        self.assertEqual(r.tag, "devicedata")
        self.assertEqual(text(r, "name"), "NovaStar H2 Video Wall")
        self.assertEqual(text(r, "model"), "H2")
        self.assertEqual(text(r, "manufacturer"), "NovaStar")
        self.assertEqual(text(r, "creator"), "BiWire Solutions")
        self.assertEqual(text(r, "version"), "1")
        self.assertEqual(text(r, "control"), "lua_gen")
        self.assertEqual(text(r, "controlmethod"), "ip")
        self.assertEqual(text(r, "driver"), "DriverWorks")
        self.assertEqual(text(r, "minimum_os_version"), "3.3.0")
        self.assertIn("BiWire Solutions", text(r, "copyright"))
        for tag in ("created", "modified"):
            self.assertRegex(text(r, tag), r"^\d{2}/\d{2}/\d{4} \d{2}:\d{2}$", tag)

    def test_icons(self):
        for tag, size, fname in (("small", 16, "device_sm.png"), ("large", 32, "device_lg.png")):
            el = self.root.find(tag)
            self.assertIsNotNone(el, tag)
            self.assertEqual(el.get("image_source"), "c4z")
            self.assertEqual(el.text.strip(), "icons/" + fname)
            path = os.path.join(SRC, "www", "icons", fname)  # image_source c4z paths are relative to www/
            self.assertTrue(os.path.isfile(path), path)
            w, h, dx, dy = png_info(path)
            self.assertEqual((w, h), (size, size), fname)
            self.assertIsNotNone(dx, "%s has no pHYs (DPI) chunk" % fname)
            self.assertAlmostEqual(dx, 96, delta=0.5)
            self.assertAlmostEqual(dy, 96, delta=0.5)

    def test_single_tv_proxy(self):
        proxies = self.root.find("proxies")
        self.assertIsNotNone(proxies)
        self.assertEqual(proxies.get("qty"), "1")
        plist = proxies.findall("proxy")
        self.assertEqual(len(plist), 1)
        p = plist[0]
        self.assertEqual(p.text.strip(), "tv")
        self.assertEqual(p.get("proxybindingid"), "5001")
        self.assertEqual(p.get("name"), "NovaStar H2")
        self.assertEqual(p.get("primary"), "True")

    def test_element_placement(self):
        top = [c.tag for c in element_children(self.root)]
        for tag in ("proxies", "capabilities", "connections", "config", "events"):
            self.assertEqual(top.count(tag), 1, "exactly one <%s> under <devicedata>" % tag)
        # properties/actions/commands live inside <config>, events directly under <devicedata>.
        for tag in ("properties", "actions", "commands"):
            self.assertNotIn(tag, top, "<%s> must be inside <config>" % tag)
        config = self.root.find("config")
        self.assertIsNone(config.find("events"), "<events> must be directly under <devicedata>")
        self.assertEqual([c.tag for c in element_children(config)], CONFIG_ORDER)

    def test_config_values(self):
        config = self.root.find("config")
        self.assertEqual(text(config, "power_management_method"), "DiscreteCodes")
        self.assertEqual(text(config, "power_command_delay"), "0")
        self.assertEqual(text(config, "power_delay"), "0")
        self.assertEqual(text(config, "power_command_needed"), "False")
        doc = config.find("documentation")
        self.assertEqual(doc.get("file"), "www/documentation.html")
        self.assertTrue(os.path.isfile(os.path.join(SRC, "www", "documentation.html")))
        script = config.find("script")
        self.assertEqual(script.get("file"), "driver.lua")
        self.assertEqual(script.get("jit"), "1")
        self.assertIn(script.get("encryption"), (None, "0"), "v1 ships unencrypted")

    def test_documentation_html_is_current(self):
        sys.path.insert(0, os.path.join(ROOT, "tools"))
        old_flag, sys.dont_write_bytecode = sys.dont_write_bytecode, True  # keep tools/ free of __pycache__
        try:
            import mkdoc
        finally:
            sys.path.pop(0)
            sys.dont_write_bytecode = old_flag
        with open(os.path.join(SRC, "www", "documentation.md"), "r", encoding="utf-8") as f:
            expected = mkdoc.convert(f.read())
        with open(os.path.join(SRC, "www", "documentation.html"), "r", encoding="utf-8") as f:
            actual = f.read()
        self.assertEqual(actual, expected, "documentation.html is stale: run tools/mkdoc.py")


class CapabilitiesAndConnectionsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = load_xml()
        cls.conns = {}
        for c in cls.root.find("connections").findall("connection"):
            cid = int(text(c, "id"))
            assert cid not in cls.conns, "duplicate connection id %d" % cid
            cls.conns[cid] = c

    def classes(self, conn):
        return [text(cl, "classname") for cl in conn.find("classes").findall("class")]

    def test_connection_ids(self):
        self.assertEqual(sorted(self.conns), sorted([5001, 6001, 7000] + INPUT_IDS))

    def test_ids_in_documented_ranges(self):
        for cid, c in self.conns.items():
            ctype = int(text(c, "type"))
            lo, hi = ID_RANGES[ctype]
            self.assertTrue(lo <= cid <= hi, "connection %d (type %d) outside %d-%d" % (cid, ctype, lo, hi))
            self.assertIsNotNone(c.find("facing"), "connection %d has no <facing>" % cid)

    def test_tv_proxy_connection(self):
        c = self.conns[5001]
        self.assertEqual(text(c, "type"), "2")
        self.assertEqual(text(c, "connectionname"), "TV")
        self.assertFalse(is_true(text(c, "consumer")))
        self.assertEqual(self.classes(c), ["TV"])

    def test_network_connection(self):
        c = self.conns[6001]
        self.assertEqual(text(c, "type"), "4")
        self.assertEqual(text(c, "connectionname"), "Network")
        self.assertTrue(is_true(text(c, "consumer")))
        self.assertEqual(self.classes(c), ["UDP"])
        ports = c.find("classes/class/ports").findall("port")
        self.assertEqual(len(ports), 1)
        port = ports[0]
        self.assertEqual(text(port, "number"), "6000")
        self.assertEqual(text(port, "auto_connect"), "True")
        self.assertEqual(text(port, "monitor_connection"), "False")
        self.assertEqual(text(port, "keep_connection"), "True")
        self.assertEqual(text(port, "suppress_connection_events"), "True")

    def test_room_binding(self):
        c = self.conns[7000]
        self.assertEqual(c.get("proxybindingid"), "5001")
        self.assertEqual(text(c, "type"), "7")
        self.assertEqual(text(c, "connectionname"), "Room Selection - Video")
        self.assertFalse(is_true(text(c, "consumer")))
        self.assertEqual(self.classes(c), ["VIDEO_SELECTION"], "no audio classes: audio is handled upstream")

    def test_video_inputs(self):
        for n, cid in enumerate(INPUT_IDS, start=1):
            c = self.conns[cid]
            self.assertEqual(c.get("proxybindingid"), "5001", cid)
            self.assertEqual(text(c, "type"), "5", cid)
            self.assertEqual(text(c, "connectionname"), "Preset %d" % n)
            self.assertTrue(is_true(text(c, "consumer")), cid)
            self.assertTrue(is_true(text(c, "linelevel")), cid)
            self.assertEqual(self.classes(c), ["HDMI"], cid)

    def test_capabilities(self):
        caps = self.root.find("capabilities")
        video_inputs = [cid for cid, c in self.conns.items()
                        if 1000 <= cid <= 1099 and text(c, "type") == "5" and is_true(text(c, "consumer"))]
        self.assertEqual(int(text(caps, "video_consumer_count")), len(video_inputs))
        self.assertEqual(int(text(caps, "video_consumer_count")), 8)
        expected = {
            "has_discrete_input_select": "True", "has_toad_input_select": "False", "has_audio": "False",
            "has_discrete_volume_control": "False", "has_up_down_volume_control": "False",
            "has_discrete_mute_control": "False", "has_toggle_mute_control": "False",
            "has_discrete_channel_select": "False", "has_channel_up_down": "False",
            "requires_channel_after_input": "False", "video_provider_count": "0",
            "audio_consumer_count": "0", "audio_provider_count": "0",
        }
        for tag, value in expected.items():
            self.assertEqual(text(caps, tag), value, tag)


class PropertiesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.props = load_xml().find("config/properties").findall("property")
        cls.by_name = {}
        for p in cls.props:
            cls.by_name.setdefault(text(p, "name"), []).append(p)

    def test_unique_names(self):
        dupes = [n for n, lst in self.by_name.items() if len(lst) > 1]
        self.assertEqual(dupes, [])

    def test_spec_properties(self):
        for spec in SPEC_PROPERTIES:
            name = spec["name"]
            with self.subTest(property=name):
                self.assertIn(name, self.by_name, "missing property %r" % name)
                p = self.by_name[name][0]
                self.assertEqual(text(p, "type"), spec["type"])
                self.assertEqual(is_true(text(p, "readonly", "false")), spec["readonly"])
                if spec["default"] is not None:
                    self.assertEqual(text(p, "default"), spec["default"])
                if spec["type"] == "RANGED_INTEGER":
                    self.assertEqual(int(text(p, "minimum")), spec["min"])
                    self.assertEqual(int(text(p, "maximum")), spec["max"])
                    self.assertTrue(spec["min"] <= int(text(p, "default")) <= spec["max"])
                if spec["type"] == "LIST":
                    items = [(i.text or "").strip() for i in p.find("items").findall("item")]
                    self.assertEqual(items, spec["items"])
                    self.assertIn(text(p, "default"), items)
                else:
                    self.assertIsNone(p.find("items"), "only LIST properties carry static <items>")

    def test_no_unexpected_properties(self):
        spec_names = set(s["name"] for s in SPEC_PROPERTIES)
        for name, lst in self.by_name.items():
            if name not in spec_names:
                self.assertEqual(text(lst[0], "type"), "LABEL",
                                 "property %r is not in SPEC section 3.1 (only LABEL headers may be added)" % name)

    def test_no_ip_property(self):
        for name in self.by_name:
            self.assertNotRegex(name.lower(), r"\bip\b", "the IP comes from the Network tab, not a property")

    def test_list_values_are_comma_free(self):
        # Composer lists are comma-delimited (UpdatePropertyList), so values must not contain commas.
        for p in self.props:
            items = p.find("items")
            for item in ([] if items is None else items.findall("item")):
                self.assertNotIn(",", item.text or "")


class CommandsActionsEventsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = load_xml()
        cls.commands = root.find("config/commands").findall("command")
        cls.actions = root.find("config/actions").findall("action")
        cls.events = root.find("events").findall("event")

    def check_params(self, el, spec_params, label):
        params_el = el.find("params")
        params = [] if params_el is None else params_el.findall("param")
        self.assertEqual([text(p, "name") for p in params], [s["name"] for s in spec_params], label)
        for p, s in zip(params, spec_params):
            self.assertEqual(text(p, "type"), s["type"], "%s/%s" % (label, s["name"]))
            if s["type"] == "RANGED_INTEGER":
                self.assertEqual(int(text(p, "minimum")), s["min"], "%s/%s" % (label, s["name"]))
                self.assertEqual(int(text(p, "maximum")), s["max"], "%s/%s" % (label, s["name"]))
            if s["type"] == "LIST":
                items = [(i.text or "").strip() for i in p.find("items").findall("item")]
                self.assertEqual(items, s["items"], "%s/%s" % (label, s["name"]))

    def test_commands(self):
        names = [text(c, "name") for c in self.commands]
        self.assertEqual(sorted(names), sorted(SPEC_COMMANDS))
        self.assertEqual(len(names), len(set(names)))
        for c in self.commands:
            name = text(c, "name")
            with self.subTest(command=name):
                self.check_params(c, SPEC_COMMANDS[name], name)
                desc = text(c, "description")
                self.assertTrue(desc, "command %r needs a description" % name)
                for k in range(1, len(SPEC_COMMANDS[name]) + 1):
                    self.assertIn("PARAM%d" % k, desc)

    def test_actions(self):
        cmds = [text(a, "command") for a in self.actions]
        self.assertEqual(sorted(cmds), sorted(SPEC_ACTIONS))
        self.assertEqual(len(cmds), len(set(cmds)))
        for a in self.actions:
            cmd = text(a, "command")
            display, params = SPEC_ACTIONS[cmd]
            with self.subTest(action=cmd):
                self.assertEqual(text(a, "name"), display)
                self.check_params(a, params, cmd)

    def test_events(self):
        got = {int(text(e, "id")): text(e, "name") for e in self.events}
        self.assertEqual(got, SPEC_EVENTS)
        for e in self.events:
            self.assertTrue(text(e, "description").startswith("When NAME"), text(e, "name"))

    def check_sort_order(self, elements, label):
        orders = [text(e, "sort_order") for e in elements]
        present = [o for o in orders if o is not None]
        if not present:
            return
        self.assertEqual(len(present), len(elements),
                         "%s: sort_order must be on all entries or none (Composer ignores partial sorting)" % label)
        values = [int(o) for o in present]
        self.assertTrue(all(v >= 0 for v in values), label)
        self.assertEqual(len(values), len(set(values)), "%s: duplicate sort_order hides an entry" % label)

    def test_sort_order_all_or_none(self):
        self.check_sort_order(self.commands, "commands")
        self.check_sort_order(self.actions, "actions")
        self.check_sort_order(self.events, "events")

    def test_commands_and_actions_are_sorted(self):
        self.assertTrue(all(text(c, "sort_order") is not None for c in self.commands))
        self.assertTrue(all(text(a, "sort_order") is not None for a in self.actions))


# --------------------------------------------------------------------------- Lua consistency


@unittest.skipUnless(os.path.isfile(LUA_MAIN), "src/driver.lua not written yet")
class LuaConsistencyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = load_xml()
        cls.prop_types = {text(p, "name"): text(p, "type") for p in root.find("config/properties").findall("property")}
        cls.commands = root.find("config/commands").findall("command")
        cls.actions = root.find("config/actions").findall("action")
        cls.events = [text(e, "name") for e in root.find("events").findall("event")]
        cls.code, strings = load_lua_sources()
        cls.strings = set(strings)

    def has_identifier_use(self, name):
        """name used as a literal, a table key (NAME = ...) or a field (.NAME)."""
        if name in self.strings:
            return True
        ident = re.escape(name)
        return bool(re.search(r"(?:\b%s\s*=(?!=))|(?:\.%s\b)" % (ident, ident), self.code))

    def test_lua_property_names_exist_in_xml(self):
        refs = lua_property_references(self.code)
        unknown = sorted(r for r in refs if r not in self.prop_types)
        self.assertEqual(unknown, [], "Lua references properties that driver.xml does not declare")

    def test_xml_properties_are_used_by_lua(self):
        dynamic_layout = ("Preset %d Layout" in self.strings
                          or ("Preset " in self.strings and " Layout" in self.strings))
        missing = []
        for name, ptype in self.prop_types.items():
            if ptype == "LABEL" or name in LUA_OPTIONAL_PROPERTIES or name in self.strings:
                continue
            if re.match(r"^Preset \d Layout$", name) and dynamic_layout:
                continue
            missing.append(name)
        self.assertEqual(sorted(missing), [], "driver.xml properties never referenced by the Lua")

    def test_commands_handled(self):
        missing = [text(c, "name") for c in self.commands if text(c, "name") not in self.strings]
        self.assertEqual(missing, [], "XML commands with no handler string in the Lua")

    def test_command_params_read(self):
        missing = set()
        for c in self.commands:
            for p in c.findall("params/param"):
                pname = text(p, "name")
                if not self.has_identifier_use(pname):
                    missing.add(pname)
        for a in self.actions:
            for p in a.findall("params/param"):
                pname = text(p, "name")
                if not self.has_identifier_use(pname):
                    missing.add(pname)
        self.assertEqual(sorted(missing), [], "command/action parameters the Lua never reads")

    def test_actions_handled(self):
        missing = [text(a, "command") for a in self.actions if not self.has_identifier_use(text(a, "command"))]
        self.assertEqual(missing, [], "XML actions with no handler in the Lua")

    def test_dynamic_list_params_have_provider(self):
        has_dynamic = any(text(p, "type") == "DYNAMIC_LIST" for c in self.commands for p in c.findall("params/param"))
        if has_dynamic:
            self.assertRegex(self.code, r"(function\s+GetCommandParamList\s*\()|(\bGetCommandParamList\s*=\s*function)")

    def test_events_fired_exist_and_all_are_used(self):
        fired = set()
        for m in re.finditer(r"[Ff]ire_?[Ee]vent\w*\s*\(\s*" + _STR + r"\s*[,)]", self.code):
            fired.add(_lua_unescape(m.group(1) if m.group(1) is not None else m.group(2)))
        self.assertEqual(sorted(fired - set(self.events)), [], "Lua fires events that driver.xml does not declare")
        unused = [e for e in self.events if e not in self.strings]
        self.assertEqual(unused, [], "driver.xml events never fired by the Lua")


class LuaScannerSelfTest(unittest.TestCase):
    """The consistency checks rely on the small Lua scanner; make sure it handles comments and strings."""

    def test_scan(self):
        src = ('-- Properties["Commented Out"]\n'
               '--[[ C4:UpdateProperty("Block Comment", 1) ]]\n'
               'local a = Properties["Debug Mode"] -- trailing\n'
               'C4:UpdateProperty("Connection Status", "x -- not a comment")\n'
               'setProp(\'Last Error\', "")\n'
               'C4:UpdatePropertyList("Preset " .. n .. " Layout", list)\n'
               'local s = [==[long "string"]==]\n'
               'ACTIONS = { REFRESH = function() end }\n')
        code, strings = scan_lua(src)
        self.assertNotIn("Commented Out", code)
        self.assertNotIn("Block Comment", code)
        self.assertIn("x -- not a comment", strings)
        self.assertIn('long "string"', strings)
        refs = lua_property_references(code)
        self.assertEqual(refs, {"Debug Mode", "Connection Status", "Last Error"})


if __name__ == "__main__":
    unittest.main()
