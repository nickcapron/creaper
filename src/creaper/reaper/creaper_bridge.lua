-- @description creaper bridge: lets Claude work in REAPER through the creaper MCP server
-- @author nickcapron
-- @version 0.65.0
-- @link https://github.com/nickcapron/creaper
-- @provides
--   [nomain] creaper_json.lua
--   [main] creaper_chat.lua
-- @about
--   Keep this script running while you use creaper. It watches a folder in
--   REAPER's resource path for requests from the creaper MCP server, runs them
--   with the ReaScript API and writes the answers back.
--
--   Every change it makes is a named undo point ("creaper: ..."), so Ctrl+Z
--   reverts anything Claude did.

local BRIDGE_VERSION = "0.65.0"
local PROTOCOL = 2

----------------------------------------------------------------------- JSON

-- Shared with creaper_chat.lua; lives next to this script.
local SCRIPT_DIR = debug.getinfo(1, "S").source:match("^@(.*[\\/])") or ""
local json = dofile(SCRIPT_DIR .. "creaper_json.lua")

---------------------------------------------------------------------- paths

local SEP = package.config:sub(1, 1)
local function join(...) return table.concat({ ... }, SEP) end

local BRIDGE_DIR = join(reaper.GetResourcePath(), "creaper")
local REQUESTS_DIR = join(BRIDGE_DIR, "requests")   -- protocol 2: <id>.json per request
local RESPONSES_DIR = join(BRIDGE_DIR, "responses") -- protocol 2: <id>.json per answer
local REQUEST_PATH = join(BRIDGE_DIR, "request.json")   -- protocol 1 (older servers)
math.randomseed(os.time())
local INSTANCE = string.format("%d%04d", os.time(), math.random(0, 9999))   -- this run of the bridge
local RESPONSE_PATH = join(BRIDGE_DIR, "response.json") -- protocol 1
local HEARTBEAT_PATH = join(BRIDGE_DIR, "bridge.json")
local RENDER_DIR = join(BRIDGE_DIR, "renders")

-------------------------------------------------------------------- helpers

-- Errors raised with fail() are shown to the user as-is; anything else is a
-- bug and gets a traceback.
local function fail(msg) error({ message = msg }, 0) end

local function int(x) return math.tointeger(math.floor(x + 0.5)) end

-- Which plugin settings creaper has changed, by track and plugin GUID, so a save-as
-- can check exactly those after REAPER reopens the file (comparing every parameter
-- flagged meters and self-modulating values as "reset"). Wrapping the API function
-- here catches every place the bridge sets one; this script has its own `reaper`
-- table, so nothing outside creaper is affected.
local touched_params = {}
do
  local set_param = reaper.TrackFX_SetParamNormalized
  reaper.TrackFX_SetParamNormalized = function(t, fx, param, value)
    local ok, key = pcall(function()
      local tkey = "master"
      if t ~= reaper.GetMasterTrack(0) then tkey = reaper.GetTrackGUID(t) end
      return tkey .. reaper.TrackFX_GetFXGUID(t, fx)
    end)
    if ok and key then
      touched_params[key] = touched_params[key] or {}
      touched_params[key][param] = true
    end
    return set_param(t, fx, param, value)
  end
end

-- REAPER doesn't notice these edits by itself: an undo block that only makes a MIDI item
-- or adds notes leaves no undo step, so Ctrl+Z skipped back over it, and undoing a later
-- change could take the item away (seen in 7.58: undoing a freeze lost the track's notes).
-- Every item they touch is remembered here, and with_undo tells REAPER about it.
local midi_touched = {}
do
  local function watch(name, item_of)
    local original = reaper[name]
    reaper[name] = function(first, ...)
      local result = table.pack(original(first, ...))
      local ok, item = pcall(item_of, first, result[1])
      if ok and item then midi_touched[item] = true end
      return table.unpack(result, 1, result.n)
    end
  end
  local function of_take(take) return reaper.GetMediaItemTake_Item(take) end
  for _, name in ipairs({ "MIDI_InsertNote", "MIDI_DeleteNote", "MIDI_InsertCC", "MIDI_DeleteCC",
                          "MIDI_InsertTextSysexEvt", "MIDI_DeleteTextSysexEvt" }) do
    watch(name, of_take)
  end
  watch("MIDI_SetItemExtents", function(item) return item end)
  watch("CreateNewMIDIItemInProj", function(_, item) return item end)
end

local function mark_midi_touched()
  for item in pairs(midi_touched) do
    if reaper.ValidatePtr(item, "MediaItem*") then
      reaper.MarkTrackItemsDirty(reaper.GetMediaItem_Track(item), item)
    end
  end
  midi_touched = {}
end

local function round(x, places)
  local m = 10 ^ (places or 3)
  return math.floor(x * m + 0.5) / m
end
local function amp_to_db(a)
  if a < 1e-8 then return -150.0 end
  return round(20 * math.log(a, 10), 2)
end
local function db_to_amp(db) return 10 ^ (db / 20) end

-- Which of Claude's turns and tool calls an undo step belongs to, kept in the step's own
-- name: "creaper #12.3: add ReaComp to Vocal" is the third tool call that changed something
-- in turn 12. REAPER's undo history is the only record that stays right when the user
-- presses Ctrl+Z or edits in between, so undo_group reads the groups back from there.
-- A request names its turn (the chat panel's: one per message) and its tool call; outside
-- the panel nobody knows where a message starts, so each tool call is a turn of its own.
local undo_groups = { tag = nil, turns = {} }

-- The numbers this request's steps carry. The turn counter outlives REAPER's session: a
-- project can be saved with its undo history, and an old #3 must not join a new one.
function undo_groups.numbers()
  local tag = undo_groups.tag
  local key = tag and (tag.turn or tag.job)
  if not key then return nil end
  local turn = undo_groups.turns[key]
  if not turn then
    local n = (math.tointeger(tonumber(reaper.GetExtState("creaper", "undo_turn"))) or 0) + 1
    reaper.SetExtState("creaper", "undo_turn", tostring(n), true)
    turn = { n = n, jobs = {}, count = 0, below = {} }
    undo_groups.turns[key] = turn
    undo_groups.turns[n] = turn
  end
  local job = tag.job or ""
  if not turn.jobs[job] then
    turn.count = turn.count + 1
    turn.jobs[job] = turn.count
  end
  return turn, turn.jobs[job]
end

-- The name for a step about to be made. Remembers what lay under the turn's and the tool
-- call's first step in this project, so an undo can tell whether it got all the way down.
function undo_groups.label(description)
  local turn, job = undo_groups.numbers()
  if not turn then return "creaper: " .. description end
  local project, under = tostring(reaper.EnumProjects(-1)), reaper.Undo_CanUndo2(0) or ""
  local below = turn.below[project] or { jobs = {} }
  turn.below[project] = below
  below.turn = below.turn or under
  below.jobs[job] = below.jobs[job] or under
  return string.format("creaper #%d.%d: %s", turn.n, job, description)
end

-- Saving under a new name reopens the project, and its undo history starts empty: what the
-- turns did before can't be undone any more, so an undo of one is never complete.
function undo_groups.history_lost()
  local project = tostring(reaper.EnumProjects(-1))
  for _, turn in pairs(undo_groups.turns) do
    local below = turn.below[project]
    if below then
      below.turn = "(the project was reopened)"
      for job in pairs(below.jobs) do below.jobs[job] = below.turn end
    end
  end
end

local function with_undo(description, fn)
  local label = undo_groups.label(description)
  reaper.Undo_BeginBlock2(0)
  reaper.PreventUIRefresh(1)
  local ok, result = pcall(fn)
  pcall(mark_midi_touched)
  reaper.PreventUIRefresh(-1)
  reaper.Undo_EndBlock2(0, label, -1)
  reaper.TrackList_AdjustWindows(false)
  reaper.UpdateArrange()
  if not ok then error(result, 0) end
  return result
end

-- REAPER closes the audio device for every offline render and opens it again after,
-- and opening WaveOut takes over a second: measured in the test REAPER, 8 bars of a
-- ten-track song rendered in 3.3-3.8 s with the device open and 2.1-2.4 s with it
-- closed. A mix's calibration is dozens of renders in a row, so the bridge closes the
-- device at a render and leaves it closed until the renders stop (DEVICE_IDLE_S),
-- until the transport is asked to play or record, or until REAPER opens it itself
-- (pressing play does: measured, the transport runs and the device comes back).
local DEVICE_IDLE_S = 20
local device_closed_at = nil

-- Audio_IsRunning answers 0 or 1, and 0 counts as true in Lua: always compare.
local function audio_is_running()
  local r = reaper.Audio_IsRunning()
  return r == true or r == 1
end

local function close_audio_for_renders()
  if reaper.GetPlayState() == 0 and audio_is_running() then
    reaper.Audio_Quit()
    device_closed_at = reaper.time_precise()
  elseif device_closed_at then
    device_closed_at = reaper.time_precise() -- still ours to reopen; the idle clock restarts
  end
  -- A device the user closed (or that won't open) is left as it is.
end

local function ensure_audio()
  if device_closed_at then
    device_closed_at = nil
    if not audio_is_running() then reaper.Audio_Init() end
  end
end

------------------------------------------------------------- musical time

local function qn_to_time(qn) return reaper.TimeMap2_QNToTime(0, qn) end
local function time_to_qn(t) return reaper.TimeMap2_timeToQN(0, t) end

local function time_to_pos(t)
  local beat, measures, beats_in_bar = reaper.TimeMap2_timeToBeats(0, t)
  local bar = math.tointeger(measures) + 1
  beat = round(beat + 1, 3)
  -- A moment a hair before a bar line rounds up to the line: that is beat 1 of the next
  -- bar, not "beat 5" of this one (seen live: an item recorded from bar 3 read as bar 2, beat 5).
  if beats_in_bar and beats_in_bar > 0 and beat >= beats_in_bar + 1 then
    bar, beat = bar + 1, round(beat - beats_in_bar, 3)
  end
  return { seconds = round(t, 3), bar = bar, beat = beat, qn = round(time_to_qn(t), 3) }
end

-- Bars and beats are 1-based like REAPER's ruler. A fractional bar is a
-- fraction of that bar; beats are in time-signature beats (eighths in 6/8).
local function bar_to_qn(bar, beat)
  if bar < 1 then fail("bars start at 1") end
  local whole = math.floor(bar)
  local _, qn_start, qn_end, _, denom = reaper.TimeMap_GetMeasureInfo(0, math.tointeger(whole) - 1)
  local qn = qn_start + (bar - whole) * (qn_end - qn_start)
  if beat then qn = qn + (beat - 1) * 4 / denom end
  return qn
end

-- Reads <prefix>_bar (+ <prefix>_beat), <prefix>_qn or <prefix>_seconds.
local function resolve_qn(p, prefix, default)
  local bar = p[prefix .. "_bar"]
  if bar then return bar_to_qn(bar, p[prefix .. "_beat"]) end
  if p[prefix .. "_qn"] then return p[prefix .. "_qn"] end
  local s = p[prefix .. "_seconds"]
  if s then return time_to_qn(s) end
  return default
end

local function bar_length_qn_at(qn)
  local _, qn_start, qn_end = reaper.TimeMap_QNToMeasures(0, qn)
  return qn_end - qn_start
end

----------------------------------------------------------------- tracks

local function track_name(t)
  if t == reaper.GetMasterTrack(0) then return "MASTER" end
  local _, name = reaper.GetSetMediaTrackInfo_String(t, "P_NAME", "", false)
  return name
end

local function track_number(t)
  local n = reaper.GetMediaTrackInfo_Value(t, "IP_TRACKNUMBER")
  if n == -1 then return "master" end
  return math.tointeger(n)
end

local function track_ref(t)
  if not t then return nil end
  return { number = track_number(t), name = track_name(t) }
end

-- Tracks by number, "master", or name. Names match exactly first, then as a
-- substring, unless `exact` is set (for destructive commands).
local function get_track(ref, exact)
  if ref == nil then fail("a track is required") end
  local n = tonumber(ref)
  if n then
    local t = reaper.GetTrack(0, int(n) - 1)
    if not t then
      fail(string.format("there is no track %d (the project has %d tracks)", int(n), reaper.CountTracks(0)))
    end
    return t
  end
  local wanted = tostring(ref):lower()
  if wanted == "master" then return reaper.GetMasterTrack(0) end
  -- A track's GUID (from the overview) names exactly one track, whatever its name
  -- and wherever it has moved: jobs that change many tracks use it.
  if wanted:match("^{%x+%-%x+%-%x+%-%x+%-%x+}$") then
    for i = 0, reaper.CountTracks(0) - 1 do
      local t = reaper.GetTrack(0, i)
      if reaper.GetTrackGUID(t):lower() == wanted then return t end
    end
    fail("that track is no longer in the project")
  end
  local partial
  for i = 0, reaper.CountTracks(0) - 1 do
    local t = reaper.GetTrack(0, i)
    local _, name = reaper.GetTrackName(t)
    name = name:lower()
    if name == wanted then return t end
    if not partial and name:find(wanted, 1, true) then partial = t end
  end
  if partial and exact then
    local _, name = reaper.GetTrackName(partial)
    fail("there is no track named exactly '" .. tostring(ref) .. "' (did you mean '" .. name
      .. "'? Use its exact name or number)")
  end
  if partial then return partial end
  fail("there is no track named '" .. tostring(ref) .. "'")
end

-- The insert index just after a track and, when it's a folder, everything inside it.
-- A track inserted straight after a folder track becomes its first child, and one fed
-- by the folder would then feed back into it (REAPER silences the loop).
local function index_after(t)
  local index = int(reaper.GetMediaTrackInfo_Value(t, "IP_TRACKNUMBER"))
  if reaper.GetMediaTrackInfo_Value(t, "I_FOLDERDEPTH") ~= 1 then return index end
  local depth, count = 1, reaper.CountTracks(0)
  while depth > 0 and index < count do
    depth = depth + int(reaper.GetMediaTrackInfo_Value(reaper.GetTrack(0, index), "I_FOLDERDEPTH"))
    index = index + 1
  end
  return index
end

local function color_hex(native)
  if native == 0 then return nil end
  local r, g, b = reaper.ColorFromNative(native & 0xFFFFFF)
  return string.format("#%02X%02X%02X", r, g, b)
end

local function set_color(t, hex)
  local r, g, b = tostring(hex):match("^#?(%x%x)(%x%x)(%x%x)$")
  if not r then fail("colors look like #RRGGBB") end
  reaper.SetTrackColor(t, reaper.ColorToNative(tonumber(r, 16), tonumber(g, 16), tonumber(b, 16)))
end

local function fx_name(t, i)
  local _, name = reaper.TrackFX_GetFXName(t, i, "")
  return name
end

local function track_summary(t)
  local master = t == reaper.GetMasterTrack(0)
  local fx = {}
  for i = 0, reaper.TrackFX_GetCount(t) - 1 do
    local name = fx_name(t, i)
    if not reaper.TrackFX_GetEnabled(t, i) then name = name .. " (bypassed)" end
    fx[#fx + 1] = name
  end
  local summary = {
    number = track_number(t),
    name = track_name(t),
    volume_db = amp_to_db(reaper.GetMediaTrackInfo_Value(t, "D_VOL")),
    pan = round(reaper.GetMediaTrackInfo_Value(t, "D_PAN"), 3),
    -- The master reports its mute through GetMasterMuteSoloFlags, not B_MUTE.
    mute = master and (reaper.GetMasterMuteSoloFlags() & 1 ~= 0) or (not master and reaper.GetMediaTrackInfo_Value(t, "B_MUTE") == 1),
    fx = fx,
  }
  if not master then
    summary.guid = reaper.GetTrackGUID(t)
    summary.solo = reaper.GetMediaTrackInfo_Value(t, "I_SOLO") > 0
    summary.armed = reaper.GetMediaTrackInfo_Value(t, "I_RECARM") == 1
    summary.selected = reaper.IsTrackSelected(t)
    summary.item_count = reaper.CountTrackMediaItems(t)
    summary.color = color_hex(reaper.GetTrackColor(t))
    if reaper.GetMediaTrackInfo_Value(t, "I_FOLDERDEPTH") == 1 then summary.is_folder = true end
    local parent = reaper.GetParentTrack(t)
    if parent then summary.parent = track_number(parent) end
  end
  return summary
end

-- Used by send_info here and by get_routing further down: one table, declared once.
local SEND_MODES = { [0] = "post-fader", [1] = "pre-fx", [2] = "post-fx", [3] = "post-fx" }
local SEND_MODE_IDS = { ["post-fader"] = 0, ["pre-fx"] = 1, ["post-fx"] = 3 }

local function send_info(t, category, i)
  local other = reaper.GetTrackSendInfo_Value(t, category, i, category == 0 and "P_DESTTRACK" or "P_SRCTRACK")
  return {
    [category == 0 and "destination" or "source"] = track_ref(other),
    volume_db = amp_to_db(reaper.GetTrackSendInfo_Value(t, category, i, "D_VOL")),
    pan = round(reaper.GetTrackSendInfo_Value(t, category, i, "D_PAN"), 3),
    mute = reaper.GetTrackSendInfo_Value(t, category, i, "B_MUTE") == 1,
    mode = SEND_MODES[int(reaper.GetTrackSendInfo_Value(t, category, i, "I_SENDMODE"))] or "other",
  }
end

------------------------------------------------------------------ items

local function item_guid(item)
  local _, guid = reaper.GetSetMediaItemInfo_String(item, "GUID", "", false)
  return guid
end

local function find_item(id)
  if not id then fail("an item_id is required") end
  if id == "selected" then
    return reaper.GetSelectedMediaItem(0, 0) or fail("no item is selected")
  end
  for i = 0, reaper.CountMediaItems(0) - 1 do
    local item = reaper.GetMediaItem(0, i)
    if item_guid(item) == id then return item end
  end
  fail("no item has id " .. tostring(id) .. " (ids come from get_track_details or create_midi_item)")
end

local function midi_take(item)
  local take = reaper.GetActiveTake(item)
  if not take or not reaper.TakeIsMIDI(take) then fail("that item isn't a MIDI item") end
  return take
end

local function item_bounds_qn(item)
  local pos = reaper.GetMediaItemInfo_Value(item, "D_POSITION")
  local len = reaper.GetMediaItemInfo_Value(item, "D_LENGTH")
  return time_to_qn(pos), time_to_qn(pos + len)
end

local function item_info(item)
  local pos = reaper.GetMediaItemInfo_Value(item, "D_POSITION")
  local len = reaper.GetMediaItemInfo_Value(item, "D_LENGTH")
  local start_qn, end_qn = item_bounds_qn(item)
  local info = {
    id = item_guid(item),
    track = track_number(reaper.GetMediaItem_Track(item)),
    start = time_to_pos(pos),
    ["end"] = time_to_pos(pos + len),
    length_qn = round(end_qn - start_qn, 3),
    length_seconds = round(len, 3),
    muted = reaper.GetMediaItemInfo_Value(item, "B_MUTE") == 1,
    selected = reaper.IsMediaItemSelected(item),
  }
  local take = reaper.GetActiveTake(item)
  if not take then
    info.type = "empty"
  else
    local _, name = reaper.GetSetMediaItemTakeInfo_String(take, "P_NAME", "", false)
    info.name = name
    if reaper.TakeIsMIDI(take) then
      info.type = "midi"
      local _, notes = reaper.MIDI_CountEvts(take)
      info.note_count = notes
    else
      info.type = "audio"
      local source = reaper.GetMediaItemTake_Source(take)
      if source then info.file = reaper.GetMediaSourceFileName(source, "") end
    end
  end
  return info
end

-------------------------------------------------------------------- FX

local function get_fx(t, ref)
  local count = reaper.TrackFX_GetCount(t)
  if count == 0 then fail("track '" .. track_name(t) .. "' has no FX") end
  local n = tonumber(ref)
  if n then
    local i = int(n) - 1
    if i < 0 or i >= count then
      fail(string.format("FX %d doesn't exist (the track has %d FX)", int(n), count))
    end
    return i
  end
  local wanted = tostring(ref):lower()
  for i = 0, count - 1 do
    if fx_name(t, i):lower() == wanted then return i end
  end
  for i = 0, count - 1 do
    if fx_name(t, i):lower():find(wanted, 1, true) then return i end
  end
  fail("no FX matching '" .. tostring(ref) .. "' on track '" .. track_name(t) .. "'")
end

-- Many VST3 plugins expose thousands of placeholder parameters for MIDI CC
-- mapping ("MIDI CC helper 85 [1]", "MIDI CC 0|60"). They aren't real
-- controls, so they're hidden from listings and name searches.
-- Plugins (Arturia's among them) also expose host/controller plumbing as
-- parameters: preset browsing, hardware controller hooks, undo/redo, MPE and
-- program-change placeholders. Setting one could save over a preset or undo
-- the user's work inside the plugin, so they're hidden too.
local PLUMBING = {
  "^vst_programchange_", "^mpe_", "^hardwaredisplaycontrol", "^hardwarebackcontrol", "^hw controller",
  "^select preset", "^navigate through", "^add/remove selected filter", "^select multi filter",
  "^clear filters", "^active filter", "^browse back", "^sendvaluestomidicontroller", "^previous preset$",
  "^next preset$", "^select keylab", "^oct minus$", "^oct plus$", "^saves the current preset",
  "^undo the last action", "^redo the last action",
}

local function is_midi_cc_helper(name)
  if name:find("^MIDI CC helper") or name:find("^MIDI CC %d+|%d+$") then return true end
  local lower = name:lower()
  for _, pattern in ipairs(PLUMBING) do
    if lower:find(pattern) then return true end
  end
  return false
end

-- ReaEQ: a band's type is a named setting (BANDTYPE<n>, from 0), not a parameter, and its
-- parameters are named for the type ("Freq-Band 2" becomes "Freq-Low Pass 2"). Numbers
-- measured in the test REAPER, 2026-11-25 (notes/rig_probe_reaeq_types_2026_11_25.py).
local REAEQ_TYPES = { [0] = "Low Shelf", "High Shelf", "Band (alt 2)", "Low Pass", "High Pass", "All Pass", "Notch",
  "Band Pass", "Band", "Band (alt)", "Parallel Band Pass" }

local function is_reaeq(t, fx) return (fx_name(t, fx) or ""):find("ReaEQ", 1, true) ~= nil end

-- "Freq-Low Pass 2" / "type-band 2" -> 1 (from 0); a band without a number is the first.
local function reaeq_band_of(name)
  local rest = tostring(name):match("^%a+%-(.+)$")
  if not rest then return nil end
  local n = rest:match("(%d+)%s*$")
  return n and (tonumber(n) - 1) or 0
end

local function reaeq_band_count(t, fx)
  local n = 0
  while reaper.TrackFX_GetNamedConfigParm(t, fx, "BANDTYPE" .. n) do n = n + 1 end
  return n
end

local function reaeq_type_number(text)
  local want = tostring(text):lower():gsub("[^%a%d]", "")
  for k = 0, #REAEQ_TYPES do
    if REAEQ_TYPES[k]:lower():gsub("[^%a%d]", "") == want then return k end
  end
  local names = {}
  for k = 0, #REAEQ_TYPES do names[#names + 1] = REAEQ_TYPES[k] end
  fail("ReaEQ has no band type '" .. tostring(text) .. "' (it has " .. table.concat(names, ", ") .. ")")
end

local function find_param(t, fx, ref)
  local count = reaper.TrackFX_GetNumParams(t, fx)
  local n = tonumber(ref)
  if n then
    local i = int(n) - 1
    if i < 0 or i >= count then fail(string.format("parameter %d doesn't exist (%d parameters)", int(n), count)) end
    return i
  end
  local wanted = tostring(ref):lower()
  local partial
  for i = 0, count - 1 do
    local _, name = reaper.TrackFX_GetParamName(t, fx, i, "")
    if not is_midi_cc_helper(name) then
      name = name:lower()
      if name == wanted then return i end
      if not partial and name:find(wanted, 1, true) then partial = i end
    end
  end
  if partial then return partial end
  if is_reaeq(t, fx) then   -- "Freq-Band 2" after band 2 became a low pass: the same control of the same band
    local kind, band = wanted:match("^(%a+)%-"), reaeq_band_of(wanted)
    if kind and band then
      for i = 0, count - 1 do
        local _, name = reaper.TrackFX_GetParamName(t, fx, i, "")
        if name:lower():match("^(%a+)%-") == kind and reaeq_band_of(name:lower()) == band
          and not name:lower():find("global", 1, true) then return i end
      end
    end
  end
  fail("no parameter matching '" .. tostring(ref) .. "' (get_fx_parameters lists them)")
end

local function real_param_count(t, fx)
  local n = 0
  for i = 0, reaper.TrackFX_GetNumParams(t, fx) - 1 do
    local _, name = reaper.TrackFX_GetParamName(t, fx, i, "")
    if not is_midi_cc_helper(name) then n = n + 1 end
  end
  return n
end

-- "-18.0 dB" -> -18, "1.2 kHz" -> 1200, "-inf" -> -inf
local function parse_display_number(s)
  if not s or s == "" then return nil end
  local lower = s:lower()
  if lower:find("-inf", 1, true) then return -math.huge end
  if lower:find("inf", 1, true) then return math.huge end
  local num, suffix = lower:match("([-+]?%d*%.?%d+)%s*(%a?)")
  num = tonumber(num)
  if num and suffix == "k" then num = num * 1000 end
  return num
end

-- What the plugin would display for normalized value v. Uses
-- FormatParamValueNormalized when the plugin supports it, otherwise sets the
-- parameter and reads it back (callers restore it on failure).
-- Some plugins' formatters disagree with what they really display (ReaEQ's band
-- gains), so each parameter's formatter is checked once against set-and-read.
local formatter_ok = {}
local function display_string_at(t, fx, param, v)
  local key = reaper.TrackFX_GetFXGUID(t, fx) .. ":" .. param
  if formatter_ok[key] == nil then
    local current = reaper.TrackFX_GetParamNormalized(t, fx, param)
    local probe = current < 0.5 and 0.8 or 0.2
    local ok, formatted = reaper.TrackFX_FormatParamValueNormalized(t, fx, param, probe, "")
    reaper.TrackFX_SetParamNormalized(t, fx, param, probe)
    local _, actual = reaper.TrackFX_GetFormattedParamValue(t, fx, param, "")
    reaper.TrackFX_SetParamNormalized(t, fx, param, current)
    formatter_ok[key] = ok and formatted ~= "" and formatted == actual
  end
  local s
  if formatter_ok[key] then
    _, s = reaper.TrackFX_FormatParamValueNormalized(t, fx, param, v, "")
  else
    reaper.TrackFX_SetParamNormalized(t, fx, param, v)
    _, s = reaper.TrackFX_GetFormattedParamValue(t, fx, param, "")
  end
  return s
end

-- Number of positions for stepped parameters (switches, menus), else nil.
local function param_positions(t, fx, param)
  local ok, step, _, _, toggle = reaper.TrackFX_GetParameterStepSizes(t, fx, param)
  if not ok then return nil end
  if toggle then return 2 end
  if step and step > 0 and step <= 0.5 then return math.tointeger(math.floor(1 / step + 0.5)) + 1 end
  return nil
end

local function trim_lower(s) return (s:lower():gsub("^%s+", ""):gsub("%s+$", "")) end

-- Finds the value whose display text is `text` ("Saw", "Low Pass", "On").
local function solve_display_text(t, fx, param, text)
  local wanted = trim_lower(text)
  local n = param_positions(t, fx, param) or 129
  local options, seen, prefix_match, contains_match = {}, {}, nil, nil
  for k = 0, n - 1 do
    local v = k / (n - 1)
    local s = display_string_at(t, fx, param, v)
    if s and s ~= "" then
      local ls = trim_lower(s)
      if ls == wanted then return v end
      if not prefix_match and ls:sub(1, #wanted) == wanted then prefix_match = v end
      if not contains_match and ls:find(wanted, 1, true) then contains_match = v end
      if not seen[s] then
        seen[s] = true
        options[#options + 1] = s
      end
    end
  end
  if prefix_match or contains_match then return prefix_match or contains_match end
  fail("no setting shows '" .. text .. "'. It shows: " .. table.concat(options, ", ", 1, math.min(#options, 40)))
end

-- Finds the normalized value whose displayed value is `target`, assuming the
-- display is monotonic.
local function solve_display_value(t, fx, param, target)
  local function display_at(v) return parse_display_number(display_string_at(t, fx, param, v)) end
  local lo_v, hi_v = 0.0, 1.0
  local at_min, at_max = display_at(0), display_at(1)
  if not at_min or not at_max then
    -- One end can show a word ("Off") with numbers in between: search the numeric span.
    local numeric, shown, seen = {}, {}, {}
    for k = 0, 16 do
      local s = display_string_at(t, fx, param, k / 16)
      if parse_display_number(s) then numeric[#numeric + 1] = k / 16 end
      if s and s ~= "" and not seen[s] and k % 4 == 0 then
        seen[s] = true
        shown[#shown + 1] = string.format("'%s' at value %g", s, k / 16)
      end
    end
    if #numeric < 2 then
      fail("this parameter doesn't show a number (it shows " .. table.concat(shown, ", ")
        .. "); use display_text with what it shows, or value (0 to 1)")
    end
    lo_v, hi_v = numeric[1], numeric[#numeric]
    at_min, at_max = display_at(lo_v), display_at(hi_v)
  end
  local rising = at_max >= at_min
  if (rising and target <= at_min) or (not rising and target >= at_min) then return lo_v, true end
  if (rising and target >= at_max) or (not rising and target <= at_max) then return hi_v, true end
  local lo, hi = lo_v, hi_v
  for _ = 1, 40 do
    local mid = (lo + hi) / 2
    local d = display_at(mid)
    if d == nil then break end
    if (d < target) == rising then lo = mid else hi = mid end
  end
  -- The display is rounded, so lo and hi straddle the target; keep whichever reads closer.
  local d_lo, d_hi = display_at(lo), display_at(hi)
  local best = (d_lo and d_hi and math.abs(d_lo - target) < math.abs(d_hi - target)) and lo or hi
  -- A whole-number display covers a range of real values ("-6" is -6.5 to -5.5), and the
  -- search above stops at its edge: half a step off (a sampler's pitch came out 50 cents
  -- flat). Aim for the middle of the range that shows the target instead.
  local shown = display_string_at(t, fx, param, best)
  if display_at(best) == target and math.floor(target) == target and not (shown or ""):find("%.") then
    local function edge(toward)
      local inside, outside = best, toward
      for _ = 1, 30 do
        local mid = (inside + outside) / 2
        if display_at(mid) == target then inside = mid else outside = mid end
      end
      return inside
    end
    local a, b = edge(rising and 0.0 or 1.0), edge(rising and 1.0 or 0.0)
    return (a + b) / 2, false
  end
  return best, false
end

local function param_info(t, fx, i, with_options)
  local _, name = reaper.TrackFX_GetParamName(t, fx, i, "")
  local _, display = reaper.TrackFX_GetFormattedParamValue(t, fx, i, "")
  local info = {
    index = i + 1,
    name = name,
    value = round(reaper.TrackFX_GetParamNormalized(t, fx, i), 4),
    display = display,
  }
  local positions = param_positions(t, fx, i)
  if positions then
    info.positions = positions
    -- List a menu's choices when the plugin can name them without being changed.
    if with_options and positions <= 24 then
      local options = {}
      for k = 0, positions - 1 do
        local ok, s = reaper.TrackFX_FormatParamValueNormalized(t, fx, i, k / (positions - 1), "")
        if not ok or s == "" then options = nil break end
        options[#options + 1] = s
      end
      info.options = options
    end
  end
  return info
end

-- One parameter change: {parameter, value | display_value | display_text}.
-- Restores the parameter if anything goes wrong.
-- ReaEQ's bands can be switched off (its 5th band, a high-pass, is off by default), so
-- setting a band's frequency or gain would silently do nothing: switch that band on.
local function enable_reaeq_band(t, fx, param_name)
  if not is_reaeq(t, fx) then return nil end
  local kind = param_name:lower():match("^(%a+)%-")
  local index = reaeq_band_of(param_name:lower())
  if not index or (kind ~= "freq" and kind ~= "gain") then return nil end
  local ok, enabled = reaper.TrackFX_GetNamedConfigParm(t, fx, "BANDENABLED" .. index)
  if ok and enabled == "0" then
    reaper.TrackFX_SetNamedConfigParm(t, fx, "BANDENABLED" .. index, "1")
    return "this ReaEQ band was switched off; it's on now"
  end
  return nil
end

local function set_reaeq_type(t, fx, change)
  local band = reaeq_band_of(change.parameter)
  if not band or band >= reaeq_band_count(t, fx) then
    fail("ReaEQ has " .. reaeq_band_count(t, fx) .. " bands: name one as Type-Band 1 ... Type-Band " .. reaeq_band_count(t, fx))
  end
  if change.display_text == nil then fail("give the band's type as display_text, e.g. 'Low Pass'") end
  local kind = reaeq_type_number(change.display_text)
  reaper.TrackFX_SetNamedConfigParm(t, fx, "BANDTYPE" .. band, tostring(kind))
  reaper.TrackFX_SetNamedConfigParm(t, fx, "BANDENABLED" .. band, "1")
  return { name = "Type-Band " .. (band + 1), display = REAEQ_TYPES[kind],
           note = "band " .. (band + 1) .. "'s controls are now named for it (Freq-" .. REAEQ_TYPES[kind] ..
             (band > 0 and (" " .. (band + 1)) or "") .. "); the old names still find them" }
end

local function apply_param_change(t, fx, change)
  if type(change.parameter) == "string" and change.parameter:lower():match("^type%-") and is_reaeq(t, fx) then
    return set_reaeq_type(t, fx, change)
  end
  local param = find_param(t, fx, change.parameter)
  local _, param_name = reaper.TrackFX_GetParamName(t, fx, param, "")
  if is_midi_cc_helper(param_name) then
    fail("'" .. param_name .. "' isn't a sound control (it's preset/controller plumbing), so creaper won't set it")
  end
  local original = reaper.TrackFX_GetParamNormalized(t, fx, param)
  local ok, result = pcall(function()
    local value, clamped = change.value, false
    if value == nil and change.display_text ~= nil then
      value = solve_display_text(t, fx, param, tostring(change.display_text))
    elseif value == nil and change.display_value ~= nil then
      value, clamped = solve_display_value(t, fx, param, change.display_value)
    elseif value == nil then
      fail("give value (0 to 1), display_value or display_text")
    end
    reaper.TrackFX_SetParamNormalized(t, fx, param, math.max(0, math.min(1, value)))
    local switched_on = enable_reaeq_band(t, fx, param_name)
    local info = param_info(t, fx, param)
    if clamped then info.note = "the requested value is outside this parameter's range, so it was set to the limit" end
    if switched_on then info.band = switched_on end
    return info
  end)
  if not ok then
    reaper.TrackFX_SetParamNormalized(t, fx, param, original)
    error(result, 0)
  end
  return result
end

---------------------------------------------------------- plugin catalog

local FORMAT_RANK = { CLAP = 1, VST3 = 2, VST = 3, AU = 4, LV2 = 5, DX = 6, JS = 7 }

local function named_config(t, fx, key)
  local ok, v = reaper.TrackFX_GetNamedConfigParm(t, fx, key)
  if ok and v ~= "" then return v end
  return nil
end

local function fxtags_key(s) return (s:lower():gsub("[^%w%.]", "_")) end

-- Developer and category tags REAPER keeps in reaper-fxtags.ini, keyed by plugin file.
local function read_fxtags()
  local tags = { developer = {}, category = {} }
  local f = io.open(join(reaper.GetResourcePath(), "reaper-fxtags.ini"), "r")
  if not f then return tags end
  local section
  for line in f:lines() do
    local name = line:match("^%[(.-)%]")
    if name then
      section = tags[name:lower()]
    elseif section then
      local k, v = line:match("^(.-)=(.*)$")
      if k and v ~= "" then section[fxtags_key(k)] = v end
    end
  end
  f:close()
  return tags
end

-- "VST3i: SILA (SILA) (18 out)" -> { format = "VST3", instrument = true,
--   name = "SILA", developer = "SILA", channels = "18 out" }
local function parse_fx_name(full_name)
  local prefix, rest = full_name:match("^(%w+):%s*(.+)$")
  if not prefix then return nil end
  local instrument = prefix:sub(-1) == "i"
  local entry = { full_name = full_name, format = instrument and prefix:sub(1, -2) or prefix, instrument = instrument }
  local base = rest
  while true do
    local head, group = base:match("^(.-)%s*%(([^()]*)%)$")
    if not head or head == "" then break end
    if not entry.channels and not entry.developer
        and (group:match("^%d+%s*out$") or group:match("^%d+%->%d+%s*ch$") or group:match("^%d+%s*ch$")) then
      entry.channels, base = group, head
    else
      entry.developer, base = group, head
      break
    end
  end
  entry.name = base
  return entry
end

-- REAPER's category tags mix real categories with flags, e.g.
-- "Synth|External|OnlyRT|NoOfflineProcess".
local CATEGORY_FLAGS = { external = "hardware", onlyrt = "realtime_only", noofflineprocess = "realtime_only" }

local function split_category(raw)
  if not raw then return nil, {} end
  local categories, flags = {}, {}
  for part in raw:gmatch("[^|]+") do
    local flag = CATEGORY_FLAGS[part:lower()]
    if flag then flags[flag] = true else categories[#categories + 1] = part end
  end
  return #categories > 0 and table.concat(categories, ", ") or nil, flags
end

local function ident_key(ident)
  local file = (ident or ""):gsub("<.*$", ""):gsub("{.*$", "")
  return fxtags_key(file:match("[^\\/]+$") or file), fxtags_key(file)
end

local function plugin_catalog()
  local tags = read_fxtags()
  local catalog, i = {}, 0
  while true do
    local ok, full_name, ident = reaper.EnumInstalledFX(i)
    if not ok then break end
    local entry = parse_fx_name(full_name)
    if entry and entry.format ~= "ReWire" then
      local key, full_key = ident_key(ident)
      entry.developer = tags.developer[key] or entry.developer
      local flags
      entry.category, flags = split_category(tags.category[key] or tags.category[full_key])
      entry.hardware = flags.hardware
      entry.realtime_only = flags.realtime_only
      catalog[#catalog + 1] = entry
    end
    i = i + 1
  end
  return catalog
end

-- FX on these tracks that REAPER says can't be rendered faster than real time
-- (hardware bridges such as Elektron Overbridge). Offline renders miss their audio.
local function realtime_only_fx(tracks)
  local tags = read_fxtags()
  local found, seen = {}, {}
  for _, t in ipairs(tracks) do
    for i = 0, reaper.TrackFX_GetCount(t) - 1 do
      local key, full_key = ident_key(named_config(t, i, "fx_ident"))
      local _, flags = split_category(tags.category[key] or tags.category[full_key])
      local name = fx_name(t, i)
      if flags.realtime_only and reaper.TrackFX_GetEnabled(t, i) and not seen[name] then
        seen[name] = true
        found[#found + 1] = name
      end
    end
  end
  return found
end

local function better_format(a, b)
  return (FORMAT_RANK[a.format] or 9) < (FORMAT_RANK[b.format] or 9)
end

-- Groups the same plugin in several formats; the preferred format represents it.
local function group_catalog(catalog)
  local groups, order = {}, {}
  for _, e in ipairs(catalog) do
    local key = e.name:lower() .. (e.instrument and "|i" or "|")
    local g = groups[key]
    if not g then
      g = { best = e, formats = {} }
      groups[key] = g
      order[#order + 1] = key
    elseif better_format(e, g.best) then
      g.best = e
    end
    g.formats[#g.formats + 1] = e.format
  end
  local list = {}
  for _, key in ipairs(order) do list[#list + 1] = groups[key] end
  return list
end

local function words_of(s)
  local words = {}
  for w in tostring(s or ""):lower():gmatch("%S+") do words[#words + 1] = w end
  return words
end

local function has_all_words(haystack, words)
  for _, w in ipairs(words) do
    if not haystack:find(w, 1, true) then return false end
  end
  return true
end

-- Turns what the user called a plugin into REAPER's exact name, preferring
-- instruments when one is wanted and CLAP/VST3 over VST2 duplicates. Returns
-- nil when nothing in the catalog matches (FX chains, renamed plugins, ...).
local function resolve_plugin(query, want_instrument)
  local q = trim_lower(query)
  local catalog = plugin_catalog()
  for _, e in ipairs(catalog) do
    if e.full_name:lower() == q then return e.full_name end
  end
  local groups = group_catalog(catalog)
  local function choose(candidates)
    if #candidates == 1 then return candidates[1].best.full_name end
    if want_instrument ~= nil then
      local filtered = {}
      for _, g in ipairs(candidates) do
        if g.best.instrument == want_instrument then filtered[#filtered + 1] = g end
      end
      if #filtered == 1 then return filtered[1].best.full_name end
      if #filtered > 1 then candidates = filtered end
    end
    local names = {}
    for k = 1, math.min(#candidates, 12) do names[k] = candidates[k].best.name end
    fail("'" .. query .. "' matches several plugins: " .. table.concat(names, ", ")
      .. (#candidates > 12 and ", ..." or "") .. ". Use a more specific name.")
  end
  local exact = {}
  for _, g in ipairs(groups) do
    if g.best.name:lower() == q then exact[#exact + 1] = g end
  end
  if #exact > 0 then return choose(exact) end
  local words, partial = words_of(q), {}
  for _, g in ipairs(groups) do
    if has_all_words((g.best.name .. " " .. (g.best.developer or "")):lower(), words) then partial[#partial + 1] = g end
  end
  if #partial > 0 then return choose(partial) end
  return nil
end

local function fx_details(t, i)
  local _, preset = reaper.TrackFX_GetPreset(t, i, "")
  local fx_type = named_config(t, i, "fx_type")
  local _, _, outputs = reaper.TrackFX_GetIOSize(t, i)
  return {
    index = i + 1,
    name = fx_name(t, i),
    format = fx_type and fx_type:gsub("i$", "") or nil,
    instrument = fx_type and fx_type:sub(-1) == "i" or nil,
    outputs = outputs and outputs > 2 and outputs or nil,
    enabled = reaper.TrackFX_GetEnabled(t, i),
    offline = reaper.TrackFX_GetOffline(t, i) or nil,
    preset = preset ~= "" and preset or nil,
    parameter_count = real_param_count(t, i),
  }
end

---------------------------------------------------------------- commands

local commands = {}
local stop_at -- playback stops when it passes this time (seconds)
-- The user's loop points and repeat setting, put back once a range played for them
-- (transport play with an end) has stopped: they used to stay changed for good.
local restore_loop
local beat_now -- set to write the heartbeat on the next tick instead of within a second
-- While a long job (a render) blocks the bridge, the heartbeat says so and until when,
-- so clients wait for it instead of timing out or deciding REAPER has gone.
local busy -- { what = "rendering", until_time = os.time() + n }
local announce -- writes the heartbeat right away (set where the heartbeat writer is defined)

-- REAPER's "prompt to save/delete/rename new files" when recording stops (on by
-- default). Its window blocks scripts, so the bridge can't answer until the user does.
local function stop_prompt_on()
  local ok, value = reaper.get_config_var_string("promptendrec")
  return ok and (tonumber(value) or 0) & 1 ~= 0
end

function commands.ping()
  return {
    bridge_version = BRIDGE_VERSION,
    protocol = PROTOCOL,
    reaper_version = reaper.GetAppVersion(),
    resource_path = reaper.GetResourcePath(),
  }
end

local function project_sample_rate()
  if reaper.GetSetProjectInfo(0, "PROJECT_SRATE_USE", 0, false) == 1 then
    return int(reaper.GetSetProjectInfo(0, "PROJECT_SRATE", 0, false))
  end
  local _, device_rate = reaper.GetAudioDeviceInfo("SRATE", "")
  return int(tonumber(device_rate) or 44100)
end

function commands.get_project_overview()
  local _, path = reaper.EnumProjects(-1, "")
  local num, denom, bpm = reaper.TimeMap_GetTimeSigAtTime(0, 0)
  local sel_start, sel_end = reaper.GetSet_LoopTimeRange(false, false, 0, 0, false)
  local play_state = reaper.GetPlayState()

  local tracks = {}
  for i = 0, reaper.CountTracks(0) - 1 do tracks[#tracks + 1] = track_summary(reaper.GetTrack(0, i)) end

  local markers, regions = {}, {}
  local _, num_markers, num_regions = reaper.CountProjectMarkers(0)
  for i = 0, num_markers + num_regions - 1 do
    local _, is_region, pos, region_end, name, number = reaper.EnumProjectMarkers3(0, i)
    if is_region then
      regions[#regions + 1] = { number = number, name = name, start = time_to_pos(pos), ["end"] = time_to_pos(region_end) }
    else
      markers[#markers + 1] = { number = number, name = name, position = time_to_pos(pos) }
    end
  end

  local tempo_changes = {}
  for i = 0, reaper.CountTempoTimeSigMarkers(0) - 1 do
    local _, timepos, _, _, marker_bpm, ts_num, ts_denom, linear = reaper.GetTempoTimeSigMarker(0, i)
    tempo_changes[#tempo_changes + 1] = {
      position = time_to_pos(timepos), bpm = round(marker_bpm, 3),
      time_signature = ts_num > 0 and (ts_num .. "/" .. ts_denom) or nil,
      gradual = linear or nil,
    }
  end

  local selected_items = {}
  for i = 0, math.min(reaper.CountSelectedMediaItems(0), 20) - 1 do
    selected_items[#selected_items + 1] = item_info(reaper.GetSelectedMediaItem(0, i))
  end

  local length = reaper.GetProjectLength(0)
  return {
    project = reaper.GetProjectName(0, ""),
    path = path ~= "" and path or "(unsaved)",
    tempo_bpm = round(bpm, 3),
    time_signature = num .. "/" .. denom,
    tempo_changes = #tempo_changes > 1 and tempo_changes or nil,
    sample_rate = project_sample_rate(),
    length = time_to_pos(length),
    edit_cursor = time_to_pos(reaper.GetCursorPosition()),
    time_selection = sel_end > sel_start and { start = time_to_pos(sel_start), ["end"] = time_to_pos(sel_end) } or nil,
    transport = (play_state & 4 ~= 0) and "recording" or (play_state & 2 ~= 0) and "paused"
      or (play_state & 1 ~= 0) and "playing" or "stopped",
    master = track_summary(reaper.GetMasterTrack(0)),
    tracks = tracks,
    markers = markers,
    regions = regions,
    selected_items = selected_items,
  }
end

function commands.get_track_details(p)
  local t = get_track(p.track)
  local info = track_summary(t)
  local fx = {}
  for i = 0, reaper.TrackFX_GetCount(t) - 1 do fx[#fx + 1] = fx_details(t, i) end
  info.fx = fx
  local instrument = reaper.TrackFX_GetInstrument(t)
  if instrument >= 0 then info.instrument_fx = instrument + 1 end
  local sends, receives = {}, {}
  for i = 0, reaper.GetTrackNumSends(t, 0) - 1 do sends[#sends + 1] = send_info(t, 0, i) end
  for i = 0, reaper.GetTrackNumSends(t, -1) - 1 do receives[#receives + 1] = send_info(t, -1, i) end
  info.sends, info.receives = sends, receives
  if t ~= reaper.GetMasterTrack(0) then
    info.sends_to_master = reaper.GetMediaTrackInfo_Value(t, "B_MAINSEND") == 1
    local items = {}
    local count = reaper.CountTrackMediaItems(t)
    for i = 0, math.min(count, 200) - 1 do items[#items + 1] = item_info(reaper.GetTrackMediaItem(t, i)) end
    info.items = items
    if count > 200 then info.items_truncated = count end
  end
  return info
end

function commands.get_fx_parameters(p)
  local t = get_track(p.track)
  local fx = get_fx(t, p.fx)
  local count = reaper.TrackFX_GetNumParams(t, fx)
  local words = words_of(p.search)
  local offset, limit = p.offset or 0, p.limit or 100
  local params, matched, hidden = {}, 0, 0
  for i = 0, count - 1 do
    local _, name = reaper.TrackFX_GetParamName(t, fx, i, "")
    if is_midi_cc_helper(name) and not p.include_midi_cc then
      hidden = hidden + 1
    elseif has_all_words(name:lower(), words) then
      matched = matched + 1
      if matched > offset and #params < limit then params[#params + 1] = param_info(t, fx, i, true) end
    end
  end
  if is_reaeq(t, fx) then
    local options = {}
    for k = 0, #REAEQ_TYPES do options[#options + 1] = REAEQ_TYPES[k] end
    for b = 0, reaeq_band_count(t, fx) - 1 do
      local name = "Type-Band " .. (b + 1)
      if has_all_words(name:lower(), words) then
        matched = matched + 1
        if matched > offset and #params < limit then
          local _, kind = reaper.TrackFX_GetNamedConfigParm(t, fx, "BANDTYPE" .. b)
          local _, on = reaper.TrackFX_GetNamedConfigParm(t, fx, "BANDENABLED" .. b)
          params[#params + 1] = { name = name, display = REAEQ_TYPES[tonumber(kind)] or kind, enabled = on == "1",
            options = options, setting = "a ReaEQ band setting, set with display_text (e.g. 'Low Pass')" }
        end
      end
    end
  end
  return {
    fx = fx_name(t, fx), fx_index = fx + 1, parameter_count = count - hidden, matched = matched,
    hidden_placeholders = hidden > 0 and hidden or nil, parameters = params,
  }
end

function commands.list_installed_fx(p)
  local words = words_of(p.search)
  local category = p.category and trim_lower(p.category)
  local developer = p.developer and trim_lower(p.developer)
  local limit = p.limit or 50
  local plugins, total, categories = {}, 0, {}
  for _, g in ipairs(group_catalog(plugin_catalog())) do
    local e = g.best
    local haystack = (e.name .. " " .. (e.developer or "") .. " " .. (e.category or "")):lower()
    local hit = has_all_words(haystack, words)
      and (p.kind == nil or (p.kind == "instrument") == e.instrument)
      and (not category or (e.category or ""):lower():find(category, 1, true))
      and (not developer or (e.developer or ""):lower():find(developer, 1, true))
      and (not p.format or #g.formats == 0 or table.concat(g.formats, " "):lower():find(trim_lower(p.format), 1, true))
    if hit then
      total = total + 1
      for cat in (e.category or "Uncategorized"):gmatch("[^,]+") do
        cat = cat:gsub("^%s+", "")
        categories[cat] = (categories[cat] or 0) + 1
      end
      if #plugins < limit then
        plugins[#plugins + 1] = {
          name = e.name,
          load_as = e.full_name,
          kind = e.instrument and "instrument" or "effect",
          format = e.format,
          formats = #g.formats > 1 and g.formats or nil,
          developer = e.developer,
          category = e.category,
          channels = e.channels,
          hardware = e.hardware,
          realtime_only = e.realtime_only,
        }
      end
    end
  end
  return { plugins = plugins, total_matches = total, categories = json.object(categories) }
end

function commands.list_fx_presets(p)
  local t = get_track(p.track)
  local fx = get_fx(t, p.fx)
  local current_index, count = reaper.TrackFX_GetPresetIndex(t, fx)
  local _, current = reaper.TrackFX_GetPreset(t, fx, "")
  local result = { fx = fx_name(t, fx), current = current ~= "" and current or nil, presets = {} }
  local browser_note = "this plugin keeps its presets in its own browser, not in REAPER's list; "
    .. "open its window with update_fx(show=true) to browse them"
  if count == 0 then
    result.note = browser_note
    return result
  end

  -- Stepping through presets changes the plugin, so save its state and put it back.
  local chunk_ok, fx_chunk = reaper.TrackFX_GetNamedConfigParm(t, fx, "vst_chunk")
  local track_chunk
  if not chunk_ok then _, track_chunk = reaper.GetTrackStateChunk(t, "", false) end

  local words, limit = words_of(p.search), p.limit or 200
  local matched, examined, numbered = 0, 0, 0
  reaper.PreventUIRefresh(1)
  local ok, err = pcall(function()
    for k = 0, math.min(count, 5000) - 1 do
      reaper.TrackFX_SetPresetByIndex(t, fx, k)
      local _, name = reaper.TrackFX_GetPreset(t, fx, "")
      examined = examined + 1
      if name:match("^Program %d+$") then numbered = numbered + 1 end
      if examined == 16 and numbered == 16 then break end -- placeholder slots, not real presets
      if has_all_words(name:lower(), words) then
        matched = matched + 1
        if #result.presets < limit then result.presets[#result.presets + 1] = { index = k + 1, name = name } end
      end
    end
  end)
  if chunk_ok then
    reaper.TrackFX_SetNamedConfigParm(t, fx, "vst_chunk", fx_chunk)
  elseif track_chunk then
    reaper.SetTrackStateChunk(t, track_chunk, false)
  end
  reaper.PreventUIRefresh(-1)
  if not ok then error(err, 0) end

  if numbered == examined then
    result.presets = {}
    result.note = "only numbered program slots (Program 1, 2, ...) are visible to REAPER; " .. browser_note
    return result
  end
  result.total_matches = matched
  return result
end

-- The plugin file behind an FX, without REAPER's id suffixes, for matching
-- the same plugin across tracks and sessions.
local function fx_file(t, fx)
  local ident = named_config(t, fx, "fx_ident") or ""
  local file = ident:gsub("<.*$", ""):gsub("{.*$", "")
  return (file:match("[^\\/]+$") or file):lower()
end

-- Everything needed to recreate an FX's current sound: its full state when
-- the plugin shares one (most VST/VST3), and its parameter values as a fallback.
function commands.capture_fx_state(p)
  local t = get_track(p.track)
  local fx
  if p.fx then
    fx = get_fx(t, p.fx)
  else
    local instrument = reaper.TrackFX_GetInstrument(t)
    fx = instrument >= 0 and instrument or get_fx(t, 1)
  end
  local params = {}
  for i = 0, reaper.TrackFX_GetNumParams(t, fx) - 1 do
    local _, name = reaper.TrackFX_GetParamName(t, fx, i, "")
    if not is_midi_cc_helper(name) then
      params[#params + 1] = { index = i, name = name, value = reaper.TrackFX_GetParamNormalized(t, fx, i) }
    end
  end
  local has_chunk, chunk = reaper.TrackFX_GetNamedConfigParm(t, fx, "vst_chunk")
  local _, preset = reaper.TrackFX_GetPreset(t, fx, "")
  local details = fx_details(t, fx)
  return {
    -- the plugin itself, not a name the user gave it (a sampler zone named after its
    -- sample would otherwise be saved as a plugin no computer has)
    plugin = named_config(t, fx, "fx_name") or fx_name(t, fx),
    file = fx_file(t, fx),
    format = details.format,
    instrument = details.instrument or false,
    preset = preset ~= "" and preset or nil,
    chunk = has_chunk and chunk ~= "" and chunk or nil,
    params = params,
    track = track_ref(t),
  }
end

-- Recreates a captured sound on a track: on a matching plugin already there,
-- else on a new instance (an instrument replaces a different instrument).
function commands.apply_fx_state(p)
  local s = p.state or fail("no sound state given")
  local t -- created inside the undo block when new_track_name is given
  if not p.new_track_name then
    t = get_track(p.track)
    if t == reaper.GetMasterTrack(0) and s.instrument then fail("instruments can't go on the master track") end
  end
  return with_undo("load sound " .. (p.sound_name or s.plugin), function()
    if not t then
      local index = reaper.CountTracks(0)
      reaper.InsertTrackAtIndex(index, true)
      t = reaper.GetTrack(0, index)
      reaper.GetSetMediaTrackInfo_String(t, "P_NAME", p.new_track_name, true)
    end
    local fx
    if p.fx then
      fx = get_fx(t, p.fx)
    else
      for i = 0, reaper.TrackFX_GetCount(t) - 1 do
        if (s.file ~= "" and fx_file(t, i) == s.file) or fx_name(t, i) == s.plugin then fx = i break end
      end
    end
    local replaced
    if not fx then
      -- Add the sound's plugin before removing the old instrument: when the plugin
      -- isn't installed (a sound saved on another computer) the track keeps its own.
      local old = (s.instrument and p.replace_instrument ~= false) and reaper.TrackFX_GetInstrument(t) or -1
      fx = reaper.TrackFX_AddByName(t, s.plugin, false, s.instrument and -1000 or -1)
      if fx < 0 then
        fail(s.plugin .. " isn't installed on this computer, so this sound can't be loaded"
          .. (old >= 0 and " (the track's own instrument is unchanged)" or ""))
      end
      if old >= 0 then
        if fx <= old then old = old + 1 end  -- the new plugin went in ahead of it
        replaced = fx_name(t, old)
        reaper.TrackFX_Delete(t, old)
        if old < fx then fx = fx - 1 end
      end
    end

    local restored
    if s.chunk and reaper.TrackFX_SetNamedConfigParm(t, fx, "vst_chunk", s.chunk) then
      restored = "full plugin state"
    elseif s.params then
      local set, count = 0, reaper.TrackFX_GetNumParams(t, fx)
      for _, prm in ipairs(s.params) do
        local index = int(prm.index)
        if index < count then
          local _, name = reaper.TrackFX_GetParamName(t, fx, index, "")
          if name == prm.name then
            reaper.TrackFX_SetParamNormalized(t, fx, index, prm.value)
            set = set + 1
          end
        end
      end
      restored = set .. " of " .. #s.params .. " parameters"
    end
    return { track = track_ref(t), fx = fx_details(t, fx), restored = restored, replaced = replaced }
  end)
end

-- A track's whole FX chain, as REAPER writes it in its state (<FXCHAIN ... >): every
-- plugin with its full state, in order, so a sound made of many plugins (a sampled
-- instrument's zones, a drum kit) is kept whole. The span is the track's own chain,
-- one level inside <TRACK, never its input chain (<FXCHAIN_REC).
local function split_chunk_lines(chunk)
  local lines = {}
  for line in (chunk .. "\n"):gmatch("([^\n]*)\n") do lines[#lines + 1] = (line:gsub("\r$", "")) end
  return lines
end

local function fx_chain_span(lines)
  local depth, first = 0, nil
  for i, line in ipairs(lines) do
    local s = line:match("^%s*(.-)%s*$")
    if s:sub(1, 1) == "<" then
      depth = depth + 1
      if depth == 2 and not first and (s == "<FXCHAIN" or s:match("^<FXCHAIN%s")) then first = i end
    elseif s == ">" then
      if first and depth == 2 then return first, i end
      depth = depth - 1
    end
  end
  if first then fail("the track's FX chain doesn't close") end
end

local function fx_names(t)
  local names = {}
  for i = 0, reaper.TrackFX_GetCount(t) - 1 do names[#names + 1] = fx_name(t, i) end
  return names
end

function commands.capture_fx_chain(p)
  local t = get_track(p.track)
  if reaper.TrackFX_GetCount(t) == 0 then fail("track '" .. track_name(t) .. "' has no plugins") end
  local _, chunk = reaper.GetTrackStateChunk(t, "", false)
  local lines = split_chunk_lines(chunk)
  local first, last = fx_chain_span(lines)
  if not first then fail("track '" .. track_name(t) .. "' has no FX chain in its state") end
  return { track = track_ref(t), chain = table.concat(lines, "\n", first, last), fx = fx_names(t),
           instrument = reaper.TrackFX_GetInstrument(t) >= 0 }
end

-- Puts a saved chain in place of the track's own (undoable); a track without one gets
-- it ahead of its items.
function commands.apply_fx_chain(p)
  local chain = p.chain or fail("no FX chain given")
  local t
  if not p.new_track_name then
    t = get_track(p.track)
    if t == reaper.GetMasterTrack(0) then fail("a whole-chain sound can't go on the master track") end
  end
  return with_undo("load sound " .. (p.sound_name or "FX chain"), function()
    if not t then
      local index = reaper.CountTracks(0)
      reaper.InsertTrackAtIndex(index, true)
      t = reaper.GetTrack(0, index)
      reaper.GetSetMediaTrackInfo_String(t, "P_NAME", p.new_track_name, true)
    end
    local replaced = fx_names(t)
    local _, chunk = reaper.GetTrackStateChunk(t, "", false)
    local lines = split_chunk_lines(chunk)
    while #lines > 0 and lines[#lines]:match("^%s*$") do lines[#lines] = nil end
    local first, last = fx_chain_span(lines)
    if not first then
      first = #lines   -- before the track's closing ">", unless an item comes sooner
      local depth = 0
      for i, line in ipairs(lines) do
        local s = line:match("^%s*(.-)%s*$")
        if s:sub(1, 1) == "<" then
          depth = depth + 1
          if depth == 2 and s:match("^<ITEM") then first = i break end
        elseif s == ">" then depth = depth - 1 end
      end
      last = first - 1
    end
    local out = {}
    for i = 1, first - 1 do out[#out + 1] = lines[i] end
    for _, line in ipairs(split_chunk_lines(chain)) do
      if line ~= "" then out[#out + 1] = line end
    end
    for i = last + 1, #lines do out[#out + 1] = lines[i] end
    if not reaper.SetTrackStateChunk(t, table.concat(out, "\n"), false) then
      fail("REAPER refused the FX chain")
    end
    return { track = track_ref(t), fx = fx_names(t), instrument = reaper.TrackFX_GetInstrument(t) >= 0,
             replaced = #replaced > 0 and replaced or nil }
  end)
end

-- Splits a multi-output instrument (drum machines, Overbridge, multitimbral
-- synths) onto one track per stereo output. Outputs 1/2 stay on the instrument
-- track; each new track receives one output pair post-FX.
function commands.split_instrument_outputs(p)
  local t = get_track(p.track)
  local fx = p.fx and get_fx(t, p.fx) or reaper.TrackFX_GetInstrument(t)
  if fx < 0 then fail("track '" .. track_name(t) .. "' has no instrument") end
  local _, _, outs = reaper.TrackFX_GetIOSize(t, fx)
  local name = fx_name(t, fx)
  if outs <= 2 then fail(name .. " has only " .. outs .. " outputs") end

  local function pin_name(pin)
    local s = named_config(t, fx, "out_pin_" .. pin) or ("Out " .. (pin + 1))
    return (s:gsub("%s*%([LR]%)$", ""):gsub("%s+[LR]$", ""):gsub("%s+[Ll]eft$", ""):gsub("%s+[Rr]ight$", ""))
  end
  local wanted
  if p.outputs then
    wanted = {}
    for _, o in ipairs(p.outputs) do wanted[trim_lower(tostring(o))] = true end
  end
  local outputs = {}
  for pin = 2, outs - 1, 2 do
    local label = pin_name(pin)
    local number = tostring(pin // 2 + 1)
    if label ~= "(unused)" and (not wanted or wanted[trim_lower(label)] or wanted[number]) then
      outputs[#outputs + 1] = { channel = pin, name = label, mono = pin + 1 >= outs, pair = pin // 2 + 1 }
    end
  end
  if #outputs == 0 then fail("no matching outputs; " .. name .. " has " .. outs .. " output channels") end

  -- Leave pairs that already feed another track alone.
  local taken = {}
  for i = 0, reaper.GetTrackNumSends(t, 0) - 1 do
    taken[int(reaper.GetTrackSendInfo_Value(t, 0, i, "I_SRCCHAN")) & 1023] = true
  end

  return with_undo("split outputs of " .. name, function()
    local nchan = math.min(128, outs + outs % 2)
    if reaper.GetMediaTrackInfo_Value(t, "I_NCHAN") < nchan then
      reaper.SetMediaTrackInfo_Value(t, "I_NCHAN", nchan)
    end
    -- Only the main pair goes to the parent/master; the rest go to the new tracks.
    reaper.SetMediaTrackInfo_Value(t, "C_MAINSEND_NCH", 2)
    local source_name = track_name(t)
    local color = reaper.GetTrackColor(t)
    local insert_at = index_after(t)
    local created, skipped = {}, {}
    for _, o in ipairs(outputs) do
      if taken[o.channel] then
        skipped[#skipped + 1] = o.name
      else
        reaper.InsertTrackAtIndex(insert_at, true)
        local dest = reaper.GetTrack(0, insert_at)
        insert_at = insert_at + 1
        reaper.GetSetMediaTrackInfo_String(dest, "P_NAME", source_name .. " - " .. o.name, true)
        if color ~= 0 then reaper.SetTrackColor(dest, color) end
        local send = reaper.CreateTrackSend(t, dest)
        reaper.SetTrackSendInfo_Value(t, 0, send, "I_SRCCHAN", o.channel | (o.mono and 1024 or 0))
        reaper.SetTrackSendInfo_Value(t, 0, send, "I_DSTCHAN", 0)
        reaper.SetTrackSendInfo_Value(t, 0, send, "I_SENDMODE", 3)
        created[#created + 1] = {
          track = track_ref(dest), output = o.name,
          channels = o.mono and tostring(o.channel + 1) or ((o.channel + 1) .. "/" .. (o.channel + 2)),
        }
      end
    end
    return {
      instrument = name,
      created = created,
      already_routed = #skipped > 0 and skipped or nil,
      main_output = pin_name(0) .. " stays on '" .. source_name .. "'",
      note = "sounds only reach these tracks once they're assigned to those outputs inside the plugin",
    }
  end)
end

function commands.get_instrument_notes(p)
  local t = p.item_id and reaper.GetMediaItem_Track(find_item(p.item_id)) or get_track(p.track)
  local instrument = reaper.TrackFX_GetInstrument(t)
  local chan = int((p.channel or 1) - 1)
  local names = {}
  for pitch = 0, 127 do
    local name = reaper.GetTrackMIDINoteNameEx(0, t, pitch, chan)
    if name and name ~= "" then names[#names + 1] = { pitch = pitch, name = name } end
  end
  return {
    track = track_ref(t),
    instrument = instrument >= 0 and fx_name(t, instrument) or nil,
    note_names = names,
  }
end

function commands.set_tempo(p)
  return with_undo("set tempo", function()
    if reaper.CountTempoTimeSigMarkers(0) == 0 and not p.numerator then
      reaper.SetCurrentBPM(0, p.bpm, true)
    else
      local bpm, num, denom, linear, timepos = p.bpm, p.numerator, p.denominator, false, 0
      local _, first_pos = reaper.GetTempoTimeSigMarker(0, 0)
      -- Only edit the first marker when it is the song's start: a first marker at bar
      -- 17 is a change partway through, and editing it left the start tempo alone and
      -- wiped out that change.
      if reaper.CountTempoTimeSigMarkers(0) > 0 and first_pos < 0.001 then
        local _, pos, _, _, old_bpm, old_num, old_denom, old_linear = reaper.GetTempoTimeSigMarker(0, 0)
        timepos, linear = pos, old_linear
        bpm = bpm or old_bpm
        num = num or (old_num > 0 and old_num or nil)
        denom = denom or (old_denom > 0 and old_denom or nil)
        if num and not denom then denom = 4 end
        reaper.SetTempoTimeSigMarker(0, 0, timepos, -1, -1, bpm, num or 0, denom or 0, linear)
      else
        local cur_num, cur_denom, current_bpm = reaper.TimeMap_GetTimeSigAtTime(0, 0)
        reaper.SetTempoTimeSigMarker(0, -1, 0, -1, -1, bpm or current_bpm, num or cur_num, denom or cur_denom or 4, false)
      end
    end
    reaper.UpdateTimeline()
    local num, denom, bpm = reaper.TimeMap_GetTimeSigAtTime(0, 0)
    return { tempo_bpm = round(bpm, 3), time_signature = num .. "/" .. denom }
  end)
end

function commands.create_track(p)
  -- Resolve first, so an ambiguous name fails before anything changes.
  local instrument_name = p.instrument and (resolve_plugin(p.instrument, true) or p.instrument)
  return with_undo("create track " .. (p.name or ""), function()
    local count = reaper.CountTracks(0)
    local index = count
    if p.position then index = math.max(0, math.min(int(p.position) - 1, count)) end
    reaper.InsertTrackAtIndex(index, true)
    local t = reaper.GetTrack(0, index)
    if p.name then reaper.GetSetMediaTrackInfo_String(t, "P_NAME", p.name, true) end
    if p.color then set_color(t, p.color) end
    local result = {}
    if p.instrument then
      local fx = reaper.TrackFX_AddByName(t, instrument_name, false, -1)
      if fx < 0 then
        result.warning = "couldn't find an instrument named '" .. p.instrument
          .. "'; the track was created without one (list_installed_fx can search)"
      else
        result.instrument = fx_details(t, fx)
        if p.show_instrument then reaper.TrackFX_Show(t, fx, 3) end
      end
    end
    result.track = track_summary(t)
    return result
  end)
end

function commands.set_track_properties(p)
  local t = get_track(p.track)
  return with_undo("edit track " .. track_name(t), function()
    if p.name then reaper.GetSetMediaTrackInfo_String(t, "P_NAME", p.name, true) end
    if p.volume_db then reaper.SetMediaTrackInfo_Value(t, "D_VOL", db_to_amp(p.volume_db)) end
    if p.pan then reaper.SetMediaTrackInfo_Value(t, "D_PAN", math.max(-1, math.min(1, p.pan))) end
    -- B_MUTE sets the master's mute too, though reading it back needs GetMasterMuteSoloFlags.
    if p.mute ~= nil then reaper.SetMediaTrackInfo_Value(t, "B_MUTE", p.mute and 1 or 0) end
    if p.solo ~= nil then reaper.SetMediaTrackInfo_Value(t, "I_SOLO", p.solo and 2 or 0) end
    if p.color then set_color(t, p.color) end
    if p.selected ~= nil then reaper.SetTrackSelected(t, p.selected) end
    if p.main_send ~= nil then reaper.SetMediaTrackInfo_Value(t, "B_MAINSEND", p.main_send and 1 or 0) end
    return track_summary(t)
  end)
end

-- What a destructive command would affect, so it can be confirmed first.
function commands.describe_track(p)
  local t = get_track(p.track, true)
  local summary = track_summary(t)
  return { number = summary.number, name = summary.name, guid = summary.guid, item_count = summary.item_count,
           fx = summary.fx, volume_db = summary.volume_db }
end

-- A copy of a track right under it with its whole FX chain and every setting (the
-- instrument's patch, effects, volume, pan, sends); its items too when p.items. REAPER's
-- own duplicate action does the copying, so the copy and its FX get fresh GUIDs.
function commands.duplicate_track(p)
  local t = get_track(p.track)
  if t == reaper.GetMasterTrack(0) then fail("the master track can't be duplicated") end
  if reaper.GetMediaTrackInfo_Value(t, "I_FOLDERDEPTH") == 1 then
    fail("'" .. track_name(t) .. "' is a folder: duplicate the tracks inside it one at a time")
  end
  return with_undo("duplicate track " .. track_name(t), function()
    local selected = {}
    for i = 0, reaper.CountSelectedTracks(0) - 1 do selected[#selected + 1] = reaper.GetSelectedTrack(0, i) end
    local number = track_number(t)
    reaper.SetOnlyTrackSelected(t)
    reaper.Main_OnCommand(40062, 0) -- Track: Duplicate tracks (the copy goes right under it)
    local copy = reaper.GetTrack(0, number)
    if not copy or copy == t then fail("REAPER didn't duplicate the track") end
    if not p.items then
      for i = reaper.CountTrackMediaItems(copy) - 1, 0, -1 do
        reaper.DeleteTrackMediaItem(copy, reaper.GetTrackMediaItem(copy, i))
      end
    end
    reaper.GetSetMediaTrackInfo_String(copy, "P_NAME", p.name or (track_name(t) .. " copy"), true)
    reaper.SetOnlyTrackSelected(copy)
    reaper.SetTrackSelected(copy, false)
    for _, s in ipairs(selected) do if reaper.ValidatePtr(s, "MediaTrack*") then reaper.SetTrackSelected(s, true) end end
    local fx = {}
    for i = 0, reaper.TrackFX_GetCount(copy) - 1 do fx[#fx + 1] = fx_name(copy, i) end
    return { track = track_summary(copy), copied_from = track_ref(t), fx = fx,
             items = reaper.CountTrackMediaItems(copy) }
  end)
end

function commands.delete_track(p)
  local t = get_track(p.track, true)
  if t == reaper.GetMasterTrack(0) then fail("the master track can't be deleted") end
  local name = track_name(t)
  with_undo("delete track " .. name, function() reaper.DeleteTrack(t) end)
  return { deleted = name }
end

function commands.set_send(p)
  local src, dest = get_track(p.source), get_track(p.destination)
  if src == dest then fail("a track can't send to itself") end
  local dest_guid = reaper.GetTrackGUID(dest)
  local index
  for i = 0, reaper.GetTrackNumSends(src, 0) - 1 do
    local other = reaper.GetTrackSendInfo_Value(src, 0, i, "P_DESTTRACK")
    if other and reaper.GetTrackGUID(other) == dest_guid then index = i break end
  end
  return with_undo("send " .. track_name(src) .. " -> " .. track_name(dest), function()
    if p.remove then
      if not index then fail("there's no send from '" .. track_name(src) .. "' to '" .. track_name(dest) .. "'") end
      reaper.RemoveTrackSend(src, 0, index)
      return { removed = true }
    end
    if not index then index = reaper.CreateTrackSend(src, dest) end
    if p.volume_db then reaper.SetTrackSendInfo_Value(src, 0, index, "D_VOL", db_to_amp(p.volume_db)) end
    if p.pan then reaper.SetTrackSendInfo_Value(src, 0, index, "D_PAN", p.pan) end
    if p.mute ~= nil then reaper.SetTrackSendInfo_Value(src, 0, index, "B_MUTE", p.mute and 1 or 0) end
    if p.mode then
      local mode = SEND_MODE_IDS[p.mode] or fail("send mode must be post-fader, pre-fx or post-fx")
      reaper.SetTrackSendInfo_Value(src, 0, index, "I_SENDMODE", mode)
    end
    if p.midi_only then
      -- MIDI on all channels, no audio: a layer plays the source track's notes without
      -- hearing its sound (a new send carries audio and MIDI).
      reaper.SetTrackSendInfo_Value(src, 0, index, "I_SRCCHAN", -1)
      reaper.SetTrackSendInfo_Value(src, 0, index, "I_MIDIFLAGS", 0)
    end
    return send_info(src, 0, index)
  end)
end

function commands.add_fx(p)
  local t = get_track(p.track)
  local name = resolve_plugin(p.name) or p.name
  local index = with_undo("add " .. p.name .. " to " .. track_name(t), function()
    local instantiate = -1
    if p.position then instantiate = -1000 - math.max(0, int(p.position) - 1) end
    local i = reaper.TrackFX_AddByName(t, name, false, instantiate)
    if i < 0 then
      fail("couldn't find an installed FX named '" .. p.name .. "' (list_installed_fx can search)")
    end
    if p.show then reaper.TrackFX_Show(t, i, 3) end
    return i
  end)
  local result = fx_details(t, index)
  result.track = track_ref(t)
  return result
end

function commands.set_fx_parameter(p)
  local t = get_track(p.track)
  local fx = get_fx(t, p.fx)
  return with_undo("set " .. fx_name(t, fx) .. " parameter", function()
    local info = apply_param_change(t, fx, p)
    info.fx = fx_name(t, fx)
    return info
  end)
end

-- Several changes as one undo step; each one succeeds or reports its own error.
function commands.set_fx_parameters(p)
  local t = get_track(p.track)
  local fx = get_fx(t, p.fx)
  return with_undo("set " .. fx_name(t, fx) .. " parameters", function()
    local results = {}
    for i, change in ipairs(p.changes or {}) do
      local ok, info = pcall(apply_param_change, t, fx, change)
      if ok then
        results[i] = info
      else
        results[i] = { parameter = change.parameter, error = type(info) == "table" and info.message or tostring(info) }
      end
    end
    return { fx = fx_name(t, fx), results = results }
  end)
end

function commands.update_fx(p)
  local t = get_track(p.track)
  local fx = get_fx(t, p.fx)
  return with_undo("update " .. fx_name(t, fx), function()
    local result = {}
    if p.enabled ~= nil then reaper.TrackFX_SetEnabled(t, fx, p.enabled) end
    if p.preset then
      if not reaper.TrackFX_SetPreset(t, fx, p.preset) then
        result.warning = "no preset named '" .. p.preset .. "' was found (list_fx_presets lists them)"
      end
    end
    if p.preset_index then
      local _, count = reaper.TrackFX_GetPresetIndex(t, fx)
      if p.preset_index < 1 or p.preset_index > count then fail("preset_index must be 1 to " .. count) end
      reaper.TrackFX_SetPresetByIndex(t, fx, int(p.preset_index) - 1)
    end
    if p.show ~= nil then reaper.TrackFX_Show(t, fx, p.show and 3 or 2) end
    if p.rename then reaper.TrackFX_SetNamedConfigParm(t, fx, "renamed_name", p.rename) end
    local _, preset = reaper.TrackFX_GetPreset(t, fx, "")
    result.fx = { index = fx + 1, name = fx_name(t, fx), enabled = reaper.TrackFX_GetEnabled(t, fx),
                  preset = preset ~= "" and preset or nil }
    return result
  end)
end

function commands.remove_fx(p)
  local t = get_track(p.track)
  local fx = get_fx(t, p.fx)
  local name = fx_name(t, fx)
  with_undo("remove " .. name, function() reaper.TrackFX_Delete(t, fx) end)
  return { removed = name, track = track_ref(t) }
end

function commands.create_midi_item(p)
  local t = get_track(p.track)
  if t == reaper.GetMasterTrack(0) then fail("items can't go on the master track") end
  local start_qn = resolve_qn(p, "start", time_to_qn(reaper.GetCursorPosition()))
  local end_qn
  if p.length_bars then
    if p.start_bar then
      end_qn = bar_to_qn(p.start_bar + p.length_bars, p.start_beat)
    else
      end_qn = start_qn + p.length_bars * bar_length_qn_at(start_qn)
    end
  elseif p.length_qn then
    end_qn = start_qn + p.length_qn
  else
    end_qn = start_qn + 4 * bar_length_qn_at(start_qn)
  end
  if end_qn <= start_qn then fail("the item length must be positive") end
  return with_undo("create MIDI item", function()
    local item = reaper.CreateNewMIDIItemInProj(t, start_qn, end_qn, true)
    if not item then fail("REAPER couldn't create the item") end
    if p.name then reaper.GetSetMediaItemTakeInfo_String(reaper.GetActiveTake(item), "P_NAME", p.name, true) end
    return item_info(item)
  end)
end

local function delete_notes(take, base_qn, p)
  local _, count = reaper.MIDI_CountEvts(take)
  local deleted = 0
  for i = count - 1, 0, -1 do
    local _, _, _, start_ppq, _, chan, pitch = reaper.MIDI_GetNote(take, i)
    local start = reaper.MIDI_GetProjQNFromPPQPos(take, start_ppq) - base_qn
    local hit = true
    if p.start and start < p.start - 1e-6 then hit = false end
    if p["end"] and start >= p["end"] - 1e-6 then hit = false end
    if p.pitch and pitch ~= p.pitch then hit = false end
    if p.channel and chan ~= p.channel - 1 then hit = false end
    if hit then
      reaper.MIDI_DeleteNote(take, i)
      deleted = deleted + 1
    end
  end
  return deleted
end

function commands.add_midi_notes(p)
  local item = find_item(p.item_id)
  local take = midi_take(item)
  return with_undo("add MIDI notes", function()
    local base_qn, end_qn = item_bounds_qn(item)
    local replaced = p.replace and delete_notes(take, base_qn, {}) or nil
    local last = base_qn
    for _, n in ipairs(p.notes or {}) do
      local s = base_qn + n.start
      local e = s + n.length
      reaper.MIDI_InsertNote(
        take, n.selected or false, n.muted or false,
        reaper.MIDI_GetPPQPosFromProjQN(take, s), reaper.MIDI_GetPPQPosFromProjQN(take, e),
        int((n.channel or 1) - 1), int(n.pitch), int(n.velocity or 96), true)
      if e > last then last = e end
    end
    reaper.MIDI_Sort(take)
    local result = { item_id = item_guid(item), added = #(p.notes or {}), replaced = replaced }
    if last > end_qn + 1e-6 and p.extend_item ~= false then
      local _, bar_start, bar_end = reaper.TimeMap_QNToMeasures(0, last - 1e-6)
      reaper.MIDI_SetItemExtents(item, base_qn, bar_end)
      result.extended_item_to = time_to_pos(qn_to_time(bar_end))
    end
    local _, total = reaper.MIDI_CountEvts(take)
    result.note_count = total
    return result
  end)
end

function commands.get_midi_notes(p)
  local item = find_item(p.item_id)
  local take = midi_take(item)
  local base_qn = item_bounds_qn(item)
  local _, count = reaper.MIDI_CountEvts(take)
  local limit = p.limit or 2000
  local notes = {}
  for i = 0, math.min(count, limit) - 1 do
    local _, selected, muted, start_ppq, end_ppq, chan, pitch, vel = reaper.MIDI_GetNote(take, i)
    local s = reaper.MIDI_GetProjQNFromPPQPos(take, start_ppq)
    local e = reaper.MIDI_GetProjQNFromPPQPos(take, end_ppq)
    notes[#notes + 1] = {
      pitch = pitch, start = round(s - base_qn, 4), length = round(e - s, 4),
      velocity = vel, channel = chan + 1, muted = muted or nil, selected = selected or nil,
    }
  end
  local info = item_info(item)
  info.notes = notes
  info.truncated = count > limit and count or nil
  return info
end

function commands.delete_midi_notes(p)
  local item = find_item(p.item_id)
  local take = midi_take(item)
  return with_undo("delete MIDI notes", function()
    local deleted = delete_notes(take, item_bounds_qn(item), p)
    reaper.MIDI_Sort(take)
    local _, total = reaper.MIDI_CountEvts(take)
    return { deleted = deleted, note_count = total }
  end)
end

function commands.add_midi_cc(p)
  local item = find_item(p.item_id)
  local take = midi_take(item)
  return with_undo("add MIDI CC", function()
    local base_qn = item_bounds_qn(item)
    local chan = int((p.channel or 1) - 1)
    for _, ev in ipairs(p.events or {}) do
      local ppq = reaper.MIDI_GetPPQPosFromProjQN(take, base_qn + ev.position)
      if ev.cc == "pitchbend" then
        local v = math.max(0, math.min(16383, int(ev.value) + 8192))
        reaper.MIDI_InsertCC(take, false, false, ppq, 0xE0, chan, v & 0x7F, (v >> 7) & 0x7F)
      elseif ev.cc == "program" then
        reaper.MIDI_InsertCC(take, false, false, ppq, 0xC0, chan, math.max(0, math.min(127, int(ev.value))), 0)
      elseif ev.cc == "aftertouch" then
        reaper.MIDI_InsertCC(take, false, false, ppq, 0xD0, chan, math.max(0, math.min(127, int(ev.value))), 0)
      else
        reaper.MIDI_InsertCC(take, false, false, ppq, 0xB0, chan, int(ev.cc), math.max(0, math.min(127, int(ev.value))))
      end
    end
    reaper.MIDI_Sort(take)
    return { added = #(p.events or {}) }
  end)
end

function commands.add_marker(p)
  local start_qn = resolve_qn(p, "start") or fail("a position is required")
  local end_qn = resolve_qn(p, "end")
  local color = 0
  if p.color then
    local r, g, b = tostring(p.color):match("^#?(%x%x)(%x%x)(%x%x)$")
    if not r then fail("colors look like #RRGGBB") end
    color = reaper.ColorToNative(tonumber(r, 16), tonumber(g, 16), tonumber(b, 16)) | 0x1000000
  end
  return with_undo("add marker " .. p.name, function()
    local is_region = end_qn ~= nil
    local pos = qn_to_time(start_qn)
    local finish = is_region and qn_to_time(end_qn) or 0
    local number = reaper.AddProjectMarker2(0, is_region, pos, finish, p.name, -1, color)
    return { type = is_region and "region" or "marker", number = number, name = p.name,
             start = time_to_pos(pos), ["end"] = is_region and time_to_pos(finish) or nil }
  end)
end

function commands.transport(p)
  local action = p.action
  if action == "stop" then
    reaper.OnStopButton()
    stop_at = nil
  elseif action == "pause" then
    reaper.OnPauseButton()
  elseif action == "play" or action == "go_to" then
    local start_qn = resolve_qn(p, "start")
    local end_qn = resolve_qn(p, "end")
    if start_qn then reaper.SetEditCurPos(qn_to_time(start_qn), true, false) end
    if action == "play" then
      if end_qn then
        local start_t = start_qn and qn_to_time(start_qn) or reaper.GetCursorPosition()
        if not restore_loop then
          local loop_start, loop_end = reaper.GetSet_LoopTimeRange(false, true, 0, 0, false)
          restore_loop = { start = loop_start, stop = loop_end, rep = reaper.GetSetRepeat(-1) }
        end
        restore_loop.since = reaper.time_precise()
        reaper.GetSet_LoopTimeRange(true, true, start_t, qn_to_time(end_qn), false)
        reaper.GetSetRepeat(p.loop and 1 or 0)
        stop_at = (not p.loop) and qn_to_time(end_qn) or nil
      end
      ensure_audio()
      reaper.OnPlayButton()
    end
  else
    fail("action must be play, stop, pause or go_to")
  end
  return { action = action, edit_cursor = time_to_pos(reaper.GetCursorPosition()) }
end

function commands.undo(p)
  local undone = {}
  for _ = 1, math.max(1, int(p.steps or 1)) do
    local description = reaper.Undo_CanUndo2(0)
    if not description then break end
    reaper.Undo_DoUndo2(0)
    undone[#undone + 1] = description
  end
  return { undone = undone }
end

-- Steps that only move the selection or the cursor (REAPER's own names for them). Clicking
-- an item after a turn makes one; it mustn't stand in the way of undoing the turn.
local SELECTION_STEPS = { ["change track selection"] = true, ["change media item selection"] = true,
  ["time selection change"] = true, ["loop points and time selection change"] = true,
  ["move edit cursor"] = true, ["change envelope point selection"] = true }
local UNDO_GROUP_S = 1.5

-- Undoes the latest turn (scope "turn") or tool call ("tool") that changed this project,
-- every step of it, and never an edit of the user's: it stops at the first step that isn't
-- the group's. Undoing a hundred steps on a project full of synths takes a while, so each
-- request works for UNDO_GROUP_S and answers more = true; the caller asks again with the
-- `group` it was given, and REAPER stays awake in between.
function commands.undo_group(p)
  local by_tool = p.scope == "tool"
  local function group_of(description)
    local turn, job = (description or ""):match("^creaper #(%d+)%.(%d+): ")
    if not turn then return nil end
    return by_tool and (turn .. "." .. job) or turn
  end
  local started, group, undone, passed = reaper.time_precise(), p.group, {}, 0
  local more = false
  while true do
    local description = reaper.Undo_CanUndo2(0)
    if not description then break end
    local this = group_of(description)
    local selection = not this and SELECTION_STEPS[description:lower()]
    if not selection and (not this or (group and this ~= group)) then break end
    if #undone > 0 and reaper.time_precise() - started > UNDO_GROUP_S then more = true break end
    local count = reaper.GetProjectStateChangeCount(0)
    reaper.Undo_DoUndo2(0)
    if reaper.GetProjectStateChangeCount(0) == count then break end -- REAPER didn't do it
    if this then
      group, passed = this, 0
      undone[#undone + 1] = description:match("^creaper #[%d%.]+: (.*)$")
    else
      passed = passed + 1
    end
  end
  -- Selection steps passed over with nothing of the group under them: put them back.
  for _ = 1, passed do reaper.Undo_DoRedo2(0) end

  local out = { group = group, undone = undone, more = more or nil }
  local next_step = reaper.Undo_CanUndo2(0)
  if not more then out.next_step = next_step end
  if group and not more then
    local n, job = group:match("^(%d+)%.?(%d*)$")
    local turn = undo_groups.turns[math.tointeger(tonumber(n))]
    local project = tostring(reaper.EnumProjects(-1))
    local below = turn and turn.below[project]
    if below then
      -- Known only for turns made since this bridge started.
      local expected = by_tool and below.jobs[math.tointeger(tonumber(job))] or (not by_tool and below.turn) or nil
      if expected then out.complete = expected == (next_step or "") end
      for other in pairs(turn.below) do if other ~= project and not by_tool then out.other_tabs = true end end
    end
  end
  return out
end

-- An action by number or name: its number, its name in REAPER's language, and its own
-- name, which doesn't change with the language: "" for REAPER's built-in actions,
-- "RS<hash>" for a script, 32 hex digits for a custom action, the extension's name
-- (SWS_ABOUT) for an extension's.
local function lookup_action(command)
  local id = tonumber(command)
  if not id then id = reaper.NamedCommandLookup(tostring(command)) end
  if not id or id == 0 then fail("no action with id '" .. tostring(command) .. "'") end
  local name = reaper.kbd_getTextFromCmd(id, 0)
  if name == "" then fail("no action with id '" .. tostring(command) .. "'") end
  local named = reaper.ReverseNamedCommandLookup and reaper.ReverseNamedCommandLookup(id) or ""
  return id, name, (named:gsub("^_", ""))
end

function commands.describe_action(p)
  local id, name, named = lookup_action(p.command)
  return { command_id = id, name = name, named_id = named }
end

-- ReaEQ's band types (low pass, notch, band pass...) aren't parameters: they're named
-- settings, BANDTYPE<n> with the band counted from 0. Sets a band's type and whether it's
-- on, and says what the band's parameters are called afterwards.
function commands.reaeq_band(p)
  local t = get_track(p.track)
  local fx = get_fx(t, p.fx)
  if not fx_name(t, fx):find("ReaEQ", 1, true) then fail("that FX isn't ReaEQ") end
  local band = int(p.band) - 1
  local ok = reaper.TrackFX_GetNamedConfigParm(t, fx, "BANDTYPE" .. band)
  if not ok then fail("ReaEQ has no band " .. (band + 1)) end
  return with_undo("set ReaEQ band " .. (band + 1), function()
    if p.type ~= nil then reaper.TrackFX_SetNamedConfigParm(t, fx, "BANDTYPE" .. band, tostring(int(p.type))) end
    if p.enabled ~= nil then reaper.TrackFX_SetNamedConfigParm(t, fx, "BANDENABLED" .. band, p.enabled and "1" or "0") end
    local _, kind = reaper.TrackFX_GetNamedConfigParm(t, fx, "BANDTYPE" .. band)
    local _, on = reaper.TrackFX_GetNamedConfigParm(t, fx, "BANDENABLED" .. band)
    local names = {}
    for i = 0, reaper.TrackFX_GetNumParams(t, fx) - 1 do
      local _, name = reaper.TrackFX_GetParamName(t, fx, i, "")
      names[#names + 1] = name
    end
    return { band = band + 1, type = tonumber(kind), enabled = on == "1", parameters = names }
  end)
end

function commands.run_action(p)
  local id, name, named = lookup_action(p.command)
  -- The server refuses scripts and custom actions; here too, for a request that didn't come through it.
  if named:match("^RS") or (#named == 32 and named:match("^%x+$")) then
    fail("\"" .. name .. "\" is a script or a custom action, which can do anything on the computer: "
      .. "creaper doesn't run those. The user can run it from REAPER's action list.")
  end
  if id == 40029 or id == 40030 then -- Edit: Undo, Edit: Redo: never inside an undo block
    reaper.Main_OnCommand(id, 0)
  else
    -- In a block, so the step is named as creaper's and goes with its turn (an action that
    -- changes nothing leaves no step). The action may switch tabs: the block is this project's.
    local project, label = reaper.EnumProjects(-1), undo_groups.label(name)
    reaper.Undo_BeginBlock2(project)
    local ok, err = pcall(reaper.Main_OnCommand, id, 0)
    if reaper.ValidatePtr(project, "ReaProject*") then reaper.Undo_EndBlock2(project, label, -1) end
    if not ok then error(err, 0) end
  end
  return { ran = name, command_id = id }
end

function commands.time_to_positions(p)
  local out = {}
  for i, t in ipairs(p.times or {}) do out[i] = time_to_pos(t) end
  return out
end

-- A new, empty project tab that becomes the active project (the user's others stay open).
function commands.new_project_tab()
  local before = reaper.EnumProjects(-1)
  reaper.Main_OnCommand(40859, 0) -- File: New project tab
  local now = reaper.EnumProjects(-1)
  if now == before then fail("REAPER didn't open a new tab") end
  local count = 0
  while reaper.EnumProjects(count) do count = count + 1 end
  return { tab = count, tabs_open = count, project = "(unsaved)" }
end

-- Every open project tab: its number, name, file and track count, and which is active.
function commands.list_project_tabs()
  local active = reaper.EnumProjects(-1)
  local tabs = {}
  local i = 0
  while true do
    local proj, path = reaper.EnumProjects(i)
    if not proj then break end
    local name = reaper.GetProjectName(proj, "")
    tabs[#tabs + 1] = { tab = i + 1, name = name ~= "" and name or "(unsaved)", path = path ~= "" and path or nil,
                        tracks = reaper.CountTracks(proj), active = proj == active }
    i = i + 1
  end
  return { tabs = tabs }
end

-- Makes another open tab the active project (changes nothing in either project).
function commands.switch_project_tab(p)
  local proj = reaper.EnumProjects(int(tonumber(p.tab) or 0) - 1)
  if not proj then fail("there's no project tab " .. tostring(p.tab)) end
  reaper.SelectProjectInstance(proj)
  return commands.list_project_tabs()
end

function commands.bar_to_qn(p)
  return { qn = resolve_qn({ start_bar = p.bar, start_beat = p.beat }, "start") }
end

-- Audio clips cut from files, as one undo step: each plays its file from `offset`
-- seconds, between two QN positions, shifted by `semitones` (vocal chops, slices).
function commands.place_audio_clips(p)
  local t = get_track(p.track)
  if t == reaper.GetMasterTrack(0) then fail("items can't go on the master track") end
  if type(p.clips) ~= "table" or #p.clips == 0 then fail("no clips to place") end
  for _, c in ipairs(p.clips) do
    if not reaper.file_exists(tostring(c.path)) then fail("there's no file at " .. tostring(c.path)) end
  end
  return with_undo(p.name or "place audio clips", function()
    local placed = 0
    for _, c in ipairs(p.clips) do
      local start_t, end_t = qn_to_time(c.start_qn), qn_to_time(c.end_qn)
      local src = reaper.PCM_Source_CreateFromFile(c.path)
      if src and end_t > start_t then
        local item = reaper.AddMediaItemToTrack(t)
        local take = reaper.AddTakeToMediaItem(item)
        reaper.SetMediaItemTake_Source(take, src)
        reaper.SetMediaItemTakeInfo_Value(take, "D_STARTOFFS", c.offset or 0)
        if c.semitones and c.semitones ~= 0 then reaper.SetMediaItemTakeInfo_Value(take, "D_PITCH", c.semitones) end
        if c.word then reaper.GetSetMediaItemTakeInfo_String(take, "P_NAME", c.word, true) end
        reaper.SetMediaItemInfo_Value(item, "D_POSITION", start_t)
        reaper.SetMediaItemInfo_Value(item, "D_LENGTH", end_t - start_t)
        reaper.SetMediaItemInfo_Value(item, "D_FADEINLEN", 0.004)
        reaper.SetMediaItemInfo_Value(item, "D_FADEOUTLEN", math.min(0.03, (end_t - start_t) / 3))
        placed = placed + 1
      end
    end
    reaper.Main_OnCommand(40047, 0) -- Peaks: build any missing peaks
    return { track = track_ref(t), placed = placed }
  end)
end

function commands.qn_to_times(p)
  local out = {}
  for i, qn in ipairs(p.qns or {}) do out[i] = qn_to_time(qn) end
  return out
end

-- Render settings we touch, saved and restored around every render.
local RENDER_STRING_KEYS = { "RENDER_FILE", "RENDER_PATTERN", "RENDER_FORMAT", "RENDER_FORMAT2" }
local RENDER_NUMBER_KEYS = {
  "RENDER_SETTINGS", "RENDER_BOUNDSFLAG", "RENDER_STARTPOS", "RENDER_ENDPOS", "RENDER_SRATE",
  "RENDER_CHANNELS", "RENDER_TAILFLAG", "RENDER_ADDTOPROJ", "RENDER_DITHER", "RENDER_NORMALIZE",
}
local WAV_32_FLOAT = "ZXZhdyAA" -- base64 of the WAV sink config: 'evaw', 32-bit float
-- What renders themselves have added to each project's state change count (setting and
-- restoring the render settings and the selection count as changes), by project tab:
-- project_state takes it off, so a render leaves the count where it found it and the
-- server's render cache sees an unchanged project as unchanged. Per tab, or a render in
-- one tab would shift another tab's count onto a value it had before some edits.
local render_shift = {}

local function shifted_count()
  local proj = reaper.EnumProjects(-1)
  for p in pairs(render_shift) do   -- tabs that closed (a new tab may reuse the pointer)
    if p ~= proj and not reaper.ValidatePtr(p, "ReaProject*") then render_shift[p] = nil end
  end
  return reaper.GetProjectStateChangeCount(0) - (render_shift[proj] or 0)
end

-- Whether the audio a render would produce has changed since the last one: REAPER's
-- project state change count (less what renders themselves add), which project tab,
-- and which run of the bridge (the count starts over when REAPER restarts). The server
-- keeps renders while all three hold; every render result carries it too.
local function render_state()
  local _, path = reaper.EnumProjects(-1, "")
  return { change_count = shifted_count(), project = path ~= "" and path or nil, instance = INSTANCE }
end

-- Renders [start_t, end_t] of a track (stem) or the master to a 32-bit float WAV in
-- RENDER_DIR, restoring the user's render settings and track selection afterwards.
local function render_range(t, master, start_t, end_t)
  local count_before = reaper.GetProjectStateChangeCount(0)
  close_audio_for_renders()
  busy = { what = "rendering", until_time = os.time() + math.ceil((end_t - start_t) * 1.5 + 30) }
  if announce then announce() end
  local wanted = {}
  local list = type(t) == "table" and t or { t }
  for _, tr in ipairs(list) do wanted[tr] = true end
  local saved_strings, saved_numbers, saved_selection = {}, {}, {}
  for _, k in ipairs(RENDER_STRING_KEYS) do
    local _, v = reaper.GetSetProjectInfo_String(0, k, "", false)
    saved_strings[k] = v
  end
  for _, k in ipairs(RENDER_NUMBER_KEYS) do saved_numbers[k] = reaper.GetSetProjectInfo(0, k, 0, false) end
  for i = 0, reaper.CountTracks(0) - 1 do
    local tr = reaper.GetTrack(0, i)
    saved_selection[tr] = reaper.IsTrackSelected(tr)
  end

  reaper.RecursiveCreateDirectory(RENDER_DIR, 0)
  local name = string.format("render_%d_%04d", os.time(), math.random(0, 9999))
  if #list > 1 then name = name .. "_$tracknumber" end
  local ok, result = pcall(function()
    reaper.GetSetProjectInfo_String(0, "RENDER_FILE", RENDER_DIR, true)
    reaper.GetSetProjectInfo_String(0, "RENDER_PATTERN", name, true)
    reaper.GetSetProjectInfo_String(0, "RENDER_FORMAT", WAV_32_FLOAT, true)
    reaper.GetSetProjectInfo_String(0, "RENDER_FORMAT2", "", true)
    reaper.GetSetProjectInfo(0, "RENDER_BOUNDSFLAG", 0, true)
    reaper.GetSetProjectInfo(0, "RENDER_STARTPOS", start_t, true)
    reaper.GetSetProjectInfo(0, "RENDER_ENDPOS", end_t, true)
    reaper.GetSetProjectInfo(0, "RENDER_SRATE", project_sample_rate(), true)
    reaper.GetSetProjectInfo(0, "RENDER_CHANNELS", 2, true)
    reaper.GetSetProjectInfo(0, "RENDER_TAILFLAG", 0, true)
    reaper.GetSetProjectInfo(0, "RENDER_ADDTOPROJ", 0, true)
    reaper.GetSetProjectInfo(0, "RENDER_DITHER", 0, true)
    reaper.GetSetProjectInfo(0, "RENDER_NORMALIZE", 0, true)
    if master then
      reaper.GetSetProjectInfo(0, "RENDER_SETTINGS", 0, true)
    else
      for tr in pairs(saved_selection) do reaper.SetTrackSelected(tr, wanted[tr] or false) end
      reaper.GetSetProjectInfo(0, "RENDER_SETTINGS", 3, true) -- stems (selected tracks) only
    end
    local _, targets = reaper.GetSetProjectInfo_String(0, "RENDER_TARGETS", "", false)
    reaper.Main_OnCommand(42230, 0) -- File: Render project, using the most recent render settings, auto-close
    return targets
  end)

  for k, v in pairs(saved_strings) do reaper.GetSetProjectInfo_String(0, k, v, true) end
  for k, v in pairs(saved_numbers) do reaper.GetSetProjectInfo(0, k, v, true) end
  for tr, was_selected in pairs(saved_selection) do reaper.SetTrackSelected(tr, was_selected) end
  local proj = reaper.EnumProjects(-1)
  render_shift[proj] = (render_shift[proj] or 0) + (reaper.GetProjectStateChangeCount(0) - count_before)
  if not ok then error(result, 0) end

  local files = {}
  for path in tostring(result):gmatch("[^;]+") do
    if reaper.file_exists(path) then files[#files + 1] = path end
  end
  if #files == 0 then fail("REAPER didn't produce a render file (expected: " .. tostring(result) .. ")") end

  return files
end

function commands.render_audio(p)
  local t = get_track(p.track or "master")
  local master = t == reaper.GetMasterTrack(0)
  local start_qn, end_qn = resolve_qn(p, "start"), resolve_qn(p, "end")
  local start_t = start_qn and qn_to_time(start_qn) or 0
  local end_t = end_qn and qn_to_time(end_qn) or reaper.GetProjectLength(0)
  if end_t <= start_t then fail("nothing to render: the range is empty (is the project empty?)") end
  end_t = end_t + math.max(0, math.min(30, tonumber(p.tail_seconds) or 0))
  if end_t - start_t > 1800 then fail("renders are limited to 30 minutes; pick a shorter range") end

  local files = render_range(t, master, start_t, end_t)

  -- The tracks whose audio is in this render: everything for the master, else
  -- the track and anything in its folder.
  local rendered = { t }
  for i = 0, reaper.CountTracks(0) - 1 do
    local tr = reaper.GetTrack(0, i)
    local parent = reaper.GetParentTrack(tr)
    while parent and not master do
      if parent == t then rendered[#rendered + 1] = tr break end
      parent = reaper.GetParentTrack(parent)
    end
    if master then rendered[#rendered + 1] = tr end
  end
  local realtime = realtime_only_fx(rendered)
  return {
    files = files,
    track = track_ref(t),
    start = time_to_pos(start_t),
    ["end"] = time_to_pos(end_t),
    state = render_state(), -- for the server's render cache: the state this render is of
    warning = #realtime > 0 and ("these plugins only produce sound in real time, so this offline render "
      .. "may be missing their audio: " .. table.concat(realtime, ", ")
      .. ". To measure them, record or render their output to an audio track first.") or nil,
  }
end

--------------------------------------------------------- stems and saving

-- Renders each track's own output (post-fader, without the master's effects) in one pass.
function commands.render_stems(p)
  local tracks = {}
  for _, ref in ipairs(p.tracks or {}) do tracks[#tracks + 1] = get_track(ref) end
  if #tracks == 0 then fail("no tracks to render") end
  local start_qn, end_qn = resolve_qn(p, "start"), resolve_qn(p, "end")
  local start_t = start_qn and qn_to_time(start_qn) or 0
  local end_t = (end_qn and qn_to_time(end_qn) or reaper.GetProjectLength(0))
    + math.max(0, math.min(30, tonumber(p.tail_seconds) or 0))
  if end_t <= start_t then fail("nothing to render: the range is empty") end
  local files = render_range(tracks, false, start_t, end_t)
  local by_track = {}
  if #tracks == 1 and #files == 1 then
    -- One track renders without a "_<track number>" suffix (render_range adds it only
    -- for several), so matching by number found nothing: stems came back empty and
    -- export_stems/measure_tracks on one track did nothing.
    return { stems = { { track = track_ref(tracks[1]), file = files[1] } }, files = files,
             start = time_to_pos(start_t), ["end"] = time_to_pos(end_t), state = render_state() }
  end
  for _, tr in ipairs(tracks) do
    local number = int(reaper.GetMediaTrackInfo_Value(tr, "IP_TRACKNUMBER"))
    for _, f in ipairs(files) do
      local tail = f:match("_(%d+)%.[%w]+$")
      if tail and int(tonumber(tail)) == number then by_track[#by_track + 1] = { track = track_ref(tr), file = f } end
    end
  end
  return { stems = by_track, files = files, start = time_to_pos(start_t), ["end"] = time_to_pos(end_t),
           state = render_state() }
end

-- The plugin settings creaper changed (touched_params), by track and plugin GUID.
-- Reopening a project reloads each plugin from the state it saved itself, and some
-- (Arturia's Mini V3, for one) came back with settings creaper had made reset to
-- zero: a silent bass, drums 18 dB louder. save-as compares these and puts them back.
-- Only creaper's own changes are checked: meters and values a plugin moves by itself
-- differ after any reload and aren't a problem. The master is keyed as "master".
local function each_track(fn)
  fn(reaper.GetMasterTrack(0), "master")
  for i = 0, reaper.CountTracks(0) - 1 do
    local t = reaper.GetTrack(0, i)
    fn(t, reaper.GetTrackGUID(t))
  end
end

local function snapshot_fx_params()
  local snap = {}
  each_track(function(tr, tkey)
    for fx = 0, reaper.TrackFX_GetCount(tr) - 1 do
      local key = tkey .. reaper.TrackFX_GetFXGUID(tr, fx)
      if touched_params[key] then
        local values = {}
        for i in pairs(touched_params[key]) do values[i] = reaper.TrackFX_GetParamNormalized(tr, fx, i) end
        snap[key] = values
      end
    end
  end)
  return snap
end

local function restore_fx_params(snap)
  local restored, plugins = 0, {}
  each_track(function(tr, tkey)
    for fx = 0, reaper.TrackFX_GetCount(tr) - 1 do
      local values = snap[tkey .. reaper.TrackFX_GetFXGUID(tr, fx)]
      if values then
        local changed = 0
        for i, v in pairs(values) do
          if math.abs(reaper.TrackFX_GetParamNormalized(tr, fx, i) - v) > 0.0005 then
            reaper.TrackFX_SetParamNormalized(tr, fx, i, v)
            changed = changed + 1
          end
        end
        if changed > 0 then
          restored = restored + changed
          local _, name = reaper.TrackFX_GetFXName(tr, fx, "")
          plugins[#plugins + 1] = track_ref(tr).name .. ": " .. name
        end
      end
    end
  end)
  return restored, plugins
end

function commands.save_project(p)
  local proj, current = reaper.EnumProjects(-1)
  local restored, plugins
  if p.mode == "save" then
    if current == "" then fail("the project has no file yet: give a name to save it as") end
    reaper.Main_OnCommand(40026, 0) -- File: Save project
  elseif p.mode == "copy" then
    reaper.Main_SaveProjectEx(proj, p.path, 0)
    if not reaper.file_exists(p.path) then fail("REAPER couldn't write " .. p.path) end
  else -- save as: write the file, then open it in this tab so the project is attached to it
    local snap = snapshot_fx_params()
    reaper.Main_SaveProjectEx(proj, p.path, 0)
    if not reaper.file_exists(p.path) then fail("REAPER couldn't write " .. p.path) end
    reaper.Main_openProject("noprompt:" .. p.path)
    undo_groups.history_lost()
    restored, plugins = restore_fx_params(snap)
    if restored > 0 then reaper.Main_SaveProject(0, false) end
  end
  local _, now = reaper.EnumProjects(-1)
  local out = { path = now ~= "" and now or nil, written = p.path or now, dirty = reaper.IsProjectDirty(0) == 1,
                project = reaper.GetProjectName(0, "") }
  if restored and restored > 0 then
    out.restored_plugins = plugins
    out.note = "Reopening the saved copy reset " .. restored .. " plugin setting(s); they were put back and the "
      .. "copy saved again. These plugins may not keep settings changed from outside their own window: after "
      .. "the user reopens this project, check they still sound right."
  end
  return out
end

function commands.project_paths()
  local _, current = reaper.EnumProjects(-1)
  -- default_folder is the project's recording path, which a project file can set to any
  -- folder. reaper_default_folder is the user's own setting (Preferences > Paths: where
  -- new projects are saved), so the server can tell the two apart.
  local ok, user_default = reaper.get_config_var_string("defsavepath")
  return { project = current ~= "" and current or nil, default_folder = reaper.GetProjectPath(""),
           reaper_default_folder = ok and user_default ~= "" and user_default or nil,
           name = reaper.GetProjectName(0, "") }
end

------------------------------------------------------ hardware setup state

-- What a hardware session needs to know about REAPER's audio and MIDI setup, and the two
-- settings it turns off while it lasts. One table: the script is near Lua's limit of
-- 200 local names.
local hws = {}

function hws.config_int(name)
  local ok, value = reaper.get_config_var_string(name)
  if not ok then return nil end
  return tonumber(value)
end

-- REAPER only says whether a MIDI device is present (GetMIDIInputName / OutputName), not
-- whether it's enabled, and a message sent to a disabled output goes nowhere without an
-- error. The enables are in reaper.ini, [reaper] midiins / midiouts: a bitmask, bit N =
-- device N (checked against the ports enabled by hand, REAPER 7.58). REAPER rewrites the
-- file while it runs. Devices 32 and up are kept in other keys (midiins_h, _x ...) whose
-- layout isn't known, so they answer nil: "can't tell".
function hws.midi_masks()
  local path = reaper.get_ini_file and reaper.get_ini_file() or join(reaper.GetResourcePath(), "reaper.ini")
  local f = io.open(path, "r")
  if not f then return {} end
  local masks, inside = {}, false
  for line in f:lines() do
    local section = line:match("^%s*%[(.-)%]")
    if section then
      if inside then break end
      inside = section:lower() == "reaper"
    elseif inside then
      local key, value = line:match("^%s*(midi%a+)%s*=%s*(-?%d+)")
      if key == "midiins" then masks["in"] = tonumber(value) & 0xFFFFFFFF end
      if key == "midiouts" then masks.out = tonumber(value) & 0xFFFFFFFF end
    end
  end
  f:close()
  return masks
end

-- true / false, or nil when it can't be told (device 32 and up, or no key in reaper.ini).
function hws.enabled(masks, kind, device)
  local mask = masks[kind]
  if not mask or device < 0 or device > 31 then return nil end
  return (mask >> device) & 1 == 1
end

-- Every MIDI device that is plugged in, or enabled but unplugged: { device, name, present, enabled }.
function hws.ports(masks, kind)
  local count = kind == "in" and reaper.GetNumMIDIInputs() or reaper.GetNumMIDIOutputs()
  local name_of = kind == "in" and reaper.GetMIDIInputName or reaper.GetMIDIOutputName
  local list = {}
  for i = 0, count - 1 do
    local present, name = name_of(i, "")
    local enabled = hws.enabled(masks, kind, i)
    if present or (enabled and name and name ~= "") then
      list[#list + 1] = { device = i, name = name, present = present and true or false, enabled = enabled }
    end
  end
  return list
end

-- A track's hardware MIDI output (I_MIDIHWOUT) keeps the device number in five bits, so
-- only outputs 0-31 can be given to a track: a higher number would spill into the bits
-- above and play some other device, or none.
hws.MAX_MIDI_OUTPUT = 31

-- The MIDI output a message is about to go to: it must be there, enabled, and one a track can use.
function hws.check_output(device)
  device = int(device or -1)
  local present, name = false, ""
  if device >= 0 then present, name = reaper.GetMIDIOutputName(device, "") end
  if not present then fail("there's no MIDI output " .. tostring(device)) end
  if device > hws.MAX_MIDI_OUTPUT then
    fail("MIDI output '" .. tostring(name) .. "' is REAPER's output number " .. device .. ", and a track can only "
      .. "play outputs 0 to " .. hws.MAX_MIDI_OUTPUT .. ", so creaper can't use it. REAPER keeps a number for every "
      .. "MIDI device it has seen: removing outputs that are no longer used (Options > Preferences > Audio > MIDI "
      .. "Outputs) may give this one a lower number after REAPER restarts.")
  end
  if hws.enabled(hws.midi_masks(), "out", device) == false then
    fail("MIDI output '" .. tostring(name) .. "' is plugged in but not enabled in REAPER, so nothing sent to it "
      .. "would arrive. Options > Preferences > Audio > MIDI Outputs ('MIDI Devices' on older REAPER): "
      .. "double-click it and enable output.")
  end
  return device
end

-- While hardware is worked on, two of REAPER's settings get in the way: the save/delete
-- window after every recording (it blocks scripts), and closing the audio device while
-- REAPER is stopped and in the background (which it always is when driven from another
-- app; MIDI stops with the device). Where REAPER can set config variables from a script
-- (set_config_var_string, 7.74 and later), they're turned off in memory for the session
-- and put back after: by hardware_status session='end', after SESSION_IDLE_S without
-- hardware work, when the bridge stops, and when a bridge starts and finds them left
-- changed (the originals are kept in REAPER's saved ExtState for that).
hws.SESSION_KEYS = { "promptendrec", "audiocloseinactive" }
hws.SESSION_IDLE_S = 1800
hws.touched = nil -- when hardware was last worked on, while a session is on

function hws.session_saved()
  local saved, any = {}, false
  for key, value in reaper.GetExtState("creaper", "hw_session"):gmatch("([%w_]+)=(-?%d+)") do
    saved[key], any = tonumber(value), true
  end
  return any and saved or nil
end

function hws.session_store(saved)
  local parts = {}
  for _, key in ipairs(hws.SESSION_KEYS) do
    if saved[key] then parts[#parts + 1] = key .. "=" .. int(saved[key]) end
  end
  if #parts == 0 then
    reaper.DeleteExtState("creaper", "hw_session", true)
  else
    reaper.SetExtState("creaper", "hw_session", table.concat(parts, ";"), true)
  end
end

-- Sets a config variable in memory (not written to reaper.ini). True if it took.
function hws.set_config(name, value)
  if not reaper.set_config_var_string then return false end
  local ok = pcall(reaper.set_config_var_string, name, tostring(int(value)), 0)
  return ok and hws.config_int(name) == int(value)
end

function hws.session_begin()
  hws.touched = reaper.time_precise()
  if not reaper.set_config_var_string then return end
  local saved = hws.session_saved() or {}
  for _, key in ipairs(hws.SESSION_KEYS) do
    local now = hws.config_int(key)
    if now and now & 1 ~= 0 then
      -- The original is on record before the setting changes: a crash can't lose it.
      local first = saved[key] == nil
      if first then
        saved[key] = now
        hws.session_store(saved)
      end
      if not hws.set_config(key, now & ~1) and first then
        saved[key] = nil -- REAPER refused: nothing to put back
        hws.session_store(saved)
      end
    end
  end
end

-- Puts the user's settings back. Returns what was restored, or nil if nothing was changed.
function hws.session_end()
  hws.touched = nil
  local saved = hws.session_saved()
  if not saved then return nil end
  local restored = {}
  -- Only the settings a session changes are put back: whatever else the saved record
  -- holds (it's a line in an .ini file anyone could have edited) is not applied.
  for _, key in ipairs(hws.SESSION_KEYS) do
    local value = saved[key]
    if value ~= nil then
      restored[key] = hws.set_config(key, value) or hws.config_int(key) == value
    end
  end
  reaper.DeleteExtState("creaper", "hw_session", true)
  return restored
end

------------------------------------------------------------ recording

function commands.list_inputs()
  local audio, midi = {}, {}
  for i = 0, reaper.GetNumAudioInputs() - 1 do
    audio[#audio + 1] = { channel = i + 1, name = reaper.GetInputChannelName(i) }
  end
  -- Present isn't enabled: a port REAPER has switched off in its MIDI Devices settings is
  -- listed with enabled = false (nothing arrives from it, and nothing sent to it goes out).
  local masks = hws.midi_masks()
  local function off(kind, i)
    if hws.enabled(masks, kind, i) == false then return false end
    return nil
  end
  for i = 0, reaper.GetNumMIDIInputs() - 1 do
    local ok, name = reaper.GetMIDIInputName(i, "")
    if ok then midi[#midi + 1] = { device = i, name = name, enabled = off("in", i) } end
  end
  local outs = {}
  for i = 0, reaper.GetNumMIDIOutputs() - 1 do
    local ok, name = reaper.GetMIDIOutputName(i, "")
    if ok then outs[#outs + 1] = { device = i, name = name, enabled = off("out", i) } end
  end
  return { audio_inputs = audio, midi_inputs = midi, midi_outputs = outs }
end

------------------------------------------------------------ hardware MIDI

-- "F0 7E 7F 06 01 F7" -> the bytes. Only whole bytes in hex; anything else is refused.
local function hex_bytes(s)
  if type(s) ~= "string" then fail("a MIDI message is given as hex, e.g. '90 3C 64'") end
  s = s:gsub("%s", "")
  if #s == 0 or #s % 2 == 1 or s:find("[^%x]") then fail("not a MIDI message in hex: " .. s:sub(1, 40)) end
  return (s:gsub("%x%x", function(h) return string.char(tonumber(h, 16)) end))
end

local function to_hex(buf)
  return (buf:gsub(".", function(c) return string.format("%02X", c:byte()) end))
end

-- Sends MIDI messages (hex strings, in order) out of one hardware MIDI output.
-- REAPER takes MIDI in through its audio engine: with the audio device closed, nothing a
-- synth sends arrives. Opens the device when asked; returns whether it's running.
local function audio_running(open)
  if open and not audio_is_running() then
    device_closed_at = nil
    reaper.Audio_Init()
  end
  return audio_is_running()
end

function commands.send_midi(p)
  if not reaper.SendMIDIMessageToHardware then fail("this REAPER can't send MIDI to hardware from a script; update REAPER") end
  local audio = audio_running(p.open_audio)
  local device = hws.check_output(p.device)
  if hws.touched then hws.touched = reaper.time_precise() end
  local msgs = {}
  for _, m in ipairs(p.messages or {}) do msgs[#msgs + 1] = hex_bytes(m) end
  for _, m in ipairs(msgs) do reaper.SendMIDIMessageToHardware(device, m) end
  return { device = device, sent = #msgs, audio_running = audio }
end

-- MIDI that arrived on the hardware inputs (REAPER's recent-input history), oldest first,
-- only events newer than sequence number `after`. `latest` is the newest sequence number,
-- to pass as `after` next time. REAPER leaves large SysEx messages out of this history.
function commands.recent_midi_input(p)
  if not reaper.MIDI_GetRecentInputEvent then fail("reading MIDI input from a script needs a newer REAPER (7 or later)") end
  local after, limit = int(p.after or 0), int(p.limit or 64)
  local events, latest = {}, 0
  local idx = 0
  while idx < limit do
    local seq, buf, ts, dev = reaper.MIDI_GetRecentInputEvent(idx)
    if not seq or seq == 0 then break end
    if idx == 0 then latest = seq end
    if seq <= after then break end
    dev = int(dev or 0)
    table.insert(events, 1, { seq = seq, hex = to_hex(buf or ""), device = dev & 0xFFFF,
                              control_only = (dev & 0x10000) ~= 0 or nil })
    idx = idx + 1
  end
  return { latest = latest, events = events, audio_running = audio_running(false) }
end

-- The audio and MIDI state a hardware session depends on, in one answer: which device
-- REAPER has open (and whether it's running), which MIDI ports are enabled rather than
-- just plugged in, and the two settings that get in the way. session = "begin" turns
-- those settings off for the session where REAPER allows it; "end" puts them back.
function hws.status(open)
  local running = audio_running(open)
  local function info(key)
    local ok, value = reaper.GetAudioDeviceInfo(key, "")
    if ok and value ~= "" then return value end
  end
  local function on(key)
    local value = hws.config_int(key)
    if value == nil then return nil end
    return value & 1 ~= 0
  end
  local masks = hws.midi_masks()
  return {
    reaper_version = reaper.GetAppVersion(),
    audio = {
      running = running, mode = info("MODE"), input = info("IDENT_IN"), output = info("IDENT_OUT"),
      sample_rate = tonumber(info("SRATE") or ""), block_size = tonumber(info("BSIZE") or ""),
      input_channels = reaper.GetNumAudioInputs(),
    },
    midi = {
      inputs = hws.ports(masks, "in"), outputs = hws.ports(masks, "out"),
      input_enables_known = masks["in"] ~= nil, output_enables_known = masks.out ~= nil,
    },
    settings = {
      promptendrec = on("promptendrec"), audiocloseinactive = on("audiocloseinactive"),
      can_change = reaper.set_config_var_string ~= nil,
      changed_for_session = hws.session_saved(),
    },
  }
end

function commands.hardware_status(p)
  local restored
  if p.session == "begin" then hws.session_begin() end
  if p.session == "end" then restored = hws.session_end() end
  local out = hws.status(p.open_audio)
  out.restored = restored
  return out
end

hws.AUDIO_PAGE = 118         -- Preferences > Audio > Device, as ViewPrefs numbers it ...
hws.AUDIO_PAGE_SINCE = 7.85  -- ... from this REAPER version on (the only one it was checked on)
-- Preferences > Audio > MIDI Outputs and MIDI Inputs, found the same way on 7.85 (2026-11-13:
-- every page number tried on the live REAPER and the window read back). ViewPrefs' second
-- argument, a page name, changed nothing there: "MIDI Devices", "MIDI Inputs", "MIDI
-- Outputs" all left Preferences where it was, so the pages are opened by number or not at all.
hws.MIDI_PAGES = { midi_outputs = 620, midi_inputs = 153 }

-- Whether this REAPER is at least a version, given as a number (7.85). GetAppVersion
-- answers like "7.85/win64" or "7.85+dev0101/x64"; minor versions always have two digits.
function hws.version_at_least(wanted)
  local version = tonumber((tostring(reaper.GetAppVersion() or ""):match("^(%d+%.%d+)")))
  return version ~= nil and version >= wanted
end

-- Opens REAPER's settings at the page the user has to change something on: "audio" =
-- the audio device page, "midi_outputs" / "midi_inputs" = those pages. Whether the window holds
-- scripts while it's open isn't known for every REAPER: the heartbeat says the bridge
-- may be held (so clients wait instead of deciding REAPER has gone), and the answer,
-- whenever it comes, carries the state as it is then.
function commands.hardware_open_prefs(p)
  local started = reaper.time_precise()
  busy = { what = "waiting for the user in Preferences", until_time = os.time() + 150 }
  if announce then announce() end
  local how
  local midi_page = hws.MIDI_PAGES[p.page == "midi" and "midi_outputs" or p.page]
  if midi_page then
    if reaper.ViewPrefs and hws.version_at_least(hws.AUDIO_PAGE_SINCE) then
      reaper.ViewPrefs(midi_page, "")
      how = p.page == "midi_inputs" and "MIDI inputs page" or "MIDI outputs page"
    else
      -- Another REAPER numbers its pages differently: Preferences opens where it was last,
      -- and the caller tells the user where to go.
      reaper.Main_OnCommand(40016, 0) -- Options: Preferences...
      how = "preferences"
    end
  elseif reaper.ViewPrefs and hws.version_at_least(hws.AUDIO_PAGE_SINCE) then
    -- Preferences > Audio > Device (page 118 in REAPER 7.85, read from reaper.ini's prefspage
    -- after the user saved that page). Not the separate "Audio device configuration" window
    -- (action 40099): on 7.85 a user couldn't save the device from it. Page numbers move
    -- between REAPER versions and 118 was only seen on 7.85: an older REAPER gets the
    -- window, which is at least the right subject, rather than whatever its page 118 is.
    reaper.ViewPrefs(hws.AUDIO_PAGE, "")
    how = "audio device page"
  else
    reaper.Main_OnCommand(40099, 0) -- Audio device configuration...
    how = "audio device window"
  end
  local out = hws.status(false)
  out.opened = how
  out.held_seconds = reaper.time_precise() - started
  return out
end

------------------------------------------- hardware tracks, sounds in the song, takes

-- A hardware part is two tracks: a MIDI track whose hardware output plays the device,
-- and an audio track that records the device's interface inputs. Each remembers the
-- other (by GUID) and the device's name in its P_EXT data, which is saved with the project.
local function hw_ext(t, key, value)
  local _, v = reaper.GetSetMediaTrackInfo_String(t, "P_EXT:creaper_hw_" .. key, value or "", value ~= nil)
  return v or ""
end

local function hw_track_by_guid(guid)
  if not guid or guid == "" then return nil end
  for i = 0, reaper.CountTracks(0) - 1 do
    local t = reaper.GetTrack(0, i)
    if reaper.GetTrackGUID(t) == guid then return t end
  end
end

-- The (MIDI track, audio track) of the hardware part a track belongs to.
local function hw_pair(ref)
  local t = get_track(ref)
  local role = hw_ext(t, "role")
  if role == "" then fail(track_name(t) .. " isn't a hardware track (create_hardware_track makes them)") end
  local other = hw_track_by_guid(hw_ext(t, "pair"))
  if not other then
    fail("the other track of " .. track_name(t) .. "'s hardware pair is gone; make the pair again with create_hardware_track")
  end
  if role == "midi" then return t, other end
  return other, t
end

local function hw_item_ext(item, key, value)
  local _, v = reaper.GetSetMediaItemInfo_String(item, "P_EXT:creaper_hw_" .. key, value or "", value ~= nil)
  return v or ""
end

local function hw_new_track(name)
  local index = reaper.CountTracks(0)
  reaper.InsertTrackAtIndex(index, true)
  local t = reaper.GetTrack(0, index)
  reaper.GetSetMediaTrackInfo_String(t, "P_NAME", name, true)
  reaper.SetMediaTrackInfo_Value(t, "I_RECARM", 0)
  return t
end

local function hw_set_output(t, device, channel)
  device, channel = int(device), int(channel or 0)
  -- Five bits each: anything larger would be written into the other field (hws.check_output says it in words).
  if device < 0 or device > hws.MAX_MIDI_OUTPUT then fail("a track can't play MIDI output " .. device .. " (0 to 31 only)") end
  if channel < 0 or channel > 16 then fail("MIDI channel " .. channel .. " isn't a channel (1 to 16)") end
  reaper.SetMediaTrackInfo_Value(t, "I_MIDIHWOUT", (device << 5) | channel)
end

local function hw_check_input(audio_input, stereo)
  local first = int(audio_input or 0) - 1
  if first < 0 or first + (stereo and 1 or 0) >= reaper.GetNumAudioInputs() then
    fail("the audio device has no input " .. tostring(audio_input) .. (stereo and " and the next" or "")
      .. " (is REAPER's audio device open, and is it the interface?)")
  end
  return first
end

local function hw_set_input(t, audio_input, stereo)
  local first = hw_check_input(audio_input, stereo)
  reaper.SetMediaTrackInfo_Value(t, "I_RECINPUT", stereo and (1024 + first) or first)
  reaper.SetMediaTrackInfo_Value(t, "I_RECMODE", 0)
end

function commands.create_hardware_tracks(p)
  local device = hws.check_output(p.midi_device)
  audio_running(true) -- the inputs can only be counted with the audio device open
  hw_check_input(p.audio_input, p.stereo)
  return with_undo("hardware tracks for " .. tostring(p.name), function()
    local midi = hw_new_track(p.name .. " (MIDI)")
    hw_set_output(midi, device, p.channel)
    local audio = hw_new_track(p.name)
    hw_set_input(audio, p.audio_input, p.stereo)
    if p.monitor then
      -- One live copy of the synth is enough: other parts of the same device stop monitoring.
      for i = 0, reaper.CountTracks(0) - 1 do
        local t = reaper.GetTrack(0, i)
        if t ~= audio and hw_ext(t, "role") == "audio" and hw_ext(t, "device") == p.device then
          reaper.SetMediaTrackInfo_Value(t, "I_RECARM", 0)
        end
      end
      reaper.SetMediaTrackInfo_Value(audio, "I_RECMON", 1)
      reaper.SetMediaTrackInfo_Value(audio, "I_RECARM", 1)
    else
      reaper.SetMediaTrackInfo_Value(audio, "I_RECMON", 0)
    end
    hw_ext(midi, "role", "midi")
    hw_ext(midi, "device", p.device)
    hw_ext(midi, "pair", reaper.GetTrackGUID(audio))
    hw_ext(audio, "role", "audio")
    hw_ext(audio, "device", p.device)
    hw_ext(audio, "pair", reaper.GetTrackGUID(midi))
    return { midi_track = track_ref(midi), audio_track = track_ref(audio), monitoring = p.monitor and true or false }
  end)
end

-- SysEx is how a synth's memory is written, so what a hardware track would send is
-- looked at before it plays: only a sound creaper wrote into the song may hold any.
hws.SYSEX_LISTED = 8 -- messages reported per item; the count is of all of them

-- The SysEx messages in a MIDI take: how many, and the first few as hex (F0 .. F7).
function hws.take_sysex(take)
  if not take or not reaper.TakeIsMIDI(take) then return 0, {} end
  local _, _, _, texts = reaper.MIDI_CountEvts(take)
  local count, listed = 0, {}
  for i = 0, (texts or 0) - 1 do
    local ok, _, _, _, kind, msg = reaper.MIDI_GetTextSysexEvt(take, i, false, false, 0, 0, "")
    if ok and kind == -1 then
      count = count + 1
      if #listed < hws.SYSEX_LISTED then
        msg = (msg or ""):gsub("^" .. string.char(0xF0), ""):gsub(string.char(0xF7) .. "$", "")
        listed[#listed + 1] = to_hex(string.char(0xF0) .. msg:sub(1, 4096) .. string.char(0xF7))
      end
    end
  end
  return count, listed
end

-- Whether a track's MIDI goes out to a device: a hardware MIDI output, or a creaper hardware part.
function hws.plays_hardware(t)
  return reaper.GetMediaTrackInfo_Value(t, "I_MIDIHWOUT") >= 0 or hw_ext(t, "role") ~= ""
end

-- Removes every SysEx message from an item's takes. Returns how many went and how many are left.
function hws.strip_sysex(item)
  local removed, left = 0, 0
  for ti = 0, reaper.CountTakes(item) - 1 do
    local take = reaper.GetTake(item, ti)
    if take and reaper.TakeIsMIDI(take) then
      local _, _, _, texts = reaper.MIDI_CountEvts(take)
      for i = (texts or 0) - 1, 0, -1 do
        local ok, _, _, _, kind = reaper.MIDI_GetTextSysexEvt(take, i, false, false, 0, 0, "")
        if ok and kind == -1 and reaper.MIDI_DeleteTextSysexEvt(take, i) then removed = removed + 1 end
      end
      if removed > 0 then reaper.MIDI_Sort(take) end
      left = left + hws.take_sysex(take)
    end
  end
  return removed, left
end

-- What a print of a hardware part was made from, as a short hash: every item on its MIDI
-- track (where it sits, whether it's muted, every MIDI event in it: notes, controllers,
-- and a sound item's SysEx) and the copy of each sound that print_hardware sends. Kept on
-- the MIDI track at print time (P_EXT, saved with the project); a different hash later
-- means the part was edited and the audio no longer matches it. Whether an event is
-- selected is left out: clicking a note in the MIDI editor changes nothing that plays.
function hws.part_hash(midi)
  local h = 5381
  local function add(s)
    for i = 1, #s do h = (h * 33 + s:byte(i)) & 0xFFFFFFFF end
  end
  for i = 0, reaper.CountTrackMediaItems(midi) - 1 do
    local item = reaper.GetTrackMediaItem(midi, i)
    add(string.format("%.4f|%.4f|%d|", reaper.GetMediaItemInfo_Value(item, "D_POSITION"),
      reaper.GetMediaItemInfo_Value(item, "D_LENGTH"), int(reaper.GetMediaItemInfo_Value(item, "B_MUTE"))))
    add(hw_item_ext(item, "sysex"))
    local take = reaper.GetActiveTake(item)
    if take and reaper.TakeIsMIDI(take) then
      add(string.format("%.4f|%.4f|", reaper.GetMediaItemTakeInfo_Value(take, "D_STARTOFFS"),
        reaper.GetMediaItemTakeInfo_Value(take, "D_PLAYRATE")))
      local ok, buf = reaper.MIDI_GetAllEvts(take, "")
      local pos = 1
      -- Each event: int32 ticks since the one before, a flags byte, int32 length, the message.
      while ok and buf and pos + 8 <= #buf do
        local read, offset, flags, msg, after = pcall(string.unpack, "<i4Bs4", buf, pos)
        if not read then
          add(buf:sub(pos))
          break
        end
        add(offset .. "," .. (flags & ~1) .. ",")
        add(msg)
        pos = after
      end
    end
  end
  return string.format("%08x", h)
end

-- Whether a hardware part's audio is a print of the part as it stands: "yes", "stale"
-- (the notes or the sound changed since) or "never".
function hws.printed(midi, audio)
  local stored = hw_ext(midi, "printed")
  if stored == "" or not audio or reaper.CountTrackMediaItems(audio) == 0 then return "never" end
  return stored == hws.part_hash(midi) and "yes" or "stale"
end

local function hw_items(t)
  local parts, sounds = {}, {}
  for i = 0, reaper.CountTrackMediaItems(t) - 1 do
    local item = reaper.GetTrackMediaItem(t, i)
    local pos = reaper.GetMediaItemInfo_Value(item, "D_POSITION")
    local entry = { id = item_guid(item), start_seconds = pos,
                    end_seconds = pos + reaper.GetMediaItemInfo_Value(item, "D_LENGTH"), start = time_to_pos(pos) }
    -- What the item would send to the synth besides notes: print_hardware checks it.
    local active = reaper.GetActiveTake(item)
    entry.sysex_count, entry.sysex_events = hws.take_sysex(active)
    if active then
      local _, take_name = reaper.GetSetMediaItemTakeInfo_String(active, "P_NAME", "", false)
      entry.name = take_name ~= "" and take_name or nil
    end
    local sound = hw_item_ext(item, "sound")
    if sound ~= "" then
      entry.sound = sound
      entry.sysex = hw_item_ext(item, "sysex")
      sounds[#sounds + 1] = entry
    else
      parts[#parts + 1] = entry
    end
  end
  return parts, sounds
end

-- Every hardware part in the project (or the one a track belongs to): its two tracks,
-- the MIDI items on it, and the sounds written into the song with where each is sent.
function commands.hardware_tracks(p)
  local out = {}
  local function describe(midi, audio)
    local parts, sounds = hw_items(midi)
    out[#out + 1] = { device = hw_ext(midi, "device"), midi_track = track_ref(midi), audio_track = track_ref(audio),
                      midi_muted = reaper.GetMediaTrackInfo_Value(midi, "B_MUTE") == 1,
                      printed_items = reaper.CountTrackMediaItems(audio), printed = hws.printed(midi, audio),
                      parts = parts, sounds = sounds }
  end
  if p.track then
    describe(hw_pair(p.track))
  else
    for i = 0, reaper.CountTracks(0) - 1 do
      local t = reaper.GetTrack(0, i)
      if hw_ext(t, "role") == "midi" then
        local audio = hw_track_by_guid(hw_ext(t, "pair"))
        if audio then describe(t, audio) end
      end
    end
  end
  -- A bar range, when given, comes back in seconds (what hardware_take_start takes).
  local s, e = resolve_qn(p, "start"), resolve_qn(p, "end")
  return { hardware_tracks = out, start_seconds = s and qn_to_time(s) or nil, end_seconds = e and qn_to_time(e) or nil }
end

-- The project overview says which tracks are a hardware part's, and whether the part's
-- audio is up to date: an unprinted hardware part is silent in every offline render, and
-- nothing else in the overview would show it. (Wrapped here, where the hardware helpers
-- are in scope; the overview itself is defined long before them.)
hws.plain_overview = commands.get_project_overview

function commands.get_project_overview()
  local out = hws.plain_overview()
  for i = 0, reaper.CountTracks(0) - 1 do
    local t = reaper.GetTrack(0, i)
    local role = hw_ext(t, "role")
    local summary = out.tracks[i + 1]
    if role ~= "" and summary then
      local other = hw_track_by_guid(hw_ext(t, "pair"))
      local midi, audio = t, other
      if role ~= "midi" then midi, audio = other, t end
      summary.hardware = {
        device = hw_ext(t, "device"),
        role = role == "midi" and "plays the synth (MIDI)" or "records the synth (audio)",
        pair = other and track_name(other) or nil,
        printed = midi and hws.printed(midi, audio) or nil,
      }
    end
  end
  return out
end

-- Writes a sound into the song: a short MIDI item on the part's MIDI track that sends the
-- patch (SysEx) a moment before the bar, so the synth has loaded it when the first note plays.
function commands.hardware_patch_item(p)
  local midi = hw_pair(p.track)
  local part_qn = resolve_qn(p, "start")
  if not part_qn then fail("give the bar the sound starts at") end
  local part_t = qn_to_time(part_qn)
  local lead = tonumber(p.lead_seconds) or 0.5
  local from = math.max(0, part_t - lead)
  local to = part_t
  local early = part_t - from >= lead - 0.001
  if to - from < 0.05 then to = from + 0.25 end -- a part at the very start of the project
  local body = hex_bytes(p.sysex)
  if body:byte(1) ~= 0xF0 or body:byte(-1) ~= 0xF7 then fail("the sound isn't a SysEx message") end
  return with_undo("hardware sound " .. tostring(p.name), function()
    for i = reaper.CountTrackMediaItems(midi) - 1, 0, -1 do
      local item = reaper.GetTrackMediaItem(midi, i)
      if hw_item_ext(item, "sound") ~= "" and math.abs(reaper.GetMediaItemInfo_Value(item, "D_POSITION") - from) < 0.01 then
        reaper.DeleteTrackMediaItem(midi, item)
      end
    end
    local item = reaper.CreateNewMIDIItemInProj(midi, from, to, false)
    if not item then fail("REAPER couldn't create the item") end
    local take = reaper.GetActiveTake(item)
    reaper.MIDI_InsertTextSysexEvt(take, false, false, reaper.MIDI_GetPPQPosFromProjTime(take, from), -1, body:sub(2, -2))
    reaper.MIDI_Sort(take)
    reaper.GetSetMediaItemTakeInfo_String(take, "P_NAME", "sound: " .. tostring(p.name), true)
    hw_item_ext(item, "sound", tostring(p.name))
    hw_item_ext(item, "sysex", to_hex(body))
    return { item_id = item_guid(item), track = track_ref(midi), sends_at = time_to_pos(from),
             part_starts = time_to_pos(part_t), loads_before_the_part = early }
  end)
end

-- One recording pass from a hardware device. Scratch mode (p.scratch) makes two temporary
-- tracks past the end of the project, plays p.notes to the device and records its inputs;
-- hardware_take_finish removes them again. Print mode (p.track) records a hardware part's
-- MIDI track through the device onto its audio track. Either way every other track is
-- disarmed for the pass and put back after.
local hw_take

function commands.hardware_take_start(p)
  hws.take_watch() -- a pass nobody finished (the turn was stopped mid-recording) is finished first
  if hw_take then
    fail("a hardware recording is already under way. It finishes by itself (within "
      .. hws.TAKE_GRACE_S .. " seconds of stopping, if nothing collects it): wait, then try again")
  end
  if reaper.GetPlayState() & 4 ~= 0 then fail("REAPER is already recording") end
  if not audio_running(true) then
    fail("REAPER's audio device is closed and wouldn't open (Options > Preferences > Audio > Device)")
  end
  if hws.touched then hws.touched = reaper.time_precise() end
  local take = { arms = {}, mutes = {}, before = {}, cursor = reaper.GetCursorPosition() }
  local midi, audio, start_t, end_t, device
  if p.scratch then
    device = hws.check_output(p.midi_device)
    hw_check_input(p.audio_input, p.stereo)
    start_t = math.ceil(reaper.GetProjectLength(0)) + 2
    end_t = start_t + (tonumber(p.seconds) or 3)
  else
    midi, audio = hw_pair(p.track)
    device = int(reaper.GetMediaTrackInfo_Value(midi, "I_MIDIHWOUT")) >> 5
    start_t, end_t = tonumber(p.start_seconds), tonumber(p.end_seconds)
    if not start_t or not end_t or end_t <= start_t then fail("give the range to record in seconds") end
  end
  with_undo("hardware take", function()
    if p.scratch then
      midi = hw_new_track("creaper hardware scratch (MIDI)")
      hw_set_output(midi, device, 0)
      audio = hw_new_track("creaper hardware scratch")
      hw_set_input(audio, p.audio_input, p.stereo)
      reaper.SetMediaTrackInfo_Value(audio, "I_RECMON", 0)
      take.scratch = { reaper.GetTrackGUID(midi), reaper.GetTrackGUID(audio) }
      local item = reaper.CreateNewMIDIItemInProj(midi, start_t, end_t, false)
      local mt = reaper.GetActiveTake(item)
      local chan = int((p.channel or 1) - 1)
      for _, n in ipairs(p.notes or {}) do
        local a = reaper.MIDI_GetPPQPosFromProjTime(mt, start_t + n.at)
        local b = reaper.MIDI_GetPPQPosFromProjTime(mt, start_t + n.at + n.length)
        reaper.MIDI_InsertNote(mt, false, false, a, b, chan, int(n.pitch), int(n.velocity or 100), true)
      end
      reaper.MIDI_Sort(mt)
    else
      -- Only this part may play the device: other tracks sending to the same output are muted.
      take.midi_was_muted = reaper.GetMediaTrackInfo_Value(midi, "B_MUTE")
      reaper.SetMediaTrackInfo_Value(midi, "B_MUTE", 0)
      -- A sound the caller has just sent itself isn't sent again on top of the first note.
      take.item_mutes = {}
      for _, id in ipairs(p.mute_items or {}) do
        for i = 0, reaper.CountTrackMediaItems(midi) - 1 do
          local item = reaper.GetTrackMediaItem(midi, i)
          if item_guid(item) == id then
            take.item_mutes[#take.item_mutes + 1] = { id, reaper.GetMediaItemInfo_Value(item, "B_MUTE") }
            reaper.SetMediaItemInfo_Value(item, "B_MUTE", 1)
          end
        end
      end
      for i = 0, reaper.CountTracks(0) - 1 do
        local t = reaper.GetTrack(0, i)
        local out = int(reaper.GetMediaTrackInfo_Value(t, "I_MIDIHWOUT"))
        if t ~= midi and out >= 0 and (out >> 5) == device then
          take.mutes[#take.mutes + 1] = { reaper.GetTrackGUID(t), reaper.GetMediaTrackInfo_Value(t, "B_MUTE") }
          reaper.SetMediaTrackInfo_Value(t, "B_MUTE", 1)
        end
      end
    end
    for i = 0, reaper.CountTracks(0) - 1 do
      local t = reaper.GetTrack(0, i)
      if t ~= audio and reaper.GetMediaTrackInfo_Value(t, "I_RECARM") == 1 then
        take.arms[#take.arms + 1] = reaper.GetTrackGUID(t)
        reaper.SetMediaTrackInfo_Value(t, "I_RECARM", 0)
      end
    end
    -- What the track holds before the pass: each item's takes, and every file in use.
    -- Afterwards the new recording is told by its file (REAPER can put it inside old items).
    take.files = {}
    for i = 0, reaper.CountTrackMediaItems(audio) - 1 do
      local item = reaper.GetTrackMediaItem(audio, i)
      take.before[item_guid(item)] = reaper.CountTakes(item)
      for k = 0, reaper.CountTakes(item) - 1 do
        local tk = reaper.GetTake(item, k)
        local src = tk and reaper.GetMediaItemTake_Source(tk)
        local file = src and reaper.GetMediaSourceFileName(src) or ""
        if file ~= "" then take.files[file] = true end
      end
    end
    reaper.SetMediaTrackInfo_Value(audio, "I_RECMODE", 0)
    reaper.SetMediaTrackInfo_Value(audio, "I_RECARM", 1)
  end)
  take.midi, take.audio = reaper.GetTrackGUID(midi), reaper.GetTrackGUID(audio)
  take.start_t, take.end_t = start_t, end_t
  take.deadline = reaper.time_precise() + (end_t - start_t) + hws.TAKE_OVERRUN_S
  hw_take = take
  reaper.SetEditCurPos(start_t, false, false)
  stop_at = end_t
  reaper.Main_OnCommand(1013, 0) -- Transport: Record
  beat_now = true
  return { recording = reaper.GetPlayState() & 4 ~= 0, start_seconds = start_t, end_seconds = end_t,
           stop_prompt = stop_prompt_on() or nil }
end

function commands.hardware_take_finish(p)
  local take = hw_take
  if not take then fail("no hardware recording is under way") end
  if reaper.GetPlayState() & 4 ~= 0 then
    stop_at = nil
    reaper.OnStopButton() -- with REAPER's save/delete prompt on, this waits for the user's answer
  end
  hw_take = nil
  return with_undo("hardware take", function()
    local midi, audio = hw_track_by_guid(take.midi), hw_track_by_guid(take.audio)
    local items, old = {}, {}
    if audio and not take.scratch and p.replace then
      -- Recorded over an older print, REAPER (by default: "splits existing items and creates
      -- new takes") splits the old item at both ends of the pass, puts the recording into
      -- the piece under it as a second take, and gives the pieces outside an empty take
      -- lane. Every item that gained a take is cut back to its active one: the recording
      -- under the pass, the older print outside it.
      local grown = {}
      for i = 0, reaper.CountTrackMediaItems(audio) - 1 do
        local item = reaper.GetTrackMediaItem(audio, i)
        if reaper.CountTakes(item) > (take.before[item_guid(item)] or 1) then grown[#grown + 1] = item end
      end
      if #grown > 0 then
        local selected = {}
        for i = 0, reaper.CountSelectedMediaItems(0) - 1 do selected[#selected + 1] = reaper.GetSelectedMediaItem(0, i) end
        reaper.SelectAllMediaItems(0, false)
        for _, item in ipairs(grown) do reaper.SetMediaItemSelected(item, true) end
        reaper.Main_OnCommand(40131, 0) -- Take: Crop to active take in items
        reaper.SelectAllMediaItems(0, false)
        for _, item in ipairs(selected) do reaper.SetMediaItemSelected(item, true) end
      end
    end
    if audio then
      for i = 0, reaper.CountTrackMediaItems(audio) - 1 do
        local item = reaper.GetTrackMediaItem(audio, i)
        local tk = reaper.GetActiveTake(item)
        local src = tk and reaper.GetMediaItemTake_Source(tk)
        local file = src and reaper.GetMediaSourceFileName(src) or ""
        local new
        if file ~= "" then new = not take.files[file] else new = not take.before[item_guid(item)] end
        if new then items[#items + 1] = item else old[#old + 1] = item end
      end
    end
    local out = {}
    local latency = tonumber(p.latency_seconds) or 0
    if not take.scratch and p.replace then
      -- A pass can still come back in pieces (one under an old item, one past its end).
      -- The file holds the whole pass: one item, all of it.
      local whole, seen = {}, {}
      for _, item in ipairs(items) do
        local tk = reaper.GetActiveTake(item)
        local src = tk and reaper.GetMediaItemTake_Source(tk)
        local file = src and reaper.GetMediaSourceFileName(src) or ""
        if file ~= "" and seen[file] then
          reaper.DeleteTrackMediaItem(audio, item)
        else
          if file ~= "" then
            seen[file] = true
            local soffs = reaper.GetMediaItemTakeInfo_Value(tk, "D_STARTOFFS")
            local full = reaper.GetMediaSourceLength(src)
            if soffs > 0.001 or reaper.GetMediaItemInfo_Value(item, "D_LENGTH") < full - 0.001 then
              reaper.SetMediaItemInfo_Value(item, "D_POSITION", reaper.GetMediaItemInfo_Value(item, "D_POSITION") - soffs)
              reaper.SetMediaItemTakeInfo_Value(tk, "D_STARTOFFS", 0)
              reaper.SetMediaItemInfo_Value(item, "D_LENGTH", full)
            end
          end
          whole[#whole + 1] = item
        end
      end
      items = whole
    end
    for _, item in ipairs(items) do
      local tk = reaper.GetActiveTake(item)
      local src = tk and reaper.GetMediaItemTake_Source(tk)
      local file = src and reaper.GetMediaSourceFileName(src) or ""
      local pos = reaper.GetMediaItemInfo_Value(item, "D_POSITION")
      -- Where the file's first sample sits against the start of the pass.
      local offset = pos - take.start_t - (tk and reaper.GetMediaItemTakeInfo_Value(tk, "D_STARTOFFS") or 0)
      if not take.scratch and tk then
        if latency > 0 then
          -- The device answers late: skip that much of the recording so notes land where they were written.
          local len = reaper.GetMediaItemInfo_Value(item, "D_LENGTH")
          reaper.SetMediaItemTakeInfo_Value(tk, "D_STARTOFFS", reaper.GetMediaItemTakeInfo_Value(tk, "D_STARTOFFS") + latency)
          reaper.SetMediaItemInfo_Value(item, "D_LENGTH", math.max(0.01, len - latency))
        end
        if p.take_name then reaper.GetSetMediaItemTakeInfo_String(tk, "P_NAME", tostring(p.take_name), true) end
      end
      out[#out + 1] = { id = item_guid(item), file = file ~= "" and file or nil, file_starts_at_seconds = offset,
                        start = time_to_pos(pos), length_seconds = reaper.GetMediaItemInfo_Value(item, "D_LENGTH") }
    end
    if take.scratch then
      for _, guid in ipairs(take.scratch) do
        local t = hw_track_by_guid(guid)
        if t then reaper.DeleteTrack(t) end
      end
    else
      if #items > 0 and p.replace and audio then
        -- The new print replaces older ones over the same stretch, and only there: what an
        -- older print holds before and after the pass stays (a reprint of one section).
        for _, item in ipairs(old) do
          local pos = reaper.GetMediaItemInfo_Value(item, "D_POSITION")
          local fin = pos + reaper.GetMediaItemInfo_Value(item, "D_LENGTH")
          if pos < take.end_t - 0.001 and fin > take.start_t + 0.001 then
            local under = item
            if pos < take.start_t - 0.01 then under = reaper.SplitMediaItem(item, take.start_t) end
            if under and fin > take.end_t + 0.01 then reaper.SplitMediaItem(under, take.end_t) end
            if under then reaper.DeleteTrackMediaItem(audio, under) end
          end
        end
        -- The new item ends the device's latency early (that much of it was skipped), which
        -- can leave a hole of silence before the older print carries on: the older piece
        -- starts that much sooner, from its own recording.
        local new_end = 0
        for _, item in ipairs(items) do
          new_end = math.max(new_end, reaper.GetMediaItemInfo_Value(item, "D_POSITION") + reaper.GetMediaItemInfo_Value(item, "D_LENGTH"))
        end
        for i = 0, reaper.CountTrackMediaItems(audio) - 1 do
          local item = reaper.GetTrackMediaItem(audio, i)
          local tk = reaper.GetActiveTake(item)
          local gap = reaper.GetMediaItemInfo_Value(item, "D_POSITION") - new_end
          if tk and gap > 0.0005 and gap < 0.1 and reaper.GetMediaItemTakeInfo_Value(tk, "D_STARTOFFS") >= gap then
            reaper.SetMediaItemInfo_Value(item, "D_POSITION", new_end)
            reaper.SetMediaItemInfo_Value(item, "D_LENGTH", reaper.GetMediaItemInfo_Value(item, "D_LENGTH") + gap)
            reaper.SetMediaItemTakeInfo_Value(tk, "D_STARTOFFS", reaper.GetMediaItemTakeInfo_Value(tk, "D_STARTOFFS") - gap)
          end
        end
      end
      if audio then reaper.SetMediaTrackInfo_Value(audio, "I_RECARM", 0) end
      if midi then
        -- A printed part's MIDI track is muted, so the device doesn't play on top of its own recording.
        reaper.SetMediaTrackInfo_Value(midi, "B_MUTE", (#items > 0 and p.mute_midi) and 1 or take.midi_was_muted)
      end
      for _, m in ipairs(take.mutes) do
        local t = hw_track_by_guid(m[1])
        if t then reaper.SetMediaTrackInfo_Value(t, "B_MUTE", m[2]) end
      end
      for _, m in ipairs(take.item_mutes or {}) do
        for i = 0, (midi and reaper.CountTrackMediaItems(midi) or 0) - 1 do
          local item = reaper.GetTrackMediaItem(midi, i)
          if item_guid(item) == m[1] then reaper.SetMediaItemInfo_Value(item, "B_MUTE", m[2]) end
        end
      end
      -- A print that was collected (not a pass the bridge had to tidy up after a stopped turn)
      -- is remembered by what it was made from, so a later edit shows as a stale print.
      if midi and #items > 0 and p.mute_midi then hw_ext(midi, "printed", hws.part_hash(midi)) end
    end
    for _, guid in ipairs(take.arms) do
      local t = hw_track_by_guid(guid)
      if t then reaper.SetMediaTrackInfo_Value(t, "I_RECARM", 1) end
    end
    reaper.SetEditCurPos(take.cursor, false, false)
    return { items = out, scratch = take.scratch and true or false }
  end)
end

-- A pass is finished by whoever started it, a moment after it stops. If that never comes
-- (the user stopped the turn mid-recording, so the server was killed), the bridge finishes
-- it itself: tracks armed and unmuted again, scratch tracks removed, and the next pass can
-- start. TAKE_GRACE_S after the recording stopped (counted from the first tick that sees
-- it stopped: REAPER's save/delete window holds the script while it's open), or
-- TAKE_OVERRUN_S past its planned end if it's somehow still recording.
hws.TAKE_GRACE_S = 60
hws.TAKE_OVERRUN_S = 120

function hws.take_watch()
  local take = hw_take
  if not take then return false end
  local now = reaper.time_precise()
  if reaper.GetPlayState() & 4 ~= 0 then
    take.stopped_at = nil
    if now < take.deadline then return false end
  else
    take.stopped_at = take.stopped_at or now
    if now - take.stopped_at < hws.TAKE_GRACE_S then return false end
  end
  local ok = pcall(commands.hardware_take_finish, {})
  if not ok then hw_take = nil end -- never left wedged: the next pass can start
  return true
end

local RECMODES = { input = 0, output = 1, none = 2, ["midi overdub"] = 7, ["midi replace"] = 8 }
local MONITOR = { off = 0, on = 1, auto = 2 }

local function describe_input(v)
  v = int(v)
  if v < 0 then return "none" end
  if v & 4096 ~= 0 then
    local device, chan = (v >> 5) & 63, v & 31
    local name = device == 63 and "all MIDI inputs" or device == 62 and "virtual keyboard"
      or select(2, reaper.GetMIDIInputName(device, "")) or ("MIDI device " .. device)
    return "MIDI: " .. name .. (chan == 0 and ", all channels" or (", channel " .. chan))
  end
  local start = (v & 1023) + 1
  if v & 1024 ~= 0 then return "audio: inputs " .. start .. "-" .. (start + 1) .. " (stereo)" end
  return "audio: input " .. start .. " (mono)"
end

local function record_info(t)
  return {
    track = track_ref(t),
    armed = reaper.GetMediaTrackInfo_Value(t, "I_RECARM") == 1,
    input = describe_input(reaper.GetMediaTrackInfo_Value(t, "I_RECINPUT")),
    monitoring = ({ [0] = "off", [1] = "on", [2] = "auto" })[int(reaper.GetMediaTrackInfo_Value(t, "I_RECMON"))],
  }
end

function commands.set_record_settings(p)
  local t = get_track(p.track)
  return with_undo("record settings on " .. track_name(t), function()
    if p.audio_input then
      local first = int(p.audio_input) - 1
      if first < 0 or first >= reaper.GetNumAudioInputs() then fail("there's no audio input " .. p.audio_input) end
      reaper.SetMediaTrackInfo_Value(t, "I_RECINPUT", p.stereo and (1024 + first) or first)
      reaper.SetMediaTrackInfo_Value(t, "I_RECMODE", 0)
    elseif p.midi_device then
      local device = p.midi_device == "all" and 63 or int(p.midi_device)
      local chan = math.max(0, math.min(16, int(p.midi_channel or 0)))
      reaper.SetMediaTrackInfo_Value(t, "I_RECINPUT", 4096 + (device << 5) + chan)
      reaper.SetMediaTrackInfo_Value(t, "I_RECMODE", RECMODES[p.mode or "input"] or 0)
    elseif p.no_input then
      reaper.SetMediaTrackInfo_Value(t, "I_RECINPUT", -1)
    end
    if p.mode and not p.midi_device then reaper.SetMediaTrackInfo_Value(t, "I_RECMODE", RECMODES[p.mode] or 0) end
    if p.monitor then reaper.SetMediaTrackInfo_Value(t, "I_RECMON", MONITOR[p.monitor] or 1) end
    if p.arm ~= nil then reaper.SetMediaTrackInfo_Value(t, "I_RECARM", p.arm and 1 or 0) end
    return record_info(t)
  end)
end

function commands.record(p)
  local armed = {}
  for i = 0, reaper.CountTracks(0) - 1 do
    local t = reaper.GetTrack(0, i)
    if reaper.GetMediaTrackInfo_Value(t, "I_RECARM") == 1 then armed[#armed + 1] = record_info(t) end
  end
  if #armed == 0 then fail("no track is armed for recording: arm one first (set_record_settings arm=true)") end
  local start_qn = resolve_qn(p, "start")
  local end_qn = resolve_qn(p, "end")
  if start_qn then reaper.SetEditCurPos(qn_to_time(start_qn), true, false) end
  stop_at = end_qn and qn_to_time(end_qn) or nil
  ensure_audio()
  reaper.Main_OnCommand(1013, 0) -- Transport: Record
  beat_now = true -- tell clients right away that a stop will bring up the prompt
  return { recording = reaper.GetPlayState() & 4 ~= 0, armed = armed,
           from = time_to_pos(reaper.GetCursorPosition()), stops_at = stop_at and time_to_pos(stop_at) or nil,
           stop_prompt = stop_prompt_on() or nil }
end

function commands.recording_status()
  local state = reaper.GetPlayState()
  return { recording = state & 4 ~= 0, playing = state & 1 ~= 0, position = time_to_pos(reaper.GetPlayPosition()),
           stops_at = stop_at and time_to_pos(stop_at) or nil,
           stop_prompt = state & 4 ~= 0 and stop_prompt_on() or nil }
end

----------------------------------------------------------------- takes

local function take_list(item)
  local active = reaper.GetActiveTake(item)
  local out = {}
  for i = 0, reaper.CountTakes(item) - 1 do
    local take = reaper.GetTake(item, i)
    if take then
      local src = reaper.GetMediaItemTake_Source(take)
      local file = src and reaper.GetMediaSourceFileName(src) or ""
      out[#out + 1] = { take = i + 1, name = reaper.GetTakeName(take), active = take == active or nil,
                        midi = reaper.TakeIsMIDI(take) or nil, file = file ~= "" and file or nil }
    end
  end
  return out
end

function commands.list_takes(p)
  local item = find_item(p.item_id)
  return { item_id = p.item_id, takes = take_list(item) }
end

function commands.set_active_take(p)
  local item = find_item(p.item_id)
  local chosen
  for i = 0, reaper.CountTakes(item) - 1 do
    local take = reaper.GetTake(item, i)
    if take and ((p.take and i + 1 == int(p.take)) or (p.name and reaper.GetTakeName(take):lower() == tostring(p.name):lower())) then
      chosen = take
    end
  end
  if not chosen then fail("that item has no such take") end
  return with_undo("choose take", function()
    reaper.SetActiveTake(chosen)
    reaper.UpdateItemInProject(item)
    return { item_id = p.item_id, takes = take_list(item) }
  end)
end

local function with_items_selected(items, fn)
  local before = {}
  for i = 0, reaper.CountSelectedMediaItems(0) - 1 do before[#before + 1] = reaper.GetSelectedMediaItem(0, i) end
  reaper.SelectAllMediaItems(0, false)
  for _, it in ipairs(items) do reaper.SetMediaItemSelected(it, true) end
  local ok, err = pcall(fn)
  reaper.SelectAllMediaItems(0, false)
  for _, it in ipairs(before) do if reaper.ValidatePtr(it, "MediaItem*") then reaper.SetMediaItemSelected(it, true) end end
  if not ok then error(err, 0) end
end

-- Audio items REAPER has taken offline: with "Set media items offline when application
-- is not active" (Preferences > Media, on by default) it does that whenever the user
-- switches to another app, and an offline item renders as silence. An offline source
-- reports a sample rate of 0. With fix, only those items are brought back online
-- (40439 on them), never "Set all media online", which can hold REAPER for minutes.
local NOT_AUDIO = { MIDI = true, MIDIPOOL = true, EMPTY = true, VIDEO = true, VIDEOEFFECT = true,
                    CLICK = true, LTC = true, RPP_PROJECT = true }
local SELECTED_MEDIA_ONLINE = 40439 -- Item: Set selected media online

local function offline_items()
  local offline, missing, tracks, seen = {}, {}, {}, {}
  for i = 0, reaper.CountMediaItems(0) - 1 do
    local item = reaper.GetMediaItem(0, i)
    local take = reaper.GetActiveTake(item)
    local src = take and reaper.GetMediaItemTake_Source(take)
    while src and reaper.GetMediaSourceParent(src) do src = reaper.GetMediaSourceParent(src) end
    if src and reaper.GetMediaItemInfo_Value(item, "B_MUTE") == 0 and not NOT_AUDIO[reaper.GetMediaSourceType(src, "")]
        and reaper.GetMediaSourceSampleRate(src) == 0 then
      local file = reaper.GetMediaSourceFileName(src, "")
      if file ~= "" and not reaper.file_exists(file) then
        missing[#missing + 1] = file
      else
        offline[#offline + 1] = item
        local _, name = reaper.GetTrackName(reaper.GetMediaItem_Track(item))
        if not seen[name] then seen[name] = true tracks[#tracks + 1] = name end
      end
    end
  end
  return offline, missing, tracks
end

function commands.media_online(p)
  local offline, missing, tracks = offline_items()
  local out = { offline = #offline, tracks = tracks, missing = missing }
  if #offline > 0 then
    local ok, value = reaper.get_config_var_string("offlineinact")
    out.offline_when_inactive = ok and (tonumber(value) or 0) ~= 0 or nil
    if p.fix then
      with_undo("bring media online", function()
        with_items_selected(offline, function() reaper.Main_OnCommand(SELECTED_MEDIA_ONLINE, 0) end)
      end)
      out.still_offline = #(offline_items())
    end
  end
  return out
end

function commands.explode_takes(p)
  local item = find_item(p.item_id)
  local existing = {}
  for i = 0, reaper.CountTracks(0) - 1 do existing[reaper.GetTrack(0, i)] = true end
  local made = {}
  with_undo("explode takes to tracks", function()
    with_items_selected({ item }, function() reaper.Main_OnCommand(40224, 0) end)
    -- REAPER leaves the new tracks unnamed: name each after the take on it.
    for i = 0, reaper.CountTracks(0) - 1 do
      local t = reaper.GetTrack(0, i)
      if not existing[t] then
        local first = reaper.GetTrackMediaItem(t, 0)
        local take = first and reaper.GetActiveTake(first)
        local _, name = reaper.GetSetMediaTrackInfo_String(t, "P_NAME", "", false)
        if name == "" and take then
          reaper.GetSetMediaTrackInfo_String(t, "P_NAME", (reaper.GetTakeName(take):gsub("%.%w+$", "")), true)
        end
        made[#made + 1] = track_ref(t)
      end
    end
  end)
  return { new_tracks = made }
end

------------------------------------------------- time selection and loop

function commands.set_time_selection(p)
  local start_qn, end_qn = resolve_qn(p, "start"), resolve_qn(p, "end")
  if p.clear then
    reaper.GetSet_LoopTimeRange(true, false, 0, 0, false)
    if p.loop ~= false then reaper.GetSet_LoopTimeRange(true, true, 0, 0, false) end
  else
    if not start_qn or not end_qn or end_qn <= start_qn then fail("give a start and an end after it") end
    local a, b = qn_to_time(start_qn), qn_to_time(end_qn)
    reaper.GetSet_LoopTimeRange(true, false, a, b, false)
    if p.loop then reaper.GetSet_LoopTimeRange(true, true, a, b, false) end
  end
  if p["repeat"] ~= nil then reaper.GetSetRepeat(p["repeat"] and 1 or 0) end
  local s0, s1 = reaper.GetSet_LoopTimeRange(false, false, 0, 0, false)
  local l0, l1 = reaper.GetSet_LoopTimeRange(false, true, 0, 0, false)
  return { time_selection = s1 > s0 and { start = time_to_pos(s0), ["end"] = time_to_pos(s1) } or nil,
           loop = l1 > l0 and { start = time_to_pos(l0), ["end"] = time_to_pos(l1) } or nil,
           ["repeat"] = reaper.GetSetRepeat(-1) == 1 }
end

------------------------------------------------------ markers, regions

local function find_marker(p)
  local _, nm, nr = reaper.CountProjectMarkers(0)
  local found = {}
  for i = 0, nm + nr - 1 do
    local _, isrgn, pos, rgnend, name, number, color = reaper.EnumProjectMarkers3(0, i)
    local kind_ok = p.region == nil or (p.region and isrgn) or (p.region == false and not isrgn)
    if kind_ok and ((p.number and number == int(p.number)) or (p.name and name:lower() == tostring(p.name):lower())) then
      found[#found + 1] = { index = i, isrgn = isrgn, pos = pos, rgnend = rgnend, name = name, number = number, color = color }
    end
  end
  if #found == 0 then fail("no marker or region matches " .. tostring(p.name or p.number)) end
  if #found > 1 then fail("several markers/regions match; give its number, or region=true/false") end
  return found[1]
end

function commands.edit_marker(p)
  local m = find_marker(p)
  return with_undo("edit marker " .. m.name, function()
    local pos = p.start_bar and qn_to_time(bar_to_qn(p.start_bar, p.start_beat)) or m.pos
    local rend = p.end_bar and qn_to_time(bar_to_qn(p.end_bar, p.end_beat)) or m.rgnend
    if m.isrgn and rend <= pos then fail("a region has to end after it starts") end
    local color = m.color
    if p.color then
      local r, g, b = p.color:match("#?(%x%x)(%x%x)(%x%x)")
      if r then color = reaper.ColorToNative(tonumber(r, 16), tonumber(g, 16), tonumber(b, 16)) | 0x1000000 end
    end
    reaper.SetProjectMarkerByIndex2(0, m.index, m.isrgn, pos, rend, m.number, p.new_name or m.name, color, p.new_name == "" and 1 or 0)
    return { kind = m.isrgn and "region" or "marker", name = p.new_name or m.name, start = time_to_pos(pos),
             ["end"] = m.isrgn and time_to_pos(rend) or nil }
  end)
end

function commands.delete_marker(p)
  local m = find_marker(p)
  return with_undo("delete " .. (m.isrgn and "region " or "marker ") .. m.name, function()
    reaper.DeleteProjectMarkerByIndex(0, m.index)
    return { deleted = m.name, kind = m.isrgn and "region" or "marker" }
  end)
end

--------------------------------------------- track templates and freeze

local function template_dir() return reaper.GetResourcePath() .. "/TrackTemplates" end

function commands.save_track_template(p)
  local chunks = {}
  for _, ref in ipairs(p.tracks or {}) do
    local t = get_track(ref)
    local ok, chunk = reaper.GetTrackStateChunk(t, "", false)
    if not ok then fail("couldn't read " .. track_name(t)) end
    chunks[#chunks + 1] = chunk
  end
  if #chunks == 0 then fail("give the tracks to save") end
  reaper.RecursiveCreateDirectory(template_dir(), 0)
  local name = tostring(p.name or ""):gsub("[\\/:%*%?\"<>|%c]", " "):gsub("%.%.", " ")
  if name:match("^%s*$") then fail("give the template a name") end
  local path = template_dir() .. "/" .. name .. ".RTrackTemplate"
  local f = io.open(path, "wb")
  if not f then fail("couldn't write " .. path) end
  f:write(table.concat(chunks, "\n"))
  f:close()
  return { saved = path, tracks = #chunks }
end

function commands.list_track_templates()
  local out = {}
  local function walk(dir, prefix)
    local i = 0
    while true do
      local f = reaper.EnumerateFiles(dir, i)
      if not f then break end
      if f:match("%.RTrackTemplate$") then out[#out + 1] = prefix .. f:gsub("%.RTrackTemplate$", "") end
      i = i + 1
    end
    i = 0
    while true do
      local d = reaper.EnumerateSubdirectories(dir, i)
      if not d then break end
      walk(dir .. "/" .. d, prefix .. d .. "/")
      i = i + 1
    end
  end
  walk(template_dir(), "")
  return { folder = template_dir(), templates = out }
end

function commands.apply_track_template(p)
  local name = tostring(p.name or ""):gsub("[\\/:%*%?\"<>|%c]", " "):gsub("%.%.", " ")
  if name:match("^%s*$") then fail("give the template a name") end
  local path = template_dir() .. "/" .. name .. ".RTrackTemplate"
  if not reaper.file_exists(path) then fail("there's no track template called " .. p.name) end
  local before = reaper.CountTracks(0)
  -- Opening a track template adds its tracks to the project (after the selected track).
  with_undo("add track template " .. name, function() reaper.Main_openProject(path) end)
  local added = {}
  for i = 0, reaper.CountTracks(0) - 1 do
    local t = reaper.GetTrack(0, i)
    if reaper.IsTrackSelected(t) then added[#added + 1] = track_ref(t) end
  end
  return { added = reaper.CountTracks(0) - before, tracks = added }
end

local function with_tracks_selected(tracks, fn)
  local before = {}
  for i = 0, reaper.CountTracks(0) - 1 do
    local t = reaper.GetTrack(0, i)
    before[t] = reaper.IsTrackSelected(t)
    reaper.SetTrackSelected(t, false)
  end
  for _, t in ipairs(tracks) do reaper.SetTrackSelected(t, true) end
  local ok, err = pcall(fn)
  for t, sel in pairs(before) do if reaper.ValidatePtr(t, "MediaTrack*") then reaper.SetTrackSelected(t, sel) end end
  if not ok then error(err, 0) end
end

function commands.freeze_tracks(p)
  local tracks = {}
  for _, ref in ipairs(p.tracks or {}) do tracks[#tracks + 1] = get_track(ref) end
  if #tracks == 0 then fail("give the tracks") end
  local action = p.unfreeze and 41644 or (p.mono and 40901 or 41223)
  with_undo(p.unfreeze and "unfreeze tracks" or "freeze tracks", function()
    with_tracks_selected(tracks, function() reaper.Main_OnCommand(action, 0) end)
  end)
  local out = {}
  for _, t in ipairs(tracks) do
    local frozen = reaper.BR_GetMediaTrackFreezeCount and reaper.BR_GetMediaTrackFreezeCount(t) or nil
    out[#out + 1] = { track = track_ref(t), fx = reaper.TrackFX_GetCount(t), frozen_layers = frozen }
  end
  return { action = p.unfreeze and "unfrozen" or "frozen", tracks = out }
end

------------------------------------------------------------- tempo map

local function tempo_markers()
  local out = {}
  for i = 0, reaper.CountTempoTimeSigMarkers(0) - 1 do
    local _, timepos, _, _, bpm, num, denom, linear = reaper.GetTempoTimeSigMarker(0, i)
    out[#out + 1] = {
      index = i + 1,
      position = time_to_pos(timepos),
      bpm = round(bpm, 3),
      time_signature = num > 0 and (num .. "/" .. denom) or nil,
      ramp_to_next = linear or nil,
    }
  end
  return out
end

function commands.get_tempo_map()
  local num, denom, bpm = reaper.TimeMap_GetTimeSigAtTime(0, 0)
  return { start_tempo_bpm = round(bpm, 3), start_time_signature = num .. "/" .. denom, changes = tempo_markers() }
end

-- Adds or updates tempo and time-signature changes at bars, in time order so each
-- bar is found on the map as it stands after the earlier changes.
function commands.set_tempo_map(p)
  local changes = p.changes or {}
  table.sort(changes, function(a, b) return (a.bar + (a.beat or 1) / 1000) < (b.bar + (b.beat or 1) / 1000) end)
  for _, c in ipairs(changes) do
    if (c.numerator or c.denominator) and (c.beat or 1) ~= 1 then
      fail("time signature changes have to be on a bar line (beat 1), bar " .. tostring(c.bar))
    end
  end
  return with_undo("edit tempo map", function()
    if p.clear then
      for i = reaper.CountTempoTimeSigMarkers(0) - 1, 1, -1 do reaper.DeleteTempoTimeSigMarker(0, i) end
    end
    for _, bar in ipairs(p.remove_bars or {}) do
      for i = reaper.CountTempoTimeSigMarkers(0) - 1, 0, -1 do
        local _, timepos, measure = reaper.GetTempoTimeSigMarker(0, i)
        if measure + 1 == int(bar) and not (i == 0 and timepos < 0.001) then reaper.DeleteTempoTimeSigMarker(0, i) end
      end
    end
    for _, c in ipairs(changes) do
      local t = qn_to_time(bar_to_qn(c.bar, c.beat or 1))
      -- Markers take quarter-note BPM. The "divided" BPM is per denominator beat, so for
      -- an x/8 bar it read twice the tempo (220 for 110) and doubled the song's speed.
      local bpm = c.bpm or select(3, reaper.TimeMap_GetTimeSigAtTime(0, t))
      local existing = -1
      for i = 0, reaper.CountTempoTimeSigMarkers(0) - 1 do
        local _, timepos = reaper.GetTempoTimeSigMarker(0, i)
        if math.abs(timepos - t) < 0.001 then existing = i end
      end
      local num, denom = c.numerator or 0, c.denominator or (c.numerator and 4 or 0)
      if existing >= 0 and num == 0 then
        local _, _, _, _, _, old_num, old_denom = reaper.GetTempoTimeSigMarker(0, existing)
        num, denom = old_num, old_denom
      end
      -- Placed by bar and beat, not time: a ramp before it would otherwise slide it off the beat.
      reaper.SetTempoTimeSigMarker(0, existing, -1, int(c.bar) - 1, (c.beat or 1) - 1, bpm, num, denom,
        c.ramp_to_next and true or false)
    end
    reaper.UpdateTimeline()
    return commands.get_tempo_map()
  end)
end

--------------------------------------------------------- MIDI events

local function cc_kind(chanmsg)
  if chanmsg == 0xB0 then return "cc" end
  if chanmsg == 0xE0 then return "pitchbend" end
  if chanmsg == 0xC0 then return "program" end
  if chanmsg == 0xD0 then return "aftertouch" end
  if chanmsg == 0xA0 then return "poly aftertouch" end
  return string.format("0x%X", chanmsg)
end

local function cc_matches(p, kind, number, chan, qn)
  if p.kind and p.kind ~= kind then return false end
  if p.cc and not (kind == "cc" and number == p.cc) then return false end
  if p.channel and chan + 1 ~= p.channel then return false end
  if p.start and qn < p.start - 1e-6 then return false end
  if p["end"] and qn >= p["end"] - 1e-6 then return false end
  return true
end

function commands.get_midi_cc(p)
  local item = find_item(p.item_id)
  local take = midi_take(item)
  local base_qn = item_bounds_qn(item)
  local _, _, count = reaper.MIDI_CountEvts(take)
  local events, limit = {}, p.limit or 2000
  for i = 0, count - 1 do
    local _, _, muted, ppq, chanmsg, chan, msg2, msg3 = reaper.MIDI_GetCC(take, i)
    local qn = reaper.MIDI_GetProjQNFromPPQPos(take, ppq) - base_qn
    local kind = cc_kind(chanmsg)
    local number = kind == "cc" and msg2 or nil
    if cc_matches(p, kind, msg2, chan, qn) and #events < limit then
      local value = msg3
      if kind == "pitchbend" then value = (msg3 << 7 | msg2) - 8192 end
      if kind == "program" then value = msg2 + 1 end
      if kind == "aftertouch" then value = msg2 end
      events[#events + 1] = { position = round(qn, 4), kind = kind, cc = number, value = value, channel = chan + 1,
                              muted = muted or nil }
    end
  end
  return { item_id = p.item_id, count = #events, truncated = #events >= limit or nil, events = events }
end

function commands.delete_midi_cc(p)
  local item = find_item(p.item_id)
  local take = midi_take(item)
  local base_qn = item_bounds_qn(item)
  return with_undo("delete MIDI CC", function()
    local _, _, count = reaper.MIDI_CountEvts(take)
    local removed = 0
    for i = count - 1, 0, -1 do
      local _, _, _, ppq, chanmsg, chan, msg2 = reaper.MIDI_GetCC(take, i)
      local qn = reaper.MIDI_GetProjQNFromPPQPos(take, ppq) - base_qn
      if cc_matches(p, cc_kind(chanmsg), msg2, chan, qn) then
        reaper.MIDI_DeleteCC(take, i)
        removed = removed + 1
      end
    end
    reaper.MIDI_Sort(take)
    return { removed = removed }
  end)
end

-------------------------------------------------------------- routing

local function channel_text(v)
  if v < 0 then return nil end
  local start, width = (v & 1023) + 1, v >> 10
  if width == 1 then return tostring(start) end
  local n = width == 0 and 2 or width * 2
  return start .. "-" .. (start + n - 1)
end

function commands.get_routing()
  local tracks = {}
  for i = 0, reaper.CountTracks(0) - 1 do
    local t = reaper.GetTrack(0, i)
    local parent = reaper.GetParentTrack(t)
    local entry = {
      number = i + 1,
      name = track_name(t),
      folder = ({ [1] = "starts a folder" })[int(reaper.GetMediaTrackInfo_Value(t, "I_FOLDERDEPTH"))] or nil,
      in_folder = parent and track_name(parent) or nil,
      to_master = reaper.GetMediaTrackInfo_Value(t, "B_MAINSEND") == 1,
      sends = {},
    }
    if parent and entry.to_master then entry.to_master, entry.to_parent_folder = nil, true end
    for s_i = 0, reaper.GetTrackNumSends(t, 0) - 1 do
      local dest = reaper.GetTrackSendInfo_Value(t, 0, s_i, "P_DESTTRACK")
      local src = int(reaper.GetTrackSendInfo_Value(t, 0, s_i, "I_SRCCHAN"))
      local dst = int(reaper.GetTrackSendInfo_Value(t, 0, s_i, "I_DSTCHAN"))
      local midi = int(reaper.GetTrackSendInfo_Value(t, 0, s_i, "I_MIDIFLAGS"))
      local send = {
        to = dest and track_name(dest) or "?",
        volume_db = amp_to_db(reaper.GetTrackSendInfo_Value(t, 0, s_i, "D_VOL")),
        pan = round(reaper.GetTrackSendInfo_Value(t, 0, s_i, "D_PAN"), 2),
        mute = reaper.GetTrackSendInfo_Value(t, 0, s_i, "B_MUTE") == 1 or nil,
        mode = SEND_MODES[int(reaper.GetTrackSendInfo_Value(t, 0, s_i, "I_SENDMODE"))] or "post-fader",
        audio = src >= 0 and (channel_text(src) .. " -> " .. channel_text(dst)) or nil,
        midi = (midi & 31) ~= 31 or nil,
      }
      if dst >= 0 and (dst & 1023) == 2 then send.note = "into channels 3-4: a sidechain input" end
      entry.sends[#entry.sends + 1] = send
    end
    if #entry.sends == 0 then entry.sends = nil end
    local hw = reaper.GetTrackNumSends(t, 1)
    if hw > 0 then entry.hardware_outputs = hw end
    tracks[#tracks + 1] = entry
  end
  return { tracks = tracks }
end

-- Puts tracks into a new folder (a summing group): the folder track sits above them
-- and they play through it.
function commands.create_folder(p)
  local members = {}
  for _, ref in ipairs(p.tracks or {}) do members[#members + 1] = get_track(ref) end
  if #members == 0 then fail("give the tracks to put in the folder") end
  local first = math.huge
  for _, t in ipairs(members) do first = math.min(first, int(reaper.GetMediaTrackInfo_Value(t, "IP_TRACKNUMBER")) - 1) end
  return with_undo("create folder " .. (p.name or ""), function()
    local was_selected = {}
    for i = 0, reaper.CountTracks(0) - 1 do
      local t = reaper.GetTrack(0, i)
      was_selected[t] = reaper.IsTrackSelected(t)
    end
    reaper.InsertTrackAtIndex(first, true)
    local folder = reaper.GetTrack(0, first)
    reaper.GetSetMediaTrackInfo_String(folder, "P_NAME", p.name or "Folder", true)
    if p.color then set_color(folder, p.color) end
    for t in pairs(was_selected) do reaper.SetTrackSelected(t, false) end
    reaper.SetTrackSelected(folder, false)
    for _, t in ipairs(members) do reaper.SetTrackSelected(t, true) end
    reaper.ReorderSelectedTracks(first + 1, 1)  -- 1: the track before becomes their folder
    for t, sel in pairs(was_selected) do reaper.SetTrackSelected(t, sel) end
    reaper.SetTrackSelected(folder, false)
    return { folder = track_summary(folder), members = #members }
  end)
end

----------------------------------------------------------- sampler kits

-- Loads one ReaSamplOmatic5000 per sample onto a track, each playing on one key.
function commands.build_sampler_kit(p)
  local t = get_track(p.track)
  local pads = p.pads or {}
  if #pads == 0 then fail("give at least one sample") end
  for _, pad in ipairs(pads) do
    if type(pad.path) ~= "string" or not reaper.file_exists(pad.path) then fail("can't find the sample " .. tostring(pad.path)) end
  end
  return with_undo("build sampler kit on " .. track_name(t), function()
    local loaded = {}
    for _, pad in ipairs(pads) do
      local fx = reaper.TrackFX_AddByName(t, "ReaSamplOmatic5000 (Cockos)", false, -1)
      if fx < 0 then fail("couldn't load ReaSamplOmatic5000") end
      reaper.TrackFX_SetNamedConfigParm(t, fx, "FILE0", pad.path)
      reaper.TrackFX_SetNamedConfigParm(t, fx, "DONE", "")
      reaper.TrackFX_SetParamNormalized(t, fx, 3, int(pad.note) / 127)  -- note range start
      reaper.TrackFX_SetParamNormalized(t, fx, 4, int(pad.note) / 127)  -- note range end
      if pad.name then reaper.TrackFX_SetNamedConfigParm(t, fx, "renamed_name", pad.name) end
      -- Velocity changes the level (by default it doesn't, so ghost notes and accents did nothing).
      local vel = find_param(t, fx, "Gain for minimum velocity")
      reaper.TrackFX_SetParamNormalized(t, fx, vel, solve_display_value(t, fx, vel, p.velocity_db or -18))
      if p.release_s then -- long tails (taiko, 808s) stop after the note instead of piling up
        local function set(name, value)
          local param = find_param(t, fx, name)
          reaper.TrackFX_SetParamNormalized(t, fx, param, solve_display_value(t, fx, param, value))
        end
        set("Obey note-offs", 1)
        set("Use note-off release override", 1)
        set("Release (note-off)", p.release_s * 1000)
      end
      local _, start_name = reaper.TrackFX_GetFormattedParamValue(t, fx, 3)
      loaded[#loaded + 1] = { fx = fx + 1, note = int(pad.note), plays_on = start_name, sample = pad.path:match("[^\\/]+$") }
    end
    return { track = track_ref(t), pads = loaded }
  end)
end

-- RS5K's play mode (a named setting, not a parameter): 1 plays the sample as is on
-- any note ("Sample (ignores MIDI note)"); 2 maps the key range linearly onto "Pitch
-- for start note" .. "Pitch for end note" (semitones), which makes it follow the keyboard.
local RS5K_TRACKING_MODE = "2"

-- A playable instrument from pitched samples, as one undo step: one ReaSamplOmatic5000
-- zone per sample, each covering a key range and following the keyboard so its root
-- (measured, with cents) plays in tune, with velocity response, note-offs and a release.
function commands.build_sampled_instrument(p)
  local t = get_track(p.track)
  local zones = p.zones or {}
  if #zones == 0 then fail("give at least one sample") end
  for _, z in ipairs(zones) do
    for _, f in ipairs(z.files or { z.path }) do
      if type(f) ~= "string" or not reaper.file_exists(f) then fail("can't find the sample " .. tostring(f)) end
    end
  end
  local function set(fx, name, value)
    local param = find_param(t, fx, name)
    reaper.TrackFX_SetParamNormalized(t, fx, param, solve_display_value(t, fx, param, value))
  end
  return with_undo("build sampled instrument on " .. track_name(t), function()
    local loaded, trimmed = {}, 0
    for _, z in ipairs(zones) do
      local fx = reaper.TrackFX_AddByName(t, "ReaSamplOmatic5000 (Cockos)", false, -1)
      if fx < 0 then fail("couldn't load ReaSamplOmatic5000") end
      -- Round robins: every take in one instance. RS5k picks among them by velocity (its
      -- "Round-robin mode" changed nothing in a 7.58 render), so they split the zone's velocities.
      for i, f in ipairs(z.files or { z.path }) do reaper.TrackFX_SetNamedConfigParm(t, fx, "FILE" .. (i - 1), f) end
      reaper.TrackFX_SetNamedConfigParm(t, fx, "DONE", "")
      reaper.TrackFX_SetNamedConfigParm(t, fx, "MODE", tostring(p.mode or RS5K_TRACKING_MODE))
      local lo, hi = int(z.lo), int(z.hi)
      reaper.TrackFX_SetParamNormalized(t, fx, find_param(t, fx, "Note range start"), lo / 127)
      reaper.TrackFX_SetParamNormalized(t, fx, find_param(t, fx, "Note range end"), hi / 127)
      -- One semitone per key with the root on its own key; the cents go in Pitch adjust.
      local root_key = math.floor(z.root + 0.5)
      set(fx, "Pitch for start note", lo - root_key)
      set(fx, "Pitch for end note", hi - root_key)
      set(fx, "Pitch adjust", root_key - z.root)
      set(fx, "Gain for minimum velocity", p.velocity_db or -18)
      if p.gain_db then set(fx, "Volume", p.gain_db) end  -- the instrument's level, measured from its files
      set(fx, "Obey note-offs", 1)
      set(fx, "Use note-off release override", 1)
      set(fx, "Release (note-off)", (p.release_s or 0.3) * 1000)
      set(fx, "Max voices", p.voices or 16)
      if z.files and #z.files > 1 then set(fx, "Round-robin mode", 1) end
      if z.lovel then
        set(fx, "Minimum velocity", z.lovel)
        set(fx, "Maximum velocity", z.hivel or 127)
      end
      if z.start_frac then  -- a slow onset trimmed: start later, with a short fade-in over the cut
        reaper.TrackFX_SetParamNormalized(t, fx, find_param(t, fx, "Sample start offset"), z.start_frac)
        set(fx, "Attack", z.attack_ms or 10)
        trimmed = trimmed + 1
      end
      if z.loop then  -- loop from the loop start to the sample end offset while the key is held
        set(fx, "Loop (requires note-offs)", 1)
        set(fx, "Loop start offset", z.loop.start_ms)
        set(fx, "Sample end offset", z.loop.end_frac)
        set(fx, "Crossfade loop length", 10)
      end
      if z.name then reaper.TrackFX_SetNamedConfigParm(t, fx, "renamed_name", z.name) end
      local _, mode = reaper.TrackFX_GetNamedConfigParm(t, fx, "MODE")
      loaded[#loaded + 1] = { fx = fx + 1, lo = lo, hi = hi, root = z.root, mode = mode, sample = z.path:match("[^\\/]+$") }
    end
    return { track = track_ref(t), zones = loaded, gain_db = p.gain_db, trimmed = trimmed }
  end)
end

-- Tests one plugin on a hidden temporary track after the end of the project:
-- an instrument plays the given notes, an effect processes the given audio file.
-- The track is rendered offline and deleted again, so the project is unchanged.
function commands.probe_plugin(p)
  if type(p.name) ~= "string" or p.name == "" then fail("probe_plugin needs a plugin name") end
  local name = resolve_plugin(p.name, p.kind == "instrument") or p.name
  local length = math.max(1, math.min(120, tonumber(p.length) or 10))
  local start_t = reaper.GetProjectLength(0) + 2
  local info, files = {}, nil
  with_undo("test plugin " .. p.name .. " (no change)", function()
    local count = reaper.CountTracks(0)
    reaper.InsertTrackAtIndex(count, false)
    local t = reaper.GetTrack(0, count)
    reaper.GetSetMediaTrackInfo_String(t, "P_NAME", "creaper plugin test", true)
    reaper.SetMediaTrackInfo_Value(t, "B_SHOWINTCP", 0)
    reaper.SetMediaTrackInfo_Value(t, "B_SHOWINMIXER", 0)
    local ok, err = pcall(function()
      local fx = reaper.TrackFX_AddByName(t, name, false, -1)
      if fx < 0 then fail("couldn't load '" .. p.name .. "'") end
      info.fx = fx_name(t, fx)
      local has_pdc, pdc = reaper.TrackFX_GetNamedConfigParm(t, fx, "pdc")
      info.reported_latency_samples = has_pdc and tonumber(pdc) or nil
      info.parameters = reaper.TrackFX_GetNumParams(t, fx)
      local _, ins, outs = reaper.TrackFX_GetIOSize(t, fx)
      info.inputs, info.outputs = ins, outs
      info.is_instrument = reaper.TrackFX_GetInstrument(t) == fx
      if p.kind == "instrument" then
        local item = reaper.CreateNewMIDIItemInProj(t, start_t, start_t + length, false)
        local take = reaper.GetActiveTake(item)
        for _, n in ipairs(p.notes or {}) do
          local s0 = reaper.MIDI_GetPPQPosFromProjTime(take, start_t + n.start)
          local s1 = reaper.MIDI_GetPPQPosFromProjTime(take, start_t + n.start + n.length)
          reaper.MIDI_InsertNote(take, false, false, s0, s1, int((n.channel or 1) - 1), int(n.pitch),
            int(n.velocity or 100), true)
        end
        reaper.MIDI_Sort(take)
      else
        if type(p.audio_file) ~= "string" or not reaper.file_exists(p.audio_file) then
          fail("the test signal file is missing")
        end
        local src = reaper.PCM_Source_CreateFromFile(p.audio_file)
        if not src then fail("couldn't read the test signal") end
        local item = reaper.AddMediaItemToTrack(t)
        local take = reaper.AddTakeToMediaItem(item)
        reaper.SetMediaItemTake_Source(take, src)
        local offset = math.max(0, tonumber(p.offset) or 0)
        reaper.SetMediaItemInfo_Value(item, "D_POSITION", start_t + offset)
        reaper.SetMediaItemInfo_Value(item, "D_LENGTH", math.max(0.1, length - offset))
        -- No fades: a default fade-in would erase the test signal's opening impulse.
        for _, k in ipairs({ "D_FADEINLEN", "D_FADEOUTLEN", "D_FADEINLEN_AUTO", "D_FADEOUTLEN_AUTO" }) do
          reaper.SetMediaItemInfo_Value(item, k, 0)
        end
      end
      files = render_range(t, false, start_t, start_t + length)
    end)
    reaper.DeleteTrack(t)
    if not ok then error(err, 0) end
  end)
  info.files = files
  info.sample_rate = project_sample_rate()
  return info
end

------------------------------------------------------------ automation

local SHAPES = { linear = 0, square = 1, smooth = 2, fast_start = 3, fast_end = 4, bezier = 5 }
local SHAPE_NAMES = { [0] = "linear", "square", "smooth", "fast_start", "fast_end", "bezier" }
-- REAPER stores pan envelopes inverted relative to the track's pan (see tests).
local PAN_ENV_SIGN = -1
local TRACK_ENVELOPES = {
  volume = { chunk = "<VOLENV2", name = "Volume", action = 40406 }, -- Track: Toggle track volume envelope visible
  pan = { chunk = "<PANENV2", name = "Pan", action = 40407 },       -- Track: Toggle track pan envelope visible
}

local function with_only_track_selected(t, fn)
  local selected = {}
  for i = 0, reaper.CountTracks(0) - 1 do
    local tr = reaper.GetTrack(0, i)
    selected[tr] = reaper.IsTrackSelected(tr)
  end
  reaper.SetOnlyTrackSelected(t)
  local ok, err = pcall(fn)
  for tr, was in pairs(selected) do reaper.SetTrackSelected(tr, was) end
  if not ok then error(err, 0) end
end

local function track_envelope(t, kind, create)
  local spec = TRACK_ENVELOPES[kind]
  local env = reaper.GetTrackEnvelopeByChunkName(t, spec.chunk) or reaper.GetTrackEnvelopeByName(t, spec.name)
  if not env and create then
    with_only_track_selected(t, function() reaper.Main_OnCommand(spec.action, 0) end)
    env = reaper.GetTrackEnvelopeByChunkName(t, spec.chunk) or reaper.GetTrackEnvelopeByName(t, spec.name)
  end
  return env
end

-- Envelopes only play back while active; show them too, so the user sees the change.
local function activate_envelope(env)
  local ok, chunk = reaper.GetEnvelopeStateChunk(env, "", false)
  if not ok then return end
  local changed = chunk:gsub("\nACT 0", "\nACT 1"):gsub("\nVIS 0", "\nVIS 1")
  if changed ~= chunk then reaper.SetEnvelopeStateChunk(env, changed, false) end
end

-- target: { kind = "volume" | "pan" | "fx", fx = ..., parameter = ... }
local function automation_target(t, target, create)
  local kind = target and target.kind
  if kind == "volume" or kind == "pan" then
    return track_envelope(t, kind, create), kind
  elseif kind == "fx" then
    local fx = get_fx(t, target.fx)
    local param = find_param(t, fx, target.parameter)
    -- The same guard as set_fx_parameter: by number, a preset-saving or controller
    -- "parameter" could otherwise be automated (and probed, which sets it).
    local _, param_name = reaper.TrackFX_GetParamName(t, fx, param, "")
    if create and is_midi_cc_helper(param_name) then
      fail("'" .. param_name .. "' isn't a sound control (it's preset/controller plumbing), so creaper won't automate it")
    end
    return reaper.GetFXEnvelope(t, fx, param, create), kind, fx, param
  end
  fail("the automation target must be volume, pan or an FX parameter")
end

local function point_time(pt)
  if pt.bar then return qn_to_time(bar_to_qn(pt.bar, pt.beat)) end
  if pt.qn then return qn_to_time(pt.qn) end
  if pt.seconds then return pt.seconds end
  fail("each automation point needs a bar (and optional beat), qn or seconds")
end

-- FX envelopes use the parameter's own range; for most plugins that's 0-1.
local function fx_range(t, fx, param)
  local _, minv, maxv = reaper.TrackFX_GetParam(t, fx, param)
  if not minv or not maxv or maxv <= minv then return 0, 1 end
  return minv, maxv
end

local function envelope_value(t, env, kind, fx, param, pt, cache)
  if kind == "volume" then
    local db = pt.db or pt.value
    if not db then fail("volume points need a db value") end
    local amp = db <= -150 and 0 or db_to_amp(db)
    return reaper.ScaleToEnvelopeMode(reaper.GetEnvelopeScalingMode(env), amp)
  elseif kind == "pan" then
    return math.max(-1, math.min(1, pt.pan or pt.value or 0)) * PAN_ENV_SIGN
  end
  local norm = pt.value
  if norm == nil then
    local key = pt.display_text and ("t:" .. pt.display_text) or ("v:" .. tostring(pt.display_value))
    norm = cache[key]
    if norm == nil then
      local original = reaper.TrackFX_GetParamNormalized(t, fx, param)
      if pt.display_text then
        norm = solve_display_text(t, fx, param, tostring(pt.display_text))
      elseif pt.display_value ~= nil then
        norm = solve_display_value(t, fx, param, pt.display_value)
      else
        fail("plugin automation points need value (0-1), display_value or display_text")
      end
      reaper.TrackFX_SetParamNormalized(t, fx, param, original)
      cache[key] = norm
    end
  end
  local minv, maxv = fx_range(t, fx, param)
  return minv + math.max(0, math.min(1, norm)) * (maxv - minv)
end

local function describe_point(t, env, kind, fx, param, time, value, shape)
  local pt = { position = time_to_pos(time), shape = SHAPE_NAMES[int(shape)] }
  if kind == "volume" then
    pt.db = amp_to_db(reaper.ScaleFromEnvelopeMode(reaper.GetEnvelopeScalingMode(env), value))
  elseif kind == "pan" then
    pt.pan = round(value * PAN_ENV_SIGN, 3)
  else
    local minv, maxv = fx_range(t, fx, param)
    local norm = (value - minv) / (maxv - minv)
    pt.value = round(norm, 4)
    local ok, display = reaper.TrackFX_FormatParamValueNormalized(t, fx, param, norm, "")
    if ok and display ~= "" then pt.display = display end
  end
  return pt
end

local function envelope_label(t, env)
  local _, name = reaper.GetEnvelopeName(env)
  return name
end

function commands.write_automation(p)
  local t = get_track(p.track)
  local default_shape = SHAPES[p.shape or "linear"]
  if not default_shape then fail("shape must be linear, smooth, square, fast_start, fast_end or bezier") end
  return with_undo("automate " .. track_name(t), function()
    local env, kind, fx, param = automation_target(t, p.target, true)
    if not env then fail("REAPER couldn't create that envelope") end
    local cache, points = {}, {}
    for _, pt in ipairs(p.points or {}) do
      local shape = pt.shape and SHAPES[pt.shape] or default_shape
      points[#points + 1] = { time = point_time(pt), value = envelope_value(t, env, kind, fx, param, pt, cache), shape = shape }
    end
    if #points == 0 then fail("give at least one automation point") end
    table.sort(points, function(a, b) return a.time < b.time end)
    local removed, between = 0, {}
    if p.replace ~= false then
      local from, to = points[1].time - 1e-6, points[#points].time + 1e-6
      -- Say what the range delete takes: a point between the new ones that isn't at one of
      -- their times was someone's earlier move (Fable lost two shell swells this way, unseen).
      for i = 0, reaper.CountEnvelopePoints(env) - 1 do
        local _, time = reaper.GetEnvelopePoint(env, i)
        if time >= from and time <= to then
          removed = removed + 1
          local at_new = false
          for _, pt in ipairs(points) do
            if math.abs(pt.time - time) < 0.001 then at_new = true; break end
          end
          if not at_new then between[#between + 1] = time end
        end
      end
      reaper.DeleteEnvelopePointRange(env, from, to)
    end
    for _, pt in ipairs(points) do reaper.InsertEnvelopePoint(env, pt.time, pt.value, pt.shape, 0, false, true) end
    reaper.Envelope_SortPoints(env)
    activate_envelope(env)
    return {
      envelope = envelope_label(t, env), track = track_ref(t), points_written = #points,
      total_points = reaper.CountEnvelopePoints(env), points_replaced = removed,
      earlier_points_removed = #between > 0 and {
        count = #between, from = time_to_pos(between[1]), to = time_to_pos(between[#between]) } or nil,
      from = describe_point(t, env, kind, fx, param, points[1].time, points[1].value, points[1].shape),
      to = describe_point(t, env, kind, fx, param, points[#points].time, points[#points].value, points[#points].shape),
    }
  end)
end

function commands.read_automation(p)
  local t = get_track(p.track)
  if not p.target then
    local list = {}
    for i = 0, reaper.CountTrackEnvelopes(t) - 1 do
      local env = reaper.GetTrackEnvelope(t, i)
      local count = reaper.CountEnvelopePoints(env)
      if count > 0 then list[#list + 1] = { envelope = envelope_label(t, env), points = count } end
    end
    return { track = track_ref(t), envelopes = list }
  end
  local env, kind, fx, param = automation_target(t, p.target, false)
  if not env then return { track = track_ref(t), points = {}, note = "there's no automation for that yet" } end
  local count, points = reaper.CountEnvelopePoints(env), {}
  for i = 0, math.min(count, p.limit or 500) - 1 do
    local _, time, value, shape = reaper.GetEnvelopePoint(env, i)
    points[#points + 1] = describe_point(t, env, kind, fx, param, time, value, shape)
  end
  return { envelope = envelope_label(t, env), track = track_ref(t), point_count = count, points = points }
end

function commands.clear_automation(p)
  local t = get_track(p.track)
  local env = automation_target(t, p.target, false)
  if not env then fail("there's no automation for that") end
  local start_qn, end_qn = resolve_qn(p, "start"), resolve_qn(p, "end")
  return with_undo("clear automation on " .. track_name(t), function()
    local from = start_qn and qn_to_time(start_qn) or -1
    local to = end_qn and qn_to_time(end_qn) or (reaper.GetProjectLength(0) + 3600)
    reaper.DeleteEnvelopePointRange(env, from - 1e-6, to + 1e-6)
    reaper.Envelope_SortPoints(env)
    return { envelope = envelope_label(t, env), remaining_points = reaper.CountEnvelopePoints(env) }
  end)
end

------------------------------------------------------------ clip editing

function commands.edit_item(p)
  local item = find_item(p.item_id)
  return with_undo("edit item", function()
    if p.track then
      local t = get_track(p.track)
      if t == reaper.GetMasterTrack(0) then fail("items can't go on the master track") end
      reaper.MoveMediaItemToTrack(item, t)
    end
    local take = reaper.GetActiveTake(item)
    local is_midi = take and reaper.TakeIsMIDI(take)
    local pos = reaper.GetMediaItemInfo_Value(item, "D_POSITION")

    if p.trim_start_seconds and p.trim_start_seconds ~= 0 then
      -- Shorten (or extend) from the left while the content stays where it is.
      local d = p.trim_start_seconds
      local len = reaper.GetMediaItemInfo_Value(item, "D_LENGTH")
      if d >= len then fail("that would trim away the whole item") end
      pos = pos + d
      reaper.SetMediaItemInfo_Value(item, "D_POSITION", pos)
      reaper.SetMediaItemInfo_Value(item, "D_LENGTH", len - d)
      if take then
        local rate = reaper.GetMediaItemTakeInfo_Value(take, "D_PLAYRATE")
        reaper.SetMediaItemTakeInfo_Value(take, "D_STARTOFFS",
          reaper.GetMediaItemTakeInfo_Value(take, "D_STARTOFFS") + d * rate)
      end
    end

    local start_qn = resolve_qn(p, "start")
    if start_qn then
      pos = qn_to_time(start_qn)
      reaper.SetMediaItemInfo_Value(item, "D_POSITION", pos)
    end

    local new_end
    local pos_qn = time_to_qn(pos)
    if p.length_bars then new_end = qn_to_time(pos_qn + p.length_bars * bar_length_qn_at(pos_qn))
    elseif p.length_qn then new_end = qn_to_time(pos_qn + p.length_qn)
    elseif p.length_seconds then new_end = pos + p.length_seconds end
    if new_end then
      if new_end <= pos then fail("the length must be positive") end
      if is_midi then
        reaper.MIDI_SetItemExtents(item, pos_qn, time_to_qn(new_end))
      else
        reaper.SetMediaItemInfo_Value(item, "D_LENGTH", new_end - pos)
      end
    end

    if p.fade_in_seconds then reaper.SetMediaItemInfo_Value(item, "D_FADEINLEN", math.max(0, p.fade_in_seconds)) end
    if p.fade_out_seconds then reaper.SetMediaItemInfo_Value(item, "D_FADEOUTLEN", math.max(0, p.fade_out_seconds)) end
    if p.volume_db then reaper.SetMediaItemInfo_Value(item, "D_VOL", db_to_amp(p.volume_db)) end
    if p.mute ~= nil then reaper.SetMediaItemInfo_Value(item, "B_MUTE", p.mute and 1 or 0) end
    if p.loop ~= nil then reaper.SetMediaItemInfo_Value(item, "B_LOOPSRC", p.loop and 1 or 0) end
    if p.color then
      local r, g, b = tostring(p.color):match("^#?(%x%x)(%x%x)(%x%x)$")
      if not r then fail("colors look like #RRGGBB") end
      reaper.SetMediaItemInfo_Value(item, "I_CUSTOMCOLOR",
        reaper.ColorToNative(tonumber(r, 16), tonumber(g, 16), tonumber(b, 16)) | 0x1000000)
    end
    if take then
      if p.name then reaper.GetSetMediaItemTakeInfo_String(take, "P_NAME", p.name, true) end
      if p.pitch_semitones then reaper.SetMediaItemTakeInfo_Value(take, "D_PITCH", p.pitch_semitones) end
      if p.playrate then
        if p.playrate <= 0 then fail("playrate must be positive") end
        reaper.SetMediaItemTakeInfo_Value(take, "D_PLAYRATE", p.playrate)
      end
      if p.preserve_pitch ~= nil then reaper.SetMediaItemTakeInfo_Value(take, "B_PPITCH", p.preserve_pitch and 1 or 0) end
    end
    reaper.UpdateItemInProject(item)
    local info = item_info(item)
    info.fade_in_seconds = round(reaper.GetMediaItemInfo_Value(item, "D_FADEINLEN"), 3)
    info.fade_out_seconds = round(reaper.GetMediaItemInfo_Value(item, "D_FADEOUTLEN"), 3)
    info.volume_db = amp_to_db(reaper.GetMediaItemInfo_Value(item, "D_VOL"))
    if take and not is_midi then
      info.pitch_semitones = round(reaper.GetMediaItemTakeInfo_Value(take, "D_PITCH"), 2)
      info.playrate = round(reaper.GetMediaItemTakeInfo_Value(take, "D_PLAYRATE"), 4)
    end
    return info
  end)
end

function commands.split_item(p)
  local item = find_item(p.item_id)
  local at_qn = resolve_qn(p, "at") or fail("give where to split (at_bar, at_beat)")
  local at = qn_to_time(at_qn)
  local pos = reaper.GetMediaItemInfo_Value(item, "D_POSITION")
  local len = reaper.GetMediaItemInfo_Value(item, "D_LENGTH")
  if at <= pos + 1e-6 or at >= pos + len - 1e-6 then
    local s, e = time_to_pos(pos), time_to_pos(pos + len)
    fail(string.format("that point isn't inside the item (it runs from bar %d beat %s to bar %d beat %s)",
      s.bar, s.beat, e.bar, e.beat))
  end
  return with_undo("split item", function()
    local right = reaper.SplitMediaItem(item, at)
    if not right then fail("REAPER couldn't split the item there") end
    return { left = item_info(item), right = item_info(right) }
  end)
end

function commands.duplicate_item(p)
  local item = find_item(p.item_id)
  local track = reaper.GetMediaItem_Track(item)
  local pos = reaper.GetMediaItemInfo_Value(item, "D_POSITION")
  local len = reaper.GetMediaItemInfo_Value(item, "D_LENGTH")
  local count = math.max(1, math.min(int(p.count or 1), 256))
  local _, chunk = reaper.GetItemStateChunk(item, "", false)
  -- Without their GUIDs, REAPER gives the copies new ones.
  chunk = chunk:gsub("\n%s*IGUID [^\n]*", ""):gsub("\n%s*GUID [^\n]*", "")
  local start_qn = resolve_qn(p, "start")
  return with_undo("duplicate item", function()
    local copies, next_qn = {}, start_qn or time_to_qn(pos + len)
    local item_qn = time_to_qn(pos + len) - time_to_qn(pos)
    for _ = 1, count do
      local copy = reaper.AddMediaItemToTrack(track)
      -- A MIDI source keeps its pool id in the chunk; copies sharing it are pooled
      -- ("ghost") copies, so editing one changed them all. Each gets its own.
      local own = chunk:gsub("POOLEDEVTS {[^}\n]*}", function() return "POOLEDEVTS " .. reaper.genGuid("") end)
      reaper.SetItemStateChunk(copy, own, false)
      reaper.SetMediaItemInfo_Value(copy, "D_POSITION", qn_to_time(next_qn))
      copies[#copies + 1] = item_info(copy)
      next_qn = next_qn + item_qn
    end
    reaper.UpdateArrange()
    return { copies = copies }
  end)
end

function commands.delete_item(p)
  local item = find_item(p.item_id)
  local info = item_info(item)
  with_undo("delete item", function() reaper.DeleteTrackMediaItem(reaper.GetMediaItem_Track(item), item) end)
  return { deleted = info }
end

local AUDIO_EXTENSIONS = { wav = true, aif = true, aiff = true, flac = true, mp3 = true, ogg = true,
                           opus = true, wv = true, m4a = true, mid = true, midi = true }

function commands.insert_audio_file(p)
  local path = tostring(p.path or "")
  local ext = (path:match("%.([%w]+)$") or ""):lower()
  if not AUDIO_EXTENSIONS[ext] then fail("that isn't an audio or MIDI file REAPER can import: " .. path) end
  if not reaper.file_exists(path) then fail("there's no file at " .. path) end
  local t = get_track(p.track)
  if t == reaper.GetMasterTrack(0) then fail("items can't go on the master track") end
  local start_qn = resolve_qn(p, "start", time_to_qn(reaper.GetCursorPosition()))
  return with_undo("insert " .. (path:match("[^\\/]+$") or path), function()
    local cursor = reaper.GetCursorPosition()
    local selected_items = {}
    for i = 0, reaper.CountSelectedMediaItems(0) - 1 do selected_items[#selected_items + 1] = reaper.GetSelectedMediaItem(0, i) end
    local inserted
    local new_items = {}
    with_only_track_selected(t, function()
      reaper.SelectAllMediaItems(0, false)
      reaper.SetEditCurPos(qn_to_time(start_qn), false, false)
      reaper.InsertMedia(path, 0) -- 0 = add to the selected track
      inserted = reaper.GetSelectedMediaItem(0, 0)
      for i = 0, reaper.CountSelectedMediaItems(0) - 1 do new_items[#new_items + 1] = reaper.GetSelectedMediaItem(0, i) end
    end)
    reaper.SelectAllMediaItems(0, false)
    for _, it in ipairs(selected_items) do reaper.SetMediaItemSelected(it, true) end
    reaper.SetEditCurPos(cursor, false, false)
    if not inserted then fail("REAPER couldn't import " .. path) end
    -- A MIDI file can carry SysEx, and on a track that plays a hardware synth REAPER would
    -- send it: a file from anywhere could then overwrite the synth's stored programs. The
    -- notes are kept and the SysEx is removed; if REAPER won't remove it, nothing is imported.
    local removed, left = 0, 0
    if ext == "mid" or ext == "midi" then
      for _, it in ipairs(new_items) do
        if hws.plays_hardware(reaper.GetMediaItem_Track(it)) then
          local r, l = hws.strip_sysex(it)
          removed, left = removed + r, left + l
        end
      end
    end
    if left > 0 then
      for _, it in ipairs(new_items) do reaper.DeleteTrackMediaItem(reaper.GetMediaItem_Track(it), it) end
      fail("not imported: " .. path .. " holds SysEx messages (they can overwrite a synth's memory), this track "
        .. "plays a hardware synth, and REAPER couldn't remove them. Import it on a track without a hardware "
        .. "MIDI output, or use a MIDI file without SysEx.")
    end
    local info = item_info(inserted)
    if removed > 0 then info.sysex_removed = removed end
    return info
  end)
end

------------------------------------------------------------ robot vocals

-- ReaVocode's inputs (measured): the voice (modulator) on channels 1/2, the carrier on 3/4.
local VOCODER_VOICE_CHAN, VOCODER_CARRIER_CHAN = 0, 2
-- A saw carrier has no noise, so the vocoder loses s, t, k and f. The voice track
-- itself plays only its top end (high-passed), under the vocoder, to put them back.
local AIR_HIGHPASS_HZ, AIR_DB = 4500, -6
local VOCAL_START_DB = -4 -- a saw carrier peaks around -1 dBFS at unity
-- Clips arrive already fitted to their notes (vowels stretched, consonants kept), so the
-- playrate only absorbs rounding; these limits guard against a clip that isn't.
local SPEECH_RATE_MIN, SPEECH_RATE_MAX = 0.5, 2.0

-- Builds a vocoded vocal under a melody item, as one undo step: a carrier track
-- that plays the melody's notes on a synth, a voice track with one spoken clip per
-- word (each stretched over its notes), and the vocal track where ReaVocode makes
-- the synth speak the words. Only the vocal track is heard.
function commands.build_robot_vocal(p)
  local source = find_item(p.melody_item)
  local source_take = midi_take(source)
  local carrier_name = p.carrier and (resolve_plugin(p.carrier, true) or p.carrier) or "ReaSynth"
  if type(p.clips) ~= "table" or #p.clips == 0 then fail("no words to place") end
  for _, c in ipairs(p.clips) do
    if not reaper.file_exists(tostring(c.path)) then fail("there's no file at " .. tostring(c.path)) end
  end
  local name = p.name or "Robot Vocal"
  return with_undo("robot vocal " .. name, function()
    local source_track = reaper.GetMediaItemTrack(source)
    local index = int(reaper.GetMediaTrackInfo_Value(source_track, "IP_TRACKNUMBER"))
    if reaper.GetMediaTrackInfo_Value(source_track, "I_FOLDERDEPTH") == 1 then index = index - 1 end
    local function add_track(track_name_, at)
      reaper.InsertTrackAtIndex(at, true)
      local t = reaper.GetTrack(0, at)
      reaper.GetSetMediaTrackInfo_String(t, "P_NAME", track_name_, true)
      return t
    end
    local vocal = add_track(name, index)
    local voice = add_track(name .. " Voice", index + 1)
    local carrier = add_track(name .. " Carrier", index + 2)

    -- The carrier plays the melody item's notes.
    local fx = reaper.TrackFX_AddByName(carrier, carrier_name, false, -1)
    if fx < 0 then fail("couldn't find an instrument named '" .. tostring(p.carrier) .. "'") end
    if not p.carrier then
      -- ReaSynth starts as a pure sine, which leaves the vocoder almost nothing to
      -- shape: a full saw gives every band something to work with.
      reaper.TrackFX_SetParamNormalized(carrier, fx, find_param(carrier, fx, "Saw mix"), 1)
    end
    local item_start = reaper.GetMediaItemInfo_Value(source, "D_POSITION")
    local item_end = item_start + reaper.GetMediaItemInfo_Value(source, "D_LENGTH")
    local copy = reaper.CreateNewMIDIItemInProj(carrier, item_start, item_end, false)
    local take = reaper.GetActiveTake(copy)
    local _, count = reaper.MIDI_CountEvts(source_take)
    for i = 0, count - 1 do
      local _, _, muted, s, e, chan, pitch, vel = reaper.MIDI_GetNote(source_take, i)
      if not muted then
        local s_qn = reaper.MIDI_GetProjQNFromPPQPos(source_take, s)
        local e_qn = reaper.MIDI_GetProjQNFromPPQPos(source_take, e)
        reaper.MIDI_InsertNote(take, false, false, reaper.MIDI_GetPPQPosFromProjQN(take, s_qn),
          reaper.MIDI_GetPPQPosFromProjQN(take, e_qn), chan, pitch, vel, true)
      end
    end
    reaper.MIDI_Sort(take)
    reaper.GetSetMediaItemTakeInfo_String(take, "P_NAME", name .. " melody", true)

    -- One clip per word, lasting as long as its notes.
    local placed, squeezed = 0, {}
    for _, c in ipairs(p.clips) do
      local start_t, end_t = qn_to_time(c.start_qn), qn_to_time(c.end_qn)
      local span = end_t - start_t
      local src = reaper.PCM_Source_CreateFromFile(c.path)
      local length = src and reaper.GetMediaSourceLength(src) or 0
      if span > 0 and length > 0 then
        local item = reaper.AddMediaItemToTrack(voice)
        local clip = reaper.AddTakeToMediaItem(item)
        reaper.SetMediaItemTake_Source(clip, src)
        local rate = math.max(SPEECH_RATE_MIN, math.min(SPEECH_RATE_MAX, length / span))
        if length / span > SPEECH_RATE_MAX then squeezed[#squeezed + 1] = c.word end
        reaper.SetMediaItemTakeInfo_Value(clip, "D_PLAYRATE", rate)
        reaper.SetMediaItemTakeInfo_Value(clip, "B_PPITCH", 1)
        if c.word then reaper.GetSetMediaItemTakeInfo_String(clip, "P_NAME", c.word, true) end
        reaper.SetMediaItemInfo_Value(item, "D_POSITION", start_t)
        reaper.SetMediaItemInfo_Value(item, "D_LENGTH", math.min(span, length / rate))
        reaper.SetMediaItemInfo_Value(item, "D_FADEINLEN", 0.005)
        reaper.SetMediaItemInfo_Value(item, "D_FADEOUTLEN", 0.02)
        placed = placed + 1
      end
    end
    reaper.Main_OnCommand(40047, 0) -- Peaks: build any missing peaks

    -- Voice and carrier feed the vocoder's two input pairs. The voice goes in full
    -- range (pre-FX, so its fader and filter don't change the vocoder); what the voice
    -- track itself plays is only its high-passed consonants.
    reaper.SetMediaTrackInfo_Value(vocal, "I_NCHAN", 4)
    reaper.SetMediaTrackInfo_Value(vocal, "C_MAINSEND_NCH", 2)
    reaper.SetMediaTrackInfo_Value(vocal, "D_VOL", db_to_amp(VOCAL_START_DB))
    for _, route in ipairs({ { voice, VOCODER_VOICE_CHAN, 1 }, { carrier, VOCODER_CARRIER_CHAN, 0 } }) do
      local from, chan, mode = route[1], route[2], route[3]
      local send = reaper.CreateTrackSend(from, vocal)
      reaper.SetTrackSendInfo_Value(from, 0, send, "I_SRCCHAN", 0)
      reaper.SetTrackSendInfo_Value(from, 0, send, "I_DSTCHAN", chan)
      reaper.SetTrackSendInfo_Value(from, 0, send, "I_SENDMODE", mode) -- 1 = pre-FX
    end
    reaper.SetMediaTrackInfo_Value(carrier, "B_MAINSEND", 0)
    local air = reaper.TrackFX_AddByName(voice, "ReaEQ", false, -1)
    if air >= 0 then
      for band = 0, 3 do reaper.TrackFX_SetNamedConfigParm(voice, air, "BANDENABLED" .. band, "0") end
      reaper.TrackFX_SetNamedConfigParm(voice, air, "BANDENABLED4", "1") -- band 5 is a high-pass, off by default
      local freq = find_param(voice, air, "Freq-High Pass 5")
      reaper.TrackFX_SetParamNormalized(voice, air, freq, solve_display_value(voice, air, freq, AIR_HIGHPASS_HZ))
      reaper.SetMediaTrackInfo_Value(voice, "D_VOL", db_to_amp(AIR_DB))
    else
      reaper.SetMediaTrackInfo_Value(voice, "B_MAINSEND", 0)
    end
    local vocoder = reaper.TrackFX_AddByName(vocal, "ReaVocode", false, -1)
    if vocoder < 0 then fail("REAPER's ReaVocode isn't available") end
    local bands = find_param(vocal, vocoder, "Band count")
    if bands and p.bands then
      reaper.TrackFX_SetParamNormalized(vocal, vocoder, bands, solve_display_value(vocal, vocoder, bands, p.bands))
    end
    local color = reaper.GetTrackColor(source_track)
    if color ~= 0 then for _, t in ipairs({ vocal, voice, carrier }) do reaper.SetTrackColor(t, color) end end
    local _, band_text = reaper.TrackFX_GetFormattedParamValue(vocal, vocoder, bands or 2, "")
    return { vocal = track_ref(vocal), voice = track_ref(voice), carrier = track_ref(carrier),
             consonants = air >= 0 and ("the voice track plays its consonants above " .. AIR_HIGHPASS_HZ
               .. " Hz at " .. AIR_DB .. " dB; raise its fader for crisper words") or nil,
             carrier_instrument = fx_name(carrier, fx), words_placed = placed, bands = band_text,
             squeezed = #squeezed > 0 and squeezed or nil }
  end)
end

------------------------------------------------------------ routing jobs

local function find_send(src, dest)
  local guid = reaper.GetTrackGUID(dest)
  for i = 0, reaper.GetTrackNumSends(src, 0) - 1 do
    local other = reaper.GetTrackSendInfo_Value(src, 0, i, "P_DESTTRACK")
    if other and reaper.GetTrackGUID(other) == guid then return i end
  end
end

-- Sends `source` to channels 3/4 of `target`, where a compressor listens to it.
function commands.setup_sidechain(p)
  local src, dest = get_track(p.source), get_track(p.target)
  if src == dest then fail("a track can't sidechain itself") end
  local compressor = p.compressor and (resolve_plugin(p.compressor) or p.compressor)
  return with_undo("sidechain " .. track_name(src) .. " -> " .. track_name(dest), function()
    -- Instruments leak a trigger arriving on channels 3/4 into their output (tested:
    -- ReaSynth and Arturia synths), so the target would play the kick. Duck an
    -- instrument track on a bus after it instead; its own effects stay where they are.
    local ducking_bus
    if reaper.TrackFX_GetInstrument(dest) >= 0 and not p.fx then
      local bus_name = track_name(dest) .. " Duck"
      for i = 0, reaper.GetTrackNumSends(dest, 0) - 1 do
        local other = reaper.GetTrackSendInfo_Value(dest, 0, i, "P_DESTTRACK")
        if other and track_name(other) == bus_name then ducking_bus = other break end
      end
      if not ducking_bus then
        local number = int(reaper.GetMediaTrackInfo_Value(dest, "IP_TRACKNUMBER"))
        -- After the track; before it if it's a folder (a child would feed back into it).
        local index = reaper.GetMediaTrackInfo_Value(dest, "I_FOLDERDEPTH") == 1 and number - 1 or number
        reaper.InsertTrackAtIndex(index, true)
        ducking_bus = reaper.GetTrack(0, index)
        reaper.GetSetMediaTrackInfo_String(ducking_bus, "P_NAME", bus_name, true)
        local color = reaper.GetTrackColor(dest)
        if color ~= 0 then reaper.SetTrackColor(ducking_bus, color) end
        reaper.CreateTrackSend(dest, ducking_bus) -- post-fader
        reaper.SetMediaTrackInfo_Value(dest, "B_MAINSEND", 0)
      end
      dest = ducking_bus
    end
    local fx, added
    if p.fx then
      fx = get_fx(dest, p.fx)
    else
      if not compressor then
        for i = 0, reaper.TrackFX_GetCount(dest) - 1 do
          if fx_name(dest, i):find("ReaComp", 1, true) then fx = i break end
        end
      end
      if not fx then
        fx = reaper.TrackFX_AddByName(dest, compressor or "ReaComp", false, -1)
        if fx < 0 then fail("couldn't find a compressor named '" .. tostring(compressor) .. "'") end
        added = true
      end
    end
    if reaper.GetMediaTrackInfo_Value(dest, "I_NCHAN") < 4 then reaper.SetMediaTrackInfo_Value(dest, "I_NCHAN", 4) end
    -- Only channels 1/2 go on to the parent/master: the trigger on 3/4 must never be heard.
    reaper.SetMediaTrackInfo_Value(dest, "C_MAINSEND_NCH", 2)
    local send = find_send(src, dest) or reaper.CreateTrackSend(src, dest)
    reaper.SetTrackSendInfo_Value(src, 0, send, "I_SRCCHAN", 0)
    reaper.SetTrackSendInfo_Value(src, 0, send, "I_DSTCHAN", 2)  -- into channels 3/4
    reaper.SetTrackSendInfo_Value(src, 0, send, "I_SENDMODE", 3) -- post-FX, before the source's fader
    reaper.SetTrackSendInfo_Value(src, 0, send, "D_VOL", 1)

    -- Feed the compressor's sidechain inputs (pins 3/4) from channels 3/4.
    local _, inputs = reaper.TrackFX_GetIOSize(dest, fx)
    if inputs and inputs >= 4 then
      reaper.TrackFX_SetPinMappings(dest, fx, 0, 2, 4, 0)
      reaper.TrackFX_SetPinMappings(dest, fx, 0, 3, 8, 0)
    end

    local name = fx_name(dest, fx)
    local switched = {}
    if name:find("ReaComp", 1, true) then
      -- ReaComp's detector input channel ("SignIn"): 2 = channels 3/4.
      local param = find_param(dest, fx, "SignIn")
      local value = solve_display_value(dest, fx, param, 2)
      reaper.TrackFX_SetParamNormalized(dest, fx, param, value)
      switched[#switched + 1] = "detector input: channels 3/4"
      if added then
        for _, change in ipairs({
          { parameter = "Ratio", display_value = 4 },
          { parameter = "Attack", display_value = 1 },
          { parameter = "Release", display_value = 120 },
        }) do pcall(apply_param_change, dest, fx, change) end
      end
    else
      -- Third-party compressors have their own sidechain switch. Leave alone the
      -- controls that monitor or filter the sidechain ("Sidechain Listen" would
      -- replace the output with the trigger signal).
      for i = 0, reaper.TrackFX_GetNumParams(dest, fx) - 1 do
        local _, pname = reaper.TrackFX_GetParamName(dest, fx, i, "")
        local lower = pname:lower()
        local is_monitor = lower:find("listen") or lower:find("monitor") or lower:find("solo")
          or lower:find("audition") or lower:find("preview") or lower:find("eq") or lower:find("filter")
          or lower:find("gain") or lower:find("time") or lower:find("detection")
        if not is_monitor and (lower:find("sidechain") or lower:find("side chain") or lower:find("sc source")
            or lower:find("external") or lower:find("key input")) then
          for _, wanted in ipairs({ "External", "Ext", "On", "Sidechain" }) do
            local ok = pcall(function()
              reaper.TrackFX_SetParamNormalized(dest, fx, i, solve_display_text(dest, fx, i, wanted))
            end)
            if ok then switched[#switched + 1] = pname .. ": " .. wanted break end
          end
        end
      end
    end
    return {
      source = track_ref(src), target = track_ref(dest), compressor = name, fx_index = fx + 1,
      added_compressor = added or nil, is_reacomp = name:find("ReaComp", 1, true) ~= nil,
      ducking_bus = ducking_bus and track_ref(ducking_bus) or nil,
      switched = switched,
      note = #switched == 0 and "turn on the compressor's sidechain / external input in its window" or nil,
    }
  end)
end

-- A bus track the given tracks send to (post-fader). By default they stop
-- sending to the master directly; keep_main_send keeps both (parallel processing).
function commands.create_bus(p)
  local sources = {}
  for _, ref in ipairs(p.tracks or {}) do
    local t = get_track(ref)
    if t == reaper.GetMasterTrack(0) then fail("the master track can't feed a bus") end
    sources[#sources + 1] = t
  end
  if #sources == 0 then fail("give the tracks that should feed the bus") end
  local plugins = {}
  for _, name in ipairs(p.fx or {}) do plugins[#plugins + 1] = resolve_plugin(name, false) or name end
  return with_undo("create bus " .. p.name, function()
    local last = 0
    for _, t in ipairs(sources) do last = math.max(last, index_after(t)) end
    reaper.InsertTrackAtIndex(last, true)
    local bus = reaper.GetTrack(0, last)
    reaper.GetSetMediaTrackInfo_String(bus, "P_NAME", p.name, true)
    if p.color then set_color(bus, p.color) end
    for _, t in ipairs(sources) do
      local send = find_send(t, bus) or reaper.CreateTrackSend(t, bus)
      reaper.SetTrackSendInfo_Value(t, 0, send, "I_SENDMODE", p.pre_fader and 3 or 0)
      if not p.keep_main_send then reaper.SetMediaTrackInfo_Value(t, "B_MAINSEND", 0) end
    end
    local added = {}
    for _, name in ipairs(plugins) do
      local fx = reaper.TrackFX_AddByName(bus, name, false, -1)
      if fx >= 0 then added[#added + 1] = { index = fx + 1, name = fx_name(bus, fx) } end
    end
    local refs = {}
    for _, t in ipairs(sources) do refs[#refs + 1] = track_ref(t) end
    return { bus = track_summary(bus), sources = refs, fx = added }
  end)
end

---------------------------------------------------------------- the loop

local function handle(raw)
  local ok, req = pcall(json.decode, raw)
  if not ok or type(req) ~= "table" then
    return { ok = false, error = "bad request: " .. tostring(req) }
  end
  local fn = commands[req.cmd]
  if not fn then
    return { id = req.id, ok = false,
             error = "this bridge (v" .. BRIDGE_VERSION .. ") doesn't know '" .. tostring(req.cmd) .. "'; update creaper_bridge.lua" }
  end
  undo_groups.tag = { turn = type(req.turn) == "string" and req.turn or nil,
                      job = type(req.job) == "string" and req.job or nil }
  local ok2, result = xpcall(fn, function(e)
    if type(e) == "table" then return e end
    return { message = tostring(e), traceback = debug.traceback("", 2) }
  end, req.params or {})
  undo_groups.tag = nil
  if ok2 then return { id = req.id, ok = true, result = result } end
  return { id = req.id, ok = false, error = result.message, traceback = result.traceback }
end

reaper.RecursiveCreateDirectory(BRIDGE_DIR, 0)
local CLAIMED_PATH = REQUEST_PATH .. "." .. INSTANCE

function commands.project_state()
  return render_state()
end

-- Replaces a file atomically (write a temp file, rename it over). On Windows
-- the rename fails while another program has the file open for a moment (the
-- server reads the heartbeat often), so retry, then fall back to writing in
-- place. Returns false instead of raising: a missed write must never stop the bridge.
local function write_file(path, text)
  local tmp = path .. "." .. INSTANCE .. ".tmp"
  local f = io.open(tmp, "wb")
  if not f then return false end
  f:write(text)
  f:close()
  for _ = 1, 5 do
    os.remove(path)
    if os.rename(tmp, path) then return true end
  end
  os.remove(tmp)
  local direct = io.open(path, "wb")
  if not direct then return false end
  direct:write(text)
  direct:close()
  return true
end
local last_heartbeat = 0

-- Only one bridge may answer requests. The newest one to start takes over, so
-- running an updated copy replaces the old one without restarting REAPER; the
-- old one notices it no longer owns the bridge and exits.
local function owns_bridge() return reaper.GetExtState("creaper", "owner") == INSTANCE end
local previous_beat = tonumber(reaper.GetExtState("creaper", "heartbeat"))
-- A bridge inside a long render beats no heartbeat until it's done, but says how long
-- it expects to be busy: it's still alive, so take over without wiping the requests
-- other clients have queued for it.
local previous_busy_until = tonumber(reaper.GetExtState("creaper", "busy_until"))
local taking_over = (previous_beat and reaper.time_precise() - previous_beat < 2)
  or (previous_busy_until and previous_busy_until > os.time()) or false
reaper.SetExtState("creaper", "owner", INSTANCE, false)
-- Give a bridge that's still running time to see the handover before we claim requests.
local claim_after = reaper.time_precise() + (taking_over and 0.5 or 0)
reaper.RecursiveCreateDirectory(REQUESTS_DIR, 0)
reaper.RecursiveCreateDirectory(RESPONSES_DIR, 0)
if not taking_over then
  -- Leftovers from a previous session: requests nobody is waiting for any more,
  -- answers nobody collected.
  os.remove(REQUEST_PATH)
  os.remove(RESPONSE_PATH)
  for _, dir in ipairs({ REQUESTS_DIR, RESPONSES_DIR }) do
    reaper.EnumerateFiles(dir, -1)
    local names, i = {}, 0
    while true do
      local name = reaper.EnumerateFiles(dir, i)
      if not name then break end
      names[#names + 1] = name
      i = i + 1
    end
    for _, name in ipairs(names) do os.remove(join(dir, name)) end
  end
end

local _, _, section_id, command_id = reaper.get_action_context()
if command_id and command_id > 0 then
  reaper.SetToggleCommandState(section_id, command_id, 1)
  reaper.RefreshToolbar2(section_id, command_id)
end

-- Put the chat panel in the action list, so it can go on a toolbar or a shortcut.
if reaper.file_exists(SCRIPT_DIR .. "creaper_chat.lua") then
  reaper.AddRemoveReaScript(true, 0, SCRIPT_DIR .. "creaper_chat.lua", true)
end

-- nil if the file is locked for a moment (e.g. a virus scanner checking it).
local function read_claimed(path)
  local f = io.open(path, "rb")
  if not f then return nil end
  local raw = f:read("a")
  f:close()
  os.remove(path)
  return raw
end

-- Answers that couldn't be written yet (another program holding the folder's
-- files for a moment); retried every tick for up to a minute.
local unsent = {}

local function answer(raw, response_path, id)
  local response = handle(raw)
  if busy then busy, beat_now = nil, true end -- the long job is over (or failed)
  response.id = response.id or id
  local ok, encoded = pcall(json.encode, response)
  if not ok then
    encoded = json.encode({ id = response.id, ok = false, error = "couldn't encode the result: " .. tostring(encoded) })
  end
  if not write_file(response_path, encoded) then
    unsent[#unsent + 1] = { path = response_path, text = encoded, since = reaper.time_precise() }
  end
end

local function retry_unsent()
  for i = #unsent, 1, -1 do
    local u = unsent[i]
    if write_file(u.path, u.text) then
      table.remove(unsent, i)
    elseif reaper.time_precise() - u.since > 60 then
      table.remove(unsent, i)
      reaper.ShowConsoleMsg("creaper: gave up writing a response to " .. u.path .. "\n")
    end
  end
end

-- While recording, the heartbeat says whether stopping will bring up REAPER's
-- save/delete prompt: if the heartbeat then goes quiet, clients know REAPER is
-- waiting for the user rather than gone, and wait too.
local function write_heartbeat(now)
  last_heartbeat = now
  reaper.SetExtState("creaper", "busy_until", busy and tostring(busy.until_time) or "", false)
  local recording = reaper.GetPlayState() & 4 ~= 0
  write_file(HEARTBEAT_PATH, json.encode({
    bridge_version = BRIDGE_VERSION, protocol = PROTOCOL, time = os.time(),
    reaper_version = reaper.GetAppVersion(),
    recording = recording or nil, stop_prompt = recording and stop_prompt_on() or nil,
    busy = busy and busy.what or nil, busy_until = busy and busy.until_time or nil,
  }))
end
announce = function() write_heartbeat(reaper.time_precise()) end

local function step()
  local now = reaper.time_precise()
  reaper.SetExtState("creaper", "heartbeat", tostring(now), false)
  if beat_now or now - last_heartbeat >= 1 then
    beat_now = nil
    write_heartbeat(now)
  end

  if stop_at then
    if reaper.GetPlayState() & 1 == 0 then
      stop_at = nil
    elseif reaper.GetPlayPosition() >= stop_at then
      stop_at = nil
      write_heartbeat(now) -- fresh, in case stopping opens the prompt and blocks us
      reaper.OnStopButton()
    end
  end
  if restore_loop and not stop_at and reaper.GetPlayState() & 1 == 0
      and reaper.time_precise() - restore_loop.since > 0.5 then
    reaper.GetSet_LoopTimeRange(true, true, restore_loop.start, restore_loop.stop, false)
    reaper.GetSetRepeat(restore_loop.rep)
    restore_loop = nil
  end
  if device_closed_at and (audio_is_running() or now - device_closed_at > DEVICE_IDLE_S) then
    ensure_audio() -- the renders have stopped (or REAPER opened the device itself): the user's sound is back
  end
  hws.take_watch() -- a hardware recording nobody came back to finish
  if hws.touched and now - hws.touched > hws.SESSION_IDLE_S and reaper.GetPlayState() & 4 == 0 then
    hws.session_end() -- no hardware work for a while: the user's recording settings are theirs again
  end

  if now < claim_after then return end
  retry_unsent()

  -- Protocol 2: every request has its own file, so clients never overwrite each
  -- other. Renaming claims a request atomically.
  reaper.EnumerateFiles(REQUESTS_DIR, -1) -- refresh REAPER's cached listing
  local pending, i = {}, 0
  while #pending < 20 do
    local name = reaper.EnumerateFiles(REQUESTS_DIR, i)
    if not name then break end
    local id = name:match("^([%w_%-]+)%.json$")
    if id then pending[#pending + 1] = id end
    i = i + 1
  end
  for _, id in ipairs(pending) do
    local request = join(REQUESTS_DIR, id .. ".json")
    local claimed = join(REQUESTS_DIR, id .. "." .. INSTANCE .. ".claimed")
    if os.rename(request, claimed) then
      local raw = read_claimed(claimed)
      if raw then
        answer(raw, join(RESPONSES_DIR, id .. ".json"), id)
      else
        os.rename(claimed, request) -- couldn't read it yet: put it back for the next tick
      end
    end
  end

  -- Protocol 1 (creaper 0.1-0.4 servers): a single shared request file.
  if os.rename(REQUEST_PATH, CLAIMED_PATH) then
    local raw = read_claimed(CLAIMED_PATH)
    if raw then answer(raw, RESPONSE_PATH) else os.rename(CLAIMED_PATH, REQUEST_PATH) end
  end
end

local last_error
local function tick()
  if not owns_bridge() then return end -- a newer bridge took over; let this script end
  -- Whatever goes wrong in one tick, keep the bridge running; report each new error once.
  local ok, err = xpcall(step, debug.traceback)
  if not ok and err ~= last_error then
    last_error = err
    reaper.ShowConsoleMsg("creaper bridge error (still running): " .. tostring(err) .. "\n")
  end
  reaper.defer(tick)
end

reaper.atexit(function()
  if owns_bridge() then
    hws.session_end() -- settings turned off for hardware work go back with the bridge
    os.remove(HEARTBEAT_PATH)
    reaper.DeleteExtState("creaper", "heartbeat", false)
    reaper.DeleteExtState("creaper", "owner", false)
  end
  if command_id and command_id > 0 then
    reaper.SetToggleCommandState(section_id, command_id, 0)
    reaper.RefreshToolbar2(section_id, command_id)
  end
end)

-- A bridge that stopped without its atexit (a crash, REAPER killed) may have left the
-- hardware-session settings off: the originals are on record, so they go back now. A
-- session still under way starts again with the next hardware tool.
hws.session_end()

-- For the tests only (tests/lua_harness.py): they load this script into a plain Lua
-- runtime with a fake `reaper` table and set this global first, and get the bridge's
-- parts back in place of a running loop. A script in REAPER has its own globals and
-- nothing sets this one, so there the loop always starts.
if CREAPER_BRIDGE_TEST then
  CREAPER_BRIDGE_TEST = { commands = commands, hws = hws, handle = handle, step = step, json = json,
                          audio_is_running = audio_is_running, time_to_pos = time_to_pos }
  return
end

tick()
