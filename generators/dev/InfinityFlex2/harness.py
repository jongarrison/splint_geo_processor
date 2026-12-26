"""Run local InfinityFlex2 fixtures, preview phase geometry, and optionally export the mesh."""

INPUT_FILES = ["WQPG.json"]
STOP_AFTER = None
PREVIEW_FILTER = set()
ENABLE_MESH_EXPORT = True

import json
import sys
import traceback
from importlib import reload
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_SRC = _HERE.parent.parent / "src"
_DEVKIT = _HERE.parent / "_devkit"
_INPUTS = _HERE / "inputs"
_OUTPUTS = _HERE / "outputs"
_OUTPUTS.mkdir(parents=True, exist_ok=True)
_REPORT = _OUTPUTS / "last_run_report.txt"
for _path in (_SRC, _DEVKIT):
    if str(_path) not in sys.path:
        sys.path.append(str(_path))

import bake_utils as bk
reload(bk)

_report_buffer = bk.ReportBuffer(_REPORT)
report = _report_buffer.write


def check_indicator_clearance(debug):
    """Measure the lowest point of the nub against the rotated distal cut plane."""
    from Rhino.Geometry import Point3d

    center = Point3d(debug["nub_center"])
    center.Transform(debug["build_plate_rotation_transform"])
    plate_z = debug["build_plate_oriented_distal_cut_line"].PointAtStart.Z
    clearance = center.Z - debug["nub_radius"] - plate_z
    report("Indicator clearance above distal cut: {0:.3f} mm".format(clearance))
    if clearance <= 0.0:
        raise RuntimeError("Direction indicator intersects the build plate.")


def export_worn_reference(mesh, debug, fixture_path, object_id):
    from Rhino.Geometry import Point3d

    rotation = debug["build_plate_rotation_transform"]

    def coords(point):
        return [point.X, point.Y, point.Z]

    def oriented(point):
        copy = Point3d(point)
        copy.Transform(rotation)
        return coords(copy)

    proximal = debug["first_segment_line"]
    distal = debug["second_segment_line"]
    path = _OUTPUTS / f"DEV_InfinityFlex2_{object_id}.worn.json"
    path.write_text(json.dumps({
        "fixture": fixture_path.name,
        "units": "mm",
        "centerline": [oriented(proximal.PointAtStart), oriented(proximal.PointAtEnd),
                       oriented(distal.PointAtEnd)],
        "vertices": [coords(point) for point in mesh.Vertices],
        "faces": [[face.A, face.B, face.C] if face.IsTriangle
                  else [face.A, face.B, face.C, face.D] for face in mesh.Faces],
    }), encoding="utf-8")
    report(f"Worn reference saved: {path}")


def main():
    """Keep geometry in the generator and preview/export responsibilities in this harness."""
    report("=== InfinityFlex2 dev harness ===")

    import splintcommon
    reload(splintcommon)
    if not splintcommon.sc.sticky.get("SF_RHINO_RUN_CONTEXT"):
        Path(splintcommon.get_log_filepath()).write_text("", encoding="utf-8")

    import InfinityFlex2
    reload(InfinityFlex2)
    import SplintMeshes2
    reload(SplintMeshes2)
    # Algorithm reload recreates this exception class; import it afterward for a matching catch.
    from splint_generator import StopAfterPhase

    inputs = []
    export_worn = "--worn-reference" in sys.argv[1:]
    fixture_ids = [value.upper() for value in sys.argv[1:] if value != "--worn-reference"]
    if export_worn and not fixture_ids:
        raise ValueError("--worn-reference requires a fixture ID.")
    if any(not value.isascii() or not value.isalnum() for value in fixture_ids):
        raise ValueError("Fixture IDs must be ASCII alphanumeric.")
    for object_id in fixture_ids:
        fixtures = _SRC.parents[1] / "test-fixtures"
        algorithm = "InfinityFlex2"
        path = fixtures / f"{algorithm}_{object_id}.fixture.json"
        if not path.exists():
            algorithm = "InfinityFlex"
            path = fixtures / f"{algorithm}_{object_id}.fixture.json"
        fixture = json.loads(path.read_text(encoding="utf-8"))
        if fixture.get("algorithm") != algorithm or fixture["metadata"]["objectId"] != object_id:
            raise ValueError(f"Unexpected algorithm or object ID in {path.name}")
        inputs.append((path, object_id, json.loads(fixture["params"])))
    if not fixture_ids:
        for name in INPUT_FILES:
            path = _INPUTS / name
            raw_data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(raw_data, dict) or "params" in raw_data:
                raise ValueError("{0}: expected bare measurements, not a job envelope".format(name))
            inputs.append((path, path.stem, raw_data))

    import scriptcontext as sc

    for row_index, (path, object_id, raw_data) in enumerate(inputs):
        report("running InfinityFlex2Generator.generate: {0} (objectID {1})".format(
            path.name, object_id))
        debug = {}
        generator = InfinityFlex2.InfinityFlex2Generator()
        result = None
        splintcommon.mark_generation_start()
        try:
            try:
                result = generator.generate(raw_data, object_id, debug=debug,
                                            stop_after=STOP_AFTER)
                report("status: {0}".format(result.metadata["status"]))
            except StopAfterPhase as exc:
                report("STOPPED AFTER phase {0}: {1}".format(exc.phase, exc.title))
            if result is not None or "proximal_top_band" in debug:
                proximal_width = debug["proximal_top_band"].GetLength()
                distal_width = debug["distal_top_band"].GetLength()
                for side, width in (("proximal", proximal_width), ("distal", distal_width)):
                    expected_width = InfinityFlex2.EXTENT_BAND_STRAP_WIDTH_MM + raw_data.get(
                        f"{side}_band_width_augmentation_mm", 0)
                    assert abs(width - expected_width) < 1e-6
                report("Outer band guides: proximal {0:.2f} mm; distal {1:.2f} mm".format(
                    proximal_width, distal_width))
            if "build_plate_oriented_distal_cut_line" in debug:
                check_indicator_clearance(debug)
        finally:
            bk.add_finger_phase_overlays(
                debug, debug.get("core_finger_model"), raw_data["flexion_degrees"], report)
            bk.bake_phase_geometry(
                debug, row_y=row_index * 150.0, preview_filter=PREVIEW_FILTER,
                report=report, layer_prefix="InfinityFlex2_{0}_".format(object_id),
                job_label="{} - InfinityFlex2".format(object_id))
            sc.doc.Views.Redraw()

        received = {
            "algorithm": generator.GEO_ALGORITHM_NAME,
            "object_id": debug["object_id"],
            "raw_data": debug["raw_data"],
        }
        report("inputs received by the generator:")
        for line in json.dumps(received, indent=2, sort_keys=True).splitlines():
            report(line)
        if result is not None and result.solid is not None:
            report("solid: IsValid={0}, IsSolid={1}".format(
                result.solid.IsValid, result.solid.IsSolid))
        if ENABLE_MESH_EXPORT and result is not None:
            root_filename = "DEV_{0}_{1}".format(generator.GEO_ALGORITHM_NAME, object_id)
            exported = SplintMeshes2.export_mesh_with_metadata(
                result.mesh, str(_OUTPUTS), root_filename, "3mf",
                custom_metadata=result.metadata, emit_pipeline_signal=False,
            )
            report("mesh saved: {0} ({1} bytes)".format(
                exported["file_path"], exported["file_size_bytes"]))
        elif result is None:
            report("Mesh export skipped: generation stopped early.")
        else:
            report("Mesh export disabled (ENABLE_MESH_EXPORT = False).")
        if export_worn:
            if result is None:
                raise RuntimeError("A finished mesh is required for a worn reference.")
            export_worn_reference(result.mesh, debug, path, object_id)

    report("done. report written to {0}".format(_REPORT))


try:
    main()
except Exception:
    report("HARNESS EXCEPTION:")
    report(traceback.format_exc())
    raise
finally:
    _report_buffer.flush()