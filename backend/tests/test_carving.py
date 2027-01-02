"""Carving security tests; optional end-to-end tests use the actual CLI binaries."""

from __future__ import annotations

import bz2
import gzip
import hashlib
import io
import json
import lzma
import os
import re
import shutil
import stat
import sys
import tarfile
import tempfile
import time
import unittest
import warnings
import zipfile
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from app.analyzers.base import AnalyzerContext
from app.analyzers.carving import (
    _LZMA_MEMLIMIT,
    Artifacts,
    Budget,
    CarvingAnalyzer,
    UnsafeCarving,
    binwalk_archive_offsets,
    inspect_foremost,
    is_valid_tar_header,
    parse_audit,
    parse_signatures,
    safe_member,
    validate_stream_magic,
    zip_ranges,
)
from app.analyzers.registry import get_default_registry, run_analyzer
from app.utils.runner import RunResult, run_tool

SAMPLES = Path(__file__).resolve().parents[2] / "samples"


def sample_fixtures(test: unittest.TestCase) -> dict[str, list[Path]]:
    """Require fixtures in both sample directories before running sample tests."""
    fixtures = {}
    for folder in ("zip", "appended-zip"):
        directory = SAMPLES / folder
        metadata = sorted(p for p in directory.glob("*.json") if p.is_file())
        test.assertTrue(metadata, f"No sample fixtures found in {directory}")
        fixtures[folder] = metadata
    return fixtures


def make_png() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), "#aaccff").save(buffer, "PNG")
    return buffer.getvalue()


def make_zip(entries: list[tuple[str | zipfile.ZipInfo, bytes]]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries:
            archive.writestr(name, data)
    return buffer.getvalue()


def make_tar(
    entries: list[tuple[str | tarfile.TarInfo, bytes]],
    *, fmt: int = tarfile.USTAR_FORMAT,
) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:", format=fmt) as archive:
        for entry, data in entries:
            if isinstance(entry, tarfile.TarInfo):
                info = entry
            else:
                info = tarfile.TarInfo(name=entry)
                info.size = len(data)
            if info.isfile():
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
            else:
                archive.addfile(info)
    return buffer.getvalue()


def audit_text(rows: list[tuple[str, int]]) -> str:
    text = "Num Name (bs=512) Size File Offset Comment\n"
    for i, (name, offset) in enumerate(rows):
        text += f"{i}: {name} 12 B {offset}\n"
    return text + f"\n{len(rows)} FILES EXTRACTED\n"


def success(stdout: str = "") -> RunResult:
    return RunResult(0, stdout, "", False, False)


class MockCommands:
    """Simulate precisely the runner protocol, not the actual CLI binaries."""

    def __init__(
        self, files: list[tuple[str, int, bytes]] | None = None,
        zip_offsets: list[int] | None = None,
        extra_signatures: list[tuple[int, str]] | None = None,
    ):
        self.files = files or []
        self.zip_offsets = zip_offsets
        self.extra_signatures = extra_signatures or []
        self.calls = []

    def __call__(self, argv, cwd, timeout, **kwargs):
        self.calls.append(argv)
        if argv[0] == "binwalk":
            self_data = Path(argv[1]).read_bytes()
            rows = ["DECIMAL HEXADECIMAL DESCRIPTION", "0 0x0 PNG image"]
            offsets = self.zip_offsets
            if offsets is None:
                offsets = [match.start() for match in re.finditer(rb"PK\x03\x04", self_data)]
            rows.extend(f"{offset} 0x{offset:X} Zip archive data" for offset in offsets)
            rows.extend(f"{offset} 0x{offset:X} {desc}" for offset, desc in self.extra_signatures)
            return success("\n".join(rows))
        if argv[0] != "prlimit" or "foremost" not in argv:
            raise AssertionError(f"Unexpected command {argv}")
        output = Path(argv[argv.index("-o") + 1])
        output.mkdir()
        # Foremost's audit-only mode names files by unpadded block offset.
        rows = [(name, offset) for name, offset, _ in self.files]
        if "-w" in argv:
            rows = [(f"{offset // 512}{Path(name).suffix}", offset) for name, offset in rows]
        (output / "audit.txt").write_text(audit_text(rows), encoding="utf-8")
        if "-w" not in argv:
            for name, _, data in self.files:
                file = output / "type" / name
                file.parent.mkdir(exist_ok=True)
                file.write_bytes(data)
        return success()


class CarvingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = self.root / "input.png"
        self.results = self.root / "results"

    def context(self, data: bytes, mime: str = "image/png") -> AnalyzerContext:
        self.source.write_bytes(data)
        return AnalyzerContext(self.source, self.results, mime)

    def run_mocked(self, data: bytes, commands: MockCommands | None = None):
        with patch("app.analyzers.carving.run_tool", side_effect=commands or MockCommands()):
            return CarvingAnalyzer().run(self.context(data))

    def assert_no_artifacts(self):
        self.assertFalse((self.results / "carving").exists())
        if self.results.exists():
            self.assertEqual(list(self.results.iterdir()), [])

    def test_discovery(self):
        self.assertIsInstance(get_default_registry().get("carving"), CarvingAnalyzer)

    def test_mime_mismatch_skips(self):
        ctx = self.context(make_png(), "text/plain")
        result = run_analyzer(CarvingAnalyzer(), ctx)
        self.assertEqual(result.status, "skipped")

    def test_clean_image_no_findings(self):
        result = self.run_mocked(make_png())
        self.assertEqual(result.status, "nothing")
        self.assertEqual(result.files, [])
        self.assert_no_artifacts()

    def test_signature_table_validates_offset_and_hex(self):
        self.assertEqual(
            parse_signatures("bad line\n12 0xC Zip archive data\n13 0xE Bad\n99 0x63 Past", 50),
            [{"offset": 12, "description": "Zip archive data"}],
        )

    def test_audit_parses_bytes_and_kilobytes(self):
        audit = self.root / "audit.txt"
        audit.write_text("0: 00000000.jpg 1 KB 0\n1: 00000001.zip 23 B 512\n2 FILES EXTRACTED\n")
        self.assertEqual(parse_audit(audit), [("00000000.jpg", 0), ("00000001.zip", 512)])

    def test_audit_incomplete_rejected(self):
        audit = self.root / "audit.txt"
        audit.write_text("0: 00000000.jpg 1 KB 0\n2 FILES EXTRACTED\n")
        with self.assertRaises(UnsafeCarving):
            parse_audit(audit)

    def test_preflight_colliding_names_allowed_but_final_duplicates_rejected(self):
        audit = self.root / "audit.txt"
        audit.write_text("0: 0.zip 12 B 10\n1: 0.zip 12 B 20\n2 FILES EXTRACTED\n")
        self.assertEqual(parse_audit(audit, preflight=True), [("0.zip", 10), ("0.zip", 20)])
        with self.assertRaises(UnsafeCarving):
            parse_audit(audit)

    def test_foremost_command_audit_then_bounded_carve(self):
        commands = MockCommands([("00000001.txt", 10, b"payload")])
        result = self.run_mocked(make_png(), commands)
        self.assertEqual(result.status, "found")
        self.assertEqual(len(commands.calls), 3)
        self.assertIn("-w", commands.calls[1])
        self.assertNotIn("-w", commands.calls[2])
        self.assertIn("-q", commands.calls[2])
        self.assertTrue(commands.calls[2][1].startswith("--fsize="))
        self.assertEqual((self.results / result.files[0]).read_bytes(), b"payload")

    def test_foremost_original_and_prefix_ignored(self):
        original = make_png()
        commands = MockCommands([("00000000.png", 0, original)])
        result = self.run_mocked(original + b"tail", commands)
        self.assertEqual(result.status, "nothing")
        self.assert_no_artifacts()

    def test_zip_carve_and_hash_metadata(self):
        zip_data = make_zip([("dir/flag.txt", b"TARTARUS{unit_test}")])
        result = self.run_mocked(make_png() + zip_data)
        self.assertEqual(result.status, "found")
        self.assertEqual(len(result.files), 2)
        for item in result.meta["files"]:
            path = self.results / item["path"]
            self.assertTrue(path.resolve().is_relative_to(self.results.resolve()))
            self.assertEqual(item["sha256"], hashlib.sha256(path.read_bytes()).hexdigest())
            self.assertEqual(item["size"], path.stat().st_size)
        self.assertIn(b"TARTARUS{unit_test}", [(self.results / p).read_bytes() for p in result.files])

    def test_duplicate_carve_keeps_both_tool_names(self):
        archive = make_zip([("flag.txt", b"unique")])
        data = make_png() + archive
        commands = MockCommands([("00000001.zip", len(make_png()), archive)])
        result = self.run_mocked(data, commands)
        self.assertEqual(result.status, "found")
        self.assertEqual(len(result.files), 2)
        raw = next(item for item in result.meta["files"] if item["name"].endswith(".zip"))
        self.assertEqual(set(raw["tools"]), {"foremost", "binwalk"})

    def test_multiple_zips_and_trailing_bytes(self):
        first = make_zip([("a.txt", b"one")])
        second = make_zip([("b.txt", b"two")])
        data = make_png() + first + b"between" + second + b"tail"
        self.assertEqual(len(list(zip_ranges(data))), 2)
        result = self.run_mocked(data)
        self.assertEqual(result.status, "found")
        self.assertEqual(len(result.files), 4)

    def test_append_mode_zip_recovers_exact_member_bytes(self):
        prefix = make_png()
        expected = b"append-mode flag"
        buffer = io.BytesIO(prefix)
        with zipfile.ZipFile(buffer, "a") as archive:
            archive.writestr("flag.txt", expected)
        data = buffer.getvalue()
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            self.assertEqual(archive.read("flag.txt"), expected)
        self.assertEqual(list(zip_ranges(data)), [(len(prefix), len(data))])
        result = self.run_mocked(data, MockCommands(zip_offsets=[len(prefix)]))
        self.assertEqual(result.status, "found", result.summary)
        self.assertIn(expected, [(self.results / path).read_bytes() for path in result.files])

    def test_stored_nested_zip_expanded_only_through_parent(self):
        prefix = make_png()
        entries = [(f"{n}.txt", f"distinct-{n}".encode()) for n in range(50)]
        inner = make_zip(entries)
        info = zipfile.ZipInfo("inner.zip")
        info.compress_type = zipfile.ZIP_STORED
        outer = make_zip([(info, inner)])
        data = prefix + outer
        inner_offset = len(prefix) + outer.index(inner)
        self.assertEqual(list(zip_ranges(data)), [(len(prefix), len(data))])
        result = self.run_mocked(data, MockCommands(zip_offsets=[len(prefix), inner_offset]))
        self.assertEqual(result.status, "found", result.summary)
        recovered = [(self.results / path).read_bytes() for path in result.files]
        self.assertCountEqual(recovered, [outer, inner, *(value for _, value in entries)])
        self.assertEqual(result.meta["processed_bytes"],
                         len(outer) + len(inner) + sum(len(value) for _, value in entries))

    def test_foremost_recovers_already_expanded_stored_inner_zip(self):
        prefix = make_png()
        entries = [(f"{n}.txt", f"distinct-{n}".encode()) for n in range(50)]
        inner = make_zip(entries)
        info = zipfile.ZipInfo("inner.zip")
        info.compress_type = zipfile.ZIP_STORED
        outer = make_zip([(info, inner)])
        inner_offset = len(prefix) + outer.index(inner)
        commands = MockCommands(
            [("00000001.zip", inner_offset, inner)],
            zip_offsets=[len(prefix), inner_offset],
        )
        result = self.run_mocked(prefix + outer, commands)
        self.assertEqual(result.status, "found", result.summary)
        recovered = [(self.results / path).read_bytes() for path in result.files]
        self.assertCountEqual(recovered, [outer, inner, *(value for _, value in entries)])
        inner_item = next(item for item in result.meta["files"]
                          if item["sha256"] == hashlib.sha256(inner).hexdigest())
        self.assertEqual(set(inner_item["tools"]), {"zipfile", "foremost"})
        # Charge both raw copies, but never expand the same archive twice.
        self.assertEqual(result.meta["processed_bytes"],
                         len(outer) + 2 * len(inner) + sum(len(v) for _, v in entries))

    def test_identical_nested_zip_members_expand_once(self):
        entries = [(f"{n}.txt", f"distinct-{n}".encode()) for n in range(50)]
        inner = make_zip(entries)
        outer = make_zip([("first.zip", inner), ("second.zip", inner)])
        result = self.run_mocked(make_png() + outer)
        self.assertEqual(result.status, "found", result.summary)
        recovered = [(self.results / path).read_bytes() for path in result.files]
        self.assertCountEqual(recovered, [outer, inner, *(value for _, value in entries)])
        self.assertEqual(result.meta["processed_bytes"],
                         len(outer) + 2 * len(inner) + sum(len(v) for _, v in entries))

    def test_cached_zip_cannot_bypass_nesting_limit(self):
        leaf = make_zip([("flag.txt", b"small")])
        child = make_zip([("leaf.zip", leaf)])
        # First expand child at depth one; then encounter it at depth three.
        deep = make_zip([("middle.zip", make_zip([("child.zip", child)]))])
        result = self.run_mocked(make_png() + child + deep)
        self.assertEqual(result.status, "error", result.summary)
        self.assertIn("nesting depth", result.summary)
        self.assert_no_artifacts()

    def test_consecutive_independent_zips_with_explicit_signatures(self):
        prefix = make_png()
        first = make_zip([("a.txt", b"first")])
        second = make_zip([("b.txt", b"second")])
        data = prefix + first + second
        offsets = [len(prefix), len(prefix) + len(first)]
        self.assertEqual(list(zip_ranges(data)), [(offsets[0], offsets[1]), (offsets[1], len(data))])
        result = self.run_mocked(data, MockCommands(zip_offsets=offsets))
        self.assertEqual(result.status, "found", result.summary)
        recovered = [(self.results / path).read_bytes() for path in result.files]
        self.assertCountEqual(recovered, [first, second, b"first", b"second"])

    def test_zip_slip_is_rejected(self):
        data = make_png() + make_zip([("safe.txt", b"safe"), ("../outside.txt", b"blocked")])
        result = self.run_mocked(data)
        self.assertEqual(result.status, "error")
        self.assertFalse((self.root / "outside.txt").exists())
        self.assert_no_artifacts()

    def test_unsafe_path_variants(self):
        for name in ("../x", "a/../b", "/tmp/x", "C:foo", "C:/foo", "a/C:foo",
                     "\\server\\share\\x", "a\\..\\x", "a//b", "./x", "\x00"):
            with self.subTest(name=name):
                self.assertFalse(safe_member(name))
        self.assertTrue(safe_member("folder/flag.txt"))

    def test_zip_symlink_rejected(self):
        link = zipfile.ZipInfo("link")
        link.create_system = 3
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        result = self.run_mocked(make_png() + make_zip([(link, b"../outside.txt")]))
        self.assertEqual(result.status, "error")
        self.assert_no_artifacts()

    def test_zip_bomb_safe_scaled_fixture(self):
        data = make_png() + make_zip([("large.txt", b"A" * 128 * 1024)])
        with patch("app.analyzers.carving._MAX_FILE", 64 * 1024):
            result = self.run_mocked(data)
        self.assertEqual(result.status, "error")
        self.assert_no_artifacts()

    def test_zip_unsupported_compression_rejected(self):
        info = zipfile.ZipInfo("file.txt")
        info.compress_type = zipfile.ZIP_BZIP2
        result = self.run_mocked(make_png() + make_zip([(info, b"tiny")]))
        self.assertEqual(result.status, "error")
        self.assert_no_artifacts()

    def test_zip_duplicate_members_rejected(self):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            archive = make_zip([("same.txt", b"one"), ("same.txt", b"two")])
        result = self.run_mocked(make_png() + archive)
        self.assertEqual(result.status, "error")
        self.assert_no_artifacts()

    def test_zip_crc_failure_rolls_back(self):
        info = zipfile.ZipInfo("flag.txt")
        archive = make_zip([(info, b"safe payload")])
        damaged = archive.replace(b"safe payload", b"bad! payload")
        self.assertNotEqual(archive, damaged)
        result = self.run_mocked(make_png() + damaged)
        self.assertEqual(result.status, "error")
        self.assert_no_artifacts()

    def test_total_budget_counts_actual_stream_bytes(self):
        stage = self.root / "stage"
        stage.mkdir()
        artifacts = Artifacts(stage, Budget(byte_limit=10, file_limit=4))
        artifacts.add(io.BytesIO(b"123456"), "a.txt", "test")
        with self.assertRaises(UnsafeCarving):
            artifacts.add(io.BytesIO(b"abcdef"), "b.txt", "test")
        self.assertEqual(len(list(stage.iterdir())), 1)

    def test_file_count_rejected_before_extraction(self):
        entries = [(f"{i}.txt", b"x") for i in range(101)]
        result = self.run_mocked(make_png() + make_zip(entries))
        self.assertEqual(result.status, "error")
        self.assert_no_artifacts()

    def test_nested_zip_recovered(self):
        nested = make_zip([("flag.txt", b"nested flag")])
        outer = make_zip([("nested.zip", nested)])
        result = self.run_mocked(make_png() + outer)
        self.assertEqual(result.status, "found")
        self.assertIn(b"nested flag", [(self.results / p).read_bytes() for p in result.files])

    def test_nesting_limit_rejected(self):
        archive = make_zip([("flag.txt", b"small")])
        for _ in range(3):
            archive = make_zip([("nested.zip", archive)])
        result = self.run_mocked(make_png() + archive)
        self.assertEqual(result.status, "error")
        self.assert_no_artifacts()

    def test_foremost_symlink_rejected(self):
        stage = self.root / "foremost"
        stage.mkdir()
        (stage / "link.txt").symlink_to(self.source)
        with self.assertRaises(UnsafeCarving):
            inspect_foremost(stage, {"link.txt": 0})

    def test_foremost_hardlink_rejected(self):
        stage = self.root / "foremost"
        stage.mkdir()
        self.source.write_bytes(b"test")
        os.link(self.source, stage / "hard.txt")
        with self.assertRaises(UnsafeCarving):
            inspect_foremost(stage, {"hard.txt": 0})

    def test_foremost_unexpected_artifact_rejected(self):
        stage = self.root / "foremost"
        stage.mkdir()
        (stage / "unknown.txt").write_bytes(b"unexpected")
        with self.assertRaises(UnsafeCarving):
            inspect_foremost(stage, {})

    def test_foremost_mismatched_audit_fails_closed(self):
        def inconsistent(argv, cwd, timeout):
            if argv[0] == "binwalk":
                return success("0 0x0 PNG image")
            output = Path(argv[argv.index("-o") + 1])
            output.mkdir()
            rows = [("a.txt", 1)] if "-w" in argv else [("b.txt", 2)]
            (output / "audit.txt").write_text(audit_text(rows))
            return success()

        with patch("app.analyzers.carving.run_tool", side_effect=inconsistent):
            result = CarvingAnalyzer().run(self.context(make_png()))
        self.assertEqual(result.status, "error")
        self.assert_no_artifacts()

    def test_missing_binary_fails_closed(self):
        with patch("app.analyzers.carving.run_tool", side_effect=FileNotFoundError):
            result = CarvingAnalyzer().run(self.context(make_png()))
        self.assertEqual(result.status, "error")
        self.assert_no_artifacts()

    def test_timeout_fails_closed(self):
        with patch("app.analyzers.carving.run_tool", return_value=RunResult(None, "", "", False, True)):
            result = CarvingAnalyzer().run(self.context(make_png()))
        self.assertEqual(result.status, "timeout")
        self.assert_no_artifacts()

    def test_truncated_scan_fails_closed(self):
        with patch("app.analyzers.carving.run_tool", return_value=RunResult(0, "", "", True, False)):
            result = CarvingAnalyzer().run(self.context(make_png()))
        self.assertEqual(result.status, "error")
        self.assert_no_artifacts()

    @unittest.skipUnless(shutil.which("prlimit"), "requires Linux prlimit")
    def test_actual_runner_with_synthetic_cli_executables(self):
        """Exercise real subprocess invocation, private cwd, and audit name mapping."""
        tools = self.root / "fixture-tools"
        tools.mkdir()
        binwalk = tools / "binwalk"
        binwalk.write_text(f"#!{sys.executable}\nprint('0 0x0 PNG image')\n")
        foremost = tools / "foremost"
        foremost.write_text(
            f"#!{sys.executable}\n"
            "import sys\nfrom pathlib import Path\n"
            "out = Path(sys.argv[sys.argv.index('-o') + 1])\n"
            "out.mkdir()\n"
            "name = '0.txt' if '-w' in sys.argv else '00000000.txt'\n"
            "(out / 'audit.txt').write_text(f'0: {name} 4 B 12\\n1 FILES EXTRACTED\\n')\n"
            "if '-w' not in sys.argv:\n"
            "    (out / 'txt').mkdir()\n"
            "    (out / 'txt' / name).write_bytes(b'test')\n"
        )
        for path in (binwalk, foremost):
            path.chmod(0o700)
        with patch.dict(os.environ, {"PATH": f"{tools}{os.pathsep}{os.environ['PATH']}"}):
            result = CarvingAnalyzer().run(self.context(make_png()))
        self.assertEqual(result.status, "found", result.summary)
        self.assertEqual((self.results / result.files[0]).read_bytes(), b"test")
        self.assertEqual(list(self.results.iterdir()), [self.results / "carving"])

    @unittest.skipUnless(shutil.which("prlimit"), "requires Linux prlimit")
    def test_os_file_limit_with_real_runner(self):
        # Tiny harmless fixture demonstrates that the hard per-file limit is real.
        target = self.root / "bounded.bin"
        result = run_tool(
            ["prlimit", "--fsize=1024:1024", "--", sys.executable, "-c",
             "import sys\nwith open(sys.argv[1], 'wb') as out: out.write(b'x' * 2048)", str(target)],
            cwd=self.root, timeout=5.0,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertLessEqual(target.stat().st_size, 1024)

    def test_missing_input(self):
        result = CarvingAnalyzer().run(AnalyzerContext(self.source, self.results, "image/png"))
        self.assertEqual(result.status, "error")

    def test_upstream_samples_with_mocked_cli(self):
        total = 0
        for folder, fixtures in sample_fixtures(self).items():
            exercised = 0
            for info in fixtures:
                with self.subTest(sample=info.stem):
                    # Unique sandbox per sample; never replace an existing result directory.
                    self.results = self.root / (folder + info.stem)
                    image = next(p for p in info.parent.glob(info.stem + ".*") if p.suffix in (".png", ".jpg"))
                    expected = json.loads(info.read_text())["flag"].encode()
                    result = self.run_mocked(image.read_bytes())
                    self.assertEqual(result.status, "found")
                    self.assertTrue(any(expected in (self.results / p).read_bytes() for p in result.files))
                    exercised += 1
            total += exercised
            print(f"Mocked sample fixtures: {folder}: {exercised}/{len(fixtures)} exercised")
        print(f"Mocked sample fixtures: {total} total exercised")


@unittest.skipUnless(
    all(shutil.which(binary) for binary in ("binwalk", "foremost", "prlimit")),
    "real binwalk/foremost/prlimit are not installed",
)
class RealBinaryTests(unittest.TestCase):
    """CI environments with real CLI tools verify the end-to-end protocol."""

    def test_real_clean_image(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            image = root / "input.png"
            image.write_bytes(make_png())
            result = CarvingAnalyzer().run(AnalyzerContext(image, root / "results", "image/png"))
            self.assertEqual(result.status, "nothing", result.summary)

    def test_real_upstream_samples(self):
        total = 0
        for folder, fixtures in sample_fixtures(self).items():
            exercised = 0
            for info in fixtures:
                with self.subTest(sample=info.stem), tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    image = next(p for p in info.parent.glob(info.stem + ".*") if p.suffix in (".png", ".jpg"))
                    expected = json.loads(info.read_text())["flag"].encode()
                    mime = "image/jpeg" if image.suffix == ".jpg" else "image/png"
                    result = CarvingAnalyzer().run(AnalyzerContext(image, root, mime))
                    self.assertEqual(result.status, "found", result.summary)
                    self.assertTrue(any(expected in (root / p).read_bytes() for p in result.files))
                    exercised += 1
            total += exercised
            print(f"Real sample fixtures: {folder}: {exercised}/{len(fixtures)} exercised")
        print(f"Real sample fixtures: {total} total exercised")


class ArchiveAndStreamCarvingTests(unittest.TestCase):
    """Tests for TAR, gzip, bzip2, xz, mixed nesting, collisions and deadlines."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = self.root / "input.png"
        self.results = self.root / "results"

    def context(self, data: bytes, mime: str = "image/png") -> AnalyzerContext:
        self.source.write_bytes(data)
        return AnalyzerContext(self.source, self.results, mime)

    def run_mocked(self, data: bytes, commands: MockCommands | None = None):
        with patch("app.analyzers.carving.run_tool", side_effect=commands or MockCommands()):
            return CarvingAnalyzer().run(self.context(data))

    def assert_no_artifacts(self):
        self.assertFalse((self.results / "carving").exists())
        if self.results.exists():
            self.assertEqual(list(self.results.iterdir()), [])

    def recovered_bytes(self, result) -> list[bytes]:
        return [(self.results / path).read_bytes() for path in result.files]

    def test_binwalk_carves_tar_gzip_bzip2_and_xz(self):
        prefix = make_png()
        tar_data = make_tar([("dir/from_tar.txt", b"tar-flag")])
        gz_data = gzip.compress(b"gzip-flag")
        bz2_data = bz2.compress(b"bzip2-flag")
        xz_data = lzma.compress(b"xz-flag", format=lzma.FORMAT_XZ)
        payload = prefix + tar_data + gz_data + bz2_data + xz_data
        off_tar = len(prefix)
        off_gz = off_tar + len(tar_data)
        off_bz2 = off_gz + len(gz_data)
        off_xz = off_bz2 + len(bz2_data)
        sigs = [
            (off_tar, "POSIX tar archive (GNU)"),
            (off_gz, "gzip compressed data, from Unix"),
            (off_bz2, "bzip2 compressed data, block size = 900k"),
            (off_xz, "xz compressed data"),
        ]
        result = self.run_mocked(payload, MockCommands(extra_signatures=sigs))
        self.assertEqual(result.status, "found", result.summary)
        recovered = self.recovered_bytes(result)
        for expected in (b"tar-flag", b"gzip-flag", b"bzip2-flag", b"xz-flag"):
            self.assertIn(expected, recovered)

    def test_binwalk_invalid_and_spoofed_offsets_ignored(self):
        prefix = make_png()
        bad_tar = bytearray(make_tar([("ok.txt", b"hello")]))
        bad_tar[148:156] = b"0000000\x00"  # corrupt checksum
        data = prefix + bytes(bad_tar) + b"not-a-gzip" + b"BZh0badlevel" + b"\xfd7zXZ\x01"
        off_tar = len(prefix)
        off_gz = off_tar + len(bad_tar)
        off_bz2 = off_gz + len(b"not-a-gzip")
        off_xz = off_bz2 + len(b"BZh0badlevel")
        self.assertFalse(is_valid_tar_header(data, off_tar))
        self.assertFalse(validate_stream_magic(data, off_gz, "gzip"))
        self.assertFalse(validate_stream_magic(data, off_bz2, "bz2"))
        self.assertFalse(validate_stream_magic(data, off_xz, "xz"))
        sigs = [
            (off_tar, "POSIX tar archive"),
            (off_gz, "gzip compressed data"),
            (off_bz2, "bzip2 compressed data"),
            (off_xz, "xz compressed data"),
        ]
        result = self.run_mocked(data, MockCommands(extra_signatures=sigs))
        self.assertEqual(result.status, "nothing", result.summary)
        self.assert_no_artifacts()

    def test_binwalk_candidate_limit_enforced(self):
        gz_chunk = gzip.compress(b"x")
        data = gz_chunk * 101
        sigs = [
            {"offset": i * len(gz_chunk), "description": "gzip compressed data"}
            for i in range(101)
        ]
        with self.assertRaises(UnsafeCarving):
            binwalk_archive_offsets(sigs, data, [])

    def test_mixed_nested_targz_containing_zip(self):
        prefix = make_png()
        inner_zip = make_zip([("nested/flag.txt", b"TARTARUS{targz_zip}")])
        tar_bytes = make_tar([("bundle.zip", inner_zip)])
        targz = gzip.compress(tar_bytes)
        data = prefix + targz
        sigs = [(len(prefix), "gzip compressed data")]
        result = self.run_mocked(data, MockCommands(extra_signatures=sigs))
        self.assertEqual(result.status, "found", result.summary)
        self.assertIn(b"TARTARUS{targz_zip}", self.recovered_bytes(result))

    def test_mixed_nested_zip_containing_tarbz2(self):
        prefix = make_png()
        tar_bytes = make_tar([("inner/secret.txt", b"TARTARUS{zip_tarbz2}")])
        tarbz2 = bz2.compress(tar_bytes)
        outer_zip = make_zip([("payload.tar.bz2", tarbz2)])
        result = self.run_mocked(prefix + outer_zip)
        self.assertEqual(result.status, "found", result.summary)
        self.assertIn(b"TARTARUS{zip_tarbz2}", self.recovered_bytes(result))

    def test_mixed_nested_tarxz_and_foremost_targz(self):
        prefix = make_png()
        tar_xz = lzma.compress(
            make_tar([("deep.txt", b"TARTARUS{tarxz}")]),
            format=lzma.FORMAT_XZ,
        )
        foremost_targz = gzip.compress(make_tar([("from_foremost.txt", b"TARTARUS{fm_targz}")]))
        data = prefix + tar_xz
        commands = MockCommands(
            files=[("00000001.gz", len(prefix), foremost_targz)],
            extra_signatures=[(len(prefix), "xz compressed data")],
        )
        result = self.run_mocked(data, commands)
        self.assertEqual(result.status, "found", result.summary)
        recovered = self.recovered_bytes(result)
        self.assertIn(b"TARTARUS{tarxz}", recovered)
        self.assertIn(b"TARTARUS{fm_targz}", recovered)

    def test_stored_nested_tar_inside_tar_respects_outer_span(self):
        prefix = make_png()
        inner_tar = make_tar([("leaf.txt", b"inner-tar-payload")])
        outer_tar = make_tar([("inner.tar", inner_tar)])
        outer_offset = len(prefix)
        inner_offset = outer_offset + outer_tar.index(inner_tar)
        sigs = [
            (outer_offset, "POSIX tar archive"),
            (inner_offset, "POSIX tar archive"),
        ]
        result = self.run_mocked(prefix + outer_tar, MockCommands(extra_signatures=sigs))
        self.assertEqual(result.status, "found", result.summary)
        recovered = self.recovered_bytes(result)
        self.assertCountEqual(recovered, [inner_tar, b"inner-tar-payload"])

    def test_mixed_nesting_depth_limit_rejected(self):
        # depth 1: zip -> depth 2: gzip -> depth 3: tar -> depth 4: zip (exceeds _MAX_DEPTH=3)
        depth4_zip = make_zip([("flag.txt", b"too-deep")])
        depth3_tar = make_tar([("level4.zip", depth4_zip)])
        depth2_gz = gzip.compress(depth3_tar)
        depth1_zip = make_zip([("level2.tar.gz", depth2_gz)])
        result = self.run_mocked(make_png() + depth1_zip)
        self.assertEqual(result.status, "error", result.summary)
        self.assertIn("nesting depth", result.summary)
        self.assert_no_artifacts()

    def test_cached_tar_cannot_bypass_nesting_limit(self):
        prefix = make_png()
        leaf_zip = make_zip([("flag.txt", b"small")])
        child_tar = make_tar([("leaf.zip", leaf_zip)])
        deep_zip = make_zip([("mid.zip", make_zip([("child.tar", child_tar)]))])
        data = prefix + child_tar + deep_zip
        sigs = [(len(prefix), "POSIX tar archive")]
        result = self.run_mocked(data, MockCommands(extra_signatures=sigs))
        self.assertEqual(result.status, "error", result.summary)
        self.assertIn("nesting depth", result.summary)
        self.assert_no_artifacts()

    def test_tar_filename_collisions_disambiguated_without_overwrite(self):
        prefix = make_png()
        tar_data = make_tar([
            ("dir/note.txt", b"first-version"),
            ("dir/note__2.txt", b"explicit-second"),
            ("dir/note.txt", b"second-version"),
        ])
        sigs = [(len(prefix), "POSIX tar archive")]
        result = self.run_mocked(prefix + tar_data, MockCommands(extra_signatures=sigs))
        self.assertEqual(result.status, "found", result.summary)
        recovered = self.recovered_bytes(result)
        self.assertCountEqual(recovered, [b"first-version", b"second-version", b"explicit-second"])
        names = [item["name"] for item in result.meta["files"]]
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual(set(names), {"dir/note.txt", "dir/note__2.txt", "dir/note__3.txt"})

    def test_tar_traversal_and_unsafe_paths_rejected(self):
        prefix = make_png()
        for bad_name in ("../outside.txt", "/etc/passwd", "a/../b.txt", "./hidden.txt"):
            with self.subTest(name=bad_name):
                self.results = self.root / f"res-{hashlib.md5(bad_name.encode()).hexdigest()[:8]}"
                tar_data = make_tar([("safe.txt", b"ok"), (bad_name, b"evil")])
                sigs = [(len(prefix), "POSIX tar archive")]
                result = self.run_mocked(prefix + tar_data, MockCommands(extra_signatures=sigs))
                self.assertEqual(result.status, "error", result.summary)
                self.assertFalse((self.root / "outside.txt").exists())
                self.assert_no_artifacts()

    def test_tar_links_special_files_and_type_mismatch_rejected(self):
        prefix = make_png()
        cases = []

        sym = tarfile.TarInfo("link.txt")
        sym.type = tarfile.SYMTYPE
        sym.linkname = "../outside.txt"
        cases.append(("symlink", sym))

        hard = tarfile.TarInfo("hard.txt")
        hard.type = tarfile.LNKTYPE
        hard.linkname = "safe.txt"
        cases.append(("hardlink", hard))

        fifo = tarfile.TarInfo("pipe")
        fifo.type = tarfile.FIFOTYPE
        cases.append(("fifo", fifo))

        dev = tarfile.TarInfo("null")
        dev.type = tarfile.CHRTYPE
        dev.devmajor = 1
        dev.devminor = 3
        cases.append(("chrdev", dev))

        mismatch = tarfile.TarInfo("dir/file.txt/")
        mismatch.type = tarfile.REGTYPE
        cases.append(("type_mismatch", mismatch))

        for label, info in cases:
            with self.subTest(kind=label):
                self.results = self.root / f"special-{label}"
                tar_data = make_tar([(info, b"payload" if info.isfile() else b"")])
                sigs = [(len(prefix), "POSIX tar archive")]
                result = self.run_mocked(prefix + tar_data, MockCommands(extra_signatures=sigs))
                self.assertEqual(result.status, "error", result.summary)
                self.assert_no_artifacts()

    def test_tar_entry_flood_rejected_lazily(self):
        prefix = make_png()
        entries = [(f"f{i}.txt", b"x") for i in range(160)]
        tar_data = make_tar(entries)
        sigs = [(len(prefix), "POSIX tar archive")]
        next_calls = 0
        orig_next = tarfile.TarFile.next

        def counted_next(tar_self):
            nonlocal next_calls
            next_calls += 1
            return orig_next(tar_self)

        with patch.object(tarfile.TarFile, "next", counted_next):
            result = self.run_mocked(prefix + tar_data, MockCommands(extra_signatures=sigs))
        self.assertEqual(result.status, "error", result.summary)
        self.assertIn("File count limit", result.summary)
        self.assertLessEqual(next_calls, 102)
        self.assert_no_artifacts()

    def test_oversized_compressed_streams_rejected(self):
        prefix = make_png()
        big = b"A" * (128 * 1024)
        cases = [
            ("gzip", gzip.compress(big), "gzip compressed data"),
            ("bz2", bz2.compress(big), "bzip2 compressed data"),
            ("xz", lzma.compress(big, format=lzma.FORMAT_XZ), "xz compressed data"),
        ]
        for kind, compressed, desc in cases:
            with self.subTest(kind=kind):
                self.results = self.root / f"oversized-{kind}"
                sigs = [(len(prefix), desc)]
                with patch("app.analyzers.carving._MAX_FILE", 64 * 1024):
                    result = self.run_mocked(
                        prefix + compressed, MockCommands(extra_signatures=sigs)
                    )
                self.assertEqual(result.status, "error", result.summary)
                self.assertIn("byte limit", result.summary)
                self.assert_no_artifacts()

    def test_truncated_compressed_streams_rejected(self):
        prefix = make_png()
        payload = b"hello world " * 500
        cases = [
            ("gzip", gzip.compress(payload)[:-8], "gzip compressed data"),
            ("bz2", bz2.compress(payload)[:-8], "bzip2 compressed data"),
            ("xz", lzma.compress(payload, format=lzma.FORMAT_XZ)[:-16], "xz compressed data"),
        ]
        for kind, truncated, desc in cases:
            with self.subTest(kind=kind):
                self.results = self.root / f"truncated-{kind}"
                sigs = [(len(prefix), desc)]
                result = self.run_mocked(prefix + truncated, MockCommands(extra_signatures=sigs))
                self.assertEqual(result.status, "error", result.summary)
                self.assert_no_artifacts()

    def test_xz_memlimit_enforced_and_caught(self):
        prefix = make_png()
        xz_data = lzma.compress(b"bounded-xz-data" * 100, format=lzma.FORMAT_XZ)
        sigs = [(len(prefix), "xz compressed data")]
        seen_kwargs = []
        real_decompressor = lzma.LZMADecompressor

        def spy_decompressor(*args, **kwargs):
            seen_kwargs.append(kwargs)
            return real_decompressor(*args, **kwargs)

        with patch("app.analyzers.carving.lzma.LZMADecompressor", side_effect=spy_decompressor):
            result = self.run_mocked(prefix + xz_data, MockCommands(extra_signatures=sigs))
        self.assertEqual(result.status, "found", result.summary)
        self.assertEqual(len(seen_kwargs), 1)
        self.assertEqual(seen_kwargs[0].get("format"), lzma.FORMAT_XZ)
        self.assertEqual(seen_kwargs[0].get("memlimit"), _LZMA_MEMLIMIT)

        # When the decoder rejects a stream for exceeding memlimit, fail closed.
        self.results = self.root / "xz-memlimit-exceeded"
        with patch("app.analyzers.carving._LZMA_MEMLIMIT", 1):
            result = self.run_mocked(prefix + xz_data, MockCommands(extra_signatures=sigs))
        self.assertEqual(result.status, "error", result.summary)
        self.assert_no_artifacts()

    def test_deadline_exceeded_during_tar_compressed_and_zip_extraction(self):
        prefix = make_png()
        cases = [
            (
                "tar",
                prefix + make_tar([(f"f{i}.txt", b"data") for i in range(5)]),
                MockCommands(extra_signatures=[(len(prefix), "POSIX tar archive")]),
            ),
            (
                "gzip",
                prefix + gzip.compress(b"Z" * (200 * 1024)),
                MockCommands(extra_signatures=[(len(prefix), "gzip compressed data")]),
            ),
            (
                "zip",
                prefix + make_zip([(f"f{i}.txt", b"data") for i in range(5)]),
                MockCommands(),
            ),
        ]
        for label, payload, commands in cases:
            with self.subTest(kind=label):
                self.results = self.root / f"deadline-{label}"
                clock = iter([100.0, 100.0, 200.0, 200.0, 200.0, 200.0])
                with patch(
                    "app.analyzers.carving.time.monotonic",
                    side_effect=lambda c=clock: next(c, 200.0),
                ):
                    result = self.run_mocked(payload, commands)
                self.assertEqual(result.status, "timeout", result.summary)
                self.assert_no_artifacts()

    def test_budget_check_deadline_raises_timeout(self):
        budget = Budget(deadline=time.monotonic() - 1.0)
        with self.assertRaises(TimeoutError):
            budget.entry()
        with self.assertRaises(TimeoutError):
            budget.reserve(10, 0)

    def test_large_gzip_over_chunk_with_trailing_bytes_and_second_stream(self):
        prefix = make_png()
        first_payload = b"G" * 80_000
        first_gz = gzip.compress(first_payload)

        # Case 1: >64 KiB gzip followed by trailing garbage and an independent ZIP.
        after_zip = make_zip([("after.txt", b"after-trailing")])
        data_trailing = prefix + first_gz + b"trailing-garbage-bytes" + after_zip
        sigs_trailing = [(len(prefix), "gzip compressed data")]
        result = self.run_mocked(data_trailing, MockCommands(extra_signatures=sigs_trailing))
        self.assertEqual(result.status, "found", result.summary)
        recovered = self.recovered_bytes(result)
        self.assertIn(first_payload, recovered)
        self.assertIn(b"after-trailing", recovered)

        # Case 2: >64 KiB gzip followed immediately by a second gzip member.
        self.results = self.root / "gzip-second-stream"
        second_payload = b"second-member-flag"
        second_gz = gzip.compress(second_payload)
        data_concat = prefix + first_gz + second_gz
        sigs_concat = [
            (len(prefix), "gzip compressed data"),
            (len(prefix) + len(first_gz), "gzip compressed data"),
        ]
        result = self.run_mocked(data_concat, MockCommands(extra_signatures=sigs_concat))
        self.assertEqual(result.status, "found", result.summary)
        recovered = self.recovered_bytes(result)
        self.assertIn(first_payload, recovered)
        self.assertIn(second_payload, recovered)

    def test_tar_containing_99_file_zip_counts_once_and_consecutive_archives_work(self):
        prefix = make_png()
        entries = [(f"f{i}.txt", f"tiny-{i}".encode()) for i in range(99)]
        inner_zip = make_zip(entries)
        outer_tar = make_tar([("inner.zip", inner_zip)])
        tar_offset = len(prefix)
        zip_offset = tar_offset + outer_tar.index(inner_zip)
        commands = MockCommands(
            zip_offsets=[zip_offset],
            extra_signatures=[(tar_offset, "POSIX tar archive")],
        )
        result = self.run_mocked(prefix + outer_tar, commands)
        self.assertEqual(result.status, "found", result.summary)
        self.assertEqual(len(result.files), 100)
        recovered = self.recovered_bytes(result)
        self.assertIn(b"tiny-0", recovered)
        self.assertIn(b"tiny-98", recovered)

        # Consecutive independent archives across formats still extract independently.
        self.results = self.root / "consecutive-mixed"
        indep_tar = make_tar([("t.txt", b"from-tar")])
        indep_zip = make_zip([("z.txt", b"from-zip")])
        indep_gz = gzip.compress(b"from-gz")
        combined = prefix + indep_tar + indep_zip + indep_gz
        off_tar = len(prefix)
        off_zip = off_tar + len(indep_tar)
        off_gz = off_zip + len(indep_zip)
        commands = MockCommands(
            zip_offsets=[off_zip],
            extra_signatures=[
                (off_tar, "POSIX tar archive"),
                (off_gz, "gzip compressed data"),
            ],
        )
        result = self.run_mocked(combined, commands)
        self.assertEqual(result.status, "found", result.summary)
        recovered = self.recovered_bytes(result)
        for expected in (b"from-tar", b"from-zip", b"from-gz"):
            self.assertIn(expected, recovered)

    def test_concatenated_compressed_streams_inside_tar_gzip_bz2_and_xz(self):
        prefix = make_png()
        multi_gz = gzip.compress(b"gz-first") + gzip.compress(b"gz-second")
        multi_bz2 = bz2.compress(b"bz2-first") + bz2.compress(b"bz2-second")
        multi_xz = (
            lzma.compress(b"xz-first", format=lzma.FORMAT_XZ)
            + lzma.compress(b"xz-second", format=lzma.FORMAT_XZ)
        )
        outer_tar = make_tar([
            ("multi.gz", multi_gz),
            ("multi.bz2", multi_bz2),
            ("multi.xz", multi_xz),
        ])
        sigs = [(len(prefix), "POSIX tar archive")]
        result = self.run_mocked(prefix + outer_tar, MockCommands(extra_signatures=sigs))
        self.assertEqual(result.status, "found", result.summary)
        recovered = self.recovered_bytes(result)
        for expected in (
            b"gz-first",
            b"gz-second",
            b"bz2-first",
            b"bz2-second",
            b"xz-first",
            b"xz-second",
        ):
            self.assertIn(expected, recovered)

    def test_long_200_char_tar_filename_collisions_preserve_unique_names(self):
        prefix = make_png()
        long_no_ext = "a" * 200
        long_with_ext = ("b" * 196) + ".txt"
        self.assertEqual(len(long_no_ext), 200)
        self.assertEqual(len(long_with_ext), 200)
        tar_data = make_tar(
            [
                (long_no_ext, b"no-ext-1"),
                (long_no_ext, b"no-ext-2"),
                (long_with_ext, b"with-ext-1"),
                (long_with_ext, b"with-ext-2"),
            ],
            fmt=tarfile.PAX_FORMAT,
        )
        sigs = [(len(prefix), "POSIX tar archive")]
        result = self.run_mocked(prefix + tar_data, MockCommands(extra_signatures=sigs))
        self.assertEqual(result.status, "found", result.summary)
        recovered = self.recovered_bytes(result)
        self.assertCountEqual(recovered, [b"no-ext-1", b"no-ext-2", b"with-ext-1", b"with-ext-2"])
        names = [item["name"] for item in result.meta["files"]]
        self.assertEqual(len(names), 4)
        self.assertEqual(len(names), len(set(names)))
        for name in names:
            self.assertLessEqual(len(name), 200)

    def test_gzip_64k_boundary_preserves_second_member_without_second_signature(self):
        prefix = make_png()
        second = b"second-member-payload"
        for first_len in (65_536, 65_537, 80_000):
            first = b"A" * first_len
            concat_gz = gzip.compress(first) + gzip.compress(second)

            with self.subTest(mode="nested_in_tar", first_len=first_len):
                self.results = self.root / f"gz-tar-{first_len}"
                outer_tar = make_tar([("multi.gz", concat_gz)])
                sigs = [(len(prefix), "POSIX tar archive")]
                result = self.run_mocked(prefix + outer_tar, MockCommands(extra_signatures=sigs))
                self.assertEqual(result.status, "found", result.summary)
                recovered = self.recovered_bytes(result)
                self.assertIn(first, recovered)
                self.assertIn(second, recovered)

            with self.subTest(mode="top_level_single_sig", first_len=first_len):
                self.results = self.root / f"gz-top-{first_len}"
                sigs = [(len(prefix), "gzip compressed data")]
                result = self.run_mocked(prefix + concat_gz, MockCommands(extra_signatures=sigs))
                self.assertEqual(result.status, "found", result.summary)
                recovered = self.recovered_bytes(result)
                self.assertIn(first, recovered)
                self.assertIn(second, recovered)

    def test_split_tar_reconstructed_across_concatenated_gzip_bz2_and_xz(self):
        prefix = make_png()
        secret = b"TARTARUS{split_tar_reconstructed}"
        tar_bytes = make_tar([("dir/flag.txt", secret)])
        self.assertGreater(len(tar_bytes), 600)
        part1, part2 = tar_bytes[:600], tar_bytes[600:]
        cases = [
            ("gzip", gzip.compress(part1) + gzip.compress(part2), "gzip compressed data", "split.tar.gz"),
            ("bz2", bz2.compress(part1) + bz2.compress(part2), "bzip2 compressed data", "split.tar.bz2"),
            (
                "xz",
                lzma.compress(part1, format=lzma.FORMAT_XZ)
                + lzma.compress(part2, format=lzma.FORMAT_XZ),
                "xz compressed data",
                "split.tar.xz",
            ),
        ]
        for kind, payload, desc, member_name in cases:
            with self.subTest(mode="top_level", kind=kind):
                self.results = self.root / f"split-top-{kind}"
                sigs = [(len(prefix), desc)]
                result = self.run_mocked(prefix + payload, MockCommands(extra_signatures=sigs))
                self.assertEqual(result.status, "found", result.summary)
                recovered = self.recovered_bytes(result)
                self.assertIn(secret, recovered)
                self.assertIn(part1, recovered)
                self.assertIn(part2, recovered)

            with self.subTest(mode="nested_in_tar", kind=kind):
                self.results = self.root / f"split-nested-{kind}"
                outer_tar = make_tar([(member_name, payload)])
                sigs = [(len(prefix), "POSIX tar archive")]
                result = self.run_mocked(prefix + outer_tar, MockCommands(extra_signatures=sigs))
                self.assertEqual(result.status, "found", result.summary)
                recovered = self.recovered_bytes(result)
                self.assertIn(secret, recovered)
                self.assertIn(part1, recovered)
                self.assertIn(part2, recovered)

    def test_foremost_recomputes_remaining_deadline_after_slow_audit(self):
        # Case 1: Slow audit consumes almost the whole budget; carving gets only remaining time.
        now = [100.0]
        seen_timeouts: list[tuple[str, float]] = []
        base_mock = MockCommands([("00000001.txt", 10, b"payload")])

        def slow_audit_runner(argv, cwd, timeout, **kwargs):
            if argv[0] == "binwalk":
                seen_timeouts.append(("binwalk", timeout))
                return base_mock(argv, cwd, timeout, **kwargs)
            if "-w" in argv:
                seen_timeouts.append(("audit", timeout))
                now[0] = 158.5  # 1.5s left before deadline at 160.0
                return base_mock(argv, cwd, timeout, **kwargs)
            seen_timeouts.append(("carve", timeout))
            return base_mock(argv, cwd, timeout, **kwargs)

        with (
            patch("app.analyzers.carving.time.monotonic", side_effect=lambda: now[0]),
            patch("app.analyzers.carving.run_tool", side_effect=slow_audit_runner),
        ):
            result = CarvingAnalyzer().run(self.context(make_png()))
        self.assertEqual(result.status, "found", result.summary)
        self.assertEqual([step for step, _ in seen_timeouts], ["binwalk", "audit", "carve"])
        self.assertAlmostEqual(seen_timeouts[1][1], 15.0)
        self.assertAlmostEqual(seen_timeouts[2][1], 1.5)

        # Case 2: Slow audit exhausts deadline; carving pass is skipped and returns timeout.
        self.results = self.root / "foremost-audit-exhausted"
        now[0] = 100.0
        seen_steps: list[str] = []

        def exhausting_audit_runner(argv, cwd, timeout, **kwargs):
            if argv[0] == "binwalk":
                seen_steps.append("binwalk")
                return base_mock(argv, cwd, timeout, **kwargs)
            if "-w" in argv:
                seen_steps.append("audit")
                now[0] = 160.5  # past deadline at 160.0
                return base_mock(argv, cwd, timeout, **kwargs)
            seen_steps.append("carve")
            return base_mock(argv, cwd, timeout, **kwargs)

        with (
            patch("app.analyzers.carving.time.monotonic", side_effect=lambda: now[0]),
            patch("app.analyzers.carving.run_tool", side_effect=exhausting_audit_runner),
        ):
            result = CarvingAnalyzer().run(self.context(make_png()))
        self.assertEqual(result.status, "timeout", result.summary)
        self.assertEqual(seen_steps, ["binwalk", "audit"])
        self.assert_no_artifacts()


    def test_multi_member_reconstruction_respects_peak_staging_byte_budget(self):
        # Reproduce 20 KiB already staged + two 6 KiB members under a 32 KiB budget
        # (scaled 1:1024 from 20 MiB + 6 MiB + 6 MiB <= 32 MiB) and also a split TAR
        # reconstructed near the budget, verifying peak staging bytes never exceed budget.
        from app.analyzers import carving as carving_mod

        def dir_bytes(root: Path) -> int:
            return sum(p.stat().st_size for p in root.rglob("*") if p.is_file())

        # Case 1: 20 KiB staged + two 6 KiB non-archive members = exact 32 KiB budget
        work_a = self.root / "peak-budget-non-archive"
        stage_a = work_a / "stage"
        stage_a.mkdir(parents=True)
        budget_a = Budget(byte_limit=32 * 1024, file_limit=100, deadline=time.monotonic() + 30)
        artifacts_a = Artifacts(stage_a, budget_a)
        artifacts_a.add(io.BytesIO(b"A" * (20 * 1024)), "existing.bin", "test")

        multi_raw = gzip.compress(b"B" * (6 * 1024)) + gzip.compress(b"C" * (6 * 1024))
        peak_a = [dir_bytes(work_a)]
        orig_detect = carving_mod.detect_archive_kind_stream

        def spy_detect(raw_stream):
            peak_a[0] = max(peak_a[0], dir_bytes(work_a))
            return orig_detect(raw_stream)

        with patch.object(carving_mod, "detect_archive_kind_stream", side_effect=spy_detect):
            carving_mod.extract_compressed_stream(
                io.BytesIO(multi_raw),
                "gzip",
                artifacts_a,
                output_name="payload.bin",
                tool="gzip",
            )
        peak_a[0] = max(peak_a[0], dir_bytes(work_a))
        self.assertEqual(artifacts_a.budget.consumed, 32 * 1024)
        self.assertLessEqual(peak_a[0], budget_a.byte_limit)
        self.assertEqual(peak_a[0], artifacts_a.budget.consumed)

        # Case 2: Split TAR reconstructed across two compressed members near the byte limit
        secret = b"FLAG{virtual-stream-peak-budget}" + b"X" * 1000
        inner_tar = make_tar([("secret.txt", secret)])
        split_at = 600
        part1, part2 = inner_tar[:split_at], inner_tar[split_at:]
        tar_limit = 20 * 1024 + len(inner_tar) + len(secret)

        work_b = self.root / "peak-budget-split-tar"
        stage_b = work_b / "stage"
        stage_b.mkdir(parents=True)
        budget_b = Budget(byte_limit=tar_limit, file_limit=100, deadline=time.monotonic() + 30)
        artifacts_b = Artifacts(stage_b, budget_b)
        artifacts_b.add(io.BytesIO(b"P" * (20 * 1024)), "existing.bin", "test")

        peak_b = [dir_bytes(work_b)]
        orig_extract_stream = carving_mod.extract_archive_stream

        def spy_extract_stream(raw_stream, total_size, artifacts, depth=1, **kwargs):
            peak_b[0] = max(peak_b[0], dir_bytes(work_b))
            result_h = orig_extract_stream(raw_stream, total_size, artifacts, depth, **kwargs)
            peak_b[0] = max(peak_b[0], dir_bytes(work_b))
            return result_h

        multi_tar = gzip.compress(part1) + gzip.compress(part2)
        with patch.object(carving_mod, "extract_archive_stream", side_effect=spy_extract_stream):
            carving_mod.extract_compressed_stream(
                io.BytesIO(multi_tar),
                "gzip",
                artifacts_b,
                output_name="split.tar",
                tool="gzip",
            )
        peak_b[0] = max(peak_b[0], dir_bytes(work_b))
        self.assertLessEqual(peak_b[0], budget_b.byte_limit)
        self.assertEqual(peak_b[0], artifacts_b.budget.consumed)
        staged_contents = [p.read_bytes() for p in stage_b.iterdir() if p.is_file()]
        self.assertEqual(staged_contents.count(secret), 1)

    def test_complete_independent_archives_in_multi_member_streams(self):
        prefix = make_png()
        compressors = [
            ("gzip", lambda b: gzip.compress(b), "gzip compressed data"),
            ("bz2", lambda b: bz2.compress(b), "bzip2 compressed data"),
            ("xz", lambda b: lzma.compress(b, format=lzma.FORMAT_XZ), "xz compressed data"),
        ]
        tar_s1, tar_s2 = b"FLAG{independent-tar-one}", b"FLAG{independent-tar-two}"
        tar1 = make_tar([("first.txt", tar_s1)])
        tar2 = make_tar([("second.txt", tar_s2)])

        zip_s1, zip_s2 = b"FLAG{independent-zip-one}", b"FLAG{independent-zip-two}"
        zip1 = make_zip([("alpha.txt", zip_s1)])
        zip2 = make_zip([("beta.txt", zip_s2)])

        for kind, compress, desc in compressors:
            with self.subTest(archive="tar", kind=kind):
                self.results = self.root / f"indep-tar-{kind}"
                payload = compress(tar1) + compress(tar2)
                result = self.run_mocked(
                    prefix + payload, MockCommands(extra_signatures=[(len(prefix), desc)])
                )
                self.assertEqual(result.status, "found", result.summary)
                files = self.recovered_bytes(result)
                self.assertEqual(files.count(tar_s1), 1)
                self.assertEqual(files.count(tar_s2), 1)
                self.assertEqual(len(files), 4)

            with self.subTest(archive="zip", kind=kind):
                self.results = self.root / f"indep-zip-{kind}"
                payload = compress(zip1) + compress(zip2)
                result = self.run_mocked(
                    prefix + payload, MockCommands(extra_signatures=[(len(prefix), desc)])
                )
                self.assertEqual(result.status, "found", result.summary)
                files = self.recovered_bytes(result)
                self.assertEqual(files.count(zip_s1), 1)
                self.assertEqual(files.count(zip_s2), 1)
                self.assertEqual(len(files), 4)

    def test_split_archive_fragments_recovered_once_without_double_counting(self):
        prefix = make_png()
        compressors = [
            ("gzip", lambda b: gzip.compress(b), "gzip compressed data"),
            ("bz2", lambda b: bz2.compress(b), "bzip2 compressed data"),
            ("xz", lambda b: lzma.compress(b, format=lzma.FORMAT_XZ), "xz compressed data"),
        ]
        tar_secret = b"FLAG{split-tar-once}"
        full_tar = make_tar([("split_tar.txt", tar_secret)])
        tar_p1, tar_p2 = full_tar[:600], full_tar[600:]

        zip_secret = b"FLAG{split-zip-once}"
        full_zip = make_zip([("split_zip.txt", zip_secret)])
        zip_mid = len(full_zip) // 2
        zip_p1, zip_p2 = full_zip[:zip_mid], full_zip[zip_mid:]

        for kind, compress, desc in compressors:
            with self.subTest(archive="split_tar", kind=kind):
                self.results = self.root / f"split-tar-once-{kind}"
                payload = compress(tar_p1) + compress(tar_p2)
                result = self.run_mocked(
                    prefix + payload, MockCommands(extra_signatures=[(len(prefix), desc)])
                )
                self.assertEqual(result.status, "found", result.summary)
                files = self.recovered_bytes(result)
                self.assertEqual(files.count(tar_secret), 1)
                self.assertEqual(len(files), 3)

            with self.subTest(archive="split_zip", kind=kind):
                self.results = self.root / f"split-zip-once-{kind}"
                payload = compress(zip_p1) + compress(zip_p2)
                result = self.run_mocked(
                    prefix + payload, MockCommands(extra_signatures=[(len(prefix), desc)])
                )
                self.assertEqual(result.status, "found", result.summary)
                files = self.recovered_bytes(result)
                self.assertEqual(files.count(zip_secret), 1)
                self.assertEqual(len(files), 3)


    def test_mixed_split_fragments_and_complete_archives_both_orderings(self):
        prefix = make_png()
        compressors = [
            ("gzip", lambda b: gzip.compress(b), "gzip compressed data"),
            ("bz2", lambda b: bz2.compress(b), "bzip2 compressed data"),
            ("xz", lambda b: lzma.compress(b, format=lzma.FORMAT_XZ), "xz compressed data"),
        ]

        tar_split_secret = b"FLAG{mixed-split-tar-600}"
        tar_complete_secret = b"FLAG{mixed-complete-tar}"
        split_tar = make_tar([("split_member.txt", tar_split_secret)])
        complete_tar = make_tar([("complete_member.txt", tar_complete_secret)])
        tar_p1, tar_p2 = split_tar[:600], split_tar[600:]

        zip_split_secret = b"FLAG{mixed-split-zip-45}"
        zip_complete_secret = b"FLAG{mixed-complete-zip}"
        split_zip = make_zip([("split_zip.txt", zip_split_secret)])
        complete_zip = make_zip([("complete_zip.txt", zip_complete_secret)])
        zip_p1, zip_p2 = split_zip[:45], split_zip[45:]

        cases = [
            ("tar", "split_then_complete", [tar_p1, tar_p2, complete_tar], tar_split_secret, tar_complete_secret),
            ("tar", "complete_then_split", [complete_tar, tar_p1, tar_p2], tar_split_secret, tar_complete_secret),
            ("zip", "split_then_complete", [zip_p1, zip_p2, complete_zip], zip_split_secret, zip_complete_secret),
            ("zip", "complete_then_split", [complete_zip, zip_p1, zip_p2], zip_split_secret, zip_complete_secret),
        ]

        for kind, compress, desc in compressors:
            for archive_type, order, parts, secret_a, secret_b in cases:
                with self.subTest(archive=archive_type, order=order, kind=kind):
                    self.results = self.root / f"mixed-{archive_type}-{order}-{kind}"
                    payload = b"".join(compress(part) for part in parts)
                    result = self.run_mocked(
                        prefix + payload, MockCommands(extra_signatures=[(len(prefix), desc)])
                    )
                    self.assertEqual(result.status, "found", result.summary)
                    files = self.recovered_bytes(result)
                    self.assertEqual(files.count(secret_a), 1)
                    self.assertEqual(files.count(secret_b), 1)
                    self.assertEqual(len(files), 5)

    def test_consecutive_split_tars_and_zips_recovered_once(self):
        prefix = make_png()
        compressors = [
            ("gzip", lambda b: gzip.compress(b), "gzip compressed data"),
            ("bz2", lambda b: bz2.compress(b), "bzip2 compressed data"),
            ("xz", lambda b: lzma.compress(b, format=lzma.FORMAT_XZ), "xz compressed data"),
        ]

        tar_s1 = b"FLAG{consecutive-split-tar-one}" + b"1" * 300
        tar_s2 = b"FLAG{consecutive-split-tar-two}" + b"2" * 300
        tar1 = make_tar([("alpha/first_tar.txt", tar_s1)])
        tar2 = make_tar([("beta/second_tar.txt", tar_s2)])
        tar1_p1, tar1_p2 = tar1[:600], tar1[600:]
        tar2_p1, tar2_p2 = tar2[:600], tar2[600:]

        zip_s1 = b"FLAG{consecutive-split-zip-one}" + b"3" * 200
        zip_s2 = b"FLAG{consecutive-split-zip-two}" + b"4" * 200
        zip1 = make_zip([("alpha/first_zip.txt", zip_s1)])
        zip2 = make_zip([("beta/second_zip.txt", zip_s2)])
        zip1_p1, zip1_p2 = zip1[: len(zip1) // 2], zip1[len(zip1) // 2 :]
        zip2_p1, zip2_p2 = zip2[: len(zip2) // 2], zip2[len(zip2) // 2 :]

        for kind, compress, desc in compressors:
            with self.subTest(archive="two_split_tars", kind=kind):
                self.results = self.root / f"consec-split-tars-{kind}"
                payload = b"".join(compress(p) for p in (tar1_p1, tar1_p2, tar2_p1, tar2_p2))
                result = self.run_mocked(
                    prefix + payload, MockCommands(extra_signatures=[(len(prefix), desc)])
                )
                self.assertEqual(result.status, "found", result.summary)
                files = self.recovered_bytes(result)
                self.assertEqual(files.count(tar_s1), 1)
                self.assertEqual(files.count(tar_s2), 1)
                names = {item["name"] for item in result.meta["files"]}
                self.assertIn("alpha/first_tar.txt", names)
                self.assertIn("beta/second_tar.txt", names)

            with self.subTest(archive="two_split_zips", kind=kind):
                self.results = self.root / f"consec-split-zips-{kind}"
                payload = b"".join(compress(p) for p in (zip1_p1, zip1_p2, zip2_p1, zip2_p2))
                result = self.run_mocked(
                    prefix + payload, MockCommands(extra_signatures=[(len(prefix), desc)])
                )
                self.assertEqual(result.status, "found", result.summary)
                files = self.recovered_bytes(result)
                self.assertEqual(files.count(zip_s1), 1)
                self.assertEqual(files.count(zip_s2), 1)
                names = {item["name"] for item in result.meta["files"]}
                self.assertIn("alpha/first_zip.txt", names)
                self.assertIn("beta/second_zip.txt", names)

    def test_consecutive_split_mixed_formats_and_shared_boundary_fragments(self):
        prefix = make_png()
        compressors = [
            ("gzip", lambda b: gzip.compress(b), "gzip compressed data"),
            ("bz2", lambda b: bz2.compress(b), "bzip2 compressed data"),
            ("xz", lambda b: lzma.compress(b, format=lzma.FORMAT_XZ), "xz compressed data"),
        ]

        tar_secret = b"FLAG{mixed-consec-tar}" + b"T" * 150
        zip_secret = b"FLAG{mixed-consec-zip}" + b"Z" * 150
        tar_data = make_tar([("mixed/from_tar.txt", tar_secret)])
        zip_data = make_zip([("mixed/from_zip.txt", zip_secret)])
        tar_p1, tar_p2 = tar_data[:600], tar_data[600:]
        zip_p1, zip_p2 = zip_data[: len(zip_data) // 2], zip_data[len(zip_data) // 2 :]

        cases = [
            ("tar_then_zip", [tar_p1, tar_p2, zip_p1, zip_p2]),
            ("zip_then_tar", [zip_p1, zip_p2, tar_p1, tar_p2]),
            ("shared_mid_tar_zip", [tar_p1, tar_p2 + zip_p1, zip_p2]),
            ("shared_mid_zip_tar", [zip_p1, zip_p2 + tar_p1, tar_p2]),
            ("single_member_concat", [tar_data + zip_data]),
        ]
        for kind, compress, desc in compressors:
            for label, parts in cases:
                with self.subTest(case=label, kind=kind):
                    self.results = self.root / f"consec-{label}-{kind}"
                    payload = b"".join(compress(p) for p in parts)
                    result = self.run_mocked(
                        prefix + payload, MockCommands(extra_signatures=[(len(prefix), desc)])
                    )
                    self.assertEqual(result.status, "found", result.summary)
                    files = self.recovered_bytes(result)
                    self.assertEqual(files.count(tar_secret), 1)
                    self.assertEqual(files.count(zip_secret), 1)

    def test_consecutive_split_archives_preserve_peak_budget_and_fail_closed(self):
        from app.analyzers import carving as carving_mod

        def dir_bytes(root: Path) -> int:
            return sum(p.stat().st_size for p in root.rglob("*") if p.is_file())

        # Peak staging disk budget: zero extra temp writes when reconstructing two split ZIPs.
        s1 = b"FLAG{peak-zip-1}" + b"A" * 500
        s2 = b"FLAG{peak-zip-2}" + b"B" * 500
        z1 = make_zip([("one.txt", s1)])
        z2 = make_zip([("two.txt", s2)])
        z1_p1, z1_p2 = z1[: len(z1) // 2], z1[len(z1) // 2 :]
        z2_p1, z2_p2 = z2[: len(z2) // 2], z2[len(z2) // 2 :]
        multi = b"".join(gzip.compress(p) for p in (z1_p1, z1_p2, z2_p1, z2_p2))

        work = self.root / "peak-consec-split-zips"
        stage = work / "stage"
        stage.mkdir(parents=True)
        exact_limit = len(z1) + len(z2) + len(s1) + len(s2)
        budget = Budget(byte_limit=exact_limit, file_limit=100, deadline=time.monotonic() + 30)
        artifacts = Artifacts(stage, budget)
        peak = [0]
        orig_extract_stream = carving_mod.extract_archive_stream

        def spy_extract_stream(raw_stream, total_size, arts, depth=1, **kwargs):
            peak[0] = max(peak[0], dir_bytes(work))
            res = orig_extract_stream(raw_stream, total_size, arts, depth, **kwargs)
            peak[0] = max(peak[0], dir_bytes(work))
            return res

        with patch.object(carving_mod, "extract_archive_stream", side_effect=spy_extract_stream):
            carving_mod.extract_compressed_stream(
                io.BytesIO(multi),
                "gzip",
                artifacts,
                output_name="bundle.zip",
                tool="gzip",
            )
        peak[0] = max(peak[0], dir_bytes(work))
        self.assertLessEqual(peak[0], budget.byte_limit)
        self.assertEqual(peak[0], artifacts.budget.consumed)
        staged = [p.read_bytes() for p in stage.iterdir() if p.is_file()]
        self.assertEqual(staged.count(s1), 1)
        self.assertEqual(staged.count(s2), 1)

        # Fail closed when the second consecutive split archive contains path traversal.
        prefix = make_png()
        good_tar = make_tar([("good.txt", b"safe-payload")])
        evil_tar = make_tar([("../escape.txt", b"evil-payload")])
        evil_tar_payload = b"".join(
            gzip.compress(p)
            for p in (good_tar[:600], good_tar[600:], evil_tar[:600], evil_tar[600:])
        )
        self.results = self.root / "fail-closed-second-split-tar"
        res_tar = self.run_mocked(
            prefix + evil_tar_payload,
            MockCommands(extra_signatures=[(len(prefix), "gzip compressed data")]),
        )
        self.assertEqual(res_tar.status, "error", res_tar.summary)
        self.assert_no_artifacts()

        good_zip = make_zip([("good.txt", b"safe-zip")])
        evil_zip = make_zip([("../escape.txt", b"evil-zip")])
        evil_zip_payload = b"".join(
            gzip.compress(p)
            for p in (
                good_zip[: len(good_zip) // 2],
                good_zip[len(good_zip) // 2 :],
                evil_zip[: len(evil_zip) // 2],
                evil_zip[len(evil_zip) // 2 :],
            )
        )
        self.results = self.root / "fail-closed-second-split-zip"
        res_zip = self.run_mocked(
            prefix + evil_zip_payload,
            MockCommands(extra_signatures=[(len(prefix), "gzip compressed data")]),
        )
        self.assertEqual(res_zip.status, "error", res_zip.summary)
        self.assert_no_artifacts()


    def test_member_boundary_inside_outer_archive(self):
        prefix = make_png()
        secret, sibling = b"nested payload", b"sibling payload"
        cases = {}
        for label, make_inner in (("zip", make_zip), ("tar", make_tar)):
            inner = make_inner([("inner.txt", secret)])
            entries = [("child", inner), ("sibling.txt", sibling)]
            buffer = io.BytesIO()
            with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_STORED) as archive:
                for name, data in entries:
                    archive.writestr(name, data)
            for outer_kind, outer in (("tar", make_tar(entries)), ("zip", buffer.getvalue())):
                start = outer.index(inner)
                cases[f"{outer_kind}-{label}"] = [outer[:start], inner, outer[start + len(inner):]]

        for kind, compress in (("gzip", gzip.compress), ("bzip2", bz2.compress), ("xz", lzma.compress)):
            for label, parts in cases.items():
                with self.subTest(kind=kind, case=label):
                    self.results = self.root / f"{kind}-{label}"
                    commands = MockCommands(extra_signatures=[(len(prefix), f"{kind} compressed data")])
                    result = self.run_mocked(prefix + b"".join(map(compress, parts)), commands)
                    self.assertEqual(result.status, "found", result.summary)
                    files = self.recovered_bytes(result)
                    self.assertEqual(files.count(secret), 1)
                    self.assertEqual(files.count(sibling), 1)

    def test_plain_member_between_archives_preserves_next_split_archive(self):
        prefix = make_png()
        first = make_zip([("one", b"first")])
        last = make_tar([("two", b"second")])
        cases = [
            [first, b"plain text", last[:600], last[600:]],
            [first, bytes(512), last],
            [first, b"plain", make_zip([]) + last],
            [b"prefix" + first[:40], first[40:], last],
            [b"prefix" + first[:-22], first[-22:], last],
        ]
        for kind, compress in (("gzip", gzip.compress), ("bzip2", bz2.compress), ("xz", lzma.compress)):
            for index, parts in enumerate(cases):
                with self.subTest(kind=kind, case=index):
                    self.results = self.root / f"{kind}-{index}"
                    commands = MockCommands(extra_signatures=[(len(prefix), f"{kind} compressed data")])
                    result = self.run_mocked(prefix + b"".join(map(compress, parts)), commands)
                    self.assertEqual(result.status, "found", result.summary)
                    files = self.recovered_bytes(result)
                    for expected in (b"first", b"second", *parts):
                        self.assertEqual(files.count(expected), 1)

    def test_recovery_is_independent_of_compression_boundaries(self):
        prefix = make_png()
        first = make_zip([("one.txt", b"first")])
        tar = make_tar([("two.txt", b"second")])
        second = make_zip([("two.txt", b"second")])
        appended = io.BytesIO(prefix)
        with zipfile.ZipFile(appended, "a") as archive:
            archive.writestr("one.txt", b"first")
        cases = [
            (prefix + first, tar),
            (b"notes: BZh9 is a compression marker" + first, tar),
            (prefix + first, second),
            (appended.getvalue(), tar),
            (first + bytes(512), tar),
            (b"x" * 65535 + first, tar),
            (first + b"x" * 65278, tar),
        ]
        for kind, compress in (("gzip", gzip.compress), ("bzip2", bz2.compress), ("xz", lzma.compress)):
            for index, (left, right) in enumerate(cases):
                layouts = [
                    [left + right],
                    [left, right],
                    [left[:-40], left[-40:] + right],
                    [left[:-40], left[-40:] + right[:45], right[45:]],
                ]
                for layout, parts in enumerate(layouts):
                    with self.subTest(kind=kind, case=index, layout=layout):
                        self.results = self.root / f"{kind}-{index}-{layout}"
                        commands = MockCommands(extra_signatures=[(len(prefix), f"{kind} compressed data")])
                        result = self.run_mocked(prefix + b"".join(map(compress, parts)), commands)
                        self.assertEqual(result.status, "found", result.summary)
                        files = self.recovered_bytes(result)
                        self.assertEqual(files.count(b"first"), 1)
                        self.assertEqual(files.count(b"second"), 1)

    def test_incidental_markers_do_not_hide_valid_archives(self):
        prefix = make_png()
        first = make_zip([("one.txt", b"first")])
        last = make_tar([("two.txt", b"second")])
        markers = [
            b"BZh9 is the bzip2 signature",
            b"PK\x03\x04 is a local header",
            b"PK\x05\x06 is an end record",
            b"\x1f\x8b\x08 is gzip",
            b"\xfd7zXZ\x00 is xz",
        ]
        for kind, compress in (("gzip", gzip.compress), ("bzip2", bz2.compress), ("xz", lzma.compress)):
            for index, marker in enumerate(markers):
                for layout, parts in enumerate((
                    [marker, first, last],
                    [first, marker, last],
                    [b"notes: " + marker[:2], marker[2:] + first + last],
                )):
                    with self.subTest(kind=kind, marker=index, layout=layout):
                        self.results = self.root / f"{kind}-{index}-{layout}"
                        commands = MockCommands(extra_signatures=[(len(prefix), f"{kind} compressed data")])
                        result = self.run_mocked(prefix + b"".join(map(compress, parts)), commands)
                        self.assertEqual(result.status, "found", result.summary)
                        files = self.recovered_bytes(result)
                        self.assertEqual(files.count(b"first"), 1)
                        self.assertEqual(files.count(b"second"), 1)

    def test_gzip_noise_at_boundaries_and_inside_enclosing_tar(self):
        prefix = make_png()
        noise = b"\x1f\x8b\x08" + bytes(7) + b"\x07invalid deflate"
        first = make_zip([("first.txt", b"first")])
        last = make_tar([("last.txt", b"last")])
        noisy_tar = make_tar([
            ("binary.dat", b"metadata" + noise * 101),
            ("first.txt", b"first"),
            ("last.txt", b"last"),
        ])
        cases = {
            "start": [noise, first, last],
            "gap": [b"x" + noise + first + last],
            "after-zip": [first, noise, last],
            "after-gzip": [gzip.compress(b"first"), noise, last],
            "prefixed-tar": [b"notes:" + noisy_tar],
            "split-tar": [b"x" * 65535 + noisy_tar[:257], noisy_tar[257:]],
        }
        for kind, compress in (("gzip", gzip.compress), ("bzip2", bz2.compress), ("xz", lzma.compress)):
            for label, parts in cases.items():
                with self.subTest(kind=kind, case=label):
                    self.results = self.root / f"{kind}-{label}"
                    commands = MockCommands(extra_signatures=[(len(prefix), f"{kind} compressed data")])
                    result = self.run_mocked(prefix + b"".join(map(compress, parts)), commands)
                    self.assertEqual(result.status, "found", result.summary)
                    files = self.recovered_bytes(result)
                    for value in (b"first", b"last"):
                        self.assertEqual(files.count(value), 1)

    def test_gzip_probe_limit_still_applies_to_unstructured_input(self):
        prefix = make_png()
        noise = b"\x1f\x8b\x08" + bytes(7) + b"\x07invalid deflate"
        commands = MockCommands(extra_signatures=[(len(prefix), "gzip compressed data")])
        result = self.run_mocked(prefix + gzip.compress(b"notes:" + noise * 101), commands)
        self.assertEqual(result.status, "error")
        self.assertIn("Too many possible gzip headers", result.summary)
        self.assert_no_artifacts()

    def test_embedded_gzip_probe_preserves_valid_streams_and_crc_errors(self):
        prefix = make_png()
        valid = gzip.compress(b"recovered")
        damaged = valid[:-8] + bytes([valid[-8] ^ 1]) + valid[-7:]
        noise = b"notes: \x1f\x8b\x08" + bytes(7) + b"\x07invalid deflate"
        for name, stream in (("valid", valid), ("corrupt", damaged)):
            with self.subTest(name=name):
                self.results = self.root / name
                commands = MockCommands(extra_signatures=[(len(prefix), "gzip compressed data")])
                result = self.run_mocked(prefix + gzip.compress(noise + stream), commands)
                if name == "valid":
                    self.assertEqual(result.status, "found", result.summary)
                    self.assertIn(b"recovered", self.recovered_bytes(result))
                else:
                    self.assertEqual(result.status, "error")
                    self.assert_no_artifacts()

    def test_damaged_nested_streams_still_roll_back(self):
        prefix = make_png()
        first = make_zip([("one", b"one")])
        damaged = [
            gzip.compress(b"data")[:-5],
            bz2.compress(b"data")[:-5],
            lzma.compress(b"data")[:-5],
            make_zip([("two", b"two")])[:-10],
        ]
        for data in damaged:
            with self.subTest(header=data[:6]):
                commands = MockCommands(extra_signatures=[(len(prefix), "gzip compressed data")])
                result = self.run_mocked(prefix + gzip.compress(first + data), commands)
                self.assertEqual(result.status, "error")
                self.assert_no_artifacts()

    def test_fragment_candidate_budget_includes_empty_zips(self):
        prefix = make_png()
        empty = make_zip([])
        first = make_zip([("a", b"first")])
        last = make_tar([("b", b"last")])
        cases = [
            ("limit", [empty * 100], "found"),
            ("over", [empty * 101], "error"),
            ("mixed", [first + empty * 98 + last], "found"),
            ("mixed-over", [first + empty * 101 + last], "error"),
            ("separate-runs", [empty * 50, first, empty * 50], "error"),
        ]
        for kind, compress in (("gzip", gzip.compress), ("bzip2", bz2.compress), ("xz", lzma.compress)):
            for label, parts, expected in cases:
                with self.subTest(kind=kind, case=label):
                    self.results = self.root / f"{kind}-{label}"
                    commands = MockCommands(extra_signatures=[(len(prefix), f"{kind} compressed data")])
                    result = self.run_mocked(prefix + b"".join(map(compress, parts)), commands)
                    self.assertEqual(result.status, expected, result.summary)
                    if expected == "error":
                        self.assertIn("candidate", result.summary)
                        self.assert_no_artifacts()

    def test_empty_tar_between_zip_and_tar(self):
        prefix = make_png()
        first = make_zip([("first.txt", b"first")])
        last = make_tar([("last.txt", b"last")])
        empty = make_tar([])
        cases = [
            [first + empty + last],
            [first[:45], first[45:] + empty + last[:600], last[600:]],
            [first + empty[:700], empty[700:1024] + last],
        ]
        for kind, compress in (("gzip", gzip.compress), ("bzip2", bz2.compress), ("xz", lzma.compress)):
            for index, parts in enumerate(cases):
                with self.subTest(kind=kind, case=index):
                    self.results = self.root / f"{kind}-{index}"
                    commands = MockCommands(extra_signatures=[(len(prefix), f"{kind} compressed data")])
                    result = self.run_mocked(prefix + b"".join(map(compress, parts)), commands)
                    self.assertEqual(result.status, "found", result.summary)
                    files = self.recovered_bytes(result)
                    self.assertEqual(files.count(b"first"), 1)
                    self.assertEqual(files.count(b"last"), 1)

    def test_invalid_empty_zip_after_tar_rolls_back(self):
        prefix = make_png()
        first = make_tar([("first.txt", b"first")])
        empty = make_zip([])
        for invalid in (empty[:-1], empty[:-2] + b"\x01\x00", empty[:4] + b"\x01" + empty[5:]):
            with self.subTest(record=invalid):
                commands = MockCommands(extra_signatures=[(len(prefix), "gzip compressed data")])
                result = self.run_mocked(prefix + gzip.compress(first + invalid), commands)
                self.assertEqual(result.status, "error")
                self.assert_no_artifacts()

    def test_tar_padding_and_empty_zip_between_archives(self):
        prefix = make_png()
        first = make_tar([("first.txt", b"first")])
        second = make_tar([("second.txt", b"second")])
        cases = {
            f"padding-{cut}": [first[:cut], first[cut:], second[:600], second[600:]]
            for cut in (1536, 2048, 4096, 8192)
        }
        for comment in (b"", b"archive comment"):
            buffer = io.BytesIO()
            with zipfile.ZipFile(buffer, "w") as empty:
                empty.comment = comment
            cases[f"empty-{len(comment)}"] = [first + buffer.getvalue() + second]

        for kind, compress in (("gzip", gzip.compress), ("bzip2", bz2.compress), ("xz", lzma.compress)):
            for label, parts in cases.items():
                with self.subTest(kind=kind, case=label):
                    self.results = self.root / f"{kind}-{label}"
                    commands = MockCommands(extra_signatures=[(len(prefix), f"{kind} compressed data")])
                    result = self.run_mocked(prefix + b"".join(map(compress, parts)), commands)
                    self.assertEqual(result.status, "found", result.summary)
                    files = self.recovered_bytes(result)
                    self.assertEqual(files.count(b"first"), 1)
                    self.assertEqual(files.count(b"second"), 1)


if __name__ == "__main__":
    unittest.main()
