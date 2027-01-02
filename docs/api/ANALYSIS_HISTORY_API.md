# Analysis History API
This document describes the analysis-history API and database persistence behavior in the backend implementation inspected for this contribution.

## 1. Overview

The history API exposes three endpoints: GET /api/history, GET /api/history/{submission_id}, and DELETE /api/history/{submission_id}.

History records are created by the analysis service when database persistence succeeds. A successful analysis response does not necessarily mean that a history record was saved.

### Authorization contract

All history endpoints require a verified bearer access token (`Authorization: Bearer <access-token>`) and operate only on records owned by the authenticated user:

- The owner filter is applied inside the SQL query (`code_submissions.user_id = authenticated user`), not after retrieval.
- A record that belongs to another user and a record that does not exist are indistinguishable: detail and delete both return HTTP 404.
- Records created before authentication existed have no owner and are invisible to every regular user. See [SECURITY.md](../../SECURITY.md) for the authentication design, legacy-record policy and local development mode.

## 2. History List

### Endpoint

GET /api/history

Returns recent persisted analysis records.

### Query parameters

| Parameter | Type | Default | Constraints / Description |
|---|---|---:|---|
| `limit` | Integer | `20` | Page size (`1 <= limit <= 100`); values outside `[1, 100]` return HTTP `422` |
| `cursor` | String \| null | `null` | Opaque keyset pagination cursor (max length `512`) returned by `next_cursor` |
| `q` | String \| null | `null` | Case-insensitive substring match against `title` or `code` (max length `255`) |
| `start_date` | Date \| null | `null` | Inclusive UTC calendar start date (`YYYY-MM-DD`) |
| `end_date` | Date \| null | `null` | Inclusive UTC calendar end date (`YYYY-MM-DD`); must be `>= start_date` |
| `time_complexity` | String \| null | `null` | Exact time complexity filter (max length `64`) |
| `space_complexity` | String \| null | `null` | Exact space complexity filter (max length `64`) |
| `confidence` | String \| null | `null` | Confidence filter (`HIGH`, `MEDIUM`, `LOW`, `UNSUPPORTED`) |
| `analysis_status` | String \| null | `null` | Headline `analysis_status` filter (including `LEGACY_RECORD`) |
| `project_id` | String \| null | `null` | Filter by owned `project_id` (foreign or missing project returns HTTP `404`) |

### Cursor semantics & query behavior

The route uses deterministic keyset pagination:

1. Queries `AnalysisResult` records inner-joined to `CodeSubmission`, scoped to `CodeSubmission.user_id == current_user.id`.
2. Applies any supplied search/filter predicates.
3. If `cursor` is provided, decodes and validates the URL-safe Base64 (unpadded) JSON payload `{"created_at": "<UTC ISO-8601 timestamp>", "id": "<analysis_result_id>"}` and filters to records strictly after the cursor in descending order:
   - `AnalysisResult.created_at < cursor_created_at`, or
   - `AnalysisResult.created_at == cursor_created_at AND AnalysisResult.id < cursor_id`.
   Malformed, empty, non-JSON, missing-field, or timezone-naive cursors return HTTP `422 Unprocessable Entity` with `{"detail": "Invalid history cursor."}`.
4. Orders deterministically by `(AnalysisResult.created_at DESC, AnalysisResult.id DESC)` so records sharing an identical timestamp keep a stable order across pages and concurrent insertions do not shift subsequent pages.
5. Fetches `limit + 1` rows; if more than `limit` rows are returned, truncates `items` to `limit` and sets `next_cursor` to the encoded `(created_at, id)` of the last returned item; otherwise sets `next_cursor` to `null`.

Because every `AnalysisResult` requires a valid `submission_id` (`NOT NULL` foreign key to `code_submissions.id`) and ownership is derived solely from `CodeSubmission.user_id`, the list query inner-joins `CodeSubmission` and every returned record has a matching submission. The `code_snippet` contains the first 120 characters of the associated submission's `code`, followed by `...` when the source is longer, and `title` is read directly from `CodeSubmission.title` without unreachable fallback placeholders.

### Response

A successful request returns a `HistoryPageResponse` JSON object containing `items` (`HistoryItemResponse[]`) and `next_cursor` (`string | null`).

> **Contract change note:** Legacy versions of `GET /api/history` returned a bare JSON array of `HistoryItemResponse` objects. Consumers must now read `response.items` for the page records and pass `response.next_cursor` back as `?cursor=...` to retrieve subsequent pages until `next_cursor` is `null`.

Example structure (illustrative values):

```json
{
  "items": [
    {
      "id": "analysis-result-uuid",
      "submission_id": "submission-uuid",
      "title": "Sorting example",
      "code_snippet": "def sort_items(items): return sorted(items)",
      "time_complexity": "O(n log n)",
      "space_complexity": "O(n)",
      "confidence": "HIGH",
      "created_at": "2026-11-25T12:30:00Z"
    }
  ],
  "next_cursor": "eyJjcmVhdGVkX2F0IjoiMjAyNi0xMS0yNVQxMjozMDowMCswMDowMCIsImlkIjoiYW5hbHlzaXMtcmVzdWx0LXV1aWQifQ"
}
```

### Frontend pagination usage

`frontend/lib/api.ts` exposes `getHistory(filters, cursor, limit = 20): Promise<HistoryPage>`, sending `limit`, any non-empty filters, and `cursor` when present. `frontend/components/HistoryDrawer.tsx` renders an incremental **Load more** control whenever `next_cursor` is non-null, tracks a loading-more state (`Loading...`, disabled button, single-flight guard), deduplicates incoming items by result `id` only (preserving distinct results that share a `submission_id`), and discards stale in-flight page responses if filters are changed or history is refreshed.



## 3. History Detail

### Endpoint

GET /api/history/{submission_id}

Returns the stored analysis result associated with the supplied submission ID.

### Not found behavior

If no matching analysis result exists for the authenticated user, the endpoint returns HTTP 404 with the detail message Analysis result not found. A result owned by another user returns the same response, so record existence is not disclosed.

### Example

Request:

```bash
curl -X GET "http://localhost:8000/api/history/submission-uuid"
```

Successful response (`200 OK`):

```json
{
  "id": "analysis-result-uuid",
  "submission_id": "submission-uuid",
  "title": "Sorting example",
  "code": "def sort_items(items): return sorted(items)",
  "time_complexity": "O(n log n)",
  "space_complexity": "O(n)",
  "confidence": "HIGH",
  "complexity_reasoning": "Example reasoning",
  "statistics": {},
  "structure": {},
  "graph_data": {},
  "detected_patterns": [],
  "optimization_suggestions": [],
  "created_at": "2026-11-25T12:30:00"
}
```

### Response fields

The response uses HistoryDetailResponse and includes:

- id and submission_id
- title and original code
- time_complexity and space_complexity
- confidence and complexity_reasoning
- statistics and structure
- graph_data
- detected_patterns and optimization_suggestions
- created_at

Because `AnalysisResult.submission_id` is `NOT NULL` and ownership is enforced through the `CodeSubmission` inner join, `title` and `code` are always read directly from the associated `CodeSubmission` without fallback values.


## 4. Delete History Entry

### Endpoint

DELETE /api/history/{submission_id}

Deletes the CodeSubmission associated with the supplied submission ID.

### Behavior

- If the submission exists, it is deleted and the database transaction is committed.
- The SQLAlchemy relationship uses cascade all, delete-orphan for associated analysis results.
- The AnalysisResult foreign key also declares ON DELETE CASCADE.
- A successful deletion returns HTTP 204 No Content.
- If the submission does not exist, the endpoint returns HTTP 404 with the detail message Submission not found.

### Example

Request:

```bash
curl -i -X DELETE "http://localhost:8000/api/history/submission-uuid"
```

Successful response:

```http
HTTP/1.1 204 No Content
```

The response has no body.

### Important distinction

The delete endpoint looks up a CodeSubmission, not an AnalysisResult ID. Supply the submission_id returned by the analysis or history API.

### Frontend usage

The workbench calls this endpoint through `deleteHistoryItem()` in `frontend/lib/api.ts`. The helper resolves `"deleted"` for HTTP 204 and `"not_found"` for HTTP 404 (the `HistoryDeleteOutcome` type in `frontend/types/analysis.ts`), and throws an `Error` carrying the server `detail` for any other status or network failure.

`frontend/components/HistoryDrawer.tsx` exposes it as a delete button on each history item:

- The button stops event propagation, so it never triggers the item's restore (or compare-select) handler.
- Deletion requires an inline confirmation that names the record (title, saved time, time complexity and the first eight characters of the submission ID). Focus moves to **Cancel**; **Escape** or **Cancel** closes it.
- While the request is in flight both actions are disabled and the confirm button shows a pending state.
- The item is removed from the drawer only after the API reports `"deleted"` or `"not_found"`. A `"not_found"` outcome is reported as "already deleted or no longer available" rather than as an error.
- Any other failure keeps the item, shows the error inline and offers a retry.

![History drawer delete confirmation](../assets/history-delete/history-delete-confirmation.png)

Deletion is owner-scoped: the backend deletes a submission only when it belongs to the authenticated user. Deleting a foreign or nonexistent submission returns HTTP 404, and the UI reports that outcome as "already deleted or no longer available" without disclosing which case occurred. See the authentication and history authorization contract in `SECURITY.md`.


## 5. Response Schemas

The response models are defined in backend/app/schemas/project.py.

### HistoryPageResponse

| Field | Type | Description |
|---|---|---|
| `items` | array of `HistoryItemResponse` | Ordered page of history items for the current request |
| `next_cursor` | string \| null | Opaque cursor for the next page, or `null` when no more items remain |

### HistoryItemResponse

| Field | Type | Description |
|---|---|---|
| id | string | Analysis result ID |
| submission_id | string | Associated submission ID |
| title | string | Submission title |
| code_snippet | string | Short preview of submitted code |
| time_complexity | string | Reported time complexity |
| space_complexity | string | Reported space complexity |
| confidence | string | Analysis confidence value |
| created_at | datetime | Analysis result creation timestamp |

### HistoryDetailResponse

The detail response includes all the following fields:

| Field | Type |
|---|---|
| id | string |
| submission_id | string |
| title | string |
| code | string |
| time_complexity | string |
| space_complexity | string |
| confidence | string |
| complexity_reasoning | string |
| statistics | object |
| structure | object |
| graph_data | object |
| detected_patterns | array of strings |
| optimization_suggestions | array of strings |
| comparison_snapshot | object \| null |
| provenance | object \| null |
| analysis_snapshot | object \| null |
| metrics_status | string |
| metrics_schema_version | string \| null |
| metrics_status_reason | string \| null |
| created_at | datetime |

Both response models use Pydantic from-attributes serialization.

### Stored metrics status

`scope_metrics` and `project_metrics` are returned inside `comparison_snapshot` and `analysis_snapshot.analysis`, exactly as they were saved. `metrics_status` says whether they can be trusted:

| `metrics_status` | When | `metrics_schema_version` |
|---|---|---|
| `AVAILABLE` | The version is supported and the payload matches it | The stored version |
| `UNAVAILABLE_LEGACY` | The record predates provenance, so its metrics have no known version | `null` |
| `UNSUPPORTED_VERSION` | The server does not support the stored version | The stored version |
| `MALFORMED` | The version or payload is missing, invalid, or would be altered by the schema | The stored version, or `null` if unreadable |

`metrics_status_reason` explains every status except `AVAILABLE`, where it is `null`. Snapshots are returned unmodified in all cases, so clients must check `metrics_status` before showing the metrics in them. The server does not substitute zeros or recompute missing metrics.


## 6. Persistence Lifecycle

The persistence workflow is implemented in backend/app/services/analysis_service.py.

When a database session is supplied to the analysis service and analysis succeeds, the service:

1. Creates a CodeSubmission record.
2. Adds the submission to the database session.
3. Flushes the session to obtain the submission ID.
4. Creates an AnalysisResult containing the analysis output.
5. Adds the analysis result to the session.
6. Commits the transaction.
7. Sets `submission_id` on the analysis response, sets `persistence_status` to `"saved"`, and keeps `persistence_warning` as `null` after the commit succeeds.

Syntax errors return an unsuccessful analysis response (`success: false`) and do not enter this persistence workflow (`persistence_status` remains `null`).

If the analysis service is called without a database session (`db=None`), it returns the analysis response with `persistence_status` set to `"skipped"` and `persistence_warning` as `null` without saving a history record.

## 7. Persistence Status Contract and Failure Behavior

`AnalyzeResponse` (defined in `backend/app/schemas/analysis.py`) exposes two optional fields to communicate whether an analysis result was persisted to history:

| Field | Type | Description |
|---|---|---|
| `persistence_status` | `"saved" \| "failed" \| "skipped" \| null` | Outcome of persisting the analysis to history (`null` when analysis did not enter persistence, such as syntax errors). |
| `persistence_warning` | `string \| null` | Safe, user-facing warning message when `persistence_status` is `"failed"`; `null` otherwise. |

### Status values

- `"saved"`: Both `CodeSubmission` and `AnalysisResult` were committed to the database, and `submission_id` is populated on the response.
- `"skipped"`: No database session was supplied to `AnalysisService.analyze_code()`, so persistence was intentionally bypassed (`submission_id` is `null`).
- `"failed"`: Static analysis succeeded, but persisting the history record failed during `flush()` or `commit()`.

### Failure-reporting behavior

If an exception occurs during persistence, `AnalysisService.analyze_code()` (`backend/app/services/analysis_service.py`):

1. Rolls back the database session (`db.rollback()`).
2. Logs the full exception server-side via `logger.exception("Failed to persist analysis result to database")`.
3. Sets `submission_id` to `null`.
4. Sets `persistence_status` to `"failed"`.
5. Sets `persistence_warning` to `"Analysis succeeded, but saving to history failed. This result will not appear in your analysis history."` (without leaking internal database error details to API clients).
6. Returns the completed analysis response (`success: true`) so clients still receive the complexity analysis while being explicitly informed that history persistence failed (addressing [issue #16](https://github.com/KartikeyG-world/pycode-intelligence-workbench/issues/16)).



## 8. Database Configuration

The database engine is configured through the DATABASE_URL setting in backend/app/core/config.py.

- The default database URL is sqlite+pysqlite:///./complexity.db.
- DATABASE_URL can be supplied through an environment variable or the configured .env file to select another SQLAlchemy database URL.
- The settings configuration specifies env_file=".env"; this relative path is resolved from the process working directory, not automatically from the backend directory.
- The SQLAlchemy engine is configured with pool_pre_ping enabled. SQLite connections use check_same_thread=False.
- For SQLite, a connect event listener runs PRAGMA foreign_keys=ON on every new DBAPI connection, so declared foreign keys and their ON DELETE CASCADE / SET NULL actions are enforced locally as they are on PostgreSQL. An insert with a non-existent project_id or submission_id is rejected.
- Database sessions use autocommit=False, autoflush=False, and expire_on_commit=False.

The database session dependency closes the session after the request. See backend/app/db/database.py for the engine, session factory, and dependency implementation.

## 9. Database Initialization and Migrations

During application startup, backend/app/main.py performs a database connectivity check using SELECT 1.

- For SQLite, the application creates missing tables using SQLAlchemy Base.metadata.create_all.
- Startup database connection failures are logged as warnings, and the application continues starting.
- The repository contains the Alembic migration chain at backend/alembic/versions/: `c79742664bb5` (initial schema), `d8912ef54321` (comparison snapshot), `baf001584dee` (analysis provenance), `5f3c9a1d7e42` (authentication identity and submission ownership), and `9a4e7c2b1d08` (enforce `NOT NULL` on `analysis_results.submission_id`).
- The migration environment reads the database URL from application settings; `backend/alembic.ini` supplies the script location.
- The ownership migration (`5f3c9a1d7e42`) is non-destructive: existing rows keep NULL ownership and remain inaccessible to regular users.
- Every `AnalysisResult` requires a valid `CodeSubmission` (`analysis_results.submission_id` is `NOT NULL`, referencing `code_submissions.id` with `ON DELETE CASCADE`), and record ownership comes exclusively from `CodeSubmission.user_id`.
- Before altering `analysis_results.submission_id` to `NOT NULL` via `batch_alter_table`, migration `9a4e7c2b1d08` counts rows where `submission_id IS NULL` and rows where a non-null `submission_id` points to a missing `code_submissions.id` (disjoint predicates so the total never double-counts). If any invalid rows exist, the upgrade aborts with an error reporting both counts and the total, and leaves the schema and rows unchanged.
- Why nothing is deleted or reassigned automatically: orphaned or dangling `analysis_results` rows cannot be safely attributed to an owner or repaired automatically without risking data loss or unauthorized cross-user exposure. Affected records must be resolved through an explicit, approved recovery process before re-running the migration.
- Inspect affected records before retrying the migration with:

```sql
SELECT ar.id, ar.submission_id, ar.created_at
FROM analysis_results ar
LEFT JOIN code_submissions cs ON cs.id = ar.submission_id
WHERE ar.submission_id IS NULL OR cs.id IS NULL;
```

Apply migrations from `backend/` with `uv run alembic upgrade head`.

The SQLite create_all startup behavior should not be confused with a versioned migration process.

## 10. Timestamp Behavior

The CodeSubmission and AnalysisResult models define created_at using datetime.now(timezone.utc) as the default value.

The history endpoints return created_at through the Pydantic response schemas as a datetime value.

Although timestamps are created using UTC-aware Python datetimes, the current database and serialization path does not guarantee that the original UTC offset is preserved when values are read back. In particular, SQLite may return a datetime without timezone information.

Clients should not assume that every history timestamp includes an explicit UTC offset. See [issue #17](https://github.com/KartikeyG-world/pycode-intelligence-workbench/issues/17) for the tracked timestamp correction.

## 11. Test Coverage

The backend test suite includes history tests across `backend/tests/test_api.py`, `backend/tests/test_history_filters.py`, `backend/tests/test_history_pagination.py`, `backend/tests/test_history_timestamps.py`, `backend/tests/test_auth_ownership.py`, and `backend/tests/test_persistence_reporting.py`, and frontend tests in `frontend/lib/api.test.ts` and `frontend/components/HistoryDrawer.test.tsx`.

These tests verify:

- `GET /api/history` returns HTTP 200 with a `HistoryPageResponse` (`items` list and `next_cursor`).
- `limit` bounds (`1 <= limit <= 100`) accept boundary values and reject out-of-range values with HTTP `422`.
- Cursor pagination covers empty history, multi-page traversal, exact-multiple end-of-list (`next_cursor` becomes `null`), equal timestamps with deterministic `(created_at, id)` tie-breaking, malformed/invalid cursors (`422`), records inserted or deleted between page requests, filter combinations, and owner isolation.
- Frontend `HistoryDrawer` tests verify incremental **Load more** requests, loading-more state and single-flight protection, duplicate item protection across pages, recoverable load-more errors, and stale-response discarding on refresh.
- `POST /api/analyze` returns `persistence_status: "saved"` and a valid `submission_id`, persists both `CodeSubmission` and `AnalysisResult`, and makes the entry retrievable via `GET /api/history` and `GET /api/history/{submission_id}`.
- `AnalysisService.analyze_code()` sets `persistence_status: "skipped"` when `db=None`.
- Database `flush()` and `commit()` failures trigger `db.rollback()`, log the server-side exception, avoid creating partial history rows, and return `persistence_status: "failed"` with a sanitized `persistence_warning`.
- `GET /api/history/{submission_id}` and `DELETE /api/history/{submission_id}` enforce ownership (`404` for foreign or missing IDs) and preserve UTC-aware `created_at` timestamps.

The backend test fixtures use an isolated per-session SQLite database for test execution.

## 12. Related Issues

The following issues track corrections or improvements related to the analysis-history implementation:

| Issue | Topic | Status |
|---|---|---|
| [#15](https://github.com/KartikeyG-world/pycode-intelligence-workbench/issues/15) | History result limits | Addressed: `limit` is validated (`1 <= limit <= 100`) on `GET /api/history`. |
| [#16](https://github.com/KartikeyG-world/pycode-intelligence-workbench/issues/16) | Persistence failures | Addressed: persistence exceptions roll back, log server-side, and report `persistence_status: "failed"` with `persistence_warning`. |
| [#17](https://github.com/KartikeyG-world/pycode-intelligence-workbench/issues/17) | Timestamp offsets | Addressed: `UTCTimestamp` preserves UTC-aware offsets through SQLite and PostgreSQL. |
| [#19](https://github.com/KartikeyG-world/pycode-intelligence-workbench/issues/19) | PostgreSQL migrations | Addressed: PostgreSQL Alembic upgrade/schema verification runs in CI. |
| [#50](https://github.com/KartikeyG-world/pycode-intelligence-workbench/issues/50) | Cursor-based pagination | Addressed: `(created_at, id)` keyset cursor pagination, `HistoryPageResponse`, frontend incremental loading with deduplication, and pagination tests/docs. |

## 13. Implementation Source References

The current behavior described in this document was checked against these implementation and test files:

| File | Relevant implementation |
|---|---|
| backend/app/api/routes/history.py | History list, detail, and delete endpoints. |
| backend/app/schemas/analysis.py | `AnalyzeResponse` persistence status and warning fields. |
| backend/app/schemas/project.py | HistoryItemResponse and HistoryDetailResponse schemas. |
| backend/app/models/models.py | CodeSubmission and AnalysisResult models, relationships, and timestamp defaults. |
| backend/app/services/analysis_service.py | Analysis persistence lifecycle and failure handling. |
| backend/app/db/database.py | Database engine and session configuration. |
| backend/app/core/config.py | DATABASE_URL and application settings. |
| backend/app/main.py | Startup database checks and SQLite table creation. |
| backend/alembic/env.py | Alembic migration environment configuration. |
| backend/alembic/versions/c79742664bb5_initial_schema.py | Initial database schema migration. |
| backend/tests/test_api.py | Existing API endpoint tests, including history-list and analyze persistence checks. |
| backend/tests/test_persistence_reporting.py | Persistence lifecycle, rollback, logging, and API history-retrieval tests. |
| backend/conftest.py | Test database and client fixtures. |

This document describes the implementation inspected in the contributor's working checkout at commit b8eba5a500bfb34d40bd7b7f0d71a827764094ae. The repository README identifies the published Unit 5 baseline as commit 84ae1574d567160dcb70f56d6ba745424607dcd9. All 11 implementation and test files referenced above were verified to match that published baseline.
