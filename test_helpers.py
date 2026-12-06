from __future__ import annotations

import hashlib
import json
import os
import queue
import shutil
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock
import xml.etree.ElementTree as ET

import EasyExeBuilder as app


class LanguageDetectionTests(unittest.TestCase):
    def test_common_source_extensions(self):
        cases = {
            "main.py": "Python",
            "main.pyw": "Python",
            "main.c": "C",
            "main.cpp": "C++",
            "main.C": "C++",
            "main.cc": "C++",
            "main.cs": "C#",
            "project.csproj": "C#",
            "main.vb": "Visual Basic",
            "main.fs": "F#",
            "main.go": "Go",
            "go.mod": "Go",
            "main.rs": "Rust",
            "Cargo.toml": "Rust",
            "main.asm": "Assembler",
            "main.s": "Assembler",
            "main.S": "Assembler",
        }
        for name, expected in cases.items():
            with self.subTest(name=name):
                self.assertEqual(app.detect_language(Path(name)), expected)

    def test_unknown_extension(self):
        self.assertIsNone(app.detect_language(Path("readme.txt")))

    def test_c_and_cpp_default_compilers(self):
        self.assertEqual(app.default_c_family_compiler("C"), "gcc")
        self.assertEqual(app.default_c_family_compiler("C++"), "g++")
        with self.assertRaises(ValueError):
            app.default_c_family_compiler("Rust")


class SettingsTests(unittest.TestCase):
    def test_valid_object(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "settings.json"
            path.write_text('{"target":"Windows x64 · 64-bit"}', encoding="utf-8")
            self.assertEqual(app.read_settings_object(path)["target"], "Windows x64 · 64-bit")

    def test_non_object_json_resets_to_defaults(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "settings.json"
            for value in ("[]", "null", '"text"', "42"):
                path.write_text(value, encoding="utf-8")
                with self.subTest(value=value):
                    self.assertEqual(app.read_settings_object(path), {})

    def test_invalid_or_missing_settings_reset_to_defaults(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "settings.json"
            self.assertEqual(app.read_settings_object(path), {})
            path.write_text("{broken", encoding="utf-8")
            self.assertEqual(app.read_settings_object(path), {})


class AssetPackageTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def make_asset(self, name: str, data: bytes = b"asset-data") -> Path:
        path = self.root / name
        path.write_bytes(data)
        return path

    def test_asset_name_sanitizing_and_collisions(self):
        first = self.make_asset("CON.txt", b"one")
        second = self.make_asset("con.TXT", b"two")
        entries = app.make_asset_entries([first, second])
        names = [entry["name"] for entry in entries]
        self.assertEqual(names[0], "_CON.txt")
        self.assertEqual(names[1], "_con_2.TXT")
        self.assertEqual(len({name.casefold() for name in names}), 2)

    def test_empty_and_missing_assets_are_rejected(self):
        empty = self.make_asset("empty.bin", b"")
        with self.assertRaises(ValueError):
            app.make_asset_entries([empty])
        with self.assertRaises(FileNotFoundError):
            app.make_asset_entries([self.root / "missing.bin"])

    def test_sidecar_has_manifest_and_hashes(self):
        asset = self.make_asset("song.mp3", b"music-bytes")
        entries = app.make_asset_entries([asset])
        exe = self.root / "Player.exe"
        exe.write_bytes(b"MZ-fake-pe-for-publication-test")
        sidecar = app.prepare_asset_sidecar(entries, app.asset_sidecar_directory(exe))
        self.assertEqual((sidecar / "song.mp3").read_bytes(), b"music-bytes")
        manifest = json.loads((sidecar / "assets.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["format"], "EasyExeBuilder-assets-v1")
        self.assertEqual(manifest["files"][0]["resource_id"], 101)
        self.assertEqual(manifest["files"][0]["sha256"], hashlib.sha256(b"music-bytes").hexdigest())

    def test_snapshots_freeze_resources_for_embedding_and_sidecar(self):
        asset = self.make_asset("sound.bin", b"first-version")
        entries = app.make_asset_entries([asset])
        frozen = app.snapshot_asset_entries(entries, self.root / "snapshots")
        asset.write_bytes(b"changed-after-snapshot")
        exe = self.root / "Frozen.exe"
        exe.write_bytes(b"MZ")
        sidecar = app.prepare_asset_sidecar(frozen, app.asset_sidecar_directory(exe))
        self.assertEqual((frozen[0]["path"]).read_bytes(), b"first-version")
        self.assertEqual((sidecar / "sound.bin").read_bytes(), b"first-version")
        manifest = json.loads((sidecar / "assets.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["files"][0]["sha256"], frozen[0]["sha256"])

    def test_sidecar_rejects_windows_path_traversal(self):
        source = self.make_asset("safe.bin")
        destination = self.root / "bad_assets"
        with self.assertRaises(ValueError):
            app.prepare_asset_sidecar(
                [{"path": source, "name": r"..\\outside.txt", "size": source.stat().st_size}],
                destination,
            )
        self.assertFalse(destination.exists())

    def test_publish_and_copy_include_asset_folder(self):
        asset = self.make_asset("picture.png", b"image")
        entries = app.make_asset_entries([asset])
        staged = self.root / "staged.exe"
        staged.write_bytes(b"MZ-new-exe")
        final = self.root / "Release" / "Player.exe"
        sidecar = app.publish_build_artifacts(staged, final, entries)
        self.assertEqual(final.read_bytes(), b"MZ-new-exe")
        self.assertEqual((sidecar / "picture.png").read_bytes(), b"image")

        copied = self.root / "Copied" / "Player.exe"
        app.copy_exe_package(final, copied)
        self.assertEqual(copied.read_bytes(), final.read_bytes())
        self.assertEqual((app.asset_sidecar_directory(copied) / "picture.png").read_bytes(), b"image")
        self.assertTrue((app.asset_sidecar_directory(copied) / "assets.json").is_file())

    def test_publish_without_assets_removes_stale_sidecar(self):
        final = self.root / "Release" / "Program.exe"
        final.parent.mkdir()
        final.write_bytes(b"MZ-old")
        sidecar = app.asset_sidecar_directory(final)
        sidecar.mkdir()
        (sidecar / "old.txt").write_text("old", encoding="utf-8")
        staged = self.root / "new.exe"
        staged.write_bytes(b"MZ-new")
        result = app.publish_build_artifacts(staged, final, [])
        self.assertIsNone(result)
        self.assertEqual(final.read_bytes(), b"MZ-new")
        self.assertFalse(sidecar.exists())

    def test_publish_rolls_back_old_exe_and_assets_on_commit_error(self):
        final = self.root / "Release" / "Program.exe"
        final.parent.mkdir()
        final.write_bytes(b"MZ-old-exe")
        sidecar = app.asset_sidecar_directory(final)
        sidecar.mkdir()
        (sidecar / "old.txt").write_text("old-resource", encoding="utf-8")
        asset = self.make_asset("new.txt", b"new-resource")
        entries = app.make_asset_entries([asset])
        staged = self.root / "new.exe"
        staged.write_bytes(b"MZ-new-exe")

        real_replace = os.replace
        def fail_final_exe_replace(src, dst):
            if Path(dst) == final and str(src).endswith(".building"):
                raise OSError("simulated publish failure")
            return real_replace(src, dst)

        with mock.patch.object(app.os, "replace", side_effect=fail_final_exe_replace):
            with self.assertRaises(OSError):
                app.publish_build_artifacts(staged, final, entries)
        self.assertEqual(final.read_bytes(), b"MZ-old-exe")
        self.assertEqual((sidecar / "old.txt").read_text(encoding="utf-8"), "old-resource")
        self.assertFalse((sidecar / "new.txt").exists())

    def test_zip_contains_exe_and_sidecar(self):
        exe = self.root / "Game.exe"
        exe.write_bytes(b"MZ-game")
        sidecar = app.asset_sidecar_directory(exe)
        sidecar.mkdir()
        (sidecar / "track.ogg").write_bytes(b"track")
        (sidecar / "assets.json").write_text('{"files":[]}', encoding="utf-8")
        archive_path = app.create_exe_zip(exe, self.root / "Game.zip")
        with zipfile.ZipFile(archive_path) as archive:
            self.assertEqual(
                set(archive.namelist()),
                {"Game.exe", "Game_assets/track.ogg", "Game_assets/assets.json"},
            )

    def test_sha256_contains_exe_and_all_sidecar_files(self):
        exe = self.root / "Player.exe"
        exe.write_bytes(b"MZ-player")
        sidecar = app.asset_sidecar_directory(exe)
        sidecar.mkdir()
        asset = sidecar / "music.wav"
        asset.write_bytes(b"music")
        manifest = sidecar / "assets.json"
        manifest.write_text("{}", encoding="utf-8")
        checksum = app.write_sha256_file(exe).read_text(encoding="ascii").splitlines()
        expected = {
            f"{hashlib.sha256(exe.read_bytes()).hexdigest()}  Player.exe",
            f"{hashlib.sha256(asset.read_bytes()).hexdigest()}  Player_assets/music.wav",
            f"{hashlib.sha256(manifest.read_bytes()).hexdigest()}  Player_assets/assets.json",
        }
        self.assertEqual(set(checksum), expected)

    def test_sha256_supports_unicode_resource_names(self):
        exe = self.root / "Player.exe"
        exe.write_bytes(b"MZ-player")
        sidecar = app.asset_sidecar_directory(exe)
        sidecar.mkdir()
        asset = sidecar / "музыка.mp3"
        asset.write_bytes("audio".encode("utf-8"))
        checksum_path = app.write_sha256_file(exe)
        content = checksum_path.read_text(encoding="utf-8")
        self.assertIn("Player_assets/музыка.mp3", content)
        self.assertIn(hashlib.sha256(asset.read_bytes()).hexdigest(), content)

    def test_sidecar_symlinks_are_rejected_when_supported(self):
        exe = self.root / "Test.exe"
        exe.write_bytes(b"MZ")
        sidecar = app.asset_sidecar_directory(exe)
        sidecar.mkdir()
        external = self.make_asset("external.txt", b"outside")
        link = sidecar / "link.txt"
        try:
            link.symlink_to(external)
        except (OSError, NotImplementedError):
            self.skipTest("Symlink creation is not permitted in this environment")
        with self.assertRaises(ValueError):
            app.create_exe_zip(exe, self.root / "bad.zip")
        with self.assertRaises(ValueError):
            app.write_sha256_file(exe)


class ToolchainInstallerWorkerTests(unittest.TestCase):
    def make_builder(self):
        builder = app.EasyExeBuilder.__new__(app.EasyExeBuilder)
        builder.events = queue.Queue()
        builder.log_messages = []
        builder._queue_log = lambda message, *_args, **_kwargs: builder.log_messages.append(str(message))
        builder.commands = []

        def run_streaming(command, cwd, env):
            builder.commands.append(list(command))
            return 0

        builder._run_streaming = run_streaming
        return builder

    def test_worker_updates_winget_then_installs_and_verifies_toolchain(self):
        builder = self.make_builder()
        with mock.patch.object(app, "resolve_executable", return_value="winget"), \
             mock.patch.object(app, "toolchain_install_plan", return_value=([("Go SDK", ["winget", "install", "GoLang.Go"])], "note")), \
             mock.patch.object(app, "msys2_packages_for_toolchain", return_value=[]), \
             mock.patch.object(app, "refresh_known_tool_paths") as refresh, \
             mock.patch.object(app, "toolchain_missing_reason", return_value=None) as verify:
            builder._install_toolchain_worker("Go", "x64", "NASM", False)

        self.assertEqual(builder.commands[0], ["winget", "source", "update"])
        self.assertEqual(builder.commands[1], ["winget", "install", "GoLang.Go"])
        refresh.assert_called_once_with("x64")
        verify.assert_called_once_with("Go", "x64", "NASM", compiler_override="", needs_resources=False)
        event = builder.events.get_nowait()
        self.assertEqual(event, ("toolchain_installed", "Go", "x64"))

    def test_worker_does_not_claim_success_when_post_install_verification_fails(self):
        builder = self.make_builder()
        with mock.patch.object(app, "resolve_executable", return_value="winget"), \
             mock.patch.object(app, "toolchain_install_plan", return_value=([("Go SDK", ["winget", "install", "GoLang.Go"])], "note")), \
             mock.patch.object(app, "msys2_packages_for_toolchain", return_value=[]), \
             mock.patch.object(app, "refresh_known_tool_paths"), \
             mock.patch.object(app, "toolchain_missing_reason", return_value="Go SDK не найден"):
            builder._install_toolchain_worker("Go", "x64", "NASM", False)

        event = builder.events.get_nowait()
        self.assertEqual(event[0], "toolchain_install_failed")
        self.assertIn("проверка компилятора не пройдена", event[1])



class ToolchainPreflightTests(unittest.TestCase):
    @staticmethod
    def make_script(path: Path, body: str) -> Path:
        path.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
        path.chmod(0o755)
        return path

    def test_missing_go_sdk_is_explained_before_build(self):
        with mock.patch.object(app, "resolve_executable", return_value=None):
            reason = app.toolchain_missing_reason("Go", "x64")
        self.assertIn("Go SDK не найден", reason)

    def test_cplusplus_windows_cross_compiler_passes_preflight(self):
        with tempfile.TemporaryDirectory() as temp:
            bindir = Path(temp)
            compiler = self.make_script(
                bindir / "x86_64-w64-mingw32-g++",
                "import sys\nif '-dumpmachine' in sys.argv: print('x86_64-w64-mingw32')\n",
            )
            with mock.patch.dict(os.environ, {"PATH": str(bindir) + os.pathsep + os.environ.get("PATH", "")}):
                reason = app.toolchain_missing_reason("C++", "x64")
            self.assertIsNone(reason)
            self.assertTrue(compiler.is_file())

    def test_triplet_gcc_custom_path_passes_preflight(self):
        with tempfile.TemporaryDirectory() as temp:
            bindir = Path(temp)
            compiler = self.make_script(
                bindir / "x86_64-w64-mingw32-g++.exe",
                "import sys\nif '-dumpmachine' in sys.argv: print('x86_64-w64-mingw32')\n",
            )
            with mock.patch.dict(os.environ, {"PATH": os.environ.get("PATH", "")}):
                reason = app.toolchain_missing_reason("C++", "x64", compiler_override=str(compiler))
            self.assertIsNone(reason)

    def test_dotnet_sdk_passes_preflight(self):
        with tempfile.TemporaryDirectory() as temp:
            bindir = Path(temp)
            self.make_script(
                bindir / "dotnet",
                "import sys\nif '--list-sdks' in sys.argv: print('10.0.100 [C:/dotnet/sdk]')\n",
            )
            with mock.patch.dict(os.environ, {"PATH": str(bindir) + os.pathsep + os.environ.get("PATH", "")}):
                reason = app.toolchain_missing_reason("C#", "x64")
            self.assertIsNone(reason)

    def test_missing_assembler_leads_to_installer_hint(self):
        with mock.patch.object(app, "resolve_executable", return_value=None):
            reason = app.toolchain_missing_reason("Assembler", "x64", "NASM")
        self.assertIn("NASM не найден", reason)


class CompilerHelperTests(unittest.TestCase):
    def test_pyinstaller_command_contains_embedded_data_and_manifest(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "main.py"
            source.write_text("print('ok')", encoding="utf-8")
            data = root / "sound.mp3"
            data.write_bytes(b"sound")
            manifest = root / "app.manifest"
            manifest.write_text("<assembly />", encoding="utf-8")
            command = app.build_pyinstaller_command(
                python_exe="python",
                source=source,
                output=root / "program.exe",
                staging_dir=root / "stage",
                config={"no_console": True, "windows_manifest": manifest,
                        "asset_entries": [{"path": data, "name": "sound.mp3"}]},
            )
            self.assertIn("--onefile", command)
            self.assertIn("--windowed", command)
            self.assertIn("--manifest", command)
            self.assertIn(f"{data.resolve()}:assets/sound.mp3", command)

    def test_dotnet_targets_are_valid_xml(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            asset = root / "sound & music.mp3"
            asset.write_bytes(b"music")
            entries = app.make_asset_entries([asset])
            target = app.create_dotnet_asset_targets(entries, root / "assets.targets")
            parsed = ET.parse(target)
            self.assertEqual(parsed.getroot().tag, "Project")
            self.assertIn("EmbeddedResource", target.read_text(encoding="utf-8"))

    def test_windows_manifest_is_valid_xml(self):
        root = ET.fromstring(app.windows_manifest(require_admin=True))
        self.assertTrue(root.tag.endswith("assembly"))
        self.assertIn("requireAdministrator", app.windows_manifest(require_admin=True))
        self.assertIn("asInvoker", app.windows_manifest(require_admin=False))

    def test_pe_architecture_validation(self):
        with tempfile.TemporaryDirectory() as temp:
            exe = Path(temp) / "x64.exe"
            data = bytearray(0x100)
            data[:2] = b"MZ"
            data[0x3C:0x40] = (0x80).to_bytes(4, "little")
            data[0x80:0x84] = b"PE\0\0"
            data[0x84:0x86] = (0x8664).to_bytes(2, "little")
            exe.write_bytes(data)
            self.assertEqual(app.read_pe_machine(exe), 0x8664)
            app.validate_pe_architecture(exe, "x64")
            with self.assertRaises(Exception):
                app.validate_pe_architecture(exe, "x86")

    def test_pyinstaller_python_version_range(self):
        self.assertTrue(app.python_version_supported("3.10.1"))
        self.assertTrue(app.python_version_supported("3.15.0"))
        self.assertFalse(app.python_version_supported("3.10.0"))
        self.assertFalse(app.python_version_supported("3.16.0"))


@unittest.skipUnless(shutil.which("go"), "Go SDK is not installed")
class GoCrossBuildTests(unittest.TestCase):
    def test_windows_x86_and_x64_real_pe_outputs(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "main.go"
            source.write_text('package main\nfunc main() {}\n', encoding="utf-8")
            for arch, goarch, machine in (("x86", "386", 0x014C), ("x64", "amd64", 0x8664)):
                with self.subTest(arch=arch):
                    output = root / f"hello-{arch}.exe"
                    env = os.environ.copy()
                    env.update({"GOOS": "windows", "GOARCH": goarch, "CGO_ENABLED": "0", "GO111MODULE": "off"})
                    result = subprocess.run(
                        [shutil.which("go"), "build", "-trimpath", "-o", str(output), str(source)],
                        cwd=root, env=env, capture_output=True, text=True, timeout=90,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
                    self.assertTrue(output.is_file())
                    self.assertGreater(output.stat().st_size, 0)
                    self.assertEqual(app.read_pe_machine(output), machine)
                    app.validate_pe_architecture(output, arch)


if __name__ == "__main__":
    unittest.main(verbosity=2)


class ToolchainInstallTests(unittest.TestCase):
    def test_msys2_packages_match_target_architecture(self):
        self.assertIn("mingw-w64-i686-gcc", app.msys2_packages_for_toolchain("C++", "x86"))
        self.assertIn("mingw-w64-ucrt-x86_64-gcc", app.msys2_packages_for_toolchain("C++", "x64"))
        # CLANGARM64 tools are native ARM64 executables; on an x64 build host
        # the app correctly selects the MSVC ARM64 cross toolchain instead.
        self.assertEqual(app.msys2_packages_for_toolchain("C++", "arm64"), [])
        with mock.patch.object(app, "host_architecture", return_value="arm64"):
            self.assertIn("mingw-w64-clang-aarch64-gcc", app.msys2_packages_for_toolchain("C++", "arm64"))


    def test_msys2_winget_command_uses_documented_noninteractive_setup(self):
        command = app.winget_install_command("MSYS2.MSYS2")
        # MSYS2 has a documented CLI mode, so use its command-line switches
        # instead of passing WinGet's generic silent installer flag.
        self.assertNotIn("--silent", command)
        self.assertIn("--override", command)
        override = command[command.index("--override") + 1]
        self.assertIn("in --confirm-command --accept-messages", override)
        self.assertIn("C:/msys64", override)

    def test_visual_studio_arm64_plan_requests_arm64_components(self):
        steps, _note = app.toolchain_install_plan("C++", "arm64")
        override = steps[0][1][steps[0][1].index("--override") + 1]
        self.assertIn("Microsoft.VisualStudio.Component.VC.Tools.ARM64", override)

    def test_msys2_updates_run_in_separate_processes_before_package_install(self):
        commands = app.msys2_pacman_commands(["mingw-w64-ucrt-x86_64-gcc"])
        self.assertEqual(commands[0], "pacman -Suy --noconfirm")
        self.assertEqual(commands[1], "pacman -Suy --noconfirm")
        self.assertIn("pacman -S --needed --noconfirm", commands[2])

    def test_go_installs_only_resource_binutils_when_needed(self):
        self.assertEqual(app.msys2_packages_for_toolchain("Go", "x64"), [])
        self.assertEqual(
            app.msys2_packages_for_toolchain("Go", "x64", needs_resources=True),
            ["mingw-w64-ucrt-x86_64-binutils"],
        )

    def test_cpp_install_plan_uses_msys2_not_full_visual_studio(self):
        steps, note = app.toolchain_install_plan("C++", "x64")
        package_ids = [command[command.index("--id") + 1] for _label, command in steps]
        self.assertEqual(package_ids, ["MSYS2.MSYS2"])
        self.assertIn("MinGW-w64", note)

    def test_install_plans_cover_go_dotnet_rust_and_assemblers(self):
        cases = [
            ("Go", "x64", "NASM", "GoLang.Go"),
            ("C#", "x64", "NASM", "Microsoft.DotNet.SDK.10"),
            ("Rust", "x64", "NASM", "Rustlang.Rustup"),
            ("Assembler", "x64", "NASM", "NASM.NASM"),
            ("Assembler", "x64", "MASM", "Microsoft.VisualStudio.BuildTools"),
        ]
        for language, target, assembler, expected_id in cases:
            with self.subTest(language=language, assembler=assembler):
                steps, _note = app.toolchain_install_plan(language, target, assembler)
                package_ids = [command[command.index("--id") + 1] for _label, command in steps]
                self.assertIn(expected_id, package_ids)

    def test_rust_plan_includes_visual_cpp_linker(self):
        steps, note = app.toolchain_install_plan("Rust", "arm64")
        package_ids = [command[command.index("--id") + 1] for _label, command in steps]
        self.assertIn("Rustlang.Rustup", package_ids)
        self.assertIn("Microsoft.VisualStudio.BuildTools", package_ids)
        self.assertIn("MSVC linker", note)

    def test_environment_merge_is_case_insensitive_for_path(self):
        merged = app.merge_environment(
            {"Path": r"C:\Windows\System32", "TEMP": r"C:\Temp"},
            {"PATH": r"C:\MSYS64\ucrt64\bin;C:\Windows\System32"},
        )
        path_keys = [key for key in merged if key.casefold() == "path"]
        self.assertEqual(len(path_keys), 1)
        self.assertIn("MSYS64", merged[path_keys[0]])
        self.assertEqual(merged["TEMP"], r"C:\Temp")

    def test_vcvarsall_arguments_are_valid(self):
        self.assertEqual(app.vcvarsall_argument("x86"), "x86")
        self.assertEqual(app.vcvarsall_argument("x64"), "amd64")
        self.assertEqual(app.vcvarsall_argument("arm64"), "amd64_arm64")


class BuilderIntegrationTests(unittest.TestCase):
    @staticmethod
    def make_pe(path: Path, machine: int) -> None:
        data = bytearray(512)
        data[:2] = b"MZ"
        data[0x3C:0x40] = (0x80).to_bytes(4, "little")
        data[0x80:0x84] = b"PE\0\0"
        data[0x84:0x86] = machine.to_bytes(2, "little")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    @staticmethod
    def make_executable(path: Path, text: str) -> Path:
        path.write_text("#!/usr/bin/env python3\n" + text, encoding="utf-8")
        path.chmod(0o755)
        return path

    def make_builder(self):
        builder = app.EasyExeBuilder.__new__(app.EasyExeBuilder)
        builder._queue_log = lambda *_args, **_kwargs: None

        def run_streaming(command, cwd, env):
            result = subprocess.run(command, cwd=str(cwd), env=env, capture_output=True, text=True)
            if result.returncode:
                raise RuntimeError(result.stderr or result.stdout or f"exit {result.returncode}")
            return result.returncode

        builder._run_streaming = run_streaming
        builder._prepare_windows_resource = lambda *_args, **_kwargs: None
        return builder

    def test_app_go_builder_really_produces_pe_x86_and_x64(self):
        if not shutil.which("go"):
            self.skipTest("Go SDK is not installed")
        builder = self.make_builder()
        for arch, machine in (("x86", 0x014C), ("x64", 0x8664)):
            with self.subTest(arch=arch), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                source = root / "main.go"
                source.write_text("package main\nfunc main() {}\n", encoding="utf-8")
                output = root / f"hello-{arch}.exe"
                builder._build_go(
                    {"source": source, "target": arch, "jobs": 1, "optimize": True, "no_console": False,
                     "asset_entries": [], "windows_compatibility": False},
                    output,
                )
                self.assertTrue(output.is_file())
                self.assertEqual(app.read_pe_machine(output), machine)
                app.validate_pe_architecture(output, arch)

    def test_cpp_builder_invokes_target_compiler_and_writes_exe(self):
        for arch, prefix, machine in (
            ("x86", "i686-w64-mingw32", 0x014C),
            ("x64", "x86_64-w64-mingw32", 0x8664),
        ):
            with self.subTest(arch=arch), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                bindir = root / "bin"
                bindir.mkdir()
                fake_compiler = self.make_executable(
                    bindir / f"{prefix}-g++",
                    "import os, pathlib, sys\n"
                    "if '-dumpmachine' in sys.argv:\n"
                    f" print('{prefix}')\n"
                    " raise SystemExit(0)\n"
                    "out = pathlib.Path(sys.argv[sys.argv.index('-o') + 1])\n"
                    f"machine = {machine}\n"
                    "data = bytearray(512); data[:2] = b'MZ'; data[0x3c:0x40] = (0x80).to_bytes(4, 'little'); data[0x80:0x84] = b'PE\\0\\0'; data[0x84:0x86] = machine.to_bytes(2, 'little')\n"
                    "out.write_bytes(data)\n",
                )
                source = root / "main.cpp"
                source.write_text("int main() { return 0; }", encoding="utf-8")
                output = root / "main.exe"
                builder = self.make_builder()
                with mock.patch.dict(os.environ, {"PATH": str(bindir) + os.pathsep + os.environ.get("PATH", "")}):
                    builder._build_cpp(
                        {"source": source, "target": arch, "language": "C++", "compiler": "g++",
                         "extra_args": "", "optimize": False, "no_console": False,
                         "asset_entries": [], "icon": None, "require_admin": False, "version_info": False,
                         "windows_compatibility": False},
                        output,
                    )
                self.assertTrue(fake_compiler.is_file())
                self.assertTrue(output.is_file())
                self.assertEqual(app.read_pe_machine(output), machine)

    def test_dotnet_builder_invokes_publish_for_selected_rid(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            bindir = root / "bin"
            bindir.mkdir()
            fake_dotnet = self.make_executable(
                bindir / "dotnet",
                "import json, pathlib, sys, os\n"
                "if sys.argv[1:] == ['--list-sdks']:\n"
                " print('10.0.100 [/fake/dotnet/sdk]'); raise SystemExit(0)\n"
                "if sys.argv[1] == 'publish':\n"
                " out = pathlib.Path(sys.argv[sys.argv.index('--output') + 1]); out.mkdir(parents=True, exist_ok=True)\n"
                " exe = out / 'Demo.exe'; data=bytearray(512); data[:2]=b'MZ'; data[0x3c:0x40]=(0x80).to_bytes(4,'little'); data[0x80:0x84]=b'PE\\0\\0'; data[0x84:0x86]=(0x8664).to_bytes(2,'little'); exe.write_bytes(data)\n"
                " pathlib.Path(os.environ['FAKE_DOTNET_ARGS']).write_text(json.dumps(sys.argv), encoding='utf-8')\n"
                " raise SystemExit(0)\n"
                "raise SystemExit(2)\n",
            )
            source = root / "Demo.cs"
            source.write_text("class Demo { static void Main() {} }", encoding="utf-8")
            staging = root / "stage"
            staging.mkdir()
            builder = self.make_builder()
            args_record = root / "args.json"
            with mock.patch.dict(os.environ, {"PATH": str(bindir) + os.pathsep + os.environ.get("PATH", ""), "FAKE_DOTNET_ARGS": str(args_record)}):
                builder._build_dotnet(
                    {"source": source, "target": "x64", "language": "C#", "output": root / "Demo.exe",
                     "output_name": "Demo", "jobs": 1, "dotnet_mode": "Компактный — нужен .NET Runtime",
                     "no_console": False, "optimize": True, "dotnet_trim": False, "version_info": False,
                     "require_admin": False, "asset_entries": []},
                    staging,
                )
            published = staging / "publish" / "Demo.exe"
            self.assertTrue(fake_dotnet.is_file())
            self.assertTrue(published.is_file())
            args = json.loads(args_record.read_text(encoding="utf-8"))
            self.assertIn("win-x64", args)
            self.assertIn("-p:PublishSingleFile=true", args)
            self.assertIn("-p:EnableCompressionInSingleFile=true", args)
            self.assertEqual(app.read_pe_machine(published), 0x8664)

    def test_target_specific_msys2_windres_is_not_rejected_as_host_tool(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            target_bin = root / "mingw32" / "bin"
            target_bin.mkdir(parents=True)
            windres = target_bin / "windres.exe"
            windres.write_text("placeholder", encoding="utf-8")
            builder = self.make_builder()
            with mock.patch.object(app, "target_toolchain_directories", return_value=[target_bin]), \
                 mock.patch.object(app, "resolve_executable", side_effect=lambda name, search_path=None: str(windres) if name == "windres" else None), \
                 mock.patch.object(app.platform, "machine", return_value="AMD64"):
                # The architecture guard is exercised by invoking the resource helper up to the mocked compiler call.
                called = {}
                builder._run_streaming = lambda command, cwd, env: (called.setdefault("command", command), Path(command[command.index("-o") + 1]).write_bytes(b"res"), 0)[-1]
                result = app.EasyExeBuilder._prepare_windows_resource(
                    builder,
                    {"target": "x86", "icon": None, "require_admin": True, "version_info": False,
                     "asset_entries": [], "windows_compatibility": False},
                    root / "resources", msvc=False, env={"PATH": str(target_bin)},
                )
                self.assertIsNotNone(result)
                self.assertTrue(result.is_file())


if __name__ == "__main__":
    unittest.main(verbosity=2)


class MoreCompilerPathTests(unittest.TestCase):
    @staticmethod
    def _minimal_pe(path: Path, machine: int) -> None:
        data = bytearray(512)
        data[:2] = b"MZ"
        data[0x3C:0x40] = (0x80).to_bytes(4, "little")
        data[0x80:0x84] = b"PE\0\0"
        data[0x84:0x86] = machine.to_bytes(2, "little")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    @staticmethod
    def _script(path: Path, body: str) -> Path:
        path.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
        path.chmod(0o755)
        return path

    @staticmethod
    def _builder():
        builder = app.EasyExeBuilder.__new__(app.EasyExeBuilder)
        builder._queue_log = lambda *_args, **_kwargs: None

        def run_streaming(command, cwd, env):
            result = subprocess.run(command, cwd=str(cwd), env=env, capture_output=True, text=True)
            if result.returncode:
                raise RuntimeError(result.stderr or result.stdout or f"exit {result.returncode}")
            return result.returncode

        builder._run_streaming = run_streaming
        builder._prepare_windows_resource = lambda *_args, **_kwargs: None
        return builder

    def test_nasm_assembler_frontend_and_linker_path(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            bindir = root / "bin"
            bindir.mkdir()
            self._script(
                bindir / "nasm",
                "import pathlib,sys\n"
                "out=pathlib.Path(sys.argv[sys.argv.index('-o')+1]); out.write_bytes(b'OBJ')\n",
            )
            linker = self._script(
                bindir / "x86_64-w64-mingw32-gcc",
                "import pathlib,sys\n"
                "if '-dumpmachine' in sys.argv: print('x86_64-w64-mingw32'); raise SystemExit(0)\n"
                "out=pathlib.Path(sys.argv[sys.argv.index('-o')+1]); data=bytearray(512); data[:2]=b'MZ'; data[0x3c:0x40]=(0x80).to_bytes(4,'little'); data[0x80:0x84]=b'PE\\0\\0'; data[0x84:0x86]=(0x8664).to_bytes(2,'little'); out.write_bytes(data)\n",
            )
            source = root / "main.asm"
            source.write_text("global main\nmain:\n ret\n", encoding="utf-8")
            output = root / "main.exe"
            staging = root / "stage"
            staging.mkdir()
            builder = self._builder()
            with mock.patch.dict(os.environ, {"PATH": str(bindir) + os.pathsep + os.environ.get("PATH", "")}):
                builder._build_assembler(
                    {"source": source, "target": "x64", "assembler": "NASM", "compiler": "",
                     "optimize": False, "no_console": False, "asset_entries": [], "icon": None,
                     "require_admin": False, "version_info": False, "windows_compatibility": False},
                    output, staging,
                )
            self.assertTrue(linker.is_file())
            self.assertTrue(output.is_file())
            app.validate_pe_architecture(output, "x64")

    def test_gas_assembler_frontend_assembles_then_links(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            bindir = root / "bin"
            bindir.mkdir()
            gcc = self._script(
                bindir / "x86_64-w64-mingw32-gcc",
                "import pathlib,sys\n"
                "if '-dumpmachine' in sys.argv: print('x86_64-w64-mingw32'); raise SystemExit(0)\n"
                "if '-c' in sys.argv: pathlib.Path(sys.argv[sys.argv.index('-o')+1]).write_bytes(b'OBJ'); raise SystemExit(0)\n"
                "out=pathlib.Path(sys.argv[sys.argv.index('-o')+1]); data=bytearray(512); data[:2]=b'MZ'; data[0x3c:0x40]=(0x80).to_bytes(4,'little'); data[0x80:0x84]=b'PE\\0\\0'; data[0x84:0x86]=(0x8664).to_bytes(2,'little'); out.write_bytes(data)\n",
            )
            source = root / "main.s"
            source.write_text(".globl main\nmain:\n ret\n", encoding="utf-8")
            output = root / "main.exe"
            staging = root / "stage"
            staging.mkdir()
            builder = self._builder()
            with mock.patch.dict(os.environ, {"PATH": str(bindir) + os.pathsep + os.environ.get("PATH", "")}):
                builder._build_assembler(
                    {"source": source, "target": "x64", "assembler": "GNU GAS", "compiler": "",
                     "optimize": False, "no_console": False, "asset_entries": [], "icon": None,
                     "require_admin": False, "version_info": False, "windows_compatibility": False},
                    output, staging,
                )
            self.assertTrue(gcc.is_file())
            self.assertTrue(output.is_file())
            app.validate_pe_architecture(output, "x64")

    def test_target_toolchain_path_prefers_matching_msys2_prefix(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            expected = root / "mingw32" / "bin"
            usr = root / "usr" / "bin"
            expected.mkdir(parents=True)
            usr.mkdir(parents=True)
            with mock.patch.object(app, "find_msys2_root", return_value=root):
                env = app.target_toolchain_path({"Path": "ORIGINAL"}, "x86")
            self.assertEqual(env["PATH"].split(os.pathsep)[:2], [str(expected), str(usr)])
            self.assertTrue(env["PATH"].endswith("ORIGINAL"))

    def test_installer_includes_ms2_for_go_only_when_resources_need_compiler(self):
        plain_steps, _ = app.toolchain_install_plan("Go", "x64", needs_resources=False)
        resources_steps, _ = app.toolchain_install_plan("Go", "x64", needs_resources=True)
        plain_ids = [cmd[cmd.index("--id") + 1] for _name, cmd in plain_steps]
        resource_ids = [cmd[cmd.index("--id") + 1] for _name, cmd in resources_steps]
        self.assertEqual(plain_ids, ["GoLang.Go"])
        self.assertEqual(resource_ids, ["GoLang.Go", "MSYS2.MSYS2"])
