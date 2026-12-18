--[[
  lib/queue.lua - stop-and-wait command queue for the NovaStar H2.

  The H2 runs one command at a time and silently ignores anything that arrives
  while it is busy, so exactly one command is ever in flight. Every send gets a
  timeout; writes are retried on a spaced schedule; an "Ok" that lands just after
  a timeout is still accepted (late-ack grace) instead of re-sending the command.

  This module makes no Control4 calls and does not require h2proto: the transport,
  the timers, the clock and (optionally) h2proto's reply readers are injected.

  Q.new(opts)
    opts.send(payload) -> bool        transmit one datagram (transport:send)
    opts.timer(ms, fn) -> handle      one-shot timer; handle:Cancel() (util.timer)
    opts.now() -> ms                  clock (C4:GetTime)
    opts.log(level, fmt, ...)         optional logger (util.log)
    opts.shapeOf(obj) -> cmd|nil      optional: guess the cmd of a reply that has none
                                      (h2proto's P.shapeOf)
    opts.matcher(job, obj) -> bool|nil  optional: full matching override (nil = default rule)
    opts.cmdOf(obj) / opts.ackOf(obj) optional: reply readers (default: trimmed,
                                      case-insensitive "cmd" / "ack" lookups)
    timeoutMs (1000)  retryDelays ({1000, 1500, 2500})  lateGraceMs (400)  gapMs (100)
    settleMs (100)    pollQuietMs (2000)  maxDepth (20)  retries (2 = default for USER jobs)
    busyHintMs ({})   {[cmd] = ms}: how long the unit stays busy after it ACCEPTED that
                      write ("Ok"); the next job of ANY class waits at least this long
    busyMissMs (1000) a job sent this soon after an accepted write that then times out was
                      most likely ignored by a busy unit: it gets one extra attempt after
                      busyRetryMs (300) that does not count against its retries (0 = off)

  q:enqueue(job) -> job                the same table, now also the handle
    job.cmd, job.payload, job.class ("USER" | "POLL"), job.key (coalesce key or nil),
    job.retries (default: opts.retries for USER, 0 for POLL), job.screenId,
    job.kind ("read" | "write"; derived from the cmd when absent), job.timeoutMs (optional),
    job.match(obj) -> bool|nil (optional per-job matcher),
    job.onDone(ok, replyObj|nil, reason)  reason: "ok" "error" "timeout" "dropped" "replaced"
                                          (or the reason given to q:clear / job:cancel)
    Handle fields set by the queue: id, state ("pending" | "inflight" | "done"), attempt,
    ok, reason, reply, and job:cancel(reason) (pending jobs only).

  q:onReply(obj[, raw]) -> "matched" | "late" | "stray"   (obj = one decoded reply object)
  q:inflight()  q:depth()  q:clear(reason[, quiet])  q:cancel(job, reason)  q:pause(bool)
      (quiet = true ends the jobs WITHOUT calling their onDone: driver teardown)
  q:stats()  q:history()  q:record(dir, cmd, ack, bytes, note)  q:setOptions(opts)

  Timing rules (all measured on opts.now()):
    * one job in flight; USER jobs always go before POLL jobs;
    * the next send waits gapMs after the previous job ended (reply or timeout), and
      settleMs instead when the previous job was an acked USER write and the next is USER;
    * after an "Ok" to a write listed in busyHintMs, the next job (any class) waits at
      least that hint: the unit ignores everything while it is busy;
    * POLL jobs also wait until pollQuietMs after the last write ack;
    * after a timeout the job is re-sent after retryDelays[attempt] while retries remain
      (a job sent within busyMissMs of an accepted write first gets one free re-send);
      a reply arriving < lateGraceMs after a timeout (before the retry went out) is
      accepted as "late". After the last attempt the queue still waits lateGraceMs for a
      late reply before reporting "timeout".
]]

local Q = {}
Q.__index = Q

local NEG_INF = -math.huge
local HISTORY_SIZE = 20

local DEFAULTS = {
  timeoutMs = 1000,
  lateGraceMs = 400,
  gapMs = 100,
  settleMs = 100,
  pollQuietMs = 2000,
  maxDepth = 20,
  retries = 2,
  busyMissMs = 1000,
  busyRetryMs = 300,
}
local DEFAULT_RETRY_DELAYS = { 1000, 1500, 2500 }

Q.DEFAULTS = DEFAULTS
Q.HISTORY_SIZE = HISTORY_SIZE

---------------------------------------------------------------------------
-- Reply helpers (local so the module stays independent of h2proto)
---------------------------------------------------------------------------

local function trim(s)
  return (string.gsub(s, "^%s*(.-)%s*$", "%1"))
end

-- Top-level field lookup that also tolerates keys that were not normalised
-- ("Cmd", " ack ").
local function field(obj, name)
  local v = obj[name]
  if v ~= nil then return v end
  for k, x in pairs(obj) do
    if type(k) == "string" and string.lower(trim(k)) == name then return x end
  end
  return nil
end

local function defaultCmdOf(obj)
  local c = field(obj, "cmd")
  if type(c) ~= "string" then return nil end
  c = string.upper(trim(c))
  if c == "" then return nil end
  return c
end

local function defaultAckOf(obj)
  local a = field(obj, "ack")
  if a == nil or type(a) == "table" then return nil end
  a = string.lower(trim(tostring(a)))
  if a == "" then return nil end
  return a
end

-- Framing keys every reply may carry; anything else is data.
local function isFramingKey(k)
  return k == "cmd" or k == "ack" or k == "deviceid" or k == "screenid"
    or string.match(k, "^param%d+$") ~= nil
end

local function hasData(obj)
  for k in pairs(obj) do
    if type(k) ~= "string" or not isFramingKey(string.lower(trim(k))) then return true end
  end
  return false
end

-- "cmd" value from a hand-built payload such as [{"cmd":"W0605",...}].
local function cmdFromPayload(payload)
  local c = string.match(payload, '"%s*[cC][mM][dD]%s*"%s*:%s*"%s*([%w_]+)%s*"')
  return c and string.upper(c) or nil
end

local function copy(t)
  local out = {}
  for k, v in pairs(t) do out[k] = v end
  return out
end

---------------------------------------------------------------------------
-- Construction and options
---------------------------------------------------------------------------

function Q.new(opts)
  opts = opts or {}
  if type(opts.send) ~= "function" then error("queue: opts.send(payload) is required", 2) end
  if type(opts.timer) ~= "function" then error("queue: opts.timer(ms, fn) is required", 2) end

  local self = setmetatable({}, Q)
  self._sendFn = opts.send
  self._timerFn = opts.timer
  self._nowFn = opts.now or function() return os.time() * 1000 end
  self._logFn = opts.log
  self._shapeOf = opts.shapeOf
  self._matcher = opts.matcher
  self._cmdOf = opts.cmdOf or defaultCmdOf
  self._ackOf = opts.ackOf or defaultAckOf

  for k, v in pairs(DEFAULTS) do self[k] = v end
  self.retryDelays = copy(DEFAULT_RETRY_DELAYS)
  self.busyHintMs = {}
  self:setOptions(opts)

  self._user, self._poll = {}, {}      -- pending jobs, oldest first
  self._cur = nil                      -- the job in flight (sent, waiting to retry, or in grace)
  self._wake = nil                     -- timer that re-runs the pump once a wait is over
  self._paused = false
  self._lastEndAt = NEG_INF            -- when the previous job ended (reply or timeout)
  self._settleNext = false             -- previous job was a USER write that got an ack
  self._lastWriteAckAt = NEG_INF       -- last ack (ok or error) of any write
  self._lastWriteOkAt = NEG_INF        -- last "Ok" to a write (the unit may now be busy)
  self._quietUntil = NEG_INF           -- busyHintMs: nothing is sent before this
  self._nextId = 0
  self._counters = { sent = 0, acked = 0, errors = 0, timeouts = 0, late = 0, stray = 0,
                     retries = 0, dropped = 0, replaced = 0, sendFailures = 0, busyMisses = 0 }
  self._ring, self._ringNext = {}, 1
  self._cancelFn = function(job, reason) return self:cancel(job, reason) end
  return self
end

-- Update timing options at runtime (Composer property changes). Unknown keys are ignored.
function Q:setOptions(opts)
  if type(opts) ~= "table" then return end
  for k in pairs(DEFAULTS) do
    local v = tonumber(opts[k])
    if v ~= nil and v == v and v >= 0 then
      if k == "maxDepth" or k == "timeoutMs" then v = math.max(1, v) end
      self[k] = v
    end
  end
  if type(opts.retryDelays) == "table" and #opts.retryDelays > 0 then
    local delays = {}
    for i, d in ipairs(opts.retryDelays) do delays[i] = math.max(1, tonumber(d) or 1000) end
    self.retryDelays = delays
  end
  if type(opts.busyHintMs) == "table" then
    local hints = {}
    for cmd, ms in pairs(opts.busyHintMs) do
      ms = tonumber(ms)
      if type(cmd) == "string" and ms and ms > 0 then hints[string.upper(trim(cmd))] = ms end
    end
    self.busyHintMs = hints
  end
end

function Q:_log(level, fmt, ...)
  local fn = self._logFn
  if fn then pcall(fn, level, fmt, ...) end
end

function Q:_timer(ms, fn)
  return self._timerFn(math.max(1, math.ceil(ms)), fn)
end

local function cancelTimer(t)
  if t then pcall(t.Cancel, t) end
end

---------------------------------------------------------------------------
-- History ring (Print Diagnostics)
---------------------------------------------------------------------------

-- Add an entry {t, dir = "tx"|"rx", cmd, ack, bytes, note} to the last-20 ring.
function Q:record(dir, cmd, ack, bytes, note)
  self._ring[self._ringNext] = { t = self._nowFn(), dir = dir, cmd = cmd, ack = ack,
                                 bytes = bytes, note = note }
  self._ringNext = (self._ringNext % HISTORY_SIZE) + 1
end

-- The last HISTORY_SIZE entries, oldest first (copies).
function Q:history()
  local out = {}
  local n = #self._ring
  if n < HISTORY_SIZE then
    for i = 1, n do out[i] = copy(self._ring[i]) end
  else
    for i = 0, HISTORY_SIZE - 1 do
      out[i + 1] = copy(self._ring[((self._ringNext - 1 + i) % HISTORY_SIZE) + 1])
    end
  end
  return out
end

---------------------------------------------------------------------------
-- Enqueue, coalescing and overflow
---------------------------------------------------------------------------

function Q:depth()
  return #self._user + #self._poll
end

function Q:inflight()
  return self._cur
end

function Q:_findKey(key)
  local lists = { self._user, self._poll }
  for l = 1, 2 do
    local list = lists[l]
    for i = 1, #list do
      if list[i].key == key then return list, i end
    end
  end
  return nil
end

function Q:enqueue(job)
  if type(job) ~= "table" then error("queue: enqueue expects a job table", 2) end
  if job.state == "pending" or job.state == "inflight" then
    self:_log("error", "queue: %s is already queued", tostring(job.cmd))
    return job
  end

  self._nextId = self._nextId + 1
  job.id = self._nextId
  job.class = (job.class == "POLL") and "POLL" or "USER"
  if type(job.cmd) == "string" then job.cmd = string.upper(trim(job.cmd)) end
  if (job.cmd == nil or job.cmd == "") and type(job.payload) == "string" then
    job.cmd = cmdFromPayload(job.payload)
  end
  if job.kind ~= "read" and job.kind ~= "write" then
    job.kind = (type(job.cmd) == "string" and string.sub(job.cmd, 1, 1) == "R") and "read" or "write"
  end
  job.attempt = 0
  job.busyMisses = nil
  job.state = "pending"
  job.phase, job.ok, job.reason, job.reply, job.timer = nil, nil, nil, nil, nil
  job.enqueuedAt = self._nowFn()
  job.cancel = self._cancelFn

  if type(job.payload) ~= "string" or job.payload == "" then
    self:_log("error", "queue: %s has no payload; not queued", tostring(job.cmd))
    self:_end(job, false, nil, "dropped")
    return job
  end

  local list = (job.class == "POLL") and self._poll or self._user
  local victims, reasons = {}, {}

  local oldList, idx
  if job.key ~= nil then oldList, idx = self:_findKey(job.key) end
  if oldList then
    -- Coalesce: the newer job takes the pending one's place (never the in-flight one's).
    victims[1], reasons[1] = oldList[idx], "replaced"
    if oldList == list then
      list[idx] = job
    else
      table.remove(oldList, idx)
      list[#list + 1] = job
    end
  else
    if self:depth() >= self.maxDepth then
      if #self._poll > 0 then
        victims[1], reasons[1] = table.remove(self._poll, 1), "dropped"
        self:_log("warn", "queue full (%d): dropped %s poll", self.maxDepth, tostring(victims[1].cmd))
      else
        self:_log("warn", "queue full (%d): %s refused", self.maxDepth, tostring(job.cmd))
        self:_end(job, false, nil, "dropped")
        return job
      end
    end
    list[#list + 1] = job
  end

  -- Lists are consistent now; tell the losers (their callbacks may enqueue again).
  for i = 1, #victims do self:_end(victims[i], false, nil, reasons[i]) end
  self:_pump()
  return job
end

-- Remove a pending job; returns false when it is in flight, done or unknown.
function Q:cancel(job, reason)
  if type(job) ~= "table" or job.state ~= "pending" then return false end
  local lists = { self._user, self._poll }
  for l = 1, 2 do
    local list = lists[l]
    for i = 1, #list do
      if list[i] == job then
        table.remove(list, i)
        self:_end(job, false, nil, reason or "dropped")
        self:_pump()
        return true
      end
    end
  end
  return false
end

-- End every job (in flight and pending) with onDone(false, nil, reason). With quiet,
-- the jobs end without their onDone being called (teardown: no callback may run then).
function Q:clear(reason, quiet)
  reason = reason or "dropped"
  local victims = {}
  local cur = self._cur
  if cur then
    cancelTimer(cur.timer)
    cur.timer = nil
    self._cur = nil
    self._lastEndAt = self._nowFn()
    self._settleNext = false
    victims[#victims + 1] = cur
  end
  for _, j in ipairs(self._user) do victims[#victims + 1] = j end
  for _, j in ipairs(self._poll) do victims[#victims + 1] = j end
  self._user, self._poll = {}, {}
  self:_cancelWake()
  for i = 1, #victims do
    if quiet then victims[i].onDone = nil end
    self:_end(victims[i], false, nil, reason)
  end
  self:_pump()
  return #victims
end

-- Hold (true) or release (false) POLL jobs. USER jobs and the job in flight are unaffected.
function Q:pause(on)
  if on == nil then on = true end
  self._paused = on and true or false
  self:_pump()
end

function Q:isPaused()
  return self._paused
end

---------------------------------------------------------------------------
-- Sending
---------------------------------------------------------------------------

function Q:_cancelWake()
  if self._wake then
    cancelTimer(self._wake)
    self._wake = nil
  end
end

function Q:_armWake(ms)
  self:_cancelWake()
  self._wake = self:_timer(ms, function()
    self._wake = nil
    self:_pump()
  end)
end

-- Send the next eligible job, or arm a wake-up for when one becomes eligible.
function Q:_pump()
  if self._cur ~= nil then return end
  local now = self._nowFn()
  local list, due
  if #self._user > 0 then
    list = self._user
    due = self._lastEndAt + self.gapMs
    if self._settleNext then due = math.max(due, self._lastEndAt + self.settleMs) end
  elseif #self._poll > 0 and not self._paused then
    list = self._poll
    due = math.max(self._lastEndAt + self.gapMs, self._lastWriteAckAt + self.pollQuietMs)
  end
  if list == nil then
    self:_cancelWake()
    return
  end
  due = math.max(due, self._quietUntil)    -- the unit is still busy with the last write
  if now < due then
    self:_armWake(due - now)
    return
  end
  self:_cancelWake()
  self:_transmit(table.remove(list, 1))
end

function Q:_transmit(job)
  local now = self._nowFn()
  local c = self._counters
  self._cur = job
  job.state = "inflight"
  job.phase = "sent"
  job.attempt = job.attempt + 1
  job.sentAt = now
  c.sent = c.sent + 1
  if job.attempt > 1 then c.retries = c.retries + 1 end
  self:record("tx", job.cmd, nil, #job.payload, job.attempt > 1 and ("retry " .. (job.attempt - 1)) or nil)

  -- Arm the timeout first so a reply can never find a job without one.
  local timeout = tonumber(job.timeoutMs) or self.timeoutMs
  job.timer = self:_timer(timeout, function() self:_onTimeout(job) end)

  local ok, res = pcall(self._sendFn, job.payload)
  if not ok then
    c.sendFailures = c.sendFailures + 1
    self:_log("error", "queue: sending %s failed: %s", tostring(job.cmd), tostring(res))
  elseif res == false then
    -- Not sent (no IP or socket yet). Let the timeout run so retries and
    -- liveness accounting behave exactly as for a lost datagram.
    c.sendFailures = c.sendFailures + 1
    self:_log("debug", "queue: transport did not send %s", tostring(job.cmd))
  end
end

function Q:_retriesFor(job)
  local r = tonumber(job.retries)
  if r == nil then r = (job.class == "POLL") and 0 or self.retries end
  return math.max(0, math.floor(r))
end

function Q:_onTimeout(job)
  if self._cur ~= job or job.phase ~= "sent" then return end
  job.timer = nil
  local now = self._nowFn()
  self._counters.timeouts = self._counters.timeouts + 1
  job.timedOutAt = now
  -- Attempts that count against job.retries (a busy miss is free).
  local spent = job.attempt - (job.busyMisses or 0)
  if (job.busyMisses or 0) == 0 and self.busyMissMs > 0 and job.sentAt
      and job.sentAt - self._lastWriteOkAt < self.busyMissMs then
    -- Sent right after the unit accepted a write: it was most likely still busy and
    -- ignored this one. Re-send once soon, without spending one of the job's retries.
    job.busyMisses = 1
    job.phase = "retryWait"
    self._counters.busyMisses = self._counters.busyMisses + 1
    self:_log("debug", "queue: %s timed out right after a write (busy unit?), re-sending in %d ms",
      tostring(job.cmd), self.busyRetryMs)
    job.timer = self:_timer(self.busyRetryMs, function() self:_onRetry(job) end)
  elseif spent <= self:_retriesFor(job) then
    local delays = self.retryDelays
    local delay = delays[spent] or delays[#delays] or 1000
    job.phase = "retryWait"
    self:_log("debug", "queue: %s timed out (attempt %d), retry in %d ms", tostring(job.cmd), job.attempt, delay)
    job.timer = self:_timer(delay, function() self:_onRetry(job) end)
  elseif self.lateGraceMs > 0 then
    job.phase = "grace"
    job.timer = self:_timer(self.lateGraceMs, function()
      if self._cur == job and job.phase == "grace" then
        job.timer = nil
        self:_finish(job, false, nil, "timeout")
      end
    end)
  else
    self:_finish(job, false, nil, "timeout")
  end
end

function Q:_onRetry(job)
  if self._cur ~= job or job.phase ~= "retryWait" then return end
  job.timer = nil
  -- A newer job with the same key is waiting: re-sending this stale value would only
  -- be overwritten a moment later, so give way to it.
  if job.key ~= nil and self:_findKey(job.key) then
    self:_log("debug", "queue: %s superseded before its retry", tostring(job.cmd))
    self:_finish(job, false, nil, "replaced")
    return
  end
  self:_transmit(job)
end

---------------------------------------------------------------------------
-- Replies
---------------------------------------------------------------------------

function Q:_matches(job, obj, guessed)
  if type(job.match) == "function" then
    local ok, r = pcall(job.match, obj)
    if ok and r ~= nil then return r and true or false end
  end
  if self._matcher then
    local ok, r = pcall(self._matcher, job, obj)
    if ok and r ~= nil then return r and true or false end
  end
  if guessed == nil or guessed ~= job.cmd then return false end
  if job.screenId ~= nil then
    local sid = field(obj, "screenid")
    if sid ~= nil and type(sid) ~= "table" and tonumber(sid) ~= tonumber(job.screenId) then
      return false
    end
  end
  return true
end

-- ok/reason for a matched reply.
local function evaluate(job, obj, ack)
  if ack == "ok" then return true, "ok" end
  if ack ~= nil then return false, "error" end
  -- No ack at all: a read reply that carries data, or a write echo (the H2 documents
  -- explicit "Error" acks), counts as success; an empty read echo does not.
  if job.kind ~= "read" or hasData(obj) then return true, "ok" end
  return false, "error"
end

-- Feed one decoded reply object. `raw` (string or byte count) only feeds the history.
function Q:onReply(obj, raw)
  if type(obj) ~= "table" then return "stray" end
  local now = self._nowFn()
  local okCmd, cmd = pcall(self._cmdOf, obj)
  if not okCmd then cmd = nil end
  local guessed = cmd
  if guessed == nil and self._shapeOf then
    local ok, g = pcall(self._shapeOf, obj)
    if ok and type(g) == "string" then guessed = string.upper(g) end
  end
  local okAck, ack = pcall(self._ackOf, obj)
  if not okAck then ack = nil end
  -- An injected reader may return nil for acks it does not know ("fail"); the reply
  -- still carries an ack that is not "ok", so it must not count as a bare echo.
  if ack == nil then ack = defaultAckOf(obj) end
  local bytes = (type(raw) == "string" and #raw) or (type(raw) == "number" and raw) or nil

  local job = self._cur
  local result = "stray"
  if job and self:_matches(job, obj, guessed) then
    if job.phase == "sent" then
      result = "matched"
    elseif (job.phase == "retryWait" or job.phase == "grace") and job.timedOutAt
        and now - job.timedOutAt < self.lateGraceMs then
      result = "late"
    end
  end
  self:record("rx", guessed, ack, bytes, result)

  if result == "stray" then
    self._counters.stray = self._counters.stray + 1
    self:_log("debug", "queue: stray reply %s (%s)", tostring(guessed), tostring(ack))
    return "stray"
  end
  if result == "late" then
    self._counters.late = self._counters.late + 1
    self:_log("debug", "queue: late reply for %s accepted, retry cancelled", tostring(job.cmd))
  end
  local ok, reason = evaluate(job, obj, ack)
  self:_finish(job, ok, obj, reason)
  return result
end

---------------------------------------------------------------------------
-- Completion
---------------------------------------------------------------------------

-- Finalise a job and call its onDone (no pump).
function Q:_end(job, ok, obj, reason)
  cancelTimer(job.timer)
  job.timer = nil
  job.state = "done"
  job.phase = nil
  job.ok = ok and true or false
  job.reply = obj
  job.reason = reason
  job.doneAt = self._nowFn()
  local c = self._counters
  if reason == "dropped" then
    c.dropped = c.dropped + 1
  elseif reason == "replaced" then
    c.replaced = c.replaced + 1
  end
  if type(job.onDone) == "function" then
    local okCall, err = pcall(job.onDone, job.ok, obj, reason)
    if not okCall then
      self:_log("error", "queue: onDone of %s failed: %s", tostring(job.cmd), tostring(err))
    end
  end
end

-- The job in flight is over: note the timing facts, call onDone, send the next one.
function Q:_finish(job, ok, obj, reason)
  if self._cur == job then
    self._cur = nil
    local now = self._nowFn()
    self._lastEndAt = now
    if obj ~= nil then
      local c = self._counters
      if ok then c.acked = c.acked + 1 else c.errors = c.errors + 1 end
      local write = job.kind ~= "read"
      if write then
        self._lastWriteAckAt = now
        if ok then
          -- The unit accepted it and is now busy: hold every class of job back for the
          -- known busy time of this command (an "Error" leaves the unit idle).
          self._lastWriteOkAt = now
          local hint = self.busyHintMs[job.cmd]
          if hint then self._quietUntil = math.max(self._quietUntil, now + hint) end
        end
      end
      self._settleNext = write and job.class == "USER"
    else
      self._settleNext = false
    end
  end
  self:_end(job, ok, obj, reason)
  self:_pump()
end

---------------------------------------------------------------------------
-- Diagnostics
---------------------------------------------------------------------------

function Q:stats()
  local s = copy(self._counters)
  s.depth = #self._user + #self._poll
  s.userDepth = #self._user
  s.pollDepth = #self._poll
  s.busy = self._cur ~= nil
  s.inflight = self._cur and self._cur.cmd or nil
  s.paused = self._paused
  return s
end

return Q
