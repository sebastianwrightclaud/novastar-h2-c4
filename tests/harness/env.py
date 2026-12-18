"""Test host for the NovaStar H2 Control4 driver (SPEC.md section 7).

``Env(runtime, sim=H2Sim(...), ip=...)`` builds a lupa Lua runtime, loads the C4
shim (tests/harness/c4shim.lua), then ``src/driver.lua``, runs ``OnDriverInit``
under the init guard and ``OnDriverLateInit``, and wires the driver's network calls
to the H2 simulator on the shim's simulated clock.

``Env.lib(runtime)`` gives the same shim + network + clock WITHOUT loading the
driver, for unit-testing ``lib/*.lua`` (``env.require("lib.queue")``). Its
``execute``/``eval`` are the Lua runtime's, so it can be used like a runtime.

``RuntimeTestCase`` runs every test once per Lua runtime listed in the
``RUNTIMES`` environment variable (default ``"lua51 luajit21"``).

Network model (what the controller does with UDP):

* Network binding 6001 (static, Composer Network tab): address = ``C4SHIM.ip``,
  ephemeral source port. ``OnConnectionStatusChanged(6001, 6000, "ONLINE")`` is
  delivered ``connect_delay_ms`` after start when an IP is set (auto_connect).
* Dynamic connections: ``CreateNetworkConnection`` + ``NetPortOptions`` +
  ``NetConnect``; ``MIRROR_UDP_PORT`` makes the source port equal the remote port.
  Sends before ``NetConnect`` are dropped.
* UDP server sockets: ``CreateServer(port, "", true, id)`` +
  ``ServerSend(port, data, address)``; replies arrive in ``OnServerDataIn``.
* The simulator replies to the datagram's source port (``sim.reply_to_source``)
  or to controller port 6000. A reply is delivered to whichever socket owns that
  controller port, or dropped (see ``env.drops``).
"""

from __future__ import annotations

import functools
import importlib.util
import os
import sys
import time
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional

from .lua import (DRIVER_ROOT, RUNTIME_MODULES, SRC_DIR, is_lua_table, lua_to_py, lua_version,
                  new_runtime, py_to_lua, to_bytes, to_text)

HARNESS_DIR = Path(__file__).resolve().parent
TOOLS_DIR = DRIVER_ROOT / "tools"
SHIM_PATH = HARNESS_DIR / "c4shim.lua"
DRIVER_LUA = SRC_DIR / "driver.lua"
DRIVER_XML = SRC_DIR / "driver.xml"

# Deterministic local time for os.date() in the driver ("Offline since 14:02").
os.environ["TZ"] = "UTC"
if hasattr(time, "tzset"):
    time.tzset()


def _load_h2sim():
    """Import tools/h2sim.py as module ``h2sim`` (tools/ is not a package)."""
    if "h2sim" in sys.modules:
        return sys.modules["h2sim"]
    spec = importlib.util.spec_from_file_location("h2sim", str(TOOLS_DIR / "h2sim.py"))
    module = importlib.util.module_from_spec(spec)
    sys.modules["h2sim"] = module
    spec.loader.exec_module(module)
    return module


h2sim = _load_h2sim()
H2Sim = h2sim.H2Sim


def _runtimes_from_env() -> tuple:
    names = tuple(os.environ.get("RUNTIMES", "lua51 luajit21").replace(",", " ").split())
    if not names:
        names = ("lua51",)
    for name in names:
        if name not in RUNTIME_MODULES:
            raise ValueError("RUNTIMES: unknown runtime %r (choose from %s)" % (name, sorted(RUNTIME_MODULES)))
    return names


RUNTIMES = _runtimes_from_env()

_DEFAULT = object()


class Record(dict):
    """A dict whose keys also read as attributes (``rec.cmd``)."""

    def __getattr__(self, key: str) -> Any:
        try:
            return self[key]
        except KeyError:
            raise AttributeError(key)


# --------------------------------------------------------------------------- #
# driver.xml
# --------------------------------------------------------------------------- #

def parse_driver_xml(path: Path) -> Dict[str, Any]:
    """Property definitions, event names and root-level config tags from driver.xml."""
    root = ET.parse(str(path)).getroot()
    config: Dict[str, str] = {}
    for child in root:
        if len(child) == 0 and child.text is not None:
            config[child.tag] = child.text.strip()
    props: Dict[str, Dict[str, Any]] = {}
    for prop in root.findall("./config/properties/property"):
        name = (prop.findtext("name") or "").strip()
        if not name:
            continue
        ptype = (prop.findtext("type") or "STRING").strip().upper()
        items = [(i.text or "").strip() for i in prop.findall("./items/item")]
        default = prop.findtext("default")
        if default is None:
            if ptype == "LIST" and items:
                default = items[0]
            elif ptype in ("RANGED_INTEGER", "RANGED_FLOAT"):
                default = (prop.findtext("minimum") or "0").strip()
            else:
                default = ""
        readonly = (prop.findtext("readonly") or "false").strip().lower() == "true"
        props[name] = {"type": ptype, "default": default.strip(), "items": items,
                       "min": prop.findtext("minimum"), "max": prop.findtext("maximum"),
                       "readonly": readonly}
    events = []
    for ev in root.findall("./events/event") + root.findall("./config/events/event"):
        name = (ev.findtext("name") or "").strip()
        if name:
            events.append(name)
    return {"config": config, "properties": props, "events": events}


# --------------------------------------------------------------------------- #
# Network plumbing
# --------------------------------------------------------------------------- #

class _Endpoint(object):
    """A controller-side network binding (static 6001 or a dynamic connection)."""

    def __init__(self, binding: int, address: Optional[str], kind: str, port: Optional[int],
                 local_port: int, dynamic: bool) -> None:
        self.binding = binding
        self.address = address      # None = static binding, read C4SHIM.ip
        self.kind = kind
        self.port = port
        self.local_port = local_port
        self.dynamic = dynamic
        self.connected = False
        self.options: Dict[str, Any] = {}


class _Server(object):
    def __init__(self, port: int, identifier: Any, udp: bool, handle: int, delimiter: Any) -> None:
        self.port = port
        self.identifier = identifier
        self.udp = udp
        self.handle = handle
        self.delimiter = delimiter


# --------------------------------------------------------------------------- #
# Host base: shim + clock + network + read-back helpers
# --------------------------------------------------------------------------- #

class ShimHost(object):
    """Everything shared by :class:`Env` (driver loaded) and :class:`LibEnv`."""

    check_names = False  # treat unknown property/event names as violations

    def __init__(self, runtime: str = "lua51", sim: Any = _DEFAULT, ip: str = "192.168.1.50", *,
                 properties: Optional[Dict[str, Any]] = None,
                 persist: Optional[Dict[str, Any]] = None,
                 bound: Optional[Dict[int, Any]] = None,
                 xml_path: Any = _DEFAULT,
                 src_dir: Optional[Path] = None,
                 now: Optional[float] = None,
                 controller_ip: str = "192.168.1.10",
                 static_online: bool = True,
                 connect_delay_ms: float = 10,
                 include_from: bool = True,
                 strict: bool = True,
                 raise_errors: bool = True,
                 json_errors: str = "raise",
                 echo: Optional[bool] = None) -> None:
        self.runtime = runtime
        self.lua = new_runtime(runtime, src_dir)
        self.g = self.lua.globals()
        self.g.dofile(str(SHIM_PATH))
        self.shim = self.g.C4SHIM

        self.ip = ip or ""
        self.controller_ip = controller_ip
        self.static_online = static_online
        self.connect_delay_ms = connect_delay_ms
        self.include_from = include_from
        shim = self.shim
        shim["ip"] = self.ip
        shim["controllerIp"] = controller_ip
        shim["strict"] = strict
        shim["raiseErrors"] = raise_errors
        shim["jsonErrors"] = json_errors
        shim["echo"] = bool(int(os.environ.get("H2TEST_ECHO", "0") or 0)) if echo is None else echo
        if now is not None:
            shim["now"] = now

        self.sim = H2Sim() if sim is _DEFAULT else sim
        if self.sim is not None:
            self.sim.attach_clock(lambda: self.now)

        # Network state (controller side).
        self._next_ephemeral = 49152
        self._next_handle = 9001
        self._endpoints: Dict[int, _Endpoint] = {
            6001: _Endpoint(6001, None, "UDP", 6000, self._ephemeral(), dynamic=False)}
        self._servers: Dict[int, _Server] = {}
        self._last_src_port: Optional[int] = None
        self.tx_log: List[Record] = []      # every datagram the driver transmitted
        self.rx_log: List[Record] = []      # every datagram delivered to the driver
        self.drops: List[Record] = []       # datagrams that went nowhere, with the reason
        self.net_events: List[Record] = []  # every network API call
        shim["netHook"] = self._net_hook

        # driver.xml: property defaults, event names, config tags.
        self.xml = None
        xml = DRIVER_XML if xml_path is _DEFAULT else xml_path
        if xml is not None and Path(xml).exists():
            self._apply_xml(parse_driver_xml(Path(xml)))

        for name, value in (properties or {}).items():
            self.g.Properties[name] = str(value)
        for key, value in (persist or {}).items():
            self.shim.persist[key] = py_to_lua(self.lua, value, null="nil")
        self._sources: Dict[int, Any] = {}
        for slot, source in (bound or {}).items():
            if isinstance(source, (tuple, list)):
                self.bind_source(slot, source[0], source[1] if len(source) > 1 else None)
            else:
                self.bind_source(slot, source)

    # -- set-up helpers ----------------------------------------------------- #

    def _apply_xml(self, info: Dict[str, Any]) -> None:
        self.xml = info
        for tag, text in info["config"].items():
            self.shim.driverConfig[tag] = text
        for name, spec in info["properties"].items():
            self.g.Properties[name] = spec["default"]
        if self.check_names:
            self.shim["knownProperties"] = py_to_lua(self.lua, {n: True for n in info["properties"]})
            if info["events"]:
                self.shim["knownEvents"] = py_to_lua(self.lua, {n: True for n in info["events"]})

    def __getattr__(self, name: str) -> Any:
        # Anything not defined here is looked up on the LuaRuntime (eval, globals, table...).
        lua = self.__dict__.get("lua")
        if lua is None:
            raise AttributeError(name)
        return getattr(lua, name)

    @property
    def now(self) -> int:
        """Simulated time in ms (C4:GetTime())."""
        return int(self.shim["now"])

    def lua_eval(self, expr: str) -> Any:
        return self.lua.eval(expr)

    def lua_exec(self, code: str) -> Any:
        return self.lua.execute(code)

    def require(self, module: str) -> Any:
        """``require(module)`` inside the runtime; returns the module table."""
        return self.lua.globals().require(module)

    def to_lua(self, value: Any) -> Any:
        return py_to_lua(self.lua, value, null="nil")

    @staticmethod
    def to_py(value: Any) -> Any:
        return lua_to_py(value)

    def version(self) -> str:
        return lua_version(self.lua)

    # -- clock -------------------------------------------------------------- #

    def advance(self, ms: float = 0) -> None:
        """Advance the simulated clock, firing due timers and network deliveries."""
        self.shim.advance(ms)

    def run_until(self, predicate: Callable[[], bool], timeout_ms: float = 10000,
                  step_ms: float = 10) -> bool:
        """Advance in ``step_ms`` steps until ``predicate()`` is true (or time out)."""
        waited = 0.0
        while not predicate():
            if waited >= timeout_ms:
                return False
            self.advance(step_ms)
            waited += step_ms
        return True

    def schedule(self, ms: float, fn: Callable[[], Any], label: str = "host event") -> None:
        """Run a host-side callable at now + ms on the simulated clock."""
        self.shim.schedule(ms, fn, label)

    def active_timers(self) -> int:
        """Number of live driver timers (C4:SetTimer), host events excluded."""
        return int(self.shim.activeTimers())

    def timer_list(self) -> List[Record]:
        return [Record(t) for t in (lua_to_py(self.shim.timerList()) or [])]

    # -- entry points ------------------------------------------------------- #

    def _arg(self, value: Any) -> Any:
        if isinstance(value, (dict, list, tuple)):
            return py_to_lua(self.lua, value, null="nil")
        return value

    def call(self, name: str, *args: Any) -> Any:
        """Call a global entry point the way Director does (missing ones are skipped)."""
        return self.shim.dispatch(name, *[self._arg(a) for a in args])

    _dispatch = call

    def params(self, params: Optional[Dict[str, Any]]) -> Any:
        """Director-style tParams: a Lua table of string values."""
        if params is None:
            params = {}
        if is_lua_table(params):
            return params
        out = {}
        for key, value in dict(params).items():
            if isinstance(value, (str, bytes, dict, list, tuple)) or value is None:
                out[str(key)] = value
            elif isinstance(value, bool):
                out[str(key)] = "True" if value else "False"
            else:
                out[str(key)] = str(value)
        return py_to_lua(self.lua, out, null="nil")

    # -- read-back ---------------------------------------------------------- #

    def _list(self, name: str) -> List[Any]:
        table = self.shim[name]
        out = []
        for i in range(1, len(table) + 1):
            value = lua_to_py(table[i])
            out.append(Record(value) if isinstance(value, dict) else value)
        return out

    def proxy_sends(self) -> List[Record]:
        """Every C4:SendToProxy as {t, binding, cmd, params, type}."""
        return self._list("toProxy")

    def notifies(self, cmd: Optional[str] = None) -> List[Record]:
        """SendToProxy NOTIFY messages ({t, binding, cmd, params, type}), optionally one cmd."""
        return [r for r in self.proxy_sends()
                if r.get("type") == "NOTIFY" and (cmd is None or r.get("cmd") == cmd)]

    def notify_cmds(self) -> List[str]:
        return [r["cmd"] for r in self.notifies()]

    def last_notify(self, cmd: Optional[str] = None) -> Optional[Record]:
        found = self.notifies(cmd)
        return found[-1] if found else None

    def events(self) -> List[str]:
        """Names passed to C4:FireEvent, in order."""
        return [r["name"] for r in self._list("events")]

    def event_log(self) -> List[Record]:
        return self._list("events")

    def prop(self, name: str) -> Optional[str]:
        """Current value of a property (Properties[name])."""
        value = self.g.Properties[name]
        return None if value is None else str(value)

    def props(self) -> Dict[str, str]:
        return {str(k): str(v) for k, v in (lua_to_py(self.g.Properties) or {}).items()}

    def prop_updates(self, name: Optional[str] = None) -> List[Record]:
        return [r for r in self._list("propUpdates") if name is None or r["name"] == name]

    def prop_list(self, name: str) -> Optional[List[str]]:
        """Items of the latest C4:UpdatePropertyList for ``name`` (None if never set)."""
        value = self.shim.propListCurrent[name]
        return None if value is None else list(lua_to_py(self.shim.splitList(value), empty=list))

    def prop_list_updates(self, name: Optional[str] = None) -> List[Record]:
        return [r for r in self._list("propLists") if name is None or r["name"] == name]

    def prop_hidden(self, name: str) -> Optional[bool]:
        """True/False after SetPropertyAttribs (1 = hidden), None if never set."""
        value = self.shim.propHidden[name]
        return None if value is None else bool(value)

    def var(self, name: str) -> Optional[str]:
        """Current value of a driver variable (Variables[name])."""
        value = self.g.Variables[name]
        return None if value is None else str(value)

    def vars(self) -> Dict[str, str]:
        return {str(k): str(v) for k, v in (lua_to_py(self.g.Variables) or {}).items()}

    def variable_defs(self) -> List[Record]:
        """C4:AddVariable calls in order: {name, value, type, readOnly, hidden, id}."""
        return self._list("variableDefs")

    def var_sets(self, name: Optional[str] = None) -> List[Record]:
        return [r for r in self._list("varSets") if name is None or r["name"] == name]

    def binding_status(self, binding: int = 6001) -> Optional[str]:
        value = self.shim.bindingStatusNow[binding]
        return None if value is None else str(value)

    def binding_status_log(self) -> List[Record]:
        return self._list("bindingStatus")

    def to_device(self) -> List[Record]:
        """C4:SendToDevice calls: {t, device, cmd, params}."""
        return self._list("toDevice")

    def calls(self, name: Optional[str] = None) -> List[Record]:
        """Every C4 API call (except GetTime): {t, name, args}."""
        return [r for r in self._list("calls") if name is None or r["name"] == name]

    def error_logs(self) -> List[str]:
        return self._list("errorLog")

    def debug_logs(self) -> List[str]:
        return self._list("debugLog")

    def prints(self) -> List[str]:
        return self._list("prints")

    def violations(self) -> List[str]:
        """Shim contract violations (init guard, bad values, unknown names...)."""
        return self._list("violations")

    def lua_errors(self) -> List[str]:
        """Errors raised by entry points or timer callbacks (with tracebacks)."""
        return self._list("luaErrors")

    def missing_entries(self) -> List[str]:
        """Entry points Director would have called but the driver does not define."""
        return self._list("missingEntries")

    def missing_apis(self) -> List[str]:
        return sorted(str(k) for k in (lua_to_py(self.shim.missingApis) or {}))

    def assert_clean(self) -> None:
        """Raise AssertionError if any violation or Lua error was recorded."""
        problems = self.violations() + self.lua_errors()
        if problems:
            raise AssertionError("c4shim problems:\n  " + "\n  ".join(problems))

    def persisted(self, key: Optional[str] = None) -> Any:
        """The persist store as Python data (one key, or the whole store)."""
        if key is None:
            return lua_to_py(self.shim.persist) or {}
        return lua_to_py(self.shim.persist[key])

    def sent(self) -> List[str]:
        """Payloads the simulator received (every datagram, ignored ones included)."""
        return self.sim.payloads() if self.sim is not None else []

    def sent_cmds(self) -> List[str]:
        return self.sim.cmds() if self.sim is not None else []

    def tx(self) -> List[str]:
        """Payloads the driver transmitted (whether or not anything received them)."""
        return [r["payload"] for r in self.tx_log]

    def clear(self) -> None:
        """Forget all records (shim, simulator log, network logs); keep state."""
        self.shim.reset()
        if self.sim is not None:
            self.sim.clear_log()
        del self.tx_log[:]
        del self.rx_log[:]
        del self.drops[:]
        del self.net_events[:]

    # -- devices -------------------------------------------------------------- #

    def bind_source(self, slot: int, device_id: int, name: Optional[str] = None) -> None:
        """Bind a source device to video input ``slot`` (1..8) or binding id (>= 1000)."""
        binding = slot if slot >= 1000 else 1000 + slot
        self._sources[binding] = (device_id, name)
        self.shim.bound[binding] = device_id
        self.shim.deviceNames[device_id] = name or "Source %d" % device_id

    def unbind_source(self, slot: int) -> None:
        binding = slot if slot >= 1000 else 1000 + slot
        self._sources.pop(binding, None)
        self.shim.bound[binding] = None

    # -- network -------------------------------------------------------------- #

    def _ephemeral(self) -> int:
        port = self._next_ephemeral
        self._next_ephemeral += 1
        return port

    def _record(self, log: List[Record], **fields: Any) -> None:
        fields["t"] = self.now
        log.append(Record(fields))

    def _drop(self, reason: str, data: Any = None) -> None:
        self._record(self.drops, reason=reason, payload=None if data is None else to_text(data))

    def _ep_address(self, ep: _Endpoint) -> str:
        if ep.address is None:
            return str(self.shim["ip"] or "")
        return ep.address

    def _status_event(self, binding: int, port: int, status: str) -> None:
        self.schedule(self.connect_delay_ms, functools.partial(
            self.call, "OnConnectionStatusChanged", binding, port, status), "connection status")

    def _net_hook(self, op: str, *args: Any) -> Any:
        self._record(self.net_events, op=op, args=[lua_to_py(a) for a in args])
        handler = getattr(self, "_net_" + str(op), None)
        if handler is None:
            return None
        return handler(*args)

    def _net_SendToNetwork(self, binding, port, data):
        ep = self._endpoints.get(binding)
        if ep is None:
            self._drop("SendToNetwork: binding %s has no connection" % binding, data)
            return None
        address = self._ep_address(ep)
        self._record(self.tx_log, via="SendToNetwork", binding=binding, port=port,
                     dst=address, src_port=ep.local_port, payload=to_text(data))
        if ep.dynamic and not ep.connected:
            self._drop("SendToNetwork: binding %s not connected (NetConnect not called)" % binding, data)
            return None
        self._last_src_port = ep.local_port
        self._to_device(address, port, data, ep.local_port)
        return None

    def _net_CreateNetworkConnection(self, binding, address, conn_type=None):
        self._endpoints[binding] = _Endpoint(binding, str(address or ""), str(conn_type or "TCP").upper(),
                                             None, self._ephemeral(), dynamic=True)
        return None

    def _net_NetPortOptions(self, binding, port, conn_type, options):
        ep = self._endpoints.get(binding)
        if ep is None:
            self._drop("NetPortOptions: binding %s does not exist" % binding)
            return None
        opts = lua_to_py(options) or {}
        ep.options = opts if isinstance(opts, dict) else {}
        ep.port = int(port)
        if ep.options.get("MIRROR_UDP_PORT") in (True, "true", "True", 1):
            ep.local_port = int(port)
        return None

    def _net_NetConnect(self, binding, port, conn_type=None, suppress=None):
        ep = self._endpoints.get(binding)
        if ep is None:
            self._drop("NetConnect: binding %s does not exist" % binding)
            return None
        ep.connected = True
        ep.port = int(port)
        if self._ep_address(ep):
            self._status_event(binding, int(port), "ONLINE")
        return None

    def _net_NetDisconnect(self, binding, port):
        ep = self._endpoints.get(binding)
        if ep is None:
            return None
        was = ep.connected or not ep.dynamic
        ep.connected = False
        if was:
            self._status_event(binding, int(port), "OFFLINE")
        return None

    def _net_CreateServer(self, port, delimiter=None, use_udp=None, identifier=None):
        port = int(port or 0) or self._ephemeral()
        if port in self._servers:
            return False, "Address already in use"
        handle = self._next_handle
        self._next_handle += 1
        self._servers[port] = _Server(port, identifier, bool(use_udp), handle, delimiter)
        self.schedule(self.connect_delay_ms, functools.partial(
            self.call, "OnServerStatusChanged", port, "ONLINE", identifier), "server status")
        return True

    def _net_DestroyServer(self, port):
        server = self._servers.pop(int(port), None)
        if server is not None:
            self.schedule(self.connect_delay_ms, functools.partial(
                self.call, "OnServerStatusChanged", server.port, "OFFLINE", server.identifier),
                "server status")
        return None

    def _net_ServerSend(self, handle_or_port, data, address=None):
        if address is None:
            self._drop("ServerSend without an address (TCP form) cannot reach a UDP peer", data)
            return None
        server = self._servers.get(int(handle_or_port))
        if server is None:
            udp = [s for s in self._servers.values() if s.udp]
            server = udp[0] if udp else None
        if server is None:
            self._drop("ServerSend: no server socket", data)
            return None
        self._record(self.tx_log, via="ServerSend", binding=None, port=int(handle_or_port),
                     dst=str(address), src_port=server.port, payload=to_text(data))
        self._last_src_port = server.port
        self._to_device(str(address), int(handle_or_port), data, server.port)
        return None

    def _to_device(self, address: str, port: int, data: Any, src_port: int) -> None:
        sim = self.sim
        if sim is None or not address or address != sim.ip or int(port) != sim.port:
            self._drop("no H2 at %s:%s" % (address or "(no address)", port), data)
            return
        replies = sim.handle(to_bytes(data), self.now, src=(self.controller_ip, src_port))
        dst_port = src_port if sim.reply_to_source else sim.reply_port
        for delay, payload in replies:
            self.schedule(delay, functools.partial(self._deliver, dst_port, payload, sim.ip, sim.port),
                          "H2 reply")

    def _deliver(self, local_port: int, data: bytes, from_ip: str, from_port: int) -> None:
        """Hand a datagram that arrived on controller ``local_port`` to the driver."""
        for server in self._servers.values():
            if server.udp and server.port == local_port:
                self._record(self.rx_log, via="OnServerDataIn", port=local_port, src=from_ip,
                             payload=to_text(data))
                self.call("OnServerDataIn", server.handle, data, from_ip, from_port, server.identifier)
                return
        for ep in self._endpoints.values():
            if ep.local_port == local_port and (ep.connected or not ep.dynamic):
                self._record(self.rx_log, via="ReceivedFromNetwork", binding=ep.binding,
                             port=local_port, src=from_ip, payload=to_text(data))
                self.call("ReceivedFromNetwork", ep.binding, ep.port or 6000, data,
                          from_ip if self.include_from else None)
                return
        self._drop("no socket on controller port %s" % local_port, data)

    def inject(self, data: Any, from_ip: Optional[str] = None, from_port: int = 6000,
               binding: Optional[int] = None, delay_ms: Optional[float] = None) -> None:
        """Deliver an unsolicited datagram (e.g. from a foreign IP) to the driver's
        socket: ``binding`` if given, else the socket it last sent from (6001 at first)."""
        if binding is not None:
            local_port = self._endpoints[binding].local_port
        else:
            local_port = self._last_src_port or self._endpoints[6001].local_port
        payload = data if isinstance(data, bytes) else to_bytes(data)
        sender = from_ip or (self.sim.ip if self.sim is not None else "192.168.1.50")
        if delay_ms is None:
            self._deliver(local_port, payload, sender, from_port)
        else:
            self.schedule(delay_ms, functools.partial(self._deliver, local_port, payload, sender, from_port),
                          "injected datagram")

    def endpoint(self, binding: int) -> Optional[Record]:
        """Controller-side view of a network binding (address, ports, connected, options)."""
        ep = self._endpoints.get(binding)
        if ep is None:
            return None
        return Record(binding=ep.binding, address=self._ep_address(ep), kind=ep.kind, port=ep.port,
                      local_port=ep.local_port, dynamic=ep.dynamic, connected=ep.connected,
                      options=dict(ep.options))

    def servers(self) -> List[Record]:
        return [Record(port=s.port, identifier=s.identifier, udp=s.udp, handle=s.handle)
                for s in self._servers.values()]


# --------------------------------------------------------------------------- #
# Lib mode and driver mode
# --------------------------------------------------------------------------- #

class LibEnv(ShimHost):
    """Shim, clock, persist and network WITHOUT driver.lua (for lib/*.lua tests).

    ``execute``/``eval``/``globals`` are the LuaRuntime's, so this object can be used
    wherever a runtime is expected: ``env.eval("require('lib.util')")``.
    """

    def execute(self, code: str) -> Any:
        return self.lua.execute(code)

    def eval(self, expr: str) -> Any:
        return self.lua.eval(expr)


class Env(ShimHost):
    """The driver running on a simulated controller, wired to an H2 simulator.

    Construction loads the shim and ``src/driver.lua`` and runs OnDriverInit (under
    the init guard) and OnDriverLateInit with ``init_type`` (pass ``start=False`` to
    do that later with :meth:`start`).
    """

    check_names = True

    def __init__(self, runtime: str = "lua51", sim: Any = _DEFAULT, ip: str = "192.168.1.50", *,
                 start: bool = True, init_type: str = "DIT_ADDING",
                 driver_path: Optional[Path] = None, **kwargs: Any) -> None:
        self._init_kwargs = dict(kwargs)
        super().__init__(runtime, sim, ip, **kwargs)
        self.driver_path = Path(driver_path) if driver_path else DRIVER_LUA
        self.init_type = init_type
        self.started = False
        if start:
            self.start(init_type)

    @classmethod
    def lib(cls, runtime: str = "lua51", **kwargs: Any) -> LibEnv:
        """A :class:`LibEnv`: the shim without the driver, for lib module tests."""
        return LibEnv(runtime, **kwargs)

    def start(self, init_type: Optional[str] = None) -> None:
        """Load driver.lua (under the init guard) and run OnDriverInit + OnDriverLateInit."""
        if self.started:
            raise RuntimeError("driver already started")
        init_type = init_type or self.init_type
        if not self.driver_path.exists():
            raise FileNotFoundError("%s not found (use Env.lib() to test lib modules on their own)"
                                    % self.driver_path)
        self.shim.loadDriver(str(self.driver_path))
        self.shim.runInit(init_type)
        self.started = True
        if self.static_online and self.ip:
            ep = self._endpoints[6001]
            ep.connected = True
            self._status_event(6001, 6000, "ONLINE")

    # -- Director -> driver ------------------------------------------------- #

    def proxy(self, cmd: str, params: Optional[Dict[str, Any]] = None, binding: int = 5001) -> Any:
        """ReceivedFromProxy(binding, cmd, params) - what the TV proxy sends."""
        return self.call("ReceivedFromProxy", binding, cmd, self.params(params))

    def execute(self, cmd: str, params: Optional[Dict[str, Any]] = None) -> Any:
        """ExecuteCommand(cmd, params) - programming commands."""
        return self.call("ExecuteCommand", cmd, self.params(params))

    def action(self, name: str, params: Optional[Dict[str, Any]] = None, **more: Any) -> Any:
        """ExecuteCommand("LUA_ACTION", {ACTION = name, ...}) - Composer Actions tab."""
        tparams = {"ACTION": name}
        tparams.update(params or {})
        tparams.update(more)
        return self.call("ExecuteCommand", "LUA_ACTION", self.params(tparams))

    def set_property(self, name: str, value: Any, *, validate: bool = True,
                     callback: bool = True) -> None:
        """Change a property as the dealer would in Composer, then OnPropertyChanged(name)."""
        value = str(value)
        if validate:
            self._validate_property(name, value)
        self.shim.setProperty(name, value)
        if callback:
            self.call("OnPropertyChanged", name)

    def _validate_property(self, name: str, value: str) -> None:
        if self.xml is None:
            return
        spec = self.xml["properties"].get(name)
        if spec is None:
            raise ValueError("unknown property %r (not in driver.xml)" % name)
        if spec["readonly"] or spec["type"] == "LABEL":
            raise ValueError("property %r is read-only in Composer" % name)
        if spec["type"] == "LIST" and value not in spec["items"]:
            raise ValueError("%r is not an item of LIST property %r: %s" % (value, name, spec["items"]))
        if spec["type"] == "RANGED_INTEGER":
            try:
                number = int(value)
            except ValueError:
                raise ValueError("%r is not an integer (property %r)" % (value, name))
            lo, hi = spec["min"], spec["max"]
            if (lo is not None and number < int(lo)) or (hi is not None and number > int(hi)):
                raise ValueError("%d outside %s..%s (property %r)" % (number, lo, hi, name))
        if spec["type"] == "DYNAMIC_LIST":
            items = self.prop_list(name)
            if items is not None and value not in items:
                raise ValueError("%r is not in the current list of %r: %s" % (value, name, items))

    def param_list(self, command: str, param: str) -> List[Any]:
        """GetCommandParamList(command, param) as a Python list."""
        result = self.call("GetCommandParamList", command, param)
        value = lua_to_py(result, empty=list)
        return value if isinstance(value, list) else ([] if value is None else [value])

    def destroy(self) -> None:
        """OnDriverDestroyed()."""
        self.call("OnDriverDestroyed")

    def set_ip(self, ip: str) -> None:
        """Change the 6001 binding address (Composer Network tab) and notify the driver."""
        self.ip = ip or ""
        self.shim["ip"] = self.ip
        self.call("OnNetworkBindingChanged", 6001, bool(self.ip))

    def restart(self, init_type: str = "DIT_STARTUP", gap_ms: float = 0, destroy: bool = True,
                **overrides: Any) -> "Env":
        """Simulate a Director restart (or a driver update with ``"DIT_UPDATING"``).

        Returns a NEW Env sharing this one's simulator, persist store, property values,
        bound sources and IP, with the clock moved on by ``gap_ms``. This Env's timers
        die with it (``destroy`` first calls OnDriverDestroyed).
        """
        if destroy:
            self.destroy()
        kwargs = dict(self._init_kwargs)
        kwargs.update(properties=self.props(), persist=self.persisted(), bound=dict(self._sources),
                      now=self.now + gap_ms)
        kwargs.update(overrides)
        sim = kwargs.pop("sim", self.sim)
        ip = kwargs.pop("ip", self.ip)
        return Env(self.runtime, sim, ip, init_type=init_type, driver_path=self.driver_path, **kwargs)


def lib_runtime(runtime: str = "lua51", **kwargs: Any):
    """A bare LuaRuntime with the shim loaded (C4, timers, persist, JSON, network).

    Prefer :meth:`Env.lib` when you also want the read-back helpers; the returned
    runtime keeps working either way (``C4SHIM.advance(ms)`` drives the clock).
    """
    return LibEnv(runtime, **kwargs).lua


# --------------------------------------------------------------------------- #
# Per-runtime test parametrisation
# --------------------------------------------------------------------------- #

class RuntimeTestCase(unittest.TestCase):
    """Base class whose tests run once per runtime in ``RUNTIMES``.

    Defining ``class TestFoo(RuntimeTestCase)`` keeps ``TestFoo`` for the first
    runtime and adds ``TestFoo_<runtime>`` to the same module for each other one.
    ``self.runtime`` names the runtime of the running test.
    """

    runtime = RUNTIMES[0]

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        if cls.__dict__.get("_runtime_generated"):
            return
        cls.runtime = RUNTIMES[0]
        module = sys.modules.get(cls.__module__)
        if module is None:
            return
        for rt in RUNTIMES[1:]:
            name = "%s_%s" % (cls.__name__, rt)
            sub = type(cls)(name, (cls,), {"runtime": rt, "_runtime_generated": True,
                                           "__module__": cls.__module__, "__qualname__": name,
                                           "__doc__": cls.__doc__})
            setattr(module, name, sub)

    def __str__(self) -> str:
        return "%s [%s]" % (super().__str__(), self.runtime)

    def make_env(self, **kwargs: Any) -> Env:
        """An :class:`Env` (driver loaded) on this test's runtime."""
        return Env(self.runtime, **kwargs)

    def lib_env(self, **kwargs: Any) -> LibEnv:
        """A :class:`LibEnv` (no driver) on this test's runtime."""
        return Env.lib(self.runtime, **kwargs)

    def new_runtime(self):
        """A bare runtime (package.path + JSON hooks, no shim) on this test's runtime."""
        return new_runtime(self.runtime)


__all__ = [
    "Env", "LibEnv", "ShimHost", "H2Sim", "RuntimeTestCase", "RUNTIMES", "Record",
    "lib_runtime", "parse_driver_xml", "DRIVER_ROOT", "SRC_DIR", "DRIVER_LUA", "DRIVER_XML",
    "TOOLS_DIR", "SHIM_PATH", "lua_to_py", "py_to_lua", "new_runtime",
]
