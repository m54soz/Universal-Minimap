"""Exercise the actual drift drawing code and BeamMP lifecycle gate."""
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".tools" / "lua-tests"))
from lupa.luajit21 import LuaRuntime


class DriftTests(unittest.TestCase):
    def setUp(self):
        self.lua = LuaRuntime(unpack_returned_tuples=True)
        self.lua.globals().luaRoot = (ROOT / "mod/lua").as_posix()
        self.lua.execute("""
          package.path = luaRoot .. '/?.lua;' .. package.path
          local online, joining = false, false
          function mode(mp, pending) online, joining = mp, pending end
          MPCoreNetwork = {isMPSession=function() return online end,
                           isGoingMPSession=function() return joining end}
          current='track'
          getCurrentLevelIdentifier = function() return current end
          local vehicle = {
            getPositionXYZ = function() return 10, 0, 18 end,
            getDirectionVectorXYZ = function() return 1, 0, 0 end,
            getVelocityXYZ = function() return 0, 0, 0 end
          }
          be = {getPlayerVehicleID = function() return 1 end, getPlayerVehicle = function() return vehicle end}
          map = {getMap = function() return {nodes={}} end}
          function vec3(x,y,z) return {x=x,y=y,z=z} end
          function ColorF(r,g,b,a) return {r,g,b,a} end
          rays, drawn = 0, {}
          function castRayStatic(origin, direction, reach)
            rays=rays+1
            if origin.z < 18 or origin.z - reach > 18 then return reach end
            return origin.z - 18
          end
          debugDrawer = {drawLineInstance = function(_, a, b, w, color, useDepth)
            drawn[#drawn+1] = {a=a,b=b,color=color,depth=useDepth}
          end}
          guihooks = {trigger=function(name,data) if name=='UMinimapFrame' then frame=data end end}
          mini=require('ge/extensions/universalMinimap')
          mini.onExtensionLoaded()
          mini.subscribe('route-client')
          mini.onUpdate(0.04)
          function save(rows)
            return mini.setDriftRoute('route-client',frame.session,frame.revision,rows)
          end
        """)

    def test_saving_replaces_the_on_road_arrows_without_a_restart(self):
        self.lua.execute("""
          assert(frame.driftAvailable)
          assert(save({{12,0,18,1,0,0}}))
          mini.onUpdate(0.04)
          assert(#drawn==2 and rays==3 and drawn[1].depth)
          assert(math.abs(drawn[1].b.z - 18.13) < .01)
          local old = drawn[1].b.x
          mini.onUpdate(0.04)
          assert(rays==3)
          drawn={}
          assert(save({{20,0,18,1,0,1}}))
          mini.onUpdate(0.04)
          assert(#drawn==2 and drawn[1].b.x > old+5 and drawn[1].color[1]==1)
          drawn={}
          assert(save({}))
          mini.onUpdate(0.04)
          assert(#drawn==0)
        """)

    def test_pending_and_active_multiplayer_disable_draw_and_submission(self):
        self.lua.execute("""
          assert(save({{12,0,18,1,0,0}}))
          mode(false,true)
          mini.onUpdate(0.04)
          assert(#drawn==0 and not frame.driftAvailable and not save({{12,0,18,1,0,0}}))
          mode(true,false)
          mini.onUpdate(0.04)
          assert(#drawn==0 and not frame.driftAvailable)
          mode(false,false)
          mini.onUpdate(0.04)
          assert(#drawn==0 and frame.driftAvailable)
        """)

    def test_wrong_revision_client_removal_and_unprojectable_surface(self):
        self.lua.execute("""
          assert(not mini.setDriftRoute('route-client',frame.session,frame.revision-1,{{12,0,18,1,0,0}}))
          assert(save({{12,0,42,1,0,0}}))
          mini.onUpdate(0.04)
          assert(#drawn==0 and rays==3)
          assert(save({{12,0,18,1,0,0}}))
          mini.unsubscribe('route-client')
          mini.onUpdate(0.04)
          assert(#drawn==0)
        """)


if __name__ == "__main__":
    unittest.main()
