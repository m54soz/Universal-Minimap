# Legacy BeamNG HUD app

The earlier in-game HUD app lives in `mod/`. It is a separate version of Universal Minimap for BeamNG single-player.

## Build and install

Run `python tools/build_mod.py` to create `dist/universal-minimap.zip`. Put that ZIP in the BeamNG user folder's `mods` directory. Restart BeamNG, load a map, and open **Esc → System → HUD Apps**. Edit the layout and add **Universal Minimap**.

Use **[** and **]** or hold **2** and scroll to zoom. The HUD app settings include map imagery, terrain contours, labels, traffic, trail and units. It can display BeamNG's active GPS route. The **Drift** tool creates a single-player route and in-world guidance.

BeamMP servers manage which in-game mods are enabled. Use the standalone Windows minimap from the [project guide](README.md) for a client-side overlay on BeamMP.

## Developer checks

```powershell
node --test tests/*.test.js
python -m pip install lupa==2.8
python -m unittest discover -s tests -p "test_*.py"
```

The Lua tests use controlled engine interfaces. The browser preview uses synthetic map data and is independent of the running game.

