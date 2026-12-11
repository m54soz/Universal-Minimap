"""Execute the actual GE extension in LuaJIT with controlled engine interfaces.

Install test-only dependency: python -m pip install --target .tools/lua-tests lupa
Run: python -m unittest discover -s tests -p test_lua_bridge.py -v
"""
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".tools" / "lua-tests"))
try:
    from lupa.luajit21 import LuaRuntime
except ImportError as exc:
    raise SystemExit("LuaJIT tests require lupa: python -m pip install --target .tools/lua-tests lupa") from exc


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.lua = LuaRuntime(unpack_returned_tuples=True)
        self.lua.execute("""
            level = 'test_map'
            events = {}
            graphReads = 0
            graph = {nodes = {}}
            map = {objects = {}, getMap = function() graphReads = graphReads + 1; return graph end}
            getCurrentLevelIdentifier = function() return level end
            getMissionFilename = function() return '/levels/' .. level .. '/main.level.json' end
            guihooks = {trigger = function(name, payload) events[#events+1] = {name=name, data=payload} end}
            playerId = 7
            playerVehicle = {
              getPositionXYZ = function() return 100, 200, 3 end,
              getDirectionVectorXYZ = function() return 1, 0, 0 end,
              getVelocityXYZ = function() return 3, 4, 0 end
            }
            be = {getPlayerVehicleID = function() return playerId end,
                  getPlayerVehicle = function() return playerVehicle end}
            scenetree = {findClassObjects = function() return {} end, findObject = function() end}
            function lineGraph(count)
              graph = {nodes={}}
              for i=1,count+1 do graph.nodes[i]={pos={x=i*10,y=10,z=0},radius=3,links={}} end
              for i=1,count do
                graph.nodes[i].links[i+1]={drivability=1}
                graph.nodes[i+1].links[i]={drivability=1}
              end
            end
            function lastEvent(name)
              for i=#events,1,-1 do if events[i].name==name then return events[i].data end end
            end
            function eventCount(name)
              local n=0
              for _,e in ipairs(events) do if e.name==name then n=n+1 end end
              return n
            end
        """)
        self.mod = self.lua.execute((ROOT / "mod/lua/ge/extensions/universalMinimap.lua").read_text())
        self.lua.globals().extension = self.mod
        self.mod.onExtensionLoaded()

    def start(self):
        self.mod.subscribe("test-client")
        self.mod.onUpdate(0.1)

    def event(self, name):
        return self.lua.globals().lastEvent(name)

    def test_graph_deduplicates_and_hides_edges(self):
        self.lua.execute("""
          lineGraph(3)
          graph.nodes[2].links[3].hiddenInNavi = true
          graph.nodes[3].links[2].hiddenInNavi = true
          graph.nodes[1].links[999] = {drivability=1}
        """)
        self.start()
        payload = self.event("UMinimapMap")
        self.assertEqual(payload["source"], "navgraph")
        self.assertEqual(payload["roadCount"], 2)
        self.assertEqual(len(payload["roads"]), 2)
        self.assertEqual(payload["roads"][1][5], 6)

    def test_chunking_preserves_all_disconnected_edges(self):
        self.lua.execute("lineGraph(4501)")
        self.start()
        first = self.event("UMinimapMap")
        self.assertEqual((first["part"], first["parts"], len(first["roads"])), (1, 3, 2000))
        self.mod.onUpdate(0.016)
        second = self.event("UMinimapMap")
        self.mod.onUpdate(0.016)
        third = self.event("UMinimapMap")
        self.assertEqual((second["part"], len(second["roads"])), (2, 2000))
        self.assertEqual((third["part"], len(third["roads"])), (3, 501))
        self.assertEqual(first["revision"], third["revision"])

    def test_frame_reports_live_vehicle_and_route(self):
        self.lua.execute("""
          lineGraph(1)
          map.objects = {
            [7]={pos={x=100,y=200},dirVec={x=1,y=0}},
            [8]={pos={x=120,y=220},dirVec={x=0,y=1},active=true},
            [9]={pos={x=9000,y=9000},dirVec={x=0,y=1},active=true}
          }
          core_groundMarkers={routePlanner={path={
            {pos={x=100,y=200},distToTarget=123.5}, {pos={x=200,y=300},distToTarget=0}
          }}}
        """)
        self.start()
        frame = self.event("UMinimapFrame")
        player = frame["player"]
        self.assertEqual((player["x"], player["y"], player["dx"], player["dy"]), (100, 200, 1, 0))
        self.assertEqual((player["speed"], player["mode"]), (5, "vehicle"))
        self.assertEqual(len(frame["vehicles"]), 1)
        self.assertEqual(frame["vehicles"][1]["id"], 8)
        self.assertEqual((len(frame["route"]), frame["routeDistance"]), (2, 123.5))

    def test_heartbeat_does_not_rebuild_and_expiry_stops_work(self):
        self.lua.execute("lineGraph(2)")
        self.start()
        self.mod.onUpdate(4.9)
        self.mod.subscribe("test-client")
        self.mod.onUpdate(4.9)
        self.assertEqual(self.lua.globals().graphReads, 1)
        before = self.lua.globals().eventCount("UMinimapFrame")
        self.mod.onUpdate(16)
        self.assertEqual(self.lua.globals().eventCount("UMinimapFrame"), before)
        self.mod.onNavgraphReloaded()
        self.mod.onUpdate(1)
        self.assertEqual(self.lua.globals().graphReads, 1)

    def test_switch_map_and_end_clear_stale_data(self):
        self.lua.execute("lineGraph(2)")
        self.start()
        old_revision = self.event("UMinimapMap")["revision"]
        self.lua.execute("level='new_map'; lineGraph(1)")
        self.mod.onUpdate(0.6)
        self.assertEqual(self.event("UMinimapMap")["level"], "new_map")
        self.assertGreater(self.event("UMinimapMap")["revision"], old_revision)
        self.mod.onClientEndMission()
        self.mod.onUpdate(0.6)  # old level ID may linger during unloading
        self.assertEqual(self.event("UMinimapMap")["level"], "")
        self.assertIsNone(self.event("UMinimapFrame")["player"])
        self.mod.onClientStartMission()
        self.mod.onUpdate(0.1)
        self.assertEqual(self.event("UMinimapMap")["level"], "new_map")

    def test_navgraph_reload_and_manual_refresh_rebuild(self):
        self.lua.execute("lineGraph(1)")
        self.start()
        self.lua.execute("lineGraph(3)")
        self.mod.onNavgraphReloaded()
        self.mod.onUpdate(0.1)
        self.assertEqual(self.event("UMinimapMap")["roadCount"], 3)
        self.lua.execute("lineGraph(4)")
        self.mod.requestMap("test-client")
        self.mod.onUpdate(0.1)
        self.assertEqual(self.event("UMinimapMap")["roadCount"], 4)

    def test_decal_fallback_keeps_curved_samples_and_hidden_filter(self):
        self.lua.execute("""
          local positions={{x=0,y=0},{x=10,y=10},{x=20,y=0}}
          local visible={drivability=0.5,getEdgeCount=function() return 3 end,
            getMiddleEdgePosition=function(self,i) return positions[i+1] end}
          local hidden={hiddenInNavi=true,getNodeCount=function() error('must not read hidden') end}
          scenetree.findClassObjects=function() return {'road','hidden','broken'} end
          scenetree.findObject=function(id) if id=='road' then return visible elseif id=='hidden' then return hidden end end
        """)
        self.start()
        payload = self.event("UMinimapMap")
        self.assertEqual((payload["source"], payload["roadCount"]), ("decalRoads", 2))
        self.assertEqual(payload["roads"][1][4], 10)
        self.assertEqual(payload["roads"][2][2], 10)

    def test_empty_graph_has_bounded_retries_then_can_recover(self):
        self.start()
        for _ in range(30):
            self.mod.subscribe("test-client")
            self.mod.onUpdate(1)
        self.assertEqual(self.lua.globals().graphReads, 6)
        self.assertEqual(self.event("UMinimapMap")["status"], "no-roads")
        self.lua.execute("lineGraph(1)")
        self.mod.onNavgraphReloaded()
        self.mod.onUpdate(0.1)
        self.assertEqual(self.event("UMinimapMap")["source"], "navgraph")

    def test_walking_and_camera_fallbacks(self):
        self.lua.execute("""
          gameplay_walk={isWalking=function() return true end,getPosXYZ=function() return 20,30,1 end}
          core_camera={getForwardXYZ=function() return 0,-1,0 end,getPositionXYZ=function() return 40,50,10 end}
        """)
        self.start()
        self.assertEqual(self.event("UMinimapFrame")["player"]["mode"], "walk")
        self.assertEqual(self.event("UMinimapFrame")["player"]["dy"], -1)
        self.lua.execute("playerVehicle=nil; playerId=nil; gameplay_walk=nil")
        self.mod.onUpdate(0.1)
        self.assertEqual(self.event("UMinimapFrame")["player"]["mode"], "camera")
        self.assertEqual(self.event("UMinimapFrame")["player"]["x"], 40)

    def test_zero_direction_and_missing_player_are_safe(self):
        self.lua.execute("playerVehicle.getDirectionVectorXYZ=function() return 0,0,1 end")
        self.start()
        self.assertEqual(self.event("UMinimapFrame")["player"]["dy"], 1)
        self.lua.execute("playerVehicle=nil; playerId=nil")
        self.mod.onUpdate(0.1)
        self.assertIsNone(self.event("UMinimapFrame")["player"])
        self.assertEqual(self.event("UMinimapFrame")["status"], "no-player")

    def test_camera_bearing_is_independent_of_vehicle_heading_and_position(self):
        self.lua.execute("core_camera={getForwardXYZ=function() return 0,0.6,-0.8 end}")
        self.start()
        player = self.event("UMinimapFrame")["player"]
        self.assertEqual((player.x, player.y, player.dx, player.dy), (100, 200, 1, 0))
        self.assertEqual((player.cameraDx, player.cameraDy), (0, 1))
        self.lua.execute("core_camera.getForwardXYZ=function() return -1,0,0 end")
        self.mod.onUpdate(0.04)
        player = self.event("UMinimapFrame")["player"]
        self.assertEqual((player.dx, player.dy), (1, 0))
        self.assertEqual((player.cameraDx, player.cameraDy), (-1, 0))

    def test_vertical_camera_retains_last_stable_yaw_until_level_changes(self):
        self.lua.execute("core_camera={getForwardXYZ=function() return 0,-1,0 end}")
        self.start()
        self.lua.execute("core_camera.getForwardXYZ=function() return 0,0,-1 end")
        self.mod.onUpdate(0.04)
        player = self.event("UMinimapFrame")["player"]
        self.assertEqual((player.cameraDx, player.cameraDy), (0, -1))
        self.lua.execute("level='another-map'")
        self.mod.onClientStartMission()
        self.mod.onUpdate(0.04)
        player = self.event("UMinimapFrame")["player"]
        self.assertEqual((player.cameraDx, player.cameraDy), (1, 0))

    def test_camera_vector_fallback_is_normalized_and_missing_api_uses_vehicle(self):
        self.start()
        player = self.event("UMinimapFrame")["player"]
        self.assertEqual((player.cameraDx, player.cameraDy), (1, 0))
        self.lua.execute("core_camera={getForwardXYZ=function() error('unavailable') end,getForward=function() return {x=3,y=4,z=9} end}")
        self.mod.onUpdate(0.04)
        player = self.event("UMinimapFrame")["player"]
        self.assertAlmostEqual(player.cameraDx, 0.6)
        self.assertAlmostEqual(player.cameraDy, 0.8)

    def test_pose_updates_at_30hz_without_tripling_route_and_traffic_packets(self):
        self.start()
        self.lua.execute("events={}")
        for _ in range(60):
            self.mod.onUpdate(1 / 60)
        frames = [event.data for event in self.lua.globals().events.values() if event.name == "UMinimapFrame"]
        detailed = [frame for frame in frames if frame.route is not None]
        self.assertEqual(len(frames), 30)
        self.assertEqual(len(detailed), 10)
        self.assertTrue(all(frame.player is not None for frame in frames))
        self.assertTrue(all(frame.vehicles is not None for frame in detailed))
        self.assertTrue(all(frame.vehicles is None for frame in frames if frame.route is None))
        self.lua.execute("playerVehicle=nil; playerId=nil")
        self.mod.onUpdate(1 / 30)
        cleared = self.event("UMinimapFrame")
        self.assertIsNone(cleared.player)
        self.assertEqual(len(cleared.route), 0)
        self.assertEqual(len(cleared.vehicles), 0)

    def test_vehicle_markers_are_nearest_bounded_subset(self):
        self.lua.execute("""
          for i=1,200 do map.objects[1000+i]={pos={x=100+i,y=200},dirVec={x=0,y=1},active=true} end
        """)
        self.start()
        vehicles = self.event("UMinimapFrame")["vehicles"]
        self.assertEqual(len(vehicles), 128)
        self.assertEqual(vehicles[1]["id"], 1001)
        self.assertEqual(vehicles[128]["id"], 1128)

    def test_no_listener_means_no_graph_reads_or_ui_work(self):
        self.mod.onUpdate(10)
        self.assertEqual(self.lua.globals().graphReads, 0)
        self.assertEqual(len(self.lua.globals().events), 0)
        self.assertFalse(self.mod.subscribe(""))
        self.assertFalse(self.mod.subscribe("x" * 129))
        self.start()
        self.mod.unsubscribe("test-client")
        before = len(self.lua.globals().events)
        self.mod.onUpdate(1)
        self.assertEqual(len(self.lua.globals().events), before)

    def test_session_is_stable_and_changes_on_hot_reload_even_same_tick(self):
        self.lua.execute("lineGraph(1)")
        self.start()
        first = self.event("UMinimapMap")["session"]
        self.assertIsInstance(first, str)
        self.assertEqual(self.event("UMinimapFrame")["session"], first)
        self.mod.requestMap("test-client")
        self.mod.onUpdate(0.1)
        self.assertEqual(self.event("UMinimapMap")["session"], first)
        self.lua.execute("os.time=function() return 123456 end; os.clock=function() return 1.25 end")
        sessions = []
        for _ in range(2):
            module = self.lua.execute((ROOT / "mod/lua/ge/extensions/universalMinimap.lua").read_text())
            module.onExtensionLoaded()
            module.subscribe("test-client")
            module.onUpdate(0.1)
            sessions.append(self.event("UMinimapMap")["session"])
            self.assertEqual(self.event("UMinimapFrame")["session"], sessions[-1])
        self.assertNotEqual(sessions[0], sessions[1])
        self.assertNotIn(first, sessions)

    def test_deleted_vehicle_field_lookup_falls_back_safely(self):
        self.lua.execute("""
          playerVehicle=setmetatable({}, {__index=function() error('deleted engine object') end})
          core_camera={getPositionXYZ=function() return 40,50,10 end,getForwardXYZ=function() return 0,1,0 end}
        """)
        self.start()
        self.assertEqual(self.event("UMinimapFrame")["player"]["mode"], "camera")
        self.assertEqual(self.event("UMinimapFrame")["player"]["x"], 40)

    def test_duplicate_mission_end_does_not_restore_unloading_map(self):
        self.lua.execute("lineGraph(1)")
        self.start()
        self.mod.onClientEndMission()
        self.mod.onClientEndMission()
        self.mod.onUpdate(0.6)
        self.assertEqual(self.event("UMinimapMap")["level"], "")
        self.assertIsNone(self.event("UMinimapFrame")["player"])

    def test_malformed_graph_entries_do_not_hide_valid_roads(self):
        self.lua.execute("""
          lineGraph(1)
          graph.nodes[3] = 17
          graph.nodes[4] = {pos=42,links={}}
          graph.nodes[1].links[3]={drivability=1}
          graph.nodes[1].links[4]={drivability=1}
          map.objects[888] = 42
        """)
        self.start()
        self.assertEqual(self.event("UMinimapMap")["roadCount"], 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
