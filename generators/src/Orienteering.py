"""
Orienteering.py

Shared sphere placement for raised or recessed features that help the wearer orient the
splint on their finger. Sphere construction is separate from the additive Boolean operation.

positive_sphere_direction_indicator is a pure-Python port of the "Direction Indicator"
Grasshopper definition (generators/InfinityFlex.gh family). It drops a small protruding
partial sphere ("nub") onto the splint surface to mark the volar/distal orientation:

  1. Evaluate nub_position_param along the original reference band's length (0.5 = midpoint).
  2. Project that point onto the outside surface before applying the normal depth offset.
  3. Nub radius = wall_thickness_mm * ball_r_to_wall_ratio, so the ball scales with the wall.
  4. Nudge the sphere along the local outward surface normal by nub_sinking_factor * radius,
     then boolean-union it into the splint. With the center on the surface this leaves roughly
     a hemisphere protruding.

Debug observability follows the RingSlit/SupportPathRamp out-parameter pattern: pass debug={}
to receive every intermediate construction artifact, which survives whether the call succeeds
or raises.
"""

import scriptcontext as sc
from Rhino.Geometry import Point3d, Vector3d, LineCurve, Sphere
from splintcommon import log

import BrepUnion
from BrepUnion import robust_brep_union, BrepUnionError, InvalidBrepError


class OrienteeringError(Exception):
    """Raised when a direction-indicator feature cannot be constructed or grafted. Construction
    geometry is still exposed via the optional `debug` dict, which survives the raise."""
    pass


# Distance (mm) to probe off the surface along the closest-point normal when deciding which way
# is outward. Small but well above document tolerance.
_NORMAL_PROBE_MM = 0.05


def _dput(debug, key, value):
    """Populate a key on the optional debug out-dict; no-op if debug is None."""
    if debug is not None:
        debug[key] = value


def _outward_normal_at(brep, test_point, tolerance):
    """Closest point on `brep` to `test_point` plus the surface normal there, flipped so it
    points OUT of the solid. Returns (closest_point, outward_normal) or (None, None) if the
    projection fails. Face normals do not reliably point outward on a joined solid, so the
    direction is resolved by an inside/outside test a short step along the normal."""
    ok, closest, _ci, _s, _t, normal = brep.ClosestPoint(test_point, 0.0)
    if not ok:
        return None, None
    normal.Unitize()
    probe = Point3d(closest.X + normal.X * _NORMAL_PROBE_MM,
                    closest.Y + normal.Y * _NORMAL_PROBE_MM,
                    closest.Z + normal.Z * _NORMAL_PROBE_MM)
    # If a step along the normal lands inside the solid, the normal points inward -> flip it.
    if brep.IsPointInside(probe, tolerance, False):
        normal.Reverse()
    return closest, normal


def direction_indicator_sphere(splint_brep, tip_top_band_curve, wall_thickness_mm,
                               ball_r_to_wall_ratio=0.65,
                               nub_position_param=0.5,
                               nub_sinking_factor=0.1,
                               north_star_nudge_mm=5.0,
                               tolerance=None,
                               debug=None,
                               *, placement_brep=None, anchor_reference_brep=None):
    """Construct the normal-positioned sphere for an additive or recessed direction indicator.

    Args:
        splint_brep (rg.Brep): finished splint solid, not mutated.
        tip_top_band_curve (rg.Curve): original reference band near the splint tip.
        wall_thickness_mm (float): splint wall thickness; scales the nub radius. Must be > 0.
        ball_r_to_wall_ratio (float): nub_radius = wall_thickness_mm * this. Default 0.65 keeps
            the embedded half of the ball inside the wall.
        nub_position_param (float): 0..1 fraction of the original band's length, evaluated
            before surface projection. 0.5 = midpoint.
        nub_sinking_factor (float): fraction of the nub radius to shift the sphere along the
            OUTWARD surface normal. Positive nudges the nub further out (more protrusion);
            negative sinks it deeper. The reference .gh used a positive value for a slightly
            fuller-than-hemisphere bump.
        north_star_nudge_mm (float): retained for call compatibility; does not shift placement.
        tolerance (float): boolean/containment tolerance; None uses the document tolerance.
        debug (dict): optional out-dict populated with construction geometry.
        placement_brep (rg.Brep): optional outer preform to avoid choosing the bore surface.
        anchor_reference_brep (rg.Brep): optional untrimmed body used to validate the anchor.

    Returns:
        rg.Brep: the sphere, without modifying or cutting the source splint.

    Raises:
        OrienteeringError: on invalid inputs or if sphere construction fails.
    """
    if splint_brep is None:
        raise OrienteeringError("splint_brep is None.")
    if tip_top_band_curve is None:
        raise OrienteeringError("tip_top_band_curve is None.")
    if wall_thickness_mm is None or wall_thickness_mm <= 0.0:
        raise OrienteeringError(
            "wall_thickness_mm must be > 0 (got {0}).".format(wall_thickness_mm))

    tol = tolerance if (tolerance is not None and tolerance > 0.0) else sc.doc.ModelAbsoluteTolerance
    surface_brep = splint_brep if placement_brep is None else placement_brep

    nub_point = tip_top_band_curve.PointAtNormalizedLength(nub_position_param)
    _dput(debug, "band_reference_point", nub_point)
    surface_point, outward_normal = _outward_normal_at(surface_brep, nub_point, tol)
    if surface_point is None:
        raise OrienteeringError("could not find the surface normal at the nub location.")
    anchor_body = splint_brep if anchor_reference_brep is None else anchor_reference_brep
    if surface_point.DistanceTo(anchor_body.ClosestPoint(surface_point)) > 5.0 * tol:
        raise OrienteeringError("indicator anchor does not lie on the splint body.")

    # --- 4. Size, place, and build the sphere ------------------------------------------------
    nub_radius = wall_thickness_mm * ball_r_to_wall_ratio
    _dput(debug, "nub_radius", nub_radius)

    nudge = nub_radius * nub_sinking_factor
    nub_center = Point3d(surface_point.X + outward_normal.X * nudge,
                         surface_point.Y + outward_normal.Y * nudge,
                         surface_point.Z + outward_normal.Z * nudge)
    _dput(debug, "nub_center", nub_center)
    _dput(debug, "nub_normal_line",
          LineCurve(surface_point, Point3d(surface_point.X + outward_normal.X * nub_radius,
                                           surface_point.Y + outward_normal.Y * nub_radius,
                                           surface_point.Z + outward_normal.Z * nub_radius)))

    nub_sphere = Sphere(nub_center, nub_radius).ToBrep()
    if nub_sphere is None or not nub_sphere.IsValid:
        raise OrienteeringError("failed to build a valid nub sphere brep.")
    _dput(debug, "nub_sphere", nub_sphere)
    return nub_sphere


def positive_sphere_direction_indicator(splint_brep, tip_top_band_curve, wall_thickness_mm,
                                        ball_r_to_wall_ratio=0.65,
                                        nub_position_param=0.5,
                                        nub_sinking_factor=0.1,
                                        north_star_nudge_mm=5.0,
                                        tolerance=None,
                                        debug=None,
                                        *, placement_brep=None):
    """Union the normal-positioned sphere into the splint, retaining the existing additive API."""
    nub_sphere = direction_indicator_sphere(
        splint_brep, tip_top_band_curve, wall_thickness_mm,
        ball_r_to_wall_ratio, nub_position_param, nub_sinking_factor,
        north_star_nudge_mm, tolerance, debug,
        placement_brep=placement_brep,
    )
    tol = tolerance if (tolerance is not None and tolerance > 0.0) else sc.doc.ModelAbsoluteTolerance
    nub_radius = wall_thickness_mm * ball_r_to_wall_ratio
    try:
        result, success, method = robust_brep_union([splint_brep, nub_sphere], tol)
    except (BrepUnionError, InvalidBrepError) as exc:
        raise OrienteeringError("nub union failed: {0}".format(exc))
    if not success or result is None:
        raise OrienteeringError("nub union did not produce a valid result.")

    log("positive_sphere_direction_indicator: nub (r={0:.2f}mm) unioned via {1}".format(
        nub_radius, method))
    _dput(debug, "result", result)
    return result
