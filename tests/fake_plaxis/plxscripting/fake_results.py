"""The fake's PLAXIS Output results, plots and Input design approaches (see easy.py)."""

import json
import os

from .easy import Obj, Prop, PlxScriptingError

NODES = [0.0, -2.5, -5.0, -7.5, -10.0]  # the wall's node levels (z); the wall is a panel in the plane x = 0
PANEL_Y = [-5.0, 5.0, -5.0, 5.0, -5.0]


class ResultType(Obj):
    def __init__(self, group, name, text=None):
        Obj.__init__(self, name, "ResultType")
        object.__setattr__(self, "group", group)
        object.__setattr__(self, "text", text or name)

    def echo(self):
        return "%s.%s: %s" % (self.group, self.Name.value, self.text)


class Group(Obj):
    def __init__(self, name, members):
        Obj.__init__(self, name, "ResultTypeGroup")
        for member in members:
            text = {"Utot": "|u|", "M11": "M_11"}.get(member, member)
            self._props[member] = ResultType(name, member, text)

    def __getattr__(self, name):
        try:
            return self._props[name]
        except KeyError:
            raise AttributeError(name)


def result_types():
    root = Obj("ResultTypes", "ResultTypes")
    def env(*names):
        return sum(((n, n + "EnvelopeMin", n + "EnvelopeMax") for n in names), ())

    root._props["Plate"] = Group("Plate", ("X", "Y", "Z") + env("N11", "N22", "Q12", "Q13", "Q23", "M11", "M22",
                                                                "M12") + ("Ux", "Uy", "Uz", "Utot"))
    root._props["Beam"] = Group("Beam", ("X", "Y", "Z") + env("N", "Q12", "Q13", "M1", "M2", "M3") +
                                ("Ux", "Uy", "Uz", "Utot"))
    root._props["NodeToNodeAnchor"] = Group("NodeToNodeAnchor", ("X", "Y", "Z", "N", "NEnvelopeMin", "NEnvelopeMax",
                                                                 "Ux", "Uy", "Uz", "Utot"))
    root._props["Soil"] = Group("Soil", ("X", "Y", "Z", "Utot", "Uz", "SigzzE"))
    return root


class Plot(Obj):
    """A model plot (Plot_1) refuses structure results; a structure plot refuses soil results."""

    def __init__(self, name, structure, phase):
        Obj.__init__(self, name, "Plot", Phase=phase, Step=Prop(None), ResultType=Prop(None),
                     PlotType="Shadings (4)", ScaleFactor=200.0, LogScaleFactor=2.3, DrawLegend=True,
                     DrawTitle=True, DrawRulers=True, DrawAxes=True, DrawFrame=True, DrawLogo=True)
        object.__setattr__(self, "structure", structure)
        object.__setattr__(self, "log", [])

    def setproperties(self, *args):
        if args[0] == "ResultType" and isinstance(args[1], ResultType):
            wants_structure = args[1].group != "Soil"
            if wants_structure != self.structure:
                raise PlxScriptingError("Unsuccessful command: Result type requires 'Structure' plot"
                                        if wants_structure else "Unsuccessful command: requires a model plot")
        self.log.append(args)
        if args[0] in ("ResultType", "Phase", "Step") and len(args) == 2:
            self._props[args[0]] = Prop(args[1])  # like PLAXIS: an object-valued property, read with .value
            return "OK"
        return Obj.setproperties(self, *args)

    def echo(self):
        rt = self.ResultType.value
        phase = self.Phase.value
        return ("Plot %s\n  ResultType: %s\n  PlotType: %s\n  Phase: named \"%s\"\n  ScaleFactor: %s\n"
                % (self.Name.value, rt.text if rt is not None else "|u|", self.PlotType.value,
                   phase.Name.value if phase is not None else "", self.ScaleFactor.value))

    def export(self, path, width, height):
        self.log.append(("export", width, height))
        with open(path, "wb") as handle:
            handle.write(b"\x89PNG\r\n\x1a\n" + b"\0" * 64)
        return "OK"

    def zoom(self, *args):
        if any(isinstance(a, tuple) and len(a) != 3 for a in args):
            raise PlxScriptingError("Unsuccessful command:\nExpected 3 values per coordinate.")
        self.log.append(("zoom",) + tuple(a.Name.value if isinstance(a, Obj) else a for a in args))
        return "OK"

    def view(self, where):
        self.log.append(("view", where))
        return "OK"

    def hide(self, obj):
        self.log.append(("hide", obj.Name.value))
        return "OK"

    def show(self, obj):
        self.log.append(("show", obj.Name.value))
        return "OK"


def add_output(model):
    """Output's view of the fake project: whole structures, steps, results, plots."""

    phases = model["Phases"]
    step = 1
    for phase in phases:
        count = 3 if phase.CalculationResult.value == 1 else 0  # Phase_2 is not calculated: no steps
        steps = []
        for i in range(count):
            s = Obj("Step_%d" % step, "Step")
            s._props["Reached"] = Obj("Reached_s%d" % step, "Reached", SumMstage=(i + 1) / 3.0, SumMsf=1.0)
            steps.append(s)
            model[s.Name.value] = s
            step += 1
        phase._props["Steps"] = steps
        phase._props["InputSettings"] = Obj(phase.Name.value + "_Settings", "Settings",
                                            DesignApproachID="DA1C1" if phase.Number.value == 1 else "")
    # like PLAXIS 3D Output: whole structures, with the names given in Input (Dwallpanel1 is a plate)
    model["Plates"] = [Obj("Dwallpanel1", "Plate")]
    model["Beams"] = [Obj("Beam_1", "Beam")]
    model["NodeToNodeAnchors"] = [Obj("NodeToNodeAnchor_1", "NodeToNodeAnchor")]
    model["Soils"] = [Obj("Soil_1", "Soil"), Obj("Soil_2", "Soil")]
    model["CurvePoints"] = []
    model["Node_A"] = Obj("Node_A", "CurvePoint")
    for collection in ("Plates", "Beams", "NodeToNodeAnchors", "Soils"):
        for item in model[collection]:
            model[item.Name.value] = item
    model["ResultTypes"] = result_types()
    plot = Plot("Plot_1", False, Prop(phases[1]))
    model["Plots"] = [plot]
    model["Plot_1"] = plot


def _phase_number(target):
    number = getattr(target, "_props", {}).get("Number")
    if number is not None:
        return number.value
    return 1  # a step of Phase_1


def _values(model, obj, target, rtype, location):
    steps = target._props.get("Steps")
    if steps is not None and not steps.__len__():
        return [0.0] * len(NODES)  # like PLAXIS: zeros for a phase without results
    n = _phase_number(target)
    group, name = rtype.group, rtype.Name.value
    if obj is None:
        items = {"Plate": model["Plates"], "Beam": model["Beams"], "Soil": model["Soils"]}.get(
            group, model["NodeToNodeAnchors"])
        out = []
        for item in items:
            values = _values(model, item, target, rtype, location)
            if isinstance(values, str):
                continue
            out.extend(values)
        return out
    if group == "NodeToNodeAnchor":
        if n == 0:
            return "The command did not deliver any results"
        return {"X": [0.0, 10.0], "Y": [1.0, 1.0], "Z": [-2.0, -2.0], "N": [-100.0 * n] * 2}.get(
            name, [n * 0.001] * 2)
    if group == "Beam":
        if n == 0:
            return "The command did not deliver any results"
        return {"X": [0.0, 5.0, 10.0], "Y": [0.0, 0.0, 0.0], "Z": [-1.0, -1.0, -1.0]}.get(
            name, [n * 2.0, n * 3.0, n * 1.0])
    if group == "Soil":
        count = 3 if obj.Name.value == "Soil_1" else 2
        return {"X": [10.0 * i for i in range(count)], "Y": [1.0] * count, "Z": [-1.0 * i for i in range(count)]}.get(
            name, [0.001 * n * (i + 1) for i in range(count)])
    if n == 0 and name not in ("X", "Y", "Z"):
        return [0.0] * len(NODES)
    table = {"X": [0.0] * len(NODES), "Y": list(PANEL_Y), "Z": list(NODES)}
    if name in table:
        return table[name]
    base = {"M11": 30.0, "M22": 8.0, "Q13": 10.0, "N11": -50.0, "N22": -20.0, "Ux": 0.002, "Uy": -0.001,
            "Uz": -0.0005, "Utot": 0.003}.get(name.replace("EnvelopeMin", "").replace("EnvelopeMax", ""), 1.0)
    return [base * n * (1 + i) * (1.1 if "Max" in name else 0.9 if "Min" in name else 1.0)
            for i in range(len(NODES))]


def install(Global, Server, build_model, models):
    original_build = build_model

    def build(program):
        model = original_build(program)
        if program == "Output":
            add_output(model)
        elif program == "Input":
            add_design_approaches(model)
        return model

    def getresults(self, *args):
        self._check()
        if len(args) == 4:
            obj, target, rtype, location = args
        else:
            obj, (target, rtype, location) = None, args
        values = _values(self._m(), obj, target, rtype, location)
        return values if isinstance(values, str) else list(values)

    def getsingleresult(self, target, rtype, point):
        self._check()
        x, y, z = point  # PLAXIS 3D: three coordinates
        if z < -30:
            return "The command did not deliver any results"
        return float(x) + abs(float(z)) * _phase_number(target)

    def getcurveresults(self, point, step, rtype):
        self._check()
        return 0.01 * int(step.Name.value.split("_")[1])

    def crosssectionplot(self, base, *points):
        self._check()
        if any(len(p) != 3 for p in points):
            raise PlxScriptingError("Unsuccessful command:\nExpected 3 values per coordinate.")
        model = self._m()
        plot = Plot("Plot_%d" % (len(model["Plots"]) + 1), False, Prop(model["Phases"][1]))
        model["Plots"].append(plot)
        model[plot.Name.value] = plot
        return plot

    def structureplot(self, *objects):
        self._check()
        model = self._m()
        plot = Plot("Plot_%d" % (len(model["Plots"]) + 1), True, Prop(model["Phases"][1]))
        model["Plots"].append(plot)
        model[plot.Name.value] = plot
        return plot

    def adddesignapproachmateriallink(self, *triples):
        self._check()
        if len(triples) % 3:
            raise PlxScriptingError("Unsuccessful command: triples expected")
        self._m().setdefault("_links", []).extend(triples)
        return "OK"

    for name, func in (("getresults", getresults), ("getsingleresult", getsingleresult),
                       ("getcurveresults", getcurveresults), ("structureplot", structureplot),
                       ("crosssectionplot", crosssectionplot),
                       ("adddesignapproachmateriallink", adddesignapproachmateriallink)):
        setattr(Global, name, func)
    return build


class Approach(Obj):
    def setmetadata(self, key, value):
        raw = self.Metadata.value
        data = json.loads(raw) if raw else {}
        data[key] = value
        self._props["Metadata"] = Prop(json.dumps(data))
        return "OK"


def add_design_approaches(model):
    def table(kind, factors):
        rows = []
        for i, (text, factor) in enumerate(factors):
            label = Obj("%sFactorLabel_%d" % (kind, i + 1), "%sFactorLabel" % kind, Identification=text)
            model[label.Name.value] = label
            rows.append(Obj("%sEntry_%d" % (kind, i + 1), "FactorEntry", Description=label, Factor=factor))
        return _ListProp(rows)

    c1 = Approach("DesignApproach_1", "DesignApproach", Identification="DA1C1", Metadata="",
                  MaterialFactorTable=table("Material", (("Weight", 1.0), ("Effective strength", 1.0))),
                  LoadFactorTable=table("Load", (("Variable unfavourable", 1.3),)))
    c2 = Approach("DesignApproach_2", "DesignApproach", Identification="DA1C2", Metadata="",
                  MaterialFactorTable=table("Material", (("Weight", 1.0), ("Effective strength", 1.25))),
                  LoadFactorTable=table("Load", (("Variable unfavourable", 1.11),)))
    model["DesignApproaches"] = [c1, c2]
    for a in (c1, c2):
        model[a.Name.value] = a
    model["Phase_1"]._props["DesignApproach"] = Prop(c1)
    model["Phase_2"]._props["DesignApproach"] = Prop(None)
    names = [p.Name.value for p in model["Phases"]]
    load = model["SurfaceLoad_1_1"]  # active in Phase_1 (factored by DA1C1) without a load factor label
    model["Materials"][0]._props["cref"] = Prop(5.0)
    model["Materials"][0]._props["phi"] = Prop(30.0)


class _ListProp(list):
    """Like PLAXIS's factor tables: a listable property whose own .value is a number."""

    value = -1
