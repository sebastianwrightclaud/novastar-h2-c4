-- lib/presets.lua
-- Preset cache, DYNAMIC_LIST building, slot -> preset mapping and the preset
-- part of the Setup Checklist.
--
-- Numbering: the H2 numbers presets from 0 (presetId). Everything the dealer
-- sees, and every "number" in this API, is 1-based like the H2 web UI:
-- number = presetId + 1. Display strings are "<number> - <name>".
--
-- Persistence (through u.persistGet / u.persistSet, so pcall-protected):
--   "presets.<screenId>"  the cache of one screen:
--                         { names = { ["<presetId>"] = name }, complete = bool, t = ms }
--                         (ids are stored as string keys so any serializer keeps them)
--   "presets.index"       { screen = <active screenId>, screens = { ["<id>"] = true } }
--   "map"                 the backup slot map: { ["<slot>"] = { n = number, name = nameAtMapping } }
-- Nothing is read or written until the first method call (never from PR.new),
-- so construct it anywhere but use it from OnDriverLateInit onwards.
--
-- Special list entries are the CALLER's job: items() never contains "(none)" or
-- "(last used)"; put them in front of the list yourself (PR.NONE, PR.LAST_USED).
--
-- Runs on Lua 5.1 and LuaJIT 2.1.

local U = require("lib.util")

local PR = {}

PR.NONE = "(none)"
PR.LAST_USED = "(last used)"
PR.MISSING = "(missing on H2)"
PR.FALLBACK_MIN = 64          -- numeric fallback always reaches at least this
PR.DEFAULT_MAX = 128          -- "Max Preset Number" default
PR.SLOTS = 8                  -- video inputs "Preset 1".."Preset 8"
PR.KEY_MAP = "map"
PR.KEY_INDEX = "presets.index"

local format, match = string.format, string.match

function PR.cacheKey(screenId)
  return format("presets.%d", screenId)
end

---------------------------------------------------------------------------
-- Helpers
---------------------------------------------------------------------------

-- A whole, finite, non-negative number (or digit string), else nil.
local function toId(v)
  if type(v) == "string" then
    v = U.trim(v)
    if not match(v, "^%d+$") then return nil end
  end
  local n = tonumber(v)
  if n == nil or n ~= n or n < 0 or n == math.huge or n ~= math.floor(n) then return nil end
  return n
end

local function toNumber1(v)          -- a 1-based preset number or slot, else nil
  local n = toId(v)
  if n == nil or n < 1 then return nil end
  return n
end

-- A preset number from a number or from a list value: "3 - Quad View" -> 3
-- (only the leading integer counts, so a mapping survives renames).
local function asNumber(v)
  if type(v) == "string" then return toNumber1(U.leadingInt(v)) end
  return toNumber1(v)
end

-- Sanitised preset name; a blank name reads "Preset <number>".
local function cleanName(name, id)
  if type(name) ~= "string" and type(name) ~= "number" then name = "" end
  name = U.sanitizeName(name)
  if name == "" then name = format("Preset %d", id + 1) end
  return name
end

-- {[presetId] = name} from a discovery result: a list of {id=, name=} (what
-- h2proto.parsePresets / salvagePresets return) or a map {[presetId] = name}.
-- The first entry wins for a duplicated id.
local function toNameMap(list)
  local out = {}
  if type(list) ~= "table" then return out end
  for _, v in ipairs(list) do
    if type(v) == "table" then
      local id = toId(v.id)
      if id ~= nil and out[id] == nil then out[id] = cleanName(v.name, id) end
    end
  end
  for k, v in pairs(list) do
    if type(v) == "table" then
      local id = toId(v.id)
      if id ~= nil and out[id] == nil then out[id] = cleanName(v.name, id) end
    elseif type(v) == "string" or type(v) == "number" then
      local id = toId(k)
      if id ~= nil and out[id] == nil then out[id] = cleanName(v, id) end
    end
  end
  return out
end

local function sortedKeys(t)
  local keys = {}
  for k in pairs(t) do keys[#keys + 1] = k end
  table.sort(keys)
  return keys
end

local function count(t)
  local n = 0
  for _ in pairs(t) do n = n + 1 end
  return n
end

-- Differences between two {[id] = name} maps (ids sorted).
local function diffNames(old, new)
  local d = { added = {}, removed = {}, renamed = {} }
  for _, id in ipairs(sortedKeys(new)) do
    if old[id] == nil then
      d.added[#d.added + 1] = id
    elseif old[id] ~= new[id] then
      d.renamed[#d.renamed + 1] = id
    end
  end
  for _, id in ipairs(sortedKeys(old)) do
    if new[id] == nil then d.removed[#d.removed + 1] = id end
  end
  d.any = (#d.added + #d.removed + #d.renamed) > 0
  return d
end

-- "3 - Quad View" -> 3, "Quad View"; "3" -> 3, nil; "(none)" -> nil.
-- The name is nil for a bare number and for the "(missing on H2)" marker.
function PR.parseItem(value)
  if type(value) == "number" then return toNumber1(value), nil end
  if type(value) ~= "string" then return nil end
  local n = toNumber1(U.leadingInt(value))
  if not n then return nil end
  -- Explicit [ \t] rather than %s: %s follows the C locale (UTF-8 safety).
  local name = match(value, "^[ \t]*%d+[ \t]*%-[ \t]*(.-)[ \t]*$")
  if name == "" or name == PR.MISSING then name = nil end
  return n, name
end

function PR.display(number, name)
  if name == nil or name == "" then return format("%d", number) end
  return format("%d - %s", number, name)
end

---------------------------------------------------------------------------
-- Instance
---------------------------------------------------------------------------

local Presets = {}
Presets.__index = Presets

function PR.new(u)
  return setmetatable({
    u = u,
    loaded = false,
    screenId = 0,              -- active H2 screen (0-based)
    caches = {},               -- [screenId] = { names = {[id]=name}, discovered, complete, t }
    known = {},                -- [screenId] = true for every screen with a persisted cache
    map = {},                  -- [slot] = { n = number, name = nameAtMapping|nil }
    maxPresetNumber = PR.DEFAULT_MAX,
  }, Presets)
end

function Presets:_log(level, fmt, ...)
  if self.u and self.u.log then self.u.log(level, fmt, ...) end
end

function Presets:_now()
  if self.u and self.u.nowMs then
    local ok, t = pcall(self.u.nowMs)
    if ok then return t end
  end
  return nil
end

function Presets:_saveIndex()
  local screens = {}
  for id in pairs(self.known) do screens[format("%d", id)] = true end
  self.u.persistSet(PR.KEY_INDEX, { screen = self.screenId, screens = screens })
end

function Presets:_saveMap()
  local out = {}
  for slot, m in pairs(self.map) do out[format("%d", slot)] = { n = m.n, name = m.name } end
  self.u.persistSet(PR.KEY_MAP, out)
end

function Presets:_saveCache(screenId)
  local c = self.caches[screenId]
  local names = {}
  for id, name in pairs(c.names) do names[format("%d", id)] = name end
  self.u.persistSet(PR.cacheKey(screenId), { names = names, complete = c.complete, t = c.t })
  if not self.known[screenId] then
    self.known[screenId] = true
    self:_saveIndex()
  end
end

-- Load the index and the map on first use.
function Presets:_ensure()
  if self.loaded then return end
  self.loaded = true
  local index = self.u.persistGet(PR.KEY_INDEX, nil)
  if type(index) == "table" then
    self.screenId = toId(index.screen) or 0
    if type(index.screens) == "table" then
      for k in pairs(index.screens) do
        local id = toId(k)
        if id then self.known[id] = true end
      end
    end
  end
  local map = self.u.persistGet(PR.KEY_MAP, nil)
  if type(map) == "table" then
    for k, m in pairs(map) do
      local slot = toNumber1(k)
      local n = type(m) == "table" and toNumber1(m.n) or nil
      if slot and n then
        local name = (type(m.name) == "string" and m.name ~= "") and m.name or nil
        self.map[slot] = { n = n, name = name }
      end
    end
  end
end

-- The cache of one screen, loaded from persistence on first use.
function Presets:_cache(screenId)
  local c = self.caches[screenId]
  if c then return c end
  c = { names = {}, discovered = false, complete = false }
  local stored = self.u.persistGet(PR.cacheKey(screenId), nil)
  if type(stored) == "table" and type(stored.names) == "table" then
    for k, name in pairs(stored.names) do
      local id = toId(k)
      if id and (type(name) == "string" or type(name) == "number") then
        c.names[id] = cleanName(name, id)
      end
    end
    c.discovered = true
    c.complete = stored.complete == true
    c.t = tonumber(stored.t)
    self.known[screenId] = true
  end
  self.caches[screenId] = c
  return c
end

function Presets:_active()
  self:_ensure()
  return self:_cache(self.screenId)
end

-- Record the current H2 name as the name-at-mapping of any mapping that has
-- none yet (it was mapped by number while the list was unknown), so a later
-- rename can be detected.
function Presets:_adoptNames()
  local cache = self:_active()
  local dirty = false
  for _, m in pairs(self.map) do
    if m.name == nil and cache.names[m.n - 1] ~= nil then
      m.name = cache.names[m.n - 1]
      dirty = true
    end
  end
  if dirty then self:_saveMap() end
end

---------------------------------------------------------------------------
-- Screen and limits
---------------------------------------------------------------------------

-- Switch the active screen (0-based); its cache is loaded from persistence.
-- Returns true when the screen changed.
function Presets:setScreen(screenId)
  self:_ensure()
  local id = toId(screenId)
  if id == nil or id == self.screenId then return false end
  self.screenId = id
  self:_saveIndex()
  return true
end

function Presets:screen()
  self:_ensure()
  return self.screenId
end

-- "Max Preset Number" (the numeric fallback reaches at least this). Returns
-- true when it changed (the lists need a redraw while discovery is partial).
function Presets:setMaxPresetNumber(n)
  n = toNumber1(n)
  if n == nil or n == self.maxPresetNumber then return false end
  self.maxPresetNumber = n
  return true
end

---------------------------------------------------------------------------
-- Discovery
---------------------------------------------------------------------------

-- Store an R0600 result for screenId (which also becomes the active screen).
--   list:     { {id = presetId, name = name}, ... } or { [presetId] = name }
--   complete: true when the whole list was read. A partial (salvaged) result is
--             merged into the cache: entries it lacks are kept.
-- An empty list is never treated as complete (an H2 that is still booting
-- answers R0600 with no presets): it leaves a populated cache untouched and
-- otherwise counts as partial. Use clear() to really empty the cache.
-- Returns changed (the list content or its complete flag changed, i.e. the
-- DYNAMIC_LISTs need a redraw) and a diff { added, removed, renamed } of ids.
function Presets:setFromDiscovery(screenId, list, complete)
  self:_ensure()
  local id = toId(screenId)
  if id ~= nil then self:setScreen(id) end
  local cache = self:_active()
  local incoming = toNameMap(list)
  complete = complete and true or false

  if complete and next(incoming) == nil then
    -- An empty answer is never authoritative: an H2 that is still booting
    -- reports no presets. Keep a populated cache untouched; otherwise record
    -- the attempt as partial so the numeric fallback stays in the lists.
    if next(cache.names) ~= nil then
      self:_log("warn", "Preset list for screen %d came back empty; keeping the %d cached presets",
        self.screenId + 1, count(cache.names))
      return false, diffNames(cache.names, cache.names)
    end
    self:_log("warn", "Preset list for screen %d came back empty", self.screenId + 1)
    complete = false
  end

  local names = incoming
  if not complete then
    names = {}
    for pid, name in pairs(cache.names) do names[pid] = name end
    for pid, name in pairs(incoming) do names[pid] = name end
  end

  local diff = diffNames(cache.names, names)
  local changed = diff.any or (cache.complete ~= complete)
  cache.names = names
  cache.complete = complete
  cache.discovered = true
  cache.t = self:_now()
  self:_saveCache(self.screenId)
  self:_adoptNames()
  return changed, diff
end

-- Forget the cached preset lists of every screen (and the slot map too when
-- alsoMap is true). The next discovery starts from scratch.
function Presets:clear(alsoMap)
  self:_ensure()
  for sid in pairs(self.known) do self.u.persistSet(PR.cacheKey(sid), nil) end
  for sid in pairs(self.caches) do self.u.persistSet(PR.cacheKey(sid), nil) end
  self.caches = {}
  self.known = {}
  self:_saveIndex()
  if alsoMap then
    self.map = {}
    self.u.persistSet(PR.KEY_MAP, nil)
  end
end

-- Summary of the active screen's list for the "Presets Discovered" property:
-- { screenId, count, discovered, complete, t (ms of the last discovery) }.
function Presets:info()
  local cache = self:_active()
  return { screenId = self.screenId, count = count(cache.names), discovered = cache.discovered,
           complete = cache.complete, t = cache.t }
end

---------------------------------------------------------------------------
-- Lookups (1-based numbers)
---------------------------------------------------------------------------

-- The H2 name of preset `number` (a number or a list value such as
-- "3 - Quad View"), or nil when it is not in the cache.
function Presets:nameOf(number)
  local n = asNumber(number)
  if not n then return nil end
  return self:_active().names[n - 1]
end

-- true: on the H2. false: a complete list does not have it. nil: unknown
-- (no list yet, or only a partial one).
function Presets:exists(number)
  local n = asNumber(number)
  if not n then return nil end
  local cache = self:_active()
  if cache.names[n - 1] ~= nil then return true end
  if cache.discovered and cache.complete then return false end
  return nil
end

-- "3 - Quad View", "5 - (missing on H2)" or a bare "7" when nothing is known.
function Presets:displayOf(number)
  local n = asNumber(number)
  if not n then return nil end
  local name = self:nameOf(n)
  if name then return PR.display(n, name) end
  if self:exists(n) == false then return PR.display(n, PR.MISSING) end
  return PR.display(n)
end

-- The known presets of the active screen, sorted:
-- { {number = n, id = presetId, name = name, text = "n - name"}, ... }.
function Presets:list()
  local cache = self:_active()
  local out = {}
  for _, pid in ipairs(sortedKeys(cache.names)) do
    local name = cache.names[pid]
    out[#out + 1] = { number = pid + 1, id = pid, name = name, text = PR.display(pid + 1, name) }
  end
  return out
end

-- Highest preset number used by any slot mapping (0 when none).
function Presets:highestMapped()
  self:_ensure()
  local top = 0
  for _, m in pairs(self.map) do
    if m.n > top then top = m.n end
  end
  return top
end

-- DYNAMIC_LIST items for a preset property or command parameter, sorted by number:
--   * "<n> - <name>" for every cached preset of the active screen;
--   * while discovery is partial or missing, bare numbers "1".."max(64, highest
--     mapped, Max Preset Number)" for every number without a name;
--   * with a complete list, "<n> - (missing on H2)" for mapped numbers it lacks;
--   * every value in includeExtra (a string or a list of strings) that starts
--     with a number, verbatim, so stored property values stay selectable
--     (Control4 requires the current value to be in the list). Values without a
--     leading number ("(none)", "(last used)", "") are left to the caller.
function Presets:items(includeExtra)
  local cache = self:_active()
  local entries, seen = {}, {}
  local function add(n, rank, text)
    if seen[text] then return end
    seen[text] = true
    entries[#entries + 1] = { n = n, rank = rank, seq = #entries + 1, text = text }
  end

  for pid, name in pairs(cache.names) do add(pid + 1, 0, PR.display(pid + 1, name)) end

  if cache.discovered and cache.complete then
    for _, m in pairs(self.map) do
      if cache.names[m.n - 1] == nil then add(m.n, 0, PR.display(m.n, PR.MISSING)) end
    end
  else
    local top = math.max(PR.FALLBACK_MIN, self:highestMapped(), self.maxPresetNumber)
    for n = 1, top do
      if cache.names[n - 1] == nil then add(n, 0, PR.display(n)) end
    end
  end

  local extras = includeExtra
  if type(extras) == "string" then extras = { extras } end
  if type(extras) == "table" then
    for _, x in ipairs(extras) do
      if type(x) == "string" then
        local n = toNumber1(U.leadingInt(x))
        if n then add(n, 1, x) end
      end
    end
  end

  table.sort(entries, function(a, b)
    if a.n ~= b.n then return a.n < b.n end
    if a.rank ~= b.rank then return a.rank < b.rank end
    return a.seq < b.seq
  end)
  local out = {}
  for i, e in ipairs(entries) do out[i] = e.text end
  return out
end

---------------------------------------------------------------------------
-- Slot map (backup of the "Preset N Layout" properties)
---------------------------------------------------------------------------

-- number (1-based) and the name stored at mapping time, or nil for "(none)".
function Presets:mapGet(slot)
  self:_ensure()
  local m = self.map[toNumber1(slot) or -1]
  if not m then return nil end
  return m.n, m.name
end

-- Map slot to preset `number` (nil = "(none)"). `number` may also be the
-- property value itself ("3 - Quad View", "(none)"): the leading integer is the
-- mapping and the text after " - " the name at mapping time. nameAtMapping is
-- the name the dealer saw when choosing; when it is nil (and the value carries
-- no name) the stored name is kept if the number is unchanged, else the
-- current cached name is used. Persisted under "map".
-- Returns true when the stored mapping changed.
function Presets:mapSet(slot, number, nameAtMapping)
  self:_ensure()
  local s = toNumber1(slot)
  if not s then return false end
  local n
  if type(number) == "string" then
    local parsedName
    n, parsedName = PR.parseItem(number)
    if nameAtMapping == nil then nameAtMapping = parsedName end
  else
    n = toNumber1(number)
  end
  local old = self.map[s]
  local entry = nil
  if n then
    local name = nil
    if type(nameAtMapping) == "string" then
      name = U.sanitizeName(nameAtMapping)
      if name == "" or name == PR.MISSING then name = nil end
    end
    if name == nil then
      if old and old.n == n then name = old.name else name = self:nameOf(n) end
    end
    entry = { n = n, name = name }
  end
  local changed
  if old == nil or entry == nil then
    changed = old ~= entry
  else
    changed = old.n ~= entry.n or old.name ~= entry.name
  end
  self.map[s] = entry
  if changed then self:_saveMap() end
  return changed
end

---------------------------------------------------------------------------
-- Setup Checklist (preset part)
---------------------------------------------------------------------------

-- Preset problems for the Setup Checklist. opts.slots limits the check to the
-- slots in use (default 8). Returns a list of display strings and a parallel
-- list of records { kind = "missing"|"changed"|"partial"|"undiscovered",
-- slot, number, was, now, count, text } so the caller can filter by kind.
function Presets:checklist(opts)
  local cache = self:_active()
  local slots = toNumber1(type(opts) == "table" and opts.slots or nil) or PR.SLOTS
  local issues, records = {}, {}
  local function add(rec)
    records[#records + 1] = rec
    issues[#issues + 1] = rec.text
  end

  for slot = 1, slots do
    local m = self.map[slot]
    if m then
      local current = cache.names[m.n - 1]
      if current == nil and cache.discovered and cache.complete then
        add({ kind = "missing", slot = slot, number = m.n,
              text = format("Preset %d Layout: H2 preset %d missing", slot, m.n) })
      elseif current ~= nil and m.name ~= nil and current ~= m.name then
        add({ kind = "changed", slot = slot, number = m.n, was = m.name, now = current,
              text = format("Preset %d Layout: H2 preset %d changed (was '%s', now '%s')",
                slot, m.n, m.name, current) })
      end
    end
  end

  if not cache.discovered then
    add({ kind = "undiscovered", text = "Preset list not read from the H2 yet" })
  elseif not cache.complete then
    local n = count(cache.names)
    add({ kind = "partial", count = n, text = format("Preset list partial (%d found)", n) })
  end
  return issues, records
end

return PR
