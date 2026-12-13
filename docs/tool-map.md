# Tool map

Every tool of `plaxis-3d`, what it does in PLAXIS 3D, and the test that covers it. `tests/test_tool_map.py`
checks that every tool the server has is listed once, and that each named test exists.

The tools are the same as in the PLAXIS 2D server (`plaxis-2d`); what differs in 3D is noted in the
**PLAXIS 3D** column.

| Program | Tool | Main arguments | PLAXIS 3D | Test |
|---|---|---|---|---|
| both | status | | both programs at once; why a side does not answer | test_connect_both_and_status |
| both | connect | `target` | | test_connect_both_and_status |
| both | disconnect | `target` | never closes the project | test_new_close_recover_disconnect |
| both | project_info | `target` | mesh state, phases to calculate, unnamed materials | test_read_tools |
| both | open_project | `path`, `target` | `.p3d` with its `.p3dat` folder | test_open_and_save_in_workdir |
| input | new_project | | | test_new_close_recover_disconnect |
| input | save_project | `path`, `wait_seconds` | refuses when the `.p3d`/`.p3dat` files are gone | test_save_in_background_and_cancel |
| both | close_project | `target` | | test_output_side_tools |
| input | recover_project | | | test_new_close_recover_disconnect |
| both | list_phases | `target` | Output: steps and design approach per phase | test_auto_connect_on_first_use |
| both | list_materials | `target` | | test_read_tools |
| input | list_objects | `kind`, `phase`, `x_range`, `y_range`, `z_range`, `mode`, `compact` | 3D kinds (surface, volume, beam, surface_load, water_conditions, model_boundaries ...); boxes from the cut object | test_list_objects_with_window_and_phase |
| both | inspect | `path` | | test_inspect_and_members |
| both | list_members | `path` | | test_read_tools |
| input | read_values | `paths`, `properties`, `phases`, `inherited` | the value that applies per phase (`inherited_from`); `Deformations.BoundaryXMin`, `Water.GlobalWaterLevel`, `Model.MeshOptions`; names matched whatever their case | test_read_values_staged |
| input | set_values | `changes`, `phase` | readback of every write; one failure never stops the rest; parents' pieces; Identification renames followed | test_set_staged_and_plain_values_with_readback |
| input | set_active | `objects`, `phases`, `active` | a parent's pieces read back by name | test_set_active |
| input | create | `kind`, `points` [x, y, z], `on`, `x`, `y`, `thickness`, `top`, `bottom`, `vector`, `material`, `properties` | surfaces, extrusions, surface/line/point features, model_extent, water_level, soil layers by level; structural materials get MaterialType first, soils K0Determination | test_create_geometry_structures_and_materials |
| input | create_phase | `reference_phase`, `position`, `identification` | reports settings PLAXIS did not copy | test_create_insert_and_delete_phases |
| input | delete_phase | `phase`, `reparent_children_to` | | test_create_insert_and_delete_phases |
| input | set_mode | `mode`, `phase` | | test_set_mode_and_current_phase |
| input | copy_staging | `from_phase`, `to_phases`, `kinds`, `objects`, `dry_run` | surface loads, water conditions of cut volumes, model boundaries | test_copy_staging_dry_run_then_copy |
| input | compare_phases | `phase_a`, `phase_b`, `kinds`, `objects` | | test_compare_phases |
| both | run_command | `command`, `path`, `arguments` | | test_run_command |
| input | describe_tunnels | `names`, `phases`, `staged` | tunnel designer objects: cross-section, trajectory, lining, slicing; staged pieces per slice and face, active counts per phase | test_tunnel_tools_check_their_arguments |
| input | create_tunnel | `origin`/`centre`, `shape`, `length`/`trajectory`, `lining`, `face_load`, `volumes`, `slicing` | `tunnel` + cross-section and trajectory axes set explicitly; circle cut at invert chords; `generatetunnel` | test_circle_is_cut_where_an_invert_chord_meets_it |
| input | generate_tunnel | `names`, `regenerate_phases` | `generatetunnel`, `regeneratetunnelphases` | test_generate_and_stage_name_the_tunnels_there_are |
| input | stage_tunnel | `tunnel`, `phase`, `excavate`, `excavate_from`, `lining`, `install`, `contraction`, `face_pressure` | staged soils, water conditions, plates, interfaces, contractions and face loads by slice | test_staged_objects_are_placed_in_slices_and_faces |
| input | generate_mesh | `element_size_factor`, `enhanced_refinement`, `settings` | Coarseness, UseEnhancedRefinements, EMRGlobalScale, EMRMinElementSize, UseSweptMeshing | test_generate_mesh |
| input | calculate | `phases`, `parent_check`, `wait_seconds` | live progress from `data.convd.rrN` | test_calculate_marked_phases_with_logs |
| input | calculation_log | `phases` | `log.dNN` | test_failed_parent_skips_children |
| input | open_results | `phase`, `wait_seconds` | then connects Output | test_m2_tools_end_to_end |
| output | list_result_types | `group`, `contains` | Plate N11 ... M12, Beam N ... M3 | test_result_types |
| output | get_results | `result_types`, `phase(s)`, `objects`, `at` [x, y, z], `along`, `step`, `location` | the whole soil is refused: name a soil cluster or give points | test_results_per_node_with_summary |
| output | list_steps | `phase(s)` | | test_steps |
| output | get_curve | `x`, `y`, `phases`, `point`, `max_points` | more steps than max_points: spread over them | test_curve |
| output | list_structures | `phase`, `kinds`, `names_only` | a job; Output's names (e.g. `Dwallpanel1`) and shape of each | test_structures |
| output | export_results | `kind` (table, structures, anchors), `phases`, `objects` | X, Y, Z columns; envelope with locations | test_export_structures_with_envelope |
| output | list_plots | | | test_plots |
| output | create_plot | `kind` (structure, cross_section, structural_forces), `objects`, `start`, `end`, `through` | 3D section points | test_cross_section_and_view |
| output | export_plot | `plot`, `phase`, `result_type`, `view`, `zoom`, `hide`, `frame` | a job (~10-30 s); camera views | test_m3_tools_end_to_end |
| input | check_model | `check` (phase_chain, design_approach) | | test_phase_chain_check |
| input | factor_links | `design_approach`, `set` | | test_factor_links |
| both | job_status | `job_id`, `wait_seconds` | | test_long_open_returns_a_job_to_follow |
| both | cancel_job | `job_id` | | test_save_in_background_and_cancel |
