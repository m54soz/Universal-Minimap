"""Native minimap binding and input-map lifecycle tests; no game/profile writes."""
import json
import os
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".tools/lua-tests"))
from lupa.luajit21 import LuaRuntime

ACTIONS = ROOT / "mod/lua/ge/extensions/core/input/actions/universalMinimap.json"
KEYBOARD = ROOT / "mod/settings/inputmaps/keyboard_universal_minimap.json"
MOUSE = ROOT / "mod/settings/inputmaps/mouse_universal_minimap.json"
GAME = Path(os.environ.get("BEAMNG_ROOT", "E:/SteamLibrary/steamapps/common/BeamNG.drive"))


class KeybindingTests(unittest.TestCase):
    def setUp(self):
        self.actions = json.loads(ACTIONS.read_text())
        self.lua = LuaRuntime(unpack_returned_tuples=True)
        self.lua.execute("""
          events, objects = {}, {}
          function makeMap(name)
            local map = {name=name, enabled=true, pushes=0, pops=0, onStack=false}
            function map:pushFirst() self.pushes=self.pushes+1; self.onStack=true end
            function map:pop() self.pops=self.pops+1; self.onStack=false end
            objects[name]=map
            return map
          end
          keys=makeMap('UniversalMinimapControlsActionMap')
          wheel=makeMap('UniversalMinimapWheelActionMap')
          normal=makeMap('NormalActionMap')
          scenetree={findObject=function(name) return objects[name] end}
          core_input_bindings={isMenuActive=false,getMenuActionMapEnabled=function() return false end}
          editor={isEditorActive=function() return false end}
          function onZoom(direction) events[#events+1]=direction end
        """)
        module = self.lua.execute((ROOT / "mod/lua/ge/extensions/universalMinimapControls.lua").read_text())
        self.controller = module.create(self.lua.globals().onZoom)
        self.lua.globals().controller = self.controller

    def test_additive_paths_do_not_replace_stock_or_user_inputmaps(self):
        self.assertTrue(KEYBOARD.name.startswith("keyboard_"))
        self.assertTrue(MOUSE.name.startswith("mouse_"))
        self.assertNotIn(KEYBOARD.name, ("keyboard.json", "keyboard.diff"))
        self.assertEqual(set(json.loads(KEYBOARD.read_text())), {"bindings"})
        self.assertEqual(set(json.loads(MOUSE.read_text())), {"bindings"})
        self.assertFalse((ROOT / "mod/settings/inputmaps/keyboard.json").exists())
        self.assertFalse((ROOT / "mod/settings/inputmaps/mouse.json").exists())

    def test_exact_keys_route_to_namespaced_actions(self):
        bindings = {item["control"]: item["action"] for item in json.loads(KEYBOARD.read_text())["bindings"]}
        self.assertEqual(bindings, {"[": "universalMinimap_zoomOut", "]": "universalMinimap_zoomIn", "2": "universalMinimap_zoomModifier"})
        for action in self.actions.values():
            self.assertEqual(action["ctx"], "tlua")
            self.assertEqual(action["cat"], "general")
            self.assertNotIn(action["actionMap"], ("Normal", "Global", "First", "Menu"))
        mouse = json.loads(MOUSE.read_text())["bindings"]
        self.assertEqual(len(mouse), 1)
        self.assertEqual(mouse[0]["control"], "zaxis")
        self.assertEqual(self.actions[mouse[0]["action"]]["actionMap"], "UniversalMinimapWheel")

    def test_actual_json_commands_support_press_release_and_signed_wheel(self):
        self.lua.execute("""
          extensions={universalMinimap={
            zoom=function(value) controller:zoom(value) end,
            setZoomModifier=function(value) controller:setModifier(value) end,
            zoomWheel=function(value) controller:zoomWheel(value) end
          }}
          controller:update(true)
        """)
        self.lua.execute(self.actions["universalMinimap_zoomOut"]["onDown"])
        self.lua.execute(self.actions["universalMinimap_zoomIn"]["onDown"])
        self.lua.execute(self.actions["universalMinimap_zoomModifier"]["onDown"])
        self.lua.globals().VALUE = 1
        self.lua.execute(self.actions["universalMinimap_zoomWheel"]["onChange"])
        self.lua.globals().VALUE = -1
        self.lua.execute(self.actions["universalMinimap_zoomWheel"]["onChange"])
        self.lua.execute(self.actions["universalMinimap_zoomModifier"]["onUp"])
        self.lua.execute(self.actions["universalMinimap_zoomWheel"]["onChange"])
        self.assertEqual(list(self.lua.globals().events.values()), [-1, 1, 1, -1])
        self.assertFalse(self.lua.globals().wheel.onStack)

    def test_actions_are_harmless_without_loaded_extension(self):
        self.lua.execute("extensions={}")
        self.lua.globals().VALUE = 1
        for action in self.actions.values():
            for name in ("onDown", "onUp", "onChange"):
                if name in action:
                    self.lua.execute(action[name])
        self.assertEqual(len(self.lua.globals().events), 0)

    def test_idle_controller_does_not_push_keys_or_capture_wheel(self):
        for _ in range(10):
            self.controller.update(self.controller, False)
        self.assertEqual(self.lua.globals()["keys"].pushes, 0)
        self.assertEqual(self.lua.globals().wheel.pushes, 0)
        self.assertFalse(self.controller.zoom(self.controller, 1))
        self.assertFalse(self.controller.setModifier(self.controller, True))

    def test_wheel_only_has_priority_during_modifier_hold(self):
        self.controller.update(self.controller, True)
        self.assertTrue(self.lua.globals()["keys"].onStack)
        self.assertFalse(self.lua.globals().wheel.onStack)
        self.assertFalse(self.controller.zoomWheel(self.controller, 1))
        self.controller.setModifier(self.controller, True)
        self.controller.setModifier(self.controller, True)
        for _ in range(10):
            self.controller.update(self.controller, True)
        self.assertEqual(self.lua.globals()["keys"].pushes, 1)
        self.assertEqual(self.lua.globals().wheel.pushes, 1)
        self.controller.setModifier(self.controller, False)
        self.assertFalse(self.lua.globals().wheel.onStack)
        self.assertTrue(self.lua.globals()["keys"].onStack)

    def test_menus_editor_and_disabled_normal_input_release_both_maps(self):
        for blocked in ("core_input_bindings.isMenuActive=true", "editor.isEditorActive=function() return true end", "normal.enabled=false"):
            self.setUp()
            self.controller.update(self.controller, True)
            self.controller.setModifier(self.controller, True)
            self.lua.execute(blocked)
            self.assertFalse(self.controller.zoom(self.controller, 1))
            self.controller.update(self.controller, True)
            self.assertFalse(self.lua.globals()["keys"].onStack)
            self.assertFalse(self.lua.globals().wheel.onStack)
            self.assertFalse(self.controller.held)

    def test_delayed_action_map_creation_recovers_without_global_fallback(self):
        self.lua.execute("objects.UniversalMinimapControlsActionMap=nil; objects.UniversalMinimapWheelActionMap=nil")
        self.assertFalse(self.controller.update(self.controller, True))
        self.lua.execute("objects.UniversalMinimapControlsActionMap=keys; objects.UniversalMinimapWheelActionMap=wheel")
        self.assertTrue(self.controller.update(self.controller, True))
        self.assertEqual(self.lua.globals().normal.pushes, 0)

    def test_reloaded_handles_are_replaced_and_old_maps_are_released(self):
        self.controller.update(self.controller, True)
        self.controller.setModifier(self.controller, True)
        self.lua.execute("newKeys=makeMap('UniversalMinimapControlsActionMap');newWheel=makeMap('UniversalMinimapWheelActionMap')")
        self.controller.update(self.controller, True)
        self.assertFalse(self.lua.globals()["keys"].onStack)
        self.assertFalse(self.lua.globals().wheel.onStack)
        self.assertTrue(self.lua.globals().newKeys.onStack)
        self.assertTrue(self.lua.globals().newWheel.onStack)

    def test_expiry_or_unload_releases_hold_and_never_reactivates_after_shutdown(self):
        self.controller.update(self.controller, True)
        self.controller.setModifier(self.controller, True)
        self.controller.update(self.controller, False)
        self.assertFalse(self.controller.held)
        self.assertFalse(self.lua.globals().wheel.onStack)
        self.controller.update(self.controller, True)
        self.assertFalse(self.lua.globals().wheel.onStack)
        self.controller.shutdown(self.controller)
        self.assertFalse(self.lua.globals()["keys"].onStack)
        self.assertFalse(self.controller.update(self.controller, True))

    def test_nonfinite_and_zero_wheel_values_cannot_change_zoom(self):
        self.controller.update(self.controller, True)
        self.controller.setModifier(self.controller, True)
        for value in (0, float("inf"), -float("inf"), float("nan"), "1"):
            self.assertFalse(self.controller.zoomWheel(self.controller, value))
        self.assertEqual(len(self.lua.globals().events), 0)

    def test_deleted_handles_are_tolerated_during_reload(self):
        self.controller.update(self.controller, True)
        self.controller.setModifier(self.controller, True)
        self.lua.execute("""
          keys.pop=function() error('deleted C++ handle') end
          wheel.pop=function() error('deleted C++ handle') end
          objects.UniversalMinimapControlsActionMap=nil
          objects.UniversalMinimapWheelActionMap=nil
        """)
        self.assertFalse(self.controller.update(self.controller, True))
        self.assertFalse(self.controller.held)
        self.lua.execute("makeMap('UniversalMinimapControlsActionMap'); makeMap('UniversalMinimapWheelActionMap')")
        self.assertTrue(self.controller.update(self.controller, True))
        self.assertFalse(self.controller.held)


@unittest.skipUnless((GAME / "lua/ge/extensions/core/input/bindings.lua").is_file(),
                     "Set BEAMNG_ROOT to validate against an installed engine")
class InstalledEngineImportTests(unittest.TestCase):
    """Run the installed game's real Lua importers with a read-only virtual FS.

    Engine source is read locally at test time and is not copied into the mod.
    These tests validate import/translation, not native C++ input dispatch.
    """

    def setUp(self):
        self.lua = LuaRuntime(unpack_returned_tuples=True)
        self.files = {
            "lua/ge/extensions/core/input/actions/universalMinimap.json": ACTIONS.read_text(),
            "settings/inputmaps/keyboard_universal_minimap.json": KEYBOARD.read_text(),
            "settings/inputmaps/mouse_universal_minimap.json": MOUSE.read_text(),
            "settings/inputmaps/keyboard.json": (GAME / "settings/inputmaps/keyboard.json").read_text(),
        }
        self.lua.globals().readFile = lambda path: self.files.get(path)
        # The installed stock keyboard includes a whole-line // comment.
        # JSON decoding is a fixture adapter; importer logic below is unmodified.
        self.decode = lambda value: json.loads("\n".join(line for line in value.splitlines()
                                                        if not line.lstrip().startswith("//")))
        self.lua.globals().decodeJson = lambda value: self.lua.table_from(self.decode(value), recursive=True)
        self.lua.execute("""
          package.loaded.utils={}
          package.loaded.json={decode=decodeJson}
          function jsonReadFile(path) return decodeJson(readFile(path)) end
          logs={}
          function log(level, tag, message) logs[#logs+1]={level,tag,message} end
          function dumps(value) return tostring(value) end
          function clamp(value, low, high) return math.min(high,math.max(low,value)) end
          function deepcopy(value)
            if type(value)~='table' then return value end
            local result={}
            for k,v in pairs(value) do result[k]=deepcopy(v) end
            return result
          end
          function tableMerge(target, value) for k,v in pairs(value) do target[k]=v end end
          function table.clear(value) for k in pairs(value) do value[k]=nil end end
          function string.startswith(value,prefix) return value:sub(1,#prefix)==prefix end
          function string.split(value,pattern) return {value:match(pattern)} end
          license={isAllowedActionsPath=function() return true end,isAllowedInputmapPath=function() return true end}
          core_input_categories={general={}}
          function vehiclesIterator() return function() end end
          be={getPlayerVehicleID=function() end}
          objects={}
          function ActionMap(name)
            local map={name=name,pushes=0}
            function map:push() self.pushes=self.pushes+1 end
            objects[name]=map
            return map
          end
          function ActionMapCommandContext() return {} end
          COMMAND_CONTEXT_TLUA=1
          scenetree={findObject=function(name) return objects[name] end}
          FS={findFiles=function(self,dir,mask)
            if dir=='lua/ge/extensions/core/input/actions/' then
              return {'lua/ge/extensions/core/input/actions/universalMinimap.json'}
            end
            if dir=='settings/inputmaps' then
              if mask:find('keyboard',1,true) then
                return {'settings/inputmaps/keyboard.json','settings/inputmaps/keyboard_universal_minimap.json'}
              end
              return {'settings/inputmaps/mouse_universal_minimap.json'}
            end
            return {}
          end}
        """)
        self.actions = self.lua.execute((GAME / "lua/ge/extensions/core/input/actions.lua").read_text())
        self.lua.globals().core_input_actions = self.actions

    def test_installed_action_importer_creates_only_unpushed_custom_maps(self):
        imported = self.actions.getActiveActions()
        self.assertEqual(set(imported.keys()), set(json.loads(ACTIONS.read_text())))
        maps = self.lua.globals().objects
        self.assertEqual(set(maps.keys()), {"UniversalMinimapControlsActionMap", "UniversalMinimapWheelActionMap"})
        self.assertEqual(sum(m.pushes for m in maps.values()), 0)
        for name in imported:
            ok, action_map, changed, change_cmd, down, down_cmd, up, up_cmd, relative, ctx, centered = self.actions.actionToCommands(name)
            self.assertTrue(ok)
            self.assertEqual(ctx.type, 1)
            self.assertFalse(relative)
            if name == "universalMinimap_zoomWheel":
                self.assertEqual(action_map, "UniversalMinimapWheel")
                self.assertTrue(changed)
                self.assertTrue(centered)
            else:
                self.assertEqual(action_map, "UniversalMinimapControls")
                self.assertTrue(down)
        self.assertEqual(len(self.lua.globals().logs), 0)

    def test_installed_binding_importer_merges_addon_with_stock_keyboard(self):
        self.actions.getActiveActions()
        # Preserve installed stock action names without loading every unrelated
        # vehicle/editor action file into this focused import fixture.
        self.lua.execute("core_input_actions.upgradeAction=function(action) return action end")
        source = (GAME / "lua/ge/extensions/core/input/bindings.lua").read_text()
        source = source.rsplit("return M", 1)[0] + """
          M.testPaths=getInputmapPaths
          M.testRead=readBindingsFromDisk
          return M
        """
        bindings = self.lua.execute(source)
        keyboard_paths = bindings.testPaths("keyboard0", "", "Keyboard", "fixture0000", None, "json")
        self.assertIn("settings/inputmaps/keyboard_universal_minimap.json", list(keyboard_paths.values()))
        imported = bindings.testRead(keyboard_paths, None, False)
        actual = {(b.control, b.action) for b in imported.bindings.values()}
        stock = self.decode(self.files["settings/inputmaps/keyboard.json"])
        self.assertEqual(len(imported.bindings), len(stock["bindings"]) + 3)
        self.assertIn(("2", "camera_2"), actual)
        for binding in json.loads(KEYBOARD.read_text())["bindings"]:
            self.assertIn((binding["control"], binding["action"]), actual)
        self.assertEqual(imported.displayName, stock["displayName"])
        mouse_paths = bindings.testPaths("mouse0", "", "Mouse", "fixture0000", None, "json")
        imported_mouse = bindings.testRead(mouse_paths, None, False)
        self.assertEqual(len(imported_mouse.bindings), 1)
        self.assertEqual(imported_mouse.bindings[1].filterType, 0)
        self.assertEqual(imported_mouse.bindings[1].control, "zaxis")
        self.assertEqual(len(self.lua.globals().logs), 0)


if __name__ == "__main__":
    unittest.main()
