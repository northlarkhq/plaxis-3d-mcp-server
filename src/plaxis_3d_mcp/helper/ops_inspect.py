"""Reading the model: phases, materials, objects, any property, at any phase."""

from .errors import HelperError
from .session import READ
from . import values as v

# kind -> PLAXIS 3D collections holding it. Geometry (points ... volumes) exists in the soil and structures modes;
# the staged features (soils, plates, loads ...) in every mode.
COLLECTIONS = {
    "point": ("Points",),
    "line": ("Lines",),
    "polycurve": ("Polycurves",),
    "surface": ("Surfaces",),
    "volume": ("Volumes", "SoilVolumes"),
    "borehole": ("Boreholes",),
    "soil_layer": ("Soillayers",),
    "tunnel": ("Tunnels",),
    "soil": ("Soils",),
    "plate": ("Plates",),
    "beam": ("Beams",),
    "embedded_beam": ("EmbeddedBeams",),
    "anchor": ("NodeToNodeAnchors", "FixedEndAnchors"),
    "cable": ("Cables",),
    "geogrid": ("Geogrids",),
    "interface": ("Interfaces",),
    "surface_load": ("SurfaceLoads",),
    "line_load": ("LineLoads",),
    "point_load": ("PointLoads",),
    "surface_displacement": ("SurfaceDisplacements",),
    "line_displacement": ("LineDisplacements",),
    "point_displacement": ("PointDisplacements",),
    "contraction": ("SurfaceContractions",),
    "volume_strain": ("VolumeStrains",),
    "flow_bc": ("SurfaceGroundwaterFlowBCs",),  # PLAXIS 3D 2025 (2D: SurfaceGWFlowBCs)
    "well": ("Wells",),
    "drain": ("LineDrains", "SurfaceDrains"),
    "water_level": ("UserWaterLevels", "BoreholeWaterLevels"),
}
STAGED_HINT = ("Active", "Material", "Conditions", "Behaviour", "Href", "LoadFactorLabel")
_PHASE_STATUS = {0: "not calculated", 1: "calculated", 2: "failed", 4: "failed"}


def _items(g, collections):
    for collection in collections:
        try:
            items = list(getattr(g, collection))
        except Exception:
            continue
        for index, item in enumerate(items):
            yield collection, index, item


def water_conditions_name(soil_name):
    """Water conditions are not a collection: each soil Soil_1_1 has WaterConditions_1_1, and a soil cut by
    others (Soil_1_Soil_5_1) has WaterConditions_1_WaterConditions_5_1 (every "Soil_" replaced)."""

    return soil_name.replace("Soil_", "WaterConditions_") if soil_name.startswith("Soil_") else None


def water_conditions(g):
    for index, soil in enumerate(list(v.get(g, "Soils") or [])):
        name = water_conditions_name(v.name_of(soil) or "")
        if not name:
            continue
        try:
            yield "Soils->WaterConditions", index, getattr(g, name)
        except Exception:
            continue


MODEL_STAGED = (("model_boundaries", "Deformations"), ("model_boundaries", "GroundwaterFlow"), ("model_water", "Water"))


def objects_of(g, kind):
    if kind == "water_conditions":
        return list(water_conditions(g))
    if kind in ("model_boundaries", "model_water"):
        out = []
        for owner_kind, name in MODEL_STAGED:
            if owner_kind == kind:
                try:
                    out.append((name, 0, getattr(g, name)))
                except Exception:
                    continue
        return out
    if kind not in COLLECTIONS:
        raise HelperError("INVALID_ARGUMENT", "Unknown kind %r; use one of %s, water_conditions, model_boundaries, "
                                              "model_water." % (kind, ", ".join(sorted(COLLECTIONS))))
    return list(_items(g, COLLECTIONS[kind]))


_AXES = (("xmin", "xMin"), ("xmax", "xMax"), ("ymin", "yMin"), ("ymax", "yMax"), ("zmin", "zMin"), ("zmax", "zMax"))


def bounding_box(obj):
    """{xmin, xmax, ymin, ymax, zmin, zmax}. In PLAXIS 3D only geometry has a BoundingBox: a staged feature (Plate_1_1,
    Soil_1_1) takes its parent's (the cut object it lies on); points give x, y, z."""

    box = v.get(obj, "BoundingBox")
    if box is None:
        for parent_name in ("Parent", "CutObject"):
            parent = v.get(obj, parent_name)
            if parent is not None and not isinstance(parent, (str, int, float, bool)):
                box = v.get(parent, "BoundingBox")
                if box is not None:
                    break
    if box is None:
        x, y, z = v.get(obj, "x"), v.get(obj, "y"), v.get(obj, "z")
        if all(isinstance(c, (int, float)) and not isinstance(c, bool) for c in (x, y, z)):
            return {"xmin": float(x), "xmax": float(x), "ymin": float(y), "ymax": float(y), "zmin": float(z),
                    "zmax": float(z)}
        return None
    if isinstance(box, str):
        numbers = [float(n) for n in __import__("re").findall(r"-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?", box)]
        if len(numbers) >= 6:
            return dict(zip(("xmin", "ymin", "zmin", "xmax", "ymax", "zmax"), numbers[:3] + numbers[-3:]))
        return None
    out = {}
    for key, name in _AXES:
        value = v.get(box, name)
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            return None
        out[key] = round(float(value), 6)
    if out["xmin"] > out["xmax"]:
        return None  # an empty box (PLAXIS gives +/-1e300 for model-wide objects such as Deformations)
    return out


def _within(box, ranges, mode):
    """ranges: {"x": [lo, hi] or None, "y": ..., "z": ...}."""

    if not any(ranges.values()):
        return True
    if not box:
        return False
    tolerance = 1e-3
    for axis, span in ranges.items():
        if not span:
            continue
        lo, hi = min(span), max(span)
        bmin, bmax = box[axis + "min"], box[axis + "max"]
        if mode == "inside" and (bmin < lo - tolerance or bmax > hi + tolerance):
            return False
        if mode == "intersects" and (bmax < lo - tolerance or bmin > hi + tolerance):
            return False
    return True


def phases_of(g):
    """The phases. PLAXIS 3D Input has them only in the mesh, flow conditions and staged construction modes
    ("Requested attribute 'Phases' is not present" in the soil and structures modes): Input is then switched to
    staged construction, as PLAXIS's own phase list does."""

    try:
        return list(g.Phases)
    except Exception as first:
        try:
            g.gotostages()  # Input only; elsewhere (Output, no project) the first error stands
        except Exception as second:
            text = str(second)
            if "must be generated" in text or "generate" in text.lower():
                # e.g. a tunnel changed and not generated: PLAXIS refuses staged construction for the whole model
                from .errors import from_plaxis
                raise from_plaxis(second, "The phases are reachable only in staged construction, and PLAXIS refused "
                                          "to switch there: generate (generate_tunnel) or delete what it names.")
            raise first
        return list(g.Phases)


def find_phase(g, name):
    if isinstance(name, int):
        try:
            return phases_of(g)[name]
        except IndexError:
            raise HelperError("NOT_FOUND", "There is no phase number %d in the list." % name)
    phases = phases_of(g)  # first: in the soil/structures modes a phase is not reachable by its name either
    try:
        return getattr(g, name)
    except Exception:
        pass
    for phase in phases:
        if v.name_of(phase) == name or v.plain(v.get(phase, "Identification")) == name:
            return phase
    raise HelperError("NOT_FOUND", "No phase %r. list_phases shows the names." % name)


def list_phases(s, args):
    phases = []
    for index, phase in enumerate(phases_of(s.g)):
        row = {"index": index, "name": v.name_of(phase), "identification": v.plain(v.get(phase, "Identification")),
               "number": v.plain(v.get(phase, "Number"))}
        if s.program == "input":
            parent = v.get(phase, "PreviousPhase")
            code = v.plain(v.get(phase, "CalculationResult"))
            row.update({"previous_phase": v.name_of(parent), "calculation_result": code,
                        "status": _PHASE_STATUS.get(code, code),
                        "should_calculate": v.plain(v.get(phase, "ShouldCalculate"))})
            if code == 4:
                row["state_detail"] = "failed soft: stopped early (e.g. not enough load steps); the steps it reached have results"
            approach = v.get(phase, "DesignApproach")
            if approach is not None:
                row["design_approach"] = v.name_of(approach)
        else:
            try:
                steps = len(phase.Steps)
            except Exception:
                steps = None
            row.update({"step_count": steps, "has_results": bool(steps)})
            settings = v.get(phase, "InputSettings")
            if settings is not None:
                approach = v.plain(v.get(settings, "DesignApproachID"))
                if approach:
                    row["design_approach"] = approach
        phases.append(row)
    out = {"count": len(phases), "phases": phases}
    if s.program == "output":
        out["note"] = ("PLAXIS Output does not expose a phase's parent or calculation status; use target \"input\" "
                       "for the phase chain.")
    return out


def list_materials(s, args):
    rows = []
    for material in list(v.get(s.g, "Materials") or []):
        row = {"name": v.name_of(material), "identification": v.plain(v.get(material, "Identification")),
               "type": v.plain(v.get(material, "TypeName"))}
        for key, name in (("model", "SoilModel"), ("drainage", "DrainageType")):
            value = v.shown(material, name)
            if value is not None:
                row[key] = value
        rows.append(row)
    return {"count": len(rows), "materials": rows}


def inspect(s, args):
    path = args.get("path") or ""
    target = s.g if not path else v.resolve(s.g, path)
    out = v.describe(target, limit=int(args.get("limit") or 80))
    if path and out["ref"] is None and (v.is_staged(target) or set(out["properties"]) <= {"value"}):
        # the path ends at a property (e.g. "GWFlowBaseBC_3.h_start"), not at an object
        out = v.describe_value(target)
    out["path"] = path or "(the model)"
    return out


def list_members(s, args):
    path = args.get("path") or ""
    target = s.g if not path else v.resolve(s.g, path)
    if not path:  # the model: thousands of objects; its members split by case as PLAXIS names them
        names = v.members(target)
        return {"path": "(the model)", "properties": [n for n in names if n[:1].isupper()],
                "commands": [n for n in names if n[:1].islower()]}
    properties, commands, staged = v.split_members(target)
    out = {"path": path, "properties": properties, "commands": commands}
    if staged:
        out["staged"] = staged
        out["staged_note"] = v.STAGED_NOTE
    return out


MODE_HINT = ("Some objects and members exist only in some modes of PLAXIS 3D Input (boreholes and a soil layer's "
             "Soil in soil mode, geometry in structures mode): set_mode, then read again.")


_MODE_MEMBERS = {"soillayer": ("soil",)}  # members seen missing outside soil mode (Soillayer_1.Soil, live)


def _mode_only_object(message):
    from .ops_edit import _mode_only_name  # late import: ops_edit imports this module
    return not message.startswith("The model has no ") or _mode_only_name(message)


def _mode_dependent(obj, prop):
    """Is a missing member one that PLAXIS 3D shows only in some modes? Only then is set_mode the advice."""

    kind = str(v.plain(v.get(obj, "TypeName")) or "").lower()
    first = str(prop).split(".")[0].split("[")[0].lower()
    return any(kind.startswith(k) and first in members for k, members in _MODE_MEMBERS.items())


def read_values(s, args):
    """Several properties of several objects, optionally at one or more phases (staged values)."""

    paths = args.get("paths") or []
    properties = args.get("properties") or []
    phase_names = args.get("phases") or []
    if not paths or not properties:
        raise HelperError("INVALID_ARGUMENT", "paths and properties are both required.")
    phases = [find_phase(s.g, p) for p in phase_names]
    applies = args.get("inherited", True) is not False
    rows, parents = [], {}
    from . import staging  # late import: staging imports this module
    for path in paths:
        row = {"path": path}
        try:
            obj = v.resolve(s.g, path)
        except HelperError as exc:
            row["error"] = exc.message
            if exc.code == "NOT_FOUND" and s.program == "input" and _mode_only_object(exc.message):
                row["hint"] = MODE_HINT
            rows.append(row)
            continue
        values, inherited = {}, {}
        for prop in properties:
            try:
                if phases:
                    cells = []
                    owner, last = obj, prop
                    if "." in prop:  # Deform.ResetDisplacementsToZero: the member of a member
                        head, _, last = prop.rpartition(".")
                        owner = v.resolve(obj, head, label=path)
                    for ph in phases:
                        own = v.staged_value(owner, last, ph)
                        if own is None and applies:
                            value, _, source = staging.inherited(owner, last, ph, parents)
                            if source is not None:
                                inherited.setdefault(prop, {})[v.name_of(ph)] = source
                            own = value
                        cells.append(own)
                    values[prop] = cells
                else:
                    target = v.resolve(obj, prop, label=path)
                    values[prop] = v.plain(target)
            except HelperError as exc:
                values[prop] = {"error": exc.message}
                if exc.code == "NOT_FOUND" and s.program == "input" and _mode_dependent(obj, prop):
                    values[prop]["hint"] = MODE_HINT
        row["values"] = values
        if inherited:
            row["inherited_from"] = inherited
        rows.append(row)
    out = {"properties": properties, "rows": rows}
    if phases:
        out["phases"] = [v.name_of(p) for p in phases]
        out["note"] = (("Each value is the one that applies in the phase: set there, or inherited through "
                        "PreviousPhase (inherited_from names the phase it was set in; PLAXIS 3D sometimes stores a value in "
                        "every phase, e.g. after calculating, and then there is nothing to inherit). A null is set "
                        "nowhere up the "
                        "chain.") if applies else
                       ("Values set in each phase only (inherited=false); null = not set there, the PreviousPhase's "
                        "value applies."))
    return out


def list_objects(s, args):
    kind = args.get("kind")
    phase = find_phase(s.g, args["phase"]) if args.get("phase") is not None else None
    ranges = {"x": args.get("x_range"), "y": args.get("y_range"), "z": args.get("z_range")}
    mode = args.get("mode") or "inside"
    offset, limit = int(args.get("offset") or 0), int(args.get("limit") or 200)
    compact = bool(args.get("compact"))
    rows, parents = [], {}
    windowed = any(ranges.values())
    for collection, index, item in objects_of(s.g, kind):
        box = bounding_box(item) if windowed else None  # without a window, boxes only for the page shown
        if windowed and not _within(box, ranges, mode):
            continue
        rows.append((collection, index, item, box))
    page = [(c, i, item, box if (windowed or compact) else bounding_box(item))
            for c, i, item, box in rows[offset: offset + limit]]
    objects = []
    for collection, index, item, box in page:
        entry = {"name": v.name_of(item)}
        if not compact:
            entry["collection"] = collection
            ident = v.plain(v.get(item, "Identification"))
            if ident and ident != entry["name"]:
                entry["identification"] = ident
        if box and not compact:
            entry["bbox"] = box
        if phase is not None:
            entry.update(staged_entry(kind, item, phase, parents))
        elif not compact:
            material = v.get(item, "Material")
            if material is not None:
                entry["material"] = v.plain(material)
        objects.append(entry)
    more = offset + len(objects) < len(rows)
    out = {"kind": kind, "count": len(rows), "offset": offset, "returned": len(objects), "objects": objects,
           "next_offset": offset + len(objects) if more else None}
    if phase is not None:
        out["phase"] = v.name_of(phase)
        out["note"] = ("Staged values set in this phase; null = not set here, PLAXIS uses the PreviousPhase's value. "
                       "Values the object's Behaviour or Distribution does not use are left out.")
    if not rows:
        out["note"] = ("None found. Some collections exist only in certain modes (boreholes and soil layers in soil "
                       "mode; lines, polycurves and surfaces in the soil and structures modes) or once the model has "
                       "such an object.")
    return out


def staged_entry(kind, item, phase, parents):
    """The staged values list_objects shows for one object at one phase: the staging catalogue's values for kinds
    it covers (only those the object's Behaviour/Distribution uses), else the common ones."""

    from . import staging  # late import: staging imports this module
    out = {}
    props = staging.props_for_kind(kind)
    catalogued = staging.props_of(item, props) if props is not None else []
    for prop in STAGED_HINT:
        if prop not in catalogued and (props is None or prop not in [p.rstrip("?") for p in props]) and \
                v.member(item, prop)[0]:
            try:
                out[prop] = v.staged_value(item, prop, phase)
            except HelperError:
                pass
    mode = {}
    for prop in catalogued:
        governing = staging.governs(kind, prop)
        if not governing and not staging.used(kind, prop, mode):
            continue
        try:
            value = staging.cell(item, prop, phase)[0]
        except HelperError:
            continue
        out[prop] = value
        if governing:
            mode[prop] = value if value is not None else staging.effective(item, prop, phase, parents)[0]
    return out


def register(s):
    for name, func in (("list_phases", list_phases), ("list_materials", list_materials), ("inspect", inspect),
                       ("list_members", list_members), ("read_values", read_values),
                       ("list_objects", list_objects)):
        s.register(name, func, READ)
