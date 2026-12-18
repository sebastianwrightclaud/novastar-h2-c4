--[[
  lib/transport.lua - UDP transport to the H2 (port 6000).

  Four modes, chosen by the "UDP Transport" property, so the reply path can be
  changed from Composer without a new driver build:

    "Network Binding"             static binding 6001 (IP from Composer's Network tab),
                                  ephemeral source port. Send: C4:SendToNetwork(6001, 6000, p).
                                  If no ONLINE arrives within 5 s of configure(), it calls
                                  C4:NetConnect(6001, 6000, "UDP") once.
    "Dynamic - Ephemeral Port"    dynamic binding 6100: CreateNetworkConnection +
    "Dynamic - Source Port 6000"  NetPortOptions (MIRROR_UDP_PORT false / true) + NetConnect.
                                  Send: C4:SendToNetwork(6100, 6000, p).
    "Server Socket Port 6000"     C4:CreateServer(6000, "", true, "h2"); send with the
                                  OS 4 UDP form C4:ServerSend(6000, p, ip); replies arrive in
                                  OnServerDataIn.

  T.new(C4, u, opts)
    u           util instance: u.timer(ms, fn) (tracked one-shot timer), u.log(level, fmt, ...)
    opts.onDatagram(data, fromIp)   every accepted datagram from the H2
    opts.onStatus(online)           socket-level status of the active binding/server
                                    (says nothing about whether the H2 is alive)
    opts.log(level, fmt, ...)       optional; defaults to u.log
    opts.timer(ms, fn)              optional; defaults to u.timer

  t:configure(mode, ip) -> changed   t:send(payload) -> bool   t:recycle()   t:stop()
  Inbound (called from the driver's Control4 entry points):
    t:onNetworkData(binding, port, data, from)        ReceivedFromNetwork
    t:onServerData(handle, data, address, port, id)   OnServerDataIn
    t:onConnectionStatus(binding, port, status)       OnConnectionStatusChanged
    t:onServerStatus(port, status, id)                OnServerStatusChanged
  t:counters() -> {sent, received, foreignDrops, ...}   t:describe() -> string
]]

local unpack = unpack or table.unpack

local T = {}
T.__index = T

T.MODE_BINDING = "Network Binding"
T.MODE_EPHEMERAL = "Dynamic - Ephemeral Port"
T.MODE_SOURCE_6000 = "Dynamic - Source Port 6000"
T.MODE_SERVER = "Server Socket Port 6000"
T.MODES = { T.MODE_BINDING, T.MODE_EPHEMERAL, T.MODE_SOURCE_6000, T.MODE_SERVER }

T.STATIC_BINDING = 6001     -- driver.xml "Network" connection
T.DYNAMIC_BINDING = 6100    -- runtime binding (6100+ is reserved for these)
T.H2_PORT = 6000
T.SERVER_PORT = 6000
T.SERVER_ID = "h2"
T.FALLBACK_MS = 5000        -- Network Binding: NetConnect once if no ONLINE by then
T.SERVER_RETRY_MS = 5000    -- Server Socket: retry CreateServer while the port is taken

local VALID_MODE = {}
for _, m in ipairs(T.MODES) do VALID_MODE[m] = true end

local function noop() end

local function trim(s)
  return (string.gsub(s, "^%s*(.-)%s*$", "%1"))
end

local function isDynamic(mode)
  return mode == T.MODE_EPHEMERAL or mode == T.MODE_SOURCE_6000
end

-- Only a dotted-quad IP can be compared with the sender address Control4 reports;
-- with a hostname the source filter is skipped rather than dropping every reply.
local function isIPv4(s)
  return string.match(s, "^%d+%.%d+%.%d+%.%d+$") ~= nil
end

function T.new(C4, u, opts)
  opts = opts or {}
  local self = setmetatable({}, T)
  self.C4 = C4
  self.u = u
  self._onDatagram = opts.onDatagram or noop
  self._onStatus = opts.onStatus or noop
  self._logFn = opts.log or (u and u.log) or nil
  self._timerFn = opts.timer or (u and u.timer)
    or function(ms, fn) return C4:SetTimer(ms, fn) end
  self.fallbackMs = tonumber(opts.fallbackMs) or T.FALLBACK_MS
  self.serverRetryMs = tonumber(opts.serverRetryMs) or T.SERVER_RETRY_MS

  self.mode = nil
  self.ip = ""
  self.active = false          -- a mode is configured with an IP
  self.binding = nil           -- network binding that carries replies (nil in server mode)
  self.socketOnline = false
  self.serverUp = false
  self.dynamicOpen = false
  self.filterIp = false
  self.linkStatus = {}         -- [binding] = last OnConnectionStatusChanged status
  self._fallbackTimer = nil
  self._serverRetryTimer = nil
  self._counts = { sent = 0, received = 0, foreignDrops = 0, ignored = 0, sendErrors = 0,
                   recycles = 0, fallbackConnects = 0 }
  return self
end

function T:_log(level, fmt, ...)
  local fn = self._logFn
  if fn then pcall(fn, level, fmt, ...) end
end

-- pcall-wrapped C4:<name>(...). Returns true plus the API's results, or false.
function T:_c4(name, ...)
  local C4 = self.C4
  local fn = C4 and C4[name]
  if type(fn) ~= "function" then
    self:_log("error", "transport: C4:%s is not available", name)
    return false
  end
  local res = { pcall(fn, C4, ...) }
  if not res[1] then
    self:_log("error", "transport: C4:%s failed: %s", name, tostring(res[2]))
    return false
  end
  return true, unpack(res, 2, table.maxn(res))
end

local function cancelTimer(t)
  if t then pcall(t.Cancel, t) end
end

function T:_cancelTimers()
  cancelTimer(self._fallbackTimer)
  self._fallbackTimer = nil
  cancelTimer(self._serverRetryTimer)
  self._serverRetryTimer = nil
end

---------------------------------------------------------------------------
-- Opening and closing the modes
---------------------------------------------------------------------------

function T:_armFallback()
  cancelTimer(self._fallbackTimer)
  self._fallbackTimer = self._timerFn(self.fallbackMs, function()
    self._fallbackTimer = nil
    if self.active and self.mode == T.MODE_BINDING and not self.socketOnline then
      self._counts.fallbackConnects = self._counts.fallbackConnects + 1
      self:_log("info", "transport: no ONLINE on binding %d after %d ms, calling NetConnect",
        T.STATIC_BINDING, self.fallbackMs)
      self:_c4("NetConnect", T.STATIC_BINDING, T.H2_PORT, "UDP")
    end
  end)
end

function T:_openDynamic()
  local mirror = (self.mode == T.MODE_SOURCE_6000)
  self.socketOnline = false
  self:_c4("CreateNetworkConnection", T.DYNAMIC_BINDING, self.ip, "UDP")
  self:_c4("NetPortOptions", T.DYNAMIC_BINDING, T.H2_PORT, "UDP", {
    AUTO_CONNECT = true,
    MONITOR_CONNECTION = false,
    KEEP_CONNECTION = true,
    SUPPRESS_CONNECTION_EVENTS = true,
    MIRROR_UDP_PORT = mirror,
  })
  self:_c4("NetConnect", T.DYNAMIC_BINDING, T.H2_PORT, "UDP")
  self.dynamicOpen = true
end

function T:_openServer()
  cancelTimer(self._serverRetryTimer)
  self._serverRetryTimer = nil
  local called, ok, err = self:_c4("CreateServer", T.SERVER_PORT, "", true, T.SERVER_ID)
  if called and ok ~= false then
    self.serverUp = true
    self._serverDownReported = false
    return true
  end
  self.serverUp = false
  self.socketOnline = false
  self:_log("error", "transport: CreateServer(%d) failed: %s (retrying in %d s)", T.SERVER_PORT,
    tostring(err or "error"), math.floor(self.serverRetryMs / 1000))
  if not self._serverDownReported then
    self._serverDownReported = true     -- once per outage, not on every retry
    self._onStatus(false)
  end
  self._serverRetryTimer = self._timerFn(self.serverRetryMs, function()
    self._serverRetryTimer = nil
    if self.active and self.mode == T.MODE_SERVER and not self.serverUp then
      self:_openServer()
    end
  end)
  return false
end

-- Select the mode and the H2's IP. Re-configuring with the same values is a no-op;
-- anything else tears the previous socket down first. An empty IP leaves it inactive.
function T:configure(mode, ip)
  if not VALID_MODE[mode] then
    self:_log("warn", "transport: unknown UDP Transport '%s', using %s", tostring(mode), T.MODE_BINDING)
    mode = T.MODE_BINDING
  end
  ip = trim(tostring(ip or ""))
  if self.active and mode == self.mode and ip == self.ip then return false end

  self:stop()
  self.mode, self.ip = mode, ip
  self.filterIp = isIPv4(ip)
  if ip == "" then
    self:_log("info", "transport: no IP address, transport idle")
    return true
  end
  self.active = true
  self:_log("info", "transport: %s to %s:%d", mode, ip, T.H2_PORT)

  if mode == T.MODE_BINDING then
    self.binding = T.STATIC_BINDING
    -- Director owns the static binding; it may already have reported ONLINE.
    self.socketOnline = (self.linkStatus[T.STATIC_BINDING] == "ONLINE")
    if not self.socketOnline then self:_armFallback() end
  elseif isDynamic(mode) then
    self.binding = T.DYNAMIC_BINDING
    self:_openDynamic()
  else
    self.binding = nil
    self:_openServer()
  end
  return true
end

-- Close whatever this module opened. The static binding belongs to Director and is left alone.
function T:stop()
  self:_cancelTimers()
  if self.active then
    if isDynamic(self.mode) and self.dynamicOpen then
      self:_c4("NetDisconnect", T.DYNAMIC_BINDING, T.H2_PORT)
    elseif self.mode == T.MODE_SERVER and self.serverUp then
      self:_c4("DestroyServer", T.SERVER_PORT)
    end
  end
  self.dynamicOpen = false
  self.serverUp = false
  self._serverDownReported = false
  self.active = false
  self.binding = nil
  self.socketOnline = false
end

-- Disconnect and reconnect the active socket (the receive path can die while sends
-- keep working; the driver calls this once a minute while the H2 is offline).
function T:recycle()
  if not self.active then return false end
  self._counts.recycles = self._counts.recycles + 1
  self:_log("info", "transport: recycling %s socket", self.mode)
  if self.mode == T.MODE_BINDING then
    self.socketOnline = false
    self:_c4("NetDisconnect", T.STATIC_BINDING, T.H2_PORT)
    self:_c4("NetConnect", T.STATIC_BINDING, T.H2_PORT, "UDP")
  elseif isDynamic(self.mode) then
    if self.dynamicOpen then self:_c4("NetDisconnect", T.DYNAMIC_BINDING, T.H2_PORT) end
    self:_openDynamic()
  else
    if self.serverUp then self:_c4("DestroyServer", T.SERVER_PORT) end
    self.serverUp = false
    self.socketOnline = false
    self:_openServer()
  end
  return true
end

---------------------------------------------------------------------------
-- Sending and receiving
---------------------------------------------------------------------------

function T:send(payload)
  if not self.active or type(payload) ~= "string" then return false end
  local ok
  if self.mode == T.MODE_SERVER then
    if not self.serverUp then return false end
    ok = self:_c4("ServerSend", T.SERVER_PORT, payload, self.ip)
  else
    ok = self:_c4("SendToNetwork", self.binding, T.H2_PORT, payload)
  end
  if not ok then
    self._counts.sendErrors = self._counts.sendErrors + 1
    return false
  end
  self._counts.sent = self._counts.sent + 1
  return true
end

-- True when `from` may be the H2 (unknown senders are accepted: pre-OS 4 has no `from`).
function T:_fromH2(from)
  if from == nil or from == "" or not self.filterIp then return true end
  return from == self.ip
end

-- ReceivedFromNetwork(binding, port, data, from)
function T:onNetworkData(binding, port, data, from)
  if not self.active or binding ~= self.binding then
    self._counts.ignored = self._counts.ignored + 1
    self:_log("debug", "transport: ignoring data on binding %s (active: %s)", tostring(binding),
      tostring(self.binding))
    return false
  end
  if not self:_fromH2(from) then
    self._counts.foreignDrops = self._counts.foreignDrops + 1
    self:_log("debug", "transport: dropped datagram from %s (H2 is %s)", tostring(from), self.ip)
    return false
  end
  self._counts.received = self._counts.received + 1
  self._onDatagram(data, from or self.ip)
  return true
end

-- OnServerDataIn(handle, data, address, port, identifier)
function T:onServerData(handle, data, address, port, identifier)
  if not self.active or self.mode ~= T.MODE_SERVER
      or (identifier ~= nil and identifier ~= T.SERVER_ID) then
    self._counts.ignored = self._counts.ignored + 1
    return false
  end
  if not self:_fromH2(address) then
    self._counts.foreignDrops = self._counts.foreignDrops + 1
    self:_log("debug", "transport: dropped datagram from %s:%s (H2 is %s)", tostring(address),
      tostring(port), self.ip)
    return false
  end
  self._counts.received = self._counts.received + 1
  self._onDatagram(data, address or self.ip)
  return true
end

-- OnConnectionStatusChanged(binding, port, status)
function T:onConnectionStatus(binding, port, status)
  status = string.upper(tostring(status or ""))
  self.linkStatus[binding] = status
  if not self.active or binding ~= self.binding then return end
  local online = (status == "ONLINE")
  if online then
    cancelTimer(self._fallbackTimer)
    self._fallbackTimer = nil
  end
  self.socketOnline = online
  self:_log("debug", "transport: binding %s %s", tostring(binding), status)
  self._onStatus(online)
end

-- OnServerStatusChanged(port, status, identifier)
function T:onServerStatus(port, status, identifier)
  if identifier ~= nil and identifier ~= T.SERVER_ID then return end
  if not self.active or self.mode ~= T.MODE_SERVER or tonumber(port) ~= T.SERVER_PORT then return end
  local online = (string.upper(tostring(status or "")) == "ONLINE")
  self.socketOnline = online
  self._onStatus(online)
end

---------------------------------------------------------------------------
-- Diagnostics
---------------------------------------------------------------------------

function T:counters()
  local out = {}
  for k, v in pairs(self._counts) do out[k] = v end
  return out
end

function T:describe()
  if not self.active then
    return string.format("%s (idle, no IP)", tostring(self.mode or T.MODE_BINDING))
  end
  local socket
  if self.mode == T.MODE_SERVER then
    socket = self.serverUp and (self.socketOnline and "server online" or "server created")
      or "server not created"
  else
    socket = self.socketOnline and "socket online" or "socket not confirmed"
  end
  return string.format("%s to %s:%d (%s)", self.mode, self.ip, T.H2_PORT, socket)
end

return T
