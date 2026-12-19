"""Changing the model in PLAXIS Input: values, activation, new objects, phases, mode, staging copies."""

import threading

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
    """Switch Input's mode. Notes (for the call's answer) when PLAXIS dropped the mesh on the way, and checks the
    features renamed through the tools once Input is out of structures mode."""

    before = _mesh_status(g)
    result = _switch(g, mode)
    after = _mesh_status(g)
    if before and after and before[0] and not after[0]:
        _notes()["mesh_note"] = (
            "PLAXIS dropped the mesh when Input switched to %s mode (it had %s elements): geometry changed since it "
            "was made, or PLAXIS cut it again. Regenerate it with the same settings (project_info -> last_mesh) "
            "before calculating; PLAXIS marks the phases for calculation again." % (mode.replace("_", " "), before[1]))
    return result


_THREAD = threading.local()  # notes for the answer of the current call or job, per thread (a job has its own)


def _notes():
    if not hasattr(_THREAD, "notes"):
        _THREAD.notes = {}
    return _THREAD.notes


def take_notes():
    """The notes gathered for this thread's call (session.handle and jobs add them to the answer), cleared."""

    out = dict(_notes())
    _notes().clear()
    return out


def _mesh_status(g):
    try:
        status = v.get(v.get(g, "Model"), "MeshStatus")
        return v.plain(v.get(status, "Status")), v.plain(v.get(status, "NumberOfElements"))
    except Exception:
        return None


def _switch(g, mode):
    command = MODES[mode]
    try:
        result = getattr(g, command)()
    except Exception as exc:
        fallback = _MODE_FALLBACK.get(command)
        if fallback:
            try:
                result = getattr(g, fallback)()
            except Exception:
                raise from_plaxis(exc, "PLAXIS Input could not switch to %s mode." % mode.replace("_", " "))
        else:
            raise from_plaxis(exc, "PLAXIS Input could not switch to %s mode." % mode.replace("_", " "))
    v.refresh(g)  # names looked up before the switch (pieces, renamed features) are looked up again
    _SEEN_NAMES.clear()
    _PIECE_INDEX.clear()
    _OWN_VALUES.clear()
    return result


# Renames of features made through the tools in the open project (one PLAXIS Input per helper; jobs run on
# their own connection, so these are not tied to one): cleared when a project is opened, created, recovered or
# closed. Lost if the helper restarts, so nothing that decides which object is written depends on them.
_RENAMED = set()  # names features have now after a rename through the tools
_FREED = {}  # a name a feature had before a rename -> that feature's name now

REUSED_NOTE = ("%s was another feature's name earlier in this session. When names pass from one feature to another "
               "(e.g. two names swapped), PLAXIS's staged construction can keep applying a name to the feature that "
               "had it before, or follow a chain of renames one step per switch between structures and staged "
               "construction (seen live). Check which pieces it reaches there (read_values with phases, or "
               "set_active and read back), or rename it to a name no feature had before.")

LAG_NOTE = ("%s is a name a feature got by a rename in this session. PLAXIS's staged construction may not know it "
            "yet: it follows a chain of renames (A -> B while B still named another feature) one step per switch, "
            "and some never (names swapped). Switch again (set_mode structures, then staged_construction), or "
            "rename the feature, in structures mode, to a name no feature had before.")

_NOT_FEATURES = ("Phase", "Mat", "Material", "StagedFeature", "DesignApproach", "Label", "Function")


def is_feature(item):
    """Whether a renamed object is a feature (whose staged construction name can lag): not a phase, material,
    piece, design approach, load label or function."""

    kind = str(v.plain(v.get(item, "TypeName")) or "")
    return bool(kind) and not any(word in kind for word in _NOT_FEATURES)


def staged_feature(item):
    """A feature as staged construction shows it (renaming it there does not last: PLAXIS rebuilds those names
    from structures mode)."""

    return str(v.plain(v.get(item, "TypeName")) or "") == "SourceFeature"


RENAME_MODE = ("PLAXIS keeps a feature's name only when it is renamed in structures mode (staged construction "
               "rebuilds its names from there): set_mode(\"structures\"), then rename.")


def forget_renames():
    _RENAMED.clear()
    _FREED.clear()


def note_rename(g, new_name, old_name=None):
    """A feature renamed through the tools (in structures mode). Returns a warning when the new name was another
    feature's before (not when a feature takes back its own former name)."""

    if not isinstance(new_name, str) or not new_name:
        return None
    _SEEN_NAMES.clear()
    warning = None
    if new_name in _FREED and _FREED[new_name] != old_name:
        warning = REUSED_NOTE % new_name
    elif new_name in _FREED:
        del _FREED[new_name]  # its own former name back
    if old_name and old_name != new_name:
        for freed, holder in list(_FREED.items()):
            if holder == old_name:
                _FREED[freed] = new_name
        _FREED[old_name] = new_name
        _RENAMED.discard(old_name)
    _RENAMED.add(new_name)
    return warning


def lag_hint(g, message):
    """A hint for "The model has no 'X'" when X is a name a feature got by a rename through the tools."""

    for name in _RENAMED:
        if "'%s'" % name in message:
            return LAG_NOTE % name
    return None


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
    slots, failed, renamed, judge, after, switched = [None] * len(changes), 0, {}, [], [], []

    def phased(change):
        return isinstance(change, dict) and change.get("phase", default_phase) is not None

    # changes without a phase first (geometry and materials, in the mode Input is in), then those with one, after
    # switching to staged construction where values per phase exist; results keep the order given
    order = [i for i, c in enumerate(changes) if not phased(c)] + [i for i, c in enumerate(changes) if phased(c)]
    for index in order:
        change = changes[index] if isinstance(changes[index], dict) else {}
        row = {k: change.get(k) for k in ("path", "property", "phase") if change.get(k) is not None}
        try:
            if phased(change) and not switched:
                go_to(g, "staged_construction")
                switched.append(True)
            prop = change.get("property")
            if not prop or "value" not in change:
                raise HelperError("INVALID_ARGUMENT", "Each change needs path, property and value.")
            parts = prop.split(".")
            path = _renamed_path(change.get("path"), renamed)
            if path != change.get("path"):
                row["path_used"] = path
            try:
                owner = v.resolve(g, path) if path else g
            except HelperError as exc:
                # phases and staged pieces (FBC94_1) exist only in the mesh, flow and staged construction modes
                if exc.code != "NOT_FOUND" or switched:
                    raise
                go_to(g, "staged_construction")
                switched.append(True)
                row["mode_switched"] = "staged_construction"  # reported also when the name is not there either
                owner = v.resolve(g, path)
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
                own_pieces, piece_before = [], {}
                try:
                    row["before"] = staging.cell(owner, name, phase)[0]
                    if not isinstance(row["before"], list):
                        row["before"] = staging.effective(owner, name, phase)[0]  # the value that applied
                    if isinstance(row["before"], list) and len(parts) == 1:
                        # a parent: PLAXIS lists its pieces' values; keep each piece's own, by name
                        own_pieces = staged_pieces(g, owner)
                        unsure = ambiguous_pieces(owner)
                        if unsure:  # which piece is whose is unknown: the feature's own list is read instead
                            own_pieces = []
                            row["ambiguous_pieces"] = unsure
                            row["ambiguous_note"] = AMBIGUOUS_NOTE
                        for piece in own_pieces:
                            try:
                                piece_before[v.name_of(piece)] = staging.effective(piece, name, phase)[0]
                            except Exception:
                                pass
                    row["method"] = staging.write(g, owner, name, phase, value)
                except HelperError as exc:
                    pieces = staged_pieces(g, owner) if len(parts) == 1 else []
                    if pieces and ambiguous_pieces(owner):
                        row["ambiguous_pieces"] = ambiguous_pieces(owner)
                        row.pop("before", None)
                        raise HelperError("AMBIGUOUS", "%s was not written: %s" % (prop, AMBIGUOUS_NOTE))
                    if not pieces and "subscriptable" in exc.message:
                        phase_name = None  # not staged (a phase's own setting, a material ...): set it plainly
                        row.pop("phase", None)
                        row["phase_ignored"] = ("%s has no value per phase: it was set once, without a phase."
                                                % prop)
                    elif not pieces:
                        raise
                if pieces:
                    # a parent object (IntXpos) is cut into pieces (IntXpos_1 ...) that hold the staged values
                    row.pop("before", None)  # the parent's raw list: each piece's own value is in pieces
                    row["pieces"] = [_write_piece(g, piece, name, phase, value) for piece in pieces]
                    bad = [p for p in row["pieces"] if "error" in p]
                    row["value"] = row["pieces"][0].get("value") if not bad else None
                    if bad:
                        raise HelperError("PLAXIS_ERROR", "%d of %d pieces of %s refused %s (see pieces)."
                                          % (len(bad), len(pieces), old_name, name))
                    if len(parts) == 1:
                        judge.append((row, pieces, name, phase))  # each piece has its own Active/Behaviour
                    if all("before" in p and staging.same(p["before"], p.get("value")) for p in row["pieces"]):
                        row["unchanged"] = True
                    slots[index] = row
                    continue
                if phase_name is not None:
                    shown, raw = staging.cell(owner, name, phase)
            if phase_name is None and name == "ShouldCalculate" and value is True and \
                    v.get(owner, "PreviousPhase", "none") != "none":
                row["before"] = v.shown(owner, name)
                problem = set_should_calculate(g, owner)  # retried when the flag does not stick
                if problem:
                    raise HelperError("PLAXIS_ERROR", "%s could not be marked for calculation: %s"
                                      % (v.name_of(owner), problem))
                row["method"] = "set (retried until it reads back true)"
                raw = getattr(owner, name, None)
                shown = v.shown(owner, name)
            elif phase_name is None:
                if name == "Name" and staged_feature(owner):
                    raise HelperError("WRONG_MODE", "%s was not renamed. %s" % (v.name_of(owner), RENAME_MODE))
                row["before"] = v.shown(owner, name)  # enumerations as PLAXIS's text, like the readback
                row["method"] = _set_plain(owner, name, value)
                raw = getattr(owner, name, None)
                shown = v.shown(owner, name)
            if isinstance(shown, list) and phase_name is not None and len(parts) == 1 and own_pieces:
                # a parent PLAXIS wrote as a whole (activate ...): each piece's value read by name
                row.pop("before", None)
                row["pieces"] = []
                for piece in own_pieces:
                    entry = {"object": v.name_of(piece)}
                    if v.name_of(piece) in piece_before:
                        entry["before"] = piece_before[v.name_of(piece)]
                    try:
                        entry["value"] = staging.cell(piece, name, phase)[0]
                    except Exception:
                        entry["value"] = None
                    row["pieces"].append(entry)
                read = [entry["value"] for entry in row["pieces"]]
                shown = read[0] if all(_matches(v.plain(value), x, None) for x in read) else read
                raw = None
            if isinstance(shown, list) and phase_name is not None and "ambiguous_pieces" in row:
                shown = shown[0] if shown and all(_matches(v.plain(value), x, None) for x in shown) else shown
                raw = None
                if isinstance(row.get("before"), list) and row["before"] and \
                        all(staging.same(x, row["before"][0]) for x in row["before"]):
                    row["before"] = row["before"][0]
            row["value"] = shown
            if not _matches(v.plain(value), shown, raw):
                row["warning"] = "PLAXIS accepted the change but reads back %r." % (shown,)
            new_name = v.name_of(owner)
            if old_name and new_name and new_name != old_name:
                renamed[old_name] = new_name
                warning = note_rename(g, new_name, old_name) if is_feature(owner) else None
                if warning:
                    row["warning"] = warning
                row["renamed_to"] = new_name
                row["note"] = ("PLAXIS renamed %s to %s%s; later "
                               "changes in this list that name %s were sent to %s."
                               % (old_name, new_name,
                                  " (a material's name follows its Identification)" if name == "Identification" else
                                  "" if name == "Name" else " with %s" % name, old_name, new_name))
                if name == "Name" and phase_name is None and is_feature(owner):
                    row["pieces_note"] = ("Its staged pieces usually keep their old names (PLAXIS renames them when it "
                                          "cuts the geometry again); either way they are found by the new name.")
            if "pieces" in row:
                same_value = "warning" not in row and all(
                    "before" in p and staging.same(p["before"], p.get("value")) for p in row["pieces"])
            else:
                same_value = "warning" not in row and row.get("before") is not None and \
                    staging.same(row["before"], row.get("value"))
            water = phase_name is not None and staging.kind_of(owner) == "water_conditions"
            if water and name == "Conditions" and not same_value:
                after.append((row, "Active_after", owner, "Active", phase))  # read once every change is made
                row["note"] = ("Setting Conditions changes the water conditions' own Active (Active_after, read back "
                               "after every change in this call: Dry switches it off). That is not the soil cluster's Active: read "
                               "<Soil>.Active for that.")
            elif water and name == "Active" and not same_value:
                after.append((row, "Conditions_after", owner, "Conditions", phase))
                row["note"] = ("Setting the water conditions' own Active changes their Conditions "
                               "(Conditions_after, read back after every change in this call: false makes them Dry). To switch the soil cluster "
                               "off use <Soil>.Active (set_active); to set the water use Conditions.")
            if phase_name is not None and len(parts) == 1:
                judge.append((row, owner, name, phase))  # judged once every change is made (Active may follow)
            if same_value:
                row["unchanged"] = True  # written with the value it already had: nothing to recalculate
        except Exception as exc:  # one change failing never stops the others (nor hides what was applied)
            message = exc.message if isinstance(exc, HelperError) else from_plaxis(
                exc, "The change could not be made or read back.").message
            row["error"] = message
            if "read-only" in message and change.get("property", "").startswith("Deform.") and \
                    "UseDefaultIterationParams" not in change.get("property", ""):
                row["hint"] = ("PLAXIS keeps the iteration settings read-only while the phase uses its defaults: "
                               "set Deform.UseDefaultIterationParams to false first (an earlier change in the "
                               "same list).")
            elif lag_hint(g, message):
                row["hint"] = lag_hint(g, message)
            elif message.startswith("The model has no ") and _mode_only_name(message):
                from .ops_inspect import MODE_HINT
                row["hint"] = MODE_HINT
            elif "read-only" in message and change.get("property", "").lower() == "rinter":
                row["hint"] = "Rinter is read-only until InterfaceStrengthDetermination is \"Manual\": set that first."
            elif "read-only" in message and change.get("property") == "K0Secondary":
                row["hint"] = "K0Secondary is read-only while K0PrimaryIsK0Secondary is true: set that false first."
            elif not phased(change) and "invalid parameters" in message.lower() and owner_is_staged(g, change):
                row["hint"] = ("%s has a value per phase: give the phase (phase=... on the change or the call)."
                               % change.get("property"))
            elif "read-only" in message and switched and not phased(change):
                row["hint"] = ("Input was switched to staged construction for another change in this call, where "
                               "geometry is read-only: send geometry changes in a separate call.")
            failed += 1
        slots[index] = row
    results = slots
    for row, key, owner, prop, phase in after:
        try:
            row[key] = staging.cell(owner, prop, phase)[0]
        except Exception:
            row[key] = None
    for row, owner, name, phase in judge:
        owners = owner if isinstance(owner, list) else [owner]
        notes = []
        for one in owners:
            try:
                notes.append(_unused_note(one, name, phase))
            except Exception:
                notes.append(None)
        if all(notes):
            row["note"] = notes[0] if len(owners) == 1 else "On every piece: %s" % "; ".join(
                "%s: %s" % (v.name_of(o), n) for o, n in zip(owners, notes))
            row["not_used"] = True  # acts on nothing in this phase: no recalculation for it
        elif any(notes):
            row["note"] = "Not used on some pieces: %s" % "; ".join(
                "%s: %s" % (v.name_of(o), n) for o, n in zip(owners, notes) if n)
    unchanged = sum(1 for row in results if row.get("unchanged"))
    out = {"changed": len(results) - failed - unchanged, "failed": failed, "results": results}
    if unchanged:
        out["unchanged"] = unchanged
        out["unchanged_note"] = "Written with the value it already had (unchanged): no recalculation needed for it."
    stale = _calculated_phases(g, [r.get("phase") for r in results
                                   if "error" not in r and r.get("phase") and not r.get("unchanged")
                                   and not r.get("not_used")])
    if stale:
        out["recalculate_note"] = _RECALC_NOTE % ", ".join(stale)
    if renamed:
        out["renamed"] = renamed
    clashes = name_clashes(g, [c.get("path") for c in changes if isinstance(c, dict)])
    if clashes:
        out["name_clash"] = clashes
    return out


def owner_is_staged(g, change):
    """Whether a change's property has a value per phase on its object (a staged property)."""

    try:
        owner = v.resolve(g, change.get("path")) if change.get("path") else g
        prop = getattr(owner, (change.get("property") or "").split(".")[-1])
        return hasattr(prop, "__getitem__") and staging.kind_of(owner) is not None
    except Exception:
        return False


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
    """The staged pieces of a parent feature, in PLAXIS's order: PLAXIS 3D cuts a plate, interface or flow
    boundary into pieces (IntXpos_1, IntXpos_2 ..., FBC107_FBChalf_1 for one two features share) that hold the
    staged values; [] for an object that is not a parent (a piece itself, or uncut).

    Found by PLAXIS's own links, not names (pieces keep their names when a feature is renamed, and Pl_North_1
    reads like a piece of Pl): a parent's Parent lists the cut geometry it lies on, each piece's Parent is one
    of those, and a piece has the same properties as its parent (a plate and a flow boundary on one surface
    share the cut geometry)."""

    name = v.name_of(item)
    if not name or str(v.plain(v.get(item, "TypeName")) or "") == "StagedFeature":
        return []
    cuts = v.get(item, "Parent")
    try:
        cut_names = [v.name_of(c) for c in list(cuts)] if cuts is not None and not isinstance(cuts, str) else []
    except Exception:
        cut_names = []
    cut_names = [c for c in cut_names if c]
    if not cut_names:
        return _pieces_by_name(g, name)
    signature = _signature(item)
    found = {}
    for collection in _PIECE_COLLECTIONS:
        for member, parent in _piece_index(g, collection):
            if parent in cut_names and _signature(member) == signature:
                found.setdefault(cut_names.index(parent), []).append(member)
        if found:
            break
    exists = None
    out = []
    _AMBIGUOUS.pop(name, None)
    for index in sorted(found):
        candidates = found[index]
        if len(candidates) > 1:  # e.g. the positive and negative interface on one surface: nothing links each to its own
            exists = exists or feature_names(g)
            candidates = _own_candidates(g, item, name, cut_names[index], candidates, signature, exists)
            if len(candidates) > 1:
                _AMBIGUOUS.setdefault(name, []).extend(v.name_of(c) for c in candidates)
        out.extend(candidates)
    return out


_AMBIGUOUS = {}  # parent name -> the pieces staged_pieces could not tell apart (its last call for that parent)

AMBIGUOUS_NOTE = ("PLAXIS does not link these pieces to their own feature, and their names (kept from before a "
                  "rename) do not say which is which: their values are the same in every phase, so what is read "
                  "is this feature's, but a value is not written to them one by one. Activation goes through "
                  "PLAXIS (set_active). To write other values, rename the features back to the names the pieces "
                  "carry, or regenerate the mesh pieces.")


def ambiguous_pieces(item):
    """The pieces of a parent that staged_pieces could not tell from another feature's on the same cut."""

    return list(_AMBIGUOUS.get(v.name_of(item), []))


def _own_candidates(g, item, name, cut, candidates, signature, exists):
    """Of several pieces of the same kind on one cut (a positive and a negative interface: PLAXIS links neither
    to its own feature), this feature's. Names decide when each piece's name is a piece name of a feature that lies
    on this cut (pieces keep their names after a rename, so a name alone proves nothing); else the values: the
    feature's staged values in every phase are its pieces' values, so a piece whose values differ is another's.
    Pieces left that cannot be told apart have the same values everywhere."""

    def claimers(candidate):
        base = (v.name_of(candidate) or "").rsplit("_", 1)[0]
        out = set()
        for split in _owner_splits(base, exists):
            for owner in split:
                if owner == name:
                    out.add(owner)
                    continue
                try:
                    other = v.resolve(g, owner)
                except Exception:
                    continue
                if str(v.plain(v.get(other, "TypeName")) or "") == "StagedFeature":
                    continue
                parents = v.get(other, "Parent")
                try:
                    on_cut = cut in [v.name_of(c) for c in list(parents)]
                except Exception:
                    on_cut = False
                if on_cut and _signature(other) == signature:
                    out.add(owner)
        return out

    claims = [claimers(c) for c in candidates]
    mine = [c for c, who in zip(candidates, claims) if who == {name}]
    if all(claims) and len(mine) == 1 and \
            not any(name in who for c, who in zip(candidates, claims) if c is not mine[0]) and \
            (not _FREED or mine[0] in _same_values(g, item, candidates, ("Active", "Material"))):
        # every piece is named for a feature on this cut, and (after renames in this session) the values agree:
        # names swapped between the features would not
        return mine
    return _same_values(g, item, candidates)


def _same_values(g, item, candidates, only=None):
    """The candidates whose staged values equal one of the feature's own pieces' values in every phase (in the
    properties only, if given)."""

    keep = list(candidates)
    try:
        phases = list(g.Phases)
    except Exception:
        return keep
    props = [m for m in sorted(_signature(item) or ()) if (only is None or m in only) and
             v.is_staged(getattr(keep[0], m, None))]
    for prop in props:
        for phase in phases:
            key = (v.name_of(item), prop, v.name_of(phase))
            if key not in _OWN_VALUES:  # the feature's own list: read once per request (it has a piece per cut)
                try:
                    _OWN_VALUES[key] = staging.cell(item, prop, phase)[0]
                except Exception:
                    _OWN_VALUES[key] = None
            own = _OWN_VALUES[key]
            if own is None:
                continue
            if not isinstance(own, list) or not own or any(x is None for x in own):
                continue
            left = []
            for candidate in keep:
                try:
                    value = staging.cell(candidate, prop, phase)[0]
                except Exception:
                    left.append(candidate)
                    continue
                if any(staging.same(value, x) for x in own):
                    left.append(candidate)
            keep = left or keep
            if len(keep) == 1:
                return keep
    return keep


_PIECE_INDEX = {}  # (connection, collection) -> [(piece, its cut geometry's name)], for one request


_OWN_VALUES = {}  # (feature, property, phase) -> its pieces' values, for one request


def clear_piece_index():
    _PIECE_INDEX.clear()
    _OWN_VALUES.clear()
    _SEEN_NAMES.clear()
    _AMBIGUOUS.clear()


def features_on(g, item):
    """The staged features lying on a geometric object (a cut surface, or a geometry's cuts Surface_9 ->
    Surface_9_1 ...) that have an Active value."""

    name = v.name_of(item)
    if not name:
        return []
    out = []
    for collection in _PIECE_COLLECTIONS:
        for member, parent in _piece_index(g, collection):
            if parent and (parent == name or is_piece_of(parent, name, lambda n: False)) and \
                    v.member(member, "Active")[0]:
                out.append(member)
    return out


def name_clashes(g, names):
    """{name: note} for the names that reach a staged piece while a feature of the same name seems to exist too
    (features A and A_1: in staged construction A_1 is A's piece, and feature A_1's piece is A_1_1)."""

    out = {}
    for name in dict.fromkeys(n for n in names or () if isinstance(n, str) and n):
        head = name.split(".", 1)[0]
        try:
            item = v.resolve(g, head)
        except Exception:
            continue
        if str(v.plain(v.get(item, "TypeName")) or "") != "StagedFeature":
            continue
        prefix = head + "_"
        for collection in _PIECE_COLLECTIONS:
            others = [v.name_of(m) for m, _ in _piece_index(g, collection)]
            if head not in others:
                continue
            clash = sorted(n for n in others if n and n.startswith(prefix) and n[len(prefix):].isdigit())
            if clash:
                out[head] = ("%s here is a staged piece (of another feature); a feature named %s seems to exist too, "
                             "whose pieces are %s: name those pieces (or rename a feature) to reach it."
                             % (head, head, ", ".join(clash)))
            elif head in _RENAMED:
                out[head] = ("%s here is a staged piece (of another feature), but a feature was renamed %s in "
                             "structures mode: this call acted on the piece. Rename that feature so its name "
                             "differs from every piece's, or name its pieces." % (head, head))
            break
    return out


def _piece_index(g, collection):
    """Each staged object of a collection with the name of the cut geometry it lies on, read once per request
    (reading every piece's Parent is the slow part of finding a parent's pieces)."""

    try:
        members = list(getattr(g, collection))
    except Exception:
        members = []
    key = (id(g), collection)
    cached = _PIECE_INDEX.get(key)
    if cached is None or cached[0] is not g or [m for m, _ in cached[1]] != members:
        # rebuilt when the connection or the collection changed (pieces cut, added or removed)
        cached = (g, [(member, v.name_of(v.get(member, "Parent"))) for member in members])
        _PIECE_INDEX[key] = cached
    return cached[1]


_NOT_SIGNATURE = frozenset(("Name", "Parent", "TypeName", "Comments", "Metadata", "UserFeatures", "ITER_CACHE_COUNT",
                            "attr_cache", "plx_type"))


def _signature(item):
    try:
        return frozenset(m for m in v.members(item) if m[:1].isupper() and m not in _NOT_SIGNATURE)
    except Exception:
        return None


def _pieces_by_name(g, name):
    """Fallback when PLAXIS gives no cut geometry: pieces by name (<name>_<n>, or a shared piece's joined name)."""

    out = []
    exists = feature_names(g)
    for collection in _PIECE_COLLECTIONS:
        try:
            members = list(getattr(g, collection))
        except Exception:
            continue
        for member in members:
            if is_piece_of(v.name_of(member) or "", name, exists):
                out.append(member)
        if out:
            break
    return out


def is_piece_of(piece, parent, exists=None):
    """Whether a staged piece's name belongs to a parent: <parent>_<n>, or, for a piece two features share,
    the features' names joined (FBC107_FBChalf_1 is a piece of FBC107 and of FBChalf). The parent's name must
    match whole name parts, and what is left must be other features' names: exists(name) says whether a name is
    one (without it, a part starting with a letter is taken as a name). Surface_3_4_1 is not a piece of Surface_3,
    nor Pl_North_1 of Pl unless North is a feature."""

    words, number = piece.rsplit("_", 1) if "_" in piece else (piece, "")
    if not number.isdigit():
        return False
    tokens, wanted = words.split("_"), parent.split("_")
    known = exists or (lambda name: name[:1].isalpha() and "_" not in name)

    def names_only(parts):
        if not parts:
            return True
        return any(known("_".join(parts[:k])) and names_only(parts[k:]) for k in range(1, len(parts) + 1))

    for start in range(len(tokens) - len(wanted) + 1):
        if tokens[start:start + len(wanted)] == wanted and names_only(tokens[:start]) and \
                names_only(tokens[start + len(wanted):]):
            return True
    return False


_SEEN_NAMES = {}  # connection -> {name: whether the model has an object of that name}, for one request


def feature_names(g):
    """exists(name) for is_piece_of: whether the model has an object of that name (cached for the request)."""

    seen = _SEEN_NAMES.setdefault(id(g), {})

    def exists(name):
        if name not in seen:
            try:
                seen[name] = v.name_of(getattr(g, name)) == name
            except Exception:
                seen[name] = False
        return seen[name]
    return exists


def _write_piece(g, piece, name, phase, value):
    row = {"object": v.name_of(piece)}
    try:
        row["before"] = staging.effective(piece, name, phase)[0]  # the value that applied (own or inherited)
    except Exception:
        pass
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
    if kind is None or name == "Active" or (staging.governs(kind, name) and kind != "flow_bc"):
        return None
    try:
        mode = staging.mode_at(kind, owner, phase)
    except HelperError:
        return None
    if staging.governs(kind, name):  # a flow boundary's Behaviour/Distribution: used unless it is inactive
        if mode.get("Active") is not False:
            return None
    elif staging.used(kind, name, mode):
        return None
    if mode.get("Active") is False:
        return ("%s is set but not used: the boundary is inactive at %s. Activate it there (set_active) if this "
                "value should act." % (name, v.name_of(phase)))
    shown = ", ".join("%s %r" % (k, mode[k]) for k in sorted(mode))
    return "%s is not used while %s at %s; %s" % (name, shown, v.name_of(phase), _use_hint(kind, name, mode))


def _use_hint(kind, name, mode):
    """What to set so that an unused value is used."""

    if kind == "flow_bc":
        behaviour = staging._norm(mode.get("Behaviour"))
        if behaviour in ("seepage", "closed"):
            return "a %s boundary uses no values: set Behaviour (Head, Inflow or Outflow) first." % mode["Behaviour"]
        if name in staging._DISCHARGE_NAMES and behaviour == "head":
            return "discharges are used by Behaviour \"Inflow\" or \"Outflow\": set Behaviour first."
        if name in staging._HEAD_NAMES and behaviour and behaviour != "head":
            return "heads are used by Behaviour \"Head\": set Behaviour first."
        if name in ("h_start", "h_end", "q_start", "q_end"):
            return "set Distribution \"Start/end values\" too."
        if name in ("Hinc", "Qinc", "RefPos"):
            return "set Distribution \"Vertical increment\" (or \"Horizontal increment\") too."
        return "set Distribution \"Uniform\" (or \"Vertical increment\") too."
    return "set the value that governs it (%s) too." % ", ".join(sorted(mode)) if mode else "set its Distribution too."


def set_should_calculate(g, phase):
    """Mark a phase for calculation; None when it reads back marked, else PLAXIS's message. After a "save as"
    plxscripting can hold a stale handle to the property ("GUID does not refer to object in registry"), or the
    flag does not stick: fetch the phase again and retry, then set it by name."""

    name = v.name_of(phase)
    attempts = (lambda: g.set(phase.ShouldCalculate, True),
                lambda: (v.refresh(phase), g.set(phase.ShouldCalculate, True)),
                lambda: g.set(getattr(g, name).ShouldCalculate, True),
                lambda: getattr(g, name).setproperties("ShouldCalculate", True))
    error = None
    for attempt in attempts:
        try:
            attempt()
        except Exception as exc:
            error = plaxis_text(exc)
            continue
        try:
            if v.plain(getattr(g, name).ShouldCalculate) is True:
                return None
            error = "ShouldCalculate reads back false after it was set"
        except Exception:
            return None  # set without an error but cannot be read back: take it as done
    return error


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
    go_to(g, "staged_construction")  # activation per phase exists only there (and in flow conditions)
    items = [v.resolve(g, p) for p in args.get("objects") or []]
    phases = [find_phase(g, p) for p in args.get("phases") or []]
    if not items or not phases:
        raise HelperError("INVALID_ARGUMENT", "objects and phases are both required.")
    active = bool(args.get("active", True))
    command = g.activate if active else g.deactivate
    errors = {}

    def targets(item):
        """What holds the Active values an object's switch changes: its pieces, itself, the features on a
        geometric object, or the feature itself when its pieces cannot be told from another's ([item])."""
        pieces = staged_pieces(g, item)
        if pieces:
            return [item] if ambiguous_pieces(item) else pieces
        if v.member(item, "Active")[0]:
            return [item]
        return features_on(g, item)

    def states():
        """{object: [Active per phase]} for everything the switch can change; None when one is unreadable (a
        parent read as a whole lists its pieces' values per phase, None where not set in that phase)."""
        out = {}
        for item in items:
            for one in targets(item):
                try:
                    values = [staging.effective(one, "Active", ph)[0] for ph in phases]
                except Exception:
                    return None
                if any(x is None or (isinstance(x, list) and None in x) for x in values):
                    return None
                out[v.name_of(one)] = values
        return out

    def flat(values):
        return [y for x in values for y in (x if isinstance(x, list) else [x])]

    before = states()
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
    after = states()
    readback = []
    unknown = False  # an object whose switch could not be read: never "unchanged" with one
    for item in items:
        row = {"object": v.name_of(item)}
        pieces = staged_pieces(g, item)
        if pieces and ambiguous_pieces(item):
            row["Active"] = [staging.effective(item, "Active", ph)[0] for ph in phases]
            row["Active_note"] = ("Per phase, the feature's own values, one per piece it has (in the order of the "
                                  "cut geometry it lies on); which of ambiguous_pieces each belongs to is unknown.")
            row["ambiguous_pieces"] = ambiguous_pieces(item)
            row["ambiguous_note"] = AMBIGUOUS_NOTE
        elif pieces:  # a parent cut into pieces: one row per piece, by name
            row["pieces"] = dict((v.name_of(p), [staging.cell(p, "Active", ph)[0] for ph in phases])
                                 for p in pieces)
        elif v.member(item, "Active")[0]:
            row["Active"] = [staging.cell(item, "Active", ph)[0] for ph in phases]
        elif v.name_of(item) in errors:
            row["refused"] = errors[v.name_of(item)]
        else:
            features = features_on(g, item)
            row["features"] = dict((v.name_of(f), [staging.cell(f, "Active", ph)[0] for ph in phases])
                                   for f in features)
            moved = [name for name in row["features"]
                     if before is None or (before or {}).get(name) != (after or {}).get(name)]
            if not features:
                unknown = True
                row["note"] = "A geometric object with no staged feature found on it: nothing could be read back."
            elif moved:
                row["note"] = "A geometric object: PLAXIS switched the features on it (features)."
            else:
                row["note"] = ("A geometric object: none of the features on it changed (features): they were "
                               "already so, or PLAXIS does not switch them through this object - then switch the "
                               "features themselves.")
        readback.append(row)
    out = {"active": active, "phases": [v.name_of(p) for p in phases], "objects": readback}
    unchanged = bool(before) and not unknown and before == after and len(errors) < len(items) and \
        all(x is active for x in flat([y for values in before.values() for y in values]))
    if unchanged:
        out["unchanged"] = True
        out["unchanged_note"] = "Every object was already %s in these phases: nothing to recalculate." % (
            "active" if active else "inactive")
    stale = [] if unchanged else _calculated_phases(g, [v.name_of(p) for p in phases])
    if stale:
        out["recalculate_note"] = _RECALC_NOTE % ", ".join(stale)
    clashes = name_clashes(g, args.get("objects"))
    if clashes:
        out["name_clash"] = clashes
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
    geometry = command in _GEOMETRY_COMMANDS and _about_geometry(s.g, args)
    if command == "rename":
        try:
            renamed = v.resolve(s.g, args["path"]) if args.get("path") else \
                v.resolve_argument(s.g, (args.get("arguments") or [None])[0])
        except Exception:
            renamed = None
        if renamed is not None and staged_feature(renamed):
            raise HelperError("WRONG_MODE", "%s was not renamed. %s" % (v.name_of(renamed), RENAME_MODE))
    try:
        target = v.resolve(s.g, args["path"]) if args.get("path") else s.g
    except HelperError as exc:
        if exc.code == "NOT_FOUND":
            exc.message += " " + (_geometry_hint(args, s.g) if geometry else _piece_hint(args, s.g))
            exc.message = exc.message.rstrip()
        raise
    try:
        func = getattr(target, command)
    except Exception:
        raise HelperError("NOT_FOUND", "%s has no command %r; list_members shows its commands.%s"
                          % (args.get("path") or "The model", command, " " + _geometry_hint(args, s.g) if geometry else ""))
    try:
        arguments = [v.resolve_argument(s.g, a) for a in args.get("arguments") or []]
    except HelperError as exc:
        if exc.code == "NOT_FOUND":
            exc.message += " " + (_geometry_hint(args, s.g) if geometry else _piece_hint(args, s.g))
            exc.message = exc.message.rstrip()
        raise
    try:
        reply = func(*arguments)
    except Exception as exc:
        error = from_plaxis(exc, "%s failed." % command)
        if geometry:
            error.message += " " + _geometry_hint(args, s.g)
        raise error
    out = {"command": command, "path": args.get("path") or "(the model)", "result": v.plain(reply)}
    if command == "rename" and arguments and isinstance(arguments[-1], str) and \
            is_feature(target if args.get("path") else arguments[0]):
        old = args.get("path") or (args.get("arguments") or [None])[0]
        old = old.get("ref") if isinstance(old, dict) else old
        warning = note_rename(s.g, arguments[-1], old if isinstance(old, str) else None)
        if warning:
            out["warning"] = warning
    if command in _GEOMETRY_CHANGES and geometry:
        out["note"] = _GEOMETRY_NOTE
    return out


_GEOMETRY_COMMANDS = frozenset(("move", "movepoint", "delete", "split", "intersect", "mergeequivalents", "rotate",
                                "mirror", "array", "decompose", "combine", "extend", "extrude", "polycurve", "point",
                                "line", "surface", "polygon", "volume", "cylinder", "sphere", "cone"))
_GEOMETRY_CHANGES = frozenset(("move", "movepoint", "delete", "split", "intersect", "rotate", "mirror", "array",
                               "extend", "extrude", "combine", "decompose"))
_GEOMETRY_NOTE = ("Geometry changed. Regenerate the mesh with the same settings (project_info -> last_mesh), then "
                  "re-check the staging in the changed zone in every phase: soil volumes (Active, Material, water "
                  "conditions), structures cut by a moved surface (plates, interfaces, beams: their pieces move "
                  "with it), the heads of flow boundaries on moved surfaces, and phase names that state an old "
                  "level.")


_NOT_GEOMETRY = ("Phase", "Material", "Mat", "Label", "DesignApproach", "Function", "WaterLevel", "Water",
                 "Project", "Options", "Calc", "Params", "Deform", "Settings")


def _about_geometry(g, args):
    """Whether a command names geometry (or names nothing that is clearly not geometry): a delete of a phase,
    material or label is not a geometry change."""

    names = _refs_in(list(args.get("arguments") or [])) + ([args["path"]] if args.get("path") else [])
    if not names:
        return True
    for name in names:
        try:
            kind = v.plain(v.get(v.resolve(g, name), "TypeName")) or ""
        except Exception:
            return True  # unknown here (another mode, a piece): keep the hint
        if not any(word in str(kind) for word in _NOT_GEOMETRY):
            return True
    return False


def _refs_in(value):
    if isinstance(value, dict) and isinstance(value.get("ref"), str):
        return [value["ref"]]
    if isinstance(value, (list, tuple)):
        return [name for item in value for name in _refs_in(item)]
    return []


def _owners_named(base, exists):
    """The features whose names a piece's name joins (FBC107_FBChalf -> [FBC107, FBChalf]), or [base]."""

    return (_owner_splits(base, exists) or [[base]])[0]


def _owner_splits(base, exists):
    """Every way a piece's name base splits into existing names, longest first ("North_Pl_North" ->
    [North_Pl, North] and [North, Pl_North] when all three exist)."""

    tokens = base.split("_")

    def splits(parts):
        if not parts:
            return [[]]
        out = []
        for k in range(len(parts), 0, -1):
            head = "_".join(parts[:k])
            if exists(head):
                out.extend([head] + rest for rest in splits(parts[k:]))
        return out
    return splits(tokens)


def _piece_words(name, g):
    """How a hint names a staged piece's features, or None for a name that is not a piece's (a feature, geometry
    that exists in this mode, or a name not shaped like a piece)."""

    from .ops_inspect import piece_base
    import re
    item = None
    if g is not None:
        try:
            item = v.resolve(g, name)
        except Exception:
            item = None
        if item is not None and str(v.plain(v.get(item, "TypeName")) or "") != "StagedFeature":
            return None  # a feature or geometry of that name: not a piece
    base = piece_base(name)
    if base is None:
        match = re.match(r"^(Soil_\d+)_\d+$", name)  # a soil's piece (Soil_5_1 of Soil_5), when it is no volume here
        base = match.group(1) if match else None
    if base is None:
        return None
    if g is None:
        return "perhaps a piece of %s" % base
    exists = feature_names(g)
    splits = [split for split in _owner_splits(base, exists) if split != [name]]
    if item is not None and splits:  # in staged construction: keep the splits PLAXIS's links confirm
        confirmed = []
        for split in splits:
            try:
                if all(any(v.name_of(p) == name for p in staged_pieces(g, v.resolve(g, owner))) for owner in split):
                    confirmed.append(split)
            except Exception:
                pass
        splits = confirmed or splits
    if not splits and item is None:
        return ("no object of that name here; if it is a staged piece, no feature is named %s (renamed?, or a "
                "typo): list_objects shows the names" % base)
    if not splits:
        return "a staged piece; no feature is named %s now (renamed?): list_objects shows the features" % base
    return "perhaps a piece of " + ", or of ".join(" and ".join(split) for split in splits)


def _geometry_hint(args, g=None):
    """Why a geometry command can fail: the mode, or a staged piece's name, named for the objects passed."""

    text = ("Geometry commands work in structures or soil mode on the geometry names: set_mode(\"structures\") "
            "(if Input is not there already), then list_objects there; list_members on an object shows the commands "
            "it has.")
    pieces = _piece_hint(args, g, "which geometry commands refuse")
    return text + (" " + pieces if pieces else "")


def _piece_hint(args, g=None, refused=""):
    """The names passed that look like staged pieces, with the features they may belong to ("" for none)."""

    pieces, shared, lagging = [], False, []
    for name in _refs_in(list(args.get("arguments") or []) + ([{"ref": args["path"]}] if args.get("path") else [])):
        hint = lag_hint(g, "'%s'" % name) if g is not None else None
        if hint:
            lagging.append(hint)
            continue
        words = _piece_words(name, g)
        if words:
            pieces.append("%s (%s)" % (name, words))
            shared = shared or (words.startswith("perhaps") and " and " in words)
    text = " ".join(lagging)
    if pieces:
        text += (" " if text else "") + (
            "Names that look like the pieces PLAXIS makes in mesh and staged construction modes%s: %s%s."
            % ((", " + refused) if refused else "", ", ".join(pieces),
               " (a piece several features share joins their names)" if shared else ""))
    return text


# -- copy_staging and compare_phases -------------------------------------------------------------------

def _wanted_object(item, names, pieces=None, matched=None):
    """Whether objects (names) asks for this object: by its name, or by a parent's name for one of its staged
    pieces (pieces: {piece name: [parent names asked for]}, from _pieces_asked). matched collects the names that
    found something."""

    if not names:
        return True
    name = v.name_of(item) or ""
    hits = ([name] if name in names else []) + list((pieces or {}).get(name, []))
    if matched is not None:
        matched.update(hits)
    return bool(hits)


def _pieces_asked(g, names, unsure=None):
    """{piece name: [the parent names asked for that it belongs to]} for the parents among names (FBC107 ->
    FBC107_1 and FBC107_FBChalf_1), by PLAXIS's links (staged_pieces). Pieces that cannot be told from another
    feature's on the same cut are left out, into unsure {parent: pieces}."""

    out = {}
    for name in names or ():
        try:
            item = v.resolve(g, name)
        except Exception:
            continue
        pieces = staged_pieces(g, item)
        if ambiguous_pieces(item):
            if unsure is not None:
                unsure[name] = ambiguous_pieces(item)
            continue
        for piece in pieces:
            out.setdefault(v.name_of(piece), []).append(name)
    return out


def _unmatched(names, matched):
    missing = sorted(set(names) - set(matched))
    return {"objects_not_found": missing,
            "objects_note": "Nothing compared for these names: no object or staged piece of that name in the kinds "
                            "compared."} if missing else {}


def _with_water(g, names, chosen, pieces=None, matched=None):
    """Add to names the water conditions of the soil clusters named (or of the pieces of a soil named by its
    parent, pieces as from _pieces_asked), when water conditions are among the kinds chosen; returns {soil: its
    water conditions}."""

    if not names or "water_conditions" not in [kind for kind, _, _ in chosen]:
        return {}
    from .ops_inspect import soil_water
    added = {}
    for _, soil, water in soil_water(g):
        if (v.name_of(soil) in names or v.name_of(soil) in (pieces or {})) and water is not None and \
                v.name_of(water) not in names:
            added[v.name_of(soil)] = v.name_of(water)
            if matched is not None:  # the name asked for found something: its water conditions
                name = v.name_of(soil)
                matched.update([name] if name in names else (pieces or {}).get(name, []))
    names.update(added.values())
    return added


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
    early = take_notes()  # e.g. a mesh dropped while the phases were looked up: told in the job's result
    chosen = staging.selection(args.get("kinds"), args.get("properties"))
    names = set(args.get("objects") or [])
    dry_run = bool(args.get("dry_run"))
    fill_inherited = bool(args.get("fill_inherited"))

    def runner(server, g, job):
        _notes().update(early)
        matched = set()
        if names:
            go_to(g, "staged_construction")  # parents' pieces exist only there
        unsure = {}
        exists = _pieces_asked(g, names, unsure)
        matched.update(unsure)  # found, but reported as ambiguous rather than as not found
        source = find_phase(g, source_name)
        targets = [find_phase(g, n) for n in target_names]
        parents = {}
        report = {"from_phase": v.name_of(source), "to_phases": [v.name_of(t) for t in targets], "dry_run": dry_run,
                  "compared": 0, "changes": [], "failures": [], "left_inherited": 0, "missing": [], "not_used": 0}
        added = _with_water(g, names, chosen, exists, matched)  # a soil cluster named: its water conditions go with it
        if added:
            report["water_conditions_included"] = added
        if not dry_run:
            go_to(g, "staged_construction")
        for kind, collections, props in chosen:
            for item in staging.objects(g, kind, collections):
                if not _wanted_object(item, names, exists, matched):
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
        report.update(_unmatched(args.get("objects") or [], matched))
        if unsure:
            report["ambiguous_pieces"] = unsure
            report["ambiguous_note"] = AMBIGUOUS_NOTE + " Nothing was copied for these names."
        clashes = name_clashes(g, args.get("objects"))
        if clashes:
            report["name_clash"] = clashes
        if len(report["changes"]) > 200:
            report["changes"] = report["changes"][:200]
            report["changes_truncated"] = True
        report["note"] = ("Unset (null) target values that already inherit the right value are left alone "
                          "(left_inherited); fill_inherited=true writes them too. Values the source phase's "
                          "Behaviour/Distribution does not use are not copied (not_used).")
        return report

    echo = {"from_phase": source_name, "to_phases": target_names, "dry_run": dry_run}
    echo.update({k: args[k] for k in ("kinds", "objects", "properties", "fill_inherited") if args.get(k)})
    return s.start_job("copy_staging", echo, runner, exclusive=True)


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
    early = take_notes()  # e.g. a mesh dropped while the phases were looked up: told in the job's result
    chosen = staging.selection(args.get("kinds"), args.get("properties"))
    names = set(args.get("objects") or [])

    def runner(server, g, job):
        _notes().update(early)
        matched = set()
        if names:
            go_to(g, "staged_construction")  # parents' pieces exist only there
        unsure = {}
        exists = _pieces_asked(g, names, unsure)
        matched.update(unsure)  # found, but reported as ambiguous rather than as not found
        a, b = find_phase(g, a_name), find_phase(g, b_name)
        parents = {}
        added = _with_water(g, names, chosen, exists, matched)  # a soil named: its water conditions are compared with it
        diffs, water_ignored, compared = [], 0, 0
        ignore_water = v.get(b, "PorePresCalcType") == staging.PORE_PRESSURES_FROM_PREVIOUS
        for kind, collections, props in chosen:
            for item in staging.objects(g, kind, collections):
                if not _wanted_object(item, names, exists, matched):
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
                    if kind == "flow_bc" and prop != "Active" and mode_a.get("Active") is False and \
                            mode_b.get("Active") is False:
                        continue  # inactive in both phases: its Behaviour/Distribution act on nothing
                    if ignore_water and kind in staging.WATER_KINDS:
                        water_ignored += 1
                        continue
                    diffs.append({"kind": kind, "object": v.name_of(item), "property": prop,
                                  v.name_of(a): va, v.name_of(b): vb,
                                  "set_in": [n for n in (from_a, from_b) if n in (v.name_of(a), v.name_of(b))]})
        job.current = {"reading": "phase settings"}
        settings = settings_differences(a, b)
        out = _unmatched(args.get("objects") or [], matched)
        out.update({"phase_a": v.name_of(a), "phase_b": v.name_of(b), "compared": compared,
               "difference_count": len(diffs), "differences": diffs[:300], "settings": settings})
        if any(staging.NOT_USED in (d.get(v.name_of(a)), d.get(v.name_of(b))) for d in diffs):
            out["not_used_note"] = ("\"(not used)\": the object does not use that value in that phase (its "
                                    "Behaviour/Distribution or Conditions does not use it, or the flow boundary is "
                                    "inactive).")
        if len(diffs) > 300:
            out["differences_truncated"] = True
        if added:
            out["water_conditions_included"] = added
        if water_ignored:
            out["water_differences_ignored"] = water_ignored
            out["water_note"] = ("%s takes its pore pressures from the previous phase, so its water conditions "
                                 "and flow boundaries are not used; those differences are only counted." % v.name_of(b))
        clashes = name_clashes(g, args.get("objects"))
        if clashes:
            out["name_clash"] = clashes
        if unsure:
            out["ambiguous_pieces"] = unsure
            out["ambiguous_note"] = AMBIGUOUS_NOTE + " Nothing was compared for these names."
        return out

    echo = {"phase_a": a_name, "phase_b": b_name}
    echo.update({k: args[k] for k in ("kinds", "objects", "properties") if args.get(k)})
    return s.start_job("compare_phases", echo, runner, exclusive=False)


def register(s):
    for name, func in (("set_values", set_values), ("set_active", set_active), ("create", create),
                       ("create_phase", create_phase), ("delete_phase", delete_phase), ("set_mode", set_mode),
                       ("run_command", run_command), ("copy_staging", copy_staging)):
        s.register(name, func, WRITE)
    s.register("compare_phases", compare_phases, READ)
