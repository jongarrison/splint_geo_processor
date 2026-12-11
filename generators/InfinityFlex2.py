"""Run a versioned InfinityFlex2 job without changing legacy InfinityFlex routing."""

from pathlib import Path
import sys
import traceback


def main():
    source = str(Path(__file__).resolve().parent / "src")
    sys.path.insert(0, source)
    try:
        from splintcommon import load_job_data, log

        sys.modules.pop("InfinityFlex2", None)
        from InfinityFlex2 import InfinityFlex2Generator
        from prod_runner import run_production_job

        inputs, object_id, filename, outbox, _ = load_job_data(True, "InfinityFlex2")
        run_production_job(InfinityFlex2Generator(), inputs, object_id, filename, outbox)
        log("[PIPELINE_RESULT:SUCCESS] InfinityFlex2 runner completed")
    except Exception:
        message = "[PIPELINE_RESULT:FAILURE] InfinityFlex2 runner: " + traceback.format_exc()
        from splintcommon import log
        log(message)
        raise
    finally:
        sys.path.remove(source)


if __name__ == "__main__":
    main()