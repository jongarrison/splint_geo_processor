"""Run a managed script with private logs and an explicit, correlated final status."""

import contextlib
import os
import runpy
import sys
import traceback

import scriptcontext as sc


class RunOutput:
    """Mirror Python output into the caller's run log without replacing the Rhino console."""

    def __init__(self, console, logfile):
        self.console = console
        self.logfile = logfile

    def write(self, text):
        self.console.write(text)
        self.logfile.write(text)
        self.logfile.flush()
        return len(text)

    def flush(self):
        self.console.flush()
        self.logfile.flush()


def run_script(context):
    """Restore interpreter state even when imports or script execution fail."""
    previous_context = sc.sticky.get("SF_RHINO_RUN_CONTEXT")
    previous_argv = sys.argv[:]
    previous_path = sys.path[:]
    run_id = context["run_id"]
    succeeded = False
    for directory in (context["inbox_dir"], context["outbox_dir"]):
        os.makedirs(directory, exist_ok=True)
    sc.sticky["SF_RHINO_RUN_CONTEXT"] = context
    try:
        with open(context["log_path"], "a", encoding="utf-8") as logfile:
            with contextlib.redirect_stdout(RunOutput(sys.stdout, logfile)):
                with contextlib.redirect_stderr(RunOutput(sys.stderr, logfile)):
                    print("[RHINO_RUN:{}:STARTED]".format(run_id), flush=True)
                    try:
                        sys.argv = [context["script"]] + context.get("args", [])
                        sys.path.insert(0, os.path.dirname(context["script"]))
                        runpy.run_path(context["script"], run_name="__main__")
                    except BaseException:
                        traceback.print_exc()
                    else:
                        succeeded = True
    finally:
        sys.argv = previous_argv
        sys.path[:] = previous_path
        if previous_context is None:
            sc.sticky.pop("SF_RHINO_RUN_CONTEXT", None)
        else:
            sc.sticky["SF_RHINO_RUN_CONTEXT"] = previous_context
    status = "SUCCESS" if succeeded else "FAILURE"
    marker = "[RHINO_RUN:{}:{}]".format(run_id, status)
    print(marker, flush=True)
    with open(context["log_path"], "a", encoding="utf-8") as logfile:
        logfile.write(marker + "\n")


if "RUN_CONTEXT" in globals():
    run_script(RUN_CONTEXT)