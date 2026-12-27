# InfinityExtend regression comparison

Use a scratch Rhino document in millimeters. The dev launcher clears existing baked objects in the active document before each run.

1. Run `./run.sh JWA3 RDAQ` from this directory. Both IDs are in [test-fixtures](../../../test-fixtures). Phase 16 smooths and validates each member separately, then writes `outputs/DEV_InfinityExtend2_<ID>.3mf` and a metadata sidecar. Running without IDs uses the active `INPUT_FILES` entries in [harness.py](harness.py).
2. Run the unchanged legacy InfinityExtend graph on the same fixtures:

	```sh
	../_devkit/run_harness.sh "$PWD/capture_legacy.py" JWA3
	../_devkit/run_harness.sh "$PWD/capture_legacy.py" RDAQ
	```

	Each run reads a local fixture, exports to a private Rhino run directory, and copies the finished mesh to `outputs/legacy/InfinityExtend_<ID>.3mf`. It does not fetch a production job or run the slicer. A millimeter `.stl` is also accepted by the viewer; keep only one format per fixture. Do not reorient or rescale the export.
3. Run `../_devkit/run_harness.sh "$PWD/compare.py" JWA3 RDAQ` from this directory. Expect two columns in that order, each with a mesh in both the Grasshopper and Python rows. The viewer translates preview copies only and labels missing exports rather than silently skipping them.

To fetch more fixtures into `test-fixtures` without overwriting existing files, run `node scripts/fetch-finger-fixtures.cjs InfinityExtend <ID> [...]` from the processor root with the production API key configured. From this directory, run `./run.sh <ID> [...]` to preview those fixtures without changing the default batch. Pass the same IDs after the comparison script path to choose the column order. The comparison viewer does not execute Grasshopper or judge geometric parity; it is for visual inspection of the exported results.

For illustration, run `./run.sh ILL2 --worn-reference` from this directory.
This mode runs the Python generator without the legacy comparison and writes
`outputs/DEV_InfinityExtend2_ILL2.worn.json`: the finished mesh and placement
centerline in the same millimeter frame. For a series, run `./run.sh ILS4 --worn-reference`;
the harness writes one reference per angle and an ordered `.series.json` manifest.