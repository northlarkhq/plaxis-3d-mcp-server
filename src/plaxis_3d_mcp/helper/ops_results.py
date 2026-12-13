"""Results in PLAXIS 3D Output: result types, values per node or at points, steps, curves, structures, exports.

Seen live (PLAXIS 3D 2025.1):
- Output names structures as whole features (Input's Plate_1_1 ... are one Output plate), and keeps names given in
  Input (a plate may be "Dwallpanel1"): a structure's result group comes from its collection, never from its name.
- getresults(obj, phase, type, "node") returns a PlxValues list; for an object not active in the phase it returns a
  sentence ("The command did not deliver any results") instead.
- A phase is loaded on its first read: 10-20 s on a 170k-node model, then about 1 s per read.
- The whole soil body is large (756k nodes on a 123k-element model: reading X, Y, Z took 120 s). Soil results are
  read per soil cluster (Output's Soil_1, Soil_2 ...), at points, or exported as a job.
- getsingleresult takes (x, y, z) and answers "The command did not deliver any results" outside the soil.
- A phase that was never calculated is listed with 0 steps; such phases are refused here.
- Only stored steps have results (usually only the last step of a phase).
- Design approach: Phase.InputSettings.DesignApproachID.
"""

import csv
import fnmatch
import math
import os
import re
import time

from .errors import HelperError, from_plaxis
from .session import READ, WRITE
from . import values as v
from .ops_inspect import find_phase

# kind, Output collection, result-type group
STRUCTURES = (("plate", "Plates", "Plate"), ("beam", "Beams", "Beam"),
              ("embedded_beam", "EmbeddedBeams", "EmbeddedBeam"),
              ("anchor", "NodeToNodeAnchors", "NodeToNodeAnchor"),
              ("fixed_end_anchor", "FixedEndAnchors", "FixedEndAnchor"), ("cable", "Cables", "Cable"),
              ("geogrid", "Geogrids", "Geogrid"), ("interface", "Interfaces", "Interface"))
SOIL = ("soil", "Soils", "Soil")
ANCHOR_GROUPS = ("NodeToNodeAnchor", "FixedEndAnchor", "Cable")
DEFAULT_STRUCTURE_KINDS = ("plate", "beam", "embedded_beam", "anchor", "fixed_end_anchor", "cable", "geogrid")


def _env(name):
    return ((name, name), (name + "_min", name + "EnvelopeMin"), (name + "_max", name + "EnvelopeMax"))


# the columns of PLAXIS's structure tables: header -> result type (envelopes are PLAXIS's own results); a column
# whose result type a group does not have is left out
LAYOUTS = {
    "forces": {
        # plates: N11/N22 in-plane normal forces, Q12 in-plane shear, Q13/Q23 shear, M11/M22 bending, M12 torsion
        "Plate": sum((_env(n) for n in ("N11", "N22", "Q12", "Q13", "Q23", "M11", "M22", "M12")), ()),
        # beams and embedded beams: N axial, Q12/Q13 shear, M2/M3 bending, M1 torsion
        "Beam": sum((_env(n) for n in ("N", "Q12", "Q13", "M2", "M3", "M1")), ()),
        "NodeToNodeAnchor": _env("N"),
        "Geogrid": sum((_env(n) for n in ("N11", "N22", "N12", "N1", "N2")), ()),
    },
    "displacements": {"*": (("ux", "Ux"), ("uy", "Uy"), ("uz", "Uz"), ("utot", "Utot"))},
}
LAYOUTS["forces"]["EmbeddedBeam"] = LAYOUTS["forces"]["Beam"] + (("Tskin", "Tskin"), ("Ffoot", "Ffoot"))
LAYOUTS["forces"]["FixedEndAnchor"] = LAYOUTS["forces"]["NodeToNodeAnchor"]
LAYOUTS["forces"]["Cable"] = LAYOUTS["forces"]["NodeToNodeAnchor"]
SUMMARY_KEYS = {"forces": ("N11", "N22", "Q13", "Q23", "M11", "M22", "M12", "N", "Q12", "M2", "M3"),
                "displacements": ("ux", "uy", "uz", "utot")}
UNITS = {"plates": "N11, N22, Q12, Q13, Q23 in kN/m; M11, M22, M12 in kNm/m (per unit width)",
         "beams": "N, Q12, Q13 in kN; M1, M2, M3 in kNm", "anchors": "N in kN",
         "coordinates and displacements": "m (with the project's length unit)"}
REACHED = ("SumMstage", "SumMsf", "SumMweight", "SumMarea", "Mstage", "Msf", "GlobalError", "RelativeStiffness",
           "ForceX", "ForceY", "ForceZ", "Time", "Pmax")
_NOT_RESULTS = frozenset(("Comments", "Metadata", "Name", "Parent", "TypeName", "UserFeatures"))
LOCATIONS = ("node", "stresspoint", "element")
MAX_ROWS = 5000
MSTAGE_COMPLETE = 0.999  # PLAXIS can end a finished phase at 0.9998 (seen live)
PER_CALL_SECONDS = 35  # a read tool stops here and says what is left (Output loads each phase on first read)


def require_output(s):
    if s.program != "output":
        raise HelperError("WRONG_PROGRAM", "Results are read from PLAXIS Output (target=\"output\"); open them "
                                           "with open_results.")


# -- addressing -------------------------------------------------------------------------------------

def result_type(g, text):
    """"Plate.M11" -> PLAXIS result type object."""

    if not isinstance(text, str) or "." not in text:
        raise HelperError("INVALID_ARGUMENT", "A result type is \"Group.Name\", e.g. \"Plate.M11\", \"Beam.N\" or "
                                              "\"Soil.Utot\"; list_result_types shows them.")
    if text.startswith("ResultTypes."):
        text = text[len("ResultTypes."):]
    group_name, _, name = text.partition(".")
    try:
        group = getattr(g.ResultTypes, group_name)
    except Exception:
        raise HelperError("NOT_FOUND", "No result group %r; list_result_types shows the groups." % group_name)
    try:
        return getattr(group, name)
    except Exception:
        pass
    close = [m for m in v.members(group) if name.lower().rstrip("2d") in m.lower()][:10]
    hint = ""
    if name.endswith("2D"):
        hint = " PLAXIS 3D has no 2D result names: plates give N11, N22, Q13, Q23, M11, M22, M12; beams N, Q12, Q13, M2, M3."
    raise HelperError("NOT_FOUND", "%s has no result %r%s.%s" % (
        group_name, name, ("; similar: " + ", ".join(close)) if close else "", hint))


def group_of_type(text):
    return (text[len("ResultTypes."):] if text.startswith("ResultTypes.") else text).partition(".")[0]


def catalog(g, kinds=None, with_soil=False):
    """[(name, item, kind, group)] of Output's structures (and soil clusters when asked)."""

    out = []
    table = STRUCTURES + ((SOIL,) if with_soil else ())
    for kind, collection, group in table:
        if kinds and kind not in kinds:
            continue
        try:
            items = list(getattr(g, collection))
        except Exception:
            continue
        for item in items:
            out.append((v.name_of(item), item, kind, group))
    return out


def objects_matching(g, patterns, missing_ok=False, kinds=None):
    """Output structures (and soil clusters) by name or wildcard ("Plate_*", "Dwall*", "Soil_3"):
    [(name, item, group)]. missing_ok skips patterns that match nothing."""

    if isinstance(patterns, str):
        patterns = [patterns]
    names = catalog(g, kinds=kinds, with_soil=True)
    out, seen = [], set()
    for pattern in patterns:
        found = [(n, item, group) for n, item, _, group in names if n and fnmatch.fnmatchcase(n, pattern)]
        if not found:
            if missing_ok:
                continue
            raise HelperError("NOT_FOUND", "No structure or soil cluster %r in Output. Output names whole structures "
                                           "and keeps the names given in Input; list_structures shows them."
                              % pattern)
        for name, item, group in found:
            if name not in seen:
                seen.add(name)
                out.append((name, item, group))
    return out


def has_results(target):
    steps = v.get(target, "Steps")
    if steps is None:
        return True  # a step
    try:
        return len(steps) > 0
    except Exception:
        return True


def target_of(g, phase_name, step=None):
    """The phase (its final results) or one of its steps: step "last", a number (Step_377) or a step name."""

    try:
        phase = find_phase(g, phase_name)
    except HelperError as exc:
        if exc.code != "NOT_FOUND" or not isinstance(phase_name, str):
            raise
        raise HelperError("NO_RESULTS", "PLAXIS Output lists no phase %r: Output shows only the phases of the "
                                        "project it opened that have results. If it exists in Input, calculate and "
                                        "save it, then open the results again (open_results)." % phase_name)
    if not has_results(phase):
        raise HelperError("NO_RESULTS", "%s has no results in Output (no calculated step): it was not "
                                        "calculated, or failed before its first step." % v.name_of(phase))
    if step in (None, ""):
        return phase
    steps = list(phase.Steps)
    if step in ("last", -1):
        return steps[-1]
    wanted = step if isinstance(step, str) else "Step_%d" % int(step)
    for item in steps:
        if v.name_of(item) == wanted:
            return item
    raise HelperError("NOT_FOUND", "%s has no %s; its steps end with %s." % (
        v.name_of(phase), wanted, ", ".join(v.name_of(x) for x in steps[-5:])))


def numbers(raw):
    out = []
    for value in list(raw):
        value = getattr(value, "value", value)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            out.append(v.plain(value))
        else:
            out.append(float(value) if math.isfinite(value) else None)
    return out


def fetch(g, obj, target, rtype, location="node"):
    try:
        raw = g.getresults(target, rtype, location) if obj is None else g.getresults(obj, target, rtype, location)
    except Exception as exc:
        text = str(exc)
        if "not been previewed or calculated" in text:
            raise HelperError("NO_RESULTS", "No stored results for this phase or step: only stored steps have "
                                            "results (usually only the last step of a phase).")
        if "re-opening the project" in text or "Invalid step or phase" in text:
            raise HelperError("OUTPUT_STALE", "PLAXIS Output shows results that no longer match the project (it "
                                              "was changed or saved since). Open the results again with "
                                              "open_results (or open_project target=\"output\").")
        raise from_plaxis(exc, "PLAXIS could not give these results.")
    if isinstance(raw, str):
        raise HelperError("NO_RESULTS", "PLAXIS answered: %s (the object is not active in this phase)" % raw[:200])
    return numbers(raw)


def coordinates(g, obj, target, group, location="node"):
    axis = getattr(g.ResultTypes, group)
    return [fetch(g, obj, target, axis.X, location), fetch(g, obj, target, axis.Y, location),
            fetch(g, obj, target, axis.Z, location)]


def stats(columns, rows, skip=("X", "Y", "Z", "object", "phase")):
    out = {}
    has_xyz = all(c in columns for c in ("X", "Y", "Z"))
    for index, column in enumerate(columns):
        if column in skip:
            continue
        cells = [(row[index], row) for row in rows if isinstance(row[index], float)]
        if not cells:
            continue
        low = min(cells, key=lambda c: c[0])
        high = max(cells, key=lambda c: c[0])
        entry = {"min": low[0], "max": high[0], "abs_max": high[0] if abs(high[0]) >= abs(low[0]) else low[0]}
        if has_xyz:
            ix, iy, iz = columns.index("X"), columns.index("Y"), columns.index("Z")
            entry["min_at"] = [low[1][ix], low[1][iy], low[1][iz]]
            entry["max_at"] = [high[1][ix], high[1][iy], high[1][iz]]
        out[column] = entry
    return out


def approach_of(target):
    settings = v.get(target, "InputSettings")
    return v.plain(v.get(settings, "DesignApproachID")) if settings is not None else None


# -- list_result_types ------------------------------------------------------------------------------

def list_result_types(s, args):
    require_output(s)
    group = args.get("group")
    if not group:
        groups = [m for m in v.members(s.g.ResultTypes) if m[:1].isupper() and m not in _NOT_RESULTS]
        return {"groups": groups, "note": "Give group (e.g. \"Plate\") for its result types."}
    try:
        target = getattr(s.g.ResultTypes, group)
    except Exception:
        raise HelperError("NOT_FOUND", "No result group %r." % group)
    names = [m for m in v.members(target) if m[:1].isupper() and m not in _NOT_RESULTS]
    contains = (args.get("contains") or "").lower()
    if contains:
        names = [n for n in names if contains in n.lower()]
    return {"group": group, "count": len(names), "result_types": ["%s.%s" % (group, n) for n in names]}


# -- get_results --------------------------------------------------------------------------------------

def get_results(s, args):
    """Values at nodes (of objects, or all of a kind), at points, along a line, or summarised per phase; a
    warning names phases that stopped before their end (a failed calculation: its last step is not the end)."""

    out = _get_results(s, args)
    names = args.get("phases") or ([args["phase"]] if args.get("phase") is not None else [])
    stopped = []
    for name in names:
        try:
            mstage = _reached(find_phase(s.g, name)).get("SumMstage")
        except Exception:
            continue
        if isinstance(mstage, (int, float)) and 0 < mstage < MSTAGE_COMPLETE:
            stopped.append("%s (SumMstage %.3g)" % (name, mstage))
    if stopped and isinstance(out, dict):
        out["incomplete_warning"] = ("%s stopped before the end of the phase (the calculation failed): these are "
                                     "the results where it stopped, not those of the finished stage."
                                     % ", ".join(stopped))
    return out


def _get_results(s, args):
    require_output(s)
    g = s.g
    types = args.get("result_types") or []
    if isinstance(types, str):
        types = [types]
    if not types:
        raise HelperError("INVALID_ARGUMENT", "result_types is required, e.g. [\"Plate.M11\", \"Plate.M22\"].")
    rtypes = [result_type(g, t) for t in types]
    phases = args.get("phases") or ([args["phase"]] if args.get("phase") is not None else [])
    if not phases:
        raise HelperError("INVALID_ARGUMENT", "phase (or phases) is required.")
    if args.get("at") is not None or args.get("along") is not None:
        return _point_results(g, types, rtypes, phases, args)
    location = args.get("location") or "node"
    if location not in LOCATIONS:
        raise HelperError("INVALID_ARGUMENT", "location is one of %s." % ", ".join(LOCATIONS))
    group = group_of_type(types[0])
    if any(group_of_type(t) != group for t in types):
        raise HelperError("INVALID_ARGUMENT", "All result_types must be of one group (here %s)." % group)
    if group == "Soil" and not args.get("objects"):
        raise HelperError("TOO_LARGE", "The whole soil body of a 3D model has hundreds of thousands of nodes "
                                       "(minutes to read). Give objects (Output's soil clusters, e.g. \"Soil_3\": "
                                       "list_structures with kinds [\"soil\"]), or points with at/along, or write "
                                       "the whole table with export_results(kind=\"table\") as a job.")
    objects = objects_matching(g, args["objects"]) if args.get("objects") else [(None, None, group)]
    wrong = [n for n, _, grp in objects if n and grp != group]
    if wrong:
        raise HelperError("INVALID_ARGUMENT", "%s are not %s objects; give objects of the result types' group."
                          % (", ".join(wrong[:5]), group))
    if len(phases) > 1 or (args.get("phases") and args.get("phase") is None):
        return _per_phase(g, objects, types, rtypes, phases, location, group, args.get("step"))
    target = target_of(g, phases[0], args.get("step"))
    columns = (["object"] if objects[0][0] else []) + ["X", "Y", "Z"] + [t.partition(".")[2] for t in types]
    rows, inactive = [], []
    for name, obj, _ in objects:
        try:
            data = coordinates(g, obj, target, group, location)
            for rtype in rtypes:
                data.append(fetch(g, obj, target, rtype, location))
        except HelperError as exc:
            if exc.code == "NO_RESULTS" and name:
                inactive.append(name)
                continue
            raise
        if len(set(len(d) for d in data)) > 1:
            raise HelperError("PLAXIS_ERROR", "PLAXIS returned columns of different lengths; use result types "
                                              "of one family and one location.")
        for row in zip(*data):
            rows.append(([name] if name else []) + list(row))
    out = {"phase": v.name_of(target), "location": location, "columns": columns, "row_count": len(rows),
           "summary": stats(columns, rows)}
    if objects[0][0]:
        out["objects"] = [n for n, _, _ in objects if n not in inactive]
    if inactive:
        out["inactive"] = inactive
    approach = approach_of(target)
    if approach:
        out["design_approach"] = approach
    if args.get("summary_only"):
        return out
    offset, limit = int(args.get("offset") or 0), min(int(args.get("limit") or 300), MAX_ROWS)
    out["rows"] = rows[offset: offset + limit]
    out["offset"] = offset
    if offset + limit < len(rows):
        out["next_offset"] = offset + limit
    return out


def _per_phase(g, objects, types, rtypes, phases, location, group, step):
    """Min/max of each result type in each phase (with where), and the envelope over the phases."""

    rows, envelope, no_results = [], {}, []
    started = time.time()
    for phase_name in phases:
        if time.time() - started > PER_CALL_SECONDS:
            return {"phases": rows, "envelope": envelope, "complete": False,
                    "remaining": phases[phases.index(phase_name):],
                    "note": "Stopped after %d s (Output loads each phase on first read, 10-20 s on a large 3D model); "
                            "ask for the remaining phases, or use export_results for many phases." % PER_CALL_SECONDS}
        try:
            target = target_of(g, phase_name, step)
        except HelperError as exc:
            if exc.code == "NO_RESULTS":
                no_results.append(phase_name)
                continue
            raise
        row = {"phase": v.name_of(target), "identification": v.plain(v.get(target, "Identification"))}
        approach = approach_of(target)
        if approach:
            row["design_approach"] = approach
        places = {}  # object name -> its X, Y, Z columns in this phase (read once, for every result type)

        def where(obj_name, obj, index):
            if obj_name not in places:
                try:
                    places[obj_name] = coordinates(g, obj, target, group, location)
                except HelperError:
                    places[obj_name] = None
            cols = places[obj_name]
            try:
                return [cols[0][index], cols[1][index], cols[2][index]] if cols else None
            except (IndexError, TypeError):
                return None

        for text, rtype in zip(types, rtypes):
            name = text.partition(".")[2]
            best = None  # [low, low_object, low_at, high, high_object, high_at]
            for obj_name, obj, _ in objects:
                try:
                    column = fetch(g, obj, target, rtype, location)
                except HelperError as exc:
                    if exc.code != "NO_RESULTS":
                        raise
                    continue
                cells = [(x, i) for i, x in enumerate(column) if isinstance(x, float)]
                if not cells:
                    continue
                low, high = min(cells), max(cells)
                if best is None or low[0] < best[0]:
                    best = (best or [None] * 6)
                    best[0:3] = [low[0], obj_name, where(obj_name, obj, low[1])]
                if best[3] is None or high[0] > best[3]:
                    best[3:6] = [high[0], obj_name, where(obj_name, obj, high[1])]
            if best is None:
                row[name] = None
                continue
            low, high = best[0], best[3]
            row[name] = {"min": low, "max": high, "abs_max": high if abs(high) >= abs(low) else low}
            if best[2] is not None:
                row[name]["min_at"] = best[2]
            if best[5] is not None:
                row[name]["max_at"] = best[5]
            if objects[0][0] and len(objects) > 1:
                row[name].update(min_object=best[1], max_object=best[4])
            env = envelope.setdefault(name, {"min": low, "max": high, "min_phase": row["phase"],
                                             "max_phase": row["phase"], "min_at": best[2], "max_at": best[5]})
            if low < env["min"]:
                env.update(min=low, min_phase=row["phase"], min_at=best[2])
            if high > env["max"]:
                env.update(max=high, max_phase=row["phase"], max_at=best[5])
            env["abs_max"] = env["max"] if abs(env["max"]) >= abs(env["min"]) else env["min"]
        rows.append(row)
    out = {"objects": [n for n, _, _ in objects if n] or "(all %s)" % group, "location": location, "phases": rows,
           "envelope": envelope, "complete": True}
    if no_results:
        out["no_results"] = no_results
    return out


def _points(args):
    def point(p):
        if not (isinstance(p, (list, tuple)) and len(p) == 3):
            raise HelperError("INVALID_ARGUMENT", "A point is [x, y, z] in PLAXIS 3D, not %r." % (p,))
        return [float(c) for c in p]

    if args.get("at") is not None:
        at = args["at"]
        return [point(at)] if at and isinstance(at[0], (int, float)) else [point(p) for p in at]
    ends = args["along"]
    if not (isinstance(ends, (list, tuple)) and len(ends) == 2):
        raise HelperError("INVALID_ARGUMENT", "along is [[x1, y1, z1], [x2, y2, z2]].")
    a, b = point(ends[0]), point(ends[1])
    count = max(2, min(int(args.get("points") or 21), 500))
    return [[round(a[k] + (b[k] - a[k]) * i / (count - 1), 6) for k in range(3)] for i in range(count)]


def _point_results(g, types, rtypes, phases, args):
    points = _points(args)
    columns = ["X", "Y", "Z"] + [t.partition(".")[2] for t in types]
    tables, missing, cut_short = [], 0, False
    started = time.time()
    for phase_name in phases:
        target = target_of(g, phase_name, args.get("step"))
        rows = []
        for x, y, z in points:
            if time.time() - started > PER_CALL_SECONDS + 5:
                cut_short = True
                break
            row = [x, y, z]
            for rtype in rtypes:
                try:
                    value = g.getsingleresult(target, rtype, (x, y, z))
                    value = getattr(value, "value", value)
                except Exception:
                    value = None
                if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
                    row.append(float(value))
                else:
                    row.append(None)
                    missing += 1
            rows.append(row)
        tables.append({"phase": v.name_of(target), "rows": rows, "summary": stats(columns, rows)})
    out = {"columns": columns, "points": len(points)}
    if len(tables) == 1:
        out.update(tables[0])
    else:
        out["phases"] = tables
    if missing:
        out["points_without_value"] = missing
        out["note"] = "Null: the point is outside the soil there (excavated, inside a structure, or outside the mesh)."
    if cut_short:
        out["complete"] = False
        out["cut_short_note"] = "Stopped after %d s; ask for fewer points or phases." % (PER_CALL_SECONDS + 5)
    return out


# -- steps, curves, structures --------------------------------------------------------------------------

def _reached(obj):
    reached = v.get(obj, "Reached")
    out = {}
    if reached is not None:
        for member in ("SumMstage", "SumMsf", "SumMweight", "GlobalError"):
            value = v.get(reached, member)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                out[member] = value
    return out


def list_steps(s, args):
    require_output(s)
    g = s.g
    names = args.get("phases")
    if names:
        phases = list(g.Phases) if names == "all" else [find_phase(g, n) for n in names]
        rows, started = [], time.time()
        for index, phase in enumerate(phases):
            if time.time() - started > PER_CALL_SECONDS:
                return {"phases": rows, "complete": False, "remaining": [v.name_of(p) for p in phases[index:]]}
            steps = list(v.get(phase, "Steps") or [])
            row = {"phase": v.name_of(phase), "step_count": len(steps), "has_results": bool(steps)}
            row.update(_reached(phase))
            mstage = row.get("SumMstage")
            if steps and isinstance(mstage, (int, float)) and 0 < mstage < MSTAGE_COMPLETE:
                row["incomplete"] = True
            rows.append(row)
        return {"phases": rows, "complete": True}
    phase = find_phase(g, args.get("phase"))
    steps = list(v.get(phase, "Steps") or [])
    out = {"phase": v.name_of(phase), "identification": v.plain(v.get(phase, "Identification")),
           "step_count": len(steps), "reached": _reached(phase)}
    offset, limit = int(args.get("offset") or 0), min(int(args.get("limit") or 0), 500)
    chosen = steps[offset: offset + limit] if limit else ([steps[0], steps[-1]] if len(steps) > 1 else steps)
    out["steps"] = [dict(step=v.name_of(st), **_reached(st)) for st in chosen]
    if limit and offset + limit < len(steps):
        out["next_offset"] = offset + limit
    if not limit:
        out["note"] = "First and last step only; give limit (and offset) to page through the steps."
    return out


def _spread(items, count):
    """count of the items, evenly spread from the first to the last (all of them when count >= len)."""

    if count <= 0 or not items:
        return []
    if count >= len(items):
        return list(items)
    if count == 1:
        return [items[0]]
    return [items[int(round(i * (len(items) - 1) / float(count - 1)))] for i in range(count)]


def get_curve(s, args):
    """A load-displacement style curve over steps: x and y each Step, a reached value or a result type."""

    require_output(s)
    g = s.g
    names = args.get("phases") or "all"
    phases = list(g.Phases) if names == "all" else [find_phase(g, n) for n in names]
    point = v.resolve(g, args["point"]) if args.get("point") else None
    coords = args.get("coords")
    if coords is not None and not (isinstance(coords, (list, tuple)) and len(coords) == 3):
        raise HelperError("INVALID_ARGUMENT", "coords is [x, y, z] in PLAXIS 3D.")
    quantities = []
    for key in ("x", "y"):
        text = args.get(key)
        if not text:
            raise HelperError("INVALID_ARGUMENT", "x and y are required (\"Step\", a reached value such as "
                                                  "\"SumMstage\", or a result type such as \"Soil.Uz\").")
        if text == "Step" or text in REACHED:
            quantities.append((text, None))
        else:
            if point is None and coords is None:
                raise HelperError("INVALID_ARGUMENT", "A result type on the curve needs point (a curve point) "
                                                      "or coords [x, y, z].")
            quantities.append((text, result_type(g, text)))
    limit = max(2, min(int(args.get("max_points") or 2000), 10000))  # 0 or none: 2000
    every = [(phase, step) for phase in phases for step in list(v.get(phase, "Steps") or [])]
    total = len(every)
    sampled = total > limit
    if sampled:
        # at most `limit` steps: each phase's last step (its final state) first, the rest spread evenly
        last_of_phase = {}
        for index, (phase, _) in enumerate(every):
            last_of_phase[v.name_of(phase)] = index
        lasts = sorted(last_of_phase.values())
        keep = set(_spread(lasts, limit))
        others = [i for i in range(total) if i not in keep]
        keep.update(_spread(others, limit - len(keep)))
        every = [pair for index, pair in enumerate(every) if index in keep]
        left_out = [name for name in last_of_phase if name not in set(v.name_of(p) for p, _ in every)]
    out_points, skipped, started, cut_short = [], 0, time.time(), False
    for phase, step in every:
        if time.time() - started > PER_CALL_SECONDS + 5:
            cut_short = True
            break
        pair = []
        for text, rtype in quantities:
            if text == "Step":
                pair.append(int(re.sub(r"\D", "", v.name_of(step) or "0") or 0))
            elif rtype is None:
                pair.append(v.get(v.get(step, "Reached"), text))
            else:
                try:
                    value = g.getcurveresults(point, step, rtype) if point is not None else \
                        g.getsingleresult(step, rtype, (float(coords[0]), float(coords[1]), float(coords[2])))
                    value = getattr(value, "value", value)
                except Exception:
                    value = None
                pair.append(value if isinstance(value, (int, float)) and not isinstance(value, bool) else None)
        if any(p is None for p in pair):
            skipped += 1
            continue
        out_points.append({"phase": v.name_of(phase), "step": v.name_of(step), "x": pair[0], "y": pair[1]})
    out = {"x": args.get("x"), "y": args.get("y"), "point_count": len(out_points), "points": out_points,
           "steps_without_data": skipped,
           "note": "Results at coordinates exist only for stored steps unless a curve point was chosen before "
                   "calculating; reached values exist for every step."}
    if sampled and left_out:
        out["phases_without_points"] = left_out
        out["sampling_note"] = "max_points is smaller than the number of phases: raise it to see every phase."
    if sampled and coords is not None:
        out["coords_note"] = ("At coordinates only stored steps have results, so sampled steps without them are "
                              "lost: without max_points (or with a curve point) every stored step is read.")
    if sampled:
        out["sampled"] = ("every step would be %d points: %d spread over them (each phase's last step first, as "
                          "max_points allows)" % (total, len(every)))
    if cut_short:
        out["complete"] = False
    return out


def _shape(xs, ys, zs, group):
    """How a structure lies, from its nodes' extent."""

    spans = {"x": max(xs) - min(xs), "y": max(ys) - min(ys), "z": max(zs) - min(zs)}
    largest = max(spans.values())
    if largest < 1e-6:
        return "point"
    thin = [axis for axis, span in spans.items() if span < 0.02 * largest]
    if group in ("Plate", "Geogrid", "Interface"):
        if thin == ["z"]:
            return "horizontal (slab)"
        if thin == ["x"]:
            return "vertical, in the plane x = %.3g" % min(xs)
        if thin == ["y"]:
            return "vertical, in the plane y = %.3g" % min(ys)
        if spans["z"] > 0.5 * largest:
            return "vertical, curved or bent in plan"
        return "inclined or curved"
    if len(thin) == 2:
        return {"x": "along x", "y": "along y", "z": "vertical"}[[a for a in spans if a not in thin][0]]
    return "inclined"


def list_structures(s, args):
    """Each structure (or soil cluster) in Output with its extent and shape in a phase (inactive ones apart). A job:
    reading every structure's coordinates takes a few seconds per structure on a large model."""

    require_output(s)
    kinds = args.get("kinds") or list(DEFAULT_STRUCTURE_KINDS)
    known = [k for k, _, _ in STRUCTURES] + ["soil"]
    unknown = [k for k in kinds if k not in known]
    if unknown:
        raise HelperError("INVALID_ARGUMENT", "Unknown kinds %s; use any of %s." % (unknown, ", ".join(known)))
    phase_name = args.get("phase")
    names_only = bool(args.get("names_only"))

    def runner(server, g, job):
        if phase_name is None:
            candidates = [p for p in g.Phases if has_results(p)]
            if not candidates:
                raise HelperError("NO_RESULTS", "No phase has results in Output.")
            complete = [p for p in candidates if not isinstance(_reached(p).get("SumMstage"), (int, float))
                        or _reached(p)["SumMstage"] >= MSTAGE_COMPLETE]
            phase = (complete or candidates)[-1]  # the last phase that completed, not one stopped part-way
        else:
            phase = target_of(g, phase_name)
        items = catalog(g, kinds=kinds, with_soil="soil" in kinds)
        if names_only:
            return {"structures": [{"name": n, "kind": k} for n, _, k, _ in items]}
        structures, inactive = [], []
        for index, (name, item, kind, group) in enumerate(items):
            job.check_cancel()
            job.current = {"phase": v.name_of(phase), "structure": name, "position": "%d of %d" % (index + 1,
                                                                                                   len(items))}
            try:
                xs, ys, zs = [[c for c in col if isinstance(c, float)] for col in coordinates(g, item, phase, group)]
            except HelperError as exc:
                if exc.code != "NO_RESULTS":
                    raise  # e.g. OUTPUT_STALE: not the same as "inactive"
                inactive.append(name)
                continue
            if not xs:
                inactive.append(name)
                continue
            structures.append({"name": name, "kind": kind, "group": group,
                               "x_range": [round(min(xs), 4), round(max(xs), 4)],
                               "y_range": [round(min(ys), 4), round(max(ys), 4)],
                               "z_range": [round(min(zs), 4), round(max(zs), 4)], "nodes": len(xs),
                               "shape": _shape(xs, ys, zs, group)})
        return {"phase": v.name_of(phase), "structures": structures, "inactive": inactive,
                "note": "Use these names (Output's own) in get_results, export_results and plots; the result group "
                        "of each is given (Plate, Beam ...)."}

    return s.start_job("list_structures", {"phase": phase_name, "kinds": kinds}, runner, exclusive=False)


# -- exports ------------------------------------------------------------------------------------------------

def _layout(kind, group):
    table = LAYOUTS[kind]
    return table.get(group) or table.get("*") or ()


def structure_rows(g, name, obj, group, target, quantities):
    """PLAXIS's structure table for one structure: X, Y, Z and the force (with envelope) or displacement columns."""

    if group in (None, "Soil", "Interface") and quantities == "forces":
        raise HelperError("INVALID_ARGUMENT", "%s has no structural forces; export its displacements, or use "
                                              "kind=\"table\" with result types." % name)
    axis = getattr(g.ResultTypes, group)
    headers, data = ["X", "Y", "Z"], coordinates(g, obj, target, group)
    for header, member in _layout(quantities, group):
        try:
            column = getattr(axis, member)
        except Exception:
            continue  # this group has no such result
        data.append(fetch(g, obj, target, column))
        headers.append(header)
    return headers, [list(r) for r in zip(*data)]


def export_results(s, args):
    """CSV files (paths chosen and checked by the server). kind:
    table: any result types (one group), objects or all of a kind, per phase, one file;
    structures: PLAXIS's structure tables (forces with envelopes, or displacements), one file per
                phase x structure x quantity (or combined), with a summary and an envelope over phases;
    anchors: X, Y, Z, N of every node-to-node anchor, fixed-end anchor and cable in each phase, one file."""

    require_output(s)
    kind = args.get("kind") or "table"
    if kind not in ("table", "structures", "anchors"):
        raise HelperError("INVALID_ARGUMENT", "kind is table, structures or anchors.")
    folder = args.get("folder")
    if not folder:
        raise HelperError("INVALID_ARGUMENT", "folder is required.")
    phase_spec = args.get("phases") or []
    if not phase_spec:
        raise HelperError("INVALID_ARGUMENT", "phases is required (a list, or \"all\").")
    overwrite = bool(args.get("overwrite"))
    prefix = re.sub(r"[^A-Za-z0-9_.-]+", "_", args.get("prefix") or "export").strip("_") or "export"

    def path_for(*parts):
        name = "_".join(re.sub(r"[^A-Za-z0-9_.-]+", "_", str(p)).strip("_") for p in (prefix,) + parts) + ".csv"
        path = os.path.join(folder, name)
        if os.path.exists(path) and not overwrite:
            raise HelperError("FILE_EXISTS", "%s exists; pass overwrite=true to replace it." % path)
        return path

    def runner(server, g, job):
        if not os.path.isdir(folder):
            os.makedirs(folder)
        phases = list(g.Phases)[1:] if phase_spec == "all" else [find_phase(g, p) for p in phase_spec]
        files, inactive, no_results, summary, envelope = [], {}, [], {}, {}
        if kind == "table":
            types = args.get("result_types") or []
            if not types:
                raise HelperError("INVALID_ARGUMENT", "result_types is required for kind=table.")
            rtypes = [result_type(g, t) for t in types]
            group = group_of_type(types[0])
            objects = objects_matching(g, args["objects"]) if args.get("objects") else [(None, None, group)]
            path = path_for("table")
            count = 0
            with open(path, "w", newline="", encoding="utf-8") as handle:
                writer = csv.writer(handle)
                writer.writerow(["phase", "identification", "object", "X", "Y", "Z"] +
                                [t.partition(".")[2] for t in types])
                for phase in phases:
                    if not has_results(phase):
                        no_results.append(v.name_of(phase))
                        continue
                    for name, obj, _ in objects:
                        job.check_cancel()
                        job.current = {"phase": v.name_of(phase), "object": name, "rows": count}
                        try:
                            cols = coordinates(g, obj, phase, group) + [fetch(g, obj, phase, r) for r in rtypes]
                        except HelperError as exc:
                            if exc.code == "NO_RESULTS":
                                inactive.setdefault(v.name_of(phase), []).append(name)
                                continue
                            raise
                        for row in zip(*cols):
                            writer.writerow([v.name_of(phase), v.plain(v.get(phase, "Identification")),
                                             name or "(all)"] + list(row))
                            count += 1
            files.append({"file": os.path.basename(path), "rows": count})
        elif kind == "anchors":
            if args.get("objects"):
                anchors = [(n, o, grp) for n, o, grp in objects_matching(g, args["objects"]) if grp in ANCHOR_GROUPS]
            else:
                anchors = [(n, o, grp) for n, o, _, grp in catalog(g, kinds=("anchor", "fixed_end_anchor", "cable"))]
            path = path_for("anchors")
            count = 0
            with open(path, "w", newline="", encoding="utf-8") as handle:
                writer = csv.writer(handle)
                writer.writerow(["phase", "anchor", "X", "Y", "Z", "N"])
                for phase in phases:
                    if not has_results(phase):
                        no_results.append(v.name_of(phase))
                        continue
                    for name, obj, group in anchors:
                        job.check_cancel()
                        job.current = {"phase": v.name_of(phase), "anchor": name}
                        try:
                            cols = coordinates(g, obj, phase, group) + \
                                [fetch(g, obj, phase, getattr(g.ResultTypes, group).N)]
                        except HelperError:
                            writer.writerow([v.name_of(phase), name, "", "", "", ""])
                            inactive.setdefault(v.name_of(phase), []).append(name)
                            continue
                        for row in zip(*cols):
                            writer.writerow([v.name_of(phase), name] + list(row))
                            count += 1
            files.append({"file": os.path.basename(path), "rows": count})
        else:
            if args.get("objects"):
                objects = objects_matching(g, args["objects"])
            else:
                objects = [(n, o, grp) for n, o, _, grp in catalog(g, kinds=("plate",))]
            quantities = args.get("quantities") or ["forces", "displacements"]
            combined = bool(args.get("combined"))
            writers = {}
            try:
                for phase in phases:
                    pname = v.name_of(phase)
                    if not has_results(phase):
                        no_results.append(pname)
                        continue
                    for name, obj, group in objects:
                        for quantity in quantities:
                            job.check_cancel()
                            job.current = {"phase": pname, "object": name, "quantity": quantity,
                                           "files": len(files)}
                            try:
                                headers, rows = structure_rows(g, name, obj, group, phase, quantity)
                            except HelperError as exc:
                                if exc.code == "NO_RESULTS":
                                    inactive.setdefault(pname, []).append(name)
                                    break
                                raise
                            if combined:
                                key = (quantity, group)
                                if key not in writers:
                                    path = path_for(quantity, group, "all")
                                    handle = open(path, "w", newline="", encoding="utf-8")
                                    writer = csv.writer(handle)
                                    writer.writerow(["phase", "object"] + headers)
                                    writers[key] = [handle, writer, path, 0]
                                for row in rows:
                                    writers[key][1].writerow([pname, name] + row)
                                writers[key][3] += len(rows)
                            else:
                                path = path_for(pname, name, quantity)
                                with open(path, "w", newline="", encoding="utf-8") as handle:
                                    writer = csv.writer(handle)
                                    writer.writerow(headers)
                                    writer.writerows(rows)
                                files.append({"file": os.path.basename(path), "rows": len(rows)})
                            cols = stats(headers, rows)
                            entry = {"phase": pname}
                            for k in SUMMARY_KEYS[quantity]:
                                if k in cols:
                                    entry[k] = [cols[k]["min"], cols[k]["max"]]
                                    env = envelope.setdefault(name, {}).setdefault(k, {
                                        "min": cols[k]["min"], "max": cols[k]["max"], "min_phase": pname,
                                        "max_phase": pname, "min_at": cols[k].get("min_at"),
                                        "max_at": cols[k].get("max_at")})
                                    if cols[k]["min"] < env["min"]:
                                        env.update(min=cols[k]["min"], min_phase=pname, min_at=cols[k].get("min_at"))
                                    if cols[k]["max"] > env["max"]:
                                        env.update(max=cols[k]["max"], max_phase=pname, max_at=cols[k].get("max_at"))
                            summary.setdefault(name, {}).setdefault(quantity, []).append(entry)
            finally:
                for handle, _, path, rows in writers.values():
                    handle.close()
                    files.append({"file": os.path.basename(path), "rows": rows})
        out = {"kind": kind, "folder": folder, "files": files, "units": UNITS}
        if inactive:
            out["inactive"] = inactive
        if no_results:
            out["no_results"] = no_results
            out["no_results_note"] = "Phases without results in Output are not exported (they would read as zeros)."
        if summary:
            out["per_phase"] = summary
            out["per_phase_columns"] = "[min, max] per phase"
            out["envelope"] = envelope
        return out

    return s.start_job("export_results", {"kind": kind, "folder": folder}, runner, exclusive=True)


def register(s):
    for name, func in (("list_result_types", list_result_types), ("get_results", get_results),
                       ("list_steps", list_steps), ("get_curve", get_curve), ("list_structures", list_structures)):
        s.register(name, func, READ)
    s.register("export_results", export_results, WRITE)
