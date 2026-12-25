# Analyzer Plugin Quickstart

This quickstart gives you a working, uniquely named starter plugin and matching unit test that you can copy straight into the repository without editing any existing files.

For the full contract specification (`BaseAnalyzer`, `AnalyzerContext`, `AnalyzerResult`, and `run_tool`), see [Adding an Analyzer Plugin](adding-an-analyzer.md).

---

## 1. Create the Starter Plugin

Save this file as `backend/app/analyzers/starter_marker_scan.py`:

```python
"""Starter analyzer that scans uploaded bytes for a TARTARUS{ marker."""

from __future__ import annotations

from app.analyzers.base import AnalyzerContext, AnalyzerResult, BaseAnalyzer
from app.analyzers.registry import register_analyzer


@register_analyzer
class StarterMarkerScanAnalyzer(BaseAnalyzer):
    """Minimal copyable starter plugin looking for ``TARTARUS{`` markers."""

    name = "starter_marker_scan"
    label = "Starter Marker Scan"
    supported_mimes = frozenset({"image/*"})
    needs_password = False
    deep_only = False
    timeout = 5.0

    def run(self, ctx: AnalyzerContext) -> AnalyzerResult:
        try:
            data = ctx.file_path.read_bytes()
        except OSError:
            return AnalyzerResult(
                status="error",
                summary="Unable to read uploaded file",
            )

        offset = data.find(b"TARTARUS{")
        if offset != -1:
            return AnalyzerResult(
                status="found",
                summary=f"Found TARTARUS{{ marker at byte offset {offset}",
                output=f"Matched b'TARTARUS{{' at offset {offset}\n",
                meta={"offset": offset, "bytes_scanned": len(data)},
            )

        return AnalyzerResult(
            status="nothing",
            summary="No marker found",
            meta={"bytes_scanned": len(data)},
        )
```

---

## 2. Add the Starter Test

Save this file as `backend/tests/test_starter_marker_scan.py`:

```python
"""Unit tests for StarterMarkerScanAnalyzer."""

from __future__ import annotations

from pathlib import Path

from app.analyzers import AnalyzerContext, get_default_registry, run_analyzer


def test_starter_marker_scan_discovers_and_runs(tmp_path: Path) -> None:
    get_default_registry.cache_clear()
    registry = get_default_registry()
    assert "starter_marker_scan" in registry
    analyzer = registry.get("starter_marker_scan")

    result_dir = tmp_path / "results"
    result_dir.mkdir()

    flagged = tmp_path / "flagged.png"
    flagged.write_bytes(b"\x89PNG\r\n\x1a\nTARTARUS{quickstart_ok}")
    found = run_analyzer(
        analyzer,
        AnalyzerContext(file_path=flagged, result_dir=result_dir, mime="image/png"),
    )
    assert found.status == "found"
    assert found.meta["offset"] == 8

    clean = tmp_path / "clean.png"
    clean.write_bytes(b"\x89PNG\r\n\x1a\nhello")
    nothing = run_analyzer(
        analyzer,
        AnalyzerContext(file_path=clean, result_dir=result_dir, mime="image/png"),
    )
    assert nothing.status == "nothing"

    skipped = run_analyzer(
        analyzer,
        AnalyzerContext(
            file_path=flagged, result_dir=result_dir, mime="application/pdf"
        ),
    )
    assert skipped.status == "skipped"
```

---

## 3. Run Checks

From `backend/`:

```bash
uv run --locked ruff check .
uv run --locked pytest tests/test_starter_marker_scan.py -q
```
