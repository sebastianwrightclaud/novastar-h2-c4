"""Test harness: C4 shim (c4shim.lua), lupa host (env.py), helpers (lua.py).

Typical use::

    from tests.harness import Env, H2Sim, RuntimeTestCase

    class TestRecall(RuntimeTestCase):
        def test_set_input(self):
            env = self.make_env(sim=H2Sim(presets={0: {2: "Quad"}}))
            ...
"""

from .env import (DRIVER_LUA, DRIVER_ROOT, DRIVER_XML, RUNTIMES, SRC_DIR, Env, H2Sim, LibEnv,
                  Record, RuntimeTestCase, lib_runtime, parse_driver_xml)
from .lua import lua_to_py, new_runtime, py_to_lua

__all__ = [
    "Env", "LibEnv", "H2Sim", "Record", "RuntimeTestCase", "RUNTIMES", "lib_runtime",
    "parse_driver_xml", "new_runtime", "lua_to_py", "py_to_lua",
    "DRIVER_ROOT", "SRC_DIR", "DRIVER_LUA", "DRIVER_XML",
]
