"""Reset the active Rhino model before running any design's development harness."""

import runpy
import sys
from importlib import reload
from pathlib import Path

import Rhino
import scriptcontext as sc


def main():
    """Clear once before harness imports, preserving its arguments and document context."""
    harness_path = Path(sys.argv[1]).resolve(strict=True)
    previous_document = sc.doc
    try:
        document = Rhino.RhinoDoc.ActiveDoc
        if document is None:
            raise RuntimeError("A development harness requires an active Rhino document.")
        sc.doc = document
        import bake_utils
        reload(bake_utils)
        bake_utils.clear_doc()
        algorithm_name = harness_path.parent.name
        heading_id = bake_utils.bake_algorithm_heading(algorithm_name)
        sys.argv = [str(harness_path)] + sys.argv[2:]
        sys.path.insert(0, str(harness_path.parent))
        try:
            runpy.run_path(str(harness_path), run_name="__main__")
        finally:
            bake_utils.bake_algorithm_heading(algorithm_name, object_id=heading_id)
    finally:
        sc.doc = previous_document


if __name__ == "__main__":
    main()