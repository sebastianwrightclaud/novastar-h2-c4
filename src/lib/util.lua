-- lib/util.lua
-- Shared helpers for the NovaStar H2 driver: logging, string helpers, UTF-8 safe
-- truncation, pcall-wrapped persistence and tracked timers.
--
-- Usage:
--   local U = require("lib.util")
--   local u = U.new(C4)            -- instance bound to the C4 object
--   u.log("info", "recalled %d", n) -- note: dot calls, no self
--
-- The pure string helpers (trim, split, leadingInt, sanitizeName, utf8Truncate)
-- are also available on the module table itself (U.trim, ...) so modules that
-- must not touch C4 (h2proto) can use them without an instance.
--
-- Nothing in this file calls C4 at load time or from U.new(), so it is safe to
-- require and construct from driver.lua top-level code or OnDriverInit. Only
-- u.log (print + C4:ErrorLog) may be used during OnDriverInit; persistence,
-- time and timers belong in OnDriverLateInit or later (SPEC section 2).
--
-- Runs on Lua 5.1 and LuaJIT 2.1.

local U = {}

local unpack = unpack or table.unpack

U.LOG_PREFIX = "NovaStar H2"
U.DEFAULT_NAME_CHARS = 40

local LEVELS = { error = "ERROR", warn = "WARN", info = "INFO", debug = "DEBUG" }

---------------------------------------------------------------------------
-- Pure string helpers
---------------------------------------------------------------------------

-- Is byte c ASCII whitespace (space, \t, \n, \v, \f, \r)?
local function isSpaceByte(c)
  return c == 32 or (c >= 9 and c <= 13)
end

-- Explicit ASCII sets: %s / %c follow the C locale, which must never be allowed
-- to treat UTF-8 continuation bytes (e.g. 0xA0) as spaces.
local SPACE = "[ \t\n\v\f\r]"
local NOT_SPACE = "[^ \t\n\v\f\r]"
local CONTROL_OR_COMMA = "[%z\1-\31\127,]"

-- Trim leading and trailing whitespace. nil becomes "", other values are tostring()'d.
-- Linear time even on long whitespace runs (no backtracking pattern).
function U.trim(s)
  if s == nil then return "" end
  if type(s) ~= "string" then s = tostring(s) end
  local first = string.find(s, NOT_SPACE)
  if not first then return "" end
  local last = #s
  while last > first and isSpaceByte(string.byte(s, last)) do
    last = last - 1
  end
  return string.sub(s, first, last)
end

-- Split s on a plain (non-pattern) separator, default ",". Pieces are returned
-- untrimmed and empty pieces are kept ("a,,b" -> {"a", "", "b"}); nil or "" gives {}.
function U.split(s, sep)
  local out = {}
  if s == nil then return out end
  if type(s) ~= "string" then s = tostring(s) end
  if s == "" then return out end
  if sep == nil or sep == "" then sep = "," end
  local start, seplen = 1, #sep
  while true do
    local i = string.find(s, sep, start, true)
    if not i then
      out[#out + 1] = string.sub(s, start)
      break
    end
    out[#out + 1] = string.sub(s, start, i - 1)
    start = i + seplen
  end
  return out
end

-- The non-negative integer at the start of s ("12 - Quad View" -> 12), after
-- optional leading whitespace; nil when s does not start with a digit.
-- Hex and exponent forms are deliberately not accepted ("0x10" -> 0).
function U.leadingInt(s)
  if type(s) == "number" then
    if s ~= s or s == math.huge or s == -math.huge or s < 0 then return nil end
    return math.floor(s)
  end
  if type(s) ~= "string" then return nil end
  local digits = string.match(s, "^" .. SPACE .. "*(%d+)")
  if not digits then return nil end
  return tonumber(digits)
end

-- Length in bytes of the valid UTF-8 sequence starting at byte i of s, or nil
-- when the bytes there are not valid UTF-8 (overlong forms, surrogates, code
-- points above U+10FFFF and truncated sequences are all rejected).
local function utf8SeqLen(s, i)
  local c = string.byte(s, i)
  if c == nil then return nil end
  if c < 0x80 then return 1 end
  local len, lo, hi
  if c >= 0xC2 and c <= 0xDF then
    len = 2
  elseif c >= 0xE0 and c <= 0xEF then
    len = 3
    if c == 0xE0 then lo = 0xA0 elseif c == 0xED then hi = 0x9F end
  elseif c >= 0xF0 and c <= 0xF4 then
    len = 4
    if c == 0xF0 then lo = 0x90 elseif c == 0xF4 then hi = 0x8F end
  else
    return nil
  end
  for k = 1, len - 1 do
    local b = string.byte(s, i + k)
    if b == nil then return nil end
    local min, max = 0x80, 0xBF
    if k == 1 then min, max = lo or 0x80, hi or 0xBF end
    if b < min or b > max then return nil end
  end
  return len
end
U.utf8SeqLen = utf8SeqLen

-- Cut s to at most maxChars code points without splitting a multi-byte
-- character. Invalid UTF-8 bytes are dropped (they never count as characters).
-- Returns the result and the number of characters it holds.
function U.utf8Truncate(s, maxChars)
  if s == nil then return "", 0 end
  if type(s) ~= "string" then s = tostring(s) end
  maxChars = tonumber(maxChars) or U.DEFAULT_NAME_CHARS
  local parts, count, i, n = {}, 0, 1, #s
  local runStart = nil   -- start of the current run of valid bytes
  while i <= n and count < maxChars do
    local len = utf8SeqLen(s, i)
    if len then
      if not runStart then runStart = i end
      count = count + 1
      i = i + len
    else
      if runStart then parts[#parts + 1] = string.sub(s, runStart, i - 1); runStart = nil end
      i = i + 1          -- skip one invalid byte
    end
  end
  if runStart then parts[#parts + 1] = string.sub(s, runStart, i - 1) end
  return table.concat(parts), count
end

-- Number of valid UTF-8 code points in s (invalid bytes are not counted).
function U.utf8Len(s)
  if type(s) ~= "string" then return 0 end
  local count, i, n = 0, 1, #s
  while i <= n do
    local len = utf8SeqLen(s, i)
    if len then count = count + 1; i = i + len else i = i + 1 end
  end
  return count
end

-- Make a device-supplied name safe for a Control4 comma-delimited property list:
-- commas and control characters become spaces, whitespace runs collapse to one
-- space, the ends are trimmed, invalid UTF-8 is dropped and the result is cut to
-- maxChars (default 40) code points. Idempotent: sanitizeName(sanitizeName(x)) == sanitizeName(x).
function U.sanitizeName(s, maxChars)
  if s == nil then return "" end
  if type(s) ~= "string" then s = tostring(s) end
  maxChars = tonumber(maxChars) or U.DEFAULT_NAME_CHARS
  if maxChars < 0 then maxChars = 0 end
  s = string.gsub(s, CONTROL_OR_COMMA, " ")   -- commas, tabs, newlines, NUL, DEL ...
  s = string.gsub(s, SPACE .. "+", " ")
  s = U.trim(s)
  s = U.utf8Truncate(s, maxChars)
  return U.trim(s)                      -- the cut may land just after a space
end

---------------------------------------------------------------------------
-- Instance: logging, persistence, time and timers bound to a C4 object
---------------------------------------------------------------------------

function U.new(C4)
  local u = {}
  local debugOn = false
  local timers = {}      -- [handle] = true, every live timer created through u.timer

  -- Pure helpers, so callers only need the instance.
  u.trim = U.trim
  u.split = U.split
  u.leadingInt = U.leadingInt
  u.sanitizeName = U.sanitizeName
  u.utf8Truncate = U.utf8Truncate
  u.utf8Len = U.utf8Len

  -- Logging ---------------------------------------------------------------

  -- Format without ever raising: a bad format string or argument still logs something.
  local function format(fmt, ...)
    local n = select("#", ...)
    if n == 0 then return tostring(fmt) end
    fmt = tostring(fmt)
    local ok, msg = pcall(string.format, fmt, ...)
    if ok then return msg end
    -- Lua 5.1 rejects nil/booleans/tables for %s: retry with them as strings.
    local args = {}
    for i = 1, n do
      local v = select(i, ...)
      args[i] = (type(v) == "number") and v or tostring(v)
    end
    ok, msg = pcall(string.format, fmt, unpack(args, 1, n))
    if ok then return msg end
    return fmt .. " " .. table.concat(args, " ", 1, n)
  end

  -- u.log(level, fmt, ...): level is "error", "warn", "info" or "debug".
  -- print() output (all levels) only while Debug Mode is on; errors always also
  -- go to C4:ErrorLog. Safe during OnDriverInit (print and ErrorLog only).
  function u.log(level, fmt, ...)
    local tag = LEVELS[level] or string.upper(tostring(level))
    local msg = format(fmt, ...)
    if debugOn then
      print(string.format("%s [%s] %s: %s", os.date("%H:%M:%S"), U.LOG_PREFIX, tag, msg))
    end
    if level == "error" and C4 and C4.ErrorLog then
      pcall(C4.ErrorLog, C4, U.LOG_PREFIX .. ": " .. msg)
    end
    return msg
  end

  function u.setDebug(on)
    debugOn = on and true or false
  end

  function u.isDebug()
    return debugOn
  end

  -- Persistence (pcall-wrapped) -------------------------------------------

  -- The stored value for key, or default when nothing (or nothing usable) is stored.
  function u.persistGet(key, default)
    local ok, value = pcall(C4.PersistGetValue, C4, key)
    if not ok then
      u.log("warn", "PersistGetValue(%s) failed: %s", tostring(key), tostring(value))
      return default
    end
    if value == nil then return default end
    return value
  end

  -- Store value under key; nil deletes the key. Returns true on success.
  function u.persistSet(key, value)
    local ok, err
    if value == nil then
      if not C4.PersistDeleteValue then return true end
      ok, err = pcall(C4.PersistDeleteValue, C4, key)
    else
      ok, err = pcall(C4.PersistSetValue, C4, key, value)
    end
    if not ok then
      u.log("warn", "Persist write of %s failed: %s", tostring(key), tostring(err))
      return false
    end
    return true
  end

  -- Time ------------------------------------------------------------------

  function u.nowMs()
    return C4:GetTime()
  end

  -- Timers ----------------------------------------------------------------

  local Handle = {}
  Handle.__index = Handle

  -- Cancel the timer; harmless to call more than once or after it fired.
  function Handle:Cancel()
    if self.active then
      self.active = false
      timers[self] = nil
      if self.c4timer then self.c4timer:Cancel() end
    end
    return nil
  end

  -- u.timer(ms, fn, repeat): a C4:SetTimer that is tracked so cancelAllTimers()
  -- can stop it. fn receives (handle) for one-shots and (handle, skips) for
  -- repeating timers; handle:Cancel() works from inside the callback.
  function u.timer(ms, fn, rep)
    if fn == nil then error("u.timer: callback is required", 2) end
    ms = tonumber(ms) or 1
    if ms < 1 then ms = 1 end          -- C4:SetTimer requires a delay > 0
    local h = setmetatable({ active = true, repeating = rep and true or false, ms = ms }, Handle)
    h.c4timer = C4:SetTimer(ms, function(_, skips)
      if not h.active then return end
      if not h.repeating then
        h.active = false              -- untrack before running, even if fn errors
        timers[h] = nil
      end
      fn(h, skips)
    end, h.repeating)
    timers[h] = true                  -- tracked only once the C4 timer exists
    return h
  end

  -- Cancel every live timer created through u.timer. Returns how many were live.
  function u.cancelAllTimers()
    local list = {}
    for h in pairs(timers) do list[#list + 1] = h end
    for _, h in ipairs(list) do h:Cancel() end
    return #list
  end

  -- Number of live tracked timers (diagnostics and tests).
  function u.timerCount()
    local n = 0
    for _ in pairs(timers) do n = n + 1 end
    return n
  end

  return u
end

return U
