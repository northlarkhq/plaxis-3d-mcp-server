"""Changing the model in PLAXIS Input: values, activation, new objects, phases, mode, staging copies."""

from .errors import HelperError, from_plaxis, plaxis_text
from .session import READ, WRITE
from . import staging
from . import values as v
from .ops_inspect import find_phase, phases_of

MODES = {"soil": "gotosoil", "structures": "gotostructures", "mesh": "gotomesh", "flow_conditions": "gotoflow",
         "staged_construction": "gotostages"}
_MODE_FALLBACK = {"gotoflow": "gotowater"}

MATERIAL_COMMANDS = {"soil": "soilmat", "plate": "platemat", "beam": "beammat", "embedded_beam": "embeddedbeammat",
                     "anchor": "anchormat", "geogrid": "geogridmat", "cable": "cablemat"}
# kind -> (mode, command, what it is built from). PLAXIS 3D: coordinates are [x, y, z]; surface features (plate,
# geogrid, interface, surface load ...) go on existing surfaces or on 3+ new points, line features (beam, embedded
# beam, anchor, line load ...) on existing lines/polycurves or on 2+ new points, point features on points.
CREATE = {
    "point": ("structures", "point", "points"),
    "line": ("structures", "line", "points"),
    "surface": ("structures", "surface", "points"),
    "borehole": ("soil", "borehole", "xy"),
    "soil_layer": ("soil", "soillayer", "thickness"),
    "plate": ("structures", "plate", "surface"),
    "geogrid": ("structures", "geogrid", "surface"),
    "interface": ("structures", None, "surface"),
    "surface_load": ("structures", "surfload", "surface"),
    "surface_displacement": ("structures", "surfdispl", "surface"),
    "contraction": ("structures", "contraction", "surface"),
    "flow_bc": ("structures", "surfgwfbc", "surface"),
    "surface_drain": ("structures", "surfdrain", "surface"),
    "beam": ("structures", "beam", "line"),
    "embedded_beam": ("structures", "embeddedbeam", "line"),
    "anchor": ("structures", "n2nanchor", "line"),
    "cable": ("structures", "cable", "line"),
    "line_load": ("structures", "lineload", "line"),
    "line_displacement": ("structures", "linedispl", "line"),
    "line_drain": ("structures", "linedrain", "line"),
    "well": ("structures", "well", "line"),
    "fixed_end_anchor": ("structures", "fixedendanchor", "point"),
    "point_load": ("structures", "pointload", "point"),
    "point_displacement": ("structures", "pointdispl", "point"),
    "extrusion": ("structures", "extrude", "extrude"),
    "water_level": ("flow_conditions", "waterlevel", "points"),
}
_GEOMETRY_PREFIXES = ("Point_", "Line_", "Surface_", "Polycurve_", "Polygon_", "Volume_")


def _require_input(s):
    if s.program != "input":
        raise HelperError("WRONG_PROGRAM", "The model is changed in PLAXIS Input (target=\"input\").")


def go_to(g, mode):
    command = MODES[mode]
    try:
        return getattr(g, command)()
    except Exception as exc:
        fallback = _MODE_FALLBACK.get(command)
        if fallback:
            try:
                return getattr(g, fallback)()
            except Exception:
                pass
        raise from_plaxis(exc, "PLAXIS Input could not switch to %s mode." % mode.replace("_", " "))


def _matches(wanted, shown, raw):
    if staging.same(wanted, shown):
        return True
    number = getattr(raw, "value", None)
    return isinstance(wanted, int) and not isinstance(wanted, bool) and number == wanted


# -- set_values ---------------------------------------------------------------------------------

def set_values(s, args):
    """changes: [{path, property, value, phase?}]; value {"ref": name} for objects. Each change is read back."""

    _require_input(s)
    changes = args.get("changes") or []
    if not isinstance(changes, list) or not changes:
        raise HelperError("INVALID_ARGUMENT", "changes must be a non-empty list of {path, property, value, phase}.")
    default_phase = args.get("phase")
    g = s.g
    results, failed, renamed = [], 0, {}
    for change in changes:
        row = {k: change.get(k) for k in ("path", "property", "phase") if change.get(k) is not None}
        try:
            prop = change.get("property")
            if not prop or "value" not in change:
                raise HelperError("INVALID_ARGUMENT", "Each change needs path, property and value.")
            parts = prop.split(".")
            path = _renamed_path(change.get("path"), renamed)
            if path != change.get("path"):
                row["path_used"] = path
            owner = v.resolve(g, path) if path else g
            for part in parts[:-1]:
                owner = v.resolve(owner, part)
            name = parts[-1]
            if not v.member(owner, name)[0]:
                same = [m for m in v.members(owner) if m.lower() == name.lower()]
                if len(same) == 1:  # PLAXIS's spelling: E50Ref, EOedRef, EURRef
                    name = same[0]
                    row["property_used"] = ".".join(parts[:-1] + [name])
            if not v.member(owner, name)[0]:
                close = [m for m in v.members(owner) if name.lower()[:3] in m.lower()][:8]
                raise HelperError("NOT_FOUND", "%s has no property %r%s." % (
                    path or "The model", prop,
                    ("; similar: " + ", ".join(close)) if close else "; list_members shows its properties"))
            value = v.resolve_argument(g, _renamed_value(change["value"], renamed))
            phase_name = change.get("phase", default_phase)
            old_name = v.name_of(owner)
            if phase_name is not None:
                phase = find_phase(g, phase_name)
                row["phase"] = v.name_of(phase)
                pieces = None
                try:
                    row["before"] = staging.cell(owner, name, phase)[0]
                    row["method"] = staging.write(g, owner, name, phase, value)
                except HelperError as exc:
                    pieces = staged_pieces(g, owner) if len(parts) == 1 else []
                    if not pieces and "subscriptable" in exc.message:
                        phase_name = None  # not staged (a phase's own setting, a material ...): set it plainly
                        row.pop("phase", None)
                        row["phase_ignored"] = ("%s has no value per phase: it was set once, without a phase."
                                                % prop)
                    elif not pieces:
                        raise
                if pieces:
                    # a parent object (IntXpos) is cut into pieces (IntXpos_1 ...) that hold the staged values
                    row["pieces"] = [_write_piece(g, piece, name, phase, value) for piece in pieces]
                    bad = [p for p in row["pieces"] if "error" in p]
                    row["value"] = row["pieces"][0].get("value") if not bad else None
                    if bad:
                        raise HelperError("PLAXIS_ERROR", "%d of %d pieces of %s refused %s (see pieces)."
                                          % (len(bad), len(pieces), old_name, name))
                    results.append(row)
                    continue
                if phase_name is not None:
                    shown, raw = staging.cell(owner, name, phase)
            if phase_name is None:
                row["before"] = v.shown(owner, name)  # enumerations as PLAXIS's text, like the readback
                row["method"] = _set_plain(owner, name, value)
                raw = getattr(owner, name, None)
                shown = v.shown(owner, name)
            if isinstance(shown, list) and phase_name is not None and len(parts) == 1:
                pieces = staged_pieces(g, owner)
                if pieces and len(pieces) == len(shown):  # a parent: name each piece's value
                    row.pop("before", None)
                    row["pieces"] = [{"object": v.name_of(p), "value": x} for p, x in zip(pieces, shown)]
                    shown = shown[0] if all(_matches(v.plain(value), x, None) for x in shown) else shown
            row["value"] = shown
            if not _matches(v.plain(value), shown, raw):
                row["warning"] = "PLAXIS accepted the change but reads back %r." % (shown,)
            new_name = v.name_of(owner)
            if old_name and new_name and new_name != old_name:
                renamed[old_name] = new_name
                row["renamed_to"] = new_name
                row["note"] = ("PLAXIS renamed %s to %s (a material's name follows its Identification); later "
                               "changes in this list that name %s were sent to %s."
                               % (old_name, new_name, old_name, new_name))
            if name == "Conditions" and phase_name is not None:
                row["note"] = "Setting Conditions can change the water conditions' Active value; check it."
            if phase_name is not None and len(parts) == 1:
                unused = _unused_note(owner, name, phase)
                if unused:
                    row["note"] = unused
        except Exception as exc:  # one change failing never stops the others (nor hides what was applied)
            message = exc.message if isinstance(exc, HelperError) else from_plaxis(
                exc, "The change could not be made or read back.").message
            row["error"] = message
            if "read-only" in message and change.get("property", "").startswith("Deform.") and \
                    "UseDefaultIterationParams" not in change.get("property", ""):
                row["hint"] = ("PLAXIS keeps the iteration settings read-only while the phase uses its defaults: "
                               "set Deform.UseDefaultIterationParams to false first (an earlier change in the "
                               "same list).")
            elif message.startswith("The model has no ") and _mode_only_name(message):
                from .ops_inspect import MODE_HINT
                row["hint"] = MODE_HINT
            elif "read-only" in message and change.get("property", "").lower() == "rinter":
                row["hint"] = "Rinter is read-only until InterfaceStrengthDetermination is \"Manual\": set that first."
            elif "read-only" in message and change.get("property") == "K0Secondary":
                row["hint"] = "K0Secondary is read-only while K0PrimaryIsK0Secondary is true: set that false first."
            failed += 1
        results.append(row)
    out = {"changed": len(results) - failed, "failed": failed, "results": results}
    stale = _calculated_phases(g, [r.get("phase") for r in results if "error" not in r and r.get("phase")])
    if stale:
        out["recalculate_note"] = _RECALC_NOTE % ", ".join(stale)
    if renamed:
        out["renamed"] = renamed
    return out


_MODE_ONLY_PREFIXES = ("'borehole", "'soillayer", "'point", "'line", "'polygon", "'surface", "'polycurve",
                       "'volume", "'cylinder", "'tunnel")


def _mode_only_name(message):
    """Does a "The model has no 'X'" message name an object that exists in some modes only (boreholes and layers
    in soil mode, geometry in structures mode)? A missing material or phase is just missing."""

    return message.lower()[len("The model has no "):].startswith(_MODE_ONLY_PREFIXES)


_RECALC_NOTE = ("%s still show(s) calculated: PLAXIS does not mark a phase for recalculation when its staged "
                "values change, so its results no longer match the model. Calculate it (and the phases after it) "
                "by name.")


def _calculated_phases(g, names):
    """The phases among these names that PLAXIS shows calculated and not marked for calculation."""

    out = []
    for name in dict.fromkeys(n for n in names if n):
        try:
            phase = find_phase(g, name)
        except Exception:
            continue
        if v.get(phase, "CalculationResult") == 1 and v.get(phase, "ShouldCalculate") is not True:
            out.append(name)
    return out


def _renamed_value(value, renamed):
    """{"ref": "Fill MC's old name"} given the name PLAXIS gave it earlier in the same call; lists element-wise."""

    if not renamed:
        return value
    if isinstance(value, dict) and set(value) == {"ref"} and isinstance(value["ref"], str):
        return {"ref": _renamed_path(value["ref"], renamed)}
    if isinstance(value, list):
        return [_renamed_value(x, renamed) for x in value]
    return value


def _renamed_path(path, renamed):
    """A path with an object renamed earlier in the same call ("Fill MC" -> "FillMC") given its new name."""

    if not path or not renamed:
        return path
    head, dot, rest = path.partition(".")
    return renamed.get(head, head) + dot + rest


_PIECE_COLLECTIONS = ("Soils", "Plates", "Beams", "EmbeddedBeams", "NodeToNodeAnchors", "FixedEndAnchors", "Cables",
                      "Geogrids", "Interfaces", "SurfaceLoads", "LineLoads", "PointLoads", "SurfaceDisplacements",
                      "LineDisplacements", "PointDisplacements", "SurfaceContractions", "SurfaceGroundwaterFlowBCs",
                      "LineDrains", "SurfaceDrains", "Wells")


def staged_pieces(g, item):
    """The staged pieces of a parent object: PLAXIS 3D cuts a plate or interface IntXpos into IntXpos_1,
    IntXpos_2 ... (the ones staged construction lists); [] when it has none."""

    name = v.name_of(item)
    if not name:
        return []
    prefix = name + "_"
    out = []
    for collection in _PIECE_COLLECTIONS:
        try:
            members = list(getattr(g, collection))
        except Exception:
            continue
        for member in members:
            member_name = v.name_of(member) or ""
            if member_name.startswith(prefix) and member_name[len(prefix):].isdigit():
                out.append(member)
        if out:
            break
    return out


def _write_piece(g, piece, name, phase, value):
    row = {"object": v.name_of(piece)}
    try:
        staging.write(g, piece, name, phase, value)
        row["value"] = staging.cell(piece, name, phase)[0]
    except Exception as exc:
        row["error"] = exc.message if isinstance(exc, HelperError) else plaxis_text(exc)
    return row


def _unused_note(owner, name, phase):
    """A note when a staged value just written is not used by the object's Behaviour/Distribution in that phase
    (e.g. h_start while Distribution is uniform), so the change has no effect until that is set too."""

    kind = staging.kind_of(owner)
    if kind is None or staging.governs(kind, name):
        return None
    try:
        mode = staging.mode_at(kind, owner, phase)
    except HelperError:
        return None
    if staging.used(kind, name, mode):
        return None
    shown = ", ".join("%s %r" % (k, mode[k]) for k in sorted(mode))
    return ("%s is not used while %s at %s; set Behaviour/Distribution too (e.g. Distribution \"Start/end values\" "
            "for h_start/h_end)." % (name, shown, v.name_of(phase)))


def _set_plain(owner, name, value):
    # Only PLAXIS's own set command: a Python assignment to a member a proxy does not have would only set a
    # local attribute and look like success.
    try:
        owner.setproperties(name, value)
        return "setproperties"
    except Exception as exc:
        raise HelperError("PLAXIS_ERROR", "PLAXIS refused %s = %r: %s" % (name, v.plain(value), plaxis_text(exc)))


# -- set_active -------------------------------------------------------------------------------------

def set_active(s, args):
    _require_input(s)
    g = s.g
    items = [v.resolve(g, p) for p in args.get("objects") or []]
    phases = [find_phase(g, p) for p in args.get("phases") or []]
    if not items or not phases:
        raise HelperError("INVALID_ARGUMENT", "objects and phases are both required.")
    active = bool(args.get("active", True))
    command = g.activate if active else g.deactivate
    errors = {}
    try:
        command(items, phases)
    except Exception as first_exc:
        # PLAXIS sometimes refuses a long list ("Invalid parameters", seen live with 12 objects) that it takes
        # one by one: try each, and name the ones it still refuses
        for item in items:
            try:
                command([item], phases)
            except Exception as exc:
                errors[v.name_of(item)] = plaxis_text(exc)
        if len(errors) == len(items):
            raise from_plaxis(first_exc, "PLAXIS could not %s them." % ("activate" if active else "deactivate"))
    readback = []
    for item in items:
        row = {"object": v.name_of(item)}
        pieces = staged_pieces(g, item)
        if pieces:  # a parent cut into pieces: one row per piece, by name
            row["pieces"] = dict((v.name_of(p), [staging.cell(p, "Active", ph)[0] for ph in phases])
                                 for p in pieces)
        elif v.member(item, "Active")[0]:
            row["Active"] = [staging.cell(item, "Active", ph)[0] for ph in phases]
        elif v.name_of(item) in errors:
            row["refused"] = errors[v.name_of(item)]
        else:
            row["note"] = "A geometric object: PLAXIS switched the features on it."
        readback.append(row)
    out = {"active": active, "phases": [v.name_of(p) for p in phases], "objects": readback}
    stale = _calculated_phases(g, [v.name_of(p) for p in phases])
    if stale:
        out["recalculate_note"] = _RECALC_NOTE % ", ".join(stale)
    if errors:
        out["refused"] = errors
        out["note"] = "PLAXIS refused the whole list, so each object was sent on its own; refused names those it still refused."
    return out


# -- create -----------------------------------------------------------------------------------------

def _coords(value, what="A point"):
    if (isinstance(value, (list, tuple)) and len(value) == 3
            and all(isinstance(n, (int, float)) and not isinstance(n, bool) for n in value)):
        return (float(value[0]), float(value[1]), float(value[2]))
    raise HelperError("INVALID_ARGUMENT", "%s is [x, y, z] in PLAXIS 3D, not %r." % (what, value))


def _vertex(g, vertex):
    if isinstance(vertex, str):
        return v.resolve(g, vertex)
    if isinstance(vertex, dict) and "ref" in vertex:
        return v.resolve(g, vertex["ref"])
    return _coords(vertex, "A point (or the name of an existing point)")


def _created(reply):
    items = reply if isinstance(reply, (list, tuple)) else [reply]
    return [item for item in items if v.name_of(item)]


def create(s, args):
    _require_input(s)
    g = s.g
    kind = args.get("kind")
    out = {"kind": kind}
    if kind == "material":
        material_type = args.get("material_type")
        if material_type not in MATERIAL_COMMANDS:
            raise HelperError("INVALID_ARGUMENT", "material_type must be one of %s." % ", ".join(MATERIAL_COMMANDS))
        props = dict(args.get("properties") or {})
        if material_type in ("plate", "geogrid"):
            for alias in ("nu", "nu12", "Nu12"):
                if alias in props and "StructNu12" not in props:
                    # a PLAXIS 3D plate's Poisson's ratio is StructNu12 ("nu" is refused as unknown)
                    props["StructNu12"] = props.pop(alias)
                    out["alias_note"] = "%s was set as StructNu12, the plate's Poisson's ratio." % alias
        if material_type != "soil" and not props.get("MaterialType"):
            # PLAXIS 3D: a new structural material has no stiffness properties (d, E1, A, EA ...) until its
            # MaterialType is set ("Unknown property: d"), so it goes first
            props["MaterialType"] = "Elastic"
            out["note"] = "MaterialType set to Elastic (structural properties exist only once a type is set)."
        if material_type in ("beam", "embedded_beam") and "CrossSectionType" not in props and \
               any(k in props for k in ("A", "I2", "I3", "I23")):
            props["CrossSectionType"] = "userdefined"  # A, I2, I3 are read-only for a predefined section
        if material_type == "soil":
            # K0 values are read-only until K0 is manual, and K0Secondary while it equals K0Primary (seen live)
            if any(k in props for k in ("K0Primary", "K0Secondary")) and "K0Determination" not in props:
                props["K0Determination"] = "Manual"
            if "K0Secondary" in props and "K0PrimaryIsK0Secondary" not in props:
                props["K0PrimaryIsK0Secondary"] = False
            if "K0Secondary" in props and "K0Primary" not in props:
                # PLAXIS leaves K0Primary at 0 when K0 becomes manual (seen live): give it Jaky's 1 - sin(phi)
                phi = next((props[k] for k in props if k.lower() == "phi"), None)
                if not isinstance(phi, (int, float)) or isinstance(phi, bool):
                    raise HelperError("INVALID_ARGUMENT", "K0Secondary without K0Primary: give K0Primary too (PLAXIS "
                                                          "would leave it 0), or phi so it can be 1 - sin(phi).")
                import math
                props["K0Primary"] = round(1.0 - math.sin(math.radians(float(phi))), 4)
                out["k0_note"] = ("K0Primary set to 1 - sin(phi) = %s (only K0Secondary was given; PLAXIS would "
                                  "leave it 0)." % props["K0Primary"])
        if material_type == "soil" and any(k.lower() == "rinter" for k in props) and \
                "InterfaceStrengthDetermination" not in props:
            props["InterfaceStrengthDetermination"] = "Manual"  # Rinter is read-only until then (seen live)
        first = [k for k in ("Identification", "MaterialType", "SoilModel", "CrossSectionType", "K0Determination",
                             "K0PrimaryIsK0Secondary", "InterfaceStrengthDetermination") if k in props]
        pairs = []
        for key in first + [k for k in props if k not in first]:
            pairs.extend([key, v.resolve_argument(g, props[key])])
        try:
            reply = getattr(g, MATERIAL_COMMANDS[material_type])(*pairs)
        except Exception as exc:
            raise from_plaxis(exc, "PLAXIS could not create the %s material." % material_type)
        created = _created(reply)
        out["created"] = [v.name_of(c) for c in created]
        if created and props.get("Identification") and v.name_of(created[0]) != props["Identification"]:
            out["name_note"] = ("PLAXIS names the material %s after its Identification %r: use %s in paths and "
                                "{\"ref\": ...}." % (v.name_of(created[0]), props["Identification"],
                                                     v.name_of(created[0])))
        if not props.get("Identification") and not props.get("MaterialName"):
            out["warning"] = "Give the material an Identification: a <NoName> material is hard to tell apart, and PLAXIS can refuse to calculate with one."
        return out
    if kind == "model_extent":
        return _model_extent(g, args, out)
    if kind not in CREATE:
        raise HelperError("INVALID_ARGUMENT", "kind must be one of material, model_extent, %s."
                          % ", ".join(sorted(CREATE)))
    mode, command, built_from = CREATE[kind]
    go_to(g, mode)
    if built_from == "xy":
        if args.get("x") is None or args.get("y") is None:
            raise HelperError("INVALID_ARGUMENT", "A borehole needs x and y.")
        call_args = [float(args["x"]), float(args["y"])]
    elif built_from == "extrude":
        if not args.get("on") or not args.get("vector"):
            raise HelperError("INVALID_ARGUMENT", "An extrusion needs `on` (surfaces, lines or polycurves) and "
                                                  "`vector` [dx, dy, dz].")
        call_args = [[v.resolve(g, p) for p in args["on"]], _coords(args["vector"], "vector")]
    elif built_from == "thickness":
        # PLAXIS 3D's soillayer needs a thickness ("Invalid parameters" without one); a new layer starts at the
        # bottom of the one above (0 for the first), so the thickness comes from the levels when not given, and
        # the levels are set afterwards (a zero-thickness layer answers with text only, seen live)
        if args.get("thickness") is not None:
            thickness = float(args["thickness"])
        else:
            base = _lowest_layer_bottom(g)
            upper = args.get("top")
            if upper is None or base is not None:
                upper = base if base is not None else 0.0  # a lower layer starts at the base; the first at 0
            thickness = 0.0
            if args.get("bottom") is not None:
                if float(args["bottom"]) >= float(upper) and (base is not None or args.get("top") is None):
                    raise HelperError("INVALID_ARGUMENT", "bottom %s is not below the new layer's top %s (%s): "
                                                          "a new layer goes below the existing ones. Give a lower "
                                                          "bottom, or change an existing layer's Bottom with "
                                                          "set_values on Soillayer_n.Zones[i]."
                                      % (args["bottom"], upper, "the bottom of the lowest layer" if base is not None
                                         else "the first layer starts at 0"))
                if float(upper) > float(args["bottom"]):
                    thickness = float(upper) - float(args["bottom"])
        call_args = [thickness]
    elif args.get("on"):
        targets = [v.resolve(g, p) for p in args["on"]]
        call_args = targets if len(targets) == 1 else [targets]  # several objects go as one group: (A B)
    elif args.get("points"):
        call_args = [_vertex(g, p) for p in args["points"]]
        least = {"surface": 3, "line": 2, "water_level": 3}.get(kind if built_from == "points" else built_from, 1)
        if len(call_args) < least:
            raise HelperError("INVALID_ARGUMENT", "A %s needs at least %d points [x, y, z]."
                              % (kind.replace("_", " "), least))
    else:
        raise HelperError("INVALID_ARGUMENT", "%s needs `points` ([x, y, z] or point names) or `on` (existing "
                                              "%ss)." % (kind, built_from if built_from != "points" else "point"))
    if kind == "interface":
        command = "neginterface" if args.get("side") == "negative" else "posinterface"
    try:
        reply = getattr(g, command)(*call_args)
    except Exception as exc:
        raise from_plaxis(exc, "PLAXIS could not create the %s." % kind.replace("_", " "))
    created = _created(reply)
    if kind == "soil_layer":
        # soillayer answers with the borehole volume it makes, or only text ("Added Soillayer_1") for a
        # zero-thickness layer: the layer is the newest one either way
        try:
            main = list(g.Soillayers)[-1]
        except Exception as exc:
            raise from_plaxis(exc, "PLAXIS reported %r but the new soil layer could not be found."
                              % v.plain(reply))
        created = [main]  # not the borehole volumes PLAXIS lists (all of them, some unnamed)
        if args.get("top") is not None or args.get("bottom") is not None:
            out["levels"] = _layer_levels(main, args.get("top"), args.get("bottom"), out)
    elif not created:
        out["created"] = []
        out["reply"] = v.plain(reply)
        return out
    else:
        features = [c for c in created if not (v.name_of(c) or "").startswith(_GEOMETRY_PREFIXES)]
        main = (features or created)[-1] if built_from not in ("points", "extrude") else created[-1]
    if args.get("name"):
        try:
            g.rename(main, args["name"])
        except Exception as exc:
            out["rename_error"] = plaxis_text(exc)
    if args.get("material"):
        try:
            g.setmaterial([main], v.resolve(g, args["material"]))
        except Exception as exc:
            out["material_error"] = plaxis_text(exc)
    if args.get("properties"):
        pairs = []
        for key, val in args["properties"].items():
            pairs.extend([key, v.resolve_argument(g, val)])
        try:
            main.setproperties(*pairs)
        except Exception as exc:
            out["properties_error"] = plaxis_text(exc)
    out["created"] = [v.name_of(c) for c in created]
    out["object"] = v.name_of(main)
    out["mode"] = mode
    return out


def _lowest_layer_bottom(g):
    """The bottom of the lowest soil layer at the first borehole (None when there is no layer)."""

    try:
        layers = list(g.Soillayers)
        if not layers:
            return None
        bottom = v.get(list(v.get(layers[-1], "Zones") or [])[0], "Bottom")
        return float(bottom) if isinstance(bottom, (int, float)) and not isinstance(bottom, bool) else None
    except Exception:
        return None


def _layer_levels(layer, top, bottom, report):
    """Top and bottom of a soil layer at every borehole (its Zones; seen live in PLAXIS 3D: Soillayer_1.Zones[0]
    has Top, Bottom and Thickness). The bottom goes first when the layer moves down, so the thickness stays
    positive. Only the first layer's Top can be set: a lower layer's Top is the bottom of the layer above
    (read-only, seen live), so a differing `top` there is reported, not applied."""

    out = []
    for zone in list(v.get(layer, "Zones") or []):
        pairs = [("Top", top), ("Bottom", bottom)]
        current_top = v.get(zone, "Top")
        if top is not None and bottom is not None and isinstance(current_top, (int, float)) and \
               float(bottom) < float(current_top):
            pairs.reverse()
        for prop, value in pairs:
            if value is None:
                continue
            if prop == "Top" and isinstance(current_top, (int, float)) and abs(float(current_top) - float(value)) < 1e-9:
                continue
            try:
                zone.setproperties(prop, float(value))
            except Exception as exc:
                if prop == "Top" and "read-only" in plaxis_text(exc).lower():
                    report["top_note"] = ("Only the first layer's top can be set: this layer starts at %s, the "
                                          "bottom of the layer above (top %s not applied). Change the upper "
                                          "layer's Bottom to move it." % (current_top, value))
                    continue
                raise from_plaxis(exc, "PLAXIS created %s but refused its %s %s." % (v.name_of(layer),
                                                                                     prop.lower(), value))
        out.append({"borehole": v.name_of(v.get(zone, "Borehole")), "top": v.get(zone, "Top"),
                    "bottom": v.get(zone, "Bottom")})
    if not out:
        raise HelperError("NOT_FOUND", "The new layer has no zones to set levels on (is there a borehole?).")
    return out


def _model_extent(g, args, out):
    """The model's plan extent: SoilContour.initializerectangular(xmin, ymin, xmax, ymax), in soil mode."""

    points = args.get("points") or []
    ok = (isinstance(points, list) and len(points) == 2 and all(
        isinstance(p, (list, tuple)) and len(p) >= 2 and all(isinstance(c, (int, float)) and not isinstance(c, bool)
                                                             for c in p[:2]) for p in points))
    if not ok:
        raise HelperError("INVALID_ARGUMENT", "model_extent needs points [[xmin, ymin], [xmax, ymax]] (plan corners).")
    (x1, y1), (x2, y2) = [p[:2] for p in points]
    xmin, xmax, ymin, ymax = min(x1, x2), max(x1, x2), min(y1, y2), max(y1, y2)
    if xmax - xmin <= 0 or ymax - ymin <= 0:
        raise HelperError("INVALID_ARGUMENT", "The model extent must have a size in x and y.")
    go_to(g, "soil")
    try:
        g.SoilContour.initializerectangular(float(xmin), float(ymin), float(xmax), float(ymax))
    except Exception as exc:
        raise from_plaxis(exc, "PLAXIS could not set the model extent.")
    out.update({"extent": {"xmin": xmin, "ymin": ymin, "xmax": xmax, "ymax": ymax}, "mode": "soil",
                "note": "The vertical extent follows the boreholes' layers (top of the first, bottom of the last)."})
    return out


# -- phases -----------------------------------------------------------------------------------------

def create_phase(s, args):
    _require_input(s)
    g = s.g
    reference = find_phase(g, args.get("reference_phase") if args.get("reference_phase") is not None
                           else phases_of(g)[-1].Name.value)
    position = args.get("position") or "after"
    if position not in ("after", "before"):
        raise HelperError("INVALID_ARGUMENT", "position is \"after\" or \"before\".")
    before = set(v.name_of(p) for p in phases_of(g))
    go_to(g, "staged_construction")
    try:
        getattr(g, "phase" if position == "after" else "insertphase")(reference)
    except Exception as exc:
        raise from_plaxis(exc, "PLAXIS could not add a phase %s %s." % (position, v.name_of(reference)))
    s._reset_caches()
    created = [p for p in phases_of(g) if v.name_of(p) not in before]
    if not created:
        raise HelperError("PLAXIS_ERROR", "PLAXIS reported no new phase.")
    phase = created[0]
    out = {"phase": v.name_of(phase), "previous_phase": v.name_of(v.get(phase, "PreviousPhase")),
           "position": position, "reference_phase": v.name_of(reference)}
    if args.get("identification"):
        try:
            phase.setproperties("Identification", args["identification"])
            out["identification"] = args["identification"]
        except Exception as exc:
            out["identification_error"] = plaxis_text(exc)
    ref_name = v.name_of(reference)
    if position == "before":
        out["chain_note"] = "%s now follows the new phase and must be recalculated." % ref_name
    else:
        children = [v.name_of(p) for p in phases_of(g) if v.name_of(v.get(p, "PreviousPhase")) == ref_name
                    and v.name_of(p) != out["phase"]]
        if children:
            out["chain_note"] = ("%s's other children (%s) still start from %s, not from the new phase; use "
                                 "position=\"before\" with a child to insert into the chain."
                                 % (ref_name, ", ".join(children), ref_name))
    out["staging_note"] = ("The new phase's staged values are null (unset): it uses its PreviousPhase's state. "
                           "Change only what differs.")
    parent = v.get(phase, "PreviousPhase")
    if parent is not None and v.get(parent, "PreviousPhase") is not None:
        # PLAXIS starts a new phase with default settings, not its parent's: say which ones differ (not after the
        # initial phase, whose K0 procedure and other settings never carry over)
        differing = settings_differences(parent, phase, skip=("PreviousPhase", "ShouldCalculate",
                                                              "DesignApproach"))
        if differing:
            out["settings_not_copied"] = differing
            out["settings_note"] = ("PLAXIS gives a new phase default calculation settings, not those of %s. "
                                    "Set the ones that should carry over with set_values." % v.name_of(parent))
    parent_approach = v.get(parent, "DesignApproach") if parent is not None else None
    if parent_approach is not None and v.get(phase, "DesignApproach") is None:
        out["design_approach_warning"] = (
            "The new phase has no design approach, while %s uses %s: PLAXIS does not copy it. Set it with "
            "set_values([{\"path\": \"%s\", \"property\": \"DesignApproach\", \"value\": {\"ref\": \"%s\"}}]) "
            "if the phase belongs to the same calculation case."
            % (v.name_of(parent), v.name_of(parent_approach), out["phase"], v.name_of(parent_approach)))
    return out


def delete_phase(s, args):
    _require_input(s)
    g = s.g
    phase = find_phase(g, args.get("phase"))
    phases = phases_of(g)
    name = v.name_of(phase)
    if name == v.name_of(phases[0]):
        raise HelperError("INVALID_ARGUMENT", "The initial phase cannot be deleted.")
    children = [p for p in phases if v.name_of(v.get(p, "PreviousPhase")) == name]
    moved = []
    if children:
        target_name = args.get("reparent_children_to")
        if target_name is None:
            raise HelperError("HAS_CHILDREN", "%s has child phases (%s). Give reparent_children_to (e.g. its own "
                                              "previous phase, %s) so they are moved first."
                              % (name, ", ".join(v.name_of(c) for c in children),
                                 v.name_of(v.get(phase, "PreviousPhase"))),
                              details={"children": [v.name_of(c) for c in children]})
        target = find_phase(g, target_name)
        for child in children:
            try:
                child.setproperties("PreviousPhase", target)
            except Exception as exc:
                raise from_plaxis(exc, "%s could not be moved to %s; nothing was deleted."
                                  % (v.name_of(child), v.name_of(target)))
            moved.append(v.name_of(child))
    try:
        g.delete(phase)
    except Exception as exc:
        raise from_plaxis(exc, "PLAXIS could not delete %s." % name)
    out = {"deleted": name}
    if moved:
        out["reparented"] = {"phases": moved, "to": v.name_of(target),
                             "note": "Moved phases must be recalculated."}
    return out


def set_mode(s, args):
    _require_input(s)
    mode = args.get("mode")
    if mode not in MODES:
        raise HelperError("INVALID_ARGUMENT", "mode must be one of %s." % ", ".join(MODES))
    go_to(s.g, mode)
    out = {"mode": mode}
    if args.get("phase") is not None:
        phase = find_phase(s.g, args["phase"])
        try:
            s.g.setcurrentphase(phase)
        except Exception as exc:
            raise from_plaxis(exc, "PLAXIS could not show %s." % v.name_of(phase))
        out["current_phase"] = v.name_of(phase)
    return out


# -- run_command --------------------------------------------------------------------------------------

def run_command(s, args):
    """Any PLAXIS command on any object (or the model): the way to reach what no other tool covers."""

    command = args.get("command") or ""
    if not command or command.startswith("_") or not command[:1].islower():
        raise HelperError("INVALID_ARGUMENT", "command is a PLAXIS command name in lower case, e.g. \"echo\".")
    target = v.resolve(s.g, args["path"]) if args.get("path") else s.g
    try:
        func = getattr(target, command)
    except Exception:
        raise HelperError("NOT_FOUND", "%s has no command %r; list_members shows its commands."
                          % (args.get("path") or "The model", command))
    arguments = [v.resolve_argument(s.g, a) for a in args.get("arguments") or []]
    try:
        reply = func(*arguments)
    except Exception as exc:
        raise from_plaxis(exc, "%s failed." % command)
    return {"command": command, "path": args.get("path") or "(the model)", "result": v.plain(reply)}


# -- copy_staging and compare_phases -------------------------------------------------------------------

def _wanted_object(item, names):
    return not names or v.name_of(item) in names


def copy_staging(s, args):
    """Make target phases match a source phase's staged values (all kinds, or some; all objects, or some)."""

    _require_input(s)
    source_name = args.get("from_phase")
    target_names = args.get("to_phases") or []
    if source_name is None or not target_names:
        raise HelperError("INVALID_ARGUMENT", "from_phase and to_phases are required.")
    find_phase(s.g, source_name)
    for name in target_names:
        find_phase(s.g, name)
    chosen = staging.selection(args.get("kinds"), args.get("properties"))
    names = set(args.get("objects") or [])
    dry_run = bool(args.get("dry_run"))
    fill_inherited = bool(args.get("fill_inherited"))

    def runner(server, g, job):
        source = find_phase(g, source_name)
        targets = [find_phase(g, n) for n in target_names]
        parents = {}
        report = {"from_phase": v.name_of(source), "to_phases": [v.name_of(t) for t in targets], "dry_run": dry_run,
                  "compared": 0, "changes": [], "failures": [], "left_inherited": 0, "missing": [], "not_used": 0}
        if not dry_run:
            go_to(g, "staged_construction")
        for kind, collections, props in chosen:
            for item in staging.objects(g, kind, collections):
                if not _wanted_object(item, names):
                    continue
                mode = {}  # the source phase's Behaviour/Distribution: values it does not use are not copied
                for prop in staging.props_of(item, props):
                    job.check_cancel()
                    job.current = {"kind": kind, "object": v.name_of(item), "written": len(report["changes"])}
                    if not staging.used(kind, prop, mode):
                        report["not_used"] += 1
                        continue
                    try:
                        value, raw, _ = staging.effective(item, prop, source, parents)
                    except HelperError:
                        report["missing"].append("%s.%s" % (v.name_of(item), prop))
                        continue
                    if staging.governs(kind, prop):
                        mode[prop] = value
                    if value is None:
                        continue
                    for target in targets:
                        report["compared"] += 1
                        own = staging.cell(item, prop, target)[0]
                        if own is None:
                            current = staging.inherited(item, prop, target, parents)[0]
                            if staging.same(current, value) and not fill_inherited:
                                report["left_inherited"] += 1
                                continue
                        elif staging.same(own, value):
                            continue
                        change = {"kind": kind, "object": v.name_of(item), "property": prop,
                                  "phase": v.name_of(target), "before": own, "after": value}
                        if not dry_run:
                            try:
                                change["method"] = staging.write(g, item, prop, target, staging.writable(raw))
                                readback = staging.cell(item, prop, target)[0]
                                if not staging.same(readback, value):
                                    change["error"] = "reads back %r" % (readback,)
                                    report["failures"].append(change)
                                    continue
                            except HelperError as exc:
                                change["error"] = exc.message
                                report["failures"].append(change)
                                continue
                        report["changes"].append(change)
        report["change_count"] = len(report["changes"])
        if len(report["changes"]) > 200:
            report["changes"] = report["changes"][:200]
            report["changes_truncated"] = True
        report["note"] = ("Unset (null) target values that already inherit the right value are left alone "
                          "(left_inherited); fill_inherited=true writes them too. Values the source phase's "
                          "Behaviour/Distribution does not use are not copied (not_used).")
        return report

    return s.start_job("copy_staging", {"from_phase": source_name, "to_phases": target_names,
                                        "dry_run": dry_run}, runner, exclusive=True)


# members of a phase that are identity, results or bookkeeping rather than calculation settings
_NOT_SETTINGS = frozenset(("Name", "Identification", "Number", "TypeName", "Comments", "Metadata", "UserFeatures",
                           "Steps", "Reached", "ID", "IsModified", "CalculationResult", "LogInfo", "FirstStep", "LastStep",
                           "InputSettings", "Parent", "ITER_CACHE_COUNT", "Deform", "GroundwaterFlow",
                           "ConsolidationParams", "SafetyParams", "DynamicsParams"))
_SETTING_GROUPS = ("Deform", "GroundwaterFlow", "ConsolidationParams", "SafetyParams", "DynamicsParams")


def phase_settings(phase):
    """{setting: value} for a phase's own settings and those of its calculation-settings objects (Deform...),
    every readable scalar or object reference; read generically so no setting is missed."""

    out = {}
    owners = [("", phase)] + [(group + ".", v.get(phase, group)) for group in _SETTING_GROUPS]
    for prefix, owner in owners:
        if owner is None or isinstance(owner, (str, int, float, bool)):
            continue
        for member in v.members(owner):
            if not member[:1].isupper() or member in _NOT_SETTINGS:
                continue
            try:
                value = v.plain(getattr(owner, member))
            except Exception:
                continue
            if isinstance(value, (list, dict)) and not (isinstance(value, dict) and set(value) == {"ref"}):
                continue
            out[prefix + member] = value
    return out


def settings_differences(a, b, skip=()):
    first, second = phase_settings(a), phase_settings(b)
    return [{"setting": key, v.name_of(a): first[key], v.name_of(b): second[key]}
            for key in sorted(set(first) & set(second))
            if key not in skip and not staging.same(first[key], second[key])]


def compare_phases(s, args):
    """What differs between two phases: the values that apply (own or inherited), and the phase settings."""

    _require_input(s)
    a_name, b_name = args.get("phase_a"), args.get("phase_b")
    if a_name is None or b_name is None:
        raise HelperError("INVALID_ARGUMENT", "phase_a and phase_b are required.")
    find_phase(s.g, a_name)
    find_phase(s.g, b_name)
    chosen = staging.selection(args.get("kinds"), args.get("properties"))
    names = set(args.get("objects") or [])

    def runner(server, g, job):
        a, b = find_phase(g, a_name), find_phase(g, b_name)
        parents = {}
        diffs, water_ignored, compared = [], 0, 0
        ignore_water = v.get(b, "PorePresCalcType") == staging.PORE_PRESSURES_FROM_PREVIOUS
        for kind, collections, props in chosen:
            for item in staging.objects(g, kind, collections):
                if not _wanted_object(item, names):
                    continue
                mode_a, mode_b = {}, {}
                for prop in staging.props_of(item, props):
                    job.check_cancel()
                    job.current = {"kind": kind, "object": v.name_of(item)}
                    in_a, in_b = staging.used(kind, prop, mode_a), staging.used(kind, prop, mode_b)
                    if not in_a and not in_b:
                        continue
                    try:
                        va, _, from_a = staging.effective(item, prop, a, parents) if in_a else \
                            (staging.NOT_USED, None, None)
                        vb, _, from_b = staging.effective(item, prop, b, parents) if in_b else \
                            (staging.NOT_USED, None, None)
                    except HelperError:
                        continue
                    if staging.governs(kind, prop):
                        mode_a[prop], mode_b[prop] = va, vb
                    compared += 1
                    if staging.same(va, vb):
                        continue
                    if ignore_water and kind in staging.WATER_KINDS:
                        water_ignored += 1
                        continue
                    diffs.append({"kind": kind, "object": v.name_of(item), "property": prop,
                                  v.name_of(a): va, v.name_of(b): vb,
                                  "set_in": [n for n in (from_a, from_b) if n in (v.name_of(a), v.name_of(b))]})
        job.current = {"reading": "phase settings"}
        settings = settings_differences(a, b)
        out = {"phase_a": v.name_of(a), "phase_b": v.name_of(b), "compared": compared,
               "difference_count": len(diffs), "differences": diffs[:300], "settings": settings}
        if len(diffs) > 300:
            out["differences_truncated"] = True
        if water_ignored:
            out["water_differences_ignored"] = water_ignored
            out["water_note"] = ("%s takes its pore pressures from the previous phase, so its water conditions "
                                 "and flow boundaries are not used; those differences are only counted." % v.name_of(b))
        return out

    return s.start_job("compare_phases", {"phase_a": a_name, "phase_b": b_name}, runner, exclusive=False)


def register(s):
    for name, func in (("set_values", set_values), ("set_active", set_active), ("create", create),
                       ("create_phase", create_phase), ("delete_phase", delete_phase), ("set_mode", set_mode),
                       ("run_command", run_command), ("copy_staging", copy_staging)):
        s.register(name, func, WRITE)
    s.register("compare_phases", compare_phases, READ)
