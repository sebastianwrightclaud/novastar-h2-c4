"""lupa helpers: Lua runtimes for the driver tests plus Python <-> Lua converters.

``new_runtime(kind)`` returns a fresh ``LuaRuntime`` ("lua51" or "luajit21") with

* ``package.path`` pointing at ``src/?.lua`` so ``require("lib.h2proto")`` works;
* a global ``PYHOST`` table holding the JSON hooks the C4 shim delegates to:
  ``PYHOST.jsonDecode(s, decodeNull) -> ok, value|err`` and
  ``PYHOST.jsonEncode(v, formatted) -> ok, string|err`` and ``PYHOST.null``
  (the sentinel used for JSON null when ``decodeNull`` is true).

Strings: Lua strings are bytes and may hold invalid UTF-8 (a datagram cut at 1024
bytes can split a multi-byte character). The runtime uses a private codec that
decodes with ``surrogateescape`` so any Lua string crosses into Python as ``str``
and goes back to Lua byte-for-byte unchanged.

``py_to_lua(rt, obj)`` mirrors Control4's ``C4:JsonDecode``: dicts become tables
with string keys (int keys stay numbers), lists become 1-based tables and ``None``
becomes an empty table. ``lua_to_py(obj)`` goes the other way: a table whose keys
are exactly 1..n becomes a list, any other table a dict.
"""

from __future__ import annotations

import codecs
import importlib
import json
import math
import sys
from pathlib import Path
from typing import Any, Callable, Optional

HARNESS_DIR = Path(__file__).resolve().parent
TESTS_DIR = HARNESS_DIR.parent
DRIVER_ROOT = TESTS_DIR.parent
SRC_DIR = DRIVER_ROOT / "src"

RUNTIME_MODULES = {"lua51": "lupa.lua51", "luajit21": "lupa.luajit21"}

# --------------------------------------------------------------------------- #
# A UTF-8 codec that never fails: invalid bytes round-trip as lone surrogates.
# --------------------------------------------------------------------------- #

CODEC_NAME = "c4shim_utf8"


def _codec_encode(text: str, errors: str = "strict"):
    try:
        return text.encode("utf-8", "surrogateescape"), len(text)
    except UnicodeEncodeError:
        # Lone surrogates outside U+DC80..U+DCFF (e.g. from a JSON "\ud800" escape).
        return text.encode("utf-8", "surrogatepass"), len(text)


def _codec_decode(data, errors: str = "strict"):
    return bytes(data).decode("utf-8", "surrogateescape"), len(data)


def _codec_search(name: str):
    if name.replace("-", "_").lower() == CODEC_NAME:
        return codecs.CodecInfo(_codec_encode, _codec_decode, name=CODEC_NAME)
    return None


codecs.register(_codec_search)


def lua_module(kind: str):
    if kind not in RUNTIME_MODULES:
        raise ValueError("unknown Lua runtime %r (expected one of %s)" % (kind, sorted(RUNTIME_MODULES)))
    return importlib.import_module(RUNTIME_MODULES[kind])


def to_bytes(value: Any) -> bytes:
    """Lua string (as delivered by this runtime) -> the exact original bytes."""
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    return str(value).encode("utf-8", "surrogateescape")


def to_text(value: Any) -> str:
    """Lua string -> readable text (invalid UTF-8 shown as U+FFFD)."""
    return to_bytes(value).decode("utf-8", "replace")


# --------------------------------------------------------------------------- #
# Converters
# --------------------------------------------------------------------------- #

def is_lua_table(obj: Any) -> bool:
    mod = sys.modules.get(type(obj).__module__)
    lua_type = getattr(mod, "lua_type", None)
    return bool(lua_type) and lua_type(obj) == "table"


def py_to_lua(rt, obj: Any, null: Any = "table") -> Any:
    """Convert a Python value into a Lua value for runtime ``rt``.

    ``null`` controls ``None``: ``"table"`` (Control4's JsonDecode default, an empty
    table), ``"nil"`` (dropped from tables) or any Lua value (e.g. ``PYHOST.null``).
    """
    if obj is None:
        if null == "table":
            return rt.table()
        if null == "nil":
            return None
        return null
    if isinstance(obj, (bool, int, float, str, bytes)):
        return obj
    if is_lua_table(obj):
        return obj
    if isinstance(obj, dict):
        t = rt.table()
        for k, v in obj.items():
            if isinstance(k, float) and k.is_integer():
                k = int(k)
            lv = py_to_lua(rt, v, null)
            if lv is not None:
                t[k] = lv
        return t
    if isinstance(obj, (list, tuple)):
        t = rt.table()
        for i, v in enumerate(obj, 1):
            lv = py_to_lua(rt, v, null)
            if lv is not None:
                t[i] = lv
        return t
    return obj  # functions, Lua objects: pass through untouched


def lua_to_py(obj: Any, empty: Callable[[], Any] = dict, _depth: int = 0) -> Any:
    """Convert a Lua value (as handed over by lupa) into plain Python data.

    A table with keys exactly ``1..n`` becomes a list; any other table a dict (keys
    keep their Lua type). An empty table becomes ``empty()`` (dict by default).
    Tables carrying the JSON-null marker (``PYHOST.null``) become None. Functions
    and other Lua objects are returned as-is.
    """
    if not is_lua_table(obj):
        return obj
    if _depth > 64:
        return "<nested too deep>"
    items = list(obj.items())
    if not items:
        return empty()
    keys = [k for k, _ in items]
    if len(items) == 1 and keys[0] == "__c4json_null":
        return None
    if all(isinstance(k, int) and not isinstance(k, bool) for k in keys):
        n = len(keys)
        if set(keys) == set(range(1, n + 1)):
            ordered = sorted(items, key=lambda kv: kv[0])
            return [lua_to_py(v, empty, _depth + 1) for _, v in ordered]
    return {k: lua_to_py(v, empty, _depth + 1) for k, v in items}


# --------------------------------------------------------------------------- #
# JSON hooks (what C4:JsonDecode / C4:JsonEncode delegate to)
# --------------------------------------------------------------------------- #

def _reject_constant(name: str):
    raise ValueError("invalid JSON constant %s" % name)


def make_json_hooks(rt, null_sentinel):
    def json_decode(text, decode_null=False):
        try:
            if not isinstance(text, (str, bytes)):
                return False, "JsonDecode expects a string"
            value = json.loads(to_bytes(text).decode("utf-8", "surrogateescape"),
                               parse_constant=_reject_constant)
        except ValueError as exc:  # json.JSONDecodeError is a ValueError
            return False, str(exc)
        return True, py_to_lua(rt, value, null_sentinel if decode_null else "table")

    def json_encode(value, formatted=False):
        try:
            py = lua_to_py(value)
            # Control4 wraps a bare primitive in an object with a fabricated name.
            if isinstance(py, bool):
                py = {":boolean:": py}
            elif isinstance(py, (int, float)):
                if isinstance(py, float) and not math.isfinite(py):
                    return False, "cannot encode non-finite number"
                py = {":number:": py}
            elif isinstance(py, str):
                py = {":string:": py}
            elif not isinstance(py, (dict, list)) and py is not None:
                return False, "cannot encode a %s" % type(py).__name__
            if formatted:
                text = json.dumps(py, ensure_ascii=False, indent=2, allow_nan=False)
            else:
                text = json.dumps(py, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        except (TypeError, ValueError) as exc:
            return False, str(exc)
        return True, text

    return json_decode, json_encode


# --------------------------------------------------------------------------- #
# Runtime factory
# --------------------------------------------------------------------------- #

def _lua_quote(path: Path) -> str:
    return '"%s"' % str(path).replace("\\", "/").replace('"', '\\"')


def new_runtime(kind: str = "lua51", src_dir: Optional[Path] = None):
    """A fresh lupa runtime with ``package.path`` = ``src/?.lua`` and JSON hooks."""
    mod = lua_module(kind)
    rt = mod.LuaRuntime(unpack_returned_tuples=True, encoding=CODEC_NAME,
                        register_eval=False, register_builtins=False)
    src = Path(src_dir) if src_dir else SRC_DIR
    rt.execute("package.path = %s .. ';' .. %s .. ';' .. package.path"
               % (_lua_quote(src / "?.lua"), _lua_quote(src / "?" / "init.lua")))
    host = rt.eval("{ null = setmetatable({ __c4json_null = true },"
                   " { __tostring = function() return 'null' end }) }")
    decode, encode = make_json_hooks(rt, host["null"])
    host["jsonDecode"] = decode
    host["jsonEncode"] = encode
    host["runtime"] = kind
    rt.globals()["PYHOST"] = host
    return rt


def lua_version(rt) -> str:
    """``"Lua 5.1"`` or the LuaJIT version string."""
    return rt.eval("(jit and jit.version) or _VERSION")
