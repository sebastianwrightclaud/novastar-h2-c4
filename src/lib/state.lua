--[[
  lib/state.lua - desired-state reconciler for the wall.

  Every Control4 event (Watch selection, Room Off, programming, remote keys) only
  updates a TARGET {preset, black, brightness}. The reconciler compares it with what
  the H2 last CONFIRMED and emits at most one W0605, then W0409, then W0410 (always in
  that order) as USER jobs with the coalesce keys "preset", "ftb" and "brightness".
  Because jobs are built from the target at emission time and coalesce in the queue,
  the latest target always wins (an OFF after a queued un-black only blacks the wall).

  No Control4 calls, no h2proto: commands come from injected builders.

  S.new(opts)
    opts.send(jobSpec) -> handle    enqueue (wraps queue:enqueue; should return the handle)
    opts.notify(kind, data)         see "Notifications" below
    opts.build = { preset = fn(number) -> spec, ftb = fn(black) -> spec,
                   brightness = fn(level) -> spec }
                                    spec = {cmd, payload, kind, screenId} (h2proto builders
                                    wrapped by the driver with device id, screen, polarity
                                    and the 1-based -> presetId conversion)
    opts.log(level, fmt, ...)       optional
    opts.now() -> ms                clock (C4:GetTime)
    opts.mode                       "Confirmed" (default) or "Optimistic"; see s:setMode()
    opts.pendingLifetimeMs          number or function() -> ms (default 600000; 0 = off)
    opts.retries                    optional number or function() -> n, copied to each job

  Target fields: preset = 1-based H2 preset number (presetId + 1), black = bool,
  brightness = 0..100. Confirmed: the same fields plus s.source[field] =
  "device" | "ack" | "assumed" | "unknown".

  s:setTarget(fields, opts) -> emitted keys
      opts.dirty    send even when the confirmed state already matches (user events)
      opts.origin   "user" | "program" | "stage" | "power" (echoed in notifications)
      opts.context  any value, echoed in notifications (e.g. {slot = 3})
      opts.defer    only record the target; call s:reconcile() later
  s:reconcile() -> emitted keys ({"preset", "ftb", ...})
  s:onOffline() / s:onOnline() -> replayed fields (Confirmed mode only: unmet targets
      younger than the pending lifetime are re-sent once)
  s:serialize() -> plain table  /  s:restore(t) -> bool
  Extras: s:confirm(fields, {source, adopt}), s:markUnknown(fields), s:reapply(), s:reassert(since),
      s:clearTarget(fields), s:setMode(m), s:mode(), s:setPendingLifetime(ms),
      s:isPending(field), s:pending(), s:busy(), s:snapshot()

  Notifications (opts.notify(kind, data)):
    "preset" | "ftb" | "brightness"  the H2 acked the CURRENT target value (Confirmed mode),
        or, in Optimistic mode, right when the target is set (source "assumed").
        data = {field, key, value, <field> = value, source, origin, context, reply}
        An ack for a value that is no longer the target is recorded silently.
    "failed"  a job for the current target failed:
        data = {field, key, value, reason ("error"|"timeout"|"dropped"|...), reply, origin, context}
        "error" (the H2 rejected it) also drops that target so it is not re-sent.
        Timeouts keep it pending (Confirmed mode) or assume it (Optimistic mode, no notify).
]]

local S = {}
S.__index = S

S.FIELDS = { "preset", "black", "brightness" }                          -- emission order
S.KEYS = { preset = "preset", black = "ftb", brightness = "brightness" } -- queue coalesce keys
S.DEFAULT_PENDING_LIFETIME_MS = 600000

local FIELDS = S.FIELDS
local KEY = S.KEYS

local function noop() end

local function pick(t)
  local out = {}
  for _, f in ipairs(FIELDS) do out[f] = t[f] end
  return out
end

-- Copy of a context value restricted to what C4:PersistSetValue can store.
local function plain(v, depth)
  local tv = type(v)
  if tv == "string" or tv == "number" or tv == "boolean" then return v end
  if tv ~= "table" or depth > 4 then return nil end
  local out = {}
  for k, x in pairs(v) do
    local tk = type(k)
    if tk == "string" or tk == "number" then out[k] = plain(x, depth + 1) end
  end
  return out
end

-- Validated field value, or nil when invalid.
local function normalize(f, v)
  if f == "black" then
    if type(v) == "boolean" then return v end
    return nil
  end
  v = tonumber(v)
  if v == nil or v ~= v then return nil end
  if f == "preset" then
    if v < 1 or v ~= math.floor(v) or v == math.huge then return nil end
    return v
  end
  v = math.floor(v + 0.5)
  if v < 0 then v = 0 elseif v > 100 then v = 100 end
  return v
end

function S.new(opts)
  opts = opts or {}
  if type(opts.send) ~= "function" then error("state: opts.send(jobSpec) is required", 2) end
  local self = setmetatable({}, S)
  self._send = opts.send
  self._notify = opts.notify or noop
  self._logFn = opts.log
  self._nowFn = opts.now or function() return os.time() * 1000 end
  self._build = opts.build or {}
  self._mode = (opts.mode == "Optimistic") and "Optimistic" or "Confirmed"
  self._lifetime = opts.pendingLifetimeMs
  if self._lifetime == nil then self._lifetime = S.DEFAULT_PENDING_LIFETIME_MS end
  self._retries = opts.retries

  self.target, self.targetAt, self.origin, self.context = {}, {}, {}, {}
  self.dirty = {}
  self.failedAt = {}          -- [field] = when a send of the current target failed (= pending)
  self.confirmed, self.confirmedAt = {}, {}
  self.source = { preset = "unknown", black = "unknown", brightness = "unknown" }
  self.online = nil
  self.offlineAt = nil
  self._latest = {}           -- [field] = record of the newest job carrying that field
  self._replayed = {}         -- [field] = true once the current target was replayed
  return self
end

function S:_log(level, fmt, ...)
  local fn = self._logFn
  if fn then pcall(fn, level, fmt, ...) end
end

function S:_callNotify(kind, data)
  local ok, err = pcall(self._notify, kind, data)
  if not ok then self:_log("error", "state: notify(%s) failed: %s", kind, tostring(err)) end
end

function S:_announce(f, value, source, reply)
  local data = { field = f, key = KEY[f], value = value, source = source,
                 origin = self.origin[f], context = self.context[f], reply = reply }
  data[f] = value
  self:_callNotify(KEY[f], data)
end

---------------------------------------------------------------------------
-- Settings
---------------------------------------------------------------------------

function S:mode()
  return self._mode
end

-- "Confirmed" (notify after the ack, hold unmet targets as pending) or "Optimistic"
-- (notify immediately, never hold anything). Auto mode is resolved by the driver.
-- Switching to Optimistic announces the targets that were still waiting for an ack.
function S:setMode(m)
  local new = (m == "Optimistic") and "Optimistic" or "Confirmed"
  if new == self._mode then return end
  self._mode = new
  if new == "Optimistic" then
    for _, f in ipairs(FIELDS) do
      local v = self.target[f]
      if v ~= nil and (v ~= self.confirmed[f] or self._latest[f] ~= nil) then
        self.failedAt[f] = nil
        self:_announce(f, v, "assumed")
      end
    end
  end
end

function S:setPendingLifetime(ms)
  self._lifetime = ms
end

function S:lifetimeMs()
  local v = self._lifetime
  if type(v) == "function" then
    local ok, r = pcall(v)
    v = ok and r or 0
  end
  v = tonumber(v) or 0
  if v < 0 then v = 0 end
  return v
end

function S:_retriesValue()
  local r = self._retries
  if type(r) == "function" then
    local ok, v = pcall(r)
    r = ok and v or nil
  end
  return tonumber(r)
end

---------------------------------------------------------------------------
-- Targets
---------------------------------------------------------------------------

function S:setTarget(fields, opts)
  opts = opts or {}
  if type(fields) ~= "table" then return {} end
  local now = self._nowFn()
  local set = {}
  for _, f in ipairs(FIELDS) do
    local raw = fields[f]
    if raw ~= nil then
      local v = normalize(f, raw)
      if v == nil then
        self:_log("warn", "state: ignoring invalid %s target '%s'", f, tostring(raw))
      else
        self.target[f] = v
        self.targetAt[f] = now
        self.origin[f] = opts.origin or "user"
        self.context[f] = opts.context
        self.failedAt[f] = nil
        self._replayed[f] = nil
        if opts.dirty then self.dirty[f] = true end
        set[#set + 1] = f
      end
    end
  end
  local emitted = {}
  if not opts.defer then emitted = self:reconcile() end
  if self._mode == "Optimistic" then
    for _, f in ipairs(set) do self:_announce(f, self.target[f], "assumed") end
  end
  return emitted
end

-- Forget the target for some fields (default: all). Jobs already queued still run.
function S:clearTarget(fields)
  for _, f in ipairs(fields or FIELDS) do
    if KEY[f] then
      self.target[f], self.targetAt[f], self.dirty[f], self.failedAt[f] = nil, nil, nil, nil
      self.origin[f], self.context[f] = nil, nil
    end
  end
end

-- Re-send every target ("After H2 Restart = Re-apply").
function S:reapply()
  for _, f in ipairs(FIELDS) do
    if self.target[f] ~= nil then self.dirty[f] = true end
  end
  return self:reconcile()
end

-- Re-send the targets set at or after `since` whose confirmation was only assumed
-- (Optimistic mode while no replies arrived). Returns how many fields were re-sent.
function S:reassert(since)
  since = tonumber(since)
  if since == nil then return 0 end
  local n = 0
  for _, f in ipairs(FIELDS) do
    if self.target[f] ~= nil and (self.targetAt[f] or since - 1) >= since
        and self.source[f] == "assumed" and self._latest[f] == nil then
      self.dirty[f] = true
      n = n + 1
    end
  end
  if n > 0 then self:reconcile() end
  return n
end

---------------------------------------------------------------------------
-- Reconciling
---------------------------------------------------------------------------

function S:_expired(f, now)
  local lifetime = self:lifetimeMs()
  if lifetime <= 0 then return true end
  local at = self.targetAt[f] or now
  return now - at >= lifetime
end

-- Unmet after a failed send and still within the pending lifetime.
function S:isPending(f, now)
  local v = self.target[f]
  if v == nil or self.failedAt[f] == nil or v == self.confirmed[f] then return false end
  return not self:_expired(f, now or self._nowFn())
end

function S:pending()
  local out = {}
  local now = self._nowFn()
  for _, f in ipairs(FIELDS) do
    if self:isPending(f, now) then out[#out + 1] = f end
  end
  return out
end

function S:busy()
  for _, f in ipairs(FIELDS) do
    if self._latest[f] ~= nil then return true end
  end
  return false
end

function S:reconcile()
  local now = self._nowFn()
  local emit, first = {}, nil
  for i, f in ipairs(FIELDS) do
    local v = self.target[f]
    if v ~= nil then
      local rec = self._latest[f]
      local carried = (rec ~= nil and rec.value == v)   -- a queued/in-flight job already has it
      if self.dirty[f] then
        if carried then self.dirty[f] = nil else emit[f] = true end
      elseif not carried and (rec ~= nil or v ~= self.confirmed[f]) then
        -- Unmet, or a queued job is about to change the wall to another value.
        if rec == nil and self.failedAt[f] ~= nil and self:_expired(f, now) then
          self:_log("info", "state: dropping %s target %s (older than the pending lifetime)", f, tostring(v))
          self.target[f], self.failedAt[f] = nil, nil
        else
          emit[f] = true
        end
      end
      if emit[f] and first == nil then first = i end
    end
  end

  if first ~= nil then
    -- Keep W0605 -> W0409 -> W0410 order in the queue: a later field whose job has not
    -- been sent yet is withdrawn and re-emitted behind the earlier one, so a new layout
    -- is loaded before the un-black, never after it. (Re-emitting into the queue's
    -- same-key slot would keep the old, earlier position.)
    for j = first + 1, #FIELDS do
      local g = FIELDS[j]
      local rec = self._latest[g]
      local h = rec and rec.handle
      if self.target[g] ~= nil and type(h) == "table" and h.state == "pending"
          and type(h.cancel) == "function" then
        local ok, cancelled = pcall(h.cancel, h, "replaced")
        if ok and cancelled then emit[g] = true end
      end
    end
  end

  local emitted = {}
  for _, f in ipairs(FIELDS) do
    if emit[f] and self:_emit(f, now) then emitted[#emitted + 1] = KEY[f] end
  end
  return emitted
end

function S:_emit(f, now)
  local key = KEY[f]
  local v = self.target[f]
  self.dirty[f] = nil
  local builder = self._build[key]
  if type(builder) ~= "function" then
    self:_log("error", "state: no builder for %s", key)
    return false
  end
  local okB, spec = pcall(builder, v)
  if not okB or type(spec) ~= "table" then
    self:_log("error", "state: building %s %s failed: %s", key, tostring(v), tostring(spec))
    return false
  end
  local job = {}
  for k, x in pairs(spec) do job[k] = x end
  job.class = "USER"
  job.key = key
  if job.retries == nil then job.retries = self:_retriesValue() end
  local rec = { field = f, value = v, at = now }
  job.onDone = function(ok, reply, reason) self:_onJobDone(rec, ok, reply, reason) end

  self._latest[f] = rec
  local okS, handle = pcall(self._send, job)
  if not okS then
    self:_log("error", "state: sending %s failed: %s", key, tostring(handle))
    self:_onJobDone(rec, false, nil, "dropped")
    return false
  end
  if not rec.done then rec.handle = handle end
  return true
end

function S:_onJobDone(rec, ok, reply, reason)
  if rec.done then return end
  rec.done = true
  local f = rec.field
  if self._latest[f] == rec then self._latest[f] = nil end
  if reason == "replaced" then return end   -- a newer job carries this field

  local now = self._nowFn()
  local current = (self.target[f] == rec.value)
  if ok then
    self.confirmed[f] = rec.value
    self.source[f] = "ack"
    self.confirmedAt[f] = now
    if current then
      self.failedAt[f] = nil
      if self._mode ~= "Optimistic" then self:_announce(f, rec.value, "ack", reply) end
    end
    return
  end

  if not current then return end            -- superseded: nothing to report
  if reason == "error" then
    -- The H2 rejected it (missing preset, unsupported, booting...): re-sending would fail too.
    self.target[f], self.failedAt[f], self.dirty[f] = nil, nil, nil
  elseif self._mode == "Optimistic" then
    -- Nothing is held pending: assume it worked (it was announced already).
    self.confirmed[f] = rec.value
    self.source[f] = "assumed"
    self.confirmedAt[f] = now
    return
  else
    self.failedAt[f] = now
  end
  self:_callNotify("failed", { field = f, key = KEY[f], value = rec.value, reason = reason,
                               reply = reply, origin = self.origin[f], context = self.context[f] })
end

---------------------------------------------------------------------------
-- Online / offline and pending replay
---------------------------------------------------------------------------

function S:onOffline()
  self.online = false
  self.offlineAt = self._nowFn()
end

-- Confirmed mode: re-send (once) every unmet target that failed while the H2 was away and
-- is younger than the pending lifetime; older ones are dropped. Returns the replayed fields.
function S:onOnline()
  self.online = true
  local replay = {}
  if self._mode == "Optimistic" then return replay end
  local now = self._nowFn()
  for _, f in ipairs(FIELDS) do
    local v = self.target[f]
    if v ~= nil and self.failedAt[f] ~= nil and v ~= self.confirmed[f] and self._latest[f] == nil then
      if self:_expired(f, now) then
        self:_log("info", "state: pending %s %s expired, not replayed", f, tostring(v))
        self.target[f], self.failedAt[f] = nil, nil
      elseif not self._replayed[f] then
        self._replayed[f] = true
        self.dirty[f] = true
        replay[#replay + 1] = f
      end
    end
  end
  if #replay > 0 then
    self:_log("info", "state: replaying %d pending command(s)", #replay)
    self:reconcile()
  end
  return replay
end

---------------------------------------------------------------------------
-- Confirmed state from other sources
---------------------------------------------------------------------------

-- Record readings (R0401) or assumptions. With adopt (default true) an idle field's
-- target follows the device, so a later reconcile never undoes an external change;
-- fields with a queued job, a dirty flag or a pending failure keep their target.
-- Returns {field = true} for values that changed.
function S:confirm(fields, opts)
  opts = opts or {}
  local src = opts.source or "device"
  local adopt = opts.adopt ~= false
  local now = self._nowFn()
  local changed = {}
  if type(fields) ~= "table" then return changed end
  for _, f in ipairs(FIELDS) do
    local v = nil
    if fields[f] ~= nil then v = normalize(f, fields[f]) end   -- (black may be false)
    if v ~= nil then
      if self.confirmed[f] ~= v then changed[f] = true end
      self.confirmed[f] = v
      self.source[f] = src
      self.confirmedAt[f] = now
      if adopt and self.target[f] ~= nil and self.target[f] ~= v and self._latest[f] == nil
          and not self.dirty[f] and self.failedAt[f] == nil then
        self.target[f], self.targetAt[f], self.origin[f], self.context[f] = v, now, "device", nil
      end
    end
  end
  return changed
end

-- Values stay as the best guess; only the source flag changes ("After H2 Restart = Mark Unknown").
function S:markUnknown(fields)
  for _, f in ipairs(fields or FIELDS) do
    if KEY[f] then self.source[f] = "unknown" end
  end
end

function S:snapshot()
  local now = self._nowFn()
  local snap = { target = pick(self.target), confirmed = pick(self.confirmed),
                 source = pick(self.source), pending = {}, outstanding = {}, dirty = {}, mode = self._mode }
  for _, f in ipairs(FIELDS) do
    if self._latest[f] then snap.outstanding[f] = self._latest[f].value end
    if self:isPending(f, now) then snap.pending[f] = true end
    if self.dirty[f] then snap.dirty[f] = true end      -- marked to be sent again
  end
  return snap
end

---------------------------------------------------------------------------
-- Persistence (OnDriverDestroyed / OnDriverLateInit)
---------------------------------------------------------------------------

function S:serialize()
  local context = {}
  for _, f in ipairs(FIELDS) do context[f] = plain(self.context[f], 0) end
  return {
    version = 1,
    target = pick(self.target),
    targetAt = pick(self.targetAt),
    origin = pick(self.origin),
    context = context,
    confirmed = pick(self.confirmed),
    source = pick(self.source),
    confirmedAt = pick(self.confirmedAt),
  }
end

-- Restore what serialize() produced. Nothing is sent and nothing is notified.
-- "ack"/"device" sources become "assumed" (the H2 may have changed meanwhile), and
-- unmet targets become pending so onOnline() can replay them within their lifetime.
function S:restore(t)
  if type(t) ~= "table" then return false end
  local function sub(name)
    return type(t[name]) == "table" and t[name] or {}
  end
  local target, targetAt, origin = sub("target"), sub("targetAt"), sub("origin")
  local context, confirmed, source, confirmedAt = sub("context"), sub("confirmed"), sub("source"), sub("confirmedAt")
  local now = self._nowFn()
  for _, f in ipairs(FIELDS) do
    -- (no `x and y or z` here: black = false is a valid value)
    local v, c = nil, nil
    if target[f] ~= nil then v = normalize(f, target[f]) end
    if confirmed[f] ~= nil then c = normalize(f, confirmed[f]) end
    self.target[f] = v
    self.targetAt[f] = nil
    self.origin[f], self.context[f] = nil, nil
    if v ~= nil then
      self.targetAt[f] = tonumber(targetAt[f]) or now
      if type(origin[f]) == "string" then self.origin[f] = origin[f] end
      self.context[f] = context[f]
    end
    self.confirmed[f] = c
    local src = source[f]
    if src == "ack" or src == "device" then src = "assumed" end
    if src ~= "assumed" and src ~= "unknown" then src = (c ~= nil) and "assumed" or "unknown" end
    self.source[f] = src
    self.confirmedAt[f] = c ~= nil and tonumber(confirmedAt[f]) or nil
    self.dirty[f] = nil
    self._replayed[f] = nil
    self.failedAt[f] = (v ~= nil and v ~= c) and self.targetAt[f] or nil
  end
  return true
end

return S
