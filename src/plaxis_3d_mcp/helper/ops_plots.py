"""Plots in PLAXIS 3D Output: list, create, export as PNG.

Seen live (PLAXIS 3D 2025.1):
- Exporting a plot of a large model takes about 30 s (1600 x 1000), so an export runs as a job.
- zoom takes an object (zoom on it), two 3D corner points (a box), one 3D point, or nothing (zoom to fit);
  2D coordinates are refused ("Expected 3 values per coordinate").
- view sets the camera: "top", "bottom", "front", "back", "left", "right", "default", or a viewpoint [x, y, z].
- A plot's kind of results (model vs structure) is fixed when it is created (as in PLAXIS 2D); scripting cannot close
  a plot.
Inherited from PLAXIS 2D practice: a new phase, result type or scale is drawn after the command returns, and that
redraw can reset a zoom sent straight after; a structure diagram is scaled to the structures by default.
"""

import os
import re
import tempfile

from .errors import HelperError, from_plaxis, plaxis_text
from .session import READ, WRITE
from . import values as v
from .ops_results import (coordinates, fetch, group_of_type, objects_matching, require_output, result_type,
                          target_of, catalog)

STRUCTURE_GROUPS = ("Plate", "Beam", "EmbeddedBeam", "NodeToNodeAnchor", "FixedEndAnchor", "Cable", "Geogrid")
DRAW = {"legend": "DrawLegend", "title": "DrawTitle", "rulers": "DrawRulers", "axes": "DrawAxes",
        "frame": "DrawFrame", "logo": "DrawLogo"}
VIEWS = ("top", "bottom", "front", "back", "left", "right", "default")
# Phase and Step are not put back: switching a large model's plot to another phase reloads its results (tens
# of seconds). The reply says which phase the plot now shows.
SAVED = ("PlotType", "LogScaleFactor", "ScaleFactor") + tuple(DRAW.values())


def summary(plot):
    try:
        text = str(plot.echo()).replace("\r", "")
    except Exception:
        text = ""
    out = {"plot": v.name_of(plot)}
    for key, member in (("result_type", "ResultType"), ("plot_type", "PlotType"), ("phase", "Phase"),
                        ("step", "Step"), ("scale_factor", "ScaleFactor")):
        match = re.search(r"^\s*%s:\s*(.*)$" % member, text, re.M)
        if match:
            value = match.group(1).strip()
            named = re.search(r'named "([^"]+)"', value)
            out[key] = named.group(1) if named else value
    return out


def list_plots(s, args):
    require_output(s)
    plots = [summary(p) for p in s.g.Plots]
    return {"plots": plots, "note": "Scripting cannot close a plot. A plot keeps the kind of results it was "
                                    "created for (model or structure)."}


def _xyz(value, what):
    if not (isinstance(value, (list, tuple)) and len(value) == 3):
        raise HelperError("INVALID_ARGUMENT", "%s is [x, y, z] in PLAXIS 3D, not %r." % (what, value))
    return tuple(float(c) for c in value)


def create_plot(s, args):
    require_output(s)
    g = s.g
    kind = args.get("kind")
    before = set(v.name_of(p) for p in g.Plots)
    base = getattr(g, args.get("base_plot") or "Plot_1", None)
    objects = []
    try:
        if kind == "structure":
            objects = objects_matching(g, args.get("objects") or [])
            if not objects:
                raise HelperError("INVALID_ARGUMENT", "objects is required for a structure plot.")
            g.structureplot(*[o for _, o, _ in objects])
        elif kind == "cross_section":
            start, end = _xyz(args.get("start"), "start"), _xyz(args.get("end"), "end")
            if args.get("through") is not None:  # a plane through three points
                g.crosssectionplot(base, start, end, _xyz(args["through"], "through"))
            else:  # a vertical plane through the line start-end
                g.crosssectionplot(base, start, end)
        elif kind == "structural_forces":
            g.structuralforcesplot(base)
        else:
            raise HelperError("INVALID_ARGUMENT", "kind is structure, cross_section or structural_forces.")
    except HelperError:
        raise
    except Exception as exc:
        raise from_plaxis(exc, "PLAXIS could not create the plot.")
    s._reset_caches()
    created = [p for p in g.Plots if v.name_of(p) not in before]
    memory = s.state.setdefault("plot_objects", {})
    for plot in created:
        if kind == "structure":
            memory[v.name_of(plot)] = [n for n, _, _ in objects]
    return {"kind": kind, "created": [summary(p) for p in created],
            "note": "Scripting cannot close plots, nor add a structure to an existing structure plot."}


def staging_same(a, b):
    try:
        return abs(float(a) - float(b)) <= 1e-9 * max(1.0, abs(float(b)))
    except (TypeError, ValueError):
        return a == b


def _render_now(plot):
    """A tiny export: PLAXIS finishes a pending redraw before exporting, so a zoom sent next is not reset."""

    handle, path = tempfile.mkstemp(suffix=".png")
    os.close(handle)
    try:
        plot.export(path, 160, 100)
    except Exception:
        pass
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


def _extent(g, obj, group, phase):
    xs, ys, zs = [[c for c in col if isinstance(c, float)] for col in coordinates(g, obj, phase, group)]
    return (min(xs), max(xs)), (min(ys), max(ys)), (min(zs), max(zs))


def plot_phase(plot):
    phase = getattr(plot, "Phase", None)
    return getattr(phase, "value", phase)


def _auto_scale(g, plot, objects, rtype):
    phase = plot_phase(plot)
    peak, size = 0.0, 0.0
    for name, obj, group in objects:
        try:
            values = [abs(x) for x in fetch(g, obj, phase, rtype) if isinstance(x, float)]
            spans = _extent(g, obj, group, phase)
        except Exception:
            continue
        if values:
            peak = max(peak, max(values))
        size = max([size] + [hi - lo for lo, hi in spans])
    if peak <= 0 or size <= 0:
        return None
    return float("%.3g" % (0.15 * size / peak))


def normalise_zoom(zoom):
    """None, "full", or {"box"|"object"|"point": ...}; a plain name means the object of that name."""

    if not zoom:
        return None
    if isinstance(zoom, str):
        return "full" if zoom.lower() == "full" else {"object": zoom}
    if isinstance(zoom, dict) and len([k for k in ("box", "object", "point") if zoom.get(k)]) == 1:
        if zoom.get("box"):
            box = zoom["box"]
            if not (isinstance(box, (list, tuple)) and len(box) == 2):
                raise HelperError("INVALID_ARGUMENT", "zoom box is [[x1, y1, z1], [x2, y2, z2]].")
            return {"box": [_xyz(box[0], "a zoom corner"), _xyz(box[1], "a zoom corner")]}
        if zoom.get("point"):
            return {"point": _xyz(zoom["point"], "the zoom point")}
        return zoom
    raise HelperError("INVALID_ARGUMENT", "zoom is \"full\", an object name, or one of {\"box\": [[x1, y1, z1], "
                                          "[x2, y2, z2]]}, {\"object\": \"Plate_1\"}, {\"point\": [x, y, z]}.")


def normalise_view(view):
    if view is None:
        return None
    if isinstance(view, str):
        if view.lower() not in VIEWS:
            raise HelperError("INVALID_ARGUMENT", "view is one of %s, or a viewpoint [x, y, z]." % ", ".join(VIEWS))
        return view.lower()
    return _xyz(view, "view (a viewpoint)")


def _restore_result_type(g, plot, shown_text, structure_groups=()):
    """Fallback: set the plot's result type back by matching the text it showed (e.g. "|u|"), Soil first. The
    text alone is ambiguous: "|u|" exists for soil and for every structure type, and PLAXIS refuses soil results on
    a structure plot, so trying Soil first is safe. Only Soil and the groups this plot is known to take are scanned
    (each result type's text is one request)."""

    order = []
    for group in ["Soil"] + list(structure_groups):
        if group and group not in order:
            order.append(group)
    for group in order:
        try:
            members = v.members(getattr(g.ResultTypes, group))
        except Exception:
            continue
        hits = []
        for member in members:
            if not member[:1].isupper() or member in ("Comments", "Metadata", "Name", "TypeName", "UserFeatures"):
                continue
            try:
                text = str(getattr(getattr(g.ResultTypes, group), member).echo()).split(":", 1)[-1].strip()
            except Exception:
                continue
            if text == shown_text:
                hits.append(getattr(getattr(g.ResultTypes, group), member))
        if len(hits) == 1:
            try:
                plot.ResultType = hits[0]
                return True
            except Exception:
                continue
    return False


def export_plot(s, args):
    """Set up a plot (phase, step, result type, plot type, scale, view, zoom, hidden objects, frame), export it as
    a PNG to the path the server chose, and put the plot back as it was. Runs as a job (a 3D export takes ~30 s)."""

    require_output(s)
    path = args.get("path")
    if not path:
        raise HelperError("INVALID_ARGUMENT", "path is required.")
    plot_name = args.get("plot") or "Plot_1"
    try:
        getattr(s.g, plot_name)
    except Exception:
        raise HelperError("NOT_FOUND", "No plot %r; list_plots shows them." % plot_name)
    zoom = normalise_zoom(args.get("zoom"))
    view = normalise_view(args.get("view"))
    memory = s.state.get("plot_objects", {}).get(plot_name)

    def runner(server, g, job):
        job.current = {"plot": plot_name, "step": "setting up"}
        return _export(g, args, plot_name, path, zoom, view, memory, job)

    return s.start_job("export_plot", {"plot": plot_name, "path": path}, runner, exclusive=True)


def _export(g, args, plot_name, path, zoom, view, memory, job):
    plot = getattr(g, plot_name)
    width, height = int(args.get("width") or 1600), int(args.get("height") or 1000)
    restore = args.get("restore", True)
    saved = {}
    for member in SAVED:
        present, _ = v.member(plot, member)
        if present:
            try:
                saved[member] = getattr(plot, member).value
            except Exception:
                pass
    before = summary(plot)
    saved_plot_type = v.enum_text(getattr(plot, "PlotType", None))  # e.g. "shadings": PLAXIS takes the text back
    try:
        saved_type = plot.ResultType.value  # the result type object itself, where PLAXIS gives it
    except Exception:
        saved_type = None
    if isinstance(saved_type, str):  # PLAXIS answers just the text "ResultType"
        saved_type = None
    applied, notes, hidden, zoomed, viewed = [], [], [], False, False
    out, not_restored = None, []
    group = None
    try:
        if args.get("phase") is not None:
            plot.Phase = target_of(g, args["phase"])
            applied.append("phase")
        if args.get("step") is not None:
            plot.Step = target_of(g, args.get("phase") or v.name_of(plot_phase(plot)), args["step"])
            applied.append("step")
        rtype = None
        if args.get("result_type"):
            rtype = result_type(g, args["result_type"])
            group = group_of_type(args["result_type"])
            try:
                plot.ResultType = rtype
            except Exception as exc:
                text = plaxis_text(exc)
                hint = ""
                if "requires" in text:
                    import re
                    # PLAXIS: "Specified result type with 'Plate' structure, but plot requires 'Soil' instead"
                    wanted = re.search(r"requires '([^']+)'", text)
                    kind = wanted.group(1) if wanted else "other"
                    kind = "soil" if kind.lower() == "soil" else ("structure (%s)" % kind if wanted else kind)
                    hint = (" %s takes only %s results: PLAXIS fixes a plot's kind of results when the plot is "
                            "created, for the life of the Output process. For structure results use a structure "
                            "plot (create_plot kind=\"structure\", then export_plot with plot=<its name>); for soil "
                            "results on a plot that became a structure view, close Output and open the results "
                            "again from Input." % (v.name_of(plot) or "This plot", kind))
                raise HelperError("PLOT_REFUSED", "PLAXIS refused result type %s: %s.%s"
                                  % (args["result_type"], text, hint))
            applied.append("result_type")
        plot_type = args.get("plot_type")
        if not plot_type and group == "Soil" and str(saved.get("PlotType", "")).lower().startswith(("none", "0")):
            plot_type = "shadings"  # a plot showing only the deformed mesh would not show the soil result
            notes.append("Shown as shadings (the plot was set to show the deformed mesh only).")
        if plot_type:
            try:
                plot.PlotType = plot_type
                applied.append("plot_type")
            except Exception as exc:
                raise HelperError("PLOT_REFUSED", "PLAXIS refused plot type %r: %s" % (plot_type, plaxis_text(exc)))
        scale = args.get("scale_factor")
        contours = any(w in str(args.get("plot_type") or "").lower() for w in ("shading", "contour", "iso"))
        if scale is None and rtype is not None and group in STRUCTURE_GROUPS and not contours:
            # a diagram's scale only matters for drawn (deformed or diagram) plots, not for shadings/contours
            job.current = {"plot": plot_name, "step": "scaling the diagram"}
            objects = objects_matching(g, memory) if memory else \
                [(n, o, grp) for n, o, _, grp in catalog(g, kinds=("plate",))]
            scale = _auto_scale(g, plot, [o for o in objects if o[2] == group] or objects, rtype)
            if scale:
                notes.append("Diagram scaled to the structures (scale factor %s)." % scale)
        if scale is not None:
            plot.ScaleFactor = float(scale)
            applied.append("scale_factor")
            if not zoom:
                # PLAXIS redraws after the command returns and that redraw can put its own scale back (an export
                # titled "scaled up 50 times" while ScaleFactor read 76.7): draw now, then set it again if needed
                _render_now(plot)
                if not staging_same(plot.ScaleFactor.value, float(scale)):
                    plot.ScaleFactor = float(scale)
        for key, on in (args.get("frame") or {}).items():
            if key in DRAW:
                setattr(plot, DRAW[key], bool(on))
        for name in args.get("hide") or []:
            plot.hide(v.resolve(g, name))
            hidden.append(name)
        for name in args.get("show") or []:
            plot.show(v.resolve(g, name))
        if view is not None:
            job.current = {"plot": plot_name, "step": "setting the view"}
            try:
                plot.view(view)
            except Exception as exc:
                raise HelperError("PLOT_REFUSED", "PLAXIS refused view %r: %s" % (view, plaxis_text(exc)))
            viewed = True
            applied.append("view")
        if zoom:
            job.current = {"plot": plot_name, "step": "zooming"}
            if rtype is not None or scale is not None or args.get("phase") is not None or viewed:
                _render_now(plot)
            zoomed = True
            applied.append("zoom")
            if zoom == "full":
                plot.zoom()
            elif zoom.get("box"):
                plot.zoom(*zoom["box"])
            elif zoom.get("object"):
                _, obj, obj_group = objects_matching(g, zoom["object"])[0]
                box = None
                try:  # zoom on the object's own extent: plot.zoom(object) barely zooms in PLAXIS 3D
                    spans = _extent(g, obj, obj_group, plot_phase(plot))
                    margin = max(0.1 * max(hi - lo for lo, hi in spans), 0.5)
                    box = [tuple(lo - margin for lo, _ in spans), tuple(hi + margin for _, hi in spans)]
                except Exception:
                    box = None
                if box:
                    plot.zoom(box[0], box[1])
                else:
                    plot.zoom(obj)
            elif zoom.get("point"):
                plot.zoom(zoom["point"])
        folder = os.path.dirname(path)
        if folder and not os.path.isdir(folder):
            os.makedirs(folder)
        job.current = {"plot": plot_name, "step": "exporting (about 30 s for a large model)"}
        shown_scale = v.get(plot, "ScaleFactor")
        try:
            plot.export(path, width, height)
        except Exception as exc:
            raise from_plaxis(exc, "PLAXIS could not export the plot (a step that is not stored, or a phase "
                                   "preview, cannot be exported).")
        out = {"path": path, "size_bytes": os.path.getsize(path) if os.path.isfile(path) else None,
               "width": width, "height": height, "plot": summary(plot), "applied": applied}
        if scale is not None:
            out["scale_factor_at_export"] = shown_scale
            out["scale_note"] = ("The diagram is drawn with scale_factor_at_export. PLAXIS's title text (\"scaled up "
                                 "... times\") is sometimes not refreshed by scripting and can show an earlier "
                                 "scale: quote scale_factor_at_export.")
        if (args.get("phase") is not None or args.get("step") is not None) and \
                summary(plot).get("phase") != before.get("phase"):
            notes.append("The plot now shows %s (it was on %s)." % (summary(plot).get("phase"), before.get("phase")))
        if viewed:
            notes.append("The camera view was changed and is not put back (scripting cannot read it).")
        if notes:
            out["notes"] = notes
        if hidden:
            out["extremes_note"] = ("PLAXIS's max/min box ignores hidden objects; shown_min_max gives the values "
                                    "of the structures shown.")
            if rtype is not None and memory:
                shown = {}
                for name, obj, _ in objects_matching(g, memory):
                    try:
                        values = [x for x in fetch(g, obj, plot_phase(plot), rtype) if isinstance(x, float)]
                        if values:
                            shown[name] = [min(values), max(values)]
                    except Exception:
                        continue
                out["shown_min_max"] = shown
        return out
    finally:
        if restore:
            job.current = {"plot": plot_name, "step": "putting the plot back"}
            for name in hidden:
                try:
                    plot.show(v.resolve(g, name))
                except Exception:
                    pass
            if zoomed:
                try:
                    plot.zoom()
                except Exception:
                    pass
            if args.get("result_type"):
                restored = False
                if saved_type is not None:
                    try:
                        plot.ResultType = saved_type
                        restored = True
                    except Exception:
                        restored = False
                if not restored and before.get("result_type"):
                    own = [group] + [grp for _, _, grp in (objects_matching(g, memory, missing_ok=True)
                                                          if memory else [])]
                    if not _restore_result_type(g, plot, before["result_type"], [x for x in own if x]):
                        not_restored.append("result type (%s)" % before["result_type"])
            for member in SAVED:
                if member in saved and member not in ("LogScaleFactor", "ScaleFactor"):
                    try:
                        setattr(plot, member, saved[member])
                    except Exception:
                        done = False
                        if member == "PlotType":
                            text = saved_plot_type or (re.sub(r"\s*\(\d+\)$", "", saved[member]).lower()
                                                       .replace(" ", "") if isinstance(saved[member], str) else None)
                            try:
                                if text:
                                    plot.PlotType = text
                                    done = True
                            except Exception:
                                pass
                        if not done:
                            not_restored.append(member)
            if zoomed or "ScaleFactor" in saved:
                _render_now(plot)  # let the redraw from zooming back finish: it rescales a structure diagram
            for member in ("LogScaleFactor", "ScaleFactor"):  # last, and read back
                if member in saved:
                    try:
                        setattr(plot, member, saved[member])
                        if member == "ScaleFactor" and not staging_same(plot.ScaleFactor.value, saved[member]):
                            _render_now(plot)
                            setattr(plot, member, saved[member])
                        if member == "ScaleFactor" and not staging_same(plot.ScaleFactor.value, saved[member]):
                            not_restored.append(member)
                    except Exception:
                        not_restored.append(member)
            if out is not None and not_restored:
                out["not_restored"] = not_restored
                out["restore_note"] = "These plot settings could not be put back; the plot keeps the export's."


def register(s):
    s.register("list_plots", list_plots, READ)
    s.register("create_plot", create_plot, WRITE)
    s.register("export_plot", export_plot, WRITE)
