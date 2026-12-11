-- Draw saved drift route chevrons on nearby static road surfaces in single-player.
local M = {}
local Route = {}
Route.__index = Route

local MAX_MARKERS = 500
local MAX_DRAW = 24
local MAX_PROJECT = 5
local SHOW_DISTANCE = 155

local function finite(value)
  return type(value) == "number" and value == value and value > -math.huge and value < math.huge
end

function M.singlePlayer()
  local network = rawget(_G, "MPCoreNetwork") or (extensions and extensions.MPCoreNetwork)
  if network then
    if type(network.isMPSession) ~= "function" then return false end
    local ok, active = pcall(network.isMPSession)
    if not ok or active ~= false then return false end
    if type(network.isGoingMPSession) == "function" then
      local goingOk, going = pcall(network.isGoingMPSession)
      if not goingOk or going ~= false then return false end
    end
  end
  local gameState = core_gamestate and core_gamestate.state
  return not (type(gameState) == "table" and gameState.state == "multiplayer")
end

function Route:clear()
  self.owner, self.markers = nil, {}
end

function Route:set(owner, markers)
  if not M.singlePlayer() or type(markers) ~= "table" or #markers > MAX_MARKERS then return false end
  if #markers == 0 then
    self:clear()
    return true
  end
  local nextMarkers = {}
  for _, row in ipairs(markers) do
    if type(row) ~= "table" or #row ~= 6 then return false end
    for j = 1, 6 do
      if not finite(row[j]) or math.abs(row[j]) > 1000000 then return false end
    end
    local kind = row[6]
    if kind ~= 0 and kind ~= 1 and kind ~= 2 then return false end
    local length = math.sqrt(row[4]^2 + row[5]^2)
    if length > 0.005 then
      nextMarkers[#nextMarkers + 1] = {x = row[1], y = row[2], z = row[3],
        dx = row[4] / length, dy = row[5] / length, kind = kind}
    end
  end
  self.owner, self.markers = owner, nextMarkers
  return true
end

local function onSurface(x, y, z, manual)
  local above, reach = manual and 35 or 3, manual and 110 or 9
  local hit = castRayStatic(vec3(x, y, z + above), vec3(0, 0, -1), reach)
  if not finite(hit) or hit < 0 or hit >= reach then return nil end
  return vec3(x, y, z + above - hit + 0.13)
end

local function project(marker)
  local manual = marker.kind == 2
  local width = marker.kind == 1 and 0.75 or 1.15
  local length = marker.kind == 1 and 1.2 or 1.65
  local x, y, z, dx, dy = marker.x, marker.y, marker.z, marker.dx, marker.dy
  local tip = onSurface(x + dx * length, y + dy * length, z, manual)
  local left = onSurface(x - dx * length - dy * width, y - dy * length + dx * width, z, manual)
  local right = onSurface(x - dx * length + dy * width, y - dy * length - dx * width, z, manual)
  -- Skip a chevron whose ends project onto different decks or through a wall.
  if not tip or not left or not right or math.abs(left.z - right.z) > 1.6
    or math.abs(tip.z - (left.z + right.z) * 0.5) > 2.2 then return false end
  return {left, tip, right}
end

function Route:update(clients, position)
  if not self.owner then return end
  if not clients[self.owner] or not M.singlePlayer() then
    self:clear()
    return
  end
  if not position or not debugDrawer or type(castRayStatic) ~= "function" then return end
  if not self.colors then
    self.colors = {[0] = ColorF(0.34, 0.65, 1, 0.9), [1] = ColorF(1, 0.72, 0.28, 0.95),
      [2] = ColorF(0.55, 0.72, 1, 0.55)}
  end
  local projected, drawn = 0, 0
  for _, marker in ipairs(self.markers) do
    if (marker.x - position.x)^2 + (marker.y - position.y)^2 <= SHOW_DISTANCE^2 then
      if marker.shape == nil and projected < MAX_PROJECT then
        marker.shape = project(marker)
        projected = projected + 1
      end
      if marker.shape then
        local color, shape = self.colors[marker.kind], marker.shape
        debugDrawer:drawLineInstance(shape[1], shape[2], 3, color, true)
        debugDrawer:drawLineInstance(shape[3], shape[2], 3, color, true)
        drawn = drawn + 1
        if drawn >= MAX_DRAW then break end
      end
    end
  end
end

function M.create()
  return setmetatable({markers = {}}, Route)
end

return M
