"""Dependency/bootstrap helpers for Easy EXE Builder.

The project can work from an offline wheelhouse prepared with prepare_offline_wheels.bat.
When no matching local wheels are available, installation falls back to the configured
Python package index (normally PyPI).
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Callable, Sequence

PYINSTALLER_REQUIREMENT = "PyInstaller>=6.22.3,<7"
PROJECT_REQUIREMENTS = "requirements.txt"
WHEEL_PLATFORM = {"x86": "win32", "x64": "win_amd64", "arm64": "win_arm64"}


def parse_python_version(value: str) -> tuple[int, int, int] | None:
    match = re.search(r"(?<!\d)(\d+)\.(\d+)(?:\.(\d+))?", value)
    return (int(match.group(1)), int(match.group(2)), int(match.group(3) or 0)) if match else None


def python_version_supported(value: str) -> bool:
    """The GUI needs 3.10+; PyInstaller cannot use CPython 3.10.0."""
    version = parse_python_version(value)
    if version is None:
        return False
    return version >= (3, 10, 1) and version < (3, 16, 0)


def python_tag(version: str) -> str:
    parsed = parse_python_version(version)
    if parsed is None:
        raise ValueError(f"Не удалось распознать версию Python: {version}")
    return f"py{parsed[0]}{parsed[1]}"


def wheelhouse_path(project_root: Path, architecture: str, version: str) -> Path:
    try:
        platform_tag = WHEEL_PLATFORM[architecture]
    except KeyError as exc:
        raise ValueError(f"Неизвестная архитектура wheelhouse: {architecture}") from exc
    return Path(project_root) / "wheelhouse" / platform_tag / python_tag(version)


def has_wheels(folder: Path) -> bool:
    return folder.is_dir() and any(folder.glob("*.whl"))


def pip_install_plan(
    python_exe: str,
    package: str,
    architecture: str,
    version: str,
    project_root: Path,
) -> list[list[str]]:
    """Return offline-first pip commands, falling back to PyPI if needed."""
    base = [python_exe, "-m", "pip", "install", "--disable-pip-version-check", "--upgrade"]
    local = wheelhouse_path(project_root, architecture, version)
    commands: list[list[str]] = []
    if has_wheels(local):
        commands.append(base + ["--no-index", "--find-links", str(local), package])
    commands.append(base + [package])
    return commands


def project_requirements_plan(
    python_exe: str,
    architecture: str,
    version: str,
    project_root: Path,
) -> list[list[str]]:
    base = [python_exe, "-m", "pip", "install", "--disable-pip-version-check", "--upgrade"]
    local = wheelhouse_path(project_root, architecture, version)
    requirements = str(Path(project_root) / PROJECT_REQUIREMENTS)
    commands: list[list[str]] = []
    if has_wheels(local):
        commands.append(base + ["--no-index", "--find-links", str(local), "-r", requirements])
    commands.append(base + ["-r", requirements])
    return commands


def run_install_plan(
    commands: Sequence[Sequence[str]],
    *,
    cwd: Path,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> subprocess.CompletedProcess[str]:
    """Run installation attempts in order and return the first successful result."""
    last: subprocess.CompletedProcess[str] | None = None
    for command in commands:
        last = runner(
            list(command),
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if last.returncode == 0:
            return last
    assert last is not None
    return last



def runtime_dependency_root(
    source_file: str | Path,
    *,
    frozen: bool = False,
    extraction_dir: str | Path | None = None,
    executable: str | Path | None = None,
) -> Path:
    """Find the folder that contains a wheelhouse for source or frozen execution."""
    source_root = Path(source_file).resolve().parent
    if not frozen:
        return source_root

    candidates: list[Path] = []
    if extraction_dir:
        candidates.append(Path(extraction_dir).resolve())
    if executable:
        candidates.append(Path(executable).resolve().parent)
    for candidate in candidates:
        if (candidate / "wheelhouse").is_dir():
            return candidate
    return candidates[-1] if candidates else source_root

def current_python_architecture() -> str:
    bits = 8 * __import__("struct").calcsize("P")
    if bits == 32:
        return "x86"
    machine = __import__("platform").machine().lower()
    if machine in {"arm64", "aarch64"}:
        return "arm64"
    return "x64"


def current_python_version() -> str:
    return f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"

