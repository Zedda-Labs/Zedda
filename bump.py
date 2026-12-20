"""Update version references consistently across repository metadata files."""

from __future__ import annotations

import argparse
from pathlib import Path
import re


_VERSION_FILES = [
    "python/zedda/__init__.py",
    "python/zedda/cli.py",
    "CMakeLists.txt",
    "conda-recipe/meta.yaml",
    "CITATION.cff",
]


def _detect_current_version(init_path: Path) -> str:
    match = re.search(
        r'^__version__\s*=\s*"([^"]+)"', init_path.read_text("utf-8"), re.M
    )
    if not match:
        raise RuntimeError(f"Could not detect __version__ in {init_path}")
    return match.group(1)


def main() -> int:
    parser = argparse.ArgumentParser(description="Bump Zedda version across files.")
    parser.add_argument("new_version", help="New semantic version string, e.g. 0.5.0")
    parser.add_argument(
        "--old",
        dest="old_version",
        default=None,
        help="Existing version string (defaults to __version__ in python/zedda/__init__.py)",
    )
    args = parser.parse_args()

    repo_root = Path(__file__).resolve().parent
    old_version = args.old_version or _detect_current_version(
        repo_root / "python" / "zedda" / "__init__.py"
    )
    if old_version == args.new_version:
        print(f"Version is already {args.new_version}")
        return 0

    for rel in _VERSION_FILES:
        path = repo_root / rel
        if not path.exists():
            continue
        content = path.read_text(encoding="utf-8")
        updated = content.replace(old_version, args.new_version)
        if updated != content:
            path.write_text(updated, encoding="utf-8")
            print(f"Updated {rel}: {old_version} -> {args.new_version}")
        else:
            print(f"Unchanged {rel} (no '{old_version}' match)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
