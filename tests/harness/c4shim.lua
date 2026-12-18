-- c4shim.lua
-- A fake Control4 DriverWorks environment for hardware-free tests.
--
-- Defines the globals a driver sees on a controller (C4, Properties, Variables)
-- and an inspectable C4SHIM table holding every record, the simulated clock,
-- the persist store and the knobs the Python host (tests/harness/env.py) uses.
-- Runs on Lua 5.1 and LuaJIT 2.1: no goto, no integer division, no bit ops.
--
-- The host creates PYHOST (JSON hooks, see tests/harness/lua.py) and sets
-- C4SHIM.netHook to route network calls to the H2 simulator.

local unpack = unpack or table.unpack

-- The Python host's hooks (looked up at call time so a host may install them late).
local function HOST()
  return rawget(_G, "PYHOST") or {}
end

---------------------------------------------------------------------------
-- State and knobs
---------------------------------------------------------------------------

C4SHIM = {
  now = 1800000000000,        -- simulated ms since the epoch (2027-01-15 08:00:00 UTC)
  inInit = false,             -- true while OnDriverInit runs (see the init guard)
  ip = "",                    -- address of network binding 6001 (Composer Network tab)
  controllerIp = "192.168.1.10",
  deviceId = 100,             -- this protocol driver
  proxyId = 101,              -- the TV proxy bound on 5001
  roomId = 200,
  bound = {},                 -- [inputBindingId] = source device id (GetBoundProviderDevice)
  deviceNames = { [100] = "NovaStar H2 Video Wall", [101] = "NovaStar H2", [200] = "Media Room" },
  bindingAddress = {},        -- dynamic connections: [binding] = address
  driverConfig = { version = "1" },
  versionInfo = { version = "4.2.1.0", buildtype = "Release", builddate = "Sep 15 2026", buildtime = "12:00:00" },
  knownProperties = nil,      -- {name = true}: set by the host from driver.xml; unknown names are violations
  knownEvents = nil,          -- {name = true}: same for FireEvent
  strict = true,              -- violations raise a Lua error (they are always recorded)
  raiseErrors = true,         -- errors in entry points / timer callbacks propagate to the host
  jsonErrors = "raise",       -- C4:JsonDecode on bad JSON: "raise" an error or return "nil", err
  echo = false,               -- also print() to stdout
  recordCalls = true,         -- keep C4SHIM.calls (every C4 call except GetTime)
  maxFiresPerAdvance = 500000,
  netHook = nil,              -- function(op, ...) set by the host
  persist = {},
  JSON_NULL = HOST().null,   -- what C4:JsonDecode(s, true) returns for JSON null
}

local S = C4SHIM
local INIT_ALLOWED = { AddVariable = true, ErrorLog = true, DebugLog = true }

-- Record lists. reset() clears these but keeps state (timers, persist, variables).
local RECORD_LISTS = {
  "calls", "toProxy", "toDevice", "propUpdates", "propLists", "propAttribs", "events",
  "varSets", "bindingStatus", "errorLog", "debugLog", "prints", "violations",
  "luaErrors", "missingEntries", "netCalls",
}

function S.reset()
  for _, name in ipairs(RECORD_LISTS) do S[name] = {} end
  S.missingApis = {}
end
S.reset()

S.variableDefs = {}           -- AddVariable calls in order
S.variableTypes = {}          -- [name] = type
S.propListCurrent = {}        -- [name] = latest UpdatePropertyList list string
S.propHidden = {}             -- [name] = true when hidden (SetPropertyAttribs 1)
S.bindingStatusNow = {}       -- [binding] = latest SetBindingStatus value

Properties = Properties or {}
Variables = Variables or {}

---------------------------------------------------------------------------
-- Helpers
---------------------------------------------------------------------------

local function push(list, v) list[#list + 1] = v end

local function shallowCopy(t)
  if type(t) ~= "table" then return t end
  local out = {}
  for k, v in pairs(t) do out[k] = v end
  return out
end

local function traceback(msg)
  msg = tostring(msg)
  if string.find(msg, "stack traceback:", 1, true) then return msg end
  return debug.traceback(msg, 2)
end

-- Record a contract violation; raise it too when strict.
local function violation(msg)
  push(S.violations, msg)
  if S.strict then error("c4shim violation: " .. msg, 0) end
end
S.violation = violation

local function checkPropertyName(api, name)
  if type(name) ~= "string" then
    violation(api .. ": property name must be a string, got " .. type(name))
  elseif S.knownProperties and not S.knownProperties[name] then
    violation(api .. ": unknown property '" .. name .. "'")
  end
end

local function splitList(s)
  local items = {}
  if s == "" then return items end
  local start = 1
  while true do
    local i = string.find(s, ",", start, true)
    if not i then
      push(items, string.sub(s, start))
      break
    end
    push(items, string.sub(s, start, i - 1))
    start = i + 1
  end
  return items
end
S.splitList = splitList

-- Deep copy for the persist store; rejects what C4:PersistSetValue rejects.
local function persistCopy(v, seen, path)
  local tv = type(v)
  if tv == "string" or tv == "number" or tv == "boolean" or tv == "nil" then return v end
  if tv ~= "table" then
    error("PersistSetValue: unsupported " .. tv .. " at " .. path, 0)
  end
  if seen[v] then error("PersistSetValue: cyclic table at " .. path, 0) end
  seen[v] = true
  local out = {}
  for k, x in pairs(v) do
    local tk = type(k)
    if tk ~= "string" and tk ~= "number" and tk ~= "boolean" then
      error("PersistSetValue: unsupported key type " .. tk .. " at " .. path, 0)
    end
    out[k] = persistCopy(x, seen, path .. "." .. tostring(k))
  end
  seen[v] = nil
  return out
end

---------------------------------------------------------------------------
-- Simulated clock and timers
---------------------------------------------------------------------------

local queue = {}   -- driver timers and host events: {seq, due, interval, fn, repeating, internal, active}
local seq = 0
local dead = 0     -- inactive entries still in the queue (compacted when they pile up)

local Timer = {}
Timer.__index = Timer
function Timer:Cancel()
  if self.active then
    self.active = false
    dead = dead + 1
  end
  return nil
end

local function addEntry(e)
  seq = seq + 1
  e.seq = seq
  e.active = true
  push(queue, e)
  return e
end

local function nextDue(limit)
  local best
  for i = 1, #queue do
    local e = queue[i]
    if e.active and e.due <= limit then
      if best == nil or e.due < best.due or (e.due == best.due and e.seq < best.seq) then
        best = e
      end
    end
  end
  return best
end

local function compact()
  local live = {}
  for i = 1, #queue do
    if queue[i].active then push(live, queue[i]) end
  end
  queue = live
  dead = 0
end

local function runProtected(label, fn, ...)
  local n, args = select("#", ...), { ... }
  local ok, err = xpcall(function() return fn(unpack(args, 1, n)) end, traceback)
  if not ok then
    push(S.luaErrors, label .. ": " .. tostring(err))
    if S.raiseErrors then error(err, 0) end
  end
end

-- Host-side event on the simulated clock (network deliveries, connection events).
-- Not a driver timer: it is not counted by activeTimers().
function S.schedule(ms, fn, label)
  return addEntry({ due = S.now + (tonumber(ms) or 0), fn = fn, internal = true,
                    label = label or "host event" })
end

-- Advance the clock by ms, firing every due timer in time order (creation order
-- breaks ties), including timers created or re-armed by callbacks on the way.
function S.advance(ms)
  local target = S.now + (tonumber(ms) or 0)
  local fired = 0
  while true do
    local e = nextDue(target)
    if not e then break end
    fired = fired + 1
    if fired > S.maxFiresPerAdvance then
      error("c4shim: more than " .. S.maxFiresPerAdvance .. " timer fires in one advance (timer storm?)", 0)
    end
    if e.due > S.now then S.now = e.due end
    if e.repeating then
      e.due = e.due + e.interval
    else
      e.active = false
      dead = dead + 1
    end
    if dead > 64 and dead * 2 > #queue then compact() end
    if e.internal then
      -- Host events call entry points through S.dispatch, which already records
      -- driver errors; anything else is a host bug and should just propagate.
      e.fn()
    elseif e.repeating then
      runProtected("timer callback", e.fn, e, 0)
    else
      runProtected("timer callback", e.fn, e)
    end
  end
  S.now = target
  compact()
end

-- Number of live driver timers (host events excluded).
function S.activeTimers()
  local n = 0
  for i = 1, #queue do
    if queue[i].active and not queue[i].internal then n = n + 1 end
  end
  return n
end

-- Live driver timers as {due, interval, repeating}, soonest first.
function S.timerList()
  local out = {}
  for i = 1, #queue do
    local e = queue[i]
    if e.active and not e.internal then
      push(out, { due = e.due, interval = e.interval, repeating = e.repeating and true or false, seq = e.seq })
    end
  end
  table.sort(out, function(a, b) return a.due < b.due or (a.due == b.due and a.seq < b.seq) end)
  return out
end

---------------------------------------------------------------------------
-- Entry-point dispatch (how Director calls into the driver)
---------------------------------------------------------------------------

-- Call global entry point `name` like Director does. Missing entry points are
-- recorded and skipped; errors are recorded and re-raised when raiseErrors.
function S.dispatch(name, ...)
  local fn = rawget(_G, name)
  if type(fn) ~= "function" then
    push(S.missingEntries, name)
    return nil
  end
  local n, args = select("#", ...), { ... }
  local res = { xpcall(function() return fn(unpack(args, 1, n)) end, traceback) }
  if not res[1] then
    push(S.luaErrors, name .. ": " .. tostring(res[2]))
    if S.raiseErrors then error(res[2], 0) end
    return nil
  end
  return unpack(res, 2, table.maxn(res))
end

-- OnDriverInit under the init guard, then OnDriverLateInit.
function S.runInit(driverInitType)
  S.inInit, S.initPhase = true, "OnDriverInit"
  local ok, err = pcall(S.dispatch, "OnDriverInit", driverInitType)
  S.inInit, S.initPhase = false, nil
  if not ok then error(err, 0) end
  S.dispatch("OnDriverLateInit", driverInitType)
end

-- Load the driver file the way Director does: top-level code runs before
-- OnDriverInit, so the same init guard applies to it.
function S.loadDriver(path)
  S.inInit, S.initPhase = true, "driver load (top-level code)"
  local ok, err = pcall(dofile, path)
  S.inInit, S.initPhase = false, nil
  if not ok then error(err, 0) end
end

-- Set a property value the way Composer stores it (no callback).
function S.setProperty(name, value)
  Properties[name] = value
end

---------------------------------------------------------------------------
-- The C4 object
---------------------------------------------------------------------------

C4 = {}

-- Unknown APIs read as nil (so `if C4.Foo then` works) but are noted, and calling
-- one fails with "attempt to call method 'Foo' (a nil value)".
setmetatable(C4, {
  __index = function(_, k)
    S.missingApis[k] = true
    return nil
  end,
})

local function def(name, impl)
  rawset(C4, name, function(self, ...)
    if self ~= C4 then
      local msg = "C4." .. name .. " called without ':' (use C4:" .. name .. "(...))"
      push(S.violations, msg)
      error("c4shim violation: " .. msg, 2)
    end
    if S.inInit and not INIT_ALLOWED[name] then
      local msg = "C4:" .. name .. "() called during " .. (S.initPhase or "OnDriverInit")
        .. " (only AddVariable/ErrorLog/DebugLog are allowed)"
      push(S.violations, msg)
      error("c4shim violation: " .. msg, 2)
    end
    if S.recordCalls and name ~= "GetTime" then
      push(S.calls, { t = S.now, name = name, args = { ... } })
    end
    return impl(...)
  end)
end

-- Time ------------------------------------------------------------------

local TIME_UNITS = { ms = 1, us = 0.001, ns = 0.000001, s = 1000, min = 60000, h = 3600000,
                     d = 86400000, w = 604800000, y = 31536000000, dec = 315360000000 }

def("GetTime", function(units, fractional)
  local div = TIME_UNITS[units or "ms"] or 1
  local v = S.now / div
  if not fractional then v = math.floor(v) end
  return v
end)

def("SetTimer", function(ms, fn, rep)
  if type(ms) ~= "number" or ms <= 0 then
    violation("SetTimer: delay must be a number > 0, got " .. tostring(ms))
    ms = 1
  end
  if type(fn) ~= "function" then
    violation("SetTimer: callback must be a function, got " .. type(fn))
    fn = function() end
  end
  local e = addEntry({ due = S.now + ms, interval = ms, fn = fn, repeating = rep and true or false })
  return setmetatable(e, Timer)
end)

-- Properties ------------------------------------------------------------

def("UpdateProperty", function(name, value)
  checkPropertyName("UpdateProperty", name)
  local tv = type(value)
  if tv ~= "string" and tv ~= "number" then
    violation("UpdateProperty('" .. tostring(name) .. "'): value must be a string, got " .. tv)
  end
  value = tostring(value)
  push(S.propUpdates, { t = S.now, name = name, value = value })
  Properties[name] = value
end)

def("UpdatePropertyList", function(name, list, current)
  checkPropertyName("UpdatePropertyList", name)
  if type(list) ~= "string" then
    violation("UpdatePropertyList('" .. tostring(name) .. "'): list must be a comma-delimited string")
    list = tostring(list)
  end
  if current ~= nil then
    local found = false
    for _, item in ipairs(splitList(list)) do
      if item == current then found = true break end
    end
    if not found then
      violation("UpdatePropertyList('" .. tostring(name) .. "'): current value '" .. tostring(current)
        .. "' is not in the list")
    end
  end
  push(S.propLists, { t = S.now, name = name, list = list, current = current })
  S.propListCurrent[name] = list
  if current ~= nil then Properties[name] = tostring(current) end
end)

def("SetPropertyAttribs", function(name, flag)
  checkPropertyName("SetPropertyAttribs", name)
  if flag ~= 0 and flag ~= 1 then
    violation("SetPropertyAttribs('" .. tostring(name) .. "'): flag must be 0 (show) or 1 (hide)")
  end
  push(S.propAttribs, { t = S.now, name = name, value = flag })
  S.propHidden[name] = (flag == 1)
end)

-- Variables -------------------------------------------------------------

local VAR_TYPES = { BOOL = true, INT = true, STRING = true, FLOAT = true, NUMBER = true,
                    DEVICE = true, ROOM = true, MEDIA = true, STATE = true, TIME = true,
                    ULONG = true, XML = true, LEVEL = true, LIST = true }
local nextVarId = 1001

local function checkVarValue(api, name, vtype, value)
  if type(value) ~= "string" then
    violation(api .. "('" .. tostring(name) .. "'): value must be a string, got " .. type(value))
    return
  end
  if vtype == "BOOL" and value ~= "0" and value ~= "1" then
    violation(api .. "('" .. tostring(name) .. "'): BOOL value must be \"0\" or \"1\", got '" .. value .. "'")
  elseif vtype == "INT" and not string.match(value, "^%-?%d+$") then
    violation(api .. "('" .. tostring(name) .. "'): INT value must be an integer string, got '" .. value .. "'")
  end
end

def("AddVariable", function(name, value, vtype, readOnly, hidden)
  if type(name) ~= "string" and type(name) ~= "number" then
    violation("AddVariable: identifier must be a string or number")
  end
  if not VAR_TYPES[vtype] then
    violation("AddVariable('" .. tostring(name) .. "'): unknown type " .. tostring(vtype))
  end
  if S.variableTypes[name] then return false end
  checkVarValue("AddVariable", name, vtype, value)
  local id
  if type(name) == "number" then
    id = name
  else
    id = nextVarId
    nextVarId = nextVarId + 1
  end
  push(S.variableDefs, { name = name, value = value, type = vtype, readOnly = readOnly and true or false,
                         hidden = hidden and true or false, id = id })
  S.variableTypes[name] = vtype
  Variables[name] = tostring(value)
  return true, id
end)

def("SetVariable", function(name, value)
  local vtype = S.variableTypes[name]
  if not vtype then
    violation("SetVariable: unknown variable '" .. tostring(name) .. "' (not added with AddVariable)")
  end
  checkVarValue("SetVariable", name, vtype, value)
  value = tostring(value)
  push(S.varSets, { t = S.now, name = name, value = value })
  Variables[name] = value
end)

def("DeleteVariable", function(name)
  S.variableTypes[name] = nil
  Variables[name] = nil
end)

-- Events, proxy, devices ------------------------------------------------

def("FireEvent", function(name)
  if type(name) ~= "string" then
    violation("FireEvent: event name must be a string")
  elseif S.knownEvents and not S.knownEvents[name] then
    violation("FireEvent: unknown event '" .. name .. "'")
  end
  push(S.events, { t = S.now, name = name })
end)

def("SendToProxy", function(binding, cmd, params, msgType, allowEmpty)
  if type(binding) ~= "number" then violation("SendToProxy: binding must be a number") end
  if type(cmd) ~= "string" then violation("SendToProxy: command must be a string") end
  -- Without an explicit type, bindings >= 1000 send a NOTIFY (per the API docs).
  local kind = msgType
  if kind == nil then kind = ((tonumber(binding) or 0) >= 1000) and "NOTIFY" or "COMMAND" end
  push(S.toProxy, { t = S.now, binding = binding, cmd = cmd,
                    params = shallowCopy(params or {}), type = kind })
end)

def("SendToDevice", function(device, cmd, params)
  push(S.toDevice, { t = S.now, device = device, cmd = cmd, params = shallowCopy(params or {}) })
end)

def("GetDeviceID", function() return S.deviceId end)
def("GetProxyDevices", function() return S.proxyId end)

def("GetBoundConsumerDevices", function(device, binding)
  if (device == 0 or device == S.deviceId) and binding == 5001 then
    return { [S.proxyId] = S.deviceNames[S.proxyId] }
  end
  return nil
end)

def("GetBoundProviderDevice", function(device, binding)
  if device == S.proxyId or device == 0 then return S.bound[binding] end
  return nil
end)

def("GetDeviceDisplayName", function(device)
  return S.deviceNames[device or S.deviceId] or ""
end)

def("RoomGetId", function() return S.roomId end)

def("GetVersionInfo", function() return shallowCopy(S.versionInfo) end)

def("GetDriverConfigInfo", function(tag) return S.driverConfig[tag] or "" end)

def("AllowExecute", function() end)
def("InvalidateState", function() end)
def("GetMyNetworkAddress", function() return S.controllerIp end)
def("GetControllerNetworkAddress", function() return S.controllerIp end)

-- Logging ----------------------------------------------------------------

def("ErrorLog", function(msg) push(S.errorLog, tostring(msg)) end)
def("DebugLog", function(msg) push(S.debugLog, tostring(msg)) end)

-- JSON (delegated to the Python host) -------------------------------------

def("JsonDecode", function(text, decodeNull)
  local decode = HOST().jsonDecode
  if not decode then error("c4shim: no JSON hook installed (PYHOST.jsonDecode)", 0) end
  if type(text) ~= "string" then
    if S.jsonErrors == "nil" then return nil, "JsonDecode expects a string" end
    error("C4:JsonDecode: expects a string, got " .. type(text), 0)
  end
  local ok, value = decode(text, decodeNull and true or false)
  if not ok then
    if S.jsonErrors == "nil" then return nil, value end
    error("C4:JsonDecode: " .. tostring(value), 0)
  end
  return value
end)

def("JsonEncode", function(value, formatted)
  local encode = HOST().jsonEncode
  if not encode then error("c4shim: no JSON hook installed (PYHOST.jsonEncode)", 0) end
  local ok, text = encode(value, formatted and true or false)
  if not ok then return nil, text end
  return text
end)

-- Plain decoder for injecting into pure modules (h2proto's P.decode(arr, jsonDecode)):
-- same semantics as C4:JsonDecode (raises on bad JSON) without being a recorded C4 call.
function S.jsonDecode(text)
  local decode = HOST().jsonDecode
  local ok, value = decode(text, false)
  if not ok then error("JsonDecode: " .. tostring(value), 0) end
  return value
end

-- Persistence -------------------------------------------------------------

def("PersistSetValue", function(key, value, encrypted)
  if type(key) ~= "string" then violation("PersistSetValue: key must be a string") end
  if value == nil then return end  -- an empty value does not remove anything
  S.persist[key] = persistCopy(value, {}, tostring(key))
end)

def("PersistGetValue", function(key, encrypted)
  local v = S.persist[key]
  if type(v) == "table" then return persistCopy(v, {}, tostring(key)) end
  return v
end)

def("PersistDeleteValue", function(key) S.persist[key] = nil end)
def("PersistDeleteAll", function() S.persist = {} end)

-- Network (routed to the host's netHook) ---------------------------------

local function net(op, ...)
  push(S.netCalls, { t = S.now, op = op })
  local hook = S.netHook
  if hook then return hook(op, ...) end
  return nil
end

def("GetBindingAddress", function(binding)
  if binding == 6001 then return S.ip end
  return S.bindingAddress[binding] or ""
end)

def("SetBindingStatus", function(binding, status)
  push(S.bindingStatus, { t = S.now, binding = binding, status = status })
  S.bindingStatusNow[binding] = status
end)

def("SendToNetwork", function(binding, port, data)
  if type(data) ~= "string" then violation("SendToNetwork: data must be a string") end
  return net("SendToNetwork", binding, port, data)
end)

def("CreateNetworkConnection", function(binding, address, connType)
  S.bindingAddress[binding] = address
  return net("CreateNetworkConnection", binding, address, connType)
end)

def("NetPortOptions", function(binding, port, connType, options)
  return net("NetPortOptions", binding, port, connType, options)
end)

def("NetConnect", function(binding, port, connType, suppress)
  return net("NetConnect", binding, port, connType, suppress)
end)

def("NetDisconnect", function(binding, port)
  return net("NetDisconnect", binding, port)
end)

def("CreateServer", function(port, delimiter, useUdp, identifier)
  local hook = S.netHook
  push(S.netCalls, { t = S.now, op = "CreateServer" })
  if hook then return hook("CreateServer", port, delimiter, useUdp, identifier) end
  return true
end)

def("DestroyServer", function(port)
  return net("DestroyServer", port)
end)

def("ServerSend", function(handleOrPort, data, address)
  if type(data) ~= "string" then violation("ServerSend: data must be a string") end
  return net("ServerSend", handleOrPort, data, address)
end)

def("ServerCloseClient", function(handle)
  return net("ServerCloseClient", handle)
end)

---------------------------------------------------------------------------
-- Globals the controller provides: print goes to the Lua output window,
-- os.time/os.date follow the simulated clock, math.random is seeded.
---------------------------------------------------------------------------

local rawPrint = print
print = function(...)
  local n = select("#", ...)
  local parts = {}
  for i = 1, n do parts[i] = tostring((select(i, ...))) end
  local line = table.concat(parts, "\t")
  push(S.prints, line)
  if S.echo then rawPrint(line) end
end

local osTime, osDate = os.time, os.date
os.time = function(t)
  if t == nil then return math.floor(S.now / 1000) end
  return osTime(t)
end
os.date = function(fmt, t)
  if t == nil then t = math.floor(S.now / 1000) end
  return osDate(fmt or "%c", t)
end

math.randomseed(12345)

return S
