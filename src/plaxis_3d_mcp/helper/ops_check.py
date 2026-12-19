"""Checks in PLAXIS Input: the phase chain (staging against each phase's parent) and the design approaches
(partial factors, their material links, which phases use them, unlabelled loads); material-factor links."""

import json
import os

from .errors import HelperError, from_plaxis
from .session import READ, WRITE
from . import staging
from . import values as v
from .ops_inspect import find_phase, phases_of

LINKS_KEY = "plaxis_3d_mcp_material_links"
OLDER_LINKS_KEYS = ("plaxis_mcp_material_links",)  # links recorded by earlier tools are shown too
WATER_KINDS = staging.WATER_KINDS


def _require_input(s):
    if s.program != "input":
        raise HelperError("WRONG_PROGRAM", "Checks run in PLAXIS Input (target=\"input\").")


# -- phase chain -----------------------------------------------------------------------------------------

def _phase_chain(s, args):
    names = args.get("phases") or "all"
    chosen = staging.selection(args.get("kinds"))
    shown = 10 if args.get("max_differences") is None else max(0, int(args.get("max_differences")))

    def runner(server, g, job):
        phases = phases_of(g)
        audited = phases[1:] if names == "all" else [find_phase(g, n) for n in names]
        by_name = dict((v.name_of(p), p) for p in phases)
        parent_of = dict((v.name_of(p), v.name_of(v.get(p, "PreviousPhase"))) for p in phases)
        cells = []  # (kind, item, prop)
        governed_by = {}  # cell index -> {governing property: its cell index} (same object)
        aux = set()  # cells read only for the water check (their kind was filtered out): never compared
        chosen_kinds = [kind for kind, _, _ in chosen]
        extra = [(kind, collections, WATER_CHECK_PROPS[kind]) for kind, collections, _ in staging.selection()
                 if kind in WATER_CHECK_PROPS and kind not in chosen_kinds]
        for kind, collections, props in list(chosen) + extra:
            helper_only = kind not in chosen_kinds
            for item in staging.objects(g, kind, collections):
                governing = {}
                for prop in staging.props_of(item, props):
                    if staging.governs(kind, prop):
                        governing[prop] = len(cells)
                    elif governing:
                        governed_by[len(cells)] = dict(governing)
                    if helper_only:
                        aux.add(len(cells))
                    cells.append((kind, item, prop))
        cache, unreadable, applied = {}, {}, {}

        def own(name, index):
            key = (name, index)
            if key not in cache:
                job.check_cancel()
                kind, item, prop = cells[index]
                try:
                    cache[key] = staging.cell(item, prop, by_name[name])[0]
                except HelperError:
                    cache[key] = None
                    unreadable[name] = unreadable.get(name, 0) + 1
            return cache[key]

        def value(name, index):
            """The value that applies: own, else inherited through PreviousPhase (not the phase list order);
            NOT_USED (and not read) when the object's Behaviour/Distribution there does not use it."""
            key = (name, index)
            if key in applied:
                return applied[key]
            governing = governed_by.get(index)
            if governing:
                mode = dict((prop, value(name, i)) for prop, i in governing.items())
                if not staging.used(cells[index][0], cells[index][2], mode):
                    applied[key] = staging.NOT_USED
                    return staging.NOT_USED
            found, walk, seen = None, name, 0
            while walk and seen < 500:
                found = own(walk, index)
                if found is not None:
                    break
                walk, seen = parent_of.get(walk), seen + 1
            applied[key] = found
            return found

        # the audited phases and their parents are read in full; older phases only where a value is inherited
        full = []
        for phase in audited:
            for name in (v.name_of(phase), parent_of.get(v.name_of(phase))):
                if name and name not in full:
                    full.append(name)
        effective = {}
        for position, name in enumerate(full):
            job.current = {"reading": name, "phase": "%d of %d" % (position + 1, len(full)), "values": len(cells)}
            effective[name] = [value(name, i) for i in range(len(cells))]
        own_unset = dict((name, sum(1 for i in range(len(cells))
                                    if i not in aux and (name, i) in cache and cache[(name, i)] is None))
                         for name in full)

        def uses_previous_pressures(name):
            return v.get(by_name[name], "PorePresCalcType") == staging.PORE_PRESSURES_FROM_PREVIOUS

        def water_source(name):
            seen = 0
            while name and uses_previous_pressures(name) and seen < 200:
                name, seen = parent_of.get(name), seen + 1
            return name

        def values_of(name):
            if name not in effective:
                effective[name] = [value(name, i) for i in range(len(cells))]
            return effective[name]

        def diffs(a, b, ignore_water):
            out = []
            first, second = values_of(a), values_of(b)
            for index, (kind, item, prop) in enumerate(cells):
                if index in aux or (ignore_water and kind in WATER_KINDS):
                    continue
                if not staging.same(first[index], second[index]):
                    off = active_of.get(index)
                    if off is not None and first[off] is False and second[off] is False:
                        continue  # flow boundary inactive in both: its Behaviour/Distribution act on nothing
                    out.append(index)
            return out

        flow_active = dict((v.name_of(item), i) for i, (kind, item, prop) in enumerate(cells)
                           if kind == "flow_bc" and prop == "Active")
        active_of = dict((i, flow_active[v.name_of(item)]) for i, (kind, item, prop) in enumerate(cells)
                         if kind == "flow_bc" and prop in ("Behaviour", "Distribution")
                         and v.name_of(item) in flow_active)
        water_check = _water_check(g, cells, values_of, by_name)
        sources = set()  # water source phases: read for the water comparison, not counted as older values
        compared_water = any(cells[i][0] in WATER_KINDS for i in range(len(cells)) if i not in aux)

        report, flagged, water_flagged = [], [], []
        for phase in audited:
            name = v.name_of(phase)
            parent = parent_of.get(name)
            row = {"phase": name, "identification": v.plain(v.get(phase, "Identification")), "previous_phase": parent}
            if parent is None or parent not in effective:
                row["note"] = "No previous phase."
                report.append(row)
                continue
            ignore_water = uses_previous_pressures(name)
            found = diffs(parent, name, ignore_water)
            water_from = parent
            if not ignore_water:
                source = water_source(parent)
                sources.add(source)
                if source and source != parent:
                    water_from = source
                    found = [i for i in found if cells[i][0] not in WATER_KINDS] + \
                        [i for i in diffs(source, name, False) if cells[i][0] in WATER_KINDS]
                    if compared_water:
                        row["water_compared_with"] = source
                        row["water_compared_note"] = (
                            "%s takes its pore pressures from the previous phase, so water values (water conditions, "
                            "flow boundaries) are compared with %s, the last phase that calculated them; "
                            "\"previous\" for those is %s's value." % (parent, source, source))
                found_water = water_check(name, water_from)
                if found_water:
                    row.update(found_water)
                    water_flagged.append(name)
            else:
                row["water_note"] = "Takes its pore pressures from the previous phase: water values not compared."
            row["inherited"] = own_unset.get(name, 0)
            if unreadable.get(name):
                row["unreadable"] = unreadable[name]
            row["difference_count"] = len(found)
            by_kind = {}
            for i in found:
                by_kind[cells[i][0]] = by_kind.get(cells[i][0], 0) + 1
            row["differences_by_kind"] = by_kind
            row["differences"] = [{"kind": cells[i][0], "object": v.name_of(cells[i][1]), "property": cells[i][2],
                                   "previous": values_of(water_from if cells[i][0] in WATER_KINDS else parent)[i],
                                   "value": values_of(name)[i]}
                                  for i in found[:shown]]
            # a parent that looks wrong: another phase read here is much closer (water and flow values left out:
            # they differ for reasons of their own, e.g. pressures taken from the previous phase)
            dry = len(diffs(parent, name, True))
            descendants = set()
            for other in full:
                walk = other
                while walk:
                    if walk == name:
                        descendants.add(other)
                        break
                    walk = parent_of.get(walk)
            best = None
            if dry >= 3:
                for other in full:
                    if other in descendants or other == parent:
                        continue
                    count = len(diffs(other, name, True))
                    if best is None or count < best[1]:
                        best = (other, count)
            if best and best[1] * 2 <= dry and dry - best[1] >= 3:
                row["parent_suspect"] = {"closer_phase": best[0], "differences_vs_closer": best[1],
                                         "differences_vs_previous": dry,
                                         "note": "Staged like %s rather than like its previous phase: check "
                                                 "PreviousPhase." % best[0]}
                flagged.append(name)
            report.append(row)
        return {"check": "phase_chain", "phases_checked": len(audited), "values_per_phase": len(cells) - len(aux),
                "phases_read_in_full": len(full),
                "older_values_read": sum(1 for (phase_name, i) in cache
                                         if phase_name not in full and phase_name not in sources and i not in aux),
                "phases": report, "flagged": flagged,
                "water_check": water_flagged, "water_check_note": WATER_CHECK_NOTE,
                "note": "Values compared are those that apply in each phase (own, or inherited through "
                        "PreviousPhase). \"(not used)\": a value the object does not use in that phase: one its "
                        "Behaviour or Distribution does not use (e.g. Href under start/end values), or any value of "
                        "an inactive flow boundary; it is not compared."}

    return s.start_job("check_phase_chain", {"phases": names}, runner, exclusive=True)


WATER_CHECK_NOTE = (
    "Phases that calculate pore pressures, checked for: active_dry_clusters (active soil clusters whose water "
    "conditions are Dry, with their extent: Dry is right only above the phase's water level or excavation head; "
    "an active cluster at or below it should be Global level or Head); head_not_at_surface_level (active "
    "horizontal Head boundaries with one head over the surface (Uniform, Start/end values with h_start = h_end, or "
    "Vertical/Horizontal increment with Hinc 0) that is not their own level: right for an excavation surface only "
    "when the head equals the excavation level, so check each one; a water table below the surface is a valid "
    "reason); head_inside_active_soil (active horizontal Head boundaries with active soil on more than half of "
    "them: a head inside the ground, usually a level's boundary switched on before it is dug). In a steady-state "
    "phase, the excavation surfaces left by what was dug since the last phase that "
    "calculated pore pressures (compared_with; a dug volume's base, unless more dug soil lies right below it or "
    "soil stays on it, e.g. a berm) are checked for: no_head_at_excavation_level (no active Head boundary on the "
    "surface), head_covers_part_of_excavation (boundaries at that level cover only part of it in plan), "
    "head_above_excavation_level (active Head boundaries above it, over it in plan, e.g. the previous excavation "
    "surface's boundary left on). Plan areas come from bounding boxes, so shapes are approximate; soils and boundaries "
    "around the excavation in plan (a soil ring around a shaft, the ground surface with the shaft cut out) are left "
    "out, as their boxes say nothing about the inside. The values these "
    "checks need are read even when kinds leaves their kind out. water_check names the phases; the details are in "
    "each phase's entry.")
_LEVEL_TOLERANCE = 0.01
_PROBE = 0.05  # how far above or below a level the soil there is looked up
_COVERED = 0.95  # a head boundary covering less of the excavated area than this, in plan, is reported
# what the water check reads of each kind, also when the kinds filter leaves the kind out
WATER_CHECK_PROPS = {"soil": ("Active",), "water_conditions": ("Conditions",),
                     "flow_bc": ("Active", "Behaviour?", "Distribution?", "Href?", "Hinc?", "h_start?", "h_end?")}


def _union_area(rects):
    """Area of the union of rectangles (xmin, xmax, ymin, ymax) in plan."""

    rects = [r for r in rects if r[1] > r[0] and r[3] > r[2]]
    xs = sorted(set(x for r in rects for x in r[:2]))
    ys = sorted(set(y for r in rects for y in r[2:]))
    area = 0.0
    for i in range(len(xs) - 1):
        cx = (xs[i] + xs[i + 1]) / 2.0
        for j in range(len(ys) - 1):
            cy = (ys[j] + ys[j + 1]) / 2.0
            if any(r[0] <= cx <= r[1] and r[2] <= cy <= r[3] for r in rects):
                area += (xs[i + 1] - xs[i]) * (ys[j + 1] - ys[j])
    return area


def _clip(r, to):
    return (max(r[0], to[0]), min(r[1], to[1]), max(r[2], to[2]), min(r[3], to[3]))


def _water_check(g, cells, values_of, by_name):
    """check(phase name, water source name) -> {finding: details} for one phase that calculates pore pressures.
    The water source is the last phase before it that calculated pore pressures (its parent, unless that one takes
    them from its own previous phase): what was excavated since then gets a head in this phase.

    PLAXIS 3D's vertical axis is z: a flow boundary's head and an excavation's level are z values; a horizontal
    boundary is a surface whose box has zmin == zmax."""

    from .ops_inspect import soil_water, bounding_box
    soil_cell, water_cell, flow = {}, {}, {}
    for index, (kind, item, prop) in enumerate(cells):
        if kind == "soil" and prop == "Active":
            soil_cell[v.name_of(item)] = (item, index)
        elif kind == "water_conditions" and prop == "Conditions":
            water_cell[v.name_of(item)] = index
        elif kind == "flow_bc" and prop in ("Active", "Behaviour", "Distribution", "Href", "Hinc", "h_start",
                                            "h_end"):
            flow.setdefault(v.name_of(item), [item, {}])[1][prop] = index
    pairs = []
    if soil_cell and water_cell:
        for _, soil, water in soil_water(g):
            if v.name_of(soil) in soil_cell and v.name_of(water) in water_cell:
                pairs.append((v.name_of(soil), soil_cell[v.name_of(soil)][1], water_cell[v.name_of(water)]))
    boxes = {}

    def box(name, item):
        if name not in boxes:
            try:
                boxes[name] = bounding_box(item) or {}
            except Exception:
                boxes[name] = {}
        return boxes[name]

    def extent(b):
        return dict((axis, [b.get(axis + "min"), b.get(axis + "max")]) for axis in ("x", "y", "z"))

    def number(x):
        return isinstance(x, (int, float)) and not isinstance(x, bool)

    def one_head(current, idx):
        """The single head over a horizontal surface, or None when it varies or is unknown."""

        distribution = staging._norm(current[idx["Distribution"]]) if "Distribution" in idx else "uniform"
        get = lambda prop: current[idx[prop]] if prop in idx else None
        if "start" in distribution:
            first, second = get("h_start"), get("h_end")
            return first if number(first) and number(second) and abs(first - second) <= 1e-9 else None
        if "incr" in distribution:
            return get("Href") if number(get("Hinc")) and abs(get("Hinc")) <= 1e-12 else None
        return get("Href") if "uniform" in distribution else None  # linear (and unknown): varies, not judged

    def horizontal_heads(name):
        """[(boundary, its box, its single head or None)] for active Head boundaries on horizontal surfaces."""
        current, out = values_of(name), []
        for bc, (item, idx) in flow.items():
            if "Active" not in idx or "Behaviour" not in idx:
                continue
            if current[idx["Active"]] is not True or not staging.same(current[idx["Behaviour"]], "head"):
                continue
            b = box(bc, item)
            if not b or not number(b.get("zmin")) or not number(b.get("zmax")) or abs(b["zmax"] - b["zmin"]) > 1e-6:
                continue
            out.append((bc, b, one_head(current, idx)))
        return out

    def plan(b):
        return (b["xmin"], b["xmax"], b["ymin"], b["ymax"]) if all(
            number(b.get(k)) for k in ("xmin", "xmax", "ymin", "ymax")) else None

    def inside(r, x, y):
        return r[0] <= x <= r[1] and r[2] <= y <= r[3]

    def grid(within, edges):
        """Plan cells (xmin, xmax, ymin, ymax) inside some rect of within, cut at every edge of within and edges,
        so that each cell lies wholly inside or outside each of those rects."""

        xs = sorted(set(c for r in within + edges for c in r[:2]))
        ys = sorted(set(c for r in within + edges for c in r[2:]))
        out = []
        for i in range(len(xs) - 1):
            cx = (xs[i] + xs[i + 1]) / 2.0
            for j in range(len(ys) - 1):
                cy = (ys[j] + ys[j + 1]) / 2.0
                if any(inside(r, cx, cy) for r in within):
                    out.append((xs[i], xs[i + 1], ys[j], ys[j + 1]))
        return out

    def centre(c):
        return (c[0] + c[1]) / 2.0, (c[2] + c[3]) / 2.0

    def area_of(cells_):
        return sum((c[1] - c[0]) * (c[3] - c[2]) for c in cells_)

    soil_boxes = []

    def all_soil_boxes():
        if not soil_boxes:
            for soil, (item, i) in soil_cell.items():
                b = box(soil, item)
                if plan(b) and number(b.get("zmin")) and number(b.get("zmax")):
                    soil_boxes.append((soil, i, b))
            soil_boxes.append(None)  # marks the list as built (also when no soil has a box)
        return [entry for entry in soil_boxes if entry is not None]

    def occupant(current, x, y, z):
        """Whether the soil at a point is active (True), not (False), or None where no soil box holds it. Boxes
        nest: a soil ring around a shaft has a box holding the shaft column, so the smallest box holding the point
        is taken as the soil there."""

        holding = [(plan_area(b), b["zmax"] - b["zmin"], i) for soil, i, b in all_soil_boxes()
                   if b["xmin"] <= x <= b["xmax"] and b["ymin"] <= y <= b["ymax"] and b["zmin"] <= z <= b["zmax"]]
        if not holding:
            return None
        return current[min(holding)[2]] is True

    def plan_area(b):
        return (b["xmax"] - b["xmin"]) * (b["ymax"] - b["ymin"])

    def soil_edges(region):
        return [_clip(plan(b), region) for _, _, b in all_soil_boxes()]

    def surrounds(outer, inner):
        """Whether a plan box holds another and is larger: a boundary around the excavation (the ground surface
        with the shaft cut out), whose box says nothing about the inside."""

        return outer[0] <= inner[0] + _LEVEL_TOLERANCE and outer[1] >= inner[1] - _LEVEL_TOLERANCE and \
            outer[2] <= inner[2] + _LEVEL_TOLERANCE and outer[3] >= inner[3] - _LEVEL_TOLERANCE and \
            (outer[0] < inner[0] - _LEVEL_TOLERANCE or outer[1] > inner[1] + _LEVEL_TOLERANCE or
             outer[2] < inner[2] - _LEVEL_TOLERANCE or outer[3] > inner[3] + _LEVEL_TOLERANCE)

    def surfaces(current, dug, head_plans):
        """[(level, soils, exposed plan cells)]: the excavation surfaces left by the dug soils: the base of a dug
        soil where, in plan, the soil right below is still there and the soil right above is not (a berm left on
        it is). The soil at a point is the one with the smallest box holding it."""

        dug_boxes = [(soil, box(soil, soil_cell[soil][0])) for soil in dug]
        dug_boxes = [(soil, b) for soil, b in dug_boxes if plan(b) and number(b.get("zmin")) and number(b.get("zmax"))]
        levels = []
        for _, b in sorted(dug_boxes, key=lambda pair: pair[1]["zmin"]):
            if not any(abs(b["zmin"] - level) <= _LEVEL_TOLERANCE for level in levels):
                levels.append(b["zmin"])
        out = []
        for level in levels:
            at = [(soil, plan(b)) for soil, b in dug_boxes if abs(b["zmin"] - level) <= _LEVEL_TOLERANCE]
            rects = [r for _, r in at]
            reach = (min(r[0] for r in rects), max(r[1] for r in rects), min(r[2] for r in rects),
                     max(r[3] for r in rects))
            exposed = []
            for c in grid(rects, soil_edges(reach) + [_clip(h, reach) for h in head_plans]):
                x, y = centre(c)
                below, above_ = occupant(current, x, y, level - _PROBE), occupant(current, x, y, level + _PROBE)
                if below is not False and above_ is not True:
                    exposed.append(c)
            if area_of(exposed) > 1e-6:
                soils = [soil for soil, r in at if any(inside(r, *centre(c)) for c in exposed)]
                out.append((level, soils, exposed))
        return out

    def covered(cells_, rects):
        return area_of([c for c in cells_ if any(inside(r, *centre(c)) for r in rects)])

    def dug_boxes_of(soils):
        return [b for b in (box(soil, soil_cell[soil][0]) for soil in soils) if plan(b)]

    def extent_of(boxes_):
        rects = [plan(b) for b in boxes_]
        return (min(r[0] for r in rects), max(r[1] for r in rects), min(r[2] for r in rects), max(r[3] for r in rects))

    def check(name, before_name):
        found = {}
        current = values_of(name)
        dry = [dict(soil=soil, **extent(box(soil, soil_cell[soil][0]))) for soil, si, wi in pairs
               if current[si] is True and staging.same(current[wi], "dry")]
        if dry:
            found["active_dry_clusters"] = dry
        heads = horizontal_heads(name)
        off_level = [{"flow_bc": bc, "head": head, "surface_z": b["zmin"], "x": [b.get("xmin"), b.get("xmax")],
                      "y": [b.get("ymin"), b.get("ymax")]}
                     for bc, b, head in heads if number(head) and abs(head - b["zmin"]) > _LEVEL_TOLERANCE]
        if off_level:
            found["head_not_at_surface_level"] = off_level
        buried = []
        for bc, b, head in heads:
            r = plan(b)
            if not r or (r[1] - r[0]) * (r[3] - r[2]) <= 0:
                continue
            cells_ = grid([r], soil_edges(r))
            share = area_of([c for c in cells_ if occupant(current, centre(c)[0], centre(c)[1],
                                                           b["zmin"] + _PROBE) is True]) / area_of(cells_)
            if share > 0.5:
                buried.append({"flow_bc": bc, "surface_z": b["zmin"], "head": head,
                               "covered_by_active_soil": round(share, 3)})
        if buried:
            found["head_inside_active_soil"] = {
                "boundaries": buried,
                "note": "Active Head boundaries with active soil on them (from bounding boxes): a head inside the "
                        "ground, usually an excavation level's boundary switched on before that level is dug or "
                        "left on under soil. Switch it on only once the soil above it is excavated."}
        if not before_name or "steady" not in str(v.shown(by_name[name], "PorePresCalcType") or "").lower():
            return found
        before = values_of(before_name)
        dug = [soil for soil, (item, i) in soil_cell.items() if before[i] is True and current[i] is False]
        missing, partial, above = [], [], {}
        for level, soils, cells_ in surfaces(current, dug, [plan(b) for _, b, _ in heads if plan(b)]):
            total = area_of(cells_)
            inner = extent_of(dug_boxes_of(soils))
            at_level = [(bc, plan(b)) for bc, b, _ in heads if abs(b["zmin"] - level) <= _LEVEL_TOLERANCE and plan(b)
                        and not surrounds(plan(b), inner)]
            share = covered(cells_, [r for _, r in at_level]) / total
            entry = {"level": level, "excavated": soils, "area": round(total, 3)}
            if share <= 1e-6:
                missing.append(entry)
            elif share < _COVERED:
                partial.append(dict(entry, covered_fraction=round(share, 3),
                                    boundaries=[bc for bc, r in at_level if covered(cells_, [r]) > 1e-6]))
            for bc, b, head in heads:
                if b["zmin"] > level + _LEVEL_TOLERANCE and plan(b) and covered(cells_, [plan(b)]) > 1e-6 and \
                        bc not in above and not surrounds(plan(b), extent_of(dug_boxes_of(dug))):
                    above[bc] = {"flow_bc": bc, "surface_z": b["zmin"], "head": head, "above_level": level}
        if missing:
            found["no_head_at_excavation_level"] = {
                "levels": missing, "compared_with": before_name,
                "note": "No active Head boundary on these excavation surfaces (excavated since %s): they get no "
                        "head in this steady-state phase." % before_name}
        if partial:
            found["head_covers_part_of_excavation"] = {
                "levels": partial, "compared_with": before_name,
                "note": "Active Head boundaries at these excavation levels cover only part of the exposed surface "
                        "in plan (worked out from bounding boxes, so a boundary cut diagonally is not seen): check "
                        "that the rest has a head (a boundary switched off, or one not created)."}
        if above:
            found["head_above_excavation_level"] = {
                "boundaries": list(above.values()), "compared_with": before_name,
                "note": "Active Head boundaries above an excavation surface of this phase, over it in plan: "
                        "usually the previous excavation surface's boundary left switched on. Switch it off "
                        "unless it is meant to act here."}
        return found

    return check


# -- design approaches ------------------------------------------------------------------------------------

def _table(approach, name):
    """A factor table is a list property whose own .value is a number: iterate the property itself."""
    try:
        return list(getattr(approach, name))
    except Exception:
        return []


def _factor_table(table):
    rows = []
    for entry in list(table or []):
        label = v.get(entry, "Description")
        factor = v.get(entry, "Factor")
        row = {"label": v.name_of(label), "description": v.plain(v.get(label, "Identification")) if label is not None
               else None, "factor": factor}
        if factor == -1:
            row["not_set"] = True
        rows.append(row)
    return rows


def recorded_links(approach):
    raw = v.get(approach, "Metadata")
    try:
        data = json.loads(raw) if isinstance(raw, str) and raw else {}
    except ValueError:
        return []
    out = []
    for key in (LINKS_KEY,) + OLDER_LINKS_KEYS:
        links = data.get(key) if isinstance(data, dict) else None
        try:
            links = json.loads(links) if isinstance(links, str) else (links or [])
        except ValueError:
            links = []
        out.extend(tuple(link) for link in links if isinstance(link, (list, tuple)) and len(link) == 3)
    return out


def _active_in(item, prop, phase, parents):
    value, _, _ = staging.effective(item, prop, phase, parents)
    return value


def _design_approach(s, args):
    g = s.g
    project = v.plain(v.get(v.get(g, "Project"), "Filename")) or ""
    approaches = list(v.get(g, "DesignApproaches") or [])
    phases = phases_of(g)
    used = {}
    without = []
    for phase in phases[1:]:
        approach = v.get(phase, "DesignApproach")
        if approach is None:
            without.append(v.name_of(phase))
        else:
            used.setdefault(v.name_of(approach), []).append(v.name_of(phase))
    looks_c2 = "C2" in os.path.basename(project).upper() or any(
        "C2" in (v.plain(v.get(a, "Identification")) or "").upper() for a in approaches if v.name_of(a) in used)
    details, warnings = {}, []
    for approach in approaches:
        name = v.name_of(approach)
        ident = v.plain(v.get(approach, "Identification")) or ""
        materials = _factor_table(_table(approach, "MaterialFactorTable"))
        loads = _factor_table(_table(approach, "LoadFactorTable"))
        links = recorded_links(approach)
        details[name] = {"identification": ident, "material_factors": materials, "load_factors": loads,
                         "recorded_links": len(links), "used_by": used.get(name, [])}
        if name not in used:
            continue
        reduces = [m for m in materials if isinstance(m["factor"], (int, float)) and m["factor"] > 1]
        if not materials:
            warnings.append("%s (%s): its material factor table read as empty, so whether it reduces soil "
                            "strengths is unknown (not a finding). Read the rows with read_values or inspect "
                            "(%s.MaterialFactorTable[0], [1], ...) before reporting." % (name, ident, name))
        elif ("C2" in ident.upper() or looks_c2) and not reduces:
            warnings.append("%s (%s) is used, but none of its material factors is above 1: soil strengths are "
                            "not reduced." % (name, ident))
        elif reduces and not links:
            warnings.append("%s has material factors above 1 (%s) but no links were recorded through this server. "
                            "PLAXIS cannot report links: confirm them in PLAXIS (Design approaches > Materials) "
                            "or set them with factor_links. Without links the factors do nothing."
                            % (name, ", ".join(str(m["description"] or m["label"]) for m in reduces)))
    initial_approach = v.get(phases[0], "DesignApproach") if phases else None
    if initial_approach is not None:
        entry = details.setdefault(v.name_of(initial_approach), {})
        entry["set_on_initial_phase"] = True
        if isinstance(entry.get("used_by"), list) and v.name_of(phases[0]) not in entry["used_by"]:
            entry["used_by"].insert(0, v.name_of(phases[0]))
        warnings.append("The initial phase %s has design approach %s. An initial phase (K0 procedure or gravity "
                        "loading) normally has none: report it to the engineer."
                        % (v.name_of(phases[0]), v.name_of(initial_approach)))
    if looks_c2 and not used:
        warnings.append("The model looks like a C2 case, but no phase uses a design approach: every result is "
                        "unfactored.")
    elif looks_c2 and without:
        warnings.append("Phases without a design approach: %s (fine for an initial or 'nil' phase)."
                        % ", ".join(without[:20]))
    unlabelled, parents = [], {}
    factored = [p for p in phases[1:] if v.get(p, "DesignApproach") is not None]
    for collection in ("SurfaceLoads", "LineLoads", "PointLoads"):
        for item in list(v.get(g, collection) or []):
            for phase in factored:
                try:
                    if _active_in(item, "Active", phase, parents) and _active_in(item, "LoadFactorLabel", phase,
                                                                                 parents) is None:
                        unlabelled.append({"load": v.name_of(item), "phase": v.name_of(phase)})
                except HelperError:
                    continue
    if unlabelled:
        warnings.append("%d active load(s) in factored phases have no load factor label, so no load factor "
                        "applies to them." % len(unlabelled))
    return {"check": "design_approach", "project": project, "looks_like_c2": looks_c2,
            "design_approaches": details, "phases_without_design_approach": without,
            "unlabelled_loads": unlabelled[:50], "verdict": "check" if warnings else "ok", "warnings": warnings,
            "cannot_check": "Whether factors reach the results: after calculating, compare a factored phase's wall "
                            "forces with the unfactored case; identical values mean the factors were not applied."}


def check_model(s, args):
    _require_input(s)
    check = args.get("check")
    if check == "phase_chain":
        return _phase_chain(s, args)
    if check == "design_approach":
        return _design_approach(s, args)
    raise HelperError("INVALID_ARGUMENT", "check is phase_chain or design_approach.")


# -- material factor links ------------------------------------------------------------------------------

def factor_links(s, args):
    """Without `set`: each design approach's factors and the links recorded through this server.
    With `set` {label, materials ("all_soils" or names), parameters, dry_run}: link the parameters."""

    _require_input(s)
    g = s.g
    approaches = list(v.get(g, "DesignApproaches") or [])
    change = args.get("set")
    if not change:
        wanted = args.get("design_approach")
        rows = []
        for approach in approaches:
            if wanted and wanted not in (v.name_of(approach), v.plain(v.get(approach, "Identification"))):
                continue
            grouped = {}
            for material, parameter, label in recorded_links(approach):
                grouped.setdefault(label, []).append("%s.%s" % (material, parameter))
            rows.append({"design_approach": v.name_of(approach),
                         "identification": v.plain(v.get(approach, "Identification")),
                         "material_factors": _factor_table(_table(approach, "MaterialFactorTable")),
                         "load_factors": _factor_table(_table(approach, "LoadFactorTable")),
                         "recorded_links": grouped})
        return {"design_approaches": rows,
                "caveat": "PLAXIS cannot report material links; only links made through this server (recorded in "
                          "the project's metadata) are shown, so an empty list does not prove there are none."}
    approach = None
    for candidate in approaches:
        if args.get("design_approach") in (v.name_of(candidate), v.plain(v.get(candidate, "Identification"))):
            approach = candidate
    if approach is None:
        raise HelperError("NOT_FOUND", "No design approach %r." % args.get("design_approach"))
    label_name = change.get("label")
    label = v.resolve(g, label_name) if label_name else None
    if label is None:
        raise HelperError("INVALID_ARGUMENT", "set.label is required (e.g. \"MaterialFactorLabel_2\").")
    spec = change.get("materials") or "all_soils"
    if spec == "all_soils":
        materials = [m for m in list(g.Materials) if v.plain(v.get(m, "TypeName")) == "SoilMat"]
    else:
        materials = []
        for wanted in spec:
            match = [m for m in list(g.Materials)
                     if wanted in (v.name_of(m), v.plain(v.get(m, "Identification")))]
            if not match:
                raise HelperError("NOT_FOUND", "No material %r." % wanted)
            materials.extend(match)
    parameters = change.get("parameters") or []
    if not parameters:
        raise HelperError("INVALID_ARGUMENT", "set.parameters is required, e.g. [\"cRef\", \"phi\"].")
    triples, links, missing = [], [], []
    for material in materials:
        ident = v.plain(v.get(material, "Identification")) or v.name_of(material)
        for parameter in parameters:
            try:
                prop = getattr(material, parameter)
            except Exception:
                missing.append("%s.%s" % (ident, parameter))
                continue
            triples.extend([approach, prop, label])
            links.append([ident, parameter, label_name])
    out = {"design_approach": v.name_of(approach), "label": label_name,
           "label_description": v.plain(v.get(label, "Identification")), "dry_run": bool(change.get("dry_run")),
           "links": links, "linked_count": len(links)}
    if missing:
        out["skipped_missing_parameters"] = missing
    if change.get("dry_run") or not triples:
        return out
    try:
        g.adddesignapproachmateriallink(*triples)
    except Exception as exc:
        raise from_plaxis(exc, "PLAXIS could not link the parameters.")
    merged = dict(((m, p), l) for m, p, l in recorded_links(approach))
    for m, p, l in links:
        merged[(m, p)] = l
    record = sorted([m, p, l] for (m, p), l in merged.items())
    try:
        approach.setmetadata(LINKS_KEY, json.dumps(record))
    except Exception:
        out["record_note"] = "The links were made, but could not be recorded in the project's metadata."
    out["recorded_links_total"] = len(record)
    out["note"] = "PLAXIS cannot remove a link or report links; they are recorded in the project (save it)."
    return out


def register(s):
    s.register("check_model", check_model, READ)
    s.register("factor_links", factor_links, WRITE)
