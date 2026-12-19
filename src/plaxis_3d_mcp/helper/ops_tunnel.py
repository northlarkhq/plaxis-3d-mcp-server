"""Tunnels in PLAXIS 3D Input: describe them, create one from a short description, generate it, and map a tunnel to
the staged objects (plates, interfaces, soils, contractions) that staged construction switches.

What PLAXIS 3D 2025 has (seen live on a TBM model with four tunnels):
- structures mode: g.Tunnels[i] is a Tunnel with x/y/z (its origin), CrossSection (a TunnelCrossSection: ShapeType,
  WholeHalfMode, OrientationAxis1/2, Segments[j] with SegmentType "arc"/"line" and ArcProperties (Radius,
  CentralAngle ...) or LineProperties (Length ...), Subsections = inner sub-curves), Trajectory (a Polycurve with
  OrientationAxis1/2 and Segments[k].LineProperties.Length / StartAngle), Slicing (per trajectory segment:
  SlicingMethod, NumberOfSlices, SliceLength), PhasesDefinition (ExcavationMethod "tbm"/"natm", NumberOfSteps ...),
  SliceSurfaces (the lining surfaces, with .Plate/.PositiveInterface/.NegativeInterface/... once made) and
  SliceVolumes (inside volumes, with .Soil.Material). IsModifiedAfterGeneration says generatetunnel is due.
- the command "tunnel" takes three coordinates: origin, cross-section axis 1, cross-section axis 2.
- staged construction mode: the tunnel name is a group (SourceMappingForTunnel) of the geometric pieces the tunnel
  became; the staged plates/interfaces/soils hang off those pieces (their Parent). "activate <tunnel> <phase>"
  switches all of them.
"""

from .errors import HelperError, from_plaxis, plaxis_text
from .ops_edit import _require_input, go_to
from .ops_inspect import find_phase
from .session import READ, WRITE
from . import values as v

# features a lining surface can carry, as members of a slice surface
SURFACE_FEATURES = (("plate", "Plate"), ("positive_interface", "PositiveInterface"),
                    ("negative_interface", "NegativeInterface"), ("contraction", "SurfaceContraction"),
                    ("contraction", "Contraction"), ("surface_load", "SurfaceLoad"), ("drain", "SurfaceDrain"),
                    ("flow_bc", "SurfaceGroundwaterFlowBC"))
# staged collections a tunnel's pieces carry objects in, by kind
STAGED_COLLECTIONS = (("plate", "Plates"), ("interface", "Interfaces"), ("soil", "Soils"),
                      ("contraction", "SurfaceContractions"), ("surface_load", "SurfaceLoads"),
                      ("volume_strain", "VolumeStrains"), ("water_conditions", None))
DIRECTIONS = {"x": (1, 0, 0), "-x": (-1, 0, 0), "y": (0, 1, 0), "-y": (0, -1, 0), "z": (0, 0, 1), "-z": (0, 0, -1)}


# -- reading ------------------------------------------------------------------------------------------------

def tunnels(g):
    try:
        return list(g.Tunnels)
    except Exception:
        return []


def _num(value):
    value = v.plain(value)
    return round(value, 6) if isinstance(value, float) else value


def _text(obj, member):
    """A member as PLAXIS shows it: enumerations by their own name ("circular", "arc", "tbm")."""

    return v.shown(obj, member)


def _axes(obj):
    return {"axis1": [_num(v.get(obj, "OrientationAxis1" + c)) for c in "XYZ"],
            "axis2": [_num(v.get(obj, "OrientationAxis2" + c)) for c in "XYZ"]}


def _segment(segment):
    kind = _text(segment, "SegmentType")
    out = {"type": kind}
    if kind == "arc":
        props = v.get(segment, "ArcProperties")
        for key, member in (("radius", "Radius"), ("central_angle", "CentralAngle"), ("start_angle", "StartAngle"),
                            ("relative_start_angle", "RelativeStartAngle1"), ("length", "ArcLength")):
            out[key] = _num(v.get(props, member))
    else:
        props = v.get(segment, "LineProperties")
        for key, member in (("length", "Length"), ("start_angle", "StartAngle"),
                            ("relative_start_angle", "RelativeStartAngle1")):
            out[key] = _num(v.get(props, member))
    return out


def _segments(curve):
    return [_segment(s) for s in list(v.get(curve, "Segments") or [])]


def _features(surface):
    out = {}
    for key, member in SURFACE_FEATURES:
        feature = v.get(surface, member)
        if feature is None or v.name_of(feature) is None:
            continue
        entry = {"name": v.name_of(feature)}
        material = v.get(feature, "Material")
        if material is not None and v.name_of(material):
            entry["material"] = v.name_of(material)
        out[key] = entry
    return out


def _slicing(tunnel, count):
    """Slicing per trajectory segment: Tunnel.Slicing[i] (seen live: SlicingMethod "Length" is set on Slicing[0])."""

    try:
        slicing = getattr(tunnel, "Slicing")
    except Exception:
        return []
    out = []
    for index in range(max(count, 1)):
        try:
            part = slicing[index]
        except Exception:
            break
        out.append({"segment": index, "method": _text(part, "SlicingMethod"),
                    "number_of_slices": _num(v.get(part, "NumberOfSlices")),
                    "slice_length": _num(v.get(part, "SliceLength")),
                    "total_length": _num(v.get(part, "TotalLength"))})
    return out


def describe(tunnel):
    """One tunnel as plain data: where it is, its shape, its path, its lining and inside volumes, slicing and
    phase definition."""

    section = v.get(tunnel, "CrossSection")
    path = v.get(tunnel, "Trajectory")
    out = {"name": v.name_of(tunnel), "origin": [_num(v.get(tunnel, c)) for c in "xyz"]}
    out["cross_section"] = {"shape": _text(section, "ShapeType"),
                            "whole_half": _text(section, "WholeHalfMode"),
                            "offset": [_num(v.get(section, "Offset1")), _num(v.get(section, "Offset2"))],
                            **_axes(section), "segments": _segments(section)}
    cs = out["cross_section"]
    arcs = cs["segments"]
    whole_circle = (bool(arcs) and all(a.get("type") == "arc" for a in arcs)
                    and len({a.get("radius") for a in arcs}) == 1 and (arcs[0].get("start_angle") or 0) == 0
                    and abs(sum(a.get("central_angle") or 0 for a in arcs) - 360) < 1e-3)
    if (cs["shape"] == "circular" or whole_circle) and cs["offset"] == [0, 0] and arcs:
        radius = arcs[0].get("radius") or 0
        # PLAXIS puts a circular section's origin at its invert (the lowest point): the centre is R up axis2
        cs["centre"] = [_num(out["origin"][i] + radius * cs["axis2"][i]) for i in range(3)]
    subsections = list(v.get(section, "Subsections") or [])
    if subsections:
        out["cross_section"]["subcurves"] = [
            {"offset": [_num(v.get(sub, "Offset1")), _num(v.get(sub, "Offset2"))], "segments": _segments(sub)}
            for sub in subsections]
    segments = _segments(path)
    out["trajectory"] = {**_axes(path), "segments": segments,
                         "length": _num(sum(s.get("length") or 0 for s in segments))}
    slicing = _slicing(tunnel, len(segments))
    if slicing:
        out["slicing"] = slicing
    phases = v.get(tunnel, "PhasesDefinition")
    if phases is not None:
        out["phases_definition"] = {"excavation_method": _text(phases, "ExcavationMethod"),
                                    "steps": v.plain(v.get(phases, "NumberOfSteps")),
                                    "routines": v.plain(v.get(phases, "NumberOfRoutines")),
                                    "needs_regeneration": v.plain(v.get(phases, "PhasesDefinitionNeedsRegeneration"))}
    lining = []
    for index, surface in enumerate(list(v.get(tunnel, "SliceSurfaces") or [])):
        lining.append({"index": index, "surface": v.name_of(surface), **_features(surface)})
    out["lining"] = lining
    inside = []
    for index, volume in enumerate(list(v.get(tunnel, "SliceVolumes") or [])):
        soil = v.get(volume, "Soil")
        material = v.get(soil, "Material") if soil is not None else None
        inside.append({"index": index, "volume": v.name_of(volume), "material": v.name_of(material)})
    out["volumes"] = inside
    out["needs_generation"] = bool(v.plain(v.get(tunnel, "IsModifiedAfterGeneration")))
    return out


def find_tunnel(g, name):
    for tunnel in tunnels(g):
        if v.name_of(tunnel) == name:
            return tunnel
    names = [v.name_of(t) for t in tunnels(g)]
    raise HelperError("NOT_FOUND", "No tunnel %r; the model's tunnels: %s." % (name, ", ".join(names) or "none"))


def staged_objects(g, name):
    """{kind: [staged object]} of one tunnel, in staged construction mode: the tunnel's group lists its geometric
    pieces, and each staged object hangs off one of them (its Parent)."""

    try:
        pieces = list(getattr(g, name))
    except Exception as exc:
        raise from_plaxis(exc, "PLAXIS has no staged pieces for tunnel %s (is it generated, and the mesh made?)."
                          % name)
    piece_names = set(n for n in (v.name_of(p) for p in pieces) if n)
    out = {}
    for kind, collection in STAGED_COLLECTIONS:
        if collection is None:
            continue
        try:
            items = list(getattr(g, collection))
        except Exception:
            continue
        found = [item for item in items if v.name_of(v.get(item, "Parent")) in piece_names]
        if found:
            out[kind] = found
    soils = out.get("soil") or []
    if soils:
        from .ops_inspect import water_of
        waters = []
        for soil in soils:
            water = water_of(g, soil)
            if water is not None:
                waters.append(water)
        if waters:
            out["water_conditions"] = waters
    return out, sorted(piece_names)


# -- slices: which staged object belongs to which slice --------------------------------------------------------

def _unit(vector):
    import math
    length = math.sqrt(sum(c * c for c in vector))
    if length == 0:
        raise HelperError("INVALID_ARGUMENT", "A direction cannot be [0, 0, 0].")
    return tuple(c / length for c in vector)


def boundaries(desc):
    """Stations (m along the trajectory from the tunnel's origin) where slices start and end, from the trajectory
    segments and their slicing: [0, s1, s2, ..., total]."""

    out, start = [0.0], 0.0
    slicing = {row["segment"]: row for row in desc.get("slicing") or []}
    for index, segment in enumerate(desc["trajectory"]["segments"]):
        length = float(segment.get("length") or 0)
        row = slicing.get(index) or {}
        count = int(row.get("number_of_slices") or 1)
        size = row.get("slice_length")
        if row.get("method") == "length" and isinstance(size, (int, float)) and size > 0:
            cuts = [k * float(size) for k in range(1, count) if k * float(size) < length - 1e-6]
        else:
            cuts = [length * k / count for k in range(1, count)]
        out.extend(start + c for c in cuts)
        start += length
        out.append(start)
    return out


def _path(desc):
    """The trajectory as straight pieces [(start point, horizontal direction, cos(grade), length, station at
    start)]. PLAXIS keeps a tunnel's cross-section vertical on a grade, so every point of a section has the same
    horizontal distance along the drive: station = horizontal distance / cos(grade). An arc is taken as straight."""

    import math
    d = _unit(desc["trajectory"]["axis1"])
    point, station, out = list(desc["origin"]), 0.0, []
    for segment in desc["trajectory"]["segments"]:
        length = float(segment.get("length") or 0)
        grade = math.radians(float(segment.get("start_angle") or 0)) if segment.get("type", "line") == "line" else 0.0
        out.append((point, d, math.cos(grade), length, station))
        point = [point[0] + length * math.cos(grade) * d[0], point[1] + length * math.cos(grade) * d[1],
                 point[2] + length * math.sin(grade)]
        station += length
    return out


def _station(box, path):
    """The station (m along the trajectory) of a box's centre."""

    centre = [(box[a + "min"] + box[a + "max"]) / 2.0 for a in "xyz"]
    best = None
    for start, d, cos, length, at in path or []:
        along = sum((centre[i] - start[i]) * d[i] for i in range(2)) / cos
        outside = max(0.0, -along, along - length)
        if best is None or outside < best[0] - 1e-9:
            best = (outside, at + along)
        if outside == 0:
            break
    return best[1] if best else 0.0


def output_names(staged_names):
    """PLAXIS Output names a structure after its parent: the staged pieces Plate_9_1, Plate_9_2 are Plate_9."""

    import re
    names = {re.sub(r"_\d+$", "", n) for n in staged_names}
    return sorted(names, key=lambda n: [int(p) if p.isdigit() else p for p in re.split(r"(\d+)", n)])


def _grade(desc, start, end):
    """The gradient (degrees) of the straight trajectory segment holding stations start..end; 0 for an arc."""

    at, middle = 0.0, (start + end) / 2.0
    for segment in desc["trajectory"]["segments"]:
        length = float(segment.get("length") or 0)
        if at <= middle <= at + length:
            return float(segment.get("start_angle") or 0) if segment.get("type", "line") == "line" else 0.0
        at += length
    return 0.0


def water_owners(g, staged):
    """{water conditions name: its soil cluster's name} for the tunnel's staged soils."""

    from .ops_inspect import water_of
    out = {}
    for soil in staged.get("soil") or []:
        water = water_of(g, soil)
        if water is not None:
            out[v.name_of(water)] = v.name_of(soil)
    for water in staged.get("water_conditions") or []:  # not reachable from its cluster: by name (Soil_ <-> ...)
        name = v.name_of(water) or ""
        out.setdefault(name, name.replace("WaterConditions_", "Soil_"))
    return out


def slice_map(g, desc, staged):
    """[{slice, from, to, <kind>: [names]}] and [{face, station, surface_load: [names]}] for a straight tunnel:
    each staged object goes to the slice its centre lies in along the trajectory; a surface load with no extent
    along it is a face load (on a plane between slices)."""

    import bisect
    import math
    from . import ops_inspect
    bounding_box = ops_inspect.bounding_box
    stations = boundaries(desc)
    path = _path(desc)
    slices = [{"slice": i, "from": round(stations[i], 3), "to": round(stations[i + 1], 3)}
              for i in range(len(stations) - 1)]
    faces = [{"face": k, "station": round(s, 3)} for k, s in enumerate(stations)]
    unplaced = []
    soil_slice, soil_box = {}, {}
    shortest = min((stations[i + 1] - stations[i] for i in range(len(stations) - 1)), default=1.0)
    tolerance = min(0.05, shortest / 4.0)
    for kind, items in staged.items():
        if kind == "water_conditions":
            continue
        for item in items:
            name = v.name_of(item)
            box = bounding_box(item)
            if box is None:
                unplaced.append(name)
                continue
            station = _station(box, path)
            if kind == "surface_load":
                # a face load's centre lies on a slice boundary, a lining load's half a slice away from one
                k = min(range(len(stations)), key=lambda j: abs(stations[j] - station))
                if abs(stations[k] - station) <= tolerance:
                    faces[k].setdefault("face_load", []).append(name)
                    continue
            index = max(0, min(len(slices) - 1, bisect.bisect_right(stations, station) - 1))
            key = "lining_load" if kind == "surface_load" else kind
            slices[index].setdefault(key, []).append(name)
            if kind == "soil":
                soil_slice[name] = index
                soil_box[name] = box
    for row in slices:
        if row.get("plate"):
            row["output_plates"] = output_names(row["plate"])
        boxes = {n: soil_box[n] for n in row.get("soil", []) if n in soil_box}
        if boxes:
            # on a grade a slice's box rises by its length x tan(grade): its top is that much above the section's
            rise = (row["to"] - row["from"]) * abs(math.tan(math.radians(_grade(desc, row["from"], row["to"]))))
            invert = min(b["zmin"] for b in boxes.values())
            row["soil_levels"] = {n: [round(b["zmin"] - invert, 3), round(b["zmax"] - invert - rise, 3)]
                                  for n, b in boxes.items()}
    owners = water_owners(g, staged)
    for water in staged.get("water_conditions") or []:
        name = v.name_of(water)
        soil = owners.get(name)
        if soil in soil_slice:
            slices[soil_slice[soil]].setdefault("water_conditions", []).append(name)
    return slices, [f for f in faces if len(f) > 2], unplaced


def _active_counts(g, names, phase):
    from . import staging
    on = 0
    for name in names:
        try:
            value = staging.effective(v.resolve(g, name), "Active", phase)[0]
        except HelperError:
            value = None
        on += value is True
    return "%d/%d" % (on, len(names))


def describe_tunnels(s, args):
    _require_input(s)
    g = s.g
    names = args.get("names") or []
    phase_names = args.get("phases") or []
    go_to(g, "structures")
    chosen = [find_tunnel(g, n) for n in names] if names else tunnels(g)
    out = {"count": len(chosen), "tunnels": [describe(t) for t in chosen], "mode": "structures"}
    due = [t["name"] for t in out["tunnels"] if t.get("needs_generation")]
    if due:
        out["note"] = ("%s changed since generated: generate_tunnel before meshing, or the change is not in the "
                       "model." % ", ".join(due))
    if not chosen:
        out["note"] = "The model has no tunnels."
        return out
    if phase_names or args.get("staged"):
        try:
            go_to(g, "staged_construction")
        except HelperError as exc:
            # PLAXIS refuses staged construction while any tunnel of the model is not generated
            out["staged_error"] = exc.message
            out["note"] = ("Staged construction is out of reach: %s Generate (or delete) the tunnels listed, then "
                           "ask again." % exc.message)
            return out
        out["mode"] = "staged_construction"
        phases = [find_phase(g, p) for p in phase_names]
        for row in out["tunnels"]:
            try:
                staged, pieces = staged_objects(g, row["name"])
            except HelperError as exc:
                row["staged_error"] = exc.message
                continue
            row["staged"] = _staged_summary(staged, phases)
            row["staged_pieces"] = len(pieces)
            slices, faces, unplaced = slice_map(g, row, staged)
            if phases:
                for entry in slices + faces:
                    entry["active"] = {}
                    for phase in phases:
                        counts = {}
                        for kind, value in entry.items():
                            if isinstance(value, list) and kind not in ("water_conditions", "output_plates"):
                                counts[kind] = _active_counts(g, value, phase)
                        entry["active"][v.name_of(phase)] = counts
            row["slices"] = slices
            if faces:
                row["faces"] = faces
            if unplaced:
                row["unplaced"] = unplaced
            curved = [sg for sg in row["trajectory"]["segments"] if sg.get("type") != "line"]
            if curved:
                row["slices_note"] = ("The trajectory is curved: slices are placed by distance along its first "
                                      "direction, which is approximate.")
    return out


# -- creating ---------------------------------------------------------------------------------------------------

def _cross(a, b):
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


def _direction(value):
    if isinstance(value, str):
        if value.lower() not in DIRECTIONS:
            raise HelperError("INVALID_ARGUMENT", "direction is one of %s, or [dx, dy, 0]." % ", ".join(DIRECTIONS))
        vector = DIRECTIONS[value.lower()]
    elif isinstance(value, (list, tuple)) and len(value) in (2, 3):
        vector = (float(value[0]), float(value[1]), float(value[2]) if len(value) == 3 else 0.0)
    else:
        raise HelperError("INVALID_ARGUMENT", "direction is \"x\", \"y\", \"-x\", \"-y\" or [dx, dy, 0].")
    if abs(vector[2]) > 1e-9:
        raise HelperError("INVALID_ARGUMENT", "direction must be horizontal ([dx, dy, 0]); give a gradient with the "
                                              "trajectory segments' start_angle (degrees, up positive).")
    return _unit(vector)


def _set(obj, prop, value, step):
    try:
        obj.setproperties(prop, value)
    except Exception as exc:
        raise from_plaxis(exc, "PLAXIS refused %s (%s = %r)." % (step, prop, value))


def _set_axes(obj, axis1, axis2, step):
    for i, c in enumerate("XYZ"):
        _set(obj, "OrientationAxis1" + c, float(round(axis1[i], 12)), step)
    for i, c in enumerate("XYZ"):
        _set(obj, "OrientationAxis2" + c, float(round(axis2[i], 12)), step)


SEGMENT_PROPS = {"radius": "Radius", "central_angle": "CentralAngle", "length": "Length",
                 "relative_start_angle": "RelativeStartAngle1", "start_angle": "StartAngle"}


def _configure_segment(segment, spec, where):
    kind = str(spec.get("type") or ("arc" if "radius" in spec else "line")).lower()
    if kind not in ("arc", "line"):
        raise HelperError("INVALID_ARGUMENT", "%s: type is \"arc\" or \"line\"." % where)
    _set(segment, "SegmentType", kind.title(), where)
    props = v.get(segment, "ArcProperties" if kind == "arc" else "LineProperties")
    for key, member in SEGMENT_PROPS.items():
        if spec.get(key) is not None:
            value = float(spec[key])
            if key == "start_angle":
                value %= 360.0
            _set(props, member, value, where)


def _features_on(g, surfaces, lining, step):
    """Plates (+ material), interfaces, contraction and a lining (grout) load on these surfaces."""

    made = {}
    group = surfaces if len(surfaces) > 1 else surfaces[0]
    plan = [("plate", "plate"), ("interfaces", "posinterface"), ("interfaces", "neginterface"),
            ("contraction", "contraction"), ("lining_load", "surfload")]
    for key, command in plan:
        wanted = lining.get(key) if key != "plate" else (lining.get("plate") or lining.get("plate_material"))
        if not wanted:
            continue
        try:
            reply = getattr(g, command)(group)
        except Exception as exc:
            raise from_plaxis(exc, "PLAXIS could not add %s on the %s." % (command, step))
        made.setdefault(command, len(reply) if isinstance(reply, (list, tuple)) else 1)
    material = lining.get("plate") or lining.get("plate_material")
    if isinstance(material, str):
        plates = [v.get(s, "Plate") for s in surfaces]
        try:
            g.setmaterial(plates if len(plates) > 1 else plates[0], v.resolve(g, material))
        except Exception as exc:
            raise from_plaxis(exc, "PLAXIS could not give the lining plates material %s." % material)
    return made


def circle_arcs(radius, subcurves):
    """The arcs (central angles, from the invert anticlockwise) of a circle of this radius cut where horizontal
    chords meet it, and the sub-curves with each chord_height turned into an exact offset and length: PLAXIS
    refuses to generate a cross-section whose sub-curves end on a segment instead of at a segment's end."""

    import math
    cuts, out = set(), []
    for index, sub in enumerate(subcurves):
        if not isinstance(sub, dict):
            raise HelperError("INVALID_ARGUMENT", "subcurve %d is an object." % index)
        if sub.get("chord_height") is None:
            out.append(sub)
            continue
        h = float(sub["chord_height"])
        if not 0 < h < 2 * radius:
            raise HelperError("INVALID_ARGUMENT", "chord_height %s is above the invert, inside the circle (0 to %s)."
                              % (h, 2 * radius))
        half = math.sqrt(radius * radius - (radius - h) ** 2)
        theta = math.degrees(math.acos((radius - h) / radius))
        cuts.update((round(theta, 9), round(360.0 - theta, 9)))
        out.append({"type": "line", "offset": [-half, h], "angle": 0.0, "length": 2 * half})
    if not cuts:
        return [180.0, 180.0], out
    points = sorted(cuts | {180.0}) + [360.0]
    arcs, last = [], 0.0
    for point in points:
        if point - last > 1e-9:
            arcs.append(point - last)
        last = point
    return arcs, out


def _add_segments(section, specs, first=0):
    for index, spec in enumerate(specs, first):
        try:
            section.add()
        except Exception as exc:
            raise from_plaxis(exc, "PLAXIS could not add cross-section segment %d." % index)
        _configure_segment(list(section.Segments)[-1], spec, "cross-section segment %d" % index)


def _check_path(path):
    """PLAXIS needs a C1-continuous trajectory: a straight segment after another keeps its gradient; a change of
    gradient or direction needs an arc between."""

    if not isinstance(path, list) or not all(isinstance(sp, dict) for sp in path):
        raise HelperError("INVALID_ARGUMENT", "trajectory is a list of segments: [{\"length\": m, \"start_angle\": "
                                              "deg}, {\"type\": \"arc\", \"radius\": m, \"central_angle\": deg}].")
    previous = None
    for index, spec in enumerate(path):
        kind = str(spec.get("type") or ("arc" if "radius" in spec else "line")).lower()
        if kind == "line" and spec.get("length") is None:
            raise HelperError("INVALID_ARGUMENT", "trajectory segment %d needs a length." % index)
        if kind == "line" and previous is not None and previous[0] == "line" and spec.get("relative_start_angle") \
                is None and abs(float(spec.get("start_angle") or 0) - previous[1]) > 1e-9:
            raise HelperError("INVALID_ARGUMENT", "trajectory segments %d and %d: PLAXIS needs the path C1 continuous "
                              "(\"The path is not C1 continuous\"): give both straight segments the same start_angle, "
                              "or put an arc between them for the change of gradient." % (index - 1, index))
        previous = (kind, float(spec.get("start_angle") or 0))


def create_tunnel(s, args):
    _require_input(s)
    g = s.g
    origin = args.get("origin")
    centre = args.get("centre")
    direction = _direction(args.get("direction", "y"))
    up = (0.0, 0.0, 1.0)
    side = _cross(direction, up)
    shape = args.get("shape") or {}
    if not shape:
        raise HelperError("INVALID_ARGUMENT", "shape is needed: {\"circular\": radius} or {\"segments\": [...]}.")
    if centre is not None:
        if origin is not None or shape.get("circular") is None:
            raise HelperError("INVALID_ARGUMENT", "centre is for a circular shape, instead of origin.")
        if not (isinstance(centre, (list, tuple)) and len(centre) == 3):
            raise HelperError("INVALID_ARGUMENT", "centre is [x, y, z].")
        origin = [float(centre[0]), float(centre[1]), float(centre[2]) - float(shape["circular"])]
    if not (isinstance(origin, (list, tuple)) and len(origin) == 3):
        raise HelperError("INVALID_ARGUMENT", "origin is [x, y, z]: the start point of the cross-section on the "
                                              "tunnel's start face (for a circular shape its invert, the lowest "
                                              "point; or give centre instead).")
    path = args.get("trajectory") or ([{"length": args["length"]}] if args.get("length") else None)
    if not path:
        raise HelperError("INVALID_ARGUMENT", "length (m), or trajectory [{\"length\": ..., \"start_angle\": ...}], "
                                              "is needed.")
    _check_path(path)
    # the outline and sub-curves, checked before PLAXIS is touched
    subcurves = list(shape.get("subcurves") or [])
    if shape.get("circular") is not None:
        radius = float(shape["circular"])
        if radius <= 0:
            raise HelperError("INVALID_ARGUMENT", "the radius must be positive.")
        arcs, subcurves = circle_arcs(radius, subcurves)
        outline = [{"type": "arc", "radius": radius, "central_angle": x} for x in arcs]
    else:
        outline = shape.get("segments") or []
        if not outline:
            raise HelperError("INVALID_ARGUMENT", "shape.segments is empty.")
    for index, sub in enumerate(subcurves):
        if sub.get("length") is None:
            raise HelperError("INVALID_ARGUMENT", "subcurve %d needs a length (or, on a circle, chord_height)." % index)
    lining = args.get("lining") or {}
    chosen = lining.get("surfaces", "all")
    if chosen != "all":
        # PLAXIS lists a cross-section's slice surfaces in an order of its own, not the segments' (seen live: a
        # plate asked on segment 1 of a circle landed on segment 0), and scripting cannot tell them apart
        raise HelperError("INVALID_ARGUMENT", "lining goes on the whole outline (surfaces \"all\"): PLAXIS does not "
                                              "let a script tell which slice surface is which segment. For a partial "
                                              "lining, add plates in Input's Tunnel designer, then generate_tunnel.")
    plate_material = lining.get("plate") or lining.get("plate_material")
    if isinstance(plate_material, str):
        v.resolve(g, plate_material)
    volume_materials = {}
    for key, material in (args.get("volumes") or {}).items():
        try:
            index = int(key)
        except (TypeError, ValueError):
            raise HelperError("INVALID_ARGUMENT", "volumes keys are inside volume indices (\"0\", \"1\", ...).")
        volume_materials[index] = material
    chords = [sub for sub in shape.get("subcurves") or [] if isinstance(sub, dict) and "chord_height" in sub]
    if len(chords) == len(shape.get("subcurves") or []):  # only chords (or none): the volume count is known
        bad = sorted(i for i in volume_materials if not 0 <= i <= len(chords))
        if bad:
            raise HelperError("INVALID_ARGUMENT", "volumes %s do not exist: %d chord(s) make %d inside volume(s) "
                                                  "(0 to %d)." % (bad, len(chords), len(chords) + 1, len(chords)))
    volume_materials = {i: v.resolve(g, m) for i, m in volume_materials.items()}
    go_to(g, "structures")
    try:
        tunnel = g.tunnel(tuple(float(c) for c in origin), side, up)
    except Exception as exc:
        raise from_plaxis(exc, "PLAXIS could not create the tunnel.")
    out = {"created": v.name_of(tunnel)}
    try:
        _build(g, tunnel, args, out, side, up, direction, shape, outline, subcurves, path, lining, chosen,
               plate_material, volume_materials)
    except HelperError as exc:
        try:
            g.delete(tunnel)
            removed = " The half-built tunnel was removed (an ungenerated tunnel blocks staged construction)."
        except Exception:
            removed = (" The half-built tunnel %s is still in the model: delete it (run_command delete), as an "
                       "ungenerated tunnel blocks staged construction." % out["created"])
        raise HelperError(exc.code, exc.message + removed)
    out["tunnel"] = describe(tunnel)
    if args.get("volumes"):
        out["volumes_note"] = ("In staged construction the borehole's soil material applies inside the tunnel too: "
                               "give an inside volume its own material per phase with stage_tunnel install "
                               "{\"below\": ..., \"material\": ...} (e.g. the invert, in the phase its slice is "
                               "excavated).")
    out["next"] = ("Mesh, then use describe_tunnels(staged=true) for the slices' staged objects and stage_tunnel "
                   "to excavate and line slices phase by phase.")
    if not args.get("generate", True):
        out["warning"] = ("Not generated: PLAXIS refuses staged construction for the whole model until it is "
                          "(generate_tunnel).")
    return out


def _build(g, tunnel, args, out, side, up, direction, shape, outline, subcurves, path, lining, chosen,
           plate_material, volume_materials):
    if args.get("name"):
        try:
            g.rename(tunnel, args["name"])
            out["created"] = args["name"]
        except Exception as exc:
            out["rename_error"] = plaxis_text(exc)
    section = tunnel.CrossSection
    _set_axes(section, side, up, "the cross-section axes")
    _set_axes(tunnel.Trajectory, direction, up, "the trajectory axes")
    # trajectory first: slice surfaces exist only with a path
    for index, spec in enumerate(path):
        try:
            tunnel.Trajectory.add()
        except Exception as exc:
            raise from_plaxis(exc, "PLAXIS could not add trajectory segment %d." % index)
        _configure_segment(list(tunnel.Trajectory.Segments)[index], spec, "trajectory segment %d" % index)
    # then the outline
    if shape.get("circular") is not None and len(outline) > 2:
        out["outline"] = "circle of %d arcs meeting the sub-curves' ends" % len(outline)
    _add_segments(section, outline)
    if shape.get("close"):
        try:
            getattr(section, "symmetricclose" if shape["close"] == "symmetric" else "close")()
        except Exception as exc:
            raise from_plaxis(exc, "PLAXIS could not close the cross-section.")
    # lining before the sub-curves: the slice surfaces are then exactly the outline's
    if lining:
        out["lining"] = _features_on(g, list(tunnel.SliceSurfaces), lining, "lining surfaces")
    for index, sub in enumerate(subcurves):
        offset = sub.get("offset") or [0, 0]
        try:
            section.addsubcurve(str(sub.get("type", "line")).title(), float(offset[0]), float(offset[1]),
                                float(sub.get("angle", 0.0)) % 360.0, float(sub["length"]))
        except Exception as exc:
            raise from_plaxis(exc, "PLAXIS could not add sub-curve %d." % index)
    if args.get("face_load"):
        planes = list(tunnel.PlaneSurfaces)
        try:
            g.surfload(planes if len(planes) > 1 else planes[0])
        except Exception as exc:
            raise from_plaxis(exc, "PLAXIS could not add the face load.")
        out["face_load"] = True
    volumes = list(tunnel.SliceVolumes)
    for index, material in volume_materials.items():
        if not 0 <= index < len(volumes):
            raise HelperError("INVALID_ARGUMENT", "volume %d does not exist: the cross-section has %d inside volumes "
                                                  "(sub-curves split it)." % (index, len(volumes)))
        _set(volumes[index].Soil, "Material", material, "inside volume %d's material" % index)
    slicing = args.get("slicing") or {}
    if slicing:
        for index in range(len(path)):
            part = tunnel.Slicing[index]
            if slicing.get("slice_length"):
                _set(part, "SlicingMethod", "Length", "the slicing")
                _set(part, "SliceLength", float(slicing["slice_length"]), "the slice length")
            elif slicing.get("slices"):
                _set(part, "SlicingMethod", "Number", "the slicing")
                _set(part, "NumberOfSlices", int(slicing["slices"]), "the number of slices")
    if args.get("excavation_method"):
        _set(tunnel.PhasesDefinition, "ExcavationMethod", str(args["excavation_method"]).upper(),
             "the excavation method")
    if args.get("generate", True):
        try:
            g.generatetunnel(tunnel)
        except Exception as exc:
            raise from_plaxis(exc, "PLAXIS could not generate the tunnel.")
        out["generated"] = True


def generate_tunnel(s, args):
    _require_input(s)
    g = s.g
    go_to(g, "structures")
    names = args.get("names") or [v.name_of(t) for t in tunnels(g)]
    out = []
    for name in names:
        tunnel = find_tunnel(g, name)
        try:
            if args.get("regenerate_phases"):
                tunnel.regeneratetunnelphases()
            g.generatetunnel(tunnel)
        except Exception as exc:
            raise from_plaxis(exc, "PLAXIS could not generate tunnel %s." % name)
        out.append(describe(tunnel))
    return {"generated": names, "tunnels": out,
            "note": "Generating changes the geometry: mesh again before calculating."}


# -- staging ----------------------------------------------------------------------------------------------------

def _slices_wanted(spec, count, what):
    if spec in (None, [], ""):
        return []
    if spec == "all":
        return list(range(count))
    items = spec if isinstance(spec, list) else [spec]
    out = []
    for item in items:
        if isinstance(item, int) and not isinstance(item, bool):
            out.append(item)
        elif isinstance(item, str) and item.strip().isdigit():
            out.append(int(item))
        elif isinstance(item, str) and "-" in item.strip("-"):
            a, b = item.split("-", 1)
            try:
                a, b = int(a), int(b)
            except ValueError:
                raise HelperError("INVALID_ARGUMENT", "%s: %r is not a range \"a-b\"." % (what, item))
            if b < a:
                raise HelperError("INVALID_ARGUMENT", "%s: the range %r runs backwards; write \"%d-%d\"."
                                  % (what, item, b, a))
            out.extend(range(a, b + 1))
        else:
            raise HelperError("INVALID_ARGUMENT", "%s takes slice numbers, \"a-b\" ranges or \"all\"." % what)
    bad = [i for i in out if not 0 <= i < count]
    if bad:
        raise HelperError("INVALID_ARGUMENT", "%s: slices %s do not exist (0 to %d)." % (what, bad, count - 1))
    return sorted(set(out))


def stage_tunnel(s, args):
    """One phase of a tunnel's construction: excavate slices (soil off, water dry), install inside soil, line
    slices (plates and interfaces on), contraction on slices, face pressure at one face. Every argument is checked
    before anything is written."""

    from . import staging
    _require_input(s)
    g = s.g
    name = args.get("tunnel")
    phase_name = args.get("phase")
    if not name or not phase_name:
        raise HelperError("INVALID_ARGUMENT", "tunnel and phase are needed.")
    install = args.get("install") or {}
    if install and install.get("below") is None:
        raise HelperError("INVALID_ARGUMENT", "install needs below (m above the invert: the soils under it, e.g. an "
                                              "invert slab), slices and optionally material.")
    go_to(g, "structures")
    desc = describe(find_tunnel(g, name))
    if desc.get("needs_generation"):
        raise HelperError("NOT_GENERATED", "%s changed since it was generated: generate_tunnel first." % name)
    unready = [v.name_of(tn) for tn in tunnels(g) if v.plain(v.get(tn, "IsModifiedAfterGeneration"))]
    try:
        go_to(g, "staged_construction")
    except HelperError as exc:
        raise HelperError("NOT_GENERATED", "Staged construction is out of reach while %s is not generated (PLAXIS "
                          "refuses it for the whole model): generate_tunnel or delete it. %s"
                          % (", ".join(unready) or "a tunnel", exc.message))
    phase = find_phase(g, phase_name)
    staged, _ = staged_objects(g, name)
    slices, faces, _ = slice_map(g, desc, staged)
    count = len(slices)

    # -- plan: every check first, nothing written yet
    excavate = _slices_wanted(args.get("excavate"), count, "excavate")
    installed = _slices_wanted(install.get("slices"), count, "install") if install else []
    lining = _slices_wanted(args.get("lining"), count, "lining")
    contraction = args.get("contraction") or {}
    contracted = _slices_wanted(contraction.get("slices"), count, "contraction") if contraction else []
    material = v.resolve(g, install["material"]) if install.get("material") else None
    pressure = args.get("face_pressure") or {}
    face_row = None
    if pressure:
        face = pressure.get("face")
        if face is None and pressure.get("slice") is None:
            raise HelperError("INVALID_ARGUMENT", "face_pressure needs face (k) or slice (i: the face at its far end); "
                                                  "faces with a load: %s." % [f["face"] for f in faces])
        if face is None and pressure.get("slice") is not None:
            face = int(pressure["slice"]) + 1  # the face at the far end of the slice just excavated
        face_row = next((f for f in faces if f["face"] == face), None)
        if face_row is None:
            raise HelperError("INVALID_ARGUMENT", "Face %s has no face load; faces with one: %s (create the tunnel "
                                                  "with face_load=true)." % (face, [f["face"] for f in faces]))
    plan, notes = [], []
    dry = args.get("dry", True)

    def soils(row, above=None, below=None):
        levels = row.get("soil_levels") or {}
        names = row.get("soil", [])
        if above is not None:
            names = [n for n in names if n in levels and levels[n][0] >= float(above) - 0.01]
        if below is not None:
            names = [n for n in names if n in levels and levels[n][1] <= float(below) + 0.01]
        return names

    owners = water_owners(g, staged)

    def water_of(row, soil_names):
        return [w for w in row.get("water_conditions", []) if owners.get(w) in soil_names]

    done_excavating = []
    for i in excavate:
        names = soils(slices[i], above=args.get("excavate_from"))
        if not names:
            notes.append({"slice": i, "error": "no soil to excavate (compare excavate_from with the slice's "
                                               "soil_levels in describe_tunnels)"})
            continue
        done_excavating.append(i)
        plan.append((names, "Active", False, "soil off"))
        if dry:
            plan.append((water_of(slices[i], names), "Conditions", "dry", "water dry"))
    done_installing = []
    for i in installed:
        names = soils(slices[i], below=install["below"])
        if not names:
            notes.append({"slice": i, "error": "no soil lies under %s m above the invert" % install["below"]})
            continue
        done_installing.append(i)
        plan.append((names, "Active", True, "volume on"))
        if material is not None:
            plan.append((names, "Material", material, "volume material"))
        if dry:
            plan.append((water_of(slices[i], names), "Conditions", "dry", "water dry"))
    for i in lining:
        plan.append((slices[i].get("plate", []), "Active", True, "plate on"))
        plan.append((slices[i].get("interface", []), "Active", True, "interface on"))
    for i in contracted:
        names = slices[i].get("contraction", [])
        if not names:
            notes.append({"slice": i, "error": "no contraction on this slice (create the tunnel with lining "
                                               "contraction=true)"})
            continue
        plan.append((names, "Active", True, "contraction on"))
        if contraction.get("value") is not None:
            plan.append((names, "C", float(contraction["value"]), "contraction value"))
    if face_row is not None:
        loads = face_row["face_load"]
        if pressure.get("others_off", True):
            plan.append(([n for f in faces if f is not face_row for n in f.get("face_load", [])], "Active", False,
                         "other face loads off"))
        plan.append((loads, "Active", True, "face load on"))
        if pressure.get("increment") is not None:
            plan.append((loads, "Distribution", "perpendicular,verticalincrement", "face load distribution"))
            plan.append((loads, "sign_inc", float(pressure["increment"]), "face pressure increment"))
            if pressure.get("zref") is not None:
                plan.append((loads, "Zref", float(pressure["zref"]), "face pressure reference level"))
        else:
            plan.append((loads, "Distribution", "perpendicular", "face load distribution"))
        if pressure.get("value") is not None:
            plan.append((loads, "sign_ref", float(pressure["value"]), "face pressure"))

    # -- write
    summary, failed = {}, list(notes)
    for names, prop, value, label in plan:
        for item_name in names:
            try:
                staging.write(g, v.resolve(g, item_name), prop, phase, value)
                summary[label] = summary.get(label, 0) + 1
            except HelperError as exc:
                failed.append({"object": item_name, "property": prop, "error": exc.message})
    out = {"tunnel": name, "phase": v.name_of(phase), "slices": count, "excavated": done_excavating,
           "installed": done_installing, "lined": lining, "applied": summary}
    if face_row is not None:
        out["face_pressure_at"] = face_row["face"]
    if failed:
        out["failed"] = failed
    if summary:
        later = _calculated_descendants(g, phase)
        if later:
            out["later_phases_note"] = (
                "%s follow(s) this phase and was calculated: PLAXIS then stores staged values in every phase, so "
                "these changes do not reach it by inheritance. Stage the same change there too (or check with "
                "read_values), then calculate them again." % ", ".join(later))
        from .ops_edit import set_should_calculate
        problem = set_should_calculate(g, phase)  # PLAXIS does not re-mark a staged phase by itself
        if problem is None:
            out["marked_for_calculation"] = True
        else:
            out["recalculate_note"] = ("Calculate %s by name: PLAXIS does not mark a phase for calculation when its "
                                       "staged values change, and marking it failed (%s)." % (v.name_of(phase),
                                                                                              problem))
    return out


def _calculated_descendants(g, phase):
    """Calculated phases that start (directly or through others) from this one."""

    from .ops_inspect import phases_of
    target, out = v.name_of(phase), []
    for other in phases_of(g):
        parent, seen = v.get(other, "PreviousPhase"), 0
        while parent is not None and seen < 500:
            if v.name_of(parent) == target:
                if v.plain(v.get(other, "CalculationResult")) == 1:
                    out.append(v.name_of(other))
                break
            parent, seen = v.get(parent, "PreviousPhase"), seen + 1
    return out


def _staged_summary(staged, phases):
    """Per kind: the names, and per phase how many are active (and which are not, when only some are)."""

    from . import staging
    out = {}
    for kind, items in staged.items():
        entry = {"count": len(items), "names": [v.name_of(i) for i in items]}
        if phases:
            per_phase = {}
            for phase in phases:
                states = []
                for item in items:
                    try:
                        value, _, _ = staging.effective(item, "Active", phase)
                    except HelperError:
                        value = None
                    states.append(value)
                active = [v.name_of(i) for i, st in zip(items, states) if st is True]
                row = {"active": len(active), "of": len(items)}
                if 0 < len(active) < len(items):
                    row["inactive_names"] = [v.name_of(i) for i, st in zip(items, states) if st is not True]
                per_phase[v.name_of(phase)] = row
            entry["active_per_phase"] = per_phase
        out[kind] = entry
    return out


def register(s):
    s.register("describe_tunnels", describe_tunnels, READ)
    for name, func in (("create_tunnel", create_tunnel), ("generate_tunnel", generate_tunnel),
                       ("stage_tunnel", stage_tunnel)):
        s.register(name, func, WRITE)
