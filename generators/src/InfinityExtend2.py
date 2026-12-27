"""Partial InfinityExtend translation with shared preform, cutter, and recessed-indicator stages."""

import math
from importlib import reload
from typing import NamedTuple, cast

from Rhino import RhinoDoc
from Rhino.Geometry import (
    Brep, Curve, Interval, LineCurve, LoftType,
    Plane, PlaneSurface, Point3d, Transform, Vector3d,
)
from Rhino.Geometry.Intersect import Intersection

import FingerPreform
reload(FingerPreform)
from FingerPreform import FingerPreformResult
from splint_generator import PhaseTracker, SplintGenerator, SplintResult
from splintcommon import log

import FingerAlignment
reload(FingerAlignment)
from FingerAlignment import PreformOrientationAdjustmentResult

import BandCutter
reload(BandCutter)

import SplintFinishing
reload(SplintFinishing)
from SplintFinishing import sample_lip_landmarks

AXIAL_BAND_THICKNESS_MM = 2.5
CENTRAL_BAND_STRAP_WIDTH_MM = 8.5
EXTENT_BAND_STRAP_WIDTH_MM = 6.0
MID_JOINT_RISE_FACTOR = -1.0
SIDE_CUTTER_NUDGE_MM = -30.0
INDICATOR_DISTAL_BAND_FRACTION = 0.5

# Lip midpoint fractions run from the inner bore (0) to the outer wall (1).
UPPER_LIP_LATERAL_OFFSET_DEGREES = 74.0
UPPER_LIP_MIDPOINT_FRACTION = 0.6

LOWER_LIP_LATERAL_OFFSET_DEGREES = 74.0
LOWER_LIP_MIDPOINT_FRACTION = 0.4
ID_TEXT_SIZE_MM = 2.7
ID_DEPTH_WALL_FRACTION = 0.5
ID_LATERAL_ARC_FRACTION = 0.6


class FlexionPreformResult(NamedTuple):
    flexion_degrees: float
    preform: FingerPreformResult


class BandGuidesResult(NamedTuple):
    center_band: LineCurve
    root_band: LineCurve
    tip_band: LineCurve


class BasicBodyResult(NamedTuple):
    profile: BandCutter.SideCutterProfileResult
    wall_sections: BandCutter.SideCutterExtrusionsResult
    splint_body: Brep


class UpperComfortResult(NamedTuple):
    comfort_trimmed_splint_brep: Brep
    tip_comfort_cutter: Brep
    root_comfort_cutter: Brep
    upper_lip_landmarks: dict[str, Point3d]


class LowerComfortResult(NamedTuple):
    comfort_trimmed_splint_brep: Brep
    tip_comfort_cutter: Brep
    root_comfort_cutter: Brep
    lower_lip_landmarks: dict[str, Point3d]


class BuildPlateResult(NamedTuple):
    flat_splint: Brep
    floor_anchor: Point3d


def _id_bore_arc(splint_brep: Brep, inner_shell: Brep, joint_centroid: Point3d,
                 data: dict) -> Curve:
    """Find the central bore trace that the finished band actually retains."""
    document = RhinoDoc.ActiveDoc
    tolerance = document.ModelAbsoluteTolerance if document is not None else 0.001
    bounds = splint_brep.GetBoundingBox(True)
    plane = Plane(joint_centroid, Vector3d.YAxis, Vector3d.ZAxis)
    span = bounds.Diagonal.Length
    panel = PlaneSurface(plane, Interval(-span, span), Interval(-span, span)).ToBrep()
    data["id_section_panel"] = panel
    fragments = []
    for face in splint_brep.Faces:
        success, sections, _ = Intersection.BrepBrep(face.DuplicateFace(False), panel, tolerance)
        if success and sections:
            fragments.extend(section for section in sections if all(
                point.DistanceTo(inner_shell.ClosestPoint(point)) <= 2 * tolerance
                for point in (section.PointAtNormalizedLength(fraction) for fraction in (0.25, 0.5, 0.75))))
    traces = Curve.JoinCurves(fragments, tolerance) if fragments else []
    open_traces = [trace for trace in traces if not trace.IsClosed]
    if not open_traces:
        raise RuntimeError("Could not find an open bore arc on the ID section panel.")
    return max(open_traces, key=lambda trace: trace.GetBoundingBox(True).Max.Z)


def id_embossing_gun(splint_brep: Brep, object_id: str, joint_centroid: Point3d,
                     inner_shell: Brep, *, wall_thickness_mm=AXIAL_BAND_THICKNESS_MM,
                     debug=None, stop_after=None) -> Brep:
    """Recess the ID on the bore side of the central band before print orientation."""
    import TextGun

    if not object_id.strip():
        raise ValueError("ID embossing requires nonempty object ID text.")
    data = debug if debug is not None else {}
    origin = joint_centroid
    bore_arc = _id_bore_arc(splint_brep, inner_shell, origin, data)
    data["id_bore_arc"] = bore_arc
    crown_parameter = max(bore_arc.ExtremeParameters(Vector3d.ZAxis) or [],
                          key=lambda parameter: bore_arc.PointAt(parameter).Z, default=None)
    if crown_parameter is None or not bore_arc.Domain.T0 < crown_parameter < bore_arc.Domain.T1:
        raise RuntimeError("Could not find an interior crown on the ID bore arc.")
    lateral_at_end = bore_arc.PointAtEnd.Y > bore_arc.PointAtStart.Y
    lateral_point = bore_arc.PointAtEnd if lateral_at_end else bore_arc.PointAtStart
    if lateral_point.Y <= origin.Y:
        raise RuntimeError("The ID bore arc has no positive-Y end.")
    lateral_arc = (bore_arc.Trim(crown_parameter, bore_arc.Domain.T1) if lateral_at_end
                   else bore_arc.Trim(bore_arc.Domain.T0, crown_parameter))
    if lateral_arc is None or (not lateral_at_end and not lateral_arc.Reverse()):
        raise RuntimeError("Could not isolate the crown-to-lateral ID arc.")
    crown = lateral_arc.PointAtStart
    target = lateral_arc.PointAtNormalizedLength(ID_LATERAL_ARC_FRACTION)
    aim = target - origin
    if not aim.IsValid or aim.Y <= 0.0:
        raise RuntimeError("ID arc midpoint does not aim toward the positive-Y side.")
    angle = math.atan2(aim.Z, aim.Y)
    projection = Vector3d(0.0, math.cos(angle), math.sin(angle))
    up = Vector3d(0.0, -math.sin(angle), math.cos(angle))
    data.update(id_projection_angle_degrees=math.degrees(angle), id_projection_aim=LineCurve(origin, target),
                id_arc_landmarks={"crown": crown, "positive_y_end": lateral_point, "target": target})
    log("InfinityExtend2: ID projection angle={0:.3f} degrees (arc length {1:.3f} mm, fraction {2:.2f}).".format(
        math.degrees(angle), lateral_arc.GetLength(), ID_LATERAL_ARC_FRACTION))
    embossed, letters, projected, text_plane = TextGun.emboss_text(
        target_brep=splint_brep.DuplicateBrep(), text_content=object_id,
        wall_thickness_mm=wall_thickness_mm, text_size=ID_TEXT_SIZE_MM,
        text_up_vector=up, text_projection_vector=projection,
        extrusion_depth_factor=ID_DEPTH_WALL_FRACTION, projection_origin=origin,
        emboss_inside=True, align_to_surface_normal=True)
    projected = list(projected)
    data["projected_id_letters"] = projected
    if not letters or len(projected) != len(letters):
        raise RuntimeError("ID embossing did not project all letter solids.")
    if (embossed is None or not embossed.IsValid or not embossed.IsSolid or not embossed.IsManifold
            or not 0 < embossed.GetVolume() < splint_brep.GetVolume()):
        raise RuntimeError("ID embossing did not produce a smaller closed manifold solid.")
    PhaseTracker(debug=debug, stop_after=stop_after, log_fn=log).log_phase(
        13, "ID Embossing Gun", splint_with_embossed_id=embossed,
        projected_id_letters=projected, id_text_plane=text_plane, id_projection_aim=data["id_projection_aim"],
        id_section_panel=data["id_section_panel"], id_bore_arc=bore_arc, id_arc_landmarks=data["id_arc_landmarks"])
    return embossed


def orienting_to_build_plate(splint_body: Brep, proximal_cut_line: LineCurve, *,
                             debug=None, stop_after=None) -> BuildPlateResult:
    """Set the proximal cut plane on XY with the body above it."""
    pivot = proximal_cut_line.PointAtNormalizedLength(0.5)
    direction = proximal_cut_line.PointAtEnd - proximal_cut_line.PointAtStart
    if math.hypot(direction.X, direction.Z) <= 1e-9:
        raise ValueError("Build-plate orientation requires a nonzero proximal cut in XZ.")
    angle = math.atan2(direction.Z, direction.X)
    flat_splint = splint_body.DuplicateBrep()
    transform = (Transform.Translation(0.0, 0.0, -pivot.Z)
                 * Transform.Rotation(angle, Vector3d.YAxis, pivot))
    if not flat_splint.Transform(transform):
        raise RuntimeError("Could not orient the proximal cut to the build plate.")
    floor_anchor = Point3d(pivot.X, pivot.Y, 0.0)
    bounds = flat_splint.GetBoundingBox(True)
    if -bounds.Min.Z > bounds.Max.Z:
        flip = Transform.Rotation(math.pi, Vector3d.YAxis, floor_anchor)
        if not flat_splint.Transform(flip):
            raise RuntimeError("Could not turn the splint above the build plate.")
        transform = flip * transform
        bounds = flat_splint.GetBoundingBox(True)
    document = RhinoDoc.ActiveDoc
    tolerance = document.ModelAbsoluteTolerance if document is not None else 0.001
    seating_tolerance = max(tolerance, 0.05)
    if tolerance < abs(bounds.Min.Z) <= seating_tolerance:
        if not flat_splint.Translate(Vector3d(0.0, 0.0, -bounds.Min.Z)):
            raise RuntimeError("Could not seat the proximal cut at build-plate height.")
        transform = Transform.Translation(0.0, 0.0, -bounds.Min.Z) * transform
        log(f"InfinityExtend2: proximal bed seating correction {-bounds.Min.Z:.6f} mm.")
        bounds = flat_splint.GetBoundingBox(True)
    if (not flat_splint.IsValid or not flat_splint.IsSolid or not flat_splint.IsManifold
            or abs(bounds.Min.Z) > tolerance):
        raise RuntimeError(f"The oriented splint does not rest on its proximal cut at Z=0 "
                   f"(minimum Z={bounds.Min.Z:.6f} mm; tolerance={tolerance:.6f} mm).")
    result = BuildPlateResult(flat_splint, floor_anchor)
    PhaseTracker(debug=debug, stop_after=stop_after, log_fn=log).log_phase(
        14, "Orient to build plate", **result._asdict())
    if debug is not None:
        debug["build_plate_transform"] = transform
    return result


def radial_arrangement(members: list[BuildPlateResult], *, debug=None, stop_after=None) -> list[Brep]:
    """Space the print-oriented bodies around an XY circle without rotating them."""
    count = len(members)
    if not count:
        raise ValueError("Radial arrangement requires at least one splint.")
    radius = 0.0
    if count > 1:
        footprint_radius = 0.0
        for member in members:
            bounds = member.flat_splint.GetBoundingBox(True)
            footprint_radius = max(footprint_radius, max(
                math.hypot(corner.X - member.floor_anchor.X, corner.Y - member.floor_anchor.Y)
                for corner in bounds.GetCorners()))
        radius = max(12.0 * count, (2.0 * footprint_radius + 3.0) / (2.0 * math.sin(math.pi / count)))

    arranged_splints = []
    radial_anchors = []
    for index, member in enumerate(members):
        angle = math.tau * index / count
        target = Point3d(radius * math.cos(angle), radius * math.sin(angle), 0.0)
        moved = member.flat_splint.DuplicateBrep()
        if not moved.Translate(target - member.floor_anchor):
            raise RuntimeError("Could not place a splint in the radial layout.")
        arranged_splints.append(moved)
        radial_anchors.append(target)
    PhaseTracker(debug=debug, stop_after=stop_after, log_fn=log).log_phase(
        15, "Radial arrangement", arranged_splints=arranged_splints, radial_anchors=radial_anchors)
    return arranged_splints


def flexion_angles(raw_data: dict) -> list[float]:
    """Prefer a single explicit angle, otherwise include both contracture endpoints."""
    if "flexion_degrees" in raw_data:
        angles = [float(raw_data["flexion_degrees"])]
    else:
        count = raw_data["contracture_flexion_count"]
        if isinstance(count, bool) or not isinstance(count, int) or count < 2:
            raise ValueError("contracture_flexion_count must be an integer of at least two.")
        start = float(raw_data["contracture_flexion_start"])
        end = float(raw_data["contracture_flexion_end"])
        step = (end - start) / (count - 1)
        angles = [start + step * index for index in range(count)]
    if not all(math.isfinite(angle) for angle in angles):
        raise ValueError("Flexion angles must be finite numbers.")
    return angles


def finger_preform_solid(axial_band_thickness_mm: float, root_circ: float,
                         mid_circ: float, tip_circ: float, flexion_degrees: float,
                         inter_phalanx_distance: float, extent_band_width: float,
                         *, midpoint_distances=None, band_middle_distances=None, extent_band_widths=None,
                         debug=None) -> FingerPreformResult:
    """Build one flexion preform, retaining the core model needed by Extend's later stages."""
    return FingerPreform.build_finger_preform(
        axial_band_thickness_mm, root_circ, mid_circ, tip_circ, flexion_degrees,
        inter_phalanx_distance, extent_band_width, midpoint_distances=midpoint_distances,
        band_middle_distances=band_middle_distances, extent_band_widths=extent_band_widths, debug=debug,
    )


def construction_guides(preform: FingerPreformResult, *, debug=None,
                        stop_after=None) -> PreformOrientationAdjustmentResult:
    """Prepare one angle's aligned shells, phalanx axes, and joint center without moving the core model."""
    tracker = PhaseTracker(debug=debug, stop_after=stop_after, log_fn=log)
    axes = FingerAlignment.central_finger_line_geometry(preform.splint_centerline)
    tracker.log_phase(2, "Central finger line geometry", **axes._asdict())
    chord = FingerAlignment.alignment_work(axes.first_segment_start, axes.second_segment_end)
    tracker.log_phase(3, "Alignment reference", **chord._asdict())
    oriented = FingerAlignment.preform_orientation_adjustment(
        outer_shell_brep=preform.outer_shell_brep,
        material_shell_brep=preform.material_shell_brep,
        average_center_line=chord.average_center_line,
        first_segment_direction=axes.first_segment_direction,
        inner_shell_brep=preform.inner_shell_brep,
        first_segment_line=axes.first_segment_line,
        second_segment_line=axes.second_segment_line,
        shell_components=preform.shell_components,
    )
    tracker.log_phase(4, "Preform orientation adjustment", **oriented._asdict())
    return oriented


def center_band_creation(outer_shell_brep: Brep, joint_centroid: Point3d,
                         band_width_mm: float, *, debug=None) -> LineCurve:
    """Anchor above the joint section, then ray-position the full-width guide toward the shell."""
    import FeatureIdentification
    reload(FeatureIdentification)

    if not math.isfinite(band_width_mm) or band_width_mm <= 0.0:
        raise ValueError("Center band width must be positive and finite.")
    data = debug if debug is not None else {}
    document = RhinoDoc.ActiveDoc
    tolerance = document.ModelAbsoluteTolerance if document is not None else 0.001
    section_plane = Plane(joint_centroid, Vector3d.XAxis)
    success, sections, _ = Intersection.BrepPlane(outer_shell_brep, section_plane, tolerance)
    if not success or sections is None or len(sections) != 1:
        raise RuntimeError("InfinityExtend2: expected one outer-shell section at the joint.")
    section = sections[0]
    reference = joint_centroid + Vector3d(0.0, 0.0, 75.0)
    data.update(center_band_section=section, center_band_reference=reference)
    success, parameter = section.ClosestPoint(reference)
    if not success:
        raise RuntimeError("InfinityExtend2: could not locate the center-band anchor.")
    anchor = section.PointAt(parameter)
    half_width = Vector3d.XAxis * (band_width_mm / 2.0)
    launch_offset = Vector3d(0.0, 0.0, 100.0)
    launch_line = LineCurve(anchor - half_width + launch_offset, anchor + half_width + launch_offset)
    data.update(center_band_anchor=anchor, center_band_launch_line=launch_line)
    result = FeatureIdentification.nudge_line_to_brep(
        launch_line, outer_shell_brep, 5, -Vector3d.ZAxis, Vector3d(0.0, 0.0, 1.0))
    if not isinstance(result, LineCurve) or not result.IsValid:
        raise RuntimeError("InfinityExtend2: ray positioning did not produce a valid center-band line.")
    data["center_band"] = result
    return result


def extent_bands_creation(outer_shell_brep: Brep, band_width_mm: float, first_segment_line: LineCurve,
                          second_segment_line: LineCurve, *, extent_band_widths=None,
                          debug=None) -> tuple[LineCurve, LineCurve]:
    """Anchor both fixed-angle guides on the volar rims of the shell."""
    root_width, tip_width = extent_band_widths or (band_width_mm, band_width_mm)
    if any(not math.isfinite(width) or width <= 0.0 for width in (root_width, tip_width)):
        raise ValueError("Extent band width must be positive and finite.")
    data = debug if debug is not None else {}
    document = RhinoDoc.ActiveDoc
    tolerance = document.ModelAbsoluteTolerance if document is not None else 0.001
    reach = outer_shell_brep.GetBoundingBox(True).Diagonal.Length

    def place_band(name, segment, axis_end, signed_width):
        axis = segment.PointAtEnd - segment.PointAtStart
        if not axis.Unitize():
            raise ValueError(f"InfinityExtend2: invalid axis for {name} band.")
        volar = -Vector3d.ZAxis
        volar -= axis * Vector3d.Multiply(volar, axis)
        if not volar.Unitize():
            raise ValueError(f"InfinityExtend2: cannot project volar direction for {name} band.")
        radial = LineCurve(axis_end, axis_end + volar * reach)
        success, overlaps, points = Intersection.CurveBrep(radial, outer_shell_brep, tolerance)
        hits = list(points) if points is not None else []
        for overlap in overlaps if overlaps is not None else ():
            hits.extend((overlap.PointAtStart, overlap.PointAtEnd))
        if not success or not hits:
            raise RuntimeError(f"InfinityExtend2: {name} volar ray did not hit the outer shell.")
        reference = max(hits, key=lambda point: point.DistanceTo(axis_end))
        band = LineCurve(reference, reference + Vector3d.XAxis * signed_width)
        data[name + "_band_reference"] = reference
        data[name + "_band_volar_radius"] = LineCurve(axis_end, reference)
        return band

    return (place_band("root", first_segment_line, first_segment_line.PointAtStart, root_width),
            place_band("tip", second_segment_line, second_segment_line.PointAtEnd, -tip_width))


def band_guides(oriented: PreformOrientationAdjustmentResult, *, extent_band_widths=None, debug=None,
                stop_after=None) -> BandGuidesResult:
    """Construct three guides for one aligned preform without modifying its geometry."""
    tracker = PhaseTracker(debug=debug, stop_after=stop_after, log_fn=log)
    center = center_band_creation(
        oriented.outer_shell_brep, oriented.joint_centroid, CENTRAL_BAND_STRAP_WIDTH_MM, debug=debug)
    tracker.log_phase(5, "Center band creation", center_band=center)
    band_debug = debug if debug is not None else {}
    root, tip = extent_bands_creation(
        oriented.outer_shell_brep, EXTENT_BAND_STRAP_WIDTH_MM, oriented.first_segment_line,
        oriented.second_segment_line, extent_band_widths=extent_band_widths, debug=band_debug)
    tracker.log_phase(6, "Extent bands creation", root_band=root, tip_band=tip,
                      root_band_volar_radius=band_debug["root_band_volar_radius"],
                      tip_band_volar_radius=band_debug["tip_band_volar_radius"])
    return BandGuidesResult(center, root, tip)


def basic_body(oriented: PreformOrientationAdjustmentResult, bands: BandGuidesResult,
               *, debug=None, stop_after=None) -> BasicBodyResult:
    """Cut one angle's hollow preform with the band profile, retaining slants and wall sections."""
    data = debug if debug is not None else {}
    tracker = PhaseTracker(debug=debug, stop_after=stop_after, log_fn=log)
    profile = BandCutter.side_cutter_profile(
        central_band=bands.center_band, proximal_band=bands.root_band, distal_band=bands.tip_band,
        central_band_width_mm=CENTRAL_BAND_STRAP_WIDTH_MM, mid_joint_rise_factor=MID_JOINT_RISE_FACTOR,
        connection_bulge=0.6, debug=data,
    )
    tracker.log_phase(7, "Side cutter profile", **profile._asdict())
    sections = BandCutter.side_cutter_extrusions(
        cutter_curve=profile.cutter_curve, outer_shell_brep=oriented.outer_shell_brep,
        distal_cut_line=profile.distal_cut_line, proximal_cut_line=profile.proximal_cut_line,
        inner_shell_brep=oriented.inner_shell_brep, nudge_mm=SIDE_CUTTER_NUDGE_MM, debug=data,
    )
    tracker.log_phase(8, "Side cutter extrusions", **sections._asdict())
    body = BandCutter.splint_body_intersection(
        material_shell_brep=oriented.material_shell_brep,
        side_cutter_volume=sections.side_cutter_volume, debug=data,
    )
    tracker.log_phase(9, "Splint body intersection", **body._asdict())
    return BasicBodyResult(profile, sections, body.splint_body)


def direction_indicator(splint_body: Brep, tip_band: LineCurve, outer_shell_brep: Brep,
                        *, phase9_body: Brep, side_cutter_volume: Brep, distal_cut_line: LineCurve,
                        wall_thickness_mm=AXIAL_BAND_THICKNESS_MM, debug=None) -> SplintFinishing.DirectionIndicatorResult:
    """Place on the untrimmed distal outer skin; subtract the sphere after lip trimming."""
    if not 0.0 < INDICATOR_DISTAL_BAND_FRACTION < 1.0:
        raise ValueError("Indicator band fraction must be strictly between zero and one.")
    data = debug if debug is not None else {}
    band_section = SplintFinishing.distal_indicator_trace(
        tip_band, outer_shell_brep, side_cutter_volume, distal_cut_line, debug=data)
    return SplintFinishing.direction_indicator(
        splint_body=splint_body, tip_top_band=band_section,
        wall_thickness_mm=wall_thickness_mm,
        north_star_nudge_mm=5.0, nub_position_parameter=INDICATOR_DISTAL_BAND_FRACTION,
        nub_sinking_factor=0.1, ball_r_to_wall_ratio=0.68,
        recessed=True, placement_brep=outer_shell_brep, anchor_reference_brep=phase9_body, debug=data,
    )


def upper_comfort_trimming(splint_brep: Brep, *, profile: BandCutter.SideCutterProfileResult,
                           oriented: PreformOrientationAdjustmentResult, debug=None,
                           stop_after=None) -> UpperComfortResult:
    """Build and subtract the two upper-stage frustums, retaining their construction points for preview."""
    import FeatureIdentification

    data = debug if debug is not None else {}
    if not splint_brep.IsValid or not splint_brep.IsSolid or not splint_brep.IsManifold:
        raise ValueError("Comfort trimming requires a closed manifold body.")
    ray_origin = splint_brep.GetBoundingBox(True).Center
    data["upper_comfort_center"] = ray_origin
    lip_landmarks = {}
    shell_sections = {}

    # Each circle uses the two lateral points with the interpolated point between them.
    # Near/far sections lie 5 mm before/after each landmark along its ray from the origin.
    named_cutters = []
    for lip_name, cut_line in (("tip", profile.distal_cut_line), ("root", profile.proximal_cut_line)):
        cut_plane = Plane(cut_line.PointAtStart, cut_line.PointAtEnd - cut_line.PointAtStart, Vector3d.YAxis)
        construction = {}
        sampled = sample_lip_landmarks(
            cut_plane, oriented.outer_shell_brep, oriented.inner_shell_brep,
            lateral_offset_degrees=UPPER_LIP_LATERAL_OFFSET_DEGREES, mid_angle_degrees=180.0,
            lateral_boundary="inner", wall_fraction=UPPER_LIP_MIDPOINT_FRACTION, debug=construction)
        shell_sections[lip_name] = construction["shell_sections"]
        point_y_min, point_y_max = sorted((sampled["lateral_minus"], sampled["lateral_plus"]),
                                         key=lambda point: point.Y)
        lip_landmarks.update({lip_name + "_y_min": point_y_min, lip_name + "_mid": sampled["mid"],
                              lip_name + "_y_max": point_y_max})
        cone_debug = {}
        data[lip_name + "_upper_cone_construction"] = cone_debug
        frustum_cutter = FeatureIdentification.cone_creator_cl(
            splint_center_point=ray_origin,
            point_a=lip_landmarks[lip_name + "_y_max"],
            point_b=lip_landmarks[lip_name + "_mid"],
            point_c=lip_landmarks[lip_name + "_y_min"],
            far_extension_mm=5.0, near_extension_mm=-5.0, loft_type=LoftType.Tight,
            align_seams=True, debug=cone_debug,
        ).brep
        data[lip_name + "_upper_comfort_cutter"] = frustum_cutter
        named_cutters.append((lip_name + "_upper", frustum_cutter))

    trimmed_splint = SplintFinishing.subtract_comfort_cutters(splint_brep, named_cutters, debug=data)
    result = UpperComfortResult(trimmed_splint, named_cutters[0][1], named_cutters[1][1], lip_landmarks)
    PhaseTracker(debug=debug, stop_after=stop_after, log_fn=log).log_phase(
        10, "Upper lip comfort trimming", upper_lip_shell_sections=shell_sections, **result._asdict())
    return result


def lower_comfort_trimming(splint_brep: Brep, *, profile: BandCutter.SideCutterProfileResult,
                           oriented: PreformOrientationAdjustmentResult, debug=None,
                           stop_after=None) -> LowerComfortResult:
    """Build lower barrels from the original shell sections and subtract them after upper trimming."""
    import FeatureIdentification

    data = debug if debug is not None else {}
    if not splint_brep.IsValid or not splint_brep.IsSolid or not splint_brep.IsManifold:
        raise ValueError("Comfort trimming requires a closed manifold body.")
    # Reverse the root circle's lateral-point order so its barrel extrudes opposite the tip barrel.
    named_cutters = []
    lip_landmarks = {}
    shell_sections = {}
    barrel_sectors = {}
    for lip_name, cut_line in (("tip", profile.distal_cut_line), ("root", profile.proximal_cut_line)):
        cut_plane = Plane(cut_line.PointAtStart, cut_line.PointAtEnd - cut_line.PointAtStart, Vector3d.YAxis)
        construction = {}
        sampled = sample_lip_landmarks(
            cut_plane, oriented.outer_shell_brep, oriented.inner_shell_brep,
            lateral_offset_degrees=LOWER_LIP_LATERAL_OFFSET_DEGREES, mid_angle_degrees=0.0,
            lateral_boundary="outer", wall_fraction=LOWER_LIP_MIDPOINT_FRACTION, debug=construction)
        shell_sections[lip_name] = construction["shell_sections"]
        point_y_min, point_y_max = sorted((sampled["lateral_minus"], sampled["lateral_plus"]),
                                         key=lambda point: point.Y)
        lip_landmarks.update({lip_name + "_y_min": point_y_min, lip_name + "_mid": sampled["mid"],
                              lip_name + "_y_max": point_y_max})
        first_side, last_side = ("y_min", "y_max") if lip_name == "tip" else ("y_max", "y_min")
        barrel_debug = {}
        data[lip_name + "_lower_barrel_construction"] = barrel_debug
        barrel_cutter = FeatureIdentification.barrel_trimmer_cl(
            point_a=lip_landmarks[lip_name + "_" + first_side],
            point_b=lip_landmarks[lip_name + "_mid"],
            point_c=lip_landmarks[lip_name + "_" + last_side],
            debug=barrel_debug,
        )
        data[lip_name + "_lower_comfort_cutter"] = barrel_cutter
        barrel_sectors[lip_name] = barrel_debug["barrel_sector"]
        named_cutters.append((lip_name + "_lower", barrel_cutter))

    trimmed_splint = SplintFinishing.subtract_comfort_cutters(splint_brep, named_cutters, debug=data)
    result = LowerComfortResult(trimmed_splint, named_cutters[0][1], named_cutters[1][1], lip_landmarks)
    PhaseTracker(debug=debug, stop_after=stop_after, log_fn=log).log_phase(
        11, "Lower lip comfort trimming (provisional)",
        lower_comfort_trimmed_splint_brep=trimmed_splint,
        tip_lower_comfort_cutter=named_cutters[0][1], root_lower_comfort_cutter=named_cutters[1][1],
        lower_lip_landmarks=lip_landmarks,
        lower_lip_shell_sections=shell_sections,
        lower_barrel_sectors=barrel_sectors)
    return result


def adjusted_dimensions(raw_data: dict) -> tuple[float, tuple[float, float]]:
    def augmentation(key, minimum, maximum):
        value = raw_data.get(key, 0.0)
        if type(value) not in (int, float) or not minimum <= value <= maximum:
            raise ValueError(f"{key} must be between {minimum} and {maximum} mm.")
        return value

    wall = AXIAL_BAND_THICKNESS_MM + augmentation("wall_thickness_augmentation_mm", -0.25, 1.0)
    widths = tuple(
        EXTENT_BAND_STRAP_WIDTH_MM + augmentation(f"{side}_band_width_augmentation_mm", -2.0, 3.0)
        for side in ("proximal", "distal")
    )
    return wall, (widths[0], widths[1])


def generate_preforms(raw_data: dict, object_id: str, *, debug=None,
                      stop_after=None) -> list[FlexionPreformResult]:
    """Run the translated input and preform stages, not a print-ready splint generator.

    Keep each flexion and its queryable core model together in a Python list.
    Construction and indicator stages are separate; this entrypoint returns only preforms.
    """
    if not isinstance(raw_data, dict) or "params" in raw_data:
        raise ValueError("Expected decoded measurements, not a job envelope.")
    angles = flexion_angles(raw_data)
    dimensions = {}
    length_keys = ("proximal_phalanx_length_mm", "distal_phalanx_length_mm")
    split_keys = tuple(key for key in length_keys if key in raw_data)
    span_key = "inter_phalanx_distance_mm"
    if split_keys and (split_keys != length_keys or span_key in raw_data):
        raise ValueError("Provide either the midpoint span or both full phalanx lengths.")
    for key in ("root_circumference_mm", "mid_circumference_mm", "tip_circumference_mm",
                *(length_keys if split_keys else (span_key,))):
        value = float(raw_data[key])
        if not math.isfinite(value) or value <= 0.0:
            raise ValueError("{0} must be a positive finite measurement.".format(key))
        dimensions[key] = value
    midpoint_distances = tuple(dimensions[key] / 2.0 for key in length_keys) if split_keys else None
    span = sum(midpoint_distances) if midpoint_distances is not None else dimensions[span_key]
    band_keys = ("joint_to_root_band_middle_mm", "joint_to_tip_band_middle_mm")
    band_middle_distances = None
    if any(key in raw_data for key in band_keys):
        defaults = midpoint_distances or (span / 2.0, span / 2.0)
        values = []
        for key, default in zip(band_keys, defaults):
            if key not in raw_data:
                values.append(default)
                continue
            value = raw_data[key]
            if type(value) not in (int, float) or not math.isfinite(value) or value < 0.01:
                raise ValueError(f"{key} must be a finite distance of at least 0.01 mm.")
            values.append(value)
        band_middle_distances = tuple(values)
    wall_thickness, extent_band_widths = adjusted_dimensions(raw_data)
    tracker = PhaseTracker(debug=debug, stop_after=stop_after)
    tracker.log_phase(0, "Inputs", raw_data=dict(raw_data), object_id=object_id,
                      flexion_degrees=angles)
    results = []
    per_angle_debug = []
    try:
        for angle in angles:
            phase_debug = {}
            per_angle_debug.append(phase_debug)
            preform = finger_preform_solid(
                wall_thickness,
                dimensions["root_circumference_mm"], dimensions["mid_circumference_mm"],
                dimensions["tip_circumference_mm"], angle,
                span, EXTENT_BAND_STRAP_WIDTH_MM,
                midpoint_distances=midpoint_distances, band_middle_distances=band_middle_distances,
                extent_band_widths=extent_band_widths, debug=phase_debug,
            )
            results.append(FlexionPreformResult(angle, preform))
    finally:
        if debug is not None:
            debug["preform_debug"] = per_angle_debug
    tracker.log_phase(
        1, "Finger preform solid",
        material_shell_brep=[result.preform.material_shell_brep for result in results],
        splint_centerline=[result.preform.splint_centerline for result in results],
    )
    return results


def finish_meshes(arranged: list[Brep], *, debug=None, stop_after=None):
    """Smooth each member independently to preserve separate printable bodies."""
    from InfinityFlex2 import joining_and_smoothing

    meshes = [joining_and_smoothing(body).final_smooth_splint for body in arranged]
    PhaseTracker(debug=debug, stop_after=stop_after, log_fn=log).log_phase(
        16, "Joining and smoothing", finished_meshes=meshes)
    return meshes


class InfinityExtend2Generator(SplintGenerator):
    GEO_ALGORITHM_NAME = "InfinityExtend2"

    def generate(self, raw_data, object_id, debug=None, stop_after=None):
        def run_stage(stage, target, *args, **kwargs):
            stage_debug = {} if target is not None else None
            try:
                return stage(*args, debug=stage_debug, stop_after=stop_after, **kwargs)
            finally:
                if stage_debug is not None:
                    target.setdefault("_phases", []).extend(stage_debug.pop("_phases", []))
                    target.update(stage_debug)

        preforms = generate_preforms(raw_data, object_id, debug=debug, stop_after=stop_after)
        wall_thickness, extent_band_widths = adjusted_dimensions(raw_data)
        members = []
        member_debug = []
        if debug is not None:
            debug["members"] = member_debug

        for result in preforms:
            stages = {} if debug is not None else None
            if stages is not None:
                member_debug.append(stages)
            preform = result.preform
            oriented = run_stage(construction_guides, stages, preform)
            bands = run_stage(band_guides, stages, oriented, extent_band_widths=extent_band_widths)
            body = run_stage(basic_body, stages, oriented, bands)
            upper = run_stage(upper_comfort_trimming, stages, body.splint_body,
                              profile=body.profile, oriented=oriented)
            lower = run_stage(lower_comfort_trimming, stages, upper.comfort_trimmed_splint_brep,
                              profile=body.profile, oriented=oriented)
            recessed = direction_indicator(
                lower.comfort_trimmed_splint_brep, bands.tip_band, oriented.outer_shell_brep,
                phase9_body=body.splint_body, side_cutter_volume=body.wall_sections.side_cutter_volume,
                distal_cut_line=body.profile.distal_cut_line, wall_thickness_mm=wall_thickness,
                debug=stages).finished_splint
            tracker = PhaseTracker(debug=stages, stop_after=stop_after, log_fn=log)
            if stages is not None:
                tracker.phases.extend(stages["_phases"])
            tracker.log_phase(12, "Orientation recess", orientation_recess_preview=recessed)
            embossed = run_stage(id_embossing_gun, stages, recessed, object_id,
                                 oriented.joint_centroid, oriented.inner_shell_brep,
                                 wall_thickness_mm=wall_thickness)
            members.append(run_stage(orienting_to_build_plate, stages, embossed,
                                     body.profile.proximal_cut_line))

        arranged = run_stage(radial_arrangement, debug, members)
        meshes = run_stage(finish_meshes, debug, arranged)
        return SplintResult(
            mesh=meshes[0] if len(meshes) == 1 else meshes,
            solid=arranged[0] if len(arranged) == 1 else None,
            metadata={"algorithm": self.GEO_ALGORITHM_NAME, "object_id": object_id,
                      "status": "smoothed_mesh", "member_count": len(meshes),
                      "flexion_degrees": [result.flexion_degrees for result in preforms]},
        )