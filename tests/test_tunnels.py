"""Tunnels: the circle cut at an invert chord, slice boundaries along the trajectory, which staged object belongs
to which slice or face, slice selections, and the tunnel tools' argument checks (the fake PLAXIS has no tunnel
designer; the tools were checked live in PLAXIS 3D 2025.1)."""

import math

import pytest

from plaxis_3d_mcp.helper import ops_inspect, ops_tunnel
from plaxis_3d_mcp.helper.errors import HelperError


def test_circle_is_cut_where_an_invert_chord_meets_it():
    arcs, subs = ops_tunnel.circle_arcs(3.45, [{"chord_height": 0.745}])
    # a typical segmental-lining case: arcs of 38.366 and 141.634 degrees, chord from -2.14137 to +2.14137 at 0.745 m
    assert [round(a, 3) for a in arcs] == [38.366, 141.634, 141.634, 38.366]
    assert abs(sum(arcs) - 360) < 1e-9
    (chord,) = subs
    assert chord["offset"][1] == 0.745 and abs(chord["offset"][0] + 2.141372) < 1e-6
    assert abs(chord["length"] - 2 * 2.141372) < 1e-5 and chord["angle"] == 0.0
    # no chord: PLAXIS's own two half circles; a given sub-curve is passed on unchanged
    given = {"type": "line", "offset": [0, 1], "length": 2}
    assert ops_tunnel.circle_arcs(3.0, [given]) == ([180.0, 180.0], [given])
    with pytest.raises(HelperError):
        ops_tunnel.circle_arcs(3.0, [{"chord_height": 7.0}])


def test_slice_boundaries_follow_the_slicing_of_each_segment():
    desc = {"trajectory": {"segments": [{"length": 40}, {"length": 25}]},
            "slicing": [{"segment": 0, "method": "length", "number_of_slices": 4, "slice_length": 10},
                        {"segment": 1, "method": "number", "number_of_slices": 5}]}
    assert ops_tunnel.boundaries(desc) == [0.0, 10.0, 20.0, 30.0, 40.0, 45.0, 50.0, 55.0, 60.0, 65.0]
    # a slice length that does not divide the segment: the last slice is shorter
    desc = {"trajectory": {"segments": [{"length": 25}]},
            "slicing": [{"segment": 0, "method": "length", "number_of_slices": 3, "slice_length": 10}]}
    assert ops_tunnel.boundaries(desc) == [0.0, 10.0, 20.0, 25.0]
    assert ops_tunnel.boundaries({"trajectory": {"segments": [{"length": 12}]}}) == [0.0, 12.0]


def test_slices_and_ranges_are_read_and_checked():
    assert ops_tunnel._slices_wanted([0, "2-4", "6"], 8, "excavate") == [0, 2, 3, 4, 6]
    assert ops_tunnel._slices_wanted("all", 3, "lining") == [0, 1, 2]
    assert ops_tunnel._slices_wanted(None, 3, "lining") == []
    with pytest.raises(HelperError):
        ops_tunnel._slices_wanted([5], 4, "excavate")
    with pytest.raises(HelperError):
        ops_tunnel._slices_wanted(["first"], 4, "excavate")
    with pytest.raises(HelperError) as caught:
        ops_tunnel._slices_wanted(["3-1"], 4, "excavate")
    assert "backwards" in caught.value.message


def test_direction_is_horizontal():
    assert ops_tunnel._direction("-x") == (-1.0, 0.0, 0.0)
    d = ops_tunnel._direction([1, 1])
    assert abs(d[0] - math.sqrt(0.5)) < 1e-12 and d[2] == 0.0
    # the cross-section's first axis is to the right looking along the tunnel, the second up
    assert ops_tunnel._cross((0.0, 1.0, 0.0), (0.0, 0.0, 1.0)) == (1.0, 0.0, 0.0)
    with pytest.raises(HelperError):
        ops_tunnel._direction([0, 0, 1])
    with pytest.raises(HelperError):
        ops_tunnel._direction("north")


def test_staged_objects_are_placed_in_slices_and_faces(monkeypatch):
    from plxscripting.easy import Obj
    boxes = {}

    def item(name, box):
        boxes[name] = dict(zip(("xmin", "xmax", "ymin", "ymax", "zmin", "zmax"), box))
        return Obj(name, "Staged")

    staged = {
        "soil": [item("Soil_1_Soil_6_1", (-3, 3, 0, 10, -10.75, -4.6)),
                 item("Soil_1_Soil_10_1", (-2, 2, 0, 10, -11.5, -10.75)),
                 item("Soil_1_Soil_7_1", (-3, 3, 10, 20, -10.75, -4.6))],
        "plate": [item("Plate_1_1", (-3, 3, 0, 10, -11.5, -4.6)), item("Plate_2_1", (-3, 3, 10, 20, -11.5, -4.6))],
        "surface_load": [item("SurfaceLoad_1_1", (-3, 3, 0, 0, -11.5, -4.6)),
                         item("SurfaceLoad_2_1", (-3, 3, 10, 10, -11.5, -4.6)),
                         item("SurfaceLoad_3_1", (-3, 3, 20, 20, -11.5, -4.6))],
        "water_conditions": [Obj("WaterConditions_1_WaterConditions_10_1", "Staged")],
    }
    monkeypatch.setattr(ops_inspect, "bounding_box", lambda obj: boxes.get(obj.Name.value))
    desc = {"origin": [0, 0, -11.5], "trajectory": {"axis1": [0, 1, 0], "segments": [{"length": 20}]},
            "slicing": [{"segment": 0, "method": "length", "number_of_slices": 2, "slice_length": 10}]}
    slices, faces, unplaced = ops_tunnel.slice_map(None, desc, staged)
    assert [(s["from"], s["to"]) for s in slices] == [(0.0, 10.0), (10.0, 20.0)]
    assert slices[0]["soil"] == ["Soil_1_Soil_6_1", "Soil_1_Soil_10_1"] and slices[1]["soil"] == ["Soil_1_Soil_7_1"]
    assert slices[0]["plate"] == ["Plate_1_1"] and slices[1]["plate"] == ["Plate_2_1"]
    assert slices[0]["output_plates"] == ["Plate_1"]  # the names get_results takes
    assert ops_tunnel.output_names(["Plate_10_2", "Plate_9_1", "Plate_9_3", "Plate_10_1"]) == ["Plate_9", "Plate_10"]
    # heights above the slice's invert tell the invert slab from the soil above it
    assert slices[0]["soil_levels"] == {"Soil_1_Soil_6_1": [0.75, 6.9], "Soil_1_Soil_10_1": [0.0, 0.75]}
    assert slices[0]["water_conditions"] == ["WaterConditions_1_WaterConditions_10_1"]
    # a surface load with no length along the tunnel is a face load, on the boundary it lies on
    assert [(f["face"], f["face_load"]) for f in faces] == [(0, ["SurfaceLoad_1_1"]), (1, ["SurfaceLoad_2_1"]),
                                                           (2, ["SurfaceLoad_3_1"])]
    assert unplaced == []


def test_tunnel_tools_check_their_arguments(input_session):
    s = input_session
    out = s.handle("describe_tunnels", {})
    assert out["count"] == 0 and out["note"] == "The model has no tunnels."
    with pytest.raises(HelperError) as caught:
        s.handle("create_tunnel", {"origin": [0, 0, -10], "length": 20})
    assert caught.value.code == "INVALID_ARGUMENT" and "shape" in caught.value.message
    with pytest.raises(HelperError) as caught:
        s.handle("create_tunnel", {"origin": [0, 0, -10], "shape": {"circular": 3}})
    assert "length" in caught.value.message
    with pytest.raises(HelperError) as caught:
        s.handle("create_tunnel", {"centre": [0, 0, -10], "shape": {"segments": []}, "length": 5})
    assert "circular" in caught.value.message
    with pytest.raises(HelperError) as caught:
        s.handle("create_tunnel", {"origin": [0, 0, -10], "shape": {"circular": 3}, "length": 5,
                                   "direction": [0, 0, 1]})
    assert "horizontal" in caught.value.message


def test_generate_and_stage_name_the_tunnels_there_are(input_session):
    s = input_session
    assert s.handle("generate_tunnel", {})["generated"] == []
    with pytest.raises(HelperError) as caught:
        s.handle("generate_tunnel", {"names": ["T1"]})
    assert caught.value.code == "NOT_FOUND"
    with pytest.raises(HelperError) as caught:
        s.handle("stage_tunnel", {"tunnel": "T1"})
    assert caught.value.code == "INVALID_ARGUMENT"
    with pytest.raises(HelperError) as caught:
        s.handle("stage_tunnel", {"tunnel": "T1", "phase": "Phase_1"})
    assert caught.value.code == "NOT_FOUND"


def test_stations_follow_a_grade_and_a_diagonal(monkeypatch):
    from plxscripting.easy import Obj
    boxes = {}

    def item(name, box):
        boxes[name] = dict(zip(("xmin", "xmax", "ymin", "ymax", "zmin", "zmax"), box))
        return Obj(name, "Staged")

    monkeypatch.setattr(ops_inspect, "bounding_box", lambda obj: boxes.get(obj.Name.value))
    # 3 degrees up along +y, 2 x 20 m in 5 m slices: the end face is 40 m along the path, 39.945 m in plan
    c, s3 = math.cos(math.radians(3)), math.sin(math.radians(3))
    end_y, end_z = 40 * c, -15 + 40 * s3
    staged = {"surface_load": [item("SurfaceLoad_9_1", (-3, 3, end_y, end_y, end_z, end_z + 6)),
                               item("SurfaceLoad_1_1", (-3, 3, 0, 0, -15, -9))],
              "soil": [item("Soil_1", (-3, 3, 0, 5 * c, -15 + 0.745, -15 + 6 + 5 * s3)),
                       item("Soil_2", (-2, 2, 0, 5 * c, -15, -15 + 0.745 + 5 * s3))]}
    desc = {"origin": [0, 0, -15], "trajectory": {"axis1": [0, 1, 0], "segments": [
        {"type": "line", "length": 20, "start_angle": 3}, {"type": "line", "length": 20, "start_angle": 3}]},
        "slicing": [{"segment": 0, "method": "length", "number_of_slices": 4, "slice_length": 5},
                    {"segment": 1, "method": "length", "number_of_slices": 4, "slice_length": 5}]}
    slices, faces, _ = ops_tunnel.slice_map(None, desc, staged)
    assert [(f["face"], f["face_load"]) for f in faces] == [(0, ["SurfaceLoad_1_1"]), (8, ["SurfaceLoad_9_1"])]
    # heights above the invert of the section, not of the sloping box
    assert slices[0]["soil_levels"] == {"Soil_1": [0.745, 6.0], "Soil_2": [0.0, 0.745]}
    # a diagonal drive: a face plane's box spreads along the drive, its centre still lies on the boundary
    boxes.clear()
    h = 3 * math.sqrt(0.5)
    staged = {"surface_load": [item("F", (10 * math.sqrt(0.5) - h, 10 * math.sqrt(0.5) + h,
                                          10 * math.sqrt(0.5) - h, 10 * math.sqrt(0.5) + h, -15, -9)),
                               item("L", (-h, 5 * math.sqrt(0.5) + h, -h, 5 * math.sqrt(0.5) + h, -15, -9))]}
    desc = {"origin": [0, 0, -15], "trajectory": {"axis1": [math.sqrt(0.5), math.sqrt(0.5), 0],
                                                  "segments": [{"type": "line", "length": 10}]},
            "slicing": [{"segment": 0, "method": "length", "number_of_slices": 2, "slice_length": 5}]}
    slices, faces, _ = ops_tunnel.slice_map(None, desc, staged)
    assert faces == [{"face": 2, "station": 10.0, "face_load": ["F"]}]
    assert slices[0]["lining_load"] == ["L"]


def test_create_tunnel_checks_before_building(input_session):
    s = input_session
    with pytest.raises(HelperError) as caught:  # a change of grade without an arc
        s.handle("create_tunnel", {"origin": [0, 0, -10], "shape": {"circular": 3},
                                   "trajectory": [{"length": 10, "start_angle": 3}, {"length": 10}]})
    assert "C1" in caught.value.message
    with pytest.raises(HelperError) as caught:
        s.handle("create_tunnel", {"origin": [0, 0, -10], "shape": {"circular": 3, "subcurves": [
            {"chord_height": 0.7}]}, "length": 10, "volumes": {"2": "Concrete"}})
    assert "volumes [2] do not exist" in caught.value.message
    with pytest.raises(HelperError) as caught:
        s.handle("create_tunnel", {"origin": [0, 0, -10], "shape": {"circular": 3}, "length": 10,
                                   "lining": {"surfaces": [1], "plate": "Lining"}})
    assert "whole outline" in caught.value.message
