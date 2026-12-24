"""
Numeric checks for a design (references/04_review.md, Step 4).

  python verify.py 06_radio
  python verify.py --all
  python verify.py my_lamp --module template_new_object.py --bed 220
  python verify.py 07_hinged_case --hinge "lid:base:0,32,24:1,32,24:-30,-60,-90,-110"
  python verify.py my_case --module my_case.py --slide "lid:body:1,0,0:0,20,40"

Checks
  * solid validity of every part
  * interference between parts in the assembled state (should be 0)
  * the print STL, moved as fdm_samples.export moves it, is closed (watertight) and its lowest point is on z=0
    (within the mesh tolerance: over a curved lowest point the triangles lie up to that above it)
  * the bed face in print orientation: the area of the downward flat faces at the lowest point. A flat bottom face held
    up to CH_BED above the lowest point by a bulging chamfer or fillet fails; under MIN_BED_FACE_MM2 (a part on a
    curved face or a small spot) is marked "small bed contact" and passes, since 02_rules.md 5 lets a convex visible
    face go down (the rationale then says it needs a brim). Inlays print in their parent and are not measured
  * part fits the bed (X/Y/Z extents)
  * a part with qty > 1 holds qty separate solids (copies that touch must not fuse)
  * one copy of a printed part is one solid (a feature that does not reach the part prints loose)
  * ground contact in the assembled state: width and area of the slice at z=0
  * STEP colours: the assembly STEP that export writes, read back, gives every part its colour from the design
    (within 0.01 in sRGB), on the part or on each of its solids (a part of several solids)
  * motions: a hinge (rotation) or a slide (translation) of one part against another, overlap at
    each position. --hinge and --slide expect no overlap anywhere; the motions of a sample
    (fdm_samples.SAMPLE_MOTIONS) and those in a model.json next to the --module file also say where
    a stop or a snap must touch (see motion_check)

Bought parts (Part(ref=True)) are checked for validity and interference, not as prints.
"""
import argparse
import itertools
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cadquery as cq                      # noqa: E402
import fdm_samples as fs                  # noqa: E402


def mesh_check(wp, low_corner):
    """The print STL as export() writes it, moved by the low corner of the shape (fdm_samples.print_low_corner):
    (closed, extents, z of its lowest point), or Nones without trimesh."""
    try:
        import trimesh
    except ImportError:
        return None, None, None
    with tempfile.TemporaryDirectory() as d:
        f = os.path.join(d, "p.stl")
        cq.exporters.export(wp.translate(fs.bed_shift(wp.val(), low_corner)), f,
                            tolerance=fs.STL_TOLERANCE, angularTolerance=fs.STL_ANGULAR_TOLERANCE)
        m = trimesh.load(f)
        return m.is_watertight, m.extents, float(m.bounds[0][2])


ON_BED_MM = 0.005
MIN_BED_FACE_MM2 = 30.0


def bed_faces(shape, zmin):
    """Flat area on the bed of a print-oriented shape whose lowest point is at zmin, and the largest flat face held
    just off it (zmin from fdm_samples.print_low_corner).

    Counts the planar faces that face down (normal -Z). On the bed: those within ON_BED_MM of the lowest point. Held off:
    the largest of those above it by no more than CH_BED, the bed-side chamfer; a face that close above the bottom is
    meant to lie on the bed, and what holds it off is a chamfer or a fillet that bulges below it, not a foot.
    Returns (area on the bed in mm2, (gap in mm, area in mm2) of the face held off or None)."""
    on_bed, held = 0.0, None
    for f in shape.Faces():
        if f.geomType() != "PLANE" or f.normalAt().z > -0.999:
            continue
        gap, area = f.Center().z - zmin, f.Area()
        if gap <= ON_BED_MM:
            on_bed += area
        elif gap <= fs.CH_BED and (held is None or area > held[1]):
            held = (gap, area)
    return on_bed, held


def step_colours(path):
    """The colours in a STEP file, read back as a CAD program reads them: {part name: [(r, g, b) or None, ...]} (sRGB).

    A part's colour sits on its label, or (a part of several solids: qty > 1, an inlay of dots) on each solid of it;
    then the list holds one entry per solid, None for a solid without a colour."""
    from OCP.Quantity import Quantity_Color, Quantity_TOC_sRGB
    from OCP.STEPCAFControl import STEPCAFControl_Reader
    from OCP.TCollection import TCollection_ExtendedString
    from OCP.TDataStd import TDataStd_Name
    from OCP.TDF import TDF_Label, TDF_LabelSequence
    from OCP.TDocStd import TDocStd_Document
    from OCP.XCAFDoc import XCAFDoc_ColorSurf, XCAFDoc_DocumentTool, XCAFDoc_ShapeTool

    doc = TDocStd_Document(TCollection_ExtendedString("XmlOcaf"))
    reader = STEPCAFControl_Reader()
    reader.SetColorMode(True)
    reader.SetNameMode(True)
    reader.ReadFile(path)
    reader.Transfer(doc)
    colour_tool = XCAFDoc_DocumentTool.ColorTool_s(doc.Main())

    def labels(fill, label):
        seq = TDF_LabelSequence()
        fill(label, seq)
        return [seq.Value(i) for i in range(1, seq.Length() + 1)]

    def colour(label):
        c = Quantity_Color()
        return c.Values(Quantity_TOC_sRGB) if colour_tool.GetColor_s(label, XCAFDoc_ColorSurf, c) else None

    def name(label):
        attr = TDataStd_Name()
        return attr.Get().ToExtString() if label.FindAttribute(TDataStd_Name.GetID_s(), attr) else None

    found = {}
    free = TDF_LabelSequence()
    XCAFDoc_DocumentTool.ShapeTool_s(doc.Main()).GetFreeShapes(free)
    for top in (free.Value(i) for i in range(1, free.Length() + 1)):
        for comp in labels(XCAFDoc_ShapeTool.GetComponents_s, top):
            ref = TDF_Label()
            XCAFDoc_ShapeTool.GetReferredShape_s(comp, ref)
            own = colour(comp) or colour(ref)
            subs = labels(XCAFDoc_ShapeTool.GetSubShapes_s, ref)
            found[name(comp) or name(ref)] = [own] if own or not subs else [colour(s) for s in subs]
    return found


SRGB_TOLERANCE = 0.01


def written_step_colours(name, parts):
    """The colours of the design's STEP assembly as export() writes it, read back (step_colours)."""
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, f"{name}_assembly.step")
        fs.assembly(name, parts).export(path)
        return step_colours(path)


def step_colour_problems(parts, found):
    """Each part whose colour in found (step_colours) is missing, on the part or on any of its solids, or differs from
    its colour in the design by more than SRGB_TOLERANCE in a channel."""
    problems = []
    for n, p in parts.items():
        colours = found.get(n)
        if colours is None:
            problems.append(f"{n}: not in the STEP file")
        elif None in colours:
            problems.append(f"{n}: no colour" + (f" on {colours.count(None)} of {len(colours)} solids"
                                                  if len(colours) > 1 else ""))
        elif any(max(abs(a - b) for a, b in zip(c, p.color)) > SRGB_TOLERANCE for c in colours):
            got = ", ".join(sorted({"({:.3f}, {:.3f}, {:.3f})".format(*c) for c in colours}))
            problems.append(f"{n}: colour {got} in the STEP file but {tuple(p.color)} in the design")
    return problems


def ground_contact(parts, thickness=0.05):
    slab = cq.Workplane("XY").box(5000, 5000, thickness, centered=(True, True, False)).val()
    zmin = min(p.asm.val().BoundingBox().zmin for p in parts.values())
    slab = slab.translate(cq.Vector(0, 0, zmin))
    area, boxes, narrow = 0.0, [], float("inf")
    for p in parts.values():
        s = p.asm.val().intersect(slab)
        if s.Volume() <= 1e-6:
            continue
        area += s.Volume() / thickness
        boxes.append(s.BoundingBox())
        for sol in s.Solids():                 # each separate contact patch
            b = sol.BoundingBox()
            narrow = min(narrow, min(b.xlen, b.ylen))
    if not boxes:
        return 0.0, 0.0, 0.0, 0.0
    w = max(b.xmax for b in boxes) - min(b.xmin for b in boxes)
    d = max(b.ymax for b in boxes) - min(b.ymin for b in boxes)
    return area, w, d, narrow


CLASH = 1e-3   # mm3: more overlap than this is a collision
NOISE = 1e-5   # the two measures of an overlap agree to this fraction of the part's volume (OCCT integrates volumes numerically)


def overlap(a, b):
    """Volume shared by the shapes a and b, and a note that is empty unless the two measures of it disagree.

    OCCT's intersect sometimes misses part or all of an overlap where nearly parallel faces meet (a lid turned 1 deg into
    its base: intersect 13 mm3, cut 1030 mm3; another lid: intersect 0, cut 519 mm3), and can return a whole part for
    shapes that hardly overlap. So every pair whose bounding boxes touch is measured twice, as the intersect and as what
    a cut removes from b. When they disagree by more than the numerical noise, the larger is taken (a missed collision
    is worse than a false one; a failed cut can only report too much, never too little) and the note says so.

    When they agree but only the cut sees more than CLASH, that amount is within the noise of b's volume (a lid in place
    on its jar: intersect 0, cut 0.019 mm3 of a 9291 mm3 lid on one machine, 0 on another). Then a is cut by b as well:
    a real overlap is taken off both, the noise of one boolean is not, so the smaller of the two cuts is taken."""
    ba, bb = a.BoundingBox(), b.BoundingBox()
    if (ba.xmax < bb.xmin or bb.xmax < ba.xmin or ba.ymax < bb.ymin or bb.ymax < ba.ymin
            or ba.zmax < bb.zmin or bb.zmax < ba.zmin):
        return 0.0, ""
    inter = a.intersect(b).Volume()
    cut = b.Volume() - b.cut(a).Volume()
    if abs(inter - cut) <= CLASH + NOISE * b.Volume():
        if inter > CLASH or cut <= CLASH:
            return (inter if inter > CLASH else max(inter, cut)), ""
        return max(inter, min(cut, a.Volume() - a.cut(b).Volume())), ""
    return max(inter, cut), (f"intersect {inter:.3f} mm3 but cut {cut:.3f} mm3: the two measures disagree,"
                             " the larger is taken (look at this contact)")


def parse_motion(kind, spec):
    """--hinge "moving:fixed:x1,y1,z1:x2,y2,z2:ang,..." / --slide "moving:fixed:dx,dy,dz:mm,..." as a motion."""
    f = spec.split(":")
    vec = lambda t: [float(v) for v in t.split(",")]                 # noqa: E731
    if kind == "hinge":
        return {"part": f[0], "against": f[1], "hinge": [vec(f[2]), vec(f[3])], "free": vec(f[4])}
    return {"part": f[0], "against": f[1], "slide": vec(f[2]), "free": vec(f[3])}


def moved(wp, motion, pos):
    if "hinge" in motion:
        p1, p2 = motion["hinge"]
        return wp.rotate(tuple(p1), tuple(p2), pos)
    d = motion["slide"]
    n = sum(c * c for c in d) ** 0.5
    return wp.translate(tuple(c / n * pos for c in d))


def motion_check(parts, motion):
    """Overlap of motion["part"] moved against motion["against"], with what each position expects.

    motion: {"part", "against", and "hinge": [[x1, y1, z1], [x2, y2, z2]] (two points on the axis,
    positions in degrees) or "slide": [dx, dy, dz] (positions in mm along it), from the assembled pose}
    with the positions to try:
      "free": [...]   no overlap: the part moves freely there
      "stop": [...]   overlap: a stop or end wall catches the part there (proves the limit exists)
      "snap": {"at": [...], "max_mm3": v}   a small overlap up to v: a snap or detent being pushed over
    Returns [(position, overlap, expected, ok, note)], note as from overlap().
    """
    a, b = parts[motion["part"]].asm, parts[motion["against"]].asm.val()
    snap = motion.get("snap", {})
    steps = ([(p, "free") for p in motion.get("free", [])] + [(p, "stop") for p in motion.get("stop", [])]
             + [(p, "snap") for p in snap.get("at", [])])
    out = []
    for pos, want in sorted(steps):
        vol, note = overlap(moved(a, motion, pos).val(), b)
        ok = {"free": vol <= CLASH, "stop": vol > CLASH,
              "snap": CLASH < vol <= snap.get("max_mm3", 0)}[want]
        out.append((pos, vol, want, ok, note))
    return out


def check(name, bed, motions=()):
    parts = fs.SAMPLES[name]()
    print(f"== {name}")
    ok = True
    for n, p in parts.items():
        v = p.asm.val()
        valid = v.isValid()
        if p.ref:
            flag = "" if valid else "  <-- CHECK"
            ok &= flag == ""
            print(f"  {n:22s} valid={valid} bought part, not printed{flag}")
            continue
        corner = fs.print_low_corner(p.prn.val())
        wt, ext, z0 = mesh_check(p.prn, corner)
        fits = ext is None or all(e <= bed + 1e-6 for e in ext)
        sits = z0 is None or abs(z0) <= fs.STL_TOLERANCE
        # copies that touch fuse in a union: then the tools cannot tell them apart
        fused = p.qty > 1 and len(v.Solids()) != p.qty * len(p.prn.val().Solids())
        # one printed part is one solid: a second solid is a piece that a union did not join (it prints loose);
        # an inlay (anchored to its parent) is printed into the parent and may be many dots
        loose = p.anchor is None and len(p.prn.val().Solids()) > 1
        on_bed, held = bed_faces(p.prn.val(), corner[2]) if p.anchor is None else (None, None)
        held_off = held is not None and held[1] > on_bed
        good = valid and wt in (True, None) and fits and sits and not fused and not loose and not held_off
        small = on_bed is not None and on_bed < MIN_BED_FACE_MM2
        flag = "  <-- CHECK" if not good else ("  <-- small bed contact" if small else "")
        ok &= good
        ext_s = "x".join(f"{e:.1f}" for e in ext) if ext is not None else "n/a"
        bed_s = f" bed_face={on_bed:.0f}mm2" if on_bed is not None else ""
        print(f"  {n:22s} valid={valid} watertight={wt} print_extent={ext_s} fits_bed({bed})={fits}{bed_s}{flag}")
        if not sits:
            print(f"    the lowest point of the print STL is at z={z0:.3f}, not on the bed (within {fs.STL_TOLERANCE} mm,"
                  " the mesh tolerance)")
        if held_off:
            print(f"    the largest bottom face ({held[1]:.0f} mm2) is {held[0]:.3f} mm above the lowest point: a chamfer"
                  " or fillet bulges below it, so the face does not lie on the bed")
        elif small:
            print(f"    {on_bed:.0f} mm2 of flat face on the bed (under {MIN_BED_FACE_MM2:.0f}): the part stands on"
                  + (" a curved face" if on_bed == 0 else " a small spot") + "; a convex visible face may go down"
                  " (references/02_rules.md 5), but say in the rationale that it needs a brim, or give it a flat face")
        if fused:
            print(f"    qty {p.qty} but the assembled shape has {len(v.Solids())} solid(s): copies fused in a union;"
                  " build them with fdm_samples.copies()")
        if loose:
            print(f"    the print shape has {len(p.prn.val().Solids())} separate solids: a feature does not touch the part"
                  " (it would print as a loose piece)")
    clash = []
    for a, b in itertools.combinations(parts, 2):
        if parts[a].anchor == b or parts[b].anchor == a:
            continue                       # inlay touches its parent by design
        vol, note = overlap(parts[a].asm.val(), parts[b].asm.val())
        if vol > CLASH:
            clash.append(f"{a} x {b}: {vol:.3f} mm3" + (f" ({note})" if note else ""))
    print("  interference:", "none" if not clash else "")
    for c in clash:
        print("    " + c)
    ok &= not clash
    area, w, d, narrow = ground_contact(parts)
    print(f"  ground contact (assembled, lowest z): area {area:.0f} mm2, span {w:.1f} x {d:.1f} mm, "
          f"narrowest patch {narrow:.1f} mm" + ("  <-- line contact? (ignore for wall-mounted parts)" if narrow < 5 else ""))
    colour_problems = step_colour_problems(parts, written_step_colours(name, parts))
    print("  STEP colours:", "every part as in the design" if not colour_problems else "  <-- CHECK")
    for c in colour_problems:
        print("    " + c)
    ok &= not colour_problems
    for m in motions:
        if not (m["part"] in parts and m["against"] in parts):
            print(f"  motion {m['part']} against {m['against']} skipped: the parts are not in this design")
            continue
        what, unit = ("hinge", "deg") if "hinge" in m else ("slide along ({:g}, {:g}, {:g})".format(*m["slide"]), "mm")
        for pos, vol, want, good, note in motion_check(parts, m):
            print(f"  {what} {m['part']} against {m['against']} {pos:+g} {unit}: overlap {vol:.3f} mm3, "
                  f"expected {want}" + ("" if good else "  <-- CHECK") + (f"\n    {note}" if note else ""))
            ok &= good
    print("  RESULT:", "OK" if ok else "NEEDS ATTENTION")
    return ok


def recorded_motions(name, meta):
    """The motions written down for a design: in the model.json of the --module file, else in SAMPLE_MOTIONS."""
    if name == meta.get("id"):
        return meta.get("motions", [])
    return fs.SAMPLE_MOTIONS.get(name, [])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("names", nargs="*")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--module", help="python file that registers extra designs in fdm_samples.SAMPLES "
                    "(the motions of a model.json next to it are checked too)")
    ap.add_argument("--bed", type=float, default=256.0, help="bed size in mm (cube)")
    ap.add_argument("--hinge", help='"moving:fixed:x1,y1,z1:x2,y2,z2:ang1,ang2,..." (assembly frame)')
    ap.add_argument("--slide", help='"moving:fixed:dx,dy,dz:mm1,mm2,..." (assembly frame)')
    a = ap.parse_args()
    meta = fs.load_module(a.module) if a.module else {}
    names = list(fs.SAMPLES) if a.all else a.names
    if not names:
        ap.error("give sample names or --all")
    extra = [parse_motion(k, v) for k, v in (("hinge", a.hinge), ("slide", a.slide)) if v]
    results = [check(n, a.bed, recorded_motions(n, meta) + extra) for n in names]
    sys.exit(0 if all(results) else 1)


if __name__ == "__main__":
    main()
