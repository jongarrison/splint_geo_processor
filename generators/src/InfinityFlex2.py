"""Python InfinityFlex geometry pipeline with named construction phases and debug previews."""

import json
import math
import os as _os
import re
from importlib import reload
from typing import Callable, NamedTuple, TypeVar, Union, cast

from Rhino import RhinoDoc
from Rhino.Geometry import (
    AreaMassProperties, BlendContinuity, Brep, BrepSolidOrientation, Curve, LineCurve, Mesh,
    MeshingParameters, Plane, Point3d, PolylineCurve, ShrinkWrapParameters, Surface, Transform,
    Vector3d, VolumeMassProperties,
)
from Rhino.Geometry.Intersect import Intersection
from splintcommon import log

import splint_generator
reload(splint_generator)
from splint_generator import SplintGenerator, SplintResult, PhaseTracker

import FingerAlignment
reload(FingerAlignment)
from FingerAlignment import (
    CentralFingerLineGeometryResult, AlignmentWorkResult, PreformOrientationAdjustmentResult,
    central_finger_line_geometry, alignment_work, preform_orientation_adjustment,
)

import BandCutter
reload(BandCutter)
from BandCutter import (
    SideCutterProfileResult, SideCutterExtrusionsResult, SplintBodyIntersectionResult,
    side_cutter_profile, side_cutter_extrusions, splint_body_intersection,
)

import SplintFinishing
reload(SplintFinishing)
from SplintFinishing import DirectionIndicatorResult, direction_indicator

AXIAL_BAND_THICKNESS_MM = 2.0
CENTRAL_BAND_STRAP_WIDTH_MM = 4.0
EXTENT_BAND_STRAP_WIDTH_MM = 7.0
MID_JOINT_RISE_FACTOR = 1.0

# Rhino keeps Python alive between runs; this distinguishes a reload from stale bytecode.
_MODULE_MTIME = _os.path.getmtime(__file__)
log("InfinityFlex2 loaded, source mtime={0}".format(_MODULE_MTIME))


class FingerPreformSolidResult(NamedTuple):
    inner_shell_brep: Brep
    outer_shell_brep: Brep
    shell_components: list[Brep]
    material_shell_brep: Brep
    splint_centerline: PolylineCurve
    mid_r: float


class BottomCenterBandCreationResult(NamedTuple):
    bottom_band: LineCurve


class TopBandsCreationResult(NamedTuple):
    proximal_top_band: LineCurve
    distal_top_band: LineCurve


class ComfortLipTrimmersResult(NamedTuple):
    comfort_trimmed_splint_brep: Brep


class IDEmbossingGunResult(NamedTuple):
    splint_with_embossed_id: Brep
    projected_letters_debug: list[Brep]


class SlitBotResult(NamedTuple):
    splint_brep_w_slit: Brep
    slit_sharp_edges: list[Curve]


class OrientingToBuildPlateResult(NamedTuple):
    oriented_splint: Brep


class JoiningAndSmoothingResult(NamedTuple):
    final_smooth_splint: Mesh


class LineToBrepGravitationCLResult(NamedTuple):
    output_line: LineCurve


def joining_and_smoothing(
    oriented_splint: Brep,
    *,
    preserve_small_lettering: bool = False,
    debug=None,
) -> JoiningAndSmoothingResult:
    """Produce the graph's smoothed mesh without modifying the oriented source Brep.

    Keep the GH defaults for a standalone splint; use a finer wrap for batch lettering.
    """
    if (oriented_splint is None or not oriented_splint.IsValid
            or not oriented_splint.IsSolid or not oriented_splint.IsManifold):
        raise ValueError("Joining and smoothing requires a valid closed manifold splint.")
    parameters = ShrinkWrapParameters()
    parameters.Offset = 0.0
    parameters.PolygonOptimization = 10
    parameters.FillHolesInInputObjects = True
    data = debug if debug is not None else {}
    data["shrinkwrap_input_volume_mm3"] = oriented_splint.GetVolume()
    # Wrap one combined mesh; filling separate Brep face meshes can seal the finger bore.
    pieces = Mesh.CreateFromBrep(oriented_splint.DuplicateBrep(), MeshingParameters.QualityRenderMesh)
    if pieces is None or len(pieces) == 0:
        raise RuntimeError("InfinityFlex2: could not mesh the oriented body for ShrinkWrap.")
    source_mesh = Mesh()
    for piece in pieces:
        source_mesh.Append(piece)
    data["shrinkwrap_input_mesh"] = source_mesh
    if not source_mesh.IsValid:
        raise RuntimeError("InfinityFlex2: invalid joined input mesh for ShrinkWrap.")
    naked_edges = source_mesh.GetNakedEdges()
    data["shrinkwrap_input_naked_edge_chains"] = len(naked_edges) if naked_edges is not None else 0
    log("InfinityFlex2: ShrinkWrap input mesh: closed={0}, naked edge chains={1}.".format(
        source_mesh.IsClosed, data["shrinkwrap_input_naked_edge_chains"]))
    profiles = ((0.085, 2), (0.1, 4)) if preserve_small_lettering else ((0.12, 8),)
    for edge_length, iterations in profiles:
        parameters.TargetEdgeLength = edge_length
        parameters.SmoothingIterations = iterations
        data["shrinkwrap_settings"] = {
            "target_edge_length_mm": parameters.TargetEdgeLength,
            "smoothing_iterations": parameters.SmoothingIterations,
            "offset_mm": parameters.Offset,
            "polygon_optimization_percent": parameters.PolygonOptimization,
            "fill_holes_in_input_objects": parameters.FillHolesInInputObjects,
        }
        log("InfinityFlex2: ShrinkWrap settings: {0}".format(data["shrinkwrap_settings"]))
        # The static mesh-list overload is ambiguous in Rhino's Python binding.
        mesh = source_mesh.ShrinkWrap(parameters)
        if mesh is None:
            raise RuntimeError("InfinityFlex2: ShrinkWrap returned no mesh.")
        data["final_smooth_splint"] = mesh
        manifold, consistently_oriented, has_boundary = mesh.IsManifold(True)
        quality = {
            "valid": mesh.IsValid,
            "closed": mesh.IsClosed,
            "manifold": manifold,
            "consistently_oriented": consistently_oriented,
            "has_boundary": has_boundary,
            "disjoint_count": mesh.DisjointMeshCount,
            "vertices": mesh.Vertices.Count,
            "faces": mesh.Faces.Count,
        }
        data["shrinkwrap_mesh_quality"] = quality
        log("InfinityFlex2: ShrinkWrap mesh: {0}".format(quality))
        if (quality["valid"] and quality["closed"] and manifold and consistently_oriented
                and not has_boundary and quality["disjoint_count"] == 1):
            break
        if preserve_small_lettering and iterations == profiles[0][1]:
            log("InfinityFlex2: fine ShrinkWrap did not produce one closed manifold mesh; retrying.")
    else:
        raise RuntimeError("InfinityFlex2: ShrinkWrap did not produce one valid closed manifold mesh.")
    properties = VolumeMassProperties.Compute(mesh)
    if properties is None:
        raise RuntimeError("InfinityFlex2: unavailable ShrinkWrap mesh volume.")
    volume = properties.Volume
    properties.Dispose()
    data["shrinkwrap_mesh_volume_mm3"] = volume
    if not math.isfinite(volume) or volume <= 0:
        raise RuntimeError("InfinityFlex2: ShrinkWrap mesh must have finite positive volume.")
    log("InfinityFlex2: ShrinkWrap volume: {0:.6f} -> {1:.6f} mm^3.".format(
        data["shrinkwrap_input_volume_mm3"], volume))
    return JoiningAndSmoothingResult(mesh)


def orienting_to_build_plate(
    splint_brep_w_slit: Brep,
    distal_cut_line: LineCurve,
    *,
    debug=None,
) -> OrientingToBuildPlateResult:
    """Align the distal cut with +X by rotating about the reversed cut line's start.

    Match the graph's XZ rotation frame (normal -Y), preserving both inputs.
    This sets orientation only; placing the lowest point at Z=0 is a separate concern.
    """
    if (splint_brep_w_slit is None or not splint_brep_w_slit.IsValid
            or not splint_brep_w_slit.IsSolid or not splint_brep_w_slit.IsManifold):
        raise ValueError("Build-plate orientation requires a valid closed manifold splint.")
    if distal_cut_line is None or not distal_cut_line.IsValid:
        raise ValueError("Build-plate orientation requires a valid distal cut line.")
    flipped = distal_cut_line.DuplicateCurve()
    if not flipped.Reverse():
        raise RuntimeError("InfinityFlex2: could not reverse the distal cut line.")
    direction = flipped.PointAtEnd - flipped.PointAtStart
    if not direction.Unitize():
        raise ValueError("Build-plate orientation requires a nonzero distal cut line.")
    plane = Plane(flipped.PointAtStart, Vector3d.XAxis, Vector3d.ZAxis)
    angle = Vector3d.VectorAngle(direction, Vector3d.XAxis, plane)
    if not math.isfinite(angle):
        raise RuntimeError("InfinityFlex2: unavailable build-plate rotation angle.")
    rotation = Transform.Rotation(angle, plane.Normal, plane.Origin)
    data = debug if debug is not None else {}
    data.update(build_plate_flipped_distal_cut_line=flipped,
                build_plate_rotation_plane=plane,
                build_plate_rotation_angle_degrees=math.degrees(angle),
                build_plate_rotation_transform=rotation)
    oriented_line = flipped.DuplicateCurve()
    if not oriented_line.Transform(rotation):
        raise RuntimeError("InfinityFlex2: could not rotate build-plate reference line.")
    data["build_plate_oriented_distal_cut_line"] = oriented_line
    oriented = splint_brep_w_slit.DuplicateBrep()
    if not oriented.Transform(rotation):
        raise RuntimeError("InfinityFlex2: could not rotate splint to build plate.")
    data["oriented_splint"] = oriented
    if not oriented.IsValid or not oriented.IsSolid or not oriented.IsManifold:
        raise RuntimeError("InfinityFlex2: build-plate rotation damaged splint validity.")
    log("InfinityFlex2: build-plate rotation={0:.6f} degrees about -Y at {1}.".format(
        math.degrees(angle), plane.Origin))
    return OrientingToBuildPlateResult(oriented)


def slit_bot(
    include_slit: bool,
    splint_brep: Brep,
    slit_thickness: float,
    slit_panel_z_factor: float,
    *,
    debug=None,
) -> SlitBotResult:
    """Open the bottom band with the legacy rectangular cutter, or pass through unchanged.

    Lower a finite center panel to avoid the upper bands. BrepSlit currently skips
    filleting despite its radius argument, so the returned edge curves remain sharp.
    """
    if not isinstance(include_slit, bool):
        raise TypeError("slit_bot requires a Boolean include_slit.")
    data = debug if debug is not None else {}
    if not include_slit:
        result = SlitBotResult(splint_brep, [])
        data.update(result._asdict())
        log("InfinityFlex2: slit disabled; body unchanged.")
        return result

    import BrepDifference
    import BrepSlit
    import FeatureIdentification
    reload(BrepDifference)
    reload(BrepSlit)
    reload(FeatureIdentification)

    if (splint_brep is None or not splint_brep.IsValid or not splint_brep.IsSolid
            or not splint_brep.IsManifold):
        raise ValueError("slit_bot requires a valid closed manifold splint.")
    if (not math.isfinite(slit_thickness) or slit_thickness <= 0
            or not math.isfinite(slit_panel_z_factor)):
        raise ValueError("Slit thickness must be positive and panel offset finite.")
    document = RhinoDoc.ActiveDoc
    tolerance = document.ModelAbsoluteTolerance if document is not None else 0.001
    reference_slice, sizes = FeatureIdentification.box_center_slice(
        target_brep=splint_brep, bbox_plane=Plane.WorldXY,
        choose_side_vector=Vector3d.YAxis, return_size=True,
    )
    data["slit_reference_slice"] = reference_slice
    data["slit_panel_z_size"] = sizes[2]
    slit_panel = reference_slice.DuplicateBrep()
    if not slit_panel.Translate(Vector3d.ZAxis * (sizes[2] * slit_panel_z_factor)):
        raise RuntimeError("InfinityFlex2: could not position slit panel.")
    data["slit_panel"] = slit_panel
    slit_brep, side_a, side_b, surface_a, surface_b = BrepSlit.cut_slit(
        splint_brep=splint_brep.DuplicateBrep(), slit_panel=slit_panel,
        slit_thickness=slit_thickness, fillet_radius=0.3, tolerance=tolerance,
    )
    data.update(splint_brep_w_slit=slit_brep, side_a_edges=list(side_a),
                side_b_edges=list(side_b), side_a_cutter=surface_a, side_b_cutter=surface_b)
    if (slit_brep is None or not slit_brep.IsValid or not slit_brep.IsSolid
            or not slit_brep.IsManifold):
        raise RuntimeError("InfinityFlex2: slit did not produce a valid closed manifold solid.")
    before_volume = splint_brep.GetVolume()
    after_volume = slit_brep.GetVolume()
    data.update(slit_volume_before=before_volume, slit_volume_after=after_volume)
    log("InfinityFlex2: slit: {0:.6f} -> {1:.6f} mm^3.".format(before_volume, after_volume))
    if not math.isfinite(after_volume) or not 0 < after_volume < before_volume:
        raise RuntimeError("InfinityFlex2: requested slit did not remove material.")
    edge_indices = sorted(set(list(side_a) + list(side_b)))
    edges = [slit_brep.Edges[index].DuplicateCurve() for index in edge_indices]
    data["slit_sharp_edges"] = edges
    if not edges or not all(edge is not None and edge.IsValid for edge in edges):
        raise RuntimeError("InfinityFlex2: slit has no valid identifiable sharp-edge curves.")
    return SlitBotResult(slit_brep, edges)


def id_embossing_gun(
    finished_splint_brep: Brep,
    object_id: str,
    wall_thickness_mm: float,
    projection_centroid: Point3d,
    mid_r: float,
    projection_origin_z_factor: float,
    north_star_nudge_mm: float,
    lower_angle_from_lip_degrees: float,
    text_size: float,
    extrusion_depth_factor: float,
    *,
    debug=None,
) -> IDEmbossingGunResult:
    """Recess the ID inside the wall, aiming from the raised joint centroid below the lip.

    Resolve fragmented section curves by proximity to the north star, then let TextGun
    align each projected letter with its local surface normal. Preserve the input body.
    """
    import BrepDifference
    import FeatureIdentification
    import TextGun
    reload(BrepDifference)
    reload(FeatureIdentification)
    reload(TextGun)

    if (finished_splint_brep is None or not finished_splint_brep.IsValid
            or not finished_splint_brep.IsSolid or not projection_centroid.IsValid):
        raise ValueError("id_embossing_gun requires a closed splint and valid projection centroid.")
    if not isinstance(object_id, str) or not object_id.strip():
        raise ValueError("id_embossing_gun requires nonempty object_id text.")
    if not all(math.isfinite(value) and value > 0 for value in (
        wall_thickness_mm, mid_r, text_size, extrusion_depth_factor,
    )) or not all(math.isfinite(value) for value in (
        projection_origin_z_factor, north_star_nudge_mm, lower_angle_from_lip_degrees,
    )):
        raise ValueError("ID embossing requires positive sizes/depth and finite aiming settings.")
    data = debug if debug is not None else {}
    document = RhinoDoc.ActiveDoc
    tolerance = document.ModelAbsoluteTolerance if document is not None else 0.001
    origin = projection_centroid + Vector3d.ZAxis * (mid_r * projection_origin_z_factor)
    data["id_projection_origin"] = origin
    surface = cast(Brep, FeatureIdentification.box_center_slice(
        target_brep=finished_splint_brep, bbox_plane=Plane.WorldXY,
        choose_side_vector=Vector3d.XAxis,
    ))
    data["id_reference_slice"] = surface
    properties = AreaMassProperties.Compute(surface)
    if properties is None:
        raise RuntimeError("InfinityFlex2: unavailable ID slice centroid.")
    center = properties.Centroid
    properties.Dispose()
    data["id_bbox_slice_centroid"] = center
    section_surface = surface.DuplicateBrep()
    if not section_surface.Translate(origin - center):
        raise RuntimeError("InfinityFlex2: could not position ID section slice.")
    data["id_section_slice"] = section_surface
    success, curves, _points = Intersection.BrepBrep(
        finished_splint_brep, section_surface, tolerance)
    sections = list(curves) if curves is not None else []
    if not sections:
        # Re-centering the finite panel on the raised origin can move it above the wall.
        log("InfinityFlex2: ID panel found no curves; extending the section in the same plane.")
        success, curves, _points = Intersection.BrepPlane(
            finished_splint_brep, Plane(origin, Vector3d.XAxis), tolerance)
        sections = list(curves) if curves is not None else []
    data["id_section_curves"] = sections
    if not success or not sections or not all(curve.IsValid for curve in sections):
        raise RuntimeError("InfinityFlex2: no valid ID section curves.")
    north_star = Point3d(origin.X, north_star_nudge_mm, north_star_nudge_mm)
    data["id_north_star"] = north_star
    candidates = []
    data["id_section_closest_points"] = candidates
    for curve in sections:
        found, parameter = curve.ClosestPoint(north_star)
        if not found:
            raise RuntimeError("InfinityFlex2: could not locate the ID side lip.")
        candidates.append(curve.PointAt(parameter))
    distances = [point.DistanceTo(north_star) for point in candidates]
    data["id_north_star_distances"] = distances
    closest_distance = min(distances)
    lip_point = candidates[distances.index(closest_distance)]
    if any(abs(distance - closest_distance) <= tolerance
           and point.DistanceTo(lip_point) > tolerance
           for point, distance in zip(candidates, distances)):
        raise RuntimeError("InfinityFlex2: ambiguous closest ID side lip.")
    data["id_lip_point"] = lip_point
    data["id_lip_aim_line"] = LineCurve(origin, lip_point)
    direction = lip_point - origin
    if not direction.Unitize():
        raise RuntimeError("InfinityFlex2: ID lip coincides with the projection origin.")
    lip_angle = Vector3d.VectorAngle(Vector3d.YAxis, direction)
    if not math.isfinite(lip_angle):
        raise RuntimeError("InfinityFlex2: unavailable ID lip angle.")
    angle = math.radians(lower_angle_from_lip_degrees) - lip_angle
    rotation = Transform.Rotation(angle, Vector3d.XAxis, Point3d.Origin)
    projection = Vector3d(Vector3d.YAxis)
    up = Vector3d(Vector3d.ZAxis)
    projection.Transform(rotation)
    up.Transform(rotation)
    if not projection.IsValid or not up.IsValid:
        raise RuntimeError("InfinityFlex2: could not rotate ID projection and up vectors.")
    data.update(id_lip_angle_degrees=math.degrees(lip_angle),
                id_projection_angle_degrees=math.degrees(angle),
                id_text_projection_vector=projection, id_text_up_vector=up)
    log("InfinityFlex2: ID lip angle={0:.6f}, projection angle={1:.6f} degrees.".format(
        math.degrees(lip_angle), math.degrees(angle)))
    embossed, original_letters, projected_letters, text_plane = TextGun.emboss_text(
        target_brep=finished_splint_brep.DuplicateBrep(),
        text_content=object_id,
        wall_thickness_mm=wall_thickness_mm,
        text_size=text_size,
        text_up_vector=up,
        text_projection_vector=projection,
        extrusion_depth_factor=extrusion_depth_factor,
        projection_origin=origin,
        emboss_inside=True,
        align_to_surface_normal=True,
    )
    original_letters = list(original_letters)
    projected_letters = list(projected_letters)
    data.update(original_text_breps=original_letters,
                projected_letters_debug=projected_letters, final_text_plane=text_plane)
    if embossed is not None:
        data["splint_with_embossed_id"] = embossed
    # TextGun can skip a failed subtraction; projection counts do not prove every cut succeeded.
    if not original_letters or len(projected_letters) != len(original_letters):
        raise RuntimeError("InfinityFlex2: ID projection incomplete: {0} of {1} letter solids.".format(
            len(projected_letters), len(original_letters)))
    if (embossed is None or not embossed.IsValid or not embossed.IsSolid
            or not embossed.IsManifold):
        raise RuntimeError("InfinityFlex2: ID embossing did not produce a valid closed manifold solid.")
    before_volume = finished_splint_brep.GetVolume()
    after_volume = embossed.GetVolume()
    log("InfinityFlex2: ID embossing: {0} projected letter solids, {1:.6f} -> {2:.6f} mm^3.".format(
        len(projected_letters), before_volume, after_volume))
    if not math.isfinite(after_volume) or not 0 < after_volume < before_volume:
        raise RuntimeError("InfinityFlex2: ID embossing did not remove material.")
    return IDEmbossingGunResult(embossed, projected_letters)


LIP_MIDPOINT_WALL_FRACTION = 0.5


def comfort_lip_trimmers(
    splint_brep: Brep,
    joint_centroid: Point3d,
    outer_shell_brep: Brep,
    inner_shell_brep: Brep,
    distal_cut_line: LineCurve,
    proximal_cut_line: LineCurve,
    *,
    debug=None,
) -> ComfortLipTrimmersResult:
    """Relieve each lip through two inner-shell points and a tunable bottom point."""
    import FeatureIdentification
    reload(FeatureIdentification)

    if not splint_brep.IsValid or not splint_brep.IsSolid or not joint_centroid.IsValid:
        raise ValueError("comfort_lip_trimmers requires a closed body and valid centroid.")
    data = debug if debug is not None else {}
    cutters = []
    for end, cut in (("distal", distal_cut_line), ("proximal", proximal_cut_line)):
        plane = Plane(cut.PointAtStart, cut.PointAtEnd - cut.PointAtStart, Vector3d.YAxis)
        sample_debug = {}
        sampled = SplintFinishing.sample_lip_landmarks(
            plane, outer_shell_brep, inner_shell_brep,
            lateral_offset_degrees=74.0, mid_angle_degrees=0.0,
            lateral_boundary="inner", wall_fraction=LIP_MIDPOINT_WALL_FRACTION, debug=sample_debug)
        y_min, y_max = sorted((sampled["lateral_minus"], sampled["lateral_plus"]),
                              key=lambda point: point.Y)
        bottom = sampled["mid"]
        data[end + "_lip_landmarks"] = {"y_min": y_min, "bottom": bottom, "y_max": y_max}
        data[end + "_lip_shell_sections"] = sample_debug["shell_sections"]
        wall_endpoints = sample_debug["wall_endpoints"]
        data[end + "_lip_bottom_wall_range"] = {
            "0.0_inner": wall_endpoints["bore"],
            "1.0_outer": wall_endpoints["outer"],
            "span": LineCurve(wall_endpoints["bore"], wall_endpoints["outer"]),
        }
        first, last = (y_min, y_max) if end == "distal" else (y_max, y_min)
        construction = {}
        data[end + "_cone_construction"] = construction
        cutter = FeatureIdentification.cone_creator_cl(
            joint_centroid, first, bottom, last, debug=construction).brep
        data[end + "_comfort_cutter"] = cutter
        cutters.append((end, cutter))
    current = SplintFinishing.subtract_comfort_cutters(splint_brep, cutters, debug=data)
    result = ComfortLipTrimmersResult(comfort_trimmed_splint_brep=current)
    data.update(result._asdict())
    return result


def top_bands_creation(
    outer_shell_brep: Brep,
    proximal_north_star: Point3d,
    north_star_nudge: Vector3d,
    top_band_width_mm: Union[float, tuple[float, float]],
    distal_north_star: Point3d,
    *,
    proximal_phalanx_axis: LineCurve,
    distal_phalanx_axis: LineCurve,
    debug=None,
) -> TopBandsCreationResult:
    """Aim the end guides along the aligned phalanges before sweeping for clearance.

    Test angles in the graph's order and keep the first clear candidate, not an
    optimized fit. Each guide pivots about its own start and uses the opposite sweep.
    """
    import FeatureIdentification
    reload(FeatureIdentification)

    widths = top_band_width_mm if isinstance(top_band_width_mm, tuple) else (top_band_width_mm,) * 2
    proximal_width, distal_width = widths
    if any(not math.isfinite(width) or width <= 0.0 for width in widths):
        raise ValueError("Top band widths must be positive and finite.")
    data = debug if debug is not None else {}
    proximal_reference = FeatureIdentification.brep_ref_point(
        nudge_amount=north_star_nudge,
        north_star_pt=proximal_north_star,
        brep=outer_shell_brep,
    )
    data["proximal_top_band_reference_point"] = proximal_reference.result_point
    data["proximal_top_band_reference_distance"] = proximal_reference.distance
    distal_reference = FeatureIdentification.brep_ref_point(
        nudge_amount=north_star_nudge,
        north_star_pt=distal_north_star,
        brep=outer_shell_brep,
    )
    data["distal_top_band_reference_point"] = distal_reference.result_point
    data["distal_top_band_reference_distance"] = distal_reference.distance

    def aligned_guide(end, reference, axis, inward_sign, width):
        axis_direction = (axis.PointAtEnd - axis.PointAtStart) * inward_sign
        if not axis_direction.IsValid or not axis_direction.Unitize():
            raise ValueError("InfinityFlex2: invalid {0} phalanx direction.".format(end))
        world_direction = Vector3d.XAxis * inward_sign
        guide = LineCurve(reference, reference + axis_direction * width)
        data[end + "_top_band_world_x_guide_line"] = LineCurve(
            reference, reference + world_direction * width)
        data[end + "_top_band_guide_line"] = guide
        log("InfinityFlex2: {0} top guide tilt={1:+.3f} deg in XZ; "
            "phalanx-axis span {2:.3f} -> {3:.3f} mm before clearance sweep.".format(
                end, math.degrees(math.atan2(axis_direction.Z * inward_sign, axis_direction.X * inward_sign)),
                abs(Vector3d.Multiply(world_direction, axis_direction)) * width, width))
        return guide

    proximal_guide = aligned_guide("proximal", proximal_reference.result_point, proximal_phalanx_axis, 1.0, proximal_width)
    distal_guide = aligned_guide("distal", distal_reference.result_point, distal_phalanx_axis, -1.0, distal_width)
    rotation_plane = Plane(Point3d.Origin, Vector3d.XAxis, Vector3d.ZAxis)
    rotation_check_angles = [90.0 * step / 10 for step in range(11)]
    proximal_top_band = FeatureIdentification.find_non_intersecting_curve_rotation(
        input_brep=outer_shell_brep,
        input_curve=proximal_guide,
        rotation_origin_point=proximal_reference.result_point,
        rotation_plane=rotation_plane,
        test_rotation_degrees=rotation_check_angles,
    )
    if proximal_top_band is None:
        raise RuntimeError("InfinityFlex2: no tested rotation clears the proximal top band.")
    data["proximal_top_band"] = proximal_top_band
    distal_top_band = FeatureIdentification.find_non_intersecting_curve_rotation(
        input_brep=outer_shell_brep,
        input_curve=distal_guide,
        rotation_origin_point=distal_reference.result_point,
        rotation_plane=rotation_plane,
        test_rotation_degrees=[-angle for angle in rotation_check_angles],
    )
    if distal_top_band is None:
        raise RuntimeError("InfinityFlex2: no tested rotation clears the distal top band.")
    result = TopBandsCreationResult(
        proximal_top_band=cast(LineCurve, proximal_top_band),
        distal_top_band=cast(LineCurve, distal_top_band),
    )
    if debug is not None:
        debug.update(result._asdict())
    return result


def line_to_brep_gravitation_cl(
    input_line: LineCurve,
    output_nudge_motion: Vector3d,
    input_brep: Brep,
) -> LineToBrepGravitationCLResult:
    """Move an exterior line to the closest sampled section's Z, then apply its nudge.

    Delegate the graph's six-section sampling and longest-list matching to the shared
    helper; this is section proximity, not the separate ray-based nudge operation.
    """
    import FeatureIdentification
    reload(FeatureIdentification)

    output_line = FeatureIdentification.line_to_brep_gravitation(
        input_line=input_line,
        output_nudge_motion=output_nudge_motion,
        input_brep=input_brep,
    )
    return LineToBrepGravitationCLResult(output_line=output_line)


def bottom_center_band_creation(
    bottom_band_width_mm: float,
    joint_centroid: Point3d,
    outer_shell_brep: Brep,
    *,
    debug=None,
) -> BottomCenterBandCreationResult:
    """Center the bottom-band guide under the oriented joint and gravitate it to the shell.

    The large negative-Z nudges position search geometry outside the body; they do not
    move material. The final -1 mm nudge keeps the reference below the shell surface.
    """
    import FeatureIdentification
    reload(FeatureIdentification)

    reference_nudge_mm = -75.0
    line_nudge_mm = -100.0
    output_nudge_motion = Vector3d(0.0, 0.0, -1.0)
    if not math.isfinite(bottom_band_width_mm) or bottom_band_width_mm <= 0.0:
        raise ValueError("bottom_band_width_mm must be positive and finite.")
    if not joint_centroid.IsValid or not outer_shell_brep.IsValid:
        raise ValueError("A valid oriented joint_centroid and outer_shell_brep are required.")
    data = debug if debug is not None else {}
    document = RhinoDoc.ActiveDoc
    tolerance = document.ModelAbsoluteTolerance if document is not None else 0.001

    slice_surface = cast(Brep, FeatureIdentification.box_center_slice(
        target_brep=outer_shell_brep,
        bbox_plane=Plane.WorldXY,
        choose_side_vector=Vector3d.XAxis,
    ))
    area_properties = AreaMassProperties.Compute(slice_surface)
    if area_properties is None:
        raise RuntimeError("InfinityFlex2: bottom-band slice has no area centroid.")
    slice_centroid = area_properties.Centroid
    area_properties.Dispose()
    slice_origin = Point3d(joint_centroid.X, slice_centroid.Y, slice_centroid.Z)
    if not slice_surface.Translate(slice_origin - slice_centroid):
        raise RuntimeError("InfinityFlex2: bottom-band slice translation failed.")
    data["bottom_band_slice_surface"] = slice_surface

    slice_plane = Plane(slice_origin, Vector3d.XAxis)
    success, section_curves, _ = Intersection.BrepPlane(
        outer_shell_brep, slice_plane, tolerance)
    if not success or section_curves is None or len(section_curves) != 1:
        raise RuntimeError("InfinityFlex2: expected one outer-shell section at the joint.")
    section = section_curves[0]
    data["bottom_band_cross_section"] = section
    reference_point = joint_centroid + Vector3d(0.0, 0.0, reference_nudge_mm)
    data["bottom_band_reference_point"] = reference_point
    success, parameter = section.ClosestPoint(reference_point)
    if not success:
        raise RuntimeError("InfinityFlex2: could not locate the bottom-band anchor.")
    anchor_point = section.PointAt(parameter)
    data["bottom_band_anchor_point"] = anchor_point

    half_width = Vector3d.XAxis * (bottom_band_width_mm / 2.0)
    centered_line = LineCurve(anchor_point - half_width, anchor_point + half_width)
    data["bottom_band_line"] = centered_line
    nudged_line = cast(LineCurve, centered_line.DuplicateCurve())
    if not nudged_line.Translate(Vector3d(0.0, 0.0, line_nudge_mm)):
        raise RuntimeError("InfinityFlex2: bottom-band line nudge failed.")
    data["bottom_band_nudged_line"] = nudged_line

    gravitation = line_to_brep_gravitation_cl(
        input_line=nudged_line,
        output_nudge_motion=output_nudge_motion,
        input_brep=outer_shell_brep,
    )
    result = BottomCenterBandCreationResult(bottom_band=gravitation.output_line)
    if debug is not None:
        debug.update(result._asdict())
    return result


def finger_preform_solid(axial_band_thickness_mm: float, root_circ: float,
                         mid_circ: float, tip_circ: float, flexion_degrees: float,
                         inter_phalanx_distance: float, extent_band_width: float,
                         *, midpoint_distances=None, band_middle_distances=None, extent_band_widths=None,
                         debug=None) -> FingerPreformSolidResult:
    """Subtract the untrimmed finger core from a thickened, PIP-centered trimmed shell.

    Proximal and distal inputs are shaft circumferences, so extrapolate the neighboring joint
    circumferences. Preserve the full distance for both phalanx lengths and halve it
    only when locating the trim ends. Lengths and circumferences are millimeters.
    """
    import FingerPreform
    reload(FingerPreform)
    preform = FingerPreform.build_finger_preform(
        axial_band_thickness_mm, root_circ, mid_circ, tip_circ, flexion_degrees,
        inter_phalanx_distance, extent_band_width, midpoint_distances=midpoint_distances,
        band_middle_distances=band_middle_distances, extent_band_widths=extent_band_widths, debug=debug,
    )
    return FingerPreformSolidResult(
        inner_shell_brep=preform.inner_shell_brep,
        outer_shell_brep=preform.outer_shell_brep,
        shell_components=preform.shell_components,
        material_shell_brep=preform.material_shell_brep,
        splint_centerline=preform.splint_centerline,
        mid_r=preform.mid_r,
    )


_PhaseResult = TypeVar("_PhaseResult")


def _run_phase(
    tracker: PhaseTracker,
    number: float,
    title: str,
    build: Callable[..., _PhaseResult],
    debug,
    **inputs,
) -> _PhaseResult:
    """Preserve partial construction on failure and register only completed phases.

    Group functions populate their own named outputs in the phase-local debug dict.
    Merge it before PhaseTracker can raise StopAfterPhase so early-stop previews work.
    """
    phase_debug = {}
    try:
        result = build(debug=phase_debug, **inputs)
    finally:
        if debug is not None:
            debug.update(phase_debug)
    tracker.log_phase(number, title, **phase_debug)
    return result


class InfinityFlex2Generator(SplintGenerator):
    """Orchestrate the Python pipeline without changing production InfinityFlex routing."""

    GEO_ALGORITHM_NAME = "InfinityFlex2"

    def generate(self, raw_data, object_id, debug=None, stop_after=None, *, label=None):
        """Build the named phases and return a smoothed mesh plus its source Brep.

        Keep patient-input extraction and explicit inter-phase wiring here. The harness
        or production runner owns export; this method never writes mesh files.
        """
        if not isinstance(raw_data, dict):
            raise TypeError("raw_data must be a decoded measurements object.")
        if "splints" in raw_data:
            return self._generate_batch(raw_data["splints"], object_id)

        distance_keys = ("proximal_inter_phalanx_distance_mm", "distal_inter_phalanx_distance_mm")
        length_keys = ("proximal_phalanx_length_mm", "distal_phalanx_length_mm")
        midpoint_distances = None
        split_keys = tuple(key for key in distance_keys + length_keys if key in raw_data)
        if split_keys:
            if "inter_phalanx_distance_mm" in raw_data or split_keys not in (distance_keys, length_keys):
                raise ValueError("Provide the total distance, both phalanx lengths, or both legacy midpoint distances.")
            measurements = tuple(float(raw_data[key]) for key in split_keys)
            if not all(math.isfinite(value) and value > 0 for value in measurements):
                raise ValueError("Split measurements must be positive and finite.")
            midpoint_distances = (tuple(value / 2 for value in measurements)
                                  if split_keys == length_keys else measurements)

        span = sum(midpoint_distances) if midpoint_distances is not None else raw_data["inter_phalanx_distance_mm"]

        def read_adjustment(key, default, minimum, maximum=math.inf):
            value = raw_data.get(key, default)
            if type(value) not in (int, float) or not math.isfinite(value) or not minimum <= value <= maximum:
                raise ValueError(f"Invalid adjustment for {key}.")
            return value

        wall_thickness = AXIAL_BAND_THICKNESS_MM + read_adjustment("wall_thickness_augmentation_mm", 0, -0.25, 1)
        extent_band_widths = tuple(
            EXTENT_BAND_STRAP_WIDTH_MM + read_adjustment(f"{side}_band_width_augmentation_mm", 0, -2, 3)
            for side in ("proximal", "distal")
        )
        band_middle_distances = tuple(
            read_adjustment(key, default, 0.01) if key in raw_data else default
            for key, default in zip(("joint_to_root_band_middle_mm", "joint_to_tip_band_middle_mm"),
                                    midpoint_distances or (span / 2.0, span / 2.0))
        )

        log(json.dumps({
            "algorithm": self.GEO_ALGORITHM_NAME,
            "object_id": object_id,
            "raw_data": raw_data,
        }, indent=2, sort_keys=True))

        tracker = PhaseTracker(debug=debug, stop_after=stop_after, log_fn=log)
        tracker.log_phase(0.0, "inputs", raw_data=raw_data, object_id=object_id)
        preform = _run_phase(
            tracker, 1.0, "finger preform solid", finger_preform_solid, debug,
            axial_band_thickness_mm=wall_thickness,
            root_circ=raw_data["root_circumference_mm"],
            mid_circ=raw_data["mid_circumference_mm"],
            tip_circ=raw_data["tip_circumference_mm"],
            flexion_degrees=raw_data["flexion_degrees"],
            inter_phalanx_distance=span,
            midpoint_distances=midpoint_distances,
            extent_band_width=EXTENT_BAND_STRAP_WIDTH_MM,
            band_middle_distances=band_middle_distances,
            extent_band_widths=extent_band_widths,
        )
        centerline_geometry = _run_phase(
            tracker, 2.0, "central finger line geometry", central_finger_line_geometry, debug,
            splint_centerline=preform.splint_centerline,
        )
        alignment = _run_phase(
            tracker, 3.0, "alignment work", alignment_work, debug,
            first_segment_start=centerline_geometry.first_segment_start,
            second_segment_end=centerline_geometry.second_segment_end,
        )
        orientation = _run_phase(
            tracker, 4.0, "preform orientation adjustment", preform_orientation_adjustment, debug,
            outer_shell_brep=preform.outer_shell_brep,
            material_shell_brep=preform.material_shell_brep,
            average_center_line=alignment.average_center_line,
            first_segment_direction=centerline_geometry.first_segment_direction,
            inner_shell_brep=preform.inner_shell_brep,
            first_segment_line=centerline_geometry.first_segment_line,
            second_segment_line=centerline_geometry.second_segment_line,
            shell_components=preform.shell_components,
        )
        band = _run_phase(
            tracker, 5.0, "bottom center band creation", bottom_center_band_creation, debug,
            bottom_band_width_mm=CENTRAL_BAND_STRAP_WIDTH_MM,
            joint_centroid=orientation.joint_centroid,
            outer_shell_brep=orientation.outer_shell_brep,
        )
        top_bands = _run_phase(
            tracker, 6.0, "top bands creation", top_bands_creation, debug,
            outer_shell_brep=orientation.outer_shell_brep,
            proximal_north_star=Point3d(-200.0, 0.0, 100.0),
            north_star_nudge=Vector3d(0.0, 0.0, 3.0),
            top_band_width_mm=extent_band_widths,
            distal_north_star=Point3d(300.0, 0.0, 100.0),
            proximal_phalanx_axis=orientation.first_segment_line,
            distal_phalanx_axis=orientation.second_segment_line,
        )
        cutter_profile = _run_phase(
            tracker, 7.0, "side cutter profile", side_cutter_profile, debug,
            central_band=band.bottom_band,
            proximal_band=top_bands.proximal_top_band,
            distal_band=top_bands.distal_top_band,
            central_band_width_mm=CENTRAL_BAND_STRAP_WIDTH_MM,
            mid_joint_rise_factor=MID_JOINT_RISE_FACTOR,
        )
        cutter_extrusions = _run_phase(
            tracker, 8.0, "side cutter extrusions", side_cutter_extrusions, debug,
            cutter_curve=cutter_profile.cutter_curve,
            outer_shell_brep=orientation.outer_shell_brep,
            distal_cut_line=cutter_profile.distal_cut_line,
            proximal_cut_line=cutter_profile.proximal_cut_line,
            inner_shell_brep=orientation.inner_shell_brep,
            nudge_mm=-50.0,
        )
        body = _run_phase(
            tracker, 9.0, "splint body intersection", splint_body_intersection, debug,
            material_shell_brep=orientation.material_shell_brep,
            side_cutter_volume=cutter_extrusions.side_cutter_volume,
        )
        indicator_debug = {}
        indicator_trace = SplintFinishing.distal_indicator_trace(
            top_bands.distal_top_band, orientation.outer_shell_brep, cutter_extrusions.side_cutter_volume,
            cutter_profile.distal_cut_line, debug=indicator_debug)

        def place_indicator(*, debug, **inputs):
            debug.update(indicator_debug)
            return direction_indicator(debug=debug, **inputs)

        indicator = _run_phase(
            tracker, 10.0, "direction indicator", place_indicator, debug,
            splint_body=body.splint_body,
            placement_brep=orientation.outer_shell_brep,
            tip_top_band=indicator_trace,
            wall_thickness_mm=wall_thickness,
            north_star_nudge_mm=5.0,
            nub_position_parameter=0.5,
            nub_sinking_factor=-0.4,
            ball_r_to_wall_ratio=0.65,
        )
        comfort = _run_phase(
            tracker, 11.0, "comfort lip trimmers", comfort_lip_trimmers, debug,
            splint_brep=indicator.finished_splint,
            joint_centroid=orientation.joint_centroid,
            outer_shell_brep=orientation.outer_shell_brep,
            inner_shell_brep=orientation.inner_shell_brep,
            distal_cut_line=cutter_profile.distal_cut_line,
            proximal_cut_line=cutter_profile.proximal_cut_line,
        )
        embossed = _run_phase(
            tracker, 12.0, "ID embossing gun", id_embossing_gun, debug,
            finished_splint_brep=comfort.comfort_trimmed_splint_brep,
            object_id=f"{object_id}\n{label}" if label is not None else object_id,
            wall_thickness_mm=wall_thickness,
            projection_centroid=orientation.joint_centroid,
            mid_r=preform.mid_r,
            projection_origin_z_factor=0.3,
            north_star_nudge_mm=100.0,
            # The two-line batch mark needs more clearance from the lip on small DIP splints.
            lower_angle_from_lip_degrees=-27.0 if label is not None else -15.0,
            text_size=2.0 if label is not None else 2.7,
            extrusion_depth_factor=0.5,
        )
        slitted = _run_phase(
            tracker, 13.0, "slit bot", slit_bot, debug,
            include_slit=raw_data.get("include_slit", False),
            splint_brep=embossed.splint_with_embossed_id,
            slit_thickness=0.3,
            slit_panel_z_factor=-0.7,
        )
        build_plate = _run_phase(
            tracker, 14.0, "orienting to build plate", orienting_to_build_plate, debug,
            splint_brep_w_slit=slitted.splint_brep_w_slit,
            distal_cut_line=cutter_profile.distal_cut_line,
        )
        smoothed = _run_phase(
            tracker, 15.0, "joining and smoothing", joining_and_smoothing, debug,
            oriented_splint=build_plate.oriented_splint,
            preserve_small_lettering=label is not None,
        )
        return SplintResult(
            mesh=smoothed.final_smooth_splint,
            solid=build_plate.oriented_splint,
            metadata={
                "algorithm": self.GEO_ALGORITHM_NAME,
                "object_id": object_id,
                "status": "smoothed_mesh",
                "mid_radius_mm": preform.mid_r,
            },
        )

    def _generate_batch(self, splints, object_id):
        if not isinstance(splints, list) or not 2 <= len(splints) <= 18:
            raise ValueError("Flex 2 batch requires 2 to 18 splints.")

        meshes = []
        labels = []
        plate_size = 250.0
        gap = 5.0
        next_x, next_y, row_height = gap, gap, 0.0
        for index, splint in enumerate(splints, start=1):
            label = splint.get("label") if isinstance(splint, dict) else None
            if not isinstance(label, str) or not re.fullmatch(r"(?=.*[A-Z0-9])[A-Z0-9-]{1,4}", label):
                raise ValueError(f"Splint {index}: invalid embossing label.")
            inputs = splint.get("inputs")
            if not isinstance(inputs, dict) or "splints" in inputs:
                raise ValueError(f"Splint {index} ({label}): expected Flex 2 measurements.")
            log(f"Generating {index} of {len(splints)} ({label})")
            try:
                mesh = self.generate(inputs, object_id, label=label).mesh.DuplicateMesh()
            except Exception as error:
                raise RuntimeError(f"Splint {index} ({label}) failed: {error}") from error
            bounds = mesh.GetBoundingBox(True)
            width, height = bounds.Max.X - bounds.Min.X, bounds.Max.Y - bounds.Min.Y
            if not bounds.IsValid or width > plate_size - 2 * gap:
                raise ValueError(f"Splint {index} ({label}) does not fit the build plate.")
            if next_x + width + gap > plate_size:
                next_x, next_y, row_height = gap, next_y + row_height + gap, 0.0
            if next_y + height + gap > plate_size:
                raise ValueError(f"Batch does not fit the build plate at splint {index} ({label}).")
            if not mesh.Translate(next_x - bounds.Min.X, next_y - bounds.Min.Y, -bounds.Min.Z):
                raise RuntimeError(f"Could not place splint {index} ({label}) on the build plate.")
            meshes.append(mesh)
            labels.append(label)
            next_x += width + gap
            row_height = max(row_height, height)
        return SplintResult(mesh=meshes, solid=None, metadata={
            "algorithm": self.GEO_ALGORITHM_NAME,
            "object_id": object_id,
            "status": "smoothed_mesh",
            "member_count": len(meshes),
            "labels": labels,
        })