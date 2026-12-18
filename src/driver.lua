--[[
  driver.lua - NovaStar H2 Video Wall (Control4 DriverWorks driver, TV proxy video endpoint)

  One driver instance = one H2 screen = one Control4 room video endpoint.
  The 8 video inputs "Preset 1".."Preset 8" (bindings 1001-1008) are layout slots:
  selecting one recalls the H2 preset chosen in "Preset N Layout" (W0605) and lifts
  fade to black (W0409). Room Off follows "Power Off Behavior".

  This file is the Control4 glue (SPEC.md sections 2, 5 and 6). The work is done by:
    lib/util.lua       logging, string helpers, persistence wrappers, tracked timers
    lib/h2proto.lua    command builders and reply parsing (pure)
    lib/queue.lua      stop-and-wait command queue (the H2 runs one command at a time)
    lib/transport.lua  the four UDP transport modes
    lib/presets.lua    preset cache, DYNAMIC_LIST items, slot map, preset checklist
    lib/state.lua      desired-state reconciler (target vs confirmed, pending replay)

  Startup rules (SPEC section 2):
    * OnDriverInit only adds the variables (in a fixed order).
    * OnDriverLateInit cancels timers, loads the persisted state, rebuilds the lists,
      applies visibility, updates the status properties, starts the transport and
      schedules the first heartbeat 2-5 s later. It never sends a state-changing
      command to the H2 and never notifies ON/OFF (unless Announce Power at Startup).

  The only globals defined here are the Control4 entry points listed in SPEC section 1.
  Runs on Lua 5.1 and LuaJIT 2.1.
]]

local U = require("lib.util")
local P = require("lib.h2proto")
local Q = require("lib.queue")
local T = require("lib.transport")
local PR = require("lib.presets")
local S = require("lib.state")

local format, floor, concat = string.format, math.floor, table.concat

-- U.new makes no C4 call, so this is safe while the driver file loads. Before
-- OnDriverLateInit only u.log (print + C4:ErrorLog) is used.
local u = U.new(C4)

---------------------------------------------------------------------------
-- Constants
---------------------------------------------------------------------------

local PROXY_BINDING = 5001          -- TV proxy
local NET_BINDING = 6001            -- "Network" (UDP to the H2, IP on the Network tab)
local INPUT_BASE = 1000             -- video inputs 1001..1008 = "Preset 1".."Preset 8"
local SLOTS = 8
local SEP = " \194\183 "            -- " · " between status items
local NO_SOURCE = "\226\128\148"    -- "—": no source bound (Preset Map)

local MS = {
  ON_HOLD = 300,                    -- ON waits this long for the SET_INPUT that normally follows
  ON_AFTER_SET_INPUT = 1000,        -- an ON this soon after a SET_INPUT belongs to it
  DUPLICATE = 2000,                 -- same SET_INPUT again within this = ignored
  STEP = 250,                       -- remote stepping rate limit
  FIRST_HEARTBEAT_MIN = 2000,       -- first heartbeat 2-5 s after LateInit
  FIRST_HEARTBEAT_SPAN = 3000,
  OFFLINE_HEARTBEAT = 5000,
  CONFIRM_HEARTBEAT = 1000,         -- second heartbeat soon after a first reply (online needs 2)
  RECONNECT_WINDOW = 120000,        -- "Error" on a probe means "try later" this long after a reconnect
  PROBE_RETRY = 15000,
  GATE_TICK = 5000,                 -- R0118 poll interval
  GATE_MAX = 60000,                 -- R0118 gate exit: 60 s of good heartbeats
  REFRESH = 1800000,                -- preset list refresh (30 min)
  STATE_POLL = 60000,               -- R0401 poll and status refresh
  RECYCLE = 60000,                  -- offline longer than this: recycle the socket once a minute
  RESTART_OUTAGE = 180000,          -- outage over 3 min: re-probe, re-read presets, After H2 Restart
  LONG_OUTAGE = 600000,             -- outage over 10 min: full rediscovery
  BRIGHTNESS_IGNORE = 3000,         -- ignore R0401 brightness this long after a W0410
  ERROR_RETRY = 5000,               -- recall/FTB "Error" right after a reconnect: retried once
  IDENTIFY_STEP = 1500,
  FTB_READ_QUIET = 5000,            -- ignore R0401 FTB readings this long after Identify
  PAUSE = 7200000,                  -- Pause Polling (2 h)
  DEBUG_OFF = 36000000,             -- Debug Mode turns itself off after 10 h
}

-- SPEC section 6: added in OnDriverInit in exactly this order, all read-only.
local VARIABLES = {
  { "ONLINE", "0", "BOOL" },
  { "CURRENT_PRESET_NUMBER", "0", "INT" },
  { "CURRENT_PRESET_NAME", "", "STRING" },
  { "CURRENT_PRESET_CONFIRMED", "0", "BOOL" },
  { "FTB_ACTIVE", "0", "BOOL" },
  { "BRIGHTNESS", "-1", "INT" },
  { "LAST_ERROR", "", "STRING" },
}

local PROBES = { "R0400", "R0401", "R0118" }
local PROBE_LABELS = { R0400 = "Screens R0400", R0401 = "State R0401", R0118 = "Init R0118" }
local BLOCKED_RAW = { W010B = true, W0602 = true, W0603 = true }   -- factory reset, preset save/clear
local ROUND_COUNTS = { [16] = true, [32] = true, [64] = true, [128] = true }
local GATE_RANK = { restart = 1, first = 2, full = 3 }
-- How long the H2 ignores everything after it accepted these writes (SPEC 7 models
-- W0605 300 ms / W0409 200 ms; these keep a margin until bench data exists). The queue
-- holds the next command of any class back this long, whatever Post-Write Settle says.
local BUSY_HINT_MS = { W0605 = 400, W0409 = 300 }
local KEY_DRIVER = "driver"         -- persisted driver data (lastInput, power, caps, screens...)
local KEY_STATE = "state"           -- persisted reconciler state (target, confirmed)

---------------------------------------------------------------------------
-- Driver state (one table, no globals)
---------------------------------------------------------------------------

-- Every runtime field starts from here. OnDriverLateInit builds a fresh table, so a
-- second LateInit in the same Lua state (driver update) never inherits a stale
-- heartbeat job, link state or gate from the previous run.
local function newDriverState()
  return {
    started = false,
    destroying = false,
    timers = {},          -- [name] = util timer handle
    vars = {},            -- last value given to each variable
    shown = {},           -- last value given to each read-only status property
    -- modules (built in OnDriverLateInit)
    t = nil, q = nil, s = nil, pr = nil,
    proxyId = nil,
    bound = nil,
    -- link
    ip = "",
    online = nil,         -- nil = not known yet, true, false
    announced = nil,      -- what ONLINE / binding status / events last said
    everOnline = false,
    everRx = false,       -- any datagram since the transport was configured
    sentSinceConfig = 0,
    sendsSinceRx = 0,
    autoOptimistic = false,
    autoOptimisticAt = nil,
    proven = {},          -- ["<UDP Transport>|<ip>"] = true once replies arrived that way (persisted)
    reassertSince = nil,  -- left auto-Optimistic: re-send what was assumed since then
    rxStreak = 0,
    streakStartAt = nil,
    missed = 0,
    lastRxAt = nil,
    offlineSince = nil,
    outageFrom = nil,
    reconnectAt = nil,
    lastRecycleAt = nil,
    rtt = nil,
    paused = false,
    -- capabilities and discovery
    caps = {},            -- R0400/R0401/R0118 = true | false | nil (unknown)
    probing = nil,        -- { open = {cmd=true}, strikes = {cmd=n}, suspect = {cmd=t}, waitScreen }
    gate = nil,           -- R0118 gate { kind, onlineStart, booting, screens }
    restartPending = false,
    restartCheck = nil,   -- one R0118 in flight to tell a rebooted H2 from a short dropout
    readyAt = nil,        -- H2 last reported ready; cleared by any missed heartbeat
    deferred = {},        -- [field] = recall/FTB that got "Error" from a booting H2: re-sent once ready
    rediscover = nil,     -- { probes, screens }: Screen / Device ID changed while offline
    initRate = nil,
    screens = nil,        -- { {id, name}, ... } from R0400
    screenOk = nil,       -- R0405 result for the active screen
    companion = nil,      -- plain R0600 result waiting for the companion form
    -- control
    cur = {},             -- what was reported: preset/presetSource, black/blackSource, brightness
    reportedBlack = nil,  -- FTB state behind the last Fade To Black On/Off event
    power = nil,          -- "on" | "off": what the TV proxy was last told
    powerWait = nil,      -- { state = "ON"|"OFF", field, value }: notify after this ack
    lastInput = nil,      -- slot last reported with INPUT_CHANGED
    lastRequested = nil,  -- slot last requested (INPUT_TOGGLE starts here)
    selGen = 0,           -- bumped by every selection; a superseded ack reports no input
    dup = nil,            -- { n, at }: SET_INPUT duplicate filter
    lastSetInputAt = nil,
    lastStepAt = nil,
    favPos = nil,
    -- FTB readback trust: unverified (both false) -> trusted (an R0401 reading agreed
    -- with our own acked W0409) -> untrusted (two disagreements).
    ftbVerify = nil,      -- { black }: next R0401 reading checks our own W0409
    ftbDisagree = 0,
    ftbTrusted = false,
    ftbUntrusted = false,
    ignoreFtbUntil = 0,
    lastBrightnessWriteAt = nil,
    brightnessErrors = 0,
    brightnessDisabled = false,
    identify = nil,
    hbJob = nil,
    lastDatagram = nil,
    lastError = "",
  }
end

local D = newDriverState()

local F = {}   -- driver functions (a table keeps the upvalue count of each function small)

---------------------------------------------------------------------------
-- Small helpers
---------------------------------------------------------------------------

local function now()
  return u.nowMs()
end

local function prop(name)
  local v = Properties[name]
  if v == nil then return "" end
  return tostring(v)
end

local function propNumber(name, default, lo, hi)
  local n = tonumber(prop(name))
  if n == nil or n ~= n then n = default end
  n = floor(n + 0.5)
  if lo and n < lo then n = lo end
  if hi and n > hi then n = hi end
  return n
end

-- Read-only status property, written only when its text changes.
local function setProp(name, value)
  if value == nil then value = "" end
  value = tostring(value)
  if D.shown[name] == value then return end
  D.shown[name] = value
  C4:UpdateProperty(name, value)
end

-- Variable, written only when its value changes (programming triggers on changes).
local function setVar(name, value)
  value = tostring(value)
  if D.vars[name] == value then return end
  D.vars[name] = value
  C4:SetVariable(name, value)
end

local function fireEvent(name)
  u.log("info", "Event: %s", name)
  C4:FireEvent(name)
end

local function notifyProxy(cmd, params)
  u.log("info", "Notify %s%s", cmd, (params and params.INPUT) and (" " .. params.INPUT) or "")
  C4:SendToProxy(PROXY_BINDING, cmd, params or {}, "NOTIFY")
end

-- "14:02" for a C4:GetTime() value (default: now).
local function clock(ms)
  return os.date("%H:%M", floor((ms or now()) / 1000))
end

local function clockMs(ms)
  return os.date("%H:%M:%S", floor(ms / 1000)) .. format(".%03d", floor(ms % 1000))
end

-- Action output: always printed (Debug Mode only governs the log).
local function out(fmt, ...)
  local ok, msg = pcall(string.format, fmt, ...)
  if not ok then msg = tostring(fmt) end
  print("NovaStar H2: " .. msg)
end

local function jsonDecode(s)
  return C4:JsonDecode(s)
end

local function copyTable(t)
  local c = {}
  if type(t) == "table" then
    for k, v in pairs(t) do c[k] = v end
  end
  return c
end

local function stopTimer(name)
  local h = D.timers[name]
  if h then
    D.timers[name] = nil
    h:Cancel()
  end
end

-- Named, tracked timer (util timers, so u.cancelAllTimers() stops them all).
-- Starting a timer cancels the previous one of the same name. Nothing is armed once
-- OnDriverDestroyed has started.
local function startTimer(name, ms, fn, rep)
  stopTimer(name)
  if D.destroying then return nil end
  local h = u.timer(ms, function(handle, skips)
    if not rep and D.timers[name] == handle then D.timers[name] = nil end
    fn(handle, skips)
  end, rep)
  D.timers[name] = h
  return h
end

local function isSlot(n)
  return type(n) == "number" and n >= 1 and n <= SLOTS and n == floor(n)
end

---------------------------------------------------------------------------
-- Settings (read from Properties when needed)
---------------------------------------------------------------------------

function F.deviceId()
  return propNumber("Device ID", 0, 0, 255)
end

-- Active H2 screen, 0-based. "Screen" items are "<screenId+1> - <name>" or plain numbers.
function F.screenId()
  local n = U.leadingInt(prop("Screen"))
  if not n or n < 1 then return 0 end
  return n - 1
end

function F.presetsInUse()
  return propNumber("Presets In Use", SLOTS, 1, SLOTS)
end

function F.pollIntervalMs()
  return propNumber("Poll Interval (s)", 30, 10, 300) * 1000
end

function F.commandRetries()
  return propNumber("Command Retries", 2, 0, 3)
end

function F.pendingLifetimeMs()
  return propNumber("Pending Command Lifetime (min)", 10, 0, 60) * 60000
end

function F.queueOptions()
  return {
    timeoutMs = propNumber("Command Timeout (ms)", 1000, 300, 3000),
    settleMs = propNumber("Post-Write Settle (ms)", 100, 0, 2000),
    retries = F.commandRetries(),
  }
end

function F.writeInverted()
  return prop("FTB Write Polarity") == "Inverted"
end

function F.readInverted()
  return prop("FTB Read Polarity") == "Inverted"
end

function F.powerMode()
  local m = prop("Power Off Behavior")
  if m == "Recall Preset" or m == "Do Nothing" then return m end
  return "Fade to Black"
end

-- H2 preset number (1-based) mapped to slot n, or nil for "(none)".
function F.slotMapping(n)
  local v = Properties[format("Preset %d Layout", n)]
  if v == nil or v == "" then
    return D.pr and D.pr:mapGet(n) or nil   -- property missing: fall back to the backup map
  end
  return (PR.parseItem(v))
end

-- "Favorites": comma-separated 1-based preset numbers.
function F.favorites()
  local list = {}
  for _, piece in ipairs(U.split(prop("Favorites"), ",")) do
    local n = U.leadingInt(piece)
    if n and n >= 1 and n <= 2000 then list[#list + 1] = n end
  end
  return list
end

-- Notification Mode resolved: Auto is Confirmed until no replies have ever arrived.
function F.effectiveMode()
  local m = prop("Notification Mode")
  if m == "Optimistic" then return "Optimistic" end
  if m == "Confirmed" then return "Confirmed" end
  return D.autoOptimistic and "Optimistic" or "Confirmed"
end

---------------------------------------------------------------------------
-- Bindings (sources bound to the Preset inputs)
---------------------------------------------------------------------------

function F.proxyId()
  if D.proxyId then return D.proxyId end
  local devs = C4:GetBoundConsumerDevices(C4:GetDeviceID(), PROXY_BINDING)
  if type(devs) == "table" then D.proxyId = next(devs) end
  return D.proxyId
end

-- Device id of the source bound to slot n, or nil.
function F.boundSource(n)
  local pid = F.proxyId()
  if not pid then return nil end
  local dev = C4:GetBoundProviderDevice(pid, INPUT_BASE + n)
  if type(dev) == "table" then dev = next(dev) end
  dev = tonumber(dev)
  if not dev or dev <= 0 then return nil end
  return dev
end

-- Refresh the cached bound sources (used by the Preset Map and the checklist).
function F.refreshBindings()
  local bound = {}
  for n = 1, SLOTS do
    local id = F.boundSource(n)
    if id then
      local name = C4:GetDeviceDisplayName(id)
      if type(name) ~= "string" or name == "" then name = format("Device %d", id) end
      bound[n] = { id = id, name = name }
    end
  end
  D.bound = bound
end

---------------------------------------------------------------------------
-- Persistence
---------------------------------------------------------------------------

function F.saveDriver()
  if not D.started then return end
  local screens = nil
  if D.screens then
    screens = {}
    for i, sc in ipairs(D.screens) do screens[i] = { id = sc.id, name = sc.name } end
  end
  u.persistSet(KEY_DRIVER, {
    v = 1,
    lastInput = D.lastInput,
    lastRequested = D.lastRequested,
    power = D.power,
    powerWait = D.powerWait and copyTable(D.powerWait) or nil,
    caps = { R0400 = D.caps.R0400, R0401 = D.caps.R0401, R0118 = D.caps.R0118 },
    screens = screens,
    screenOk = D.screenOk,
    brightnessDisabled = D.brightnessDisabled,
    ftbTrusted = D.ftbTrusted,
    ftbUntrusted = D.ftbUntrusted,
    selGen = D.selGen,
    proven = copyTable(D.proven),
  })
end

function F.saveState()
  if D.s then u.persistSet(KEY_STATE, D.s:serialize()) end
end

function F.loadPersisted()
  local d = u.persistGet(KEY_DRIVER, nil)
  if type(d) == "table" then
    local li, lr = tonumber(d.lastInput), tonumber(d.lastRequested)
    if isSlot(li) then D.lastInput = li end
    if isSlot(lr) then D.lastRequested = lr end
    if d.power == "on" or d.power == "off" then D.power = d.power end
    local w = d.powerWait
    if type(w) == "table" and (w.state == "ON" or w.state == "OFF") and (w.field == "preset" or w.field == "black") then
      -- A power change still waiting for its ack: reported when the pending target is replayed.
      D.powerWait = { state = w.state, field = w.field, value = w.value }
    end
    if type(d.caps) == "table" then
      for _, c in ipairs(PROBES) do
        if type(d.caps[c]) == "boolean" then D.caps[c] = d.caps[c] end
      end
    end
    if type(d.screens) == "table" then
      local list = {}
      for _, sc in ipairs(d.screens) do
        if type(sc) == "table" and tonumber(sc.id) then
          list[#list + 1] = { id = tonumber(sc.id), name = type(sc.name) == "string" and sc.name or "" }
        end
      end
      if #list > 0 then D.screens = list end
    end
    if type(d.screenOk) == "boolean" then D.screenOk = d.screenOk end
    D.brightnessDisabled = d.brightnessDisabled == true
    D.ftbUntrusted = d.ftbUntrusted == true
    D.ftbTrusted = (d.ftbTrusted == true) and not D.ftbUntrusted
    D.selGen = tonumber(d.selGen) or 0
    if type(d.proven) == "table" then
      for k, v in pairs(d.proven) do
        if type(k) == "string" and v == true then D.proven[k] = true end
      end
    end
  end

  local st = u.persistGet(KEY_STATE, nil)
  if type(st) == "table" then D.s:restore(st) end
  -- What Control4 was told is the restored best guess ("assumed" after a restart).
  local s = D.s
  D.cur = {
    preset = s.confirmed.preset, presetSource = s.source.preset,
    black = s.confirmed.black, blackSource = s.source.black,
    brightness = s.confirmed.brightness,
  }
  D.reportedBlack = D.cur.black

  -- The preset cache is loaded lazily by lib/presets; sync its screen, limit and slot map.
  D.pr:setScreen(F.screenId())
  D.pr:setMaxPresetNumber(propNumber("Max Preset Number", PR.DEFAULT_MAX, 16, 2000))
  for n = 1, SLOTS do
    local v = Properties[format("Preset %d Layout", n)]
    if v ~= nil and v ~= "" then D.pr:mapSet(n, v) end
  end
end

---------------------------------------------------------------------------
-- Building the module stack
---------------------------------------------------------------------------

function F.buildStack()
  D.t = T.new(C4, u, {
    onDatagram = function(data, from) F.onDatagram(data, from) end,
    onStatus = function(online) F.onSocketStatus(online) end,
    log = u.log,
  })
  local qopts = F.queueOptions()
  D.q = Q.new({
    send = function(payload) return F.send(payload) end,
    -- No queue timer may be armed while the driver is being destroyed.
    timer = function(ms, fn)
      if D.destroying then return { Cancel = function() end } end
      return u.timer(ms, fn)
    end,
    now = u.nowMs,
    log = u.log,
    shapeOf = P.shapeOf,
    cmdOf = P.cmdOf,
    ackOf = P.ackOf,
    timeoutMs = qopts.timeoutMs,
    settleMs = qopts.settleMs,
    retries = qopts.retries,
    busyHintMs = BUSY_HINT_MS,
  })
  D.pr = PR.new(u)
  D.s = S.new({
    send = function(spec) return D.q:enqueue(spec) end,
    notify = function(kind, data) F.onStateNotify(kind, data) end,
    log = u.log,
    now = u.nowMs,
    mode = F.effectiveMode(),
    pendingLifetimeMs = F.pendingLifetimeMs,
    retries = F.commandRetries,
    build = {
      preset = function(n) return P.loadPreset(F.deviceId(), F.screenId(), n - 1) end,
      ftb = function(black) return P.ftb(F.deviceId(), F.screenId(), P.ftbTypeFor(black, F.writeInverted())) end,
      brightness = function(level)
        D.lastBrightnessWriteAt = now()
        return P.brightness(F.deviceId(), F.screenId(), level)
      end,
    },
  })
end

-- Every datagram the queue transmits goes through here (heartbeats and retries
-- included), which is what Auto notification mode counts.
function F.send(payload)
  local ok = D.t:send(payload)
  if ok then
    D.sentSinceConfig = D.sentSinceConfig + 1
    D.sendsSinceRx = D.sendsSinceRx + 1
    F.checkAutoMode()
  end
  return ok
end

---------------------------------------------------------------------------
-- Transport and liveness
---------------------------------------------------------------------------

-- (Re)configure the transport from the 6001 binding address and "UDP Transport".
function F.startTransport()
  local ip = U.trim(C4:GetBindingAddress(NET_BINDING) or "")
  local ipChanged = (ip ~= D.ip)
  D.ip = ip
  if D.t:configure(prop("UDP Transport"), ip) then
    -- A new socket or address: "no replies yet" starts over.
    D.everRx = false
    D.sentSinceConfig = 0
    D.sendsSinceRx = 0
    if D.autoOptimistic then
      D.autoOptimistic = false
      F.applyMode()
    end
  end
  if ipChanged and D.everOnline then
    -- Another H2 (or none): the link state, capabilities and probes start over, and so
    -- does trust in its FTB readback.
    D.online = nil
    D.everOnline = false
    D.rxStreak, D.missed = 0, 0
    D.offlineSince, D.outageFrom = nil, nil
    D.ftbTrusted, D.ftbUntrusted, D.ftbDisagree, D.ftbVerify = false, false, 0, nil
    F.saveDriver()
    F.announceLink()
  end
  if ip == "" then
    stopTimer("heartbeat")
  elseif ipChanged or not D.timers.heartbeat then
    F.scheduleHeartbeat(MS.CONFIRM_HEARTBEAT)
  end
  F.updateStatus()
end

function F.onSocketStatus(online)
  u.log("debug", "Socket %s", online and "online" or "offline")
end

-- Schedule the next heartbeat: Poll Interval +-10 % while online, 5 s otherwise.
function F.scheduleHeartbeat(ms)
  if D.ip == "" then
    stopTimer("heartbeat")
    return
  end
  if not ms then
    if D.online then
      ms = floor(F.pollIntervalMs() * (0.9 + 0.2 * math.random()))
    else
      ms = MS.OFFLINE_HEARTBEAT
    end
  end
  startTimer("heartbeat", ms, function() F.heartbeatTick() end)
end

function F.heartbeatTick()
  F.scheduleHeartbeat()
  if D.paused then return end
  local t = now()
  if D.online == false and D.offlineSince and t - D.offlineSince >= MS.RECYCLE
      and (D.lastRecycleAt == nil or t - D.lastRecycleAt >= MS.RECYCLE) then
    D.lastRecycleAt = t
    u.log("info", "H2 offline for %d s: recycling the UDP socket", floor((t - D.offlineSince) / 1000))
    D.t:recycle()
  end
  F.sendHeartbeat()
end

-- R0103 (slot 0, connector 0): tiny reply. POLL class, no retries.
function F.sendHeartbeat()
  local hb = D.hbJob
  if hb and (hb.state == "pending" or hb.state == "inflight") then return end
  local job = P.connector(F.deviceId(), 0, 0)
  job.class, job.retries, job.key = "POLL", 0, "heartbeat"
  job.onDone = function(ok, reply, reason)
    if reply ~= nil then
      if job.sentAt then D.rtt = now() - job.sentAt end
    elseif reason == "timeout" then
      F.onHeartbeatMissed()
    end
  end
  D.hbJob = D.q:enqueue(job)
end

function F.onHeartbeatMissed()
  D.missed = D.missed + 1
  D.rxStreak = 0
  D.readyAt = nil                       -- it may reboot now: ask R0118 again when it answers
  F.settleProbeSuspects(false)          -- nothing answers at all: a probe timeout proves nothing
  if D.online ~= false and D.missed >= 3 then F.goOffline() end
  F.updateStatus()
end

-- "<UDP Transport>|<ip>": the reply path a datagram proved to work.
function F.replyPathKey()
  return prop("UDP Transport") .. "|" .. D.ip
end

-- Every datagram from the H2 proves it is alive ("Error" and stray replies too).
function F.noteAlive()
  local t = now()
  local missedBefore = D.missed
  D.lastRxAt = t
  D.everRx = true
  D.sendsSinceRx = 0
  D.missed = 0
  local key = F.replyPathKey()
  if not D.proven[key] then
    D.proven[key] = true                -- this transport/IP pair works: Auto never doubts it again
    F.saveDriver()
  end
  if D.autoOptimistic then
    D.autoOptimistic = false
    D.reassertSince = D.autoOptimisticAt   -- what was only assumed meanwhile is re-sent once ready
    u.log("info", "Replies are arriving: Notification Mode Auto is back to Confirmed")
    F.applyMode()
  end
  if not D.online then
    D.rxStreak = D.rxStreak + 1
    if D.rxStreak == 1 then
      D.streakStartAt = t
      F.scheduleHeartbeat(MS.CONFIRM_HEARTBEAT)   -- the second datagram makes it online
    end
    if D.rxStreak >= 2 then F.goOnline() end
  elseif missedBefore > 0 or #D.s:pending() > 0 then
    -- Replies resume after missed heartbeats or unanswered commands, without the H2
    -- ever counting as offline: it may have rebooted quickly. Check, then replay.
    F.afterDropout(missedBefore > 0 and "missed heartbeats" or "unanswered commands")
  end
end

function F.goOnline()
  local t = now()
  local gap = nil
  if D.online == false and D.outageFrom and D.streakStartAt then
    gap = D.streakStartAt - D.outageFrom   -- last datagram before the outage -> first after it
  end
  D.online = true
  D.reconnectAt = t
  D.offlineSince = nil
  D.missed = 0
  local first = not D.everOnline
  D.everOnline = true
  u.log("info", "H2 online%s", gap and format(" after a %d s outage", floor(gap / 1000)) or "")
  F.announceLink()

  local gateKind = nil
  if first then
    gateKind = "first"
  elseif gap and gap >= MS.LONG_OUTAGE then
    gateKind = "full"
  elseif gap and gap >= MS.RESTART_OUTAGE then
    gateKind = "restart"
  end
  -- Probes: all of them after a long outage (the gate below), else the ones the outage
  -- left open, or all again when Device ID changed while the H2 was away.
  local redo = D.rediscover
  if not gateKind then
    if redo and redo.probes then
      redo.probes = nil
      F.startProbes()
    else
      F.sendOpenProbes()
    end
  end
  if gateKind then
    F.startProbes()
    if gateKind ~= "first" then F.noteH2Restart("an outage of " .. floor(gap / 60000) .. " min") end
    F.startGate(gateKind)
  elseif D.gate then
    F.startGate(D.gate.kind)          -- a gate interrupted by the outage: resume it
  else
    -- Short outage: a quick H2 reboot looks the same, so check before replaying.
    F.afterDropout(gap and format("a %d s outage", floor(gap / 1000)) or "a reconnect")
  end
  F.scheduleHeartbeat()
  F.updateStatus()
end

function F.goOffline()
  local t = now()
  D.online = false
  D.offlineSince = t
  D.outageFrom = D.lastRxAt
  D.rxStreak = 0
  D.readyAt = nil
  D.s:onOffline()
  u.log("warn", "H2 offline (3 missed heartbeats)")
  F.announceLink()
  F.scheduleHeartbeat(MS.OFFLINE_HEARTBEAT)
  F.updateStatus()
end

-- ONLINE variable, binding status and Device Online/Offline, on transitions only.
-- Optimistic mode suppresses all of it.
function F.announceLink()
  if F.effectiveMode() == "Optimistic" then return end
  local want = D.online == true
  if D.announced == want then return end
  local before = D.announced
  D.announced = want
  setVar("ONLINE", want and "1" or "0")
  C4:SetBindingStatus(NET_BINDING, want and "online" or "offline")
  if want then
    fireEvent("Device Online")
  elseif before == true then
    fireEvent("Device Offline")
  end
end

-- Auto: after 20 sends with no datagram at all since the transport started, the reply
-- path is assumed broken: switch to Optimistic so the wall keeps working. A path that
-- has carried replies before (persisted per UDP Transport + IP) is not broken when the
-- H2 is silent now (powered off, booting, unplugged): that is plain "offline", and
-- Confirmed mode keeps the commands pending for when it answers again.
function F.checkAutoMode()
  if D.autoOptimistic or D.everRx or prop("Notification Mode") ~= "Auto" then return end
  if D.proven[F.replyPathKey()] then return end
  if D.sentSinceConfig >= 20 then
    D.autoOptimistic = true
    D.autoOptimisticAt = now()
    u.log("warn", "20 commands sent and no reply received: Auto mode switches to Optimistic (check UDP Transport)")
    F.applyMode()
  end
end

function F.applyMode()
  if not D.s then return end
  local m = F.effectiveMode()
  if D.s:mode() ~= m then
    u.log("info", "Notification mode: %s", m)
    D.s:setMode(m)
  end
  F.announceLink()
  F.updateStatus()
end

---------------------------------------------------------------------------
-- Inbound datagrams
---------------------------------------------------------------------------

function F.onDatagram(data, from)
  if type(data) ~= "string" or data == "" then return end
  D.lastDatagram = data
  F.noteAlive()
  local objects, bad = P.parseDatagram(data, jsonDecode)
  local seen = {}
  for _, obj in ipairs(objects) do
    local c = P.cmdOf(obj) or P.shapeOf(obj)
    if c then seen[c] = true end
    D.q:onReply(obj, data)
  end
  if #bad > 0 then F.salvage(concat(bad, ""), data) end
  -- A probe that timed out while this datagram shows the H2 is answering: a strike
  -- (unless this IS that probe's reply, just late).
  F.settleProbeSuspects(true, seen)
end

-- Reads whose cut-off replies can be rebuilt (presets, screen state).
local SALVAGEABLE = { R0600 = true, R0401 = true }

-- A reply that would not decode (typically cut at ~1 KB): rebuild what we can and
-- hand it to the job waiting for it. The handlers re-read obj._salvaged.
-- It is matched by its own cmd or shape; only when nothing identifies it is it given
-- to the read in flight, and never to a write: a late, cut-off R0600 reply must not
-- confirm a W0605 that the busy H2 ignored.
function F.salvage(raw, data)
  local cur = D.q:inflight()
  local obj = P.salvageObjects(raw)[1]
  if type(obj) ~= "table" then obj = {} end
  local cmd = P.cmdOf(obj) or P.shapeOf(obj)
  if not cmd and cur and cur.kind == "read" and SALVAGEABLE[cur.cmd] then cmd = cur.cmd end
  if not cmd then
    u.log("debug", "Undecodable datagram ignored (%d bytes)", #data)
    return
  end
  u.log("warn", "%s reply could not be decoded (%d bytes): salvaging what arrived", cmd, #data)
  obj.cmd = cmd
  obj._salvaged = raw
  D.q:onReply(obj, data)
end

---------------------------------------------------------------------------
-- Capability probes (R0400, R0401, R0118)
---------------------------------------------------------------------------

-- Is screen sid known to exist on the H2? true / false / nil (cannot tell yet).
-- R0400's list decides; without it, R0405's verdict on the configured screen.
function F.screenExists(sid)
  if D.screens and #D.screens > 0 then
    for _, sc in ipairs(D.screens) do
      if sc.id == sid then return true end
    end
    return false
  end
  if sid == F.screenId() then return D.screenOk end
  return nil
end

-- The screen R0401 is probed on: the configured one, unless R0400 shows it does not
-- exist; then the first screen the H2 has. A wrong Screen setting must not be taken
-- for "R0401 not supported".
function F.probeScreen()
  local sid = F.screenId()
  if F.screenExists(sid) == false and D.screens and #D.screens > 0 then return D.screens[1].id end
  return sid
end

function F.probeJob(cmd)
  if cmd == "R0400" then return P.screenList(F.deviceId()) end
  if cmd == "R0401" then return P.screenState(F.deviceId(), F.probeScreen()) end
  return P.initStatus(F.deviceId())
end

function F.newProbing()
  return { open = {}, strikes = {}, suspect = {}, waitScreen = false }
end

function F.startProbes()
  stopTimer("probeRetry")
  D.probing = F.newProbing()
  for _, c in ipairs(PROBES) do
    D.probing.open[c] = true
    D.probing.strikes[c] = 0
  end
  for _, c in ipairs(PROBES) do F.sendProbe(c) end
  F.updateStatus()
end

-- Open one probe again (the Screen changed, or the screen it failed on is now known
-- to exist). An earlier "not supported" verdict is withdrawn until it answers.
function F.reopenProbe(cmd)
  if D.caps[cmd] == true then return end
  D.probing = D.probing or F.newProbing()
  local pr = D.probing
  pr.open[cmd], pr.strikes[cmd], pr.suspect[cmd] = true, 0, nil
  if cmd == "R0401" then pr.waitScreen = false end
  if D.caps[cmd] == false then
    D.caps[cmd] = nil
    F.saveDriver()
  end
  if D.online then F.sendProbe(cmd) end   -- otherwise goOnline sends the open probes
  F.updateStatus()
end

function F.sendProbe(cmd)
  local job = F.probeJob(cmd)
  job.class, job.retries, job.key = "POLL", 0, "probe " .. cmd
  job.onDone = function(ok, reply, reason) F.onProbeDone(cmd, ok, reply, reason, job) end
  D.q:enqueue(job)
end

-- Every probe still open, except an R0401 that waits for its screen to be confirmed.
function F.sendOpenProbes()
  local pr = D.probing
  if not pr then return end
  for _, c in ipairs(PROBES) do
    if pr.open[c] and not pr.suspect[c] and not (c == "R0401" and pr.waitScreen) then F.sendProbe(c) end
  end
end

function F.retryProbesLater()
  if D.timers.probeRetry or D.destroying then return end
  startTimer("probeRetry", MS.PROBE_RETRY, function()
    if D.probing and D.online then F.sendOpenProbes() end
  end)
end

function F.onProbeDone(cmd, ok, reply, reason, job)
  if D.destroying then return end
  local pr = D.probing
  local screen = job and job.screenId
  if ok then F.handleRead(cmd, reply, screen) end
  if not pr or not pr.open[cmd] or reason == "replaced" then return end
  if reason == "ok" then
    pr.open[cmd], pr.suspect[cmd] = nil, nil
    F.setCap(cmd, true)
  elseif reason == "error" then
    if D.reconnectAt and now() - D.reconnectAt < MS.RECONNECT_WINDOW then
      u.log("info", "%s answered Error shortly after connecting: probing again later", cmd)
      F.retryProbesLater()
    elseif cmd == "R0401" and F.screenExists(screen) ~= true then
      -- The Error may be about the screen, not the command.
      if D.screens and #D.screens > 0 and F.probeScreen() ~= screen then
        u.log("info", "R0401 answered Error for screen %d, which the H2 does not have: probing screen %d",
          (screen or 0) + 1, F.probeScreen() + 1)
        F.sendProbe(cmd)
      else
        u.log("info", "R0401 answered Error for screen %d, which is not confirmed to exist: "
          .. "decided once the screen is", (screen or 0) + 1)
        pr.waitScreen = true
      end
    else
      pr.open[cmd] = nil
      F.setCap(cmd, false)
    end
  elseif reason == "timeout" and D.online then
    -- Either the H2 ignores just this command or it has just gone away. The next
    -- datagram (a strike) or the next missed heartbeat (nothing learned) decides;
    -- a heartbeat goes out soon so that takes a second, not a poll interval.
    pr.suspect[cmd] = now()
    F.scheduleHeartbeat(MS.CONFIRM_HEARTBEAT)
  else
    F.retryProbesLater()               -- offline or dropped: nothing learned
  end
  F.updateStatus()
end

-- Decide the probes that timed out. alive = a datagram arrived since (seen = the
-- cmds it answered); false = a heartbeat went unanswered as well.
function F.settleProbeSuspects(alive, seen)
  local pr = D.probing
  if not pr or next(pr.suspect) == nil then return end
  for _, c in ipairs(PROBES) do
    if pr.suspect[c] then
      pr.suspect[c] = nil
      if alive and pr.open[c] and not (seen and seen[c]) then
        pr.strikes[c] = (pr.strikes[c] or 0) + 1
        u.log("info", "%s: no reply while the H2 answers other commands (%d of 3)", c, pr.strikes[c])
        if pr.strikes[c] >= 3 then
          pr.open[c] = nil
          F.setCap(c, false)
        end
      end
    end
  end
  F.retryProbesLater()
end

function F.setCap(cmd, supported)
  local before = D.caps[cmd]
  D.caps[cmd] = supported
  if before ~= supported then
    u.log("info", "%s: %s", PROBE_LABELS[cmd], supported and "supported" or "not supported")
    F.saveDriver()
  end
  if cmd == "R0118" and supported == false and D.gate then F.passGate() end
  F.updateStatus()
end

-- Data carried by a successful read reply (probe or poll). screen = the screen an
-- R0401 asked about (a probe may use another screen than the configured one).
function F.handleRead(cmd, reply, screen)
  if type(reply) ~= "table" then return end
  if PROBE_LABELS[cmd] and D.caps[cmd] ~= true then F.setCap(cmd, true) end   -- it answered: supported
  if cmd == "R0400" then
    F.onScreens(reply)
  elseif cmd == "R0401" then
    if screen ~= nil and screen ~= F.screenId() then return end   -- not the wall this driver controls
    local st
    if reply._salvaged then st = P.salvageScreenState(reply._salvaged) else st = P.parseScreenState(reply) end
    F.onScreenState(st)
  elseif cmd == "R0118" then
    F.onInitRate(P.parseInit(reply))
  end
end

-- An R0401 probe that got "Error" on an unconfirmed screen: probe again now that the
-- screen list or the R0405 check says which screen exists.
function F.releaseScreenProbe()
  local pr = D.probing
  if not pr or not pr.waitScreen or not pr.open.R0401 then return end
  if F.screenExists(F.probeScreen()) ~= true then return end
  pr.waitScreen = false
  if D.online then F.sendProbe("R0401") end
end

---------------------------------------------------------------------------
-- R0118 gate: wait for a booting H2 before discovery
---------------------------------------------------------------------------

function F.startGate(kind)
  local g = D.gate
  if g then
    if GATE_RANK[kind] > GATE_RANK[g.kind] then g.kind = kind end
  else
    g = { kind = kind }
    D.gate = g
  end
  g.onlineStart = D.online and now() or nil
  startTimer("gate", MS.GATE_TICK, function() F.gateTick() end, true)
  F.gateTick()
end

function F.gateTick()
  local g = D.gate
  if not g then
    stopTimer("gate")
    return
  end
  if not D.online then
    g.onlineStart = nil                -- "60 s of good heartbeats" starts again
    return
  end
  g.onlineStart = g.onlineStart or now()
  if D.caps.R0118 == false or now() - g.onlineStart >= MS.GATE_MAX then
    F.passGate()
  elseif D.caps.R0118 == true and not D.paused and not (D.probing and D.probing.open.R0118) then
    local job = P.initStatus(F.deviceId())
    job.class, job.retries, job.key = "POLL", 0, "init"
    job.onDone = function(ok, reply) if ok then F.handleRead("R0118", reply) end end
    D.q:enqueue(job)
  end
end

function F.onInitRate(rate)
  if rate == nil then return end
  D.initRate = rate
  local g = D.gate
  if not g then return end
  if rate < 100 then
    if not g.booting then
      g.booting = true
      F.noteH2Restart(format("the H2 starting up (%d %%)", rate))
    end
  else
    F.passGate()
  end
end

function F.passGate()
  local g = D.gate
  if not g then return end
  D.gate = nil
  D.readyAt = now()
  stopTimer("gate")
  local redo = D.rediscover
  D.rediscover = nil
  local screens = (g.kind == "full") or (redo ~= nil and redo.screens == true)
  u.log("info", "H2 ready: reading %s", screens and "screens and presets" or "presets")
  if redo and redo.probes then F.startProbes() end
  F.runDiscovery({ screens = screens, class = "POLL" })
  F.replayDeferred()                   -- recalls/FTB that got "Error" while it was booting
  if D.restartPending then
    D.restartPending = false
    if prop("After H2 Restart") == "Re-apply" then
      u.log("info", "After H2 Restart = Re-apply: re-sending the last source and blackout state")
      D.s:reapply()
    end
  end
  F.reassertOptimistic()
  D.s:onOnline()                       -- pending targets, once the H2 can take them
  D.s:reconcile()
  F.updateStatus()
end

---------------------------------------------------------------------------
-- After a dropout: did the H2 restart? (R0118, where supported)
---------------------------------------------------------------------------

-- Replies resumed after missed heartbeats, a short outage or unanswered commands. A
-- quick H2 reboot (power blip) looks exactly like a network dropout, so where R0118 is
-- supported the H2 is asked first; nothing is replayed before it answers. (Not asked
-- again while it reported ready and no heartbeat has been missed since.)
function F.afterDropout(why)
  if D.gate or D.restartCheck then return end
  if D.caps.R0118 == true and not D.readyAt then
    F.checkRestart(why)
  else
    F.resume()
  end
end

function F.checkRestart(why)
  if D.gate or D.restartCheck then return end
  D.restartCheck = { why = why, at = now() }
  u.log("info", "Replies resumed after %s: asking the H2 whether it restarted (R0118)", why)
  local job = P.initStatus(F.deviceId())
  -- USER class: answered before any queued poll, and not held by Pause Polling.
  job.class, job.retries, job.key = "USER", 1, "restart check"
  job.onDone = function(ok, reply)
    if D.destroying then return end
    D.restartCheck = nil
    local rate = ok and P.parseInit(reply) or nil
    if rate ~= nil and rate < 100 then
      F.startGate("restart")
      F.onInitRate(rate)               -- marks it as booting: After H2 Restart applies
    elseif reply ~= nil then
      -- It answered: ready (rate 100), or no usable rate at all ("Error"). Carry on.
      if rate ~= nil then
        D.initRate = rate
        D.readyAt = now()
      end
      F.settleDeferred(rate ~= nil)    -- ready: an "Error" seen before this was a real one
      F.resume()
    else
      -- No answer at all: it dropped out again. Pending commands keep their one replay
      -- for when it answers (the next reply asks again); held Errors take the plain rule.
      F.settleDeferred(false)
    end
    F.updateStatus()
  end
  D.q:enqueue(job)
end

-- The H2 answers and is ready: run what waited for it.
function F.resume()
  local redo = D.rediscover
  D.rediscover = nil
  if redo then
    if redo.probes then F.startProbes() end
    F.runDiscovery({ screens = redo.screens == true, class = "POLL" })
  end
  F.reassertOptimistic()
  D.s:onOnline()                       -- pending targets
end

-- Auto mode was Optimistic (no replies) and replies arrive again: what Control4 was
-- told meanwhile was only assumed, so it is sent again now the H2 can confirm it.
function F.reassertOptimistic()
  local since = D.reassertSince
  if not since then return end
  D.reassertSince = nil
  local n = D.s:reassert(since)
  if n > 0 then u.log("info", "Re-sending %d command(s) that were only assumed while no replies arrived", n) end
end

-- A selection that a newer one has replaced (its ack reports no input, and it is not
-- re-sent after an Error).
function F.superseded(ctx)
  return type(ctx) == "table" and tonumber(ctx.gen) ~= nil and tonumber(ctx.gen) < D.selGen
end

-- A recall/FTB answered "Error" while it is unclear whether the H2 is still booting:
-- hold it until the gate or the restart check decides. Returns true when held.
function F.deferForBoot(data)
  local f = data.field
  local ctx = type(data.context) == "table" and data.context or {}
  if F.pendingLifetimeMs() <= 0 then return false end   -- nothing is ever held pending
  if not (D.gate or D.restartCheck or D.caps.R0118 == true) then return false end
  local retryCtx = copyTable(ctx)
  retryCtx.retried = true
  D.deferred[f] = { value = data.value, origin = data.origin, context = retryCtx, at = now(), data = data }
  u.log("info", "%s: H2 answered Error; re-sent once it reports ready", (F.fieldText(f, data.value)))
  if not (D.gate or D.restartCheck) then F.checkRestart("an Error reply") end
  return true
end

-- The gate passed (the H2 booted): re-send the held commands still wanted.
function F.replayDeferred()
  local list = D.deferred
  D.deferred = {}
  local lifetime = F.pendingLifetimeMs()
  for _, f in ipairs(S.FIELDS) do
    local e = list[f]
    if e and D.s.target[f] == nil and not F.superseded(e.context) and now() - e.at < lifetime then
      D.s:setTarget({ [f] = e.value }, { dirty = true, origin = e.origin, context = e.context, defer = true })
    end
  end
end

-- The H2 said it is ready (ready = true), so the held Errors were real: report them.
-- No answer (ready = false): fall back to the plain rule (one retry after a reconnect).
function F.settleDeferred(ready)
  local list = D.deferred
  D.deferred = {}
  for _, f in ipairs(S.FIELDS) do
    local e = list[f]
    if e then F.reportFailure(e.data, not ready) end
  end
end

-- A long outage or a booting H2 means it probably restarted ("After H2 Restart").
-- Mark Unknown happens at once; Re-apply waits until the gate has passed.
function F.noteH2Restart(why)
  if D.restartPending then return end
  D.restartPending = true
  u.log("info", "H2 restart suspected (%s)", why)
  if prop("After H2 Restart") ~= "Re-apply" then
    D.s:markUnknown()
    D.cur.presetSource, D.cur.blackSource = "unknown", "unknown"
    F.showPreset()
    F.updateStatus()
  end
end

---------------------------------------------------------------------------
-- Discovery: R0400 screens, R0405 screen check, R0600 presets
---------------------------------------------------------------------------

function F.runDiscovery(opts)
  opts = opts or {}
  local class = opts.class or "POLL"
  if opts.screens and D.caps.R0400 ~= false then F.readScreens(class) end
  F.readScreenOutput(class)
  F.readPresets(class, false)
end

function F.readScreens(class)
  local job = P.screenList(F.deviceId())
  job.class, job.retries, job.key = class, 1, "screens"
  job.onDone = function(ok, reply) if ok then F.handleRead("R0400", reply) end end
  D.q:enqueue(job)
end

function F.onScreens(reply)
  local list = P.parseScreens(reply)
  if not list or #list == 0 then return end
  local changed = (D.screens == nil or #D.screens ~= #list)
  if not changed then
    for i, sc in ipairs(list) do
      if D.screens[i].id ~= sc.id or D.screens[i].name ~= sc.name then changed = true end
    end
  end
  if changed then
    D.screens = list
    F.saveDriver()
    F.rebuildScreenList()
  end
  F.releaseScreenProbe()
end

-- R0405 only ever warns: a wrong screen never blocks control.
function F.readScreenOutput(class)
  local screen = F.screenId()
  local job = P.screenOutput(F.deviceId(), screen)
  job.class, job.retries, job.key = class, 1, "screen check"
  job.onDone = function(ok, reply, reason)
    if D.destroying or screen ~= F.screenId() then return end
    local before = D.screenOk
    if ok then
      D.screenOk = true
    elseif reason == "error" then
      D.screenOk = false
      u.log("warn", "Screen %d was not found on the H2 (R0405 answered Error)", screen + 1)
    end
    F.saveDriver()
    if D.screenOk == true then
      F.releaseScreenProbe()
      -- The screen is fixed now: an R0401 verdict reached while it was wrong is retried.
      if before == false and D.caps.R0401 == false then F.reopenProbe("R0401") end
    end
    F.updateStatus()
  end
  D.q:enqueue(job)
end

function F.readPresets(class, companion)
  local screen = F.screenId()
  local job = P.presetList(F.deviceId(), screen, companion)
  job.class, job.retries, job.key = class, 1, companion and "presets companion" or "presets"
  job.onDone = function(ok, reply, reason) F.onPresetList(screen, class, companion, ok, reply, reason) end
  D.q:enqueue(job)
end

function F.onPresetList(screen, class, companion, ok, reply, reason)
  if D.destroying or screen ~= F.screenId() then return end   -- tearing down / the Screen changed
  local list, complete = nil, false
  if ok then
    if reply._salvaged then
      list = P.salvagePresets(reply._salvaged)
      u.log("warn", "Preset list cut short: %d complete entries recovered", #list)
    else
      list = P.parsePresets(reply)
      complete = (list ~= nil)       -- no "presets" field at all: nothing usable, not complete
      list = list or {}
    end
  end

  if not companion then
    if not ok then
      if reason == "error" then F.setError(format("Preset list of screen %d: H2 answered Error", screen + 1)) end
      F.updateStatus()
      return
    end
    if complete and ROUND_COUNTS[#list] then
      -- A suspiciously round count may be one page: also try the Companion form.
      u.log("info", "R0600 returned exactly %d presets: also trying the paged form", #list)
      D.companion = { screen = screen, list = list, complete = complete }
      F.readPresets(class, true)
      return
    end
    F.applyPresets(screen, list, complete)
    return
  end

  -- Companion form: merge with the plain result (the plain names win).
  local base = D.companion
  D.companion = nil
  if not base or base.screen ~= screen then
    if ok then F.applyPresets(screen, list, complete) end
    return
  end
  if not ok then
    F.applyPresets(screen, base.list, base.complete)   -- the plain list is all there is
    return
  end
  local merged, seen = {}, {}
  for _, e in ipairs(base.list) do
    seen[e.id] = true
    merged[#merged + 1] = e
  end
  for _, e in ipairs(list) do
    if not seen[e.id] then
      seen[e.id] = true
      merged[#merged + 1] = e
    end
  end
  F.applyPresets(screen, merged, base.complete and complete)
end

function F.applyPresets(screen, list, complete)
  local before = D.pr:info()
  local changed = D.pr:setFromDiscovery(screen, list, complete)
  local info = D.pr:info()
  u.log("info", "Presets of screen %d: %d%s", screen + 1, info.count, info.complete and "" or " (partial)")
  if changed then
    if before.discovered then fireEvent("Preset List Changed") end
    F.rebuildLists()
  end
  F.showPreset()                        -- the current preset's name may have changed
  F.updateStatus()
end

-- REFRESH / Refresh Presets: screens too, as user jobs (they run while polling is paused).
function F.refresh()
  if D.ip == "" then
    out("No IP address: set the H2's address on the Network tab first")
    return
  end
  F.runDiscovery({ screens = true, class = "USER" })
end

---------------------------------------------------------------------------
-- R0401 screen state poll, trust check, external FTB changes
---------------------------------------------------------------------------

function F.pollState()
  if D.caps.R0401 ~= true or not D.online or D.paused then return end
  local job = P.screenState(F.deviceId(), F.screenId())
  job.class, job.retries, job.key = "POLL", 0, "state"
  job.onDone = function(ok, reply) if ok then F.handleRead("R0401", reply) end end
  D.q:enqueue(job)
end

function F.onScreenState(st)
  local t = now()
  local snap = D.s:snapshot()
  if D.restartPending and prop("After H2 Restart") == "Re-apply" then
    -- The H2 just restarted and Control4's state is about to be re-sent: what the
    -- restarted H2 shows now is not an outside change to adopt.
    return
  end
  if D.restartCheck then return end    -- maybe a freshly rebooted H2: wait for R0118's answer

  -- Brightness: ignored while a W0410 is pending and for 3 s after one.
  if st.brightness ~= nil and snap.outstanding.brightness == nil
      and (D.lastBrightnessWriteAt == nil or t - D.lastBrightnessWriteAt >= MS.BRIGHTNESS_IGNORE) then
    D.s:confirm({ brightness = st.brightness }, { source = "device" })
    D.cur.brightness = st.brightness
    F.showBrightness()
  end

  local black = P.isBlack(st.ftbBlackRaw, F.readInverted())
  if black == nil or D.ftbUntrusted then return end
  if D.identify or t < D.ignoreFtbUntil then return end
  -- A W0409 queued or in flight, a black target waiting to be replayed or re-sent, or
  -- assumed commands about to be re-sent: the reading shows the wall BEFORE Control4's
  -- own change, not a change made outside Control4.
  if snap.outstanding.black ~= nil or snap.pending.black or snap.dirty.black or D.reassertSince then return end

  if D.ftbVerify then
    -- First reading after our own acknowledged W0409: it must agree.
    local expect = D.ftbVerify.black
    D.ftbVerify = nil
    if black == expect then
      if not D.ftbTrusted then
        u.log("info", "Screen state agrees with our own fade to black: FTB readback trusted")
        D.ftbTrusted = true
        F.saveDriver()
      end
      D.ftbDisagree = 0
      D.s:confirm({ black = black }, { source = "device" })
      D.cur.black, D.cur.blackSource = black, "device"
    else
      D.ftbDisagree = D.ftbDisagree + 1
      u.log("warn", "Screen state reads %s right after the H2 acknowledged %s (%d)",
        black and "black" or "picture", expect and "black" or "picture", D.ftbDisagree)
      -- Suspect from now on: no outside change is reported until a later check agrees.
      D.ftbTrusted = false
      if D.ftbDisagree >= 2 then
        D.ftbUntrusted = true
        F.setError("Screen state disagrees with fade to black: FTB readback ignored (check FTB Read Polarity)")
      end
      F.saveDriver()
    end
    F.updateStatus()
    return
  end

  if not D.ftbTrusted then
    -- Not verified against one of our own W0409s yet (or a check just disagreed): the
    -- meaning of Ftb.enable on this unit is not established, so nothing is adopted.
    u.log("debug", "Screen state reads %s (FTB readback not verified yet: ignored)", black and "black" or "picture")
    return
  end

  local prev = D.cur.black
  D.s:confirm({ black = black }, { source = "device" })
  D.cur.black, D.cur.blackSource = black, "device"
  if prev == nil then
    -- First knowledge, not a change: record it quietly.
    D.reportedBlack = black
    setVar("FTB_ACTIVE", black and "1" or "0")
  elseif prev ~= black then
    u.log("info", "Wall is %s: changed outside Control4", black and "black" or "showing a picture")
    F.reportBlack(black)
    if F.powerMode() == "Fade to Black" then F.reportPower(black and "OFF" or "ON", true) end
    F.saveState()
  end
  F.updateStatus()
end

---------------------------------------------------------------------------
-- Reconciler notifications -> Control4
---------------------------------------------------------------------------

function F.onStateNotify(kind, data)
  if D.destroying or type(data) ~= "table" then return end
  if kind == "preset" then
    F.onPresetDone(data)
  elseif kind == "ftb" then
    F.onFtbDone(data)
  elseif kind == "brightness" then
    F.onBrightnessDone(data)
  elseif kind == "failed" then
    F.onFailed(data)
  end
end

function F.onPresetDone(data)
  local n = data.value
  D.cur.preset, D.cur.presetSource = n, data.source
  F.showPreset()
  fireEvent("Preset Recalled")
  local ctx = type(data.context) == "table" and data.context or {}
  if F.superseded(ctx) then
    -- A newer selection (e.g. a "(none)" slot, reported at once) came after this one:
    -- its late ack must not move Control4 back to the older input.
    u.log("debug", "Preset %s acked for a selection that was since replaced: input not reported", tostring(n))
  elseif ctx.kind == "input" and isSlot(ctx.slot) then
    F.reportInput(ctx.slot)
  elseif ctx.kind == "recall" then
    local slot = F.slotForPreset(n)
    if slot then
      F.reportInput(slot)
      if ctx.select then F.selectRoomSource(slot) end
    end
  end
  F.checkPowerWait("preset", n)
  if data.source == "ack" then F.saveState() end
  F.updateStatus()
end

function F.onFtbDone(data)
  local black = data.value
  D.cur.black, D.cur.blackSource = black, data.source
  F.reportBlack(black)
  if data.source == "ack" then
    if D.caps.R0401 == true and not D.ftbUntrusted then
      D.ftbVerify = { black = black }
      F.pollState()
    end
    F.saveState()
  end
  F.checkPowerWait("black", black)
  F.updateStatus()
end

function F.onBrightnessDone(data)
  D.cur.brightness = data.value
  if data.source == "ack" then
    D.lastBrightnessWriteAt = now()
    D.brightnessErrors = 0
    F.saveState()
  end
  F.showBrightness()
end

local FIELD_TEXT = {
  preset = function(v) return format("Recall preset %s", tostring(v)) end,
  black = function(v) return v and "Fade to black" or "Fade up from black" end,
  brightness = function(v) return format("Brightness %s", tostring(v)) end,
}

function F.fieldText(f, value)
  return (FIELD_TEXT[f] or tostring)(value)
end

function F.onFailed(data)
  local f = data.field
  local ctx = type(data.context) == "table" and data.context or {}
  -- An "Error" to a recall or FTB may only mean "still starting up": where R0118 can
  -- tell, hold it until the H2 says it is ready (or not booting after all).
  if data.reason == "error" and (f == "preset" or f == "black") and not ctx.retried
      and F.deferForBoot(data) then
    return
  end
  F.reportFailure(data, true)
end

-- Report a failed command. allowRetry: an "Error" just after a reconnect may only mean
-- "still starting" (firmware without R0118): retry it once in 5 s instead.
function F.reportFailure(data, allowRetry)
  local f, reason = data.field, data.reason
  local what = F.fieldText(f, data.value)
  local ctx = type(data.context) == "table" and data.context or {}

  if allowRetry and reason == "error" and (f == "preset" or f == "black") and not ctx.retried
      and D.reconnectAt and now() - D.reconnectAt < MS.RECONNECT_WINDOW then
    u.log("warn", "%s: H2 answered Error shortly after reconnecting; retrying once in 5 s", what)
    local retryCtx = copyTable(ctx)
    retryCtx.retried = true
    local value, origin = data.value, data.origin
    startTimer("retry " .. f, MS.ERROR_RETRY, function()
      if D.s.target[f] == nil and not F.superseded(retryCtx) then
        D.s:setTarget({ [f] = value }, { dirty = true, origin = origin, context = retryCtx })
      end
    end)
    return
  end

  if f == "brightness" and reason == "error" then
    D.brightnessErrors = D.brightnessErrors + 1
    if D.brightnessErrors >= 2 and not D.brightnessDisabled then
      D.brightnessDisabled = true
      F.saveDriver()
      u.log("warn", "Two brightness errors: brightness commands disabled")
    end
  end

  local why
  if reason == "error" then
    why = "H2 answered Error"
  elseif reason == "timeout" then
    why = "no reply"
    if F.effectiveMode() == "Confirmed" and F.pendingLifetimeMs() > 0 then
      why = why .. " (kept pending until the H2 answers)"
    end
  else
    why = tostring(reason)
  end
  if f == "brightness" and D.brightnessDisabled then
    F.setError("Brightness not supported on this screen")
  else
    F.setError(format("%s: %s", what, why))
  end
  fireEvent("Command Failed")
  if reason == "error" and D.powerWait and D.powerWait.field == f then D.powerWait = nil end
  F.updateStatus()
end

---------------------------------------------------------------------------
-- Reporting to Control4
---------------------------------------------------------------------------

function F.reportInput(slot)
  notifyProxy("INPUT_CHANGED", { INPUT = tostring(INPUT_BASE + slot) })
  D.lastInput = slot
  F.saveDriver()
end

-- ON/OFF to the TV proxy. A Control4 power request is always answered (SPEC: "notify
-- OFF after the ack", also for a repeated OFF); onlyOnChange is for changes the driver
-- notices by itself (R0401 readings), which are reported only when they differ.
function F.reportPower(state, onlyOnChange)
  local p = (state == "ON") and "on" or "off"
  if onlyOnChange and D.power == p then return end
  local changed = D.power ~= p
  D.power = p
  notifyProxy(state)
  if changed then F.saveDriver() end
end

function F.reportBlack(black)
  setVar("FTB_ACTIVE", black and "1" or "0")
  if D.reportedBlack == black then return end
  D.reportedBlack = black
  if black then
    fireEvent("Fade To Black On")
  else
    fireEvent("Fade To Black Off")
  end
end

function F.checkPowerWait(field, value)
  local w = D.powerWait
  if w and w.field == field and w.value == value then
    D.powerWait = nil
    F.reportPower(w.state)
  end
end

-- Lowest-numbered rule for "Recall by number": lastInput if it maps to n, else the lowest slot.
function F.slotForPreset(n)
  if D.lastInput and F.slotMapping(D.lastInput) == n then return D.lastInput end
  for slot = 1, SLOTS do
    if F.slotMapping(slot) == n then return slot end
  end
  return nil
end

-- "Programming Recall Selects Room Source": select the source bound to the slot.
function F.selectRoomSource(slot)
  local src = F.boundSource(slot)
  local room = C4:RoomGetId()
  if not src or not room then return end
  -- The SET_INPUT Director sends back for this source is not a new request.
  D.dup = { n = slot, at = now() }
  u.log("info", "Selecting the source on Preset %d in the room", slot)
  C4:SendToDevice(room, "SELECT_VIDEO_DEVICE", { deviceid = src })
end

function F.setError(msg)
  local text = format("%s %s", clock(), msg)
  D.lastError = text
  u.log("warn", "%s", msg)
  setVar("LAST_ERROR", text)
  setProp("Last Error", text)
end

function F.showPreset()
  local n = D.cur.preset
  if n then
    setVar("CURRENT_PRESET_NUMBER", format("%d", n))
    setVar("CURRENT_PRESET_NAME", D.pr:nameOf(n) or "")
  else
    setVar("CURRENT_PRESET_NUMBER", "0")
    setVar("CURRENT_PRESET_NAME", "")
  end
  local src = D.cur.presetSource
  setVar("CURRENT_PRESET_CONFIRMED", (n and (src == "ack" or src == "device")) and "1" or "0")
end

function F.showBrightness()
  local b = D.cur.brightness
  setVar("BRIGHTNESS", b and format("%d", b) or "-1")
end

---------------------------------------------------------------------------
-- Setting targets (every Control4 request goes through here)
---------------------------------------------------------------------------

-- opts: origin, context, power ({state, field, value}: notify ON/OFF after that ack),
-- keepDup (the SET_INPUT path keeps its duplicate filter), dirty (default true).
function F.target(fields, opts)
  opts = opts or {}
  if D.identify then F.stopIdentify() end
  if not opts.keepDup and (fields.preset ~= nil or fields.black ~= nil) then D.dup = nil end
  local w = D.powerWait
  if opts.power then
    D.powerWait = opts.power
  elseif w and fields[w.field] ~= nil and fields[w.field] ~= w.value then
    D.powerWait = nil                  -- a newer request replaces what that power change waited for
  end
  return D.s:setTarget(fields, { dirty = opts.dirty ~= false, origin = opts.origin or "user",
                                 context = opts.context })
end

-- SET_INPUT (and NUMBER_n / INPUT_TOGGLE / stepping through slots): select layout slot n.
function F.selectSlot(n, withOn)
  if not isSlot(n) then
    u.log("warn", "Input %s ignored: only Preset 1-%d exist", tostring(n), SLOTS)
    return
  end
  local t = now()
  D.lastSetInputAt = t
  if D.dup and D.dup.n == n and t - D.dup.at < MS.DUPLICATE then
    u.log("debug", "Preset %d selected again within 2 s: ignored", n)
    if withOn then F.powerOnUnblack() end
    return
  end
  D.dup = { n = n, at = t }
  D.lastRequested = n
  local mode = F.powerMode()
  local power = nil
  if mode == "Do Nothing" then
    if withOn then F.reportPower("ON") end
  elseif withOn or D.power ~= "on" then
    power = { state = "ON", field = "black", value = false }
  end
  local p = F.slotMapping(n)
  local ctx = { kind = "input", slot = n, gen = F.nextSelection() }
  u.log("info", "Preset %d selected: %s", n, p and ("H2 preset " .. p) or "(none), un-black only")
  if p then
    F.target({ preset = p, black = false }, { origin = "user", keepDup = true, power = power, context = ctx })
  else
    F.reportInput(n)                   -- "(none)": report the input right away
    F.target({ black = false }, { origin = "user", keepDup = true, power = power, context = ctx })
  end
end

-- A new selection (slot, recall by number, stand-alone ON recall): every earlier one
-- still waiting for its ack is superseded and will not report its input.
function F.nextSelection()
  D.selGen = D.selGen + 1
  return D.selGen
end

-- An ON whose SET_INPUT was a duplicate (or arrived just before it): make sure the
-- picture is up and report ON after that.
function F.powerOnUnblack()
  if F.powerMode() == "Do Nothing" then
    F.reportPower("ON")
    return
  end
  F.target({ black = false }, { origin = "power", keepDup = true,
                               power = { state = "ON", field = "black", value = false } })
end

function F.onProxyOn()
  if D.timers.onHold then return end   -- already holding an ON
  if D.lastSetInputAt and now() - D.lastSetInputAt < MS.ON_AFTER_SET_INPUT then
    F.powerOnUnblack()                 -- SET_INPUT came first: this ON belongs to it
    return
  end
  startTimer("onHold", MS.ON_HOLD, function() F.standaloneOn() end)
end

-- ON with no SET_INPUT in the 300 ms hold (scene, power key...).
function F.standaloneOn()
  local mode = F.powerMode()
  if mode == "Do Nothing" then
    F.reportPower("ON")
    return
  end
  local p = PR.parseItem(prop("Power On Preset"))      -- nil for "(last used)"
  if not p and D.lastInput then p = F.slotMapping(D.lastInput) end
  local fields = { black = false }
  local ctx = nil
  if p then
    fields.preset = p
    ctx = { kind = "recall", gen = F.nextSelection() }
  end
  u.log("info", "Power on: %s, then picture", p and ("recall H2 preset " .. p) or "no preset to recall")
  F.target(fields, { origin = "power", context = ctx,
                     power = { state = "ON", field = "black", value = false } })
end

function F.onProxyOff()
  stopTimer("onHold")
  local mode = F.powerMode()
  if mode == "Do Nothing" then
    F.reportPower("OFF")
    return
  end
  if mode == "Recall Preset" then
    local p = PR.parseItem(prop("Power Off Preset"))
    if p then
      u.log("info", "Power off: recall H2 preset %d", p)
      F.target({ preset = p }, { origin = "power", context = { kind = "power" },
                                 power = { state = "OFF", field = "preset", value = p } })
      return
    end
    u.log("warn", "Power Off Behavior is Recall Preset but no Power Off Preset is set: fading to black")
  end
  u.log("info", "Power off: fade to black")
  F.target({ black = true }, { origin = "power", power = { state = "OFF", field = "black", value = true } })
end

-- Recall by number (programming, favorites, remote stepping). stage = never un-black.
function F.recallNumber(p, origin, stage)
  p = tonumber(p)
  if not p or p < 1 or p > 2000 or p ~= floor(p) then
    u.log("warn", "Recall: '%s' is not a preset number (1-2000)", tostring(p))
    return
  end
  local fields = { preset = p }
  if not stage and prop("Programming Recall Clears Blackout") ~= "No" then fields.black = false end
  local select = (not stage) and prop("Programming Recall Selects Room Source") == "Yes"
  if D.pr:exists(p) == false then u.log("warn", "Preset %d is not on the H2's preset list", p) end
  u.log("info", "%s H2 preset %d", stage and "Stage" or "Recall", p)
  F.target(fields, { origin = origin, context = { kind = "recall", select = select, gen = F.nextSelection() } })
end

-- Next mapped slot (1..Presets In Use) after `from` in direction dir (+1/-1), wrapping.
function F.nextMappedSlot(from, dir)
  local inUse = F.presetsInUse()
  from = tonumber(from) or 0
  if from < 1 or from > inUse then from = (dir > 0) and 0 or (inUse + 1) end
  for i = 1, inUse do
    local k = ((from - 1 + dir * i) % inUse) + 1
    if F.slotMapping(k) then return k end
  end
  return nil
end

function F.toggleInput()
  local slot = F.nextMappedSlot(D.lastRequested or D.lastInput or 0, 1)
  if slot then
    F.selectSlot(slot, false)
  else
    u.log("info", "Input toggle: no Preset input has a layout")
  end
end

-- CH/PRESET up/down and Step Preset: Favorites, else the mapped slots. 1 step per 250 ms.
function F.step(dir)
  local t = now()
  if D.lastStepAt and t - D.lastStepAt < MS.STEP then
    u.log("debug", "Step ignored (at most one step per 250 ms)")
    return
  end
  D.lastStepAt = t
  local favs = F.favorites()
  if #favs == 0 then
    local slot = F.nextMappedSlot(D.lastRequested or D.lastInput or 0, dir)
    if slot then F.selectSlot(slot, false) end
    return
  end
  local cur = D.s.target.preset or D.cur.preset
  local pos = nil
  if D.favPos and favs[D.favPos] == cur then
    pos = D.favPos
  else
    for i, f in ipairs(favs) do
      if f == cur then pos = i break end
    end
  end
  pos = pos or D.favPos
  if pos == nil or pos > #favs then pos = (dir > 0) and 0 or (#favs + 1) end
  local nextPos = ((pos - 1 + dir) % #favs) + 1
  D.favPos = nextPos
  F.recallNumber(favs[nextPos], "user", false)
end

function F.favorite(i)
  local favs = F.favorites()
  if not favs[i] then
    u.log("info", "Favorite %d is not set", i)
    return
  end
  D.favPos = i
  F.recallNumber(favs[i], "user", false)
end

function F.setFadeToBlack(state)
  local black
  if state == "Black" then
    black = true
  elseif state == "Picture" then
    black = false
  elseif state == "Toggle" then
    local cur = D.s.target.black
    if cur == nil then cur = D.cur.black end
    black = not cur
  else
    u.log("warn", "Set Fade To Black: unknown state '%s'", tostring(state))
    return
  end
  F.target({ black = black }, { origin = "program" })
end

function F.brightnessAllowed()
  if D.brightnessDisabled then
    F.setError("Brightness not supported on this screen")
    return false
  end
  return true
end

function F.currentBrightness()
  local b = D.s.target.brightness
  if b == nil then b = D.s.confirmed.brightness end
  if b == nil then b = D.cur.brightness end
  return b
end

function F.setBrightness(level)
  level = tonumber(level)
  if not level or not F.brightnessAllowed() then return end
  level = floor(level + 0.5)
  if level < 0 then level = 0 elseif level > 100 then level = 100 end
  F.target({ brightness = level }, { origin = "program" })
end

function F.stepBrightness(direction, amount)
  amount = tonumber(amount) or 10
  local base = F.currentBrightness()
  if base == nil then
    base = 100                          -- unknown (no R0401): assume the H2's default
    u.log("info", "Brightness unknown: stepping from 100")
  end
  F.setBrightness(base + ((direction == "Down") and -amount or amount))
end

function F.saveBrightness()
  if not F.brightnessAllowed() then return end
  local level = F.currentBrightness()
  if level == nil then
    F.setError("Save Brightness: brightness unknown (set it first)")
    return
  end
  local job = P.saveBrightness(F.deviceId(), F.screenId(), level)
  job.class, job.key, job.retries = "USER", "save brightness", F.commandRetries()
  job.onDone = function(ok, reply, reason)
    if ok then
      u.log("info", "Brightness %d saved on the H2", level)
    elseif reason == "error" or reason == "timeout" then    -- ("replaced": a newer Save is queued)
      F.setError(format("Save brightness %d: %s", level, reason == "error" and "H2 answered Error" or "no reply"))
      fireEvent("Command Failed")
    end
  end
  D.q:enqueue(job)
end

---------------------------------------------------------------------------
-- Identify (FTB blink, then restore)
---------------------------------------------------------------------------

function F.sendFtbDirect(black)
  local job = P.ftb(F.deviceId(), F.screenId(), P.ftbTypeFor(black, F.writeInverted()))
  job.class, job.key, job.retries = "USER", "identify", 1
  D.q:enqueue(job)
end

function F.identifyStep()
  local idf = D.identify
  if not idf then return end
  idf.i = idf.i + 1
  local black = idf.steps[idf.i]
  if black == nil then
    F.sendFtbDirect(idf.prior)          -- restore the state before the blink
    D.identify = nil
    D.ignoreFtbUntil = now() + MS.FTB_READ_QUIET
    out("Identify finished: wall restored to %s", idf.prior and "black" or "picture")
    return
  end
  F.sendFtbDirect(black)
  startTimer("identify", MS.IDENTIFY_STEP, function() F.identifyStep() end)
end

-- A new request during Identify wins: stop blinking (no restore needed).
function F.stopIdentify()
  stopTimer("identify")
  D.identify = nil
  D.ignoreFtbUntil = now() + MS.FTB_READ_QUIET
end

---------------------------------------------------------------------------
-- Status properties, lists and visibility
---------------------------------------------------------------------------

function F.connectionText()
  if D.ip == "" then return "Not configured" end
  local text
  if D.autoOptimistic then
    text = "Sending - no replies (check UDP Transport)"
  elseif F.effectiveMode() == "Optimistic" then
    text = format("Optimistic mode - %s", D.lastRxAt and ("last reply " .. clock(D.lastRxAt)) or "no replies yet")
  elseif D.online then
    text = D.rtt and format("Online %s (%d ms)", D.ip, D.rtt) or format("Online %s", D.ip)
  elseif D.online == false then
    text = "Offline since " .. clock(D.offlineSince)
  elseif not D.everRx and D.sentSinceConfig >= 3 then
    if D.proven[F.replyPathKey()] then
      text = format("No reply from %s yet", D.ip)   -- this path worked before: the H2 is off or away
    else
      text = "Sending - no replies (check UDP Transport)"
    end
  else
    text = "Connecting to " .. D.ip
  end
  if D.paused then text = text .. " (polling paused)" end
  return text
end

function F.capsText()
  local any = D.probing ~= nil
  local parts = {}
  for _, c in ipairs(PROBES) do
    local v = D.caps[c]
    if v ~= nil then any = true end
    parts[#parts + 1] = format("%s: %s", PROBE_LABELS[c], v == true and "yes" or (v == false and "no" or "?"))
  end
  if not any then return "Unknown" end
  if D.brightnessDisabled then parts[#parts + 1] = "Brightness: no" end
  return concat(parts, SEP)
end

function F.discoveredText()
  local info = D.pr:info()
  if not info.discovered then return "None yet" end
  local at = info.t and (" at " .. clock(info.t)) or ""
  if info.complete then
    return format("%d presets (screen %d)%s", info.count, info.screenId + 1, at)
  end
  return format("partial (%d) (screen %d)%s", info.count, info.screenId + 1, at)
end

function F.currentPresetText()
  local n = D.cur.preset
  if not n then return "Unknown" end
  local src = D.cur.presetSource
  return format("%s (%s)", D.pr:displayOf(n), (src == "ack" or src == "device") and "confirmed" or "assumed")
end

function F.wallText()
  local b, src = D.cur.black, D.cur.blackSource
  if b == nil or src == "unknown" then return "Unknown" end
  return format("%s (%s)", b and "Black" or "Picture", (src == "ack" or src == "device") and "confirmed" or "assumed")
end

function F.checklistItems()
  local items = {}
  local function add(s) items[#items + 1] = s end
  if D.ip == "" then
    add("No IP address (set it on the Network tab)")
  else
    if D.online == false then add("H2 offline since " .. clock(D.offlineSince)) end
    if not D.everRx and D.sentSinceConfig >= 3 then
      if D.proven[F.replyPathKey()] then
        add("No reply from the H2 yet (check its power and network)")
      else
        add("Sending - no replies (check UDP Transport)")
      end
    end
  end
  if D.screenOk == false then add(format("Screen %d not found on the H2", F.screenId() + 1)) end
  local inUse = F.presetsInUse()
  local bound = D.bound or {}
  for n = 1, inUse do
    local mapped = F.slotMapping(n)
    if mapped and not bound[n] then
      add(format("Preset %d has a layout but no source bound", n))
    elseif bound[n] and not mapped then
      add(format("Preset %d has a source bound but its layout is (none)", n))
    end
  end
  local _, records = D.pr:checklist({ slots = inUse })
  for _, r in ipairs(records) do
    if r.kind ~= "undiscovered" or D.online then add(r.text) end
  end
  if F.powerMode() == "Recall Preset" and not PR.parseItem(prop("Power Off Preset")) then
    add("Power Off Preset not set (Room Off fades to black)")
  end
  if D.ftbUntrusted then add("Screen state disagrees with fade to black (check FTB Read Polarity)") end
  return items
end

function F.presetMapText()
  local parts = {}
  local bound = D.bound or {}
  for n = 1, F.presetsInUse() do
    local p = F.slotMapping(n)
    parts[#parts + 1] = format("P%d [%s] -> %s", n, bound[n] and bound[n].name or NO_SOURCE,
      p and D.pr:displayOf(p) or PR.NONE)
  end
  return concat(parts, SEP)
end

function F.updateStatus()
  if not D.started then return end
  setProp("Connection Status", F.connectionText())
  setProp("Capabilities", F.capsText())
  setProp("Presets Discovered", F.discoveredText())
  setProp("Current Preset", F.currentPresetText())
  setProp("Wall State", F.wallText())
  local items = F.checklistItems()
  setProp("Setup Checklist", #items > 0 and concat(items, SEP) or "All good")
  setProp("Preset Map", F.presetMapText())
end

-- One DYNAMIC_LIST: the special entry, then the presets; the stored value is always
-- spliced in (Control4 requires the current value to be in the list).
function F.updateList(name, special)
  local current = prop(name)
  if current == "" or (current ~= special and not PR.parseItem(current)) then current = special end
  local extra = (current ~= special) and current or nil
  local items = D.pr:items(extra)
  local list = special
  if #items > 0 then list = special .. "," .. concat(items, ",") end
  C4:UpdatePropertyList(name, list, current)
end

function F.rebuildScreenList()
  local items = {}
  if D.screens and #D.screens > 0 then
    for _, sc in ipairs(D.screens) do
      items[#items + 1] = PR.display(sc.id + 1, sc.name ~= "" and sc.name or nil)
    end
  else
    for i = 1, 16 do items[#items + 1] = tostring(i) end
  end
  local current = prop("Screen")
  if current == "" or not U.leadingInt(current) then current = items[1] end
  local found = false
  for _, it in ipairs(items) do
    if it == current then found = true break end
  end
  if not found then
    items[#items + 1] = current
    local order = {}
    for i, it in ipairs(items) do order[it] = i end
    table.sort(items, function(a, b)
      local na, nb = U.leadingInt(a) or 0, U.leadingInt(b) or 0
      if na ~= nb then return na < nb end
      return order[a] < order[b]
    end)
  end
  C4:UpdatePropertyList("Screen", concat(items, ","), current)
end

function F.rebuildLists()
  for n = 1, SLOTS do F.updateList(format("Preset %d Layout", n), PR.NONE) end
  F.updateList("Power Off Preset", PR.NONE)
  F.updateList("Power On Preset", PR.LAST_USED)
  F.rebuildScreenList()
end

function F.applyVisibility()
  local inUse = F.presetsInUse()
  for n = 1, SLOTS do
    C4:SetPropertyAttribs(format("Preset %d Layout", n), (n <= inUse) and 0 or 1)
  end
  C4:SetPropertyAttribs("Power Off Preset", (F.powerMode() == "Recall Preset") and 0 or 1)
end

function F.applyDebug()
  local on = prop("Debug Mode") == "On"
  u.setDebug(on)
  if on then
    if not D.timers.debugOff then
      startTimer("debugOff", MS.DEBUG_OFF, function()
        u.log("info", "Debug Mode turned off after 10 hours")
        u.setDebug(false)
        C4:UpdateProperty("Debug Mode", "Off")
      end)
    end
  else
    stopTimer("debugOff")
  end
end

---------------------------------------------------------------------------
-- Polling control
---------------------------------------------------------------------------

function F.pausePolling()
  D.paused = true
  D.q:pause(true)
  startTimer("pauseResume", MS.PAUSE, function() F.resumePolling(true) end)
  out("Polling paused for 2 hours (Resume Polling to restart it now)")
  F.updateStatus()
end

function F.resumePolling(auto)
  stopTimer("pauseResume")
  if not D.paused then return end
  D.paused = false
  D.missed = 0
  D.q:pause(false)
  F.scheduleHeartbeat(MS.CONFIRM_HEARTBEAT)
  out("Polling resumed%s", auto and " (2 hours elapsed)" or "")
  F.updateStatus()
end

-- Every 60 s: R0401 (where supported), plus a refresh of the binding-based status.
function F.minuteTick()
  F.refreshBindings()
  if not D.gate and not D.identify then F.pollState() end
  F.updateStatus()
end

function F.refreshTick()
  if D.online and not D.paused and not D.gate then F.runDiscovery({ class = "POLL" }) end
end

---------------------------------------------------------------------------
-- Actions (Composer Actions tab: ExecuteCommand("LUA_ACTION", {ACTION = ...}))
---------------------------------------------------------------------------

function F.nextTransport()
  local cur = prop("UDP Transport")
  for i, m in ipairs(T.MODES) do
    if m == cur then return T.MODES[(i % #T.MODES) + 1] end
  end
  return T.MODES[2]
end

function F.testConnection()
  if D.ip == "" then
    out("Test Connection: no IP address (set it on the Network tab)")
    return
  end
  out("Test Connection: sending R0103 to %s via %s", D.ip, D.t:describe())
  local job = P.connector(F.deviceId(), 0, 0)
  job.class, job.retries, job.key = "USER", 0, "test"
  job.onDone = function(ok, reply, reason)
    if reply ~= nil then
      local rtt = now() - (job.sentAt or now())
      D.rtt = rtt
      out("Test Connection: %s replied in %d ms (ack %s)", D.ip, rtt, tostring(P.ackOf(reply) or "none"))
    elseif reason == "timeout" then
      local c = D.t:counters()
      local msg
      if (c.received or 0) == 0 then
        msg = format("Test Connection: no reply from %s. %d datagram(s) sent, none received. Check the IP "
          .. "address and that UDP port 6000 is open, then set UDP Transport to '%s' and test again.",
          D.ip, c.sent or 0, F.nextTransport())
      else
        msg = format("Test Connection: no reply from %s (last reply %s). Check the H2's power and network.",
          D.ip, D.lastRxAt and clock(D.lastRxAt) or "never")
      end
      out("%s", msg)
      F.setError(msg)
    else
      out("Test Connection: not sent (%s)", tostring(reason))
    end
    F.updateStatus()
  end
  D.q:enqueue(job)
end

function F.identify()
  if D.identify then
    out("Identify is already running")
    return
  end
  local prior = D.s.target.black
  if prior == nil then prior = D.cur.black end
  if prior == nil then prior = false end
  out("Identify: blinking fade to black on screen %d", F.screenId() + 1)
  D.identify = { prior = prior, steps = { true, false, true, false }, i = 0 }
  F.identifyStep()
end

local function kv(t)
  if type(t) ~= "table" then return tostring(t) end
  local keys = {}
  for k in pairs(t) do keys[#keys + 1] = k end
  table.sort(keys, function(a, b) return tostring(a) < tostring(b) end)
  local parts = {}
  for _, k in ipairs(keys) do
    local v = t[k]
    if type(v) ~= "table" and type(v) ~= "function" then parts[#parts + 1] = tostring(k) .. "=" .. tostring(v) end
  end
  return concat(parts, " ")
end

function F.printDiagnostics()
  local version = C4:GetVersionInfo()
  out("Diagnostics at %s", os.date("%Y-%m-%d %H:%M:%S", floor(now() / 1000)))
  out("  Driver version %s, Control4 OS %s", C4:GetDriverConfigInfo("version") or "?",
    type(version) == "table" and tostring(version.version) or "?")
  out("  Transport: %s", D.t:describe())
  out("  Transport counters: %s", kv(D.t:counters()))
  out("  Queue: %s", kv(D.q:stats()))
  out("  Link: online=%s mode=%s sendsSinceReply=%d missedHeartbeats=%d lastReply=%s paused=%s",
    tostring(D.online), F.effectiveMode(), D.sendsSinceRx, D.missed,
    D.lastRxAt and clockMs(D.lastRxAt) or "never", tostring(D.paused))
  out("  Capabilities: %s", F.capsText())
  out("  Gate: %s", D.gate and kv(D.gate) or "none")
  local snap = D.s:snapshot()
  out("  Target: %s", kv(snap.target))
  out("  Confirmed: %s (source %s)", kv(snap.confirmed), kv(snap.source))
  out("  Pending: %s  Outstanding: %s", kv(snap.pending), kv(snap.outstanding))
  out("  FTB readback: %s (disagreements %d)",
    D.ftbUntrusted and "ignored" or (D.ftbTrusted and "trusted" or "not verified yet"), D.ftbDisagree)
  out("  Brightness commands: %s", D.brightnessDisabled and "disabled" or "enabled")
  out("  Presets: %s", F.discoveredText())
  out("  Setup Checklist: %s", prop("Setup Checklist"))
  out("  Last error: %s", D.lastError ~= "" and D.lastError or "none")
  out("  Last 20 packets:")
  for _, h in ipairs(D.q:history()) do
    out("    %s %s %s%s%s%s", clockMs(h.t), tostring(h.dir), tostring(h.cmd or "?"),
      h.ack and (" ack=" .. tostring(h.ack)) or "", h.bytes and format(" %d B", h.bytes) or "",
      h.note and (" (" .. tostring(h.note) .. ")") or "")
  end
end

function F.printPresets()
  out("Presets of screen %d: %s", F.screenId() + 1, F.discoveredText())
  for _, e in ipairs(D.pr:list()) do out("  %s", e.text) end
  for n = 1, SLOTS do
    local p = F.slotMapping(n)
    out("  Preset %d Layout -> %s", n, p and D.pr:displayOf(p) or PR.NONE)
  end
end

function F.clearCache()
  D.pr:clear(false)                    -- preset lists (the slot map is the dealer's)
  D.s:restore({})                      -- saved wall state
  u.persistSet(KEY_STATE, nil)
  D.cur = {}
  D.reportedBlack = nil
  D.caps = {}
  D.probing = nil
  D.screens = nil
  D.screenOk = nil
  D.brightnessDisabled, D.brightnessErrors = false, 0
  D.ftbTrusted, D.ftbUntrusted, D.ftbDisagree, D.ftbVerify = false, false, 0, nil
  F.saveDriver()
  F.rebuildLists()
  F.showPreset()
  F.showBrightness()
  setVar("FTB_ACTIVE", "0")
  if D.online then F.startProbes() end   -- capabilities are part of the cache
  F.updateStatus()
  out("Cached H2 data cleared. Run Refresh Presets and Screens to read the preset list again.")
end

function F.rawCommand(params)
  local allow = prop("Allow Raw Commands")
  if allow ~= "Read Only" and allow ~= "All Except Destructive" then
    out("Send Raw Command is disabled (Allow Raw Commands = No)")
    return
  end
  local json = params.JSON
  if type(json) ~= "string" or U.trim(json) == "" then
    out("Send Raw Command: enter one H2 JSON command, e.g. [{\"cmd\":\"R0103\",\"param0\":0,\"param1\":0,\"param2\":0}]")
    return
  end
  local r = P.raw(json)
  if not r.cmd then
    out("Send Raw Command: no \"cmd\" found in %s", json)
    return
  end
  for _, c in ipairs(r.cmds) do
    if BLOCKED_RAW[c] then
      out("Send Raw Command: %s is always blocked (factory reset / preset save or clear)", c)
      return
    end
  end
  if allow == "Read Only" and r.kind ~= "read" then
    out("Send Raw Command: only read commands (R...) are allowed (Allow Raw Commands = Read Only)")
    return
  end
  out("Send Raw Command: %s", r.payload)
  local job = { cmd = r.cmd, payload = r.payload, kind = r.kind, screenId = r.screenId,
                class = "USER", retries = 0, key = "raw" }
  job.onDone = function(ok, reply, reason)
    if reply ~= nil then
      out("Raw %s reply: %s", r.cmd, tostring(D.lastDatagram))
    else
      out("Raw %s: %s", r.cmd, tostring(reason))
    end
  end
  D.q:enqueue(job)
end

function F.reprobe()
  D.brightnessDisabled, D.brightnessErrors = false, 0
  D.ftbTrusted, D.ftbUntrusted, D.ftbDisagree, D.ftbVerify = false, false, 0, nil
  F.saveDriver()
  if D.ip == "" then
    out("Re-probe: no IP address (set it on the Network tab)")
    return
  end
  out("Re-probing capabilities")
  D.reconnectAt = D.reconnectAt or now()
  F.startProbes()
end

local ACTIONS = {
  REFRESH = function() F.refresh() end,
  REPROBE = function() F.reprobe() end,
  TEST_CONNECTION = function() F.testConnection() end,
  IDENTIFY = function() F.identify() end,
  PRINT_PRESETS = function() F.printPresets() end,
  PRINT_DIAGNOSTICS = function() F.printDiagnostics() end,
  PAUSE_POLLING = function() F.pausePolling() end,
  RESUME_POLLING = function() F.resumePolling(false) end,
  CLEAR_CACHE = function() F.clearCache() end,
  RAW_COMMAND = function(params) F.rawCommand(params) end,
}

---------------------------------------------------------------------------
-- Programming commands (driver.xml <commands>)
---------------------------------------------------------------------------

local COMMANDS = {
  ["Recall Preset"] = function(params) F.recallNumber(U.leadingInt(params.Preset), "program", false) end,
  ["Recall Preset Number"] = function(params) F.recallNumber(params.Number, "program", false) end,
  ["Stage Preset"] = function(params) F.recallNumber(U.leadingInt(params.Preset), "stage", true) end,
  ["Step Preset"] = function(params) F.step(params.Direction == "Previous" and -1 or 1) end,
  ["Set Fade To Black"] = function(params) F.setFadeToBlack(params.State) end,
  ["Set Brightness"] = function(params) F.setBrightness(params.Level) end,
  ["Step Brightness"] = function(params) F.stepBrightness(params.Direction, params.Amount) end,
  ["Save Brightness"] = function() F.saveBrightness() end,
  ["Refresh Presets"] = function() F.refresh() end,
}

---------------------------------------------------------------------------
-- TV proxy commands (binding 5001), with the aliases real remotes send
---------------------------------------------------------------------------

local PROXY_COMMANDS = {
  ON = function() F.onProxyOn() end,
  OFF = function() F.onProxyOff() end,
  SET_INPUT = function(params)
    local n = tonumber(params.INPUT)
    if not n then
      u.log("warn", "SET_INPUT without a usable INPUT (%s)", tostring(params.INPUT))
      return
    end
    n = n % 1000
    if not isSlot(n) then
      u.log("warn", "SET_INPUT %s ignored: only Preset 1-%d exist", tostring(params.INPUT), SLOTS)
      return
    end
    local withOn = D.timers.onHold ~= nil
    stopTimer("onHold")
    F.selectSlot(n, withOn)
  end,
}

local function toggle() F.toggleInput() end
local function up() F.step(1) end
local function down() F.step(-1) end
for _, name in ipairs({ "INPUT_TOGGLE", "PULSE_INPUT", "TV_VIDEO" }) do PROXY_COMMANDS[name] = toggle end
for _, name in ipairs({ "PULSE_CH_UP", "PULSE_CHANNEL_UP", "PRESET_UP" }) do PROXY_COMMANDS[name] = up end
for _, name in ipairs({ "PULSE_CH_DOWN", "PULSE_CHANNEL_DOWN", "PRESET_DOWN" }) do PROXY_COMMANDS[name] = down end
for i, letter in ipairs({ "A", "B", "C", "D" }) do
  PROXY_COMMANDS["PROGRAM_" .. letter] = function() F.favorite(i) end
end
for n = 1, SLOTS do
  PROXY_COMMANDS["NUMBER_" .. n] = function() F.selectSlot(n, false) end
end

function F.dispatchProxy(cmd, params, nested)
  if cmd == "PASSTHROUGH" then
    local inner = params.PASSTHROUGH_COMMAND
    if not nested and type(inner) == "string" and inner ~= "" then
      F.dispatchProxy(inner, params, true)
    end
    return
  end
  local fn = PROXY_COMMANDS[cmd]
  if fn then
    u.log("debug", "Proxy command %s", tostring(cmd))
    fn(params)
  else
    u.log("debug", "Proxy command %s ignored", tostring(cmd))
  end
end

---------------------------------------------------------------------------
-- Property changes
---------------------------------------------------------------------------

function F.resetFtbTrust()
  D.ftbTrusted, D.ftbUntrusted, D.ftbDisagree, D.ftbVerify = false, false, 0, nil
  F.saveDriver()
  F.updateStatus()
end

-- Discovery after a Screen / Device ID change: now when the H2 is up and ready,
-- else once it is (goOnline, the restart check or the R0118 gate pick it up).
function F.rediscoverWhenReady(probes, screens)
  if D.online and not D.gate and not D.restartCheck then
    if probes then F.startProbes() end
    F.runDiscovery({ screens = screens, class = "POLL" })
    return
  end
  local r = D.rediscover or {}
  r.probes = r.probes or probes
  r.screens = r.screens or screens
  D.rediscover = r
end

-- The Screen changed: every verdict about the old screen is dropped.
function F.onScreenChanged()
  D.screenOk = nil
  D.companion = nil
  D.brightnessDisabled, D.brightnessErrors = false, 0
  D.ftbTrusted, D.ftbUntrusted, D.ftbDisagree, D.ftbVerify = false, false, 0, nil
  -- What the driver knows about the wall (preset, black, brightness) was the old screen's.
  D.s:markUnknown()
  D.cur.presetSource, D.cur.blackSource = "unknown", "unknown"
  F.saveDriver()
  F.rebuildLists()
  F.showPreset()
  F.reopenProbe("R0401")                -- an Error on the old screen says nothing about R0401
  F.rediscoverWhenReady(false, false)
  F.pollState()
end

local PROPERTY_HANDLERS = {
  ["Debug Mode"] = function() F.applyDebug() end,
  ["Screen"] = function()
    if D.pr:setScreen(F.screenId()) then F.onScreenChanged() end
    F.updateStatus()
  end,
  ["Presets In Use"] = function()
    F.applyVisibility()
    F.updateStatus()
  end,
  ["Favorites"] = function() D.favPos = nil end,
  ["Power Off Behavior"] = function()
    F.applyVisibility()
    F.updateStatus()
  end,
  ["Power Off Preset"] = function() F.updateStatus() end,
  ["Power On Preset"] = function() F.updateStatus() end,
  ["Device ID"] = function() F.rediscoverWhenReady(true, true) end,
  ["Poll Interval (s)"] = function() if D.online then F.scheduleHeartbeat() end end,
  ["Command Timeout (ms)"] = function() D.q:setOptions(F.queueOptions()) end,
  ["Command Retries"] = function() D.q:setOptions(F.queueOptions()) end,
  ["Post-Write Settle (ms)"] = function() D.q:setOptions(F.queueOptions()) end,
  ["Pending Command Lifetime (min)"] = function() D.s:setPendingLifetime(F.pendingLifetimeMs) end,
  ["UDP Transport"] = function() F.startTransport() end,
  ["Notification Mode"] = function()
    if prop("Notification Mode") ~= "Auto" then D.autoOptimistic = false end
    F.checkAutoMode()
    F.applyMode()
  end,
  ["FTB Write Polarity"] = function() F.resetFtbTrust() end,
  ["FTB Read Polarity"] = function() F.resetFtbTrust() end,
  ["Max Preset Number"] = function()
    if D.pr:setMaxPresetNumber(propNumber("Max Preset Number", PR.DEFAULT_MAX, 16, 2000)) then F.rebuildLists() end
  end,
}

function F.onLayoutChanged(n)
  D.pr:mapSet(n, prop(format("Preset %d Layout", n)))
  F.updateStatus()
end

---------------------------------------------------------------------------
-- Control4 entry points (the only globals this driver defines)
---------------------------------------------------------------------------

function OnDriverInit(driverInitType)
  -- Only AddVariable (fixed order), logging and local table setup here (SPEC section 2).
  for _, v in ipairs(VARIABLES) do
    C4:AddVariable(v[1], v[2], v[3], true, false)
  end
  -- D.vars stays empty: after a driver update a variable may still hold its old value,
  -- so OnDriverLateInit writes every variable once.
  u.log("info", "OnDriverInit (%s)", tostring(driverInitType))
end

function OnDriverLateInit(driverInitType)
  -- 1. Cancel every known timer (a driver update keeps the Lua state's timers alive),
  --    stop the old socket and start from a fresh runtime state: nothing of a previous
  --    run (heartbeat job, link state, gate...) may leak into this one. What must
  --    survive is reloaded from persistence below.
  u.cancelAllTimers()
  if D.t then pcall(D.t.stop, D.t) end
  D = newDriverState()
  math.randomseed(floor(C4:GetTime() % 1000000))

  F.buildStack()
  D.started = true
  F.applyDebug()
  u.log("info", "OnDriverLateInit (%s)", tostring(driverInitType))

  -- 2. Persisted state (wall target, lastInput, power, caches, slot map).
  F.loadPersisted()
  F.refreshBindings()

  -- 3. DYNAMIC_LISTs from the cache, with the stored values spliced in.
  F.rebuildLists()

  -- 4. Property visibility.
  F.applyVisibility()

  -- 5. Read-only status properties and the restored variables (no notifications).
  setProp("Driver Version", C4:GetDriverConfigInfo("version") or "")
  setProp("Last Error", "")
  setVar("ONLINE", "0")                 -- until two heartbeat replies arrive
  setVar("LAST_ERROR", "")
  F.showPreset()
  F.showBrightness()
  setVar("FTB_ACTIVE", D.cur.black and "1" or "0")
  F.announceLink()

  -- 6. Transport (if the Network tab has an IP), 7. first heartbeat 2-5 s later.
  F.startTransport()
  if D.ip ~= "" then
    F.scheduleHeartbeat(MS.FIRST_HEARTBEAT_MIN + floor(math.random() * MS.FIRST_HEARTBEAT_SPAN))
  end
  startTimer("minute", MS.STATE_POLL, function() F.minuteTick() end, true)
  startTimer("refresh", MS.REFRESH, function() F.refreshTick() end, true)
  F.updateStatus()

  if prop("Announce Power at Startup") == "Yes" and D.power then
    notifyProxy(D.power == "on" and "ON" or "OFF")
  end
end

function OnDriverDestroyed()
  D.destroying = true                   -- from here on no timer is armed (startTimer, queue)
  if D.started then
    D.q:clear("destroyed", true)        -- end every job without running its callbacks
    F.saveState()
    F.saveDriver()
    D.t:stop()
    D.started = false
  end
  -- Last, so nothing armed while tearing down can survive.
  u.cancelAllTimers()
  D.timers = {}
end

function OnPropertyChanged(strProperty)
  if not D.started then return end
  local n = tonumber(string.match(strProperty or "", "^Preset (%d) Layout$"))
  if n then
    F.onLayoutChanged(n)
    return
  end
  local fn = PROPERTY_HANDLERS[strProperty]
  if fn then fn() end
end

function ExecuteCommand(strCommand, tParams)
  if not D.started then return end
  tParams = tParams or {}
  if strCommand == "LUA_ACTION" then
    local fn = ACTIONS[tParams.ACTION]
    if fn then
      fn(tParams)
    else
      u.log("warn", "Unknown action %s", tostring(tParams.ACTION))
    end
    return
  end
  local fn = COMMANDS[strCommand]
  if fn then
    u.log("info", "Command %s", strCommand)
    fn(tParams)
  else
    u.log("debug", "Unknown command %s ignored", tostring(strCommand))
  end
end

function ReceivedFromProxy(idBinding, strCommand, tParams)
  if not D.started then return end
  if idBinding ~= PROXY_BINDING then
    u.log("debug", "Ignoring %s on binding %s", tostring(strCommand), tostring(idBinding))
    return
  end
  F.dispatchProxy(strCommand, tParams or {}, false)
end

function ReceivedFromNetwork(idBinding, nPort, strData, from)
  if not D.started then return end
  D.t:onNetworkData(idBinding, nPort, strData, from)
end

function OnConnectionStatusChanged(idBinding, nPort, strStatus)
  if not D.started then return end
  D.t:onConnectionStatus(idBinding, nPort, strStatus)
end

function OnNetworkBindingChanged(idBinding, bIsBound)
  if not D.started or idBinding ~= NET_BINDING then return end
  u.log("info", "Network binding changed (bound: %s)", tostring(bIsBound))
  F.startTransport()
end

function OnServerDataIn(nHandle, strData, strClientAddress, strPort, strIdentifier)
  if not D.started then return end
  D.t:onServerData(nHandle, strData, strClientAddress, strPort, strIdentifier)
end

function OnServerStatusChanged(nPort, strStatus, strIdentifier)
  if not D.started then return end
  D.t:onServerStatus(nPort, strStatus, strIdentifier)
end

-- DYNAMIC_LIST command parameters (OS 3.3+): "<n> - <name>" for Recall/Stage Preset.
function GetCommandParamList(commandName, paramName)
  if not D.started then return {} end
  if (commandName == "Recall Preset" or commandName == "Stage Preset") and paramName == "Preset" then
    return D.pr:items()
  end
  return {}
end
