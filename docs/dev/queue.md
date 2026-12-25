# Background Job Queue & Worker Design

This note explains how Tartarus runs image analysis asynchronously in Redis Queue (RQ) workers and exposes live progress through `GET /api/submissions/{id}`.

---

## 1. End-to-End Flow

1. **Upload (`POST /api/upload`)** validates the image, stores it atomically at `<UPLOAD_DIR>/<sha256>.bin`, saves the `Submission` document in MongoDB with `status="queued"`, and enqueues `app.workers.analysis.analyze_submission(submission_id)` onto RQ's `default` queue.
   - Deduplicated uploads (identical `sha256` + `options_hash`) return the existing submission without re-enqueueing duplicate jobs.
   - If Redis is unreachable during enqueue, the new submission is marked `"failed"` and the API returns `503` so jobs are never silently stranded in `"queued"`. A subsequent identical re-upload atomically transitions `failed → queued` and retries enqueueing.
2. **Worker (`rq worker --url "$REDIS_URL" default`)** executes `analyze_submission(submission_id)`:
   - Loads registered analyzers via `app.analyzers.registry.discover_analyzers()` (with a minimal stub fallback in `app/workers/analyzer_stub.py` if the registry module is unavailable).
   - Atomically claims the submission (`queued → running`) and records `planned_analyzers` via `SubmissionRepository.claim_for_processing()`. This guarantees idempotency if a job is ever redelivered.
   - Skips any analyzer whose `ToolResult` is already persisted for `submission_id`, so retrying a partially failed submission resumes cleanly without inserting duplicate tool results.
   - Runs each remaining analyzer sequentially in an isolated child process, writing each `ToolResult` to MongoDB immediately as it finishes.
   - Marks the submission `"completed"` when all analyzers have been processed (or `"failed"` if setup, file lookup, or passphrase decryption fails).
3. **Polling (`GET /api/submissions/{id}`)** reads the `Submission` and all persisted `ToolResult` documents:
   - Checks both `status == "expired"` and `expires_at <= now` **before** fetching tool results, returning `status: "expired"` with `results: []` so expired data is never exposed.
   - Maps internal `"completed"` to `"done"` with `progress: 100`.
   - While `"running"`, computes `progress = min(99, 100 * completed_tools // planned_analyzers)` so the bar only reaches `100` once the submission itself transitions to `"done"`.
   - Returns every finished `ToolResult` incrementally so the frontend can stream cards in as tools finish.

---

## 2. Security & Secret Handling

- **Opaque Redis payloads:** Only `submission_id` is placed in Redis (with hyphenated job IDs `analyze-<submission_id>` to satisfy RQ's no-colon rule). File paths are derived inside the worker from `settings.upload_dir`, preventing path-injection via queue payloads.
- **No plaintext passphrases in Redis:** Optional passphrases are already Fernet-encrypted at rest in MongoDB (`Submission.encrypted_password`) by the upload service. The worker decrypts the passphrase in memory using `UPLOAD_PASSWORD_KEY`, passes it through `AnalyzerContext`, scrubs any accidental occurrences of the passphrase from tool summaries, text output, metadata, and generated filenames (renaming matching artifacts on disk under `result_dir` so links stay valid) before saving `ToolResult`s.

---

## 3. Two-Level Timeouts & Crash Isolation

- **Per-tool process isolation (`run_analyzer_isolated`):** Each analyzer executes in a spawned child process with its own POSIX session (`os.setsid()`). If a tool hangs, we send `SIGTERM` to its entire process group, wait for both the child and every process in its group to exit, and escalate to `SIGKILL` across the entire process group if any descendant remains alive — preventing orphaned subprocesses (like `binwalk` or `steghide`) from lingering after a timeout.
- **Global soft + hard budget:** RQ enforces a hard job timeout (`JOB_TIMEOUT_SECONDS`, default `300s`). Inside the worker, we enforce a soft global deadline (`JOB_TIMEOUT_SECONDS - 15s`) and clamp each tool's timeout to `min(analyzer.timeout, remaining_budget)`. If the global budget runs out, remaining analyzers are recorded with `status="error"` (`analyzer_status="timeout"`) and the submission still finalizes cleanly instead of being abruptly killed by RQ.
- **Fault isolation:** An unhandled exception, non-zero exit, malformed return type, or oversized output (`> 2 MB`) in one analyzer produces a single error `ToolResult` and never aborts the rest of the pipeline.

---

## 4. Compatibility With `#159`

`load_analyzers()` tries `app.analyzers.base` / `app.analyzers.registry` first and falls back to `app.workers.analyzer_stub` only when `app.analyzers` is not yet merged. Context construction (`_build_context`) and result serialization (`_serialize_result`) handle both Pydantic `BaseModel` and `dataclass` results so switching over to the winning `#159` plugin contract requires zero worker rewrites.
