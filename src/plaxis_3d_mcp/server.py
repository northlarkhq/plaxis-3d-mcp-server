"""The MCP server "plaxis-3d": one set of tools for PLAXIS 3D Input and Output."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

import anyio
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations

from .helper_client import HelperFailure
from .hub import Hub
from .paths import PathRefused

Target = Literal["input", "output"]
Targets = Literal["both", "input", "output"]

INSTRUCTIONS = """\
Tools for PLAXIS 3D (unofficial). One server drives both programs: PLAXIS 3D Input (the model: geometry,
materials, phases, calculation) and PLAXIS 3D Output (the results). Tools that exist on both take
target="input" or "output". Connecting happens on first use; `status` shows both sides.
Coordinates are always [x, y, z] (z up). Relative paths are inside the working directory, and files are written
only there or in the folder of a project opened through this server. Long work (open, save, mesh, calculate,
listing structures, batch exports, plot exports) runs as a job: the tool waits up to wait_seconds, then returns
a job_id to follow with job_status. 3D models are large: Output loads each phase on its first read (10-20 s), so
read results per structure or soil cluster, not the whole soil body.
Staged values are read per phase (PLAXIS 3D answers with the value that applies there); a phase inherits from
its PreviousPhase what it does not change.
"""

READ = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False)
DESTRUCTIVE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False)


def _fail(exc: HelperFailure) -> ToolError:
    return ToolError(f"{exc.code}: {exc.message}")


async def _run(func, *args) -> Any:  # noqa: C901
    try:
        return await anyio.to_thread.run_sync(func, *args)
    except HelperFailure as exc:
        raise _fail(exc) from None
    except PathRefused as exc:
        raise ToolError(f"PATH_REFUSED: {exc}") from None


def _checked(func, *args):
    """A path check done before calling PLAXIS, as a tool error."""
    try:
        return func(*args)
    except PathRefused as exc:
        raise ToolError(f"PATH_REFUSED: {exc}") from None


def _job_outcome(view: Any) -> Any:
    """A failed job is a tool error; done, cancelled or still running is a result."""
    if isinstance(view, dict) and view.get("state") == "failed":
        error = view.get("error") or {}
        raise ToolError(f"{error.get('code', 'JOB_FAILED')}: {error.get('message', 'The job failed.')} "
                        f"(job {view.get('job_id')})")
    return view


def _args(**values: Any) -> dict:
    return {key: value for key, value in values.items() if value is not None}


def build_server(hub: Hub) -> FastMCP:
    mcp = FastMCP("plaxis-3d", instructions=INSTRUCTIONS)
    ws = hub.workspace

    # -- connection -----------------------------------------------------------------------------

    @mcp.tool(annotations=READ)
    async def status() -> dict:
        """Both programs at a glance: settings (port, whether a password is set), connection, program name and
        version, any running job, PLAXIS's Python, the working directory. Never shows passwords."""
        return await _run(hub.status)

    @mcp.tool(annotations=WRITE)
    async def connect(target: Targets = "both") -> dict:
        """Connect to PLAXIS Input, Output or both with the ports and passwords from the extension settings.
        Results are per program: one failing does not stop the other. Tools also connect by themselves on first
        use, so call this mainly to check the setup or after restarting PLAXIS. A failure explains the cause
        (program not running, scripting server off, wrong port, wrong password, dialog open)."""
        return await _run(hub.connect, target)

    @mcp.tool(annotations=WRITE)
    async def disconnect(target: Targets = "both") -> dict:
        """Drop the connection to Input, Output or both. The project stays open in PLAXIS."""
        return await _run(hub.disconnect, target)

    # -- project ------------------------------------------------------------------------------------

    @mcp.tool(annotations=READ)
    async def project_info(target: Target = "input") -> dict:
        """The open project: file, title, company, description, units, mesh, last_mesh (the last mesh command in
        the saved project's command log), phases (Input); in Output the
        project's name and the phase on display (from Output's window title) and the number of phases."""
        def info() -> dict:
            out = hub.call(target, "project_info", {})
            if target == "output" and hub._output_title:
                from .hub import output_view
                out.update(output_view(hub._output_title(hub.settings.output.port)))
            return out
        return await _run(info)

    @mcp.tool(annotations=DESTRUCTIVE)
    async def open_project(path: str, target: Target = "input", wait_seconds: float = 45) -> dict:
        """Open a .p3d project in Input (to model) or in Output (to read its results). A relative path is in
        the working directory. Unsaved changes in the program are lost (replaced_note names the project closed, or
        says it was reopened; a converted copy from another PLAXIS version is reported). Runs as a job (a large 3D
        project can take a minute or more)."""
        file = _checked(ws.project_file, path)
        if not file.is_file():
            raise ToolError(f"NOT_FOUND: no project at {file}.")
        ws.remember_project(file)
        result = _job_outcome(await _run(hub.run_job, target, "open_project", {"path": str(file)}, wait_seconds))
        if isinstance(result, dict) and result.get("state") == "done":
            if target == "output":
                hub.mark_output_opened()
            else:
                hub.input_file = str(file)
        return result

    @mcp.tool(annotations=DESTRUCTIVE)
    async def new_project() -> dict:
        """Start a new, empty project in PLAXIS Input. Unsaved changes to the open project are lost."""
        return await _run(hub.call, "input", "new_project", {})

    @mcp.tool(annotations=WRITE)
    async def save_project(path: str | None = None, wait_seconds: float = 30) -> dict:
        """Save the Input project: in place, or as `path` (inside the working directory or the project's own
        folder). Checks that the file was really written; PLAXIS Output holding the results open can make a
        save incomplete. Refused (SAVE_BLOCKED) while Output has the same project open through open_project
        target output: PLAXIS would stop on a "Save failure" dialog; close it in Output first. Runs as a job."""
        args = {}
        if path:
            file = _checked(lambda: ws.check_writable(ws.project_file(path)))
            file.parent.mkdir(parents=True, exist_ok=True)
            args["path"] = str(file)
        blocked = await _run(hub.save_blocked_by_output, args.get("path"))
        if isinstance(blocked, str):
            raise ToolError(f"SAVE_BLOCKED: {blocked}")
        result = _job_outcome(await _run(hub.run_job, "input", "save_project", args, wait_seconds))
        saved = (result.get("result") or {}).get("saved") if isinstance(result, dict) else None
        if saved:
            ws.remember_project(saved)
        return result

    @mcp.tool(annotations=DESTRUCTIVE)
    async def close_project(target: Target = "input") -> dict:
        """Close the project in Input or Output. Unsaved changes in Input are lost: save first."""
        result = await _run(hub.call, target, "close_project", {})
        if target in ("output", "both"):
            hub.output_project_file = None
        return result

    @mcp.tool(annotations=WRITE)
    async def recover_project() -> dict:
        """Recover the Input project from PLAXIS's automatic recovery copy (after a crash). With unsaved changes
        in the open project PLAXIS asks in a dialog first (Save / Do not save / Cancel), which blocks Input until
        someone answers it: save or close the project before calling this."""
        return await _run(hub.call, "input", "recover_project", {})

    # -- reading the model ------------------------------------------------------------------------

    @mcp.tool(annotations=READ)
    async def list_phases(target: Target = "input") -> dict:
        """The phases in order. Input: name, identification, parent (previous_phase), calculation status,
        should_calculate, design approach. Output: steps and whether results exist."""
        return await _run(hub.call, target, "list_phases", {})

    @mcp.tool(annotations=READ)
    async def list_materials(target: Target = "input") -> dict:
        """All material sets (soil, plate, beam, embedded beam, anchor, geogrid, cable...) with type, model and
        drainage."""
        return await _run(hub.call, target, "list_materials", {})

    @mcp.tool(annotations=READ)
    async def list_objects(kind: str, target: Target = "input", phase: str | None = None,
                           x_range: list[float] | None = None, y_range: list[float] | None = None,
                           z_range: list[float] | None = None,
                           mode: Literal["inside", "intersects"] = "inside", offset: int = 0, limit: int = 200,
                           compact: bool = False) -> dict:
        """Objects of one kind with their 3D bounding box (xmin..zmax). Kinds: geometry (point, line, polycurve,
        surface, volume, borehole, soil_layer, tunnel; soil and structures modes only), soil, plate, beam,
        embedded_beam, anchor, cable, geogrid, interface, surface_load, line_load, point_load,
        surface_displacement, line_displacement, point_displacement, contraction, volume_strain, flow_bc, well,
        drain, water_level, water_conditions, model_boundaries (Deformations and GroundwaterFlow fixities),
        model_water (the global water level). With `phase`, also their staged values there (Active, Material,
        Conditions, Distribution and the load values it uses...). x_range/y_range/z_range [min, max] keep objects
        inside (or crossing) a box. Paged; compact=true skips boxes (faster on big models)."""
        return await _run(hub.call, target, "list_objects",
                          _args(kind=kind, phase=phase, x_range=x_range, y_range=y_range, z_range=z_range, mode=mode,
                                offset=offset, limit=limit, compact=compact))

    @mcp.tool(annotations=READ)
    async def inspect(path: str = "", target: Target = "input", limit: int = 80) -> dict:
        """Any object by its path (e.g. "Phase_3", "Phase_3.Deform", "Plate_1_1", "Deformations", "SoilMat_1"): its
        type and readable property values, and which properties are staged (per phase: read those with
        read_values and phases). Empty path = the model itself."""
        return await _run(hub.call, target, "inspect", {"path": path, "limit": limit})

    @mcp.tool(annotations=READ)
    async def list_members(path: str = "", target: Target = "input") -> dict:
        """The property and command names of any object (what `inspect` and `read_values` can read), and which
        properties are staged. Some PLAXIS properties are lower case (h_start, qx_end, x_start...)."""
        return await _run(hub.call, target, "list_members", {"path": path})

    @mcp.tool(annotations=READ)
    async def read_values(paths: list[str], properties: list[str], phases: list[str] | None = None,
                          inherited: bool = True, target: Target = "input") -> dict:
        """Read several properties of several objects at once. Properties may be dotted ("Deform.MaxSteps").
        With `phases`, reads staged (phase-dependent) values in each listed phase, e.g. paths=["Plate_1_1"],
        properties=["Active", "Material"], phases=["Phase_1", "Phase_2"]: the value that applies there (set in
        the phase or inherited through PreviousPhase; inherited_from says where), or with inherited=false only
        what is set in each phase. Model fixities: paths=["Deformations"], properties=["BoundaryXMin"]; global
        water level: paths=["Water"], properties=["GlobalWaterLevel"]; mesh settings: paths=["Model.MeshOptions"],
        properties=["Coarseness"]. With phases, a parent cut into pieces (FBC107 -> FBC107_1, and a piece shared
        with another feature, FBC107_FBChalf_1) is read per piece (pieces)."""
        return await _run(hub.call, target, "read_values",
                          _args(paths=paths, properties=properties, phases=phases, inherited=inherited))

    # -- changing the model (Input) ------------------------------------------------------------------

    @mcp.tool(annotations=WRITE)
    async def set_values(changes: list[dict[str, Any]], phase: str | None = None) -> dict:
        """Set any properties, each read back. A change is {"path": "Plate_1_1", "property": "Material",
        "value": {"ref": "PlateMat_2"}, "phase": "Phase_3"}; property may be dotted ("Deform.MaxSteps");
        objects are given as {"ref": name}. With a phase (per change or for all), the staged value in that
        phase is set; without, the plain property. Covers phase settings, material assignment, surface/line/point
        loads (sigz, Distribution, LoadFactorLabel...), water conditions, model fixities (Deformations.BoundaryXMin
        ...), the global water level ({"path": "Water", "property": "GlobalWaterLevel"}), material parameters.
        A note says when a value is not used by the object's Distribution there. Failures are reported per change,
        the rest still applies. A parent object cut into pieces (an interface IntXpos -> IntXpos_1, IntXpos_2...)
        gets a staged change on every piece (each with its own before). Changes with a phase run in staged
        construction (switched to); changes without one run first, in the current mode (geometry needs structures
        or soil mode); results keep the order given. Setting a material's Identification renames it (PLAXIS names
        it after the Identification: "Fill MC" -> FillMC); later changes in the same list follow the new name."""
        return await _run(hub.call, "input", "set_values", _args(changes=changes, phase=phase))

    @mcp.tool(annotations=WRITE)
    async def set_active(objects: list[str], phases: list[str], active: bool = True) -> dict:
        """Activate (or deactivate) objects in phases, PLAXIS's activate/deactivate (soils Soil_1_1, plates
        Plate_1_1, interfaces, loads, water conditions...). A parent name (a plate WallX cut into WallX_1,
        WallX_2...) covers all its pieces. Reads Active back per phase (per piece for a parent)."""
        return await _run(hub.call, "input", "set_active", {"objects": objects, "phases": phases, "active": active})

    @mcp.tool(annotations=WRITE)
    async def create(kind: str, points: list[Any] | None = None, on: list[str] | None = None,
                     x: float | None = None, y: float | None = None, thickness: float | None = None,
                     top: float | None = None, bottom: float | None = None, vector: list[float] | None = None,
                     side: Literal["positive", "negative"] | None = None, material_type: str | None = None,
                     name: str | None = None, material: str | None = None,
                     properties: dict[str, Any] | None = None) -> dict:
        """Create one object; coordinates are [x, y, z]. kind:
        - geometry: point (points: one or more), line (2+ points), surface (3+ points, a plane polygon);
          extrusion (on: surfaces/lines/polycurves, vector [dx, dy, dz]; makes volumes or surfaces);
        - model_extent: points [[xmin, ymin], [xmax, ymax]], the model's plan extent (the depth follows the layers);
        - soil: borehole (x, y), soil_layer (thickness, or top and bottom levels: the layer at every borehole; a
          lower layer starts at the bottom of the one above, only the first layer's top can be set);
        - water_level: a user water level, 3+ points [x, y, z] (flow conditions mode); use it in a phase with
          set_values on a soil's water conditions: Conditions "customlevel" and Level {"ref": "UserWaterLevel_1"};
        - on surfaces (on: existing surfaces, or 3+ new points): plate, geogrid, interface (side), surface_load,
          surface_displacement, contraction, flow_bc, surface_drain;
        - on lines (on: existing lines/polycurves, or 2 new points): beam, embedded_beam, anchor (node-to-node),
          cable, line_load, line_displacement, line_drain, well;
        - on points: fixed_end_anchor, point_load, point_displacement;
        - material (material_type: soil, plate, beam, embedded_beam, anchor, geogrid, cable; properties such as
          {"Identification": "Wall", "MaterialType": "Elastic", "d": 1.0, "E1": 3e7, ...}).
        Optional name, material (to assign) and properties (set on the new object). The right mode is entered by
        itself. Tunnels: create_tunnel. Polycurves, loft and Boolean operations: run_command (e.g. "intersect")."""
        return await _run(hub.call, "input", "create",
                          _args(kind=kind, points=points, on=on, x=x, y=y, thickness=thickness, top=top,
                                bottom=bottom, vector=vector,
                                side=side, material_type=material_type, name=name, material=material,
                                properties=properties))

    @mcp.tool(annotations=WRITE)
    async def create_phase(reference_phase: str | None = None, position: Literal["after", "before"] = "after",
                           identification: str | None = None) -> dict:
        """Add a phase starting from reference_phase (default: the last one), or insert one before it (the
        reference phase then starts from the new one). The new phase inherits everything; change only what
        differs."""
        return await _run(hub.call, "input", "create_phase",
                          _args(reference_phase=reference_phase, position=position, identification=identification))

    @mcp.tool(annotations=DESTRUCTIVE)
    async def delete_phase(phase: str, reparent_children_to: str | None = None) -> dict:
        """Delete a phase. If other phases start from it, give reparent_children_to (they are moved first)."""
        return await _run(hub.call, "input", "delete_phase",
                          _args(phase=phase, reparent_children_to=reparent_children_to))

    @mcp.tool(annotations=WRITE)
    async def set_mode(mode: Literal["soil", "structures", "mesh", "flow_conditions", "staged_construction"],
                       phase: str | None = None) -> dict:
        """Switch PLAXIS Input's mode; with phase (staged construction), show that phase. Other tools switch
        mode by themselves when they need to."""
        return await _run(hub.call, "input", "set_mode", _args(mode=mode, phase=phase))

    @mcp.tool(annotations=WRITE)
    async def copy_staging(from_phase: str, to_phases: list[str], kinds: list[str] | None = None,
                           objects: list[str] | None = None, dry_run: bool = False, fill_inherited: bool = False,
                           wait_seconds: float = 30) -> dict:
        """Make phases match another phase's staging: Active, materials, water conditions, model fixities and
        global water level, loads, anchors' prestress... (kinds: soil, water_conditions, model_boundaries,
        model_water, flow_bc, interface, surface_load, line_load, point_load, surface_displacement,
        line_displacement, point_displacement, plate, beam, embedded_beam, anchor, cable, geogrid, contraction,
        volume_strain, well, drain; default all). objects limits it to some objects (a soil volume brings its
        water conditions, when that kind is copied: water_conditions_included). dry_run lists what would
        change. Every write is read back. Runs as a job (thousands of values on a big model: allow minutes)."""
        return _job_outcome(await _run(hub.run_job, "input", "copy_staging",
                                       _args(from_phase=from_phase, to_phases=to_phases, kinds=kinds,
                                             objects=objects, dry_run=dry_run, fill_inherited=fill_inherited),
                                       wait_seconds))

    @mcp.tool(annotations=READ)
    async def compare_phases(phase_a: str, phase_b: str, kinds: list[str] | None = None,
                             objects: list[str] | None = None, wait_seconds: float = 30) -> dict:
        """What differs between two phases: staged values that apply in each (own or inherited, same kinds
        as copy_staging) and the phase settings (calculation type, pore pressures, Deform settings...).
        objects naming a soil volume also compares its water conditions, when that kind is compared
        (water_conditions_included); a parent's name covers its staged pieces, and names that matched nothing are
        listed (objects_not_found)."""
        return _job_outcome(await _run(hub.run_job, "input", "compare_phases",
                                       _args(phase_a=phase_a, phase_b=phase_b, kinds=kinds, objects=objects),
                                       wait_seconds))

    @mcp.tool(annotations=DESTRUCTIVE)
    async def run_command(command: str, path: str = "", arguments: list[Any] | None = None,
                          target: Target = "input") -> dict:
        """Run any PLAXIS command on an object (or on the model when path is empty), for what no other tool
        covers, e.g. command="intersect", arguments=[[{"ref": "Volume_1"}, {"ref": "Surface_2"}]], or
        command="setglobalwaterlevel", arguments=[{"ref": "UserWaterLevel_1"}, {"ref": "Phase_2"}]. Objects as
        {"ref": name}, a list for a group "(A B)", coordinates as [x, y, z]. list_members shows an object's
        commands; command="commands" on the model lists every command of the current mode with its arguments."""
        return await _run(hub.call, target, "run_command", _args(command=command, path=path, arguments=arguments))

    # -- tunnels (Input) -------------------------------------------------------------------------------

    @mcp.tool(annotations=READ)
    async def describe_tunnels(names: list[str] | None = None, phases: list[str] | None = None,
                               staged: bool = False) -> dict:
        """The model's tunnels (all, or `names`): origin, cross-section (shape, segments with radius/angles or
        lengths, inner sub-curves), trajectory (direction axes, segments, length), lining per slice surface
        (plate + material, interfaces, contraction), inside volumes with their materials, slicing, the tunnel
        phases definition (TBM/NATM) and whether it must be generated again. Switches Input to structures mode.
        With `phases` (or staged=true) it also maps each tunnel to the staged objects it became (plates,
        interfaces, soils, contractions, water conditions) and counts how many are active per phase
        (staged construction mode; the tunnel must be generated, a mesh is not needed), and splits them per slice
        (station along the trajectory, from/to in m; soil_levels [bottom, top] above the slice's invert;
        output_plates, the names get_results takes) and per face (face loads), with active counts per phase."""
        return await _run(hub.call, "input", "describe_tunnels", _args(names=names, phases=phases, staged=staged))

    @mcp.tool(annotations=WRITE)
    async def create_tunnel(shape: dict[str, Any], origin: list[float] | None = None,
                            centre: list[float] | None = None, length: float | None = None,
                            direction: Any = "y", name: str | None = None,
                            trajectory: list[dict[str, Any]] | None = None, lining: dict[str, Any] | None = None,
                            face_load: bool = False, volumes: dict[str, str] | None = None,
                            slicing: dict[str, Any] | None = None, excavation_method: str | None = None,
                            generate: bool = True) -> dict:
        """Create a straight (or graded) tunnel in structures mode and generate it.
        origin: [x, y, z] on the start face where the cross-section starts - for a circular shape its INVERT
        (lowest point), so the centre is R higher; or give centre [x, y, z] (circular only). direction: "x", "y", "-x", "-y" or [dx, dy, 0] (horizontal).
        shape: {"circular": radius} or {"segments": [{"type": "arc", "radius", "central_angle", "start_angle"} |
        {"type": "line", "length", "relative_start_angle"}], "close": true|"symmetric"}; either may add
        "subcurves": [{"type": "line", "offset": [o1, o2], "angle": deg, "length": m}] (e.g. an invert).
        length (m) for one straight segment, or trajectory [{"length", "start_angle" (deg, up positive)}]; the
        path must be C1 continuous: straight segments in a row keep one start_angle (an arc between them changes
        it). A failed call removes the half-built tunnel (an ungenerated tunnel blocks staged construction).
        lining: {"plate": material, "interfaces": true, "contraction": true, "lining_load": true}, on the whole
        outline (not the sub-curves). face_load: a surface load on each face plane (for face pressure).
        volumes: {"<index>": soil material} for the inside volumes (sub-curves split it; 0 is the first); in
        staged construction the borehole soil still applies there: set a volume's material per phase with
        stage_tunnel install.
        slicing: {"slice_length": m} or {"slices": n}. excavation_method: "tbm" | "natm".
        Returns the tunnel as describe_tunnels gives it. Mesh again afterwards."""
        return await _run(hub.call, "input", "create_tunnel",
                          _args(origin=origin, centre=centre, shape=shape, length=length, direction=direction,
                                name=name,
                                trajectory=trajectory, lining=lining, face_load=face_load, volumes=volumes,
                                slicing=slicing, excavation_method=excavation_method, generate=generate))

    @mcp.tool(annotations=WRITE)
    async def generate_tunnel(names: list[str] | None = None, regenerate_phases: bool = False) -> dict:
        """Generate tunnels (all, or `names`) after changing them, so the change reaches the model; with
        regenerate_phases also rebuild the tunnel phases definition. Mesh again afterwards."""
        return await _run(hub.call, "input", "generate_tunnel", _args(names=names,
                                                                       regenerate_phases=regenerate_phases))

    @mcp.tool(annotations=WRITE)
    async def stage_tunnel(tunnel: str, phase: str, excavate: Any = None, lining: Any = None,
                           contraction: dict[str, Any] | None = None, face_pressure: dict[str, Any] | None = None,
                           dry: bool = True, excavate_from: float | None = None,
                           install: dict[str, Any] | None = None) -> dict:
        """Stage one phase of a generated tunnel's construction, by slice (numbers from describe_tunnels with
        staged=true: slice 0 starts at the origin). excavate: slices whose soil is deactivated (and water
        conditions set dry unless dry=false); excavate_from h keeps the soil below h m above the invert (e.g.
        an invert slab: see each slice's soil_levels, [bottom, top] above its invert, in describe_tunnels).
        install: {"slices", "below": h, "material"} activates the soil under h in those slices (e.g. invert
        concrete), optionally with a new material for this phase on. lining: slices whose plates and interfaces are activated.
        contraction: {"slices": [...], "value": C in %} activates the surface contraction with that value.
        face_pressure: {"face": k | "slice": i (the face at the far end of slice i), "value": kN/m2 at the
        reference, "increment": kN/m2/m with depth, "zref": m, "others_off": true} activates that face's load
        perpendicular to it (and switches the other face loads off); a NEGATIVE value pushes the face forward,
        along the trajectory (support pressure of a drive advancing from the origin), and a NEGATIVE increment
        adds to that pressure per metre below zref (give both the same sign). install sets the installed soil's
        water conditions dry too (dry=false keeps them). Every argument is checked before anything is written;
        the phase is marked for calculation. Slices take numbers, "a-b" ranges or "all".
        Settings already made in earlier phases are inherited; this only writes what is given."""
        return await _run(hub.call, "input", "stage_tunnel",
                          _args(tunnel=tunnel, phase=phase, excavate=excavate, lining=lining,
                                contraction=contraction, face_pressure=face_pressure, dry=dry,
                                excavate_from=excavate_from, install=install))

    # -- mesh and calculation (Input) ------------------------------------------------------------------

    @mcp.tool(annotations=WRITE)
    async def generate_mesh(element_size_factor: float | None = None, enhanced_refinement: bool | None = None,
                            settings: dict[str, Any] | None = None, wait_seconds: float = 30) -> dict:
        """Generate the 3D mesh. element_size_factor is PLAXIS's Coarseness: 0.1 very coarse, 0.075 coarse,
        0.05 medium (PLAXIS's default), 0.035 fine, 0.025 very fine; left out, the current setting is used.
        settings may add EMRGlobalScale, EMRMinElementSize, UseSweptMeshing, UseEnhancedRefinements. Runs as a
        job (minutes on a big model); the result gives the element and node count and the settings used. Without
        element_size_factor PLAXIS keeps the project's current settings (mesh_note)."""
        return _job_outcome(await _run(hub.run_job, "input", "generate_mesh",
                                       _args(element_size_factor=element_size_factor,
                                             enhanced_refinement=enhanced_refinement, settings=settings),
                                       wait_seconds))

    @mcp.tool(annotations=WRITE)
    async def calculate(phases: list[str] | None = None, parent_check: Literal["strict", "off"] = "strict",
                        wait_seconds: float = 20) -> dict:
        """Calculate phases (default: those marked for calculation), one at a time in chain order. A phase
        whose previous phase has no valid results is skipped (parent_check="strict"). Runs as a job:
        job_status shows the phase being calculated with live progress (step, SumMstage, errors) and, per
        finished phase, PLAXIS's own result and log. A phase PLAXIS refuses to start (e.g. an invalid material)
        is reported failed with PLAXIS's reason (refused). cancel_job stops before the next phase (the running
        phase can only be stopped with Stop in PLAXIS). Save afterwards to keep the results."""
        return _job_outcome(await _run(hub.run_job, "input", "calculate",
                                       _args(phases=phases, parent_check=parent_check), wait_seconds))

    @mcp.tool(annotations=READ)
    async def calculation_log(phases: list[str] | Literal["failed", "all"] = "failed") -> dict:
        """Why phases failed or what they reached: state, LogInfo, PLAXIS's own log record (ErrorCode,
        ErrorMsg, StepsCount) and Reached (SumMstage, SumMsf; flags phases that stopped short). phases="failed"
        lists every phase without valid results: failed ones and those never calculated (or refused)."""
        return await _run(hub.call, "input", "calculation_log", {"phases": phases})

    @mcp.tool(annotations=WRITE)
    async def open_results(phase: str | None = None, wait_seconds: float = 50) -> dict:
        """Open a calculated phase (default: the last calculated one) in PLAXIS Output, as Input's View
        calculation results does. Output starts with its scripting server on when it is not running; the
        output side is then connected. Save first: Output reads the saved results."""
        def run() -> dict:
            view = hub.run_job("input", "open_results", _args(phases=[phase] if phase else None), wait_seconds)
            if view.get("state") == "done":
                result = view.get("result") or {}
                expect = None
                if result.get("project"):
                    expect = "%s - Calculation results, %s [%s]" % (result["project"], result.get("identification"),
                                                                    result.get("phase"))
                connected = hub.connect_output_after_view(expect_view=expect)
                if isinstance(connected, dict):
                    connected = {k: val for k, val in connected.items() if k != "port"}
                view["output"] = connected
            return view
        return _job_outcome(await _run(run))

    # -- results (Output) ---------------------------------------------------------------------------------

    @mcp.tool(annotations=READ)
    async def list_result_types(group: str | None = None, contains: str | None = None) -> dict:
        """Result groups (Soil, Plate, Beam, EmbeddedBeam, NodeToNodeAnchor, Cable, Interface...) or, with group,
        its result types (e.g. Plate.M11, Plate.M22EnvelopeMax, Beam.N, Beam.M2, Soil.Uz, Soil.SigzzE); contains
        filters by name."""
        return await _run(hub.call, "output", "list_result_types", _args(group=group, contains=contains))

    @mcp.tool(annotations=READ)
    async def get_results(result_types: list[str], phase: str | None = None, phases: list[str] | None = None,
                          objects: list[str] | None = None, step: str | int | None = None,
                          location: Literal["node", "stresspoint", "element", "materialpoint"] = "node",
                          at: list[Any] | None = None, along: list[list[float]] | None = None, points: int = 21,
                          offset: int = 0, limit: int = 300, summary_only: bool = False) -> dict:
        """Results from PLAXIS 3D Output, one result group per call (e.g. ["Plate.M11", "Plate.M22", "Plate.Q13"]).
        - one phase: values per node (with X, Y, Z) of objects ("Dwallpanel1", "Plate_*", "Beam_3", soil cluster
          "Soil_3") or of all of that kind, with min/max (and where) in `summary`; paged rows; summary_only skips
          the rows. Soil results need objects or points (the whole soil body is too large).
        - several phases: min/max/abs_max per phase (abs_max is the signed value of largest magnitude) with where
          (min_at/max_at [x, y, z], and which object) and
          the envelope over them (with the phase).
        - at [x, y, z] (or a list of points), or along [[x1, y1, z1], [x2, y2, z2]] with `points`: values at
          points (soil results; null where there is no soil).
        Output names whole structures and keeps Input's names: list_structures shows them. Output loads a phase on
        its first read (10-20 s on a large model), so a call over many phases stops after ~40 s and says what is
        left. step: "last", a step number or name. Phases without results are refused rather than read as zeros."""
        return await _run(hub.call, "output", "get_results",
                          _args(result_types=result_types, phase=phase, phases=phases, objects=objects, step=step,
                                location=location, at=at, along=along, points=points, offset=offset, limit=limit,
                                summary_only=summary_only or None))

    @mcp.tool(annotations=READ)
    async def list_steps(phase: str | None = None, phases: list[str] | Literal["all"] | None = None,
                         offset: int = 0, limit: int = 0) -> dict:
        """One phase's steps (first and last, or a page with limit) with reached values (SumMstage, SumMsf...),
        or for several phases ("all") their step count, results and whether they stopped short (incomplete)."""
        return await _run(hub.call, "output", "list_steps", _args(phase=phase, phases=phases, offset=offset,
                                                                  limit=limit))

    @mcp.tool(annotations=READ)
    async def get_curve(x: str, y: str, phases: list[str] | Literal["all"] = "all", point: str | None = None,
                        coords: list[float] | None = None, max_points: int = 2000) -> dict:
        """A curve over the calculation steps, e.g. x="Soil.Uz" at a point, y="SumMstage" (or "SumMsf" for a
        safety analysis). Each axis is "Step", a reached value (SumMstage, SumMsf, SumMweight, ForceX, ForceY,
        ForceZ, Time, Pmax...) or a result type at a curve point (point) or coordinates (coords [x, y, z]; only
        stored steps have results there). More steps than max_points: that many, spread evenly over all steps
        (each phase's last step first); max_points 0 means the default, 2000."""
        return await _run(hub.call, "output", "get_curve", _args(x=x, y=y, phases=phases, point=point, coords=coords,
                                                                 max_points=max_points))

    @mcp.tool(annotations=READ)
    async def list_structures(phase: str | None = None, kinds: list[str] | None = None, names_only: bool = False,
                              wait_seconds: float = 45) -> dict:
        """The structures in Output with their x/y/z extent, node count and shape (e.g. "vertical, in the plane
        y = -31", "horizontal (slab)") in a phase (default: the last complete one); inactive ones listed apart.
        kinds: plate, beam, embedded_beam, anchor, fixed_end_anchor, cable, geogrid (default), interface, soil
        (Output's soil clusters). names_only=true just lists names (fast). Runs as a job: a few seconds per
        structure on a large model."""
        return _job_outcome(await _run(hub.run_job, "output", "list_structures",
                                       _args(phase=phase, kinds=kinds, names_only=names_only or None),
                                       wait_seconds))

    @mcp.tool(annotations=WRITE)
    async def export_results(kind: Literal["table", "structures", "anchors"], phases: list[str] | Literal["all"],
                             folder: str = "exports", objects: list[str] | None = None,
                             result_types: list[str] | None = None,
                             quantities: list[Literal["forces", "displacements"]] | None = None,
                             combined: bool = False, prefix: str = "export", overwrite: bool = False,
                             wait_seconds: float = 30) -> dict:
        """Write results to CSV in the working directory (folder is relative to it).
        - table: any result_types of one group, for objects (or all of that kind; the whole soil is slow but
          allowed here), all phases in one file, with X, Y, Z.
        - structures: PLAXIS's structure tables per phase x structure x quantity, or combined (one file per
          quantity and group). Forces: plates N11, N22, Q12, Q13, Q23, M11, M22, M12; beams and embedded beams N,
          Q12, Q13, M2, M3, M1; each with PLAXIS's envelope columns. Displacements: ux, uy, uz, utot. Default
          objects: all plates. Gives min/max per phase and the envelope over the phases (phase and X, Y, Z of
          each extreme).
        - anchors: X, Y, Z, N of every node-to-node anchor, fixed-end anchor and cable in each phase.
        Phases without results are skipped, never written as zeros. Runs as a job."""
        target_folder = _checked(ws.writable, folder)
        return _job_outcome(await _run(hub.run_job, "output", "export_results",
                                       _args(kind=kind, phases=phases, folder=str(target_folder), objects=objects,
                                             result_types=result_types, quantities=quantities,
                                             combined=combined or None, prefix=prefix, overwrite=overwrite or None),
                                       wait_seconds))

    # -- plots (Output) ---------------------------------------------------------------------------------

    @mcp.tool(annotations=READ)
    async def list_plots() -> dict:
        """Output's plots with what each shows (result type, plot type, phase, step, scale)."""
        return await _run(hub.call, "output", "list_plots", {})

    @mcp.tool(annotations=WRITE)
    async def create_plot(kind: Literal["structure", "cross_section", "structural_forces"],
                          objects: list[str] | None = None, start: list[float] | None = None,
                          end: list[float] | None = None, through: list[float] | None = None,
                          base_plot: str = "Plot_1") -> dict:
        """A new plot in Output: structure (of objects, for plate/beam/anchor results), cross_section (a vertical
        plane through start and end [x, y, z], or the plane through start, end and `through`, on base_plot) or
        structural_forces. Scripting cannot close plots."""
        return await _run(hub.call, "output", "create_plot", _args(kind=kind, objects=objects, start=start, end=end,
                                                                   through=through, base_plot=base_plot))

    @mcp.tool(annotations=WRITE, structured_output=False)
    async def export_plot(plot: str = "Plot_1", phase: str | None = None, step: str | int | None = None,
                          result_type: str | None = None, plot_type: str | None = None,
                          scale_factor: float | None = None, view: Any = None, zoom: Any = None,
                          hide: list[str] | None = None, show: list[str] | None = None,
                          frame: dict[str, bool] | None = None, width: int = 1600, height: int = 1000,
                          path: str | None = None, overwrite: bool = False, return_image: bool = True,
                          wait_seconds: float = 50, job_id: str | None = None) -> list:
        """Export an Output plot as PNG (into the working directory's exports folder unless path is given) and
        show it. Optionally set phase, step, result_type (e.g. "Soil.Utot", "Plate.M11"), plot_type,
        scale_factor (structure diagrams are scaled to the structures by default), view (camera: "top", "front",
        "back", "left", "right", "bottom", "default", or a viewpoint [x, y, z]), zoom ("full",
        {"box": [[x1, y1, z1], [x2, y2, z2]]}, {"object": "Dwallpanel1"}, {"point": [x, y, z]}), hide/show objects,
        frame {"legend", "title", "rulers", "axes", "frame", "logo": bool}. Plot type, result type, scale and
        frame are put back afterwards; the phase shown and the camera view are not. PLAXIS may draw the old scale in
        the plot title while the picture uses the new one (see scale_note). A plot keeps the kind of results it was created with: use create_plot
        kind="structure" for plate/beam diagrams. Runs as a job: a large 3D model takes ~30 s per export; if it
        is not done within wait_seconds, call export_plot(job_id=...) later to get the image."""
        import json as _json
        import time as _time
        from mcp.server.fastmcp import Image

        def content_for(view_: dict) -> list:
            content: list = []
            result = view_.get("result") or {}
            file = result.get("path")
            if return_image and file and Path(file).is_file():
                content.append(Image(path=Path(file)))
            content.append(_json.dumps(view_, indent=1))
            return content

        if job_id:
            view_ = _job_outcome(await _run(hub.wait_job, "output", job_id, wait_seconds))
            return content_for(view_)
        file = ws.exports / f"plot_{plot}_{_time.strftime('%Y%m%d_%H%M%S')}.png" if not path else None
        target = _checked(ws.writable, path) if path else file
        if target.suffix.lower() != ".png":
            raise ToolError("INVALID_ARGUMENT: the path must end in .png.")
        if target.exists() and not overwrite:
            raise ToolError(f"FILE_EXISTS: {target} exists; pass overwrite=true.")
        target.parent.mkdir(parents=True, exist_ok=True)
        view_ = _job_outcome(await _run(hub.run_job, "output", "export_plot",
                                        _args(plot=plot, phase=phase, step=step, result_type=result_type,
                                              plot_type=plot_type, scale_factor=scale_factor, view=view, zoom=zoom,
                                              hide=hide, show=show, frame=frame, width=width, height=height,
                                              path=str(target)), wait_seconds))
        if view_.get("state") != "done":
            view_["image_note"] = (f"The export is still running; call export_plot(job_id='{view_.get('job_id')}') "
                                   f"to wait for it and see the image ({target}).")
        return content_for(view_)

    # -- checks (Input) -----------------------------------------------------------------------------------

    @mcp.tool(annotations=READ)
    async def check_model(check: Literal["phase_chain", "design_approach"],
                          phases: list[str] | Literal["all"] = "all", kinds: list[str] | None = None,
                          max_differences: int = 10, wait_seconds: float = 30) -> dict:
        """Checks of the Input model.
        - phase_chain: each phase's staging against its previous phase (values that apply, own or inherited):
          what changes per phase, by kind, and phases that look staged from the wrong parent. Water values are
          skipped for phases that take pore pressures from the previous phase, and otherwise compared with the
          last phase that calculated them (water_compared_with). water_check names phases with active soil
          volumes set Dry, horizontal head boundaries off their own level, or an excavation (since that last
          phase) without an active head at its new level, with one covering only part of it, or with an old one
          left on above it; it reads what it needs even when kinds leaves those out. Runs as a job (slow on big
          models: roughly 10-20 ms per value and phase; e.g. 5 phases x 1,800 values took 100 s).
        - design_approach: partial factors of each design approach, which phases use one, whether factors
          above 1 have material links (PLAXIS cannot report links: only those made with factor_links are
          known), a C2-like model without reduced strengths, active loads without a load factor label."""
        if check == "phase_chain":
            return _job_outcome(await _run(hub.run_job, "input", "check_model",
                                           _args(check=check, phases=phases, kinds=kinds,
                                                 max_differences=max_differences), wait_seconds))
        return await _run(hub.call, "input", "check_model", {"check": check})

    @mcp.tool(annotations=WRITE)
    async def factor_links(design_approach: str | None = None, set: dict[str, Any] | None = None) -> dict:
        """Design approaches' material and load factors and the material links made through this server.
        With set={"label": "MaterialFactorLabel_2", "materials": "all_soils" or [names], "parameters":
        ["cRef", "phi"], "dry_run": false} (and design_approach), link those parameters to the factor label.
        The links are recorded in the project (save it); PLAXIS cannot list or remove links itself."""
        return await _run(hub.call, "input", "factor_links", _args(design_approach=design_approach, set=set))

    # -- jobs ---------------------------------------------------------------------------------------

    @mcp.tool(annotations=READ)
    async def job_status(job_id: str | None = None, target: Targets = "both", wait_seconds: float = 0) -> dict:
        """A background job's state, progress and (when done) its result. Without job_id: the recent jobs of
        the targeted programs. wait_seconds waits up to that long (max 50) for the job to end."""
        if job_id:
            def one() -> dict:
                program = hub.find_job(job_id) if target == "both" else target
                return hub.wait_job(program, job_id, wait_seconds)
            return _job_outcome(await _run(one))

        return await _run(hub.list_jobs, target)

    @mcp.tool(annotations=WRITE)
    async def cancel_job(job_id: str) -> dict:
        """Ask a background job to stop at its next safe point (for a calculation: PLAXIS's own stop)."""
        def cancel() -> dict:
            program = hub.find_job(job_id)
            return hub.call(program, "cancel_job", {"job_id": job_id})
        return await _run(cancel)

    return mcp
