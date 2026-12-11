-- Universal Minimap's temporary input maps. The engine discovers the additive
-- action/inputmap JSON files; this controller only pushes our own maps while
-- an app is active. It never changes stock/user bindings or global input state.
local M = {}
local Controller = {}
Controller.__index = Controller

local function invoke(object, name, ...)
  return object[name](object, ...)
end

local function method(object, name, ...)
  if not object then return false end
  local ok, value = pcall(invoke, object, name, ...)
  return ok and value ~= false
end

local function call(fn, ...)
  if type(fn) ~= "function" then return nil end
  local ok, value = pcall(fn, ...)
  if ok then return value end
end

local function field(object, key)
  local ok, value = pcall(function() return object[key] end)
  if ok then return value end
end

local function findMap(name)
  if not scenetree then return nil end
  return call(scenetree.findObject, name)
end

local function pop(slot)
  if slot.pushed then method(slot.object, "pop") end
  slot.pushed = false
end

local function resolve(slot)
  local object = findMap(slot.name)
  if object ~= slot.object then
    -- Input reloads can replace the C++ object. Never use a stale handle or
    -- assume the replacement inherited the old stack membership.
    pop(slot)
    slot.object = object
  end
  return object
end

local function push(slot)
  if not resolve(slot) then return false end
  if not slot.pushed then slot.pushed = method(slot.object, "pushFirst") end
  return slot.pushed
end

local function blocked()
  if core_input_bindings then
    if core_input_bindings.isMenuActive == true then return true end
    if call(core_input_bindings.getMenuActionMapEnabled) == true then return true end
  end
  if editor and call(editor.isEditorActive) == true then return true end
  local normal = findMap("NormalActionMap")
  if normal and field(normal, "enabled") == false then return true end
  return false
end

function Controller:update(active)
  if self.closed or active ~= true or blocked() then
    self.enabled, self.held = false, false
    pop(self.wheel)
    pop(self.keys)
    return false
  end
  self.enabled = push(self.keys)
  if not self.enabled then self.held = false end
  if self.enabled and self.held then push(self.wheel) else pop(self.wheel) end
  return self.enabled
end

function Controller:setModifier(value)
  if value ~= true then
    self.held = false
    pop(self.wheel)
    return false
  end
  if self.closed or not self.enabled or blocked() then return false end
  self.held = true
  return push(self.wheel)
end

function Controller:zoom(direction)
  if self.closed or not self.enabled or blocked() or (direction ~= -1 and direction ~= 1) then return false end
  self.callback(direction)
  return true
end

function Controller:zoomWheel(value)
  if self.closed or not self.enabled or not self.held or not self.wheel.pushed or blocked() then return false end
  if type(value) ~= "number" or value ~= value or value == math.huge or value == -math.huge or value == 0 then return false end
  -- BeamNG's mouse zaxis is positive when scrolling toward zoom-in, as used by
  -- core_vehicle_partFocusCamera.zoomStep. Treat each delivered pulse as a step.
  return self:zoom(value > 0 and 1 or -1)
end

function Controller:shutdown()
  self:update(false)
  self.closed = true
end

function M.create(callback)
  assert(type(callback) == "function", "Minimap controls require a zoom callback")
  return setmetatable({callback = callback, enabled = false, held = false, closed = false,
    keys = {name = "UniversalMinimapControlsActionMap", pushed = false},
    wheel = {name = "UniversalMinimapWheelActionMap", pushed = false}}, Controller)
end

return M
