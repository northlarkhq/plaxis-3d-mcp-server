"""Mesh, calculation (phase by phase, with live progress), PLAXIS's own phase logs, opening results.

Where PLAXIS 3D writes while it calculates: its working copy %TEMP%\\Plaxis3DTemp (the project it belongs
to is named in __reference_project__, which PLAXIS rewrites while preparing a run). There it grows
data.convd.rrN (deformation) and data.convf.rrN (groundwater flow) during phase number N and writes
log.dNN / debug.dNN at the end. The files are copied into the project's data folder <name>.p3dat (next to
<name>.p3d) only when the project is saved. Seen live with PLAXIS 3D 2025.1: same file formats as PLAXIS 2D.
"""

import glob
import os
import re
import tempfile
import threading
import time

from .errors import HelperError, from_plaxis, plaxis_text
from .session import READ, WRITE
from . import values as v
from .ops_inspect import find_phase, phases_of
from .ops_edit import go_to

# CalculationResult: 0 none, 1 ok, 2 failed, 4 "failedsoft" (stopped early, e.g. "Not enough load steps", with the
# steps it reached saved; seen live). Anything else but 0 and 1 is a failure too.
STATUS = {0: "not calculated", 1: "calculated", 2: "failed", 4: "failed"}
STATUS_DETAIL = {4: "failed soft: stopped early (e.g. not enough load steps); the steps it reached have results"}


def is_failed(code):
    return code not in (None, 0, 1)
VIEW_TIMEOUT = 300  # seconds for Input's view command (3D models load slowly); PLAXIS can wait forever on a dialog
LOG_TEXT = {0: "OK", -1: "Not calculated", 101: "Soil body seems to collapse", 102: "Not enough load steps",
            103: "Load advancement procedure fails", 112: "Not enough load steps (after the additional steps)",
            254: "Cancelled by the user (Stop)"}
LOG_FIELDS = ("ErrorCode", "ErrorMsg", "StepsCount", "ErrorParams", "CalcType", "CalcMode", "DateTime")
NO_MSTAGE_TYPES = (1, 7)  # DeformCalcType: K0 procedure and safety (these report SumMsf, not SumMstage)
MSTAGE_COMPLETE = 0.999  # PLAXIS can end a finished phase at 0.9998 (seen live)
_MARKER = "__reference_project__"
_PROGRESS_SECONDS = 5.0

_RX = {name: re.compile(pattern) for name, pattern in (
    ("summary", r"STEP (\d+) - SUMMARY"), ("iteration", r"STEP (\d+) - ATTEMPT (\d+) - ITERATION (\d+)"),
    ("mstage", r"Reached sum-MStage\s+([-+0-9.Ee]+)"), ("msf", r"Reached sum-MSF\s+([-+0-9.Ee]+)"),
    ("error", r"Global force error\s+([-+0-9.Ee]+)"), ("type", r"CALCULATION TYPE\s+(.+)"),
    ("flow_error", r"(?:Updated global|Global) GW flow error\s+([-+0-9.Ee]+)"),
    ("steady", r"Steady state GW flow regime reached\s+(\w+)"))}


def _require_input(s):
    if s.program != "input":
        raise HelperError("WRONG_PROGRAM", "Meshing and calculating are done in PLAXIS Input (target=\"input\").")


# -- files ----------------------------------------------------------------------------------------------

def project_file(g):
    try:
        name = v.plain(v.get(g.Project, "Filename"))
    except Exception:
        return None
    return name or None


def data_folder(project):
    """<name>.p3dat next to <name>.p3d: where PLAXIS 3D keeps a saved project's mesh and results."""

    return os.path.splitext(project)[0] + ".p3dat"


def _temp_roots():
    roots, seen = [], set()
    for candidate in (os.environ.get("TEMP"), os.environ.get("TMP"), tempfile.gettempdir(),
                      os.path.join(os.path.expanduser("~"), "AppData", "Local", "Temp")):
        if candidate and os.path.isdir(candidate):
            key = os.path.normcase(os.path.realpath(candidate))
            if key not in seen:
                seen.add(key)
                roots.append(candidate)
    return roots


def _marker_project(folder):
    try:
        with open(os.path.join(folder, _MARKER), "r", encoding="utf-8-sig", errors="replace") as handle:
            for line in handle:
                line = line.strip()
                if line and not line.startswith("[Version"):
                    return line
    except (IOError, OSError):
        return None
    return None


def work_folders(project):
    """PLAXIS's working copies (this project's first), then <project>.p3dat. None is left out because its
    marker could not be read at that moment; only the files' times decide which run they belong to."""

    stem = os.path.normcase(os.path.splitext(project)[0]) if project else None
    mine, others = [], []
    for root in _temp_roots():
        for path in sorted(glob.glob(os.path.join(root, "Plaxis3DTemp*"))):
            if os.path.isdir(path):
                owner = _marker_project(path)
                (mine if stem and owner and os.path.normcase(owner) == stem else others).append(path)
    folders = mine + others
    if project:
        folders.append(data_folder(project))
    return folders


def newest(folders, names, since=None):
    wanted = set(n.lower() for n in names)
    best = None
    for folder in folders:
        try:
            entries = os.listdir(folder)
        except OSError:
            continue
        for entry in entries:
            if entry.lower() not in wanted:
                continue
            path = os.path.join(folder, entry)
            try:
                mtime = os.path.getmtime(path)
            except OSError:
                continue
            if (since is None or mtime >= since) and (best is None or mtime > best[1]):
                best = (path, mtime)
    return best[0] if best else None


def _tail(path, size=65536):
    with open(path, "rb") as handle:
        handle.seek(0, 2)
        length = handle.tell()
        handle.seek(max(0, length - size))
        return handle.read().decode("latin-1", errors="replace")


def _last(name, text, cast=float):
    found = _RX[name].findall(text)
    return cast(found[-1]) if found else None


def live_progress(folders, number, since, max_steps=None):
    """Where PLAXIS is in phase number N, from its own convergence files."""

    info = {}
    flow_file = newest(folders, ["data.convf.rr%d" % number], since)
    if flow_file:
        try:
            text = _tail(flow_file)
            steps = _RX["summary"].findall(text)
            info["groundwater_flow"] = {"step": int(steps[-1]) if steps else 0,
                                        "error": _last("flow_error", text),
                                        "steady_state": (_last("steady", text, str) or "").upper() == "YES" or None,
                                        "finished": "PHASE SUMMARY" in text}
        except (IOError, OSError):
            pass
    deform_file = newest(folders, ["data.convd.rr%d" % number], since)
    if not deform_file:
        info["stage"] = "groundwater flow" if flow_file else "preparing (PLAXIS writes the model data first)"
        return info
    try:
        text = _tail(deform_file)
    except (IOError, OSError) as exc:
        info["stage"] = "deformation (file unreadable: %s)" % exc.__class__.__name__
        return info
    steps = _RX["summary"].findall(text)
    info.update({"stage": "deformation", "step": int(steps[-1]) if steps else 0,
                 "sum_mstage": _last("mstage", text), "sum_msf": _last("msf", text),
                 "global_error": _last("error", text)})
    iteration = _RX["iteration"].findall(text)
    if iteration:
        info["iteration"] = int(iteration[-1][2])
    if isinstance(max_steps, int) and max_steps > 0:
        info["max_steps"] = max_steps
        if max_steps - info["step"] <= 0.05 * max_steps:
            info["warning"] = "Within 5% of MaxSteps: the phase may end with 'Not enough load steps'."
    if "PHASE SUMMARY" in text:
        info["phase_finished"] = True
    return {key: val for key, val in info.items() if val is not None}


def read_log(folders, number, since=None):
    """PLAXIS's own [General] record of log.dNN: ErrorCode, ErrorMsg, StepsCount..."""

    if not isinstance(number, int) or isinstance(number, bool):
        return {"error": "The phase has no readable number."}
    path = newest(folders, ["log.d%02d" % number], since)
    if path is None:
        return {"error": "No log.d%02d from %s: the phase has not been calculated since the project was opened, "
                         "or the project was not saved after calculating."
                         % (number, "this run" if since else "PLAXIS's working copy or the project folder")}
    values, section = {}, None
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                line = line.strip()
                if line.startswith("[") and line.endswith("]"):
                    if section == "General" and values:
                        break
                    section = line[1:-1]
                    continue
                if section == "General" and "=" in line:
                    key, _, value = line.partition("=")
                    if key in LOG_FIELDS:
                        values[key] = value.strip()
    except (IOError, OSError) as exc:
        return {"error": "The log could not be read: %s" % exc, "file": path}
    out = {"file": path}
    for key, value in values.items():
        try:
            out[key] = int(value) if key in ("ErrorCode", "StepsCount") else value
        except ValueError:
            out[key] = value
    if isinstance(out.get("ErrorCode"), int) and not out.get("ErrorMsg"):
        out["ErrorMsg"] = LOG_TEXT.get(out["ErrorCode"])
    return out


# -- phase state ----------------------------------------------------------------------------------------

def reached(phase):
    out = {}
    value = v.get(phase, "Reached")
    if value is not None:
        for key, member in (("sum_mstage", "SumMstage"), ("sum_msf", "SumMsf")):
            number = v.get(value, member)
            if isinstance(number, (int, float)) and not isinstance(number, bool):
                out[key] = number
    mstage = out.get("sum_mstage")
    if (v.get(phase, "CalculationResult") == 1 and v.get(phase, "Number") != 0
            and v.get(phase, "DeformCalcType") not in NO_MSTAGE_TYPES
            and isinstance(mstage, (int, float)) and mstage < MSTAGE_COMPLETE):
        out["incomplete"] = True
        out["warning"] = ("SumMstage %.4f < 1: the phase did not apply all of its staged change, although PLAXIS "
                          "reports it calculated. Check it before using its results." % mstage)
    return out


def _log_text(row):
    """LogInfo's text from PLAXIS's own log message when the code is not one this server names."""

    info, log = row.get("log_info"), row.get("log")
    if isinstance(info, dict) and str(info.get("text", "")).startswith("PLAXIS code") and isinstance(log, dict) \
            and log.get("ErrorMsg"):
        info["text"] = log["ErrorMsg"]


def phase_row(phase):
    code = v.get(phase, "CalculationResult")
    log_info = v.plain(v.get(phase, "LogInfo"))
    row = {"phase": v.name_of(phase), "identification": v.plain(v.get(phase, "Identification")),
           "number": v.get(phase, "Number"), "state": STATUS.get(code, "failed" if is_failed(code) else
                                                                  "code %s" % code),
           "previous_phase": v.name_of(v.get(phase, "PreviousPhase"))}
    if code in STATUS_DETAIL:
        row["state_detail"] = STATUS_DETAIL[code]
    try:
        info_code = int(log_info)
        row["log_info"] = {"code": info_code, "text": LOG_TEXT.get(info_code, "PLAXIS code %d" % info_code)}
    except (TypeError, ValueError):
        if log_info not in (None, ""):
            row["log_info"] = log_info
    return row


def ancestry_order(g, targets):
    """Targets ordered so a phase comes after its previous phase when both are in the run."""

    position = dict((v.name_of(p), i) for i, p in enumerate(phases_of(g)))
    by_name = dict((v.name_of(p), p) for p in targets)
    ordered, seen = [], set()

    def visit(name, depth=0):
        if name in seen or depth > 500:
            return
        parent = v.name_of(v.get(by_name[name], "PreviousPhase"))
        if parent in by_name:
            visit(parent, depth + 1)
        seen.add(name)
        ordered.append(by_name[name])

    for name in sorted(by_name, key=lambda n: position.get(n, 0)):
        visit(name)
    return ordered


def parent_problem(phase, in_run, done, failed):
    parent = v.get(phase, "PreviousPhase")
    name = v.name_of(parent)
    if parent is None or name is None:
        return None
    if name in failed:
        return "its previous phase %s did not calculate in this run" % name
    if name in in_run:
        return None if name in done else "its previous phase %s has not been calculated yet" % name
    if v.get(parent, "Number") == 0 or v.get(parent, "PreviousPhase") is None:
        return None
    code = v.get(parent, "CalculationResult")
    if code != 1:
        return ("its previous phase %s has no valid results (%s); calculate it first or include it"
                % (name, STATUS.get(code, code)))
    if v.get(parent, "ShouldCalculate") is True:
        return "its previous phase %s is marked for calculation (its results are out of date); include it" % name
    return None


# -- operations ---------------------------------------------------------------------------------------

def mesh_state(g):
    model = v.get(g, "Model")
    status = v.get(model, "MeshStatus") if model is not None else None
    if status is None:
        return None
    out = {}
    for key, member in (("status", "Status"), ("elements", "NumberOfElements"), ("nodes", "NumberOfNodes")):
        value = v.plain(v.get(status, member))
        if value is not None:
            out[key] = value
    settings = mesh_settings(g)
    if settings:
        out["settings"] = settings
    return out or None


MESH_SETTINGS = ("Coarseness", "UseEnhancedRefinements", "EMRGlobalScale", "EMRMinElementSize", "UseSweptMeshing")
# PLAXIS 3D's element distributions as Coarseness (relative element size factor); medium 0.05 is PLAXIS's default
# (seen live in 2025.1). Read the current ones with inspect("Model.MeshOptions").
COARSENESS = {"very coarse": 0.1, "coarse": 0.075, "medium": 0.05, "fine": 0.035, "very fine": 0.025}


def mesh_settings(g):
    """The mesh settings PLAXIS keeps (Model.MeshOptions: Coarseness, ElementRelativeSize, enhanced refinements)."""

    options = v.get(v.get(g, "Model"), "MeshOptions") if v.get(g, "Model") is not None else None
    if options is None:
        return None
    out = {}
    for member in MESH_SETTINGS + ("ElementRelativeSize",):
        value = v.plain(v.get(options, member))
        if value is not None:
            out[member] = value
    coarseness = out.get("Coarseness")
    if isinstance(coarseness, (int, float)):
        named = [n for n, c in COARSENESS.items() if abs(c - coarseness) < 1e-9]
        if named:
            out["element_distribution"] = named[0]
    return out or None


# PLAXIS 3D logs its mesh command with named settings: mesh "Coarseness" 0.05 "UseEnhancedRefinements" True ...
# (or "_mesh ..."); a bare "mesh" keeps the project's current settings.
_MESH_LINE = re.compile(r"^_?mesh(?:\s+(.*))?$")
_MESH_WORD = re.compile(r'"([^"]*)"|(\S+)')


def _mesh_settings(text):
    words = [quoted if quoted else plain for quoted, plain in _MESH_WORD.findall(text or "")]
    out = {}
    for key, value in zip(words[0::2], words[1::2]):
        if value.lower() in ("true", "false"):
            out[key] = value.lower() == "true"
        else:
            try:
                out[key] = float(value)
            except ValueError:
                out[key] = value
    return out


def last_mesh(g):
    """The mesh commands in the saved project's command log (<project>.p3dat/*.p3dlog): a record of how the
    project was meshed, next to the current settings in Model.MeshOptions (mesh.settings in project_info), which
    a later change can differ from. {"command", "settings", "element_size_factor",
    "enhanced_refinement", "note"} for the last mesh command that gave settings (plus "last_command" when a later
    one gave none), or None."""

    filename = v.plain(v.get(v.get(g, "Project"), "Filename"))
    if not filename:
        return None
    folder = os.path.splitext(filename)[0] + ".p3dat"
    logs = sorted(glob.glob(os.path.join(folder, "*.p3dlog")), key=os.path.getmtime)
    last, with_settings = None, None
    for path in logs[-1:]:
        try:
            with open(path, encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    match = _MESH_LINE.match(line.strip())
                    if not match:
                        continue
                    last = line.strip()
                    if match.group(1):
                        with_settings = (last, _mesh_settings(match.group(1)))
        except OSError:
            return None
    if last is None:
        return None
    out = {"note": "From the saved project's command log: changes since the last save are not in it. A bare "
                   "\"mesh\" uses the settings the project had then (Model.MeshOptions holds the current ones)."}
    if with_settings:
        out["command"], settings = with_settings
        out["settings"] = settings
        if isinstance(settings.get("Coarseness"), float):
            out["element_size_factor"] = settings["Coarseness"]
        if isinstance(settings.get("UseEnhancedRefinements"), bool):
            out["enhanced_refinement"] = settings["UseEnhancedRefinements"]
        if last != with_settings[0]:
            out["last_command"] = last
    else:
        out["command"] = last
    return out


def generate_mesh(s, args):
    """PLAXIS 3D's mesh command with its named settings: Coarseness (the relative element size factor: 0.1 very
    coarse, 0.075 coarse, 0.05 medium = PLAXIS's default, 0.035 fine, 0.025 very fine), UseEnhancedRefinements,
    EMRGlobalScale, EMRMinElementSize, UseSweptMeshing."""

    _require_input(s)
    settings = dict(args.get("settings") or {})
    if args.get("element_size_factor") is not None:
        settings["Coarseness"] = float(args["element_size_factor"])
    if args.get("enhanced_refinement") is not None:
        settings["UseEnhancedRefinements"] = bool(args["enhanced_refinement"])
    unknown = [k for k in settings if k not in MESH_SETTINGS]
    if unknown:
        raise HelperError("INVALID_ARGUMENT", "Unknown mesh settings %s; use %s." % (unknown, ", ".join(MESH_SETTINGS)))
    call_args = []
    for key in MESH_SETTINGS:
        if key in settings:
            call_args.extend([key, settings[key]])

    def runner(server, g, job):
        job.current = {"meshing": True, "settings": settings}
        try:
            previous = last_mesh(g) if "Coarseness" not in settings else None
        except Exception:
            previous = None
        go_to(g, "mesh")
        started = time.time()
        try:
            reply = g.mesh(*call_args)
        except Exception as exc:
            raise from_plaxis(exc, "PLAXIS could not generate the mesh.")
        out = {"seconds": round(time.time() - started, 1), "reply": v.plain(reply), "settings_given": settings}
        state = mesh_state(g)
        if state:
            out["mesh"] = state
            out["counts_note"] = ("reply is PLAXIS's message from the mesh command; mesh is read from "
                                  "Model.MeshStatus afterwards. PLAXIS 3D can count differently in the two; "
                                  "mesh is the model's stored mesh.")
        if "Coarseness" not in settings:
            known = previous.get("command") if previous else None
            out["mesh_note"] = ("No element_size_factor (Coarseness) given: PLAXIS kept the project's current mesh "
                                "settings%s. Pass element_size_factor (and enhanced_refinement) to be sure of the "
                                "factor." % (" (the last saved mesh command was '%s')" % known if known else ""))
        return out

    return s.start_job("generate_mesh", {"settings": settings}, runner)


def calculate(s, args):
    """Calculate phases one at a time in chain order, with progress; cancel stops before the next phase."""

    _require_input(s)
    names = args.get("phases")
    for name in names or []:
        find_phase(s.g, name)
    strict = (args.get("parent_check") or "strict") == "strict"

    def runner(server, g, job):
        phases = phases_of(g)
        targets = [find_phase(g, n) for n in names] if names else \
            [p for p in phases if v.get(p, "ShouldCalculate") is True]
        if not targets:
            raise HelperError("INVALID_ARGUMENT", "No phase is marked for calculation and none was named.")
        ordered = ancestry_order(g, targets)
        project = project_file(g)
        job.progress[:] = []
        job.current = {"plan": [v.name_of(p) for p in ordered]}
        go_to(g, "staged_construction")
        in_run = set(v.name_of(p) for p in ordered)
        done, failed = set(), set()
        for index, phase in enumerate(ordered):
            name = v.name_of(phase)
            if job.cancel_requested:
                for rest in ordered[index:]:
                    job.progress.append({"phase": v.name_of(rest), "state": "not started (cancelled)"})
                break
            problem = parent_problem(phase, in_run, done, failed)
            if problem and (strict or v.name_of(v.get(phase, "PreviousPhase")) in failed):
                failed.add(name)
                job.progress.append({"phase": name, "state": "skipped", "reason": problem})
                continue
            number = v.get(phase, "Number")
            max_steps = v.get(v.get(phase, "Deform"), "MaxSteps") if v.get(phase, "Deform") is not None else None
            started = time.time()
            job.current = {"phase": name, "identification": v.plain(v.get(phase, "Identification")),
                           "position": "%d of %d" % (index + 1, len(ordered))}
            stop = threading.Event()
            if isinstance(number, int):
                watcher = threading.Thread(target=_watch, name="plaxis-progress",
                                           args=(job, name, project, number, started, max_steps, stop))
                watcher.daemon = True
                watcher.start()
            error = None
            try:
                reply = g.calculate(phase)
                text = v.plain(reply)
                if isinstance(text, str) and text.strip().lower().startswith("error"):
                    error = text.strip()
            except Exception as exc:
                error = plaxis_text(exc)
            finally:
                stop.set()
            s._reset_caches()
            row = phase_row(phase)
            row["seconds"] = round(time.time() - started, 1)
            folders = work_folders(project)
            fresh_log = None
            if isinstance(number, int):
                row["log"] = read_log(folders, number, since=started - 5)
                _log_text(row)
                fresh_log = "error" not in row["log"]
                final = live_progress(folders, number, started - 5, max_steps)
                if final.get("stage") == "deformation":
                    row["final_progress"] = final
            if error:
                row["plaxis_said"] = error
                if not fresh_log:
                    # PLAXIS refused to start (e.g. "Invalid material ... should be fixed before calculations are
                    # performed"): CalculationResult still holds an earlier run's state, which must not pass as this
                    # run's
                    if row["state"] == "calculated":
                        row["stale_state"] = "calculated (from an earlier run)"
                    row["state"] = "failed"
                    row["refused"] = True
                    row["log"] = {"note": "PLAXIS refused to start the phase, so this run wrote no log."}
                    row.pop("log_info", None)  # LogInfo still holds an earlier run's code
            row["reached"] = reached(phase)
            if row.get("refused"):
                row["reached"] = {"note": "The phase did not run: nothing was reached in this run."}
            elif row["state"] != "calculated" and "final_progress" not in row:
                row["reached"] = {"note": "Input keeps an earlier run's Reached values after a stop or failure; "
                                          "use final_progress, or list_steps in Output after saving."}
            done.add(name)
            if row["state"] != "calculated":
                failed.add(name)
            job.progress.append(row)
        job.current = {}
        refused = [r for r in job.progress if r.get("refused")]
        summary = {"calculated": [r["phase"] for r in job.progress if r.get("state") == "calculated"],
                   "failed": [r["phase"] for r in job.progress if r.get("state") == "failed"],
                   "skipped": [r["phase"] for r in job.progress if r.get("state") == "skipped"],
                   "incomplete": [r["phase"] for r in job.progress if (r.get("reached") or {}).get("incomplete")],
                   "phases": list(job.progress)}
        if job.cancel_requested:
            summary["cancelled"] = True
        if refused:
            summary["refused"] = {"phases": [r["phase"] for r in refused], "plaxis_said": refused[0]["plaxis_said"],
                                  "note": "PLAXIS refused to calculate (no log from this run); fix what it names and "
                                          "calculate again. Any results Output shows are from an earlier run."}
        if summary["calculated"]:
            summary["next"] = ("Save the project (save_project) to keep the results; PLAXIS Output reads saved "
                               "results.")
            ran = set(summary["calculated"])
            stale = [v.name_of(p) for p in phases_of(g) if v.name_of(v.get(p, "PreviousPhase")) in ran
                     and v.name_of(p) not in in_run and v.get(p, "CalculationResult") == 1]
            if stale:
                summary["children_out_of_date"] = {
                    "phases": stale, "note": "These start from a phase calculated again in this run but were not "
                                             "recalculated: their results are from the earlier parent state."}
        s.state["refused_phases"] = summary["refused"]["phases"] if refused else []
        return summary

    return s.start_job("calculate", {"phases": names, "parent_check": "strict" if strict else "off"}, runner)


def _watch(job, name, project, number, started, max_steps, stop):
    while not stop.wait(_PROGRESS_SECONDS):
        current = job.current
        if current.get("phase") != name:
            return
        try:
            current["live"] = live_progress(work_folders(project), number, started - 5, max_steps)
            current["seconds_running"] = round(time.time() - started)
        except Exception:
            pass


def calculation_log(s, args):
    """For each phase: PLAXIS's state and LogInfo, its own log record (ErrorCode, ErrorMsg, steps), Reached."""

    _require_input(s)
    spec = args.get("phases") or "failed"
    phases = phases_of(s.g)
    if spec not in ("failed", "all"):
        phases = [find_phase(s.g, n) for n in spec]
    folders = work_folders(project_file(s.g))
    rows = []
    for phase in phases:
        code = v.get(phase, "CalculationResult")
        if spec == "failed" and code == 1 and v.name_of(phase) not in (s.state.get("refused_phases") or []):
            continue
        row = phase_row(phase)
        row["log"] = read_log(folders, v.get(phase, "Number"))
        _log_text(row)
        row["reached"] = reached(phase)
        if code != 1 or v.get(phase, "ShouldCalculate") is True:
            row["reached"]["may_be_stale"] = True
        rows.append(row)
    out = {"phases": rows, "searched": folders}
    if spec == "failed" and not rows:
        out["note"] = "No phase is failed or uncalculated."
    return out


def open_results(s, args):
    """PLAXIS Input's View calculation results: opens a phase in PLAXIS Output (starting Output if needed)."""

    _require_input(s)
    names = args.get("phases") or []
    phase_name = names[0] if names else None
    if phase_name is None:
        calculated = [p for p in phases_of(s.g) if v.get(p, "CalculationResult") == 1]
        if not calculated:
            raise HelperError("NOT_CALCULATED", "No phase has results yet; calculate first.")
        phase_name = v.name_of(calculated[-1])
    find_phase(s.g, phase_name)
    project = project_file(s.g)
    if not project:
        raise HelperError("NOT_SAVED", "The project in PLAXIS Input has never been saved: save it (save_project), "
                                       "then open its results.")
    if not os.path.isfile(project):
        raise HelperError("PROJECT_FILE_MISSING", "The project open in PLAXIS Input (%s) no longer exists on disk, so "
                                                  "PLAXIS cannot open its results (it would wait on an error), nor save "
                                                  "it. Open an existing project (open_project) instead." % project)

    def runner(server, g, job):
        phase = find_phase(g, phase_name)
        result = v.get(phase, "CalculationResult")
        if result != 1 and not is_failed(result):
            raise HelperError("NOT_CALCULATED", "%s has no results (%s)." % (phase_name, STATUS.get(result, "?")))
        job.current = {"opening": phase_name}
        try:
            reply = g.view(phase)
        except Exception as exc:
            if "timed out" in str(exc).lower() or "timeout" in exc.__class__.__name__.lower():
                raise HelperError("VIEW_TIMEOUT", "PLAXIS Input did not finish opening the results within %d s. A "
                                                  "dialog may be open in PLAXIS Input or Output (status shows it). "
                                                  "PLAXIS may still be busy with it." % VIEW_TIMEOUT)
            raise from_plaxis(exc, "PLAXIS could not open %s in Output." % phase_name)
        out = {"phase": phase_name,
               "identification": v.plain(v.get(phase, "Identification"))}
        if is_failed(result):  # a failed phase keeps the steps it reached; PLAXIS opens them
            out["warning"] = ("%s failed: Output shows the steps it reached before it stopped, not the finished "
                              "stage (list_steps shows how far it got)." % phase_name)
        project = project_file(g)
        if project:
            out["project"] = os.path.splitext(os.path.basename(project))[0]
        return out

    return s.start_job("open_results", {"phase": phase_name}, runner, request_timeout=VIEW_TIMEOUT)


def model_state(g):
    """Extra facts for project_info in Input: mesh, phases to calculate, materials without identification."""

    out = {}
    mesh = mesh_state(g)
    if mesh:
        out["mesh"] = mesh
    try:
        phases = list(g.Phases)  # no mode switch for a read: soil/structures modes have no phases
        out["phases_to_calculate"] = [v.name_of(p) for p in phases if v.get(p, "ShouldCalculate") is True]
        out["failed_phases"] = [v.name_of(p) for p in phases if is_failed(v.get(p, "CalculationResult"))]
    except Exception:
        pass
    unnamed = [v.name_of(m) for m in list(v.get(g, "Materials") or [])
               if (v.plain(v.get(m, "Identification")) or "").startswith("<NoName>")]
    if unnamed:
        out["materials_without_identification"] = unnamed
    return out


def register(s):
    for name, func in (("generate_mesh", generate_mesh), ("calculate", calculate), ("open_results", open_results)):
        s.register(name, func, WRITE)
    s.register("calculation_log", calculation_log, READ)
