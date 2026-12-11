"""Shared centerline references and rigid preform alignment for Infinity splints."""

import math
from typing import NamedTuple, cast

from Rhino.Geometry import Brep, LineCurve, Plane, Point3d, PolylineCurve, Transform, Vector3d, VolumeMassProperties


class CentralFingerLineGeometryResult(NamedTuple):
    first_segment_line: LineCurve
    first_segment_start: Point3d
    first_segment_end: Point3d
    first_segment_direction: Vector3d
    second_segment_line: LineCurve
    second_segment_end: Point3d


class AlignmentWorkResult(NamedTuple):
    average_center_line: LineCurve


class PreformOrientationAdjustmentResult(NamedTuple):
    material_shell_brep: Brep
    first_orientation_shift_transform: Transform
    outer_shell_brep: Brep
    inner_shell_brep: Brep
    first_segment_line: LineCurve
    second_segment_line: LineCurve
    shell_components: list[Brep]
    joint_centroid: Point3d


def central_finger_line_geometry(splint_centerline: PolylineCurve,
                                 *, debug=None) -> CentralFingerLineGeometryResult:
    """Expose the first two phalanx axes and endpoints in their original order."""
    if splint_centerline is None:
        raise ValueError("splint_centerline is required.")
    success, polyline = splint_centerline.TryGetPolyline()
    if not success or polyline is None or polyline.SegmentCount < 2:
        raise ValueError("splint_centerline must contain at least two straight segments.")
    first_segment = polyline.SegmentAt(0)
    second_segment = polyline.SegmentAt(1)
    if not first_segment.IsValid or not second_segment.IsValid:
        raise ValueError("The first two centerline segments must be valid and nonzero.")
    first_segment_direction = first_segment.Direction
    if not first_segment_direction.Unitize():
        raise ValueError("The first centerline segment has no unit direction.")
    result = CentralFingerLineGeometryResult(
        LineCurve(first_segment), first_segment.From, first_segment.To,
        first_segment_direction, LineCurve(second_segment), second_segment.To,
    )
    if debug is not None:
        debug.update(result._asdict())
    return result


def alignment_work(first_segment_start: Point3d, second_segment_end: Point3d,
                   *, debug=None) -> AlignmentWorkResult:
    """Join the outer centerline endpoints with a straight alignment reference."""
    average_center_line = LineCurve(first_segment_start, second_segment_end)
    if not average_center_line.IsValid:
        raise ValueError("Alignment endpoints must define a valid nonzero line.")
    result = AlignmentWorkResult(average_center_line)
    if debug is not None:
        debug.update(result._asdict())
    return result


def preform_orientation_adjustment(
    outer_shell_brep: Brep, material_shell_brep: Brep, average_center_line: LineCurve,
    first_segment_direction: Vector3d, inner_shell_brep: Brep,
    first_segment_line: LineCurve, second_segment_line: LineCurve,
    shell_components: list[Brep], *, debug=None,
) -> PreformOrientationAdjustmentResult:
    """Align copies about the world origin in XZ, retaining the PIP-sphere centroid."""
    if not average_center_line.IsValid:
        raise ValueError("average_center_line must be a valid nonzero line.")
    if len(shell_components) < 2:
        raise ValueError("shell_components must include the joint at index 1.")
    rotation_plane = Plane(Point3d.Origin, Vector3d.XAxis, Vector3d.ZAxis)
    chord_direction = average_center_line.PointAtEnd - average_center_line.PointAtStart
    angle = Vector3d.VectorAngle(chord_direction, first_segment_direction, rotation_plane)
    if not 0.0 <= angle <= 2.0 * math.pi:
        raise ValueError("Alignment directions must have nonzero projections in the XZ plane.")
    transform = Transform.Rotation(angle, rotation_plane.Normal, rotation_plane.Origin)
    material = material_shell_brep.DuplicateBrep()
    outer = outer_shell_brep.DuplicateBrep()
    inner = inner_shell_brep.DuplicateBrep()
    first = cast(LineCurve, first_segment_line.DuplicateCurve())
    second = cast(LineCurve, second_segment_line.DuplicateCurve())
    components = [component.DuplicateBrep() for component in shell_components]
    for geometry in (material, outer, inner, first, second, *components):
        if not geometry.Transform(transform):
            raise RuntimeError("Finger alignment: preform orientation transform failed.")
    mass = VolumeMassProperties.Compute(components[1])
    if mass is None:
        raise RuntimeError("Finger alignment: joint component has no computable volume centroid.")
    centroid = mass.Centroid
    mass.Dispose()
    if not centroid.IsValid:
        raise RuntimeError("Finger alignment: rotated joint centroid is invalid.")
    result = PreformOrientationAdjustmentResult(
        material, transform, outer, inner, first, second, components, centroid)
    if debug is not None:
        debug.update(result._asdict())
    return result