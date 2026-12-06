from __future__ import annotations

import json
import os
import hashlib
import platform
import queue
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import tkinter as tk
import zipfile
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Any

# Dependency/bootstrap helpers are embedded here so the application is a single .py file.
PYINSTALLER_REQUIREMENT = "PyInstaller>=6.22.3,<7"
PILLOW_REQUIREMENT = "Pillow>=10.0"
PROJECT_REQUIREMENTS = "requirements.txt"
WHEEL_PLATFORM = {"x86": "win32", "x64": "win_amd64", "arm64": "win_arm64"}


def parse_python_version(value: str) -> tuple[int, int, int] | None:
    match = re.search(r"(?<!\d)(\d+)\.(\d+)(?:\.(\d+))?", value)
    return (int(match.group(1)), int(match.group(2)), int(match.group(3) or 0)) if match else None


def python_version_supported(value: str) -> bool:
    version = parse_python_version(value)
    return version is not None and (3, 10, 1) <= version < (3, 16, 0)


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
    package: str | list[str],
    architecture: str,
    version: str,
    project_root: Path,
) -> list[list[str]]:
    """Return offline-first pip commands for one or more packages."""
    packages = [package] if isinstance(package, str) else list(package)
    if not packages:
        raise ValueError("Не указан список пакетов для установки.")
    base = [python_exe, "-m", "pip", "install", "--disable-pip-version-check", "--upgrade"]
    local = wheelhouse_path(project_root, architecture, version)
    commands: list[list[str]] = []
    if has_wheels(local):
        commands.append(base + ["--no-index", "--find-links", str(local), *packages])
    commands.append(base + packages)
    return commands


def runtime_dependency_root(
    source_file: str | Path,
    *, frozen: bool = False,
    extraction_dir: str | Path | None = None,
    executable: str | Path | None = None,
) -> Path:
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
    return "arm64" if machine in {"arm64", "aarch64"} else "x64"


def current_python_version() -> str:
    return f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"


APP_NAME = "Easy EXE Builder"
APP_VERSION = "2.0.7"

TARGETS: dict[str, str] = {
    "Windows x86 · 32-bit": "x86",
    "Windows x64 · 64-bit": "x64",
    "Windows ARM64": "arm64",
}
GO_ARCH = {"x86": "386", "x64": "amd64", "arm64": "arm64"}
DOTNET_RID = {"x86": "win-x86", "x64": "win-x64", "arm64": "win-arm64"}
RUST_TARGET = {
    "x86": "i686-pc-windows-msvc",
    "x64": "x86_64-pc-windows-msvc",
    "arm64": "aarch64-pc-windows-msvc",
}
CLANG_TARGET_GNU = {
    "x86": "i686-w64-windows-gnu",
    "x64": "x86_64-w64-windows-gnu",
    "arm64": "aarch64-w64-windows-gnu",
}
WINDRES_TRIPLETS = {
    "x86": "i686-w64-mingw32-windres",
    "x64": "x86_64-w64-mingw32-windres",
    "arm64": "aarch64-w64-mingw32-windres",
}
PE_MACHINE = {"x86": 0x014C, "x64": 0x8664, "arm64": 0xAA64}
CLANG_TARGET_MSVC = {
    "x86": "i686-pc-windows-msvc",
    "x64": "x86_64-pc-windows-msvc",
    "arm64": "aarch64-pc-windows-msvc",
}
PYTHON_EXTENSIONS = {".py", ".pyw"}
C_EXTENSIONS = {".c", ".cpp", ".cc", ".cxx", ".c++"}
GO_EXTENSIONS = {".go"}
RUST_EXTENSIONS = {".rs"}
CSHARP_EXTENSIONS = {".cs"}
VB_EXTENSIONS = {".vb"}
FSHARP_EXTENSIONS = {".fs"}
ASSEMBLER_EXTENSIONS = {".asm", ".s"}
MINGW_PREFIX = {
    "x86": "i686-w64-mingw32",
    "x64": "x86_64-w64-mingw32",
    "arm64": "aarch64-w64-mingw32",
}
WINDOWS_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def config_icon_valid(path: Path | None) -> bool:
    """Return False for missing, inaccessible, empty, or non-ICO icon paths."""
    if path is None or path.suffix.lower() != ".ico":
        return False
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def resolve_executable(value: str, *, search_path: str | None = None) -> str | None:
    """Resolve an executable path, optionally using a prepared toolchain PATH."""
    value = value.strip().strip('"')
    if not value:
        return None
    candidate = Path(value).expanduser()
    if candidate.is_file():
        return str(candidate.resolve())
    return shutil.which(value, path=search_path)


def same_executable(first: str | Path, second: str | Path) -> bool:
    """Compare interpreter paths in a platform-aware way."""
    try:
        a = os.path.normcase(os.path.realpath(str(first)))
        b = os.path.normcase(os.path.realpath(str(second)))
        return a == b
    except (OSError, TypeError, ValueError):
        return str(first).casefold() == str(second).casefold()


def default_python_executable() -> str:
    """Find a real Python interpreter when the Builder itself is frozen as an EXE."""
    if not getattr(sys, "frozen", False):
        return sys.executable
    launcher = shutil.which("py")
    if launcher:
        try:
            result = run_capture(
                [launcher, "-3", "-c", "import sys; print(sys.executable)"],
                timeout=15,
            )
            candidate = result.stdout.strip().splitlines()[-1] if result.returncode == 0 and result.stdout.strip() else ""
            if candidate and Path(candidate).is_file():
                return str(Path(candidate).resolve())
        except (OSError, subprocess.SubprocessError, IndexError):
            pass
    launcher = shutil.which("python")
    if launcher:
        try:
            result = run_capture(
                [launcher, "-c", "import sys; print(sys.executable)"],
                timeout=15,
            )
            candidate = result.stdout.strip().splitlines()[-1] if result.returncode == 0 and result.stdout.strip() else ""
            if candidate and Path(candidate).is_file():
                return str(Path(candidate).resolve())
        except (OSError, subprocess.SubprocessError, IndexError):
            pass
    return ""


def machine_arch(machine: str) -> str | None:
    text = machine.lower()
    if "aarch64" in text or "arm64" in text:
        return "arm64"
    if "x86_64" in text or "amd64" in text:
        return "x64"
    if re.search(r"(^|[^a-z0-9])(i[3-6]86|i386|x86)([^a-z0-9]|$)", text):
        return "x86"
    return None


def python_architecture(python_exe: str) -> tuple[str, str, str]:
    code = (
        "import struct,platform,sys;"
        "print(str(struct.calcsize('P')*8)+'|'+platform.machine()+'|'+"
        "str(sys.version_info.major)+'.'+str(sys.version_info.minor)+'.'+str(sys.version_info.micro))"
    )
    result = run_capture([python_exe, "-c", code], timeout=20)
    if result.returncode != 0:
        raise RuntimeError(clean_process_error(result) or "Не удалось запустить выбранный Python.")
    fields = result.stdout.strip().split("|")
    if len(fields) != 3:
        raise RuntimeError("Не удалось определить разрядность выбранного Python.")
    bits, machine, version = fields
    if bits == "32":
        arch = "x86"
    elif bits == "64":
        arch = machine_arch(machine) or "x64"
    else:
        raise RuntimeError(f"Неизвестная разрядность Python: {bits}")
    return arch, machine, version


def default_c_family_compiler(language: str) -> str:
    """Return the appropriate default frontend for a detected C-family language."""
    if language == "C":
        return "gcc"
    if language == "C++":
        return "g++"
    raise ValueError(f"Неизвестный язык семейства C: {language}")


def detect_language(path: Path) -> str | None:
    """Detect the source language while preserving the C/C++ case convention."""
    name = path.name.lower()
    raw_suffix = path.suffix
    # On common Windows toolchains, an uppercase .C extension denotes C++.
    # Do this before lower-casing the suffix, otherwise .C becomes .c.
    if raw_suffix == ".C":
        return "C++"
    suffix = raw_suffix.lower()
    if suffix in PYTHON_EXTENSIONS:
        return "Python"
    if suffix in C_EXTENSIONS:
        return "C" if suffix == ".c" else "C++"
    if suffix in GO_EXTENSIONS or name == "go.mod":
        return "Go"
    if suffix in RUST_EXTENSIONS or name == "cargo.toml":
        return "Rust"
    if suffix in CSHARP_EXTENSIONS or suffix == ".csproj":
        return "C#"
    if suffix in VB_EXTENSIONS or suffix == ".vbproj":
        return "Visual Basic"
    if suffix in FSHARP_EXTENSIONS or suffix == ".fsproj":
        return "F#"
    if suffix in ASSEMBLER_EXTENSIONS:
        return "Assembler"
    return None


def dotnet_target_framework(sdk_listing: str) -> str:
    """Choose a TFM supported by an installed .NET SDK (8+)."""
    versions = re.findall(r"(?m)^\s*(\d+)\.\d+\.\d+(?:[-+][^\s]+)?", sdk_listing)
    majors = [int(value) for value in versions if int(value) >= 8]
    if not majors:
        raise RuntimeError("Для сборки .NET нужен установленный .NET SDK версии 8.0 или новее.")
    return f"net{max(majors)}.0"


def generate_dotnet_project(source: Path, project_path: Path, output_name: str, tfm: str, no_console: bool) -> Path:
    """Create a minimal SDK-style project for a standalone C#, VB or F# source file."""
    language_by_suffix = {".cs": "C#", ".vb": "Visual Basic", ".fs": "F#"}
    language = language_by_suffix.get(source.suffix.lower())
    if not language:
        raise ValueError(f"Неизвестный .NET исходник: {source.suffix}")
    source_path = str(source.resolve()).replace("\\", "/")
    # Escape XML attribute characters; source is kept at its original path and linked into the temporary project.
    from xml.sax.saxutils import escape
    source_path = escape(source_path, {"\"": "&quot;", "'": "&apos;"})
    safe_output_name = escape(output_name)
    safe_source_name = escape(source.name, {"\"": "&quot;", "'": "&apos;"})
    project_path.parent.mkdir(parents=True, exist_ok=True)
    if language == "F#":
        source_item = f'<Compile Include="{source_path}" />'
    else:
        source_item = f'<Compile Include="{source_path}" Link="{safe_source_name}" />'
    content = f'''<Project Sdk="Microsoft.NET.Sdk">
  <PropertyGroup>
    <TargetFramework>{tfm}</TargetFramework>
    <OutputType>{"WinExe" if no_console else "Exe"}</OutputType>
    <AssemblyName>{safe_output_name}</AssemblyName>
    <EnableDefaultCompileItems>false</EnableDefaultCompileItems>
    <ImplicitUsings>enable</ImplicitUsings>
    <Nullable>enable</Nullable>
  </PropertyGroup>
  <ItemGroup>
    {source_item}
  </ItemGroup>
</Project>
'''
    project_path.write_text(content, encoding="utf-8")
    return project_path


def mingw_gcc_candidates(target: str, language: str = "C") -> tuple[str, ...]:
    """Return target-specific MinGW compiler names, preferring the exact triplet."""
    prefix = MINGW_PREFIX[target]
    frontend = "g++" if language == "C++" else "gcc"
    return (f"{prefix}-{frontend}", frontend)


def msys2_root_candidates() -> tuple[Path, ...]:
    roots: list[Path] = []
    override = os.environ.get("MSYS2_ROOT", "").strip()
    if override:
        roots.append(Path(override).expanduser())
    for key in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        base = os.environ.get(key)
        if base:
            base_path = Path(base)
            if key == "LOCALAPPDATA":
                roots.append(base_path / "Programs" / "MSYS2")
            else:
                roots.extend([base_path / "msys64", base_path / "MSYS2"])
    roots.extend([Path("C:/msys64"), Path("C:/tools/msys64")])
    unique: list[Path] = []
    seen: set[str] = set()
    for root in roots:
        marker = os.path.normcase(str(root))
        if marker not in seen:
            seen.add(marker)
            unique.append(root)
    return tuple(unique)


def find_msys2_root() -> Path | None:
    """Find MSYS2, including non-default installs that are already on PATH."""
    candidates = list(msys2_root_candidates())
    path_value = env_value(dict(os.environ), "PATH")
    for entry in path_value.split(os.pathsep):
        if not entry:
            continue
        directory = Path(entry.strip().strip('"')).expanduser()
        # Typical entries: C:/msys64/ucrt64/bin, C:/msys64/usr/bin,
        # or C:/msys64/mingw32/bin.
        lowered = [part.casefold() for part in directory.parts]
        if len(lowered) >= 2 and lowered[-1] == "bin":
            parent_name = lowered[-2]
            if parent_name in {"usr", "ucrt64", "mingw64", "mingw32", "clang64", "clangarm64"}:
                candidates.append(directory.parent.parent)
    seen: set[str] = set()
    for root in candidates:
        marker = os.path.normcase(os.path.abspath(str(root)))
        if marker in seen:
            continue
        seen.add(marker)
        if (root / "usr" / "bin" / "bash.exe").is_file():
            return root
    return None


def env_value(env: dict[str, str], name: str, default: str = "") -> str:
    """Get an environment variable case-insensitively (Windows dictionaries may vary in key casing)."""
    wanted = name.casefold()
    for key, value in env.items():
        if key.casefold() == wanted:
            return value
    return default


def merge_environment(base: dict[str, str], updates: dict[str, str]) -> dict[str, str]:
    """Merge environment values without duplicate PATH/Path keys on Windows."""
    result = dict(base)
    for key, value in updates.items():
        existing = next((item for item in result if item.casefold() == key.casefold()), None)
        if existing is not None:
            del result[existing]
        result[key.upper() if key.casefold() == "path" else key] = value
    return result


def host_architecture() -> str:
    """Return the architecture of the current Windows host machine."""
    machine = platform.machine().lower()
    if "arm64" in machine or "aarch64" in machine:
        return "arm64"
    if machine in {"x86", "i386", "i486", "i586", "i686"}:
        return "x86"
    return "x64"


def target_toolchain_directories(target: str) -> list[Path]:
    """Return runnable MSYS2 directories for the requested Windows target.

    CLANGARM64 tools are native ARM64 executables and cannot run as tools on
    an x64 Windows host. ARM64 cross builds on x64 use Visual Studio/MSVC.
    """
    root = find_msys2_root()
    if not root:
        return []
    if target == "arm64" and host_architecture() != "arm64":
        return []
    relative = {
        "x86": ["mingw32/bin"],
        "x64": ["ucrt64/bin", "mingw64/bin"],
        "arm64": ["clangarm64/bin"],
    }.get(target, [])
    return [root / item for item in relative if (root / item).is_dir()]


def target_toolchain_path(env: dict[str, str], target: str) -> dict[str, str]:
    """Return an environment with the matching MSYS2 target tools prepended."""
    result = dict(env)
    root = find_msys2_root()
    if not root:
        return result
    additions = [str(item) for item in target_toolchain_directories(target)]
    usr_bin = root / "usr" / "bin"
    if usr_bin.is_dir():
        additions.append(str(usr_bin))
    old_path = env_value(result, "PATH")
    result = merge_environment(result, {"PATH": os.pathsep.join([*additions, *([old_path] if old_path else [])])})
    return result


def parse_environment_output(output: str) -> dict[str, str]:
    """Parse the output of Windows cmd.exe `set`, preserving values containing '='."""
    values: dict[str, str] = {}
    for line in output.splitlines():
        if not line or line.startswith("=") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        if key:
            values[key] = value
    return values


def vcvarsall_argument(target: str) -> str:
    """Return Visual Studio vcvarsall target argument for a Windows architecture."""
    try:
        return {"x86": "x86", "x64": "amd64", "arm64": "amd64_arm64"}[target]
    except KeyError as exc:
        raise ValueError(f"Неизвестная архитектура MSVC: {target}") from exc


def find_vcvarsall() -> Path | None:
    """Locate vcvarsall.bat from Visual Studio Build Tools using vswhere."""
    bases = [
        os.environ.get("ProgramFiles(x86)", "C:/Program Files (x86)"),
        os.environ.get("ProgramFiles", "C:/Program Files"),
    ]
    vswhere_candidates = [Path(base) / "Microsoft Visual Studio" / "Installer" / "vswhere.exe" for base in bases if base]
    for vswhere in vswhere_candidates:
        if not vswhere.is_file():
            continue
        try:
            result = run_capture([
                str(vswhere), "-latest", "-products", "*", "-requires",
                "Microsoft.VisualStudio.Component.VC.Tools.x86.x64", "-find",
                r"VC\Auxiliary\Build\vcvarsall.bat",
            ], timeout=20)
            if result.returncode == 0:
                for line in result.stdout.splitlines():
                    candidate = Path(line.strip().strip('"'))
                    if candidate.is_file():
                        return candidate
        except (OSError, subprocess.SubprocessError):
            continue
    for base in bases:
        if not base:
            continue
        root = Path(base) / "Microsoft Visual Studio"
        if root.is_dir():
            for candidate in root.glob("*/*/VC/Auxiliary/Build/vcvarsall.bat"):
                if candidate.is_file():
                    return candidate
    return None


def capture_msvc_environment(target: str, base_env: dict[str, str] | None = None) -> dict[str, str]:
    """Prepare MSVC/Windows SDK environment without requiring a Developer Prompt."""
    env = dict(base_env or os.environ)
    current_arch = env_value(env, "VSCMD_ARG_TGT_ARCH").lower()
    current_path = env_value(env, "PATH")
    if current_arch == target and shutil.which("cl.exe", path=current_path):
        return env
    if os.name != "nt":
        raise RuntimeError("Среда MSVC доступна только в Windows. Установите Visual Studio Build Tools и запустите Builder на Windows.")
    vcvars = find_vcvarsall()
    if not vcvars:
        raise RuntimeError(
            "Не найдены Visual Studio C++ Build Tools / Windows SDK. Нажмите «Установить компилятор» "
            "и установите комплект C++ Build Tools, затем перезапустите Builder."
        )
    comspec = env_value(env, "COMSPEC") or shutil.which("cmd.exe") or "cmd.exe"
    argument = vcvarsall_argument(target)
    command_text = f'call "{vcvars}" {argument} >nul && set'
    result = run_capture([comspec, "/d", "/s", "/c", command_text], env=env, timeout=60)
    if result.returncode != 0:
        detail = clean_process_error(result) or result.stdout.strip()
        raise RuntimeError(
            f"Visual Studio не смогла настроить компилятор для {target} ({argument}). "
            f"Установите компонент этой архитектуры в Visual Studio Installer. {detail}"
        )
    env = merge_environment(env, parse_environment_output(result.stdout))
    actual = env_value(env, "VSCMD_ARG_TGT_ARCH").lower()
    if actual and actual != target:
        raise RuntimeError(f"Visual Studio настроила архитектуру {actual}, а выбрана {target}.")
    if not shutil.which("cl.exe", path=env_value(env, "PATH")):
        raise RuntimeError("Visual Studio настроила среду, но cl.exe не найден. Проверьте компонент MSVC C++ Build Tools.")
    return env

def winget_install_command(package_id: str, *, override: str | None = None) -> list[str]:
    """Build an unattended WinGet install command with package-specific CLI switches."""
    command = [
        "winget", "install", "--exact", "--id", package_id,
        "--source", "winget", "--accept-package-agreements", "--accept-source-agreements",
    ]
    if package_id == "MSYS2.MSYS2" and override is None:
        # Use the documented MSYS2 CLI explicitly. It performs an unattended
        # install and accepts the initial messages without a GUI confirmation.
        override = "in --confirm-command --accept-messages --root C:/msys64"
    if override:
        command.extend(["--override", override])
    else:
        command.append("--silent")
    return command


def binutils_package_names(target: str) -> list[str]:
    packages = {
        "x86": ["mingw-w64-i686-binutils"],
        "x64": ["mingw-w64-ucrt-x86_64-binutils"],
        "arm64": ["mingw-w64-clang-aarch64-binutils"],
    }
    try:
        return list(packages[target])
    except KeyError as exc:
        raise ValueError(f"Неизвестная архитектура binutils: {target}") from exc


def msys2_packages_for_toolchain(
    language: str, target: str, assembler: str = "NASM", *, needs_resources: bool = False
) -> list[str]:
    """Packages needed from MSYS2 for cross-compiler, linker and optional windres."""
    if target == "arm64" and host_architecture() != "arm64":
        if language in {"C", "C++"} or (language == "Assembler" and assembler == "ARMASM64"):
            return []
        if language == "Go" and needs_resources:
            raise ValueError(
                "Для Go ARM64 с иконками/вложениями нужен ARM64-совместимый windres. "
                "На x64 Windows обычная ARM64 cross-сборка Go работает без ресурсов; "
                "отключите встраиваемые ресурсы или собирайте на Windows ARM64."
            )
        if language == "Assembler" and assembler == "GNU GAS":
            raise ValueError("GNU GAS ARM64 через MSYS2 требует ARM64-хост. На x64 Windows выберите ARMASM64.")
    if language in {"C", "C++"}:
        return compiler_package_names(target)
    if language == "Assembler" and assembler not in {"MASM", "ARMASM64"}:
        return compiler_package_names(target)
    if language == "Go" and needs_resources:
        return binutils_package_names(target)
    return []


def visual_studio_override(target: str) -> str:
    """Return unattended Visual Studio bootstrapper switches for the target."""
    parts = [
        "--quiet", "--wait", "--norestart",
        "--add", "Microsoft.VisualStudio.Workload.VCTools",
        "--includeRecommended",
    ]
    if target == "arm64":
        parts.extend(["--add", "Microsoft.VisualStudio.Component.VC.Tools.ARM64"])
    return " ".join(parts)


def msys2_pacman_commands(packages: list[str]) -> list[str]:
    """Return update-twice-then-install commands for MSYS2's core package restart."""
    if not packages:
        return []
    if any(not re.fullmatch(r"[A-Za-z0-9@._+-]+", item) for item in packages):
        raise ValueError("Недопустимое имя пакета MSYS2.")
    return [
        "pacman -Suy --noconfirm",
        "pacman -Suy --noconfirm",
        "pacman -S --needed --noconfirm " + " ".join(packages),
    ]


def toolchain_install_plan(
    language: str, target: str, assembler: str = "NASM", *, needs_resources: bool = False
) -> tuple[list[tuple[str, list[str]]], str]:
    """Describe explicit, user-approved WinGet installs required for a language."""
    vs_override = visual_studio_override(target)
    steps: list[tuple[str, list[str]]] = []
    note = "Загрузки выполняются через WinGet в тихом режиме; Windows может запросить права администратора."
    if language == "Go":
        steps.append(("Go SDK", winget_install_command("GoLang.Go")))
        if needs_resources:
            packages = msys2_packages_for_toolchain(language, target, needs_resources=True)
            if packages:
                steps.append(("MSYS2 (ресурсный компилятор)", winget_install_command("MSYS2.MSYS2")))
            note += " Для иконки/UAC/вложений дополнительно потребуется GNU windres."
    elif language in {"C", "C++"}:
        if target == "arm64":
            steps.append(("Visual Studio Build Tools + ARM64 C++ toolset", winget_install_command("Microsoft.VisualStudio.BuildTools", override=vs_override)))
            note += " Для ARM64 на x64-хосте используется MSVC cross-compiler (amd64_arm64)."
        else:
            steps.append(("MSYS2 (MinGW-w64 compiler + linker)", winget_install_command("MSYS2.MSYS2")))
            note += " Будут установлены MinGW-w64 GCC/G++ и binutils только для выбранной архитектуры."
    elif language in {"C#", "Visual Basic", "F#"}:
        steps.append((".NET SDK 10", winget_install_command("Microsoft.DotNet.SDK.10")))
        note += " .NET SDK поддерживает публикацию x86, x64 и ARM64 с одного x64-хоста."
    elif language == "Rust":
        steps.append(("Rustup", winget_install_command("Rustlang.Rustup")))
        steps.append(("Visual Studio Build Tools + C++ workload", winget_install_command("Microsoft.VisualStudio.BuildTools", override=vs_override)))
        note += " Будут добавлены MSVC linker, Windows SDK и Rust target для выбранной архитектуры."
    elif language == "Assembler":
        if assembler == "ARMASM64":
            if target != "arm64":
                raise ValueError("ARMASM64 можно использовать только для Windows ARM64.")
            steps.append(("Visual Studio Build Tools + ARM64 assembler/linker", winget_install_command("Microsoft.VisualStudio.BuildTools", override=vs_override)))
            note += " ARMASM64 собирает Windows ARM64 через MSVC linker."
        elif assembler == "MASM":
            if target == "arm64":
                raise ValueError("Для ARM64 выберите ARMASM64; MASM поддерживает x86/x64.")
            steps.append(("Visual Studio Build Tools + C++ workload", winget_install_command("Microsoft.VisualStudio.BuildTools", override=vs_override)))
            note += " Build Tools предоставляет MASM, linker и Windows SDK."
        else:
            if target == "arm64" and host_architecture() != "arm64":
                raise ValueError("На x64 Windows для ARM64 ASM выберите ARMASM64. GNU GAS ARM64 через MSYS2 требует ARM64-хост.")
            if assembler == "NASM":
                if target == "arm64":
                    raise ValueError("NASM не поддерживает ARM64. Выберите ARMASM64 или GAS на ARM64-хосте.")
                steps.append(("NASM", winget_install_command("NASM.NASM")))
            steps.append(("MSYS2 (GCC/GAS linker + binutils)", winget_install_command("MSYS2.MSYS2")))
            note += " MSYS2 установит linker и binutils для выбранной архитектуры."
    else:
        raise ValueError(f"Автоматическая установка для языка «{language}» не настроена.")
    return steps, note

def compiler_package_names(target: str) -> list[str]:
    """MSYS2 package names supplying GCC/G++ and binutils for the target."""
    packages = {
        "x86": ["mingw-w64-i686-gcc", "mingw-w64-i686-binutils"],
        "x64": ["mingw-w64-ucrt-x86_64-gcc", "mingw-w64-ucrt-x86_64-binutils"],
        "arm64": ["mingw-w64-clang-aarch64-gcc", "mingw-w64-clang-aarch64-binutils"],
    }
    try:
        return list(packages[target])
    except KeyError as exc:
        raise ValueError(f"Неизвестная архитектура компилятора: {target}") from exc

def refresh_known_tool_paths(target: str | None = None) -> None:
    """Refresh PATH for common winget/MSYS2 installs during the current session."""
    additions: list[str] = []
    bases: list[str] = []
    for key, fallback in (
        ("ProgramFiles", "C:/Program Files"),
        ("ProgramW6432", "C:/Program Files"),
        ("ProgramFiles(x86)", "C:/Program Files (x86)"),
    ):
        value = os.environ.get(key, fallback)
        if value and value not in bases:
            bases.append(value)
    for base in bases:
        root = Path(base)
        additions.extend([
            str(root / "Go" / "bin"),
            str(root / "dotnet"),
            str(root / "NASM"),
        ])
    profile = Path(os.environ.get("USERPROFILE", str(Path.home())))
    additions.append(str(profile / ".cargo" / "bin"))
    local = os.environ.get("LOCALAPPDATA")
    if local:
        additions.extend([
            str(Path(local) / "Microsoft" / "WinGet" / "Links"),
            str(Path(local) / "Programs" / "NASM"),
        ])
    if target:
        root = find_msys2_root()
        if root:
            target_dirs = target_toolchain_directories(target)
            additions.extend(str(item) for item in target_dirs)
            # usr/bin contains MSYS2's helper executables; only add it when the
            # requested target has a runnable MSYS2 environment on this host.
            if target_dirs:
                additions.append(str(root / "usr" / "bin"))
    old_path = env_value(dict(os.environ), "PATH")
    existing = [part for part in old_path.split(os.pathsep) if part]
    valid = [item for item in additions if Path(item).is_dir()]
    merged: list[str] = []
    seen: set[str] = set()
    for item in valid + existing:
        marker = os.path.normcase(os.path.abspath(item))
        if marker not in seen:
            seen.add(marker)
            merged.append(item)
    os.environ["PATH"] = os.pathsep.join(merged)

def toolchain_missing_reason(
    language: str,
    target: str,
    assembler: str = "NASM",
    *,
    compiler_override: str = "",
    needs_resources: bool = False,
) -> str | None:
    """Return a clear reason when the selected non-Python toolchain is incomplete.

    This is a quick preflight used before the build button starts a long compile.
    It deliberately checks Windows target triples, not just executable names.
    """
    env = target_toolchain_path(os.environ.copy(), target)
    search_path = env_value(env, "PATH")

    def windows_gcc_ready(language_hint: str, requested: str = "") -> bool:
        requested_name = Path(requested.strip().strip('"')).name.lower() if requested else ""
        aliases = {"gcc", "gcc.exe", "g++", "g++.exe"}
        is_triplet_gcc = requested_name.endswith(("-gcc", "-gcc.exe", "-g++", "-g++.exe"))
        default_candidates = list(mingw_gcc_candidates(target, language_hint))
        if requested and (Path(requested.strip().strip('"')).is_file() or requested_name not in aliases or is_triplet_gcc):
            candidates = [requested, *[item for item in default_candidates if item != requested]]
        else:
            candidates = default_candidates
        for candidate in candidates:
            executable = resolve_executable(candidate, search_path=search_path)
            if not executable:
                continue
            try:
                probe = run_capture([executable, "-dumpmachine"], env=env, timeout=8)
            except (OSError, subprocess.SubprocessError):
                continue
            machine = probe.stdout.strip()
            if probe.returncode == 0 and machine_arch(machine) == target and any(
                marker in machine.lower() for marker in ("mingw", "windows", "win32")
            ):
                return True
        return False

    def msvc_ready() -> tuple[bool, dict[str, str] | None]:
        if os.name != "nt":
            return False, None
        try:
            result_env = capture_msvc_environment(target, env)
            return True, result_env
        except RuntimeError:
            return False, None

    if language in {"C", "C++"}:
        requested = compiler_override.strip()
        requested_name = Path(requested.strip('"')).name.lower() if requested else ""
        known_compiler_names = {"gcc", "gcc.exe", "g++", "g++.exe", "cl", "cl.exe", "clang-cl", "clang-cl.exe"}
        is_triplet_gcc = requested_name.endswith(("-gcc", "-gcc.exe", "-g++", "-g++.exe"))
        if requested and requested_name not in known_compiler_names and not is_triplet_gcc:
            executable = resolve_executable(requested, search_path=search_path)
            if not executable:
                return f"Указанный компилятор не найден: {requested}. Исправьте путь или очистите поле компилятора для автоматического поиска."
            if requested_name in {"clang", "clang.exe", "clang++", "clang++.exe"}:
                try:
                    probe = run_capture([executable, "-dumpmachine"], env=env, timeout=8)
                    machine = probe.stdout.strip()
                    if probe.returncode == 0 and machine_arch(machine) == target and any(x in machine.lower() for x in ("mingw", "windows", "win32")):
                        if needs_resources and not (resolve_executable(WINDRES_TRIPLETS[target], search_path=search_path) or resolve_executable("windres", search_path=search_path)):
                            return "Для иконки/вложений не найден windres. Нажмите «Скачать компилятор» — установится комплект ресурсов MSYS2."
                        return None
                except (OSError, subprocess.SubprocessError):
                    pass
                return f"Компилятор {requested} не настроен на Windows {target}. Выберите правильный cross-compiler или очистите поле для автоматического выбора."
            return "Для собственного пути компилятора не удалось определить Windows-цель. Используйте GCC/Clang с поддержкой Windows или MSVC."
        if windows_gcc_ready(language, requested):
            if needs_resources and not (resolve_executable(WINDRES_TRIPLETS[target], search_path=search_path) or resolve_executable("windres", search_path=search_path)):
                return "Компилятор найден, но для иконки/UAC/вложений не найден windres. Установите ресурсные инструменты кнопкой «Скачать компилятор»."
            return None
        msvc_ok, msvc_env = msvc_ready()
        if msvc_ok and msvc_env:
            if needs_resources and not resolve_executable("rc.exe", search_path=env_value(msvc_env, "PATH")):
                return "MSVC найден, но Windows Resource Compiler (rc.exe) отсутствует. Установите Windows SDK через кнопку установки компилятора."
            return None
        return f"Не найден Windows-компилятор {language} для {target}. Нажмите «Скачать компилятор» рядом с исходником: Builder установит MSYS2/MinGW-w64 автоматически."

    if language == "Go":
        go = resolve_executable("go", search_path=search_path)
        if not go:
            return "Go SDK не найден. Нажмите «Скачать Go SDK» рядом с исходником."
        try:
            result = run_capture([go, "version"], env=env, timeout=8)
        except (OSError, subprocess.SubprocessError) as exc:
            return f"Не удалось запустить Go SDK: {exc}"
        if result.returncode != 0:
            return clean_process_error(result) or "Go SDK найден, но не запускается."
        if needs_resources and not (resolve_executable(WINDRES_TRIPLETS[target], search_path=search_path) or resolve_executable("windres", search_path=search_path)):
            try:
                msys2_packages_for_toolchain("Go", target, needs_resources=True)
            except ValueError as exc:
                return str(exc)
            return "Go найден, но для иконки/UAC/вложений нужен windres. Нажмите «Установить компилятор» для установки MSYS2 binutils."
        return None

    if language == "Rust":
        rustc = resolve_executable("rustc", search_path=search_path)
        cargo = resolve_executable("cargo", search_path=search_path)
        if not rustc or not cargo:
            return "Rust toolchain не найден полностью. Нажмите «Скачать Rust и Windows linker»."
        try:
            target_result = run_capture([rustc, "--print", "target-list"], env=env, timeout=10)
        except (OSError, subprocess.SubprocessError) as exc:
            return f"Не удалось проверить Rust target: {exc}"
        try:
            rustup = resolve_executable("rustup", search_path=search_path)
            installed = run_capture([rustup or "rustup", "target", "list", "--installed"], env=env, timeout=10)
        except (OSError, subprocess.SubprocessError):
            installed = None
        rust_target = RUST_TARGET[target]
        if not target_result.stdout or rust_target not in target_result.stdout.splitlines():
            return f"Установленный rustc не знает target {rust_target}. Обновите Rustup."
        if installed is None or installed.returncode != 0 or rust_target not in installed.stdout.splitlines():
            return f"Для Rust не установлен target {rust_target}. Нажмите «Скачать Rust и Windows linker» — target установится автоматически."
        msvc_ok, _msvc_env = msvc_ready()
        if not msvc_ok or not _msvc_env:
            return "Для выбранного Rust Windows target нужен MSVC linker и Windows SDK. Нажмите «Скачать Rust и Windows linker»."
        if needs_resources and not resolve_executable("rc.exe", search_path=env_value(_msvc_env, "PATH")):
            return "Для вложений/иконки Rust нужен rc.exe из Windows SDK. Нажмите «Скачать Rust и Windows linker» для установки компонентов SDK."
        return None

    if language in {"C#", "Visual Basic", "F#"}:
        dotnet = resolve_executable("dotnet", search_path=search_path)
        if not dotnet:
            return ".NET SDK не найден. Нажмите «Скачать .NET SDK» рядом с исходником."
        try:
            listing = run_capture([dotnet, "--list-sdks"], env=env, timeout=10)
            if listing.returncode != 0:
                return clean_process_error(listing) or ".NET SDK не запускается."
            dotnet_target_framework(listing.stdout)
        except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
            return f"Для C#/.NET требуется .NET SDK 8.0 или новее: {exc}"
        return None

    if language == "Assembler":
        if assembler == "NASM":
            if target == "arm64":
                return "NASM не поддерживает ARM64. Выберите ARMASM64."
            if not resolve_executable("nasm", search_path=search_path):
                return "NASM не найден. Нажмите «Скачать NASM и linker»."
            if not windows_gcc_ready("C"):
                return f"Для NASM нужен Windows linker GCC для {target}. Нажмите «Скачать NASM и linker»."
        elif assembler == "GNU GAS":
            if target == "arm64" and host_architecture() != "arm64":
                return "GNU GAS ARM64 через MSYS2 требует ARM64-хост. На x64 Windows выберите ARMASM64."
            if not windows_gcc_ready("C"):
                return f"GNU GAS/Windows linker для {target} не найден. Нажмите «Скачать GNU GAS и linker»."
        elif assembler == "MASM":
            if target == "arm64":
                return "MASM используется для x86/x64. Для ARM64 выберите ARMASM64."
            msvc_ok, msvc_env = msvc_ready()
            if not msvc_ok or not msvc_env:
                return "MASM / Visual Studio Build Tools не найдены. Нажмите «Скачать MASM и linker»."
            tool = "ml.exe" if target == "x86" else "ml64.exe"
            if not resolve_executable(tool, search_path=env_value(msvc_env, "PATH")):
                return f"{tool} не найден в MSVC. Установите C++ Build Tools."
        elif assembler == "ARMASM64":
            if target != "arm64":
                return "ARMASM64 предназначен только для ARM64."
            msvc_ok, msvc_env = msvc_ready()
            if not msvc_ok or not msvc_env or not resolve_executable("armasm64.exe", search_path=env_value(msvc_env, "PATH")):
                return "ARMASM64 / Visual Studio ARM64 tools не найдены. Нажмите «Скачать ARMASM64 и linker»."
        else:
            return f"Неизвестный ассемблер: {assembler}"
        if needs_resources:
            if assembler in {"MASM", "ARMASM64"}:
                msvc_env = msvc_env if "msvc_env" in locals() else None
                resource_path = env_value(msvc_env or {}, "PATH")
                if not resolve_executable("rc.exe", search_path=resource_path):
                    return "Для ресурсов ASM не найден rc.exe из Windows SDK. Нажмите установку MSVC/SDK."
            elif not (resolve_executable(WINDRES_TRIPLETS[target], search_path=search_path) or resolve_executable("windres", search_path=search_path)):
                return "Для вложений/иконки ASM нужен windres. Нажмите «Скачать ассемблер и linker»."
        return None

    return f"Для языка «{language}» проверка компилятора не настроена."


def default_assembler_for_source(source: Path) -> str:
    return "GNU GAS" if source.suffix.lower() == ".s" else "NASM"


def suggested_output_name(source: Path) -> str:
    if source.name.lower() in {"go.mod", "cargo.toml"}:
        return source.parent.name or "Application"
    return source.stem


def sanitize_exe_name(value: str) -> str:
    """Return a safe Windows file name without its .exe suffix."""
    value = value.strip()
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", value)
    value = value.rstrip(" .")
    if value.lower().endswith(".exe"):
        value = value[:-4].rstrip(" .")
    if not value or value in {".", ".."}:
        raise ValueError("Введите допустимое имя EXE.")
    if value.split(".", 1)[0].upper() in WINDOWS_RESERVED_NAMES:
        value = f"_{value}"
    if len(value) > 100:
        value = value[:100].rstrip(" .")
    return value



def convert_image_to_ico(source: Path, destination: Path) -> Path:
    """Convert a raster image (or existing ICO) into a multi-resolution Windows icon."""
    try:
        from PIL import Image, ImageOps
    except ImportError as exc:
        raise RuntimeError(
            "Для встроенного конвертатора иконок нужен Pillow. "
            "В приложении нажмите «Установить компоненты» рядом с выбранным Python."
        ) from exc

    source = Path(source)
    destination = Path(destination)
    if not source.is_file():
        raise FileNotFoundError(f"Изображение не найдено: {source}")
    try:
        with Image.open(source) as image:
            image.seek(0)
            image = ImageOps.exif_transpose(image).convert("RGBA")
            if image.width < 1 or image.height < 1:
                raise ValueError("У изображения некорректный размер.")
            # Keep the whole image visible: fit it into a transparent square instead of cropping.
            side = max(image.width, image.height)
            if side < 256:
                scale = 256 / side
                image = image.resize(
                    (max(1, round(image.width * scale)), max(1, round(image.height * scale))),
                    Image.Resampling.LANCZOS,
                )
            elif side > 1024:
                scale = 1024 / side
                image = image.resize(
                    (max(1, round(image.width * scale)), max(1, round(image.height * scale))),
                    Image.Resampling.LANCZOS,
                )
            side = max(image.width, image.height)
            canvas = Image.new("RGBA", (side, side), (0, 0, 0, 0))
            canvas.alpha_composite(image, ((side - image.width) // 2, (side - image.height) // 2))
            destination.parent.mkdir(parents=True, exist_ok=True)
            canvas.save(
                destination,
                format="ICO",
                sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
            )
    except Exception as exc:
        raise RuntimeError(f"Не удалось преобразовать изображение в ICO: {exc}") from exc
    if not destination.is_file() or destination.stat().st_size == 0:
        raise RuntimeError("Конвертатор не создал ICO-файл.")
    return destination


def read_pe_machine(path: Path) -> int | None:
    """Read the PE machine field; return None for non-PE or malformed files."""
    try:
        with Path(path).open("rb") as file:
            if file.read(2) != b"MZ":
                return None
            file.seek(0x3C)
            offset_bytes = file.read(4)
            if len(offset_bytes) != 4:
                return None
            pe_offset = int.from_bytes(offset_bytes, "little")
            if pe_offset < 0x40 or pe_offset > 64 * 1024 * 1024:
                return None
            file.seek(pe_offset)
            if file.read(4) != b"PE\0\0":
                return None
            machine = file.read(2)
            return int.from_bytes(machine, "little") if len(machine) == 2 else None
    except OSError:
        return None


def validate_pe_architecture(path: Path, target: str) -> None:
    machine = read_pe_machine(path)
    if machine is None:
        raise RuntimeError("Результат не является корректным Windows PE-файлом. EXE не будет опубликован.")
    expected = PE_MACHINE.get(target)
    if expected is None:
        raise RuntimeError(f"Неизвестная архитектура: {target}")
    if machine != expected:
        actual = {value: key for key, value in PE_MACHINE.items()}.get(machine, f"0x{machine:04X}")
        raise RuntimeError(
            f"Архитектура результата не совпадает с выбранной: ожидалась {target}, получена {actual}. "
            "Проверьте компилятор и целевые настройки проекта."
        )


def windows_manifest(require_admin: bool) -> str:
    """Create a minimal Windows application manifest."""
    level = "requireAdministrator" if require_admin else "asInvoker"
    return f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<assembly xmlns="urn:schemas-microsoft-com:asm.v1" manifestVersion="1.0">
  <assemblyIdentity version="1.0.0.0" name="EasyExeBuilder.GeneratedApp" />
  <trustInfo xmlns="urn:schemas-microsoft-com:asm.v3">
    <security><requestedPrivileges>
      <requestedExecutionLevel level="{level}" uiAccess="false" />
    </requestedPrivileges></security>
  </trustInfo>
  <compatibility xmlns="urn:schemas-microsoft-com:compatibility.v1">
    <application><supportedOS Id="{{8e0f7a12-bfb3-4fe8-b9a5-48fd50a15a9a}}" /></application>
  </compatibility>
</assembly>
"""


def normalize_windows_version(value: str) -> str:
    """Validate and normalize a Windows numeric version to four components."""
    value = value.strip()
    if not re.fullmatch(r"\d+(?:\.\d+){0,3}", value):
        raise ValueError("Версия должна состоять из 1–4 чисел, например 1.2.0.0.")
    parts = [int(part) for part in value.split(".")]
    if any(part > 65535 for part in parts):
        raise ValueError("Каждая часть версии должна быть от 0 до 65535.")
    return ".".join(str(part) for part in (parts + [0] * (4 - len(parts))))


def clamp_jobs(value: Any, cpu_count: int | None = None) -> int:
    """Convert a user-entered worker count to a safe CPU-bounded integer."""
    try:
        requested = int(value)
    except (TypeError, ValueError, tk.TclError) as exc:
        raise ValueError("Число параллельных задач должно быть целым числом.") from exc
    if requested < 1:
        raise ValueError("Число параллельных задач должно быть не меньше 1.")
    maximum = max(1, cpu_count or os.cpu_count() or 1)
    return min(requested, maximum)


def _rc_quote(value: str) -> str:
    """Escape text for a quoted Windows resource-script string."""
    value = value.replace("\\", "\\\\").replace('"', '\\"')
    value = value.replace("\r", " ").replace("\n", " ")
    return f'"{value}"'


def windows_version_info_resource(config: dict[str, Any]) -> str:
    """Generate VERSIONINFO content for an .rc resource script."""
    file_version = normalize_windows_version(str(config.get("file_version", "1.0.0.0")))
    product_version = normalize_windows_version(str(config.get("product_version", file_version)))
    file_parts = ",".join(file_version.split("."))
    product_parts = ",".join(product_version.split("."))
    fields = {
        "CompanyName": config.get("company_name", ""),
        "FileDescription": config.get("file_description", ""),
        "FileVersion": file_version,
        "InternalName": config.get("product_name", "Application"),
        "OriginalFilename": config.get("original_filename", "Application.exe"),
        "ProductName": config.get("product_name", "Application"),
        "ProductVersion": product_version,
        "LegalCopyright": config.get("copyright", ""),
    }
    rows = "\n".join(f'            VALUE "{key}", {_rc_quote(str(value))}' for key, value in fields.items() if str(value))
    return (
        "1 VERSIONINFO\n"
        f" FILEVERSION {file_parts}\n"
        f" PRODUCTVERSION {product_parts}\n"
        " FILEFLAGSMASK 0x3fL\n"
        " FILEFLAGS 0x0L\n"
        " FILEOS 0x40004L\n"
        " FILETYPE 0x1L\n"
        " FILESUBTYPE 0x0L\n"
        "BEGIN\n"
        '    BLOCK "StringFileInfo"\n'
        "    BEGIN\n"
        '        BLOCK "040904B0"\n'
        "        BEGIN\n"
        f"{rows}\n"
        "        END\n"
        "    END\n"
        '    BLOCK "VarFileInfo"\n'
        "    BEGIN\n"
        "        VALUE \"Translation\", 0x409, 1200\n"
        "    END\n"
        "END\n"
    )



def pyinstaller_version_file(config: dict[str, Any]) -> str:
    """Generate the Python version-resource script accepted by PyInstaller."""
    file_version = tuple(int(part) for part in normalize_windows_version(str(config.get("file_version", "1.0.0.0"))).split("."))
    product_version = tuple(int(part) for part in normalize_windows_version(str(config.get("product_version", "1.0.0.0"))).split("."))
    fields = {
        "CompanyName": str(config.get("company_name", "")),
        "FileDescription": str(config.get("file_description", "Application")),
        "FileVersion": ".".join(map(str, file_version)),
        "InternalName": str(config.get("product_name", "Application")),
        "LegalCopyright": str(config.get("copyright", "")),
        "OriginalFilename": str(config.get("original_filename", "Application.exe")),
        "ProductName": str(config.get("product_name", "Application")),
        "ProductVersion": ".".join(map(str, product_version)),
    }
    rows = ",\n            ".join(
        f"StringStruct({key!r}, {value!r})" for key, value in fields.items()
    )
    return (
        "# UTF-8\n"
        "VSVersionInfo(\n"
        "  ffi=FixedFileInfo(\n"
        f"    filevers={file_version!r}, prodvers={product_version!r},\n"
        "    mask=0x3f, flags=0x0, OS=0x40004, fileType=0x1,\n"
        "    subtype=0x0, date=(0, 0)\n"
        "  ),\n"
        "  kids=[\n"
        "    StringFileInfo([\n"
        "      StringTable('040904B0', [\n"
        f"            {rows}\n"
        "      ])\n"
        "    ]),\n"
        "    VarFileInfo([VarStruct('Translation', [1033, 1200])])\n"
        "  ]\n"
        ")\n"
    )


def pyinstaller_version_supported(version_text: str) -> bool:
    """Accept current 6.x releases from the project minimum through the 6.x line."""
    match = re.search(r"(?<!\d)(\d+)\.(\d+)\.(\d+)", version_text)
    if not match:
        return False
    version = tuple(int(part) for part in match.groups())
    return (6, 22, 3) <= version < (7, 0, 0)


def build_pyinstaller_command(
    python_exe: str,
    source: Path,
    output: Path,
    staging_dir: Path,
    config: dict[str, Any],
    version_file: Path | None = None,
) -> list[str]:
    """Build a safe argument list for a one-file Windows PyInstaller build."""
    dist_dir = staging_dir / "pyinstaller_dist"
    work_dir = staging_dir / "pyinstaller_work"
    spec_dir = staging_dir / "pyinstaller_spec"
    command = [
        python_exe,
        "-m", "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onefile",
        "--name", output.stem,
        "--distpath", str(dist_dir),
        "--workpath", str(work_dir),
        "--specpath", str(spec_dir),
        "--optimize=1" if config.get("optimize", True) else "--optimize=0",
        "--windowed" if config.get("no_console") else "--console",
    ]
    icon = config.get("icon")
    if icon:
        command.extend(["--icon", str(icon)])
    if not config.get("use_upx", False):
        command.append("--noupx")
    if config.get("windows_manifest"):
        command.extend(["--manifest", str(config["windows_manifest"])])
    elif config.get("require_admin"):
        command.append("--uac-admin")
    for asset in config.get("asset_entries", []):
        command.extend(["--add-data", f"{Path(asset['path']).resolve()}:assets/{asset['name']}"])
    if version_file is not None:
        command.extend(["--version-file", str(version_file)])
    # PyInstaller has no Windows cross-compilation switch. The selected Python
    # interpreter determines the PE architecture and is validated separately.
    command.append(str(source))
    return command


def sha256_file(path: Path) -> str:
    """Calculate SHA-256 without loading the complete executable into memory."""
    digest = hashlib.sha256()
    with Path(path).open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def asset_sidecar_directory(exe_path: str | Path) -> Path:
    """Return the companion resource folder placed next to an executable."""
    exe_path = Path(exe_path)
    return exe_path.parent / f"{exe_path.stem}_assets"


def _remove_path(path: Path) -> None:
    """Remove a file, symlink, or directory without following directory symlinks."""
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.is_dir():
        shutil.rmtree(path)


def snapshot_asset_entries(asset_entries: list[dict[str, Any]], destination: Path) -> list[dict[str, Any]]:
    """Freeze attachment bytes before compilation so embedded and sidecar copies match."""
    destination = Path(destination)
    if not asset_entries:
        return []
    destination.mkdir(parents=True, exist_ok=False)
    snapshots: list[dict[str, Any]] = []
    try:
        for index, entry in enumerate(asset_entries):
            source = Path(entry["path"]).resolve()
            if not source.is_file():
                raise FileNotFoundError(f"Файл вложения не найден перед сборкой: {source}")
            expected_size = int(entry["size"])
            if source.stat().st_size != expected_size:
                raise OSError(f"Файл вложения изменился после добавления в список: {source.name}")
            safe_name = str(entry["name"])
            snapshot = destination / f"{index:04d}_{safe_name}"
            shutil.copy2(source, snapshot)
            actual_size = snapshot.stat().st_size
            if actual_size != expected_size:
                raise OSError(f"Файл вложения изменился во время копирования: {source.name}")
            frozen_entry = dict(entry)
            frozen_entry["path"] = snapshot
            frozen_entry["size"] = actual_size
            frozen_entry["sha256"] = sha256_file(snapshot)
            snapshots.append(frozen_entry)
        return snapshots
    except Exception:
        shutil.rmtree(destination, ignore_errors=True)
        raise


def prepare_asset_sidecar(asset_entries: list[dict[str, Any]], destination: Path) -> Path:
    """Copy companion assets and create a manifest with names, sizes and hashes."""
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=False)
    manifest: dict[str, Any] = {
        "format": "EasyExeBuilder-assets-v1",
        "description": "Files copied next to the executable. The same files are also embedded in the EXE.",
        "files": [],
    }
    try:
        seen_names: set[str] = set()
        for index, entry in enumerate(asset_entries):
            source = Path(entry["path"]).resolve()
            name = str(entry["name"])
            # Check both POSIX and Windows separators regardless of the host OS.
            from pathlib import PureWindowsPath
            if (
                Path(name).name != name
                or PureWindowsPath(name).name != name
                or name in {".", ".."}
                or not name.strip()
            ):
                raise ValueError(f"Недопустимое имя вложения: {name}")
            if name.casefold() in seen_names:
                raise ValueError(f"Повторяющееся имя вложения: {name}")
            seen_names.add(name.casefold())
            if not source.is_file():
                raise FileNotFoundError(f"Файл вложения больше не существует: {source}")
            target = destination / name
            shutil.copy2(source, target)
            if target.stat().st_size != int(entry["size"]):
                raise OSError(f"Размер скопированного ресурса не совпадает: {name}")
            copied_hash = sha256_file(target)
            expected_hash = entry.get("sha256")
            if expected_hash and copied_hash != expected_hash:
                raise OSError(f"Контрольная сумма вложения изменилась: {name}")
            manifest["files"].append({
                "name": name,
                "size": target.stat().st_size,
                "sha256": copied_hash,
                "resource_id": 101 + index,
                "dotnet_resource_name": f"EasyExeAssets.{name}",
                "python_bundle_path": f"assets/{name}",
            })
        (destination / "assets.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return destination
    except Exception:
        shutil.rmtree(destination, ignore_errors=True)
        raise


def publish_build_artifacts(staged_exe: Path, final_exe: Path, asset_entries: list[dict[str, Any]]) -> Path | None:
    """Publish the EXE and its adjacent assets directory with rollback on failure."""
    staged_exe, final_exe = Path(staged_exe), Path(final_exe)
    if not staged_exe.is_file() or staged_exe.stat().st_size <= 0:
        raise FileNotFoundError(f"Готовый EXE не найден или пуст: {staged_exe}")
    final_exe.parent.mkdir(parents=True, exist_ok=True)
    sidecar = asset_sidecar_directory(final_exe)
    token = f"{os.getpid()}_{threading.get_ident()}_{__import__('time').time_ns()}"
    temp_exe = final_exe.parent / f".{final_exe.name}.{token}.building"
    temp_assets = final_exe.parent / f".{sidecar.name}.{token}.building"
    backup_exe = final_exe.parent / f".{final_exe.name}.{token}.backup"
    backup_assets = final_exe.parent / f".{sidecar.name}.{token}.backup"
    had_exe = False
    had_assets = False
    installed_exe = False
    installed_assets = False
    try:
        shutil.copy2(staged_exe, temp_exe)
        if asset_entries:
            prepare_asset_sidecar(asset_entries, temp_assets)
        if final_exe.exists():
            if not final_exe.is_file():
                raise OSError(f"Путь результата существует, но не является файлом: {final_exe}")
            os.replace(final_exe, backup_exe)
            had_exe = True
        if sidecar.exists() or sidecar.is_symlink():
            # Move any previous sidecar (directory, file or symlink) aside only after
            # the user has confirmed replacement in the GUI.
            os.replace(sidecar, backup_assets)
            had_assets = True
        if asset_entries:
            os.replace(temp_assets, sidecar)
            installed_assets = True
        os.replace(temp_exe, final_exe)
        installed_exe = True
    except Exception:
        # Restore both previous outputs if any step of the publication failed.
        if installed_exe and final_exe.exists():
            final_exe.unlink(missing_ok=True)
        if had_exe and backup_exe.exists():
            os.replace(backup_exe, final_exe)
        if installed_assets and (sidecar.exists() or sidecar.is_symlink()):
            try:
                _remove_path(sidecar)
            except OSError:
                pass
        if had_assets and (backup_assets.exists() or backup_assets.is_symlink()):
            os.replace(backup_assets, sidecar)
        raise
    finally:
        temp_exe.unlink(missing_ok=True)
        if temp_assets.exists():
            shutil.rmtree(temp_assets, ignore_errors=True)
    # A successful commit has happened. Backup cleanup must not invalidate the new build.
    if backup_exe.exists():
        try:
            backup_exe.unlink(missing_ok=True)
        except OSError:
            pass
    if backup_assets.exists() or backup_assets.is_symlink():
        try:
            _remove_path(backup_assets)
        except OSError:
            pass
    return sidecar if asset_entries else None


def copy_exe_package(source_exe: Path, destination_exe: Path) -> Path:
    """Copy an executable together with its adjacent assets directory transactionally."""
    source_exe, destination_exe = Path(source_exe), Path(destination_exe)
    if not source_exe.is_file():
        raise FileNotFoundError(f"Исходный EXE не найден: {source_exe}")
    destination_exe.parent.mkdir(parents=True, exist_ok=True)
    source_assets = asset_sidecar_directory(source_exe)
    destination_assets = asset_sidecar_directory(destination_exe)
    token = f"{os.getpid()}_{threading.get_ident()}_{__import__('time').time_ns()}"
    temp_root = Path(tempfile.mkdtemp(prefix=f".copy_{destination_exe.stem}_{token}_", dir=str(destination_exe.parent)))
    staged_exe = temp_root / destination_exe.name
    staged_assets = temp_root / destination_assets.name
    backup_exe = temp_root / f"backup_{destination_exe.name}"
    backup_assets = temp_root / f"backup_{destination_assets.name}"
    had_exe = False
    had_assets = False
    installed_exe = False
    installed_assets = False
    try:
        shutil.copy2(source_exe, staged_exe)
        if source_assets.is_symlink():
            raise ValueError(f"Папка ресурсов не должна быть символической ссылкой: {source_assets}")
        if source_assets.exists() and not source_assets.is_dir():
            raise ValueError(f"Путь ресурсов существует, но не является папкой: {source_assets}")
        if source_assets.is_dir():
            _iter_regular_asset_files(source_assets)  # Reject symlinks before copytree follows them.
            shutil.copytree(source_assets, staged_assets)
        if destination_exe.exists() or destination_exe.is_symlink():
            if destination_exe.is_symlink() or not destination_exe.is_file():
                raise OSError(f"Путь назначения не является обычным файлом: {destination_exe}")
            os.replace(destination_exe, backup_exe)
            had_exe = True
        if destination_assets.exists() or destination_assets.is_symlink():
            os.replace(destination_assets, backup_assets)
            had_assets = True
        if source_assets.is_dir():
            os.replace(staged_assets, destination_assets)
            installed_assets = True
        os.replace(staged_exe, destination_exe)
        installed_exe = True
    except Exception:
        if installed_exe and destination_exe.exists():
            destination_exe.unlink(missing_ok=True)
        if had_exe and backup_exe.exists():
            os.replace(backup_exe, destination_exe)
        if installed_assets and (destination_assets.exists() or destination_assets.is_symlink()):
            try:
                _remove_path(destination_assets)
            except OSError:
                pass
        if had_assets and (backup_assets.exists() or backup_assets.is_symlink()):
            os.replace(backup_assets, destination_assets)
        raise
    finally:
        shutil.rmtree(temp_root, ignore_errors=True)
    return destination_assets if source_assets.is_dir() else destination_exe


def _temporary_sibling(path: Path, suffix: str) -> Path:
    """Create a unique temporary sibling name for atomic file replacement."""
    token = f"{os.getpid()}_{threading.get_ident()}_{__import__('time').time_ns()}"
    return path.with_name(f".{path.name}.{token}.{suffix}")


def create_exe_zip(exe_path: Path, zip_path: Path) -> Path:
    """Create a portable ZIP containing the EXE and its complete sidecar package."""
    exe_path, zip_path = Path(exe_path), Path(zip_path)
    if not exe_path.is_file():
        raise FileNotFoundError(f"EXE не найден: {exe_path}")
    temporary = _temporary_sibling(zip_path, "building")
    sidecar = asset_sidecar_directory(exe_path)
    try:
        with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
            archive.write(exe_path, arcname=exe_path.name)
            for file_path in _iter_regular_asset_files(sidecar):
                archive.write(
                    file_path,
                    arcname=(Path(sidecar.name) / file_path.relative_to(sidecar)).as_posix(),
                )
        os.replace(temporary, zip_path)
    finally:
        temporary.unlink(missing_ok=True)
    return zip_path


def write_sha256_file(exe_path: Path) -> Path:
    """Write SHA-256 hashes for the EXE and every regular sidecar file atomically."""
    exe_path = Path(exe_path)
    if not exe_path.is_file():
        raise FileNotFoundError(f"EXE не найден: {exe_path}")
    checksum_path = Path(str(exe_path) + ".sha256")
    temporary = _temporary_sibling(checksum_path, "building")
    sidecar = asset_sidecar_directory(exe_path)
    try:
        rows = [f"{sha256_file(exe_path)}  {exe_path.name}"]
        for file_path in _iter_regular_asset_files(sidecar):
            relative = (Path(sidecar.name) / file_path.relative_to(sidecar)).as_posix()
            rows.append(f"{sha256_file(file_path)}  {relative}")
        temporary.write_text("\n".join(rows) + "\n", encoding="utf-8")
        os.replace(temporary, checksum_path)
    finally:
        temporary.unlink(missing_ok=True)
    return checksum_path


def run_capture(
    command: list[str],
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    timeout: int = 30,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        cwd=str(cwd) if cwd else None,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
    )


def clean_process_error(result: subprocess.CompletedProcess[str]) -> str:
    return (result.stderr or result.stdout or "").strip()


def find_parent_file(source: Path, filename: str) -> Path | None:
    for folder in (source.parent, *source.parent.parents):
        candidate = folder / filename
        if candidate.is_file():
            return candidate
    return None


def make_asset_entries(paths: list[str | Path], *, total_limit: int = 1024 * 1024 * 1024) -> list[dict[str, Any]]:
    """Validate attachments and make deterministic, collision-free asset names."""
    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    total = 0
    for raw in paths:
        path = Path(raw).expanduser().resolve()
        if not path.is_file():
            raise FileNotFoundError(f"Файл вложения не найден: {path}")
        size = path.stat().st_size
        if size <= 0:
            raise ValueError(f"Файл вложения пуст: {path.name}")
        total += size
        if total > total_limit:
            raise ValueError("Суммарный размер вложений превышает 1 ГБ. Удалите часть файлов или уменьшите их размер.")
        base = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", path.name).strip(" .") or "asset.bin"
        if base.split(".", 1)[0].upper() in WINDOWS_RESERVED_NAMES:
            base = f"_{base}"
        candidate = base
        stem, suffix = Path(base).stem, Path(base).suffix
        number = 2
        while candidate.casefold() in seen:
            candidate = f"{stem}_{number}{suffix}"
            number += 1
        seen.add(candidate.casefold())
        entries.append({"path": path, "name": candidate, "size": size})
    return entries


def read_settings_object(settings_path: str | Path) -> dict[str, Any]:
    """Read settings defensively; malformed JSON or a non-object root means defaults."""
    try:
        value = json.loads(Path(settings_path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _iter_regular_asset_files(sidecar: Path) -> list[Path]:
    """List regular sidecar files and reject symlinks to avoid archiving outside data."""
    sidecar = Path(sidecar)
    if sidecar.is_symlink():
        raise ValueError(f"Папка ресурсов не должна быть символической ссылкой: {sidecar}")
    if not sidecar.exists():
        return []
    if not sidecar.is_dir():
        raise ValueError(f"Путь ресурсов существует, но не является папкой: {sidecar}")
    files: list[Path] = []
    for item in sorted(sidecar.rglob("*")):
        if item.is_symlink():
            raise ValueError(f"Символические ссылки запрещены в папке ресурсов: {item}")
        if item.is_file():
            files.append(item)
    return files


def create_dotnet_asset_targets(asset_entries: list[dict[str, Any]], destination: Path) -> Path | None:
    """Create MSBuild targets that compile attached files into .NET assembly resources."""
    if not asset_entries:
        return None
    from xml.sax.saxutils import escape
    rows: list[str] = []
    for entry in asset_entries:
        include = escape(str(Path(entry["path"]).resolve()), {'"': '&quot;'})
        logical_name = escape("EasyExeAssets." + entry["name"])
        rows.append(
            '    <EmbeddedResource Include="' + include + '">\n'
            '      <LogicalName>' + logical_name + '</LogicalName>\n'
            '    </EmbeddedResource>'
        )
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(
        "<Project>\n  <ItemGroup>\n" + "\n".join(rows) + "\n  </ItemGroup>\n</Project>\n",
        encoding="utf-8",
    )
    return destination


class EasyExeBuilder:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title(f"{APP_NAME} {APP_VERSION}")
        self.root.geometry("850x700")
        self.root.minsize(740, 580)
        self.root.configure(bg="#f3f5f9")

        self.events: queue.Queue[tuple[Any, ...]] = queue.Queue()
        self.is_building = False
        self.cancel_event = threading.Event()
        self.process_lock = threading.Lock()
        self.active_process: subprocess.Popen[str] | None = None
        self.last_output: Path | None = None

        self.source_var = tk.StringVar()
        self.language_var = tk.StringVar(value="Файл не выбран")
        self.target_var = tk.StringVar(value="Windows x64 · 64-bit")
        self.python_var = tk.StringVar(value=default_python_executable())
        self.compiler_var = tk.StringVar()
        self.assembler_var = tk.StringVar(value="NASM")
        self.compiler_label_var = tk.StringVar(value="Компилятор")
        self.output_dir_var = tk.StringVar()
        self.output_name_var = tk.StringVar()
        self.output_preview_var = tk.StringVar(value="Итоговое имя: —")
        self.extra_args_var = tk.StringVar()
        self.no_console_var = tk.BooleanVar(value=False)
        self.require_admin_var = tk.BooleanVar(value=False)
        self.use_icon_var = tk.BooleanVar(value=False)
        self.icon_var = tk.StringVar()
        self.optimize_var = tk.BooleanVar(value=True)
        self.validate_arch_var = tk.BooleanVar(value=True)
        self.clear_log_before_build_var = tk.BooleanVar(value=True)
        self.open_folder_after_build_var = tk.BooleanVar(value=False)
        self.append_arch_var = tk.BooleanVar(value=False)
        self.zip_output_var = tk.BooleanVar(value=False)
        self.checksum_var = tk.BooleanVar(value=False)
        self.save_log_var = tk.BooleanVar(value=False)
        self.keep_build_files_var = tk.BooleanVar(value=False)
        self.version_info_var = tk.BooleanVar(value=False)
        self.dotnet_mode_var = tk.StringVar(value="Компактный — нужен .NET Runtime")
        self.dotnet_trim_var = tk.BooleanVar(value=False)
        self.upx_var = tk.BooleanVar(value=False)
        self.asset_paths: list[str] = []
        self.asset_summary_var = tk.StringVar(value="Вложения не добавлены")
        self.jobs_var = tk.IntVar(value=max(1, min(4, os.cpu_count() or 2)))
        self.file_version_var = tk.StringVar(value="1.0.0.0")
        self.product_version_var = tk.StringVar(value="1.0.0.0")
        self.product_name_var = tk.StringVar()
        self.company_name_var = tk.StringVar()
        self.file_description_var = tk.StringVar()
        self.copyright_var = tk.StringVar()
        self.preset_var = tk.StringVar(value="Пользовательские настройки")
        self.advanced_open = False
        self.current_output_path: Path | None = None
        self.icon_status_var = tk.StringVar(value="Иконка не выбрана")
        self.status_var = tk.StringVar(value="Выберите исходный файл")
        self.progress_var = tk.DoubleVar(value=0)

        self._setup_style()
        self._build_ui()
        self._load_settings()
        self.root.after(100, self._poll_events)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _setup_style(self) -> None:
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("TFrame", background="#f3f5f9")
        style.configure("Card.TFrame", background="#ffffff")
        style.configure("TLabel", background="#f3f5f9", foreground="#1f2937", font=("Segoe UI", 9))
        style.configure("Card.TLabel", background="#ffffff", foreground="#1f2937", font=("Segoe UI", 9))
        style.configure("Muted.TLabel", background="#ffffff", foreground="#687386", font=("Segoe UI", 8))
        style.configure("Header.TLabel", background="#f3f5f9", foreground="#111827", font=("Segoe UI", 16, "bold"))
        style.configure("Subheader.TLabel", background="#f3f5f9", foreground="#667085", font=("Segoe UI", 9))
        style.configure("Section.TLabelframe", background="#ffffff", bordercolor="#e3e8f0", relief="solid")
        style.configure("Section.TLabelframe.Label", background="#ffffff", foreground="#344054", font=("Segoe UI", 9, "bold"))
        style.configure("TEntry", padding=4)
        style.configure("TCombobox", padding=3)
        style.configure("TButton", padding=(7, 4), font=("Segoe UI", 8))
        style.configure("Primary.TButton", padding=(12, 7), font=("Segoe UI", 9, "bold"), background="#2457d6", foreground="#ffffff")
        style.map("Primary.TButton", background=[("active", "#1c46b2"), ("disabled", "#aab8d8")], foreground=[("disabled", "#f3f4f6")])
        style.configure("TCheckbutton", background="#ffffff", foreground="#344054")
        style.configure("Horizontal.TProgressbar", troughcolor="#e8edf5", background="#2457d6", bordercolor="#e8edf5", lightcolor="#2457d6", darkcolor="#2457d6")

    def _card(self, parent: ttk.Frame, title: str, padding: int = 9) -> ttk.LabelFrame:
        return ttk.LabelFrame(parent, text=title, style="Section.TLabelframe", padding=padding)

    def _build_ui(self) -> None:
        outer = ttk.Frame(self.root)
        outer.pack(fill="both", expand=True)
        canvas = tk.Canvas(outer, bg="#f3f5f9", highlightthickness=0, borderwidth=0)
        form_scroll = ttk.Scrollbar(outer, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=form_scroll.set)
        canvas.pack(side="left", fill="both", expand=True)
        form_scroll.pack(side="right", fill="y")

        main = ttk.Frame(canvas, padding=(12, 9, 12, 10))
        self._main_canvas = canvas
        self._main_window = canvas.create_window((0, 0), window=main, anchor="nw")
        main.bind("<Configure>", self._sync_scroll_region)
        canvas.bind("<Configure>", self._fit_scroll_content)
        self.root.bind_all("<MouseWheel>", self._on_mousewheel, add="+")
        self.root.bind_all("<Button-4>", self._on_mousewheel, add="+")
        self.root.bind_all("<Button-5>", self._on_mousewheel, add="+")

        header = ttk.Frame(main)
        header.pack(fill="x", pady=(0, 7))
        ttk.Label(header, text="Easy EXE Builder", style="Header.TLabel").pack(side="left")
        ttk.Label(header, text=f"v{APP_VERSION} · Windows EXE", style="Subheader.TLabel").pack(side="right", anchor="s")

        source_card = self._card(main, "1  ·  ЧТО СОБИРАЕМ", padding=8)
        source_card.pack(fill="x", pady=(0, 6))
        source_row = ttk.Frame(source_card, style="Card.TFrame")
        source_row.pack(fill="x")
        ttk.Entry(source_row, textvariable=self.source_var).pack(side="left", fill="x", expand=True)
        ttk.Button(source_row, text="Выбрать файл…", command=self.choose_source).pack(side="left", padx=(6, 0))
        info_row = ttk.Frame(source_card, style="Card.TFrame")
        info_row.pack(fill="x", pady=(4, 0))
        ttk.Label(info_row, text="Обнаружено:", style="Muted.TLabel").pack(side="left")
        ttk.Label(info_row, textvariable=self.language_var, style="Card.TLabel").pack(side="left", padx=(5, 14))
        ttk.Label(info_row, text="Python · C/C++ · Go · Rust · .NET · ASM", style="Muted.TLabel").pack(side="left")

        build_card = self._card(main, "2  ·  СБОРКА", padding=8)
        build_card.pack(fill="x", pady=(0, 6))
        target_row = ttk.Frame(build_card, style="Card.TFrame")
        target_row.pack(fill="x", pady=1)
        ttk.Label(target_row, text="Архитектура", style="Card.TLabel", width=15).pack(side="left")
        self.target_combo = ttk.Combobox(target_row, textvariable=self.target_var, values=list(TARGETS.keys()), state="readonly", width=22)
        self.target_combo.pack(side="left")
        ttk.Label(target_row, text="x86 · x64 · ARM64", style="Muted.TLabel").pack(side="left", padx=(8, 0))

        self.python_frame = ttk.Frame(build_card, style="Card.TFrame")
        ttk.Label(self.python_frame, text="Python", style="Card.TLabel", width=15).pack(side="left")
        ttk.Entry(self.python_frame, textvariable=self.python_var).pack(side="left", fill="x", expand=True)
        ttk.Button(self.python_frame, text="Обзор…", command=self.choose_python).pack(side="left", padx=(5, 0))
        self.python_prepare_button = ttk.Button(self.python_frame, text="Установить компоненты", command=self.prepare_python)
        self.python_prepare_button.pack(side="left", padx=(5, 0))
        self.python_remove_button = ttk.Button(self.python_frame, text="Удалить", command=self.remove_python_dependencies)
        self.python_remove_button.pack(side="left", padx=(5, 0))

        self.compiler_frame = ttk.Frame(build_card, style="Card.TFrame")
        ttk.Label(self.compiler_frame, textvariable=self.compiler_label_var, style="Card.TLabel", width=19).pack(side="left")
        ttk.Entry(self.compiler_frame, textvariable=self.compiler_var).pack(side="left", fill="x", expand=True)
        ttk.Button(self.compiler_frame, text="Обзор…", command=self.choose_compiler).pack(side="left", padx=(5, 0))

        self.assembler_frame = ttk.Frame(build_card, style="Card.TFrame")
        ttk.Label(self.assembler_frame, text="Ассемблер", style="Card.TLabel", width=19).pack(side="left")
        self.assembler_combo = ttk.Combobox(
            self.assembler_frame, textvariable=self.assembler_var,
            values=["NASM", "GNU GAS", "MASM", "ARMASM64"], state="readonly", width=17,
        )
        self.assembler_combo.pack(side="left")
        ttk.Label(self.assembler_frame, text="NASM: x86/x64 · MASM: x86/x64 · ARMASM64: ARM64 · GAS: MSYS2", style="Muted.TLabel").pack(side="left", padx=(8, 0))

        self.extra_frame = ttk.Frame(build_card, style="Card.TFrame")
        ttk.Label(self.extra_frame, text="Флаги C/C++", style="Card.TLabel", width=15).pack(side="left")
        ttk.Entry(self.extra_frame, textvariable=self.extra_args_var).pack(side="left", fill="x", expand=True)
        ttk.Label(build_card, text="Выбирай компилятор только если он отличается от найденного автоматически.", style="Muted.TLabel").pack(anchor="w", pady=(4, 0))

        # Prominent non-Python toolchain controls; the Python row already has its own installer.
        self.toolchain_install_frame = ttk.Frame(build_card, style="Card.TFrame")
        self.toolchain_install_frame.pack(fill="x", pady=(6, 1))
        self.install_toolchain_button = ttk.Button(
            self.toolchain_install_frame,
            text="Скачать и установить компилятор для этого языка",
            command=self.install_toolchain,
        )
        self.install_toolchain_button.pack(side="left")
        self.check_tools_button = ttk.Button(
            self.toolchain_install_frame, text="Проверить инструменты", command=self.check_tools
        )
        self.check_tools_button.pack(side="left", padx=(6, 0))
        self.toolchain_help_label = ttk.Label(
            self.toolchain_install_frame,
            text="Выберите исходник, чтобы показать необходимые компиляторы и SDK.",
            style="Muted.TLabel",
        )
        self.toolchain_help_label.pack(side="left", padx=(8, 0))

        output_card = self._card(main, "3  ·  РЕЗУЛЬТАТ", padding=8)
        output_card.pack(fill="x", pady=(0, 6))
        folder_row = ttk.Frame(output_card, style="Card.TFrame")
        folder_row.pack(fill="x", pady=1)
        ttk.Label(folder_row, text="Папка", style="Card.TLabel", width=15).pack(side="left")
        ttk.Entry(folder_row, textvariable=self.output_dir_var).pack(side="left", fill="x", expand=True)
        ttk.Button(folder_row, text="Обзор…", command=self.choose_output_dir).pack(side="left", padx=(5, 0))
        name_row = ttk.Frame(output_card, style="Card.TFrame")
        name_row.pack(fill="x", pady=1)
        ttk.Label(name_row, text="Имя EXE", style="Card.TLabel", width=15).pack(side="left")
        ttk.Entry(name_row, textvariable=self.output_name_var).pack(side="left", fill="x", expand=True)
        ttk.Label(name_row, text=".exe", style="Card.TLabel").pack(side="left", padx=(5, 0))
        ttk.Label(output_card, textvariable=self.output_preview_var, style="Muted.TLabel").pack(anchor="w", pady=(3, 0))

        options_card = self._card(main, "4  ·  БЫСТРЫЕ НАСТРОЙКИ", padding=8)
        options_card.pack(fill="x", pady=(0, 6))
        preset_row = ttk.Frame(options_card, style="Card.TFrame")
        preset_row.pack(fill="x", pady=(0, 4))
        ttk.Label(preset_row, text="Профиль", style="Card.TLabel", width=15).pack(side="left")
        preset_combo = ttk.Combobox(
            preset_row, textvariable=self.preset_var, state="readonly", width=30,
            values=["Пользовательские настройки", "Обычная программа", "GUI без консоли", "GUI + администратор", "Быстрая сборка", "Отладка"],
        )
        preset_combo.pack(side="left")
        preset_combo.bind("<<ComboboxSelected>>", self.apply_preset)

        checks = ttk.Frame(options_card, style="Card.TFrame")
        checks.pack(fill="x")
        self.no_console_check = ttk.Checkbutton(checks, text="Без консоли (GUI)", variable=self.no_console_var, command=self._mark_custom_preset)
        self.no_console_check.grid(row=0, column=0, sticky="w", padx=(0, 12), pady=1)
        ttk.Checkbutton(checks, text="Запрашивать права администратора", variable=self.require_admin_var, command=self._mark_custom_preset).grid(row=0, column=1, sticky="w", pady=1)
        ttk.Checkbutton(checks, text="Оптимизация размера", variable=self.optimize_var, command=self._mark_custom_preset).grid(row=1, column=0, sticky="w", padx=(0, 12), pady=1)
        ttk.Checkbutton(checks, text="Проверять архитектуру EXE", variable=self.validate_arch_var, command=self._mark_custom_preset).grid(row=1, column=1, sticky="w", pady=1)

        icon_row = ttk.Frame(options_card, style="Card.TFrame")
        icon_row.pack(fill="x", pady=(5, 0))
        ttk.Checkbutton(icon_row, text="Иконка", variable=self.use_icon_var).pack(side="left")
        ttk.Entry(icon_row, textvariable=self.icon_var, state="readonly").pack(side="left", fill="x", expand=True, padx=(8, 6))
        ttk.Button(icon_row, text="Выбрать / конвертировать…", command=self.choose_icon).pack(side="left")
        ttk.Button(icon_row, text="Сброс", command=self.clear_icon).pack(side="left", padx=(5, 0))
        ttk.Label(options_card, textvariable=self.icon_status_var, style="Muted.TLabel").pack(anchor="w", pady=(3, 0))
        ttk.Label(options_card, text="Манифест совместимости Windows 10/11 добавляется автоматически, если сборщик ресурсов это поддерживает.", style="Muted.TLabel").pack(anchor="w")

        assets_box = ttk.LabelFrame(options_card, text="Файлы внутри EXE (музыка, изображения, данные)", style="Section.TLabelframe", padding=6)
        assets_box.pack(fill="x", pady=(6, 0))
        assets_toolbar = ttk.Frame(assets_box, style="Card.TFrame")
        assets_toolbar.pack(fill="x")
        ttk.Button(assets_toolbar, text="Добавить файлы…", command=self.add_assets).pack(side="left")
        ttk.Button(assets_toolbar, text="Удалить выбранные", command=self.remove_assets).pack(side="left", padx=(5, 0))
        ttk.Button(assets_toolbar, text="Очистить", command=self.clear_assets).pack(side="left", padx=(5, 0))
        ttk.Button(assets_toolbar, text="Как читать файлы?", command=self.show_asset_help).pack(side="right")
        self.assets_listbox = tk.Listbox(assets_box, height=3, selectmode="extended", activestyle="dotbox", font=("Segoe UI", 8),
                                         bg="#fbfcfe", fg="#344054", relief="flat", highlightthickness=1,
                                         highlightbackground="#e3e8f0", exportselection=False)
        self.assets_listbox.pack(fill="x", pady=(5, 2))
        ttk.Label(assets_box, textvariable=self.asset_summary_var, style="Muted.TLabel").pack(anchor="w")
        ttk.Label(assets_box, text="Каждый ресурс встраивается в EXE И копируется рядом в папку <ИмяEXE>_assets. ZIP и SHA-256 включают обе части.", style="Muted.TLabel", wraplength=700).pack(anchor="w", pady=(2, 0))

        self.advanced_toggle = ttk.Button(options_card, text="Дополнительные настройки  ▸", command=self.toggle_advanced)
        self.advanced_toggle.pack(anchor="w", pady=(5, 0))
        self.advanced_body = ttk.Frame(options_card, style="Card.TFrame")
        # Advanced options are intentionally collapsed by default to keep everyday use uncluttered.
        self._build_advanced_options(self.advanced_body)

        action_row = ttk.Frame(main)
        action_row.pack(fill="x", pady=(0, 5))
        self.build_button = ttk.Button(action_row, text="СОБРАТЬ EXE", style="Primary.TButton", command=self.start_build)
        self.build_button.pack(side="left")
        self.cancel_button = ttk.Button(action_row, text="Отменить", command=self.cancel_build, state="disabled")
        self.cancel_button.pack(side="left", padx=(5, 0))
        self.copy_button = ttk.Button(action_row, text="Скопировать EXE + ресурсы…", command=self.copy_output, state="disabled")
        self.copy_button.pack(side="left", padx=(12, 0))
        self.open_button = ttk.Button(action_row, text="Папка", command=self.open_output_folder, state="disabled")
        self.open_button.pack(side="left", padx=(5, 0))
        self.copy_path_button = ttk.Button(action_row, text="Путь", command=self.copy_output_path, state="disabled")
        self.copy_path_button.pack(side="left", padx=(5, 0))

        status_row = ttk.Frame(main)
        status_row.pack(fill="x", pady=(0, 5))
        ttk.Label(status_row, textvariable=self.status_var, style="Subheader.TLabel").pack(side="left")
        self.progress = ttk.Progressbar(status_row, mode="indeterminate", variable=self.progress_var, length=155)
        self.progress.pack(side="right")

        log_card = self._card(main, "ЖУРНАЛ", padding=7)
        log_card.pack(fill="both", expand=True)
        log_toolbar = ttk.Frame(log_card, style="Card.TFrame")
        log_toolbar.pack(fill="x", pady=(0, 3))
        ttk.Label(log_toolbar, text="Подробности сборки и ошибки", style="Muted.TLabel").pack(side="left")
        ttk.Button(log_toolbar, text="Очистить", width=10, command=self.clear_log).pack(side="right")
        log_frame = ttk.Frame(log_card, style="Card.TFrame")
        log_frame.pack(fill="both", expand=True)
        self.log_text = tk.Text(
            log_frame, height=6, wrap="word", state="disabled", font=("Consolas", 8),
            bg="#101827", fg="#e5edf8", insertbackground="#ffffff", relief="flat", padx=7, pady=5,
        )
        log_scroll = ttk.Scrollbar(log_frame, orient="vertical", command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=log_scroll.set)
        self.log_text.pack(side="left", fill="both", expand=True)
        log_scroll.pack(side="right", fill="y")
        self.log_text.tag_configure("error", foreground="#ff9b9b")
        self.log_text.tag_configure("success", foreground="#8ee6ae")

        self.source_var.trace_add("write", self._source_changed)
        self.assembler_var.trace_add("write", self._assembler_changed)
        self.output_name_var.trace_add("write", self._update_output_preview)
        self.target_var.trace_add("write", self._update_output_preview)
        self.target_var.trace_add("write", self._target_changed)
        self.append_arch_var.trace_add("write", self._update_output_preview)
        self._update_tool_rows()
        self._update_output_preview()

    def _build_advanced_options(self, parent: ttk.Frame) -> None:
        checks = ttk.Frame(parent, style="Card.TFrame")
        checks.pack(fill="x", pady=(6, 2))
        options = [
            ("Добавить архитектуру к имени файла", self.append_arch_var),
            ("Сделать ZIP с EXE", self.zip_output_var),
            ("Создать SHA-256 контрольную сумму", self.checksum_var),
            ("Сохранить журнал рядом с EXE", self.save_log_var),
            ("Сохранить временные файлы сборки", self.keep_build_files_var),
            ("Очистить журнал перед сборкой", self.clear_log_before_build_var),
            ("Открыть папку после сборки", self.open_folder_after_build_var),
            ("Встроить сведения о версии и издателе", self.version_info_var),
        ]
        for index, (label, variable) in enumerate(options):
            ttk.Checkbutton(checks, text=label, variable=variable).grid(
                row=index // 2, column=index % 2, sticky="w", padx=(0, 12), pady=1
            )
        for col in range(2):
            checks.columnconfigure(col, weight=1)

        jobs_row = ttk.Frame(parent, style="Card.TFrame")
        jobs_row.pack(fill="x", pady=(5, 2))
        ttk.Label(jobs_row, text="Параллельные задачи", style="Card.TLabel", width=20).pack(side="left")
        ttk.Spinbox(jobs_row, from_=1, to=max(1, os.cpu_count() or 1), textvariable=self.jobs_var, width=5).pack(side="left")
        ttk.Label(jobs_row, text="для Go / Cargo / .NET; Python и C/C++ используют свой режим", style="Muted.TLabel").pack(side="left", padx=(7, 0))

        dotnet_row = ttk.Frame(parent, style="Card.TFrame")
        dotnet_row.pack(fill="x", pady=(5, 2))
        ttk.Label(dotnet_row, text="Размер .NET / C#", style="Card.TLabel", width=20).pack(side="left")
        ttk.Combobox(dotnet_row, textvariable=self.dotnet_mode_var, state="readonly", width=37,
                     values=["Компактный — нужен .NET Runtime", "Автономный — включает .NET Runtime"]).pack(side="left")
        ttk.Checkbutton(dotnet_row, text="Удалять неиспользуемый .NET-код (Trim; может влиять на reflection)",
                        variable=self.dotnet_trim_var).pack(side="left", padx=(8, 0))
        ttk.Checkbutton(parent, text="Разрешить UPX для Python-бинарников (если UPX установлен; может быть несовместим с отдельными DLL)",
                        variable=self.upx_var).pack(anchor="w", pady=(2, 0))

        meta = ttk.LabelFrame(parent, text="Сведения о файле Windows", style="Section.TLabelframe", padding=7)
        meta.pack(fill="x", pady=(6, 1))
        meta_row1 = ttk.Frame(meta, style="Card.TFrame")
        meta_row1.pack(fill="x", pady=1)
        ttk.Label(meta_row1, text="Название", style="Card.TLabel", width=13).pack(side="left")
        ttk.Entry(meta_row1, textvariable=self.product_name_var).pack(side="left", fill="x", expand=True)
        ttk.Label(meta_row1, text="Издатель", style="Card.TLabel", width=10).pack(side="left", padx=(8, 0))
        ttk.Entry(meta_row1, textvariable=self.company_name_var).pack(side="left", fill="x", expand=True)
        meta_row2 = ttk.Frame(meta, style="Card.TFrame")
        meta_row2.pack(fill="x", pady=1)
        ttk.Label(meta_row2, text="Описание", style="Card.TLabel", width=13).pack(side="left")
        ttk.Entry(meta_row2, textvariable=self.file_description_var).pack(side="left", fill="x", expand=True)
        meta_row3 = ttk.Frame(meta, style="Card.TFrame")
        meta_row3.pack(fill="x", pady=1)
        ttk.Label(meta_row3, text="Версия файла", style="Card.TLabel", width=13).pack(side="left")
        ttk.Entry(meta_row3, textvariable=self.file_version_var, width=14).pack(side="left")
        ttk.Label(meta_row3, text="Версия продукта", style="Card.TLabel", width=15).pack(side="left", padx=(8, 0))
        ttk.Entry(meta_row3, textvariable=self.product_version_var, width=14).pack(side="left")
        meta_row4 = ttk.Frame(meta, style="Card.TFrame")
        meta_row4.pack(fill="x", pady=1)
        ttk.Label(meta_row4, text="Авторские права", style="Card.TLabel", width=13).pack(side="left")
        ttk.Entry(meta_row4, textvariable=self.copyright_var).pack(side="left", fill="x", expand=True)
        ttk.Label(meta, text="Метаданные отображаются в свойствах EXE → Подробно.", style="Muted.TLabel").pack(anchor="w", pady=(3, 0))


    def toggle_advanced(self) -> None:
        if self.advanced_open:
            self.advanced_body.pack_forget()
            self.advanced_toggle.configure(text="Дополнительные настройки  ▸")
        else:
            self.advanced_body.pack(fill="x", pady=(1, 0))
            self.advanced_toggle.configure(text="Дополнительные настройки  ▾")
        self.advanced_open = not self.advanced_open

    def apply_preset(self, _event: tk.Event | None = None) -> None:
        profile = self.preset_var.get()
        presets = {
            "Пользовательские настройки": None,
            "Обычная программа": (False, False, True, True),
            "GUI без консоли": (True, False, True, True),
            "GUI + администратор": (True, True, True, True),
            "Быстрая сборка": (False, False, False, True),
            "Отладка": (False, False, False, True),
        }
        values = presets.get(profile)
        if values:
            self.no_console_var.set(values[0])
            self.require_admin_var.set(values[1])
            self.optimize_var.set(values[2])
            self.validate_arch_var.set(values[3])
        if profile == "Отладка":
            self.keep_build_files_var.set(True)
            self.clear_log_before_build_var.set(False)
        elif profile != "Пользовательские настройки":
            self.keep_build_files_var.set(False)
            self.clear_log_before_build_var.set(True)
        self._save_settings()

    def _mark_custom_preset(self) -> None:
        self.preset_var.set("Пользовательские настройки")

    def _update_output_preview(self, *_: object) -> None:
        raw_name = self.output_name_var.get().strip() or "Application"
        try:
            name = sanitize_exe_name(raw_name)
            if self.append_arch_var.get():
                name = sanitize_exe_name(f"{name}_{TARGETS.get(self.target_var.get(), 'x64')}")
            self.output_preview_var.set(f"Итоговое имя: {name}.exe")
        except ValueError:
            self.output_preview_var.set("Итоговое имя: проверьте название файла")

    def _sync_scroll_region(self, _event: tk.Event | None = None) -> None:
        """Keep the scrollable region sized to the complete form."""
        canvas = getattr(self, "_main_canvas", None)
        if canvas is not None:
            canvas.configure(scrollregion=canvas.bbox("all"))

    def _fit_scroll_content(self, event: tk.Event) -> None:
        """Keep the form at the viewport width to avoid horizontal scrolling."""
        canvas = getattr(self, "_main_canvas", None)
        window_id = getattr(self, "_main_window", None)
        if canvas is not None and window_id is not None:
            canvas.itemconfigure(window_id, width=max(1, event.width))

    def _on_mousewheel(self, event: tk.Event) -> str | None:
        """Scroll the form with the wheel, but leave the log's own scrolling intact."""
        canvas = getattr(self, "_main_canvas", None)
        if canvas is None:
            return None
        try:
            widget = self.root.winfo_containing(event.x_root, event.y_root)
        except tk.TclError:
            return None
        inside_log = False
        inside_canvas = False
        while widget is not None:
            if widget is getattr(self, "log_text", None):
                inside_log = True
                break
            if widget is canvas:
                inside_canvas = True
                break
            widget = getattr(widget, "master", None)
        if inside_log or not inside_canvas:
            return None
        number = getattr(event, "num", None)
        if number == 4:
            units = -3
        elif number == 5:
            units = 3
        else:
            delta = getattr(event, "delta", 0)
            units = -int(delta / 120) if abs(delta) >= 120 else (-1 if delta > 0 else 1)
        canvas.yview_scroll(units, "units")
        return "break"

    def _config_path(self) -> Path:
        base = os.environ.get("APPDATA") or os.environ.get("XDG_CONFIG_HOME")
        if base:
            folder = Path(base) / "EasyExeBuilder"
        else:
            folder = Path.home() / ".easy_exe_builder"
        folder.mkdir(parents=True, exist_ok=True)
        return folder / "settings.json"

    def _load_settings(self) -> None:
        try:
            data = read_settings_object(self._config_path())
            if not data:
                return
            if data.get("target") in TARGETS:
                self.target_var.set(data["target"])
            if data.get("python"):
                self.python_var.set(data["python"])
            if data.get("compiler"):
                self.compiler_var.set(data["compiler"])
            if data.get("assembler") in {"NASM", "GNU GAS", "MASM", "ARMASM64"}:
                self.assembler_var.set(data["assembler"])
            if data.get("output_dir"):
                self.output_dir_var.set(data["output_dir"])
            if isinstance(data.get("output_name"), str):
                self.output_name_var.set(data["output_name"])
            if isinstance(data.get("extra_args"), str):
                self.extra_args_var.set(data["extra_args"])
            if data.get("preset") in {
                "Пользовательские настройки", "Обычная программа", "GUI без консоли",
                "GUI + администратор", "Быстрая сборка", "Отладка",
            }:
                self.preset_var.set(data["preset"])
            bool_settings = (
                ("no_console", self.no_console_var), ("require_admin", self.require_admin_var),
                ("use_icon", self.use_icon_var), ("optimize", self.optimize_var),
                ("validate_arch", self.validate_arch_var),
                ("clear_log_before_build", self.clear_log_before_build_var),
                ("open_folder_after_build", self.open_folder_after_build_var),
                ("append_arch", self.append_arch_var), ("zip_output", self.zip_output_var),
                ("checksum", self.checksum_var), ("save_log", self.save_log_var),
                ("keep_build_files", self.keep_build_files_var), ("version_info", self.version_info_var),
                ("dotnet_trim", self.dotnet_trim_var), ("use_upx", self.upx_var),
            )
            for key, variable in bool_settings:
                if isinstance(data.get(key), bool):
                    variable.set(data[key])
            for key, variable in (
                ("file_version", self.file_version_var), ("product_version", self.product_version_var),
                ("product_name", self.product_name_var), ("company_name", self.company_name_var),
                ("file_description", self.file_description_var), ("copyright", self.copyright_var),
            ):
                if key in data and isinstance(data[key], str):
                    variable.set(data[key])
            try:
                self.jobs_var.set(max(1, min(int(data.get("jobs", self.jobs_var.get())), os.cpu_count() or 1)))
            except (TypeError, ValueError, tk.TclError):
                pass
            if data.get("dotnet_mode") in {"Компактный — нужен .NET Runtime", "Автономный — включает .NET Runtime"}:
                self.dotnet_mode_var.set(data["dotnet_mode"])
            saved_assets = data.get("assets", [])
            if not isinstance(saved_assets, list):
                saved_assets = []
            self.asset_paths = [str(Path(item)) for item in saved_assets if isinstance(item, str) and Path(item).is_file()]
            self._refresh_assets_list()
            if data.get("icon") and Path(data["icon"]).is_file():
                self.icon_var.set(data["icon"])
                self.icon_status_var.set(f"Готовая иконка: {Path(data['icon']).name}")
            if data.get("source") and Path(data["source"]).is_file():
                self.source_var.set(data["source"])
            # Source detection supplies a sensible assembler default; restore the user's explicit choice afterwards.
            if data.get("assembler") in {"NASM", "GNU GAS", "MASM", "ARMASM64"}:
                self.assembler_var.set(data["assembler"])
            if data.get("last_output") and Path(data["last_output"]).is_file():
                self.last_output = Path(data["last_output"])
                self.copy_button.configure(state="normal")
                self.open_button.configure(state="normal")
                self.copy_path_button.configure(state="normal")
            if data.get("advanced_open") and not self.advanced_open:
                self.toggle_advanced()
        except (OSError, ValueError, TypeError, tk.TclError, json.JSONDecodeError):
            pass

    def _save_settings(self) -> None:
        try:
            saved_jobs = clamp_jobs(self.jobs_var.get())
        except ValueError:
            saved_jobs = max(1, min(4, os.cpu_count() or 2))
            self.jobs_var.set(saved_jobs)
        data = {
            "target": self.target_var.get(), "python": self.python_var.get(),
            "compiler": self.compiler_var.get(), "assembler": self.assembler_var.get(), "output_dir": self.output_dir_var.get(),
            "output_name": self.output_name_var.get(), "extra_args": self.extra_args_var.get(),
            "source": self.source_var.get(), "preset": self.preset_var.get(),
            "no_console": self.no_console_var.get(), "require_admin": self.require_admin_var.get(),
            "use_icon": self.use_icon_var.get(), "icon": self.icon_var.get(),
            "optimize": self.optimize_var.get(), "validate_arch": self.validate_arch_var.get(),
            "clear_log_before_build": self.clear_log_before_build_var.get(),
            "open_folder_after_build": self.open_folder_after_build_var.get(),
            "append_arch": self.append_arch_var.get(), "zip_output": self.zip_output_var.get(),
            "checksum": self.checksum_var.get(), "save_log": self.save_log_var.get(),
            "keep_build_files": self.keep_build_files_var.get(), "version_info": self.version_info_var.get(),
            "dotnet_mode": self.dotnet_mode_var.get(), "dotnet_trim": self.dotnet_trim_var.get(),
            "use_upx": self.upx_var.get(),
            "assets": [item for item in self.asset_paths if Path(item).is_file()],
            "jobs": saved_jobs, "file_version": self.file_version_var.get(),
            "product_version": self.product_version_var.get(), "product_name": self.product_name_var.get(),
            "company_name": self.company_name_var.get(), "file_description": self.file_description_var.get(),
            "copyright": self.copyright_var.get(), "advanced_open": self.advanced_open,
            "last_output": str(self.last_output) if self.last_output and self.last_output.is_file() else "",
        }
        try:
            self._config_path().write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass

    def _queue_log(self, message: str, tag: str | None = None) -> None:
        self.events.put(("log", message, tag))

    def _append_log(self, message: str, tag: str | None = None) -> None:
        self.log_text.configure(state="normal")
        self.log_text.insert("end", message.rstrip() + "\n", tag or "")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _poll_events(self) -> None:
        try:
            while True:
                event = self.events.get_nowait()
                if event[0] == "log":
                    self._append_log(event[1], event[2])
                elif event[0] == "prepared":
                    self.is_building = False
                    self.build_button.configure(state="normal")
                    self.cancel_button.configure(state="disabled")
                    self.python_prepare_button.configure(state="normal")
                    self.python_remove_button.configure(state="normal")
                    if hasattr(self, "check_tools_button"):
                        self.check_tools_button.configure(state="normal")
                    if hasattr(self, "install_toolchain_button"):
                        self.install_toolchain_button.configure(state="normal")
                    self.progress.stop()
                    self.status_var.set("Python-компоненты установлены")
                    self._append_log("PyInstaller и Pillow установлены для выбранного Python.", "success")
                    messagebox.showinfo("Готово", "Компоненты установлены. Теперь доступны Python-сборка и конвертер иконок.")
                elif event[0] == "dependency_removed":
                    self.is_building = False
                    self.build_button.configure(state="normal")
                    self.cancel_button.configure(state="disabled")
                    self.python_prepare_button.configure(state="normal")
                    self.python_remove_button.configure(state="normal")
                    if hasattr(self, "check_tools_button"):
                        self.check_tools_button.configure(state="normal")
                    if hasattr(self, "install_toolchain_button"):
                        self.install_toolchain_button.configure(state="normal")
                    self.progress.stop()
                    if event[1]:
                        self.status_var.set("Python-компоненты удалены")
                        self._append_log("PyInstaller, Pillow и pyinstaller-hooks-contrib удалены из выбранного интерпретатора.", "success")
                        messagebox.showinfo("Готово", "Python-компоненты удалены. Другие пакеты и сам Python не затронуты.")
                    else:
                        self.status_var.set("Не удалось удалить компоненты")
                        self._append_log(f"Ошибка удаления: {event[2]}", "error")
                        messagebox.showerror("Ошибка", str(event[2]))
                elif event[0] == "toolchain_installed":
                    self.is_building = False
                    self.build_button.configure(state="normal")
                    self.cancel_button.configure(state="disabled")
                    self.python_prepare_button.configure(state="normal")
                    self.python_remove_button.configure(state="normal")
                    self.check_tools_button.configure(state="normal")
                    self.install_toolchain_button.configure(state="normal")
                    self.progress.stop()
                    self.status_var.set(f"Компоненты для {event[1]} установлены")
                    self._append_log("Компоненты установлены. Перезапустите Builder, если Windows ещё не обновила PATH, затем нажмите «Проверить инструменты».", "success")
                    messagebox.showinfo("Установка завершена", "Инструменты установлены. Перезапустите Builder, нажмите «Проверить инструменты» и повторите сборку.")
                elif event[0] == "toolchain_install_failed":
                    self.is_building = False
                    self.build_button.configure(state="normal")
                    self.cancel_button.configure(state="disabled")
                    self.python_prepare_button.configure(state="normal")
                    self.python_remove_button.configure(state="normal")
                    self.check_tools_button.configure(state="normal")
                    self.install_toolchain_button.configure(state="normal")
                    self.progress.stop()
                    self.status_var.set("Не удалось установить инструменты")
                    self._append_log(f"Ошибка установки компилятора: {event[1]}", "error")
                    messagebox.showerror("Ошибка установки", str(event[1])[:2500])
                elif event[0] == "tools_checked":
                    self.is_building = False
                    self.build_button.configure(state="normal")
                    self.cancel_button.configure(state="disabled")
                    self.python_prepare_button.configure(state="normal")
                    self.python_remove_button.configure(state="normal")
                    self.check_tools_button.configure(state="normal")
                    self.install_toolchain_button.configure(state="normal")
                    self.progress.stop()
                    lines = event[1]
                    for line in lines:
                        self._append_log(line, "success" if line.startswith("✓") else "error" if line.startswith("✗") else None)
                    available = sum(line.startswith("✓") for line in lines)
                    checked = sum(line[:1] in {"✓", "✗", "!"} for line in lines)
                    self.status_var.set(f"Проверка завершена: найдено {available} из {checked} инструментов · см. журнал")
                elif event[0] == "finished":
                    _, success, output_path, cancelled, error_text = event
                    self.is_building = False
                    self.build_button.configure(state="normal")
                    self.cancel_button.configure(state="disabled")
                    self.python_prepare_button.configure(state="normal")
                    self.python_remove_button.configure(state="normal")
                    if hasattr(self, "check_tools_button"):
                        self.check_tools_button.configure(state="normal")
                    if hasattr(self, "install_toolchain_button"):
                        self.install_toolchain_button.configure(state="normal")
                    self.progress.stop()
                    if success and output_path:
                        self.last_output = Path(output_path)
                        self.copy_button.configure(state="normal")
                        self.open_button.configure(state="normal")
                        self.copy_path_button.configure(state="normal")
                        self.status_var.set(f"Готово: {self.last_output.name}")
                        self._append_log(f"\nГОТОВО: {self.last_output}", "success")
                        messagebox.showinfo("Сборка завершена", f"Готовый файл создан:\n{self.last_output}\n\nEXE и соседнюю папку ресурсов можно скопировать кнопкой «Скопировать EXE + ресурсы…».")
                        if self.open_folder_after_build_var.get():
                            self.open_output_folder()
                    elif cancelled:
                        self.status_var.set("Сборка отменена")
                        self._append_log("Сборка отменена пользователем.", "error")
                    else:
                        if self.last_output and self.last_output.is_file():
                            self.copy_button.configure(state="normal")
                            self.open_button.configure(state="normal")
                            self.copy_path_button.configure(state="normal")
                        self.status_var.set("Не удалось собрать EXE — смотрите журнал")
                        if error_text:
                            self._append_log(f"ОШИБКА: {error_text}", "error")
                            messagebox.showerror("Ошибка сборки", error_text[:2500])
                    if self.save_log_var.get():
                        self._save_log_snapshot(output_path=Path(output_path) if output_path else self.current_output_path)
                    self._save_settings()
        except queue.Empty:
            pass
        if self.root.winfo_exists():
            self.root.after(100, self._poll_events)

    def _source_changed(self, *_: object) -> None:
        text = self.source_var.get().strip().strip('"')
        if not text:
            self.language_var.set("Файл не выбран")
            self._update_tool_rows()
            return
        source = Path(text).expanduser()
        if source.exists() and source.is_file():
            language = detect_language(source)
            self.language_var.set(language or "Формат не поддерживается")
            if not self.output_name_var.get().strip():
                self.output_name_var.set(suggested_output_name(source))
            if not self.output_dir_var.get().strip():
                self.output_dir_var.set(str(source.parent / "dist"))
            if language == "C" and not self.compiler_var.get().strip():
                self.compiler_var.set("gcc")
            elif language == "C++" and not self.compiler_var.get().strip():
                self.compiler_var.set("g++")
            elif language == "Assembler":
                self.assembler_var.set(default_assembler_for_source(source))
                if self.compiler_var.get().strip().lower() in {"gcc", "g++"}:
                    self.compiler_var.set("")
        else:
            self.language_var.set("Файл не найден")
        self._update_tool_rows()

    def _assembler_changed(self, *_: object) -> None:
        flavor = self.assembler_var.get()
        target = TARGETS.get(self.target_var.get(), "x64")
        if target == "arm64" and flavor in {"NASM", "MASM"}:
            self.assembler_var.set("ARMASM64")
            self.status_var.set("Для ARM64 автоматически выбран ARMASM64.")
            return
        if target != "arm64" and flavor == "ARMASM64":
            self.assembler_var.set("NASM")
            self.status_var.set("Для x86/x64 автоматически выбран NASM.")
            return
        current = Path(self.compiler_var.get().strip().strip('"')).name.lower()
        if flavor in {"MASM", "ARMASM64"}:
            self.compiler_label_var.set("Компоновщик MSVC cl.exe")
            if current and current not in {"cl", "cl.exe", "link", "link.exe"}:
                self.compiler_var.set("")
        else:
            self.compiler_label_var.set("Компоновщик GCC")
            if current in {"cl", "cl.exe", "link", "link.exe"}:
                self.compiler_var.set("")

    def _target_changed(self, *_: object) -> None:
        source_text = self.source_var.get().strip().strip('"')
        source = Path(source_text).expanduser() if source_text else None
        if source is not None and source.is_file() and detect_language(source) == "Assembler":
            self._assembler_changed()

    def _update_tool_rows(self) -> None:
        path = Path(self.source_var.get().strip().strip('"')).expanduser()
        language = detect_language(path) if path.is_file() else None
        for frame in (self.python_frame, self.compiler_frame, self.extra_frame, self.assembler_frame, self.toolchain_install_frame):
            frame.pack_forget()
        if language == "Python":
            self.python_frame.pack(fill="x", pady=(5, 1))
        elif language in {"C", "C++"}:
            self.compiler_label_var.set("Компилятор")
            self.compiler_frame.pack(fill="x", pady=(5, 1))
            self.extra_frame.pack(fill="x", pady=(6, 2))
            self._show_toolchain_installer(language)
        elif language == "Assembler":
            self._assembler_changed()
            self.assembler_frame.pack(fill="x", pady=(5, 1))
            self.compiler_frame.pack(fill="x", pady=(5, 1))
            self._show_toolchain_installer(language)
        elif language in {"Go", "Rust", "C#", "Visual Basic", "F#"}:
            self.compiler_label_var.set("Компилятор определяется автоматически")
            self._show_toolchain_installer(language)
        else:
            self.compiler_label_var.set("Компилятор")

    def _show_toolchain_installer(self, language: str) -> None:
        """Show a one-click installer for the selected non-Python language."""
        target = TARGETS.get(self.target_var.get(), "x64")
        labels = {
            "C": "Скачать C compiler (GCC) и linker",
            "C++": "Скачать C++ compiler (G++) и linker",
            "Go": "Скачать Go SDK",
            "Rust": "Скачать Rust и Windows linker",
            "C#": "Скачать .NET SDK для C#",
            "Visual Basic": "Скачать .NET SDK для Visual Basic",
            "F#": "Скачать .NET SDK для F#",
            "Assembler": f"Скачать {self.assembler_var.get()} и linker",
        }
        self.install_toolchain_button.configure(text=labels.get(language, "Скачать компилятор и SDK"))
        note = "Установка для Windows " + target + " · компоненты подберутся автоматически."
        if language == "Assembler" and target == "arm64":
            note += " Для ARM64 используйте ARMASM64."
        note += " Нажмите кнопку ниже один раз: Builder скачает, установит и проверит нужные инструменты."
        self.toolchain_help_label.configure(text=note)
        self.toolchain_install_frame.pack(fill="x", pady=(6, 1))

    def choose_source(self) -> None:
        path = filedialog.askopenfilename(
            title="Выберите исходный файл или файл проекта",
            filetypes=[
                ("Поддерживаемые файлы", "*.py *.pyw *.c *.cpp *.cc *.cxx *.c++ *.go go.mod *.rs Cargo.toml *.cs *.csproj *.vb *.vbproj *.fs *.fsproj *.asm *.ASM *.s *.S"),
                ("Python", "*.py *.pyw"),
                ("C / C++", "*.c *.cpp *.cc *.cxx *.c++"),
                ("Go", "*.go go.mod"),
                ("Rust", "*.rs Cargo.toml"),
                ("C# / .NET", "*.cs *.csproj *.vb *.vbproj *.fs *.fsproj"),
                ("Assembler", "*.asm *.ASM *.s *.S"),
                ("Все файлы", "*.*"),
            ],
        )
        if path:
            source = Path(path)
            self.source_var.set(str(source))
            self.output_name_var.set(suggested_output_name(source))
            self.output_dir_var.set(str(source.parent / "dist"))
            self._save_settings()

    def _refresh_assets_list(self) -> None:
        if not hasattr(self, "assets_listbox"):
            return
        self.assets_listbox.delete(0, "end")
        total = 0
        valid: list[str] = []
        for value in self.asset_paths:
            path = Path(value)
            if path.is_file():
                valid.append(str(path))
                total += path.stat().st_size
                self.assets_listbox.insert("end", f"{path.name}  ·  {path.stat().st_size / 1024:.1f} KB")
        self.asset_paths = valid
        self.asset_summary_var.set(f"{len(valid)} файл(ов) · {total / (1024 * 1024):.2f} МБ" if valid else "Вложения не добавлены")

    def add_assets(self) -> None:
        selected = filedialog.askopenfilenames(title="Выберите файлы, которые нужно встроить в EXE")
        if not selected:
            return
        previous = list(self.asset_paths)
        existing = {str(Path(item).resolve()).casefold() for item in self.asset_paths if Path(item).is_file()}
        for item in selected:
            path = Path(item).expanduser().resolve()
            if path.is_file() and str(path).casefold() not in existing:
                self.asset_paths.append(str(path))
                existing.add(str(path).casefold())
        try:
            make_asset_entries(self.asset_paths)
        except (OSError, ValueError) as exc:
            self.asset_paths = previous
            self._refresh_assets_list()
            messagebox.showerror("Вложения", str(exc))
            return
        self._refresh_assets_list()
        self._save_settings()

    def remove_assets(self) -> None:
        selections = list(self.assets_listbox.curselection())
        for index in reversed(selections):
            del self.asset_paths[index]
        self._refresh_assets_list()
        self._save_settings()

    def clear_assets(self) -> None:
        if not self.asset_paths:
            return
        if messagebox.askyesno("Очистить вложения", "Удалить все выбранные вложения из списка? Исходные файлы на диске не удаляются."):
            self.asset_paths.clear()
            self._refresh_assets_list()
            self._save_settings()

    def show_asset_help(self) -> None:
        messagebox.showinfo(
            "Как использовать двойные ресурсы",
            "Каждый добавленный файл сохраняется в двух местах: внутри EXE и рядом с EXE в папке <ИмяEXE>_assets. "
            "Встроенная копия нужна для автономности; соседняя копия удобна для замены/обновления ресурсов без пересборки.\n\n"
            "Python: встроенная копия PyInstaller находится в sys._MEIPASS/assets. Соседняя копия — в папке "
            "<ИмяEXE>_assets рядом с sys.executable. Пример выбора соседней копии с резервом на встроенную:\n"
            "from pathlib import Path\nimport sys\n"
            "frozen = bool(getattr(sys, 'frozen', False))\n"
            "app_dir = Path(sys.executable).resolve().parent if frozen else Path(__file__).resolve().parent\n"
            "app_name = Path(sys.executable).stem if frozen else Path(__file__).stem\n"
            "sidecar = app_dir / f'{app_name}_assets' / 'song.mp3'\n"
            "embedded = Path(getattr(sys, '_MEIPASS', Path(__file__).resolve().parent)) / 'assets' / 'song.mp3'\n"
            "asset = sidecar if sidecar.is_file() else embedded\n\n"
            ".NET / C#: соседний путь — Path.Combine(AppContext.BaseDirectory, "
            'Path.GetFileNameWithoutExtension(Environment.ProcessPath!) + "_assets", "song.mp3"). '
            'Резервная встроенная копия читается как ресурс EasyExeAssets.song.mp3 через '
            'Assembly.GetExecutingAssembly().GetManifestResourceStream("EasyExeAssets.song.mp3").\n\n'
            'C/C++/Go/Rust/ASM: соседняя копия находится в <ИмяEXE>_assets\\song.mp3; встроенная копия — '
            "Windows RCDATA, ID начинается с 101 в порядке списка. Для RCDATA используйте WinAPI "
            "FindResourceW/LoadResource.\n\n"
            "ZIP-пакет включает EXE и папку ресурсов; SHA-256 проверяет EXE, manifest и файлы ресурсов. "
            "Вложения не заставляют исходник автоматически проигрывать музыку или отображать изображения — чтение ресурса должно быть предусмотрено кодом программы."
        )

    def choose_python(self) -> None:
        path = filedialog.askopenfilename(title="Выберите python.exe", filetypes=[("Python", "python.exe"), ("Все файлы", "*.*")])
        if path:
            self.python_var.set(path)

    def choose_compiler(self) -> None:
        path = filedialog.askopenfilename(
            title="Выберите компилятор или компоновщик",
            filetypes=[("Компиляторы", "*.exe"), ("Все файлы", "*.*")],
        )
        if path:
            self.compiler_var.set(path)

    def choose_icon(self) -> None:
        path = filedialog.askopenfilename(
            title="Выберите изображение для иконки приложения",
            filetypes=[
                ("Изображения для иконки", "*.png *.jpg *.jpeg *.bmp *.ico"),
                ("PNG", "*.png"), ("JPEG", "*.jpg *.jpeg"), ("BMP", "*.bmp"),
                ("ICO", "*.ico"), ("Все файлы", "*.*"),
            ],
        )
        if not path:
            return
        source = Path(path)
        try:
            config_folder = self._config_path().parent / "icons"
            digest = hashlib.sha256(
                f"{source.resolve()}|{source.stat().st_size}|{source.stat().st_mtime_ns}".encode("utf-8")
            ).hexdigest()[:12]
            destination = config_folder / f"{source.stem[:48]}_{digest}.ico"
            convert_image_to_ico(source, destination)
            self.icon_var.set(str(destination))
            self.use_icon_var.set(True)
            self.icon_status_var.set(f"Готово: {destination.name} · 16, 24, 32, 48, 64, 128, 256 px")
            self._save_settings()
            self._append_log(f"Иконка преобразована в ICO: {destination}", "success")
        except Exception as exc:
            messagebox.showerror("Конвертатор иконок", str(exc))

    def clear_icon(self) -> None:
        self.icon_var.set("")
        self.use_icon_var.set(False)
        self.icon_status_var.set("Иконка не выбрана")
        self._save_settings()

    def choose_output_dir(self) -> None:
        path = filedialog.askdirectory(title="Куда сохранить готовый EXE?")
        if path:
            self.output_dir_var.set(path)

    def clear_log(self) -> None:
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")

    def _save_log_snapshot(self, *, output_path: Path | None) -> None:
        """Save the visible build log beside the intended output file."""
        if output_path is None:
            return
        log_path = output_path.with_name(f"{output_path.stem}.build.log")
        text = self.log_text.get("1.0", "end-1c")
        if not text.strip():
            return
        try:
            temporary = log_path.with_name(f".{log_path.name}.{os.getpid()}.tmp")
            temporary.write_text(text + "\n", encoding="utf-8")
            os.replace(temporary, log_path)
            self._append_log(f"Журнал сохранён: {log_path}", "success")
        except OSError as exc:
            self._append_log(f"Не удалось сохранить журнал: {exc}", "error")

    def install_toolchain(self) -> None:
        """Install the compiler/SDK for the selected source language after explicit consent."""
        if self.is_building:
            return
        if os.name != "nt":
            messagebox.showerror("Только Windows", "Автоматическая установка Windows-компиляторов доступна в Windows 10/11.")
            return
        source_text = self.source_var.get().strip().strip('"')
        source = Path(source_text).expanduser() if source_text else None
        language = detect_language(source) if source and source.is_file() else None
        if not language:
            messagebox.showerror("Сначала выберите исходник", "Сначала выберите файл проекта или исходный файл.")
            return
        if language == "Python":
            messagebox.showinfo(
                "Python-компоненты",
                "Для Python нажмите видимую кнопку «Установить компоненты» рядом с выбранным интерпретатором. "
                "Она установит PyInstaller и Pillow.",
            )
            return
        target = TARGETS.get(self.target_var.get(), "x64")
        needs_resources = bool(
            self.asset_paths
            or self.use_icon_var.get()
            or self.require_admin_var.get()
            or self.version_info_var.get()
        )
        assembler = self.assembler_var.get()
        try:
            steps, note = toolchain_install_plan(language, target, assembler, needs_resources=needs_resources)
            packages = msys2_packages_for_toolchain(language, target, assembler, needs_resources=needs_resources)
        except ValueError as exc:
            messagebox.showerror("Установка компонентов", str(exc))
            return
        if not resolve_executable("winget"):
            prompt = (
                "Для автоматической загрузки компиляторов нужен Windows Package Manager (winget).\n\n"
                "Открыть страницу App Installer в Microsoft Store? После установки закройте и снова откройте PyCharm."
            )
            if messagebox.askyesno("Нужно установить App Installer", prompt):
                try:
                    os.startfile("ms-windows-store://pdp/?ProductId=9NBLGGH4NNS1")
                except OSError as exc:
                    messagebox.showerror(
                        "Не удалось открыть Microsoft Store",
                        f"Откройте Microsoft Store вручную и найдите App Installer.\n\n{exc}",
                    )
            return
        plan_lines = [f"• {label}" for label, _command in steps]
        if packages:
            plan_lines.append("• Пакеты MSYS2: " + ", ".join(packages))
        if language == "Rust":
            plan_lines.append(f"• Rust target: {RUST_TARGET[target]}")
        plan_text = "\n".join(plan_lines)
        if not messagebox.askyesno(
            "Установить компилятор автоматически",
            f"Builder подготовит инструменты для {language} · Windows {target}:\n\n{plan_text}\n\n"
            f"{note}\n\nПакеты устанавливаются из официальных источников через winget/MSYS2. Продолжить?",
        ):
            return
        self._begin_busy("Устанавливаем компилятор и SDK…")
        self._queue_log(f"Подготовка инструментария: {language} · Windows {target}")
        threading.Thread(
            target=self._install_toolchain_worker,
            args=(language, target, assembler, needs_resources),
            daemon=True,
        ).start()

    def _install_toolchain_worker(self, language: str, target: str, assembler: str, needs_resources: bool = False) -> None:
        try:
            winget = resolve_executable("winget")
            if not winget:
                raise RuntimeError(
                    "Windows Package Manager (winget) не найден. Установите App Installer из Microsoft Store, "
                    "перезапустите PyCharm и повторите установку."
                )
            self._queue_log("Обновление каталога WinGet перед загрузкой компилятора…")
            try:
                self._run_streaming([winget, "source", "update"], cwd=Path.home(), env=os.environ.copy())
            except RuntimeError as exc:
                # A stale/unreachable source should be visible, but an installed package
                # may still be available locally or from the already configured source.
                self._queue_log(f"Не удалось обновить каталог WinGet; пробую продолжить: {exc}", "warning")

            steps, _note = toolchain_install_plan(language, target, assembler, needs_resources=needs_resources)
            for label, command in steps:
                self._queue_log(f"Установка: {label}")
                self._run_streaming(command, cwd=Path.home(), env=os.environ.copy())

            packages = msys2_packages_for_toolchain(language, target, assembler, needs_resources=needs_resources)
            if packages:
                root = find_msys2_root()
                if not root:
                    raise RuntimeError(
                        "MSYS2 установился, но bash.exe не найден. Обычно он должен находиться в C:/msys64/usr/bin. "
                        "Проверьте папку установки MSYS2, затем повторите установку компонентов."
                    )
                bash = root / "usr" / "bin" / "bash.exe"
                pacman_commands = msys2_pacman_commands(packages)
                self._queue_log("Обновление MSYS2 перед установкой выбранного toolchain…")
                # MSYS2 can close its own processes while replacing core packages.
                # Run a second full update in a fresh bash process, then install tools.
                first_update_error: Exception | None = None
                try:
                    self._run_streaming([str(bash), "-lc", pacman_commands[0]], cwd=root, env=os.environ.copy())
                except RuntimeError as exc:
                    first_update_error = exc
                    self._queue_log(
                        "Первый процесс обновления MSYS2 завершился. Это возможно при обновлении core-пакетов; "
                        "запускаем обновление повторно в новом процессе…", "warning"
                    )
                try:
                    self._run_streaming([str(bash), "-lc", pacman_commands[1]], cwd=root, env=os.environ.copy())
                except RuntimeError as second_update_error:
                    detail = f" Первая попытка: {first_update_error}." if first_update_error else ""
                    raise RuntimeError(f"Не удалось обновить MSYS2.{detail} Повторная попытка: {second_update_error}") from second_update_error
                self._queue_log("Установка целевого компилятора/linker/binutils: " + ", ".join(packages))
                self._run_streaming([str(bash), "-lc", pacman_commands[2]], cwd=root, env=os.environ.copy())

            if language == "Rust":
                refresh_known_tool_paths(target)
                rustup = resolve_executable("rustup")
                if not rustup:
                    raise RuntimeError("Rustup установлен, но rustup.exe не найден в PATH. Перезапустите Builder и повторите установку.")
                rust_target = RUST_TARGET[target]
                self._queue_log(f"Установка Rust target: {rust_target}")
                self._run_streaming([rustup, "target", "add", rust_target], cwd=Path.home(), env=os.environ.copy())

            refresh_known_tool_paths(target)
            # Do not report success merely because the package manager returned 0.
            # Verify that the exact compiler/SDK required for this language and RID
            # can now be found before enabling the build button again.
            missing = toolchain_missing_reason(
                language, target, assembler,
                compiler_override="",
                needs_resources=needs_resources,
            )
            if missing:
                raise RuntimeError(
                    "Установщик завершился, но проверка компилятора не пройдена.\n\n"
                    + missing
                    + "\n\nЕсли установщик просил перезагрузку или обновить PATH, перезапустите PyCharm и нажмите «Проверить инструменты»."
                )
            self._queue_log(f"Проверка комплекта {language} · Windows {target}: успешно.", "success")
            self.events.put(("toolchain_installed", language, target))
        except BuildCancelled:
            self.events.put(("finished", False, None, True, None))
        except Exception as exc:
            self.events.put(("toolchain_install_failed", str(exc)))

    def check_tools(self) -> None:
        if self.is_building:
            return
        self._begin_busy("Проверяем компиляторы и SDK…")
        self._queue_log("Проверка доступных инструментов сборки…")
        python_value = self.python_var.get()
        compiler_value = self.compiler_var.get()
        threading.Thread(target=self._check_tools_worker, args=(python_value, compiler_value), daemon=True).start()

    def _check_tools_worker(self, python_value: str = "", compiler_value: str = "") -> None:
        lines: list[str] = []
        if os.name != "nt":
            lines.append("! Сейчас запущена не Windows: сборка Windows EXE для Python и MSVC недоступна на этой ОС. Go cross-build может работать.")
        check_env = target_toolchain_path(os.environ.copy(), TARGETS.get(self.target_var.get(), "x64"))
        search_path = check_env.get("PATH")
        checks = [
            ("Python", resolve_executable(python_value, search_path=search_path)),
            ("C compiler", resolve_executable(compiler_value, search_path=search_path) if compiler_value.strip() else resolve_executable("gcc", search_path=search_path) or resolve_executable("clang", search_path=search_path) or resolve_executable("cl", search_path=search_path)),
            ("C++ compiler", resolve_executable("g++", search_path=search_path) or resolve_executable("clang++", search_path=search_path) or resolve_executable("cl", search_path=search_path)),
            ("Go SDK", resolve_executable("go", search_path=search_path)),
            ("Rust Cargo", resolve_executable("cargo", search_path=search_path)),
            ("Rust compiler", resolve_executable("rustc", search_path=search_path)),
            (".NET SDK", resolve_executable("dotnet", search_path=search_path)),
            ("NASM assembler", resolve_executable("nasm", search_path=search_path)),
            ("MASM x86", resolve_executable("ml", search_path=search_path)),
            ("MASM x64", resolve_executable("ml64", search_path=search_path)),
            ("ARMASM64", resolve_executable("armasm64", search_path=search_path)),
            ("GNU assembler x86", resolve_executable("i686-w64-mingw32-as", search_path=search_path)),
            ("GNU assembler x64", resolve_executable("x86_64-w64-mingw32-as", search_path=search_path)),
            ("GNU assembler ARM64", resolve_executable("aarch64-w64-mingw32-as", search_path=search_path)),
            ("MinGW linker x86", resolve_executable("i686-w64-mingw32-gcc", search_path=search_path)),
            ("MinGW linker x64", resolve_executable("x86_64-w64-mingw32-gcc", search_path=search_path)),
            ("MinGW linker ARM64", resolve_executable("aarch64-w64-mingw32-gcc", search_path=search_path)),
            ("Windows resource compiler (rc)", resolve_executable("rc", search_path=search_path)),
            ("GNU resource compiler (windres)", resolve_executable("windres", search_path=search_path)),
        ]
        for arch, executable_name in WINDRES_TRIPLETS.items():
            checks.append((f"windres для {arch}", resolve_executable(executable_name, search_path=search_path)))
        for label, executable in checks:
            if not executable:
                lines.append(f"✗ {label}: не найден")
                continue
            version_args = [executable, "--version"]
            if label == "Python":
                version_args = [executable, "--version"]
            elif label == ".NET SDK":
                version_args = [executable, "--version"]
            elif label == "Rust Cargo":
                version_args = [executable, "--version"]
            elif label == "Rust compiler":
                version_args = [executable, "--version"]
            elif label == "Go SDK":
                version_args = [executable, "version"]
            elif label.endswith("resource compiler (rc)"):
                version_args = [executable, "/?" ]
            elif label.endswith("resource compiler (windres)"):
                version_args = [executable, "--version"]
            try:
                result = run_capture(version_args, env=check_env, timeout=8)
            except (OSError, subprocess.TimeoutExpired) as exc:
                lines.append(f"! {label}: {exc}")
                continue
            version = (result.stdout or result.stderr).strip().splitlines()
            if result.returncode == 0 or version:
                suffix = f" — {version[0][:100]}" if version else ""
                lines.append(f"✓ {label}: {executable}{suffix}")
            else:
                lines.append(f"! {label}: найден, но не удалось получить версию")
        python_exe = resolve_executable(python_value, search_path=search_path)
        if python_exe:
            try:
                pyinstaller = run_capture([python_exe, "-m", "PyInstaller", "--version"], timeout=15)
                if pyinstaller.returncode == 0 and pyinstaller_version_supported(pyinstaller.stdout.strip()):
                    lines.append(f"✓ PyInstaller: {pyinstaller.stdout.strip()}")
                elif pyinstaller.returncode == 0:
                    lines.append(f"✗ PyInstaller {pyinstaller.stdout.strip()}: требуется версия 6.22.3–6.x (нажмите «Установить компоненты»).")
                else:
                    lines.append("✗ PyInstaller: не установлен для выбранного Python (нажмите «Установить компоненты»).")
            except (OSError, subprocess.TimeoutExpired) as exc:
                lines.append(f"! PyInstaller: {exc}")
        self.events.put(("tools_checked", lines))

    def prepare_python(self) -> None:
        if self.is_building:
            return
        python_exe = resolve_executable(self.python_var.get())
        if not python_exe:
            messagebox.showerror("Python не найден", "Укажите путь к python.exe.")
            return
        if not messagebox.askyesno(
            "Установить компонент Python-сборки",
            "Приложение установит PyInstaller и Pillow для выбранного Python. Сначала проверяется локальный кэш; если его нет или в нём не хватает пакетов, установщик скачает их из PyPI.\n\nПродолжить?",
        ):
            return
        self.current_output_path = None
        self._begin_busy("Установка компонентов Python…")
        self._queue_log(f"Установка PyInstaller и Pillow для: {python_exe}")
        threading.Thread(target=self._prepare_python_worker, args=(python_exe,), daemon=True).start()

    def remove_python_dependencies(self) -> None:
        if self.is_building:
            return
        python_exe = resolve_executable(self.python_var.get())
        if not python_exe:
            messagebox.showerror("Python не найден", "Укажите путь к python.exe.")
            return
        app_python = resolve_executable(sys.executable) if not getattr(sys, "frozen", False) else None
        extra_note = " Если приложение запущено из PyCharm на другом Python, Pillow также удалится из интерпретатора приложения." if app_python and not same_executable(app_python, python_exe) else ""
        if not messagebox.askyesno(
            "Удалить Python-компоненты",
            "Будут удалены PyInstaller, Pillow и pyinstaller-hooks-contrib из выбранного Python. Сам Python и другие пакеты не удаляются." + extra_note + "\n\nПродолжить?",
        ):
            return
        self._begin_busy("Удаление Python-компонентов…")
        self._queue_log(f"Удаление компонентов из: {python_exe}")
        threading.Thread(target=self._remove_python_dependencies_worker, args=(python_exe,), daemon=True).start()

    def _remove_python_dependencies_worker(self, python_exe: str) -> None:
        try:
            targets: list[tuple[str, list[str]]] = [
                (python_exe, ["PyInstaller", "Pillow", "pyinstaller-hooks-contrib"])
            ]
            app_python = resolve_executable(sys.executable) if not getattr(sys, "frozen", False) else None
            if app_python and not same_executable(app_python, python_exe):
                targets.append((app_python, ["Pillow"]))
            for interpreter, packages in targets:
                command = [interpreter, "-m", "pip", "uninstall", "-y", *packages]
                self._queue_log(f"Удаление {', '.join(packages)} из {interpreter}…")
                self._run_streaming(command, cwd=Path(__file__).resolve().parent, env=os.environ.copy())
            self.events.put(("dependency_removed", True, None))
        except Exception as exc:
            self.events.put(("dependency_removed", False, str(exc)))

    def _prepare_python_worker(self, python_exe: str) -> None:
        try:
            selected_arch, _selected_machine, selected_version = python_architecture(python_exe)
            if not python_version_supported(selected_version):
                raise RuntimeError(
                    f"Нужен CPython 3.10.1–3.15.x. Выбранный интерпретатор: {selected_version}. "
                    "Версия 3.10.0 не поддерживается используемой версией PyInstaller."
                )
            dependency_root = runtime_dependency_root(
                __file__,
                frozen=bool(getattr(sys, "frozen", False)),
                extraction_dir=getattr(sys, "_MEIPASS", None),
                executable=sys.executable,
            )
            install_targets: list[tuple[str, list[str], str]] = [
                (python_exe, [PYINSTALLER_REQUIREMENT, PILLOW_REQUIREMENT], "выбранного Python для сборки")
            ]
            app_python = resolve_executable(sys.executable) if not getattr(sys, "frozen", False) else None
            if app_python and not same_executable(app_python, python_exe):
                pillow_probe = run_capture([app_python, "-c", "import PIL; print(PIL.__version__)"], timeout=15)
                if pillow_probe.returncode == 0:
                    self._queue_log(f"Pillow уже доступен в Python приложения: {pillow_probe.stdout.strip()}")
                else:
                    self._queue_log("Для выбранного Python и Python, на котором запущен интерфейс, нужны отдельные установки Pillow.")
                    install_targets.append((app_python, [PILLOW_REQUIREMENT], "Python приложения / PyCharm"))
            elif getattr(sys, "frozen", False):
                self._queue_log("Приложение запущено как EXE: Pillow для встроенного конвертера должен быть включён при сборке самого Builder.")

            for interpreter, packages, purpose in install_targets:
                arch, _machine, version = python_architecture(interpreter)
                pip_probe = run_capture([interpreter, "-m", "pip", "--version"], timeout=15)
                if pip_probe.returncode != 0:
                    self._queue_log(f"pip отсутствует в {purpose}; восстанавливаю через ensurepip…", "warning")
                    self._run_streaming([interpreter, "-m", "ensurepip", "--upgrade"], cwd=dependency_root, env=os.environ.copy())
                commands = pip_install_plan(interpreter, packages, arch, version, dependency_root)
                last_error: Exception | None = None
                for index, command in enumerate(commands):
                    if index == 0 and "--no-index" in command:
                        self._queue_log(f"Установка {', '.join(packages)} из локального wheelhouse ({purpose})…")
                    elif index > 0:
                        self._queue_log(f"Локального кэша недостаточно ({purpose}); скачиваю пакеты из PyPI…")
                    try:
                        self._run_streaming(command, cwd=dependency_root, env=os.environ.copy())
                        break
                    except Exception as exc:
                        last_error = exc
                        if index == len(commands) - 1:
                            raise
                        self._queue_log(f"Офлайн-установка недоступна: {exc}", "warning")
                else:
                    raise RuntimeError(str(last_error or f"Не удалось установить компоненты для {purpose}."))
            self.events.put(("prepared",))
        except BuildCancelled:
            self.events.put(("finished", False, None, True, None))
        except Exception as exc:
            self.events.put(("finished", False, None, False, str(exc)))

    def _begin_busy(self, status: str) -> None:
        self.is_building = True
        self.cancel_event.clear()
        self.build_button.configure(state="disabled")
        self.cancel_button.configure(state="normal")
        self.python_prepare_button.configure(state="disabled")
        if hasattr(self, "python_remove_button"):
            self.python_remove_button.configure(state="disabled")
        if hasattr(self, "check_tools_button"):
            self.check_tools_button.configure(state="disabled")
        if hasattr(self, "install_toolchain_button"):
            self.install_toolchain_button.configure(state="disabled")
        self.status_var.set(status)
        self.progress.start(12)

    def start_build(self) -> None:
        if self.is_building:
            return
        source_text = self.source_var.get().strip().strip('"')
        source = Path(source_text).expanduser() if source_text else None
        if source is None or not source.is_file():
            messagebox.showerror("Исходный файл не выбран", "Выберите существующий исходный файл или файл проекта.")
            return
        language = detect_language(source)
        if language is None:
            messagebox.showerror("Формат не поддерживается", "Поддерживаются Python, C/C++, Go, Rust, C#/.NET, Visual Basic, F# и ASM.")
            return
        target = TARGETS.get(self.target_var.get())
        if not target:
            messagebox.showerror("Архитектура", "Выберите x86, x64 или ARM64.")
            return
        if language != "Python":
            needs_resources = bool(
                self.asset_paths
                or self.use_icon_var.get()
                or self.require_admin_var.get()
                or self.version_info_var.get()
            )
            missing_tool = toolchain_missing_reason(
                language, target, self.assembler_var.get(),
                compiler_override=self.compiler_var.get(),
                needs_resources=needs_resources,
            )
            if missing_tool:
                self._append_log(missing_tool, "warning")
                if os.name == "nt":
                    # Route the user directly into the one-click installer instead
                    # of letting a long build fail with a missing executable.
                    self.install_toolchain()
                else:
                    messagebox.showerror("Не найден компилятор", missing_tool + "\n\nАвтоматическая установка доступна только в Windows 10/11.")
                return
        output_text = self.output_dir_var.get().strip().strip('"')
        if not output_text:
            messagebox.showerror("Папка результата", "Выберите папку, в которую сохранить EXE.")
            return
        try:
            name = sanitize_exe_name(self.output_name_var.get() or suggested_output_name(source))
            if self.append_arch_var.get():
                name = sanitize_exe_name(f"{name}_{target}")
            if self.version_info_var.get():
                normalize_windows_version(self.file_version_var.get())
                normalize_windows_version(self.product_version_var.get())
            jobs = clamp_jobs(self.jobs_var.get())
            self.jobs_var.set(jobs)
        except ValueError as exc:
            messagebox.showerror("Параметры результата", str(exc))
            return
        output_dir = Path(output_text).expanduser()
        output = output_dir / f"{name}.exe"
        if language == "Python" and not messagebox.askyesno(
            "Подтвердите Python-сборку",
            "Для сборки нужен PyInstaller в выбранном интерпретаторе Python. "
            "Если он отсутствует, сборка остановится с подсказкой: установите компонент кнопкой «Установить компоненты» и повторите попытку. "
            "Pillow требуется только для конвертации изображений в ICO.\n\nПродолжить?",
        ):
            return
        companion_files = []
        if self.zip_output_var.get():
            companion_files.append(output.with_suffix(".zip"))
        if self.checksum_var.get():
            companion_files.append(Path(str(output) + ".sha256"))
        companion_files.append(asset_sidecar_directory(output))
        existing = [path for path in [output, *companion_files] if path.exists() or path.is_symlink()]
        if existing and not messagebox.askyesno(
            "Заменить существующие файлы?",
            "Будут заменены только после успешной сборки:\n\n" + "\n".join(str(path) for path in existing),
        ):
            return
        try:
            output_dir.mkdir(parents=True, exist_ok=True)
            if not output_dir.is_dir():
                raise OSError("Указанный путь не является папкой.")
        except OSError as exc:
            messagebox.showerror("Папка результата", str(exc))
            return

        config = {
            "source": source.resolve(),
            "language": language,
            "target": target,
            "output": output.resolve(),
            "python": self.python_var.get().strip(),
            "compiler": self.compiler_var.get().strip(),
            "assembler": self.assembler_var.get().strip() or "NASM",
            "extra_args": self.extra_args_var.get().strip(),
            "no_console": self.no_console_var.get(),
            "require_admin": self.require_admin_var.get(),
            "optimize": self.optimize_var.get(),
            "validate_arch": self.validate_arch_var.get(),
            "icon": Path(self.icon_var.get()) if self.use_icon_var.get() and self.icon_var.get().strip() else None,
            "jobs": jobs,
            "zip_output": self.zip_output_var.get(),
            "checksum": self.checksum_var.get(),
            "keep_build_files": self.keep_build_files_var.get(),
            "version_info": self.version_info_var.get(),
            "file_version": normalize_windows_version(self.file_version_var.get()) if self.version_info_var.get() else "1.0.0.0",
            "product_version": normalize_windows_version(self.product_version_var.get()) if self.version_info_var.get() else "1.0.0.0",
            "product_name": self.product_name_var.get().strip() or name,
            "company_name": self.company_name_var.get().strip(),
            "file_description": self.file_description_var.get().strip() or name,
            "copyright": self.copyright_var.get().strip(),
            "original_filename": output.name,
            "assets": list(self.asset_paths),
            "dotnet_mode": self.dotnet_mode_var.get(),
            "dotnet_trim": self.dotnet_trim_var.get(),
            "use_upx": self.upx_var.get(),
            "windows_compatibility": True,
        }
        if language in {"C#", "Visual Basic", "F#"} and self.dotnet_trim_var.get() and self.dotnet_mode_var.get().startswith("Компактный"):
            messagebox.showerror("Настройки размера .NET", "Trim доступен только для профиля «Автономный — включает .NET Runtime». Выберите этот профиль или отключите Trim.")
            return
        try:
            config["asset_entries"] = make_asset_entries(config["assets"])
        except (OSError, ValueError) as exc:
            messagebox.showerror("Вложения", str(exc))
            return
        if self.use_icon_var.get() and not config_icon_valid(config["icon"]):
            messagebox.showerror("Иконка не найдена", "Выбранная ICO-иконка недоступна. Выберите изображение ещё раз или отключите использование иконки.")
            return
        if self.require_admin_var.get() and os.name != "nt":
            messagebox.showerror("Параметр Windows", "Запрос прав администратора через UAC доступен при сборке Windows EXE на Windows.")
            return
        if self.require_admin_var.get() and not messagebox.askyesno(
            "Встроить запрос прав администратора?",
            "При каждом запуске готового EXE Windows будет показывать запрос UAC. "
            "После подтверждения приложение получит повышенные права. Включайте это только для программ, которым доверяете.\n\nПродолжить?",
        ):
            return
        self.current_output_path = output
        self.copy_button.configure(state="disabled")
        self.open_button.configure(state="disabled")
        self.copy_path_button.configure(state="disabled")
        self._begin_busy("Сборка выполняется…")
        if self.clear_log_before_build_var.get():
            self.log_text.configure(state="normal")
            self.log_text.delete("1.0", "end")
            self.log_text.configure(state="disabled")
        self._queue_log(f"Easy EXE Builder {APP_VERSION}")
        self._queue_log(f"Источник: {source}")
        self._queue_log(f"Тип: {language}")
        self._queue_log(f"Цель: Windows {target}")
        self._queue_log(f"Параллельных задач: {jobs}")
        self._queue_log(f"Результат: {output}")
        if self.zip_output_var.get():
            self._queue_log("Дополнительно: ZIP-пакет")
        if self.checksum_var.get():
            self._queue_log("Дополнительно: SHA-256")
        if config["asset_entries"]:
            sidecar_preview = asset_sidecar_directory(output)
            self._queue_log(
                f"Ресурсов: {len(config['asset_entries'])} · "
                f"{sum(item['size'] for item in config['asset_entries']) / (1024 * 1024):.2f} МБ"
            )
            self._queue_log(f"Ресурсы будут встроены в EXE и скопированы рядом: {sidecar_preview}")
            for index, item in enumerate(config["asset_entries"], start=101):
                self._queue_log(f"  Ресурс ID {index}: {item['name']}")
        if language in {"C#", "Visual Basic", "F#"}:
            self._queue_log(f"Профиль .NET: {config['dotnet_mode']}")
        if self.version_info_var.get():
            self._queue_log(f"Версия файла: {config['file_version']} · Продукт: {config['product_name']}")
        self._queue_log("=" * 64)
        threading.Thread(target=self._build_worker, args=(config,), daemon=True).start()

    def _build_worker(self, config: dict[str, Any]) -> None:
        staging_dir: Path | None = None
        final_path: Path = config["output"]
        try:
            staging_dir = Path(tempfile.mkdtemp(prefix=".easyexebuilder_", dir=str(final_path.parent)))
            staged_exe = staging_dir / final_path.name
            self._queue_log(f"Временная папка: {staging_dir}")
            if config.get("asset_entries"):
                config["asset_entries"] = snapshot_asset_entries(
                    config["asset_entries"], staging_dir / "asset_snapshots"
                )
                self._queue_log("Вложения зафиксированы во временной папке; встроенные и соседние копии будут идентичны.")
            language = config["language"]
            if language == "Python":
                self._build_python(config, staged_exe, staging_dir)
            elif language in {"C", "C++"}:
                self._build_cpp(config, staged_exe)
            elif language == "Go":
                self._build_go(config, staged_exe)
            elif language == "Rust":
                self._build_rust(config, staged_exe, staging_dir)
            elif language in {"C#", "Visual Basic", "F#"}:
                self._build_dotnet(config, staging_dir)
            elif language == "Assembler":
                self._build_assembler(config, staged_exe, staging_dir)
            else:
                raise RuntimeError("Для выбранного исходника не найден способ сборки.")

            if self.cancel_event.is_set():
                raise BuildCancelled()
            if language in {"C#", "Visual Basic", "F#"}:
                publish_dir = staging_dir / "publish"
                preferred_candidates = [
                    publish_dir / config["output"].name,
                    publish_dir / f"{config['source'].stem}.exe",
                ]
                candidates = list(publish_dir.glob("*.exe"))
                preferred = next((item for item in preferred_candidates if item.is_file()), None)
                if preferred:
                    staged_exe = preferred
                elif len(candidates) == 1:
                    staged_exe = candidates[0]
                else:
                    names = ", ".join(p.name for p in candidates[:8]) or "не найдено"
                    raise RuntimeError(f"Не удалось однозначно определить главный EXE .NET-проекта. Найдено: {names}")
            if not staged_exe.is_file() or staged_exe.stat().st_size == 0:
                raise RuntimeError("Компилятор завершился без ошибки, но готовый EXE не найден. Проверьте журнал и настройки проекта.")
            if config.get("validate_arch", True):
                validate_pe_architecture(staged_exe, config["target"])
                self._queue_log(f"Проверка EXE: PE-архитектура соответствует {config['target']}.", "success")
            if self.cancel_event.is_set():
                raise BuildCancelled()

            published_assets = publish_build_artifacts(staged_exe, final_path, config.get("asset_entries", []))
            self._queue_log(f"Готовый EXE сохранён: {final_path}", "success")
            if published_assets:
                self._queue_log(f"Соседние копии ресурсов сохранены: {published_assets}", "success")
                self._queue_log("Проверка: те же ресурсы включены внутрь EXE средствами выбранного сборщика.", "success")
            elif config.get("asset_entries"):
                raise RuntimeError("Не удалось опубликовать соседнюю папку ресурсов.")

            if config.get("zip_output"):
                try:
                    zip_path = create_exe_zip(final_path, final_path.with_suffix(".zip"))
                    self._queue_log(f"ZIP-пакет создан: {zip_path}", "success")
                except Exception as exc:
                    self._queue_log(f"Не удалось создать ZIP-пакет: {exc}", "error")

            if config.get("checksum"):
                try:
                    checksum_path = write_sha256_file(final_path)
                    self._queue_log(f"SHA-256 создан: {checksum_path}", "success")
                except Exception as exc:
                    self._queue_log(f"Не удалось создать SHA-256: {exc}", "error")

            self.events.put(("finished", True, str(final_path), False, None))
        except BuildCancelled:
            self.events.put(("finished", False, None, True, None))
        except Exception as exc:
            self._queue_log(str(exc), "error")
            self.events.put(("finished", False, None, False, str(exc)))
        finally:
            if staging_dir and staging_dir.exists():
                if config.get("keep_build_files"):
                    preserved = final_path.with_name(f"{final_path.stem}_build_files")
                    if preserved.exists():
                        stamp = __import__("datetime").datetime.now().strftime("%Y%m%d_%H%M%S")
                        preserved = final_path.with_name(f"{final_path.stem}_build_files_{stamp}_{os.getpid()}")
                    try:
                        staging_dir.rename(preserved)
                        self._queue_log(f"Временные файлы сохранены: {preserved}", "success")
                    except OSError as exc:
                        self._queue_log(f"Не удалось сохранить временные файлы: {exc}", "error")
                        shutil.rmtree(staging_dir, ignore_errors=True)
                else:
                    shutil.rmtree(staging_dir, ignore_errors=True)

    def _build_python(self, config: dict[str, Any], output: Path, staging_dir: Path) -> None:
        if os.name != "nt":
            raise RuntimeError("Сборка Windows EXE из Python-файла выполняется на Windows. Запустите Builder на компьютере с Windows.")
        python_exe = resolve_executable(config["python"])
        if not python_exe:
            raise RuntimeError("Python не найден. Укажите правильный путь к python.exe.")
        arch, machine, version = python_architecture(python_exe)
        self._queue_log(f"Python {version} · {machine} · {arch}")
        if not python_version_supported(version):
            raise RuntimeError(
                f"Для этой версии Python-сборщика нужен CPython 3.10.1–3.15.x. Найдено: {version}. "
                "Обновите выбранный интерпретатор Python."
            )
        if arch != config["target"]:
            raise RuntimeError(
                f"Выбран Python архитектуры {arch}, а нужна {config['target']}. "
                "PyInstaller собирает под архитектуру выбранного интерпретатора. "
                "Выберите Python нужной разрядности; переключение целевой архитектуры само по себе её не меняет. Для PyInstaller нужен CPython 3.10.1–3.15.x."
            )
        check = run_capture([python_exe, "-m", "PyInstaller", "--version"], timeout=30)
        if check.returncode != 0:
            raise RuntimeError("PyInstaller не установлен для выбранного Python. Нажмите «Установить компоненты» рядом с путём интерпретатора и повторите сборку.")
        installed_version = check.stdout.strip()
        if not pyinstaller_version_supported(installed_version):
            raise RuntimeError(
                f"Установлен PyInstaller {installed_version or 'неизвестной версии'}, а проекту нужна версия 6.22.3–6.x. "
                "Нажмите «Установить компоненты», чтобы обновить пакет."
            )
        self._queue_log(f"PyInstaller: {installed_version}")
        if config.get("use_upx"):
            if resolve_executable("upx"):
                self._queue_log("UPX найден: PyInstaller сможет сжимать совместимые бинарники.")
            else:
                self._queue_log("UPX не найден; сборка продолжится без UPX-сжатия.", "warning")

        manifest_file = staging_dir / "windows_compat.manifest"
        manifest_file.write_text(windows_manifest(bool(config.get("require_admin"))), encoding="utf-8")
        config["windows_manifest"] = manifest_file
        version_file: Path | None = None
        if config.get("version_info"):
            version_file = staging_dir / "pyinstaller_version_info.txt"
            version_file.write_text(pyinstaller_version_file(config), encoding="utf-8")

        command = build_pyinstaller_command(
            python_exe=python_exe,
            source=Path(config["source"]),
            output=output,
            staging_dir=staging_dir,
            config=config,
            version_file=version_file,
        )
        self._queue_log("Движок Python: PyInstaller · one-file EXE · ресурсы встраиваются в assets/ и отдельно копируются рядом с EXE.")
        self._run_streaming(command, cwd=config["source"].parent, env=os.environ.copy())

        built_exe = staging_dir / "pyinstaller_dist" / output.name
        if not built_exe.is_file():
            candidates = list((staging_dir / "pyinstaller_dist").glob("*.exe")) if (staging_dir / "pyinstaller_dist").is_dir() else []
            if len(candidates) == 1:
                built_exe = candidates[0]
            else:
                names = ", ".join(path.name for path in candidates[:8]) or "не найдено"
                raise RuntimeError(f"PyInstaller завершился, но ожидаемый EXE не найден в папке результата. Найдено: {names}")
        if built_exe.resolve() != output.resolve():
            shutil.copy2(built_exe, output)

    def _build_cpp(self, config: dict[str, Any], output: Path) -> None:
        source: Path = config["source"]
        target: str = config["target"]
        language = config.get("language", "C++")
        is_c_source = language == "C"
        requested = config.get("compiler", "").strip()
        default_name = default_c_family_compiler(language)
        env = target_toolchain_path(os.environ.copy(), target)
        explicit = bool(requested and Path(requested).name.lower() not in {"gcc", "gcc.exe", "g++", "g++.exe", "cl", "cl.exe"})

        compiler: str | None = None
        compiler_env = env
        compiler_kind = ""
        if explicit:
            compiler = resolve_executable(requested, search_path=env.get("PATH"))
            if not compiler:
                raise RuntimeError(f"Указанный компилятор не найден: {requested}")
        else:
            # Prefer a matching MinGW cross-compiler, then target-specific MSYS2 frontend,
            # then a generic compiler whose -dumpmachine is validated below.
            candidates = list(mingw_gcc_candidates(target, language))
            if requested and requested not in candidates:
                candidates.append(requested)
            for candidate in candidates:
                found = resolve_executable(candidate, search_path=env.get("PATH"))
                if not found:
                    continue
                probe = run_capture([found, "-dumpmachine"], env=env, timeout=10)
                machine = probe.stdout.strip()
                is_windows = any(token in machine.lower() for token in ("mingw", "windows", "win32", "msvc"))
                if is_windows and machine_arch(machine) == target:
                    compiler = found
                    compiler_kind = "gnu"
                    break
            if not compiler and os.name == "nt":
                try:
                    compiler_env = capture_msvc_environment(target, env)
                    compiler = shutil.which("cl.exe", path=env_value(compiler_env, "PATH"))
                    if compiler:
                        compiler_kind = "msvc"
                except RuntimeError as exc:
                    self._queue_log(f"MSVC не готов: {exc}", "warning")
            if not compiler:
                raise RuntimeError(
                    f"Не найден подходящий компилятор {language} для Windows {target}. "
                    "Нажмите «Скачать и установить компилятор…» — Builder установит MSYS2 и MinGW-w64 для выбранной архитектуры; "
                    "либо укажите путь к готовому Windows cross-compiler."
                )

        base = Path(compiler).name.lower()
        is_msvc = base in {"cl", "cl.exe", "clang-cl", "clang-cl.exe"} or compiler_kind == "msvc"
        is_clang = "clang" in base and not is_msvc
        extra = shlex.split(config["extra_args"], posix=(os.name != "nt")) if config["extra_args"] else []
        self._queue_log(f"Компилятор: {compiler}")
        if is_msvc:
            if compiler_env.get("VSCMD_ARG_TGT_ARCH", "").lower() != target:
                compiler_env = capture_msvc_environment(target, compiler_env)
                compiler = shutil.which("cl.exe", path=env_value(compiler_env, "PATH")) or compiler
            self._queue_log(f"MSVC environment: target {target}")
            resource_file = self._prepare_windows_resource(config, output.parent, msvc=True, env=compiler_env)
            args = [compiler, "/nologo"]
            if config.get("optimize", True):
                args.append("/O1")
            if not is_c_source:
                args.append("/EHsc")
            args.extend(extra)
            # MSVC resource files are linker inputs; place them after /link, not among source files.
            args.extend([str(source), f"/Fe:{output}", "/link"])
            args.append("/SUBSYSTEM:WINDOWS" if config.get("no_console") else "/SUBSYSTEM:CONSOLE")
            if resource_file:
                args.append(str(resource_file))
        elif is_clang or "gcc" in base or "g++" in base:
            if is_clang:
                probe = run_capture([compiler, "-dumpmachine"], env=env, timeout=10)
                machine = probe.stdout.strip()
                self._queue_log(f"Цель Clang: {machine or 'не определена'}")
                if machine_arch(machine) not in {target, None} and not any(tag in machine.lower() for tag in ("mingw", "windows")):
                    raise RuntimeError(f"Clang собран для {machine}, а требуется Windows {target}.")
                triple = CLANG_TARGET_GNU[target]
                args = [compiler, f"--target={triple}"]
                self._queue_log(f"Целевая платформа Clang: {triple}. Нужны Windows linker и системные библиотеки.")
            else:
                probe = run_capture([compiler, "-dumpmachine"], env=env, timeout=10)
                machine = probe.stdout.strip()
                self._queue_log(f"Цель компилятора: {machine or 'не определена'}")
                arch = machine_arch(machine)
                is_windows = any(token in machine.lower() for token in ("mingw", "windows", "win32", "msvc"))
                if not is_windows or arch != target:
                    raise RuntimeError(
                        f"Этот компилятор настроен на «{machine or 'неизвестную платформу'}», а нужна Windows {target}. "
                        "Установите компилятор для выбранной архитектуры или выберите правильный путь."
                    )
                args = [compiler]
            resource_file = self._prepare_windows_resource(config, output.parent, msvc=False, env=env)
            if config.get("optimize", True):
                args.extend(["-Os", "-s", "-ffunction-sections", "-fdata-sections", "-Wl,--gc-sections"])
            if not is_c_source:
                args.append("-std=c++17")
            args.extend(extra)
            if resource_file:
                args.append(str(resource_file))
            if config.get("no_console"):
                args.append("-mwindows")
            args.extend([str(source), "-o", str(output)])
        else:
            raise RuntimeError(f"Неподдерживаемый тип компилятора: {base}. Используйте GCC, G++, Clang или MSVC.")
        self._run_streaming(args, cwd=source.parent, env=compiler_env if is_msvc else env)

    def _prepare_windows_resource(
        self, config: dict[str, Any], staging_dir: Path, *, msvc: bool, env: dict[str, str] | None = None
    ) -> Path | None:
        icon_path: Path | None = config.get("icon")
        require_admin = bool(config.get("require_admin"))
        version_info = bool(config.get("version_info"))
        asset_entries = list(config.get("asset_entries", []))
        windows_compat = bool(config.get("windows_compatibility", True))
        # The Windows 10/11 compatibility manifest is optional; do not require a
        # resource compiler for a plain native build with no user-requested resources.
        needs_real_resources = bool(icon_path or require_admin or version_info or asset_entries)
        if not needs_real_resources:
            if windows_compat:
                self._queue_log("Стандартный Windows 10/11 manifest пропущен: нет иконки/ресурсов/UAC/версии, поэтому Windows SDK не требуется.", "warning")
            return None
        resource_env = env or os.environ.copy()
        if os.name != "nt" and msvc:
            raise RuntimeError("Для ресурсов MSVC нужен Windows SDK и Windows-среда. Для GNU/MinGW cross-build используйте windres.")
        staging_dir.mkdir(parents=True, exist_ok=True)
        manifest_path = staging_dir / "app.manifest"
        manifest_path.write_text(windows_manifest(require_admin), encoding="utf-8")
        rc_lines: list[str] = []
        if icon_path:
            escaped_icon = str(icon_path.resolve()).replace("\\", "/").replace('"', '\\"')
            rc_lines.append(f'IDI_APP ICON "{escaped_icon}"')
        if windows_compat or require_admin:
            escaped_manifest = str(manifest_path.resolve()).replace("\\", "/").replace('"', '\\"')
            rc_lines.append(f'1 24 "{escaped_manifest}"')
        if version_info:
            rc_lines.append(windows_version_info_resource(config))
        for index, asset in enumerate(asset_entries, start=101):
            escaped_asset = str(Path(asset["path"]).resolve()).replace("\\", "/").replace('"', '\\"')
            rc_lines.append(f'{index} RCDATA "{escaped_asset}"')
        rc_path = staging_dir / "app_resources.rc"
        rc_path.write_text("#pragma code_page(65001)\n" + "\n".join(rc_lines) + "\n", encoding="utf-8")

        if msvc:
            rc = resolve_executable("rc", search_path=env_value(resource_env, "PATH"))
            if not rc:
                raise RuntimeError("Для иконки/UAC с MSVC не найден rc.exe. Запустите Builder из Developer Command Prompt с Windows SDK.")
            output = staging_dir / "app_resources.res"
            self._run_streaming([rc, "/nologo", f"/fo{output}", str(rc_path)], cwd=staging_dir, env=resource_env)
        else:
            target = config["target"]
            prefixed = resolve_executable(WINDRES_TRIPLETS[target], search_path=env_value(resource_env, "PATH"))
            generic = resolve_executable("windres", search_path=env_value(resource_env, "PATH"))
            windres = prefixed or generic
            if not windres:
                if windows_compat and not (icon_path or require_admin or version_info or asset_entries):
                    self._queue_log("Предупреждение: windres не найден; стандартная совместимость Windows 10/11 остаётся, отдельный манифест не встроен.", "warning")
                    return None
                raise RuntimeError(
                    "Для встраивания иконки, UAC, версии или вложений нужен windres (GNU Binutils) "
                    f"или соответствующий {WINDRES_TRIPLETS[target]}. Установите ресурсный компилятор и повторите сборку."
                )
            if not prefixed:
                host = machine_arch(platform.machine())
                windres_parent = Path(windres).resolve().parent
                is_target_specific_msys2 = any(
                    os.path.normcase(str(windres_parent)) == os.path.normcase(str(folder.resolve()))
                    for folder in target_toolchain_directories(target)
                )
                if host != target and not is_target_specific_msys2:
                    raise RuntimeError(
                        f"Найден обычный windres для архитектуры хоста ({host or 'не определена'}), "
                        f"а собирается Windows {target}. Установите комплект MSYS2 для этой архитектуры "
                        "кнопкой «Скачать и установить компилятор…» и повторите сборку ресурсов."
                    )
            output = staging_dir / "app_resources.o"
            self._run_streaming([windres, "-i", str(rc_path), "-o", str(output)], cwd=staging_dir, env=resource_env)
        if not output.is_file() or output.stat().st_size == 0:
            raise RuntimeError("Компилятор ресурсов не создал файл с иконкой/манифестом.")
        self._queue_log(f"Windows resources embedded: {output.name}", "success")
        return output

    def _build_go(self, config: dict[str, Any], output: Path) -> None:
        env = target_toolchain_path(os.environ.copy(), config["target"])
        go_exe = resolve_executable("go", search_path=env_value(env, "PATH"))
        if not go_exe:
            raise RuntimeError("Go не найден. Нажмите «Установить компилятор для выбранного языка…», чтобы установить Go SDK, затем повторите сборку.")
        version = run_capture([go_exe, "version"], env=env, timeout=15)
        self._queue_log(version.stdout.strip() or "Go найден")
        source: Path = config["source"]
        module_file = source if source.name.lower() == "go.mod" else find_parent_file(source, "go.mod")
        if module_file:
            cwd = module_file.parent
            if source.name.lower() == "go.mod":
                package_arg = "."
            else:
                relative_package = source.parent.relative_to(cwd).as_posix()
                package_arg = "." if relative_package == "." else f"./{relative_package}"
        else:
            cwd = source.parent
            package_arg = "."
        goarch = GO_ARCH[config["target"]]
        env.update({"GOOS": "windows", "GOARCH": goarch, "CGO_ENABLED": "0"})
        if not module_file:
            env["GO111MODULE"] = "off"
        ldflags: list[str] = []
        if config.get("optimize", True):
            ldflags.extend(["-s", "-w"])
        if config.get("no_console"):
            ldflags.append("-H=windowsgui")
        command = [go_exe, "build", "-trimpath", "-p", str(config.get("jobs", 1))]
        if ldflags:
            command.append("-ldflags=" + " ".join(ldflags))
        command.extend(["-o", str(output), package_arg])
        resource_obj = self._prepare_windows_resource(config, output.parent, msvc=False, env=env)
        temporary_syso: Path | None = None
        try:
            if resource_obj:
                # Go includes .syso object resources located in the main package directory.
                suffix = "386" if goarch == "386" else goarch
                resource_package_dir = cwd if source.name.lower() == "go.mod" else source.parent
                temporary_syso = resource_package_dir / f"zz_easyexebuilder_{os.getpid()}_{threading.get_ident()}_windows_{suffix}.syso"
                shutil.copy2(resource_obj, temporary_syso)
            self._queue_log(f"Go target: GOOS=windows · GOARCH={goarch} · CGO_ENABLED=0")
            self._queue_log("Собирается пакет каталога целиком, чтобы включить остальные файлы этого пакета.")
            self._run_streaming(command, cwd=cwd, env=env)
        finally:
            if temporary_syso:
                temporary_syso.unlink(missing_ok=True)

    def _build_rust(self, config: dict[str, Any], output: Path, staging_dir: Path) -> None:
        source: Path = config["source"]
        target = RUST_TARGET[config["target"]]
        rust_env = target_toolchain_path(os.environ.copy(), config["target"])
        rust_env = capture_msvc_environment(config["target"], rust_env)
        resource_file = self._prepare_windows_resource(config, staging_dir, msvc=True, env=rust_env)
        cargo_flags: list[str] = []
        if config.get("optimize", True):
            cargo_flags.extend(["-C", "strip=symbols"])
        if config.get("no_console"):
            cargo_flags.extend(["-C", "link-arg=/SUBSYSTEM:WINDOWS"])
        if resource_file:
            cargo_flags.extend(["-C", f"link-arg={resource_file.as_posix()}"])
        if cargo_flags:
            encoded = [item for item in rust_env.get("CARGO_ENCODED_RUSTFLAGS", "").split("\x1f") if item]
            existing_rustflags = rust_env.get("RUSTFLAGS", "").strip()
            if existing_rustflags:
                try:
                    encoded.extend(shlex.split(existing_rustflags, posix=True))
                except ValueError as exc:
                    raise RuntimeError(f"Не удалось разобрать существующий RUSTFLAGS: {exc}") from exc
            encoded.extend(cargo_flags)
            rust_env["CARGO_ENCODED_RUSTFLAGS"] = "\x1f".join(encoded)
        if source.name.lower() == "cargo.toml":
            cargo = resolve_executable("cargo")
            if not cargo:
                raise RuntimeError("Cargo не найден. Нажмите «Установить компилятор для выбранного языка…», чтобы установить Rustup и MSVC Build Tools.")
            metadata = run_capture([cargo, "metadata", "--no-deps", "--format-version", "1", "--manifest-path", str(source)], cwd=source.parent, timeout=45)
            if metadata.returncode != 0:
                raise RuntimeError(clean_process_error(metadata) or "Не удалось прочитать Cargo.toml.")
            try:
                data = json.loads(metadata.stdout)
            except json.JSONDecodeError as exc:
                raise RuntimeError(f"Cargo вернул некорректные данные проекта: {exc}") from exc
            packages = data.get("packages", [])
            package = next((p for p in packages if Path(p.get("manifest_path", "")).resolve() == source.resolve()), None)
            if package is None:
                default_members = set(data.get("workspace_default_members", []))
                default_packages = [p for p in packages if p.get("id") in default_members]
                if len(default_packages) == 1:
                    package = default_packages[0]
                elif len(default_packages) > 1:
                    raise RuntimeError("В Cargo workspace несколько приложений. Выберите Cargo.toml конкретного приложения.")
            if package is None and len(packages) == 1:
                package = packages[0]
            if package is None:
                raise RuntimeError("В Cargo workspace несколько проектов. Выберите Cargo.toml конкретного приложения.")
            binary_targets = [item for item in package.get("targets", []) if "bin" in item.get("kind", [])]
            if not binary_targets:
                raise RuntimeError("В Cargo-проекте нет исполняемой цели [bin]. Добавьте binary target в Cargo.toml.")
            preferred = [item for item in binary_targets if item.get("name", "").lower() == config["output"].stem.lower()]
            if len(preferred) == 1:
                selected_binary = preferred[0]
            elif len(binary_targets) == 1:
                selected_binary = binary_targets[0]
            else:
                names = ", ".join(item.get("name", "?") for item in binary_targets)
                raise RuntimeError(f"В Cargo-проекте несколько исполняемых целей: {names}. Укажите в поле имени EXE имя одной из целей.")
            bin_name = selected_binary.get("name")
            package_name = package.get("name", "")
            self._queue_log(f"Rust / Cargo · target {target} · package {package_name} · binary {bin_name}")
            cargo_command = [cargo, "build", "--release", "-j", str(config.get("jobs", 1)), "--target", target,
                             "--manifest-path", str(source), "--package", package_name, "--bin", bin_name]
            if config.get("optimize", True):
                cargo_command.extend(["--config", 'profile.release.opt-level="z"', "--config", "profile.release.lto=true",
                                      "--config", "profile.release.codegen-units=1", "--config", 'profile.release.strip="symbols"'])
            self._run_streaming(
                cargo_command,
                cwd=source.parent,
                env=rust_env,
            )
            target_directory = Path(data.get("target_directory") or (source.parent / "target"))
            expected = target_directory / target / "release" / f"{bin_name}.exe"
            if not expected.is_file():
                raise RuntimeError(
                    f"Cargo не создал ожидаемый файл: {expected}. Убедитесь, что установлен Rust target {target} и linker."
                )
            shutil.copy2(expected, output)
        else:
            rustc = resolve_executable("rustc")
            if not rustc:
                raise RuntimeError("rustc не найден. Нажмите «Установить компилятор для выбранного языка…», чтобы установить Rustup и нужный target.")
            self._queue_log(f"rustc target: {target}")
            rustc_command = [rustc, "--edition=2021", "--target", target]
            if config.get("optimize", True):
                rustc_command.extend(["-C", "opt-level=z", "-C", "lto=fat", "-C", "codegen-units=1", "-C", "strip=symbols"])
            if config.get("no_console"):
                rustc_command.extend(["-C", "link-arg=/SUBSYSTEM:WINDOWS"])
            if resource_file:
                rustc_command.extend(["-C", f"link-arg={resource_file}"])
            rustc_command.extend(["-o", str(output), str(source)])
            self._run_streaming(rustc_command, cwd=source.parent, env=rust_env)

    def _build_dotnet(self, config: dict[str, Any], staging_dir: Path) -> None:
        dotnet = resolve_executable("dotnet", search_path=env_value(dict(os.environ), "PATH"))
        if not dotnet:
            raise RuntimeError(".NET SDK не найден. Нажмите «Установить компилятор для выбранного языка…» и установите .NET SDK, затем перезапустите Builder.")
        source: Path = config["source"]
        suffix = source.suffix.lower()
        if suffix in {".cs", ".vb", ".fs"}:
            sdk_result = run_capture([dotnet, "--list-sdks"], timeout=15)
            if sdk_result.returncode != 0:
                raise RuntimeError(clean_process_error(sdk_result) or "Не удалось определить установленный .NET SDK.")
            tfm = dotnet_target_framework(sdk_result.stdout)
            project_dir = staging_dir / "generated_project"
            project_ext = {".cs": ".csproj", ".vb": ".vbproj", ".fs": ".fsproj"}[suffix]
            project = generate_dotnet_project(
                source, project_dir / f"{config['output'].stem}{project_ext}",
                config["output"].stem, tfm, bool(config.get("no_console")),
            )
            self._queue_log(f"Создан временный .NET-проект: {project.name} · target {tfm}")
        else:
            project = source
            expected_project_ext = {"C#": ".csproj", "Visual Basic": ".vbproj", "F#": ".fsproj"}.get(config["language"])
            if project.suffix.lower() != expected_project_ext:
                raise RuntimeError(f"Для {config['language']} выберите корректный файл проекта {expected_project_ext} или исходник соответствующего языка.")
        rid = DOTNET_RID[config["target"]]
        publish_dir = staging_dir / "publish"
        publish_dir.mkdir(parents=True, exist_ok=True)
        self._queue_log(f".NET publish target: {rid}")
        self_contained = str(config.get("dotnet_mode", "Компактный — нужен .NET Runtime")).startswith("Автономный")
        command = [
            dotnet, "publish", str(project),
            "--configuration", "Release",
            "--runtime", rid,
            "--self-contained", "true" if self_contained else "false",
            f"-maxcpucount:{config.get('jobs', 1)}",
            "-p:PublishSingleFile=true",
            "-p:EnableCompressionInSingleFile=true",
            "--output", str(publish_dir),
        ]
        targets_file = create_dotnet_asset_targets(config.get("asset_entries", []), staging_dir / "EasyExeBuilder.Assets.targets")
        if targets_file:
            command.append(f"-p:CustomAfterMicrosoftCommonTargets={targets_file}")
        if config.get("no_console"):
            command.append("-p:OutputType=WinExe")
        if config.get("optimize", True):
            command.extend(["-p:DebugType=None", "-p:DebugSymbols=false", "-p:Optimize=true"])
        if config.get("dotnet_trim"):
            if not self_contained:
                raise RuntimeError("Оптимизация Trim для .NET включается только в профиле «Автономный — включает .NET Runtime». Выберите автономный профиль или отключите Trim.")
            command.extend(["-p:PublishTrimmed=true", "-p:TrimMode=link", "-p:EnableTrimAnalyzer=true"])
        if self_contained:
            command.append("-p:IncludeNativeLibrariesForSelfExtract=true")
        if config.get("icon"):
            command.append(f"-p:ApplicationIcon={config['icon']}")
        manifest = staging_dir / "app.manifest"
        manifest.write_text(windows_manifest(bool(config.get("require_admin"))), encoding="utf-8")
        command.append(f"-p:ApplicationManifest={manifest}")
        if config.get("version_info"):
            command.extend([
                f"-p:Version={config['product_version']}",
                f"-p:InformationalVersion={config['product_version']}",
                f"-p:AssemblyVersion={config['file_version']}",
                f"-p:FileVersion={config['file_version']}",
                f"-p:Product={config['product_name']}",
                f"-p:Description={config['file_description']}",
            ])
            if config.get("company_name"):
                command.append(f"-p:Company={config['company_name']}")
            if config.get("copyright"):
                command.append(f"-p:Copyright={config['copyright']}")
        self._run_streaming(command, cwd=project.parent, env=os.environ.copy())

    def _resolve_assembler_gcc(self, target: str, override: str = "", env: dict[str, str] | None = None) -> str:
        search_env = target_toolchain_path(env or os.environ.copy(), target)
        candidates = [override] if override else list(mingw_gcc_candidates(target, "C"))
        for candidate in candidates:
            executable = resolve_executable(candidate, search_path=search_env.get("PATH"))
            if not executable:
                continue
            probe = run_capture([executable, "-dumpmachine"], env=search_env, timeout=10)
            machine = probe.stdout.strip()
            arch = machine_arch(machine)
            is_windows = any(token in machine.lower() for token in ("mingw", "windows", "win32"))
            if arch == target and is_windows:
                return executable
            if override:
                raise RuntimeError(
                    f"Компоновщик «{candidate}» настроен на «{machine or 'неизвестную цель'}», "
                    f"а нужна Windows {target}. Укажите подходящий MinGW cross-compiler."
                )
        raise RuntimeError(
            f"Не найден Windows GCC-компоновщик для {target}. Установите {MINGW_PREFIX[target]}-gcc "
            "или укажите путь к подходящему cross-compiler в поле «Компоновщик GCC»."
        )

    def _build_assembler(self, config: dict[str, Any], output: Path, staging_dir: Path) -> None:
        source: Path = config["source"]
        target: str = config["target"]
        flavor = config.get("assembler", "NASM")
        obj = staging_dir / "program.obj"
        self._queue_log(f"Ассемблер: {flavor} · цель Windows {target}")
        asm_env = target_toolchain_path(os.environ.copy(), target)

        if flavor == "NASM":
            if target == "arm64":
                raise RuntimeError("NASM не поддерживает Windows ARM64. Для ARM64 выберите GNU GAS и используйте ARM64 GAS-синтаксис.")
            nasm = resolve_executable("nasm", search_path=env_value(asm_env, "PATH"))
            if not nasm:
                raise RuntimeError("NASM не найден. Нажмите «Скачать и установить компилятор…» или выберите уже установленный nasm.exe.")
            fmt = "win32" if target == "x86" else "win64"
            self._run_streaming([nasm, "-f", fmt, "-o", str(obj), str(source)], cwd=source.parent, env=asm_env)
            linker = self._resolve_assembler_gcc(target, config.get("compiler", ""), asm_env)
            self._queue_log(f"Компоновщик: {linker}")
            resource = self._prepare_windows_resource(config, staging_dir, msvc=False, env=asm_env)
            command = [linker]
            if config.get("optimize", True):
                command.extend(["-Os", "-s", "-ffunction-sections", "-fdata-sections", "-Wl,--gc-sections"])
            if config.get("no_console"):
                command.append("-mwindows")
            command.append(str(obj))
            if resource:
                command.append(str(resource))
            command.extend(["-o", str(output)])
            self._run_streaming(command, cwd=source.parent, env=asm_env)
            self._queue_log("NASM: исходник должен экспортировать main (консоль) или WinMain (GUI) для CRT MinGW.")
            return

        if flavor == "GNU GAS":
            linker = self._resolve_assembler_gcc(target, config.get("compiler", ""), asm_env)
            self._queue_log(f"GNU toolchain: {linker}")
            resource = self._prepare_windows_resource(config, staging_dir, msvc=False, env=asm_env)
            command = [linker, "-c", "-x", "assembler-with-cpp" if source.suffix == ".S" else "assembler", str(source), "-o", str(obj)]
            self._run_streaming(command, cwd=source.parent, env=asm_env)
            link_command = [linker]
            if config.get("optimize", True):
                link_command.extend(["-Os", "-s", "-ffunction-sections", "-fdata-sections", "-Wl,--gc-sections"])
            if config.get("no_console"):
                link_command.append("-mwindows")
            link_command.append(str(obj))
            if resource:
                link_command.append(str(resource))
            link_command.extend(["-o", str(output)])
            self._run_streaming(link_command, cwd=source.parent, env=asm_env)
            return

        if flavor == "ARMASM64":
            if target != "arm64":
                raise RuntimeError("ARMASM64 предназначен только для Windows ARM64. Для x86/x64 выберите NASM, GNU GAS или MASM.")
            if os.name != "nt":
                raise RuntimeError("ARMASM64 и MSVC linker доступны только в Windows. Запустите Builder на Windows.")
            msvc_env = capture_msvc_environment(target, asm_env)
            assembler = resolve_executable("armasm64.exe", search_path=env_value(msvc_env, "PATH"))
            linker_value = config.get("compiler", "").strip()
            if linker_value and Path(linker_value.strip('"')).name.lower() not in {"cl", "cl.exe", "link", "link.exe"}:
                raise RuntimeError("Для ARMASM64 нужен компоновщик MSVC. Очистите поле компоновщика или укажите cl.exe.")
            linker = resolve_executable("link.exe", search_path=env_value(msvc_env, "PATH"))
            if not assembler:
                raise RuntimeError("armasm64.exe не найден. Нажмите кнопку установки компилятора для ARM64 и установите MSVC ARM64 tools.")
            if not linker:
                raise RuntimeError("link.exe не найден в среде Visual Studio. Установите C++ Build Tools.")
            resource = self._prepare_windows_resource(config, staging_dir, msvc=True, env=msvc_env)
            self._run_streaming([assembler, "-nologo", "-o", str(obj), str(source)], cwd=source.parent, env=msvc_env)
            link_args = [linker, "/NOLOGO", str(obj), f"/OUT:{output}", "/MACHINE:ARM64",
                         "/SUBSYSTEM:WINDOWS" if config.get("no_console") else "/SUBSYSTEM:CONSOLE"]
            if config.get("optimize", True):
                link_args.append("/OPT:REF")
            if resource:
                link_args.append(str(resource))
            self._run_streaming(link_args, cwd=source.parent, env=msvc_env)
            return

        if flavor == "MASM":
            if os.name != "nt":
                raise RuntimeError("MASM доступен только в Windows. Builder автоматически подключает среду Visual Studio; установите Build Tools кнопкой «Скачать и установить компилятор…».")
            if target == "arm64":
                raise RuntimeError("В этой версии поддержка MASM включена для x86 и x64. Для ARM64 используйте GNU GAS.")
            msvc_env = capture_msvc_environment(target, asm_env)
            assembler_name = "ml.exe" if target == "x86" else "ml64.exe"
            assembler = resolve_executable(assembler_name, search_path=env_value(msvc_env, "PATH"))
            linker_value = config.get("compiler", "").strip()
            if linker_value and Path(linker_value.strip('"')).name.lower() not in {"cl", "cl.exe"}:
                raise RuntimeError("Для MASM нужен компоновщик MSVC cl.exe. Очистите поле компоновщика или укажите cl.exe.")
            linker = resolve_executable(linker_value or "cl.exe", search_path=env_value(msvc_env, "PATH"))
            if not assembler:
                raise RuntimeError(f"{assembler_name} не найден. Установите компонент MSVC MASM через «Установить компилятор».")
            if not linker:
                raise RuntimeError("cl.exe не найден в среде Visual Studio. Установите C++ Build Tools.")
            resource = self._prepare_windows_resource(config, staging_dir, msvc=True, env=msvc_env)
            asm_args = [assembler, "/nologo", "/c"]
            if target == "x86":
                asm_args.append("/coff")
            asm_args.extend([f"/Fo{obj}", str(source)])
            self._run_streaming(asm_args, cwd=source.parent, env=msvc_env)
            link_args = [linker, "/nologo", str(obj), f"/Fe:{output}", "/link", "/SUBSYSTEM:WINDOWS" if config.get("no_console") else "/SUBSYSTEM:CONSOLE"]
            if config.get("optimize", True):
                link_args.append("/OPT:REF")
            if resource:
                link_args.append(str(resource))
            self._run_streaming(link_args, cwd=source.parent, env=msvc_env)
            return

        raise RuntimeError(f"Неизвестный ассемблер: {flavor}. Выберите NASM, GNU GAS или MASM.")

    def _run_streaming(self, command: list[str], cwd: Path, env: dict[str, str]) -> int:
        self._queue_log("$ " + subprocess.list2cmdline(command))
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        process = subprocess.Popen(
            command,
            cwd=str(cwd),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=creationflags,
        )
        with self.process_lock:
            self.active_process = process
        try:
            assert process.stdout is not None
            with process.stdout:
                for line in process.stdout:
                    if line:
                        self._queue_log(line.rstrip("\r\n"))
                    if self.cancel_event.is_set() and process.poll() is None:
                        self._terminate_process(process)
            return_code = process.wait()
        except Exception:
            if process.poll() is None:
                self._terminate_process(process)
            raise
        finally:
            with self.process_lock:
                if self.active_process is process:
                    self.active_process = None
        self._queue_log(f"Процесс завершился с кодом {return_code}.")
        if self.cancel_event.is_set():
            raise BuildCancelled()
        if return_code != 0:
            raise RuntimeError(f"Компилятор завершился с кодом {return_code}. Подробности смотрите в журнале выше.")
        return return_code

    @staticmethod
    def _terminate_process(process: subprocess.Popen[str]) -> None:
        try:
            process.terminate()
            process.wait(timeout=4)
        except (OSError, subprocess.TimeoutExpired):
            try:
                process.kill()
            except OSError:
                pass

    def cancel_build(self) -> None:
        if not self.is_building:
            return
        self.cancel_event.set()
        self.status_var.set("Отмена сборки…")
        with self.process_lock:
            process = self.active_process
        if process and process.poll() is None:
            self._terminate_process(process)

    def copy_output(self) -> None:
        source = self.last_output
        if not source or not source.is_file():
            messagebox.showerror("Файл не найден", "Сначала успешно соберите EXE.")
            self._disable_output_actions()
            return
        destination_dir = filedialog.askdirectory(title="Выберите папку, куда скопировать EXE и его ресурсы")
        if not destination_dir:
            return
        destination = Path(destination_dir) / source.name
        destination_assets = asset_sidecar_directory(destination)
        source_assets = asset_sidecar_directory(source)
        try:
            if source.resolve() == destination.resolve():
                messagebox.showinfo("Уже в этой папке", "EXE уже находится в выбранной папке.")
                return
            existing = [path for path in (destination, destination_assets) if path.exists() or path.is_symlink()]
            if existing and not messagebox.askyesno(
                "Заменить существующий комплект?",
                "Будут заменены после успешного копирования:\n\n" + "\n".join(str(path) for path in existing),
            ):
                return
            copy_exe_package(source, destination)
            self.status_var.set(f"Скопирован комплект: {destination}")
            extra = f"\nРесурсы: {destination_assets}" if source_assets.is_dir() else ""
            messagebox.showinfo("Комплект скопирован", f"EXE скопирован сюда:\n{destination}{extra}")
        except (OSError, ValueError, shutil.Error) as exc:
            messagebox.showerror("Не удалось скопировать комплект", str(exc))

    def open_output_folder(self) -> None:
        if not self.last_output or not self.last_output.is_file():
            messagebox.showerror("Файл не найден", "Сначала успешно соберите EXE.")
            self._disable_output_actions()
            return
        folder = self.last_output.parent
        try:
            if os.name == "nt":
                os.startfile(str(folder))  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(folder)])
            else:
                subprocess.Popen(["xdg-open", str(folder)])
        except (OSError, AttributeError) as exc:
            messagebox.showerror("Не удалось открыть папку", str(exc))

    def copy_output_path(self) -> None:
        if not self.last_output or not self.last_output.is_file():
            messagebox.showerror("Файл не найден", "Сначала успешно соберите EXE.")
            self._disable_output_actions()
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(str(self.last_output))
        self.status_var.set("Путь к EXE скопирован в буфер обмена")

    def _disable_output_actions(self) -> None:
        self.copy_button.configure(state="disabled")
        self.open_button.configure(state="disabled")
        self.copy_path_button.configure(state="disabled")
        self.last_output = None

    def _on_close(self) -> None:
        if self.is_building:
            if not messagebox.askyesno("Сборка выполняется", "Отменить сборку и закрыть приложение?"):
                return
            self.cancel_event.set()
            with self.process_lock:
                process = self.active_process
            if process and process.poll() is None:
                self._terminate_process(process)
        self._save_settings()
        self.root.destroy()


class BuildCancelled(Exception):
    pass


def main() -> None:
    root = tk.Tk()
    EasyExeBuilder(root)
    root.mainloop()


if __name__ == "__main__":
    main()
