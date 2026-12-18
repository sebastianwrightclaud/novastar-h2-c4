-- lib/h2proto.lua
-- NovaStar H-series UDP JSON protocol: command builders and reply parsing.
--
-- Pure module: it never calls C4. JSON decoding of whole replies uses a decoder
-- the caller injects (P.decode(arr, jsonDecode)), normally
--   function(s) return C4:JsonDecode(s) end
-- A tolerant built-in scanner is used only for salvage (truncated or otherwise
-- undecodable replies) and for reading the cmd codes out of a raw command.
--
-- Builders return { cmd = "W0605", payload = "[{...}]", kind = "write"|"read",
-- screenId = n|nil }. Payloads are compact JSON built by hand: one object per
-- datagram, every integer formatted with %d (never JsonEncode, never "3.0").
--
-- Reply objects returned by P.decode have every key trimmed and lower-cased,
-- recursively (V1.0.7 shows keys such as " presetId " and "interfaceId "), and
-- ackOf() compares the ack trimmed and case-insensitively (the PDF shows " Ok").
--
-- Runs on Lua 5.1 and LuaJIT 2.1.

local U = require("lib.util")

local P = {}

local byte, char, find, sub, match, format, lower, upper =
  string.byte, string.char, string.find, string.sub, string.match, string.format,
  string.lower, string.upper
local floor = math.floor
local trim = U.trim

P.MAX_DEPTH = 32   -- nesting limit for key normalisation and the salvage scanner

-- Command codes used by the driver.
P.CMD = {
  LOAD_PRESET = "W0605",
  FTB = "W0409",
  BRIGHTNESS = "W0410",
  SAVE_BRIGHTNESS = "W0417",
  PRESET_LIST = "R0600",
  SCREEN_LIST = "R0400",
  SCREEN_STATE = "R0401",
  CONNECTOR = "R0103",
  SCREEN_OUTPUT = "R0405",
  INIT_STATUS = "R0118",
}

---------------------------------------------------------------------------
-- Small helpers
---------------------------------------------------------------------------

-- A finite number rounded to the nearest integer (half away from zero), or default.
local function toInt(v, default)
  local n = tonumber(v)
  if n == nil or n ~= n or n == math.huge or n == -math.huge then return default end
  if n >= 0 then return floor(n + 0.5) end
  return -floor(-n + 0.5)
end

-- Like toInt but a missing/invalid value is a caller bug: raise a clear error
-- instead of sending a command that would act on the wrong preset or level.
local function needInt(v, what, builder)
  local n = toInt(v, nil)
  if n == nil then
    error(format("h2proto.%s: %s must be a number, got %s", builder, what, tostring(v)), 3)
  end
  return n
end

local function normKey(k)
  return lower(trim(k))
end

-- obj[name] for a normalised key, falling back to a trimmed, case-insensitive
-- match so un-normalised objects work too.
local function field(obj, name)
  if type(obj) ~= "table" then return nil end
  local v = obj[name]
  if v ~= nil then return v end
  for k, x in pairs(obj) do
    if type(k) == "string" and normKey(k) == name then return x end
  end
  return nil
end
P.field = field

-- A JSON number that is a whole, finite, non-negative value (ids), or nil.
-- Numeric strings are accepted for firmware that quotes its numbers.
local function toId(v)
  if type(v) == "string" then
    v = trim(v)
    if not match(v, "^%d+$") then return nil end
  end
  local n = tonumber(v)
  if n == nil or n ~= n or n < 0 or n == math.huge or n ~= floor(n) then return nil end
  return n
end

-- 0 or 1 from a number, numeric string or boolean; any other value is nil
-- (an unrecognised reading must never be interpreted).
local function bit01(v)
  if type(v) == "boolean" then return v and 1 or 0 end
  if type(v) == "string" then v = tonumber(trim(v)) end
  if v == 0 or v == 1 then return v end
  return nil
end

local function nameString(v)
  if type(v) == "string" or type(v) == "number" then return tostring(v) end
  return ""
end

local function sortById(list)
  table.sort(list, function(a, b) return a.id < b.id end)
  return list
end

---------------------------------------------------------------------------
-- Builders
---------------------------------------------------------------------------

local function build(cmd, kind, screenId, body)
  return {
    cmd = cmd,
    kind = kind,
    screenId = screenId,
    payload = '[{"cmd":"' .. cmd .. '"' .. body .. '}]',
  }
end

-- W0605 load preset. presetId is 0-based (web UI "preset 1" = presetId 0).
function P.loadPreset(dev, screen, presetId)
  local D, S = toInt(dev, 0), toInt(screen, 0)
  local id = needInt(presetId, "presetId", "loadPreset")
  return build("W0605", "write", S, format(',"deviceId":%d,"screenId":%d,"presetId":%d', D, S, id))
end

-- W0409 fade to black. typ is the wire value (0 = black on standard firmware);
-- the caller applies FTB Write Polarity (see P.ftbTypeFor).
function P.ftb(dev, screen, typ)
  local D, S = toInt(dev, 0), toInt(screen, 0)
  local T = needInt(typ, "type", "ftb")
  if T ~= 0 then T = 1 end
  return build("W0409", "write", S, format(',"deviceId":%d,"screenId":%d,"type":%d', D, S, T))
end

local function brightnessBody(dev, screen, lvl, builder)
  local D, S = toInt(dev, 0), toInt(screen, 0)
  local L = needInt(lvl, "level", builder)
  if L < 0 then L = 0 elseif L > 100 then L = 100 end
  return S, format(',"deviceId":%d,"screenId":%d,"brightness":%d', D, S, L)
end

-- W0410 set brightness 0-100 (clamped).
function P.brightness(dev, screen, lvl)
  local S, body = brightnessBody(dev, screen, lvl, "brightness")
  return build("W0410", "write", S, body)
end

-- W0417 save brightness: same body as W0410.
function P.saveBrightness(dev, screen, lvl)
  local S, body = brightnessBody(dev, screen, lvl, "saveBrightness")
  return build("W0417", "write", S, body)
end

-- R0600 preset list. companionForm adds "param2":1,"param3":0 (the form NovaStar's
-- Companion module sends; possibly paging on newer firmware).
function P.presetList(dev, screen, companionForm)
  local D, S = toInt(dev, 0), toInt(screen, 0)
  local body = format(',"param0":%d,"param1":%d', D, S)
  if companionForm then body = body .. ',"param2":1,"param3":0' end
  return build("R0600", "read", S, body)
end

-- R0400 screen list (newer firmware).
function P.screenList(dev)
  return build("R0400", "read", nil, format(',"deviceId":%d', toInt(dev, 0)))
end

-- R0401 screen state: FTB, freeze, brightness (newer firmware).
function P.screenState(dev, screen)
  local D, S = toInt(dev, 0), toInt(screen, 0)
  return build("R0401", "read", S, format(',"deviceId":%d,"param0":%d,"param1":%d', D, D, S))
end

-- R0103 connector info (small reply: used as the heartbeat).
function P.connector(dev, slot, conn)
  return build("R0103", "read", nil, format(',"param0":%d,"param1":%d,"param2":%d',
    toInt(dev, 0), toInt(slot, 0), toInt(conn, 0)))
end

-- R0405 screen output info (validates that the screen exists).
function P.screenOutput(dev, screen)
  local D, S = toInt(dev, 0), toInt(screen, 0)
  return build("R0405", "read", S, format(',"param0":%d,"param1":%d', D, S))
end

-- R0118 init status: "rate" reaches 100 when the H2 has finished booting.
function P.initStatus(dev)
  return build("R0118", "read", nil, format(',"param0":%d', toInt(dev, 0)))
end

-- FTB polarity helpers (SPEC section 5): the wire type for black/picture, and
-- whether a raw R0401 reading means black. inverted = the "Inverted" setting.
function P.ftbTypeFor(black, inverted)
  local t = black and 0 or 1
  if inverted then t = 1 - t end
  return t
end

function P.isBlack(ftbBlackRaw, inverted)
  if ftbBlackRaw ~= 0 and ftbBlackRaw ~= 1 then return nil end
  if inverted then return ftbBlackRaw == 1 end
  return ftbBlackRaw == 0
end

---------------------------------------------------------------------------
-- Tolerant streaming JSON scanner (salvage and raw-command inspection)
---------------------------------------------------------------------------
-- Walks JSON text without building on C4:JsonDecode. It keeps everything that is
-- complete and stops quietly at the first point it cannot continue (truncation
-- or a syntax error). Keys are normalised (trim + lower). A scalar token that
-- touches the end of the data is ignored because it may have been cut short
-- ("rate":10 from "rate":100).
--
-- Frames: { kind = "object"|"array", key = <key in parent>, parent = frame,
--           fields = <plain Lua table of the parsed content>, depth = n }.
-- onClose(frame) is called for every container that closes; scan() returns
-- the top-level values (fields tables, complete or not) and whether the data
-- ended cleanly (no open container, no error).

local ESCAPES = { ['"'] = '"', ["\\"] = "\\", ["/"] = "/", b = "\b", f = "\f",
                  n = "\n", r = "\r", t = "\t" }
local REPLACEMENT = "\239\191\189"   -- U+FFFD

local function utf8Encode(cp)
  if cp < 0x80 then return char(cp) end
  if cp < 0x800 then
    return char(0xC0 + floor(cp / 0x40), 0x80 + cp % 0x40)
  end
  if cp < 0x10000 then
    return char(0xE0 + floor(cp / 0x1000), 0x80 + floor(cp / 0x40) % 0x40, 0x80 + cp % 0x40)
  end
  return char(0xF0 + floor(cp / 0x40000), 0x80 + floor(cp / 0x1000) % 0x40,
              0x80 + floor(cp / 0x40) % 0x40, 0x80 + cp % 0x40)
end
P.utf8Encode = utf8Encode

-- Read the JSON string whose opening quote is at s[i]. Returns the decoded
-- string and the index after the closing quote, or nil if it never closes.
-- Handles \" \\ \/ \b \f \n \r \t and \uXXXX, joining UTF-16 surrogate pairs;
-- a lone surrogate or malformed \u becomes U+FFFD. Raw bytes pass unchanged.
local function readString(s, i)
  local parts, j, segStart = nil, i + 1, i + 1
  while true do
    local k = find(s, '["\\]', j)
    if not k then return nil end
    if byte(s, k) == 34 then
      local tail = sub(s, segStart, k - 1)
      if not parts then return tail, k + 1 end
      parts[#parts + 1] = tail
      return table.concat(parts), k + 1
    end
    parts = parts or {}
    parts[#parts + 1] = sub(s, segStart, k - 1)
    local e = sub(s, k + 1, k + 1)
    if e == "" then return nil end
    if e == "u" then
      local hex = match(s, "^%x%x%x%x", k + 2)
      if not hex then
        parts[#parts + 1] = REPLACEMENT
        j = k + 2
      else
        local cp = tonumber(hex, 16)
        j = k + 6
        if cp >= 0xD800 and cp <= 0xDBFF then
          local lowHex = match(s, "^\\u(%x%x%x%x)", j)
          local low = lowHex and tonumber(lowHex, 16)
          if low and low >= 0xDC00 and low <= 0xDFFF then
            cp = 0x10000 + (cp - 0xD800) * 0x400 + (low - 0xDC00)
            j = j + 6
          else
            cp = nil
          end
        elseif cp >= 0xDC00 and cp <= 0xDFFF then
          cp = nil
        end
        parts[#parts + 1] = cp and utf8Encode(cp) or REPLACEMENT
      end
    else
      parts[#parts + 1] = ESCAPES[e] or e
      j = k + 2
    end
    segStart = j
  end
end

local NUMBER_INT = "^%-?%d+%.?%d*$"
local NUMBER_EXP = "^%-?%d+%.?%d*[eE][%+%-]?%d+$"

local function scan(s, onScalar, onClose)
  local roots = {}
  if type(s) ~= "string" then return roots, false end
  local n, i, top = #s, 1, nil

  local function open(c, key, parent)
    local f = { kind = (c == 123) and "object" or "array", key = key, parent = parent,
                fields = {}, depth = parent and (parent.depth + 1) or 1, index = 0 }
    f.state = (f.kind == "object") and "key" or "value"
    if parent then parent.fields[key] = f.fields else roots[#roots + 1] = f.fields end
    return f
  end

  local function close()
    local done = top
    top = top.parent
    if onClose then onClose(done) end
  end

  while true do
    i = find(s, "[^ \t\n\r]", i)
    if not i then return roots, top == nil end
    if top == nil then
      -- Between top-level values: skip junk up to the next array or object
      -- (this is what splits "[...][...]").
      local j = find(s, "[%[{]", i)
      if not j then return roots, true end
      top = open(byte(s, j), nil, nil)
      i = j + 1
    else
      local c, st = byte(s, i), top.state
      if st == "key" then                                   -- object: key or '}'
        if c == 125 then
          close(); i = i + 1
        elseif c == 34 then
          local str, nxt = readString(s, i)
          if not str then return roots, false end
          top.pendingKey = normKey(str)
          top.state = "colon"
          i = nxt
        else
          return roots, false
        end
      elseif st == "colon" then
        if c ~= 58 then return roots, false end
        top.state = "value"
        i = i + 1
      elseif st == "value" then
        if c == 93 and top.kind == "array" then             -- [] or a trailing comma
          close(); i = i + 1
        else
          local key
          if top.kind == "object" then
            key = top.pendingKey
          else
            top.index = top.index + 1
            key = top.index
          end
          top.state = "comma"
          if c == 123 or c == 91 then
            if top.depth >= P.MAX_DEPTH then return roots, false end
            top = open(c, key, top)
            i = i + 1
          elseif c == 34 then
            local str, nxt = readString(s, i)
            if not str then return roots, false end
            top.fields[key] = str
            if onScalar then onScalar(top, key, str) end
            i = nxt
          else
            local tok = match(s, "^[%w%.%+%-]+", i)
            if not tok then return roots, false end
            local nxt = i + #tok
            if nxt > n then return roots, false end           -- may be cut short
            local v
            if tok == "true" then
              v = true
            elseif tok == "false" then
              v = false
            elseif tok ~= "null" then
              if not (match(tok, NUMBER_INT) or match(tok, NUMBER_EXP)) then return roots, false end
              v = tonumber(tok)
              if v == nil then return roots, false end
            end
            if v ~= nil then top.fields[key] = v end
            if onScalar then onScalar(top, key, v) end
            i = nxt
          end
        end
      else                                                  -- "comma": ',' or the closer
        if c == 44 then
          top.state = (top.kind == "object") and "key" or "value"
          i = i + 1
        elseif (c == 125 and top.kind == "object") or (c == 93 and top.kind == "array") then
          close(); i = i + 1
        else
          return roots, false
        end
      end
    end
  end
end
P.scan = scan

---------------------------------------------------------------------------
-- Datagram splitting and decoding
---------------------------------------------------------------------------

-- Split a datagram into its top-level JSON arrays. String- and escape-aware
-- bracket-depth scanner: "[..][..]" yields two arrays, brackets inside strings
-- are ignored, junk between values is skipped and a bare top-level {...} is
-- returned wrapped as "[{...}]". An unterminated array at the end (a truncated
-- datagram) is returned as the remainder (from its opening bracket).
-- Returns list, remainder; the list also carries .remainder.
function P.extractArrays(data)
  local out, remainder = {}, ""
  if type(data) ~= "string" or data == "" then
    out.remainder = remainder
    return out, remainder
  end
  local n, i = #data, 1
  local depth, start, opener, inString = 0, nil, nil, false
  while i <= n do
    if inString then
      local k = find(data, '["\\]', i)
      if not k then break end
      if byte(data, k) == 92 then
        i = k + 2                                   -- skip the escaped character
      else
        inString = false
        i = k + 1
      end
    else
      local k = find(data, '[%[%]{}"]', i)
      if not k then break end
      local c = byte(data, k)
      if depth == 0 then
        if c == 91 or c == 123 then                 -- quotes/closers at depth 0 are junk
          depth, start, opener = 1, k, c
        end
      elseif c == 34 then
        inString = true
      elseif c == 91 or c == 123 then
        depth = depth + 1
      else
        depth = depth - 1
        if depth == 0 then
          local piece = sub(data, start, k)
          if opener == 123 then piece = "[" .. piece .. "]" end
          out[#out + 1] = piece
          start = nil
        end
      end
      i = k + 1
    end
  end
  if start then remainder = sub(data, start) end
  out.remainder = remainder
  return out, remainder
end

-- Copy of v with every string key trimmed and lower-cased, recursively. On a
-- collision (" presetId " and "presetId") the key that was already normal wins.
local function normalize(v, depth)
  if type(v) ~= "table" then return v end
  depth = depth or 1
  if depth > P.MAX_DEPTH then return v end
  local out = {}
  for k, x in pairs(v) do
    if type(k) == "string" then
      local nk = normKey(k)
      if nk ~= k then out[nk] = normalize(x, depth + 1) end
    end
  end
  for k, x in pairs(v) do
    if type(k) ~= "string" or normKey(k) == k then out[k] = normalize(x, depth + 1) end
  end
  return out
end
P.normalize = normalize

-- Decode one "[...]" string with the injected decoder (a plain function(s)
-- that returns a Lua table, or raises / returns nil, err on bad JSON). Always
-- pcall-protected. Returns true, {normalised objects} or false, errorMessage.
-- A bare object decodes as a list of one; non-object array elements are skipped.
function P.decode(arrStr, jsonDecode)
  if type(arrStr) ~= "string" then return false, "reply is not a string" end
  if jsonDecode == nil then return false, "no JSON decoder" end
  local ok, value, err = pcall(jsonDecode, arrStr)
  if not ok then return false, tostring(value) end
  if type(value) ~= "table" then
    return false, tostring(err or "reply is not a JSON array")
  end
  local list = {}
  if value[1] ~= nil or next(value) == nil then
    for _, item in ipairs(value) do
      if type(item) == "table" then list[#list + 1] = normalize(item) end
    end
  else
    list[1] = normalize(value)
  end
  return true, list
end

-- Convenience: every reply object in a datagram, plus the pieces that could
-- not be decoded (undecodable arrays and a truncated remainder) for salvage.
function P.parseDatagram(data, jsonDecode)
  local arrays, remainder = P.extractArrays(data)
  local objects, bad = {}, {}
  for _, arr in ipairs(arrays) do
    local ok, list = P.decode(arr, jsonDecode)
    if ok then
      for _, obj in ipairs(list) do objects[#objects + 1] = obj end
    else
      bad[#bad + 1] = arr
    end
  end
  if remainder ~= "" then bad[#bad + 1] = remainder end
  return objects, bad
end

---------------------------------------------------------------------------
-- Reply classification
---------------------------------------------------------------------------

-- "ok" | "error" | nil: the ack trimmed and lower-cased (" Ok" -> "ok").
function P.ackOf(obj)
  local a = field(obj, "ack")
  if type(a) ~= "string" then return nil end
  a = lower(trim(a))
  if a == "ok" then return "ok" end
  if a == "error" then return "error" end
  return nil
end

-- The echoed command code, upper-cased, or nil.
function P.cmdOf(obj)
  local c = field(obj, "cmd")
  if type(c) ~= "string" then return nil end
  c = upper(trim(c))
  if c == "" then return nil end
  return c
end

-- Guess which read a reply answers from its fields (for replies without cmd).
-- Checked in this order; the first match wins.
local SHAPES = {
  { "R0600", { "presets" } },
  { "R0400", { "screens" } },
  { "R0401", { "ftb", "blackout", "freeze", "screenfrz" } },
  { "R0103", { "isignal", "interfacetype" } },
  { "R0118", { "rate" } },
  { "R0405", { "screeninterfaces", "mosaic" } },
}

function P.shapeOf(obj)
  if type(obj) ~= "table" then return nil end
  for _, shape in ipairs(SHAPES) do
    for _, key in ipairs(shape[2]) do
      if field(obj, key) ~= nil then return shape[1] end
    end
  end
  return nil
end

-- Is cmd a read ("R....")?
function P.isRead(cmd)
  return type(cmd) == "string" and upper(sub(trim(cmd), 1, 1)) == "R"
end

---------------------------------------------------------------------------
-- Field parsers
---------------------------------------------------------------------------

-- {id, name} from one preset entry, or nil when it has no usable presetId.
local function presetEntry(e)
  if type(e) ~= "table" then return nil end
  local id = toId(field(e, "presetid"))
  if id == nil then return nil end
  return id, U.sanitizeName(nameString(field(e, "name")))
end

-- R0600: sorted { {id = presetId, name = sanitised}, ... } or nil when the
-- object has no presets list. Duplicate ids keep their first entry.
function P.parsePresets(obj)
  local arr = field(obj, "presets")
  if type(arr) ~= "table" then return nil end
  local list, seen = {}, {}
  for _, e in pairs(arr) do
    local id, name = presetEntry(e)
    if id ~= nil and not seen[id] then
      seen[id] = true
      list[#list + 1] = { id = id, name = name }
    end
  end
  return sortById(list)
end

-- R0400: sorted { {id = screenId, name = sanitised}, ... } or nil.
function P.parseScreens(obj)
  local arr = field(obj, "screens")
  if type(arr) ~= "table" then return nil end
  local list, seen = {}, {}
  for _, e in pairs(arr) do
    if type(e) == "table" then
      local id = toId(field(e, "screenid"))
      if id ~= nil and not seen[id] then
        seen[id] = true
        list[#list + 1] = { id = id, name = U.sanitizeName(nameString(field(e, "name"))) }
      end
    end
  end
  return sortById(list)
end

-- An "enable" flag that may be nested ({"enable":0}) or given directly.
local function enableOf(v)
  if type(v) == "table" then return bit01(field(v, "enable")) end
  return bit01(v)
end

-- R0401: { ftbBlackRaw = 0|1|nil, brightness = n|nil, freeze = 0|1|nil }.
-- Accepts the nested shape (Ftb.enable / Freeze.enable, QSC and H2-tested) and
-- the flat one (blackout / screenFrz, Companion fork). Values are RAW: the FTB
-- read polarity is applied by the caller (P.isBlack).
function P.parseScreenState(obj)
  local state = {}
  if type(obj) ~= "table" then return state end
  local raw = enableOf(field(obj, "ftb"))
  if raw == nil then raw = bit01(field(obj, "blackout")) end
  state.ftbBlackRaw = raw

  local fr = enableOf(field(obj, "freeze"))
  if fr == nil then fr = bit01(field(obj, "screenfrz")) end
  state.freeze = fr

  local b = field(obj, "brightness")
  if type(b) == "table" then b = field(b, "value") or field(b, "brightness") end
  if type(b) == "string" then b = trim(b) end
  b = toInt(b, nil)
  if b ~= nil and b >= 0 then state.brightness = b end
  return state
end

-- R0118: the init rate (100 = ready) or nil.
function P.parseInit(obj)
  local r = field(obj, "rate")
  if type(r) == "string" then r = trim(r) end
  return toInt(r, nil)
end

---------------------------------------------------------------------------
-- Salvage (decoding failed: truncated datagram, bad bytes, ...)
---------------------------------------------------------------------------

-- Every top-level object recoverable from raw text, normalised. Arrays are
-- flattened one level like P.decode. The last object may be incomplete.
-- Returns list, complete (true when the text parsed to the end cleanly).
function P.salvageObjects(raw)
  local roots, complete = scan(raw)
  local list = {}
  for _, v in ipairs(roots) do
    if v[1] ~= nil or next(v) == nil then
      for _, item in ipairs(v) do
        if type(item) == "table" then list[#list + 1] = item end
      end
    else
      list[#list + 1] = v
    end
  end
  return list, complete
end

-- Presets from complete entry objects only (an entry cut by truncation is
-- dropped). Key order and key case/spacing do not matter; \" and \uXXXX
-- (surrogate pairs included) are decoded. Sorted { {id, name}, ... }.
function P.salvagePresets(raw)
  local list, seen = {}, {}
  scan(raw, nil, function(frame)
    if frame.kind == "object" then
      local id, name = presetEntry(frame.fields)
      if id ~= nil and not seen[id] then
        seen[id] = true
        list[#list + 1] = { id = id, name = name }
      end
    end
  end)
  return sortById(list)
end

-- Same fields as parseScreenState, read from whatever part of an R0401 reply
-- survived. Only complete values are used.
function P.salvageScreenState(raw)
  local objects = P.salvageObjects(raw)
  local fallback
  for _, obj in ipairs(objects) do
    local st = P.parseScreenState(obj)
    if st.ftbBlackRaw ~= nil or st.brightness ~= nil or st.freeze ~= nil then return st end
    fallback = fallback or st
  end
  return fallback or {}
end

---------------------------------------------------------------------------
-- Raw commands (Composer action "Send Raw Command")
---------------------------------------------------------------------------

-- Wrap dealer-typed JSON as a command job. A bare {...} is wrapped in [ ] and
-- typographic double quotes are turned into plain ones; otherwise the text is
-- sent exactly as typed.
-- cmd is the first "cmd" value found (upper-cased); cmds lists EVERY cmd in the
-- text (check them all before allowing a raw send: a datagram may hold several
-- objects); kind is "read" only when every cmd is an R... read. cmd is nil
-- when no cmd can be found (malformed JSON).
function P.raw(json)
  local payload = trim(json)
  -- Typographic quotes (text pasted from a PDF or a word processor) -> ASCII.
  payload = string.gsub(payload, "\226\128[\156\157]", '"')
  if sub(payload, 1, 1) == "{" then payload = "[" .. payload .. "]" end
  local cmds, screenId = {}, nil
  scan(payload, function(frame, key, value)
    if frame.kind ~= "object" then return end
    if key == "cmd" and type(value) == "string" and trim(value) ~= "" then
      cmds[#cmds + 1] = upper(trim(value))
    elseif key == "screenid" and screenId == nil then
      screenId = toInt(value, nil)
    end
  end)
  local kind = (#cmds > 0) and "read" or "write"
  for _, c in ipairs(cmds) do
    if not P.isRead(c) then kind = "write" end
  end
  return { cmd = cmds[1], cmds = cmds, payload = payload, kind = kind, screenId = screenId }
end

return P
