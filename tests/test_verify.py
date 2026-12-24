import sys

import cadquery as cq
import pytest

import models
from conftest import ROOT

sys.path.insert(0, str(ROOT / "skills" / "fdm-minimal-design" / "scripts"))
import fdm_samples as fs   # noqa: E402
import verify              # noqa: E402

BASE = fs.box(-20, 20, -20, 20, 0, 10)


def slider_parts():
    """A block on a base plate, with a wall at x 20..24 that stops it after 10 mm of travel to +X."""
    base = fs.box(-20, 24, -20, 20, 0, 10).union(fs.box(20, 24, -20, 20, 10, 20))
    block = fs.box(-10, 10, -10, 10, 10, 20)
    return {"base": fs.Part(base, base, fs.OFF), "block": fs.Part(block, block, fs.OFF)}


def results(parts, motion):
    return {pos: (want, ok) for pos, _, want, ok, _ in verify.motion_check(parts, motion)}


def test_when_a_slide_reaches_the_wall_the_stop_is_proven_and_before_it_the_part_is_free():
    motion = {"part": "block", "against": "base", "slide": [1, 0, 0], "free": [0, 9.9], "stop": [10.5]}
    assert results(slider_parts(), motion) == {0: ("free", True), 9.9: ("free", True), 10.5: ("stop", True)}


def test_when_a_stop_is_expected_where_the_part_is_still_free_the_position_fails():
    motion = {"part": "block", "against": "base", "slide": [2, 0, 0], "stop": [5]}   # the direction is normalised
    assert results(slider_parts(), motion) == {5: ("stop", False)}


def test_when_a_snap_overlaps_within_its_limit_it_passes_and_beyond_it_fails():
    parts = slider_parts()
    # at 10.1 the block enters the wall by 0.1 x 20 x 10 = 20 mm3
    assert results(parts, {"part": "block", "against": "base", "slide": [1, 0, 0],
                           "snap": {"at": [10.1], "max_mm3": 25}}) == {10.1: ("snap", True)}
    assert results(parts, {"part": "block", "against": "base", "slide": [1, 0, 0],
                           "snap": {"at": [10.1], "max_mm3": 15}}) == {10.1: ("snap", False)}


def test_when_a_hinge_turns_a_flap_into_the_base_the_overlap_is_found():
    flap = fs.box(-20, 20, 10, 12, 10, 40)            # stands on the back edge of the base, axis along X at y 12, z 10
    parts = {"base": fs.Part(BASE, BASE, fs.OFF), "flap": fs.Part(flap, flap, fs.OFF)}
    motion = {"part": "flap", "against": "base", "hinge": [[0, 12, 10], [1, 12, 10]], "free": [-90], "stop": [90]}
    assert results(parts, motion) == {-90: ("free", True), 90: ("stop", True)}



def exit_code_of_verify(monkeypatch, *argv):
    monkeypatch.setattr(sys, "argv", ["verify.py", *argv])
    with pytest.raises(SystemExit) as ended:
        verify.main()
    return ended.value.code


def test_when_a_sample_has_recorded_motions_verify_sweeps_them_by_name_and_fails_on_a_stop_that_does_not_catch(
        monkeypatch, capsys):
    monkeypatch.setitem(fs.SAMPLES, "_test_slider", slider_parts)
    monkeypatch.setitem(fs.SAMPLE_MOTIONS, "_test_slider",
                        [{"part": "block", "against": "base", "slide": [1, 0, 0], "stop": [5]}])
    assert exit_code_of_verify(monkeypatch, "_test_slider") == 1
    assert "block against base +5 mm: overlap 0.000 mm3, expected stop  <-- CHECK" in capsys.readouterr().out


def test_when_the_recorded_motions_of_a_sample_hold_verify_exits_with_0(monkeypatch, capsys):
    monkeypatch.setitem(fs.SAMPLES, "_test_slider", slider_parts)
    monkeypatch.setitem(fs.SAMPLE_MOTIONS, "_test_slider",
                        [{"part": "block", "against": "base", "slide": [1, 0, 0], "free": [0, 9.9], "stop": [10.5]}])
    assert exit_code_of_verify(monkeypatch, "_test_slider") == 0
    assert "block against base +10.5 mm: overlap" in capsys.readouterr().out


@pytest.mark.parametrize("name", sorted(fs.SAMPLE_MOTIONS))
def test_when_a_sample_records_motions_they_have_the_model_json_shape_and_name_parts_the_sample_builds(name):
    assert name in fs.SAMPLES
    assert models.check_motions(fs.SAMPLE_MOTIONS[name]) == []
    named = {p for m in fs.SAMPLE_MOTIONS[name] for p in (m["part"], m["against"])}
    assert named <= set(fs.SAMPLES[name]())

class _Box:
    def __init__(self, x0, x1):
        self.xmin, self.xmax, self.ymin, self.ymax, self.zmin, self.zmax = x0, x1, 0, 10, 0, 10


class _Vol:
    """A shape that knows only its volume, its bounding box (0..10 in X unless given) and what intersect and cut return."""
    def __init__(self, vol, inter=None, rest=None, box=(0, 10)):
        self.vol, self.inter, self.rest, self.box = vol, inter, rest, _Box(*box)

    def Volume(self):
        return self.vol

    def BoundingBox(self):
        return self.box

    def intersect(self, other):
        return self.inter

    def cut(self, other):
        return self.rest


def test_when_intersect_returns_nothing_for_shapes_that_overlap_the_cut_finds_the_overlap_and_says_they_disagree():
    # what OCCT did on a lid turned 1 deg into its base: intersect empty, but the cut took 519 mm3 off the base
    base = _Vol(1000.0, rest=_Vol(481.0))
    lid = _Vol(800.0, inter=_Vol(0.0))
    vol, note = verify.overlap(lid, base)
    assert vol == 519.0
    assert "intersect 0.000 mm3 but cut 519.000 mm3" in note


def test_when_intersect_returns_only_part_of_an_overlap_the_larger_cut_is_taken():
    # model 077 with the lid turned 1 deg into the base: intersect 13.049 mm3, cut 1029.515 mm3
    base = _Vol(68453.202, rest=_Vol(68453.202 - 1029.515))
    lid = _Vol(81964.513, inter=_Vol(13.049))
    vol, note = verify.overlap(lid, base)
    assert vol == 68453.202 - (68453.202 - 1029.515)
    assert "disagree" in note


def test_when_intersect_returns_a_whole_part_for_a_small_overlap_the_larger_is_taken_and_the_note_says_so():
    # a missed collision is worse than a false one: the larger stays, and the note points at the contact to look at
    base = _Vol(1000.0, rest=_Vol(980.0))
    lid = _Vol(800.0, inter=_Vol(800.0))
    vol, note = verify.overlap(lid, base)
    assert vol == 800.0
    assert "intersect 800.000 mm3 but cut 20.000 mm3" in note


def test_when_the_two_measures_agree_within_the_numerical_noise_the_intersect_is_taken_without_a_note():
    # 58.314 against 58.286 on a 43 cm3 part (model 049): the volumes are integrated numerically
    base = _Vol(43148.738, rest=_Vol(43148.738 - 58.286))
    lid = _Vol(9279.362, inter=_Vol(58.314))
    assert verify.overlap(lid, base) == (58.314, "")


def test_when_the_intersect_finds_nothing_and_only_one_cut_loses_a_sliver_within_the_noise_there_is_no_overlap():
    """Model 049 on an arm64 machine: body and lid in place, intersect 0, the lid cut by the body loses 0.019 mm3
    (within 1e-5 of its 9291 mm3), the body cut by the lid loses nothing."""
    body = _Vol(43148.739, inter=_Vol(0.0), rest=_Vol(43148.739 + 0.001))
    lid = _Vol(9291.507, rest=_Vol(9291.507 - 0.019))
    vol, note = verify.overlap(body, lid)
    assert vol <= verify.CLASH
    assert note == ""


def test_when_the_intersect_misses_a_small_overlap_that_both_cuts_see_the_overlap_is_kept():
    body = _Vol(43148.739, inter=_Vol(0.0), rest=_Vol(43148.739 - 0.05))
    lid = _Vol(9291.507, rest=_Vol(9291.507 - 0.05))
    vol, note = verify.overlap(body, lid)
    assert vol == pytest.approx(0.05)
    assert note == ""


def test_when_the_bounding_boxes_are_apart_the_overlap_is_zero_without_a_boolean():
    base = _Vol(1000.0, box=(0, 10))
    lid = _Vol(800.0, box=(10.5, 20))                  # intersect and cut would return None and fail
    assert verify.overlap(lid, base) == (0.0, "")


def test_when_the_two_measures_disagree_verify_prints_both_with_the_interference(capsys, monkeypatch):
    monkeypatch.setattr(verify, "overlap", lambda a, b: (519.0, "intersect 0.000 mm3 but cut 519.000 mm3: disagree"))
    fs.SAMPLES["_test_disagree"] = lambda: {"base": fs.Part(BASE, BASE, fs.OFF), "lid": fs.Part(BASE, BASE, fs.OFF)}
    try:
        assert verify.check("_test_disagree", 256) is False
        assert "base x lid: 519.000 mm3 (intersect 0.000 mm3 but cut 519.000 mm3: disagree)" in capsys.readouterr().out
    finally:
        del fs.SAMPLES["_test_disagree"]


def test_when_copies_of_a_part_touch_and_are_unioned_verify_reports_them_fused(capsys):
    one = fs.box(0, 10, 0, 10, 0, 5)
    fused = one.union(one.translate((0, 0, 5)))
    fs.SAMPLES["_test_fused"] = lambda: {"disc": fs.Part(fused, one, fs.OFF, qty=2)}
    fs.SAMPLES["_test_copies"] = lambda: {"disc": fs.Part(fs.copies([one, one.translate((0, 0, 5))]), one, fs.OFF, qty=2)}
    try:
        assert verify.check("_test_fused", 256) is False
        assert "copies fused in a union" in capsys.readouterr().out
        assert verify.check("_test_copies", 256) is True
    finally:
        del fs.SAMPLES["_test_fused"], fs.SAMPLES["_test_copies"]


def test_when_a_feature_of_a_part_does_not_touch_it_verify_reports_a_loose_piece(capsys):
    block = fs.box(0, 10, 0, 10, 0, 5)
    loose = block.union(fs.box(10.5, 14, 0, 10, 0, 5))    # a ledge 0.5 short of the block
    fs.SAMPLES["_test_loose"] = lambda: {"rail": fs.Part(loose, loose, fs.OFF)}
    fs.SAMPLES["_test_joined"] = lambda: {"rail": fs.Part(block.union(fs.box(9.5, 14, 0, 10, 0, 5)), block, fs.OFF)}
    try:
        assert verify.check("_test_loose", 256) is False
        assert "2 separate solids" in capsys.readouterr().out
        assert verify.check("_test_joined", 256) is True
    finally:
        del fs.SAMPLES["_test_loose"], fs.SAMPLES["_test_joined"]


def test_when_a_part_is_bought_it_is_checked_for_interference_but_not_as_a_print(capsys):
    pin = fs.cyl(1.5, 5, 10)                           # half inside the base
    fs.SAMPLES["_test_ref"] = lambda: {"base": fs.Part(BASE, BASE, fs.OFF), "pin": fs.Part(pin, None, fs.DARK, ref=True)}
    try:
        assert verify.check("_test_ref", 256) is False
        out = capsys.readouterr().out
        assert "pin                    valid=True bought part, not printed" in out
        assert "base x pin:" in out
    finally:
        del fs.SAMPLES["_test_ref"]


def test_when_a_shape_is_put_on_a_vertical_slope_its_local_z_points_to_the_front_and_y_up():
    plate = fs.box(-5, 5, 0, 20, 0, 1)                 # local: 20 up the face, 1 out of it
    bb = fs.on_slope(plate, 90, (0, -30, 10)).val().BoundingBox()
    assert (round(bb.ymin, 6), round(bb.ymax, 6), round(bb.zmin, 6), round(bb.zmax, 6)) == (-31, -30, 10, 30)


def chamfered_u():
    """A U lying on its end, both end chamfers meeting the chamfered top edges: the corners become spline faces whose
    control points reach 0.04 mm below the end face, so OCCT's bounding box is 0.04 mm too low (as in 039)."""
    body = fs.box(-12, 12, 0, 20, 0, 20)
    slot = fs.box(-9, 9, -20, 40, 4, 30).edges("|Y and <Z").fillet(6)
    u = body.cut(slot).faces(">Z").edges().chamfer(fs.CH)
    u = u.faces("<Y").edges().chamfer(fs.CH_BED).faces(">Y").edges().chamfer(fs.CH)
    return fs.rx(u, 90)


def registered(name, parts):
    fs.SAMPLES[name] = lambda: parts
    return name


def test_when_spline_faces_make_the_bounding_box_too_low_the_print_stl_still_lies_on_z_0(tmp_path, capsys):
    import trimesh
    u = chamfered_u()
    assert u.val().BoundingBox().zmin < -0.03
    name = registered("_test_u", {"u": fs.Part(u, u, fs.OFF)})
    try:
        fs.export(str(tmp_path), [name])
        assert abs(trimesh.load(tmp_path / name / "print_u.stl").bounds[0][2]) < 1e-6
        assert verify.check(name, 256) is True
        assert "<--" not in capsys.readouterr().out
    finally:
        del fs.SAMPLES[name]


def test_when_a_bump_holds_the_flat_bottom_off_the_bed_verify_reports_the_gap(capsys):
    block = fs.box(0, 20, 0, 20, 0, 5).union(fs.box(9, 10, 9, 10, -0.1, 0))
    name = registered("_test_bump", {"block": fs.Part(block, block, fs.OFF)})
    try:
        assert verify.check(name, 256) is False
        out = capsys.readouterr().out
        assert "bed_face=1mm2  <-- CHECK" in out
        assert "the largest bottom face (399 mm2) is 0.100 mm above the lowest point" in out
    finally:
        del fs.SAMPLES[name]


def test_when_a_part_lies_on_a_curved_face_verify_marks_the_small_bed_contact_without_failing(capsys):
    roller = cq.Workplane("YZ").circle(5).extrude(20)
    name = registered("_test_roller", {"roller": fs.Part(roller, roller, fs.OFF)})
    try:
        assert verify.check(name, 256) is True
        out = capsys.readouterr().out
        assert "bed_face=0mm2  <-- small bed contact" in out
        assert "the part stands on a curved face" in out
    finally:
        del fs.SAMPLES[name]


def test_when_a_flat_face_lies_on_the_bed_verify_prints_its_area_without_a_mark(capsys):
    name = registered("_test_base", {"base": fs.Part(BASE, BASE, fs.OFF)})
    try:
        assert verify.check(name, 256) is True
        out = capsys.readouterr().out
        assert "bed_face=1600mm2\n" in out
    finally:
        del fs.SAMPLES[name]


def copies_and_inlay():
    pins = fs.copies([fs.cyl(2, 10, 5, x=-10), fs.cyl(2, 10, 5, x=10)])
    dot = fs.cyl(1, 9.6, 0.4)
    return {"base": fs.Part(BASE, BASE, fs.OFF), "pin": fs.Part(pins, fs.cyl(2, 0, 5), fs.DARK, qty=2),
            "dot_inlay": fs.Part(dot, dot, fs.ACC, anchor="base")}


def test_when_a_design_is_written_to_step_every_part_reads_back_in_its_colour_each_copy_too():
    parts = copies_and_inlay()
    found = verify.written_step_colours("_test_colours", parts)
    assert len(found["pin"]) == 2
    assert verify.step_colour_problems(parts, found) == []


def test_when_a_step_file_has_no_colours_every_part_is_reported_without_one(tmp_path):
    parts = copies_and_inlay()
    asm = cq.Assembly(name="plain")
    for n, p in parts.items():
        asm.add(p.asm, name=n)
    asm.export(str(tmp_path / "plain.step"))
    problems = verify.step_colour_problems(parts, verify.step_colours(str(tmp_path / "plain.step")))
    assert problems == ["base: no colour", "pin: no colour", "dot_inlay: no colour"]


def test_when_a_colour_differs_or_a_part_is_missing_in_the_step_file_check_names_the_part_and_both_colours():
    parts = copies_and_inlay()
    found = verify.written_step_colours("_test_colours", parts)
    found["pin"] = [fs.DARK, (0.25, 0.23, 0.22)]
    del found["dot_inlay"]
    assert verify.step_colour_problems(parts, found) == [
        "pin: colour (0.230, 0.230, 0.220), (0.250, 0.230, 0.220) in the STEP file but (0.23, 0.23, 0.22) in the design",
        "dot_inlay: not in the STEP file"]
