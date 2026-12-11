-- Universal Minimap detail extraction. Read-only; no hooks or global state.
-- Authored tile alignment matches ui/uiNavi.lua and navigator-class.js.
-- TerrainBlock:getHeight accepts world XY and returns world elevation.
local M = {}
local MAX_GRID_SIDE = 129
local MAX_STEP_WORK = 512
local MAX_TERRAINS = 32
local MAX_TILES = 128
local MAX_POIS = 128

local function finite(value)
  return type(value) == "number" and value == value and value > -math.huge and value < math.huge
end

local function call(fn, ...)
  if type(fn) ~= "function" then return nil end
  local ok, result = pcall(fn, ...)
  if ok then return result end
end

local function point(value)
  local ok, valid = pcall(function() return value and finite(value.x) and finite(value.y) end)
  return ok and valid
end

local function field(value, key)
  local ok, result = pcall(function() return value[key] end)
  if ok then return result end
end

local function readableImage(file, level)
  if file == nil then return nil end
  file = tostring(file):gsub("\\", "/"):gsub("/+", "/")
  if file:find(":", 1, true) or file:find("?", 1, true) or file:find("#", 1, true) or file:find("%c") then return nil end
  for part in file:gmatch("[^/]+") do if part == ".." then return nil end end
  file = file:gsub("^/", "")
  if not file:lower():match("%.png$") and not file:lower():match("%.jpe?g$") then return nil end
  if not file:lower():match("^levels/") then
    if type(level) ~= "string" or not level:match("^[%w_%-]+$") then return nil end
    file = "levels/" .. level .. "/" .. file
  end
  file = "/" .. file
  if not FS or not call(FS.fileExists, FS, file) then return nil end
  return file
end

local function tile(file, xMin, yMax, width, height, level)
  file = readableImage(file, level)
  if not file or not finite(xMin) or not finite(yMax) or not finite(width) or not finite(height) or width <= 0 or height <= 0 then return nil end
  local xMax, yMin = xMin + width, yMax - height
  if not finite(xMax) or not finite(yMin) then return nil end
  return {file = file, xMin = xMin, yMin = yMin, xMax = xMax, yMax = yMax}
end

local function levelData(level)
  local info = core_levels and call(core_levels.getLevelByName, level) or nil
  if type(info) == "table" then return info end
end

local function authoredTiles(info, level)
  local result = {}
  if not info or type(info.minimap) ~= "table" then return result end
  -- Preserve author order for overlapping tiles, never sort these by filename.
  for _, item in ipairs(info.minimap) do
    if type(item) == "table" and type(item.offset) == "table" and type(item.size) == "table" then
      local entry = tile(item.file, item.offset[1], item.offset[2], item.size[1], item.size[2], level)
      if entry then result[#result + 1] = entry end
      if #result >= MAX_TILES then break end
    end
  end
  return result
end

local function terrainObjects()
  local result = {}
  if not scenetree then return result end
  local names = call(scenetree.findClassObjects, "TerrainBlock") or {}
  if type(names) ~= "table" then return result end
  local ordered = {}
  for _, name in ipairs(names) do ordered[#ordered + 1] = name end
  table.sort(ordered, function(a, b) return tostring(a) < tostring(b) end)
  for _, name in ipairs(ordered) do
    local object = call(scenetree.findObject, name)
    if object then
      local bounds = call(field(object, "getWorldBox"), object)
      local low, high = bounds and field(bounds, "minExtents"), bounds and field(bounds, "maxExtents")
      local position = call(field(object, "getPosition"), object)
      local size = call(field(object, "getWorldBlockSize"), object)
      if not point(low) or not point(high) or high.x <= low.x or high.y <= low.y then
        if point(position) and finite(size) and size > 0 then
          low, high = {x = position.x, y = position.y}, {x = position.x + size, y = position.y + size}
        else low, high = nil, nil end
      end
      if low and high then
        result[#result + 1] = {object = object, xMin = low.x, yMin = low.y, xMax = high.x, yMax = high.y,
          position = position, size = size}
      end
      if #result >= MAX_TERRAINS then break end
    end
  end
  return result
end

local function terrainTiles(terrains, level)
  local result = {}
  for _, terrain in ipairs(terrains) do
    -- Match BeamNG's TerrainBlock minimap fallback exactly, not its height box.
    if point(terrain.position) and finite(terrain.size) and terrain.size > 0 then
      local entry = tile(field(terrain.object, "minimapImage"), terrain.position.x, terrain.position.y + terrain.size,
        terrain.size, terrain.size, level)
      if entry then result[#result + 1] = entry end
    end
  end
  return result
end

local function spawnPoints(info)
  local result, seen = {}, {}
  if not info or type(info.spawnPoints) ~= "table" or not scenetree then return result end
  local career = career_career and call(career_career.isActive) == true
  for _, spawn in ipairs(info.spawnPoints) do
    local name = type(spawn) == "table" and spawn.objectname
    local discovered = not career or (career_modules_spawnPoints and call(career_modules_spawnPoints.isSpawnPointDiscovered, info.levelName, name) == true)
    if type(name) == "string" and name ~= "" and not seen[name] and discovered then
      local object = call(scenetree.findObject, name)
      local position = object and call(field(object, "getPosition"), object)
      if point(position) then
        local fallback = type(spawn.name) == "string" and spawn.name or name:gsub("_", " ")
        local label = type(spawn.translationId) == "string" and call(_tr, spawn.translationId, fallback) or fallback
        if type(label) ~= "string" or label == "" then label = fallback end
        result[#result + 1] = {x = position.x, y = position.y, z = finite(position.z) and position.z or 0,
          label = label:sub(1, 160), kind = "spawn"}
        seen[name] = true
      end
      if #result >= MAX_POIS then break end
    end
  end
  return result
end

local function waterLevel()
  if not scenetree then return nil end
  local names = call(scenetree.findClassObjects, "WaterPlane") or {}
  if type(names) ~= "table" or #names ~= 1 then return nil end
  local object = call(scenetree.findObject, names[1])
  if not object or field(object, "hidden") == true then return nil end
  local position = call(field(object, "getPosition"), object)
  if point(position) and finite(position.z) then return position.z end
end

local Sampler = {}
Sampler.__index = Sampler

function Sampler:step(requestedBudget)
  if self.done then return nil end
  if not self.grid then self.done = true; return self.details end
  local budget = math.floor(tonumber(requestedBudget) or MAX_STEP_WORK)
  budget = math.max(1, math.min(MAX_STEP_WORK, budget))
  local grid = self.grid
  -- Count both new cells and native getHeight calls against the budget, including
  -- overlapping TerrainBlocks. This never launches a full synchronous scan.
  while budget > 0 and self.nextIndex <= grid.cols * grid.rows do
    if not self.sample then
      local index = self.nextIndex - 1
      local col, row = index % grid.cols, math.floor(index / grid.cols)
      local x = grid.xMin + col * (grid.xMax - grid.xMin) / (grid.cols - 1)
      local y = grid.yMin + row * (grid.yMax - grid.yMin) / (grid.rows - 1)
      self.sample = {x = x, y = y, terrainIndex = 1, height = false}
      budget = budget - 1
    else
      local sample = self.sample
      local terrain = self.terrains[sample.terrainIndex]
      if not terrain then
        grid.heights[self.nextIndex] = sample.height
        if sample.height ~= false then self.validSamples = self.validSamples + 1 end
        self.nextIndex = self.nextIndex + 1
        self.sample = nil
      else
        sample.terrainIndex = sample.terrainIndex + 1
        if sample.x >= terrain.xMin and sample.x <= terrain.xMax and sample.y >= terrain.yMin and sample.y <= terrain.yMax then
          -- The terminal grid line is nudged into the terrain because getHeight
          -- may regard its maximum boundary as exclusive. The shift is <0.1 mm.
          self.samplePosition.x = math.min(sample.x, terrain.xMax - math.min(0.0001, (terrain.xMax - terrain.xMin) * 0.000001))
          self.samplePosition.y = math.min(sample.y, terrain.yMax - math.min(0.0001, (terrain.yMax - terrain.yMin) * 0.000001))
          self.samplePosition.z = 0
          local value = call(field(terrain.object, "getHeight"), terrain.object, self.samplePosition)
          if finite(value) and (sample.height == false or value > sample.height) then sample.height = value end
          budget = budget - 1
        end
      end
    end
  end
  if self.nextIndex > grid.cols * grid.rows then
    self.done = true
    if self.validSamples > 0 then self.details.terrain = grid end
    self.terrains = nil
    return self.details
  end
  return nil
end

function M.create(level)
  local info = levelData(level)
  local terrains = terrainObjects()
  local details = {tiles = authoredTiles(info, level), pois = spawnPoints(info)}
  if #details.tiles == 0 then details.tiles = terrainTiles(terrains, level) end
  local self = setmetatable({details = details, terrains = terrains, nextIndex = 1, validSamples = 0, done = false}, Sampler)
  -- Keep authored images available, but also provide measured terrain so the
  -- viewer can choose a clean relief map. Some stock minimap images contain
  -- decorative hatching that should not replace the actual terrain by default.
  if #terrains == 0 then return self end
  local xMin, yMin, xMax, yMax = math.huge, math.huge, -math.huge, -math.huge
  for _, terrain in ipairs(terrains) do
    xMin, yMin = math.min(xMin, terrain.xMin), math.min(yMin, terrain.yMin)
    xMax, yMax = math.max(xMax, terrain.xMax), math.max(yMax, terrain.yMax)
  end
  local width, height = xMax - xMin, yMax - yMin
  if not finite(width) or not finite(height) or width <= 0 or height <= 0 then return self end
  local spacing = math.max(width, height) / (MAX_GRID_SIDE - 1)
  if not finite(spacing) or spacing <= 0 then return self end
  local cols = math.max(2, math.min(MAX_GRID_SIDE, math.ceil(width / spacing) + 1))
  local rows = math.max(2, math.min(MAX_GRID_SIDE, math.ceil(height / spacing) + 1))
  self.grid = {xMin = xMin, yMin = yMin, xMax = xMax, yMax = yMax, cols = cols, rows = rows,
    heights = {}, waterLevel = waterLevel()}
  self.samplePosition = vec3(0, 0, 0)
  return self
end

M.new = M.create
return M
