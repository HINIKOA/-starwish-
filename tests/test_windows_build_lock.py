import hashlib
import io
import os
import struct
import subprocess
import tempfile
import unittest
import zipfile
from argparse import ArgumentParser, Namespace
from pathlib import Path
from unittest.mock import patch

from tests.windows_pe_fixture import pe_header_fixture
from tools import build_windows as build, windows_artifact, windows_build_output, windows_runtime_build, windows_source


class WindowsBuildLockTest(unittest.TestCase):
    def test_launcher_resource_versions_match_app(self):
        from app import __version__

        version = ",".join(__version__.split(".")) + ",0"
        for name in ("launcher.rc", "onefile.rc"):
            with self.subTest(name=name):
                resource = (build.ROOT / "tools" / "launcher" / name).read_text("utf-8")
                self.assertIn(f"FILEVERSION {version}", resource)
                self.assertIn(f"PRODUCTVERSION {version}", resource)
                self.assertIn(f'VALUE "FileVersion", "{__version__}"', resource)
                self.assertIn(f'VALUE "ProductVersion", "{__version__}"', resource)

    def test_launcher_failure_preserves_old_executable_and_cleans_stage(self):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory)
            exe = out / f"{build.APP_NAME}.exe"
            exe.write_bytes(b"MZ-old")

            def fail_after_partial_output(tool, *args, **kwargs):
                destination = args[args.index("-o") + 1]
                destination.write_bytes(b"partial")
                if tool == "fake-cc":
                    raise subprocess.CalledProcessError(1, tool)

            with patch.object(build, "sh", side_effect=fail_after_partial_output):
                with self.assertRaises(subprocess.CalledProcessError):
                    build.launcher(out, cc="fake-cc", windres="fake-windres")
            self.assertEqual(exe.read_bytes(), b"MZ-old")
            self.assertEqual(list(out.iterdir()), [exe])

    def test_onefile_stub_keeps_compiler_inputs_and_passes_only_completed_output(self):
        bundle = b"MZ-fixture-stub"
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory)
            dest = out / "bundle.exe"

            def build_fixture(tool, *args, **kwargs):
                args[args.index("-o") + 1].write_bytes(bundle)

            with patch.object(build, "sh", side_effect=build_fixture) as shell, \
                 patch.object(build, "pack_onefile", return_value=dest) as pack:
                self.assertEqual(build.onefile(out, dest, "fixture", cc="fake-cc", windres="fake-windres"), dest)

            pack.assert_called_once_with(out, dest, "fixture", bundle)
            link = shell.call_args.args
            self.assertTrue(any(isinstance(arg, Path) and arg.parts[-2:] == ("miniz", "miniz.c")
                                and str(arg).isascii() for arg in link))
            self.assertEqual(link[-2:], ("-lcomctl32", "-lshell32"))

    def test_launcher_builds_through_ascii_paths_for_unicode_destination(self):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "\u661f\u613f\u8bb0\u5fc6"
            out.mkdir()

            def build_fixture(_tool, *args, **kwargs):
                self.assertTrue(str(kwargs["cwd"]).isascii())
                self.assertTrue((kwargs["cwd"] / "../../assets/starwish.ico").is_file())
                for arg in args:
                    if isinstance(arg, Path):
                        self.assertTrue(str(arg).isascii())
                args[args.index("-o") + 1].write_bytes(b"MZ-fixture")

            with patch.object(build, "sh", side_effect=build_fixture):
                build.launcher(out, cc="fake-cc", windres="fake-windres")
            self.assertEqual((out / f"{build.APP_NAME}.exe").read_bytes(), b"MZ-fixture")

    def test_build_rejects_output_or_cache_inside_soul(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            soul = root / "soul"
            cases = ((soul / "out", root / "cache"), (root / "out", soul / "cache"))
            with patch.dict(os.environ, {"STARWISH_SOUL_DIR": str(soul)}):
                for out, cache in cases:
                    with self.subTest(out=out, cache=cache), self.assertRaises(SystemExit):
                        build._check_inputs(ArgumentParser(), Namespace(runtime_dir=None), out, cache, ())
            self.assertFalse(soul.exists())

    def test_build_rejects_a_cache_inside_copied_source(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "app").mkdir()
            with patch.object(build, "ROOT", root), patch.object(ArgumentParser, "error", side_effect=ValueError) as fail:
                with self.assertRaises(ValueError):
                    build._check_inputs(ArgumentParser(), Namespace(runtime_dir=None), root / "dist" / "portable",
                                        root / "app" / "cache", ())
            fail.assert_called_once_with("--cache must be outside source trees copied into the package")
            self.assertFalse((root / "app" / "cache").exists())

    def test_app_staging_refuses_link_to_outside_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            app = root / "app"
            app.mkdir()
            outside = root / "outside.txt"
            outside.write_text("not for release", "utf-8")
            try:
                (app / "linked.txt").symlink_to(outside)
            except (OSError, NotImplementedError):
                self.skipTest("Creating a symbolic link is not available")
            stage = root / "stage"
            stage.mkdir()
            with self.assertRaisesRegex(ValueError, "link or special file"):
                windows_source.copy_app(root, stage, (root / "model.onnx", root / "tokenizer.json"))
            self.assertFalse((stage / "app" / "linked.txt").exists())

    def test_user_docs_filter_developer_counts_and_filenames(self):
        text = "# User guide\n\nStart here.\n15/20 通过\nSee sample_test.py\n"
        self.assertEqual(windows_source._user_text(text), "# User guide\n\nStart here.\n")

    def test_failed_runtime_install_leaves_no_partial_destination(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cache = root / "cache"
            cache.mkdir()
            with zipfile.ZipFile(cache / windows_runtime_build.PY_ARCHIVE, "w") as archive:
                archive.writestr("python.exe", b"fixture")
            out = root / "output"
            with patch.object(windows_runtime_build, "fetch"), \
                 patch.object(build, "install_locked_runtime", side_effect=OSError("fixture install failure")):
                with self.assertRaises(OSError):
                    build.runtime(cache, out)
            self.assertFalse((out / "runtime").exists())
            self.assertEqual(list(out.iterdir()), [])

    def test_existing_runtime_is_rejected_before_download(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            original = root / "runtime" / "keep"
            original.parent.mkdir()
            original.write_bytes(b"existing")
            with patch.object(windows_runtime_build, "fetch") as fetch, self.assertRaises(SystemExit):
                build.runtime(root / "cache", root)
            fetch.assert_not_called()
            self.assertEqual(original.read_bytes(), b"existing")

    def test_output_promotion_restores_previous_batch_on_rename_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            portable, exe, manifest = root / "portable", root / "app.exe", root / "app.json"
            portable.mkdir()
            (portable / "marker").write_bytes(b"old folder")
            exe.write_bytes(b"old exe")
            manifest.write_bytes(b"old manifest")
            output = windows_build_output.BuildOutput(root, portable.name, (exe.name, manifest.name))
            complete = Path.rename
            with output as stage:
                staged_portable = stage / portable.name
                staged_portable.mkdir()
                (staged_portable / "marker").write_bytes(b"new folder")
                (stage / exe.name).write_bytes(b"new exe")
                staged_manifest = stage / manifest.name
                staged_manifest.write_bytes(b"new manifest")

                def fail_last(path, destination):
                    if path == staged_manifest and destination == manifest:
                        raise PermissionError("manifest busy")
                    return complete(path, destination)

                with patch.object(Path, "rename", fail_last), self.assertRaises(PermissionError):
                    output.promote()
            self.assertEqual((portable / "marker").read_bytes(), b"old folder")
            self.assertEqual(exe.read_bytes(), b"old exe")
            self.assertEqual(manifest.read_bytes(), b"old manifest")
            self.assertCountEqual(root.iterdir(), [portable, exe, manifest])

    def test_build_will_not_replace_portable_user_data(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            data = root / "portable" / "soul" / "config.json"
            data.parent.mkdir(parents=True)
            data.write_bytes(b"fixture")
            with self.assertRaises(ValueError):
                with windows_build_output.BuildOutput(root, "portable", ()):
                    self.fail("must reject before staging")
            self.assertEqual(data.read_bytes(), b"fixture")
            self.assertEqual(list(root.iterdir()), [root / "portable"])

    def test_failed_single_file_write_preserves_previous_artifact(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            stage = root / "stage"
            stage.mkdir()
            (stage / "readme.txt").write_text("fixture", encoding="utf-8")
            exe = root / "package.exe"
            exe.write_bytes(b"previous artifact")
            with patch.object(windows_artifact.shutil, "copyfileobj", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    build.pack_onefile(stage, exe, "1.2.3", b"MZ")
            self.assertEqual(exe.read_bytes(), b"previous artifact")
            self.assertCountEqual(root.iterdir(), [stage, exe])

    def test_failed_manifest_publish_keeps_previous_manifest(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            stage = root / "stage"
            stage.mkdir()
            exe = build.pack_onefile(stage, root / "package.exe", "1.2.3", pe_header_fixture())
            manifest = build.write_release_manifest(exe, "1.2.3")
            previous = manifest.read_bytes()
            with patch.object(Path, "replace", side_effect=PermissionError("destination busy")):
                with self.assertRaises(PermissionError):
                    build.write_release_manifest(exe, "1.2.3")
            self.assertEqual(manifest.read_bytes(), previous)
            self.assertCountEqual(root.iterdir(), [stage, exe, manifest])

    def test_reads_footer_before_terminal_certificate_and_alignment(self):
        artifact = windows_artifact
        tag = "1.2.3-abcdef1234"
        certificate_entry = struct.pack("<IHH", 16, 0x200, 2) + b"layout!!"
        for length in range(8, 16):
            stub, payload = pe_header_fixture(), b"x" * length
            footer = artifact.make_trailer(len(stub), len(payload), tag)
            end = len(stub) + len(payload) + len(footer)
            pad = b"\0" * (-end % 8)
            with self.subTest(padding=len(pad)):
                struct.pack_into("<II", stub, 88 + 112 + 4 * 8, end + len(pad), len(certificate_entry))
                result = artifact._trailer(io.BytesIO(stub + payload + footer + pad + certificate_entry))
                self.assertEqual((result["offset"], result["size"], result["footer_end"], result["tag"]),
                                 (len(stub), len(payload), end, tag))

    def test_rejects_damaged_certificate_or_nonadjacent_footer(self):
        artifact = windows_artifact
        stub = pe_header_fixture()
        payload = b"non-executable test payload"
        footer = artifact.make_trailer(len(stub), len(payload), "1.2.3-abcdef1234")
        end = len(stub) + len(payload) + len(footer)
        pad = b"\0" * (-end % 8)
        certificate = struct.pack("<IHH", 16, 0x200, 2) + b"layout!!"
        directory = 88 + 112 + 4 * 8
        struct.pack_into("<II", stub, directory, end + len(pad), len(certificate))
        body = stub + payload + footer
        cases = (body + pad + certificate[:-1],
                 body + b"x" + pad[1:] + certificate,
                 body + pad + struct.pack("<IHH", 24, 0x200, 2) + b"layout!!",
                 body + pad + certificate + b"extra bytes")
        for raw in cases:
            with self.subTest(length=len(raw)), self.assertRaises(ValueError):
                artifact._trailer(io.BytesIO(raw))

    def test_unsigned_footer_cannot_have_padding_or_overlap_a_pe_section(self):
        artifact = windows_artifact
        stub, payload = pe_header_fixture(), b"payload"
        footer = artifact.make_trailer(len(stub), len(payload), "1.2.3-abcdef1234")
        with self.assertRaises(ValueError):
            artifact._trailer(io.BytesIO(stub + payload + footer + b"\0"))
        struct.pack_into("<II", stub, 88 + 240 + 16, 1, len(stub))
        with self.assertRaises(ValueError):
            artifact._trailer(io.BytesIO(stub + payload + footer))

    def test_fetch_replaces_bad_cache_only_after_verifying_download(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            dest = root / "embed.zip"
            dest.write_bytes(b"truncated cache")
            expected = hashlib.sha256(b"known archive").hexdigest()
            with patch.object(windows_runtime_build.urllib.request, "urlopen",
                              side_effect=[io.BytesIO(b"bad mirror"), io.BytesIO(b"known archive")]) as opener:
                build.fetch(("https://a.invalid/z", "https://b.invalid/z"), dest, expected)
                self.assertEqual(opener.call_count, 2)
            self.assertEqual(dest.read_bytes(), b"known archive")
            self.assertEqual(list(root.iterdir()), [dest])
            with patch.object(windows_runtime_build.urllib.request, "urlopen") as opener:
                build.fetch(("https://a.invalid/z",), dest, expected)
                opener.assert_not_called()

    def test_pack_refuses_unlisted_document(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            stage = root / "stage"
            docs = stage / "docs"
            docs.mkdir(parents=True)
            (docs / "internal-report.md").write_text("fixture", encoding="utf-8")
            exe = root / "package.exe"
            with self.assertRaises(SystemExit):
                build.pack_onefile(stage, exe, "1.2.3", b"MZ")
            self.assertFalse(exe.exists())

    def test_invalid_downloaded_voice_model_blocks_packaging(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "sample.onnx"
            source.write_bytes(b"wrong model")
            with patch.object(build, "VOICE_SHA256", {source.name: hashlib.sha256(b"expected").hexdigest()}):
                with self.assertRaises(SystemExit):
                    build.voice_models(root / "app", (source,))

    def test_defaults_install_with_windows_lock_and_ignore_legacy_wheel_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cache, site = root / "cache", root / "runtime" / "Lib" / "site-packages"
            wheels = cache / "wheels"
            wheels.mkdir(parents=True)
            (wheels / "fastapi-0-old.whl").touch()
            (wheels / "pywebview-0-old.whl").touch()

            with patch.object(build.shutil, "which", return_value="uv"), patch.object(build, "sh") as install:
                build.install_locked_runtime(cache, site)

            install.assert_called_once()
            args = install.call_args.args
            self.assertEqual(args[args.index("--python-platform") + 1], "x86_64-pc-windows-msvc")
            self.assertEqual(args[args.index("--python-version") + 1], build.PY_VER)
            self.assertEqual(args[args.index("--target") + 1], site)
            self.assertIn("--require-hashes", args)
            self.assertEqual(args[args.index("-r") + 1], build.ROOT / "requirements-windows.lock")
            self.assertEqual(args[args.index("--constraints") + 1], build.ROOT / "requirements.lock")
            self.assertEqual(args[args.index("--build-constraints") + 1],
                             build.ROOT / "requirements-windows-build.lock")

    def test_does_not_install_over_existing_runtime_dependencies(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            site = root / "site-packages"
            site.mkdir()
            with patch.object(build.shutil, "which", return_value="uv"), patch.object(build, "sh") as install:
                with self.assertRaises(SystemExit):
                    build.install_locked_runtime(root / "cache", site)
            install.assert_not_called()
