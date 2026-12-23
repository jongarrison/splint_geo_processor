"""Capture the original InfinityExtend mesh for a local fixture."""

from pathlib import Path
from legacy_mesh_capture import capture_from_args


if __name__ == "__main__":
    capture_from_args(Path(__file__).resolve().parent, "InfinityExtend")