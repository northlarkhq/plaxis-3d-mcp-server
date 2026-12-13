"""PLAXIS 3D staging: surface loads, water conditions of cut soil volumes, model-wide boundaries and water."""

import time

from plaxis_3d_mcp.helper import ops_inspect, staging


def wait(s, job):
    for _ in range(500):
        view = s.job_status(job["job_id"])
        if view["state"] in ("done", "failed", "cancelled"):
            return view
        time.sleep(0.02)
    raise AssertionError("job did not finish")


def test_water_conditions_follow_the_soil_name():
    assert ops_inspect.water_conditions_name("Soil_1_1") == "WaterConditions_1_1"
    assert ops_inspect.water_conditions_name("Soil_1_Soil_5_1") == "WaterConditions_1_WaterConditions_5_1"


def test_surface_load_uses_the_values_of_its_distribution():
    uniform = {"Distribution": "Uniform"}
    assert staging.used("surface_load", "sigz", uniform) and not staging.used("surface_load", "sign_ref", uniform)
    perpendicular = {"Distribution": "Perpendicular"}
    assert staging.used("surface_load", "sign_ref", perpendicular)
    assert not staging.used("surface_load", "sigz", perpendicular)
    assert staging.used("surface_load", "Active", perpendicular)  # a governing value is always used
    assert staging.used("surface_load", "sigz", {})  # not read: nothing hidden by a guess


def test_water_conditions_use_level_or_user_pressures_only_when_set_so():
    assert staging.used("water_conditions", "Level", {"Conditions": "Head"})
    assert not staging.used("water_conditions", "Level", {"Conditions": "Global level"})
    assert staging.used("water_conditions", "Pref", {"Conditions": "User-defined"})
    assert not staging.used("water_conditions", "Pref", {"Conditions": "Dry"})


def test_kinds_are_recognised(input_session):
    g = input_session.g
    assert staging.kind_of(g.SurfaceLoad_1_1) == "surface_load"
    assert staging.kind_of(g.WaterConditions_1_WaterConditions_2_1) == "water_conditions"


def test_model_boundaries_and_water_are_listed_and_read(input_session):
    s = input_session
    bounds = s.handle("list_objects", {"kind": "model_boundaries", "phase": "InitialPhase"})
    assert [o["name"] for o in bounds["objects"]][:1] == ["Deformations"]
    out = s.handle("read_values", {"paths": ["Deformations"], "properties": ["BoundaryZMin"],
                                   "phases": ["InitialPhase"]})
    assert out["rows"][0]["values"]["BoundaryZMin"] == ["normallyfixed"]
    flow = {o["name"]: o for o in bounds["objects"]}["GroundwaterFlow"]
    assert flow["BoundaryZMin"] == "closed" and flow["BoundaryXMin"] == "open"  # codes, not the shared enum text
    water = s.handle("read_values", {"paths": ["Water"], "properties": ["GlobalWaterLevel"],
                                     "phases": ["InitialPhase"]})
    assert water["rows"][0]["values"]["GlobalWaterLevel"] == [{"ref": "BoreholeWaterLevel_1"}]


def test_water_conditions_of_cut_volumes_are_listed(input_session):
    out = input_session.handle("list_objects", {"kind": "water_conditions", "phase": "Phase_2", "compact": True})
    assert [o["name"] for o in out["objects"]] == ["WaterConditions_1_1", "WaterConditions_1_WaterConditions_2_1"]


def test_surface_load_is_copied_and_compared(input_session):
    s = input_session
    s.handle("set_values", {"changes": [{"path": "SurfaceLoad_1_1", "property": "sigz", "value": -20.0,
                                         "phase": "Phase_2"}]})
    view = wait(s, s.handle("compare_phases", {"phase_a": "Phase_1", "phase_b": "Phase_2",
                                               "kinds": ["surface_load"]}))
    diffs = {(d["object"], d["property"]) for d in view["result"]["differences"]}
    assert diffs == {("SurfaceLoad_1_1", "sigz")}
    done = wait(s, s.handle("copy_staging", {"from_phase": "Phase_1", "to_phases": ["Phase_2"],
                                             "kinds": ["surface_load"]}))
    assert ("SurfaceLoad_1_1", "sigz") in {(c["object"], c["property"]) for c in done["result"]["changes"]}
    check = s.handle("read_values", {"paths": ["SurfaceLoad_1_1"], "properties": ["sigz"], "phases": ["Phase_2"]})
    assert check["rows"][0]["values"]["sigz"] == [-10.0]
