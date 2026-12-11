"""LuaJIT tests of real detail extraction with controlled read-only engine APIs.

Run from a mod checkout: python -m unittest discover -s tests -p test_details.py -v
Dependency: python -m pip install --target .tools/lua-tests lupa
"""
from pathlib import Path
import sys
import unittest

HERE = Path(__file__).resolve().parent
STAGED = (HERE / "universalMinimapDetails.lua").exists()
ROOT = HERE.parents[1] if STAGED else HERE.parent
SOURCE = HERE / "universalMinimapDetails.lua" if STAGED else ROOT / "mod/lua/ge/extensions/universalMinimapDetails.lua"
sys.path.insert(0, str(ROOT / ".tools/lua-tests"))
from lupa.luajit21 import LuaRuntime


class DetailsTests(unittest.TestCase):
    def setUp(self):
        self.lua = LuaRuntime(unpack_returned_tuples=True)
        self.lua.execute("""
          info = {levelName='custom_map', spawnPoints={}}
          objects, classes, files = {}, {}, {}
          heightCalls = 0
          function vec3(x,y,z) return {x=x,y=y,z=z} end
          core_levels = {getLevelByName=function() return info end}
          FS = {fileExists=function(self,path) return files[path] == true end}
          scenetree = {
            findClassObjects=function(kind) return classes[kind] or {} end,
            findObject=function(name) return objects[name] end
          }
          function _tr(key, fallback) return key == 'spawn.harbor' and 'Harbor' or fallback end
          function addTerrain(name,x,y,width,height,z)
            classes.TerrainBlock = classes.TerrainBlock or {}
            table.insert(classes.TerrainBlock,name)
            local terrain = {
              getPosition=function() return {x=x,y=y,z=z or 0} end,
              getWorldBlockSize=function() return width end,
              getWorldBox=function() return {minExtents={x=x,y=y,z=-100},maxExtents={x=x+width,y=y+height,z=1000}} end,
              getHeight=function(self,p)
                heightCalls=heightCalls+1
                if self.heightFunction then return self.heightFunction(p) end
                return -20 + (p.x-x)*0.1 + (p.y-y)*0.05
              end
            }
            objects[name]=terrain
            return terrain
          end
          function addWater(name,z)
            classes.WaterPlane = classes.WaterPlane or {}
            table.insert(classes.WaterPlane,name)
            objects[name]={getPosition=function() return {x=0,y=0,z=z} end}
          end
          function addSpawn(name,x,y,z)
            objects[name]={getPosition=function() return {x=x,y=y,z=z} end}
            table.insert(info.spawnPoints,{objectname=name,translationId='spawn.harbor'})
          end
        """)
        self.module = self.lua.execute(SOURCE.read_text(encoding="utf-8"))

    def create(self):
        return self.module.create("custom_map")

    def finish(self, sampler, budget=512):
        for _ in range(3000):
            before = self.lua.globals().heightCalls
            result = sampler.step(sampler, budget)
            self.assertLessEqual(self.lua.globals().heightCalls - before, min(budget, 512))
            if result is not None:
                self.assertIsNone(sampler.step(sampler, budget), "completed detail packets are emitted only once")
                return result
        self.fail("sampler never completed")

    def test_authored_tiles_use_exact_top_left_world_coordinates_and_order(self):
        self.lua.execute("""
          files['/levels/custom_map/z.png']=true
          files['/levels/custom_map/a.jpg']=true
          info.minimap={
            {file='levels/custom_map/z.png',offset={1000,5000},size={512,2048}},
            {file='a.jpg',offset={-3000,700},size={1024,768}}
          }
        """)
        result = self.finish(self.create())
        self.assertEqual(len(result.tiles), 2)
        first, second = result.tiles[1], result.tiles[2]
        self.assertEqual(first.file, "/levels/custom_map/z.png")
        self.assertEqual((first.xMin, first.xMax, first.yMin, first.yMax), (1000, 1512, 2952, 5000))
        self.assertEqual(second.file, "/levels/custom_map/a.jpg")
        self.assertIsNone(result.terrain)

    def test_authored_imagery_is_retained_alongside_progressive_measured_terrain(self):
        self.lua.execute("""
          addTerrain('terrain',0,0,2048,2048,0)
          files['/levels/custom_map/map.png']=true
          info.minimap={{file='map.png',offset={0,2048},size={2048,2048}}}
        """)
        sampler = self.create()
        self.assertEqual(self.lua.globals().heightCalls, 0)
        self.assertIsNone(sampler.step(sampler, 17))
        self.assertLessEqual(self.lua.globals().heightCalls, 17)
        result = self.finish(sampler)
        self.assertEqual(len(result.tiles), 1)
        self.assertEqual(result.tiles[1].file, "/levels/custom_map/map.png")
        self.assertIsNotNone(result.terrain)
        self.assertEqual(len(result.terrain.heights), 129 * 129)
        self.assertGreater(self.lua.globals().heightCalls, 0)

    def test_terrain_image_fallback_matches_beamng_block_size_and_position(self):
        self.lua.execute("""
          local terrain=addTerrain('terrain',17000,-9000,4096,4096,123)
          terrain.minimapImage='levels/custom_map/terrain.PNG'
          files['/levels/custom_map/terrain.PNG']=true
        """)
        result = self.finish(self.create())
        tile = result.tiles[1]
        self.assertEqual((tile.xMin, tile.xMax, tile.yMin, tile.yMax), (17000,21096,-9000,-4904))
        self.assertIsNotNone(result.terrain)
        self.assertGreater(self.lua.globals().heightCalls, 0)

    def test_authored_imagery_survives_unusable_terrain_as_a_fallback(self):
        self.lua.execute("""
          local terrain=addTerrain('terrain',0,0,128,128,0)
          terrain.heightFunction=function() return nil end
          terrain.minimapImage='levels/custom_map/terrain.png'
          files['/levels/custom_map/terrain.png']=true
        """)
        result = self.finish(self.create())
        self.assertIsNone(result.terrain)
        self.assertEqual(len(result.tiles), 1)
        self.assertEqual(result.tiles[1].file, "/levels/custom_map/terrain.png")

    def test_unusable_external_and_missing_textures_fall_back_to_actual_heights(self):
        self.lua.execute("""
          addTerrain('terrain',0,0,128,128,0)
          info.minimap={}
          for _,name in ipairs({'https://bad/map.png','../outside.png','map.dds','missing.png','file:C:/map.png'}) do
            table.insert(info.minimap,{file=name,offset={0,128},size={128,128}})
          end
        """)
        result = self.finish(self.create())
        self.assertEqual(len(result.tiles), 0)
        self.assertIsNotNone(result.terrain)
        self.assertGreater(self.lua.globals().heightCalls, 0)

    def test_height_scan_is_progressive_bounded_and_uses_world_coordinates(self):
        self.lua.execute("addTerrain('terrain',17000,-9000,1280,640,123)")
        sampler = self.create()
        self.assertEqual(self.lua.globals().heightCalls, 0)
        self.assertIsNone(sampler.step(sampler, 17))
        self.assertLessEqual(self.lua.globals().heightCalls, 17)
        grid = self.finish(sampler, 128).terrain
        self.assertEqual((grid.xMin, grid.xMax, grid.yMin, grid.yMax), (17000,18280,-9000,-8360))
        self.assertEqual((grid.cols, grid.rows), (129,65))
        self.assertEqual(len(grid.heights), grid.cols*grid.rows)
        self.assertEqual(grid.heights[1], -20, "world height must not get an extra terrain Z offset")
        self.assertAlmostEqual(grid.heights[2], -19)
        self.assertAlmostEqual(grid.heights[grid.cols+1], -19.5)
        self.assertAlmostEqual(grid.heights[len(grid.heights)], 140, delta=0.0001)

    def test_missing_height_samples_remain_false_and_negative_values_are_retained(self):
        self.lua.execute("""
          local terrain=addTerrain('terrain',0,0,128,128,0)
          terrain.heightFunction=function(p) if p.x<64 then return nil else return -5 end end
        """)
        grid = self.finish(self.create()).terrain
        self.assertIs(grid.heights[1], False)
        self.assertEqual(grid.heights[100], -5)
        self.assertEqual(len(grid.heights), grid.cols*grid.rows)

    def test_no_terrain_or_all_missing_heights_does_not_fabricate_a_flat_map(self):
        result = self.finish(self.create())
        self.assertIsNone(result.terrain)
        self.assertEqual(len(result.tiles), 0)
        self.lua.execute("local t=addTerrain('terrain',0,0,128,128,0);t.heightFunction=function() return nil end")
        result = self.finish(self.create())
        self.assertIsNone(result.terrain)

    def test_overlapping_terrain_blocks_use_highest_real_surface_with_bounded_work(self):
        self.lua.execute("""
          local a=addTerrain('a',0,0,128,128,0);a.heightFunction=function() return -5 end
          local b=addTerrain('b',0,0,128,128,0);b.heightFunction=function() return 10 end
        """)
        grid = self.finish(self.create(), 64).terrain
        self.assertEqual(grid.heights[1], 10)
        self.assertEqual(grid.heights[len(grid.heights)], 10)

    def test_huge_terrain_extent_has_finite_sample_count_and_arbitrary_origin(self):
        self.lua.execute("addTerrain('terrain',100000,-500000,64000,32000,0)")
        grid = self.finish(self.create()).terrain
        self.assertLessEqual(len(grid.heights),129*129)
        self.assertEqual((grid.xMin,grid.yMin,grid.xMax,grid.yMax),(100000,-500000,164000,-468000))

    def test_spawn_markers_use_actual_objects_translations_and_deduplicate(self):
        self.lua.execute("""
          addSpawn('spawn_harbor',100,200,-5)
          table.insert(info.spawnPoints,info.spawnPoints[1])
          table.insert(info.spawnPoints,{objectname='missing_object'})
        """)
        pois = self.finish(self.create()).pois
        self.assertEqual(len(pois),1)
        self.assertEqual((pois[1].x,pois[1].y,pois[1].z),(100,200,-5))
        self.assertEqual(pois[1].label,'Harbor')
        self.assertEqual(pois[1].kind,'spawn')

    def test_career_undiscovered_spawn_points_remain_hidden(self):
        self.lua.execute("""
          addSpawn('spawn_harbor',100,200,0)
          career_career={isActive=function() return true end}
          career_modules_spawnPoints={isSpawnPointDiscovered=function() return false end}
        """)
        self.assertEqual(len(self.finish(self.create()).pois),0)

    def test_only_single_actual_water_plane_supplies_ocean_height(self):
        self.lua.execute("addTerrain('terrain',0,0,128,128,0);addWater('ocean',-3)")
        self.assertEqual(self.finish(self.create()).terrain.waterLevel,-3)
        self.lua.execute("addWater('other_plane',10)")
        self.assertIsNone(self.finish(self.create()).terrain.waterLevel)

    def test_optional_engine_interfaces_may_be_unavailable(self):
        self.lua.execute("core_levels=nil;scenetree=nil;FS=nil")
        result=self.finish(self.create())
        self.assertEqual(len(result.tiles),0)
        self.assertEqual(len(result.pois),0)
        self.assertIsNone(result.terrain)


if __name__ == '__main__':
    unittest.main()
