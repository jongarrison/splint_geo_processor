"""Check Extend2 geometry against native references and export finished meshes."""

import ast
import base64
import hashlib
import json
from importlib import reload
from pathlib import Path
import sys
import traceback
import xml.etree.ElementTree as ET

INPUT_FILES = [
    "InfinityExtend_WQX9.fixture.json",
    "InfinityExtend_278E.fixture.json",
    "InfinityExtend_JCWV.fixture.json",
    "InfinityExtend_682T.fixture.json",
    "InfinityExtend_DRXF.fixture.json",
    "InfinityExtend_PY53.fixture.json",
    "InfinityExtend_3EHK.fixture.json",
    "InfinityExtend_KHR1.fixture.json",
    # "InfinityExtend_JWA3.fixture.json",
    # "InfinityExtend_RDAQ.fixture.json",
    # "InfinityExtend_N3R0.fixture.json",
    # "InfinityExtend_345A.fixture.json",
    # "InfinityExtend_BR4F.fixture.json",
    # "InfinityExtend_5689.fixture.json",
    # "InfinityExtend_BA9Z.fixture.json",
]

_HERE = Path(__file__).resolve().parent
_ROOT = _HERE.parents[2]
_SOURCE = _ROOT / "generators/InfinityExtend.gh"
_OUTPUTS = _HERE / "outputs"
_OUTPUTS.mkdir(parents=True, exist_ok=True)
for _path in (_ROOT / "generators/src", _HERE.parent / "_devkit", _HERE):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

import bake_utils as bk
reload(bk)
_report_buffer = bk.ReportBuffer(_OUTPUTS / "last_run_report.txt")
report = _report_buffer.write


def read_reference_code():
    """Read geometry code and the angle helper without opening or solving a GH document."""
    import clr
    clr.AddReference("Grasshopper")
    from GH_IO.Serialization import GH_Archive

    archive = GH_Archive()
    if not archive.ReadFromFile(str(_SOURCE)):
        raise RuntimeError("Cannot read InfinityExtend.gh")
    tree = ET.fromstring(archive.Serialize_Xml())
    codes = {}
    for container in tree.findall(".//chunk[@name='Object']/chunks/chunk[@name='Container']"):
        identifier = container.find("items/item[@name='InstanceGuid']")
        text = container.find(".//chunk[@name='Script']/items/item[@name='Text']")
        if identifier is not None and text is not None:
            codes[identifier.text] = ast.parse(base64.b64decode(text.text).decode("utf-8"))
    preform = codes["eb6d7485-2a54-4711-a6cb-ba414c445b2b"]
    start = next(index for index, node in enumerate(preform.body)
                 if isinstance(node, ast.ImportFrom) and node.module == "FingerModel")
    preform.body = preform.body[start:]
    loader = codes["a6adc2f6-ba5e-4bcd-9da6-88abbf575b6b"]
    loader.body = [node for node in loader.body
                   if isinstance(node, ast.FunctionDef) and node.name == "float_range"]
    if len(loader.body) != 1:
        raise RuntimeError("Expected exactly one embedded float_range helper.")
    namespace = {}
    exec(compile(loader, "InfinityExtend angle helper", "exec"), namespace)
    return compile(preform, "InfinityExtend embedded preform", "exec"), namespace["float_range"]


def report_volume_delta(label, delta):
    flag = "WARNING: " if abs(delta) > 0.05 else ""
    report(f"{flag}{label} volume delta vs native: {delta:+.3f} mm3")


def compare_solid(actual, expected, *, label, surface_tolerance=5e-5):
    """Compare closed solids using volume, bounds, and bidirectional mesh-vertex samples."""
    from Rhino.Geometry import Mesh, MeshingParameters

    assert actual.IsValid and actual.IsSolid and expected.IsValid and expected.IsSolid
    report_volume_delta(label, actual.GetVolume() - expected.GetVolume())
    actual_box = actual.GetBoundingBox(True)
    expected_box = expected.GetBoundingBox(True)
    assert actual_box.Min.DistanceTo(expected_box.Min) < 1e-6
    assert actual_box.Max.DistanceTo(expected_box.Max) < 1e-6
    maximum_gap = 0.0
    for source, target in ((actual, expected), (expected, actual)):
        meshes = Mesh.CreateFromBrep(source, MeshingParameters.FastRenderMesh)
        assert meshes is not None and len(meshes) > 0
        for mesh in meshes:
            try:
                assert mesh.Vertices.Count > 0
                for index in range(0, mesh.Vertices.Count, max(1, mesh.Vertices.Count // 100)):
                    point = source.ClosestPoint(mesh.Vertices.Point3dAt(index))
                    assert point.IsValid
                    closest = target.ClosestPoint(point)
                    assert closest.IsValid
                    maximum_gap = max(maximum_gap, point.DistanceTo(closest))
            finally:
                mesh.Dispose()
    assert maximum_gap < surface_tolerance, "Surface sample gap: {0} mm".format(maximum_gap)
    return maximum_gap


def check_closed_curve_preparation():
    """Exercise seam guides, reference-start fallback, tilted winding and source preservation in Rhino."""
    import FeatureIdentification as features
    reload(features)
    from Rhino.Geometry import Circle, CurveOrientation, Line, LineCurve, Plane, Point3d, PolylineCurve, Transform, Vector3d

    reference = Circle(Plane.WorldXY, 5.0).ToNurbsCurve()
    tilted = reference.DuplicateCurve()
    assert tilted.Transform(Transform.Rotation(0.5, Vector3d.YAxis, Point3d.Origin))
    assert tilted.Translate(Vector3d(0, 0, 10))
    assert tilted.Reverse() and tilted.ChangeClosedCurveSeam(tilted.Domain.ParameterAt(.3))
    inputs = [tilted, reference]
    originals = [(curve.PointAtStart, curve.PointAtNormalizedLength(.25), curve.GetLength()) for curve in inputs]
    prepared = features.prepare_closed_curves(inputs, reference)
    for source, curve in zip(inputs, prepared):
        success, parameter = source.ClosestPoint(reference.PointAtStart)
        assert success and curve.PointAtStart.DistanceTo(source.PointAt(parameter)) < 1e-7
        planar, plane = source.TryGetPlane()
        assert planar
        if plane.Normal.Z < 0:
            plane.Flip()
        assert curve.ClosedCurveOrientation(plane) == CurveOrientation.CounterClockwise
        assert abs(curve.GetLength() - source.GetLength()) < 1e-7
    guide = Line(Point3d(20, 0, -2), Point3d(20, 0, -1))
    guided = features.prepare_closed_curves(inputs, reference, guide)
    for source, curve in zip(inputs, guided):
        assert abs(curve.GetLength() - source.GetLength()) < 1e-7
        assert curve.PointAtStart.X > 0 and abs(curve.PointAtStart.Y) < 1e-6
        assert abs(curve.PointAtStart.Z - curve.PointAtEnd.Z) < 1e-7
    for source, (start, quarter, length) in zip(inputs, originals):
        assert source.PointAtStart.DistanceTo(start) < 1e-9
        assert source.PointAtNormalizedLength(.25).DistanceTo(quarter) < 1e-9
        assert abs(source.GetLength() - length) < 1e-9
    clockwise = reference.DuplicateCurve()
    assert clockwise.Reverse()
    assert features.prepare_closed_curves([reference], clockwise)[0].ClosedCurveOrientation(
        Plane.WorldXY) == CurveOrientation.Clockwise
    assert features.prepare_closed_curves([], reference) == []
    rectangle = PolylineCurve([Point3d(-2, -1, 0), Point3d(2, -1, 0), Point3d(2, 1, 0),
                               Point3d(-2, 1, 0), Point3d(-2, -1, 0)])
    rectangle_seam = features.prepare_closed_curves([rectangle], reference)[0]
    assert rectangle_seam.PointAtStart.DistanceTo(Point3d(2, 0, 0)) < 1e-7
    reference_start = reference.PointAtStart
    reference_quarter = reference.PointAtNormalizedLength(.25)
    external = features.prepare_closed_curves([tilted], reference, guide)[0]
    assert external.PointAtStart.DistanceTo(guided[0].PointAtStart) < 1e-7
    assert reference.PointAtStart.DistanceTo(reference_start) < 1e-9
    assert reference.PointAtNormalizedLength(.25).DistanceTo(reference_quarter) < 1e-9
    invalid_cases = (
        ([LineCurve(Point3d.Origin, Point3d(1, 0, 0))], reference, None),
        ([reference], reference, Line(Point3d.Origin, Point3d.Origin)),
        ([reference], reference, Line(Point3d(0, 0, -1), Point3d(0, 0, 1))),
        ([reference], reference, Line(Point3d(-10, 0, 0), Point3d(10, 0, 0))),
        ([reference], reference, Line(Point3d(-10, 0, 10), Point3d(10, 0, 10))),
        ([Circle(Plane.WorldYZ, 5).ToNurbsCurve()], reference, None),
        ([PolylineCurve([Point3d(0, 0, 0), Point3d(2, 0, 0), Point3d(2, 2, 1),
                         Point3d(0, 2, 0), Point3d(0, 0, 0)])], reference, None),
        ([PolylineCurve([Point3d(0, 0, 0), Point3d(2, 2, 0), Point3d(2, 0, 0),
                         Point3d(0, 2, 0), Point3d(0, 0, 0)])], reference, None),
        ([Circle(Plane(Point3d(5, 0, 2), Vector3d.ZAxis), 2).ToNurbsCurve()], reference, None),
    )
    for index, (curves, direction, seam_line) in enumerate(invalid_cases):
        try:
            features.prepare_closed_curves(curves, direction, seam_line)
        except features.FeatureIdentificationError:
            continue
        raise AssertionError("Curve preparation accepted invalid/ambiguous case {0}".format(index))
    report("PASS: closed-curve preparation; optional infinite guide, fallback, tilted/reversed winding, input preservation and rejection checks")


def check_inputs(algorithm, original_range):
    """Check angle ordering, explicit-angle precedence, and invalid range rejection."""
    assert algorithm.flexion_angles({"flexion_degrees": 0, "contracture_flexion_count": 1}) == [0.0]
    for start, end, count in ((25, -8, 4), (-8, 25, 4), (0, 0, 2)):
        assert algorithm.flexion_angles({
            "contracture_flexion_start": start, "contracture_flexion_end": end,
            "contracture_flexion_count": count,
        }) == original_range(start, end, count)
    for count in (0, 1, -2, 2.5, True):
        try:
            algorithm.flexion_angles({"contracture_flexion_count": count})
        except ValueError:
            continue
        raise AssertionError("Invalid count accepted: {0}".format(count))
    for angle in (float("nan"), float("inf")):
        try:
            algorithm.flexion_angles({"flexion_degrees": angle})
        except ValueError:
            continue
        raise AssertionError("Nonfinite angle accepted")
    report("PASS: angle helper matches GH; explicit zero, ordering, and invalid ranges checked")


def check_construction(algorithm, preform, extent_band_widths):
    """Compare alignment with native GH, then verify the three guides and source preservation."""
    import FeatureIdentification
    import reference as gh_reference
    reload(gh_reference)
    from Rhino.Geometry import Line, LineCurve
    from splint_generator import StopAfterPhase

    debug = {}
    source_box = preform.outer_shell_brep.GetBoundingBox(True)
    source_volume = preform.outer_shell_brep.GetVolume()
    core_params = preform.core_finger_model.params
    oriented = algorithm.construction_guides(preform, debug=debug)
    with gh_reference.native_alignment_reference() as solve:
        expected = solve(preform)
        for key in ("inner_shell_brep", "outer_shell_brep", "material_shell_brep"):
            compare_solid(getattr(oriented, key), expected[key], label=f"Aligned {key}")
        for key in ("first_segment_line", "second_segment_line"):
            reference = expected[key]
            if isinstance(reference, Line):
                reference = LineCurve(reference)
            actual = getattr(oriented, key)
            assert actual.PointAtStart.DistanceTo(reference.PointAtStart) < 1e-7
            assert actual.PointAtEnd.DistanceTo(reference.PointAtEnd) < 1e-7
        assert oriented.joint_centroid.DistanceTo(expected["joint_centroid"]) < 1e-7
        for row in range(4):
            for column in range(4):
                name = "M{0}{1}".format(row, column)
                assert abs(getattr(oriented.first_orientation_shift_transform, name) -
                           getattr(expected["first_orientation_shift_transform"], name)) < 1e-10
    band_debug = {}
    root_width, tip_width = extent_band_widths
    bands = algorithm.band_guides(oriented, extent_band_widths=extent_band_widths, debug=band_debug)
    for band, width in ((bands.center_band, algorithm.CENTRAL_BAND_STRAP_WIDTH_MM),
                        (bands.root_band, root_width), (bands.tip_band, tip_width)):
        assert band.IsValid and abs(band.GetLength() - width) < 1e-7
    assert not FeatureIdentification.is_brep_intersected_by_curve(oriented.outer_shell_brep, bands.center_band)
    assert abs((bands.center_band.PointAtStart.X + bands.center_band.PointAtEnd.X) / 2.0 - oriented.joint_centroid.X) < 1e-7
    assert bands.center_band.PointAtStart.Z > oriented.joint_centroid.Z
    for key, signed_width, axis_end in (("root", root_width, oriented.first_segment_line.PointAtStart),
                                         ("tip", -tip_width, oriented.second_segment_line.PointAtEnd)):
        band = getattr(bands, key + "_band")
        start = band.PointAtStart
        delta = band.PointAtEnd - start
        radial = band_debug[key + "_band_volar_radius"]
        assert radial.PointAtStart.DistanceTo(axis_end) < 1e-7
        assert radial.PointAtEnd.DistanceTo(start) < 1e-7
        assert abs(delta.X - signed_width) < 1e-7
        assert abs(delta.Y) < 1e-7 and abs(delta.Z) < 1e-7
        assert start.DistanceTo(oriented.outer_shell_brep.ClosestPoint(start)) < 1e-6
        assert start.Z < oriented.joint_centroid.Z
    assert preform.outer_shell_brep.GetBoundingBox(True).Min.DistanceTo(source_box.Min) < 1e-9
    assert preform.outer_shell_brep.GetBoundingBox(True).Max.DistanceTo(source_box.Max) < 1e-9
    assert abs(preform.outer_shell_brep.GetVolume() - source_volume) < 1e-7
    assert preform.core_finger_model.params is core_params
    for stop_after in (2, 3, 4, 5, 6):
        stopped_debug = {}
        try:
            if stop_after <= 4:
                algorithm.construction_guides(preform, debug=stopped_debug, stop_after=stop_after)
            else:
                algorithm.band_guides(oriented, extent_band_widths=extent_band_widths,
                                      debug=stopped_debug, stop_after=stop_after)
        except StopAfterPhase as exc:
            assert exc.phase == stop_after
            assert stopped_debug["_phases"][-1]["number"] == stop_after
        else:
            raise AssertionError("Expected early stop at phase {0}".format(stop_after))
    phases = debug["_phases"] + band_debug["_phases"]
    debug.update(band_debug)
    debug["_phases"] = phases
    assert [phase["number"] for phase in phases] == [2, 3, 4, 5, 6]
    return oriented, bands, debug


def check_body(algorithm, preform, oriented, bands):
    """Compare closed bodies with isolated native GH, preserving every input and wall section."""
    import reference as gh_reference
    from splint_generator import StopAfterPhase

    source_volumes = [getattr(oriented, key).GetVolume() for key in (
        "inner_shell_brep", "outer_shell_brep", "material_shell_brep")]
    endpoints = [(band.PointAtStart, band.PointAtEnd) for band in bands]
    debug = {}
    result = algorithm.basic_body(oriented, bands, debug=debug)
    assert result.splint_body.IsValid and result.splint_body.IsSolid and result.splint_body.IsManifold
    assert 0 < result.splint_body.GetVolume() < source_volumes[2]
    assert result.profile.cutter_curve.IsValid and result.profile.cutter_curve.IsClosed
    assert [phase["number"] for phase in debug["_phases"]] == [7, 8, 9]
    for key in ("distal_outer_section_curves", "proximal_outer_section_curves", "distal_inner_section_curves", "proximal_inner_section_curves"):
        curves = getattr(result.wall_sections, key)
        assert curves and all(curve.IsValid for curve in curves)
    with gh_reference.native_alignment_reference(include_body=True) as solve:
        expected = solve(preform, bands)
        maximum_gap = max(
            compare_solid(result.wall_sections.side_cutter_volume, expected["side_cutter_volume"],
                          label="Side cutter"),
            compare_solid(result.splint_body, expected["splint_body"],
                          label="Phase 9 body", surface_tolerance=0.001),
        )
        actual = result.profile.cutter_curve
        native = expected["cutter_curve"]
        assert abs(actual.GetLength() - native.GetLength()) < 1e-6
        for source, target in ((actual, native), (native, actual)):
            for index in range(101):
                point = source.PointAtNormalizedLength(index / 100.0)
                success, parameter = target.ClosestPoint(point)
                assert success and point.DistanceTo(target.PointAt(parameter)) < 1e-6
    for stop_after in (7, 8, 9):
        stopped_debug = {}
        try:
            algorithm.basic_body(oriented, bands, debug=stopped_debug, stop_after=stop_after)
        except StopAfterPhase as exc:
            assert exc.phase == stop_after
            assert stopped_debug["_phases"][-1]["number"] == stop_after
        else:
            raise AssertionError("Expected early stop at phase {0}".format(stop_after))
    for key, volume in zip(("inner_shell_brep", "outer_shell_brep", "material_shell_brep"), source_volumes):
        assert abs(getattr(oriented, key).GetVolume() - volume) < 1e-7
    for band, (start, end) in zip(bands, endpoints):
        assert band.PointAtStart.DistanceTo(start) < 1e-9
        assert band.PointAtEnd.DistanceTo(end) < 1e-9
    return debug, maximum_gap, result.splint_body.GetVolume()


def check_shared_indicator_placement(algorithm):
    """Discriminate normal-based sphere placement from world-Z offsets for both Boolean signs."""
    from Rhino.Geometry import BoundingBox, Brep, LineCurve, Point3d, Transform, Vector3d

    for angle in (0.0, 0.6):
        body = Brep.CreateFromBox(BoundingBox(Point3d(0, 0, 0), Point3d(4, 20, 20)))
        band = LineCurve(Point3d(6, 8, 10), Point3d(6, 12, 10))
        transform = Transform.Rotation(angle, Vector3d.YAxis, Point3d.Origin)
        assert body.Transform(transform) and band.Transform(transform)
        anchor = Point3d(4, 10, 10)
        anchor.Transform(transform)
        normal = Vector3d(Vector3d.XAxis)
        normal.Transform(transform)
        radius = 1.75 * 0.68
        for recessed in (False, True):
            volume = body.GetVolume()
            debug = {}
            result = algorithm.SplintFinishing.direction_indicator(
                body, band, 1.75, 2.0, 0.5, 0.1, 0.68, recessed=recessed, debug=debug)
            solid = result.finished_splint
            assert solid.IsValid and solid.IsSolid and solid.IsManifold
            assert debug["nub_center"].DistanceTo(anchor + normal * (radius * 0.1)) < 1e-7
            assert (solid.GetVolume() < volume) if recessed else (solid.GetVolume() > volume)
            assert abs(body.GetVolume() - volume) < 1e-7
    report("PASS: raised/recessed indicators share normal-based placement on lateral and tilted surfaces")


def check_upper_comfort(algorithm, body, profile, oriented):
    """Check upper solids and compare the near/far construction with the native cone."""
    from reference import native_upper_cone_reference

    volume = body.GetVolume()
    debug = {}
    result = algorithm.upper_comfort_trimming(body, profile=profile, oriented=oriented, debug=debug)
    solid = result.comfort_trimmed_splint_brep
    assert solid.IsValid and solid.IsSolid and solid.IsManifold
    assert 0 < solid.GetVolume() < volume
    assert abs(body.GetVolume() - volume) < 1e-7
    assert len(result.upper_lip_landmarks) == 6
    maximum_gap = 0.0
    with native_upper_cone_reference() as solve:
        for end in ("tip", "root"):
            points = [result.upper_lip_landmarks[end + suffix] for suffix in ("_y_max", "_mid", "_y_min")]
            native_debug = {}
            native = solve(debug["upper_comfort_center"], points, debug=native_debug)
            construction = debug[end + "_upper_cone_construction"]
            for key in ("near_points", "far_points"):
                native_points = [point for branch in native_debug[key] for point in branch]
                assert len(native_points) == 3
                gap = max(min(point.DistanceTo(reference) for reference in native_points)
                          for point in construction[key])
                assert gap < 1e-5, "Native upper {0} {1} gap: {2:g} mm".format(end, key, gap)
                maximum_gap = max(maximum_gap, gap)
            report_volume_delta(f"Phase 10 {end} loft",
                                getattr(result, end + "_comfort_cutter").GetVolume() - abs(native.GetVolume()))
    return result, debug, maximum_gap


def check_lip_point_annotations(debug, layer_prefix, previous_object_ids):
    """Require three named points per lip, with each text dot offset above its baked point."""
    import scriptcontext as sc
    from Rhino.Geometry import Point, TextDot

    dots = {}
    for obj in sc.doc.Objects.FindByLayer(layer_prefix + "labels"):
        if obj.Id in previous_object_ids:
            continue
        geometry = obj.Geometry
        if isinstance(geometry, TextDot) and geometry.Text.startswith(("upper_lip_landmarks.", "lower_lip_landmarks.")):
            assert geometry.Text not in dots, "Duplicate lip point label: " + geometry.Text
            dots[geometry.Text] = geometry.Point
    expected_names = set()
    for key in ("upper_lip_landmarks", "lower_lip_landmarks"):
        landmarks = debug[key]
        assert set(landmarks) == {end + suffix for end in ("tip", "root")
                                  for suffix in ("_y_min", "_mid", "_y_max")}
        phase = next(phase for phase in debug["_phases"] if key in phase["keys"])
        layer = layer_prefix + "P{0}_{1}".format(phase["number"], phase["title"].replace(" ", "_"))
        baked = {obj.Attributes.Name: obj.Geometry for obj in sc.doc.Objects.FindByLayer(layer)
             if obj.Id not in previous_object_ids}
        for name in landmarks:
            label = key + "." + name
            expected_names.add(label)
            assert label in dots and label in baked, "Missing lip point preview: " + label
            assert isinstance(baked[label], Point)
            delta = dots[label] - baked[label].Location
            steps = (delta.Z - bk.GEOMETRY_LABEL_Z_OFFSET_MM) / bk.GEOMETRY_LABEL_Z_STEP_MM
            assert abs(delta.X) < 1e-9 and abs(delta.Y) < 1e-9, label
            assert round(steps) >= 0 and abs(steps - round(steps)) < 1e-9, label
    assert set(dots) == expected_names
    report("PASS: all 12 lip construction points have unique anchored text annotations")


def check_direction_indicator(algorithm, body, bands, oriented, body_debug, debug, wall_thickness):
    """Validate the recess after both lip trims, including depth and inner-bore clearance."""
    import scriptcontext as sc
    from Rhino.Geometry.Intersect import Intersection

    volume = body.GetVolume()
    start, end = bands.tip_band.PointAtStart, bands.tip_band.PointAtEnd
    phase9_body = body_debug["splint_body"]
    result = algorithm.direction_indicator(
        body, bands.tip_band, oriented.outer_shell_brep, phase9_body=phase9_body,
        side_cutter_volume=body_debug["side_cutter_volume"], distal_cut_line=body_debug["distal_cut_line"],
        wall_thickness_mm=wall_thickness, debug=debug)
    solid = result.finished_splint
    assert solid.IsValid and solid.IsSolid and solid.IsManifold
    assert 0 < solid.GetVolume() < volume
    normal = debug["nub_normal_line"].Line.Direction
    assert normal.Unitize()
    anchor = debug["nub_normal_line"].PointAtStart
    section = debug["indicator_band_section"]
    assert section.PointAtStart.X < section.PointAtEnd.X
    fraction = algorithm.INDICATOR_DISTAL_BAND_FRACTION
    reference = section.PointAtNormalizedLength(fraction)
    assert anchor.DistanceTo(reference) <= sc.doc.ModelAbsoluteTolerance
    radius = wall_thickness * 0.68
    assert abs(debug["nub_radius"] - radius) < 1e-9
    assert debug["nub_center"].DistanceTo(anchor + normal * (radius * 0.1)) < 1e-7
    other_traces = debug["indicator_other_outer_traces"]
    report("Indicator anchor along Phase 9 distal section: {0:.2f}% over {1:.3f} mm; "
           "panel found {2} other outer traces".format(100.0 * fraction, section.GetLength(), len(other_traces)))
    assert not phase9_body.IsPointInside(anchor + normal * 0.05, 0.001, False)
    assert phase9_body.IsPointInside(anchor - normal * 0.05, 0.001, False)
    assert anchor.DistanceTo(oriented.outer_shell_brep.ClosestPoint(anchor)) < 1e-6
    _, curves, points = Intersection.BrepBrep(debug["nub_sphere"], oriented.inner_shell_brep, 0.001)
    assert curves is None or len(curves) == 0, "Indicator sphere reaches the inner bore."
    assert points is None or len(points) == 0, "Indicator sphere touches the inner bore."
    assert abs(body.GetVolume() - volume) < 1e-7
    assert bands.tip_band.PointAtStart.DistanceTo(start) < 1e-9
    assert bands.tip_band.PointAtEnd.DistanceTo(end) < 1e-9
    preview = {
        "orientation_recess_preview": solid,
        "indicator_sphere": debug["nub_sphere"],
        "indicator_normal": debug["nub_normal_line"],
        "indicator_center": debug["nub_center"],
        "indicator_band_section": section,
        "indicator_section_panel": debug["indicator_section_panel"],
        "indicator_band_endpoints": debug["indicator_band_endpoints"],
        "indicator_band_anchor": reference,
    }
    if other_traces:
        preview["indicator_other_outer_traces"] = other_traces
    preview["_phases"] = [{"number": 12, "title": "Orientation recess after both lip trims",
                           "keys": list(preview)}]
    return preview, volume - solid.GetVolume()


def export_worn_fixture(algorithm, filename):
    from Rhino.Geometry import Point3d, Transform
    import worn_reference

    reload(worn_reference)

    fixture = json.loads((_ROOT / "test-fixtures" / filename).read_text(encoding="utf-8"))
    raw_data = json.loads(fixture["params"])
    object_id = fixture["metadata"]["objectId"]
    debug = {}
    result = algorithm.InfinityExtend2Generator().generate(raw_data, object_id, debug=debug)
    angles = result.metadata["flexion_degrees"]
    if any(len(debug[key]) != len(angles) for key in ("finished_meshes", "members", "radial_anchors")):
        raise RuntimeError("Finished meshes, frames, and angles must match.")
    references = []
    for mesh, member, target, angle in zip(debug["finished_meshes"], debug["members"],
                                           debug["radial_anchors"], angles):
        placement = Transform.Translation(target - member["floor_anchor"]) * member["build_plate_transform"]
        proximal = member["first_segment_line"]
        distal = member["second_segment_line"]
        centerline = [Point3d(point) for point in
                      (proximal.PointAtStart, proximal.PointAtEnd, distal.PointAtEnd)]
        for point in centerline:
            point.Transform(placement)
        suffix = f"_{angle:g}" if len(angles) > 1 else ""
        path = _OUTPUTS / f"DEV_InfinityExtend2_{object_id}{suffix}.worn.json"
        worn_reference.write_worn_reference(path, mesh, filename, centerline, angle)
        references.append(path.name)
        report(f"Worn reference saved: {path}")
    if len(references) > 1:
        manifest = _OUTPUTS / f"DEV_InfinityExtend2_{object_id}.series.json"
        manifest.write_text(json.dumps({"fixture": filename, "members": references}), encoding="utf-8")
        report(f"Series manifest saved: {manifest}")


def main():
    """Keep fixture IO, original-code comparison, and preview baking outside the algorithm."""
    import scriptcontext as sc
    import InfinityFlex2
    reload(InfinityFlex2)
    import InfinityExtend2
    reload(InfinityExtend2)
    if "--worn-reference" in sys.argv[1:]:
        ids = [value.upper() for value in sys.argv[1:] if value != "--worn-reference"]
        if len(ids) != 1 or not ids[0].isascii() or not ids[0].isalnum():
            raise ValueError("--worn-reference requires one ASCII alphanumeric fixture ID.")
        export_worn_fixture(InfinityExtend2, f"InfinityExtend_{ids[0]}.fixture.json")
        return
    import SplintMeshes2
    reload(SplintMeshes2)
    from splint_generator import StopAfterPhase

    original_hash = hashlib.sha256(_SOURCE.read_bytes()).hexdigest()
    report("=== InfinityExtend2 preform/construction/body/upper-comfort comparison ===")
    report("Reference GH SHA256: " + original_hash)
    reference_code, original_range = read_reference_code()
    check_closed_curve_preparation()
    check_inputs(InfinityExtend2, original_range)
    check_shared_indicator_placement(InfinityExtend2)
    fixture_ids = sys.argv[1:]
    if any(not value.isascii() or not value.isalnum() for value in fixture_ids):
        raise ValueError("Fixture IDs must be ASCII alphanumeric.")
    filenames = [f"InfinityExtend_{value.upper()}.fixture.json" for value in fixture_ids] or INPUT_FILES
    row_index = 0
    for filename in filenames:
        fixture = json.loads((_ROOT / "test-fixtures" / filename).read_text(encoding="utf-8"))
        raw_data = json.loads(fixture["params"])
        wall_thickness, extent_band_widths = InfinityExtend2.adjusted_dimensions(raw_data)
        object_id = fixture["metadata"]["objectId"]
        if fixture.get("note"):
            report("Fixture {}: {}".format(object_id, fixture["note"]))
        debug = {}
        results = InfinityExtend2.generate_preforms(raw_data, object_id, debug=debug)
        assert debug["raw_data"] == raw_data and debug["object_id"] == object_id
        assert [phase["number"] for phase in debug["_phases"]] == [0, 1]
        expected_angles = [raw_data["flexion_degrees"]] if "flexion_degrees" in raw_data else original_range(
            raw_data["contracture_flexion_start"], raw_data["contracture_flexion_end"],
            raw_data["contracture_flexion_count"])
        assert [result.flexion_degrees for result in results] == expected_angles
        flat_members = []
        for angle_index, result in enumerate(results):
            preform = result.preform
            preform_preview = {
                "preform_shell_brep": preform.material_shell_brep,
                "splint_centerline": preform.splint_centerline,
            }
            preform_title = "Finger preform"
            preform_check = "legacy preform comparison skipped (split lengths or custom band geometry)"
            if ("inter_phalanx_distance_mm" in raw_data
                    and extent_band_widths == (InfinityExtend2.EXTENT_BAND_STRAP_WIDTH_MM,) * 2
                    and not any(key in raw_data for key in (
                        "joint_to_root_band_middle_mm", "joint_to_tip_band_middle_mm"))):
                namespace = {
                    "reload": reload,
                    "shell_thickness": wall_thickness,
                    "root_circ": raw_data["root_circumference_mm"],
                    "mid_circ": raw_data["mid_circumference_mm"],
                    "tip_circ": raw_data["tip_circumference_mm"],
                    "flexion_degrees": result.flexion_degrees,
                    "inter_phalanx_distance": raw_data["inter_phalanx_distance_mm"],
                    "extent_band_width": InfinityExtend2.EXTENT_BAND_STRAP_WIDTH_MM,
                }
                exec(reference_code, namespace)
                gaps = (
                    compare_solid(preform.inner_shell_brep, namespace["cFinger_brep"], label="Inner preform"),
                    compare_solid(preform.outer_shell_brep, namespace["sFinger_brep"], label="Outer preform"),
                    compare_solid(preform.material_shell_brep, namespace["splintBlank"], label="Material preform"),
                )
                preform_preview["original_shell_brep"] = namespace["splintBlank"]
                preform_title = "Preform comparison"
                preform_check = "preform gap {:.9f} mm".format(max(gaps))
            assert preform.core_finger_model.success
            assert preform.core_finger_model.params.pip_flex == result.flexion_degrees
            assert preform.core_finger_model.get_perp_frame("pip") is not None
            assert debug["preform_debug"][angle_index]["shell_params"].shell_thickness == wall_thickness
            oriented, bands, preview = check_construction(InfinityExtend2, preform, extent_band_widths)
            body_debug, body_gap, body_volume = check_body(InfinityExtend2, preform, oriented, bands)
            profile = InfinityExtend2.BandCutter.SideCutterProfileResult(
                body_debug["proximal_cut_line"], body_debug["distal_cut_line"], body_debug["cutter_curve"])
            upper, upper_debug, upper_gap = check_upper_comfort(
                InfinityExtend2, body_debug["splint_body"], profile, oriented)
            lower_debug = {}
            lower = InfinityExtend2.lower_comfort_trimming(
                upper.comfort_trimmed_splint_brep,
                profile=profile,
                oriented=oriented, debug=lower_debug)
            for lip_name, sides in (("tip", ("y_min", "y_max")), ("root", ("y_max", "y_min"))):
                arc = lower_debug[lip_name + "_lower_barrel_construction"]["barrel_inner_arc"]
                for endpoint, side in zip((arc.PointAtStart, arc.PointAtEnd), sides):
                    assert endpoint.DistanceTo(lower.lower_lip_landmarks[lip_name + "_" + side]) < 1e-7
            lower_body = lower.comfort_trimmed_splint_brep
            assert lower_body.IsValid and lower_body.IsSolid and lower_body.IsManifold
            upper_body = upper.comfort_trimmed_splint_brep
            report("Upper lip cut: {:.3f} mm3 (Phase 9 body: {:.3f} mm3)".format(
                body_volume - upper_body.GetVolume(), body_volume))
            tip_trim_volume = lower_debug["tip_lower_comfort_trimmed_brep"].GetVolume()
            report("Phase 11 {0} angle {1:g}: tip cut {2:.3f} mm3; root cut {3:.3f} mm3".format(
                object_id, result.flexion_degrees, upper_body.GetVolume() - tip_trim_volume,
                tip_trim_volume - lower_body.GetVolume()))
            landmark_gaps = ", ".join("{0}={1:.3f}".format(
                name, point.DistanceTo(upper_body.ClosestPoint(point)))
                for name, point in lower.lower_lip_landmarks.items())
            report("Phase 11 landmark gaps to the input body (mm): " + landmark_gaps)
            indicator_debug = {}
            indicator_preview = {}
            id_debug = {}
            plate_debug = {}
            try:
                try:
                    indicator_preview, recess_volume = check_direction_indicator(
                        InfinityExtend2, lower_body, bands, oriented, body_debug, indicator_debug, wall_thickness)
                except Exception as exc:
                    for key in ("indicator_section_panel", "indicator_band_section", "indicator_band_endpoints",
                                "band_reference_point", "nub_normal_line", "nub_sphere"):
                        if key in indicator_debug:
                            indicator_preview[key] = indicator_debug[key]
                    indicator_preview["_phases"] = [{"number": 12, "title": "Orientation recess failed",
                                                     "keys": list(indicator_preview)}]
                    raise RuntimeError("Phase 12 failed for {0}_{1} ({2:g} deg): {3}".format(
                        object_id, angle_index, result.flexion_degrees, exc)) from exc
                recessed = indicator_preview["orientation_recess_preview"]
                embossed = InfinityExtend2.id_embossing_gun(
                    recessed, object_id, oriented.joint_centroid, oriented.inner_shell_brep,
                    wall_thickness_mm=wall_thickness, debug=id_debug)
                report("Phase 13 {0}: projected {1} letter solids; ID recess removes {2:.6f} mm3".format(
                    object_id, len(id_debug["projected_id_letters"]), recessed.GetVolume() - embossed.GetVolume()))
                flat_members.append(InfinityExtend2.orienting_to_build_plate(
                    embossed, profile.proximal_cut_line, debug=plate_debug))
            finally:
                phases = [{"number": 1, "title": preform_title,
                           "keys": list(preform_preview)}] + preview["_phases"]
                for stage in (body_debug, upper_debug, lower_debug, indicator_preview, id_debug, plate_debug):
                    phases.extend(stage.get("_phases", []))
                    preview.update(stage)
                preview.update(preform_preview, _phases=phases)
                shell_overlays = {5: "center_band_outer_shell", 6: "extent_bands_outer_shell"}
                for phase in phases:
                    shell_key = shell_overlays.get(phase["number"])
                    if shell_key:
                        preview[shell_key] = preview["outer_shell_brep"]
                        phase["keys"] = [*phase["keys"], shell_key]
                bk.add_finger_phase_overlays(
                    preview, preform.core_finger_model, result.flexion_degrees, report)
                layer_prefix = "InfinityExtend2_{0}_{1}_".format(object_id, angle_index)
                previous_object_ids = {obj.Id for obj in sc.doc.Objects}
                bk.bake_phase_geometry(
                    preview, row_y=row_index * 100.0, preview_filter={"1+"}, report=report,
                    layer_prefix=layer_prefix, job_label="{} - InfinityExtend2".format(object_id))
                sc.doc.Views.Redraw()
            check_lip_point_annotations(preview, layer_prefix, previous_object_ids)
            row_index += 1
            report("PASS {0} angle {1:g}: {2}; cutter/body gap {3:.9f} mm; closed manifold body {4:.6f} mm3; native GH alignment/profile/body matched; phases 2-9 early stops checked".format(
                object_id, result.flexion_degrees, preform_check, body_gap, body_volume))
            report("PASS {0} angle {1:g}: native upper circle-point gap {2:.9f} mm; upper-trimmed solid {3:.6f} mm3".format(
                object_id, result.flexion_degrees, upper_gap, upper.comfort_trimmed_splint_brep.GetVolume()))
            report("PASS {0} angle {1:g}: normal-based orientation recess removes {2:.9f} mm3; depth and inner-bore clearance checked".format(
                object_id, result.flexion_degrees, recess_volume))
        radial_debug = {}
        arranged = InfinityExtend2.radial_arrangement(flat_members, debug=radial_debug)
        assert len(arranged) == len(expected_angles)
        arranged_bounds = []
        for member, placed, target in zip(flat_members, arranged, radial_debug["radial_anchors"]):
            assert placed.IsValid and placed.IsSolid and placed.IsManifold
            bounds = placed.GetBoundingBox(True)
            original = member.flat_splint.GetBoundingBox(True)
            shift = target - member.floor_anchor
            assert abs(bounds.Min.Z) <= sc.doc.ModelAbsoluteTolerance
            assert bounds.Min.DistanceTo(original.Min + shift) < 1e-6
            assert bounds.Max.DistanceTo(original.Max + shift) < 1e-6
            for previous in arranged_bounds:
                assert (bounds.Min.X >= previous.Max.X or bounds.Max.X <= previous.Min.X
                        or bounds.Min.Y >= previous.Max.Y or bounds.Max.Y <= previous.Min.Y)
            arranged_bounds.append(bounds)
        bk.bake_phase_geometry(radial_debug, row_y=(row_index + 1) * 100.0,
                               report=report, layer_prefix="InfinityExtend2_{0}_series_".format(object_id))
        row_index += 3
        report("PASS {0}: {1} build-plate members placed without overlapping footprints".format(
            object_id, len(arranged)))
        mesh_debug = {}
        meshes = InfinityExtend2.finish_meshes(arranged, debug=mesh_debug)
        bk.bake_phase_geometry(mesh_debug, row_y=(row_index - 2) * 100.0,
                               report=report, layer_prefix="InfinityExtend2_{0}_mesh_".format(object_id))
        exported = SplintMeshes2.export_mesh_with_metadata(
            meshes, str(_OUTPUTS), "DEV_InfinityExtend2_" + object_id, "3mf",
            custom_metadata={"algorithm": "InfinityExtend2", "object_id": object_id,
                             "flexion_degrees": expected_angles, "member_count": len(meshes)},
            emit_pipeline_signal=False)
        report("PASS {0}: exported {1} finished mesh(es) to {2}".format(
            object_id, len(meshes), exported["file_path"]))
        try:
            InfinityExtend2.generate_preforms(raw_data, object_id, stop_after=0)
        except StopAfterPhase as exc:
            assert exc.phase == 0
        else:
            raise AssertionError("Phase 0 early-stop did not stop")
    assert InfinityFlex2.AXIAL_BAND_THICKNESS_MM == 2.0
    assert hashlib.sha256(_SOURCE.read_bytes()).hexdigest() == original_hash
    sc.doc.Views.Redraw()
    report("PASS: original GH unchanged; Flex2 thickness remains 2.0 mm")
    report("Native upper-cutter comparison uses Python landmarks; original landmark-graph parity is not yet checked")
    report("Lower trim placement remains provisional; exports are for development review")


try:
    main()
except Exception:
    report(traceback.format_exc())
    raise
finally:
    _report_buffer.flush()