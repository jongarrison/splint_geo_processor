"""bake_utils.py - shared, splint-agnostic dev-harness plumbing (generators/dev/_devkit/).

Every per-splint harness (generators/dev/<Splint>/harness.py) imports this module to bake
preview geometry into the live Rhino doc, lay previews out in a row/slot grid, and write the
on-disk report file that run_harness.sh polls for. Nothing here knows about any specific splint
algorithm - splint-specific logic (input list, calling the algorithm, which debug keys to bake)
stays in the per-splint harness.py.
"""

import re
import time as _time
from pathlib import Path
import Rhino
import scriptcontext as sc
import rhinoscriptsyntax as rs
import Rhino.Geometry as rg


class ReportBuffer:
    """Streams report lines to `path` in real time, with elapsed-time prefixes.

    run_harness.sh tails `path` for live output and watches for a `.done` marker
    (written by flush()) as the completion signal."""

    def __init__(self, path):
        self.path = path
        self._done_path = path.with_suffix(".done")
        self._t0 = _time.time()
        # Create/truncate the report file immediately (signals "started" to run_harness.sh).
        self.path.write_text("", encoding="utf-8")

    def write(self, msg=""):
        elapsed = _time.time() - self._t0
        line = "[{:.1f}s] {}".format(elapsed, msg)
        print(line)
        import sys
        sys.stdout.flush()
        with open(str(self.path), "a", encoding="utf-8") as f:
            f.write(line + "\n")

    def flush(self):
        # Write done marker so run_harness.sh knows the run is complete.
        self._done_path.write_text("done\n", encoding="utf-8")


def ensure_layer(name, color):
    if not rs.IsLayer(name):
        rs.AddLayer(name, color)
    return name


def _local_baked_objects():
    """Enumerate live local objects, including hidden and locked construction geometry."""
    settings = Rhino.DocObjects.ObjectEnumeratorSettings()
    settings.NormalObjects = True
    settings.HiddenObjects = True
    settings.LockedObjects = True
    settings.ReferenceObjects = False
    settings.IncludeLights = True
    return list(sc.doc.Objects.GetObjectList(settings))


def clear_doc():
    """Remove baked objects and dev construction layers, retaining unrelated document layers."""
    objects = _local_baked_objects()
    for obj in objects:
        if not sc.doc.Objects.Delete(obj, True, True):
            raise RuntimeError("Could not remove baked object {0}.".format(obj.Id))
    prefixes = ("DEV_",) + tuple(
        directory.name + "_" for directory in Path(__file__).resolve().parent.parent.iterdir()
        if (directory / "harness.py").is_file())
    construction_layers = [layer for layer in sc.doc.Layers
                           if not layer.IsDeleted and not layer.IsReference
                           and any(part.startswith(prefixes) or part in ("labels", "unfinished_construction")
                                   or re.fullmatch(r"P\d+(?:\.\d+)?_.+", part)
                                   for part in layer.FullPath.split("::"))]
    construction_indices = {layer.Index for layer in construction_layers}
    if sc.doc.Layers.CurrentLayerIndex in construction_indices:
        neutral_layer = next((layer for layer in sc.doc.Layers
                              if not layer.IsDeleted and not layer.IsReference
                              and layer.Index not in construction_indices
                              and layer.IsVisible and not layer.IsLocked), None)
        if neutral_layer is None:
            rs.CurrentLayer(rs.AddLayer())
        elif not sc.doc.Layers.SetCurrentLayerIndex(neutral_layer.Index, True):
            raise RuntimeError("Could not switch away from the previous construction layer.")
    for layer in sorted(construction_layers, key=lambda item: item.FullPath.count("::"), reverse=True):
        if not sc.doc.Layers.Purge(layer.Index, True):
            raise RuntimeError("Could not remove construction layer {0}.".format(layer.FullPath))
    sc.doc.Views.Redraw()
    Rhino.RhinoApp.ClearCommandHistoryWindow()
    print("Cleared {0} baked object(s) and {1} construction layer(s) before starting the development harness.".format(
        len(objects), len(construction_layers)))
    return len(objects)


def bake_algorithm_heading(algorithm_name, object_id=None):
    """Show a large algorithm heading above the current previews, replacing its startup copy."""
    bounds = rg.BoundingBox.Empty
    for obj in _local_baked_objects():
        if obj.Id != object_id:
            bounds.Union(obj.Geometry.GetBoundingBox(True))
    point = (rg.Point3d(bounds.Center.X, bounds.Center.Y, bounds.Max.Z + 50.0)
             if bounds.IsValid else rg.Point3d(0.0, 0.0, 80.0))
    if object_id is not None:
        previous = sc.doc.Objects.FindId(object_id)
        if previous is not None and not sc.doc.Objects.Delete(previous, True, True):
            raise RuntimeError("Could not replace the algorithm heading.")
    layer = ensure_layer("DEV_algorithm_heading", (255, 255, 255))
    dot = rg.TextDot(algorithm_name, point)
    dot.FontHeight = 32
    heading_id = sc.doc.Objects.AddTextDot(dot)
    if str(heading_id) == "00000000-0000-0000-0000-000000000000":
        raise RuntimeError("Could not bake the algorithm heading.")
    rs.ObjectLayer(heading_id, layer)
    rs.ObjectName(heading_id, "DEV_algorithm_heading")
    sc.doc.Views.Redraw()
    return heading_id


def _bake_one(geom, layer, offset=None, name=None, color=None):
    """Add a single RhinoCommon geometry object to the doc on the given layer. If offset is
    provided, the geometry is DUPLICATED first and the copy is translated - the caller's
    original is never mutated. Sets the object's Name and per-object color when given.
    Returns guid or None."""
    if offset is not None:
        if isinstance(geom, rg.Brep):
            geom = geom.DuplicateBrep()
        elif isinstance(geom, rg.Mesh):
            geom = geom.DuplicateMesh()
        elif isinstance(geom, rg.Curve):
            geom = geom.DuplicateCurve()
        elif isinstance(geom, rg.TextEntity):
            geom = geom.Duplicate()
        elif isinstance(geom, rg.Point3d):
            geom = rg.Point3d(geom)
        if hasattr(geom, "Translate"):
            geom.Translate(offset)
        elif isinstance(geom, rg.Point3d):
            geom = rg.Point3d(geom.X + offset.X, geom.Y + offset.Y, geom.Z + offset.Z)
    guid = None
    if isinstance(geom, rg.Brep):
        guid = sc.doc.Objects.AddBrep(geom)
    elif isinstance(geom, rg.Mesh):
        guid = sc.doc.Objects.AddMesh(geom)
    elif isinstance(geom, rg.Curve):
        guid = sc.doc.Objects.AddCurve(geom)
    elif isinstance(geom, rg.TextEntity):
        guid = sc.doc.Objects.AddText(geom)
    elif isinstance(geom, rg.Point3d):
        guid = sc.doc.Objects.AddPoint(geom)
    # AddBrep/AddCurve can return Guid.Empty (all zeros, not None) on failure; treat it as None.
    if guid and str(guid) != "00000000-0000-0000-0000-000000000000":
        rs.ObjectLayer(guid, layer)
        if name:
            rs.ObjectName(guid, name)
        if color:
            rs.ObjectColor(guid, color)
    return guid


def bake(geom, layer, color, offset=None, name=None):
    """Bake one geometry or a (possibly nested) list of geometries onto a layer. Returns count.
    Pass offset (Vector3d, e.g. from PreviewLayout.next_offset()) to shift the preview copy
    along +X without touching the working geometry."""
    count = 0
    if geom is None:
        return 0
    if isinstance(geom, (list, tuple, dict)):
        items = geom.values() if isinstance(geom, dict) else geom
        for item in items:
            count += bake(item, layer, color, offset=offset, name=name)
        return count
    if not isinstance(geom, (rg.Brep, rg.Mesh, rg.Curve, rg.Point3d, rg.TextEntity)):
        return 0
    ensure_layer(layer, color)
    if _bake_one(geom, layer, offset=offset, name=name, color=color) is not None:
        count += 1
    return count


GEOMETRY_LABEL_Z_OFFSET_MM = 20.0
GEOMETRY_LABEL_Z_STEP_MM = 5.0
GEOMETRY_LABEL_X_CLEARANCE_MM = 20.0
PHASE_COLUMN_WIDTH_MM = 180.0
PHASE_LABEL_Z_OFFSET_MM = 35.0


def _preview_bounds(geom):
    if isinstance(geom, rg.Point3d):
        return rg.BoundingBox(geom, geom)
    if isinstance(geom, (list, tuple, dict)):
        bounds = rg.BoundingBox.Empty
        for item in geom.values() if isinstance(geom, dict) else geom:
            item_bounds = _preview_bounds(item)
            if item_bounds.IsValid:
                bounds.Union(item_bounds)
        return bounds
    if isinstance(geom, (rg.Brep, rg.Mesh, rg.Curve, rg.TextDot, rg.TextEntity)):
        return geom.GetBoundingBox(True)
    return rg.BoundingBox.Empty


def bake_preview(label, geom, layer, color, offset=None, report=None,
                 label_layer="labels", label_points=None):
    """Bake `geom` to `layer` at `offset`, then drop a text-dot label above it.
    Use the point or the top center of the geometry's bounds as the label anchor.
    Named dictionary entries retain their key paths. Returns baked object count."""
    if geom is None:
        if report:
            report("preview '{0}': geometry missing (None); skipping bake".format(label))
        return 0
    if isinstance(geom, rg.TextDot):
        return int(bool(annotate(geom.Point, geom.Text, label_layer, offset=offset)))
    if isinstance(geom, rg.TextEntity):
        return bake(geom, layer, color, offset=offset, name=label)
    if isinstance(geom, dict):
        return sum(bake_preview(
            "{0}.{1}".format(label, key), value, layer, color, offset=offset,
            report=report, label_layer=label_layer, label_points=label_points)
            for key, value in geom.items())
    count = bake(geom, layer, color, offset=offset, name=label)
    if count == 0:
        return 0
    if isinstance(geom, rg.Point3d):
        anchor = geom
    else:
        bounds = _preview_bounds(geom)
        if not bounds.IsValid:
            return count
        anchor = rg.Point3d(bounds.Center.X, bounds.Center.Y, bounds.Max.Z)
    label_point = anchor + rg.Vector3d(0.0, 0.0, GEOMETRY_LABEL_Z_OFFSET_MM)
    if label_points is not None:
        while any(abs(label_point.X - other.X) < GEOMETRY_LABEL_X_CLEARANCE_MM
                  and abs(label_point.Z - other.Z) < GEOMETRY_LABEL_Z_STEP_MM - 1e-9
                  for other in label_points):
            label_point.Z += GEOMETRY_LABEL_Z_STEP_MM
        label_points.append(label_point)
    annotate(label_point, label, label_layer, offset=offset)
    return count


def bake_phase_geometry(debug, row_y=0.0, preview_filter=None, report=None, layer_prefix="",
                        job_label=None):
    """Bake construction keys by phase; filters accept phase numbers, 'N+', or key names."""
    import colorsys

    report_fn = report or (lambda message: None)
    phases = list(debug.get("_phases", []))
    registered = {key for phase in phases for key in phase["keys"]}
    pending = [key for key in debug if not key.startswith("_") and key not in registered]
    if pending:
        phases.append({"number": None, "title": "unfinished construction", "keys": pending})

    filter_phases = set()
    filter_keys = set()
    filter_min = None
    for entry in preview_filter or ():
        if isinstance(entry, (int, float)):
            filter_phases.add(entry)
        elif isinstance(entry, str) and entry.endswith("+"):
            threshold = float(entry[:-1])
            filter_min = threshold if filter_min is None else min(filter_min, threshold)
        elif isinstance(entry, str):
            filter_keys.add(entry)

    render_index = 0
    color_index = 0
    total_keys = 0
    label_layer = layer_prefix + "labels"
    for column, phase in enumerate(phases):
        number = phase["number"]
        phase_match = (not preview_filter or number in filter_phases
                       or (filter_min is not None and number is not None and number >= filter_min))
        keys = [key for key in phase["keys"] if phase_match or key in filter_keys]
        if not keys:
            continue
        bounds = _preview_bounds([debug.get(key) for key in keys])
        column_x = column * PHASE_COLUMN_WIDTH_MM
        offset_x = column_x - bounds.Center.X if bounds.IsValid else column_x
        offset = rg.Vector3d(offset_x, row_y, 0.0)
        phase_name = ("P{0}_{1}".format(number, phase["title"].replace(" ", "_"))
                      if number is not None else "unfinished_construction")
        layer_name = layer_prefix + phase_name
        keys_baked = 0
        title_point = rg.Point3d(column_x - offset_x, 0.0, PHASE_LABEL_Z_OFFSET_MM)
        label_points = [title_point]
        for key in keys:
            hue = (color_index * 0.618033988749895) % 1.0
            red, green, blue = colorsys.hsv_to_rgb(hue, 0.6, 0.9)
            color = (int(red * 255), int(green * 255), int(blue * 255))
            count = bake_preview(
                key, debug.get(key), layer_name, color, offset=offset,
                label_layer=label_layer, label_points=label_points)
            if count:
                keys_baked += 1
                color_index += 1
        if keys_baked:
            if render_index == 0 and job_label:
                if bounds.IsValid:
                    label_top = max(point.Z for point in label_points)
                    anchor = rg.Point3d(bounds.Center.X, bounds.Center.Y,
                                        max(bounds.Max.Z, label_top) + 35.0)
                    annotate(anchor, job_label, label_layer, offset=offset)
            title = ("Phase {0}: {1}".format(number, phase["title"])
                     if number is not None else "Unfinished construction")
            annotate(title_point, title, label_layer, offset=offset)
            if bounds.IsValid:
                report_fn("  {0}: X bounds [{1:.1f}, {2:.1f}] mm".format(
                    title, bounds.Min.X + offset_x, bounds.Max.X + offset_x))
            report_fn("  {0}: baked {1} key(s) on layer {2}".format(title, keys_baked, layer_name))
            render_index += 1
            total_keys += keys_baked
    if not total_keys:
        report_fn("  (no construction geometry to preview)")
    return total_keys


def add_finger_phase_overlays(debug, model, expected_angle, report):
    """Add visual references to the Extend 2 and Flex 2 developer previews."""
    import math
    from Rhino.DocObjects import TextHorizontalAlignment, TextVerticalAlignment
    from Rhino.Geometry.Intersect import Intersection

    phases = {phase["number"]: phase for phase in debug.get("_phases", [])}

    def add(phase_number, key, geometry):
        debug[key] = geometry
        phase = phases[phase_number]
        phase["keys"] = [*phase["keys"], key]

    if 4 not in phases:
        return
    shell = debug["outer_shell_brep"]
    first = debug["first_segment_line"]
    second = debug["second_segment_line"]
    straight = first.PointAtEnd - first.PointAtStart
    bent = second.PointAtEnd - second.PointAtStart
    angle = rg.Vector3d.VectorAngle(straight, bent)
    degrees = math.degrees(angle)
    report("PIP bend: observed {:.2f} deg; input {:.2f} deg".format(degrees, expected_angle))
    straight.Unitize()
    bent.Unitize()
    shell_bottom = shell.GetBoundingBox(True).Min.Z
    axes = (first.DuplicateCurve(), second.DuplicateCurve())
    diagram_top = max(axis.GetBoundingBox(True).Max.Z for axis in axes)
    shift = rg.Vector3d(0.0, 0.0, shell_bottom - diagram_top - 45.0)
    for axis in axes:
        axis.Translate(shift)
    joint = axes[1].PointAtStart
    reference = rg.LineCurve(joint, joint + straight * second.GetLength())
    add(4, "pip_bend_axes", axes)
    text_anchor = joint + straight * 17.0 + rg.Vector3d.ZAxis * 4.0
    if 1e-8 < angle < math.pi - 1e-8:
        bisector = straight + bent
        bisector.Unitize()
        diagram_mid = joint + bisector * 12.0
        arc = rg.Arc(joint + straight * 12.0, diagram_mid, joint + bent * 12.0)
        add(4, "pip_bend_arc", rg.ArcCurve(arc))
        text_anchor = joint + bisector * 17.0
    add(4, "pip_straight_reference", reference)
    text_plane = rg.Plane(text_anchor, rg.Vector3d.XAxis, rg.Vector3d.ZAxis)
    style = sc.doc.DimStyles.Current.Duplicate()
    style.TextHeight = 3.0
    style.TextHorizontalAlignment = TextHorizontalAlignment.Center
    style.TextVerticalAlignment = TextVerticalAlignment.Middle
    angle_text = rg.TextEntity.Create("{:.1f}\u00b0".format(degrees), text_plane, style, False, 0, 0)
    angle_text.TextHeight = 3.0
    add(4, "pip_observed_angle", angle_text)

    if 7 in phases:
        add(7, "side_cutter_outer_shell", shell)
    if 9 not in phases:
        return
    for phalanx in ("proximal", "middle"):
        frame = model.get_perp_frame(phalanx, 0.5)
        if frame is None or not frame.Transform(debug["first_orientation_shift_transform"]):
            raise RuntimeError("Could not align the {} midpoint frame".format(phalanx))
        success, sections, _ = Intersection.BrepPlane(shell, frame, model.tolerance)
        if not success or not sections:
            report("No outer shell section at the {} midpoint; skipping preview ring".format(phalanx))
            continue
        radius = max(frame.Origin.DistanceTo(section.PointAt(parameter))
                     for section in sections for parameter in section.DivideByCount(128, True))
        add(9, phalanx + "_50_percent_ring", rg.Circle(frame, radius + 1.0).ToNurbsCurve())


def annotate(point, text, layer, offset=None):
    """Drop a text-dot annotation to draw the eye to a specific point in the viewport. Preview-
    only: use this for callouts on baked previews, not on working geometry."""
    ensure_layer(layer, (255, 255, 100))
    p = point
    if offset is not None:
        p = rg.Point3d(point.X + offset.X, point.Y + offset.Y, point.Z + offset.Z)
    guid = rs.AddTextDot(text, (p.X, p.Y, p.Z))
    if guid:
        rs.ObjectLayer(guid, layer)
    return guid


def label_rails(rails, layer, prefix, color=(255, 255, 100), offset=None):
    """Drop a text-dot at each rail's midpoint labeled "<prefix> N" so it is obvious in the
    viewport which construction curve is which rail. Skips None entries but preserves
    indexing. Pass `offset` (Vector3d) when the rails have been baked to a preview slot - the
    label follows the geometry into that slot."""
    ensure_layer(layer, color)
    for ri, rail in enumerate(rails):
        if rail is None:
            continue
        mid = rail.PointAtNormalizedLength(0.5)
        if offset is not None:
            mid = rg.Point3d(mid.X + offset.X, mid.Y + offset.Y, mid.Z + offset.Z)
        guid = rs.AddTextDot("{0} {1}".format(prefix, ri), (mid.X, mid.Y, mid.Z))
        if guid:
            rs.ObjectLayer(guid, layer)


class PreviewLayout:
    """Lays previews out in a grid: each input file gets a ROW along +Y (rows separated by
    row_spacing_mm); inside a row, previews step out along +X in numbered slots (separated by
    preview_spacing_mm). Slot 0 sits at the row's X=0 - reserved for a harness's primary
    preview. `report` is an optional callable(msg) used to log row starts and slot offsets."""

    def __init__(self, preview_spacing_mm=90.0, row_spacing_mm=150.0, report=None):
        self.preview_spacing_mm = preview_spacing_mm
        self.row_spacing_mm = row_spacing_mm
        self._report = report
        self._slot = 0
        self._row_y = 0.0

    def reset(self):
        self._slot = 0
        self._row_y = 0.0

    def start_row(self, input_name, row_index):
        """Begin a new input row: reset the slot counter and set the row's +Y offset. Drops a
        text-dot to the left of the row identifying which input file it belongs to."""
        self._slot = 0
        self._row_y = row_index * self.row_spacing_mm
        y = self._row_y
        lbl = "input {0}: {1}".format(row_index, input_name)
        ensure_layer("DEV_row_labels", (255, 220, 0))
        dot = rs.AddTextDot(lbl, (-50.0, y, 0.0))
        if dot:
            rs.ObjectLayer(dot, "DEV_row_labels")
        if self._report:
            self._report("")
            self._report("=== row {0} at +Y {1:.0f}mm: {2} ===".format(row_index, y, input_name))

    def next_offset(self, label=None):
        """Return a Vector3d offset for the next preview slot in the CURRENT input row. Slots
        step +X inside the row; the row's own +Y offset is baked in. First call after
        start_row() returns slot 0 (X=0, the row's primary slot)."""
        slot = self._slot
        self._slot += 1
        offset = rg.Vector3d(slot * self.preview_spacing_mm, self._row_y, 0.0)
        if label and self._report:
            self._report("  preview slot {0} at (+X {1:.0f}, +Y {2:.0f}) mm: {3}".format(
                slot, offset.X, offset.Y, label))
        return offset
