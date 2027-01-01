"""Carving security tests; optional end-to-end tests use the actual CLI binaries."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import unittest
import warnings
import zipfile
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from app.analyzers.base import AnalyzerContext
from app.analyzers.carving import (
    Artifacts,
    Budget,
    CarvingAnalyzer,
    UnsafeCarving,
    inspect_foremost,
    parse_audit,
    parse_signatures,
    safe_member,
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
    ):
        self.files = files or []
        self.zip_offsets = zip_offsets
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


if __name__ == "__main__":
    unittest.main()
