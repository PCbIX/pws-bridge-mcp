# pws-bridge-mcp

Detailed map of PWS internal objects and functions: [PWS-INTERNALS.md](PWS-INTERNALS.md).
Change history: [CHANGELOG.md](CHANGELOG.md).
Required checklist before every action: [PWS-ACTION-REQUIREMENTS.md](PWS-ACTION-REQUIREMENTS.md).

Structured replacement for the UI-automation Photon Workshop MCP. It injects
`tools/pws-probe/pws_probe.dll` into the running PWS process, talks over the named
pipe, and returns JSON. It does not click coordinates or take screenshots for its
operations.

The architecture mirrors the SolidCraft MCP bridge: an MCP client talks to a live
desktop application over a control channel and invokes app-side operations.  Here
the in-process QObject bridge is the control channel.

## Implemented and verified against PWS

| tool | backend |
|---|---|
| `pw_models` | `ModelListDataModel.getAllModelsIds()` + `getAllModels()` |
| `pw_status` | bridge pid + model list |
| `pw_geometry` | per-model OSG geometry: world bounds, parts, vertex/triangle counts, vertices/triangles and optional face normals; transform from `osg_model_transform+0xf0`; verified on solid and pre-hollowed STL |
| `pw_open` | `ImportFilesDialog.importModelFiles(QVariant(QStringList))` |
| `pw_clear_scene` | `ModelListDataModel.onSelectModelAll(true)` + `command_manager.command_delete_selected_model()` |
| `pw_delete` | leaves the active tool via direct `LeftPanelManager.switchEditPage`, selects one model by id or exact name, runs `command_delete_selected_model`; verified 2→1 without changing the remaining mesh |
| `pw_select` | `ModelListDataModel.onSelectModelOnly(id)` / `onSelectModelAll(bool)` |
| `pw_layout` | direct `LayoutModelWindow.qmlLayout.layoutAll()` after `PlaceManager.currentPage=4`; polls PWS progress state until the Placing task settles. Verified on a clean two-model scene: Back X −135.598…4.098, Cover X +5.859…135.640, gap 1.76 mm. |
| `pw_rotate` | Placing opened through `LeftPanelManager.switchPlacingPage`; direct `PlaceManager.qmlRotate.rotateX/Y/Z` |
| `pw_scale` | Placing opened through `LeftPanelManager.switchPlacingPage`; direct QmlScale absolute target sizes (`scaleX/Y/Z`), returns dimensions before/after; verified with inverse restore |
| `pw_mirror` | RightClickMenuSubMirror/QmlMirror `x/y/z` toggles; verified that `xMirror` actually changes vertex coordinates |
| `pw_orient` | `orient.py` + bridge model import |
| `pw_prepare` | orient → load → repair → support → layout (verified end-to-end, 180 s on asymmetric.stl) |
| `pw_hollow` | Hollow/Punch panel opened through `LeftPanelManager.switchHollowPage` (or the fast left-toolbar button fallback); direct spinbox properties, native `lattice_structure` (0=BCC default, 1=FCC, 2=None), `filter_type` (0=Number default, 1=Volume, 2=None) and `max_cavity_number` (50 default). Apply/Update emits the panel signal, then reports read-back and brief log/progress evidence. |
| `pw_punch` | parametric Punch from a world-space surface point + outward normal + D1/D2/L1/L2/Keep; optional `model_id` for multi-model plates; validates the point and local wall thickness (requires >= L2 + 0.05 mm); native `GizmoController::perforate()`, no mouse. Verified on solid/pre-hollowed STL and PWS-Hollow; see recipe below. |
| `pw_repair` | `AppGlobal.fixModelByIds(QList<int>)` |
| `pw_support` | `QmlSupport.genAutoSupport`; `script` applies factory `Light/Medium/Heavy` (70 fields from support_config.json), `support_angle` writes `SupportAnchors.criticalAngle.currentValue`, `platform_only` sets `autoSupportType` |
| `pw_history` | read-only native history: active `QUndoStack` (`canUndo`, `canRedo`, `undoText`, `redoText`, `undoLimit`, exact `index`/`count`), `command_manager`/`AppGlobal` addresses and all stacks |
| `pw_undo`, `pw_redo` | native `command_manager::undo()` / `redo()` executed on the PWS GUI thread with `steps` (default 1), `canUndo`/`canRedo` guards, `before`/`after` stack summaries, `all_steps_changed` (exact `QUndoStack::index()` per step), `timed_out`, and `calls`; no mouse, UIA, TOPMOST or window activation |
| `pw_printer`, `pw_resins`, `pw_resin` | printer profile and factory resin data |
| `pw_print_settings` | active factory resin preset/printer profile + live `PrintOptionsConfig` machine option flags and definitions (via JSON serialization of QVariant) |
| `pw_env`, `pw_scan` | bridge diagnostics; structured QObject/controller inventory |
| `pw_controls` | structured internal-controller map (no UIA coordinates/screenshots) |
| `pw_events` | active PWS application events (log tail) plus pending modal dialogs |
| `pw_launch` | starts PWS if needed, auto-passes startup dialogs, returns `pws_started` and dialog events |
| `pw_screenshot` | **camera snapshot** from `PhotonFrameBufferObject.modelPrevImage`/`prevSceneImage` QImage (800x600 plate render), not desktop screenshot |
| `pw_recovery` | controls the in-app Scene File modal after an unexpected exit (`status`/`restore`/`cancel`); `restore` also auto-passes the following Open Scene dialog with Discard |
| `pw_open_scene` | controls the Open Scene printer-configuration dialog (`status`/`discard`/`add` + OK) |
| `pw_slice`, `pw_save_slice` | `QmlSlice.ClickSliceButton` direct call with a Slice Plate button fallback (compatibility); if `SupportModelCheckWindow` appears, selects **No, Direct Slicing** via `directSlicing()` (never implicit `ok()`/auto-support); native Save to Disk dialog for the output file |
| `pw_check_slice` | UVtools; `cpu_cores` defaults to 4 logical processors via `DOTNET_PROCESSOR_COUNT` (`0` = unlimited) |

Verified on `tests/models/asymmetric.stl`: import returned `{id, name, address,
class: ModelData}`, clear returned `[]`, re-open returned one model. PWS stayed alive.

The probe exposes one named pipe. DSH can start several stdio MCP children
(one per session/preset), so bridge access is serialized with Windows named
mutexes. High-level operations (`@_serialized`) hold one persistent probe pipe
for the whole operation (`_request_batch`); small requests inside geometry,
validation and Punch reuse that pipe. MCP tool wrappers use the same
`operation_guard → _request_batch` order for deterministic concurrency.

### Cloud login / Windows integrity

PWS cloud login requires `AnycubicPhotonWorkshop.exe` to run at Medium
integrity. If the MCP `.venv` was created under a Low-labeled workspace (for
example `S-1-16-4096`), Python inherits Low and a PWS child launched by
`pw_launch` also becomes Low; then `SlicedSettingPrinter.isLogin` stays false
even though the account, password and network are fine. The probe DLL itself
is harmless; late injection into a normal Medium-integrity PWS keeps login.

Repair the venv label once (files inside inherit it):

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File tools\pws-probe\fix-pws-bridge-integrity.ps1
```

Then restart the pws-bridge MCP sessions. `_ensure_pws()` also launches PWS
with its installation directory as `cwd`.

`LeftPanelManager` is not a QML tree node in a fresh PWS 4.3.0 process; QML
reaches it through the `qmlViewManager.leftPanelManager` singleton. The bridge
first tries the QML singleton property, then falls back to the native QML button
signal. The left-toolbar label lookup is restricted to `CusHollowBtn` subtrees,
so the fallback scans a few labels instead of all ~650.

`pw_hollow` defaults are **BCC (`lattice_structure=0`), CS=10.0 mm, SR=1.0 mm**.
Passing `lattice_structure=2` explicitly selects PWS's None/empty-shell mode and
disables the lattice. The result carries a warning in that case.

Before `pw_punch` arms the native preview, the bridge ray-casts from the point
along `-normal` and verifies the local shell thickness is at least `L2` (with a
0.05 mm reserve: thickness must be >= L2+0.05). A thin/edge point is rejected
before touching PWS. If PWS
still returns no preview, the bridge clears the GizmoController tool flags
before raising instead of leaving a half-armed Punch that could destabilize
the next call.

Tested on a BCC-hollowed Cover (local shell ~1.49 mm): L2=1.5 is rejected by
the bridge before preview; L2=1.4 is rejected safely by PWS with
`Shell is too deep`; L2=1.3 can still return `Shell is too deep` while PWS
changes mesh topology without creating a valid hole. Always verify
`success:true` and inspect `pw_geometry` after every Punch; do not retry a
failed preview blindly.

## Not ported by design

Desktop UI automation is intentionally excluded: `pw_click`, `pw_keys` and desktop
screenshots are not part of the new server. `pw_screenshot` is an app-camera snapshot
(800×600), not a desktop capture.

Slicing is implemented and was verified through the current workflow:
`pw_slice` produced the PWS log line `LayerImageService: updated slicer`,
`pw_save_slice` wrote a `.pp1m` (155 967 bytes in the recorded check), and
`pw_check_slice` ran UVtools. `pw_save_slice` still uses PWS's native Save dialog for
the file name; that is the only UI-dialog dependence of the slicing operation.

Parameter-name decoding shows `QmlSupport.genAutoSupport(bool hasSupport)`.
`SupportProfileManager.loadSupport(QString path, bool app)` takes a **path**: passing
`Light`/`Heavy` as a name logs `loadSupport ... open error!` in PWS and does not change
`active_support`. Do not use that call with a preset name. The parameter wrappers expose
`currentValue` (e.g. `SupportAnchors.criticalAngle.currentValue` is a float), so a later
support mapping can set the current script fields directly.

Rotation mapping: `Placing > RotateModelWindow.qmlRotate` is a `QmlRotate*` with
`x/y/z` properties, setters `setx/sety/setz`, and methods `rotateX(float)`,
`rotateY(float)`, `rotateZ(float)`, `syncRotate(QVariant axis, QVariant deg)`,
`rotateByFace()`, `reset()`. The window also has `PlaceWindow` state flags
`inRotation/inGizmoOpen`. Rotation applies only when
`PlaceManager.currentPage = 1` (the rotation page). With that active,
`rotateX(30)` visibly changes `ModelListDataModel.size_y/size_z` (24x14.5x8 ->
24x15.807x12.928). The handlers are incremental per call (a second rotateX(30) changes
the size again), so `pw_rotate(x,y,z)` matches the old field-entry sequence, not an
absolute orientation reset.

Support script mapping was verified live: applying `Light` reported
`applied_fields=70, missing_fields=[]`; `support_angle=35` read back as
`SupportAnchors.criticalAngle.currentValue=35`; `platform_only=True` read back as
`QmlSupport.autoSupportType=1`; auto-support then produced `supportStatus=1`.

The Scene File recovery prompt was also exercised after a real PWS crash: a fresh PWS
showed the QML ConfirmDialog with the description about an unexpected program exit;
`pw_recovery('status')` reported both buttons and `pw_recovery('cancel')` closed it
with PWS alive. `pw_hollow` works (TASK_HOLLOW_MESH verified).

`pw_punch` is a verified parametric native operation on solid, pre-hollowed STL
and PWS-Hollow (clean shell + matched groove depth).
It takes a world-space surface point + outward normal + D1/D2/L1/L2/Keep (and an
optional `model_id`), validates the point against the selected mesh, selects the
target model, fills `GizmoController`'s native point/normal/model fields, builds
`PerfParas` with PWS's preview function and calls `GizmoController::perforate()` in
the GUI thread. No mouse click, viewport pick or desktop interaction is used.
Verified results: on solid `asymmetric.stl`, `keep=True` created
`asymmetric.stl_keep1`; `keep=False` created no new model and changed the original
mesh (66→114 vertices, 128→224 triangles); on two solid copies, `model_id=1`
changed only model 1 while model 0 stayed byte-identical in `pw_geometry`. On
`asymmetric.hollow.stl`, `keep=True` created `asymmetric.hollow.stl_keep1` at
`(-8.25,-1,8)`. In all successful runs the log contained `onModelPerforated` and
neither `onPerforationError` nor a `Failed to Add Hole` dialog.

Geometry and scene extensions:

- `pw_geometry(model_id=None, include_mesh=True, include_normals=False)` reads the
  live `osg_geometry` arrays under the selected model transform. It returns
  world-space bounds, per-part counts, vertices/triangles and optional unit face
  normals; for the imported `asymmetric.stl` this gave 66 vertices/128 triangles
  and bounds matching `osgbounds`. `asymmetric.hollow.stl` gave 5,591 vertices and
  11,174 triangles.
- `pw_scale` multiplies the selected model dimensions by positive per-axis factors.
  QmlScale's `scaleX/Y/Z(value)` methods take **absolute target sizes**, not
  multipliers; the bridge converts, disables `uniformScale` for independent axes
  and verifies the read-back dimensions.
- `pw_mirror(axis, enabled)` uses `RightClickMenuSubMirror.qml`'s `QmlMirror`.
  `xMirror()` toggled `xChecked` and reflected actual vertices in the test (bounds
  stayed −12.25…11.75 because the reflection is about the model centre).
- `pw_delete` must first leave an active Punch tool (the `Edit` button clears
  `GizmoController+0x189`); without that, `command_delete_selected_model` is a
  silent no-op. Verified deletion of one of two models left the other mesh intact.
- With several models, `pw_punch`/`pw_geometry` map sorted model ids to the
  `osg_model_transform` nodes found in scene order (verified in the two-model test).

**PWS-Hollow recipe:** BCC is the default; keep at least 0.05 mm reserve below
the local wall (L2 <= thickness - 0.05) and place the Punch on the actual wall:

```python
pw_hollow(wall_thickness_mm=1.5, accuracy_mm=1.0,
          cell_size_mm=10.0, structure_radius_mm=1.0,
          lattice_structure=0)             # BCC
pw_punch(point_x, point_y, point_z, normal_x=0, normal_y=1, normal_z=0,
         d1=3.0, d2=2.0, l1=2.0, l2=1.4, keep=False)
```

Historical verification (before the 0.05 mm reserve) on `asymmetric.stl` (clean
shell): `keep=True`
created `asymmetric.stl_keep1`; `keep=False` left one model and changed the mesh
(494→554 vertices, 980→1104 triangles), both with `onModelPerforated` and no
error. `lattice_structure=2` produces a clean two-shell hollow (494 vertices in
that test), while native `lattice_structure=0` is BCC and adds the internal
lattice part. Before the current reserve, nine historical `keep=False` Punches
at z=83 on a 1.5 mm BCC dispenser with `l2=1.5` succeeded; the current guard
requires L2 <= 1.45 for a measured 1.5 mm wall.
With `L2=5.0` on a 2 mm wall, PWS returned `onPerforationError` after about 31 s
and then `startCrashReport`. Points still have to be chosen on the target shell
via `pw_geometry`; a narrow top shelf can be rejected with `Shell is too deep`,
in which case choose a vertical wall just below the rim.

Do not pass `PerforationParas.getParas()` to `AppGlobal.perforateModel`: that is the
raw internal parameter struct and crashes PWS. Calling `AppGlobal.perforateModel`
with the QML wrapper while its block still points at an empty `osg_model_transform`
gives `Shell is too deep` or a crash; the working path uses the active
`osg_model_transform` from the scene and the native preview/perforate calls instead.

Scope note: the screen-control tools (`pw_click`, `pw_keys`, `pw_screenshot`, UIA
coordinates) as desktop/UI automation are intentionally not ported; `pw_screenshot`
is implemented as the app-camera snapshot above. This bridge exposes application
operations instead. Hollow/Punch internals mapped so far:
`HollowPunchingWindow.qmlHollowPunch -> QmlHollowPunch*` with `outDiameter`,
`insideDiameter`, `extenLengthL1`, `grooveDepthL2`, `keppHole`, and window methods
`initHollowParas/updateType/hollow/setParas`. For a native punch the bridge finds the
active `slice_manager::osg_model_transform` in the picker-camera subtree, writes it and
the world point/normal into `GizmoController`, builds `PerfParas` at RVA `0x4dbbb0`
and invokes `perforate()` at RVA `0x4ef340`. QML `PerforationParas` remains the
parameter wrapper (R1/R2/E1/E2/type/keep); its `getParas()` is not passed to PWS.

The legacy mouse/screen escape hatches are deliberately **not** ported. The
server must not move the cursor, click coordinates or take desktop screenshots
for its operations. The old `photon-workshop-mcp` server is not part of this
standalone repository; the support modules it provided were folded into this
bundle while retaining their MIT attribution.

## Running as an MCP server

The project is a standalone stdio MCP bundle. From the repository root:

```powershell
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
.venv\Scripts\python mcp-servers\pws-bridge-mcp\server.py
```

`run_server.cmd` does the same using `.venv` when present. Configure the MCP
client to launch that command and script path over stdio; the repository does
not modify any client or DSH profile. `tools/pws-probe/pws_probe.dll` is
included for PWS 4.3.0 x64; set `PWS_EXE` if Photon Workshop is installed
elsewhere.
