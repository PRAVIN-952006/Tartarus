# Adding an Analyzer Plugin

Every forensic and steganography tool in Tartarus is a self-contained plugin under `backend/app/analyzers/`. Adding a new tool requires **one new Python file** and **zero changes to core code**.

---

## 1. Quickstart (5 Minutes)

1. Create a new file in `backend/app/analyzers/<your_tool>.py` (do not start the filename with `_`).
2. Subclass `BaseAnalyzer` and decorate it with `@register_analyzer`.
3. Define `name`, `label`, and `supported_mimes`, then implement `run(self, ctx)`.
4. Add unit tests in `backend/tests/test_<your_tool>.py`.
5. Run `uv run ruff check . && uv run pytest` inside `backend/`.

The registry (`AnalyzerRegistry.discover()`) automatically imports every non-private module in `backend/app/analyzers/` and registers every concrete `BaseAnalyzer` subclass it finds.

---

## 2. The Plugin Contract

### `BaseAnalyzer` Class Attributes

| Attribute | Type | Required | Default | Rules / Notes |
| :--- | :--- | :---: | :--- | :--- |
| `name` | `str` | Yes | — | Unique ID matching `^[a-z0-9_.-]{1,64}$` (not `.` or `..`). Used as `ToolResult.tool` in MongoDB. |
| `label` | `str` | Yes | — | Human-readable display name shown in the UI (e.g. `"ExifTool"`). |
| `supported_mimes` | `frozenset[str]` | Yes | — | Non-empty set of MIME types. Supports exact types (`"image/png"`), type wildcards (`"image/*"`), or `"*/*"`. |
| `needs_password` | `bool` | No | `False` | When `True`, the plugin is skipped automatically if the upload has no passphrase. |
| `deep_only` | `bool` | No | `False` | When `True`, the plugin runs only when the user enables **Deep analysis** on upload. |
| `timeout` | `float` | No | `30.0` | Positive finite timeout in seconds. Enforced by the worker and passed to `run_tool()`. |

> **Fail-fast validation:** Missing `label`, empty `supported_mimes`, invalid `name`, duplicate `name`, or non-positive/NaN `timeout` raise `ValueError` at discovery time so misconfigured plugins never fail silently.

### `AnalyzerContext` (What You Receive)

`run(self, ctx: AnalyzerContext)` receives an immutable context object:

| Field | Type | Meaning |
| :--- | :--- | :--- |
| `ctx.file_path` | `Path` | Path to the uploaded image on disk (treat as read-only). |
| `ctx.result_dir` | `Path` | Directory where your analyzer may write extracted files or preview images. |
| `ctx.mime` | `str` | MIME type of the uploaded file (use `ctx.normalized_mime` for lowercase without parameters). |
| `ctx.deep` | `bool` | `True` when the user enabled deep analysis. |
| `ctx.password` | `str \| None` | Optional decrypted passphrase (`repr=False` so it stays out of logs). Never log or include `ctx.password` in `summary`, `output`, or `meta`. |
| `ctx.submission_id` | `str` | Optional submission identifier for correlation. |

### `AnalyzerResult` (What You Return)

| Field | Type | Required | Notes |
| :--- | :--- | :---: | :--- |
| `status` | `Literal["found", "nothing", "error", "timeout", "skipped"]` | Yes | Pick `"found"` when you discover hidden data or suspicious artifacts, `"nothing"` when the tool ran cleanly with no findings, `"error"` when the tool failed on bad input, `"timeout"` if timed out. (`"skipped"` is normally produced by the registry.) |
| `summary` | `str` | Yes | 1–500 character one-line summary shown in the UI. Must not be blank. |
| `output` | `str` | No | Full text output (e.g. CLI stdout or formatted details). |
| `files` | `list[str]` | No | Paths **relative to `ctx.result_dir`** (e.g. `["bitplanes/r0.png"]`). Absolute paths and `..` segments are rejected. |
| `meta` | `dict[str, Any]` | No | Structured JSON-serializable metadata for the UI or downstream tools. |

The worker converts every `AnalyzerResult` into the database `ToolResult` model via `result.to_tool_result(submission_id=..., tool=analyzer.name, duration_ms=...)`.

---

## 3. Minimal Example (Pure Python)

See `backend/app/analyzers/file_size.py` for the working reference implementation:

```python
from stat import S_ISREG

from app.analyzers.base import AnalyzerContext, AnalyzerResult, BaseAnalyzer
from app.analyzers.registry import register_analyzer


@register_analyzer
class FileSizeAnalyzer(BaseAnalyzer):
    name = "file_size"
    label = "File Size"
    supported_mimes = frozenset({"image/*"})
    timeout = 5.0

    def run(self, ctx: AnalyzerContext) -> AnalyzerResult:
        try:
            info = ctx.file_path.stat()
        except OSError:
            return AnalyzerResult(status="error", summary="Unable to inspect uploaded file")

        if not S_ISREG(info.st_mode):
            return AnalyzerResult(status="error", summary="Uploaded path is not a regular file")

        size = info.st_size
        return AnalyzerResult(
            status="nothing",
            summary=f"File size: {size} bytes",
            output=f"Size: {size} bytes\n",
            meta={"size_bytes": size},
        )
```

---

## 4. Running External CLI Tools Safely

If your analyzer wraps a system binary (`exiftool`, `steghide`, `zsteg`, `binwalk`, `strings`, etc.):

- **Always use `app.utils.runner.run_tool()`** — never call `subprocess.run(..., shell=True)`. CI actively blocks `shell=True` anywhere in `backend/`.
- Pass `timeout=self.timeout` and `cwd=ctx.result_dir` when the tool extracts files.
- Never write `ctx.password` into logs, `output`, or exception messages.

```python
from app.analyzers.base import AnalyzerContext, AnalyzerResult, BaseAnalyzer
from app.analyzers.registry import register_analyzer
from app.utils.runner import run_tool


@register_analyzer
class ExifToolAnalyzer(BaseAnalyzer):
    name = "exiftool"
    label = "ExifTool"
    supported_mimes = frozenset({"image/jpeg", "image/png", "image/webp"})
    timeout = 15.0

    def run(self, ctx: AnalyzerContext) -> AnalyzerResult:
        proc = run_tool(
            ["exiftool", "-j", str(ctx.file_path)],
            timeout=self.timeout,
        )
        if proc.timed_out:
            return AnalyzerResult(status="timeout", summary="ExifTool timed out")
        if proc.returncode != 0:
            return AnalyzerResult(
                status="error",
                summary=f"ExifTool exited with code {proc.returncode}",
                output=proc.stderr,
            )
        return AnalyzerResult(
            status="nothing",
            summary="Metadata extracted",
            output=proc.stdout,
        )
```

---

## 5. Writing Extracted Files

When your analyzer creates files (for example bit-plane PNGs or carved archives):

1. Write them inside a subfolder of `ctx.result_dir`, e.g. `out_dir = ctx.result_dir / self.name`.
2. Create `out_dir.mkdir(parents=True, exist_ok=True)`.
3. Return **relative** POSIX paths in `AnalyzerResult.files` (for example `f"{self.name}/r0.png"`).

---

## 6. Testing Your Analyzer

Every new analyzer should include unit tests in `backend/tests/test_<your_tool>.py` covering:

1. **Discovery:** `assert "<your_tool>" in get_default_registry()`
2. **Skipping:** MIME mismatch, `deep=False` (if `deep_only = True`), and missing password (if `needs_password = True`).
3. **Happy path & error path:** valid sample input plus a missing/corrupt file case.

Run the same checks CI runs:

```bash
cd backend
uv run ruff check .
uv run pytest
```

---

## 7. Bounded Concurrency and Resource Management

Analyzer execution is bounded globally across concurrent uploads by `BoundedAnalyzerRunner` in `backend/app/analyzers/concurrency.py`, which wraps process-isolated `run_analyzer()`:

- **Global configurable limit**: Set `ANALYZER_MAX_WORKERS` (or `settings.analyzer_max_workers`, positive integer, default `8`) or call `configure_max_concurrent_analyzers(n)`. Reconfiguration updates the shared `BoundedAnalyzerRunner` in place via a `threading.Condition` slot counter, preserving all occupied slots and waiting callers so a limit change while busy never allows extra concurrent runs.
- **Eligibility & error isolation**: `BoundedAnalyzerRunner.run()` delegates `skip_reason()` and `supports_mime()` checks to `run_analyzer()` rather than duplicating eligibility logic. If a plugin's eligibility check raises an ordinary exception, `run_analyzer()` converts it into `AnalyzerResult(status="error", ...)` so subsequent healthy analyzers in `run_all()` still execute.
- **Waiting callers & cancellation before execution**: Callers waiting for a slot block on the shared condition and poll `cancel_event`. If `cancel_event` is set while waiting, the caller returns `AnalyzerResult(status="skipped", summary="Cancelled before execution")` without spawning a subprocess or leaking a slot.
- **Cancellation during execution**: When `cancel_event` is set while a child process is running, `run_analyzer()` terminates the process group (`SIGTERM` → wait → `SIGKILL` → reap) and returns `AnalyzerResult(status="skipped", ...)` only after the child process has exited.
- **Timeouts & cleanup**: When `analyzer.timeout` expires, `_terminate_process_group()` terminates and reaps the child process group. Because slot release happens in `finally:` **after** `run_analyzer()` returns, cancellation during timeout cleanup never interrupts cleanup or releases capacity early.

Run the dedicated concurrency tests from `backend/`:

```bash
uv run --locked pytest tests/test_analyzer_concurrency.py -v
```
