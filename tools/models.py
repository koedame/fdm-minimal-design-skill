"""
Check and export the models in models/ (the directory format is described in models/README.md).

  python tools/models.py check                       # every model
  python tools/models.py check 001_pen_cup
  python tools/models.py export --out build/models   # STL (print + assembled), STEP, _colors.json

`check` exits with 1 if any model has a problem, and prints every problem it found.
"""
import argparse
import contextlib
import importlib.util
import io
import json
import multiprocessing
import re
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MODELS_DIR = ROOT / "models"
SCRIPTS = ROOT / "skills" / "fdm-minimal-design" / "scripts"
sys.path.insert(0, str(SCRIPTS))
import fdm_samples   # noqa: E402
import verify        # noqa: E402

ID_RE = re.compile(r"^\d{3}_[a-z0-9]+(?:_[a-z0-9]+)*$")
REQUIRED_FILES = ("design.py", "rationale.md", "model.json", "preview.png")
RATIONALE_SECTIONS = ("## Dimensions", "## Parts", "## Review")
# The look-alike check in rationale.md describes products by kind ("a radio", "a calculator"), never by model
# number (brand names are kept out by tests/test_naming.py): the models must not read as copies of a named product.
MODEL_NUMBER = re.compile(r"\b(?:SK|ET|TP|RT|KF|TG|BC|AB)\s?\d+\b|\bBC and AB\b")
SIZE_TOLERANCE = 0.5
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
FIELDS = {   # field: (type, check on the value or None)
    "id": (str, None),
    "title": (str, lambda v: v.strip() != ""),
    "summary": (str, lambda v: v.strip() != ""),
    "based_on": (list, lambda v: all(isinstance(s, str) for s in v)),
    "size_mm": (list, lambda v: len(v) == 3 and all(isinstance(x, (int, float)) and x > 0 for x in v)),
    "parts": (list, lambda v: len(v) > 0 and all(isinstance(p, dict) for p in v)),
    "mechanisms": (list, lambda v: all(isinstance(s, str) for s in v)),
    "tags": (list, lambda v: all(isinstance(s, str) for s in v)),
    "printed": (bool, None),
    "license": (str, lambda v: v == "CC-BY-4.0"),
}
PART_FIELDS = {"name": str, "qty": int, "orientation": str, "material": str}
OPTIONAL_FIELDS = ("view", "motions", "viewer")    # checked in check_view, check_motions and check_viewer
NUMBER = (int, float)


def numbers(v, n=None):
    return (isinstance(v, list) and (n is None or len(v) == n)
            and all(isinstance(x, NUMBER) and not isinstance(x, bool) for x in v))


def check_view(view):
    if not isinstance(view, dict) or set(view) - {"direction", "zoom"} or not numbers(view.get("direction"), 3):
        return ["model.json: 'view' must be {\"direction\": [x, y, z]} with an optional \"zoom\" number"]
    zoom = view.get("zoom")
    if zoom is not None and not (isinstance(zoom, NUMBER) and not isinstance(zoom, bool) and zoom > 0):
        return ["model.json: view.zoom must be a positive number"]
    return []


def check_viewer(viewer):
    """The mesh tolerances of the 3D viewer (viewer.mesh_tolerances): one or both, each a positive number."""
    keys = {"tolerance", "angular_tolerance"}
    if not isinstance(viewer, dict) or not viewer or set(viewer) - keys:
        return ['model.json: \'viewer\' must be {"tolerance": mm, "angular_tolerance": rad} with one or both']
    return [f"model.json: viewer.{k} must be a positive number" for k, v in sorted(viewer.items())
            if not (isinstance(v, NUMBER) and not isinstance(v, bool) and v > 0)]


def check_motions(motions):
    """The shape of each motion (verify.motion_check); the part names are checked against design.py later."""
    if not isinstance(motions, list):
        return ["model.json: 'motions' must be a list"]
    problems = []
    for i, m in enumerate(motions):
        where = f"model.json: motions[{i}]"
        if not isinstance(m, dict):
            problems.append(f"{where} must be an object")
            continue
        unknown = set(m) - {"part", "against", "hinge", "slide", "free", "stop", "snap"}
        if unknown:
            problems.append(f"{where} has unknown fields: {', '.join(sorted(unknown))}")
        for f in ("part", "against"):
            if not isinstance(m.get(f), str):
                problems.append(f"{where}.{f} must be a part name")
        if ("hinge" in m) == ("slide" in m):
            problems.append(f"{where} needs either 'hinge' (two points on the axis) or 'slide' (a direction)")
        elif "hinge" in m and not (isinstance(m["hinge"], list) and len(m["hinge"]) == 2
                                   and all(numbers(p, 3) for p in m["hinge"]) and m["hinge"][0] != m["hinge"][1]):
            problems.append(f"{where}.hinge must be two different points [[x, y, z], [x, y, z]]")
        elif "slide" in m and not (numbers(m["slide"], 3) and any(m["slide"])):
            problems.append(f"{where}.slide must be a direction [dx, dy, dz]")
        for f in ("free", "stop"):
            if f in m and not numbers(m[f]):
                problems.append(f"{where}.{f} must be a list of positions")
        snap = m.get("snap")
        if snap is not None and not (isinstance(snap, dict) and set(snap) == {"at", "max_mm3"} and numbers(snap["at"])
                                     and isinstance(snap["max_mm3"], NUMBER) and snap["max_mm3"] > 0):
            problems.append(f'{where}.snap must be {{"at": [positions], "max_mm3": number}}')
        if not any(m.get(f) for f in ("free", "stop")) and not (isinstance(snap, dict) and snap.get("at")):
            problems.append(f"{where} has no position to check (free, stop or snap)")
    return problems


def model_dirs(models_dir, ids=None):
    dirs = sorted(p for p in Path(models_dir).iterdir() if p.is_dir() and not p.name.startswith((".", "_")))
    if ids:
        known = {d.name for d in dirs}
        missing = [i for i in ids if i not in known]
        if missing:
            raise SystemExit(f"no such model: {', '.join(missing)}")
        dirs = [d for d in dirs if d.name in ids]
    return dirs


def load_design(model_dir):
    spec = importlib.util.spec_from_file_location(f"model_{model_dir.name}", model_dir / "design.py")
    spec.loader.exec_module(importlib.util.module_from_spec(spec))


def check_metadata(model_dir, meta):
    problems = []
    for field, (typ, ok) in FIELDS.items():
        if field not in meta:
            problems.append(f"model.json: missing field '{field}'")
        elif not isinstance(meta[field], typ) or (typ is not bool and isinstance(meta[field], bool)):
            problems.append(f"model.json: '{field}' must be {typ.__name__}")
        elif ok and not ok(meta[field]):
            problems.append(f"model.json: '{field}' has an invalid value: {meta[field]!r}")
    for field in sorted(set(meta) - set(FIELDS) - set(OPTIONAL_FIELDS)):
        problems.append(f"model.json: unknown field '{field}'")
    if "view" in meta:
        problems += check_view(meta["view"])
    if "motions" in meta:
        problems += check_motions(meta["motions"])
    if "viewer" in meta:
        problems += check_viewer(meta["viewer"])
    if meta.get("id") != model_dir.name:
        problems.append(f"model.json: id {meta.get('id')!r} does not match the directory name {model_dir.name!r}")
    for s in meta.get("based_on", []) if isinstance(meta.get("based_on"), list) else []:
        if s not in fdm_samples.SAMPLES or ID_RE.match(str(s)):
            problems.append(f"model.json: based_on {s!r} is not one of the skill's samples")
    for i, p in enumerate(meta.get("parts", []) if isinstance(meta.get("parts"), list) else []):
        if not isinstance(p, dict):
            continue
        for field, typ in PART_FIELDS.items():
            if not isinstance(p.get(field), typ) or isinstance(p.get(field), bool):
                problems.append(f"model.json: parts[{i}].{field} must be {typ.__name__}")
        if isinstance(p.get("qty"), int) and p["qty"] < 1:
            problems.append(f"model.json: parts[{i}].qty must be 1 or more")
        if "ref" in p and not isinstance(p["ref"], bool):
            problems.append(f"model.json: parts[{i}].ref must be true or false")
    return problems


def check_against_design(model_dir, meta, parts):
    problems = []
    declared = {p.get("name"): p.get("qty") for p in meta.get("parts", []) if isinstance(p, dict)}
    built = {name: p.qty for name, p in parts.items()}
    for name in sorted(set(built) - set(declared)):
        problems.append(f"model.json: part '{name}' is in design.py but not in parts")
    for name in sorted(set(declared) - set(built)):
        problems.append(f"model.json: part '{name}' is in parts but not in design.py")
    for name in sorted(set(built) & set(declared)):
        if declared[name] != built[name]:
            problems.append(f"model.json: part '{name}' qty {declared[name]} but design.py makes {built[name]}")
    bought = {p.get("name"): p.get("ref", False) for p in meta.get("parts", []) if isinstance(p, dict)}
    for name in sorted(set(built) & set(bought)):
        if bought[name] != parts[name].ref:
            problems.append(f"model.json: part '{name}' " + ("is marked ref but design.py prints it" if bought[name]
                            else "is a bought part in design.py (ref=True) but has no \"ref\": true"))
    motions = meta.get("motions")
    for i, m in enumerate(motions if isinstance(motions, list) else []):
        for f in ("part", "against"):
            if isinstance(m, dict) and isinstance(m.get(f), str) and m[f] not in parts:
                problems.append(f"model.json: motions[{i}].{f} '{m[f]}' is not a part in design.py")
    size = meta.get("size_mm")
    if isinstance(size, list) and len(size) == 3:
        boxes = [p.asm.val().BoundingBox() for p in parts.values()]
        actual = (max(b.xmax for b in boxes) - min(b.xmin for b in boxes),
                  max(b.ymax for b in boxes) - min(b.ymin for b in boxes),
                  max(b.zmax for b in boxes) - min(b.zmin for b in boxes))
        if any(abs(a - s) > SIZE_TOLERANCE for a, s in zip(actual, size)):
            got = " x ".join(f"{a:.1f}" for a in actual)
            problems.append(f"model.json: size_mm {size} but the assembled model measures {got}")
    return problems


def check_model(model_dir, bed=256.0):
    """Return the list of problems found in one model directory (empty when it passes)."""
    if not ID_RE.match(model_dir.name):
        return [f"directory name {model_dir.name!r} is not NNN_slug (three digits, lowercase snake_case)"]
    problems = [f"missing file: {f}" for f in REQUIRED_FILES if not (model_dir / f).is_file()]
    if problems:
        return problems
    try:
        meta = json.loads((model_dir / "model.json").read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        return [f"model.json: not valid JSON ({e})"]
    if not isinstance(meta, dict):
        return ["model.json: must be a JSON object"]
    problems += check_metadata(model_dir, meta)
    rationale = (model_dir / "rationale.md").read_text(encoding="utf-8")
    positions = [rationale.find(s) for s in RATIONALE_SECTIONS]
    if -1 in positions or positions != sorted(positions):
        problems.append(f"rationale.md: needs the sections {', '.join(RATIONALE_SECTIONS)} in this order")
    named = sorted({m.group(0) for m in MODEL_NUMBER.finditer(rationale)})
    if named:
        problems.append(f"rationale.md: names a product model number ({', '.join(named)}); "
                        "describe compared products by kind")
    if (model_dir / "preview.png").read_bytes()[:8] != PNG_MAGIC:
        problems.append("preview.png: not a PNG file")

    load_design(model_dir)
    if model_dir.name not in fdm_samples.SAMPLES:
        problems.append(f"design.py: does not register SAMPLES[{model_dir.name!r}]")
        return problems
    parts = fdm_samples.SAMPLES[model_dir.name]()
    problems += check_against_design(model_dir, meta, parts)
    # the motions are swept only when they are well formed; the other checks of verify.py run anyway
    motions = [] if any("motions" in p for p in problems) else meta.get("motions", [])
    if not verify.check(model_dir.name, bed, motions):
        problems.append("verify.py: needs attention (see its output above)")
    return problems


def check_quietly(args):
    """check_model in a worker process: returns verify.py's output with the problems, to be printed in order."""
    model_dir, bed = args
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        problems = check_model(Path(model_dir), bed)
    return out.getvalue(), problems


def cmd_check(a):
    failed = 0
    dirs = model_dirs(a.models_dir, a.ids)
    jobs = [(str(d), a.bed) for d in dirs]
    if len(dirs) > 1 and a.workers != 1:
        # each model builds its own geometry, so they check side by side; spawn, not fork (OCC and VTK run threads)
        with ProcessPoolExecutor(max_workers=a.workers, mp_context=multiprocessing.get_context("spawn")) as pool:
            results = pool.map(check_quietly, jobs)
            failed = report(dirs, results)
    else:
        failed = report(dirs, map(check_quietly, jobs))
    print(f"{len(dirs) - failed} of {len(dirs)} models passed")
    return 1 if failed else 0


def report(dirs, results):
    """Print each model's output and verdict in directory order as the results come in; return the number that failed."""
    failed = 0
    for d, (output, problems) in zip(dirs, results):
        print(output, end="")
        print(f"{d.name}: {'OK' if not problems else 'FAILED'}", flush=True)
        for p in problems:
            print(f"  - {p}")
        failed += bool(problems)
    return failed


def cmd_export(a):
    dirs = model_dirs(a.models_dir, a.ids)
    for d in dirs:
        load_design(d)
    Path(a.out).mkdir(parents=True, exist_ok=True)
    fdm_samples.export(a.out, [d.name for d in dirs])
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    ap.add_argument("--models-dir", default=str(MODELS_DIR), help=argparse.SUPPRESS)
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check", help="check model directories and run verify.py on each")
    c.add_argument("ids", nargs="*")
    c.add_argument("--bed", type=float, default=256.0, help="bed size in mm (cube)")
    c.add_argument("--workers", type=int, default=None, help="processes (default: one per CPU)")
    e = sub.add_parser("export", help="write STL, STEP and _colors.json for each model")
    e.add_argument("ids", nargs="*")
    e.add_argument("--out", default=str(ROOT / "build" / "models"))
    a = ap.parse_args(argv)
    return cmd_check(a) if a.cmd == "check" else cmd_export(a)


if __name__ == "__main__":
    sys.exit(main())
