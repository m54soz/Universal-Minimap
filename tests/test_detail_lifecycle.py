"""Actual bridge + actual detail module integration in a controlled LuaJIT VM.

This intentionally uses package.path rather than replacing the detail module
with a mock, so require failures and lifecycle integration remain observable.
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


class DetailLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.lua = LuaRuntime(unpack_returned_tuples=True)
        self.lua.globals().mod_lua_path = (ROOT / "mod/lua").as_posix()
        self.lua.execute("""
            package.path = mod_lua_path .. '/?.lua;' .. package.path
            level = 'alpha'
            events, samples = {}, {alpha = 0, beta = 0}
            vec3 = function(x, y, z) return {x=x, y=y, z=z} end
            function terrainObject(name, originX, originY, offset)
              return {
                getPosition=function() return vec3(originX, originY, 0) end,
                getWorldBlockSize=function() return 4096 end,
                getWorldBox=function() return {minExtents=vec3(originX, originY, -100), maxExtents=vec3(originX+4096, originY+4096, 500)} end,
                getHeight=function(self, p)
                  samples[name] = samples[name] + 1
                  return offset + (p.x-originX)*0.01 + (p.y-originY)*0.005
                end
              }
            end
            terrainA = terrainObject('alpha', 5000, -8000, -40)
            terrainB = terrainObject('beta', -14000, 12000, 120)
            scenetree = {
              findClassObjects=function(class)
                if class == 'TerrainBlock' then return {level == 'beta' and 'terrain-beta' or 'terrain-alpha'} end
                return {}
              end,
              findObject=function(name)
                if name == 'terrain-alpha' then return terrainA end
                if name == 'terrain-beta' then return terrainB end
              end
            }
            FS = {fileExists=function() return false end}
            core_levels = {getLevelByName=function() return {levelName=level} end}
            getCurrentLevelIdentifier=function() return level end
            getMissionFilename=function() return '/levels/'..level..'/main.level.json' end
            guihooks={trigger=function(name, data) events[#events+1]={name=name,data=data} end}
            map={objects={}, getMap=function() return {nodes={
              a={pos=vec3(0,0,0),radius=3,links={b={drivability=1}}},
              b={pos=vec3(10,0,0),radius=3,links={a={drivability=1}}}
            }} end}
            function lastEvent(name)
              for i=#events,1,-1 do if events[i].name==name then return events[i].data end end
            end
            function eventCount(name)
              local n=0
              for _,event in ipairs(events) do if event.name==name then n=n+1 end end
              return n
            end
        """)
        self.mod = self.lua.execute((ROOT / "mod/lua/ge/extensions/universalMinimap.lua").read_text(encoding="utf-8"))
        self.mod.onExtensionLoaded()

    def event(self, name):
        return self.lua.globals().lastEvent(name)

    def sample_count(self, level="alpha"):
        return self.lua.globals().samples[level]

    def start(self):
        self.mod.subscribe("detail-observer")
        self.mod.onUpdate(0.016)

    def finish_details(self):
        for _ in range(150):
            self.mod.onUpdate(0.016)
            data = self.event("UMinimapDetails")
            if data is not None:
                return data
        self.fail("actual detail module did not publish within 150 updates")

    def test_actual_modules_publish_details_with_road_identity_without_player(self):
        self.start()
        self.assertIsNone(self.event("UMinimapDetails"), "terrain sampling should not run synchronously")
        data = self.finish_details()
        roads = self.event("UMinimapMap")
        frame = self.event("UMinimapFrame")
        for field in ("session", "level", "revision"):
            self.assertEqual(data[field], roads[field])
            self.assertEqual(data[field], frame[field])
        self.assertIsNone(frame["player"])
        terrain = data["details"]["terrain"]
        self.assertEqual((terrain["xMin"], terrain["yMin"]), (5000, -8000))
        self.assertEqual(len(terrain["heights"]), 129 * 129)
        self.assertEqual(terrain["heights"][1], -40)

    def test_sampling_budget_is_bounded_per_update(self):
        self.start()
        self.assertGreater(self.sample_count(), 0)
        for _ in range(8):
            before = self.sample_count()
            self.mod.onUpdate(0.016)
            self.assertLessEqual(self.sample_count() - before, 512)
        self.assertIsNone(self.event("UMinimapDetails"))

    def test_new_subscriber_receives_cached_details_without_resampling(self):
        self.start()
        first = self.finish_details()
        before = self.sample_count()
        self.lua.execute("events = {}")
        self.mod.subscribe("second-observer")
        self.mod.onUpdate(0.016)
        replay = self.event("UMinimapDetails")
        self.assertIsNotNone(replay)
        self.assertEqual(replay["revision"], first["revision"])
        self.assertEqual(replay["session"], first["session"])
        self.assertEqual(self.sample_count(), before)

    def test_map_change_cancels_old_sampler_and_publishes_only_new_terrain(self):
        self.start()
        for _ in range(5):
            self.mod.onUpdate(0.016)
        old_count = self.sample_count()
        old_revision = self.event("UMinimapMap")["revision"]
        self.lua.execute("level='beta'; events={}")
        self.mod.onClientStartMission()
        data = self.finish_details()
        self.assertEqual(data["level"], "beta")
        self.assertGreater(data["revision"], old_revision)
        self.assertEqual(self.sample_count("alpha"), old_count)
        self.assertEqual(data["details"]["terrain"]["xMin"], -14000)
        self.assertEqual(data["details"]["terrain"]["heights"][1], 120)

    def test_mission_end_stops_sampling_before_old_details_can_publish(self):
        self.start()
        for _ in range(5):
            self.mod.onUpdate(0.016)
        old_count = self.sample_count()
        self.mod.onClientEndMission()
        for _ in range(100):
            self.mod.onUpdate(0.016)
        self.assertEqual(self.sample_count(), old_count)
        self.assertIsNone(self.event("UMinimapDetails"))
        self.assertEqual(self.event("UMinimapMap")["level"], "")

    def test_detail_sampler_does_no_work_without_active_subscribers(self):
        for _ in range(20):
            self.mod.onUpdate(0.1)
        self.assertEqual(self.sample_count(), 0)
        self.start()
        before = self.sample_count()
        self.assertGreater(before, 0)
        self.mod.unsubscribe("detail-observer")
        for _ in range(100):
            self.mod.onUpdate(0.1)
        self.assertEqual(self.sample_count(), before)
        self.assertIsNone(self.event("UMinimapDetails"))


if __name__ == "__main__":
    unittest.main()
