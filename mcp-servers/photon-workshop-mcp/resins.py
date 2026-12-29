"""Read-only access to the factory Anycubic resin presets of a printer.

Photon Workshop stores the presets it ships with inside the machine profile (`*.pwsp`, a JSON
document) under `machine_extern.factory_resins`, with the currently selected one in
`machine_extern.active_resins`. This module reads that file and never writes it: the factory
profile is the source of truth and must stay untouched.

Everything returned here is what the installed Photon Workshop carries for this printer - not a
TDS, not a recommendation and not a value transplanted from another machine.
"""
import json
import os

import printer_profile

# slicepara keys -> readable names. Only keys the installed profile actually has are reported.
_PARAMS = [
    ("zthick", "layer_height_mm"),
    ("exposure_time", "exposure_time_s"),
    ("bott_layers", "bottom_layers"),
    ("bott_time", "bottom_exposure_time_s"),
    ("bott_time_dual", "bottom_exposure_time_dual_s"),
    ("bott_off_time", "bottom_off_time_s"),
    ("off_time", "off_time_s"),
    ("zup_height", "lift_distance_mm"),
    ("zup_speed", "lift_speed_mm_s"),
    ("zdown_speed", "retract_speed_mm_s"),
    ("wait_before_lift", "wait_before_lift_s"),
    ("wait_after_lift", "wait_after_lift_s"),
    ("bott_wait_before_lift", "bottom_wait_before_lift_s"),
    ("bott_wait_after_lift", "bottom_wait_after_lift_s"),
    ("anti_count", "anti_aliasing_levels"),
    ("blur_level", "blur_level"),
    ("gray_level", "gray_level"),
]

_lib = {}


def _load(profile=None):
    path = printer_profile.machine_profile_path(profile)
    if path not in _lib:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        extern = data.get("machine_extern", {})
        _lib[path] = {
            "machine_profile": path,
            "factory": extern.get("factory_resins", []),
            "user": extern.get("user_resins", []),
            "active": extern.get("active_resins", []),
            "printer": data.get("machine_type", {}).get("name"),
        }
    return _lib[path]


def _identity(entry):
    prop = entry.get("property", {}) or {}
    return {
        "id": prop.get("name"),
        "brand": prop.get("brand_name"),
        "resin": prop.get("resin_name"),
        "label": prop.get("type"),
        "setting": prop.get("setting_name"),
        "film": prop.get("film_name"),
        "density_g_cm3": prop.get("density"),
        "target_temperature_c": prop.get("target_temperature"),
        "code": prop.get("code"),
        # The preset's own bottle figures, as stored by Anycubic: reported verbatim, and their
        # unit is whatever `currency_code` says - this module does not convert or interpret them.
        "currency_code": prop.get("currency"),
        "bottle_price": prop.get("price"),
        "bottle_volume_ml": prop.get("volume"),
        "source": "factory" if entry.get("_factory", True) else "user",
    }


def _params(entry):
    sp = entry.get("slicepara", {}) or {}
    out = {}
    for key, name in _PARAMS:
        if key in sp:
            out[name] = sp[key]
    ext = entry.get("slice_extpara", {}) or {}
    if "transition_layercount" in ext:
        out["transition_layers"] = ext["transition_layercount"]
    if "transition_type" in ext:
        out["transition_type"] = ext["transition_type"]
    if ext.get("material_scale_xyz"):
        # Photon Workshop stores the XY/Z compensation as a multiplier (1.0 = no compensation).
        out["material_scale_xyz"] = ext["material_scale_xyz"]
    if ext.get("multi_state_paras"):
        out["motion_stages"] = ext["multi_state_paras"]
    if "depth_penetration_curve" in entry:
        curve = entry["depth_penetration_curve"] or {}
        keep = ("zthick_min", "zthick_max", "light_intensity", "safety_coefficient")
        out["depth_penetration"] = {k: curve[k] for k in keep if k in curve}
    return out


def list_resins(profile=None):
    """Every factory preset of this printer: identity plus the parameters it carries."""
    lib = _load(profile)
    out = []
    for entry in lib["factory"]:
        item = _identity(entry)
        item["parameters"] = _params(entry)
        out.append(item)
    return out


def active_resin(profile=None):
    """Id(s) of the preset Photon Workshop currently has selected for this machine."""
    lib = _load(profile)
    return list(lib["active"])


def resin(resin_id, profile=None):
    """One preset by its Photon Workshop id (`Anycubic@<resin>@<film>@<setting>`)."""
    for item in list_resins(profile):
        if item["id"] == resin_id:
            return item
    raise KeyError("no factory resin %r for this printer" % resin_id)


def summary(profile=None):
    """Counts plus the selected preset, for a quick state read."""
    lib = _load(profile)
    items = list_resins(profile)
    return {
        "printer": lib["printer"],
        "machine_profile": lib["machine_profile"],
        "factory_presets": len(items),
        "user_presets": len(lib["user"]),
        "active": lib["active"],
        "films": sorted({i.get("film") for i in items if i.get("film")}),
        "resins": sorted({i.get("resin") for i in items if i.get("resin")}),
        "note": "factory presets read from the installed Photon Workshop profile; not a TDS",
    }


def settings_table(profile=None):
    """The presets flattened to the fields a print report needs."""
    rows = []
    for item in list_resins(profile):
        p = item["parameters"]
        rows.append({
            "id": item["id"],
            "resin": item["resin"],
            "label": item["label"],
            "setting": item["setting"],
            "layer_height_mm": p.get("layer_height_mm"),
            "exposure_time_s": p.get("exposure_time_s"),
            "bottom_layers": p.get("bottom_layers"),
            "bottom_exposure_time_s": p.get("bottom_exposure_time_s"),
            "lift_distance_mm": p.get("lift_distance_mm"),
            "lift_speed_mm_s": p.get("lift_speed_mm_s"),
            "retract_speed_mm_s": p.get("retract_speed_mm_s"),
        })
    return rows


if __name__ == "__main__":
    print(json.dumps(summary(), indent=1, ensure_ascii=False))
