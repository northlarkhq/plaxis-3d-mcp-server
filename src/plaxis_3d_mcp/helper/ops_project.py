"""Project operations: information, open, new, save, close, recover."""

import os

from .errors import HelperError, from_plaxis
from .session import WRITE, READ
from . import values as v

_SAVE_FAILED_MARKERS = ("not all project files", "could not be saved")


def project_info(s, args):
    out = {"program": s.program_name}
    if s.program == "input":
        project = v.get(s.g, "Project")
        if project is not None:
            for key, member in (("file", "Filename"), ("title", "Title"), ("company", "Company"),
                                ("description", "Description")):
                value = v.plain(v.get(project, member))
                if value not in (None, ""):
                    out[key] = value
            units = {}
            for key, member in (("length", "UnitLength"), ("force", "UnitForce"), ("time", "UnitTime")):
                value = v.shown(project, member)
                if value is not None:
                    units[key] = value
            if units:
                out["units"] = units
        from .ops_calc import model_state, last_mesh
        out.update(model_state(s.g))
        try:
            mesh = last_mesh(s.g)
        except Exception:
            mesh = None
        if mesh:
            out["last_mesh"] = mesh
        if s.state.get("refused_phases"):
            out["refused_in_last_calculation"] = s.state["refused_phases"]
    try:
        out["phase_count"] = len(list(s.g.Phases))
    except Exception:
        out["phase_count"] = None
        out["phase_note"] = ("PLAXIS 3D Input lists phases only in the mesh, flow conditions and staged "
                             "construction modes; list_phases switches to staged construction to list them.")
    return out


def _forget_renames():
    """Renames tracked for one project (name clashes, staged names lagging) do not apply to the next."""

    from .ops_edit import forget_renames
    forget_renames()


def open_project(s, args):
    path = args.get("path")
    if not path or not os.path.isfile(path):
        raise HelperError("NOT_FOUND", "No project file at %s." % path)

    def runner(server, g, job):
        job.current = {"opening": path}
        _forget_renames()
        previous = None
        if s.program == "input":
            try:
                previous = v.plain(v.get(v.get(g, "Project"), "Filename"))
            except Exception:
                previous = None
        try:
            reply = server.open(path)
            s.refresh_pending = True  # the main connection's proxies belong to the previous project
        except Exception as exc:
            raise from_plaxis(exc, "PLAXIS %s could not open %s." % (s.program.title(), os.path.basename(path)))
        s.state.clear()  # plots and other per-project memory belong to the previous project
        out = {"opened": path, "reply": v.plain(reply)}
        if s.program == "input":
            if previous and os.path.normcase(os.path.abspath(previous)) == os.path.normcase(os.path.abspath(path)):
                out["reopened"] = True
                out["replaced_note"] = ("%s was already open; PLAXIS reopened it from disk without asking to save, "
                                        "so changes made since it was last saved, if any, are lost."
                                        % os.path.basename(path))
            elif previous:
                out["replaced"] = previous
                out["replaced_note"] = ("PLAXIS Input had %s open; PLAXIS closed it without asking to save, so "
                                        "changes made since it was last saved, if any, are lost; what was saved is "
                                        "unaffected." % os.path.basename(previous))
            try:
                actual = v.plain(v.get(v.get(g, "Project"), "Filename"))
            except Exception:
                actual = None
            if actual and os.path.normcase(os.path.abspath(actual)) != os.path.normcase(os.path.abspath(path)):
                out["file_open"] = actual
                if "_converted" in os.path.basename(actual).lower():
                    out["converted_note"] = ("PLAXIS opened a converted copy (%s): the project came from another "
                                             "PLAXIS version, and a converted project usually has no results until "
                                             "it is calculated again. Check list_phases before using results."
                                             % os.path.basename(actual))
        return out

    return s.start_job("open_project", {"path": path}, runner, exclusive=True)


def new_project(s, args):
    if s.program != "input":
        raise HelperError("WRONG_PROGRAM", "New projects are made in PLAXIS Input.")
    _forget_renames()
    try:
        reply = s.server.new()
    except Exception as exc:
        raise from_plaxis(exc, "PLAXIS Input could not start a new project.")
    s.state.clear()
    return {"new_project": True, "reply": v.plain(reply)}


def close_project(s, args):
    try:
        reply = s.server.close()  # plxscripting's server.close() closes the project, not the connection
    except Exception as exc:
        raise from_plaxis(exc, "PLAXIS %s could not close the project." % s.program.title())
    s.state.clear()
    _forget_renames()
    return {"closed": True, "reply": v.plain(reply)}


def recover_project(s, args):
    if s.program != "input":
        raise HelperError("WRONG_PROGRAM", "Recover is a PLAXIS Input command.")
    try:
        reply = s.server.recover()
    except Exception as exc:
        raise from_plaxis(exc, "PLAXIS Input could not recover the project.")
    _forget_renames()
    return {"recovered": True, "reply": v.plain(reply)}


def save_project(s, args):
    if s.program != "input":
        raise HelperError("WRONG_PROGRAM", "Projects are saved from PLAXIS Input.")
    path = args.get("path")
    current = v.plain(v.get(v.get(s.g, "Project"), "Filename"))
    target = path or current
    if not target:
        raise HelperError("INVALID_ARGUMENT", "This project has never been saved: give a path.")
    if current and (not os.path.isfile(current) or not os.path.isdir(os.path.splitext(current)[0] + ".p3dat")):
        # PLAXIS copies the project's data folder when saving; with it gone it stops on a blocking dialog
        # ("Not all project files could be saved") and the project may be left half written
        raise HelperError("PROJECT_FILES_MISSING", "The project open in PLAXIS Input (%s) no longer has its files on "
                                                   "disk (the .p3d or its .p3dat folder was deleted), so PLAXIS "
                                                   "cannot save it, nor a copy of it. Open an existing project "
                                                   "(open_project) instead." % current)

    def runner(server, g, job):
        job.current = {"saving": target}
        before = os.path.getmtime(target) if os.path.isfile(target) else None
        try:
            reply = g.save(path) if path else g.save()
            if path:
                s.refresh_pending = True  # saved under a new name on this job's connection
        except Exception as exc:
            raise from_plaxis(exc, "PLAXIS Input could not save the project.")
        text = str(v.plain(reply)).lower()
        if any(marker in text for marker in _SAVE_FAILED_MARKERS):
            raise HelperError("SAVE_INCOMPLETE", "PLAXIS did not save every project file (%s). PLAXIS Output may "
                                                 "hold the result files open: close the project in Output and "
                                                 "save again." % v.plain(reply))
        if not os.path.isfile(target):
            raise HelperError("SAVE_INCOMPLETE", "PLAXIS reported a save, but %s does not exist." % target)
        out = {"saved": target, "size_bytes": os.path.getsize(target)}
        if before is not None and os.path.getmtime(target) <= before:
            out["note"] = "The file's time stamp did not change: nothing had changed, or check the file."
        return out

    return s.start_job("save_project", {"path": target}, runner, exclusive=True)


def register(s):
    s.register("project_info", project_info, READ)
    s.register("open_project", open_project, WRITE)
    s.register("new_project", new_project, WRITE)
    s.register("close_project", close_project, WRITE)
    s.register("recover_project", recover_project, WRITE)
    s.register("save_project", save_project, WRITE)
