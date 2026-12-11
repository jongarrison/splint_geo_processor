"""Run versioned InfinityExtend2 jobs without changing legacy InfinityExtend routing."""

from pathlib import Path
import sys
import traceback


def main():
    source = str(Path(__file__).resolve().parent / "src")
    sys.path.insert(0, source)
    try:
        from splintcommon import load_job_data, log

        sys.modules.pop("InfinityExtend2", None)
        from InfinityExtend2 import InfinityExtend2Generator
        from prod_runner import run_production_job

        inputs, object_id, filename, outbox, _ = load_job_data(True, "InfinityExtend2")
        run_production_job(InfinityExtend2Generator(), inputs, object_id, filename, outbox)
        log("[PIPELINE_RESULT:SUCCESS] InfinityExtend2 runner completed")
    except Exception:
        message = "[PIPELINE_RESULT:FAILURE] InfinityExtend2 runner: " + traceback.format_exc()
        from splintcommon import log
        log(message)
        raise
    finally:
        sys.path.remove(source)


if __name__ == "__main__":
    main()