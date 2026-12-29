# Stonebridge member service

**Live:** https://stonebridge-member-service.onrender.com ([admin](https://stonebridge-member-service.onrender.com/admin)). Render's free tier sleeps after 15 min idle, so the first request can take ~50 s.

Ingests the Stonebridge member and claims exports idempotently, merges them into one golden record per
member, and serves a lookup API plus a prioritised care-gap worklist per care manager. Synthetic data only.

**Stack:** FastAPI + SQLAlchemy Core. Postgres when deployed, SQLite for local runs and tests; the same SQL
(`INSERT … ON CONFLICT … WHERE`) runs on both. **Why:** unique keys and conditional upserts give
idempotency in the database rather than in application code; primary-key reads meet p95 < 200 ms
without a cache; one boring dependency.

## Run

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt -r requirements-dev.txt
.venv/bin/python -m pytest -q                       # merge, idempotency, priority, API tests (SQLite)
PG_TEST_URL=postgresql+psycopg://user@host/db .venv/bin/python -m pytest -q   # same suite on Postgres
.venv/bin/python -m app.ingest data                 # ingest; run it twice, the 2nd applies 0 rows
DATA_DIR=data .venv/bin/uvicorn app.main:create_app --factory --port 8000
```

Docker: `docker build -t stonebridge . && docker run -p 8000:8000 -e API_KEYS=stonebridge:demo-stonebridge-key stonebridge`
Render: `render.yaml` provisions the web service plus Postgres. On start the service ingests `data/`;
re-ingesting on every deploy is safe and shows up in `/admin` as runs with `applied=0`.

| Env | Default | Purpose |
|---|---|---|
| `DATABASE_URL` | `sqlite:///./stonebridge.db` | Postgres URL in prod |
| `API_KEYS` | `stonebridge:demo-stonebridge-key` | `tenant:key,…`; the key decides the tenant |
| `MEMBER_KEY_SECRET` | dev value | HMAC secret for opaque member keys |
| `DATA_DIR`, `INGEST_ON_START` | unset, `true` | ingest exports at boot |

## API

Public, aggregates only: `GET /healthz`, `GET /readyz` (DB reachable and boot ingest done),
`GET /admin` (HTML), `GET /admin/status` (JSON counts, gap status, data-quality flags, last ingest runs).

Needs the `X-API-Key` header (demo deploy key: `demo-stonebridge-key`, synthetic data only):

| Endpoint | Notes |
|---|---|
| `POST /v1/members/lookup` `{"mbr_id": "SYN-M-501595"}` | the member id goes in the body, never in a URL |
| `GET /v1/members/{member_key}` | `member_key` is an opaque HMAC, safe to bookmark |
| `GET /v1/members?care_manager=Ito M.` | list by care manager |
| `GET /v1/worklist?care_manager=Ito M.` | callable members ranked, with reasons and excluded counts |
| `POST /v1/outcomes` plus an `Idempotency-Key` header | `{"member_key", "outcome", "occurred_at" (with offset), "reported_gaps"}` |

The agent view leaves out birth year, risk inputs and claim detail (minimum necessary).

## How ingest stays idempotent and orders updates

- **Raw log:** an append-only `raw_records` table keyed by `(tenant, source, record_key, content_hash)`.
  Resends are no-ops.
- **Member rows:** upserted into `member_source` only if
  `(event_time, content_hash) > (stored event_time, stored hash)`.
  - Event time is the page's `snapshot_date`. The export has no per-record `updated_at`; arrival time is never used.
  - A late or older snapshot can't roll a record back.
  - An identical replay changes 0 rows.
- **Claims:** keyed by `(mbr_id, code, service_date)`, because the feed has no claim id. A resend with a
  later `received_date` (e.g. a reversal) replaces the earlier row; a duplicate is a no-op.
- **Golden record:** a pure function (`app/merge.py`) of the member's source rows, claims and outcomes,
  rebuilt only for touched members and written only when it changed.
  - Per field, the latest event time wins; ties go to source rank; a null never overwrites a known value.
  - Arrival order doesn't matter: claims ingested before the roster still close gaps once the roster arrives (tested).
- **Outcomes:** deduped by `(tenant, Idempotency-Key)`. Reusing a key with a different body returns `409`.
- Everything is scoped by `tenant_id` in every primary key and query. The tenant comes from the API key,
  never from user input.

## Gap logic

- **closed:** a claim flagged `closes_gap`, with a code in the measure's configurable qualifying-code list
  and a `service_date` inside the measure window (2026-01-01..2026-12-31, configurable per tenant).
- **reported_awaiting_claim:** an agent logged an outcome with `reported_gaps`. Still not closed; only a claim closes.
- **open:** anything else.

## Defects found and how they're handled

| # | Defect in the export | Handling | Downstream impact if ignored |
|---|---|---|---|
| 1 | `outreach_opt_out` has 8 spellings: `N/no/0`, `Y/yes/TRUE/1`, and blank (17 rows) | Mapped to a boolean. Blank = no preference recorded → contactable, flagged `opt_out_blank`. Any unrecognised value fails safe to opted out. | Naive truthiness treats every non-empty value, including the 82 `N`/`no`/`0` rows, as opted out; a naive `== "Y"` check misses the 8 `TRUE`/`1`/`yes` opt-outs, and calling them is a compliance breach |
| 2 | Bad phones: `5550100` (no area code), `(615) 555-01` (truncated), `000-000-0000`, `""`, `N/A` | Normalised to E.164 or null, flagged. Missing area codes are not guessed. Null phone → blocked `no_valid_phone`. | Agents dial wrong or placeholder numbers |
| 3 | `last_contact_at` mixes `Z`, `-05:00`, `-06:00` | Everything converted to UTC before comparing. Naive timestamps (none yet) are read as America/Chicago and flagged `tz_assumed`. | String comparison misorders contacts by up to 6 h, so the wrong value counts as "latest" |
| 4 | 2 contacts dated after the 2026-12-22 snapshot (`12-26`, `12-31`, both 06:00Z, i.e. local midnight) | Timestamp dropped and flagged `last_contact_after_snapshot`; the outcome is kept | Both members would look "just contacted" and drop to the bottom of the worklist |
| 5 | 20 members whose last outcome is `wrong_number` | Blocked as `phone_needs_verification` until the phone is fixed or a later outcome supersedes it | Calls a stranger, risking a PHI disclosure |
| 6 | 33 phone numbers shared by 2+ members; 5 same-name pairs (e.g. two Francisco Figueroa, born 1964 and 1971) | Not merged: `mbr_id` is the only identity key | Name or phone matching would merge different people's PHI |
| 7 | Claims have no claim id | Natural key `(mbr_id, code, service_date)` | Resends would double-count |
| 8 | 4 GSD claims flagged `closes_gap` arrived after the snapshot, for gaps the snapshot still shows open | The claim closes the gap; the snapshot can't reopen it | Agents chase 4 members who already did the test |
| 9 | An `A1C-LAB` claim looks GSD-related but is `informational` | Doesn't close; qualifying codes are config, not code | A false closure means the member never gets called |
| 10 | Event time is page-level `snapshot_date`; no per-record `updated_at`, no DOB (birth year only) | `snapshot_date` used as event time; identity verification by DOB is not possible from this export | — |
| 11 | `sex` often contradicts the first name | Not used by any rule; passed through, not shown to agents | — |

Bad rows (malformed `mbr_id`, unparseable dates) go to `dead_letters` with a reason and are counted in
`/admin`. None of the provided rows needed it; the path is covered by unit tests.

## Worklist priority

Blockers remove a member from the call list: deceased, opted out, no valid phone, last outcome wrong number,
no open gaps. The rest are scored:

```text
3 × open gaps                       (pending gaps don't count)
+ risk_score
+3  if never contacted
+2  if last contact ≥ 30 days ago
+1  if last contact 14–29 days ago
−2  if contacted in the last 7 days
```

Ties break on risk, then `mbr_id`. Every item carries its `priority_reasons`, and the response counts
exclusions by reason.

## Orchard SMS export (stage 3)

`GET /v1/exports/orchard-sms.csv` (API key) returns `stonebridge_sms_YYYYMMDD.csv` built from current golden
records; `GET /v1/exports/orchard-sms/manifest` returns included/excluded counts by reason. Additive only:
no existing endpoint, schema or rule changed.

- **Who:** the same blockers as the worklist (opted out, deceased, no valid phone, last outcome wrong number,
  no open gap), so a `do_not_contact` outcome drops a member from the next file.
- **Columns:** `member_ref, phone, first_name, message_variant`, the minimum Orchard needs.
  - `member_ref` is a vendor-scoped HMAC, not `mbr_id` or our `member_key`.
  - `last_name` and `gap_details` are omitted because gap names reveal a diabetes diagnosis.
  - `message_variant` is `gap_reminder_en|es`, a generic reminder with no measure name in it.
- **Other languages:** members whose language isn't en/es are excluded (`language_unsupported`) and stay on
  the care-manager call list, because a text they can't read is worse than none.
- First names are protected against spreadsheet formula injection. The response has `Cache-Control: no-store`,
  and the logs record counts only.
- **Handover:** the file goes straight to Orchard through Stonebridge's controlled channel, never by email
  and never through a personal account. The download itself requires an API key.
- **SMS consent (assumption, pending sign-off from Sofia in compliance):** a member who has not opted out
  may receive a care-gap text. The manifest states this as `consent_basis`. If recorded SMS consent is
  required, an `sms_consent` field is added to the source and members without it become one more blocker;
  the code change is small.
- **Deferred:**
  - Ingesting delivery receipts (`opted_out_stop` → opt-out outcome); until then Orchard suppresses STOP
    repliers on its side.
  - A scoped export-only key.
  - Checks that the number is a mobile line.
  - Translations beyond en/es.
  - Automated delivery to the channel.

## Logging and PHI

Structured JSON logs record the route template (`/v1/members/{member_key}`), status, latency and a
request id. They never include the raw path, query string or bodies, and uvicorn's access log is off.
A test asserts that no member id, name or member key reaches the logs. Member ids never appear in URLs.

## Assumptions

- Blank opt-out means contactable.
- Measure year is calendar 2026.
- Naive timestamps are America/Chicago.
- A claim reversal arrives with the same member, code and service date and a note other than `closes_gap`.
- A member missing from a later full export is **not** disenrolled; that needs an explicit status, which
  the export doesn't have yet.
- Care-manager edits are not built yet; when they are, they'll be another timestamped source
  (see the stage-1 plan).

## Cut (with more time)

- Background queue for ingest; today it is synchronous and runs at boot or through the CLI.
- Pulling from the live API with the rate limiter; the code ingests the export files only.
- `/metrics`.
- Care-manager edit source and field pinning.
- Admin auth; it's public because it shows aggregates only.
- Worklist pagination cursor and a precomputed priority column.
- Kubernetes manifest.

## Architecture note: scaling to 5M records per tenant

**Pull.** A scheduler enqueues one job per (tenant, feed, page) on a durable queue (SQS or Redis Streams).
Workers share a per-feed token bucket (5 req/s, honouring `Retry-After`). A full 5M pull is 100k pages,
about 5.6 h at the limit, so production uses incremental pulls (`updated_since`) and keeps full
re-exports for nightly reconciliation.

**Backpressure.** Workers pull from bounded per-tenant queues, so a slow database slows consumption
instead of dropping data. Above a depth threshold the scheduler stops enqueuing for that tenant.
Per-tenant concurrency caps stop one tenant starving the others.

**Pipeline.** Workers `COPY` raw rows in 1k batches and run the same guarded upserts. Touched `mbr_id`s go
to a rebuild queue keyed by member and coalesced, so a member touched by ten feeds in a minute is rebuilt
once. Reads stay primary-key lookups; worklists read a precomputed `(tenant, care_manager, priority)`
index on a replica.

**Duplicates and retries.** Delivery is at-least-once everywhere; idempotency lives in the data, not the
transport. Raw rows are keyed by content hash, upserts are guarded by `(event_time, hash)`, the rebuild is
a pure function, and outcomes are deduped by `Idempotency-Key`. Failed rows go to dead letters; failing
pages retry with backoff and are then parked for review.

**What Postgres gives up.** Horizontal write scale and schema flexibility. Mitigations:
- Partition raw and source tables by tenant, then hash of `mbr_id`.
- Age the raw log out to object storage after 30 days.
- Keep golden data as JSONB.

Isolation is a `tenant_id` in every key today. Large tenants move to their own schema or database with
row-level security. A streaming platform (Kafka) is deliberately avoided: feeds plus micro-batches meet
the freshness need at a fraction of the cost.

## AI usage

See the submission form.
