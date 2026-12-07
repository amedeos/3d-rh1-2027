"""Plates: bed fit, copies, colour changes in the 3MF, and plan.json."""

import json
import re
import xml.etree.ElementTree as ET
import zipfile
from itertools import combinations

import pytest
from conftest import CHARMS, MAGNETS

from rh1charms import wear
from rh1charms.charms import VARIANTS
from rh1charms.export import (
    BED,
    PLAN,
    charm_plate_name,
    counter_plate_name,
    export_all,
    gauge_plate_name,
    m600_metadata,
    max_copies,
    plate_plan,
    plates,
    single_plate_name,
    write_3mf,
)
from rh1charms.magnets import CLIP_GAUGE, GAUGE
from rh1charms.slicer import M600_ENTRY

PLATES = {1: plates(CHARMS), 6: plates(CHARMS, copies=6)}
ALL = [(n, name) for n in PLATES for name in PLATES[n]]


@pytest.mark.parametrize("n, name", ALL, ids=[f"{name}-x{n}" for n, name in ALL])
def test_plate_fits_the_bed_without_overlaps(n, name):
    objects, _, _ = PLATES[n][name]
    boxes = [part.bounding_box() for _, part, _ in objects]
    for bb in boxes:
        assert bb.min.X >= 0 and bb.min.Y >= 0 and abs(bb.min.Z) < 1e-3
        assert bb.max.X <= BED[0] and bb.max.Y <= BED[1] and bb.max.Z <= BED[2]
    for a, b in combinations(boxes, 2):
        assert a.max.X < b.min.X or b.max.X < a.min.X or a.max.Y < b.min.Y or b.max.Y < a.min.Y


@pytest.mark.parametrize("n, name", ALL, ids=[f"{name}-x{n}" for n, name in ALL])
def test_plate_is_centred_on_the_bed(n, name):
    # PrusaSlicer arranges around the middle of the bed; the plates start there too
    objects, _, _ = PLATES[n][name]
    boxes = [part.bounding_box() for _, part, _ in objects]
    x0, x1 = min(b.min.X for b in boxes), max(b.max.X for b in boxes)
    y0, y1 = min(b.min.Y for b in boxes), max(b.max.Y for b in boxes)
    assert (x0 + x1) / 2 == pytest.approx(BED[0] / 2, abs=0.5)
    assert (y0 + y1) / 2 == pytest.approx(BED[1] / 2, abs=0.5)


def test_copies_of_one_variant_share_a_plate():
    """One M600 serves the whole plate: N copies of one charm, the same N counter plates,
    one of each gauge. Every variant has its own plate (different band heights)."""
    six = PLATES[6]
    for c in CHARMS:
        objects, changes, _ = six[charm_plate_name(c, 6)]
        assert [name for name, _, _ in objects] == [f"{c.name} {k}" for k in range(1, 7)]
        assert changes == wear.colour_changes(c)
    for c in MAGNETS:
        objects, changes, _ = six[counter_plate_name(c, 6)]
        assert len(objects) == 6 and changes == []
    objects, changes, _ = six[gauge_plate_name("white")]
    assert [name for name, _, _ in objects] == [GAUGE] and changes == []
    objects, changes, _ = six[single_plate_name(CLIP_GAUGE, "white")]
    assert [name for name, _, _ in objects] == [CLIP_GAUGE] and changes == []
    assert len(six) == len(CHARMS) + len(MAGNETS) + 2


def test_plate_names_carry_the_copies():
    """A 4x and a 6x plate of one charm have their own names; a single copy keeps the plain
    name, and the gauges, which come once, never have a number."""
    c = VARIANTS["moka_magnet"]
    one, four, six = (set(plates([c], copies=n)) for n in (1, 4, 6))
    assert one == {"moka_magnet_white-red-green-black", "moka_counter_white",
                   "pocket_gauge_white"}
    assert four == {"moka_magnet_4x_white-red-green-black", "moka_counter_4x_white",
                    "pocket_gauge_white"}
    assert six == {"moka_magnet_6x_white-red-green-black", "moka_counter_6x_white",
                   "pocket_gauge_white"}
    assert charm_plate_name(c) == charm_plate_name(c, 1) == "moka_magnet_white-red-green-black"
    clip = VARIANTS["tag_one_line_clip"]
    assert set(plates([clip], copies=2)) == {"tag_one_line_clip_2x_white-red-green",
                                             single_plate_name(CLIP_GAUGE, "white")}


def _plate(folder, name, plan_entry=True):
    """A stand-in for a plate an earlier export left in folder/3mf, with its project."""
    mf = folder / "3mf"
    (mf / "projects").mkdir(parents=True, exist_ok=True)
    (mf / f"{name}.3mf").write_bytes(b"earlier")
    (mf / "projects" / f"{name}.3mf").write_bytes(b"earlier project")
    if plan_entry:
        path = mf / PLAN
        plan = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
        plan[name] = {"start": "white", "changes": [], "bridges": []}
        path.write_text(json.dumps(plan), encoding="utf-8")


def test_export_replaces_the_plates_with_other_copies(tmp_path, capsys):
    """As before the names had the number, an export of a charm replaces its plate: a 6x
    export removes the 4x plate, its project and its plan entry, so an outdated batch
    cannot stay and pass slice."""
    c = VARIANTS["tag_one_line_eyelet"]
    assert not any(export_all(tmp_path, [c], copies=4).values())
    old = "tag_one_line_eyelet_4x_white-red-green"
    (tmp_path / "3mf" / "projects").mkdir()
    (tmp_path / "3mf" / "projects" / f"{old}.3mf").write_bytes(b"project")
    capsys.readouterr()
    assert not any(export_all(tmp_path, [c], copies=6).values())
    assert f"{old}.3mf" in next(line for line in capsys.readouterr().out.splitlines()
                                if "removed" in line)
    new = "tag_one_line_eyelet_6x_white-red-green"
    plan = json.loads((tmp_path / "3mf" / PLAN).read_text(encoding="utf-8"))
    assert set(plan) == {new}
    assert {p.stem for p in (tmp_path / "3mf").glob("*.3mf")} == {new}
    assert not any((tmp_path / "3mf" / "projects").iterdir())
    with zipfile.ZipFile(tmp_path / "3mf" / f"{new}.3mf") as z:
        model = z.read("3D/3dmodel.model").decode()
    assert re.findall(r'<object [^>]*name="([^"]*)"', model) == [
        f"tag_one_line_eyelet {k}" for k in range(1, 7)]


def test_export_replaces_the_counter_plates_with_other_copies_but_not_the_gauge(tmp_path):
    c = VARIANTS["moka_magnet"]
    for name in ("moka_magnet_white-red-green-black", "moka_counter_white",
                 "moka_counter_4x_white", "pocket_gauge_white"):
        _plate(tmp_path, name)
    export_all(tmp_path, [c], copies=6)
    plan = json.loads((tmp_path / "3mf" / PLAN).read_text(encoding="utf-8"))
    names = {"moka_magnet_6x_white-red-green-black", "moka_counter_6x_white",
             "pocket_gauge_white"}
    assert set(plan) == names
    assert {p.stem for p in (tmp_path / "3mf").glob("*.3mf")} == names
    assert {p.stem for p in (tmp_path / "3mf" / "projects").glob("*.3mf")} == {
        "pocket_gauge_white"}  # left as it was: slice writes it again


def test_export_leaves_the_plates_of_other_charms(tmp_path):
    """Only the same charm with the same bands and another number of copies goes: not
    another charm, other bands, or a name that no export writes."""
    others = ["tag_two_lines_eyelet_4x_white-red-green", "tag_one_line_eyelet_4x_white-red",
              "tag_one_line_eyelet_1x_white-red-green",
              "tag_one_line_eyelet_06x_white-red-green",
              "tag_one_line_magnet_4x_white-red-green"]
    for name in others:
        _plate(tmp_path, name)
    export_all(tmp_path, [VARIANTS["tag_one_line_eyelet"]], copies=2)
    assert {p.stem for p in (tmp_path / "3mf").glob("*.3mf")} == {
        *others, "tag_one_line_eyelet_2x_white-red-green"}
    assert {p.stem for p in (tmp_path / "3mf" / "projects").glob("*.3mf")} == set(others)


def test_export_finds_earlier_plates_without_their_plan_entry(tmp_path):
    """A plate whose plan.json was deleted (export asks for that when it is damaged) is
    replaced too; so is a plan entry whose file is gone."""
    _plate(tmp_path, "tag_one_line_eyelet_4x_white-red-green", plan_entry=False)
    _plate(tmp_path, "tag_one_line_eyelet_white-red-green")
    (tmp_path / "3mf" / "tag_one_line_eyelet_white-red-green.3mf").unlink()
    export_all(tmp_path, [VARIANTS["tag_one_line_eyelet"]], copies=3)
    plan = json.loads((tmp_path / "3mf" / PLAN).read_text(encoding="utf-8"))
    assert set(plan) == {"tag_one_line_eyelet_3x_white-red-green"}
    assert {p.stem for p in (tmp_path / "3mf").glob("*.3mf")} == set(plan)


def test_export_removes_a_project_left_alone(tmp_path):
    name = "tag_one_line_eyelet_4x_white-red-green"
    _plate(tmp_path, name, plan_entry=False)
    (tmp_path / "3mf" / f"{name}.3mf").unlink()
    export_all(tmp_path, [VARIANTS["tag_one_line_eyelet"]], copies=3)
    assert not any((tmp_path / "3mf" / "projects").iterdir())


def test_export_whose_writing_fails_keeps_the_earlier_batch(tmp_path, monkeypatch):
    """The earlier plates go only once the new ones are written: a full disk or Ctrl-C
    while writing must not leave neither."""
    from rh1charms import export

    def full(*_):
        raise OSError("no space left on device")

    name = "tag_one_line_eyelet_4x_white-red-green"
    _plate(tmp_path, name)
    monkeypatch.setattr(export, "write_3mf", full)
    with pytest.raises(OSError, match="no space"):
        export_all(tmp_path, [VARIANTS["tag_one_line_eyelet"]], copies=6)
    assert (tmp_path / "3mf" / f"{name}.3mf").read_bytes() == b"earlier"
    assert (tmp_path / "3mf" / "projects" / f"{name}.3mf").is_file()
    plan = json.loads((tmp_path / "3mf" / PLAN).read_text(encoding="utf-8"))
    assert set(plan) == {name}


def test_export_that_does_not_fit_removes_nothing(tmp_path):
    name = "tag_one_line_eyelet_4x_white-red-green"
    _plate(tmp_path, name)
    with pytest.raises(ValueError, match="do not fit"):
        export_all(tmp_path, [VARIANTS["tag_one_line_eyelet"]], copies=99)
    assert (tmp_path / "3mf" / f"{name}.3mf").is_file()
    assert (tmp_path / "3mf" / "projects" / f"{name}.3mf").is_file()
    plan = json.loads((tmp_path / "3mf" / PLAN).read_text(encoding="utf-8"))
    assert set(plan) == {name}


def test_too_many_copies_is_an_error_with_the_largest_number():
    c = VARIANTS["tag_one_line_eyelet"]
    w, h, _ = wear.layout(c).size
    most = max_copies(w, h)
    plates([c], copies=most)
    with pytest.raises(ValueError, match=f"do not fit .* at most {most}"):
        plates([c], copies=most + 1)


def test_export_stops_before_writing_when_the_copies_do_not_fit(tmp_path):
    with pytest.raises(ValueError, match="do not fit"):
        export_all(tmp_path, [VARIANTS["moka_magnet"], VARIANTS["tag_one_line_eyelet"]],
                   copies=99)
    assert not any(tmp_path.iterdir())


def test_plan_gives_start_filament_colour_changes_and_bridges():
    """The start filament goes into the project's filament colour; the bridges are the
    first layer over the pocket roofs (2.40) and over the clip channel (3.00), on the
    gauges too."""
    plan = plate_plan(PLATES[1])
    for c in CHARMS:
        entry = plan[charm_plate_name(c)]
        assert entry["start"] == c.bands[0] == "white"
        assert entry["changes"] == [[round(z, 2), f] for z, f in wear.colour_changes(c)]
        assert entry["bridges"] == {"eyelet": [], "magnet": [2.4], "clip": [3.0]}[c.wear]
    for c in MAGNETS:
        assert plan[counter_plate_name(c)] == {"start": "white", "changes": [], "bridges": []}
    assert plan[gauge_plate_name("white")] == {"start": "white", "changes": [],
                                               "bridges": [2.4]}
    assert plan[single_plate_name(CLIP_GAUGE, "white")] == {"start": "white", "changes": [],
                                                            "bridges": [3.0]}


def test_plate_without_one_start_filament_is_refused():
    with pytest.raises(ValueError, match="must start in one filament, not red, white"):
        plate_plan({"p": ([("a", None, "white"), ("b", None, "red")], [], [])})
    with pytest.raises(ValueError, match="has no objects"):
        plate_plan({"p": ([], [], [])})


def test_m600_metadata_lists_every_change():
    xml = m600_metadata([(1.4, "red"), (2.2, "green")])
    assert re.findall(r'print_z="([\d.]+)"', xml) == ["1.40", "2.20"]
    assert xml.count('gcode="M600"') == 2
    # read it as PrusaSlicer 2.9 does: the bed index is on the custom_gcodes_per_print_z
    # element (none means bed 0), the codes and the mode are its children
    root = ET.fromstring(xml)
    assert root.tag == "custom_gcodes_per_print_z" and root.get("bed_idx") == "0"
    assert [child.tag for child in root] == ["code", "code", "mode"]
    assert all(child.get("bed_idx") is None for child in root)
    assert root.find("mode").get("value") == "SingleExtruder"


@pytest.mark.parametrize("name", ["moka_magnet_6x_white-red-green-black",
                                  "tag_two_lines_clip_6x_white-red-green",
                                  "tag_one_line_counter_6x_white", "pocket_gauge_white",
                                  "clip_gauge_white"])
def test_3mf_content(tmp_path, name):
    objects, changes, _ = PLATES[6][name]
    path = tmp_path / f"{name}.3mf"
    write_3mf(path, objects, changes)
    z = zipfile.ZipFile(path)
    model = z.read("3D/3dmodel.model").decode()
    assert 'unit="millimeter"' in model
    assert re.findall(r'<object [^>]*name="([^"]*)"', model) == [n for n, _, _ in objects]
    if not changes:
        assert M600_ENTRY not in z.namelist()
    else:
        xml = z.read(M600_ENTRY).decode()
        assert re.findall(r'print_z="([\d.]+)"', xml) == [f"{zz:.2f}" for zz, _ in changes]


def test_plan_is_merged_across_exports(tmp_path):
    """Exporting one charm keeps the plates of the charms exported before."""
    plan_path = tmp_path / "3mf" / PLAN
    plan_path.parent.mkdir(parents=True)
    earlier = {"start": "white", "changes": [[1.4, "red"]], "bridges": []}
    plan_path.write_text(json.dumps({"earlier_plate": earlier}), encoding="utf-8")
    c = VARIANTS["moka_magnet"]
    report = export_all(tmp_path, [c], copies=2)
    assert not any(report.values())
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    assert plan["earlier_plate"] == earlier
    for name, entry in plate_plan(plates([c], copies=2)).items():
        assert plan[name] == entry
        assert (tmp_path / "3mf" / f"{name}.3mf").is_file()
    assert {p.name for p in (tmp_path / "stl").iterdir()} == {
        "moka_magnet.stl", "moka_counter.stl", "pocket_gauge.stl"}
