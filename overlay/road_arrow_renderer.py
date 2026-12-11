"""A short-lived, single-player painter for filled road chevrons."""

import json


SINGLE_PLAYER = r'''
local function singlePlayer(level)
  local mp = rawget(_G, 'MPCoreNetwork')
  if mp and (type(mp.isMPSession) ~= 'function' or mp.isMPSession()) then return false end
  local mission = getMissionFilename()
  return type(mission) == 'string' and mission:gsub('\\', '/'):match('levels/([^/]+)/') == level
end
local function uiRoute()
  local route = ui_router and ui_router.getCurrent()
  return route and route.resolved and route.resolved.name
end
'''


PAINTER = SINGLE_PLAYER + r'''
local key = 'universalMinimapRoadChevrons'
local current = rawget(_G, key)
local function allowed(level)
  if not singlePlayer(level) then return false end
  local name = uiRoute()
  local top = type(name) == 'string' and name:match('^[^.:]+')
  return top and top ~= 'pause' and top ~= 'menu' and top ~= 'options'
end

if #request.arrows == 0 or not allowed(request.level) then
  if current then current.expires = 0 end
  return 0
end

if not current then
  local draw = require('utils/debugDraw').drawTriSolid
  current = {proxy = newExtensionProxy(nil, key)}
  function current:onPreRender()
    if os.clockhp() >= self.expires or not allowed(self.level) then
      rawset(_G, key, nil)
      self.proxy:destroy()
      return
    end
    for _, face in ipairs(self.faces) do
      draw(face[1], face[2], face[3], face[4], true)
    end
  end
  rawset(_G, key, current)
  current.proxy:submitEventSinks({current})
end

local outline = color(12, 16, 23, 220)
local faces = {}
local function triangle(a, b, c, tint)
  if (b.x - a.x) * (c.y - a.y) < (b.y - a.y) * (c.x - a.x) then b, c = c, b end
  faces[#faces + 1] = {a, b, c, tint}
end
local function quad(a, b, c, d, tint)
  triangle(a, b, c, tint)
  triangle(a, c, d, tint)
end
local function vertex(p) return vec3(p.x, p.y, p.z) end

for _, arrow in ipairs(request.arrows) do
  local tip, left, right = vertex(arrow[1]), vertex(arrow[2]), vertex(arrow[3])
  local tail = (left + right) * 0.5
  local outer = {tip, right, right * 0.55 + tail * 0.45, tip * 0.52 + tail * 0.48,
                 left * 0.55 + tail * 0.45, left}
  local pivot = tip * 0.71 + tail * 0.29
  local inner = {}
  for i, p in ipairs(outer) do inner[i] = pivot + (p - pivot) * 0.84 end
  for i = 1, 6 do
    local j = (i % 6) + 1
    quad(outer[i], outer[j], inner[j], inner[i], outline)
  end
  local rgba = arrow[4]
  local fill = color(rgba[1], rgba[2], rgba[3], rgba[4])
  quad(inner[1], inner[2], inner[3], inner[4], fill)
  quad(inner[1], inner[4], inner[5], inner[6], fill)
end
current.level, current.faces, current.expires = request.level, faces, os.clockhp() + 0.8
return #request.arrows
'''


RESPAWN_OBSERVER = SINGLE_PLAYER + r'''
if not singlePlayer(request.level) then return '{}' end
local key = 'universalMinimapRespawnObserver'
local observer = rawget(_G, key)
if not observer then
  observer = {proxy = newExtensionProxy(nil, key), token = 0}
  function observer:onVehicleResetted(id)
    local player = be:getPlayerVehicle(0)
    if player and player:getId() == id then self.token = os.clockhp() end
  end
  function observer:onPreRender()
    if os.clockhp() >= self.expires or not singlePlayer(self.level) then
      rawset(_G, key, nil)
      self.proxy:destroy()
    end
  end
  rawset(_G, key, observer)
  observer.proxy:submitEventSinks({observer})
end
observer.level, observer.expires = request.level, os.clockhp() + 2.5
return jsonEncode({route = uiRoute(), reset = observer.token})
'''


def lua_request(payload, code):
    data = json.dumps(payload, separators=(",", ":"), allow_nan=False)
    # Double-encode the JSON so map names and geometry stay data inside the Lua chunk.
    return "local request = jsonDecode(" + json.dumps(data) + ")\n" + code


def chevron_command(level, arrows):
    return lua_request({"level": level, "arrows": arrows}, PAINTER)


def respawn_command(level):
    return lua_request({"level": level}, RESPAWN_OBSERVER)
