"""Shared Infinity band-profile construction, wall sections, and body selection."""

import math
from importlib import reload
from typing import NamedTuple, cast

from Rhino import RhinoDoc
from Rhino.Geometry import (
    BlendContinuity, Brep, BrepSolidOrientation, Curve, LineCurve, Plane, Point3d,
    Surface, Transform, Vector3d,
)
from Rhino.Geometry.Intersect import Intersection
from splintcommon import log


class SideCutterProfileResult(NamedTuple):
    proximal_cut_line: LineCurve
    distal_cut_line: LineCurve
    cutter_curve: Curve


class SideCutterExtrusionsResult(NamedTuple):
    side_cutter_surface: Brep
    side_cutter_volume: Brep
    distal_outer_section_curves: list[Curve]
    proximal_outer_section_curves: list[Curve]
    distal_inner_section_curves: list[Curve]
    proximal_inner_section_curves: list[Curve]


class SplintBodyIntersectionResult(NamedTuple):
    splint_body: Brep


def side_cutter_profile(
    central_band: LineCurve, proximal_band: LineCurve, distal_band: LineCurve,
    central_band_width_mm: float, mid_joint_rise_factor: float,
    *, connection_bulge: float = 0.6, debug=None,
) -> SideCutterProfileResult:
    """Connect three band guides with slanted ends and a G2 blend, then project onto XZ.

    The historical bottom/top argument names refer to the central/extent guides;
    a signed rise factor also supports Extend's opposite-side construction.
    """
    if not all(line.IsValid for line in (central_band, proximal_band, distal_band)):
        raise ValueError("side_cutter_profile requires three valid band lines.")
    if not math.isfinite(central_band_width_mm) or central_band_width_mm <= 0.0:
        raise ValueError("central_band_width_mm must be positive and finite.")
    if not math.isfinite(mid_joint_rise_factor):
        raise ValueError("mid_joint_rise_factor must be finite.")
    if not math.isfinite(connection_bulge) or connection_bulge <= 0.0:
        raise ValueError("connection_bulge must be positive and finite.")
    data = debug if debug is not None else {}
    document = RhinoDoc.ActiveDoc
    tolerance = document.ModelAbsoluteTolerance if document is not None else 0.001
    bottom_left = central_band.PointAtStart
    bottom_right = central_band.PointAtEnd
    root_outer = proximal_band.PointAtStart
    root_inner = proximal_band.PointAtEnd
    tip_outer = distal_band.PointAtStart
    tip_inner = distal_band.PointAtEnd
    central_point = central_band.PointAtNormalizedLength(0.5) + Vector3d(
        0.0, 0.0, central_band_width_mm * mid_joint_rise_factor)
    root_midpoint = LineCurve(root_inner, central_point).PointAtNormalizedLength(0.5)
    tip_midpoint = LineCurve(central_point, tip_inner).PointAtNormalizedLength(0.5)
    data.update(
        side_cutter_central_point=central_point, side_cutter_root_midpoint=root_midpoint,
        side_cutter_tip_midpoint=tip_midpoint,
    )
    proximal_cut_line = LineCurve(bottom_left, root_outer)
    distal_cut_line = LineCurve(tip_outer, bottom_right)
    data.update(proximal_cut_line=proximal_cut_line, distal_cut_line=distal_cut_line)
    segments = [
        LineCurve(bottom_right, bottom_left), proximal_cut_line,
        LineCurve(root_outer, root_inner), LineCurve(root_inner, root_midpoint),
        LineCurve(tip_midpoint, tip_inner), LineCurve(tip_inner, tip_outer), distal_cut_line,
    ]
    joined = Curve.JoinCurves(segments, tolerance)
    if joined is None or len(joined) != 1 or joined[0].IsClosed:
        raise RuntimeError("Band cutter: segments must form one open outline.")
    outline = joined[0]
    data["side_cutter_open_outline"] = outline
    blend = Curve.CreateBlendCurve(
        outline, outline, BlendContinuity.Curvature, connection_bulge, connection_bulge)
    if blend is None or not blend.IsValid:
        raise RuntimeError("Band cutter: central blend failed.")
    data["side_cutter_blend"] = blend
    closed = Curve.JoinCurves([outline, blend], tolerance)
    if closed is None or len(closed) != 1:
        raise RuntimeError("Band cutter: blend did not join the outline.")
    profile = closed[0]
    if not profile.IsClosed and not profile.MakeClosed(tolerance):
        raise RuntimeError("Band cutter: outline could not be closed.")
    data["side_cutter_unprojected_profile"] = profile
    projection_plane = Plane(Point3d.Origin, Vector3d.XAxis, Vector3d.ZAxis)
    cutter_curve = Curve.ProjectToPlane(profile, projection_plane)
    if cutter_curve is None or not cutter_curve.IsValid or not cutter_curve.IsClosed:
        raise RuntimeError("Band cutter: projected curve must be valid and closed.")
    result = SideCutterProfileResult(proximal_cut_line, distal_cut_line, cutter_curve)
    if debug is not None:
        debug.update(result._asdict())
    return result


def side_cutter_extrusions(
    cutter_curve: Curve, outer_shell_brep: Brep, distal_cut_line: LineCurve,
    proximal_cut_line: LineCurve, inner_shell_brep: Brep, nudge_mm: float,
    *, debug=None,
) -> SideCutterExtrusionsResult:
    """Extrude the profile across Y, retaining every inner/outer lip-section fragment."""
    if not math.isfinite(nudge_mm) or nudge_mm == 0.0:
        raise ValueError("nudge_mm must be finite and nonzero.")
    if not cutter_curve.IsValid or not cutter_curve.IsClosed:
        raise ValueError("cutter_curve must be valid and closed.")
    if not all(geometry.IsValid for geometry in (
        outer_shell_brep, inner_shell_brep, distal_cut_line, proximal_cut_line,
    )):
        raise ValueError("side_cutter_extrusions requires valid oriented shells and slants.")
    data = debug if debug is not None else {}
    document = RhinoDoc.ActiveDoc
    tolerance = document.ModelAbsoluteTolerance if document is not None else 0.001
    translation = Transform.Translation(Vector3d.YAxis * nudge_mm)
    extrusion_direction = Vector3d.YAxis * (-2.0 * nudge_mm)
    moved_curve = cutter_curve.DuplicateCurve()
    moved_tip = distal_cut_line.DuplicateCurve()
    moved_tail = proximal_cut_line.DuplicateCurve()
    for geometry in (moved_curve, moved_tip, moved_tail):
        if not geometry.Transform(translation):
            raise RuntimeError("Band cutter: translation failed.")
    data["side_cutter_moved_curve"] = moved_curve
    surfaces = Brep.CreatePlanarBreps(moved_curve, tolerance)
    if surfaces is None or len(surfaces) != 1 or surfaces[0].Faces.Count != 1:
        raise RuntimeError("Band cutter: boundary must produce one planar face.")
    side_cutter_surface = surfaces[0]
    data["side_cutter_surface"] = side_cutter_surface
    path = LineCurve(Point3d.Origin, Point3d.Origin + extrusion_direction)
    side_cutter_volume = side_cutter_surface.Faces[0].CreateExtrusion(path, True)
    if side_cutter_volume is None or not side_cutter_volume.IsValid or not side_cutter_volume.IsSolid:
        raise RuntimeError("Band cutter: extrusion must be a valid closed solid.")
    if side_cutter_volume.SolidOrientation == BrepSolidOrientation.Inward:
        log("Band cutter: reversing inward volume orientation.")
        side_cutter_volume.Flip()
    data["side_cutter_volume"] = side_cutter_volume
    sheets = {}
    for name, line in (("tip", moved_tip), ("tail", moved_tail)):
        surface = Surface.CreateExtrusion(line, extrusion_direction)
        if surface is None:
            raise RuntimeError("Band cutter: {0} slant extrusion failed.".format(name))
        sheet = surface.ToBrep()
        if sheet is None or not sheet.IsValid:
            raise RuntimeError("Band cutter: {0} slant sheet is invalid.".format(name))
        sheets[name] = sheet
        data[name + "_slant_surface"] = sheet
    intersections = {}
    for key, shell, sheet in (
        ("distal_outer_section_curves", outer_shell_brep, sheets["tip"]),
        ("proximal_outer_section_curves", outer_shell_brep, sheets["tail"]),
        ("distal_inner_section_curves", inner_shell_brep, sheets["tip"]),
        ("proximal_inner_section_curves", inner_shell_brep, sheets["tail"]),
    ):
        success, curves, _ = Intersection.BrepBrep(shell, sheet, tolerance)
        if not success:
            raise RuntimeError("Band cutter: {0} intersection failed.".format(key))
        intersections[key] = list(curves) if curves is not None else []
        data[key] = intersections[key]
    result = SideCutterExtrusionsResult(
        side_cutter_surface, side_cutter_volume,
        intersections["distal_outer_section_curves"], intersections["proximal_outer_section_curves"],
        intersections["distal_inner_section_curves"], intersections["proximal_inner_section_curves"],
    )
    if debug is not None:
        debug.update(result._asdict())
    return result


def splint_body_intersection(material_shell_brep: Brep, side_cutter_volume: Brep,
                             *, debug=None) -> SplintBodyIntersectionResult:
    """Require one validated body from shell/profile intersection, never discard disconnected pieces."""
    import BrepIntersection
    reload(BrepIntersection)

    pieces, success, method = BrepIntersection.robust_brep_intersection(
        brep_a=material_shell_brep, brep_b=side_cutter_volume)
    if debug is not None:
        debug.update(splint_body_intersection_pieces=pieces, splint_body_intersection_method=method)
    if not success or len(pieces) != 1:
        raise RuntimeError("Band cutter: expected one splint body, received {0} pieces.".format(len(pieces)))
    result = SplintBodyIntersectionResult(pieces[0])
    if debug is not None:
        debug.update(result._asdict())
    return result