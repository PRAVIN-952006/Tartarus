# Background Job Queue & Worker Design

This note explains how Tartarus runs image analysis asynchronously in Redis Queue (RQ) workers and exposes live progress through `GET /api/submissions/{id}`.

---

## 1. End-to-End Flow

1. **Upload (`POST /api/upload`)** validates the image, stores it atomically at `<UPLOAD_DIR>/<sha256>.bin`, saves the `Submission` document in MongoDB with `status="queued"`, and enqueues `app.workers.analysis.analyze_submission(submission_id)` onto RQ's `default` queue.
   - Deduplicated uploads (identical `sha256` + `options_hash`) return the existing submission without re-enqueueing duplicate jobs.
   - If Redis is unreachable during enqueue, the new submission is marked `"failed"` and the API returns `503` so jobs are never silently stranded in `"queued"`.
2. **Worker (`rq worker --url "$REDIS_URL" default`)** executes `analyze_submission(submission_id)`:
   - Loads registered analyzers from `app.analyzers` (with a minimal stub fallback in `app/workers/analyzer_stub.py` until `#159` merges).
   - Atomically claims the submission (`queued → running`) and records `planned_analyzers` via `SubmissionRepository.claim_for_processing()`. This guarantees idempotency if a job is ever redelivered.
   - Runs each analyzer sequentially in an isolated child process, writing each `ToolResult` to MongoDB immediately as it finishes.
   - Marks the submission `"completed"` when all analyzers have been processed (or `"failed"` only if the uploaded file cannot be found or the passphrase cannot be decrypted).
3. **Polling (`GET /api/submissions/{id}`)** reads the `Submission` and all persisted `ToolResult` documents:
   - Maps internal `"completed"` to `"done"` with `progress: 100`.
   - While `"running"`, computes `progress = min(99, 100 * completed_tools // planned_analyzers)` so the bar only reaches `100` once the submission itself transitions to `"done"`.
   - Returns every finished `ToolResult` incrementally so the frontend can stream cards in as tools finish.

---

## 2. Security & Secret Handling

- **Opaque Redis payloads:** Only `submission_id` is placed in Redis. File paths are derived inside the worker from `settings.upload_dir`, preventing path-injection via queue payloads.
- **No plaintext passphrases in Redis:** Optional passphrases are already Fernet-encrypted at rest in MongoDB (`Submission.encrypted_password`) by the upload service. The worker decrypts the passphrase in memory using `UPLOAD_PASSWORD_KEY`, passes it through `AnalyzerContext`, and scrubs any accidental occurrences of the passphrase from tool summaries, text output, and metadata before saving `ToolResult`s.

---

## 3. Two-Level Timeouts & Crash Isolation

- **Per-tool process isolation (`run_analyzer_isolated`):** Each analyzer executes in a spawned child process with its own POSIX session (`os.setsid()`). If a tool hangs, we send `SIGTERM` to its entire process group, wait briefly for cleanup, and escalate to `SIGKILL` — preventing orphaned subprocesses (like `binwalk` or `steghide`) from lingering after a timeout.
- **Global soft + hard budget:** RQ enforces a hard job timeout (`JOB_TIMEOUT_SECONDS`, default `300s`). Inside the worker, we enforce a soft global deadline (`JOB_TIMEOUT_SECONDS - 15s`) and clamp each tool's timeout to `min(analyzer.timeout, remaining_budget)`. If the global budget runs out, remaining analyzers are recorded with `status="error"` (`analyzer_status="timeout"`) and the submission still finalizes cleanly instead of being abruptly killed by RQ.
- **Fault isolation:** An unhandled exception, non-zero exit, malformed return type, or oversized output (`> 2 MB`) in one analyzer produces a single error `ToolResult` and never aborts the rest of the pipeline.

---

## 4. Compatibility With `#159`

`load_analyzers()` tries `app.analyzers.base` / `app.analyzers.registry` first and falls back to `app.workers.analyzer_stub` only when `app.analyzers` is not yet merged. Context construction (`_build_context`) and result serialization (`_serialize_result`) handle both Pydantic `BaseModel` and `dataclass` results so switching over to the winning `#159` plugin contract requires zero worker rewrites.
