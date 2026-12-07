"""Optional step with the PrusaSlicer CLI: slice the 3MF plates and turn them into projects.

Run `rh1charms export` first, then `rh1charms slice` (or `python -m rh1charms.slicer`).

For every plate in out/3mf it:
1. slices the plate with the Prusa MK4 profiles and reports the print time and filament,
   and checks that every M600 is there exactly where the design wants it (plan.json,
   written by export.py), that the 3MF gives each one the design's colour, that nothing
   needs support (a second slice with automatic supports on must create no support at
   all), and that every ceiling the design lists (the pocket roofs, the clip channel)
   prints as a bridge at its height, in every object of the plate (the copies, which the
   G-code labels with M486): the support probe leaves bridges out, so without this check
   it could never fail on them;
2. writes a PrusaSlicer project to 3mf/projects/: the same plate plus the full
   print configuration, so the MK4 settings and the colour change load with one click.
   The project's filament colour is the plate's start filament (plan.json, passed with
   --filament-colour): PrusaSlicer ignores the object colours of a 3MF and shows the
   layers before the first M600 in the colour of the filament profile (#FF8000, orange,
   for Prusament PETG). So the GUI marks the filament preset as modified. A slice of the
   project alone (its own config, no profile options) checks that the CLI reads the
   printer and the colour back, and runs the M600, colour and bridge checks of step 1
   again: the project is the file that gets printed. What the GUI shows cannot be checked
   without a display.

PrusaSlicer writes its complete configuration at the end of every G-code file, in the
same "; key = value" format that it stores inside project 3MF files. We take it from
there, because the CLI cannot export projects on a machine without a display.

Set PRUSA_SLICER to the command if `prusa-slicer` is not on the PATH, for example
PRUSA_SLICER="flatpak run com.prusa3d.PrusaSlicer". The MK4 profiles must be installed
in PrusaSlicer (Configuration Wizard), or pass --datadir in PRUSA_SLICER.
"""

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

from .export import PLAN, PROJECTS
from .filaments import FILAMENTS, MATERIAL
from .params import OUT

PRINTER = "Original Prusa MK4 Input Shaper 0.4 nozzle"
PRINT = "0.20mm STRUCTURAL @MK4IS 0.4"  # matches params.LAYER / LINE_W


def profiles() -> dict[str, str]:
    return {"--printer-profile": PRINTER, "--print-profile": PRINT,
            "--material-profile": MATERIAL}


CONFIG_ENTRY = "Metadata/Slic3r_PE.config"
M600_ENTRY = "Metadata/Prusa_Slicer_custom_gcode_per_print_z.xml"
MODEL_ENTRY = "3D/3dmodel.model"
Change = tuple[float, str]  # (print_z, '#RRGGBB'): an M600 and the colour that follows it


def prusaslicer_command() -> list[str]:
    if os.environ.get("PRUSA_SLICER"):
        return shlex.split(os.environ["PRUSA_SLICER"])
    for name in ("prusa-slicer", "PrusaSlicer"):
        if shutil.which(name):
            return [name]
    raise FileNotFoundError("PrusaSlicer not found: install it or set PRUSA_SLICER")


# The MK4 profiles only build supports inside support enforcers, so a normal slice can
# never show a missing support. This extra slice turns automatic supports on (bridges
# excluded): every support extrusion it creates is an overhang that needs fixing.
# The profile widens the first layer of every support by 3 mm (raft_first_layer_expansion).
# Under a free edge of the clip channel's ceiling (where the ribbon goes in), the support
# generator trims its column to nothing, but the widened first layer still left a pad on
# the bed that supports nothing (the two-line clip tag). A real support column still prints
# its own first layer without the expansion, so the probe turns the expansion off.
AUTO_SUPPORT = ["--support-material", "--support-material-auto", "--dont-support-bridges",
                "--raft-first-layer-expansion", "0"]


def slice_plate(cmd: list[str], plate: Path, gcode: Path, profile: bool = True,
                extra: tuple[str, ...] = ()) -> None:
    """Slice to plain-text G-code (so we can read it). profile=False: use the 3MF's config."""
    args = [a for kv in profiles().items() for a in kv] if profile else []
    result = subprocess.run([*cmd, *args, *extra, "--no-binary-gcode", "--export-gcode",
                             "-o", str(gcode), str(plate)], capture_output=True, text=True,
                            encoding="utf-8", errors="replace", check=False)
    if result.returncode or not gcode.is_file():
        raise RuntimeError(f"slicing {plate.name} failed:\n{result.stdout}\n{result.stderr}")


def summary(gcode: Path) -> dict:
    text = gcode.read_text(encoding="utf-8", errors="replace")

    def value(key: str) -> str:
        m = re.search(rf"^; {re.escape(key)} = (.*)$", text, re.MULTILINE)
        return m.group(1).strip() if m else "?"

    m600_z = [float(z) for z in re.findall(r"^;Z:([\d.]+)\n(?:(?!;Z:).*\n)*?M600", text, re.MULTILINE)]
    return {
        "m600_z": m600_z,
        "bridge_z_by_object": bridge_layers_by_object(text),
        "time": value("estimated printing time (normal mode)"),
        "filament_g": value("filament used [g]"),
        "m600": len(re.findall(r"^M600", text, re.MULTILINE)),
        "support_lines": text.count(";TYPE:Support material"),
        "printer": value("printer_settings_id"),
        "colour": value("filament_colour"),
    }


# an extruding move: G1/G2/G3 that moves in X or Y with a positive E (relative extrusion,
# M83). A move with E alone is the unretraction after a travel, not a printed line.
EXTRUDES = re.compile(r"^G[123] (?=.*\b[XY]-?[\d.])(?=.*\bE(\d*\.?\d+))")
# M486 S<id> (an object's moves start; S-1: they end), maybe with A<name> on the same line
LABEL = re.compile(r'S(-?\d+)(?:\s+A"?(.*?)"?)?\s*')


def bridge_layers_by_object(text: str) -> dict[str, list[float]]:
    """print_z of every layer that prints bridge infill, in order, for each object of the
    plate: object name -> heights. PrusaSlicer labels the objects for the firmware
    (gcode_label_objects = firmware in the MK4 profiles): `M486 S<id>` starts an object's
    moves, `M486 S-1` ends them, and the header names each id once (`M486 A<name>`, or
    `A<name>` after the id on the same line); an id is not a copy number. A layer counts
    for an object when the object extrudes while the role is bridge infill (the role
    carries over an object change without a new ;TYPE line). Every labelled object is a
    key, also one without any bridge, so a copy that misses its bridge cannot drop out
    of the check. A G-code that labels no object gives one key, "plate", with the bridge
    layers of the whole plate (the same rule)."""
    names: dict[int, str] = {}
    found: dict[int | None, list[float]] = {None: []}
    obj = z = role = None
    for line in text.splitlines():
        if line.startswith(";Z:"):
            z = round(float(line[3:]), 2)
        elif line.startswith(";TYPE:"):
            role = line[6:].strip()
        elif line.startswith("M486 "):
            rest = line.split(";", 1)[0][5:].strip()
            m = LABEL.fullmatch(rest)
            name = None
            if m:
                n = int(m.group(1))
                obj = n if n >= 0 else None
                if obj is not None:
                    found.setdefault(obj, [])
                name = m.group(2)
            elif rest.startswith("A"):
                name = rest[1:].strip().strip('"')
            if name and obj is not None:  # other M486 forms (T, P, U) are not labels
                names[obj] = name
        elif role == "Bridge infill" and z is not None:
            m = EXTRUDES.match(line)
            if m and float(m.group(1)) > 0 and z not in found[obj]:
                found[obj].append(z)
    outside = found.pop(None)
    if not found:
        return {"plate": outside}
    out: dict[str, list[float]] = {}
    for n, heights in found.items():
        name = names.get(n, f"object {n}")
        out[name if name not in out else f"{name} (M486 S{n})"] = heights
    return out


def _natural(name: str) -> list:
    """Sort key: "copy 2" before "copy 10"."""
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", name)]


def plate_objects(plate: Path) -> int:
    """How many objects a 3MF plate prints: the items of its build (one per copy; a part
    only referenced by another, like a mesh under its components, is not an item, and
    PrusaSlicer neither slices nor labels an item with printable="0")."""
    with zipfile.ZipFile(plate) as z:
        if MODEL_ENTRY not in z.namelist():
            return 0
        model = z.read(MODEL_ENTRY).decode("utf-8", errors="replace")
    build = re.search(r"<build\b[^>]*>(.*?)</build>", model, re.DOTALL)
    items = re.findall(r"<item\b[^>]*>", build.group(1)) if build else []
    return sum(not re.search(r'\bprintable="0"', item) for item in items)


UNCHECKED = "the bridges cannot be checked in every copy"


def label_issues(info: dict, objects: int) -> list[str]:
    """On a plate with more than one object, the G-code must label every one of them, or
    the bridges cannot be checked in every copy."""
    if objects < 2:
        return []
    by_object = info["bridge_z_by_object"]
    if list(by_object) == ["plate"]:
        return [f"the G-code labels none of the {objects} objects (M486): {UNCHECKED}"]
    if len(by_object) != objects:
        return [f"the G-code labels {len(by_object)} of the {objects} objects (M486): "
                + UNCHECKED]
    return []


def bridge_issues(info: dict, ceilings: list[float]) -> list[str]:
    """The heights the design lists as bridges that some object does not print as bridge
    infill. If every object misses the same ones (or the G-code labels no object), one
    problem for the plate; else one per set of heights, naming the objects."""
    by_object = info["bridge_z_by_object"]
    missing = {name: [z for z in ceilings if z not in heights]
               for name, heights in by_object.items()}
    missing = {name: zs for name, zs in missing.items() if zs}
    if not missing:
        return []
    if len(missing) == len(by_object) and len({tuple(zs) for zs in missing.values()}) == 1:
        zs = next(iter(missing.values()))
        found = sorted({z for heights in by_object.values() for z in heights})
        return [f"no bridge infill at Z {zs} (bridges at {found or 'none'})"]
    groups: dict[tuple[float, ...], list[str]] = {}
    for name, zs in missing.items():
        groups.setdefault(tuple(zs), []).append(name)
    return [f"no bridge infill at Z {list(zs)} in {', '.join(sorted(names, key=_natural))}"
            for zs, names in groups.items()]


def design_issues(info: dict, changes: list[Change] | None, ceilings: list[float] | None,
                  objects: int) -> list[str]:
    """What a slice (its summary) gets wrong against the design: the M600s (count and
    heights) and the bridges in every object of the plate (`objects`, plate_objects).
    None: plan.json cannot tell, and its problem says why."""
    issues = []
    if changes is not None:
        expected = [z for z, _ in changes]
        if info["m600"] != len(expected) or info["m600_z"] != expected:
            issues.append(f"expected M600 at {expected}, found {info['m600']} "
                          f"at {info['m600_z']}")
    if ceilings:
        issues += label_issues(info, objects) + bridge_issues(info, ceilings)
    return issues


def config_from_gcode(gcode: Path) -> str:
    """The print configuration block that PrusaSlicer appends to every G-code file."""
    lines = gcode.read_text(encoding="utf-8", errors="replace").splitlines()
    try:
        start = lines.index("; prusaslicer_config = begin")
        end = lines.index("; prusaslicer_config = end")
    except ValueError:
        raise ValueError(f"{gcode.name}: PrusaSlicer wrote no configuration block") from None
    header = lines[0] if lines[0].startswith("; generated by PrusaSlicer") else ""
    body = [line for line in lines[start + 1:end] if line.startswith("; ")]
    # we sliced to text only to read the file; MK4 users normally get binary G-code
    body = ["; binary_gcode = 1" if line.startswith("; binary_gcode =") else line
            for line in body]
    return "\n".join([header, *body]) + "\n"


def stored_colour_changes(plate: Path) -> list[Change]:
    """The colour changes written into a 3MF plate (empty list if there are none)."""
    with zipfile.ZipFile(plate) as z:
        if M600_ENTRY not in z.namelist():
            return []
        xml = z.read(M600_ENTRY).decode()
    return [(float(z), c.upper())
            for z, c in re.findall(r'print_z="([\d.]+)"[^>]*?\scolor="([^"]*)"', xml)]


STALE = "export it again, or delete the plate if no export makes it any more"


def plan_entry(plan: dict, name: str) -> tuple[str | None, list[Change] | None,
                                                list[float] | None, list[str]]:
    """What the design (plan.json) wants for a plate: the colour it starts with, its colour
    changes (colours as '#RRGGBB' like PrusaSlicer writes them) and the heights that must
    print as bridges (None where plan.json does not say), and the problems."""
    entry = plan.get(name)
    if entry is None:
        return None, None, None, [f"not in plan.json: {STALE}"]
    if not (isinstance(entry, dict) and {"start", "changes", "bridges"} <= entry.keys()):
        return None, None, None, ["incomplete entry in plan.json: export again"]
    start, changes = entry["start"], entry["changes"]
    unknown = sorted({f for f in [start, *(c for _, c in changes)] if f not in FILAMENTS})
    if unknown:
        return None, None, None, [f"unknown filament {', '.join(unknown)} in plan.json"]
    return (FILAMENTS[start].upper(), [(round(z, 2), FILAMENTS[c].upper()) for z, c in changes],
            [round(z, 2) for z in entry["bridges"]], [])


def _changes_text(changes: list[Change]) -> str:
    return ", ".join(f"Z {z:.2f} -> {c}" for z, c in changes) or "none"


def stored_issues(plate: Path, changes: list[Change] | None) -> list[str]:
    """The colour changes a 3MF stores, against the design's (None: plan.json cannot tell)."""
    if changes is None:
        return []
    stored = stored_colour_changes(plate)
    if stored == changes:
        return []
    return [f"3MF stores {_changes_text(stored)}, the design says {_changes_text(changes)}"]


def make_project(plate: Path, config: str, out: Path) -> None:
    """The plate with `config` as its print config. A plate saved from the PrusaSlicer GUI
    already has a config: it is replaced, not added as a second entry with the same name."""
    out.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(plate) as src, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst:
        for item in src.infolist():
            if item.filename != CONFIG_ENTRY:
                dst.writestr(item, src.read(item))
        dst.writestr(CONFIG_ENTRY, config)


def main(folder: Path = OUT / "3mf") -> int:
    cmd = prusaslicer_command()
    plates = sorted(folder.glob("*.3mf"))
    if not plates or not (folder / PLAN).is_file():
        print(f"no plates in {folder}: run `rh1charms export` first")
        return 1
    plan = json.loads((folder / PLAN).read_text(encoding="utf-8"))
    problems = 0
    with tempfile.TemporaryDirectory() as tmp:
        for plate in plates:
            # the start colour and the colour changes come from the design (plan.json), not
            # from the 3MF under check
            start, changes, ceilings, issues = plan_entry(plan, plate.stem)
            gcode = Path(tmp) / f"{plate.stem}.gcode"
            slice_plate(cmd, plate, gcode, extra=("--filament-colour", start) if start else ())
            info = summary(gcode)
            probe = Path(tmp) / f"{plate.stem}.supports.gcode"
            slice_plate(cmd, plate, probe, extra=tuple(AUTO_SUPPORT))
            support = summary(probe)["support_lines"]
            if support:
                issues.append(f"needs support ({support} extrusions)")
            objects = plate_objects(plate)
            own = stored_issues(plate, changes) + design_issues(info, changes, ceilings,
                                                                objects)
            issues += own
            project = folder / PROJECTS / plate.name
            make_project(plate, config_from_gcode(gcode), project)
            # the project alone (no profile options) must give the same printer and the
            # design's start colour
            check = Path(tmp) / f"{plate.stem}.check.gcode"
            slice_plate(cmd, project, check, profile=False)
            loaded = summary(check)
            if loaded["printer"] != info["printer"]:
                issues.append("project does not carry the printer settings")
            if start and loaded["colour"].upper() != start:
                issues.append(f"project starts in {loaded['colour']}, the design in {start}")
            # the project is the file that gets printed: the same checks on its own slice,
            # each problem the plate does not already have
            issues += [f"project: {i}" for i in stored_issues(project, changes)
                       + design_issues(loaded, changes, ceilings, objects) if i not in own]
            problems += bool(issues)
            print(f"{plate.stem:44s} {info['time']:>12s} {info['filament_g']:>7s} g  "
                  f"M600 at Z {info['m600_z'] or '-'}  bridges at Z {ceilings or '-'}  "
                  f"{'OK' if not issues else '; '.join(issues)}")
    print(f"\nProjects written to {folder / PROJECTS} ({PRINTER}, {PRINT}, {MATERIAL})")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1])) if len(sys.argv) > 1 else main())
