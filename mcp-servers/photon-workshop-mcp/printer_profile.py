"""Printer profiles for photon-workshop-mcp.

Upstream hard-coded the build volume of the Photon Mono M5s in `orient.BUILD`, so every
orientation decision and the plate-fit check used the wrong machine on a Photon P1 Max.
The hardware values now live in `profiles/<id>.json`; this module loads them, validates them
against each other and against the installed Photon Workshop machine profile when asked.

Selection order:
  1. `PHOTON_PRINTER_PROFILE` - path to a profile JSON
  2. `PHOTON_PRINTER` - profile id in `profiles/` (e.g. anycubic-photon-p1-max)
  3. `DEFAULT_PROFILE`
"""
import glob
import json
import os
import re

HERE = os.path.dirname(os.path.abspath(__file__))
PROFILE_DIR = os.path.join(HERE, "profiles")
DEFAULT_PROFILE = "anycubic-photon-p1-max"

_cache = {}


def _expand(value):
    return os.path.expandvars(os.path.expanduser(value)) if isinstance(value, str) else value


def list_profiles():
    """Ids of the profiles shipped next to this file."""
    return sorted(os.path.splitext(os.path.basename(p))[0] for p in glob.glob(os.path.join(PROFILE_DIR, "*.json")))


def resolve_path(name=None):
    """Absolute path of the profile to use."""
    if name:
        if os.path.isfile(name):
            return os.path.abspath(name)
        candidate = os.path.join(PROFILE_DIR, "%s.json" % name)
        if os.path.isfile(candidate):
            return candidate
        raise FileNotFoundError("printer profile %r not found in %s" % (name, PROFILE_DIR))
    env_path = os.environ.get("PHOTON_PRINTER_PROFILE")
    if env_path:
        return os.path.abspath(_expand(env_path))
    return os.path.join(PROFILE_DIR, "%s.json" % os.environ.get("PHOTON_PRINTER", DEFAULT_PROFILE))


def validate(profile):
    """Reject a profile whose numbers contradict each other; returns the profile."""
    for key in ("id", "name", "build", "lcd"):
        if key not in profile:
            raise ValueError("printer profile is missing %r" % key)
    build = profile["build"]
    lcd = profile["lcd"]
    for key in ("x_mm", "y_mm", "z_mm"):
        if float(build[key]) <= 0:
            raise ValueError("build.%s must be positive" % key)
    for key in ("resolution_x", "resolution_y"):
        if int(lcd[key]) <= 0:
            raise ValueError("lcd.%s must be positive" % key)
    # pixel pitch has to reproduce the display size, otherwise one of the two is wrong
    for axis in ("x", "y"):
        pixel = float(lcd["pixel_%s_mm" % axis])
        display = float(lcd["display_%s_mm" % axis])
        resolution = int(lcd["resolution_%s" % axis])
        if pixel <= 0 or display <= 0:
            raise ValueError("lcd pixel/display for %s must be positive" % axis)
        if abs(display - pixel * resolution) > max(0.05, 0.002 * display):
            raise ValueError("lcd %s: pixel %g x resolution %d = %.3f mm, not the declared %.3f mm"
                             % (axis, pixel, resolution, pixel * resolution, display))
    return profile


def load(name=None):
    """Parsed and validated profile (cached per path)."""
    path = resolve_path(name)
    if path not in _cache:
        with open(path, encoding="utf-8") as fh:
            profile = json.load(fh)
        profile.setdefault("profile_path", path)
        _cache[path] = validate(profile)
    return _cache[path]


def active():
    """The profile this process uses."""
    return load()


def build_volume(profile=None):
    """(x, y, z) printable volume in mm, as a tuple for orient.py."""
    p = profile or active()
    return (float(p["build"]["x_mm"]), float(p["build"]["y_mm"]), float(p["build"]["z_mm"]))


def file_extension(profile=None):
    p = profile or active()
    return p.get("file_format", {}).get("extension", "")


def workshop_paths(profile=None):
    """Resolved Photon Workshop paths from the profile (env vars expanded)."""
    p = profile or active()
    ws = dict(p.get("workshop", {}))
    for key in ("exe", "machine_profile", "user_machine_profile", "resin_library"):
        if key in ws:
            ws[key] = _expand(ws[key])
    # Photon Workshop keeps its working copy under a versioned directory. Prefer the newest
    # installed AnycubicPhotonWorkshop_V* tree over the version recorded in the profile, so an
    # in-place slicer update does not silently leave the MCP reading yesterday's copy.
    base = os.path.join(os.environ.get("LOCALAPPDATA", ""), "ANYCUBIC")
    versions = [d for d in glob.glob(os.path.join(base, "AnycubicPhotonWorkshop_V*"))
                if re.search(r"_V(\d+(?:\.\d+)*)$", os.path.basename(d))]

    def version_key(directory):
        match = re.search(r"_V(\d+(?:\.\d+)*)$", os.path.basename(directory))
        return tuple(int(part) for part in match.group(1).split("."))

    if versions:
        newest = max(versions, key=version_key)
        for key, folder in (("user_machine_profile", "machine_type"),
                            ("resin_library", "resin_type")):
            if key in ws:
                candidate = os.path.join(newest, folder, os.path.basename(ws[key]))
                if os.path.isfile(candidate):
                    ws[key] = candidate
    return ws


def machine_profile_path(profile=None):
    """Best existing Photon Workshop machine profile for this printer.

    The user copy wins (Photon Workshop keeps its working copy there), the installation copy is
    the fallback. Nothing here is written: the factory profile is only read.
    """
    ws = workshop_paths(profile)
    for key in ("user_machine_profile", "machine_profile"):
        path = ws.get(key)
        if path and os.path.isfile(path):
            return path
    raise FileNotFoundError("Photon Workshop machine profile for %s not found (looked at %s, %s)"
                            % ((profile or active())["name"], ws.get("user_machine_profile"), ws.get("machine_profile")))


def factory_machine(profile=None):
    """The machine_type block of the Photon Workshop profile, for cross-checking."""
    with open(machine_profile_path(profile), encoding="utf-8") as fh:
        data = json.load(fh)
    return data.get("machine_type", data)


def cross_check(profile=None):
    """Compare the profile with the installed factory machine profile.

    Returns a dict of the fields that were compared; `ok` is False when a value differs by more
    than the stated tolerance. Read-only: no Photon Workshop file is modified.
    """
    profile = profile or active()
    machine = factory_machine(profile)
    build = profile["build"]
    lcd = profile["lcd"]
    pairs = [
        ("resolution_x", int(machine.get("res_x", -1)), int(lcd["resolution_x"]), 0),
        ("resolution_y", int(machine.get("res_y", -1)), int(lcd["resolution_y"]), 0),
        ("build_x_mm", round(float(machine.get("print_xsize", -1)), 3), round(float(build["x_mm"]), 3), 0.01),
        ("build_y_mm", round(float(machine.get("print_ysize", -1)), 3), round(float(build["y_mm"]), 3), 0.01),
        ("build_z_mm", round(float(machine.get("print_zsize", -1)), 3), round(float(build["z_mm"]), 3), 0.01),
        # Photon Workshop stores the pixel pitch in micrometres (xy_pixel = 24.8), the profile in mm
        ("pixel_mm", round(float(machine.get("xy_pixel", -1)) / 1000.0, 6), round(float(lcd["pixel_x_mm"]), 6), 1e-6),
    ]
    rows = [{"field": f, "factory": a, "profile": b, "delta": round(abs(float(a) - float(b)), 6),
             "ok": a >= 0 and abs(float(a) - float(b)) <= tol} for f, a, b, tol in pairs]
    return {"machine_profile": machine_profile_path(profile), "ok": all(r["ok"] for r in rows), "fields": rows}
