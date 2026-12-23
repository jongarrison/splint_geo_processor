"""Replay a saved legacy graph on one local fixture with private job files."""

import json
from pathlib import Path
import shutil
import sys

import clr
import scriptcontext as sc


GENERATORS = Path(__file__).resolve().parents[2]


def capture(directory, algorithm, fixture_id):
    context = sc.sticky.get("SF_RHINO_RUN_CONTEXT")
    if not context:
        raise RuntimeError("Run capture_legacy.py through the managed Rhino harness.")

    stem = f"{algorithm}_{fixture_id}"
    fixture = GENERATORS.parent / "test-fixtures" / (stem + ".fixture.json")
    payload = fixture.read_bytes()
    if json.loads(payload).get("metadata", {}).get("objectId") != fixture_id:
        raise ValueError("Fixture object ID does not match " + fixture_id)

    clr.AddReference("Grasshopper")
    from GH_IO.Serialization import GH_Archive
    from Grasshopper.Kernel import GH_Document, GH_RuntimeMessageLevel

    source = str(GENERATORS / f"{algorithm}.gh")
    inbox_path = Path(context["inbox_dir"]) / (stem + ".json")
    inbox_path.write_bytes(payload)
    outbox = Path(context["outbox_dir"])
    solutions_enabled = GH_Document.EnableSolutions
    stdout, stderr = sys.stdout, sys.stderr
    document = GH_Document()
    try:
        GH_Document.EnableSolutions = False
        archive = GH_Archive()
        if not archive.ReadFromFile(source) or not archive.ExtractObject(document, "Definition"):
            raise RuntimeError(f"Cannot load the original {algorithm} definition.")
        document.FilePath = source
        context["legacy_fixture_path"] = str(inbox_path)
        GH_Document.EnableSolutions = True
        document.Enabled = True
        try:
            document.NewSolution(False)
        finally:
            sys.stdout, sys.stderr = stdout, stderr

        candidates = [outbox / (stem + extension) for extension in (".stl", ".3mf")]
        meshes = [path for path in candidates if path.is_file() and path.stat().st_size >= 200]
        if len(meshes) != 1:
            messages = ["{}: {}".format(component.Name, message)
                        for component in document.Objects if hasattr(component, "RuntimeMessages")
                        for message in component.RuntimeMessages(GH_RuntimeMessageLevel.Error)]
            raise RuntimeError("Expected one finished mesh for {}. Grasshopper errors: {}"
                               .format(fixture_id, "\n".join(messages)))

        destination = directory / "outputs" / "legacy"
        destination.mkdir(parents=True, exist_ok=True)
        alternate = next(path for path in candidates if path != meshes[0])
        if (destination / alternate.name).exists():
            raise RuntimeError("Remove the archived alternate format before capturing " + fixture_id)
        target = destination / meshes[0].name
        shutil.copyfile(meshes[0], target)
        print("Captured {} ({} bytes)".format(target, target.stat().st_size), flush=True)
    finally:
        context.pop("legacy_fixture_path", None)
        GH_Document.EnableSolutions = solutions_enabled
        document.Dispose()


def capture_from_args(directory, algorithm):
    if len(sys.argv) != 2 or not sys.argv[1].isascii() or not sys.argv[1].isalnum():
        raise SystemExit("Provide one ASCII alphanumeric fixture ID.")
    capture(directory, algorithm, sys.argv[1].upper())