"""Fixes ported from the PLAXIS 2D server 0.1.3: marking a phase for calculation retried until it sticks, the last
mesh command from the command log, geometry-command hints, the design-approach check's empty tables and initial
phase."""

import os

from plaxis_3d_mcp.helper import ops_calc, ops_edit, ops_inspect


class _Flag(object):
    def __init__(self):
        self.value = False


class _Phase(object):
    def __init__(self, name, sticks_after):
        self.Name = name
        self.ShouldCalculate = _Flag()
        self.tries = 0
        self.sticks_after = sticks_after

    def setproperties(self, name, value):
        self.tries += 1


class _G(object):
    def __init__(self, phase):
        self.phase = phase
        setattr(self, phase.Name, phase)

    def set(self, prop, value):
        self.phase.tries += 1
        if self.phase.tries == 1:
            raise RuntimeError("GUID does not refer to object in registry")
        if self.phase.tries >= self.phase.sticks_after:
            self.phase.ShouldCalculate = value  # reads back as a plain boolean once it sticks


def test_marking_a_phase_is_retried_until_it_sticks():
    phase = _Phase("Phase_3", sticks_after=3)
    assert ops_edit.set_should_calculate(_G(phase), phase) is None
    assert phase.ShouldCalculate is True and phase.tries == 3


def test_marking_that_never_sticks_is_reported():
    phase = _Phase("Phase_3", sticks_after=99)
    problem = ops_edit.set_should_calculate(_G(phase), phase)
    assert problem and "false" in problem


def test_last_mesh_reads_the_command_log(tmp_path, monkeypatch):
    project = tmp_path / "model.p3d"
    project.write_text("")
    folder = tmp_path / "model.p3dat"
    folder.mkdir()
    (folder / "data.success.p3dlog").write_text(
        'gotomesh\n_mesh "Coarseness" 0.035 "UseEnhancedRefinements" True "EMRGlobalScale" 1.2\ngotostages\nmesh\n')
    monkeypatch.setattr(ops_calc.v, "get", lambda obj, name, default=None:
                        str(project) if name == "Filename" else object())
    monkeypatch.setattr(ops_calc.v, "plain", lambda x: x)
    found = ops_calc.last_mesh(object())
    assert found["element_size_factor"] == 0.035 and found["enhanced_refinement"] is True
    assert found["settings"]["EMRGlobalScale"] == 1.2 and found["last_command"] == "mesh"


def test_piece_names_are_told_apart_from_geometry_names():
    assert ops_inspect.piece_base("Surface_3_1") == "Surface_3"
    assert ops_inspect.piece_base("FBC94_1") == "FBC94"
    for name in ("Surface_3", "Volume_12", "Soil_1_2", "Line_4"):
        assert ops_inspect.piece_base(name) is None
    hint = ops_edit._geometry_hint({"arguments": [{"ref": "Surface_3_1"}, [0, 0, 1]]})
    assert "Surface_3_1 (perhaps a piece of Surface_3)" in hint and "structures" in hint


def test_shared_pieces_belong_to_each_feature():
    assert ops_edit.is_piece_of("FBC107_FBChalf_1", "FBC107") and ops_edit.is_piece_of("FBC107_FBChalf_1", "FBChalf")
    assert ops_edit.is_piece_of("Plate_1_2", "Plate_1")
    assert not ops_edit.is_piece_of("Surface_3_4_1", "Surface_3") and not ops_edit.is_piece_of("FBC1_1", "FBC107")
    assert ops_inspect.piece_base("BoreholeVolume_2") is None


def test_a_name_continuing_the_parents_is_a_piece_only_when_the_rest_is_a_feature():
    features = {"Pl", "Pl_North", "FBC107", "FBChalf"}
    exists = features.__contains__
    assert not ops_edit.is_piece_of("Pl_North_1", "Pl", exists)
    assert ops_edit.is_piece_of("Pl_North_1", "Pl_North", exists)
    assert ops_edit.is_piece_of("FBC107_FBChalf_1", "FBChalf", exists)
    assert ops_edit.is_piece_of("Wall_2ndWall_1", "Wall", {"Wall", "2ndWall"}.__contains__)


def test_objects_filter_takes_a_parent_for_its_pieces():
    class _Item(object):
        def __init__(self, name):
            self.Name = name
    matched = set()
    pieces = {"FBC107_FBChalf_1": ["FBChalf"]}  # as _pieces_asked gives it from PLAXIS's links
    picked = [n for n in ("FBC107_1", "FBC107_FBChalf_1", "FBC103_1")
              if ops_edit._wanted_object(_Item(n), {"FBChalf", "Nothing"}, pieces, matched)]
    assert picked == ["FBC107_FBChalf_1"]
    assert ops_edit._unmatched({"FBChalf", "Nothing"}, matched)["objects_not_found"] == ["Nothing"]


class _Cut(object):
    def __init__(self, name):
        self.Name = name


class _Feature(object):
    def __init__(self, name, parent, type_name, props=("Active", "Material")):
        self.Name, self.Parent, self.TypeName = name, parent, type_name
        for prop in props:
            setattr(self, prop, None)


def test_pieces_follow_plaxis_links_not_names():
    cut_a, cut_b, cut_c = _Cut("Polygon_1_1"), _Cut("Polygon_1_2"), _Cut("Polygon_2_1")
    pl = _Feature("Pl", [cut_b, cut_a], "SourceFeature")
    pieces = [_Feature("Pl_1", cut_a, "StagedFeature"), _Feature("Pl_North_1", cut_b, "StagedFeature"),
              _Feature("North_1", cut_c, "StagedFeature"),
              _Feature("FBC_1", cut_a, "StagedFeature", ("Active", "Behaviour", "Distribution"))]

    class _G(object):
        Plates = pieces[:3]
        SurfaceGroundwaterFlowBCs = pieces[3:]
    found = [p.Name for p in ops_edit.staged_pieces(_G(), pl)]
    assert found == ["Pl_North_1", "Pl_1"]  # in the parent's order; the flow boundary on the same cut is not one
    assert ops_edit.staged_pieces(_G(), pieces[0]) == []  # a piece is not a parent


def _interface_model(positive_name="PositiveInterface_1"):
    cut = _Cut("Surface_1_1")
    props = ("Active", "Permeable")
    pos = _Feature(positive_name, [cut], "SourceFeature", props)
    neg = _Feature("NegativeInterface_1", [cut], "SourceFeature", props)
    pieces = [_Feature("PositiveInterface_1_1", cut, "StagedFeature", props),
              _Feature("NegativeInterface_1_1", cut, "StagedFeature", props)]

    class _G(object):
        Interfaces = pieces
    g = _G()
    for item in [pos, neg] + pieces:
        setattr(g, item.Name, item)
    return g, pos, neg


def test_positive_and_negative_interfaces_on_one_surface_keep_their_own_pieces():
    ops_edit.clear_piece_index()
    g, pos, neg = _interface_model()
    assert [p.Name for p in ops_edit.staged_pieces(g, pos)] == ["PositiveInterface_1_1"]
    assert [p.Name for p in ops_edit.staged_pieces(g, neg)] == ["NegativeInterface_1_1"]


def test_renamed_interfaces_that_cannot_be_told_apart_are_reported_not_guessed():
    ops_edit.clear_piece_index()
    g, pos, neg = _interface_model("IP")  # both renamed; pieces keep their old names; no values tell them apart
    neg.Name = "INX"
    delattr(g, "NegativeInterface_1")
    g.INX = neg
    assert len(ops_edit.staged_pieces(g, pos)) == 2
    assert sorted(ops_edit.ambiguous_pieces(pos)) == ["NegativeInterface_1_1", "PositiveInterface_1_1"]
    g, pos, neg = _interface_model()
    ops_edit.staged_pieces(g, pos)
    assert ops_edit.ambiguous_pieces(pos) == []


def test_every_split_of_a_shared_piece_name_is_offered():
    exists = {"North_Pl", "North", "Pl_North"}.__contains__
    assert ops_edit._owner_splits("North_Pl_North", exists) == [["North_Pl", "North"], ["North", "Pl_North"]]
    assert ops_edit._owner_splits("Pl", exists) == []


def test_a_soil_named_for_its_water_conditions_is_not_reported_missing(monkeypatch):
    from plaxis_3d_mcp.helper import ops_inspect as inspect
    soil, water = _Cut("Soil_5_1"), _Cut("WaterConditions_5_1")
    monkeypatch.setattr(inspect, "soil_water", lambda g: [(None, soil, water)])
    names, matched = {"Soil_5"}, set()
    added = ops_edit._with_water(object(), names, [("water_conditions", (), ())], {"Soil_5_1": ["Soil_5"]}, matched)
    assert added == {"Soil_5_1": "WaterConditions_5_1"} and matched == {"Soil_5"}
    assert ops_edit._unmatched({"Soil_5"}, matched) == {}


def test_a_command_name_is_not_taken_for_an_object():
    import pytest
    from plaxis_3d_mcp.helper import values
    from plaxis_3d_mcp.helper.errors import HelperError

    class _Root(object):
        Plate_1 = _Cut("Plate_1")

        def echo(self):
            return None
    for path in ("echo", "Echo"):
        with pytest.raises(HelperError) as caught:
            values.resolve(_Root(), path)
        assert caught.value.code == "NOT_FOUND"
    assert values.resolve(_Root(), "Plate_1").Name == "Plate_1"


def test_a_renamed_name_not_found_gets_a_hint():
    ops_edit.forget_renames()
    g = object()
    ops_edit.note_rename(g, "TT", "FBC98")
    ops_edit.note_rename(g, "FBC98", "FBC94")
    ops_edit.note_rename(g, "FBC94", "TT")  # TT was only a temporary name
    assert "set_mode structures" in ops_edit.lag_hint(g, "The model has no 'FBC94'.")
    assert ops_edit.lag_hint(g, "The model has no 'TT'.") is None
    assert ops_edit.lag_hint(g, "The model has no 'Other'.") is None


def test_a_name_passed_between_features_is_warned_about():
    ops_edit.forget_renames()
    g = object()
    assert ops_edit.note_rename(g, "Q", "IntXneg") is None
    assert "another feature's name" in ops_edit.note_rename(g, "IntXneg", "IntXpos")
    assert "another feature's name" in ops_edit.note_rename(g, "IntXpos", "Q")
    assert ops_edit.note_rename(g, "Fresh", "IntXpos") is None


def test_taking_back_its_own_name_is_no_warning():
    ops_edit.forget_renames()
    g = object()
    assert ops_edit.note_rename(g, "Z1", "FBC103") is None
    assert ops_edit.note_rename(g, "Z2", "Z1") is None
    assert ops_edit.note_rename(g, "FBC103", "Z2") is None  # the same feature, two renames later


def test_a_renamed_partner_with_the_same_values_is_reported_not_guessed():
    # PLAXIS may or may not have followed the rename (seen live both ways): names prove nothing once a piece's
    # name has no feature, and equal values cannot tell the pieces apart
    ops_edit.clear_piece_index()
    ops_edit.forget_renames()
    g, pos, neg = _interface_model()
    neg.Name = "NewNeg"  # renamed: its piece keeps the name NegativeInterface_1_1
    delattr(g, "NegativeInterface_1")
    g.NewNeg = neg
    assert len(ops_edit.staged_pieces(g, pos)) == 2 and ops_edit.ambiguous_pieces(pos)
