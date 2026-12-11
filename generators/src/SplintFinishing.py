"""Shared finishing stages for the Infinity splint families."""

import math
from importlib import reload
from typing import NamedTuple, Optional

from Rhino import RhinoDoc
from Rhino.Geometry import Brep, Curve, CurveOrientation, Interval, Plane, PlaneSurface, Point3d, Vector3d
from Rhino.Geometry.Intersect import Intersection
from splintcommon import log


def sample_lip_landmarks(cut_plane: Plane, outer_shell: Brep, inner_shell: Brep, *,
                         lateral_offset_degrees: float, mid_angle_degrees: float,
                         lateral_boundary: str, wall_fraction: float, debug=None) -> dict[str, Point3d]:
    """Sample original shell sections with a low-Z seam and +X-facing winding."""
    if lateral_boundary not in ("inner", "outer") or not 0.0 <= wall_fraction <= 1.0:
        raise ValueError("Expected an inner/outer boundary and a bore-to-outer wall fraction in [0, 1].")
    if not (0.0 < lateral_offset_degrees < 180.0 and math.isfinite(mid_angle_degrees)):
        raise ValueError("Expected a lateral offset in (0, 180) and a finite midpoint angle.")
    document = RhinoDoc.ActiveDoc
    tolerance = document.ModelAbsoluteTolerance if document is not None else 0.001
    if not cut_plane.IsValid or abs(cut_plane.Normal.X) < 1e-9:
        raise ValueError("Lip section requires a valid cut plane that faces along X.")
    normal = cut_plane.Normal if cut_plane.Normal.X > 0 else -cut_plane.Normal
    orientation_plane = Plane(cut_plane.Origin, normal)
    contours = {}
    for boundary, shell in (("inner", inner_shell), ("outer", outer_shell)):
        success, fragments, _ = Intersection.BrepPlane(shell, cut_plane, tolerance)
        joined = Curve.JoinCurves(fragments, tolerance) if success and fragments else []
        if joined is None or len(joined) != 1 or not joined[0].IsClosed:
            raise RuntimeError("Expected one closed {0} shell section on the cut plane.".format(boundary))
        contour = joined[0]
        winding = contour.ClosedCurveOrientation(orientation_plane)
        if winding == CurveOrientation.Undefined:
            raise RuntimeError("Could not determine {0} shell section winding.".format(boundary))
        if winding == CurveOrientation.Clockwise and not contour.Reverse():
            raise RuntimeError("Could not orient {0} shell section.".format(boundary))
        center = contour.GetBoundingBox(True).Center
        north_star = Point3d(center.X, center.Y, center.Z - 10000.0)
        success, seam = contour.ClosestPoint(north_star)
        if not success or not contour.ChangeClosedCurveSeam(seam):
            raise RuntimeError("Could not set the low-Z seam on the {0} shell section.".format(boundary))
        contour.Domain = Interval(0.0, math.tau)
        contours[boundary] = contour

    mid_parameter = math.radians(mid_angle_degrees % 360.0)
    bore_point = contours["inner"].PointAt(mid_parameter)
    outer_point = contours["outer"].PointAt(mid_parameter)
    lateral = contours[lateral_boundary]
    landmarks = {
        "lateral_minus": lateral.PointAt(math.radians((mid_angle_degrees - lateral_offset_degrees) % 360.0)),
        "mid": bore_point + (outer_point - bore_point) * wall_fraction,
        "lateral_plus": lateral.PointAt(math.radians((mid_angle_degrees + lateral_offset_degrees) % 360.0)),
    }
    if debug is not None:
        debug.update(shell_sections=contours, landmarks=landmarks,
                     wall_endpoints={"bore": bore_point, "outer": outer_point})
    return landmarks


def distal_indicator_trace(tip_band: Curve, outer_shell_brep: Brep, side_cutter_volume: Brep,
                           distal_cut_line: Curve, *, debug=None) -> Curve:
    """Return the distal outer-skin trace oriented from the band interior to the cut."""
    document = RhinoDoc.ActiveDoc
    tolerance = document.ModelAbsoluteTolerance if document is not None else 0.001
    guide_midpoint = tip_band.PointAtNormalizedLength(0.5)
    section_plane = Plane(guide_midpoint, Vector3d.XAxis, Vector3d.ZAxis)
    span = outer_shell_brep.GetBoundingBox(True).Diagonal.Length
    panel = PlaneSurface(section_plane, Interval(-span, span), Interval(-span, span)).ToBrep()
    data = debug if debug is not None else {}
    data["indicator_section_panel"] = panel
    pieces = outer_shell_brep.Split(side_cutter_volume, tolerance)
    if not pieces:
        raise RuntimeError("Could not split the outer shell with the Phase 8 cutter volume.")
    fragments = []
    for piece in pieces:
        success, sections, _ = Intersection.BrepBrep(piece, panel, tolerance)
        if success and sections:
            fragments.extend(section for section in sections if side_cutter_volume.IsPointInside(
                section.PointAtNormalizedLength(0.5), tolerance, True))
    traces = Curve.JoinCurves(fragments, tolerance) if fragments else []
    distal_plane = Plane(distal_cut_line.PointAtStart,
                         distal_cut_line.PointAtEnd - distal_cut_line.PointAtStart, Vector3d.YAxis)

    def on_distal_plane(point):
        return abs(distal_plane.DistanceTo(point)) <= tolerance

    candidates = [trace for trace in traces if not trace.IsClosed
                  and on_distal_plane(trace.PointAtStart) != on_distal_plane(trace.PointAtEnd)]
    reference = outer_shell_brep.ClosestPoint(guide_midpoint)
    band_section = min(candidates, key=lambda trace: trace.PointAtNormalizedLength(0.5).DistanceTo(reference),
                       default=None)
    if band_section is None:
        raise RuntimeError("Could not find an outer-shell trace ending on the distal cut plane.")
    if on_distal_plane(band_section.PointAtStart) and not band_section.Reverse():
        raise RuntimeError("Could not orient the distal-band section from proximal to distal.")
    data["indicator_other_outer_traces"] = [trace for trace in traces if trace is not band_section]
    data["indicator_band_section"] = band_section
    data["indicator_band_endpoints"] = {"0.0": band_section.PointAtStart, "1.0": band_section.PointAtEnd}
    return band_section


def subtract_comfort_cutters(splint_brep: Brep, cutters: list[tuple[str, Brep]],
                             *, debug=None) -> Brep:
    """Apply every named comfort cutter, requiring each step to remove material from one closed body."""
    import BrepDifference
    reload(BrepDifference)

    data = debug if debug is not None else {}
    document = RhinoDoc.ActiveDoc
    tolerance = document.ModelAbsoluteTolerance if document is not None else 0.001
    current = splint_brep.DuplicateBrep()
    for name, cutter in cutters:
        before_volume = current.GetVolume()
        trimmed, success, method = BrepDifference.robust_brep_difference(
            minuend=current.DuplicateBrep(), subtrahend=cutter.DuplicateBrep(),
            base_tolerance=tolerance,
        )
        data[name + "_comfort_difference_method"] = method
        if trimmed is not None:
            data[name + "_comfort_trimmed_brep"] = trimmed
        if (not success or trimmed is None or not trimmed.IsValid or not trimmed.IsSolid
                or not trimmed.IsManifold):
            raise RuntimeError("{0} comfort trim did not produce a valid closed manifold solid.".format(name))
        after_volume = trimmed.GetVolume()
        log("{0} comfort trim: {1:.6f} -> {2:.6f} mm^3 via {3}.".format(
            name, before_volume, after_volume, method))
        if not math.isfinite(after_volume) or not 0 < after_volume < before_volume:
            raise RuntimeError("{0} comfort trim did not remove material.".format(name))
        current = trimmed
    return current


class DirectionIndicatorResult(NamedTuple):
    finished_splint: Brep


def direction_indicator(
    splint_body: Brep,
    tip_top_band: Curve,
    wall_thickness_mm: float,
    north_star_nudge_mm: float,
    nub_position_parameter: float,
    nub_sinking_factor: float,
    ball_r_to_wall_ratio: float,
    *,
    recessed: bool = False,
    placement_brep: Optional[Brep] = None,
    anchor_reference_brep: Optional[Brep] = None,
    debug=None,
) -> DirectionIndicatorResult:
    """Place and sink the sphere along the outward normal, then add a nub or cut a recess."""
    import BrepUnion
    import Orienteering
    reload(BrepUnion)
    reload(Orienteering)

    options = dict(
        splint_brep=splint_body,
        tip_top_band_curve=tip_top_band,
        wall_thickness_mm=wall_thickness_mm,
        north_star_nudge_mm=north_star_nudge_mm,
        nub_position_param=nub_position_parameter,
        nub_sinking_factor=nub_sinking_factor,
        ball_r_to_wall_ratio=ball_r_to_wall_ratio,
        placement_brep=placement_brep,
        debug=debug,
    )
    if recessed:
        import BrepDifference
        reload(BrepDifference)
        sphere = Orienteering.direction_indicator_sphere(**options, anchor_reference_brep=anchor_reference_brep)
        finished_splint, success, method = BrepDifference.robust_brep_difference(
            minuend=splint_body, subtrahend=sphere, base_tolerance=0.001)
        if debug is not None:
            debug.update(indicator_boolean_method=method, result=finished_splint)
        if (not success or finished_splint is None or not finished_splint.IsValid
                or not finished_splint.IsSolid or not finished_splint.IsManifold
                or not 0 < finished_splint.GetVolume() < splint_body.GetVolume()):
            raise RuntimeError("Direction indicator recess did not produce a smaller closed manifold solid.")
    else:
        finished_splint = Orienteering.positive_sphere_direction_indicator(**options)
    result = DirectionIndicatorResult(finished_splint=finished_splint)
    if debug is not None:
        debug.update(result._asdict())
    return result