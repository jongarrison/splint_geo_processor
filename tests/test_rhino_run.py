"""Exercise the Rhino-side execution contract without launching Rhino."""

import io
import json
import runpy
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
from unittest.mock import patch


class DevHarnessTests(unittest.TestCase):
    def test_reset_precedes_harness_and_restores_document_on_success_or_failure(self):
        root = Path(__file__).resolve().parents[1]
        entry = root / "generators/dev/_devkit/run_harness.py"
        harness = root / "generators/dev/InfinityExtend2/harness.py"
        for fail_reset, fail_harness in ((False, False), (False, True), (True, False)):
            with self.subTest(fail_reset=fail_reset, fail_harness=fail_harness):
                previous_document = object()
                active_document = object()
                context = types.SimpleNamespace(doc=previous_document)
                events = []
                heading_id = object()

                def clear_document():
                    self.assertIs(context.doc, active_document)
                    events.append("reset")
                    if fail_reset:
                        raise RuntimeError("reset failed")

                def draw_heading(algorithm_name, object_id=None):
                    self.assertEqual(algorithm_name, "InfinityExtend2")
                    self.assertIs(context.doc, active_document)
                    if object_id is None:
                        self.assertEqual(events, ["reset"])
                        events.append("startup heading")
                    else:
                        self.assertIs(object_id, heading_id)
                        events.append("final heading")
                    return heading_id

                def execute_harness(script, run_name):
                    self.assertEqual(events, ["reset", "startup heading"])
                    self.assertEqual(script, str(harness))
                    self.assertEqual(run_name, "__main__")
                    self.assertEqual(sys.argv, [str(harness), "extra-argument"])
                    self.assertEqual(sys.path[0], str(harness.parent))
                    self.assertIs(context.doc, active_document)
                    events.append("harness")
                    if fail_harness:
                        raise RuntimeError("harness failed")

                modules = {
                    "Rhino": types.SimpleNamespace(RhinoDoc=types.SimpleNamespace(ActiveDoc=active_document)),
                    "scriptcontext": context,
                    "bake_utils": types.SimpleNamespace(clear_doc=clear_document, bake_algorithm_heading=draw_heading),
                }
                with patch.dict(sys.modules, modules), patch("importlib.reload", side_effect=lambda module: module):
                    namespace = runpy.run_path(str(entry))
                    with patch.object(sys, "argv", [str(entry), str(harness), "extra-argument"]):
                        with patch.object(sys, "path", sys.path[:]), patch("runpy.run_path", side_effect=execute_harness):
                            if fail_reset or fail_harness:
                                with self.assertRaises(RuntimeError):
                                    namespace["main"]()
                            else:
                                namespace["main"]()
                self.assertEqual(events, ["reset"] if fail_reset else [
                    "reset", "startup heading", "harness", "final heading"])
                self.assertIs(context.doc, previous_document)


class LegacyFixtureTests(unittest.TestCase):
    def test_replay_is_isolated_and_normal_loading_resumes(self):
        root = Path(__file__).resolve().parents[1]
        algorithm = "InfinityExtend"
        sticky = {"SF_RHINO_RUN_CONTEXT": {}}
        geometry = types.ModuleType("Rhino.Geometry")
        geometry.Brep = object
        rhino = types.ModuleType("Rhino")
        rhino.Geometry = geometry
        modules = {
            "Rhino": rhino,
            "Rhino.Geometry": geometry,
            "rhinoscriptsyntax": types.ModuleType("rhinoscriptsyntax"),
            "scriptcontext": types.SimpleNamespace(sticky=sticky),
        }
        with tempfile.TemporaryDirectory() as home, patch.dict(sys.modules, modules), \
                patch("pathlib.Path.expanduser", return_value=Path(home)), redirect_stdout(io.StringIO()):
            namespace = runpy.run_path(str(root / "generators/src/splintcommon.py"))
            load = namespace["load_job_data"]
            inbox = Path(namespace["splint_inbox_dir"])
            outbox = namespace["splint_outbox_dir"]
            production_job = json.dumps({
                "algorithm": algorithm, "params": '{"example": 1}', "metadata": {"objectId": "PROD"},
            })
            (inbox / f"{algorithm}_PROD.json").write_text(production_job, encoding="utf-8")
            production_result = (
                {"example": 1, "jobname": f"{algorithm}_PROD", "objectId": "PROD"},
                "PROD", f"{algorithm}_PROD", outbox, production_job,
            )
            self.assertEqual(load(True, algorithm), production_result)

            fixture = Path(home) / "replay.json"
            replay_job = json.dumps({
                "algorithm": algorithm, "params": '{"example": 2}', "metadata": {"objectId": "TEST"},
            })
            fixture.write_text(replay_job, encoding="utf-8")
            private_outbox = str(Path(home) / "private-outbox")
            context = {"legacy_fixture_path": str(fixture), "outbox_dir": private_outbox}
            with patch.dict(sticky, {"SF_RHINO_RUN_CONTEXT": context}):
                self.assertEqual(load(True, algorithm), (
                    {"example": 2, "jobname": "replay", "objectId": "TEST"},
                    "TEST", "replay", private_outbox, replay_job,
                ))
                with self.assertRaisesRegex(ValueError, "is not for InfinityFlex"):
                    load(True, "InfinityFlex")

            self.assertEqual(load(True, algorithm), production_result)


class RhinoRunTests(unittest.TestCase):
    def run_script(self, source, sticky=None, direct_append=False):
        root = Path(__file__).resolve().parents[1]
        scratch = root / ".tmp"
        scratch.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=scratch) as directory:
            runtime = Path(directory)
            script = runtime / "script.py"
            script.write_text(source, encoding="utf-8")
            context = {
                "run_id": "test-run", "script": str(script), "args": ["test-argument"],
                "log_path": str(runtime / "run.log"),
                "inbox_dir": str(runtime / "inbox"), "outbox_dir": str(runtime / "outbox"),
            }
            state = sticky if sticky is not None else {}
            original_state = state.copy()
            original_argv = sys.argv[:]
            original_path = sys.path[:]
            console = io.StringIO()
            with patch.dict(sys.modules, {"scriptcontext": types.SimpleNamespace(sticky=state)}):
                with redirect_stdout(console), redirect_stderr(console):
                    runpy.run_path(str(root / "generators/src/rhino_run.py"), init_globals={"RUN_CONTEXT": context})
            self.assertEqual(sys.argv, original_argv)
            self.assertEqual(sys.path, original_path)
            self.assertEqual(state, original_state)
            text = (runtime / "run.log").read_text(encoding="utf-8")
            if not direct_append:
                self.assertEqual(text, console.getvalue())
            return text

    def test_success_forwards_arguments_and_private_context(self):
        text = self.run_script(
            "import sys, scriptcontext as sc\n"
            "print(sys.argv[1])\n"
            "print(sc.sticky['SF_RHINO_RUN_CONTEXT']['run_id'])\n"
        )
        self.assertIn("test-argument\ntest-run\n", text)
        self.assertIn("[RHINO_RUN:test-run:SUCCESS]", text)

    def test_exception_preserves_traceback_and_reports_failure_only(self):
        text = self.run_script("raise ValueError('geometry failed')\n")
        self.assertIn("Traceback", text)
        self.assertIn("ValueError: geometry failed", text)
        self.assertIn("[RHINO_RUN:test-run:FAILURE]", text)
        self.assertNotIn(":SUCCESS]", text)

    def test_finally_error_is_not_mistaken_for_success(self):
        text = self.run_script("try:\n    print('geometry built')\nfinally:\n    raise RuntimeError('preview failed')\n")
        self.assertIn("RuntimeError: preview failed", text)
        self.assertNotIn(":SUCCESS]", text)

    def test_system_exit_is_not_silently_successful(self):
        text = self.run_script("raise SystemExit(2)\n")
        self.assertIn("[RHINO_RUN:test-run:FAILURE]", text)

    def test_existing_run_context_is_restored(self):
        self.run_script("print('nested context restored')\n", {"SF_RHINO_RUN_CONTEXT": {"run_id": "previous"}})

    def test_direct_log_appends_are_not_overwritten_by_captured_prints(self):
        text = self.run_script(
            "import scriptcontext as sc\n"
            "with open(sc.sticky['SF_RHINO_RUN_CONTEXT']['log_path'], 'a') as logfile:\n"
            "    logfile.write('DIRECT_APPEND\\n')\n"
            "print('following print')\n",
            direct_append=True,
        )
        self.assertIn("DIRECT_APPEND\nfollowing print\n", text)


if __name__ == "__main__":
    unittest.main()