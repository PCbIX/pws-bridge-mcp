# pws-bridge-mcp

**Current version: 4.3.0-r02** (for Anycubic Photon Workshop 4.3.0). See [CHANGELOG.md](CHANGELOG.md) and [RELEASING.md](RELEASING.md).

A standalone Windows **MCP server** for Anycubic Photon Workshop 4.3.0. It injects a small in-process bridge DLL (`tools/pws-probe/pws_probe.dll`) into PWS and drives the application through its own internal objects and methods, returning structured JSON.

Unlike UI-automation wrappers, the bridge exposes application operations directly: load/clear/select models, read OSG geometry, hollow, parametric Punch, supports, slicing, transforms, diagnostics and in-app dialogs. Punch is a native parameter call using a world-space surface point and normal — no mouse click and no desktop screenshot is needed.

> **Experimental reverse-engineering project.** Not affiliated with Anycubic. Tested with Photon Workshop 4.3.0 (Qt 6.10.2, x64). Internal class layouts and RVAs are version-specific; other PWS versions are not supported by this build. Use at your own risk and only with models you trust.

## What is inside

| Path | Purpose |
|---|---|
| `mcp-servers/pws-bridge-mcp/` | The MCP server (`server.py`, `bridge.py`), its support modules (`orient.py`, `printer_profile.py`, `resins.py`, `uvcheck.py`, `profiles/`), and detailed docs: [README](mcp-servers/pws-bridge-mcp/README.md), [internals](mcp-servers/pws-bridge-mcp/PWS-INTERNALS.md), [action checklist](mcp-servers/pws-bridge-mcp/PWS-ACTION-REQUIREMENTS.md), [changelog](mcp-servers/pws-bridge-mcp/CHANGELOG.md) |
| `resin-shared/resin_uvtools.py` | Shared UVtools analysis helper used by `pw_check_slice` |
| `tools/pws-probe/` | Probe source (`pws_probe.cpp`), Python controller (`probe.py`), prebuilt `pws_probe.dll` for PWS 4.3.0 x64, and build notes |
| `tests/models/` | Small sample models (`asymmetric.stl`, `asymmetric.hollow.stl`) |
| `run_server.cmd` | Launches the server using `.venv\Scripts\python.exe` when present |
| `VERSION`, `CHANGELOG.md`, `RELEASING.md` | Release version (`<PWS version>-rNN`), concise release history and release checklist |

## Built-in functionality (37 MCP tools)

| Area | MCP tools | Functionality |
|---|---|---|
| Scene and models | `pw_models`, `pw_status`, `pw_open`, `pw_clear_scene`, `pw_delete`, `pw_select` | List models and selection state; import STL/OBJ and other PWS-supported files; clear the plate; delete one model by id or exact name; select one model or all. |
| Geometry inspection | `pw_geometry` | Read the live OSG mesh in world coordinates: bounds, parts, vertex/triangle counts, vertices, triangles and optional face normals. Used to choose and validate Punch points. |
| Transforms and orientation | `pw_layout`, `pw_rotate`, `pw_orient`, `pw_scale`, `pw_mirror` | Layout models on the plate; incremental X/Y/Z rotation; scale via per-axis multipliers; mirror on X/Y/Z with vertex-level verification; compute and bake a resin-print orientation into an `_oriented.stl`. |
| Mesh repair and preparation | `pw_repair`, `pw_support`, `pw_prepare` | Repair models flagged by PWS; automatic supports with Light/Medium/Heavy factory scripts, critical angle and platform-only mode; end-to-end orient → import → repair → support → layout pipeline. |
| Hollow and Punch | `pw_hollow`, `pw_punch` | PWS Hollow with wall thickness, accuracy, cell size, structure radius, native `lattice_structure` (0=BCC default, 1=FCC, 2=None), `filter_type` (0=Number default, 1=Volume, 2=None) and `max_cavity_number` (50 default). Parametric native Punch from a world-space point and outward normal, with D1/D2/L1/L2, Keep Hole, optional `model_id` for multi-model plates, validation against the target mesh and local wall thickness, and no mouse input. |
| Printer and resin settings | `pw_printer`, `pw_resins`, `pw_resin`, `pw_print_settings` | Active printer profile and read-only cross-check against the installed PWS machine profile; factory resin preset summaries and full details; live print-option flags and definitions. |
| Slicing and camera | `pw_slice`, `pw_save_slice`, `pw_check_slice`, `pw_screenshot` | Start slicing in PWS; save the sliced file (PWS Save dialog for the filename); independent UVtools check for suction cups, traps, islands and empty layers, with `cpu_cores` limit (default 4, `0` = unlimited); app-camera snapshots (not desktop screenshots). |
| Application lifecycle and diagnostics | `pw_launch`, `pw_events`, `pw_recovery`, `pw_open_scene`, `pw_env`, `pw_scan`, `pw_controls` | Launch PWS and pass startup dialogs; read event/log tail and pending modals; control Scene File recovery and Open Scene dialogs; report bridge environment, loaded objects and internal controller inventory. |
| Native history | `pw_history`, `pw_undo`, `pw_redo` | Read the active `QUndoStack` (`can_undo`, `can_redo`, `undo_text`, `redo_text`, exact `index/count`) and undo/redo one or more native PWS actions without GUI input. |

All listed tools are implemented in `mcp-servers/pws-bridge-mcp/server.py`.
`pw_punch` is verified on solid, pre-hollowed, BCC PWS-Hollow and clean PWS-Hollow meshes;
the verified PWS-Hollow recipe is below. `pw_save_slice` still uses PWS's
native Save dialog for the filename; `pw_screenshot` returns the app-camera
image, not a desktop capture.

Not ported by design: UI desktop automation tools such as `pw_click`, `pw_keys`
and desktop screenshots. The server does not move the real mouse cursor.

## Requirements

- Windows 10/11 x64.
- Anycubic Photon Workshop **4.3.0** installed. The default install path is `C:\Program Files\AnycubicPhotonWorkshop\AnycubicPhotonWorkshop.exe`; set the `PWS_EXE` environment variable if yours is elsewhere.
- Python 3.12 (other 3.11+ versions are likely fine).
- Optional: UVtoolsCmd on `PATH` (or set `UVTOOLS_CMD`) for `pw_check_slice` and `pw_slice` validation.
- The bridge injects a DLL into the running PWS process. Security software may flag this behavior.

## Install and run

From the repository root:

```powershell
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
.venv\Scripts\python mcp-servers\pws-bridge-mcp\server.py
```

Or simply run `run_server.cmd`. The server uses **stdio** transport, so it is meant to be launched by an MCP client rather than used interactively.

If the server is launched from a Low-integrity workspace and PWS cloud login
fails, run `powershell -NoProfile -ExecutionPolicy Bypass -File
tools\pws-probe\fix-pws-bridge-integrity.ps1`, then restart the MCP session.

Example MCP client entry (adjust paths):

```json
{
  "mcpServers": {
    "pws-bridge-mcp": {
      "command": "C:\\path\\to\\pws-bridge-mcp\\.venv\\Scripts\\python.exe",
      "args": ["C:\\path\\to\\pws-bridge-mcp\\mcp-servers\\pws-bridge-mcp\\server.py"]
    }
  }
}
```

The repository does not modify any MCP client or host profile.

## PWS-Hollow → Punch: verified parameters

BCC is the default (`lattice_structure=0`, CS=10.0 mm, SR=1.0 mm). Keep at
least 0.05 mm reserve below the local wall (L2 <= thickness - 0.05) and place
the Punch on the real wall:

```python
pw_hollow(wall_thickness_mm=1.5, accuracy_mm=1.0,
          cell_size_mm=10.0, structure_radius_mm=1.0,
          lattice_structure=0)          # BCC
pw_punch(point_x, point_y, point_z, normal_x=0, normal_y=1, normal_z=0,
         d1=3.0, d2=2.0, l1=2.0, l2=1.4, keep=False)
```

Native `lattice_structure=0` is BCC and creates the internal lattice; `2` disables it for a clean two-shell hollow (494 vertices / 980 triangles in one test); `1` is FCC. Verified through the public tools:

- BCC dispenser wall 1.5 mm, CS=10, SR=1: nine historical `keep=False` Punches at z=83 with `l2=1.5` succeeded before the current 0.05 mm reserve was added; the current guard requires L2 <= 1.45 for a measured 1.5 mm wall.
- Clean shell wall 2 mm: `keep=True` created a `*_keep1` model and `keep=False` changed 494→554 vertices / 980→1104 triangles, both marked `onModelPerforated` with no error.

`L2=5.0` on the 2 mm wall caused `onPerforationError` and a crash report. The point matters: use `pw_geometry` to choose and validate a real surface point; a narrow top shelf can be rejected as `Shell is too deep`, so choose a vertical wall just below the rim when needed.

## Notes

- PWS 4.3.0 must be running for most operations; `pw_launch` starts it and handles the startup recovery dialogs.
- `pw_save_slice` uses PWS's native Save dialog for the file name; this is the only remaining UI-dialog dependency.
- The probe can be rebuilt from source; see [tools/pws-probe/README.md](tools/pws-probe/README.md).
- The server is Windows-only and targets the installed PWS locals; it is not a cross-platform library.

## License and credits

MIT. See [LICENSE](LICENSE). Some support modules inside `mcp-servers/pws-bridge-mcp/` and `resin-shared/` derive from the MIT-licensed **CiphemonJY/anycubic-photon-workshop-mcp** project and retain that attribution.
