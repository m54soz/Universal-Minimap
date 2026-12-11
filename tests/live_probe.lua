-- TEST ONLY. Stage as lua/ge/extensions/universalMinimapProbe.lua in an isolated
-- user folder with universal-minimap-test-profile.marker. Never ship in the mod.
local M = {}
local enabled, elapsed, heartbeatAt, writeAt, commandAt = false, 0, 0, 0, 0
local base, output, originalTrigger, wrappedTrigger
local client = "universal_minimap_live_probe"
local pending, lastCommand = nil, nil
local status = {protocol = 1, maps = {}, mapEvents = 0, frameEvents = 0, errors = {}}

local function save()
  if not enabled then return end
  status.elapsed = elapsed
  status.updatedAt = os.date("!%Y-%m-%dT%H:%M:%SZ")
  jsonWriteFile(output .. "status.json", status, true)
end

local function record(name, payload)
  if type(payload) ~= "table" then return end
  if name == "UMinimapMap" then
    status.mapEvents = status.mapEvents + 1
    status.latestMapHeader = {level = payload.level, revision = payload.revision,
      part = payload.part, parts = payload.parts, source = payload.source, roadCount = payload.roadCount}
    if not pending or pending.revision ~= payload.revision then
      pending = {level = payload.level, revision = payload.revision, parts = payload.parts or 1,
        chunks = {}, source = payload.source, label = payload.label}
    end
    pending.chunks[payload.part or 1] = payload.roads or {}
    local complete = true
    for i = 1, pending.parts do if not pending.chunks[i] then complete = false end end
    if complete then
      local roads = {}
      for i = 1, pending.parts do
        for _, road in ipairs(pending.chunks[i]) do roads[#roads + 1] = road end
      end
      local graph = {level = pending.level, revision = pending.revision, source = pending.source,
        label = pending.label, roads = roads, part = 1, parts = 1}
      local key = (pending.level ~= "" and pending.level or "menu"):gsub("[^%w_-]", "_")
      jsonWriteFile(output .. "map-" .. key .. ".json", graph, false)
      status.maps[pending.level ~= "" and pending.level or "menu"] = {
        level = pending.level, revision = pending.revision, source = pending.source,
        roads = #roads, parts = pending.parts, completedAt = elapsed,
        encodedEmptyRoads = #roads == 0 and jsonEncode(payload.roads) or nil
      }
    end
  elseif name == "UMinimapFrame" then
    status.frameEvents = status.frameEvents + 1
    status.lastFrame = payload
    status.lastFrameAt = elapsed
    if payload.player then
      status.lastPlayerFrame = payload
      local key = (payload.level ~= "" and payload.level or "menu"):gsub("[^%w_-]", "_")
      status.playerLevels = status.playerLevels or {}
      status.playerLevels[key] = {at = elapsed, player = payload.player}
    end
  end
end

local function stop()
  if not enabled then return end
  status.stopped = true
  save()
  if extensions.universalMinimap then extensions.universalMinimap.unsubscribe(client) end
  if guihooks.trigger == wrappedTrigger then guihooks.trigger = originalTrigger end
  enabled = false
end

local function readCommand()
  local command = jsonReadFile(base .. "universal-minimap-probe-command.json")
  if type(command) ~= "table" or type(command.id) ~= "string" or command.id == lastCommand then return end
  lastCommand = command.id
  status.lastCommand = {id = command.id, action = command.action, at = elapsed}
  if command.action == "loadLevel" then
    local allowed = {smallgrid = true, gridmap_v2 = true, west_coast_usa = true}
    if not allowed[command.level] then status.lastCommand.error = "Level is not in test allowlist"; return end
    status.lastCommand.level = command.level
    save()
    extensions.load("core_loadMapCmd")
    core_loadMapCmd.set({level = "levels/" .. command.level .. "/info.json"}, true)
  elseif command.action == "requestMap" then
    extensions.universalMinimap.requestMap(client)
  elseif command.action == "capture" then
    save()
  elseif command.action == "stop" then
    stop()
  else status.lastCommand.error = "Unsupported test command" end
end

function M.onExtensionLoaded()
  base = FS:getUserPath():gsub("\\", "/"):gsub("/*$", "/")
  local marker = io.open(base .. "universal-minimap-test-profile.marker", "r")
  if not marker then
    log("E", "universalMinimapProbe", "Refusing probe outside marked isolated test user folder: " .. base)
    return false
  end
  local contents = marker:read("*a")
  marker:close()
  if not contents:find("universal-minimap-live-test", 1, true) then
    log("E", "universalMinimapProbe", "Test marker contents do not match; probe disabled")
    return false
  end
  output = base .. "universal-minimap-evidence/"
  FS:directoryCreate(output)
  status.userPath = base
  status.emptyTableEncoding = jsonEncode({})
  status.startedAt = os.date("!%Y-%m-%dT%H:%M:%SZ")
  originalTrigger = guihooks.trigger
  wrappedTrigger = function(name, ...)
    if enabled and (name == "UMinimapMap" or name == "UMinimapFrame") then
      local ok, err = pcall(record, name, select(1, ...))
      if not ok then status.errors[#status.errors + 1] = tostring(err) end
    end
    return originalTrigger(name, ...)
  end
  guihooks.trigger = wrappedTrigger
  enabled = true
  setExtensionUnloadMode(M, "manual")
  extensions.load("universalMinimap")
  extensions.universalMinimap.subscribe(client)
  save()
end

function M.onUpdate(dtReal)
  if not enabled then return end
  elapsed = elapsed + math.max(0, tonumber(dtReal) or 0)
  if elapsed >= heartbeatAt then
    heartbeatAt = elapsed + 5
    if not extensions.universalMinimap then extensions.load("universalMinimap") end
    extensions.universalMinimap.subscribe(client)
  end
  if elapsed >= commandAt then
    commandAt = elapsed + 0.5
    if FS:fileExists(base .. "universal-minimap-probe-command.json") then
      local ok, err = pcall(readCommand)
      if not ok then status.errors[#status.errors + 1] = tostring(err) end
    end
  end
  if elapsed >= writeAt then writeAt = elapsed + 1; save() end
end

function M.onExtensionUnloaded() stop() end
return M
