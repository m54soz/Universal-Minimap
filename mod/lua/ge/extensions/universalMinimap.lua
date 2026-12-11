-- Universal Minimap. Standalone, read-only GE extension; no stock files replaced.
-- Coordinates are world metres, +X east and +Y north. UI events use protocol v1.
local M = {}
local detailsLoaded, Details = pcall(require, "ge/extensions/universalMinimapDetails")
local controlsLoaded, Controls = pcall(require, "ge/extensions/universalMinimapControls")
local driftLoaded, Drift = pcall(require, "ge/extensions/universalMinimapDrift")
local drift = driftLoaded and Drift.create() or nil
local controls
local detailSampler, detailPending = nil, false
-- The serial survives extension reloads within the same Lua VM, including two
-- reloads during one clock tick. It only occupies our own namespaced global.
local serialKey = "__universalMinimapSessionSerial"
local sessionSerial = (tonumber(rawget(_G, serialKey)) or 0) + 1
rawset(_G, serialKey, sessionSerial)
local session = string.format("%d-%.6f-%d", os.time(), os.clock(), sessionSerial)

local FRAME_INTERVAL = 1 / 30
local METADATA_INTERVAL = 0.1
local CLIENT_TIMEOUT = 15
local CHUNK_SIZE = 2000
local RETRY_DELAYS = {0.5, 1, 2, 4, 8}
local clock, frameTimer, levelTimer = 0, 0, 0
local nextMetadataAt = 0
local clients = {}
local currentLevel, revision = "", 0
local cache, transferPart = nil, nil
local dirty, retryIndex, retryAt = true, 1, nil
local missionEnded, endedLevel = false, nil
local lastDirection = {x = 0, y = 1}
local lastCameraDirection
local latestPlayer

local function finite(value)
  return type(value) == "number" and value == value and value > -math.huge and value < math.huge
end

local function number(value, fallback)
  value = tonumber(value)
  if finite(value) then return value end
  return fallback
end

local function point(value)
  local kind = type(value)
  if (kind == "table" or kind == "userdata" or kind == "cdata") and finite(value.x) and finite(value.y) then return value end
end

local function call(fn, ...)
  if type(fn) ~= "function" then return nil end
  local ok, a, b, c = pcall(fn, ...)
  if ok then return a, b, c end
end

local function invokeMethod(object, name, ...)
  return object[name](object, ...)
end

local function method(object, name, ...)
  if not object then return nil end
  -- Protect method lookup as well as invocation: a vehicle can disappear while
  -- switching cars, and a stale engine userdata may reject field access itself.
  local ok, a, b, c = pcall(invokeMethod, object, name, ...)
  if ok then return a, b, c end
end

local function isTrue(value)
  return value == true or value == "true" or value == "1" or value == 1
end

local function levelIdentifier()
  local id = call(getCurrentLevelIdentifier)
  if type(id) == "string" and id ~= "" then return id end
  local mission = call(getMissionFilename)
  if type(mission) == "string" then
    return mission:match("[/\\]levels[/\\]([^/\\]+)") or mission:match("^levels[/\\]([^/\\]+)") or ""
  end
  return ""
end

local function observedLevel()
  local level = levelIdentifier()
  -- EndMission can arrive before the engine clears its previous mission name.
  if missionEnded and (level == "" or level == endedLevel) then return "" end
  return level
end

local function emit(name, payload)
  if guihooks and type(guihooks.trigger) == "function" then guihooks.trigger(name, payload) end
end
if controlsLoaded and type(Controls) == "table" then
  controls = Controls.create(function(direction) emit("UMinimapZoom", direction) end)
end

local function hasClients()
  for id, deadline in pairs(clients) do
    if deadline <= clock then clients[id] = nil end
  end
  return next(clients) ~= nil
end

local function reset(level)
  if drift then drift:clear() end
  currentLevel = level or ""
  revision = revision + 1
  cache, transferPart = nil, nil
  detailSampler, detailPending = nil, false
  dirty, retryIndex, retryAt = true, 1, nil
  lastDirection = {x = 0, y = 1}
  lastCameraDirection = nil
  latestPlayer = nil
  nextMetadataAt = 0
end

local function copyPoint(value)
  if point(value) then return {x = value.x, y = value.y, z = number(value.z, 0)} end
end

local function roadWidth(value)
  return math.max(0.1, math.min(number(value, 6), 200))
end

-- Keep the original six columns readable by older viewers. Columns 7..10 add
-- height at both ends, width at the second end, and source kind (0 nav/1 decal/2 mesh).
-- Columns 11..18, when present, are the actual left/right XY boundaries at both ends.
local function appendRoad(roads, a, b, width1, drivability, width2, kind, left1, right1, left2, right2)
  if not point(a) or not point(b) or (a.x == b.x and a.y == b.y) then return end
  local edge = {a.x, a.y, b.x, b.y, roadWidth(width1), math.max(0, math.min(number(drivability, 1), 1)),
    number(a.z, 0), number(b.z, 0), roadWidth(width2 or width1), kind or 0}
  if point(left1) and point(right1) and point(left2) and point(right2) then
    edge[11], edge[12], edge[13], edge[14] = left1.x, left1.y, right1.x, right1.y
    edge[15], edge[16], edge[17], edge[18] = left2.x, left2.y, right2.x, right2.y
  end
  roads[#roads + 1] = edge
end

local function graphRoads()
  local roads = {}
  local graph = map and call(map.getMap)
  local nodes = type(graph) == "table" and graph.nodes
  if type(nodes) ~= "table" then return roads end
  local seen = {}
  for id, node in pairs(nodes) do
    if type(node) == "table" and point(node.pos) and type(node.links) == "table" then
      for otherId, link in pairs(node.links) do
        local other = nodes[otherId]
        if type(link) == "table" and not isTrue(link.hiddenInNavi) and type(other) == "table" and point(other.pos) then
          -- Preserve one-way edges and mixed numeric/string node IDs without key collisions.
          if not (seen[otherId] and seen[otherId][id]) then
            seen[id] = seen[id] or {}
            seen[id][otherId] = true
            local a, b = node.pos, other.pos
            local radius1, radius2 = number(node.radius, 3), number(other.radius, 3)
            -- Navgraph junction merging may move a node away from the original
            -- per-edge endpoint. These are the same endpoints the native path API uses.
            if point(link.inPos) and point(link.outPos) then
              if link.inNode == id then
                a, b = link.inPos, link.outPos
                radius1, radius2 = number(link.inRadius, radius1), number(link.outRadius, radius2)
              elseif link.outNode == id then
                a, b = link.outPos, link.inPos
                radius1, radius2 = number(link.outRadius, radius1), number(link.inRadius, radius2)
              end
            end
            appendRoad(roads, a, b, 2 * radius1, link.drivability, 2 * radius2, 0)
          end
        end
      end
    end
  end
  return roads
end

local function surfaceRoads(className, kind)
  local roads = {}
  if not scenetree or type(scenetree.findClassObjects) ~= "function" then return roads end
  local names = call(scenetree.findClassObjects, className) or {}
  if type(names) ~= "table" then return roads end
  local centerMethod = kind == 2 and "getTopMiddleEdgePosition" or "getMiddleEdgePosition"
  local leftMethod = kind == 2 and "getTopLeftEdgePosition" or "getLeftEdgePosition"
  local rightMethod = kind == 2 and "getTopRightEdgePosition" or "getRightEdgePosition"
  for _, name in ipairs(names) do
    local road = call(scenetree.findObject, name)
    if road then
      -- An individual malformed mod road must not break the rest of the level.
      pcall(function()
        if isTrue(road.hiddenInNavi) then return end
        local drivability = number(road.drivability, nil)
        -- Lane paint, skidmarks, kerb decals and other decorative strips often
        -- share the DecalRoad class, but explicitly opt out of drivability.
        if drivability and drivability <= 0 then return end
        local count = math.floor(number(method(road, "getEdgeCount"), 0))
        local useEdges = count >= 2
        if useEdges and not point(method(road, centerMethod, 0)) then useEdges = false end
        -- Mesh control nodes are not the rendered curve. If its actual slices
        -- are unavailable, retain the navgraph instead of inventing a mesh curve.
        if kind == 2 and not useEdges then return end
        local firstIndex, lastIndex = 0, count - 1
        if not useEdges then
          count = math.floor(number(method(road, "getNodeCount"), 0))
          lastIndex = count - 1
          if isTrue(road.improvedSpline) and not isTrue(road.looped) and count >= 4 then
            firstIndex = isTrue(road.startTangent) and 1 or 0
            lastIndex = lastIndex - (isTrue(road.endTangent) and 1 or 0)
          end
        end
        local previous, first, broken = nil, nil, false
        for i = firstIndex, lastIndex do
          -- Copy EACH native vector immediately: all three getters may return
          -- the same temporary vec3 whose next use overwrites the previous value.
          local position = copyPoint(method(road, useEdges and centerMethod or "getNodePosition", i))
          local left = useEdges and copyPoint(method(road, leftMethod, i)) or nil
          local right = useEdges and copyPoint(method(road, rightMethod, i)) or nil
          local width = useEdges and 6 or number(method(road, "getNodeWidth", i), 6)
          local eligible = position ~= nil
          if left and right then
            local horizontal2 = (left.x - right.x)^2 + (left.y - right.y)^2
            local vertical2 = (left.z - right.z)^2
            width = math.sqrt(horizontal2)
            -- MeshRoad is also used for upright walls. Only a substantial top
            -- surface with a usable plan-view width is eligible as a road.
            if kind == 2 and (width < 1.25 or horizontal2 < vertical2 * 0.16) then eligible = false end
          elseif kind == 2 then eligible = false end
          if eligible then
            local sample = {pos = position, left = left, right = right, width = width}
            if previous then
              appendRoad(roads, previous.pos, sample.pos, previous.width, drivability, sample.width, kind,
                previous.left, previous.right, sample.left, sample.right)
            end
            previous, first = sample, first or sample
          else previous, broken = nil, true end
        end
        -- Rendered edge APIs already include the closing samples. Never add a
        -- speculative closing chord to a partially available loop.
        if not useEdges and not broken and isTrue(road.looped) and first and previous then
          appendRoad(roads, previous.pos, first.pos, previous.width, drivability, first.width, kind)
        end
      end)
    end
  end
  return roads
end

local COVER_CELL = 64
local function cellKey(x, y)
  return math.floor(x / COVER_CELL) .. ":" .. math.floor(y / COVER_CELL)
end

local function newCoverageIndex()
  return {cells = {}}
end

local function indexEdge(index, edge)
  local minX, maxX = math.floor((math.min(edge[1], edge[3]) - 2) / COVER_CELL), math.floor((math.max(edge[1], edge[3]) + 2) / COVER_CELL)
  local minY, maxY = math.floor((math.min(edge[2], edge[4]) - 2) / COVER_CELL), math.floor((math.max(edge[2], edge[4]) + 2) / COVER_CELL)
  -- A pathological kilometre-long source segment remains visible, but cannot
  -- allocate a huge grid or justify deleting another road by approximate matching.
  if (maxX - minX + 1) * (maxY - minY + 1) > 256 then return end
  local dx, dy = edge[3] - edge[1], edge[4] - edge[2]
  local entry = {edge = edge, dx = dx, dy = dy, length2 = dx^2 + dy^2}
  for x = minX, maxX do
    for y = minY, maxY do
      local key = x .. ":" .. y
      local cell = index.cells[key]
      if not cell then cell = {}; index.cells[key] = cell end
      cell[#cell + 1] = entry
    end
  end
end

local function coveredEdge(edge, index, exactSurface)
  local dx, dy = edge[3] - edge[1], edge[4] - edge[2]
  local length = math.sqrt(dx^2 + dy^2)
  local steps = math.max(2, math.ceil(length / 2))
  if steps > 512 then return false end
  local ux, uy = dx / length, dy / length
  for i = 0, steps do
    local t = i / steps
    local x, y = edge[1] + dx * t, edge[2] + dy * t
    local z = edge[7] + (edge[8] - edge[7]) * t
    local width = edge[5] + (edge[9] - edge[5]) * t
    local candidates = index.cells[cellKey(x, y)]
    local matched = false
    if candidates then
      for _, candidate in ipairs(candidates) do
        local source = candidate.edge
        local along = math.max(0, math.min(1, ((x - source[1]) * candidate.dx + (y - source[2]) * candidate.dy) / candidate.length2))
        local sx, sy = source[1] + along * candidate.dx, source[2] + along * candidate.dy
        local sourceWidth = source[5] + along * (source[9] - source[5])
        local tolerance = exactSurface and 0.15 or math.max(0.35, math.min(1.5, math.min(width, sourceWidth) * 0.2))
        local tangent = math.abs(ux * candidate.dx + uy * candidate.dy) / math.sqrt(candidate.length2)
        local heightTolerance = exactSurface and 0.15 or 0.85
        local widthMatches = not exactSurface or math.abs(width - sourceWidth) <= math.max(0.2, width * 0.05)
        if widthMatches and (x - sx)^2 + (y - sy)^2 <= tolerance^2 and tangent >= (exactSurface and 0.995 or 0.8)
          and math.abs(z - (source[7] + along * (source[8] - source[7]))) <= heightTolerance then
          matched = true
          break
        end
      end
    end
    if not matched then return false end
  end
  return true
end

local function collectRoads()
  local navigation = graphRoads()
  local decals, meshes = surfaceRoads("DecalRoad", 1), surfaceRoads("MeshRoad", 2)
  local result, index = {}, newCoverageIndex()
  local stats = {navgraphInput = #navigation, surfaceInput = #decals + #meshes,
    navgraphSegments = 0, decalSegments = 0, meshSegments = 0, removedDuplicates = 0, removedSurfaceDuplicates = 0}
  for _, group in ipairs({decals, meshes}) do
    for _, edge in ipairs(group) do
      if coveredEdge(edge, index, true) then stats.removedSurfaceDuplicates = stats.removedSurfaceDuplicates + 1 else
        result[#result + 1] = edge
        indexEdge(index, edge)
        if edge[10] == 1 then stats.decalSegments = stats.decalSegments + 1 else stats.meshSegments = stats.meshSegments + 1 end
      end
    end
  end
  for _, edge in ipairs(navigation) do
    if coveredEdge(edge, index, false) then stats.removedDuplicates = stats.removedDuplicates + 1 else
      result[#result + 1] = edge
      stats.navgraphSegments = stats.navgraphSegments + 1
    end
  end
  stats.surfaceSegments = stats.decalSegments + stats.meshSegments
  local source = #result == 0 and "none" or (stats.surfaceSegments == 0 and "navgraph"
    or (stats.navgraphSegments > 0 and "hybrid" or (stats.meshSegments > 0 and "surfaceRoads" or "decalRoads")))
  return result, source, stats
end

local function mapLabel(level)
  -- The folder ID always works, including user-made maps with no info.json.
  return (level:gsub("_", " "):gsub("%-", " "):gsub("^%l", string.upper))
end

local function buildMap()
  if drift then drift:clear() end
  local roads = {}
  local source = "none"
  local roadStats = {navgraphInput = 0, surfaceInput = 0, navgraphSegments = 0, surfaceSegments = 0,
    decalSegments = 0, meshSegments = 0, removedDuplicates = 0, removedSurfaceDuplicates = 0}
  if currentLevel ~= "" and not missionEnded then
    roads, source, roadStats = collectRoads()
  end
  revision = revision + 1
  cache = {level = currentLevel, revision = revision, roads = roads, source = source, roadStats = roadStats,
    label = mapLabel(currentLevel), status = currentLevel == "" and "waiting" or (#roads > 0 and "ready" or "no-roads")}
  detailSampler, detailPending = nil, false
  if detailsLoaded and type(Details) == "table" and currentLevel ~= "" and not missionEnded then
    detailSampler = call(Details.create, currentLevel)
  end
  dirty = false
  transferPart = 1
  if roadStats.navgraphInput == 0 and currentLevel ~= "" and not missionEnded and RETRY_DELAYS[retryIndex] then
    retryAt = clock + RETRY_DELAYS[retryIndex]
    retryIndex = retryIndex + 1
  else retryAt = nil end
end

local function sendMapChunk()
  if not cache or not transferPart then return end
  local parts = math.max(1, math.ceil(#cache.roads / CHUNK_SIZE))
  local chunk = {}
  local first = (transferPart - 1) * CHUNK_SIZE + 1
  for i = first, math.min(first + CHUNK_SIZE - 1, #cache.roads) do chunk[#chunk + 1] = cache.roads[i] end
  emit("UMinimapMap", {protocol = 1, session = session, level = cache.level, revision = cache.revision,
    part = transferPart, parts = parts, roads = chunk, roadCount = #cache.roads,
    source = cache.source, label = cache.label, status = cache.status, roadStats = cache.roadStats})
  transferPart = transferPart < parts and transferPart + 1 or nil
end

local function updateDetails()
  if not cache then return end
  if detailSampler then
    local ok, result = pcall(detailSampler.step, detailSampler, 512)
    if not ok then detailSampler = nil end
    if ok and type(result) == "table" then
      cache.details, detailSampler, detailPending = result, nil, true
    end
  end
  if detailPending and cache.details then
    emit("UMinimapDetails", {protocol = 2, session = session, level = currentLevel, revision = revision, details = cache.details})
    detailPending = false
  end
end

local function fromXYZ(fn, ...)
  local x, y, z = call(fn, ...)
  if finite(x) and finite(y) then return {x = x, y = y, z = number(z, 0)} end
end

local function fromMethodXYZ(object, name)
  local x, y, z = method(object, name)
  if finite(x) and finite(y) then return {x = x, y = y, z = number(z, 0)} end
end

local function normalizedDirection(direction, remember)
  if point(direction) then
    local length = math.sqrt(direction.x^2 + direction.y^2)
    if length > 0.0001 then
      local dx, dy = direction.x / length, direction.y / length
      if remember then lastDirection.x, lastDirection.y = dx, dy end
      return dx, dy
    end
  end
  return lastDirection.x, lastDirection.y
end

local function playerFrame()
  local id = method(be, "getPlayerVehicleID", 0)
  local data = map and map.objects and id and map.objects[id]
  if type(data) ~= "table" then data = nil end
  local vehicle = method(be, "getPlayerVehicle", 0)
  -- These getters read the final rendered camera rotation, including orbit/look
  -- controls. Keep it separate from vehicle facing so the car arrow stays honest.
  local cameraDirection = core_camera and (fromXYZ(core_camera.getForwardXYZ) or point(call(core_camera.getForward)))
  local position, direction, velocity, mode
  if gameplay_walk and call(gameplay_walk.isWalking) then
    position = fromXYZ(gameplay_walk.getPosXYZ)
    direction = cameraDirection
    mode = "walk"
  end
  if not position and vehicle then
    position = fromMethodXYZ(vehicle, "getPositionXYZ") or point(method(vehicle, "getPosition")) or (data and point(data.pos))
    direction = fromMethodXYZ(vehicle, "getDirectionVectorXYZ") or point(method(vehicle, "getDirectionVector")) or (data and point(data.dirVec))
    velocity = fromMethodXYZ(vehicle, "getVelocityXYZ") or point(method(vehicle, "getVelocity")) or (data and point(data.vel))
    mode = "vehicle"
  end
  if not position and data and point(data.pos) then
    position, direction, velocity, mode = data.pos, data.dirVec, data.vel, "vehicle"
  end
  if not position and core_camera then
    position = fromXYZ(core_camera.getPositionXYZ) or point(call(core_camera.getPosition))
    direction = cameraDirection
    mode = "camera"
  end
  if not point(position) then return nil end
  local dx, dy = normalizedDirection(direction, true)
  if point(cameraDirection) then
    local length = math.sqrt(cameraDirection.x^2 + cameraDirection.y^2)
    -- Looking straight up/down has no meaningful horizontal yaw. Retain the
    -- previous stable camera heading instead of snapping to vehicle facing.
    if length > 0.001 then
      lastCameraDirection = {x = cameraDirection.x / length, y = cameraDirection.y / length}
    end
  end
  local cameraDx, cameraDy = dx, dy
  if lastCameraDirection then cameraDx, cameraDy = lastCameraDirection.x, lastCameraDirection.y end
  local speed = velocity and math.sqrt(number(velocity.x, 0)^2 + number(velocity.y, 0)^2 + number(velocity.z, 0)^2) or 0
  return {x = position.x, y = position.y, z = number(position.z, 0), dx = dx, dy = dy,
    cameraDx = cameraDx, cameraDy = cameraDy, speed = speed, id = id, mode = mode}
end

local function vehicleFrames(player)
  local result = {}
  if not player or not map or type(map.objects) ~= "table" then return result end
  local nearby = {}
  for id, data in pairs(map.objects) do
    if id ~= player.id and type(data) == "table" and point(data.pos) and data.active ~= false then
      local distance2 = (data.pos.x - player.x)^2 + (data.pos.y - player.y)^2
      if distance2 <= 4000^2 then nearby[#nearby + 1] = {id = id, data = data, distance2 = distance2} end
    end
  end
  -- Nearest markers remain useful with heavy traffic, without unbounded UI packets.
  table.sort(nearby, function(a, b) return a.distance2 < b.distance2 end)
  for i = 1, math.min(128, #nearby) do
    local entry = nearby[i]
    local dx, dy = normalizedDirection(entry.data.dirVec)
    result[#result + 1] = {id = entry.id, x = entry.data.pos.x, y = entry.data.pos.y, dx = dx, dy = dy}
  end
  return result
end

local function routeFrame()
  local route = {}
  local planner = core_groundMarkers and core_groundMarkers.routePlanner
  local path = planner and planner.path
  if type(path) ~= "table" or type(path[1]) ~= "table" then return route, nil end
  for i = 1, #path do
    if type(path[i]) == "table" and point(path[i].pos) then route[#route + 1] = {path[i].pos.x, path[i].pos.y} end
  end
  return route, number(path[1].distToTarget, nil)
end

local function sendFrame()
  local player = currentLevel ~= "" and not missionEnded and playerFrame() or nil
  latestPlayer = player
  local frame = {protocol = 1, session = session, level = currentLevel, revision = revision, player = player,
    driftAvailable = drift ~= nil and currentLevel ~= "" and not missionEnded and Drift.singlePlayer(),
    status = currentLevel == "" and "waiting" or (player and "ready" or "no-player")}
  -- Smooth camera/position updates stay compact. Traffic scanning and route
  -- copying retain their original 10 Hz cadence, with omitted fields preserved
  -- by the UI. A missing player explicitly clears them immediately.
  if not player or clock + 0.000001 >= nextMetadataAt then
    local route, distance = {}, nil
    if player then route, distance = routeFrame() end
    frame.vehicles, frame.route, frame.routeDistance = vehicleFrames(player), route, distance
    nextMetadataAt = clock + METADATA_INTERVAL
  end
  emit("UMinimapFrame", frame)
end

local function validClient(id)
  return type(id) == "string" and #id > 0 and #id <= 128
end

function M.subscribe(id)
  if not validClient(id) then return false end
  local fresh = clients[id] == nil or clients[id] <= clock
  clients[id] = clock + CLIENT_TIMEOUT
  if fresh then
    local level = observedLevel()
    if level ~= currentLevel then missionEnded = false; reset(level) end
    if not cache then dirty = true else transferPart = 1; detailPending = cache.details ~= nil end
    frameTimer = FRAME_INTERVAL
  end
  return true
end

function M.unsubscribe(id)
  if validClient(id) then clients[id] = nil end
  if drift and drift.owner == id then drift:clear() end
  if not next(clients) then transferPart = nil; if controls then controls:update(false) end end
end

function M.setDriftRoute(id, expectedSession, expectedRevision, markers)
  if not drift or not validClient(id) or not clients[id] or clients[id] <= clock
    or expectedSession ~= session or expectedRevision ~= revision or currentLevel == "" or missionEnded then return false end
  if not Drift.singlePlayer() then drift:clear(); return false end
  return drift:set(id, markers)
end

function M.zoom(direction) if controls then return controls:zoom(direction) end return false end
function M.setZoomModifier(held) if controls then return controls:setModifier(held) end return false end
function M.zoomWheel(value) if controls then return controls:zoomWheel(value) end return false end

function M.requestMap(id)
  if not validClient(id) then return false end
  M.subscribe(id)
  -- Explicit refresh also discovers roads edited without a navgraph rebuild.
  dirty, retryIndex, retryAt = true, 1, nil
  return true
end

function M.onUpdate(dtReal)
  local dt = math.max(0, number(dtReal, 0))
  clock = clock + dt
  if not hasClients() then
    if controls then controls:update(false) end
    if drift and drift.owner then drift:clear() end
    return
  end
  levelTimer = levelTimer + dt
  if levelTimer >= 0.5 then
    levelTimer = 0
    local level = observedLevel()
    if level ~= currentLevel then missionEnded = false; reset(level) end
  end
  if controls then controls:update(currentLevel ~= "" and not missionEnded) end
  if dirty or (retryAt and clock >= retryAt and not transferPart) then buildMap() end
  sendMapChunk()
  updateDetails()
  if drift and drift.owner then
    if Drift.singlePlayer() and not missionEnded then
      drift:update(clients, latestPlayer)
    else drift:clear() end
  end
  frameTimer = frameTimer + dt
  if frameTimer >= FRAME_INTERVAL then frameTimer = frameTimer % FRAME_INTERVAL; sendFrame() end
end

function M.onNavgraphReloaded()
  dirty, retryIndex, retryAt = true, 1, nil
end

function M.onClientStartMission()
  missionEnded, endedLevel = false, nil
  reset(levelIdentifier())
end

function M.onClientEndMission()
  if controls then controls:update(false) end
  missionEnded = true
  if currentLevel ~= "" then endedLevel = currentLevel end
  reset("")
  if hasClients() then buildMap(); sendMapChunk(); sendFrame() end
end

function M.onExtensionLoaded()
  if type(setExtensionUnloadMode) == "function" then setExtensionUnloadMode(M, "manual") end
  reset(levelIdentifier())
end

function M.onExtensionUnloaded()
  if controls then controls:shutdown() end
  if drift then drift:clear() end
  clients, cache, transferPart = {}, nil, nil
  detailSampler, detailPending = nil, false
end

return M
