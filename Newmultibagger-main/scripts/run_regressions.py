"""Run the offline backend suite in a disposable copy of the application.

Usage: python scripts/run_regressions.py [additional pytest arguments]
Use the application's development environment with requirements-dev.txt installed.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

PROJECT_ROOT = Path(__file__).resolve().parents[1]
EXCLUDED_DIRECTORIES = {
    "runtime",
    "logs",
    "backups",
    "graphify-out",
    "numba_cache",
    "node_modules",
    "dist",
    "venv",
    "__pycache__",
    "scratch",
}
DATABASE_SUFFIXES = {".db", ".sqlite", ".sqlite3", ".pkl", ".pickle", ".joblib"}


def copy_application(destination: Path) -> None:
    """Copy Git-visible working-tree sources and fixtures, including new tests."""
    output = subprocess.check_output(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z", "--", "."],
        cwd=PROJECT_ROOT,
    )
    for name in sorted(set(os.fsdecode(output).split("\0")) - {""}):
        relative = Path(name)
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError(f"Unexpected path in application file list: {name}")
        if any(
            (part.startswith(".") and part not in {".dockerignore", ".gitignore"})
            or part in EXCLUDED_DIRECTORIES
            for part in relative.parts
        ):
            continue
        if relative.suffix.lower() in DATABASE_SUFFIXES or relative.name.endswith(("-wal", "-shm")):
            continue
        source = PROJECT_ROOT / relative
        if (
            source.is_symlink()
            or not source.is_file()
            or not source.resolve().is_relative_to(PROJECT_ROOT)
        ):
            continue
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
    for name in ("runtime/models", "runtime/backups", "data", "web-ui", "numba_cache"):
        (destination / name).mkdir(parents=True, exist_ok=True)


def run(args: list[str]) -> int:
    with TemporaryDirectory(prefix="sovereign-regression-") as temporary:
        destination = Path(temporary).resolve()
        copy_application(destination)
        environment = os.environ.copy()
        environment.update(
            {
                "DATABASE_URL": f"sqlite:///{(destination / 'runtime' / 'stocks.db').as_posix()}",
                "TASK_JOBS_DB": str(destination / "runtime" / "worker_jobs.db"),
                "TASK_BUS_MODE": "asyncio",
                "SOVEREIGN_TESTING": "1",
                "DUCKDB_SKIP_SQLITE_EXT": "1",
                "INTEL_CACHE_DISABLED": "true",
                "NUMBA_CACHE_DIR": str(destination / "numba_cache"),
                "PYTHONPATH": str(destination),
                "PYTHONUTF8": "1",
                "PYTHONDONTWRITEBYTECODE": "1",
            }
        )
        return subprocess.run(
            [sys.executable, "-m", "pytest", "-m", "not live", *args],
            cwd=destination,
            env=environment,
            check=False,
        ).returncode


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
