"""
FeatureIdentification.py
Functions for identifying and extracting geometric features from breps.
"""

import math
from typing import NamedTuple, Optional

from Rhino import RhinoDoc
import Rhino.Geometry as rg
from splintcommon import log


class FeatureIdentificationError(Exception):
    """Raised when feature identification fails."""
    pass


class BrepRefPointResult(NamedTuple):
    result_point: rg.Point3d
    distance: float


class ExtLnPtsCLResult(NamedTuple):
    end_point: rg.Point3d
    extend_line: rg.LineCurve


class ConeCreatorCLResult(NamedTuple):
    brep: rg.Brep


def prepare_closed_curves(input_curves_closed: list[rg.Curve], direction_suggestion_curve: rg.Curve,
                          seam_suggestion_line: Optional[rg.Line] = None, *,
                          tolerance: Optional[float] = None) -> list[rg.Curve]:
    """Copy planar simple closed curves, matching winding before choosing their seams.

    Section normals must not be perpendicular to the reference's directed normal.
    Use an infinite guide line, or the reference's original start point when omitted.
    Reject multiple guide intersections and centered circular guides rather than guessing.
    """
    document = RhinoDoc.ActiveDoc
    if tolerance is None:
        tolerance = document.ModelAbsoluteTolerance if document is not None else 0.001
    if not math.isfinite(tolerance) or tolerance <= 0.0:
        raise FeatureIdentificationError("Curve preparation requires a positive finite tolerance")
    if seam_suggestion_line is not None and (
            not seam_suggestion_line.IsValid or seam_suggestion_line.Length <= tolerance):
        raise FeatureIdentificationError("Seam guide must be a nondegenerate line")

    def directed_normal(curve):
        """Remove fitted-plane sign ambiguity using the curve's actual winding."""
        if curve is None or not curve.IsValid or not curve.IsClosed:
            raise FeatureIdentificationError("Curve preparation requires valid closed curves")
        planar, plane = curve.TryGetPlane(tolerance)
        if not planar or rg.Intersect.Intersection.CurveSelf(curve, tolerance).Count:
            raise FeatureIdentificationError("Curve preparation requires planar simple curves")
        orientation = curve.ClosedCurveOrientation(plane)
        if orientation == rg.CurveOrientation.Undefined:
            raise FeatureIdentificationError("Could not determine closed-curve winding")
        normal = rg.Vector3d(plane.Normal)
        if orientation == rg.CurveOrientation.Clockwise:
            normal.Reverse()
        return normal

    reference_normal = directed_normal(direction_suggestion_curve)
    reference_start = direction_suggestion_curve.PointAtStart
    prepared = []
    for source in input_curves_closed:
        normal = directed_normal(source)
        alignment = rg.Vector3d.Multiply(normal, reference_normal)
        if abs(alignment) < 1e-8:
            raise FeatureIdentificationError("Perpendicular section normals have ambiguous winding")
        curve = source.DuplicateCurve()
        if alignment < 0.0 and not curve.Reverse():
            raise FeatureIdentificationError("Could not reverse closed-curve direction")
        circular, circle = curve.TryGetCircle(tolerance)
        if seam_suggestion_line is None:
            if circular and circle.Plane.ClosestPoint(reference_start).DistanceTo(circle.Center) <= tolerance:
                raise FeatureIdentificationError("Reference start lies on a circle's axis; seam is ambiguous")
            success, parameter = curve.ClosestPoint(reference_start)
        else:
            guide = seam_suggestion_line
            intersection_guide = guide
            if abs(rg.Vector3d.Multiply(guide.Direction, normal)) <= 1e-8 * guide.Length:
                _, plane = curve.TryGetPlane(tolerance)
                intersection_guide = rg.Line(plane.ClosestPoint(guide.From), plane.ClosestPoint(guide.To))
            intersections = rg.Intersect.Intersection.CurveLine(curve, intersection_guide, tolerance, tolerance)
            if intersections.Count > 1 or any(event.IsOverlap for event in intersections):
                raise FeatureIdentificationError("Seam guide intersects a curve more than once or overlaps it")
            if circular and guide.ClosestPoint(circle.Center, False).DistanceTo(circle.Center) <= tolerance:
                raise FeatureIdentificationError("Seam guide passes through a circle's center; seam is ambiguous")
            bounds = [guide.ClosestParameter(point) for point in curve.GetBoundingBox(True).GetCorners()]
            guide_curve = rg.LineCurve(guide.PointAt(min(bounds) - 1.0), guide.PointAt(max(bounds) + 1.0))
            try:
                success, curve_point, _ = curve.ClosestPoints(guide_curve)
                if success:
                    success, parameter = curve.ClosestPoint(curve_point)
            finally:
                guide_curve.Dispose()
        if not success or not curve.ChangeClosedCurveSeam(parameter):
            raise FeatureIdentificationError("Could not position closed-curve seam")
        prepared.append(curve)
    return prepared


def ext_ln_pts_cl(start_point: rg.Point3d, mid_point: rg.Point3d,
                  extension_dist: float) -> ExtLnPtsCLResult:
    """Extend a center-to-landmark ray beyond its existing endpoint, leaving its start fixed.

    The graph calls that endpoint mid_point; it is not a computed geometric midpoint.
    """
    if not start_point.IsValid or not mid_point.IsValid:
        raise FeatureIdentificationError("ext_ln_pts_cl requires valid points")
    if not math.isfinite(extension_dist) or extension_dist < 0:
        raise FeatureIdentificationError("extension_dist must be finite and nonnegative")
    direction = mid_point - start_point
    if not direction.Unitize():
        raise FeatureIdentificationError("ext_ln_pts_cl requires distinct points")
    end_point = mid_point + direction * extension_dist
    return ExtLnPtsCLResult(end_point, rg.LineCurve(start_point, end_point))


def cone_creator_cl(splint_center_point: rg.Point3d, point_a: rg.Point3d,
                    point_b: rg.Point3d, point_c: rg.Point3d, *,
                    far_extension_mm: float = 10.0, near_extension_mm: Optional[float] = None,
                    loft_type: rg.LoftType = rg.LoftType.Normal, align_seams: bool = False,
                    debug=None) -> ConeCreatorCLResult:
    """Build a lip-relief cutter by lofting circles on three extended landmark rays.

    Default sections preserve Flex's normalized 0.1/1.0 construction. An explicit
    signed near extension supports Extend's sections 5 mm before/after each landmark.
    Optional seam alignment follows GH's far-to-near closed-curve loft convention.
    """
    data = debug if debug is not None else {}
    document = RhinoDoc.ActiveDoc
    tolerance = document.ModelAbsoluteTolerance if document is not None else 0.001
    if near_extension_mm is not None and (
            not math.isfinite(near_extension_mm) or near_extension_mm >= far_extension_mm):
        raise FeatureIdentificationError("near extension must be finite and precede the far section")

    # Preserve A/B/C order while extending each ray through its lip landmark.
    extended_rays = []
    data["extended_lines"] = extended_rays
    for lip_point in (point_a, point_b, point_c):
        extended_rays.append(ext_ln_pts_cl(splint_center_point, lip_point, far_extension_mm).extend_line)
    far_section_points = [ray.PointAtEnd for ray in extended_rays]

    # Flex uses 10% of each extended ray; Extend supplies a signed offset from each landmark.
    if near_extension_mm is None:
        near_section_points = [splint_center_point + (point - splint_center_point) * 0.1
                               for point in far_section_points]
    else:
        near_section_points = []
        for lip_point in (point_a, point_b, point_c):
            ray_direction = lip_point - splint_center_point
            if not ray_direction.Unitize():
                raise FeatureIdentificationError("cone landmark must differ from its center")
            near_section_points.append(lip_point + ray_direction * near_extension_mm)
    data.update(near_points=near_section_points, far_points=far_section_points)

    near_section_circle = rg.Circle(*near_section_points)
    far_section_circle = rg.Circle(*far_section_points)
    if not near_section_circle.IsValid or not far_section_circle.IsValid:
        raise FeatureIdentificationError("cone_creator_cl requires noncollinear ray sections")

    if align_seams:
        # Match GH's far-to-near order. Analytic circles avoid seam-induced NURBS knot splits.
        section_curves = [rg.ArcCurve(far_section_circle), rg.ArcCurve(near_section_circle)]
        section_curves = prepare_closed_curves(
            section_curves, direction_suggestion_curve=section_curves[0], tolerance=tolerance)
    else:
        section_curves = [near_section_circle.ToNurbsCurve(), far_section_circle.ToNurbsCurve()]
    data["section_circles"] = section_curves

    # Cap the loft and orient it outward for Boolean subtraction.
    lofted_breps = rg.Brep.CreateFromLoft(
        section_curves, rg.Point3d.Unset, rg.Point3d.Unset, loft_type, False)
    if lofted_breps is None or len(lofted_breps) != 1:
        raise FeatureIdentificationError("cone_creator_cl expected one loft")
    data["uncapped_loft"] = lofted_breps[0]
    frustum_cutter = lofted_breps[0].CapPlanarHoles(tolerance)
    if (frustum_cutter is None or not frustum_cutter.IsValid
            or not frustum_cutter.IsSolid or not frustum_cutter.IsManifold):
        raise FeatureIdentificationError("cone_creator_cl did not produce a valid closed solid")
    if frustum_cutter.SolidOrientation == rg.BrepSolidOrientation.Inward:
        frustum_cutter.Flip()
    cutter_volume = frustum_cutter.GetVolume()
    if not math.isfinite(cutter_volume) or cutter_volume <= 0:
        raise FeatureIdentificationError("cone_creator_cl produced a nonpositive volume")
    data["brep"] = frustum_cutter
    return ConeCreatorCLResult(brep=frustum_cutter)


def brep_ref_point(
    nudge_amount: rg.Vector3d,
    north_star_pt: rg.Point3d,
    brep: rg.Brep,
) -> BrepRefPointResult:
    """Find the closest Brep point, then add a world-space nudge; distance is pre-nudge."""
    if brep is None or not brep.IsValid:
        raise FeatureIdentificationError("brep_ref_point requires a valid Brep")
    if not north_star_pt.IsValid or not nudge_amount.IsValid:
        raise FeatureIdentificationError("brep_ref_point requires a valid north star and nudge")
    closest_point = brep.ClosestPoint(north_star_pt)
    if not closest_point.IsValid:
        raise FeatureIdentificationError("Could not find the Brep reference point")
    return BrepRefPointResult(
        result_point=closest_point + nudge_amount,
        distance=north_star_pt.DistanceTo(closest_point),
    )


def box_center_slice(target_brep, bbox_plane, choose_side_vector, return_size=False):
    """
    Create a planar surface at the center of an oriented bounding box,
    oriented to face in a specified direction.
    
    Args:
        target_brep: A solid Brep to create the bounding box around
        bbox_plane: Plane used to orient the bounding box
        choose_side_vector: Vector3d indicating which side of the bbox to select
        return_size: If True, also return the panel dimensions in bbox_plane coords.
                     One dimension will be 0 (the panel is flat).
        
    Returns:
        Brep: A planar surface (intersection_shape) positioned at the bbox center.
        If return_size is True, returns (Brep, (x_size, y_size, z_size)) where
        x/y/z are measured along bbox_plane's X/Y/Z axes respectively.
        
    Raises:
        FeatureIdentificationError: If operation fails
    """
    if target_brep is None:
        raise FeatureIdentificationError("target_brep is None")
    if not target_brep.IsValid:
        raise FeatureIdentificationError("target_brep is not valid")
    if bbox_plane is None:
        raise FeatureIdentificationError("bbox_plane is None")
    if choose_side_vector is None:
        raise FeatureIdentificationError("choose_side_vector is None")
    
    # Ensure choose_side_vector is a unit vector
    side_direction = rg.Vector3d(choose_side_vector)
    side_direction.Unitize()
    
    log("FeatureIdentification.box_center_slice: Starting")
    log("  bbox_plane origin: ({:.2f}, {:.2f}, {:.2f})".format(
        bbox_plane.Origin.X, bbox_plane.Origin.Y, bbox_plane.Origin.Z))
    log("  choose_side_vector: ({:.3f}, {:.3f}, {:.3f})".format(
        side_direction.X, side_direction.Y, side_direction.Z))
    
    # Step 1: Create oriented bounding box around target_brep
    # GetBoundingBox with a plane returns a world-aligned box of the transformed geometry
    # We need to use a different approach for true oriented bbox
    
    # Transform brep to bbox_plane coordinates, get bbox, then transform back
    world_to_plane = rg.Transform.ChangeBasis(rg.Plane.WorldXY, bbox_plane)
    plane_to_world = rg.Transform.ChangeBasis(bbox_plane, rg.Plane.WorldXY)
    
    # Get bounding box in the plane's coordinate system
    temp_brep = target_brep.DuplicateBrep()
    temp_brep.Transform(world_to_plane)
    local_bbox = temp_brep.GetBoundingBox(True)
    
    if not local_bbox.IsValid:
        raise FeatureIdentificationError("Failed to create bounding box")
    
    # Create a Box from the local bounding box
    local_box = rg.Box(local_bbox)
    
    # Transform the box back to world coordinates
    world_box = rg.Box(local_box)
    world_box.Transform(plane_to_world)
    
    # Get the center of the bounding box in world coordinates
    bbox_center = world_box.Center
    log("  bbox center: ({:.2f}, {:.2f}, {:.2f})".format(
        bbox_center.X, bbox_center.Y, bbox_center.Z))
    
    # Step 2: Get the 6 faces of the box as Breps
    box_brep = world_box.ToBrep()
    if box_brep is None or not box_brep.IsValid:
        raise FeatureIdentificationError("Failed to convert box to brep")
    
    # The box brep has 6 faces
    if box_brep.Faces.Count != 6:
        raise FeatureIdentificationError("Box brep does not have 6 faces")
    
    log("  Box has {} faces".format(box_brep.Faces.Count))
    
    # Step 3: Find the face most aligned with choose_side_vector
    # For each face, compute its centroid and the vector from bbox_center to face_centroid
    # The face with the highest dot product with choose_side_vector wins
    
    best_face = None
    best_face_index = -1
    best_dot = -float('inf')
    
    for i in range(box_brep.Faces.Count):
        face = box_brep.Faces[i]
        
        # Get face centroid using area mass properties
        face_brep = face.DuplicateFace(False)
        amp = rg.AreaMassProperties.Compute(face_brep)
        
        if amp is None:
            continue
        
        face_centroid = amp.Centroid
        
        # Vector from bbox center to face centroid
        to_face = face_centroid - bbox_center
        to_face.Unitize()
        
        # Dot product with choose_side_vector
        dot = rg.Vector3d.Multiply(to_face, side_direction)
        
        log("  Face {}: centroid ({:.2f}, {:.2f}, {:.2f}), dot={:.3f}".format(
            i, face_centroid.X, face_centroid.Y, face_centroid.Z, dot))
        
        if dot > best_dot:
            best_dot = dot
            best_face = face_brep
            best_face_index = i
    
    if best_face is None:
        raise FeatureIdentificationError("Could not find a suitable face")
    
    log("  Selected face {} with dot={:.3f}".format(best_face_index, best_dot))
    
    # Step 4: Move intersection_shape so its centroid is at bbox_center
    amp = rg.AreaMassProperties.Compute(best_face)
    if amp is None:
        raise FeatureIdentificationError("Could not compute centroid of selected face")
    
    face_centroid = amp.Centroid
    move_vector = bbox_center - face_centroid
    
    intersection_shape = best_face.DuplicateBrep()
    intersection_shape.Translate(move_vector)
    
    log("  Moved intersection_shape by ({:.2f}, {:.2f}, {:.2f})".format(
        move_vector.X, move_vector.Y, move_vector.Z))
    
    # Verify final position
    amp_final = rg.AreaMassProperties.Compute(intersection_shape)
    if amp_final:
        final_centroid = amp_final.Centroid
        log("  Final intersection_shape centroid: ({:.2f}, {:.2f}, {:.2f})".format(
            final_centroid.X, final_centroid.Y, final_centroid.Z))
    
    log("FeatureIdentification.box_center_slice: Complete")

    if return_size:
        # Measure the panel in bbox_plane coordinates; one axis will be ~0 (flat surface)
        panel_copy = intersection_shape.DuplicateBrep()
        panel_copy.Transform(world_to_plane)
        panel_bbox = panel_copy.GetBoundingBox(True)
        x_size = panel_bbox.Max.X - panel_bbox.Min.X
        y_size = panel_bbox.Max.Y - panel_bbox.Min.Y
        z_size = panel_bbox.Max.Z - panel_bbox.Min.Z
        log("  panel size in bbox_plane coords: x={:.2f}, y={:.2f}, z={:.2f}".format(
            x_size, y_size, z_size))
        return intersection_shape, (x_size, y_size, z_size)

    return intersection_shape


def get_ordered_vertices(surface_brep, view_direction, up_vector=None):
    """
    Get the 4 corners of a planar rectangular surface in clockwise order
    when viewed from the specified direction.
    
    Args:
        surface_brep: A planar Brep surface (should have 4 corners)
        view_direction: Vector3d - the direction you're looking TOWARD
                        (e.g., +Y means viewer is on -Y side looking toward +Y)
        up_vector: Vector3d - what's "up" in that view (default: +Z)
        
    Returns:
        list of 4 Point3d in clockwise order: [top-left, top-right, bottom-right, bottom-left]
        
    Raises:
        FeatureIdentificationError: If surface doesn't have 4 vertices
    """
    if up_vector is None:
        up_vector = rg.Vector3d.ZAxis
    
    # Normalize vectors
    view_dir = rg.Vector3d(view_direction)
    view_dir.Unitize()
    up_vec = rg.Vector3d(up_vector)
    up_vec.Unitize()
    
    # Make up_vector perpendicular to view_direction
    # Project up onto plane perpendicular to view
    dot = rg.Vector3d.Multiply(up_vec, view_dir)
    up_vec = up_vec - view_dir * dot
    up_vec.Unitize()
    
    # Right vector: view x up (right-hand rule)
    right_vec = rg.Vector3d.CrossProduct(view_dir, up_vec)
    right_vec.Unitize()
    
    log("get_ordered_vertices: view=({:.2f},{:.2f},{:.2f}), up=({:.2f},{:.2f},{:.2f}), right=({:.2f},{:.2f},{:.2f})".format(
        view_dir.X, view_dir.Y, view_dir.Z,
        up_vec.X, up_vec.Y, up_vec.Z,
        right_vec.X, right_vec.Y, right_vec.Z))
    
    # Get vertices from the surface/brep
    # Handle both Brep and Surface types
    vertices = []
    
    if hasattr(surface_brep, 'Vertices'):
        # It's a Brep - get vertices directly
        for v in surface_brep.Vertices:
            vertices.append(v.Location)
    elif hasattr(surface_brep, 'Domain'):
        # It's a Surface - get 4 corners from domain
        u_domain = surface_brep.Domain(0)
        v_domain = surface_brep.Domain(1)
        
        # Get the 4 corner points
        vertices.append(surface_brep.PointAt(u_domain.Min, v_domain.Min))
        vertices.append(surface_brep.PointAt(u_domain.Max, v_domain.Min))
        vertices.append(surface_brep.PointAt(u_domain.Max, v_domain.Max))
        vertices.append(surface_brep.PointAt(u_domain.Min, v_domain.Max))
        
        log("  Got corners from surface domain: u=[{:.2f},{:.2f}], v=[{:.2f},{:.2f}]".format(
            u_domain.Min, u_domain.Max, v_domain.Min, v_domain.Max))
    else:
        raise FeatureIdentificationError(
            "surface_brep must be a Brep or Surface, got {}".format(type(surface_brep).__name__))
    
    if len(vertices) != 4:
        raise FeatureIdentificationError(
            "Expected 4 vertices, got {}".format(len(vertices)))
    
    # Project each vertex onto up/right axes
    # Use the centroid as origin for projection
    amp = rg.AreaMassProperties.Compute(surface_brep)
    if amp is None:
        raise FeatureIdentificationError("Could not compute surface centroid")
    centroid = amp.Centroid
    
    vertex_data = []
    for v in vertices:
        offset = v - centroid
        up_component = rg.Vector3d.Multiply(rg.Vector3d(offset), up_vec)
        right_component = rg.Vector3d.Multiply(rg.Vector3d(offset), right_vec)
        vertex_data.append((v, up_component, right_component))
        log("  vertex ({:.2f},{:.2f},{:.2f}): up={:.2f}, right={:.2f}".format(
            v.X, v.Y, v.Z, up_component, right_component))
    
    # Sort to find corners:
    # Top-left: max up, min right
    # Top-right: max up, max right
    # Bottom-right: min up, max right
    # Bottom-left: min up, min right
    
    # Find top two (highest up values)
    sorted_by_up = sorted(vertex_data, key=lambda x: x[1], reverse=True)
    top_two = sorted_by_up[:2]
    bottom_two = sorted_by_up[2:]
    
    # Top-left has smaller right value, top-right has larger
    top_two_sorted = sorted(top_two, key=lambda x: x[2])
    top_left = top_two_sorted[0][0]
    top_right = top_two_sorted[1][0]
    
    # Bottom-right has larger right value, bottom-left has smaller
    bottom_two_sorted = sorted(bottom_two, key=lambda x: x[2])
    bottom_left = bottom_two_sorted[0][0]
    bottom_right = bottom_two_sorted[1][0]
    
    ordered = [top_left, top_right, bottom_right, bottom_left]
    log("  Ordered vertices (clockwise from TL):")
    for i, pt in enumerate(ordered):
        labels = ["TL", "TR", "BR", "BL"]
        log("    {}: ({:.2f}, {:.2f}, {:.2f})".format(labels[i], pt.X, pt.Y, pt.Z))
    
    return ordered


def intersect_with_reference(target_brep, slice_surface, view_direction, up_vector=None):
    """
    Intersect a brep with a surface and return curves plus reference points
    corresponding to the surface vertices.
    
    Args:
        target_brep: The solid Brep to intersect
        slice_surface: A planar surface Brep to intersect with
        view_direction: Vector3d - direction looking TOWARD (for vertex ordering)
                        (e.g., +Y means viewer is on -Y side looking toward +Y)
        up_vector: Vector3d - what's "up" in that view (default: +Z)
        
    Returns:
        tuple: (result_curves, result_points)
            - result_curves: list of Curve from intersection
            - result_points: list of 4 Point3d (closest point on curves for each 
                            vertex, in clockwise order: TL, TR, BR, BL)
                            None if no curve exists or no close point found
                            
    Raises:
        FeatureIdentificationError: If intersection fails
    """
    if target_brep is None:
        raise FeatureIdentificationError("target_brep is None")
    if slice_surface is None:
        raise FeatureIdentificationError("slice_surface is None")
    if view_direction is None:
        raise FeatureIdentificationError("view_direction is None")
    
    log("FeatureIdentification.intersect_with_reference: Starting")
    
    # Step 1: Get ordered vertices of slice_surface
    ordered_vertices = get_ordered_vertices(slice_surface, view_direction, up_vector)
    
    # Step 2: Perform intersection
    # Handle both Brep and Surface types for slice_surface
    tolerance = 0.001  # Standard Rhino tolerance
    
    if hasattr(slice_surface, 'Faces'):
        # slice_surface is a Brep
        success, intersection_curves, intersection_points = rg.Intersect.Intersection.BrepBrep(
            target_brep, slice_surface, tolerance)
    else:
        # slice_surface is a Surface - use BrepSurface intersection
        success, intersection_curves, intersection_points = rg.Intersect.Intersection.BrepSurface(
            target_brep, slice_surface, tolerance)
    
    if not success:
        raise FeatureIdentificationError("Brep-Brep intersection failed")
    
    # Convert to list
    result_curves = list(intersection_curves) if intersection_curves else []
    
    log("  Found {} intersection curves".format(len(result_curves)))
    
    # If no curves, return empty results
    if len(result_curves) == 0:
        log("  No intersection curves found")
        return ([], [None, None, None, None])
    
    # Step 3: For each vertex, find closest point on any curve
    result_points = []
    
    for i, vertex in enumerate(ordered_vertices):
        labels = ["TL", "TR", "BR", "BL"]
        
        best_point = None
        best_distance = float('inf')
        
        for curve in result_curves:
            success, t = curve.ClosestPoint(vertex)
            if success:
                pt = curve.PointAt(t)
                dist = vertex.DistanceTo(pt)
                if dist < best_distance:
                    best_distance = dist
                    best_point = pt
        
        result_points.append(best_point)
        
        if best_point is not None:
            log("  {}: vertex ({:.2f},{:.2f},{:.2f}) -> curve point ({:.2f},{:.2f},{:.2f}), dist={:.2f}".format(
                labels[i], vertex.X, vertex.Y, vertex.Z,
                best_point.X, best_point.Y, best_point.Z, best_distance))
        else:
            log("  {}: vertex ({:.2f},{:.2f},{:.2f}) -> no curve point found".format(
                labels[i], vertex.X, vertex.Y, vertex.Z))
    
    log("FeatureIdentification.intersect_with_reference: Complete")
    return (result_curves, result_points)


def rect2plane(rectangle):
    """
    Create a plane from a rectangular surface or brep.
    
    The plane origin is at the rectangle's centroid, with X and Y axes 
    aligned to the rectangle's edges.
    
    Args:
        rectangle: A planar rectangular Brep or Surface with 4 corners
        
    Returns:
        Plane: A plane positioned at the rectangle's centroid
        
    Raises:
        FeatureIdentificationError: If rectangle is invalid or not planar
    """
    if rectangle is None:
        raise FeatureIdentificationError("rectangle is None")
    
    log("FeatureIdentification.rect2plane: Starting")
    
    # Get vertices from the rectangle
    vertices = []
    
    if hasattr(rectangle, 'Vertices'):
        # It's a Brep
        for v in rectangle.Vertices:
            vertices.append(v.Location)
    elif hasattr(rectangle, 'Domain'):
        # It's a Surface - get 4 corners from domain
        u_domain = rectangle.Domain(0)
        v_domain = rectangle.Domain(1)
        vertices.append(rectangle.PointAt(u_domain.Min, v_domain.Min))
        vertices.append(rectangle.PointAt(u_domain.Max, v_domain.Min))
        vertices.append(rectangle.PointAt(u_domain.Max, v_domain.Max))
        vertices.append(rectangle.PointAt(u_domain.Min, v_domain.Max))
    else:
        raise FeatureIdentificationError(
            "rectangle must be a Brep or Surface, got {}".format(type(rectangle).__name__))
    
    if len(vertices) != 4:
        raise FeatureIdentificationError(
            "Expected 4 vertices for rectangle, got {}".format(len(vertices)))
    
    # Compute centroid
    centroid = rg.Point3d(0, 0, 0)
    for v in vertices:
        centroid += rg.Point3d(v.X / 4.0, v.Y / 4.0, v.Z / 4.0)
    
    log("  Centroid: ({:.2f}, {:.2f}, {:.2f})".format(
        centroid.X, centroid.Y, centroid.Z))
    
    # Create X axis from first edge (v0 to v1)
    x_axis = vertices[1] - vertices[0]
    x_axis.Unitize()
    
    # Create Y axis from second edge (v0 to v3 or v1 to v2)
    y_axis = vertices[3] - vertices[0]
    y_axis.Unitize()
    
    # Ensure orthogonality by computing normal then re-deriving Y
    normal = rg.Vector3d.CrossProduct(x_axis, y_axis)
    normal.Unitize()
    y_axis = rg.Vector3d.CrossProduct(normal, x_axis)
    y_axis.Unitize()
    
    # Create plane
    plane = rg.Plane(centroid, x_axis, y_axis)
    
    log("  Plane X: ({:.3f}, {:.3f}, {:.3f})".format(
        plane.XAxis.X, plane.XAxis.Y, plane.XAxis.Z))
    log("  Plane Y: ({:.3f}, {:.3f}, {:.3f})".format(
        plane.YAxis.X, plane.YAxis.Y, plane.YAxis.Z))
    log("  Plane Normal: ({:.3f}, {:.3f}, {:.3f})".format(
        plane.Normal.X, plane.Normal.Y, plane.Normal.Z))
    
    log("FeatureIdentification.rect2plane: Complete")
    return plane


def barrel_trimmer_cl(trim_surfaces: list[rg.Brep], point_a: rg.Point3d,
                      point_b: rg.Point3d, point_c: rg.Point3d, *, debug=None) -> rg.Brep:
    """Build a lower-stage cutter by clipping and extruding an annular section."""
    data = debug if debug is not None else {}
    document = RhinoDoc.ActiveDoc
    tolerance = document.ModelAbsoluteTolerance if document is not None else 0.001

    construction_circle = rg.Circle(point_a, point_b, point_c)
    if not construction_circle.IsValid or not trim_surfaces:
        raise FeatureIdentificationError("Barrel trimming requires three noncollinear points and trim panels")
    inner_curve = rg.ArcCurve(construction_circle)
    outer_curve = rg.ArcCurve(rg.Circle(construction_circle.Plane, construction_circle.Radius + 10.0))
    annuli = rg.Brep.CreatePlanarBreps([outer_curve, inner_curve], tolerance)
    if (annuli is None or len(annuli) != 1 or annuli[0].Faces.Count != 1
            or annuli[0].Faces[0].Loops.Count != 2):
        raise FeatureIdentificationError("Barrel trimming requires a planar annulus with an inner loop")

    # Enlarge copies about their own centroids so finite panel edges do not truncate the split.
    scaled_trim_panels = []
    for source_panel in trim_surfaces:
        trim_panel = source_panel.DuplicateBrep()
        panel_area_properties = rg.AreaMassProperties.Compute(trim_panel)
        if panel_area_properties is None:
            raise FeatureIdentificationError("Barrel trimming requires valid planar trim panels")
        panel_center = panel_area_properties.Centroid
        panel_area_properties.Dispose()
        if not trim_panel.Transform(rg.Transform.Scale(panel_center, 5.0)):
            raise FeatureIdentificationError("Could not enlarge barrel trim panel")
        scaled_trim_panels.append(trim_panel)
    data.update(barrel_circle=inner_curve, barrel_offset_circle=outer_curve,
                barrel_annulus=annuli[0], barrel_trim_panels=scaled_trim_panels)

    trimmed_section = trim_surface_with_direction(scaled_trim_panels, annuli[0], -rg.Vector3d.ZAxis)
    if trimmed_section is None or not trimmed_section.IsValid or trimmed_section.Faces.Count != 1:
        raise FeatureIdentificationError("Barrel trimming did not retain one valid planar face")
    data["barrel_trimmed_section"] = trimmed_section

    # Span the lip with a capped 20 mm extrusion, shifted 7 mm back along the circle normal.
    extrusion_path = rg.LineCurve(
        rg.Point3d.Origin, rg.Point3d.Origin - construction_circle.Normal * 20.0)
    barrel_cutter = trimmed_section.Faces[0].CreateExtrusion(extrusion_path, True)
    if barrel_cutter is None or not barrel_cutter.Translate(construction_circle.Normal * 7.0):
        raise FeatureIdentificationError("Could not extrude and position barrel cutter")
    if not barrel_cutter.IsValid or not barrel_cutter.IsSolid or not barrel_cutter.IsManifold:
        raise FeatureIdentificationError("Barrel cutter must be a valid closed manifold solid")
    if barrel_cutter.SolidOrientation == rg.BrepSolidOrientation.Inward:
        barrel_cutter.Flip()
    cutter_volume = barrel_cutter.GetVolume()
    if not math.isfinite(cutter_volume) or cutter_volume <= 0.0:
        raise FeatureIdentificationError("Barrel cutter must have positive finite volume")
    data["barrel_cutter"] = barrel_cutter
    return barrel_cutter


def trim_surface_with_direction(trim_surfaces, input_surface, keep_direction):
    """
    Split a surface/brep with one or more cutting surfaces, keeping the portion
    on the specified side each time.
    
    Applies each trim surface iteratively - the result of one split becomes
    the input to the next.
    
    Args:
        trim_surfaces: Single Brep/Surface or list of them used to cut input_surface
        input_surface: Brep (preferred) or Surface to split.
                       Must be passed as Brep to preserve trim curves.
        keep_direction: Vector3d pointing toward the side to keep
        
    Returns:
        tuple: (result_brep, input_brep) where input_brep is the initial converted input
        
    Raises:
        FeatureIdentificationError: If splitting fails or no valid piece found
    """
    if trim_surfaces is None:
        raise FeatureIdentificationError("trim_surfaces is None")
    if input_surface is None:
        raise FeatureIdentificationError("input_surface is None")
    if keep_direction is None:
        raise FeatureIdentificationError("keep_direction is None")
    
    # Normalize to list (accept single surface or list)
    if not hasattr(trim_surfaces, '__iter__'):
        trim_surfaces = [trim_surfaces]
    else:
        trim_surfaces = list(trim_surfaces)
    
    log("FeatureIdentification.trim_surface_with_direction: Starting ({} trim surface(s))".format(len(trim_surfaces)))
    
    # Normalize keep direction
    keep_dir = rg.Vector3d(keep_direction)
    keep_dir.Unitize()
    
    log("  keep_direction: ({:.3f}, {:.3f}, {:.3f})".format(
        keep_dir.X, keep_dir.Y, keep_dir.Z))
    
    tolerance = 0.001
    
    # Convert input_surface to Brep
    log("  Input type: {}, isinstance Brep: {}, isinstance BrepFace: {}, isinstance Surface: {}".format(
        type(input_surface).__name__,
        isinstance(input_surface, rg.Brep),
        isinstance(input_surface, rg.BrepFace),
        isinstance(input_surface, rg.Surface)))
    
    if isinstance(input_surface, rg.Brep):
        input_brep = input_surface
    elif isinstance(input_surface, rg.BrepFace):
        input_brep = input_surface.DuplicateFace(False)
        log("  Used DuplicateFace to preserve trims")
    elif isinstance(input_surface, rg.Surface):
        input_brep = input_surface.ToBrep()
        log("  WARNING: Used ToBrep on raw Surface - trim curves are lost!")
    else:
        raise FeatureIdentificationError(
            "input_surface must be a Brep, BrepFace, or Surface, got {}".format(type(input_surface).__name__))
    
    if input_brep is None or not input_brep.IsValid:
        raise FeatureIdentificationError("input_brep is invalid")
    
    # Log trim loop diagnostics
    for fi in range(input_brep.Faces.Count):
        face = input_brep.Faces[fi]
        log("  Input face {}: {} trim loop(s)".format(fi, face.Loops.Count))
    
    input_amp = rg.AreaMassProperties.Compute(input_brep)
    if input_amp:
        log("  Input centroid: ({:.2f}, {:.2f}, {:.2f}), area: {:.2f}".format(
            input_amp.Centroid.X, input_amp.Centroid.Y, input_amp.Centroid.Z, input_amp.Area))
    
    # Save original for debug return
    original_input_brep = input_brep
    current = input_brep
    
    # Apply each trim surface iteratively
    for ti, trim_surface in enumerate(trim_surfaces):
        log("  --- Trim pass {}/{} ---".format(ti + 1, len(trim_surfaces)))
        
        # Convert trim_surface to Brep
        if isinstance(trim_surface, rg.Brep):
            trim_brep = trim_surface.DuplicateBrep()
        elif isinstance(trim_surface, rg.BrepFace):
            trim_brep = trim_surface.DuplicateFace(False)
        elif isinstance(trim_surface, rg.Surface):
            trim_brep = trim_surface.ToBrep()
        else:
            raise FeatureIdentificationError(
                "trim_surface must be a Brep, BrepFace, or Surface, got {}".format(type(trim_surface).__name__))
        
        if trim_brep is None or not trim_brep.IsValid:
            raise FeatureIdentificationError("trim_brep {} is invalid".format(ti))
        
        # Log trim surface location for debugging
        trim_amp = rg.AreaMassProperties.Compute(trim_brep)
        trim_centroid = trim_amp.Centroid if trim_amp else rg.Point3d.Origin
        current_amp = rg.AreaMassProperties.Compute(current)
        current_centroid = current_amp.Centroid if current_amp else rg.Point3d.Origin
        log("    Trim centroid: ({:.2f}, {:.2f}, {:.2f})".format(
            trim_centroid.X, trim_centroid.Y, trim_centroid.Z))
        log("    Current centroid: ({:.2f}, {:.2f}, {:.2f})".format(
            current_centroid.X, current_centroid.Y, current_centroid.Z))
        
        # Check if bounding boxes overlap before attempting split
        trim_bbox = trim_brep.GetBoundingBox(True)
        current_bbox = current.GetBoundingBox(True)
        bbox_intersects = rg.BoundingBox.Intersection(trim_bbox, current_bbox).IsValid if trim_bbox.IsValid and current_bbox.IsValid else False
        log("    Bounding boxes overlap: {}".format(bbox_intersects))
        
        if not bbox_intersects:
            log("    Skipping trim {} - no bounding box overlap".format(ti))
            continue
        
        # Split current with trim surface
        split_results = current.Split(trim_brep, tolerance)
        
        if split_results is None or len(split_results) == 0:
            log("    Split returned no results, trying with larger tolerance")
            split_results = current.Split(trim_brep, tolerance * 10)
        
        if split_results is None or len(split_results) == 0:
            log("    Split {} returned no results, skipping (trim may not intersect current surface)".format(ti))
            continue
        
        log("    Split produced {} piece(s)".format(len(split_results)))
        
        # Pick the piece most in keep_direction from the trim surface
        ref_point = trim_centroid
        
        best_piece = None
        best_dot = -float('inf')
        for i, piece in enumerate(split_results):
            amp = rg.AreaMassProperties.Compute(piece)
            if amp:
                to_piece = amp.Centroid - ref_point
                dot = rg.Vector3d.Multiply(to_piece, keep_dir)
                log("    Piece {}: centroid ({:.2f}, {:.2f}, {:.2f}), area: {:.2f}, dot: {:.3f}".format(
                    i, amp.Centroid.X, amp.Centroid.Y, amp.Centroid.Z, amp.Area, dot))
                if dot > best_dot:
                    best_dot = dot
                    best_piece = piece
        
        current = best_piece if best_piece else split_results[0]
    
    log("FeatureIdentification.trim_surface_with_direction: Complete")
    return current


def is_brep_intersected_by_curve(brep, curve):
    """
    Test whether a curve intersects (touches or crosses) a brep's surface.

    Args:
        brep: Rhino.Geometry.Brep to test against
        curve: Rhino.Geometry.Curve to test

    Returns:
        bool: True if any intersection points or overlap curves exist
    """
    if brep is None or curve is None:
        return False
    tolerance = 0.001
    success, overlap_curves, intersect_points = rg.Intersect.Intersection.CurveBrep(
        curve, brep, tolerance)
    if not success:
        return False
    return len(overlap_curves) > 0 or len(intersect_points) > 0


def rotate_geometry(geometry, rotation_plane, rotation_origin_point, degrees):
    """
    Return a rotated copy of geometry around an axis defined by rotation_plane's
    normal, anchored at rotation_origin_point.

    Args:
        geometry: Any Rhino.Geometry.GeometryBase subclass (Curve, Brep, etc.)
        rotation_plane: Rhino.Geometry.Plane whose Normal defines the rotation axis
        rotation_origin_point: Rhino.Geometry.Point3d centre of rotation
        degrees: float rotation angle in degrees (positive = counter-clockwise
                 when looking opposite to the plane normal)

    Returns:
        A new transformed copy of geometry, same type as input
    """
    import math
    angle_radians = math.radians(degrees)
    xform = rg.Transform.Rotation(angle_radians, rotation_plane.Normal, rotation_origin_point)
    geo_copy = geometry.Duplicate()
    geo_copy.Transform(xform)
    return geo_copy


def find_non_intersecting_curve_rotation(
        input_brep, input_curve,
        rotation_origin_point, rotation_plane,
        test_rotation_degrees):
    """
    Rotate input_curve through each value in test_rotation_degrees (in order)
    and return the first rotated curve that does not intersect input_brep.

    Args:
        input_brep: Rhino.Geometry.Brep to test against
        input_curve: Rhino.Geometry.Curve to rotate and test
        rotation_origin_point: Rhino.Geometry.Point3d centre of rotation
        rotation_plane: Rhino.Geometry.Plane whose Normal defines the rotation axis
        test_rotation_degrees: list of float degree values to try, in order

    Returns:
        Rhino.Geometry.Curve: The first rotated curve that clears input_brep,
        or None if no candidate passes.
    """
    log("FeatureIdentification.find_non_intersecting_curve_rotation: {} candidates".format(
        len(test_rotation_degrees)))

    for degrees in test_rotation_degrees:
        rotated = rotate_geometry(input_curve, rotation_plane, rotation_origin_point, degrees)
        if not is_brep_intersected_by_curve(input_brep, rotated):
            log("  Found non-intersecting rotation at {:.2f} degrees".format(degrees))
            return rotated
        log("  {:.2f} degrees: still intersecting".format(degrees))

    log("  No non-intersecting rotation found")
    return None


def nudge_line_to_brep(input_line, input_brep, input_line_sample_count,
                       move_direction, output_nudge_motion):
    """
    Translate input_line as close as possible to input_brep by ray-casting from
    sample points along the line in move_direction, then apply a final nudge offset.

    Sample points are obtained by dividing input_line into input_line_sample_count
    equal intervals (yielding count+1 points including endpoints). A ray is shot
    from each sample point in move_direction. Of the rays that hit input_brep, the
    shortest intersection distance is used to translate the whole line so its nearest
    sampled point lands on the brep surface. output_nudge_motion is then applied as
    an additional translation.

    Args:
        input_line: rg.LineCurve to move
        input_brep: rg.Brep to move toward
        input_line_sample_count: int - number of division intervals along the line
        move_direction: rg.Vector3d - direction to shoot rays (should point toward brep)
        output_nudge_motion: rg.Vector3d - additional offset applied after moving to brep

    Returns:
        rg.LineCurve: Moved and nudged copy of input_line

    Raises:
        FeatureIdentificationError: If move_direction is zero-length or no rays hit the brep
    """
    if input_line is None:
        raise FeatureIdentificationError("input_line is None")
    if input_brep is None:
        raise FeatureIdentificationError("input_brep is None")

    ray_direction = rg.Vector3d(move_direction)
    if not ray_direction.Unitize():
        raise FeatureIdentificationError("move_direction has zero length")

    log("FeatureIdentification.nudge_line_to_brep: {} sample intervals".format(
        input_line_sample_count))

    # Sample points along the line (count+1 points including endpoints)
    t_params = input_line.DivideByCount(input_line_sample_count, True)
    if t_params is None or len(t_params) == 0:
        raise FeatureIdentificationError("Failed to divide input_line into sample points")

    sample_points = [input_line.PointAt(t) for t in t_params]
    log("  {} sample points".format(len(sample_points)))

    # Shoot rays and collect distances where they hit the brep
    hit_distances = []
    for pt in sample_points:
        ray = rg.Ray3d(pt, ray_direction)
        hits = rg.Intersect.Intersection.RayShoot(ray, [input_brep], 1)
        if hits and len(hits) > 0:
            dist = pt.DistanceTo(hits[0])
            hit_distances.append(dist)
            log("  Ray ({:.2f},{:.2f},{:.2f}): hit dist={:.4f}".format(
                pt.X, pt.Y, pt.Z, dist))
        else:
            log("  Ray ({:.2f},{:.2f},{:.2f}): no hit".format(pt.X, pt.Y, pt.Z))

    if not hit_distances:
        raise FeatureIdentificationError(
            "No sample rays from input_line intersected input_brep in move_direction")

    # Move by the shortest hit distance so the nearest point just reaches the brep
    min_distance = min(hit_distances)
    log("  Moving by min distance: {:.4f}".format(min_distance))

    total_translation = rg.Transform.Translation(
        ray_direction * min_distance + output_nudge_motion)

    result = input_line.DuplicateCurve()
    result.Transform(total_translation)

    log("FeatureIdentification.nudge_line_to_brep: Complete")
    return result


def line_to_brep_gravitation(
    input_line: rg.LineCurve,
    output_nudge_motion: rg.Vector3d,
    input_brep: rg.Brep,
) -> rg.LineCurve:
    """Use six perpendicular sections to move an exterior line to the closest section's Z.

    Matches the Grasshopper cluster's flattened section curves and longest-list matching.
    Only the selected point's Z is used; X/Y change solely by output_nudge_motion.
    The radar line must start outside the Brep. Inputs are not modified.
    """
    if not input_line.IsValid or not input_brep.IsValid or not output_nudge_motion.IsValid:
        raise FeatureIdentificationError("Gravitation requires valid line, Brep, and nudge inputs")

    radar_node_count = 5
    radar_line = rg.LineCurve(input_line.PointAtStart, input_line.PointAtEnd)
    radar_line.Domain = rg.Interval(0.0, 1.0)
    document = RhinoDoc.ActiveDoc
    tolerance = document.ModelAbsoluteTolerance if document is not None else 0.001
    sample_points = []
    section_curves = []
    for sample_index in range(radar_node_count + 1):
        parameter = sample_index / radar_node_count
        sample_points.append(radar_line.PointAt(parameter))
        success, frame = radar_line.PerpendicularFrameAt(parameter)
        if not success:
            raise FeatureIdentificationError("Could not construct a gravitation sampling frame")
        success, curves, _ = rg.Intersect.Intersection.BrepPlane(input_brep, frame, tolerance)
        if success and curves is not None:
            section_curves.extend(curves)

    if not section_curves:
        raise FeatureIdentificationError("No gravitation sampling planes intersected input_brep")

    closest_point = None
    minimum_distance = float("inf")
    for pair_index in range(max(len(sample_points), len(section_curves))):
        sample_point = sample_points[min(pair_index, len(sample_points) - 1)]
        section = section_curves[min(pair_index, len(section_curves) - 1)]
        success, parameter = section.ClosestPoint(sample_point)
        if not success:
            raise FeatureIdentificationError("Could not find a gravitation section's closest point")
        candidate = section.PointAt(parameter)
        distance = sample_point.DistanceTo(candidate)
        if distance < minimum_distance:
            closest_point = candidate
            minimum_distance = distance

    if closest_point is None:
        raise FeatureIdentificationError("No valid gravitation closest point was found")
    start = radar_line.PointAtStart
    destination = rg.Point3d(start.X, start.Y, closest_point.Z) + output_nudge_motion
    if not radar_line.Translate(destination - start):
        raise FeatureIdentificationError("Gravitation line translation failed")
    return radar_line

