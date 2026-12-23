"""Preview archived InfinityExtend and InfinityExtend2 meshes in fixture columns."""

import sys

import Rhino
import Rhino.Geometry as rg
import scriptcontext as sc

import bake_utils as bk

GAP_MM = 25.0


def read_meshes(stem):
    """Import a single artifact in millimeters without touching the preview document."""
    files = [path for extension in (".3mf", ".stl")
             if (path := stem.with_suffix(extension)).is_file()]
    if not files:
        return []
    if len(files) > 1:
        raise ValueError("Keep only one mesh artifact for {0}.".format(stem))
    document = Rhino.RhinoDoc.CreateHeadless(None)
    try:
        document.ModelUnitSystem = Rhino.UnitSystem.Millimeters
        if not document.Import(str(files[0])):
            raise RuntimeError("Cannot import {0}".format(files[0]))
        meshes = [obj.Geometry.DuplicateMesh() for obj in document.Objects
                  if isinstance(obj.Geometry, rg.Mesh)]
        if not meshes or any(not mesh.IsValid for mesh in meshes):
            raise RuntimeError("No valid mesh set in {0}".format(files[0]))
        return meshes
    finally:
        document.Dispose()


def preview_comparison(directory, algorithm, default_fixtures=()):
    fixture_ids = tuple(sys.argv[1:]) or default_fixtures
    rows = (
        (f"{algorithm} (Grasshopper)", f"legacy/{algorithm}_", (235, 175, 90)),
        (f"{algorithm}2 (Python)", f"DEV_{algorithm}2_", (90, 190, 220)),
    )
    if len(set(fixture_ids)) != len(fixture_ids) or not all(
            fixture.isascii() and fixture.isalnum() for fixture in fixture_ids):
        raise ValueError("Provide distinct alphanumeric fixture IDs.")
    if sc.doc.ModelUnitSystem != Rhino.UnitSystem.Millimeters:
        raise RuntimeError("Open a millimeter Rhino document for the comparison preview.")

    cells = {}
    for fixture in fixture_ids:
        for row, (_, prefix, _) in enumerate(rows):
            stem = directory / "outputs" / (prefix + fixture)
            meshes = read_meshes(stem)
            bounds = rg.BoundingBox.Empty
            for mesh in meshes:
                bounds.Union(mesh.GetBoundingBox(True))
            cells[fixture, row] = meshes, bounds
            print("{0} {1}: {2}".format(fixture, rows[row][0],
                  "{0} mesh object(s)".format(len(meshes)) if meshes else "missing: " + str(stem)))

    labels = f"DEV_{algorithm}Comparison_labels"
    row_y = 0.0
    for row, (title, _, color) in enumerate(rows):
        layer = f"DEV_{algorithm}Comparison_row_{row}"
        bk.annotate(rg.Point3d(-GAP_MM, row_y, 0.0), title, labels)
        column_x = 0.0
        row_depth = 0.0
        for fixture in fixture_ids:
            meshes, bounds = cells[fixture, row]
            widths = [other.Max.X - other.Min.X for other_row in range(len(rows))
                      if (other := cells[fixture, other_row][1]).IsValid]
            column_width = max(widths, default=GAP_MM)
            center_x = column_x + column_width / 2.0
            if meshes:
                offset = rg.Vector3d(center_x - bounds.Center.X, row_y - bounds.Min.Y, -bounds.Min.Z)
                for index, mesh in enumerate(meshes):
                    name = "{0} / {1} / {2}".format(title, fixture, index + 1)
                    if not bk.bake(mesh, layer, color, offset=offset, name=name):
                        raise RuntimeError("Cannot bake {0}".format(name))
                label = fixture
                row_depth = max(row_depth, bounds.Max.Y - bounds.Min.Y)
            else:
                label = fixture + " (missing export)"
            bk.annotate(rg.Point3d(center_x, row_y - GAP_MM / 3.0, 0.0), label, labels)
            column_x += column_width + GAP_MM
        row_y += row_depth + GAP_MM
    sc.doc.Views.Redraw()