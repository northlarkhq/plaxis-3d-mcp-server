"""Fixes found by modelling a 3D excavation shaft through the server: enumerations PLAXIS's cached
class does not know, per-change failures in set_values, renamed materials, parent objects cut into pieces, the 3D
flow boundary collection, phases outside staged construction, refused calculations, Output crash reports, and the
new create kinds (model extent, user water level, layer levels)."""

import os
import time

import pytest

from plaxis_3d_mcp.helper import errors, session as session_module, values as v
from plaxis_3d_mcp.helper.errors import HelperError


def wait(s, job, timeout=20):
    deadline = time.time() + timeout
    while time.time() < deadline:
        view = s.handle("job_status", {"job_id": job["job_id"]})
        if view["state"] in ("done", "failed", "cancelled"):
            return view
        time.sleep(0.05)
    raise AssertionError("job did not finish")


def fake():
    from plxscripting import easy
    return easy


# -- enumerations --------------------------------------------------------------------------------------------

class _Connection(object):
    def __init__(self, table):
        self.table, self.asked = table, 0

    def request_enumeration(self, guid):
        self.asked += 1
        return {"queries": {guid: {"success": True, "extrainfo": "", "enumvalues": self.table}}}


class _Server(object):
    def __init__(self, table):
        self.connection = _Connection(table)


class _CachedEnum(object):
    """Like plxscripting's enumeration proxy whose class was cached from another object with fewer values."""

    def __init__(self, code, server, guid="{G1}"):
        self.value, self._server, self._guid = code, server, guid

    @property
    def strvalue(self):
        raise ValueError("Invalid enum value '%s'" % self.value)


def test_enum_code_missing_from_the_cached_class_is_asked_of_plaxis():
    server = _Server({"globallevel": 0, "customlevel": 1, "head": 2, "dry": 5})
    v._ENUM_TABLES.clear()
    assert v.plain(_CachedEnum(5, server)) == "dry"
    assert v.plain(_CachedEnum(1, server)) == "customlevel"
    assert server.connection.asked == 1  # one request per property, then cached
    assert v.plain(_CachedEnum(9, _Server({}), guid="{G2}")) == 9  # unknown everywhere: the code itself


# -- set_values ------------------------------------------------------------------------------------------------

def test_one_failing_change_does_not_stop_or_hide_the_others(input_session, monkeypatch):
    from plaxis_3d_mcp.helper import ops_edit
    real_write = ops_edit.staging.write

    def write(g, item, prop_name, phase, value):
        if v.name_of(item) == "WaterConditions_1_1":  # as the cached enum did: a plain ValueError, not PLAXIS's
            raise ValueError("Invalid enum value '5'")
        return real_write(g, item, prop_name, phase, value)

    monkeypatch.setattr(ops_edit.staging, "write", write)
    s = input_session
    out = s.handle("set_values", {"changes": [
        {"path": "Phase_2", "property": "PorePresCalcType", "value": 1},
        {"path": "WaterConditions_1_1", "property": "Conditions", "value": "Dry", "phase": "Phase_2"},
        {"path": "Soil_1_1", "property": "Active", "value": False, "phase": "Phase_2"}]})
    # Soil_1_1 is already inactive in Phase_2: written, but reported unchanged (nothing to recalculate)
    assert out["changed"] == 1 and out["unchanged"] == 1 and out["failed"] == 1
    assert out["results"][2]["unchanged"] is True
    assert "Invalid enum value" in out["results"][1]["error"]
    assert out["results"][2]["value"] is False  # the change after the failure was still made


class _RenamingMaterial(object):
    """A material whose Name follows its Identification, as in PLAXIS 3D ("Fill MC" -> FillMC)."""

    def __init__(self, model, name):
        easy = fake()
        self._model, self.Name, self.Identification = model, easy.Prop(name), easy.Prop(name)
        self.gammaUnsat = easy.Prop(16.0)
        self.TypeName = easy.Prop("SoilMat")
        model[name] = self

    def setproperties(self, name, value):
        easy = fake()
        setattr(self, name, easy.Prop(value))
        if name == "Identification":
            self._model.pop(self.Name.value, None)
            self.Name = easy.Prop("".join(w[:1].upper() + w[1:] for w in str(value).split()))
            self._model[self.Name.value] = self
        return "OK"


def test_identification_rename_is_followed_by_later_changes(input_session):
    s = input_session
    _RenamingMaterial(s.server.model, "Fill")
    out = s.handle("set_values", {"changes": [
        {"path": "Fill", "property": "Identification", "value": "Fill MC"},
        {"path": "Fill", "property": "gammaUnsat", "value": 17.0}]})
    assert out["failed"] == 0 and out["renamed"] == {"Fill": "FillMC"}
    assert out["results"][0]["renamed_to"] == "FillMC"
    assert out["results"][1]["path_used"] == "FillMC" and out["results"][1]["value"] == 17.0


def _parent_with_pieces(s):
    easy = fake()
    names = [p.Name.value for p in s.server.model["Phases"]]
    staged = lambda: easy.Prop(False, dict((n, None) for n in names))
    pieces = [easy.Obj("IntX_%d" % i, "StagedFeature", Active=staged(), ActiveInFlow=staged()) for i in (1, 2)]
    # the parent's ActiveInFlow is not staged (PLAXIS refuses it per phase); activate reaches its pieces
    parent = easy.Obj("IntX", "Interface", Active=staged(), ActiveInFlow=easy.Prop(False))
    s.server.model["Interfaces"] = pieces
    for obj in pieces + [parent]:
        s.server.model[obj.Name.value] = obj
    return parent, pieces


def test_a_staged_change_on_a_parent_goes_to_each_piece(input_session):
    s = input_session
    _, pieces = _parent_with_pieces(s)
    out = s.handle("set_values", {"changes": [{"path": "IntX", "property": "ActiveInFlow", "value": True,
                                               "phase": "Phase_1"}]})
    assert out["failed"] == 0
    assert [p["object"] for p in out["results"][0]["pieces"]] == ["IntX_1", "IntX_2"]
    phase = s.server.model["Phase_1"]
    assert all(piece.ActiveInFlow[phase] is True for piece in pieces)


def test_set_active_on_a_parent_reads_back_per_piece(input_session):
    s = input_session
    _parent_with_pieces(s)
    out = s.handle("set_active", {"objects": ["IntX"], "phases": ["Phase_1", "Phase_2"], "active": True})
    row = out["objects"][0]
    assert row["pieces"]["IntX_1"] == [True, True] and row["pieces"]["IntX_2"] == [True, True]


# -- collections and phases ------------------------------------------------------------------------------------

def test_flow_boundaries_are_listed_from_the_3d_collection(input_session):
    easy = fake()
    s = input_session
    names = [p.Name.value for p in s.server.model["Phases"]]
    bc = easy.Obj("FBC1_1", "StagedFeature", Active=easy.Prop(False, dict((n, None) for n in names)))
    s.server.model["SurfaceGroundwaterFlowBCs"].append(bc)
    s.server.model["FBC1_1"] = bc
    s.handle("set_mode", {"mode": "structures"})
    out = s.handle("list_objects", {"kind": "flow_bc", "phase": "Phase_1"})
    assert out["count"] == 1 and out["objects"][0]["name"] == "FBC1_1"


def test_phases_are_reached_from_the_structures_mode(input_session):
    s = input_session
    s.handle("set_mode", {"mode": "structures"})
    info = s.handle("project_info", {})
    assert info["phase_count"] is None and "staged construction" in info["phase_note"]
    assert [p["name"] for p in s.handle("list_phases", {})["phases"]][:2] == ["InitialPhase", "Phase_1"]
    assert s.server.mode == "stages"


def test_new_phase_after_the_initial_phase_lists_no_settings(input_session):
    out = input_session.handle("create_phase", {"reference_phase": "InitialPhase"})
    assert "settings_not_copied" not in out


# -- calculation -------------------------------------------------------------------------------------------------

def test_a_refused_calculation_is_not_reported_as_calculated(input_session):
    s = input_session
    folder = os.path.join(os.environ.get("TEMP", "."), "Plaxis3DTemp")
    for name in ("log.d01", "data.convd.rr1"):
        try:
            os.remove(os.path.join(folder, name))
        except OSError:
            pass
    s.g.Phase_1._props["Identification"] = fake().Prop("Refuse: invalid material")
    assert s.g.Phase_1.CalculationResult.value == 1  # an earlier run's state
    view = wait(s, s.handle("calculate", {"phases": ["Phase_1"]}))
    result = view["result"]
    row = result["phases"][0]
    assert row["state"] == "failed" and row["refused"] is True
    assert row["stale_state"] == "calculated (from an earlier run)"
    assert result["calculated"] == [] and result["failed"] == ["Phase_1"]
    assert "Invalid material" in result["refused"]["plaxis_said"]


def test_running_job_progress_is_short():
    row = {"phase": "Phase_2", "state": "calculated", "seconds": 12.0, "log": {"ErrorCode": 0, "file": "x"},
           "reached": {"sum_mstage": 1.0}, "final_progress": {"step": 40}}
    assert session_module._short(row) == {"phase": "Phase_2", "state": "calculated", "seconds": 12.0,
                                          "sum_mstage": 1.0}


# -- Output -------------------------------------------------------------------------------------------------------

CRASH = ("Internal Server Error operating system   : Windows 11 x64 build 26300 program up time    : 1 hour "
         "executable         : Plaxis3DOutput.exe version            : 25.1.2.76 exception class    : ESQLiteApi "
         "exception message  : Unexpected failure in function: 1. main thread ($28c8): 0131bfe7 +037 "
         "Plaxis3DOutput.exe ProjectDB.SQLiteApi 494 +2 CheckResult")


def test_an_output_database_crash_says_to_reopen_the_results():
    err = errors.from_plaxis(Exception(CRASH), "PLAXIS could not give these results.")
    assert err.code == "OUTPUT_STALE" and "open_results" in err.message
    assert "main thread" not in err.message and "ESQLiteApi" in err.message
    other = errors.plaxis_text(Exception(CRASH.replace("ESQLiteApi", "EAccessViolation")))
    assert other.startswith("PLAXIS crashed internally: EAccessViolation") and "0131bfe7" not in other


def test_results_over_phases_say_where(output_session):
    out = output_session.handle("get_results", {"result_types": ["Plate.M11"], "objects": ["Dwallpanel1"],
                                                "phases": ["InitialPhase", "Phase_1"]})
    m11 = out["phases"][1]["M11"]
    assert m11["max"] == 150.0 and m11["max_at"] == [0.0, -5.0, -10.0] and m11["abs_max"] == 150.0
    assert "min_at" in m11


def test_curve_is_sampled_over_all_steps(output_session):
    full = output_session.handle("get_curve", {"x": "Step", "y": "Step"})
    out = output_session.handle("get_curve", {"x": "Step", "y": "Step", "max_points": 3})
    assert full["point_count"] == 6 and "sampled" not in full
    assert out["point_count"] == 3 and "sampled" in out
    xs = [p["x"] for p in out["points"]]
    assert xs[0] == full["points"][0]["x"] and xs[-1] == full["points"][-1]["x"]
    # each phase's last step is kept
    last_of_initial = [p["x"] for p in full["points"] if p["phase"] == "InitialPhase"][-1]
    assert last_of_initial in xs


# -- create ---------------------------------------------------------------------------------------------------

def test_model_extent(input_session):
    s = input_session
    out = s.handle("create", {"kind": "model_extent", "points": [[100, 100], [0, 0]]})
    assert out["extent"] == {"xmin": 0, "ymin": 0, "xmax": 100, "ymax": 100}
    assert s.server.model["SoilContour"].extent == (0.0, 0.0, 100.0, 100.0)
    with pytest.raises(HelperError):
        s.handle("create", {"kind": "model_extent", "points": [[0, 0, 0]]})


def test_soil_layer_with_levels(input_session):
    s = input_session
    s.handle("create", {"kind": "borehole", "x": 0, "y": 0})
    first = s.handle("create", {"kind": "soil_layer", "top": 114, "bottom": 109.5})
    assert first["object"] == "Soillayer_1"
    assert first["levels"] == [{"borehole": "Borehole_1", "top": 114.0, "bottom": 109.5}]
    second = s.handle("create", {"kind": "soil_layer", "bottom": 105.5})
    assert second["levels"][0]["bottom"] == 105.5


def test_user_water_level(input_session):
    s = input_session
    out = s.handle("create", {"kind": "water_level", "points": [[0, 0, 110], [100, 0, 110], [100, 100, 110]]})
    assert out["object"] == "UserWaterLevel_1" and out["mode"] == "flow_conditions"
    with pytest.raises(HelperError):
        s.handle("create", {"kind": "water_level", "points": [[0, 0, 110], [100, 0, 110]]})


def test_soil_material_k0_values_are_set_in_an_order_plaxis_accepts(input_session):
    s = input_session
    out = s.handle("create", {"kind": "material", "material_type": "soil",
                              "properties": {"Identification": "GVI", "K0Primary": 0.8, "K0Secondary": 0.8}})
    material = s.server.model[out["created"][0]]
    assert material.K0Determination.value == "Manual" and material.K0PrimaryIsK0Secondary.value is False
    assert material.K0Secondary.value == 0.8


def test_property_names_match_whatever_the_case(input_session):
    s = input_session
    s.server.model["SoilMat_1"]._props["E50Ref"] = fake().Prop(10000.0)
    read = s.handle("read_values", {"paths": ["SoilMat_1"], "properties": ["E50ref", "Nope"]})
    values = read["rows"][0]["values"]
    assert values["E50ref"] == 10000.0
    assert values["Nope"]["error"].startswith("SoilMat_1 has no 'Nope'")
    out = s.handle("set_values", {"changes": [{"path": "SoilMat_1", "property": "e50REF", "value": 20000.0}]})
    assert out["failed"] == 0 and out["results"][0]["property_used"] == "E50Ref"
    assert s.server.model["SoilMat_1"].E50Ref.value == 20000.0


# -- second round (verification run) ------------------------------------------------------------------------

def test_soil_layer_by_levels_passes_a_thickness(input_session):
    s = input_session
    s.handle("create", {"kind": "borehole", "x": 0, "y": 0})
    out = s.handle("create", {"kind": "soil_layer", "top": 0, "bottom": -4})
    assert out["levels"] == [{"borehole": "Borehole_1", "top": 0.0, "bottom": -4.0}]


def test_k0_primary_from_jaky_when_only_k0_secondary_is_given(input_session):
    s = input_session
    out = s.handle("create", {"kind": "material", "material_type": "soil",
                              "properties": {"Identification": "Sand", "phi": 30, "K0Secondary": 0.6}})
    material = s.server.model[out["created"][0]]
    assert material.K0Primary.value == 0.5 and "k0_note" in out
    with pytest.raises(HelperError):
        s.handle("create", {"kind": "material", "material_type": "soil",
                            "properties": {"Identification": "Clay", "K0Secondary": 0.6}})


def test_parent_value_read_back_per_piece_without_false_warning(input_session):
    easy = fake()
    s = input_session
    names = [p.Name.value for p in s.server.model["Phases"]]

    class ParentActive(easy.Prop):
        """A parent's Active: PLAXIS reads back its pieces' values as a list."""

        def __getitem__(self, phase):
            return [piece.Active[phase] for piece in pieces]

        def __setitem__(self, phase, value):  # like PLAXIS: a parent's value goes to its pieces
            for piece in pieces:
                piece.Active[phase] = value

    pieces = [easy.Obj("WallZ_%d" % i, "StagedFeature", Active=easy.Prop(False, dict((n, None) for n in names)))
              for i in (1, 2)]
    parent = easy.Obj("WallZ", "Plate")
    parent._props["Active"] = easy.Prop(False, dict((n, None) for n in names))
    parent._props["Active"].__class__ = ParentActive
    s.server.model["Plates"].extend(pieces)
    for obj in pieces + [parent]:
        s.server.model[obj.Name.value] = obj
    out = s.handle("set_values", {"changes": [{"path": "WallZ", "property": "Active", "value": True,
                                               "phase": "Phase_1"}]})
    row = out["results"][0]
    assert "warning" not in row and row["value"] is True
    assert [p["object"] for p in row["pieces"]] == ["WallZ_1", "WallZ_2"]


def test_active_is_always_used():
    from plaxis_3d_mcp.helper import staging
    assert staging.used("flow_bc", "Active", {"Behaviour": "seepage", "Distribution": "uniform"})
    assert not staging.used("flow_bc", "Href", {"Behaviour": "seepage", "Distribution": "uniform"})


def test_a_list_of_one_phase_gives_the_summary(output_session):
    out = output_session.handle("get_results", {"result_types": ["Plate.M11"], "objects": ["Dwallpanel1"],
                                                "phases": ["Phase_1"]})
    assert "rows" not in out and out["phases"][0]["M11"]["max"] == 150.0


def test_a_phase_output_does_not_list_has_no_results(output_session):
    with pytest.raises(HelperError) as err:
        output_session.handle("get_results", {"result_types": ["Plate.M11"], "objects": ["Dwallpanel1"],
                                              "phase": "Phase_99"})
    assert err.value.code == "NO_RESULTS" and "open_results" in err.value.message
    out = output_session.handle("get_results", {"result_types": ["Plate.M11"], "objects": ["Dwallpanel1"],
                                                "phases": ["Phase_1", "Phase_99"]})
    assert out["no_results"] == ["Phase_99"]


def test_curve_says_which_phases_have_no_point(output_session):
    out = output_session.handle("get_curve", {"x": "Step", "y": "Step", "max_points": 2, "phases": "all"})
    assert out["point_count"] == 2 and "phases_without_points" not in out  # 2 phases with steps, 2 points
    full = output_session.handle("get_curve", {"x": "Step", "y": "Step"})
    assert full["point_count"] == 6


def test_calculate_says_next_only_after_a_calculation(input_session):
    s = input_session
    s.server.model["Phase_1"]._props["Identification"] = fake().Prop("Refuse: invalid material")
    folder = os.path.join(os.environ.get("TEMP", "."), "Plaxis3DTemp")
    for name in ("log.d01", "data.convd.rr1"):
        try:
            os.remove(os.path.join(folder, name))
        except OSError:
            pass
    result = wait(s, s.handle("calculate", {"phases": ["Phase_1"]}))["result"]
    assert "next" not in result
    assert s.handle("project_info", {})["refused_in_last_calculation"] == ["Phase_1"]


def test_recalculated_parent_flags_children(input_session):
    s = input_session
    s.server.model["Phase_2"]._props["CalculationResult"] = fake().Prop(1)
    s.server.model["Phase_2"]._props["ShouldCalculate"] = fake().Prop(False)
    result = wait(s, s.handle("calculate", {"phases": ["Phase_1"]}))["result"]
    assert result["calculated"] == ["Phase_1"] and result["children_out_of_date"]["phases"] == ["Phase_2"]


def test_set_values_follows_a_renamed_material_in_values(input_session):
    s = input_session
    _RenamingMaterial(s.server.model, "Fill")
    out = s.handle("set_values", {"changes": [
        {"path": "Fill", "property": "Identification", "value": "Fill MC"},
        {"path": "Plate_1_1", "property": "Material", "value": {"ref": "Fill"}, "phase": "Phase_1"}]})
    assert out["failed"] == 0 and out["results"][1]["value"] == {"ref": "FillMC"}


# -- third round (retest) -------------------------------------------------------------------------------------

def test_soil_layers_by_levels_get_their_thickness_from_the_levels(input_session):
    s = input_session
    s.handle("create", {"kind": "borehole", "x": 0, "y": 0})
    first = s.handle("create", {"kind": "soil_layer", "top": 0, "bottom": -4})
    assert first["created"] == ["Soillayer_1"] and first["levels"][0]["bottom"] == -4.0
    second = s.handle("create", {"kind": "soil_layer", "bottom": -12})
    assert second["object"] == "Soillayer_2"
    assert second["levels"] == [{"borehole": "Borehole_1", "top": -4.0, "bottom": -12.0}]
    third = s.handle("create", {"kind": "soil_layer", "top": -11, "bottom": -15})  # a lower layer's top is fixed
    assert third["levels"][0] == {"borehole": "Borehole_1", "top": -12.0, "bottom": -15.0}
    assert "top_note" in third


def test_zero_thickness_layer_reply_is_text(input_session):
    s = input_session
    s.handle("create", {"kind": "borehole", "x": 0, "y": 0})
    out = s.handle("create", {"kind": "soil_layer", "thickness": 0})
    assert out["object"] == "Soillayer_1"


def test_similar_names_keep_the_path_prefix(input_session):
    s = input_session
    out = s.handle("read_values", {"paths": ["Phase_1"], "properties": ["Deform.MaxStep"]})
    assert "Deform.MaxSteps" in out["rows"][0]["values"]["Deform.MaxStep"]["error"]


def test_no_mode_hint_on_materials(input_session):
    s = input_session
    out = s.handle("read_values", {"paths": ["SoilMat_1"], "properties": ["Nope"]})
    assert "hint" not in out["rows"][0]["values"]["Nope"]
    missing = s.handle("read_values", {"paths": ["Borehole_9"], "properties": ["x"]})
    assert "hint" in missing["rows"][0]


def test_get_results_warns_on_a_phase_that_stopped(output_session):
    s = output_session
    s.g.Phases[1].Reached._props["SumMstage"] = fake().Prop(0.66)
    out = s.handle("get_results", {"result_types": ["Plate.M11"], "phase": "Phase_1", "summary_only": True})
    assert "Phase_1 (SumMstage 0.66)" in out["incomplete_warning"]


def test_output_notice_for_a_new_unsaved_input_project(mcp_server):
    server, hub = mcp_server()
    hub.input_file, hub._input_unsaved = None, True
    hub._output_title = lambda port: "PLAXIS 3D Output - [T1 - Calculation results, Wall [Phase_1]]"
    assert "never saved" in (hub.output_notice() or "")


# -- fourth round -----------------------------------------------------------------------------------------------

def test_failed_soft_phase_counts_as_failed(input_session):
    from plaxis_3d_mcp.helper import ops_calc
    s = input_session
    phase = s.server.model["Phase_2"]
    phase._props["CalculationResult"] = fake().Prop(4)
    row = ops_calc.phase_row(phase)
    assert row["state"] == "failed" and "failed soft" in row["state_detail"]
    assert ops_calc.is_failed(4) and not ops_calc.is_failed(0) and not ops_calc.is_failed(1)
    s.handle("set_mode", {"mode": "staged_construction"})
    assert s.handle("project_info", {})["failed_phases"] == ["Phase_2"]


def test_soil_layer_bottom_above_the_base_is_refused(input_session):
    s = input_session
    s.handle("create", {"kind": "borehole", "x": 0, "y": 0})
    s.handle("create", {"kind": "soil_layer", "top": 0, "bottom": -10})
    with pytest.raises(HelperError) as err:
        s.handle("create", {"kind": "soil_layer", "bottom": -5})
    assert err.value.code == "INVALID_ARGUMENT" and "not below" in err.value.message
    first = s.handle("create", {"kind": "soil_layer", "thickness": 0})  # an explicit zero thickness stays allowed
    assert first["object"] == "Soillayer_2"


def test_mode_hint_only_where_mode_matters(input_session):
    from plaxis_3d_mcp.helper import ops_inspect
    layer = fake().Obj("Soillayer_1", "Soillayer")
    assert ops_inspect._mode_dependent(layer, "Soil.Material")
    assert not ops_inspect._mode_dependent(layer, "Head")
    phase = fake().Obj("Phase_1", "Phase")
    assert not ops_inspect._mode_dependent(phase, "Deform.MaxStep")


def test_plaxis_message_forms_count_as_dialogs():
    from plaxis_3d_mcp import windows
    assert windows._looks_like_message("TMessageForm", "Save failure")
    assert windows._looks_like_message("TForm", "Save failure")
    assert not windows._looks_like_message("TForm", "PLAXIS 3D Output SERVER ACTIVE on port 10001")
    assert not windows._looks_like_message("TPanel", "Model explorer")


def test_save_blocked_while_output_holds_the_project(mcp_server):
    server, hub = mcp_server()
    hub.input_file = r"C:\work\model.p3d"
    hub._input_file_stale = False
    hub.output_project_file = r"C:\work\model.p3d"
    hub._output_title = lambda port: "PLAXIS 3D Output - [model - Calculation results, Wall [Phase_1]]"
    assert "close_project" in hub.save_blocked_by_output(None)
    hub._output_title = lambda port: "PLAXIS 3D Output - [Other - Calculation results, Wall [Phase_1]]"
    assert hub.save_blocked_by_output(None) is None and hub.output_project_file is None


# -- fifth round (consistency) ----------------------------------------------------------------------------------

def test_list_phases_failed_soft_shape(input_session):
    s = input_session
    s.server.model["Phase_2"]._props["CalculationResult"] = fake().Prop(4)
    s.handle("set_mode", {"mode": "staged_construction"})
    row = [r for r in s.handle("list_phases", {})["phases"] if r["name"] == "Phase_2"][0]
    assert row["status"] == "failed" and "failed soft" in row["state_detail"]


def test_log_text_from_plaxis_message():
    from plaxis_3d_mcp.helper import ops_calc
    row = {"log_info": {"code": 111, "text": "PLAXIS code 111"}, "log": {"ErrorMsg": "Soil body collapses."}}
    ops_calc._log_text(row)
    assert row["log_info"]["text"] == "Soil body collapses."


def test_output_view_drops_the_plot_kind():
    from plaxis_3d_mcp.hub import output_view
    view = output_view("PLAXIS 3D Output - [T4 - Calculation results, Plate, Excavate -3 [Phase_2]]")
    assert view["phase_identification"] == "Excavate -3" and view["phase_shown"] == "Phase_2"
    assert output_view("X - [T4 - Calculation results, Dig, stage 2 [Phase_2]]")["phase_identification"] == "Dig, stage 2"


def test_set_values_on_a_missing_object_hints_at_the_mode(input_session):
    s = input_session
    out = s.handle("set_values", {"changes": [{"path": "Borehole_7", "property": "Head", "value": -2}]})
    assert out["failed"] == 1 and "set_mode" in out["results"][0]["hint"]


# -- sixth round (fresh pit model) ----------------------------------------------------------------------------

def test_enum_text_prefers_plaxis_own_table(monkeypatch):
    class Value:
        value = 1
        _guid = "g-conditions"
        def strvalue(self):
            return "hydrostatic"  # plxscripting's class cached for another object
    class Conn:
        def request_enumeration(self, guid):
            return {"queries": {guid: {"enumvalues": {"globallevel": 0, "customlevel": 1, "head": 2}}}}
    class Server:
        connection = Conn()
    value = Value()
    value._server = Server()
    v._ENUM_TABLES.clear()
    assert v.enum_text(value) == "customlevel"


def test_rinter_sets_manual_interface_strength(input_session):
    s = input_session
    out = s.handle("create", {"kind": "material", "material_type": "soil",
                              "properties": {"Identification": "Sand", "Rinter": 0.67}})
    material = s.server.model[out["created"][0]]
    assert material.InterfaceStrengthDetermination.value == "Manual" and material.Rinter.value == 0.67


def test_set_values_phase_on_a_plain_property_is_set_once(input_session):
    s = input_session
    s.handle("set_mode", {"mode": "staged_construction"})
    out = s.handle("set_values", {"phase": "Phase_1",
                                  "changes": [{"path": "Phase_1", "property": "Deform.MaxSteps", "value": 500}]})
    assert out["failed"] == 0 and "phase_ignored" in out["results"][0]
    assert s.server.model["Phase_1"].Deform.MaxSteps.value == 500


def test_set_active_falls_back_to_one_by_one(input_session, monkeypatch):
    s = input_session
    s.handle("set_mode", {"mode": "staged_construction"})
    real = s.g.activate
    def picky(items, phases):
        if len(items) > 1:
            raise fake().PlxScriptingError("Unsuccessful command:\nInvalid parameters")
        return real(items, phases)
    monkeypatch.setattr(type(s.g), "activate", lambda self, items, phases: picky(items, phases), raising=False)
    names = ["Plate_1_1", "Soil_1_1"]
    out = s.handle("set_active", {"objects": names, "phases": ["Phase_1"]})
    assert "refused" not in out and len(out["objects"]) == 2


def test_no_mode_hint_for_a_missing_material(input_session):
    s = input_session
    out = s.handle("set_values", {"changes": [{"path": "NoSuchMat", "property": "phi", "value": 30}]})
    assert "hint" not in out["results"][0]


# -- seventh round (reply texts) ----------------------------------------------------------------------------

def test_dotted_phase_setting_read_with_phases_says_not_staged(input_session):
    s = input_session
    s.handle("set_mode", {"mode": "staged_construction"})
    out = s.handle("read_values", {"paths": ["Phase_1"], "properties": ["Deform.MaxSteps"],
                                   "phases": ["Phase_1"]})
    assert "no value per phase" in out["rows"][0]["values"]["Deform.MaxSteps"]["error"]


def test_set_active_refused_object_has_no_geometry_note(input_session, monkeypatch):
    s = input_session
    s.handle("set_mode", {"mode": "staged_construction"})
    real = s.g.activate
    def picky(items, phases):
        if any(getattr(i, "Name", None) is not None and i.Name.value == "SoilMat_1" for i in items):
            raise fake().PlxScriptingError("Unsuccessful command:\nInvalid parameters")
        return real(items, phases)
    monkeypatch.setattr(type(s.g), "activate", lambda self, items, phases: picky(items, phases), raising=False)
    out = s.handle("set_active", {"objects": ["Plate_1_1", "SoilMat_1"], "phases": ["Phase_1"]})
    row = [r for r in out["objects"] if r["object"] == "SoilMat_1"][0]
    assert "note" not in row and "refused" in row and "SoilMat_1" in out["refused"]


# -- eighth round (notes) ---------------------------------------------------------------------------------------

def test_staged_edit_on_a_calculated_phase_asks_for_recalculation(input_session):
    s = input_session
    s.handle("set_mode", {"mode": "staged_construction"})
    out = s.handle("set_active", {"objects": ["Plate_1_1"], "phases": ["Phase_1"], "active": False})
    assert "Phase_1" in out["recalculate_note"]
    edit = s.handle("set_values", {"phase": "Phase_1",
                                   "changes": [{"path": "Plate_1_1", "property": "Active", "value": True}]})
    assert "Phase_1" in edit["recalculate_note"]
    uncalculated = s.handle("set_active", {"objects": ["Plate_1_1"], "phases": ["Phase_2"]})
    assert "recalculate_note" not in uncalculated


def test_calculation_log_failed_lists_refused_phases(input_session):
    s = input_session
    s.handle("set_mode", {"mode": "staged_construction"})
    s.state["refused_phases"] = ["Phase_1"]
    names = [r["phase"] for r in s.handle("calculation_log", {"phases": "failed"})["phases"]]
    assert "Phase_1" in names
