"""Preview archived InfinityExtend and InfinityExtend2 meshes."""

from pathlib import Path
from compare_meshes import preview_comparison


if __name__ == "__main__":
    preview_comparison(Path(__file__).resolve().parent, "InfinityExtend", ("JWA3", "RDAQ"))