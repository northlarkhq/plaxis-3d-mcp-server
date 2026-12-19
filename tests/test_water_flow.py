"""Water conditions and flow boundaries: found through their soil cluster, inactive boundaries use no values, a
Head boundary uses no discharges, and the main connection is renewed after a job changes the project."""

from plaxis_3d_mcp.helper import staging


def test_inactive_flow_boundary_uses_no_values():
    mode = {"Active": False, "Behaviour": "head", "Distribution": "uniform"}
    assert not staging.used("flow_bc", "Href", mode)
    assert staging.used("flow_bc", "Href", dict(mode, Active=True))
    assert staging.used("flow_bc", "Active", mode) and staging.used("flow_bc", "Behaviour", mode)


def test_head_and_discharge_values_follow_the_behaviour():
    # the catalogue marks these optional ("Discharge?"): the names must still match
    head = {"Active": True, "Behaviour": "head", "Distribution": "uniform"}
    assert not staging.used("flow_bc", "Discharge", head) and not staging.used("flow_bc", "Qref", head)
    inflow = dict(head, Behaviour="inflow")
    assert not staging.used("flow_bc", "Href", inflow) and staging.used("flow_bc", "Qref", inflow)


class _Soil(object):
    def __init__(self, name, water=None):
        self.Name, self._water = name, water

    @property
    def WaterConditions(self):
        if self._water is None:
            raise AttributeError("WaterConditions")
        return self._water


class _Model(object):
    def __init__(self, soils, **named):
        self.Soils = soils
        self.__dict__.update(named)


def test_water_conditions_come_from_their_cluster_whatever_the_names():
    from plaxis_3d_mcp.helper import ops_inspect

    own = type("W", (), {"Name": "WaterConditions_7_1"})()        # a renamed cluster keeps its water's old name
    by_name = type("W", (), {"Name": "WaterConditions_2_1"})()
    g = _Model([_Soil("Backfill", own), _Soil("Soil_2_1"), _Soil("Soil_3_1")], WaterConditions_2_1=by_name)
    found = [(soil.Name, water.Name) for _, soil, water in ops_inspect.soil_water(g)]
    assert found == [("Backfill", "WaterConditions_7_1"), ("Soil_2_1", "WaterConditions_2_1")]


def test_main_connection_is_renewed_after_a_job_changes_the_project(input_session):
    s = input_session
    old = s.server
    s.handle("project_info", {})
    assert s.server is old  # nothing pending: same connection
    s.refresh_pending = True
    s.handle("project_info", {})
    assert s.server is not old and s.refresh_pending is False


# -- the water check of the phase chain --------------------------------------------------------------------

class _Named(object):
    def __init__(self, name, **attrs):
        self.Name = name
        self.__dict__.update(attrs)


def _shaft(monkeypatch, phase_values):
    """A shaft dug from 103 to 98 (two soil volumes side by side in plan) with head boundaries at 103 and 98."""

    from plaxis_3d_mcp.helper import ops_check, ops_inspect
    soils = [_Named("Soil_1"), _Named("Soil_2")]
    waters = [_Named("WaterConditions_1"), _Named("WaterConditions_2")]
    bcs = [_Named("FBC103"), _Named("FBC98"), _Named("FBC98_half")]
    boxes = {"Soil_1": dict(xmin=0, xmax=5, ymin=0, ymax=10, zmin=98, zmax=103),
             "Soil_2": dict(xmin=5, xmax=10, ymin=0, ymax=10, zmin=98, zmax=103),
             "FBC103": dict(xmin=0, xmax=10, ymin=0, ymax=10, zmin=103, zmax=103),
             "FBC98": dict(xmin=0, xmax=10, ymin=0, ymax=10, zmin=98, zmax=98),
             "FBC98_half": dict(xmin=0, xmax=5, ymin=0, ymax=10, zmin=98, zmax=98)}
    monkeypatch.setattr(ops_inspect, "soil_water", lambda g: [(i, s, w) for i, (s, w) in enumerate(zip(soils, waters))])
    monkeypatch.setattr(ops_inspect, "bounding_box", lambda item: boxes[item.Name])
    cells = [("soil", s, "Active") for s in soils] + [("water_conditions", w, "Conditions") for w in waters]
    for bc in bcs:
        cells += [("flow_bc", bc, p) for p in ("Active", "Behaviour", "Distribution", "Href", "Hinc", "h_start",
                                               "h_end")]
    keys = [(v_.Name if hasattr(v_, "Name") else v_, p) for _, v_, p in cells]
    defaults = {"Behaviour": "head", "Distribution": "uniform", "Hinc": 0, "h_start": 0, "h_end": 0,
                "Conditions": "globallevel"}
    for bc in bcs:
        defaults[(bc.Name, "Href")] = boxes[bc.Name]["zmin"]

    def values_of(name):
        given = phase_values[name]
        out = []
        for obj, prop in keys:
            if (obj, prop) in given:
                out.append(given[(obj, prop)])
            elif prop == "Active":
                out.append(False if obj.startswith("FBC") else True)
            else:
                out.append(defaults.get((obj, prop), defaults.get(prop)))
        return out

    by_name = dict((n, _Named(n, PorePresCalcType="Steady state groundwater flow")) for n in phase_values)
    return ops_check._water_check(None, cells, values_of, by_name)


def test_water_check_catches_a_head_covering_half_the_dig(monkeypatch):
    check = _shaft(monkeypatch, {
        "P1": {("FBC103", "Active"): True},
        "P2": {("Soil_1", "Active"): False, ("Soil_2", "Active"): False, ("FBC98_half", "Active"): True}})
    found = check("P2", "P1")
    assert found["head_covers_part_of_excavation"]["levels"][0]["covered_fraction"] == 0.5
    assert "no_head_at_excavation_level" not in found
    full = _shaft(monkeypatch, {
        "P1": {("FBC103", "Active"): True},
        "P2": {("Soil_1", "Active"): False, ("Soil_2", "Active"): False, ("FBC98", "Active"): True}})("P2", "P1")
    assert full == {}


def test_water_check_reads_constant_heads_of_other_distributions(monkeypatch):
    check = _shaft(monkeypatch, {
        "P1": {("FBC103", "Active"): True, ("FBC103", "Distribution"): "Start/end values",
               ("FBC103", "h_start"): 90, ("FBC103", "h_end"): 90},
        "P2": {("FBC103", "Active"): True, ("FBC103", "Distribution"): "Increment",
               ("FBC103", "Href"): 101, ("FBC103", "Hinc"): 0.5}})
    assert check("P1", None)["head_not_at_surface_level"][0]["head"] == 90
    assert check("P2", None) == {}  # a head that varies over the surface is not judged


def test_water_check_compares_the_dig_with_the_water_source(monkeypatch):
    # dug in a phase that took its pressures from the previous phase: P3 is compared with P1, not P2
    check = _shaft(monkeypatch, {
        "P1": {("FBC103", "Active"): True},
        "P2": {("Soil_1", "Active"): False, ("Soil_2", "Active"): False, ("FBC103", "Active"): True},
        "P3": {("Soil_1", "Active"): False, ("Soil_2", "Active"): False, ("FBC103", "Active"): True}})
    found = check("P3", "P1")
    assert found["no_head_at_excavation_level"]["levels"][0]["level"] == 98
    assert found["no_head_at_excavation_level"]["compared_with"] == "P1"
    assert found["head_above_excavation_level"]["boundaries"][0]["flow_bc"] == "FBC103"
    assert check("P3", "P2") == {}


def test_union_area_counts_overlaps_once():
    from plaxis_3d_mcp.helper.ops_check import _union_area
    assert _union_area([(0, 10, 0, 10), (5, 15, 0, 10)]) == 150
    assert _union_area([]) == 0


def test_unused_value_hint_names_what_to_set():
    from plaxis_3d_mcp.helper.ops_edit import _use_hint
    assert "Inflow" in _use_hint("flow_bc", "Discharge", {"Behaviour": "Head", "Distribution": "Uniform"})
    assert "Start/end" in _use_hint("flow_bc", "h_start", {"Behaviour": "Head", "Distribution": "Uniform"})
    assert "Behaviour" in _use_hint("flow_bc", "Href", {"Behaviour": "Inflow", "Distribution": "Uniform"})


def test_water_check_follows_berms_and_stacked_digs(monkeypatch):
    from plaxis_3d_mcp.helper import ops_check, ops_inspect
    # an L-shaped dig (bounding box 0-10 x 0-10, base 90) around a berm still standing (5-10 x 0-5, 90-95),
    # and a block dug from 95 to 100 above a block dug from 90 to 95 (stacked): only the lower base is a surface
    boxes = {"L": dict(xmin=0, xmax=10, ymin=0, ymax=10, zmin=90, zmax=100),
             "Berm": dict(xmin=5, xmax=10, ymin=0, ymax=5, zmin=90, zmax=95),
             "Low": dict(xmin=20, xmax=30, ymin=0, ymax=10, zmin=90, zmax=95),
             "High": dict(xmin=20, xmax=30, ymin=0, ymax=10, zmin=95, zmax=100),
             "H90a": dict(xmin=0, xmax=5, ymin=0, ymax=10, zmin=90, zmax=90),
             "H90b": dict(xmin=5, xmax=10, ymin=5, ymax=10, zmin=90, zmax=90),
             "H90c": dict(xmin=20, xmax=30, ymin=0, ymax=10, zmin=90, zmax=90),
             "H95": dict(xmin=5, xmax=10, ymin=0, ymax=5, zmin=95, zmax=95)}
    soils = [_Named(n) for n in ("L", "Berm", "Low", "High")]
    bcs = [_Named(n) for n in ("H90a", "H90b", "H90c", "H95")]
    monkeypatch.setattr(ops_inspect, "soil_water", lambda g: [])
    monkeypatch.setattr(ops_inspect, "bounding_box", lambda item: boxes[item.Name])
    cells = [("soil", s_, "Active") for s_ in soils]
    for bc in bcs:
        cells += [("flow_bc", bc, p) for p in ("Active", "Behaviour", "Distribution", "Href")]

    def values_for(dug, heads):
        out = []
        for kind, obj, prop in cells:
            if kind == "soil":
                out.append(obj.Name not in dug)
            else:
                out.append({"Active": obj.Name in heads, "Behaviour": "head", "Distribution": "uniform",
                            "Href": boxes[obj.Name]["zmin"]}[prop])
        return out

    def run(heads):
        values = {"P1": values_for((), ()), "P2": values_for(("L", "Low", "High"), heads)}
        by_name = dict((n, _Named(n, PorePresCalcType="Steady state groundwater flow")) for n in values)
        return ops_check._water_check(None, cells, lambda n: values[n], by_name)("P2", "P1")

    assert run(("H90a", "H90b", "H90c")) == {}  # the L and the stacked block's base are fully covered
    found = run(("H90a", "H90c", "H95"))
    assert found["head_covers_part_of_excavation"]["levels"][0]["covered_fraction"] == round(150 / 175.0, 3)  # L 50 of 75, block 100 of 100
    assert "head_above_excavation_level" not in found  # the berm top's head is not over the dug surface


def test_other_flow_boundary_values_count_as_used():
    mode = {"Active": True, "Behaviour": "head", "Distribution": "uniform"}
    assert staging.used("flow_bc", "TimeDependency", mode) and staging.used("flow_bc", "HeadMinimum", mode)
    assert staging.used("flow_bc", "Href", dict(mode, Distribution="linear"))


def test_water_check_sees_through_rings_around_the_shaft(monkeypatch):
    from plaxis_3d_mcp.helper import ops_check, ops_inspect
    # the shaft column (0-10 in plan) inside a ring soil (0-100 box) that stays; a ground boundary with the shaft
    # cut out (0-100 box) at the top, and a head at 98 switched on while soil is still on it
    boxes = {"Shaft": dict(xmin=0, xmax=10, ymin=0, ymax=10, zmin=103, zmax=110),
             "Below": dict(xmin=0, xmax=10, ymin=0, ymax=10, zmin=90, zmax=103),
             "Ring": dict(xmin=0, xmax=100, ymin=0, ymax=100, zmin=90, zmax=110),
             "Ground": dict(xmin=0, xmax=100, ymin=0, ymax=100, zmin=110, zmax=110),
             "H103": dict(xmin=0, xmax=10, ymin=0, ymax=10, zmin=103, zmax=103),
             "H98": dict(xmin=0, xmax=10, ymin=0, ymax=10, zmin=98, zmax=98)}
    soils = [_Named(n) for n in ("Shaft", "Below", "Ring")]
    bcs = [_Named(n) for n in ("Ground", "H103", "H98")]
    monkeypatch.setattr(ops_inspect, "soil_water", lambda g: [])
    monkeypatch.setattr(ops_inspect, "bounding_box", lambda item: boxes[item.Name])
    cells = [("soil", s_, "Active") for s_ in soils]
    for bc in bcs:
        cells += [("flow_bc", bc, p) for p in ("Active", "Behaviour", "Distribution", "Href")]

    def values_for(dug, heads):
        return [obj.Name not in dug if kind == "soil" else
                {"Active": obj.Name in heads, "Behaviour": "head", "Distribution": "uniform",
                 "Href": boxes[obj.Name]["zmin"]}[prop] for kind, obj, prop in cells]

    def run(heads):
        values = {"P1": values_for((), ("Ground",)), "P2": values_for(("Shaft",), heads)}
        by_name = dict((n, _Named(n, PorePresCalcType="Steady state groundwater flow")) for n in values)
        return ops_check._water_check(None, cells, lambda n: values[n], by_name)("P2", "P1")

    assert run(("Ground", "H103")) == {}  # the ring and the ground boundary around the shaft are not in the way
    found = run(("Ground",))
    assert found["no_head_at_excavation_level"]["levels"][0]["level"] == 103
    found = run(("Ground", "H103", "H98"))
    assert [b["flow_bc"] for b in found["head_inside_active_soil"]["boundaries"]] == ["H98"]


def _model(monkeypatch, boxes, soils, bcs):
    from plaxis_3d_mcp.helper import ops_check, ops_inspect
    soils = [_Named(n) for n in soils]
    bcs = [_Named(n) for n in bcs]
    monkeypatch.setattr(ops_inspect, "soil_water", lambda g: [])
    monkeypatch.setattr(ops_inspect, "bounding_box", lambda item: boxes[item.Name])
    cells = [("soil", s_, "Active") for s_ in soils]
    for bc in bcs:
        cells += [("flow_bc", bc, p) for p in ("Active", "Behaviour", "Distribution", "Href")]

    def run(dug, heads):
        def values_for(dug_now, on):
            return [obj.Name not in dug_now if kind == "soil" else
                    {"Active": obj.Name in on, "Behaviour": "head", "Distribution": "uniform",
                     "Href": boxes[obj.Name]["zmin"]}[prop] for kind, obj, prop in cells]
        values = {"P1": values_for((), ()), "P2": values_for(dug, heads)}
        by_name = dict((n, _Named(n, PorePresCalcType="Steady state groundwater flow")) for n in values)
        return ops_check._water_check(None, cells, lambda n: values[n], by_name)("P2", "P1")
    return run


def test_part_coverage_is_measured_at_the_boundary_edges(monkeypatch):
    boxes = {"Dig": dict(xmin=0, xmax=10, ymin=0, ymax=10, zmin=90, zmax=100),
             "Under": dict(xmin=0, xmax=10, ymin=0, ymax=10, zmin=80, zmax=90),
             "Part": dict(xmin=0, xmax=4, ymin=0, ymax=10, zmin=90, zmax=90),
             "Rest": dict(xmin=4, xmax=10, ymin=0, ymax=10, zmin=90, zmax=90),
             "Old": dict(xmin=0, xmax=4, ymin=0, ymax=10, zmin=95, zmax=95)}
    run = _model(monkeypatch, boxes, ("Dig", "Under"), ("Part", "Rest", "Old"))
    assert run(("Dig",), ("Part",))["head_covers_part_of_excavation"]["levels"][0]["covered_fraction"] == 0.4
    assert run(("Dig",), ("Rest",))["head_covers_part_of_excavation"]["levels"][0]["covered_fraction"] == 0.6
    found = run(("Dig",), ("Part", "Rest", "Old"))
    assert [b["flow_bc"] for b in found["head_above_excavation_level"]["boundaries"]] == ["Old"]


def test_a_head_deep_in_a_layer_or_beside_the_shaft_is_inside_soil(monkeypatch):
    boxes = {"Column": dict(xmin=0, xmax=10, ymin=0, ymax=10, zmin=90, zmax=100),
             "Ring": dict(xmin=0, xmax=100, ymin=0, ymax=100, zmin=90, zmax=100),
             "Layer": dict(xmin=0, xmax=100, ymin=0, ymax=100, zmin=70, zmax=90),
             "Deep": dict(xmin=0, xmax=10, ymin=0, ymax=10, zmin=80, zmax=80),
             "Beside": dict(xmin=50, xmax=60, ymin=50, ymax=60, zmin=95, zmax=95),
             "Base": dict(xmin=0, xmax=10, ymin=0, ymax=10, zmin=90, zmax=90)}
    run = _model(monkeypatch, boxes, ("Column", "Ring", "Layer"), ("Deep", "Beside", "Base"))
    assert run(("Column",), ("Base",)) == {}  # the ring around the dug column is not on the base
    found = run(("Column",), ("Base", "Deep", "Beside"))
    assert sorted(b["flow_bc"] for b in found["head_inside_active_soil"]["boundaries"]) == ["Beside", "Deep"]
