r"""Read-only PWS in-process probe controller.

Injects pws_probe.dll into Anycubic Photon Workshop, talks to the DLL over
\\.\pipe\pws_probe_<pid>, and writes a JSON snapshot.  The DLL only enumerates
loaded modules, QObjects and their QMetaObject data; it does not change the scene.
"""
import argparse
import csv
import ctypes
import ctypes.wintypes as wt
import io
import json
import os
import struct
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
DLL = os.path.join(HERE, "pws_probe.dll")
k32 = ctypes.WinDLL("kernel32", use_last_error=True)

k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
k32.OpenProcess.restype = wt.HANDLE
k32.CloseHandle.argtypes = [wt.HANDLE]
k32.CloseHandle.restype = wt.BOOL
k32.VirtualAllocEx.argtypes = [wt.HANDLE, wt.LPVOID, ctypes.c_size_t, wt.DWORD, wt.DWORD]
k32.VirtualAllocEx.restype = wt.LPVOID
k32.WriteProcessMemory.argtypes = [wt.HANDLE, wt.LPVOID, wt.LPCVOID, ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
k32.WriteProcessMemory.restype = wt.BOOL
k32.GetProcAddress.argtypes = [wt.HMODULE, wt.LPCSTR]
k32.GetProcAddress.restype = wt.LPVOID
k32.GetModuleHandleW.argtypes = [wt.LPCWSTR]
k32.GetModuleHandleW.restype = wt.HMODULE
k32.CreateRemoteThread.argtypes = [wt.HANDLE, wt.LPVOID, ctypes.c_size_t, wt.LPVOID, wt.LPVOID, wt.DWORD, wt.LPDWORD]
k32.CreateRemoteThread.restype = wt.HANDLE
k32.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
k32.WaitForSingleObject.restype = wt.DWORD
k32.GetExitCodeThread.argtypes = [wt.HANDLE, ctypes.POINTER(wt.DWORD)]
k32.GetExitCodeThread.restype = wt.BOOL
k32.CreateFileW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, wt.LPVOID, wt.DWORD, wt.DWORD, wt.HANDLE]
k32.CreateFileW.restype = wt.HANDLE
k32.WriteFile.argtypes = [wt.HANDLE, wt.LPCVOID, wt.DWORD, ctypes.POINTER(wt.DWORD), wt.LPVOID]
k32.WriteFile.restype = wt.BOOL
k32.ReadFile.argtypes = [wt.HANDLE, wt.LPVOID, wt.DWORD, ctypes.POINTER(wt.DWORD), wt.LPVOID]
k32.ReadFile.restype = wt.BOOL
k32.FreeLibrary.argtypes = [wt.HMODULE]
k32.FreeLibrary.restype = wt.BOOL

PROCESS_ALL_ACCESS = 0x1F0FFF
MEM_COMMIT_RESERVE = 0x3000
PAGE_READWRITE = 0x04
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
OPEN_EXISTING = 3


def find_pid():
    out = subprocess.check_output(
        ["tasklist", "/FI", "IMAGENAME eq AnycubicPhotonWorkshop.exe", "/FO", "CSV", "/NH"],
        stderr=subprocess.STDOUT,
    ).decode("mbcs", "replace")
    for row in csv.reader(io.StringIO(out)):
        if len(row) >= 2 and row[0].lower() == "anycubicphotonworkshop.exe":
            return int(row[1])
    raise RuntimeError("AnycubicPhotonWorkshop.exe is not running")


def remote_call(pid, func_addr, arg_addr=0):
    hp = k32.OpenProcess(PROCESS_ALL_ACCESS, False, pid)
    if not hp:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        tid = wt.DWORD()
        h = k32.CreateRemoteThread(hp, None, 0, func_addr, arg_addr, 0, ctypes.byref(tid))
        if not h:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            if k32.WaitForSingleObject(h, 10000) != 0:
                raise RuntimeError("remote thread timed out")
            code = wt.DWORD()
            if not k32.GetExitCodeThread(h, ctypes.byref(code)):
                raise ctypes.WinError(ctypes.get_last_error())
            return code.value
        finally:
            k32.CloseHandle(h)
    finally:
        k32.CloseHandle(hp)


def inject(pid, dll_path):
    hp = k32.OpenProcess(PROCESS_ALL_ACCESS, False, pid)
    if not hp:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        data = (dll_path + "\0").encode("utf-16-le")
        remote = k32.VirtualAllocEx(hp, None, len(data), MEM_COMMIT_RESERVE, PAGE_READWRITE)
        if not remote:
            raise ctypes.WinError(ctypes.get_last_error())
        written = ctypes.c_size_t()
        if not k32.WriteProcessMemory(hp, remote, data, len(data), ctypes.byref(written)):
            raise ctypes.WinError(ctypes.get_last_error())
        load_addr = k32.GetProcAddress(k32.GetModuleHandleW("kernel32.dll"), b"LoadLibraryW")
        if not load_addr:
            raise ctypes.WinError(ctypes.get_last_error())
        tid = wt.DWORD()
        h = k32.CreateRemoteThread(hp, None, 0, load_addr, remote, 0, ctypes.byref(tid))
        if not h:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            if k32.WaitForSingleObject(h, 10000) != 0:
                raise RuntimeError("LoadLibrary remote thread timed out")
            code = wt.DWORD()
            k32.GetExitCodeThread(h, ctypes.byref(code))
            if not code.value:
                raise RuntimeError("LoadLibrary returned 0 in target")
            return code.value
        finally:
            k32.CloseHandle(h)
    finally:
        k32.CloseHandle(hp)


class Pipe:
    def __init__(self, pid, timeout=8.0):
        self.path = r"\\.\pipe\pws_probe_%d" % pid
        end = time.time() + timeout
        self.h = None
        while time.time() < end:
            h = k32.CreateFileW(self.path, GENERIC_READ | GENERIC_WRITE, 0, None, OPEN_EXISTING, 0, None)
            if h != INVALID_HANDLE_VALUE:
                self.h = h
                break
            time.sleep(0.1)
        if not self.h:
            raise RuntimeError("probe pipe not available: %s" % self.path)
        self.buf = b""

    def request(self, line):
        data = (line + "\n").encode("utf-8")
        written = wt.DWORD()
        if not k32.WriteFile(self.h, data, len(data), ctypes.byref(written), None):
            raise ctypes.WinError(ctypes.get_last_error())
        while b"\n" not in self.buf:
            chunk = ctypes.create_string_buffer(1 << 16)
            got = wt.DWORD()
            if not k32.ReadFile(self.h, chunk, len(chunk), ctypes.byref(got), None) or not got.value:
                raise RuntimeError("probe pipe closed")
            self.buf += chunk.raw[: got.value]
        line, self.buf = self.buf.split(b"\n", 1)
        return json.loads(line.decode("utf-8"))

    def close(self):
        if self.h:
            k32.CloseHandle(self.h)
            self.h = None


def exports(path):
    try:
        data = open(path, "rb").read()
        pe = struct.unpack_from("<I", data, 0x3C)[0]
        nsec = struct.unpack_from("<H", data, pe + 6)[0]
        opt_size = struct.unpack_from("<H", data, pe + 20)[0]
        opt = pe + 24
        magic = struct.unpack_from("<H", data, opt)[0]
        dd = opt + (112 if magic == 0x20B else 96)
        exp_rva = struct.unpack_from("<I", data, dd)[0]
        if not exp_rva:
            return []
        secs = []
        so = opt + opt_size
        for i in range(nsec):
            vs, va, rs, pr = struct.unpack_from("<IIII", data, so + i * 40 + 8)
            secs.append((va, vs, pr, rs))

        def off(rva):
            for va, vs, pr, rs in secs:
                if va <= rva < va + (rs if rs else vs) and rva - va < rs:
                    return pr + rva - va
            return None

        eo = off(exp_rva)
        nfunc, nname, afunc, aname, aord = struct.unpack_from("<IIIII", data, eo + 20)
        no, fo, oo = off(aname), off(afunc), off(aord)
        out = []
        for i in range(nname):
            nr = struct.unpack_from("<I", data, no + 4 * i)[0]
            o = off(nr)
            if o is None:
                continue
            end = data.find(b"\0", o)
            out.append(data[o:end].decode("ascii", "replace"))
        return out
    except Exception:
        return []


def snapshot(pipe, out_path):
    ping = pipe.request("ping")
    modules = pipe.request("modules")
    tree = pipe.request("tree")
    if not (modules.get("ok") and tree.get("ok")):
        raise RuntimeError("probe error: %s / %s" % (modules, tree))
    nodes = tree["nodes"]
    classes = {}
    for n in nodes:
        classes.setdefault(n["class"], n["id"])
    metas = {}
    for cls, idx in sorted(classes.items()):
        try:
            m = pipe.request("meta %d" % idx)
            if m.get("ok"):
                metas[cls] = m
        except Exception as exc:
            metas[cls] = {"ok": False, "error": str(exc)}
    mods = modules["modules"]
    key_mods = []
    for m in mods:
        nm = m["name"].lower()
        if any(k in nm for k in ("anycubic", "vox", "acperforate", "meshapi", "treesupport", "wrapper_slicer", "qt6core", "qt6gui", "qt6qml", "photon")):
            ex = exports(m["path"])
            key_mods.append({"name": m["name"], "path": m["path"], "exports": len(ex),
                             "sample": ex[:40]})
    result = {
        "pid": ping.get("pid"),
        "pipe": pipe.path,
        "modules": mods,
        "key_module_exports": key_mods,
        "qobject_count": len(nodes),
        "qobject_classes": sorted(classes),
        "qobjects": nodes,
        "qmetas": metas,
    }
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    return result


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pid", type=int, default=None)
    ap.add_argument("--out", default=os.path.join(HERE, "pws-probe-snapshot.json"))
    ap.add_argument("--no-unload", action="store_true")
    args = ap.parse_args()
    if not os.path.isfile(DLL):
        raise SystemExit("missing %s" % DLL)
    pid = args.pid or find_pid()
    print("PWS pid", pid)
    inject(pid, DLL)
    print("injected", DLL)
    pipe = Pipe(pid)
    try:
        res = snapshot(pipe, args.out)
        print("objects", res["qobject_count"], "classes", len(res["qobject_classes"]))
        print("snapshot", args.out)
        print("classes sample:", ", ".join(res["qobject_classes"][:25]))
        mods = pipe.request("modules").get("modules", [])
        probe_base = next((m["base"] for m in mods if m["name"].lower() == "pws_probe.dll"), None)
    finally:
        try:
            pipe.request("quit")
        except Exception:
            pass
        pipe.close()
    if probe_base and not args.no_unload:
        time.sleep(0.5)
        try:
            k32.FreeLibrary.argtypes = [ctypes.c_void_p]
            k32.FreeLibrary.restype = wt.BOOL
            free_addr = k32.GetProcAddress(k32.GetModuleHandleW("kernel32.dll"), b"FreeLibrary")
            remote_call(pid, free_addr, int(probe_base, 16))
            print("unloaded probe")
        except Exception as exc:
            print("probe unload failed (process exit will clean it):", exc)


if __name__ == "__main__":
    main()
