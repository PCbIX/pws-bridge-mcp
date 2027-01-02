"""Independent post-slice validation with UVtoolsCmd, shared by every slicer MCP.

One implementation on purpose: Photon Workshop MCP and the DragonFruit MCP must report the same
numbers for the same file, and a defect class must not mean two different things depending on
which server was asked.

Derived from the upstream photon-workshop-mcp `uvcheck.py` (MIT, CiphemonJY), extended with
SHA-256 provenance and a CLI so either server (or a human) can call it.

Read-only: only `print-properties` and `print-issues` are executed. Any command that can write is
refused here; an edited file is never presented as the original.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess

CANDIDATES = [
    os.environ.get("UVTOOLS_CMD", ""),
    r"C:\Program Files\UVtools\UVtoolsCmd.exe",
]
if os.environ.get("RESIN_SHARED_DIR"):
    CANDIDATES.insert(1, os.path.join(os.environ["RESIN_SHARED_DIR"], "tools", "UVtoolsCmd.exe"))
CANDIDATES.append(shutil.which("UVtoolsCmd") or "")

# The unit glyph after "px" (2/3) arrives mangled depending on the console code page, so it is
# not used: a layer RANGE ("16-89  (74)") marks a volume issue, a single index an area issue.
LINE = re.compile(r"^(\w+), (\d+)(?:-(\d+))?\s*(?:\(\d+\))?, (\d+)px\S*, "
                  r"\{X=(-?\d+),Y=(-?\d+),Width=(\d+),Height=(\d+)\}")

STRUCTURAL = {"EmptyLayer", "PrintHeight", "TouchingBound"}

WRITE_COMMANDS = {"set-properties", "convert", "copy-parameters", "set-preview", "set-thumbnail",
                  "run", "set-thumbnail"}


def uvtools_cmd() -> str:
    for candidate in CANDIDATES:
        if candidate and os.path.isfile(candidate):
            return os.path.abspath(candidate)
    raise FileNotFoundError("UVtoolsCmd not found - install UVtools (github.com/sn4k3/UVtools) "
                            "or set UVTOOLS_CMD")


def uvtools_version() -> dict:
    """CLI and engine versions, so a report can name what produced it."""
    out = {}
    for flag, key in (("--version", "cli"), ("--core-version", "core")):
        try:
            p = subprocess.run([uvtools_cmd(), flag], capture_output=True, timeout=60,
                               encoding="utf-8", errors="replace")
            out[key] = (p.stdout or "").strip()
        except Exception as exc:            # noqa: BLE001 - reported, not raised
            out[key] = "error: %s" % exc
    return out


def sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _cpu_limit_env(cpu_cores):
    """Return a child environment limiting UVtools' .NET worker pool.

    UVtools 7.2.4 has no --threads option, but it runs on .NET 11, which honors
    DOTNET_PROCESSOR_COUNT.  None/0 keeps UVtools' own default (all processors).
    """
    if cpu_cores is None or cpu_cores == 0:
        return None
    if isinstance(cpu_cores, bool) or not isinstance(cpu_cores, int):
        raise ValueError("cpu_cores must be a non-negative integer (0 = unlimited)")
    if cpu_cores < 0:
        raise ValueError("cpu_cores must be a non-negative integer (0 = unlimited)")
    available = os.cpu_count() or cpu_cores
    effective = max(1, min(cpu_cores, available))
    env = os.environ.copy()
    env["DOTNET_PROCESSOR_COUNT"] = str(effective)
    return env


def _run(args, timeout, cpu_cores=None):
    if args[0] in WRITE_COMMANDS:
        raise ValueError("refusing a write command in diagnostic mode: %s" % args[0])
    p = subprocess.run([uvtools_cmd(), "--no-progress", *args], capture_output=True, timeout=timeout,
                       encoding="utf-8", errors="replace", env=_cpu_limit_env(cpu_cores))
    if p.returncode != 0:
        raise RuntimeError("UVtoolsCmd %s failed (%d): %s"
                           % (args[0], p.returncode, (p.stderr or p.stdout)[-800:]))
    return p.stdout


def properties(path: str, timeout: int = 300, cpu_cores=None) -> dict:
    out = _run(["print-properties", path], timeout, cpu_cores=cpu_cores)
    want = ("ResolutionX", "ResolutionY", "DisplayWidth", "DisplayHeight", "LayerHeight",
            "LayerCount", "MachineName")
    props = {}
    for line in out.splitlines():
        m = re.match(r"^(\w+): (.*)$", line.strip())
        if m and m.group(1) in want and m.group(1) not in props:
            props[m.group(1)] = m.group(2).strip()
    for key in ("ResolutionX", "ResolutionY", "LayerCount"):
        props[key] = int(props[key])
    for key in ("DisplayWidth", "DisplayHeight", "LayerHeight"):
        props[key] = float(re.sub(r"[^0-9.]", "", props[key]))
    props["MachineName"] = props.get("MachineName", "")
    return props


def parse_issues(text: str):
    """Issue lines after the 'Issues: N' header.

    Lines with a pixel area/volume and a bounding box become full rows; any other issue line
    (EmptyLayer, PrintHeight, TouchingBound variants) is kept verbatim so nothing is dropped.
    """
    rows, other, started = [], [], False
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("Issues:"):
            started = True
            continue
        if not started or not s:
            continue
        m = LINE.match(s)
        if m:
            t, l0, l1, px, x, y, w, h = m.groups()
            rows.append(dict(type=t, l0=int(l0), l1=int(l1 or l0), px=int(px), volume=l1 is not None,
                             x=int(x), y=int(y), w=int(w), h=int(h)))
        else:
            other.append({"type": s.split(",")[0], "raw": s})
    return rows, other


def summarize(rows, props, raft_mm=1.0, cup_warn_mm3=5.0, trap_warn_mm3=5.0, island_warn_mm2=0.05,
              top=10, raft_pocket_max_mm3=40.0) -> dict:
    sx = props["DisplayWidth"] / props["ResolutionX"]
    sy = props["DisplayHeight"] / props["ResolutionY"]
    lh = props["LayerHeight"]
    warn_at = {"SuctionCup": cup_warn_mm3, "ResinTrap": trap_warn_mm3, "Island": island_warn_mm2}
    out = {"file_layers": props["LayerCount"], "height_mm": round(props["LayerCount"] * lh, 2),
           "pixel_mm": [round(sx, 4), round(sy, 4)], "raft_mm": raft_mm, "by_type": {},
           "flagged": []}
    for r in rows:
        r["z_mm"] = [round(r["l0"] * lh, 2), round((r["l1"] + 1) * lh, 2)]
        r["xy_mm"] = [round(r["x"] * sx, 1), round(r["y"] * sy, 1)]
        r["size_mm"] = [round(r["w"] * sx, 2), round(r["h"] * sy, 2)]
        r["amount"] = round(r["px"] * sx * sy * (lh if r["volume"] else 1.0), 4)
        r["unit"] = "mm3" if r["volume"] else "mm2"
        r["zone"] = "raft" if (r["l1"] + 1) * lh <= raft_mm else "model"
        if r["zone"] == "model":
            r["flag"] = r["type"] in warn_at and r["amount"] >= warn_at[r["type"]]
        else:
            r["flag"] = r["type"] == "SuctionCup" and r["amount"] > raft_pocket_max_mm3
    for t in sorted({r["type"] for r in rows}):
        g = [r for r in rows if r["type"] == t]
        m = [r for r in g if r["zone"] == "model"]
        out["by_type"][t] = {"total": len(g), "raft_zone": len(g) - len(m), "model_zone": len(m),
                             "model_largest": max((r["amount"] for r in m), default=0.0),
                             "raft_largest": max((r["amount"] for r in g if r["zone"] == "raft"),
                                                 default=0.0),
                             "flagged": sum(r["flag"] for r in g)}
    fl = sorted((r for r in rows if r["flag"]), key=lambda r: -r["amount"])
    out["flagged"] = [{k: r[k] for k in ("type", "zone", "z_mm", "xy_mm", "size_mm", "amount", "unit")}
                      for r in fl[:top]]
    out["thresholds"] = {"suction_cup_mm3": cup_warn_mm3, "resin_trap_mm3": trap_warn_mm3,
                         "island_mm2": island_warn_mm2, "raft_pocket_max_mm3": raft_pocket_max_mm3}
    out["verdict"] = "WARN" if fl else "PASS"
    return out


def check(path: str, raft_mm=1.0, cup_warn_mm3=5.0, trap_warn_mm3=5.0, island_warn_mm2=0.05,
          timeout=1800, raft_pocket_max_mm3=40.0, cpu_cores=4) -> dict:
    """Run UVtools on a sliced file; return the mm-converted, raft/model-split summary.

    The file is hashed before and after: a diagnostic that changed the original is a failure of
    this function, not a footnote.  cpu_cores limits UVtools' .NET worker pool (default 4
    logical processors; 0 lets UVtools use all available processors).
    """
    path = os.path.abspath(path)
    if not os.path.isfile(path):
        raise FileNotFoundError(path)
    limit_env = _cpu_limit_env(cpu_cores)
    effective_cores = int(limit_env["DOTNET_PROCESSOR_COUNT"]) if limit_env else None
    before = sha256(path)
    props = properties(path, cpu_cores=cpu_cores)
    text = _run(["print-issues", path, "-i", "-r", "-s", "-p", "-e", "-t"], timeout,
                cpu_cores=cpu_cores)
    rows, other = parse_issues(text)
    m = re.search(r"Issues: (\d+)", text)
    reported = int(m.group(1)) if m else None
    if reported is None or reported != len(rows) + len(other):
        raise RuntimeError("parsed %d issue lines but UVtools reported %s - output format changed?"
                           % (len(rows) + len(other), reported))
    s = summarize(rows, props, raft_mm, cup_warn_mm3, trap_warn_mm3, island_warn_mm2,
                  raft_pocket_max_mm3=raft_pocket_max_mm3)
    # Structural findings (empty layers, print height, touching bounds) are not threshold issues:
    # they say the job itself is shaped wrong, so they always reach the report and force a WARN.
    structural = [dict(r) for r in rows if r["type"] in STRUCTURAL]
    structural += [o for o in other if o["type"] in STRUCTURAL]
    if structural:
        s["structural"] = structural[:40]
        s["verdict"] = "WARN"
    if other:
        s["other_issues"] = other[:20]
        s["verdict"] = "WARN"
    after = sha256(path)
    s.update({"file": path, "machine": props.get("MachineName"), "issues_reported": reported,
              "sha256_before": before, "sha256_after": after, "unchanged": before == after,
              "cpu_cores": effective_cores, "uvtools": uvtools_version()})
    if not s["unchanged"]:
        s["verdict"] = "FAIL"
        s["warnings"] = ["UVtools changed the input file - the original is no longer intact"]
    return s


if __name__ == "__main__":
    import sys

    print(json.dumps(check(sys.argv[1]), indent=1, ensure_ascii=False))
