"""Photon Workshop MCP over the in-process parameter bridge.

This server is the structured replacement for the older UI-automation
Photon Workshop server. Scene operations go through the injected bridge and
return JSON data (models, ids, names, parameters), not screenshots or clicks.
"""
from __future__ import annotations

import json
import os
import sys
import subprocess
import time
import functools
from pathlib import Path

import trimesh
from mcp.server.fastmcp import FastMCP

HERE = Path(__file__).resolve().parent
WORKSPACE = HERE.parents[1]
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import orient  # noqa: E402
import printer_profile  # noqa: E402
import resins  # noqa: E402
import uvcheck  # noqa: E402
from bridge import BridgeError, bridge, operation_guard, probe  # noqa: E402
from version import __version__  # noqa: E402

mcp = FastMCP("pws-bridge-mcp")


def _state_snapshot() -> dict:
    """Compact live PWS state attached to every MCP tool response."""
    try:
        b = bridge()
        models = b.model_list()
        state = {"running": True, "pid": b.pid, "bridge_version": __version__,
                 "model_count": len(models), "models": models}
        try:
            state["progress"] = b._progress_state()
        except Exception as exc:
            state["progress_error"] = str(exc)
        try:
            # Reuse the progress_state already read above instead of walking
            # the QML tree and reading GlobalProgressBar properties twice.
            state["dialogs"] = b.dialogs(state.get("progress"))
        except Exception as exc:
            state["dialogs_error"] = str(exc)
        return state
    except Exception as exc:
        return {"running": False, "bridge_version": __version__, "error": str(exc)}


def _json(value) -> str:
    # _state_snapshot() is part of every response, so keep its several small
    # QObject queries on one probe pipe instead of paying a reconnect each.
    b = bridge()
    if isinstance(value, dict):
        value = dict(value)
        with b._request_batch():
            value.setdefault("pws_state", _state_snapshot())
    else:
        with b._request_batch():
            state = _state_snapshot()
        value = {"result": value, "pws_state": state}
    return json.dumps(value, indent=1, ensure_ascii=False)


def _serialized_tool(fn):
    """Keep an entire composite MCP tool atomic across MCP processes."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with operation_guard():
            b = bridge()
            # One persistent probe pipe covers ensure_ready, the tool body and
            # the pws_state snapshot attached by _json().
            with b._request_batch():
                try:
                    b.ensure_ready()
                except Exception:
                    # The action itself will launch/attach PWS when needed.
                    pass
                return fn(*args, **kwargs)
    return wrapper


def _batched_tool(fn):
    """Batch all bridge requests of a read-only MCP tool into one pipe."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        # Same lock order as _serialized_tool: operation mutex first, then the
        # request mutex held by _request_batch.  Taking these in the opposite
        # order in a read-only tool could deadlock against a concurrent Punch.
        with operation_guard():
            with bridge()._request_batch():
                return fn(*args, **kwargs)
    return wrapper


PWS_EXE = os.environ.get(
    "PWS_EXE", r"C:\Program Files\AnycubicPhotonWorkshop\AnycubicPhotonWorkshop.exe")


def _ensure_pws():
    """Connect to PWS, launching it when absent, and report startup events."""
    events = []
    started = False
    try:
        b = bridge()
        b.models()
    except BridgeError:
        try:
            existing_pid = probe.find_pid()
        except Exception:
            existing_pid = None
        if existing_pid is not None:
            raise BridgeError(
                "PWS is running (pid %s) but its probe pipe is unavailable; "
                "restart PWS or unload stale pws_probe.dll instead of launching another instance"
                % existing_pid)
        # PWS must start in its own installation directory (relative cloud /
        # WebView assets), and the MCP interpreter must not be Low integrity:
        # a Low-integrity child loses cloud login (see CHANGELOG round 114).
        subprocess.Popen([PWS_EXE], cwd=os.path.dirname(PWS_EXE))
        deadline = time.time() + 30.0
        last = None
        while time.time() < deadline:
            try:
                b = bridge()
                b.models()
                break
            except BridgeError as exc:
                last = exc
                time.sleep(0.5)
        else:
            raise last or BridgeError("PWS did not start")
        started = True
        events.append({"type": "pws_started", "pid": b.pid})
    # PWS shows the dialogs asynchronously: Scene File first, then Open Scene
    # can appear one or more seconds later. Wait for the whole sequence.
    deadline = time.time() + 15.0
    quiet_since = None
    handled_any = False
    while time.time() < deadline:
        try:
            rec = b.recovery_dialog()
        except Exception as exc:
            rec = {"error": str(exc)}
        if rec.get("present"):
            handled = b.handle_recovery("restore")
            events.append({"type": "scene_file_dialog", "action": "restore",
                           "handled": handled.get("handled")})
            if handled.get("open_scene"):
                events.append({"type": "open_scene_dialog", "action": "discard",
                               "handled": handled["open_scene"].get("handled")})
            handled_any = True
            quiet_since = None
            time.sleep(0.8)
            continue
        try:
            scene = b.open_scene_dialog()
        except Exception as exc:
            scene = {"error": str(exc)}
        if scene.get("present"):
            handled = b.handle_open_scene("discard")
            events.append({"type": "open_scene_dialog", "action": "discard",
                           "handled": handled.get("handled")})
            handled_any = True
            quiet_since = None
            time.sleep(0.8)
            continue
        if not started and not handled_any:
            break
        if quiet_since is None:
            quiet_since = time.time()
        elif time.time() - quiet_since >= 2.0:
            break
        time.sleep(0.3)
    if started:
        # Let the freshly created QML window/viewport finish initialising
        # before the caller immediately imports a model into it.
        time.sleep(4.0)
    return b, started, events


@mcp.tool()
@_batched_tool
def pw_models() -> str:
    """Structured model list on the build plate: ids, names, addresses and selection row."""
    return _json(bridge().models())


@mcp.tool()
@_batched_tool
def pw_geometry(model_id: int = None, include_mesh: bool = True,
                include_normals: bool = False) -> str:
    """Read the current model geometry from the live PWS scene.

    With include_mesh=True returns world-space vertices and triangle indices
    (plus bounds, part list and counts). With include_normals=True also adds
    per-triangle unit normals. For multiple models pass model_id (from
    pw_models); otherwise exactly one model must be selected.
    """
    return _json(bridge().geometry(model_id, include_mesh, include_normals))


@mcp.tool()
@_serialized_tool
def pw_export_stl(path: str, model_id: int = None) -> str:
    """Export the current live model geometry to a binary STL file."""
    return _json(bridge().export_stl(path, model_id))


@mcp.tool()
@_batched_tool
def pw_status() -> str:
    """Structured bridge status: running PWS pid and models currently on the plate."""
    b = bridge()
    models = b.models()
    try:
        recovery = b.recovery_dialog()
    except Exception as exc:  # diagnostics must not make status fail
        recovery = {"error": str(exc)}
    try:
        open_scene = b.open_scene_dialog()
    except Exception as exc:
        open_scene = {"error": str(exc)}
    try:
        recent_events = b.events(limit=20).get("events", [])
    except Exception as exc:
        recent_events = [{"error": str(exc)}]
    return _json({"running": True, "bridge_pid": b.pid, "model_count": models["count"],
                  "models": models["models"],
                  "recovery_dialog": recovery,
                  "open_scene_dialog": open_scene,
                  "events": recent_events,
                  "backend": "in-process QObject bridge"})


@mcp.tool()
@_batched_tool
def pw_recovery(action: str = "status") -> str:
    """Control the in-app Scene File prompt after an unexpected PWS exit.
    action=status reports the opened QML ConfirmDialog; restore/cancel presses its
    internal Restore/Cancel button (no mouse/screenshot)."""
    return _json(bridge().handle_recovery(action))


@mcp.tool()
@_batched_tool
def pw_open_scene(action: str = "status") -> str:
    """Control the PWS Open Scene printer-configuration dialog (Add to printer list /
    Discard + OK) through its internal QML signals; no mouse/screenshot."""
    return _json(bridge().handle_open_scene(action))


@mcp.tool()
@_batched_tool
def pw_events(limit: int = 80) -> str:
    """Recent PWS application events and currently blocking dialogs (not a screenshot)."""
    try:
        b = bridge()
        return _json({"events": b.events(limit).get("events", []),
                      "dialogs": b.dialogs(), "pid": b.pid})
    except BridgeError as exc:
        return _json({"running": False, "error": str(exc), "events": [], "dialogs": {}})


@mcp.tool()
@_batched_tool
def pw_launch() -> str:
    """Launch PWS if needed, auto-pass known startup dialogs and report startup events."""
    b, started, events = _ensure_pws()
    return _json({"pid": b.pid, "started": started, "events": events,
                  "models": b.models(), "dialogs": b.dialogs()})


@mcp.tool()
@_batched_tool
def pw_env() -> str:
    """Diagnostics for the live bridge: PWS pid, probe module, loaded modules, model count.
    No window is moved, clicked or screenshotted."""
    info = bridge().environment()
    info["profile"] = printer_profile.active()["id"]
    return _json(info)


@mcp.tool()
@_batched_tool
def pw_scan() -> str:
    """Structured bridge inventory: QObject count, class count, key controllers and the largest
    classes. This replaces the old UI-control scan."""
    return _json(bridge().inventory())


@mcp.tool()
@_batched_tool
def pw_controls() -> str:
    """Structured map of the live internal PWS controllers (AppGlobal, ModelListDataModel,
    PlaceManager, QmlSupport, QmlRotate/QmlLayout windows, QmlSlice, PrintOptionsConfig).
    This replaces the old UIA control/coordinate scan."""
    return _json(bridge().control_map())


@mcp.tool()
@_batched_tool
def pw_meta(class_prefix: str) -> str:
    """Read QMetaObject properties and methods for the first QObject matching class_prefix."""
    return _json(bridge().meta_info(class_prefix))


@mcp.tool()
@_serialized_tool
def pw_open(paths: list[str], clear_scene: bool = False) -> str:
    """Load model files through PWS's internal import path. clear_scene deletes every model
    already on the plate first. Returns the structured model list, not a screenshot."""
    paths = [os.path.abspath(p) for p in paths]
    for p in paths:
        if not os.path.isfile(p):
            raise FileNotFoundError(p)
    b, started, startup_events = _ensure_pws()
    if clear_scene:
        b.clear_scene()
    models = b.open_files(paths)
    return _json({"models": models, "model_count": len(models), "clear_scene": clear_scene,
                  "started": started, "events": startup_events,
                  "dialogs": b.dialogs(), "recent_events": b.events(12).get("events", [])})


@mcp.tool()
@_serialized_tool
def pw_clear_scene() -> str:
    """Delete every model from the plate through ModelListDataModel/internal command manager."""
    left = bridge().clear_scene()
    return _json({"models_left": left, "model_count": len(left)})


@mcp.tool()
@_serialized_tool
def pw_delete(target: str) -> str:
    """Delete one model by numeric id or exact name; other models remain on the plate."""
    return _json(bridge().delete_model(target))


@mcp.tool()
@_serialized_tool
def pw_select(name: str = "all") -> str:
    """Select a model by its Object List name, numeric id, or 'all'."""
    return _json(bridge().select(name))


@mcp.tool()
@_serialized_tool
def pw_layout() -> str:
    """Auto-arrange all objects on the plate (Placing > Layout All) through the live PWS
    bridge. Opens the Placing panel internally if needed; no mouse or screenshot."""
    return _json(bridge().layout())


@mcp.tool()
@_serialized_tool
def pw_rotate(x: float = 0.0, y: float = 0.0, z: float = 0.0) -> str:
    """Rotate the current PWS selection around X, Y and Z using the app's own Placing >
    Rotate field handlers. Each call applies its angle relative to the present orientation
    (the handlers are incremental), matching the old tool's field-entry sequence."""
    return _json(bridge().rotate(x, y, z))


@mcp.tool()
@_serialized_tool
def pw_scale(factor_x: float = 1.0, factor_y: float = 1.0,
             factor_z: float = 1.0, model_id: int = None) -> str:
    """Scale selected model(s) by positive multipliers on X, Y and Z.

    Uses PWS's own Placing > Scale window/QmlScale and returns dimensions
    before and after. With model_id, that model is selected first.
    """
    return _json(bridge().scale(factor_x, factor_y, factor_z, model_id))


@mcp.tool()
@_serialized_tool
def pw_mirror(axis: str, enabled: bool = True) -> str:
    """Mirror selected model(s) on x/y/z using PWS's own QmlMirror action."""
    return _json(bridge().mirror(axis, enabled))


@mcp.tool()
@_serialized_tool
def pw_repair() -> str:
    """Run PWS's internal repair (fixModelByIds) for every model on the plate and return the
    models with their status/support properties."""
    b = bridge()
    models = b.model_list()
    ids = [int(m["id"]) for m in models]
    res = b.fix_models(ids)
    res["models"] = b.models_with_properties()
    return _json(res)


@mcp.tool()
@_serialized_tool
def pw_support(script: str = "", support_angle: float = None, platform_only: bool = False,
               remove_existing: bool = True) -> str:
    """Generate automatic supports through QmlSupport.genAutoSupport.

    script selects a factory PWS preset (Light/Medium/Heavy) by applying its parameters
    from support_config.json to the live SupportScript. support_angle is applied through
    PhotonFrameBufferObject.setSupportAngle; platform_only selects QmlSupport.autoSupportType 1."""
    b = bridge()
    res = {}
    if script:
        res["script"] = b.apply_support_script(script)
    res["platform_only"] = b.set_platform_only(bool(platform_only))
    if support_angle is not None:
        win = b.find_node("SupportConfWindow_")
        if not win:
            raise BridgeError("SupportConfWindow not found")
        sp = b.property(win["address"], "currentSupportScript").get("value")
        anchors = b.property(sp, "supportAnchors").get("value")
        critical = b.property(anchors, "criticalAngle").get("value")
        res["support_angle_result"] = b.set_property(
            critical, "currentValue", float(support_angle))
        pf = b.find_node("PhotonFrameBufferObject")
        if pf:
            res["support_angle_fbo"] = b.request(
                "call %d setSupportAngle %s" % (int(pf["id"]), float(support_angle)))
    if remove_existing:
        win = b.find_node("SupportConfWindow_")
        if win:
            qml = b.property(win["address"], "qmlSupport").get("value")
            if qml:
                res["remove_supports"] = b.call_address(qml, "dellAllSupport")
    res.update(b.auto_support(True))
    return _json(res)


@mcp.tool()
def pw_printer() -> str:
    """The configured printer profile and its read-only cross-check against the installed PWS
    machine profile."""
    prof = printer_profile.active()
    out = {"id": prof["id"], "name": prof["name"], "build_mm": prof["build"],
           "lcd": prof["lcd"], "geometry": prof.get("geometry"),
           "file_format": prof.get("file_format"), "verified": prof.get("verified"),
           "profile_path": prof.get("profile_path")}
    try:
        out["cross_check"] = printer_profile.cross_check(prof)
    except Exception as exc:
        out["cross_check"] = {"ok": None, "error": str(exc)}
    return _json(out)


@mcp.tool()
def pw_resins(limit: int = 200) -> str:
    """Factory Anycubic resin presets shipped for this printer."""
    s = resins.summary()
    s["items"] = resins.settings_table()[:max(1, limit)]
    return _json(s)


@mcp.tool()
def pw_resin(resin_id: str) -> str:
    """Every stored parameter of one factory resin preset."""
    return _json(resins.resin(resin_id))


@mcp.tool()
@_batched_tool
def pw_print_settings() -> str:
    """Structured print parameters for the active factory resin preset and configured printer.
    Source: installed PWS machine/resin profiles (not a screenshot of the panel)."""
    summary = resins.summary()
    active = summary.get("active") or []
    out = {"printer": summary.get("printer"),
           "machine_profile": summary.get("machine_profile"),
           "active_resin": active[0] if active else None,
           "source": "factory machine/resin profile"}
    if active:
        preset = resins.resin(active[0])
        out["resin"] = {k: preset.get(k) for k in ("id", "brand", "resin", "label",
                                                   "setting", "film", "source")}
        out["parameters"] = preset.get("parameters", {})
    try:
        out["live"] = bridge().live_print_options(summary.get("printer") or "")
    except Exception as exc:
        out["live_error"] = str(exc)
    return _json(out)


@mcp.tool()
@_serialized_tool
def pw_slice(timeout_s: int = 900) -> str:
    """Run PWS's own Slice Plate action through the bridge and wait for the slicer to
    publish its result in the PWS application log. No screenshot or mouse input.
    If PWS asks about models without supports, the bridge selects "No, Direct
    Slicing"; it never auto-generates supports or lifts the model. Use
    pw_support explicitly, then pw_slice."""
    return _json(bridge().slice(float(timeout_s)))


@mcp.tool()
@_serialized_tool
def pw_screenshot(path: str = "", ensure_slice: bool = True,
                  method: str = "modelPrevImage") -> str:
    """Camera snapshot of the PWS plate for the model (not a desktop screenshot).
    Reads the app's own QImage preview (modelPrevImage 800x600 by default) and saves PNG.
    If no preview exists yet and ensure_slice=True, runs PWS's slice first."""
    return _json(bridge().camera_snapshot(path or None, method=method,
                                          ensure_slice=ensure_slice))


@mcp.tool()
@_serialized_tool
def pw_save_slice(path: str, overwrite: bool = False, timeout_s: int = 600) -> str:
    """Save the current sliced plate to `path` using PWS's own Save to Disk dialog.
    The native dialog's path field is filled by Win32 messages (no mouse/screenshot)."""
    return _json(bridge().save_slice(path, overwrite, float(timeout_s)))


@mcp.tool()
def pw_check_slice(path: str, raft_mm: float = 1.0, cup_warn_mm3: float = 5.0,
                   trap_warn_mm3: float = 5.0, island_warn_mm2: float = 0.05,
                   raft_pocket_max_mm3: float = 40.0, cpu_cores: int = 4) -> str:
    """Independent UVtools check of a sliced file; does not modify it.

    cpu_cores limits UVtools' .NET worker pool (default 4 logical processors;
    0 = let UVtools use all available processors). Does not change the checks.
    """
    return _json(uvcheck.check(path, raft_mm, cup_warn_mm3, trap_warn_mm3, island_warn_mm2,
                               raft_pocket_max_mm3=raft_pocket_max_mm3,
                               cpu_cores=cpu_cores))


@mcp.tool()
@_serialized_tool
def pw_orient(paths: list[str], protect: dict = None, overhang_deg: float = 30.0,
              load: bool = True, clear_scene: bool = True) -> str:
    """Compute and bake a resin-print orientation into <name>_oriented.stl, optionally loading the
    results onto the plate through the bridge."""
    protect = protect or {}
    report, outs = [], []
    for p in paths:
        p = os.path.abspath(p)
        m = trimesh.load(p, force="mesh")
        prot = protect.get(os.path.basename(p), protect.get(p, []))
        best = orient.optimize(m, overhang_deg=overhang_deg, protect=prot)
        b = best[0]
        out = os.path.splitext(p)[0] + "_oriented.stl"
        ext = orient.apply(p, out, b["R"])
        outs.append(out)
        report.append({
            "file": os.path.basename(p), "out": out,
            "up_in_file_coords": [round(float(x), 3) for x in b["up"]],
            "tilt_deg": b["tilt_deg"], "height_mm": round(float(ext[2]), 2),
            "support_mm2": b["support_mm2"],
            "support_on_protected_mm2": b["support_on_protected_mm2"],
            "peel_mm2": b["peel_mm2"], "suction_cup_mm2": b["cup_mm2"],
            "runner_up": ({k: best[1][k] for k in ("tilt_deg", "support_mm2", "peel_mm2",
                                                    "cup_mm2", "score")} if len(best) > 1 else None),
        })
    res = {"parts": report}
    if load:
        models = bridge().open_files(outs, clear_scene=clear_scene)
        res["models"] = models
        res["model_count"] = len(models)
    return _json(res)


@mcp.tool()
@_serialized_tool
def pw_prepare(paths: list[str], protect: dict = None, overhang_deg: float = 30.0,
               script: str = "", platform_only: bool = False) -> str:
    """Whole preparation pipeline: orient each file, load onto a cleared plate, repair,
    auto-support and lay out. Slicing remains a separate pw_slice call."""
    res = json.loads(pw_orient(paths, protect=protect, overhang_deg=overhang_deg,
                               load=True, clear_scene=True))
    res["repair"] = json.loads(pw_repair())
    res["support"] = json.loads(pw_support(script=script, platform_only=platform_only))
    res["layout"] = json.loads(pw_layout())
    res["final"] = json.loads(pw_status())
    return _json(res)


@mcp.tool()
@_serialized_tool
def pw_hollow(wall_thickness_mm: float = None, accuracy_mm: float = None,
              cell_size_mm: float = 10.0, structure_radius_mm: float = 1.0,
              lattice_structure: int = 0, filter_type: int = 0,
              max_cavity_number: int = 50) -> str:
    """Hollow the selected PWS model through the in-app Hollow/Punch panel.
    Sets the requested spinbox values, presses Apply/Update and reports read-back values
    plus the TASK_HOLLOW_MESH log evidence.

    Defaults are BCC infill (lattice_structure=0), cell size CS=10.0 mm and
    structure radius SR=1.0 mm. lattice_structure accepts the native PWS enum:
    0=BCC, 1=FCC, 2=None (clean two-shell hollow); pass None to leave it unchanged.
    filter_type defaults to 0 (Number) and max_cavity_number to 50; both are set
    and read back. filter_type: 0=Number, 1=Volume, 2=None.
    For `pw_punch` the point/normal must lie on the real wall, and the bridge
    normally requires local wall thickness >= L2 + 0.05 mm. On a 1.5 mm wall
    use L2 <= 1.45 (prefer 1.4) unless deliberately cutting a through-shell
    drain with `allow_deeper_than_wall=true`."""
    return _json(bridge().hollow(wall_thickness_mm, accuracy_mm,
                                 cell_size_mm, structure_radius_mm,
                                 lattice_structure, filter_type,
                                 max_cavity_number))


@mcp.tool()
@_serialized_tool
def pw_punch(point_x: float, point_y: float, point_z: float,
             normal_x: float = 0.0, normal_y: float = 0.0,
             normal_z: float = 1.0, d1: float = 4.0, d2: float = 2.0,
             l1: float = 2.0, l2: float = 5.0, keep: bool = True,
             timeout_s: float = 20.0, model_id: int = None,
             allow_deeper_than_wall: bool = False) -> str:
    """Parametric Punch through the verified in-process PWS bridge.

    point_x/point_y/point_z is a surface point in PWS world coordinates and
    normal_x/normal_y/normal_z the outward surface normal. The bridge finds
    the active osg_model_transform, fills GizmoController's native point /
    normal / model fields, builds PerfParas using PWS's own preview function
    and invokes GizmoController::perforate(). D1/D2/L1/L2/Keep are applied
    through QmlHollowPunch. Pass model_id for a multi-model plate, otherwise
    select exactly one model (or keep a single model). The point is validated
    against the target mesh (<=0.75 mm) before the worker is started.
    Verified on solid and pre-hollowed STL and on clean two-shell and BCC
    PWS-Hollows. The worker needs a QQuick render frame for its model visitor;
    the bridge pumps QQuickItem::update/processEvents while waiting. There is
    no mouse input, desktop click, window activation, resize, or z-order call;
    the PWS window must merely be visible/exposed. QML Punch fields are
    switched to the Punch page first and verified together with the resulting
    PerforationParas values before preview. keep=True and keep=False are
    supported. By default the local thickness guard requires >= L2 + 0.05 mm.
    For a through-shell drain hole set allow_deeper_than_wall=True (L2 may then
    exceed the measured shell thickness). A point on a steep or narrow top
    shelf can still be rejected as `Shell is too deep`. The unsafe experimental
    AppGlobal / release-slot / window-click routes are intentionally not
    exposed by this tool any more; use the verified preview/perforate route.
    """
    return _json(bridge().punch(point_x, point_y, point_z,
                                normal_x, normal_y, normal_z,
                                d1, d2, l1, l2, keep, timeout_s, model_id,
                                allow_deeper_than_wall=allow_deeper_than_wall))


@mcp.tool()
@_batched_tool
def pw_history() -> str:
    """Read PWS's native undo/redo state without changing the scene.

    Returns can_undo/can_redo, undo_text/redo_text, undo_limit, the active
    QUndoStack and all QUndoStack objects, plus the command_manager/AppGlobal
    addresses used by the bridge.
    """
    return _json(bridge().history())


@mcp.tool()
@_serialized_tool
def pw_undo(steps: int = 1, timeout_s: float = 30.0) -> str:
    """Undo the last native PWS action(s) through command_manager::undo()."""
    return _json(bridge().undo(steps, timeout_s))


@mcp.tool()
@_serialized_tool
def pw_redo(steps: int = 1, timeout_s: float = 30.0) -> str:
    """Redo the next native PWS action(s) through command_manager::redo()."""
    return _json(bridge().redo(steps, timeout_s))


if __name__ == "__main__":
    mcp.run(transport="stdio")
