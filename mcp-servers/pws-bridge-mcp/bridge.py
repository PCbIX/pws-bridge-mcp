"""Python client for the in-process Photon Workshop bridge.

The bridge DLL is injected into the running PWS process and talks over
\\\\.\\pipe\\pws_probe_<pid>.  All operations below are structured internal calls;
nothing in this module clicks the UI or takes screenshots.
"""
from __future__ import annotations

import os
import json
import sys
import time
import re
import struct
import ctypes
import ctypes.wintypes as wt
import functools
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable

WORKSPACE = Path(__file__).resolve().parents[2]
PROBE_DIR = WORKSPACE / "tools" / "pws-probe"
if str(PROBE_DIR) not in sys.path:
    sys.path.insert(0, str(PROBE_DIR))

import probe  # noqa: E402  (shared injection/pipe helpers)


class BridgeError(RuntimeError):
    pass


class _NamedMutex:
    """Thread-safe lazy wrapper around a Windows named mutex."""

    _handles: dict[str, tuple[Any, Any]] = {}
    _init_lock = threading.Lock()

    def __init__(self, name: str, timeout_ms: int = 30000):
        self.name = name
        self.timeout_ms = timeout_ms
        self.handle = None
        self.k32 = None

    def __enter__(self):
        with _NamedMutex._init_lock:
            entry = _NamedMutex._handles.get(self.name)
            if entry is None:
                k32 = ctypes.WinDLL("kernel32", use_last_error=True)
                k32.CreateMutexW.argtypes = [wt.LPVOID, wt.BOOL, wt.LPCWSTR]
                k32.CreateMutexW.restype = wt.HANDLE
                k32.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
                k32.WaitForSingleObject.restype = wt.DWORD
                k32.ReleaseMutex.argtypes = [wt.HANDLE]
                k32.ReleaseMutex.restype = wt.BOOL
                h = k32.CreateMutexW(None, False, self.name)
                if not h:
                    raise ctypes.WinError(ctypes.get_last_error())
                entry = (h, k32)
                _NamedMutex._handles[self.name] = entry
            self.handle, self.k32 = entry
        rc = self.k32.WaitForSingleObject(self.handle, self.timeout_ms)
        if rc not in (0, 0x80):  # WAIT_OBJECT_0, WAIT_ABANDONED
            raise BridgeError("timed out waiting for mutex %s" % self.name)
        return self

    def __exit__(self, exc_type, exc, tb):
        if self.handle:
            self.k32.ReleaseMutex(self.handle)
        return False


_REQUEST_MUTEX = _NamedMutex("Local\\pws_bridge_probe_request_v1")
_OPERATION_MUTEX = _NamedMutex("Local\\pws_bridge_probe_operation_v1", 3600000)


def operation_guard():
    """Return a reentrant cross-process guard for one whole MCP operation."""
    return _NamedMutex("Local\\pws_bridge_probe_operation_v1", 3600000)


def _serialized(fn):
    """Serialize a whole high-level PWS operation across MCP processes."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with _OPERATION_MUTEX:
            target = args[0] if args else None
            if target is not None and hasattr(target, "_request_batch"):
                # One persistent probe pipe per high-level operation avoids
                # ~0.18 s pipe setup/teardown per tiny QObject/memory request.
                with target._request_batch():
                    return fn(*args, **kwargs)
            return fn(*args, **kwargs)
    return wrapper


class PWSBridge:
    """One-request-at-a-time connection to the injected PWS probe."""

    def __init__(self, dll: str | os.PathLike[str] | None = None):
        self.dll = str(dll or probe.DLL)
        self.pid: int | None = None
        self.pipe: probe.Pipe | None = None
        self._request_batch_depth = 0

    def close(self):
        if self.pipe is not None:
            # Closing the handle lets the DLL's pipe thread accept the next
            # connection; do not send 'quit' here unless the server shuts down.
            try:
                self.pipe.close()
            finally:
                self.pipe = None

    def shutdown(self):
        if self.pipe is not None:
            try:
                self.pipe.request("quit")
            except Exception:
                pass
            self.close()
        self.pid = None

    def _connect(self) -> probe.Pipe:
        if self.pipe is not None:
            return self.pipe
        pid = probe.find_pid()
        if self.pid != pid:
            probe.inject(pid, self.dll)
        try:
            self.pipe = probe.Pipe(pid, timeout=3.0)
        except Exception:
            # The DLL may have been unloaded while PWS kept the same pid.
            probe.inject(pid, self.dll)
            self.pipe = probe.Pipe(pid, timeout=3.0)
        self.pid = pid
        return self.pipe

    @contextmanager
    def _request_batch(self):
        """Keep one probe connection open for a multi-request operation."""
        with _REQUEST_MUTEX:
            self._request_batch_depth += 1
            try:
                yield
            finally:
                self._request_batch_depth -= 1
                if self._request_batch_depth == 0:
                    self.close()

    def request(self, command: str, retry: bool = True) -> dict[str, Any]:
        attempts = 5 if retry else 1
        if self._request_batch_depth > 0:
            # _request_batch already owns _REQUEST_MUTEX and the pipe.
            for attempt in range(attempts):
                try:
                    pipe = self._connect()
                    result = pipe.request(command)
                except Exception as exc:
                    self.close()
                    if attempt == attempts - 1 or not retry:
                        raise BridgeError("PWS bridge unavailable: %s" % exc) from exc
                    time.sleep(0.2)
                    continue
                if not result.get("ok", False):
                    raise BridgeError(result.get("error", "bridge command failed"))
                return result
            raise BridgeError("PWS bridge unavailable")
        for attempt in range(attempts):
            try:
                # Serialize across MCP children and release the single pipe
                # connection immediately after each request.
                with _REQUEST_MUTEX:
                    pipe = self._connect()
                    try:
                        result = pipe.request(command)
                    finally:
                        self.close()
                if not result.get("ok", False):
                    raise BridgeError(result.get("error", "bridge command failed"))
                return result
            except BridgeError:
                raise
            except Exception as exc:
                self.close()
                if attempt == attempts - 1 or not retry:
                    raise BridgeError("PWS bridge unavailable: %s" % exc) from exc
                time.sleep(0.6)
        raise BridgeError("PWS bridge unavailable")

    def ensure_ready(self) -> list[str]:
        """Dismiss stale modal dialogs before an MCP action touches PWS."""
        actions: list[str] = []
        try:
            self._dismiss_failed_hole_dialog()
        except BridgeError:
            pass
        repair = self.find_node("ModelRepairWindow")
        if repair:
            try:
                visible = bool(self.request(
                    "qvisible %s item" % repair["address"]).get("visible", False))
            except BridgeError:
                visible = False
            if visible:
                nodes = self.request("tree").get("nodes", [])
                by_id = {n["id"]: n for n in nodes}

                def under_repair(n):
                    cur = n.get("id", -1)
                    for _ in range(24):
                        if cur == repair["id"]:
                            return True
                        cur = by_id.get(cur, {}).get("parent", -1)
                    return False

                for n in nodes:
                    if not under_repair(n):
                        continue
                    if not n.get("class", "").startswith(("CusToolTipArea_", "CusLabel_")):
                        continue
                    try:
                        label = self.property(n["address"], "text").get("value")
                    except BridgeError:
                        continue
                    if str(label).strip().lower() not in (
                            "repair", "исправить", "восстановить"):
                        continue
                    cur = n
                    for _ in range(8):
                        if "Button" in cur.get("class", "") or "Btn" in cur.get("class", ""):
                            self.request("emit0 %d clicked" % int(cur["id"]))
                            actions.append("repair_dialog_repaired")
                            # Wait for PWS to finish the modal repair action.
                            deadline = time.time() + 15.0
                            while time.time() < deadline:
                                try:
                                    still = bool(self.request(
                                        "qvisible %s item" %
                                        repair["address"]).get("visible", False))
                                except BridgeError:
                                    still = False
                                if not still:
                                    break
                                time.sleep(0.3)
                            break
                        cur = by_id.get(cur.get("parent", -1))
                        if not cur:
                            break
                    break
        return actions

    def models(self) -> dict[str, Any]:
        return self.request("models")

    def model_list(self) -> list[dict[str, Any]]:
        return self.models().get("models", [])

    @staticmethod
    def _wait_for(predicate: Callable[[], bool], timeout: float, what: str):
        end = time.time() + timeout
        while time.time() < end:
            if predicate():
                return
            time.sleep(0.2)
        raise BridgeError("timed out waiting for %s" % what)

    @_serialized
    def load_file(self, path: str | os.PathLike[str], timeout: float = 30.0) -> list[dict[str, Any]]:
        path = os.path.abspath(str(path))
        if not os.path.isfile(path):
            raise FileNotFoundError(path)
        before = len(self.model_list())
        self.request("importvar " + path)
        self._wait_for(lambda: len(self.model_list()) > before, timeout, "model import: " + os.path.basename(path))
        # PWS reports the model before its geometry/camera pass has settled.
        # Two seconds here avoids Punch hitting an evaluating model.
        time.sleep(2.0)
        return self.model_list()

    def _wait_models_ready(self, expected_count: int, timeout: float = 60.0) -> list[int]:
        """Wait until the picker camera and model transforms are ready."""
        deadline = time.time() + timeout
        last_error = "not ready"
        while time.time() < deadline:
            if len(self.model_list()) >= expected_count:
                try:
                    transforms = self._model_transforms()
                except BridgeError as exc:
                    last_error = str(exc)
                else:
                    if len(transforms) >= expected_count:
                        return transforms
                    last_error = "transforms=%d expected=%d" % (
                        len(transforms), expected_count)
            time.sleep(0.5)
        raise BridgeError(
            "models did not finish evaluating within %.0f s (%s)" %
            (timeout, last_error))

    @_serialized
    def open_files(self, paths: list[str], clear_scene: bool = False,
                   timeout: float = 60.0) -> list[dict[str, Any]]:
        if clear_scene:
            self.clear_scene()
        for path in paths:
            self.load_file(path, timeout=timeout)
        return self.model_list()

    @_serialized
    def clear_scene(self, timeout: float = 30.0) -> list[dict[str, Any]]:
        # PWS's command_delete_selected_model deletes only the active row in
        # some tool states (the probe's clearscene left the last model behind).
        # Delete one model by id at a time through the working Edit-page path.
        deadline = time.time() + timeout
        while time.time() < deadline:
            models = self.model_list()
            if not models:
                return []
            try:
                self.delete_model(models[0]["id"])
            except BridgeError:
                pass
            time.sleep(0.2)
        remaining = self.model_list()
        if remaining:
            raise BridgeError(
                "scene clear timed out; remaining models: %s" %
                ", ".join("%s:%s" % (m.get("id"), m.get("name"))
                          for m in remaining))
        return []

    @_serialized
    def select(self, name: str = "all") -> dict[str, Any]:
        models = self.model_list()
        if name == "all":
            self.request("selectall")
            return {"selected": "all", "models": models}
        target = None
        for m in models:
            if str(m.get("id")) == str(name) or m.get("name") == name:
                target = m
                break
        if target is None:
            raise BridgeError("model not found: %s" % name)
        self.request("selectmodel %d" % int(target["id"]))
        # onSelectModelOnly updates the row; selectOne is what the slicer's selection state
        # uses (it makes selectedRow move from -1 to the clicked row).
        app = self.find_node("AppGlobal")
        if app:
            ml = self.call_address(app["address"], "getmodelListDataModel").get("ptr_result")
            if ml and ml != "0x0":
                self.call_address(ml, "selectOne", int(target["id"]))
        return {"selected": target["id"], "name": target.get("name", ""),
                "models": self.model_list()}

    @_serialized
    def fix_models(self, ids: list[int]) -> dict[str, Any]:
        """Run PWS's internal fixModelByIds on the given model ids."""
        if not ids:
            return {"fixed_ids": [], "models": self.model_list()}
        res = self.request("fixmodels " + ",".join(str(int(i)) for i in ids))
        return {"fixed_ids": ids, "bridge_result": res, "models": self.model_list()}

    def _slice_log(self) -> Path | None:
        logs: list[Path] = []
        # PWS 4.3.0 writes its current log into LocalLow\ANYCUBIC.  Older
        # installations/profiles may still leave a newer-looking copy in
        # Local\ANYCUBIC; search both and choose by modification time.
        userprofile = os.environ.get("USERPROFILE", "")
        localappdata = os.environ.get("LOCALAPPDATA", "")
        for base in (
            Path(userprofile) / "AppData" / "LocalLow" / "ANYCUBIC",
            Path(localappdata) / "ANYCUBIC",
        ):
            if str(base) not in ("", "."):
                logs.extend(base.glob(
                    "AnycubicPhotonWorkshop_*/Log/application_Log.log"))
        return max(logs, key=lambda p: p.stat().st_mtime) if logs else None

    @staticmethod
    def _log_tail(path: Path, offset: int) -> str:
        try:
            with open(path, "rb") as f:
                f.seek(offset)
                return f.read().decode("utf-8", "replace")
        except OSError:
            return ""

    def _qml_slice(self) -> str:
        """Return the live QmlSlice controller pointer."""
        si = self.find_node("SlicedSettingItem")
        if not si:
            raise BridgeError("SlicedSettingItem is not available")
        ptr = self.property(si["address"], "qmlSlice").get("value")
        if not (isinstance(ptr, str) and ptr.startswith("0x") and ptr != "0x0"):
            raise BridgeError("QmlSlice pointer is not available")
        return ptr

    @_serialized
    def slice(self, timeout: float = 900.0) -> dict[str, Any]:
        """Start slicing through QmlSlice.ClickSliceButton and wait until PWS's
        slicer publishes LayerImageService: updated slicer in application_Log.log."""
        log = self._slice_log()
        before = log.stat().st_size if log else 0
        before_models = self.model_list()
        before_signatures = {(m.get("id"), m.get("name"), m.get("address"))
                             for m in before_models}
        try:
            qs = self._qml_slice()
            nodes = self.request("tree").get("nodes", [])
            qnode = next((n for n in nodes
                          if str(n.get("address", "")).lower() == qs.lower()), None)
            if not qnode:
                raise BridgeError("QmlSlice is not present in the QObject tree")
            # ClickSliceButton is a signal, not an invokable method; emit the
            # signal on QmlSlice directly (no QML button click).
            clicked = {"backend": "QmlSlice.ClickSliceButton signal",
                       "result": self.request("emit0 %d ClickSliceButton" %
                                             int(qnode["id"]))}
        except BridgeError as exc:
            # Compatibility fallback for a PWS build where the signal is not
            # invokable through the generic call path.
            clicked = self.click_button("Slice Plate")
            clicked["direct_error"] = str(exc)
        model_changed = False
        prompt = None
        prompt_handled = False
        support_prompt_action = None
        evidence = None
        progress_node = self.find_node("GlobalProgressBar")
        progress_seen = False
        progress = {"present": False, "visible": False}
        started = time.time()
        deadline = time.time() + timeout
        # In a clean state the click itself slices. If it does not within a short grace
        # period, the support-check dialog is the next step (OK = support then slice).
        while time.time() < deadline:
            if log:
                tail = self._log_tail(log, before)
                hits = [l for l in tail.splitlines() if "LayerImageService: updated slicer" in l]
                if hits:
                    evidence = hits[-1]
                    break
            if not prompt_handled and time.time() > started + 3.0:
                if prompt is None:
                    prompt = self.find_node("SupportModelCheckWindow")
                if prompt:
                    prompt_handled = True
                    # Never turn an explicit slice into an implicit support
                    # generation order.  The dialog has two distinct slots:
                    # ok() adds supports and lifts the model, while
                    # directSlicing() chooses "No, Direct Slicing".
                    support_prompt_action = "direct_slicing"
                    self.call_address(prompt["address"], "directSlicing")
            after_models = self.model_list()
            after_signatures = {(m.get("id"), m.get("name"), m.get("address"))
                                for m in after_models}
            if after_models and after_signatures != before_signatures:
                model_changed = True
                evidence = "slice_model_replaced"
                break
            if progress_node:
                progress = self._progress_state(progress_node)
                if progress.get("visible"):
                    progress_seen = True
                elif progress_seen:
                    evidence = "progress_bar_completed"
                    break
            time.sleep(0.5)
        return {"finished": evidence is not None, "clicked": clicked,
                "support_prompt_handled": prompt_handled,
                "support_prompt_action": support_prompt_action,
                "log_evidence": evidence, "progress_seen": progress_seen,
                "progress": progress, "model_changed": model_changed,
                "timeout_s": timeout}

    @staticmethod
    def _pws_native_window(pid: int, title_part: str) -> int | None:
        import ctypes
        import ctypes.wintypes as wt
        user32 = ctypes.windll.user32
        found = []

        @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
        def cb(hwnd, _):
            proc = wt.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(proc))
            if proc.value != pid or not user32.IsWindowVisible(hwnd):
                return True
            cls = ctypes.create_unicode_buffer(128)
            title = ctypes.create_unicode_buffer(512)
            user32.GetClassNameW(hwnd, cls, 128)
            user32.GetWindowTextW(hwnd, title, 512)
            if cls.value == "#32770" and title_part in title.value:
                found.append(int(hwnd))
            return True

        user32.EnumWindows(cb, 0)
        return found[-1] if found else None

    @staticmethod
    def _native_set_text(hwnd: int, text: str) -> None:
        import ctypes
        import ctypes.wintypes as wt
        user32 = ctypes.windll.user32
        user32.SetWindowTextW.argtypes = [wt.HWND, wt.LPCWSTR]
        user32.SetWindowTextW.restype = wt.BOOL
        user32.SetWindowTextW(hwnd, text)

    @staticmethod
    def _native_child(hwnd: int, class_name: str, cid: int) -> int:
        import ctypes
        import ctypes.wintypes as wt
        user32 = ctypes.windll.user32
        found = []

        @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
        def cb(child, _):
            cls = ctypes.create_unicode_buffer(128)
            user32.GetClassNameW(child, cls, 128)
            if cls.value == class_name and user32.GetDlgCtrlID(child) == cid:
                found.append(int(child))
            return True

        user32.EnumChildWindows(hwnd, cb, 0)
        return found[0] if found else 0

    @staticmethod
    def _native_text(hwnd: int) -> str:
        import ctypes
        import ctypes.wintypes as wt
        user32 = ctypes.windll.user32
        buf = ctypes.create_unicode_buffer(2048)
        user32.GetWindowTextW(hwnd, buf, 2048)
        return buf.value

    @staticmethod
    def _native_children(hwnd: int, class_name: str) -> list[int]:
        import ctypes
        import ctypes.wintypes as wt
        user32 = ctypes.windll.user32
        found = []

        @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
        def cb(child, _):
            cls = ctypes.create_unicode_buffer(128)
            user32.GetClassNameW(child, cls, 128)
            if cls.value == class_name:
                found.append(int(child))
            return True

        user32.EnumChildWindows(hwnd, cb, 0)
        return found

    @_serialized
    def save_slice(self, path: str, overwrite: bool = False, timeout_s: float = 600.0) -> dict[str, Any]:
        """Save the current sliced plate through PWS's own Save to Disk action.
        PWS exposes no path argument; its native #32770 dialog is filled by window
        messages (Edit id 1001, Save button id 1), with no mouse or screenshot."""
        import ctypes
        import ctypes.wintypes as wt
        target = os.path.abspath(path)
        if not os.path.splitext(target)[1]:
            raise BridgeError("give the sliced file an extension matching the printer, e.g. .pp1m: " + target)
        if os.path.exists(target) and not overwrite:
            raise BridgeError("refusing to overwrite: " + target)
        si = self.find_node("SlicedSettingItem")
        if not si:
            raise BridgeError("SlicedSettingItem is not present")
        pd = self.property(si["address"], "currentPlateData").get("value")
        sliced = False
        if isinstance(pd, str) and pd.startswith("0x"):
            sliced = str(self.property(pd, "sliced").get("value")).lower() == "true"
        if not sliced:
            sl = self.slice(min(timeout_s, 900.0))
            if not sl.get("finished"):
                return {"saved": False, "slice": sl}
        hwnd = self._pws_native_window(self.pid, "Save to Disk")
        if not hwnd:
            sp = self.find_node("SlicedSettingPrinter")
            if not sp:
                raise BridgeError("SlicedSettingPrinter is not present")
            self.call_address(sp["address"], "saveToDisk")
            deadline = time.time() + 60.0
            while time.time() < deadline and not hwnd:
                time.sleep(0.5)
                hwnd = self._pws_native_window(self.pid, "Save to Disk")
        if not hwnd:
            raise BridgeError("PWS Save to Disk dialog did not open")
        user32 = ctypes.windll.user32
        edit = self._native_child(hwnd, "Edit", 1001)
        save = self._native_child(hwnd, "Button", 1)
        if not edit or not save:
            raise BridgeError("Save to Disk dialog controls not found")
        user32.SendMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
        user32.SendMessageW.restype = wt.LPARAM
        folder = ""
        for tb in self._native_children(hwnd, "ToolbarWindow32"):
            t = self._native_text(tb)
            if t.startswith("Address: "):
                folder = t[len("Address: "):].strip()
                break
        if not folder:
            raise BridgeError("could not read PWS default save folder")
        existing = set()
        try:
            existing = {p.name for p in Path(folder).iterdir() if p.is_file()}
        except OSError:
            pass
        # Click the dialog's own Save button without editing its filename. The common
        # dialog keeps the filename internally; setting the edit control's text alone
        # is not enough. The resulting app-written file is moved to the requested path.
        user32.SendMessageW(save, 0x00F5, 0, 0)  # BM_CLICK
        deadline = time.time() + timeout_s
        last_size = -1
        found_path = None
        while time.time() < deadline:
            try:
                candidates = [p for p in Path(folder).iterdir()
                              if p.is_file() and p.name not in existing and
                              p.suffix.lower() == os.path.splitext(target)[1].lower()]
            except OSError:
                candidates = []
            if candidates:
                candidate = max(candidates, key=lambda p: p.stat().st_mtime)
                size = candidate.stat().st_size
                if size > 0 and size == last_size:
                    found_path = candidate
                    if os.path.abspath(str(candidate)) != target:
                        if os.path.exists(target) and not overwrite:
                            raise BridgeError("refusing to overwrite: " + target)
                        os.replace(candidate, target)
                    return {"saved": True, "path": target, "bytes": size,
                            "pws_default_name": candidate.name,
                            "pws_default_folder": folder, "overwrite": overwrite}
                last_size = size
            time.sleep(0.5)
        return {"saved": False, "path": target, "folder": folder,
                "error": "file did not appear before timeout"}

    @_serialized
    def camera_snapshot(self, path: str | None = None, method: str = "modelPrevImage",
                        ensure_slice: bool = True, timeout_s: float = 900.0) -> dict[str, Any]:
        """Return a PWS camera/plate preview image (QImage) as PNG, not a desktop screenshot.
        These preview QImages are populated by PWS's plate slicer; when no image exists,
        ensure_slice=True runs PWS's own slice first."""
        if method not in ("modelPrevImage", "prevSceneImage", "prev2SceneImage",
                          "cloudPrevImage", "prevSceneFileImage"):
            raise BridgeError("unsupported camera image method: " + method)
        target = Path(path) if path else (
            WORKSPACE / "out" / "pws-camera" /
            ("camera-%s.png" % time.strftime("%Y%m%d-%H%M%S")))
        if not target.is_absolute():
            target = WORKSPACE / target
        target.parent.mkdir(parents=True, exist_ok=True)
        pf = self.find_node("PhotonFrameBufferObject")
        if not pf:
            raise BridgeError("PhotonFrameBufferObject is not present")

        def grab():
            try:
                return self.request("grabimage %s %s %s" %
                                    (pf["address"], method, str(target)))
            except BridgeError as exc:
                return {"ok": False, "error": str(exc)}

        res = grab()
        sliced_now = False
        if not res.get("ok"):
            try:
                self.call_address(pf["address"], "capturePrev", "true")
            except BridgeError:
                pass
            time.sleep(1.0)
            res = grab()
        if not res.get("ok") and ensure_slice:
            if not self.model_list():
                raise BridgeError("no models on the plate to render")
            self.slice(min(timeout_s, 900.0))
            sliced_now = True
            res = grab()
        if not res.get("ok"):
            raise BridgeError("camera preview image is empty: %s" % res.get("error", "unknown"))
        return {"ok": True, "path": str(target), "method": method,
                "width": res.get("width"), "height": res.get("height"),
                "sliced_now": sliced_now, "source": "PWS in-app camera preview QImage"}

    def find_node(self, class_prefix: str) -> dict[str, Any] | None:
        for n in self.request("tree").get("nodes", []):
            if n.get("class", "").startswith(class_prefix):
                return n
        return None

    def _left_panel_manager(self) -> dict[str, Any]:
        """Return PWS's LeftPanelManager QML controller.

        It is not always a child in the QObject tree: in PWS 4.3.0 it is the
        `leftPanelManager` property of the QML singleton `QmlViewManager`.
        """
        nodes = self.request("tree").get("nodes", [])
        lp = next((n for n in nodes
                   if n.get("class", "").startswith("LeftPanelManager")), None)
        if lp:
            return lp
        vm = next((n for n in nodes
                   if n.get("class", "").startswith("QmlViewManager")), None)
        if vm:
            ptr = self.property(vm["address"], "leftPanelManager").get("value")
            if isinstance(ptr, str) and ptr.startswith("0x") and ptr != "0x0":
                return {"class": "LeftPanelManager", "address": ptr,
                        "via": "QmlViewManager.leftPanelManager"}
        raise BridgeError("LeftPanelManager is not available")

    def _switch_left_panel(self, kind: str, page: int | None = None) -> dict[str, Any]:
        """Open a left tool panel through LeftPanelManager's invokables.

        PWS 4.3.0's QML buttons are found by scanning ~650 labels through the
        pipe, which is slow.  LeftPanelManager exposes switchPlacingPage,
        switchEditPage and switchHollowPage directly.  The native method is
        tried with the requested page first and then without an argument for
        builds whose switch methods take no parameter.
        """
        methods = {"placing": "switchPlacingPage", "edit": "switchEditPage",
                   "hollow": "switchHollowPage"}
        if kind not in methods:
            raise BridgeError("unknown left panel kind: %s" % kind)
        method = methods[kind]
        attempts: list[tuple[Any, ...]] = []
        if kind == "placing" and page is not None:
            attempts.append((int(page),))
        attempts.append(())
        errors: list[str] = []
        try:
            lp = self._left_panel_manager()
            for args in attempts:
                try:
                    res = self.call_address(lp["address"], method, *args)
                    return {"backend": "LeftPanelManager.%s" % method,
                            "args": list(args), "result": res}
                except BridgeError as exc:
                    errors.append(str(exc))
        except BridgeError as exc:
            errors.append(str(exc))
        # Compatibility fallback for a PWS build where the method signature
        # is not reachable through the generic scalar call path.
        label = {"placing": "Placing", "edit": "Edit",
                 "hollow": "Hollow/Punch"}[kind]
        try:
            res = self.click_button(label)
            return {"backend": "button", "label": label, "result": res,
                    "direct_errors": errors}
        except BridgeError as exc:
            errors.append(str(exc))
            raise BridgeError("LeftPanelManager.%s failed: %s" %
                              (method, "; ".join(errors)))

    def property(self, address: str, name: str) -> dict[str, Any]:
        return self.request("prop_addr %s %s" % (address, name))

    def set_property(self, address: str, name: str, value) -> dict[str, Any]:
        return self.request("setprop_addr %s %s %s" % (address, name, value))

    def call_address(self, address: str, method: str, *args) -> dict[str, Any]:
        cmd = "call %s %s" % (address, method)
        if args:
            cmd += " " + " ".join(str(a) for a in args)
        return self.request(cmd)

    def model_properties(self, model: dict[str, Any]) -> dict[str, Any]:
        out = {"id": model.get("id"), "name": model.get("name", ""),
               "address": model.get("address", "")}
        for key in ("visible", "selected", "status", "supportStatus", "meshSupported"):
            try:
                r = self.property(model["address"], key)
                out[key] = r.get("value", r.get("value_hex"))
            except BridgeError:
                out[key] = None
        return out

    def models_with_properties(self) -> list[dict[str, Any]]:
        return [self.model_properties(m) for m in self.model_list()]

    @_serialized
    def auto_support(self, generate: bool = True) -> dict[str, Any]:
        """Generate/modify supports through SupportConfWindow.qmlSupport.

        The current SupportScript (owned by SupportProfileManager) is used.  Parameters
        of that script can be changed through its QObject properties.
        """
        win = self.find_node("SupportConfWindow_")
        if not win:
            raise BridgeError("SupportConfWindow object not found")
        qml = self.property(win["address"], "qmlSupport")
        ptr = qml.get("value")
        if not (isinstance(ptr, str) and ptr.startswith("0x")):
            raise BridgeError("qmlSupport pointer not available")
        res = self.call_address(ptr, "genAutoSupport", "true" if generate else "false")
        return {"bridge_result": res, "models": self.models_with_properties()}

    def environment(self) -> dict[str, Any]:
        modules = self.request("modules").get("modules", [])
        out = {
            "pws_pid": self.pid,
            "probe": self.request("ping"),
            "module_count": len(modules),
            "probe_module": next((m for m in modules
                                  if m.get("name", "").lower() == "pws_probe.dll"), None),
            "pws_module": next((m for m in modules
                                if m.get("name", "").lower() == "anycubicphotonworkshop.exe"), None),
            "model_count": self.models().get("count", 0),
        }
        main = next((m for m in modules
                     if m.get("name", "").lower() == "mainwindow.dll"), None)
        out["mainwindow_module"] = main
        if main:
            base = int(str(main.get("base", "0")), 16)
            try:
                out["gizmo_controller"] = "0x%x" % self._read_u64(base + 0x3b61898)
            except BridgeError as exc:
                out["gizmo_controller_error"] = str(exc)
            try:
                self._read_mem(base + 0x4dbbb0, 1)
                out["punch_preview_rva_readable"] = True
            except BridgeError as exc:
                out["punch_preview_rva_readable"] = False
                out["punch_preview_rva_error"] = str(exc)
        return out

    def meta_info(self, class_prefix: str) -> dict[str, Any]:
        """Return QMetaObject properties/methods for the first matching QObject."""
        if class_prefix.startswith("GizmoController"):
            base = self._mainwindow_base()
            ptr = self._read_u64(base + 0x3b61898)
            if not ptr:
                raise BridgeError("GizmoController pointer is unavailable")
            meta = self.request("meta_addr " + hex(ptr))
            return {
                "node": {"class": "GizmoController", "address": hex(ptr)},
                "properties": meta.get("properties", []),
                "methods": meta.get("methods", []),
            }
        node = self.find_node(class_prefix)
        if not node:
            raise BridgeError("QObject not found: %s" % class_prefix)
        meta = self.request("meta_addr " + node["address"])
        return {
            "node": {k: node.get(k) for k in ("id", "class", "address")},
            "properties": meta.get("properties", []),
            "methods": meta.get("methods", []),
        }

    def inventory(self) -> dict[str, Any]:
        nodes = self.request("tree").get("nodes", [])
        classes: dict[str, int] = {}
        for n in nodes:
            name = n.get("class", "")
            classes[name] = classes.get(name, 0) + 1
        keys = {
            "AppGlobal": "AppGlobal", "command_manager": "command_manager",
            "PhotonFrameBufferObject": "PhotonFrameBufferObject",
            "SupportConfWindow": "SupportConfWindow_", "D3dToolPage": "D3dToolPage_",
            "SlicedSettingItem": "SlicedSettingItem_",
            "SlicedSettingPrinter": "SlicedSettingPrinter_",
        }
        present = {}
        for label, pref in keys.items():
            present[label] = [n["id"] for n in nodes
                              if n.get("class", "").startswith(pref)]
        return {"node_count": len(nodes), "class_count": len(classes),
                "key_objects": present,
                "largest_classes": sorted(classes.items(), key=lambda kv: -kv[1])[:20]}

    def control_map(self) -> dict[str, Any]:
        """Structured map of the live internal controllers (the replacement for the old
        UIA pw_controls). No coordinates, mouse or screenshots are involved."""
        nodes = self.request("tree").get("nodes", [])
        by_id = {n["id"]: n for n in nodes}
        prefixes = ("AppGlobal", "command_manager", "PhotonFrameBufferObject",
                    "PlaceWindow", "RotateModelWindow", "LayoutModelWindow",
                    "SupportConfWindow", "SlicedSettingItem", "SlicedSettingPrinter",
                    "QmlViewManager", "LeftPanelManager")
        out = {"controllers": {}}
        for prefix in prefixes:
            n = next((x for x in nodes if x.get("class", "").startswith(prefix + "_")
                      or x.get("class") == prefix), None)
            if not n:
                out["controllers"][prefix] = None
                continue
            entry = {"class": n["class"], "node": n["id"], "address": n["address"]}
            out["controllers"][prefix] = entry
        ag = out["controllers"].get("AppGlobal")
        if ag:
            ml = self.call_address(ag["address"], "getmodelListDataModel").get("ptr_result")
            out["controllers"]["ModelListDataModel"] = {"address": ml}
        pw = out["controllers"].get("PlaceWindow")
        if pw:
            pm = self.property(pw["address"], "placeManager").get("value")
            out["controllers"]["PlaceManager"] = {"address": pm}
        sc = out["controllers"].get("SupportConfWindow")
        if sc:
            for prop, label in (("qmlSupport", "QmlSupport"),
                                ("currentSupportScript", "SupportScript")):
                out["controllers"][label] = {
                    "address": self.property(sc["address"], prop).get("value")}
        si = out["controllers"].get("SlicedSettingItem")
        if si:
            for prop, label in (("qmlSlice", "QmlSlice"),
                                ("printOptionsConfig", "PrintOptionsConfig")):
                out["controllers"][label] = {
                    "address": self.property(si["address"], prop).get("value")}
        vm = out["controllers"].get("QmlViewManager")
        if vm:
            for prop, label in (("leftPanelManager", "LeftPanelManager"),
                                ("plateDataModel", "PlateDataModel"),
                                ("supportProfileManager", "SupportProfileManager")):
                try:
                    out["controllers"][label] = {
                        "address": self.property(vm["address"], prop).get("value")}
                except BridgeError:
                    pass
        return out

    def recovery_dialog(self) -> dict[str, Any]:
        """Report the PWS Scene File recovery prompt (QML ConfirmDialog).
        Detection is by the real QQuickItem visibility of its 'Scene File' title."""
        nodes = self.request("tree").get("nodes", [])
        by_id = {n["id"]: n for n in nodes}
        for dlg in nodes:
            if not dlg.get("class", "").startswith("ConfirmDialog_"):
                continue
            def under(n):
                cur = n["id"]
                for _ in range(16):
                    if cur == dlg["id"]:
                        return True
                    cur = by_id.get(cur, {}).get("parent", -1)
                return False
            texts = []
            for n in nodes:
                if not under(n) or not n.get("class", "").startswith(
                        ("CusToolTipArea_", "CusLabel_")):
                    continue
                try:
                    txt = self.property(n["address"], "text").get("value")
                except BridgeError:
                    continue
                texts.append((n, txt))
            title = next((n for n, txt in texts if txt == "Scene File"), None)
            if title is None:
                continue
            try:
                visible = self.request("qvisible %s item" % title["address"]).get("visible")
            except BridgeError:
                visible = False
            if not visible:
                continue
            try:
                desc = self.property(dlg["address"], "descrition").get("value", "")
            except BridgeError:
                desc = ""
            labels = {}
            for key in ("leftBtnText", "midBtnText", "rightBtnText"):
                try:
                    labels[key] = self.property(dlg["address"], key).get("value", "")
                except BridgeError:
                    labels[key] = ""
            buttons = {}
            for label in set(labels.values()):
                if not label or label == "Non":
                    continue
                for n, txt in texts:
                    if txt != label:
                        continue
                    cur = n
                    for _ in range(8):
                        if "Button" in cur.get("class", "") or "Btn" in cur.get("class", ""):
                            buttons[label] = cur
                            break
                        parent = by_id.get(cur.get("parent", -1))
                        if not parent:
                            break
                        cur = parent
            return {"present": True, "dialog": dlg, "description": desc,
                    "labels": labels, "buttons": {
                        k: {"id": v["id"], "class": v["class"], "address": v["address"]}
                        for k, v in buttons.items()}}
        return {"present": False}

    @_serialized
    def apply_support_script(self, name: str) -> dict[str, Any]:
        """Apply a factory support preset (Light/Medium/Heavy) from PWS's own
        support_config.json to the live QmlSupport.currentSupportScript wrappers."""
        base = Path(os.environ.get("LOCALAPPDATA", "")) / "ANYCUBIC"
        files = list(base.glob("AnycubicPhotonWorkshop_*/support_type/support_config.json"))
        if not files:
            raise BridgeError("PWS support_config.json not found")
        cfg_path = max(files, key=lambda p: p.stat().st_mtime)
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
        preset = None
        for entry in data.get("factory_support", []):
            for part in entry:
                p = part.get("property", {}) if isinstance(part, dict) else {}
                if str(p.get("support_name", "")).lower() == str(name).lower():
                    preset = entry
                    break
            if preset is not None:
                break
        if preset is None:
            raise BridgeError("support preset not found: %s (available: Light/Medium/Heavy)" % name)
        spec = {}
        sections = []
        for part in preset:
            if not isinstance(part, dict) or "property" in part:
                continue
            for section, vals in part.items():
                if isinstance(vals, dict):
                    sections.append(section)
                    spec.update(vals)
        win = self.find_node("SupportConfWindow_")
        if not win:
            raise BridgeError("SupportConfWindow not found")
        script_ptr = self.property(win["address"], "currentSupportScript").get("value")
        if not (isinstance(script_ptr, str) and script_ptr.startswith("0x")):
            raise BridgeError("currentSupportScript pointer unavailable")
        wrappers = {}
        for sub in ("supportAnchors", "supportConnection", "supportBar",
                    "supportBase", "supportAdvance"):
            sp = self.property(script_ptr, sub).get("value")
            if not (isinstance(sp, str) and sp.startswith("0x")):
                continue
            md = self.request("meta_addr " + sp)
            for p in md.get("properties", []):
                pname = p.get("name", "")
                if pname in spec and pname not in wrappers:
                    wp = self.property(sp, pname).get("value")
                    if isinstance(wp, str) and wp.startswith("0x"):
                        wrappers[pname] = wp
        applied, missing = [], []
        for key, value in spec.items():
            wp = wrappers.get(key)
            if not wp:
                missing.append(key)
                continue
            if isinstance(value, bool):
                val = "true" if value else "false"
            else:
                val = str(value)
            self.set_property(wp, "currentValue", val)
            applied.append(key)
        try:
            self.call_address(script_ptr, "setsupport_name", str(name))
        except BridgeError:
            pass
        return {"preset": name, "config": str(cfg_path),
                "sections": sections, "applied_fields": len(applied),
                "missing_fields": missing}

    @_serialized
    def hollow(self, wall_thickness_mm: float | None = None,
               accuracy_mm: float | None = None,
               cell_size_mm: float | None = 10.0,
               structure_radius_mm: float | None = 1.0,
               lattice_structure: int | None = 0,
               filter_type: int | None = 0,
               max_cavity_number: int | None = 50) -> dict[str, Any]:
        """Set Hollow panel spinboxes and press its internal Apply/Update button.
        PWS quantizes the spinboxes to its step; the read-back values are returned.
        lattice_structure is PWS's native HollowPunchingWindow.latticeStructure
        value: 0 = BCC (default), 1 = FCC, 2 = None (clean two-shell hollow).
        The defaults here are BCC with CS=10.0 mm and SR=1.0 mm. Pass None to
        leave a particular control at its current value. filter_type defaults
        to 0 (Number), and max_cavity_number defaults to 50; both are read back."""
        root = self.find_node("HollowPunchingWindow_")
        if not root:
            self._switch_left_panel("hollow")
            time.sleep(0.6)
            root = self.find_node("HollowPunchingWindow_")
        if not root:
            raise BridgeError("HollowPunchingWindow is not available")
        lattice_before = lattice_after = None
        if lattice_structure is not None:
            lattice_before = self.property(
                root["address"], "latticeStructure").get("value")
            self.set_property(root["address"], "latticeStructure",
                              int(lattice_structure))
            time.sleep(0.2)
            lattice_after = self.property(
                root["address"], "latticeStructure").get("value")
        filter_before = filter_after = None
        if filter_type is not None:
            for prop in ("hollow_filterType", "filterType"):
                try:
                    filter_before = self.property(
                        root["address"], prop).get("value")
                    self.set_property(root["address"], prop, int(filter_type))
                    time.sleep(0.1)
                    filter_after = self.property(
                        root["address"], prop).get("value")
                    break
                except BridgeError:
                    filter_before = filter_after = None
        max_cavity_before = max_cavity_after = None
        if max_cavity_number is not None:
            for prop in ("hollow_maxCavityNum", "maxCavityNum"):
                try:
                    max_cavity_before = self.property(
                        root["address"], prop).get("value")
                    self.set_property(
                        root["address"], prop, int(max_cavity_number))
                    time.sleep(0.1)
                    max_cavity_after = self.property(
                        root["address"], prop).get("value")
                    break
                except BridgeError:
                    max_cavity_before = max_cavity_after = None
        nodes = self.request("tree").get("nodes", [])
        by_id = {n["id"]: n for n in nodes}

        def under(n):
            cur = n["id"]
            for _ in range(20):
                if cur == root["id"]:
                    return True
                cur = by_id.get(cur, {}).get("parent", -1)
            return False

        def text_of(n):
            try:
                return self.property(n["address"], "text").get("value")
            except BridgeError:
                return ""

        def descends_from(n, ancestor_id):
            cur = n.get("id", -1)
            for _ in range(20):
                if cur == ancestor_id:
                    return True
                cur = by_id.get(cur, {}).get("parent", -1)
            return False

        # Filter Type is a QQuickRectangle option group with currentIndex
        # (0=Number, 1=Volume, 2=None), not the root's hollow_filterType alias
        # in this PWS build. Locate the group by its Number/Volume option rows.
        filter_group = None
        if filter_type is not None:
            for n in nodes:
                if not under(n) or "Rectangle" not in n.get("class", ""):
                    continue
                try:
                    self.property(n["address"], "currentIndex")
                except BridgeError:
                    continue
                texts = set()
                for d in nodes:
                    if not d.get("class", "").startswith(("CusToolTipArea_", "CusLabel_")):
                        continue
                    if descends_from(d, n["id"]):
                        t = text_of(d)
                        if t:
                            texts.add(t)
                if "Number" in texts and "Volume" in texts:
                    filter_group = n
                    break
            if filter_group:
                try:
                    filter_before = self.property(
                        filter_group["address"], "currentIndex").get("value")
                    self.set_property(
                        filter_group["address"], "currentIndex", int(filter_type))
                    time.sleep(0.1)
                    filter_after = self.property(
                        filter_group["address"], "currentIndex").get("value")
                except BridgeError:
                    filter_before = filter_after = None

        labels = ("Wall Thickness(mm)", "Accuracy(mm)", "Cell Size(mm)",
                  "Structure Radius(mm)", "Max Cavity Number")
        wanted = {"Wall Thickness(mm)": wall_thickness_mm,
                  "Accuracy(mm)": accuracy_mm, "Cell Size(mm)": cell_size_mm,
                  "Structure Radius(mm)": structure_radius_mm,
                  "Max Cavity Number": max_cavity_number}
        grids = {}
        for n in nodes:
            if under(n) and n.get("class", "").startswith("CusToolTipArea_"):
                t = text_of(n)
                if t in labels:
                    cur = n
                    for _ in range(8):
                        cur = by_id.get(cur.get("parent", -1))
                        if not cur:
                            break
                        if "GridLayout" in cur.get("class", ""):
                            grids[cur["id"]] = cur
                            break
        spin_map = {}
        for grid_id, grid in grids.items():
            children = sorted((n for n in nodes if n.get("parent") == grid_id),
                              key=lambda x: x["id"])
            label_children = []
            spin_children = []
            for c in children:
                if c.get("class", "").startswith("CusLabel_"):
                    found = ""
                    for d in nodes:
                        if d.get("id") == c["id"]:
                            continue
                        cur = d["id"]
                        while cur in by_id:
                            if cur == c["id"]:
                                if d.get("class", "").startswith("CusToolTipArea_"):
                                    found = text_of(d)
                                break
                            cur = by_id[cur].get("parent", -1)
                        if found:
                            break
                    label_children.append(found)
                elif "Spinbox_Enter" in c.get("class", ""):
                    spin_children.append(c)
            for lab, spin in zip(label_children, spin_children):
                if lab in wanted:
                    spin_map[lab] = spin
        # Max Cavity Number is in a ColumnLayout rather than the GridLayout
        # used by wall thickness: find the nearest layout ancestor that owns
        # a Spinbox_Enter descendant.
        if "Max Cavity Number" not in spin_map:
            for n in nodes:
                if not under(n) or not n.get("class", "").startswith("CusToolTipArea_"):
                    continue
                if text_of(n) != "Max Cavity Number":
                    continue
                cur = n
                for _ in range(14):
                    cur = by_id.get(cur.get("parent", -1))
                    if not cur:
                        break
                    if "Layout" not in cur.get("class", ""):
                        continue
                    candidates = [
                        d for d in nodes
                        if "Spinbox_Enter" in d.get("class", "")
                        and descends_from(d, cur["id"])]
                    if candidates:
                        spin_map["Max Cavity Number"] = candidates[0]
                        break
                if "Max Cavity Number" in spin_map:
                    break
        before, after, attempts = {}, {}, {}
        for lab, node in spin_map.items():
            before[lab] = self.property(node["address"], "realValue").get("value")
            if wanted[lab] is not None:
                attempts[lab] = self.set_property(node["address"], "realValue",
                                                  float(wanted[lab]))
            after[lab] = self.property(node["address"], "realValue").get("value")
        if "Max Cavity Number" in before:
            max_cavity_before = before["Max Cavity Number"]
            max_cavity_after = after["Max Cavity Number"]
        missing_controls = [lab for lab, value in wanted.items()
                            if value is not None and lab not in spin_map]
        if missing_controls:
            raise BridgeError(
                "Hollow controls not found or not writable: %s" %
                ", ".join(missing_controls))
        if filter_type is not None and (filter_before is None or filter_after is None):
            raise BridgeError("Hollow Filter Type control not found or not readable")
        if filter_type is not None and filter_group is None:
            raise BridgeError("Hollow Filter Type option group not found")
        for lab, value in wanted.items():
            if value is None or lab not in after:
                continue
            try:
                got = float(str(after[lab]).replace(",", "."))
                expected = float(value)
            except (TypeError, ValueError):
                raise BridgeError(
                    "Hollow read-back for %s is not numeric: %r" % (lab, after[lab]))
            if abs(got - expected) > 0.051:
                raise BridgeError(
                    "Hollow read-back mismatch for %s: requested %s, got %s" %
                    (lab, expected, got))
        if filter_type is not None:
            try:
                if int(float(str(filter_after))) != int(filter_type):
                    raise BridgeError(
                        "Hollow Filter Type read-back mismatch: requested %s, got %s" %
                        (filter_type, filter_after))
            except (TypeError, ValueError):
                raise BridgeError("Hollow Filter Type read-back is not numeric: %s" %
                                  filter_after)
        if max_cavity_number is not None:
            if "Max Cavity Number" not in after:
                raise BridgeError("Hollow Max Cavity Number read-back is missing")
            try:
                cavity_got = float(str(after["Max Cavity Number"]).replace(",", "."))
            except (TypeError, ValueError):
                raise BridgeError("Hollow Max Cavity Number read-back is not numeric: %r" %
                                  after.get("Max Cavity Number"))
            if abs(cavity_got - float(max_cavity_number)) > 0.01:
                raise BridgeError(
                    "Hollow Max Cavity Number read-back mismatch: requested %s, got %s" %
                    (max_cavity_number, cavity_got))
        if lattice_structure is not None:
            if lattice_after is None:
                raise BridgeError("Hollow latticeStructure read-back is missing")
            if int(lattice_after) != int(lattice_structure):
                raise BridgeError(
                    "Hollow latticeStructure read-back mismatch: requested %s, got %s" %
                    (lattice_structure, lattice_after))
        btn = None
        for n in nodes:
            if under(n) and n.get("class", "").startswith("CusToolTipArea_") and \
                    text_of(n) == "Apply/Update":
                cur = n
                for _ in range(8):
                    if "Btn" in cur.get("class", "") or "Button" in cur.get("class", ""):
                        btn = cur
                        break
                    cur = by_id.get(cur.get("parent", -1))
                    if not cur:
                        break
                break
        if not btn:
            raise BridgeError("hollow Apply/Update button not found")
        selected_models = [m for m in self.models_with_properties()
                           if m.get("selected")]
        selected_id = int(selected_models[0]["id"]) if selected_models else None
        before_geom = None
        if selected_id is not None:
            try:
                g0 = self.geometry(selected_id, include_mesh=False)
                before_geom = (g0.get("vertex_count"), g0.get("triangle_count"))
            except BridgeError:
                before_geom = None
        log = self._slice_log()
        before_log = log.stat().st_size if log else 0
        clicked = self.request("emit0 %d clicked" % int(btn["id"]))
        evidence = None
        progress_node = self.find_node("GlobalProgressBar")
        progress = {"present": False, "visible": False}
        progress_seen = False
        completed = False
        last_sig = None
        next_geom_probe = time.time() + 3.0
        deadline = time.time() + 180.0
        grace_until = time.time() + 5.0
        while time.time() < deadline:
            tail = self._log_tail(log, before_log) if log else ""
            # Match only completion records.  "TASK_HOLLOW_MESH" also occurs
            # in HandleTaskStarted at the beginning of the job; treating that
            # as completion used to return before the Hollow worker finished.
            hits = [l for l in tail.splitlines()
                    if "TASK_HOLLOW_MESH" in l and
                    ("HandleTaskCompleted" in l or "HandleHollowMesh" in l or
                     "onModelHollowed" in l or "任务完成" in l)]
            if hits:
                evidence = hits[-1]
                completed = True
                break
            # Geometry is only a fallback when the completion log is missing.
            # Do not pull the full mesh every second (the log event is emitted
            # at completion by HandleHollowMesh/HandleTaskCompleted).
            if (selected_id is not None and before_geom is not None and
                    time.time() >= next_geom_probe):
                next_geom_probe = time.time() + 3.0
                try:
                    g1 = self.geometry(selected_id, include_mesh=False)
                    sig = (g1.get("vertex_count"), g1.get("triangle_count"))
                except BridgeError:
                    sig = None
                if sig is not None and sig != before_geom:
                    # Require two identical changed reads so a partially
                    # rebuilt mesh is not mistaken for completion.
                    if last_sig == sig:
                        evidence = "geometry_changed"
                        completed = True
                        break
                    last_sig = sig
                else:
                    last_sig = None
            if progress_node:
                progress = self._progress_state(progress_node)
                active = bool(progress.get("visible")) or bool(progress.get("clickCancel"))
                if active:
                    progress_seen = True
                elif progress_seen:
                    break
            if (not progress_seen and time.time() > grace_until and
                    (selected_id is None or before_geom is None)):
                break
            time.sleep(1.0)
        out = {"fields_before": before, "fields_after": after,
               "set_results": attempts, "clicked": clicked,
               "lattice_structure_before": lattice_before,
               "lattice_structure_after": lattice_after,
               "hollow_filterType_before": filter_before,
               "hollow_filterType_after": filter_after,
               "hollow_maxCavityNum_before": max_cavity_before,
               "hollow_maxCavityNum_after": max_cavity_after,
                "log_evidence": evidence,
                "progress": progress,
                "progress_seen": progress_seen,
                "completion_verified": completed or evidence is not None}
        try:
            out["models"] = self.models_with_properties()
        except BridgeError as exc:
            out["models_error"] = str(exc)
        if int(lattice_structure) == 2 if lattice_structure is not None else False:
            out["warning"] = (
                "Infill disabled: lattice_structure=2 means None (clean two-shell "
                "hollow). The default is lattice_structure=0 (BCC), CS=10.0 mm, "
                "SR=1.0 mm. Omit lattice_structure or pass 0 for BCC.")
        return out

    def _mainwindow_base(self) -> int:
        for mod in self.request("modules").get("modules", []):
            if str(mod.get("name", "")).lower() == "mainwindow.dll":
                return int(str(mod["base"]), 16)
        raise BridgeError("mainwindow.dll is not loaded in PWS")

    def _read_mem(self, address: int, size: int) -> bytes:
        pid = int(self.pid or 0)
        if not pid:
            raise BridgeError("PWS bridge is not connected")
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
        k32.OpenProcess.restype = wt.HANDLE
        k32.ReadProcessMemory.argtypes = [
            wt.HANDLE, wt.LPVOID, wt.LPVOID, ctypes.c_size_t,
            ctypes.POINTER(ctypes.c_size_t)]
        k32.ReadProcessMemory.restype = wt.BOOL
        k32.CloseHandle.argtypes = [wt.HANDLE]
        k32.CloseHandle.restype = wt.BOOL
        hp = k32.OpenProcess(0x0410, False, pid)
        if not hp:
            raise BridgeError("OpenProcess(VM_READ) failed for PWS pid %d" % pid)
        try:
            buf = ctypes.create_string_buffer(size)
            got = ctypes.c_size_t()
            ok = k32.ReadProcessMemory(hp, ctypes.c_void_p(address), buf, size,
                                       ctypes.byref(got))
            if not ok or got.value != size:
                raise BridgeError("ReadProcessMemory failed at 0x%x" % address)
            return buf.raw
        finally:
            k32.CloseHandle(hp)

    def _read_u64(self, address: int) -> int:
        return struct.unpack("<Q", self._read_mem(address, 8))[0]

    def _write_mem(self, address: int, data: bytes) -> None:
        pid = int(self.pid or 0)
        if not pid:
            raise BridgeError("PWS bridge is not connected")
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
        k32.OpenProcess.restype = wt.HANDLE
        k32.WriteProcessMemory.argtypes = [
            wt.HANDLE, wt.LPVOID, wt.LPCVOID, ctypes.c_size_t,
            ctypes.POINTER(ctypes.c_size_t)]
        k32.WriteProcessMemory.restype = wt.BOOL
        k32.CloseHandle.argtypes = [wt.HANDLE]
        k32.CloseHandle.restype = wt.BOOL
        hp = k32.OpenProcess(0x0438, False, pid)
        if not hp:
            raise BridgeError("OpenProcess(VM_READ|VM_WRITE) failed for PWS pid %d" % pid)
        try:
            got = ctypes.c_size_t()
            ok = k32.WriteProcessMemory(
                hp, ctypes.c_void_p(address), data, len(data),
                ctypes.byref(got))
            if not ok or got.value != len(data):
                raise BridgeError("WriteProcessMemory failed at 0x%x" % address)
        finally:
            k32.CloseHandle(hp)

    def _rtti_class_name(self, vptr: int, modules: list[dict]) -> str:
        """Best-effort MSVC RTTI name for a vtable pointer."""
        module_base = None
        for mod in modules:
            base = int(str(mod.get("base", "0")), 16)
            size = int(mod.get("size", 0))
            if base <= vptr < base + size:
                module_base = base
                break
        if module_base is None:
            return ""
        try:
            col = self._read_u64(vptr - 8)
            if not (module_base <= col < module_base + 0x10000000):
                return ""
            sig, _off, _cd, td, _cd2 = struct.unpack(
                "<IIIII", self._read_mem(col, 20))
            if sig != 1 or not td:
                return ""
            raw = self._read_mem(module_base + td + 16, 160)
        except BridgeError:
            return ""
        name = raw.split(b"\0", 1)[0].decode("utf-8", "replace")
        return name[4:] if name.startswith(".?AV") else name

    def _model_transforms(self) -> list[int]:
        """Find all active slice_manager::osg_model_transform nodes in order."""
        base = self._mainwindow_base()
        picker = self._read_u64(base + 0x3b6ba20)
        camera = self._read_u64(picker + 0x250) if picker else 0
        if not camera:
            raise BridgeError("PWS picker camera pointer is unavailable")
        modules = self.request("modules").get("modules", [])
        queue: list[tuple[int, int]] = [(camera, 0)]
        seen: set[int] = set()
        found: list[int] = []
        while queue:
            node, depth = queue.pop(0)
            if node in seen:
                continue
            seen.add(node)
            if len(seen) > 4096:
                break
            try:
                cls = self._rtti_class_name(self._read_u64(node), modules)
            except BridgeError:
                continue
            if "osg_model_transform" in cls:
                found.append(node)
                continue
            if depth >= 16:
                continue
            descend = any(token in cls for token in (
                "Group", "Switch", "Transform", "Camera", "Clip",
                "Projection", "AnyFX::", "osg_model_group"))
            if not descend:
                continue
            try:
                count = int(self.request("osgnum 0x%x" % node).get("children", 0))
            except BridgeError:
                continue
            for index in range(min(max(count, 0), 64)):
                try:
                    child = self.request(
                        "osgchild 0x%x %d" % (node, index)).get("address")
                except BridgeError:
                    break
                if child and child != "0x0":
                    queue.append((int(child, 16), depth + 1))
        if not found:
            raise BridgeError("active osg_model_transform was not found in PWS scene")
        return found

    def _choose_model(self, model_id: int | None = None) -> tuple[dict, int]:
        """Map a model list entry to a scene transform.

        PWS keeps model-list order and the osg_model_transform scene order in
        creation order. With one model selected, the selected model is used
        when model_id is omitted; with several selected models model_id is
        required.
        """
        models = sorted(self.model_list(), key=lambda m: int(m["id"]))
        transforms = self._model_transforms()
        if len(models) != len(transforms):
            raise BridgeError(
                "model/transform count mismatch: %d models, %d transforms" %
                (len(models), len(transforms)))
        if not models:
            raise BridgeError("no models on the plate")
        if model_id is None:
            if len(models) == 1:
                model_id = int(models[0]["id"])
            else:
                selected = [m for m in self.models_with_properties()
                            if m.get("selected")]
                if len(selected) != 1:
                    raise BridgeError(
                        "multiple models on the plate: select one model or pass model_id")
                model_id = int(selected[0]["id"])
        for index, model in enumerate(models):
            if int(model["id"]) == int(model_id):
                return model, transforms[index]
        raise BridgeError("model id %s not found" % model_id)

    def _module_export_table(self, module_name: str) -> tuple[int, dict[str, int]]:
        """Return (module base, {mangled export name: RVA}) for a loaded DLL."""
        mods = self.request("modules").get("modules", [])
        mod = next((m for m in mods
                    if str(m.get("name", "")).lower() == module_name.lower()), None)
        if not mod:
            raise BridgeError("%s is not loaded" % module_name)
        base = int(str(mod["base"]), 16)
        path = str(mod["path"])
        cache = getattr(self, "_module_export_cache", None)
        if cache is None:
            cache = {}
            self._module_export_cache = cache
        if path in cache:
            return base, cache[path]
        data = Path(path).read_bytes()
        pe = struct.unpack_from("<I", data, 0x3C)[0]
        nsec = struct.unpack_from("<H", data, pe + 6)[0]
        opt = pe + 24
        opt_size = struct.unpack_from("<H", data, pe + 20)[0]
        magic = struct.unpack_from("<H", data, opt)[0]
        sections: list[tuple[int, int, int, int]] = []
        so = opt + opt_size
        for index in range(nsec):
            entry = data[so + index * 40:so + index * 40 + 40]
            vs, va, rs, pr = struct.unpack_from("<IIII", entry, 8)
            sections.append((va, vs, pr, rs))

        def file_offset(rva: int) -> int | None:
            for va, vs, pr, rs in sections:
                if va <= rva < va + max(vs, rs):
                    return pr + rva - va
            return None

        dd = opt + (112 if magic == 0x20B else 96)
        export_rva = struct.unpack_from("<I", data, dd)[0]
        table: dict[str, int] = {}
        if export_rva:
            eo = file_offset(export_rva)
            if eo is None:
                raise BridgeError("bad export directory in %s" % module_name)
            nfunc, nname, af, an, ao = struct.unpack_from(
                "<IIIII", data, eo + 20)
            no = file_offset(an)
            fo = file_offset(af)
            oo = file_offset(ao)
            if no is None or fo is None or oo is None:
                raise BridgeError("bad export tables in %s" % module_name)
            for index in range(nname):
                nr = struct.unpack_from("<I", data, no + 4 * index)[0]
                o = file_offset(nr)
                if o is None:
                    continue
                end = data.find(b"\0", o)
                name = data[o:end].decode("ascii", "replace")
                ordinal = struct.unpack_from("<H", data, oo + 2 * index)[0]
                table[name] = struct.unpack_from(
                    "<I", data, fo + 4 * ordinal)[0]
        cache[path] = table
        return base, table

    def _osg_export_table(self) -> tuple[int, dict[str, int]]:
        return self._module_export_table("osg161-osg.dll")

    def _qt_undo_export_table(self) -> tuple[int, dict[str, int]]:
        return self._module_export_table("Qt6Gui.dll")

    def _undo_stack_position(self, stack_address: str) -> dict[str, int]:
        """Exact native QUndoStack::index()/count(), used for per-step change."""
        base, table = self._qt_undo_export_table()
        result: dict[str, int] = {}
        for key, symbol in (
                ("index", "?index@QUndoStack@@QEBAHXZ"),
                ("count", "?count@QUndoStack@@QEBAHXZ")):
            rva = table.get(symbol)
            if rva is None:
                raise BridgeError("QUndoStack::%s export is unavailable" % key)
            reply = self.request("callptr 0x%x 0x%x" %
                                 (base + rva, int(stack_address, 16)))
            result[key] = int(str(reply.get("ptr", "0x0")), 16)
        return result

    def _osg_call(self, name_or_prefix: str, obj: int) -> int:
        base, table = self._osg_export_table()
        if name_or_prefix in table:
            name = name_or_prefix
        else:
            name = next((n for n in table if n.startswith(name_or_prefix)), "")
        if not name:
            raise BridgeError("OSG export not found: %s" % name_or_prefix)
        result = self.request("callptr 0x%x 0x%x" %
                              (base + table[name], int(obj)))
        if not result.get("ok"):
            raise BridgeError("OSG call failed: %s" % name_or_prefix)
        return int(result.get("ptr", "0x0"), 16)

    @staticmethod
    def _transform_point(matrix: tuple[float, ...], point: tuple[float, float, float]):
        x, y, z = point
        return (
            x * matrix[0] + y * matrix[4] + z * matrix[8] + matrix[12],
            x * matrix[1] + y * matrix[5] + z * matrix[9] + matrix[13],
            x * matrix[2] + y * matrix[6] + z * matrix[10] + matrix[14],
        )

    def _model_geometry_data(self, transform: int, modules: list[dict]) -> dict[str, Any]:
        import numpy as np
        queue = [transform]
        seen: set[int] = set()
        geometry_nodes: list[int] = []
        while queue:
            node = queue.pop(0)
            if node in seen:
                continue
            seen.add(node)
            if len(seen) > 4096:
                break
            cls = self._rtti_class_name(self._read_u64(node), modules)
            if "osg_geometry" in cls:
                geometry_nodes.append(node)
                continue
            if not any(token in cls.lower() for token in (
                    "group", "geode", "transform", "switch")):
                continue
            try:
                count = int(self.request("osgnum 0x%x" % node).get("children", 0))
            except BridgeError:
                continue
            for index in range(min(max(count, 0), 64)):
                try:
                    child = self.request(
                        "osgchild 0x%x %d" % (node, index)).get("address")
                except BridgeError:
                    break
                if child and child != "0x0":
                    queue.append(int(child, 16))
        if not geometry_nodes:
            raise BridgeError("no osg_geometry found under model transform")
        matrix = struct.unpack("<16d", self._read_mem(transform + 0xF0, 128))
        vertex_arrays: list[np.ndarray] = []
        triangle_arrays: list[np.ndarray] = []
        parts: list[dict[str, Any]] = []
        warnings: list[str] = []
        m0, m4, m8, m12 = matrix[0], matrix[4], matrix[8], matrix[12]
        m1, m5, m9, m13 = matrix[1], matrix[5], matrix[9], matrix[13]
        m2, m6, m10, m14 = matrix[2], matrix[6], matrix[10], matrix[14]
        vertex_base = 0
        for geom in geometry_nodes:
            varray = self._osg_call(
                "?getVertexArray@Geometry@osg@@QEAAPEAVArray", geom)
            if not varray:
                warnings.append("geometry 0x%x has no vertex array" % geom)
                continue
            vcls = self._rtti_class_name(self._read_u64(varray), modules)
            if "Vec3f" not in vcls:
                raise BridgeError("unsupported vertex array type: %s" % vcls)
            amem = self._read_mem(varray, 0xB0)
            vstart, vend = struct.unpack_from("<QQ", amem, 0x88)
            if not vstart or vend < vstart or (vend - vstart) % 12:
                raise BridgeError("unexpected Vec3f array layout")
            nverts = (vend - vstart) // 12
            if nverts > 5_000_000:
                raise BridgeError("vertex array too large: %d" % nverts)
            raw = self._read_mem(vstart, nverts * 12)
            local = np.frombuffer(raw, dtype="<f4").reshape((-1, 3)).astype(np.float64)
            part_vertices = np.round(np.column_stack((
                local[:, 0] * m0 + local[:, 1] * m4 + local[:, 2] * m8 + m12,
                local[:, 0] * m1 + local[:, 1] * m5 + local[:, 2] * m9 + m13,
                local[:, 0] * m2 + local[:, 1] * m6 + local[:, 2] * m10 + m14,
            )), 6)
            part_triangles = np.empty((0, 3), dtype=np.int64)
            list_ptr = self._osg_call(
                "?getPrimitiveSetList@Geometry@osg@@QEAA", geom)
            if not list_ptr:
                warnings.append("geometry 0x%x has no primitive list" % geom)
            else:
                first, last, _cap = struct.unpack(
                    "<QQQ", self._read_mem(list_ptr, 24))
                if last < first or (last - first) % 8:
                    raise BridgeError("unexpected primitive-list layout")
                nprim = (last - first) // 8
                if nprim > 2048:
                    raise BridgeError("too many primitive sets: %d" % nprim)
                for index in range(nprim):
                    ps = struct.unpack(
                        "<Q", self._read_mem(first + index * 8, 8))[0]
                    pcls = self._rtti_class_name(self._read_u64(ps), modules)
                    suffix = next(
                        (s for s in ("UInt", "UShort", "UByte")
                         if "DrawElements" + s in pcls), None)
                    if suffix is None:
                        warnings.append("unsupported primitive: %s" % pcls)
                        continue
                    mode = self._osg_call(
                        "?getMode@PrimitiveSet@osg@@", ps) & 0xFFFFFFFF
                    ninds = self._osg_call(
                        "?getNumIndices@DrawElements%s@osg@@" % suffix,
                        ps) & 0xFFFFFFFF
                    if ninds > 50_000_000:
                        raise BridgeError("index array too large: %d" % ninds)
                    dptr = self._osg_call(
                        "?getDataPointer@DrawElements%s@osg@@" % suffix, ps)
                    if not dptr:
                        warnings.append("empty indices in %s" % pcls)
                        continue
                    size = {"UInt": 4, "UShort": 2, "UByte": 1}[suffix]
                    dtype = {"UInt": "<u4", "UShort": "<u2", "UByte": "u1"}[suffix]
                    raw_idx = self._read_mem(dptr, ninds * size)
                    inds = np.frombuffer(raw_idx, dtype=dtype).astype(np.int64)
                    if ninds and int(inds.max()) >= nverts:
                        raise BridgeError("index out of range")
                    if mode == 4:  # GL_TRIANGLES
                        usable = (ninds // 3) * 3
                        part_triangles = inds[:usable].reshape((-1, 3))
                    elif mode == 5:  # GL_TRIANGLE_STRIP
                        if ninds >= 3:
                            a, b, c = inds[:-2], inds[1:-1], inds[2:]
                            even = (np.arange(ninds - 2) % 2) == 0
                            part_triangles = np.where(
                                even[:, None],
                                np.column_stack((a, b, c)),
                                np.column_stack((a, c, b)))
                    elif mode == 6:  # GL_TRIANGLE_FAN
                        if ninds >= 3:
                            part_triangles = np.column_stack((
                                np.full(ninds - 2, inds[0], dtype=np.int64),
                                inds[1:-1], inds[2:]))
                    else:
                        warnings.append("ignored primitive mode %d" % mode)
            base_index = vertex_base
            vertex_arrays.append(part_vertices)
            if len(part_triangles):
                triangle_arrays.append(part_triangles + base_index)
            vertex_base += nverts
            parts.append({
                "geometry": "0x%x" % geom,
                "class": self._rtti_class_name(self._read_u64(geom), modules),
                "vertex_start": base_index,
                "vertex_count": nverts,
                "triangle_count": len(part_triangles),
            })
        vertices = (np.vstack(vertex_arrays) if vertex_arrays
                    else np.empty((0, 3), dtype=np.float64))
        triangles = (np.vstack(triangle_arrays) if triangle_arrays
                     else np.empty((0, 3), dtype=np.int64))
        if not len(vertices) or not len(triangles):
            raise BridgeError("model has no triangle geometry")
        lo = vertices.min(axis=0)
        hi = vertices.max(axis=0)
        return {
            "model_transform": "0x%x" % transform,
            "matrix": [round(v, 9) for v in matrix],
            "vertex_count": len(vertices),
            "triangle_count": len(triangles),
            "bounds": {"min": [float(v) for v in lo],
                       "max": [float(v) for v in hi]},
            "parts": parts,
            "vertices": vertices,
            "triangles": triangles,
            "warnings": warnings,
        }

    @_serialized
    def geometry(self, model_id: int | None = None,
                 include_mesh: bool = True,
                 include_normals: bool = False) -> dict[str, Any]:
        model, transform = self._choose_model(model_id)
        modules = self.request("modules").get("modules", [])
        data = self._model_geometry_data(transform, modules)
        result: dict[str, Any] = {
            "model_id": int(model["id"]),
            "model_name": model["name"],
            "model_transform": data["model_transform"],
            "vertex_count": data["vertex_count"],
            "triangle_count": data["triangle_count"],
            "bounds": data["bounds"],
            "units": "mm",
            "parts": data["parts"],
            "warnings": data["warnings"],
        }
        if include_mesh:
            result["vertices"] = data["vertices"].tolist()
            result["triangles"] = data["triangles"].tolist()
            if include_normals:
                verts = data["vertices"]
                normals = []
                for a, b, c in data["triangles"]:
                    ax, ay, az = verts[a]
                    bx, by, bz = verts[b]
                    cx, cy, cz = verts[c]
                    ux, uy, uz = bx - ax, by - ay, bz - az
                    vx, vy, vz = cx - ax, cy - ay, cz - az
                    nx = uy * vz - uz * vy
                    ny = uz * vx - ux * vz
                    nz = ux * vy - uy * vx
                    length = (nx * nx + ny * ny + nz * nz) ** 0.5
                    if length > 1e-12:
                        normals.append([round(nx / length, 6),
                                        round(ny / length, 6),
                                        round(nz / length, 6)])
                    else:
                        normals.append([0.0, 0.0, 0.0])
                result["face_normals"] = normals
        return result

    @staticmethod
    def _closest_point_on_triangle(p, a, b, c):
        ab = (b[0] - a[0], b[1] - a[1], b[2] - a[2])
        ac = (c[0] - a[0], c[1] - a[1], c[2] - a[2])
        ap = (p[0] - a[0], p[1] - a[1], p[2] - a[2])

        def dot(u, v):
            return u[0] * v[0] + u[1] * v[1] + u[2] * v[2]

        d1, d2 = dot(ab, ap), dot(ac, ap)
        if d1 <= 0.0 and d2 <= 0.0:
            return a
        bp = (p[0] - b[0], p[1] - b[1], p[2] - b[2])
        d3, d4 = dot(ab, bp), dot(ac, bp)
        if d3 >= 0.0 and d4 <= d3:
            return b
        vc = d1 * d4 - d3 * d2
        if vc <= 0.0 and d1 >= 0.0 and d3 <= 0.0:
            denom = d1 - d3
            # Degenerate ab edge: p is at a for the boundary case d1=d3=0.
            if denom <= 1e-30:
                return a
            v = d1 / denom
            return (a[0] + v * ab[0], a[1] + v * ab[1], a[2] + v * ab[2])
        cp = (p[0] - c[0], p[1] - c[1], p[2] - c[2])
        d5, d6 = dot(ab, cp), dot(ac, cp)
        if d6 >= 0.0 and d5 <= d6:
            return c
        vb = d5 * d2 - d1 * d6
        if vb <= 0.0 and d2 >= 0.0 and d6 <= 0.0:
            denom = d2 - d6
            # Degenerate ac edge.
            if denom <= 1e-30:
                return a
            w = d2 / denom
            return (a[0] + w * ac[0], a[1] + w * ac[1], a[2] + w * ac[2])
        va = d3 * d6 - d5 * d4
        if va <= 0.0 and (d4 - d3) >= 0.0 and (d5 - d6) >= 0.0:
            denom = (d4 - d3) + (d5 - d6)
            # Degenerate bc edge.
            if denom <= 1e-30:
                return b
            w = (d4 - d3) / denom
            return (b[0] + w * (c[0] - b[0]),
                    b[1] + w * (c[1] - b[1]),
                    b[2] + w * (c[2] - b[2]))
        area_denom = va + vb + vc
        if abs(area_denom) <= 1e-30:
            # Zero-area triangle: the closest point is one of its vertices.
            return a
        denom = 1.0 / area_denom
        v = vb * denom
        w = vc * denom
        return (a[0] + ab[0] * v + ac[0] * w,
                a[1] + ab[1] * v + ac[1] * w,
                a[2] + ab[2] * v + ac[2] * w)

    @_serialized
    def export_stl(self, path: str, model_id: int | None = None) -> dict[str, Any]:
        """Write the current live model geometry to a binary STL file."""
        model, transform = self._choose_model(model_id)
        modules = self.request("modules").get("modules", [])
        data = self._model_geometry_data(transform, modules)
        import trimesh
        out = os.path.abspath(path)
        parent = os.path.dirname(out)
        if parent:
            os.makedirs(parent, exist_ok=True)
        mesh = trimesh.Trimesh(vertices=data["vertices"],
                               faces=data["triangles"], process=False)
        mesh.export(out)
        return {"path": out, "model_id": int(model["id"]),
                "model_name": model["name"],
                "vertex_count": int(data["vertex_count"]),
                "triangle_count": int(data["triangle_count"]),
                "bytes": os.path.getsize(out)}

    def _validate_surface_point(self, point: list[float], normal: list[float],
                                model_id: int | None,
                                max_distance_mm: float = 0.75,
                                min_thickness_mm: float | None = None) -> dict[str, Any]:
        """Validate that a Punch point lies on the selected model's surface."""
        model, transform = self._choose_model(model_id)
        modules = self.request("modules").get("modules", [])
        data = self._model_geometry_data(transform, modules)
        import numpy as np
        verts = np.asarray(data["vertices"], dtype=np.float64)
        tris_raw = np.asarray(data["triangles"], dtype=np.int64)
        bounds = data["bounds"]
        margin = max_distance_mm
        lo, hi = bounds["min"], bounds["max"]
        if (point[0] < lo[0] - margin or point[0] > hi[0] + margin or
                point[1] < lo[1] - margin or point[1] > hi[1] + margin or
                point[2] < lo[2] - margin or point[2] > hi[2] + margin):
            raise BridgeError(
                "Punch point %s is outside model %s bounds %s..%s" %
                (point, model["name"], lo, hi))
        # Hollow/Punch output can contain zero-area triangles.  Drop them once
        # (vectorised) so the edge barycentric formulas cannot divide by zero.
        a0 = verts[tris_raw[:, 0]]
        ab0 = verts[tris_raw[:, 1]] - a0
        ac0 = verts[tris_raw[:, 2]] - a0
        cr0 = np.cross(ab0, ac0)
        valid = np.einsum("ij,ij->i", cr0, cr0) > 1e-24
        valid_indices = np.flatnonzero(valid)
        tris = tris_raw[valid]
        p = np.asarray(point, dtype=np.float64)
        best_sq = float("inf")
        best_pos = -1
        with np.errstate(divide="ignore", invalid="ignore", over="ignore"):
            for start in range(0, len(tris), 20000):
                tt = tris[start:start + 20000]
                a = verts[tt[:, 0]]
                b = verts[tt[:, 1]]
                c = verts[tt[:, 2]]
                ab = b - a
                ac = c - a
                ap = p - a
                d1 = np.einsum("ij,ij->i", ab, ap)
                d2 = np.einsum("ij,ij->i", ac, ap)
                bp = p - b
                d3 = np.einsum("ij,ij->i", ab, bp)
                d4 = np.einsum("ij,ij->i", ac, bp)
                cp = p - c
                d5 = np.einsum("ij,ij->i", ab, cp)
                d6 = np.einsum("ij,ij->i", ac, cp)
                vc = d1 * d4 - d3 * d2
                vb = d5 * d2 - d1 * d6
                va = d3 * d6 - d5 * d4
                denom_area = va + vb + vc
                inv = np.where(np.abs(denom_area) > 1e-30,
                               1.0 / denom_area, 0.0)
                q = a + ab * (vb * inv)[:, None] + ac * (vc * inv)[:, None]
                mask = (d1 <= 0.0) & (d2 <= 0.0)
                q[mask] = a[mask]
                mask = (d3 >= 0.0) & (d4 <= d3)
                q[mask] = b[mask]
                mask = (d6 >= 0.0) & (d5 <= d6)
                q[mask] = c[mask]
                mask = (vc <= 0.0) & (d1 >= 0.0) & (d3 <= 0.0)
                den = d1 - d3
                vv = np.where(den > 1e-30, d1 / np.where(den != 0.0, den, 1.0), 0.0)
                q[mask] = a[mask] + ab[mask] * vv[mask, None]
                mask = (vb <= 0.0) & (d2 >= 0.0) & (d6 <= 0.0)
                den = d2 - d6
                ww = np.where(den > 1e-30, d2 / np.where(den != 0.0, den, 1.0), 0.0)
                q[mask] = a[mask] + ac[mask] * ww[mask, None]
                mask = (va <= 0.0) & ((d4 - d3) >= 0.0) & ((d5 - d6) >= 0.0)
                den = (d4 - d3) + (d5 - d6)
                ww2 = np.where(den > 1e-30, (d4 - d3) / np.where(den != 0.0, den, 1.0), 0.0)
                q[mask] = b[mask] + (c[mask] - b[mask]) * ww2[mask, None]
                dist_sq = np.einsum("ij,ij->i", p - q, p - q)
                pos = int(np.argmin(dist_sq))
                if float(dist_sq[pos]) < best_sq:
                    best_sq = float(dist_sq[pos])
                    best_pos = start + pos
        best_tri = int(valid_indices[best_pos]) if best_pos >= 0 else -1
        distance = best_sq ** 0.5
        if distance > max_distance_mm:
            raise BridgeError(
                "Punch point is %.3f mm from model surface (max %.2f mm); "
                "choose a point from pw_geometry" %
                (distance, max_distance_mm))
        result = {
            "model_id": int(model["id"]),
            "model_name": model["name"],
            "model_transform": "0x%x" % transform,
            "surface_distance_mm": round(distance, 6),
            "nearest_triangle": best_tri,
            "model_vertex_count": int(data["vertex_count"]),
            "model_triangle_count": int(data["triangle_count"]),
        }
        if 0 <= best_tri < len(tris_raw):
            ia, ib, ic = tris_raw[best_tri]
            ax, ay, az = verts[ia]
            bx, by, bz = verts[ib]
            cx, cy, cz = verts[ic]
            ux, uy, uz = bx - ax, by - ay, bz - az
            vx, vy, vz = cx - ax, cy - ay, cz - az
            nx, ny, nz = uy * vz - uz * vy, uz * vx - ux * vz, ux * vy - uy * vx
            length = (nx * nx + ny * ny + nz * nz) ** 0.5
            if length > 1e-12:
                result["nearest_face_normal"] = [
                    round(float(nx / length), 6), round(float(ny / length), 6),
                    round(float(nz / length), 6)]
                dot = (nx * normal[0] + ny * normal[1] + nz * normal[2]) / length
                result["normal_dot_face"] = round(float(dot), 6)
                if dot < 0.2:
                    raise BridgeError(
                        "Punch normal is not aligned with the nearest surface "
                        "face (dot=%.3f); choose an outward surface normal" % dot)
        # PWS 4.3.0 can leave GizmoController in a bad state (and can crash
        # shortly afterwards) when preview is asked to punch deeper than the
        # local wall. Check the first surface behind the point along -normal
        # before touching the native preview.
        if min_thickness_mm is not None:
            n_arr = np.asarray(normal, dtype=np.float64)
            origin = p - 0.01 * n_arr
            direction = -n_arr
            nearest = None
            with np.errstate(divide="ignore", invalid="ignore"):
                for start in range(0, len(tris), 50000):
                    tt = tris[start:start + 50000]
                    a = verts[tt[:, 0]]
                    b = verts[tt[:, 1]]
                    c = verts[tt[:, 2]]
                    e1 = b - a
                    e2 = c - a
                    pvec = np.cross(direction, e2)
                    det = np.einsum("ij,ij->i", e1, pvec)
                    ok = np.abs(det) > 1e-12
                    inv = np.where(ok, 1.0 / det, 0.0)
                    tvec = origin - a
                    u = np.einsum("ij,ij->i", tvec, pvec) * inv
                    qvec = np.cross(tvec, e1)
                    v = np.einsum("j,ij->i", direction, qvec) * inv
                    tpar = np.einsum("ij,ij->i", e2, qvec) * inv
                    hit = (ok & (u >= -1e-6) & (u <= 1.0 + 1e-6) &
                           (v >= -1e-6) & (u + v <= 1.0 + 1e-6) &
                           (tpar > 1e-3))
                    if hit.any():
                        val = float(tpar[hit].min())
                        nearest = val if nearest is None else min(nearest, val)
            if nearest is None:
                raise BridgeError(
                    "could not find an interior surface along -normal; "
                    "local wall thickness is unverified (refusing Punch)")
            result["local_thickness_mm"] = round(nearest, 4)
            if nearest < float(min_thickness_mm) + 0.05:
                raise BridgeError(
                    "ray thickness %.3f mm has insufficient margin for groove "
                    "depth L2=%.3f mm (need >= L2+0.05); choose another point "
                    "or reduce L2" % (nearest, float(min_thickness_mm)))
        return result

    def _progress_state(self, node: dict[str, Any] | None = None) -> dict[str, Any]:
        if node is None:
            node = self.find_node("GlobalProgressBar")
        if not node:
            return {"present": False, "visible": False}
        visible = False
        read_error = None
        try:
            visible = bool(self.request(
                "qvisible %s item" % node["address"]).get("visible", False))
        except BridgeError as exc:
            read_error = str(exc)
        props = {}
        for key in ("processMsg", "_status", "maxProgressValue",
                    "clickCancel", "visible", "opacity"):
            try:
                props[key] = self.property(node["address"], key).get("value")
            except BridgeError:
                pass
        return {"present": True, "visible": visible, "read_error": read_error, **props}

    def _failed_hole_dialog_state(self) -> dict[str, Any]:
        node = self.find_node("FailedToAddHoleDialog")
        if not node:
            return {"present": False, "visible": False, "title": "",
                    "description": "", "address": None}
        visible = False
        try:
            visible = bool(self.request(
                "qvisible %s item" % node["address"]).get("visible", False))
        except BridgeError:
            pass
        title = description = ""
        try:
            title = self.property(node["address"], "title").get("value", "")
            description = self.property(
                node["address"], "description").get("value", "")
        except BridgeError:
            pass
        return {"present": True, "visible": visible, "title": title,
                "description": description, "address": node["address"]}

    def _dismiss_failed_hole_dialog(self) -> bool:
        state = self._failed_hole_dialog_state()
        if state.get("present") and state.get("visible"):
            try:
                self.call_address(state["address"], "close")
                return True
            except BridgeError:
                pass
        return False

    def _find_visible_pws_window(self) -> int | None:
        """Find the visible top-level Qt window owned by this PWS process."""
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
        user32.GetWindowThreadProcessId.restype = wt.DWORD
        user32.IsWindowVisible.argtypes = [wt.HWND]
        user32.IsWindowVisible.restype = wt.BOOL
        user32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
        user32.GetClassNameW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
        found: list[tuple[int, int]] = []
        enum_proc = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

        def callback(hwnd, _lparam):
            pid = wt.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value == self.pid and user32.IsWindowVisible(hwnd):
                title = ctypes.create_unicode_buffer(256)
                cls = ctypes.create_unicode_buffer(256)
                user32.GetWindowTextW(hwnd, title, 256)
                user32.GetClassNameW(hwnd, cls, 256)
                if "AnycubicPhotonWorkshop" in title.value:
                    found.append((0, int(hwnd)))
                elif cls.value.startswith("Qt"):
                    found.append((1, int(hwnd)))
            return True

        user32.EnumWindows(enum_proc(callback), 0)
        found.sort(key=lambda item: item[0])
        return found[0][1] if found else None

    def _prepare_punch_render_pump(self) -> dict[str, int]:
        """Resolve the QuickFramebufferObject used by the Punch worker.

        The Punch worker runs on an OSG helper thread and waits for its model
        traversal to be executed as a render job on the QQuick framebuffer.
        If no frame is requested, the wait can sit for 30 seconds and then the
        worker calls AcPerforate with an empty mesh.  Pumping QQuickItem::update
        on that object (plus processEvents on the GUI thread) lets the queued
        traversal complete normally without touching the mouse or activating
        the window.
        """
        module_reply = self.request("modules")
        modules = module_reply.get("modules", []) if isinstance(module_reply, dict) else []
        bases: dict[str, int] = {}
        for module in modules:
            name = str(module.get("name", "")).lower()
            base_text = str(module.get("base", ""))
            if name and base_text.startswith("0x"):
                bases[name] = int(base_text, 16)
        qtcore = bases.get("qt6core.dll")
        qtquick = bases.get("qt6quick.dll")
        if not qtcore or not qtquick:
            raise BridgeError("Qt6Core/Qt6Quick module bases are unavailable "
                              "for the Punch render pump")
        # PWS 4.3.0 / Qt 6.10.2: QCoreApplication::processEvents(QFlags)
        # and QQuickItem::update().  AppGlobal is returned by mainwindow+0x45cb10
        # and owns the PhotonFrameBufferObject at +0x28.
        app_reply = self.request(
            "callptr 0x%x 0x0" % (self._mainwindow_base() + 0x45cb10))
        try:
            app = int(str(app_reply.get("ptr", "0x0")), 16)
        except ValueError:
            app = 0
        fbo = self._read_u64(app + 0x28) if app else 0
        if not fbo:
            raise BridgeError("PhotonFrameBufferObject is unavailable "
                              "(Punch render pump cannot be prepared)")
        # Read-only lookup: never show, resize, raise, or activate the window.
        # Only the in-process Qt render pump is used.
        hwnd = self._find_visible_pws_window()
        if not hwnd:
            raise BridgeError("visible PWS window is unavailable "
                              "(native Punch render pump needs an exposed viewport)")
        return {
            "process_events": qtcore + 0xaa410,
            "item_update": qtquick + 0x6a800,
            "fbo": fbo,
            "hwnd": hwnd,
        }

    def _pump_punch_render(self, pump: dict[str, int]) -> None:
        self.request("callptr 0x%x 0x0" % pump["process_events"])
        self.request("callptr 0x%x 0x%x" %
                     (pump["item_update"], pump["fbo"]))

    @_serialized
    def punch(self, point_x: float, point_y: float, point_z: float,
              normal_x: float = 0.0, normal_y: float = 0.0,
              normal_z: float = 1.0, d1: float = 4.0,
              d2: float = 2.0, l1: float = 2.0, l2: float = 5.0,
              keep: bool = True, timeout_s: float = 20.0,
              model_id: int | None = None,
              use_appglobal: bool = False,
              use_release_slot: bool = False,
              use_window_click: bool = False,
              use_left_release_raw: bool = False,
              use_press_flag: bool = False,
              allow_deeper_than_wall: bool = False) -> dict[str, Any]:
        """Parametric Punch through the in-process PWS bridge.

        point_x/point_y/point_z is a point on the model surface in PWS world
        coordinates and normal_x/normal_y/normal_z its outward normal. The
        bridge finds the active osg_model_transform, fills the native hover
        fields, builds PerfParas with PWS's own preview function and invokes
        GizmoController::perforate(). No mouse or UI pick is used.
        """
        self.request("ping")
        t_start = time.perf_counter()
        point = [float(point_x), float(point_y), float(point_z)]
        normal = [float(normal_x), float(normal_y), float(normal_z)]
        normal_length = sum(v * v for v in normal) ** 0.5
        if normal_length < 1e-9:
            raise BridgeError("normal vector must be non-zero")
        normal = [v / normal_length for v in normal]

        busy: dict[str, Any] = {"present": False, "visible": False}
        wait_deadline = time.time() + max(1.0, float(timeout_s))
        while time.time() < wait_deadline:
            busy = self._progress_state()
            if not busy.get("visible"):
                break
            time.sleep(0.3)
        if busy.get("visible"):
            raise BridgeError(
                "another PWS operation is still running: %s" %
                busy.get("processMsg", ""))
        # A closed QML error popup keeps its last title/description text.
        # Close any popup that is actually visible before starting anew.
        self._dismiss_failed_hole_dialog()

        if model_id is not None:
            # Selecting first also lets PWS initialise the picker camera for a
            # freshly imported model before we resolve its osg transform.
            self.select(str(model_id))
            time.sleep(0.3)
        camera_deadline = time.time() + 10.0
        while True:
            try:
                model, model_transform = self._choose_model(model_id)
                break
            except BridgeError:
                if time.time() >= camera_deadline:
                    raise
                time.sleep(0.5)
        surface = self._validate_surface_point(
            point, normal, int(model["id"]),
            min_thickness_mm=(0.0 if allow_deeper_than_wall else float(l2)))
        t_validated = time.perf_counter()
        self.select(str(model["id"]))

        win = self.find_node("HollowPunchingWindow")
        if not win:
            self._switch_left_panel("hollow")
            time.sleep(0.6)
            win = self.find_node("HollowPunchingWindow")
        if not win:
            raise BridgeError("HollowPunchingWindow is not available")
        perf = self.find_node("Perforation::PerforationParas")
        if not perf:
            raise BridgeError("PerforationParas is not available")
        qml = self.property(win["address"], "qmlHollowPunch").get("value")
        if not isinstance(qml, str) or not qml.startswith("0x"):
            raise BridgeError("qmlHollowPunch pointer unavailable")

        # QML bindings only accept Punch parameter writes after the Punch
        # page/expand item is active.  If they are written while the panel is
        # still on Hollow, PWS keeps defaults (D2=0.5, L1=1, L2=1) and silently
        # produces a shallow pocket.  Select the page first, then write and
        # verify every value before asking PWS to build PerforationParas.
        self.set_property(qml, "currentPage", 1)
        self.call_address(win["address"], "updateType")
        time.sleep(0.35)
        expected_qml = {
            "outDiameter": float(d1),
            "insideDiameter": float(d2),
            "extenLengthL1": float(l1),
            "grooveDepthL2": float(l2),
            "keppHole": bool(keep),
        }

        def read_number(prop: str) -> float:
            raw = self.property(qml, prop).get("value")
            if raw is None:
                raise BridgeError("Punch parameter %s has no readable value" % prop)
            return float(str(raw).replace(",", ".").strip())

        for attempt in range(2):
            for prop, value in expected_qml.items():
                self.set_property(qml, prop, value)
                time.sleep(0.08)
            actual_qml = {
                "outDiameter": read_number("outDiameter"),
                "insideDiameter": read_number("insideDiameter"),
                "extenLengthL1": read_number("extenLengthL1"),
                "grooveDepthL2": read_number("grooveDepthL2"),
                "keppHole": bool(self.property(qml, "keppHole").get("value")),
            }
            if all(abs(actual_qml[k] - float(v)) <= 1e-4
                   if k != "keppHole" else actual_qml[k] == v
                   for k, v in expected_qml.items()):
                break
            if attempt == 0:
                self.set_property(qml, "currentPage", 1)
                self.call_address(win["address"], "updateType")
                time.sleep(0.35)
        else:
            raise BridgeError(
                "Punch QML parameters did not apply (requested %r, read back %r); "
                "refusing to start a shallow/unsafe Punch" %
                (expected_qml, actual_qml))
        paras_result = self.call_address(win["address"], "setParas")
        if not paras_result.get("ok"):
            raise BridgeError("HollowPunchingWindow.setParas failed: %r" % paras_result)
        time.sleep(0.15)
        expected_perf = {
            "r1": float(d2) / 2.0,
            "r2": float(d1) / 2.0,
            "e1": float(l2),
            "e2": float(l1),
            "keep": 1.0 if keep else 0.0,
        }
        actual_perf = {}
        for prop, want in expected_perf.items():
            raw = self.property(perf["address"], prop).get("value")
            try:
                actual_perf[prop] = float(str(raw).replace(",", ".").strip())
            except (TypeError, ValueError):
                raise BridgeError(
                    "PerforationParas.%s is unreadable after setParas: %r" %
                    (prop, raw))
        if any(abs(actual_perf[k] - v) > 1e-4 for k, v in expected_perf.items()):
            raise BridgeError(
                "PerforationParas parameters did not apply (requested %r, read back %r); "
                "refusing to start Punch" % (expected_perf, actual_perf))

        base = self._mainwindow_base()
        gz = self._read_u64(base + 0x3b61898)
        if not gz:
            raise BridgeError("GizmoController pointer is unavailable")
        preview = perfparas = hole_params = 0
        hole_point = hole_axis2 = None
        try:
            self.call_address(hex(gz), "enablePerforation")
            self.call_address(hex(gz), "storePerfoationParas", perf["address"])
            time.sleep(0.4)
            self._write_mem(gz + 0x138, struct.pack("<3f", *normal))
            self._write_mem(gz + 0x144, struct.pack("<3f", *point))
            self._write_mem(gz + 0x160, struct.pack("<Q", model_transform))
            self._write_mem(gz + 0x188, b"\x01\x01\x00")
            preview_fn = base + 0x4dbbb0
            try:
                self._read_mem(preview_fn, 1)
            except BridgeError as exc:
                raise BridgeError(
                    "Punch preview entry unreadable at 0x%x (mainwindow base 0x%x): %s" %
                    (preview_fn, base, exc))
            try:
                self.request("callptr 0x%x 0x%x" % (preview_fn, gz))
            except BridgeError as exc:
                raise BridgeError(
                    "Punch preview callthis failed (fn=0x%x, gz=0x%x): %s" %
                    (preview_fn, gz, exc))
            time.sleep(0.3)
            preview = self._read_u64(gz + 0x190)
            if not preview:
                raise BridgeError(
                    "PWS did not create the Punch preview/PerfParas; the point was "
                    "rejected before perforate (check local wall thickness and normal)")
            perfparas = self._read_u64(preview + 0x208)
            if perfparas:
                hole_params = self._read_u64(perfparas + 0x28)
                if hole_params:
                    hole_point = list(struct.unpack(
                        "<3f", self._read_mem(hole_params + 0x68, 12)))
                    hole_axis2 = list(struct.unpack(
                        "<3f", self._read_mem(hole_params + 0x74, 12)))
            before = self.model_list()
            before_ids = {m.get("id") for m in before}
            log = self._slice_log()
            offset = log.stat().st_size if log else 0
        except Exception as exc:
            disarm_error = None
            try:
                self._write_mem(gz + 0x188, b"\x00\x00\x00")
            except BridgeError as disarm_exc:
                disarm_error = str(disarm_exc)
            if disarm_error:
                raise BridgeError("%s; additionally failed to disarm Punch: %s" %
                                  (exc, disarm_error)) from exc
            raise
        # Resolve before perforate so a missing render target aborts safely
        # instead of starting a worker that would wait for 30 seconds and
        # then run on an empty mesh.
        pump = self._prepare_punch_render_pump()
        # Read-only diagnostic snapshot at the actual perforate() call site.
        # GizmoController::perforate() requires byte188!=0, byte189!=0,
        # byte18a==0, and preview pointer !=0; otherwise it returns false
        # without starting a worker.
        gate_bytes = self._read_mem(gz + 0x188, 4)
        gate_before = {
            "byte188": gate_bytes[0],
            "byte189": gate_bytes[1],
            "byte18a": gate_bytes[2],
            "byte18b": gate_bytes[3],
            "preview_ptr": "0x%x" % self._read_u64(gz + 0x190),
        }
        perforate_engine = "GizmoController.perforate"
        if use_left_release_raw:
            # GizmoController::onLeftBtnMouseRelease, raw entry RVA 0x4edd50.
            # The QML signal slot only prepares/forwards; this is the function
            # that handles the actual release/Punch transition.
            rr = self.request(
                "callptr 0x%x 0x%x" % (base + 0x4edd50, gz))
            perforate_result = {"callptr": rr}
            perforate_engine = "GizmoController.onLeftBtnMouseRelease(raw)"
        elif use_window_click:
            # Invoke the same public click handler the QML viewport uses,
            # with the already validated world-space point; no mouse input.
            clicked = self.call_address(
                hex(gz), "windowClicked", "1", repr(point_x), repr(point_y),
                repr(point_z), "0", "0")
            perforate_result = {"windowClicked": clicked}
            perforate_engine = "GizmoController.windowClicked"
        elif use_release_slot:
            # Mirror the GUI path: claim the left press and then release it;
            # the slot runs the prepared Punch state instead of calling the
            # private perforate() RVA directly.
            hover = self.call_address(hex(gz), "setHoverOnModel", "1")
            claim = self.call_address(hex(gz), "claimPerforationLeftPress")
            release = self.call_address(hex(gz), "releasePerforationLeftPress")
            perforate_result = {"hover": hover, "claim": claim, "release": release}
            perforate_engine = "GizmoController.releasePerforationLeftPress"
        elif use_appglobal:
            # Experimental safe path: use the public AppGlobal slot with the
            # prepared QML PerforationParas wrapper instead of the private
            # GizmoController::perforate RVA. Do not patch the native block
            # here; the previous experiment did so and crashed PWS.
            app = self.find_node("AppGlobal")
            if not app:
                raise BridgeError("AppGlobal is not available")
            got = self.call_address(perf["address"], "get")
            native_pa = got.get("ptr_result") or got.get("ptr")
            if not (isinstance(native_pa, str) and native_pa.startswith("0x")
                    and native_pa != "0x0"):
                raise BridgeError("PerforationParas.get() returned no native pointer")
            perforate_result = self.call_address(
                app["address"], "perforateModel", native_pa)
            perforate_engine = "AppGlobal.perforateModel"
        else:
            if use_press_flag:
                # The GUI mouse handler calls 0x4e70f0 immediately before
                # GizmoController::perforate; that helper sets [gz+0x18b]=1.
                self._write_mem(gz + 0x18b, b"\x01")
            try:
                Path("out/punch-native-state.json").write_text(json.dumps({
                    "gz": hex(gz), "model_transform": hex(model_transform),
                    "preview": hex(preview),
                    "memory_138_1a8": self._read_mem(gz + 0x138, 0x70).hex(),
                    "point": point, "normal": normal,
                    "parameters": {"d1": d1, "d2": d2, "l1": l1, "l2": l2,
                                   "keep": keep},
                }, indent=1), encoding="utf-8")
            except Exception:
                pass
            perforate_result = self.request(
                "callptr 0x%x 0x%x" % (base + 0x4ef340, gz))

        # GizmoController::perforate() returns bool.  The probe returns the
        # whole RAX as "ptr", so only the low byte is the boolean result; a
        # false return can still carry stale high bits (e.g. 0x7fff...5200).
        try:
            perforate_ptr = int(str(perforate_result.get("ptr", "0x0")), 16)
            ptr_ok = (perforate_ptr & 0xff) != 0
        except ValueError:
            perforate_ptr = 0
            ptr_ok = False
        native_ok = bool(perforate_result.get("ok") and
                         (perforate_result.get("result") or ptr_ok))

        lines: list[str] = []
        geom_changed = False
        # Wait up to the requested timeout, but poll sparingly so the native
        # perforation worker is not raced.  Do NOT call geometry() here: full
        # mesh extraction costs seconds and starves the render pump.  The PWS
        # callback log is the completion signal; geometry can be inspected
        # afterwards by the caller only when needed.
        time.sleep(0.05)
        deadline = time.time() + max(1.0, float(timeout_s))
        next_check = time.time() + 5.0
        while native_ok and time.time() < deadline:
            self._pump_punch_render(pump)
            tail = self._log_tail(log, offset) if log else ""
            lines = [line for line in tail.splitlines()
                     if "onModelPerforated" in line or
                     "onPerforationError" in line]
            if lines:
                break
            if time.time() >= next_check:
                if keep:
                    if len(self.model_list()) != len(before):
                        break
                next_check = time.time() + 1.0
            time.sleep(0.1)
        # Let both completion and error callbacks flush before judging.
        time.sleep(0.5)
        tail = self._log_tail(log, offset) if log else ""
        lines = [line for line in tail.splitlines()
                 if "onModelPerforated" in line or
                 "onPerforationError" in line]
        error = any("onPerforationError" in line for line in lines)
        completed = any("onModelPerforated" in line for line in lines)
        # onModelPerforated is emitted by PWS only after the native Punch has
        # replaced the model geometry.  Avoid a multi-second full-mesh readback
        # inside the latency-critical Punch call.
        if completed and not keep:
            geom_changed = True
        t_worker_done = time.perf_counter()

        dialog = self._failed_hole_dialog_state()
        dialog_visible = bool(dialog.get("visible"))
        dialog_title = dialog.get("title", "") if dialog_visible else ""
        dialog_desc = dialog.get("description", "") if dialog_visible else ""
        if dialog_visible:
            self._dismiss_failed_hole_dialog()
        after = self.model_list()
        new_models = [m for m in after if m.get("id") not in before_ids]

        try:
            progress = self._progress_state()
        except BridgeError:
            progress = {"present": False, "visible": False}

        positive = bool(new_models) if keep else (geom_changed or completed)
        success = (native_ok and not error and not dialog_title and
                   not dialog_desc and positive and
                   not progress.get("visible", False))
        return {
            "success": success,
            "completed": completed,
            "geometry_changed": geom_changed,
            "model_id": int(model["id"]),
            "model_name": model["name"],
            "surface": surface,
            "allow_deeper_than_wall": bool(allow_deeper_than_wall),
            "point": point,
            "normal": normal,
            "model_transform": "0x%x" % model_transform,
            "preview": "0x%x" % preview,
            "perfparas": "0x%x" % perfparas if perfparas else "0x0",
            "hole_params": "0x%x" % hole_params if hole_params else "0x0",
            "hole_point": hole_point,
            "hole_axis2": hole_axis2,
            "parameters": {"d1": d1, "d2": d2, "l1": l1, "l2": l2,
                           "keep": keep},
            "qml_parameters": actual_qml,
            "perforation_parameters": actual_perf,
            "perforate_result": perforate_result,
            "perforate_started": native_ok,
            "perforate_gate_before": gate_before,
            "perforate_engine": perforate_engine,
            "new_models": new_models,
            "models": after,
            "log": lines[-6:],
            "dialog": dialog_desc,
            "dialog_title": dialog_title,
            "dialog_visible": dialog_visible,
            "progress": progress,
            "timings": {
                "validate_s": round(t_validated - t_start, 3),
                "setup_and_perforate_s": round(t_worker_done - t_validated, 3),
                "post_s": round(time.perf_counter() - t_worker_done, 3),
                "total_s": round(time.perf_counter() - t_start, 3),
            },
            "backend": "native PWS point/normal + GizmoController::perforate (no mouse)",
            "render_pump_hwnd": "0x%x" % pump.get("hwnd", 0),
        }

    @_serialized
    def delete_model(self, target: str | int) -> dict[str, Any]:
        """Delete one model by id or exact name; all other models stay intact."""
        self.request("ping")
        # Leave the Punch tool (or another active tool) first: PWS's delete
        # command is ignored while GizmoController's tool mode is active.
        try:
            self._switch_left_panel("edit")
            time.sleep(0.3)
        except BridgeError:
            pass
        models = self.model_list()
        target_text = str(target)
        by_id = [m for m in models if str(m.get("id")) == target_text]
        if by_id:
            chosen = by_id[0]
        else:
            by_name = [m for m in models if m.get("name") == target_text]
            if len(by_name) != 1:
                raise BridgeError(
                    "model %r not found uniquely; pass its numeric id" % target)
            chosen = by_name[0]
        self.select(str(chosen["id"]))
        cm = self.find_node("command_manager")
        if not cm:
            raise BridgeError("command_manager is not available")
        self.call_address(cm["address"], "command_delete_selected_model")
        deadline = time.time() + 10.0
        after: list[dict] = []
        while time.time() < deadline:
            after = self.model_list()
            if not any(int(m.get("id", -1)) == int(chosen["id"]) for m in after):
                break
            time.sleep(0.3)
        success = not any(
            int(m.get("id", -1)) == int(chosen["id"]) for m in after)
        return {
            "success": success,
            "deleted": {"id": chosen["id"], "name": chosen["name"]},
            "models": after,
        }

    def _ensure_placing_panel(self, page: int | None = None) -> dict:
        """Open Placing directly and select the requested Placing subpage."""
        t = self.request("tree")["nodes"]
        pw = next((n for n in t if n["class"].startswith("PlaceWindow")), None)
        if not pw:
            self._switch_left_panel("placing", page)
            time.sleep(0.6)
            t = self.request("tree")["nodes"]
            pw = next((n for n in t if n["class"].startswith("PlaceWindow")), None)
        if not pw:
            raise BridgeError("Placing panel is not available")
        if page is not None:
            pm = self.property(pw["address"], "placeManager").get("value")
            if isinstance(pm, str) and pm.startswith("0x"):
                self.set_property(pm, "currentPage", int(page))
                # The QML subpage is created asynchronously after the first
                # panel open; setting currentPage before it exists is lost and
                # Layout All then runs with uninitialized parameters.
                time.sleep(0.8)
                self.set_property(pm, "currentPage", int(page))
                time.sleep(0.8)
        return pw

    @staticmethod
    def _qml_float(value: Any) -> float:
        return float(str(value).replace(",", "."))

    @_serialized
    def scale(self, factor_x: float = 1.0, factor_y: float = 1.0,
              factor_z: float = 1.0, model_id: int | None = None) -> dict[str, Any]:
        """Scale the selected model(s) by per-axis multipliers."""
        self.request("ping")
        fx, fy, fz = float(factor_x), float(factor_y), float(factor_z)
        if fx <= 0 or fy <= 0 or fz <= 0:
            raise BridgeError("scale factors must be positive; use mirror for reflection")
        if model_id is not None:
            self.select(str(model_id))
        props = self.models_with_properties()
        selected = [m for m in props if m.get("selected")]
        if not selected:
            raise BridgeError("no selected model to scale")
        pw = self._ensure_placing_panel(3)
        pm = self.property(pw["address"], "placeManager").get("value")
        self.set_property(pm, "currentPage", 3)
        time.sleep(0.3)
        t = self.request("tree")["nodes"]
        sw = next((n for n in t if n["class"].startswith("ScaleModelWindow")), None)
        if not sw:
            raise BridgeError("ScaleModelWindow is not available")
        qs = self.property(sw["address"], "qmlScale").get("value")
        if not qs or qs == "0x0":
            raise BridgeError("QmlScale object is not available")
        before = [self._qml_float(self.property(qs, a).get("value"))
                  for a in ("x", "y", "z")]
        if any(v <= 0 for v in before):
            raise BridgeError("selected model has invalid dimensions")
        self.set_property(qs, "uniformScale", False)
        targets = [before[0] * fx, before[1] * fy, before[2] * fz]
        for method, value in zip(("scaleX", "scaleY", "scaleZ"), targets):
            self.call_address(qs, method, "%.6f" % value)
            time.sleep(0.25)
        time.sleep(0.4)
        after = [self._qml_float(self.property(qs, a).get("value"))
                 for a in ("x", "y", "z")]
        success = all(abs(a - b) <= max(0.01, abs(b) * 1e-4)
                      for a, b in zip(after, targets))
        return {
            "success": success,
            "factors": [fx, fy, fz],
            "before": before,
            "after": after,
            "model_ids": [int(m["id"]) for m in selected],
        }

    @_serialized
    def mirror(self, axis: str, enabled: bool = True) -> dict[str, Any]:
        """Toggle mirror on x/y/z using PWS's own QmlMirror action."""
        self.request("ping")
        axis = axis.lower()
        if axis not in ("x", "y", "z"):
            raise BridgeError("axis must be x, y or z")
        props = self.models_with_properties()
        selected = [m for m in props if m.get("selected")]
        if not selected:
            raise BridgeError("no selected model to mirror")
        page = self.find_node("RightClickMenuPage")
        if not page:
            raise BridgeError("RightClickMenuPage is not available")
        mgr = self.property(page["address"], "menuMgr").get("value")
        if not mgr or mgr == "0x0":
            raise BridgeError("RightClickMenu manager is not available")
        self.call_address(mgr, "setPickType", 1)
        time.sleep(0.2)
        self.set_property(mgr, "visible", True)
        self.set_property(
            page["address"], "source",
            "qrc:/qml/RenderComponent/RightClickMenuSubMirror.qml")
        deadline = time.time() + 5.0
        sub = None
        qm = ""
        while time.time() < deadline:
            sub = self.find_node("RightClickMenuSubMirror")
            if sub:
                qm = self.property(sub["address"], "qmlMirror").get("value", "")
                if qm and qm != "0x0":
                    break
            time.sleep(0.2)
        if not sub or not qm or qm == "0x0":
            self.set_property(mgr, "visible", False)
            raise BridgeError("QmlMirror is not available")
        prop = axis + "Checked"
        before = bool(self.property(qm, prop).get("value"))
        if before != bool(enabled):
            self.call_address(qm, axis + "Mirror")
            time.sleep(0.8)
        after = bool(self.property(qm, prop).get("value"))
        self.set_property(mgr, "visible", False)
        return {
            "success": after == bool(enabled),
            "axis": axis,
            "enabled": bool(enabled),
            "checked_before": before,
            "checked_after": after,
            "qml_mirror": qm,
            "model_ids": [int(m["id"]) for m in selected],
        }

    @staticmethod
    def _history_bool(value: Any) -> bool:
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return bool(value)
        return str(value).strip().lower() in ("1", "true", "yes", "on")

    def _history_state(self) -> dict[str, Any]:
        """Read PWS's native command_manager / QUndoStack state."""
        nodes = self.request("tree").get("nodes", [])
        app = next((n for n in nodes
                    if n.get("class", "").startswith("AppGlobal")), None)
        manager = next((n for n in nodes
                        if n.get("class", "").startswith("command_manager")), None)
        stacks: list[dict[str, Any]] = []
        for node in nodes:
            if not node.get("class", "").startswith("QUndoStack"):
                continue
            address = node["address"]
            def read(name: str) -> Any:
                try:
                    return self.property(address, name).get("value")
                except BridgeError:
                    return None
            limit = read("undoLimit")
            try:
                limit = int(limit) if limit is not None else None
            except (TypeError, ValueError):
                limit = None
            try:
                position = self._undo_stack_position(address)
            except BridgeError:
                position = {"index": None, "count": None}
            stacks.append({
                "address": address,
                "active": self._history_bool(read("active")),
                "can_undo": self._history_bool(read("canUndo")),
                "can_redo": self._history_bool(read("canRedo")),
                "undo_text": str(read("undoText") or ""),
                "redo_text": str(read("redoText") or ""),
                "undo_limit": limit,
                "index": position.get("index"),
                "count": position.get("count"),
            })
        active = next((s for s in stacks if s["active"]), None)
        if active is None and stacks:
            active = stacks[0]
        cm_can_undo = cm_can_redo = False
        if manager:
            try:
                cm_can_undo = self._history_bool(
                    self.property(manager["address"], "bCanUndo").get("value"))
                cm_can_redo = self._history_bool(
                    self.property(manager["address"], "bCanRedo").get("value"))
            except BridgeError:
                pass
        can_undo = active["can_undo"] if active else cm_can_undo
        can_redo = active["can_redo"] if active else cm_can_redo
        return {
            "can_undo": bool(can_undo),
            "can_redo": bool(can_redo),
            "undo_text": active["undo_text"] if active else "",
            "redo_text": active["redo_text"] if active else "",
            "undo_limit": active["undo_limit"] if active else None,
            "index": active["index"] if active else None,
            "count": active["count"] if active else None,
            "active_stack": active["address"] if active else None,
            "command_manager": manager["address"] if manager else None,
            "app_global": app["address"] if app else None,
            "stacks": stacks,
        }

    @staticmethod
    def _history_summary(state: dict[str, Any]) -> dict[str, Any]:
        return {key: state.get(key) for key in (
            "can_undo", "can_redo", "undo_text", "redo_text",
            "undo_limit", "index", "count", "active_stack")}

    @_serialized
    def history(self) -> dict[str, Any]:
        """Read the native PWS undo/redo stacks without changing anything."""
        return self._history_state()

    def _history_step(self, action: str, steps: int, timeout_s: float) -> dict[str, Any]:
        import time as _time
        import math as _math
        if action not in ("undo", "redo"):
            raise BridgeError("history action must be undo or redo")
        try:
            if isinstance(steps, bool):
                raise ValueError
            steps_float = float(steps)
            if not steps_float.is_integer():
                raise ValueError
            steps = int(steps_float)
        except (TypeError, ValueError):
            raise BridgeError("steps must be a positive integer")
        try:
            timeout = float(timeout_s)
        except (TypeError, ValueError):
            raise BridgeError("timeout_s must be a positive number")
        if not _math.isfinite(timeout) or timeout <= 0:
            raise BridgeError("timeout_s must be a positive number")

        before = self._history_state()
        before_summary = self._history_summary(before)

        def early(error: str) -> dict[str, Any]:
            return {
                "success": False,
                "action": action,
                "error": error,
                "requested_steps": steps,
                "performed_steps": 0,
                "exhausted": False,
                "state_changed": False,
                "all_steps_changed": False,
                "timed_out": False,
                "before": before_summary,
                "after": before_summary,
                "calls": [],
                "elapsed_s": 0.0,
            }

        if steps < 1:
            return early("steps must be >= 1")
        flag = "can_undo" if action == "undo" else "can_redo"
        if not before[flag]:
            return early("nothing to %s (%s=false)" % (action, flag))
        target = before.get("command_manager") or before.get("app_global")
        if not target:
            return early("PWS command_manager/AppGlobal is not available")

        def text_signature(state: dict[str, Any]) -> tuple:
            s = self._history_summary(state)
            return (s.get("active_stack"), s.get("can_undo"), s.get("can_redo"),
                    s.get("undo_text"), s.get("redo_text"))

        def step_changed(prev: dict[str, Any], cur: dict[str, Any]) -> bool:
            prev_pos = (prev.get("index"), prev.get("count"))
            cur_pos = (cur.get("index"), cur.get("count"))
            if all(isinstance(v, int) for v in prev_pos + cur_pos):
                return prev_pos != cur_pos
            # If native positions are unavailable on one side, never count a
            # None as a change; fall back to the observable text/canary fields.
            return text_signature(prev) != text_signature(cur)

        progress_node = self.find_node("GlobalProgressBar")
        started = _time.perf_counter()
        deadline = _time.monotonic() + timeout
        calls: list[dict[str, Any]] = []
        performed = 0
        state_changed = False
        timed_out = False
        error: str | None = None
        previous = before

        def wait_settled() -> bool:
            # Two consecutive "not visible" reads avoid returning in the short
            # gap before PWS starts reporting a scheduled undo/redo task.
            quiet = 0
            while _time.monotonic() < deadline:
                visible = False
                if progress_node:
                    try:
                        st = self._progress_state(progress_node)
                        visible = bool(st.get("visible")) or bool(st.get("read_error"))
                    except BridgeError:
                        # A failed status read is not evidence of quiet.
                        visible = True
                if visible:
                    quiet = 0
                else:
                    quiet += 1
                    if quiet >= 2:
                        return True
                _time.sleep(0.1)
            return False

        for index in range(steps):
            state = self._history_state()
            if not state[flag]:
                break
            target = state.get("command_manager") or state.get("app_global") or target
            try:
                result = self.call_address(target, action)
            except BridgeError as exc:
                error = str(exc)
                calls.append({
                    "step": index + 1, "ok": False, "call_result": None,
                    "state_changed": False, "error": error,
                })
                break
            calls.append({
                "step": index + 1,
                "ok": bool(result.get("ok")),
                "call_result": result.get("callResult"),
            })
            performed += 1
            _time.sleep(0.1)
            settled = wait_settled()
            current = self._history_state()
            changed = step_changed(previous, current)
            calls[-1]["state_changed"] = changed
            state_changed = state_changed or changed
            previous = current
            if not settled:
                timed_out = True
                break

        after = self._history_state()
        elapsed = _time.perf_counter() - started
        exhausted = performed < steps and not timed_out and error is None
        all_steps_changed = bool(calls) and all(bool(c.get("state_changed")) for c in calls)
        return {
            "success": (performed == steps and all_steps_changed and
                        not timed_out and error is None),
            "action": action,
            "requested_steps": steps,
            "performed_steps": performed,
            "exhausted": exhausted,
            "state_changed": state_changed,
            "all_steps_changed": all_steps_changed,
            "timed_out": timed_out,
            "error": error,
            "before": before_summary,
            "after": self._history_summary(after),
            "calls": calls,
            "elapsed_s": round(elapsed, 3),
        }

    @_serialized
    def undo(self, steps: int = 1, timeout_s: float = 30.0) -> dict[str, Any]:
        return self._history_step("undo", steps, timeout_s)

    @_serialized
    def redo(self, steps: int = 1, timeout_s: float = 30.0) -> dict[str, Any]:
        return self._history_step("redo", steps, timeout_s)

    @_serialized
    def legacy_punch(self, face_id: int, x: float | None = None, y: float | None = None,
                     z: float | None = None, angle: float | None = None,
                     r1: float | None = None, r2: float | None = None,
                     e1: float | None = None, e2: float | None = None,
                     punch_type: int | None = None, keep: bool | None = None) -> dict[str, Any]:
        """Deprecated: old AppGlobal.perforateModel-on-QML-object attempt.
        It did not produce a valid Punch and is retained only for diagnostics."""
        perf = self.find_node("Perforation::PerforationParas")
        if not perf:
            self._switch_left_panel("hollow")
            time.sleep(0.6)
            perf = self.find_node("Perforation::PerforationParas")
        if not perf:
            raise BridgeError("PerforationParas is not available")
        app = self.find_node("AppGlobal")
        picker = self.find_node("AppPicker")
        if not app or not picker:
            raise BridgeError("AppGlobal/AppPicker not available")
        self.set_property(picker["address"], "pickEnable", True)
        self.set_property(picker["address"], "faceID", int(face_id))
        if angle is not None:
            self.set_property(picker["address"], "angle", float(angle))
        if x is not None and y is not None and z is not None:
            self.request("setvec3 %s point3D %.9g %.9g %.9g" %
                         (picker["address"], float(x), float(y), float(z)))
        for name, value in (("r1", r1), ("r2", r2), ("e1", e1), ("e2", e2),
                            ("type", punch_type)):
            if value is not None:
                self.set_property(perf["address"], name, value)
        if keep is not None:
            self.set_property(perf["address"], "keep", 1.0 if keep else 0.0)
        ptr = self.call_address(perf["address"], "get").get("ptr_result")
        if not ptr or ptr == "0x0":
            raise BridgeError("PerforationParas pointer unavailable")
        before = self.model_list()
        before_ids = {m.get("id") for m in before}
        log = self._slice_log()
        offset = log.stat().st_size if log else 0
        result = self.call_address(app["address"], "perforateModel", ptr)
        lines = []
        deadline = time.time() + 20.0
        while time.time() < deadline:
            tail = self._log_tail(log, offset) if log else ""
            lines = [l for l in tail.splitlines()
                     if "onPerforationError" in l or "onModelPerforated" in l]
            if lines:
                break
            time.sleep(0.3)
        error = any("onPerforationError" in l for l in lines)
        dialog_desc = ""
        dlg = self.find_node("FailedToAddHoleDialog")
        if dlg:
            try:
                dialog_desc = self.property(dlg["address"], "description").get("value", "")
            except BridgeError:
                dialog_desc = ""
        after = self.model_list()
        new_models = [m for m in after if m.get("id") not in before_ids]
        success = (not error and not dialog_desc and
                   (bool(new_models) or any("onModelPerforated" in l for l in lines)))
        return {"success": success, "face_id": face_id,
                "point": [x, y, z], "angle": angle,
                "bridge_result": result, "dialog": dialog_desc,
                "log": lines[-6:], "new_models": new_models,
                "models": after}

    @_serialized
    def set_platform_only(self, enabled: bool) -> dict[str, Any]:
        """Select QmlSupport's automatic support mode (0=normal, 1=platform)."""
        win = self.find_node("SupportConfWindow_")
        if not win:
            raise BridgeError("SupportConfWindow not found")
        qml = self.property(win["address"], "qmlSupport").get("value")
        if not (isinstance(qml, str) and qml.startswith("0x")):
            raise BridgeError("qmlSupport pointer unavailable")
        return {"autoSupportType": 1 if enabled else 0,
                "result": self.set_property(qml, "autoSupportType", 1 if enabled else 0)}

    def live_print_options(self, machine_name: str) -> dict[str, Any]:
        """Read PWS's live printer option flags and their definitions."""
        si = self.find_node("SlicedSettingItem")
        if not si:
            raise BridgeError("SlicedSettingItem not found")
        cfg = self.property(si["address"], "printOptionsConfig").get("value")
        if not (isinstance(cfg, str) and cfg.startswith("0x")):
            raise BridgeError("PrintOptionsConfig pointer unavailable")
        r = self.request("call %s getPrintOptions" % cfg)
        definitions = json.loads(r.get("json") or "[]")
        r2 = self.request('call %s getMachineOptions "%s"' % (cfg, machine_name))
        machine_options = json.loads(r2.get("json") or "{}")
        return {"machine": machine_name, "machine_options": machine_options,
                "definitions": definitions}

    @_serialized
    def handle_recovery(self, action: str = "restore") -> dict[str, Any]:
        """Control the Scene File recovery prompt. action: status | restore | cancel."""
        if action == "status":
            return self.recovery_dialog()
        if action not in ("restore", "cancel"):
            raise BridgeError("action must be status, restore or cancel")
        info = self.recovery_dialog()
        if not info.get("present"):
            return {"handled": False, "reason": "no opened Scene File recovery dialog",
                    "status": info}
        prop = "rightBtnText" if action == "restore" else "midBtnText"
        label = info["labels"].get(prop)
        btn = info["buttons"].get(label)
        if btn:
            result = {"action": action, "button": btn,
                      "bridge_result": self.request("emit0 %d clicked" % int(btn["id"]))}
        else:
            result = {"action": action, "bridge_result":
                      self.request("callany0 %d close" % int(info["dialog"]["id"]))}
        time.sleep(0.8)
        result["handled"] = not self.recovery_dialog().get("present")
        result["status_after"] = self.recovery_dialog()
        if action == "restore" and result["handled"]:
            try:
                deadline = time.time() + 8.0
                while time.time() < deadline:
                    if self.open_scene_dialog().get("present"):
                        result["open_scene"] = self.handle_open_scene("discard")
                        break
                    time.sleep(0.3)
            except BridgeError as exc:
                result["open_scene_error"] = str(exc)
        return result

    def open_scene_dialog(self) -> dict[str, Any]:
        """Report the PWS Open Scene printer-configuration dialog."""
        nodes = self.request("tree").get("nodes", [])
        by_id = {n["id"]: n for n in nodes}
        dlg = next((n for n in nodes if n.get("class", "").startswith("OpenSceneDialog_")), None)
        if not dlg:
            return {"present": False}

        def under(n):
            cur = n["id"]
            for _ in range(16):
                if cur == dlg["id"]:
                    return True
                cur = by_id.get(cur, {}).get("parent", -1)
            return False

        def txt(n, prop="text"):
            try:
                return self.property(n["address"], prop).get("value", "")
            except BridgeError:
                return ""

        title = next((n for n in nodes if under(n) and
                      n.get("class", "").startswith(("CusToolTipArea_", "CusLabel_")) and
                      txt(n) == "Open Scene"), None)
        if title is None:
            return {"present": False}
        try:
            visible = self.request("qvisible %s item" % title["address"]).get("visible")
        except BridgeError:
            visible = False
        if not visible:
            return {"present": False}
        labels = {}
        for n in nodes:
            if not under(n) or not n.get("class", "").startswith(
                    ("CusToolTipArea_", "CusLabel_")):
                continue
            t = txt(n)
            if t in ("Add to printer list", "Discard"):
                labels[t] = n
        radios = {}
        for label, n in labels.items():
            cur = n
            for _ in range(6):
                cur = by_id.get(cur.get("parent", -1))
                if not cur:
                    break
                if "RadioButton" in cur.get("class", ""):
                    radios[label] = cur
                    break
        ok_btn = next((n for n in nodes if under(n) and
                       ("Btn" in n.get("class", "") or "Button" in n.get("class", "")) and
                       txt(n, "_text") == "OK"), None)
        return {"present": True, "dialog": dlg,
                "type": txt(dlg, "type"), "name": txt(dlg, "name"),
                "radios": {k: {"id": v["id"], "class": v["class"], "address": v["address"]}
                           for k, v in radios.items()},
                "ok": ({"id": ok_btn["id"], "class": ok_btn["class"],
                        "address": ok_btn["address"]} if ok_btn else None)}

    @_serialized
    def handle_open_scene(self, action: str = "status") -> dict[str, Any]:
        """Control the Open Scene printer dialog. action: status | discard | add."""
        if action == "status":
            return self.open_scene_dialog()
        if action not in ("discard", "add"):
            raise BridgeError("action must be status, discard or add")
        info = self.open_scene_dialog()
        if not info.get("present"):
            return {"handled": False, "reason": "Open Scene dialog is not open", "status": info}
        label = "Add to printer list" if action == "add" else "Discard"
        radio = info["radios"].get(label)
        selected = None
        if radio:
            try:
                self.set_property(radio["address"], "checked", True)
                selected = bool(self.property(radio["address"], "checked").get("value"))
            except BridgeError:
                selected = False
            if not selected:
                self.request("emit0 %d clicked" % int(radio["id"]))
                time.sleep(0.3)
                try:
                    selected = bool(self.property(radio["address"], "checked").get("value"))
                except BridgeError:
                    selected = False
        ok = info.get("ok")
        if not ok:
            raise BridgeError("Open Scene OK button not found")
        pressed = self.request("emit0 %d clicked" % int(ok["id"]))
        time.sleep(0.8)
        return {"handled": not self.open_scene_dialog().get("present"),
                "action": action, "radio_selected": selected,
                "radio": radio, "ok": ok, "press": pressed,
                "status_after": self.open_scene_dialog()}

    def dialogs(self, progress_state: dict[str, Any] | None = None) -> dict[str, Any]:
        """All known blocking PWS dialogs, checked by visibility where possible."""
        out = {}
        for key, fn in (("scene_file", self.recovery_dialog),
                        ("open_scene", self.open_scene_dialog)):
            try:
                out[key] = fn()
            except BridgeError as exc:
                out[key] = {"error": str(exc)}
        hole = self.find_node("FailedToAddHoleDialog")
        if hole:
            try:
                out["failed_to_add_hole"] = {
                    "title": self.property(hole["address"], "title").get("value", ""),
                    "description": self.property(hole["address"], "description").get("value", "")}
            except BridgeError:
                pass
        repair = self.find_node("ModelRepairWindow")
        if repair:
            try:
                visible = bool(self.request(
                    "qvisible %s item" % repair["address"]).get("visible", False))
                out["repair_model"] = {"present": True, "visible": visible,
                                       "title": "Repair Model(s)"}
            except BridgeError:
                out["repair_model"] = {"present": True, "visible": None,
                                       "title": "Repair Model(s)"}
        else:
            out["repair_model"] = {"present": False, "visible": False}
        if progress_state is not None:
            out["progress"] = {
                "message": progress_state.get("processMsg", ""),
                "status": progress_state.get("_status"),
                "value": progress_state.get("maxProgressValue", ""),
                "clickCancel": progress_state.get("clickCancel", False),
            }
        else:
            progress = self.find_node("GlobalProgressBar")
        if progress_state is None and progress:
            try:
                out["progress"] = {
                    "message": self.property(progress["address"], "processMsg").get("value", ""),
                    "status": self.property(progress["address"], "_status").get("value"),
                    "value": self.property(progress["address"], "maxProgressValue").get("value"),
                    "clickCancel": self.property(progress["address"], "clickCancel").get("value"),
                }
            except BridgeError:
                pass
        return out

    def events(self, limit: int = 80) -> dict[str, Any]:
        """Tail PWS's own application-log events (not a UI screenshot)."""
        log = self._slice_log()
        if not log:
            return {"log": None, "events": []}
        try:
            size = log.stat().st_size
            with open(log, "rb") as f:
                f.seek(max(0, size - 1024 * 1024))
                text = f.read().decode("utf-8", "replace")
        except OSError as exc:
            return {"log": str(log), "error": str(exc), "events": []}
        pattern = re.compile(
            r"onModelPerforated|onPerforationError|onModelHollowed|onModelUnperforated|"
            r"PerforationShape|Punching Model|Failed to Add Hole|TASK_[A-Z0-9_]+|"
            r"startCrashReport|HandleTaskCompleted|HandleWorkflowCompleted", re.I)
        lines = [l for l in text.splitlines() if pattern.search(l)]
        return {"log": str(log), "count": len(lines),
                "events": lines[-max(1, int(limit)):]}

    def find_button(self, text: str) -> dict[str, Any] | None:
        """Find a QML button by its visible CusToolTipArea/CusLabel text and return the
        owning CusButton node. No mouse or screenshot is involved."""
        nodes = self.request("tree").get("nodes", [])
        by_id = {n["id"]: n for n in nodes}
        left_tool_labels = {"Placing", "Edit", "Hollow/Punch"}

        def under_left_tool_button(n: dict[str, Any]) -> bool:
            cur = n
            for _ in range(12):
                if cur.get("class", "").startswith("CusHollowBtn_"):
                    return True
                cur = by_id.get(cur.get("parent", -1))
                if not cur:
                    return False
            return False

        def scan(candidates: list[dict[str, Any]]) -> dict[str, Any] | None:
            for n in candidates:
                if not n["class"].startswith(("CusToolTipArea_", "CusLabel_")):
                    continue
                try:
                    r = self.property(n["address"], "text")
                except BridgeError:
                    continue
                if r.get("value") != text:
                    continue
                cur = n
                for _ in range(6):
                    if "Button" in cur["class"] or "Btn" in cur["class"]:
                        return {"label_node": n, "button": cur}
                    parent = by_id.get(cur.get("parent", -1))
                    if not parent:
                        break
                    cur = parent
            return None

        if text in left_tool_labels:
            found = scan([n for n in nodes if under_left_tool_button(n)])
            if found:
                return found
            # Unknown PWS layout: retain the exhaustive compatibility path.
        return scan(nodes)

    def click_button(self, text: str) -> dict[str, Any]:
        """Emit the clicked signal of a QML button (internal Qt signal, not a mouse click)."""
        found = self.find_button(text)
        if not found:
            raise BridgeError("button not found: %s" % text)
        btn = found["button"]
        res = self.request("emit0 %d clicked" % int(btn["id"]))
        return {"label": text, "button": btn, "bridge_result": res}

    @_serialized
    def layout(self) -> dict[str, Any]:
        """Arrange all objects through QmlLayout.layoutAll and wait for PWS.

        The generic call starts an asynchronous PWS task. Its progress bar
        (processMsg 'Placing ...') is the authoritative state: returning before
        it disappears leaves the caller looking at the old transforms.
        """
        started = time.time()
        opened = self.find_node("PlaceWindow") is None
        self._ensure_placing_panel(4)
        if opened:
            # Give the freshly loaded Layout page time to initialize before
            # invoking its action; otherwise PWS packs with stale parameters.
            time.sleep(1.5)
            pw = self.find_node("PlaceWindow")
            if pw:
                pm = self.property(pw["address"], "placeManager").get("value")
                if isinstance(pm, str) and pm.startswith("0x"):
                    self.set_property(pm, "currentPage", 4)
                    time.sleep(0.4)
        lw = self.find_node("LayoutModelWindow")
        if not lw:
            time.sleep(0.4)
            lw = self.find_node("LayoutModelWindow")
        if not lw:
            raise BridgeError("LayoutModelWindow is not present")
        ql = self.property(lw["address"], "qmlLayout").get("value")
        if not (isinstance(ql, str) and ql.startswith("0x")):
            raise BridgeError("QmlLayout pointer is not available")
        res = self.call_address(ql, "layoutAll")
        progress_seen = False
        progress = {"present": False, "visible": False}
        progress_node = self.find_node("GlobalProgressBar")
        next_node_probe = time.time() + 1.0
        deadline = time.time() + 180.0
        grace_until = time.time() + 5.0
        settled = False
        while time.time() < deadline:
            # Cache the node: do not re-fetch the whole QML tree every poll.
            # If it was not present initially, retry at most once per second.
            if progress_node is None and time.time() >= next_node_probe:
                progress_node = self.find_node("GlobalProgressBar")
                next_node_probe = time.time() + 1.0
            progress = (self._progress_state(progress_node)
                        if progress_node else {"present": False, "visible": False})
            if progress.get("visible"):
                progress_seen = True
            elif progress_seen:
                settled = True
                break
            elif time.time() > grace_until:
                settled = True
                break
            time.sleep(0.3)
        if not settled:
            raise BridgeError(
                "layout did not settle within 180 s: %s" %
                progress.get("processMsg", ""))
        return {"panel_opened": opened, "backend": "QmlLayout.layoutAll",
                "layout": res, "qml_layout": ql, "progress_seen": progress_seen,
                "progress": progress,
                "elapsed_ms": round((time.time() - started) * 1000),
                "models": self.models()}

    @_serialized
    def rotate(self, x: float = 0.0, y: float = 0.0, z: float = 0.0) -> dict[str, Any]:
        """Rotate the current selection with PWS's own QmlRotate field handlers.

        QmlRotate.rotateX/Y/Z are the handlers behind the Placing > Rotate fields and
        apply a relative rotation per call. The transform window must be active:
        PlaceManager.currentPage = 1. Selection is left to the caller, as with the old tool.
        """
        pw = self._ensure_placing_panel(1)
        pm = self.property(pw["address"], "placeManager").get("value")
        if not (isinstance(pm, str) and pm.startswith("0x")):
            raise BridgeError("PlaceManager pointer is not available")
        self.set_property(pm, "currentPage", 1)
        rw = self.find_node("RotateModelWindow")
        if not rw:
            raise BridgeError("RotateModelWindow is not present")
        qr = self.property(rw["address"], "qmlRotate").get("value")
        if not (isinstance(qr, str) and qr.startswith("0x")):
            raise BridgeError("QmlRotate pointer is not available")
        results = {}
        for axis, value in (("rotateX", x), ("rotateY", y), ("rotateZ", z)):
            v = float(value)
            if v != 0.0:
                results[axis] = self.call_address(qr, axis, "%.6f" % v)
                time.sleep(0.3)
        app = self.find_node("AppGlobal")
        size = {}
        if app:
            ml = self.call_address(app["address"], "getmodelListDataModel").get("ptr_result")
            if ml and ml != "0x0":
                for key in ("size_x", "size_y", "size_z", "modelSelectedCount"):
                    r = self.property(ml, key)
                    size[key] = r.get("value", r.get("value_hex"))
        return {"requested": {"x": x, "y": y, "z": z}, "applied": results,
                "size": size, "page": "rotation", "models": self.models()}

    @_serialized
    def snapshot(self, out_path: str) -> dict[str, Any]:
        # Kept for compatibility with the exploratory tool.
        with _REQUEST_MUTEX:
            pipe = self._connect()
            try:
                return probe.snapshot(pipe, out_path)
            finally:
                self.close()


_bridge: PWSBridge | None = None


def bridge() -> PWSBridge:
    global _bridge
    if _bridge is None:
        _bridge = PWSBridge()
    return _bridge
