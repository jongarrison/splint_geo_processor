"""Shared hollow finger preform construction for the Infinity splint families."""

import json
import math
from dataclasses import replace
from importlib import reload
from typing import NamedTuple, TYPE_CHECKING

from Rhino.Geometry import Brep, PolylineCurve
from splintcommon import log

if TYPE_CHECKING:
    import FingerModel


class FingerPreformResult(NamedTuple):
    inner_shell_brep: Brep
    outer_shell_brep: Brep
    shell_components: list[Brep]
    material_shell_brep: Brep
    splint_centerline: PolylineCurve
    mid_r: float
    core_finger_model: "FingerModel.FingerModelResult"


def build_finger_preform(axial_band_thickness_mm: float, root_circ: float,
                        mid_circ: float, tip_circ: float, flexion_degrees: float,
                        inter_phalanx_distance: float, extent_band_width: float,
                        *, midpoint_distances=None, band_middle_distances=None, extent_band_widths=None,
                        debug=None) -> FingerPreformResult:
    """Subtract the full core from a thickened, PIP-centered trimmed shell.

    Use full phalanx lengths on each side of the splinted joint, in millimeters.
    Retain the queryable core model directly rather than its GH transport wrapper.
    """
    import FingerModel
    reload(FingerModel)
    import BrepDifference
    reload(BrepDifference)

    data = debug if debug is not None else {}
    trim_distance_mm = (inter_phalanx_distance + extent_band_width) / 2.0
    proximal_side_phalanx_length_mm = distal_side_phalanx_length_mm = inter_phalanx_distance
    proximal_trim = distal_trim = trim_distance_mm
    root_width, tip_width = extent_band_widths or (extent_band_width, extent_band_width)
    if extent_band_widths is not None:
        proximal_trim = (inter_phalanx_distance + root_width) / 2.0
        distal_trim = (inter_phalanx_distance + tip_width) / 2.0
    if midpoint_distances is not None:
        proximal_midpoint, distal_midpoint = midpoint_distances
        proximal_side_phalanx_length_mm = 2.0 * proximal_midpoint
        distal_side_phalanx_length_mm = 2.0 * distal_midpoint
        proximal_trim = proximal_midpoint + root_width / 2.0
        distal_trim = distal_midpoint + tip_width / 2.0
    if band_middle_distances is not None:
        root_middle, tip_middle = band_middle_distances
        proximal_trim = root_middle + root_width / 2.0
        distal_trim = tip_middle + tip_width / 2.0
    core_params = FingerModel.FingerParams(
        start_at="proximal", end_at="middle",
        mcp_circ=max(2.0, 2.0 * root_circ - mid_circ),
        proximal_mid_circ=root_circ, pip_circ=mid_circ,
        middle_mid_circ=tip_circ, dip_circ=max(2.0, 2.0 * tip_circ - mid_circ),
        metacarpal_len=20.0,
        proximal_len=proximal_side_phalanx_length_mm, middle_len=distal_side_phalanx_length_mm,
        pip_flex=flexion_degrees,
    )
    shell_params = replace(
        core_params, shell_thickness=axial_band_thickness_mm,
        trim_start=("pip", -proximal_trim), trim_end=("pip", distal_trim),
    )
    dimensions = {
        "mcp_circ_mm": core_params.mcp_circ,
        "dip_circ_mm": core_params.dip_circ,
        "trim_distance_mm": trim_distance_mm,
        "mid_r": mid_circ / (2.0 * math.pi),
    }
    data.update(dimensions)
    data.update(core_params=core_params, shell_params=shell_params)
    log("Finger preform dimensions: " + json.dumps(dimensions, sort_keys=True))

    core = FingerModel.create_finger_model_result(core_params, tolerance=None)
    data.update(
        core_finger_model=core, core_centerline=PolylineCurve(core.centerline),
        inner_shell_brep=core.finger_brep, core_components=core.components,
        core_joint_positions=core.joint_positions,
    )
    centerline, outer_shell_brep, shell_components, joints = FingerModel.create_finger_model(
        shell_params, tolerance=None, return_parts=True)
    data.update(
        outer_centerline=PolylineCurve(centerline), outer_shell_brep=outer_shell_brep,
        shell_components=shell_components, outer_joint_positions=joints,
    )
    if shell_components is None:
        raise RuntimeError("Finger preform: outer model did not return shell components.")
    material_shell_brep, success, method = BrepDifference.robust_brep_difference(
        minuend=outer_shell_brep, subtrahend=core.finger_brep, base_tolerance=0.001)
    data["preform_boolean_method"] = method
    if not success or material_shell_brep is None:
        raise RuntimeError("Finger preform: subtraction failed ({0})".format(method))
    data["material_shell_brep"] = material_shell_brep
    if not material_shell_brep.IsValid or not material_shell_brep.IsSolid:
        raise RuntimeError("Finger preform must be a valid closed solid.")
    data["splint_centerline"] = data["outer_centerline"]
    log("Finger preform: hollow solid created via {0}".format(method))
    return FingerPreformResult(
        inner_shell_brep=core.finger_brep, outer_shell_brep=outer_shell_brep,
        shell_components=shell_components, material_shell_brep=material_shell_brep,
        splint_centerline=data["splint_centerline"], mid_r=data["mid_r"],
        core_finger_model=core,
    )