"""LuaJIT checks for native road samples, boundaries, elevation, and conservative merging."""
from pathlib import Path
import os
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".tools" / "lua-tests"))
from lupa.luajit21 import LuaRuntime

SOURCE = Path(os.environ.get("UNIVERSAL_MINIMAP_LUA", ROOT / "mod/lua/ge/extensions/universalMinimap.lua"))


class RoadGeometryTests(unittest.TestCase):
    def setUp(self):
        self.lua = LuaRuntime(unpack_returned_tuples=True)
        self.lua.execute("""
          events={}; graph={nodes={}}; objectNames={DecalRoad={},MeshRoad={}}; objects={}; nextId=0
          getCurrentLevelIdentifier=function() return 'test_map' end
          map={objects={},getMap=function() return graph end}
          guihooks={trigger=function(name,data) if name=='UMinimapMap' then events[#events+1]=data end end}
          scenetree={findClassObjects=function(class) return objectNames[class] or {} end,
            findObject=function(name) return objects[name] end}
          function addNav(a,b,width,settings)
            nextId=nextId+2; local id1,id2=nextId-1,nextId
            local link=settings or {drivability=1}
            graph.nodes[id1]={pos=a,radius=(width or 6)*0.5,links={[id2]=link}}
            graph.nodes[id2]={pos=b,radius=(width or 6)*0.5,links={[id1]=link}}
            return link,id1,id2
          end
          function addSurface(name,class,points,widths,settings)
            local road=settings or {}; road.drivability=road.drivability or 1
            road.getEdgeCount=function() return #points end
            local scratch={}
            local function result(p)
              if not p then return nil end
              if road.reuseVector then scratch.x,scratch.y,scratch.z=p.x,p.y,p.z or 0; return scratch end
              return p
            end
            local function center(self,i) return result(points[i+1]) end
            local function boundary(self,i,side)
              local p=points[i+1]; if not p then return nil end
              local exact=side==1 and p.left or p.right
              if exact then return result(exact) end
              return result({x=p.x,y=p.y+side*(widths[i+1] or 6)*0.5,z=p.z or 0})
            end
            if class=='MeshRoad' then
              road.getTopMiddleEdgePosition=center
              road.getTopLeftEdgePosition=function(self,i) return boundary(self,i,1) end
              road.getTopRightEdgePosition=function(self,i) return boundary(self,i,-1) end
            else
              road.getMiddleEdgePosition=center
              road.getLeftEdgePosition=function(self,i) return boundary(self,i,1) end
              road.getRightEdgePosition=function(self,i) return boundary(self,i,-1) end
            end
            objectNames[class][#objectNames[class]+1]=name; objects[name]=road
            return road
          end
        """)
        self.mod = self.lua.execute(SOURCE.read_text())
        self.mod.onExtensionLoaded()

    def load(self, setup):
        self.lua.execute(setup)
        self.mod.subscribe("road-test")
        self.mod.onUpdate(0.1)
        return self.lua.globals().events[1]

    def assert_stats(self, data):
        s = data["roadStats"]
        self.assertEqual(s["navgraphInput"], s["navgraphSegments"] + s["removedDuplicates"])
        self.assertEqual(s["surfaceInput"], s["surfaceSegments"] + s["removedSurfaceDuplicates"])
        self.assertEqual(s["surfaceSegments"], s["decalSegments"] + s["meshSegments"])
        self.assertEqual(data["roadCount"], s["surfaceSegments"] + s["navgraphSegments"])

    def test_real_curved_samples_replace_nearby_simplified_graph(self):
        data = self.load("""
          addSurface('curve','DecalRoad',{{x=0,y=0,z=2},{x=5,y=0.3,z=3},{x=10,y=0,z=4}},{6,8,10})
          addNav({x=0,y=0,z=2},{x=10,y=0,z=4},6)
        """)
        self.assertEqual(data["roadCount"], 2)
        self.assertEqual(data["roads"][1][4], 0.3)
        self.assertEqual(data["roadStats"]["removedDuplicates"], 1)
        self.assert_stats(data)

    def test_copy_shared_native_vector_and_exact_asymmetric_boundaries(self):
        data = self.load("""
          addSurface('scratch','DecalRoad',{
            {x=100,y=200,z=3,left={x=99,y=204,z=4},right={x=101,y=198,z=3}},
            {x=110,y=205,z=4,left={x=108,y=210,z=5},right={x=112,y=202,z=4}}
          },{6,8},{reuseVector=true})
        """)
        edge = data["roads"][1]
        self.assertEqual([edge[i] for i in range(1, 5)], [100, 200, 110, 205])
        self.assertEqual([edge[i] for i in range(7, 9)], [3, 4])
        self.assertEqual([edge[i] for i in range(11, 19)], [99, 204, 101, 198, 108, 210, 112, 202])
        self.assertAlmostEqual(edge[5], 40 ** 0.5)
        self.assertAlmostEqual(edge[9], 80 ** 0.5)

    def test_crossing_connector_kept(self):
        data = self.load("""
          addSurface('eastwest','DecalRoad',{{x=-20,y=0,z=0},{x=20,y=0,z=0}},{6,6})
          addNav({x=0,y=-10,z=0},{x=0,y=10,z=0},6)
        """)
        self.assertEqual((data["roadCount"], data["source"]), (2, "hybrid"))
        self.assertEqual(data["roadStats"]["navgraphSegments"], 1)
        self.assert_stats(data)

    def test_overpass_and_grade_separated_ramp_kept(self):
        data = self.load("""
          addSurface('lower','DecalRoad',{{x=0,y=0,z=0},{x=20,y=0,z=0}},{6,6})
          addNav({x=0,y=0,z=5},{x=20,y=0,z=5},6)
          addNav({x=0,y=0,z=0},{x=20,y=0,z=5},6)
        """)
        self.assertEqual(data["roadStats"]["navgraphSegments"], 2)
        self.assertEqual(data["roadCount"], 3)
        self.assert_stats(data)

    def test_parallel_carriageway_kept(self):
        data = self.load("""
          addSurface('main','DecalRoad',{{x=0,y=0,z=0},{x=20,y=0,z=0}},{6,6})
          addNav({x=0,y=4,z=0},{x=20,y=4,z=0},6)
        """)
        self.assertEqual(data["roadStats"]["navgraphSegments"], 1)

    def test_partial_coverage_and_real_gap_do_not_delete_connector(self):
        data = self.load("""
          addSurface('left','DecalRoad',{{x=0,y=0,z=0},{x=5,y=0,z=0}},{6,6})
          addSurface('right','DecalRoad',{{x=15,y=0,z=0},{x=20,y=0,z=0}},{6,6})
          addNav({x=0,y=0,z=0},{x=20,y=0,z=0},6)
        """)
        self.assertEqual(data["roadStats"]["removedDuplicates"], 0)
        self.assertEqual(data["roadCount"], 3)

    def test_hairpin_endpoints_do_not_justify_guessing_source_identity(self):
        data = self.load("""
          addSurface('hairpin','DecalRoad',{{x=0,y=0,z=0},{x=0,y=10,z=0},{x=10,y=10,z=0},{x=10,y=0,z=0}},{6,6,6,6})
          addNav({x=0,y=0,z=0},{x=10,y=0,z=0},6)
        """)
        self.assertEqual(data["roadStats"]["navgraphSegments"], 1)
        self.assertEqual(data["roadStats"]["surfaceSegments"], 3)

    def test_mesh_true_top_slices_and_surface_duplicate_suppression(self):
        data = self.load("""
          addSurface('deck','MeshRoad',{{x=0,y=0,z=6},{x=10,y=0,z=6}},{8,8})
          addSurface('asphalt','DecalRoad',{{x=0,y=0,z=6},{x=10,y=0,z=6}},{8,8})
          addSurface('separateBridge','MeshRoad',{{x=0,y=0,z=12},{x=10,y=0,z=12}},{8,8})
        """)
        self.assertEqual(data["roadStats"]["removedSurfaceDuplicates"], 1)
        self.assertEqual((data["roadStats"]["decalSegments"], data["roadStats"]["meshSegments"]), (1, 1))
        self.assertEqual(data["roads"][2][10], 2)
        self.assertEqual(data["roads"][2][7], 12)
        self.assert_stats(data)

    def test_mesh_deck_wider_than_decal_remains_real_geometry(self):
        data = self.load("""
          addSurface('lane','DecalRoad',{{x=0,y=0,z=5},{x=10,y=0,z=5}},{6,6})
          addSurface('deck','MeshRoad',{{x=0,y=0,z=5},{x=10,y=0,z=5}},{12,12})
        """)
        self.assertEqual(data["roadCount"], 2)
        self.assertEqual(data["roadStats"]["removedSurfaceDuplicates"], 0)

    def test_hidden_decoration_and_vertical_mesh_not_roads(self):
        data = self.load("""
          addSurface('paint','DecalRoad',{{x=0,y=0},{x=10,y=0}},{0.2,0.2},{drivability=-1})
          addSurface('hidden','DecalRoad',{{x=0,y=0},{x=10,y=0}},{6,6},{hiddenInNavi=true})
          addSurface('wall','MeshRoad',{
            {x=0,y=0,z=0,left={x=0,y=0,z=0},right={x=0,y=0.1,z=8}},
            {x=10,y=0,z=0,left={x=10,y=0,z=0},right={x=10,y=0.1,z=8}}},{8,8})
        """)
        self.assertEqual(data["roadCount"], 0)
        self.assert_stats(data)

    def test_node_fallback_skips_real_tangent_handles_and_does_not_fit_curve(self):
        data = self.load("""
          local road=addSurface('legacy','DecalRoad',{{x=-10,y=-10},{x=0,y=0},{x=10,y=0},{x=20,y=10}},{6,6,6,6},
            {improvedSpline=true,startTangent=true,endTangent=true})
          road.getEdgeCount=function() return 0 end
          road.getNodeCount=function() return 4 end
          road.getNodePosition=road.getMiddleEdgePosition
          road.getNodeWidth=function() return 6 end
        """)
        self.assertEqual(data["roadCount"], 1)
        self.assertEqual([data["roads"][1][i] for i in range(1, 5)], [0, 0, 10, 0])
        self.assertEqual(len(data["roads"][1]), 10)

    def test_native_edge_endpoints_override_merged_nav_node_centers(self):
        data = self.load("""
          local link,id1,id2=addNav({x=-5,y=-5,z=0},{x=15,y=5,z=0},6)
          link.inNode=id1; link.outNode=id2
          link.inPos={x=0,y=0,z=3}; link.outPos={x=10,y=0,z=4}
          link.inRadius=2; link.outRadius=4
        """)
        edge = data["roads"][1]
        self.assertEqual(set([(edge[1], edge[2], edge[7]), (edge[3], edge[4], edge[8])]), {(0, 0, 3), (10, 0, 4)})
        self.assertEqual(set([edge[5], edge[9]]), {4, 8})

    def test_large_offset_coordinates_and_long_uncertain_edges_preserved(self):
        data = self.load("""
          addSurface('far','DecalRoad',{{x=100000,y=-200000,z=4},{x=102000,y=-200000,z=4}},{6,6})
          addNav({x=100000,y=-200000,z=4},{x=102000,y=-200000,z=4},6)
        """)
        self.assertEqual(data["roadCount"], 2)
        self.assertEqual(data["roadStats"]["navgraphSegments"], 1)
        self.assert_stats(data)

    def test_broken_native_samples_do_not_add_a_closing_shortcut(self):
        data = self.load("""
          local road=addSurface('brokenLoop','DecalRoad',{{x=0,y=0},{x=10,y=0},{x=10,y=10},{x=0,y=10}},{6,6,6,6},{looped=true})
          local getter=road.getMiddleEdgePosition
          road.getMiddleEdgePosition=function(self,i) if i==2 then return nil end return getter(self,i) end
        """)
        self.assertEqual(data["roadCount"], 1)
        self.assertEqual([data["roads"][1][i] for i in range(1, 5)], [0, 0, 10, 0])


if __name__ == "__main__":
    unittest.main(verbosity=2)
