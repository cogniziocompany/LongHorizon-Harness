# Harness task queue

The task queue lives inside the LongHorizon-Harness service so that any fleet
client — Open WebUI chat, Hydra, or plain curl — can enqueue a run and watch it
start. The queue is durable (atomic JSON files under the configured runs root),
priority-ordered, and gated by capacity rules that are expressed in config.

## Enqueue clients

| Client | Mechanism |
|---|---|
| Open WebUI | LiteLLM MCP gateway alias **`lhharness`**, access group **`fleet-runners`** |
| Hydra | Deep links to `/api/queue` + optional queue panel that POSTs enqueue |
| curl / scripts | `POST /api/queue` or `POST /api/mcp/fleet/harness_enqueue_task` |

## REST API

All queue endpoints reuse the same bearer-token boundary as the rest of
`/api/*`.

### `POST /api/queue`

Create a queue entry. Returns immediately; the launcher starts the run when
capacity allows.

```json
{
  "name": "fix login redirect",
  "task": "Repo: LongHorizon-Harness. Branch: feat/login. Deliverables: ... Hard rules: ...",
  "workspace": "./workspace",
  "trio": "kimi",
  "max_rounds": 25,
  "priority": 0,
  "base_check": "origin/main",
  "requested_by": "openwebui",
  "requester": {
    "kind": "ai",
    "name": "paxton via claude",
    "host": "PTAIT09",
    "cwd": "C:/Users/PaxtonTait/source/LongHorizon-Harness",
    "agent": "claude",
    "session_id": "b5038555-9e10-4bb3-a81e-aa03a602d445",
    "notify": "sendmessage:overseer1"
  },
  "work_origin": {
    "kind": "ticket",
    "ticket": "YT-42",
    "goal_ref": null
  }
}
```

Either `task` (text) or `task_file` (absolute server path) must be supplied, not
both. The response is `{"ok": true, "queue_id": "q-<16hex>"}`.

The optional `gtm_manager` field names the manager that owns the task — see
*The go-to-market manager*.

The optional `work_origin` block records where the work came from — see
*The work-origin block*.

### `GET /api/queue`

List entries. Optional `?status=pending|launched|done|failed`. The response
contains `entries`, `groups`, and `counts`.

### `GET /api/queue/duplicate-work`

The read-only duplicate-work view: the claims held by more than one live run.
The response contains `duplicates` and `count`. See *The read-only
duplicate-work view*.

### `DELETE /api/queue/{queue_id}`

Only pending entries can be deleted.

### `POST /api/queue/{queue_id}/priority`

Change the priority of a pending entry.

### `GET /api/queue/config`

Return the effective `[queue.*]` configuration (trios and capacity) the launcher
uses.

## Fleet MCP tools (`lhharness`)

The service exposes four MCP tools under the LiteLLM gateway alias
**`lhharness`** (access group **`fleet-runners`**). A separate gateway bridge
forwards JSON-RPC tool calls to the HTTP endpoints below.

| Tool | Endpoint | Purpose |
|---|---|---|
| `harness_enqueue_task` | `POST /api/mcp/fleet/harness_enqueue_task` | Enqueue a run |
| `harness_list_queue` | `POST /api/mcp/fleet/harness_list_queue` | List queue |
| `harness_run_status` | `POST /api/mcp/fleet/harness_run_status` | Check run status |
| `harness_resolve_gate` | `POST /api/mcp/fleet/harness_resolve_gate` | Resolve an approval gate |

Tool descriptions carry the operating rules:

- Task text must be scoped with repo, branch, deliverables, and hard rules.
- `kimi` is for development work; `qwen` is for QA only.
- Production deploys go through deployment lanes, never through the queue.
- `harness_resolve_gate` rejects any `user_input` that contains non-ASCII
  characters.

### MCP streamable-HTTP endpoint (`POST /mcp`)

The Web API also serves the fleet tools as a real MCP server over
streamable HTTP at `POST /mcp` (and `POST /mcp/`), so LiteLLM can register the
service directly with `transport: http` instead of relying on a separate REST
bridge. The endpoint speaks JSON-RPC 2.0 with these methods:

| Method | Behavior |
|---|---|
| `initialize` | Returns `protocolVersion` (the client's is echoed when supported, otherwise `2025-03-26`), `capabilities: {"tools": {}}`, and `serverInfo.name = "lhharness"` |
| `notifications/initialized` | Accepted with an empty `202` response |
| `tools/list` | Returns the same tool list and input schemas as `GET /api/mcp/fleet/tools` (one shared manifest, no duplicate copy) |
| `tools/call` | Runs the tool through the same dispatch path as `POST /api/mcp/fleet/{tool_name}` and returns `content: [{type: "text", text: "<json>"}]`; failures set `isError: true` |

Any other method returns JSON-RPC error `-32601` (method not found). Unknown
tool names in `tools/call` return a normal MCP result with `isError: true`.

- **Auth**: the same `LH_HARNESS_WEB_TOKEN` bearer token as the rest of the
  API. Requests without a valid `Authorization: Bearer <token>` header get
  `401`.
- **Responses**: plain `application/json` (SSE streaming is not required).
- **Sessions**: the server is stateless. It never requires an
  `Mcp-Session-Id` header; clients that track sessions can ignore it.
- `Accept: application/json` is honored; a client that negotiates SSE still
  receives JSON.

Example:

```bash
curl -s -X POST http://127.0.0.1:8787/mcp \
  -H "Authorization: Bearer $LH_HARNESS_WEB_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26"}}'
```

## Storage backend

The queue's storage engine is selected under `[queue]`:

| Key | Default | Meaning |
|---|---|---|
| `backend` | `"file"` | `"file"` (default) or `"postgres"`; anything else fails at service startup |
| `database_url` | — (required when `backend = "postgres"`) | Postgres DSN the service connects to; missing with `backend = "postgres"` also fails at startup |

With `backend = "postgres"` the service stores queue entries through
`PgQueueStore` (`src/lh_harness/pg_queue.py`) instead of the default file
store; the file store stays the default and remains fully hermetic. Two
prerequisites apply before `backend = "postgres"` can work:

1. **The migrations must exist first** — `migrations/001_harness_queue.sql`
   (the `harness.queue` table), `migrations/002_harness_queue_events.sql`
   (the `harness.queue_events` audit log), `003` (continuation columns) and
   `005` (retry and backoff columns). `PgQueueStore` applies every
   `migrations/*.sql` idempotently, in filename order, on first connect, but
   the files themselves must be present.
2. **`LH_HARNESS_DB_PASSWORD`** — the Postgres credential is supplied through
   this environment variable name (its value is set in the deployment
   environment only, never in config, a migration, a fixture, or a commit).
   A password already embedded in `database_url` wins over the env variable.

### Postgres cutover

To switch a deployment from the file store to Postgres, add the following
`[queue]` block to `config.toml`. Use the deployment's own user, host, and
database **name** for the placeholders; do not put a password in the URL and do
not copy any real host, user, or database value into the example.

```toml
[queue]
backend = "postgres"
database_url = "postgresql://<user>@<db-host>:5432/<database>"
```

Set the password through the environment variable **name**
`LH_HARNESS_DB_PASSWORD` (its value is configured in the deployment
environment only; it never belongs in `config.toml`, a migration, a fixture, or
a commit). Before starting the service, make sure the migration files are
present:

- `migrations/001_harness_queue.sql` — creates the `harness.queue` table and its
  enum.
- `migrations/002_harness_queue_events.sql` — creates the
  `harness.queue_events` audit log.

`PgQueueStore` applies both migrations idempotently on first connect, but the
files must exist before the service boots.

If `database_url` is missing while `backend = "postgres"`, the service fails
loudly at startup rather than silently falling back to the file store.

## Capacity rules

Capacity is configured under `[queue.capacity]`:

| Key | Default | Meaning |
|---|---|---|
| `kimi_max` | 3 | Concurrent kimi runs allowed |
| `qwen_max` | 1 | Concurrent qwen runs allowed (QA only, one at a time) |
| `glm_max` | 1 | Concurrent glm runs allowed. Only used when `[queue.trios.glm]` is defined (see below) |
| `zai_max` | 5 | Concurrent zai runs allowed. Only used when `[queue.trios.zai]` is defined (see below) |
| `zaiq_max` | 1 | Concurrent zaiq (mixed) runs. Only used when `[queue.trios.zaiq]` is defined; shares the local qwen lanes with `qwen_max` |
| `minimax_max` | 2 | Concurrent minimax runs. Only used when `[queue.trios.minimax]` is defined |
| `min_healthy_keys` | 2 | Healthy Ollama Cloud keys required before kimi launches |
| `key_health_url` | `""` | URL that returns `{ "healthy_keys": [{"healthy": true}, ...] }` |
| `poll_seconds` | 15 | Launcher poll interval |
| `max_retries` | 2 | Retries after the first attempt (so 3 attempts in total) for a retryable failure |
| `quota_backoff_minutes` | `[30, 90]` | How long a retry waits after a provider quota or rate-limit failure: the first value for the first retry, the second for the second, and the last value for any later retry |

The launcher also skips any workspace that already has an active run, and it is
idempotent across restarts (a launched entry is never launched again).

### Retries and provider-quota backoff

When a launched run (or the launch itself) fails for a retryable reason, the
launcher creates one successor entry (`retry_of` = the failed entry,
`attempt` + 1), up to `max_retries`. Human stops, `max_rounds` exhaustion,
invalid tasks and missing workspaces are never retried.

- **Provider quota / rate limit** (`provider_quota`, `provider_rate_limit`,
  `429`, `rate limit`, `insufficient_quota`, `usage limit`): the successor gets
  `not_before` = now + the backoff for that attempt (30 min, then 90 min by
  default). If the provider error names a later reset time, that time is used
  instead. Recognised shapes: `Retry-After: <s>`, `retry-after-ms: <ms>`, "try
  again in 1m30s", `resets at <ISO time>`, `reset_at=<epoch>`, Claude Code's
  `usage limit reached|<epoch>`. Until `not_before` the entry stays `pending`
  and every pass skips it with `waiting: <wait_reason> until <UTC ISO time>`.
  Waiting is not an attempt: `attempt` changes only when a successor is
  created, so the total is still `max_retries + 1` attempts. Each attempt just
  lands in a later quota window.
- **Every other retryable failure** (stall, episode timeout, transport): the
  successor is launchable at once, as before.

The `queue.requeued` service event carries `not_before`, `not_before_utc` and
`wait_reason` when a backoff applies. The Postgres backend stores them, with
`retry_of`, `attempt` and `failure_cause`, in the columns migration
`005_harness_queue_retry_backoff.sql` adds, so it enforces the wait and the
`max_retries` cap exactly like the file store. Rows written before 005 read as
attempt 1 with the other four fields unset.

### Per-task wall-clock limit (`time_limit_minutes`, task fc-H2)

An entry may carry `time_limit_minutes` (integer 1-1440, optional). The
project config may set a default for entries without one:

```toml
[queue]
default_time_limit_minutes = 120   # unset = no limit
```

The limit is wall clock from `launched_at`, including time spent waiting on a
gate or parked by a maintenance suspend. On every pass, for each launched
entry whose run is still active, the launcher compares `now - launched_at`
with the limit. Once it is exceeded the launcher:

1. calls `supervisor.stop(run_id)` (SIGTERM, same as `POST /api/runs/{id}/stop`);
2. appends `run.time_limit_exceeded` `{queue_id, run_id, limit_minutes,
   elapsed_minutes}` to the run's event log (and the fleet reporter);
3. sets `failure_cause = "time_limit"` and a `reason` on the entry.

When the stopped run is terminal, the normal reconcile marks the entry
`failed` with a reason starting `time_limit | ...`. `time_limit` is a
non-retryable cause: no successor is created. If the run completed its audit
before it stopped (`completion_satisfied`), the entry is `done` as usual.
A retry successor of some other failure inherits the original entry's limit.

Change or clear the limit of a running task with
`POST /api/runs/{run_id}/time_limit`:

```json
{"minutes": 90, "rationale": "needs one more audit round"}
```

`minutes` is an integer 1-1440 or `null` (clears the entry's own limit; the
config default, if any, still applies). `rationale` is required (at least 10
characters) and is recorded in the run's `run.time_limit_set` event. The route
uses the same caller check as `stop`; it answers 404 when no queue entry
launched the run and 422 for a bad value. `GET /api/runs/{id}/latest` and
`GET /api/runs/latest` report the effective limit as
`time_limit: {minutes, expires_at, remaining_seconds}` (or `null`).

The Postgres backend stores the field in the `time_limit_minutes` column
added by `006_harness_queue_time_limit.sql` (idempotent `ADD COLUMN IF NOT
EXISTS`; existing rows read back as no limit).


## Example `config.toml` block

```toml
# TASK 234 (2026-09-24): the auditor role must be bound to a read-only MCP
# profile.  The supervisor refuses `roles.auditor.mcp_profile` when the
# resolved profile is not read-only; before the launcher pre-burn check
# (launcher.py) that refusal escaped into create_run and burned a queue
# attempt.  Bind the auditor explicitly to a read-only profile — the built-in
# "audit" profile (kb, guides, skills, memory, langfuse) — so the run-wide
# trio profile can stay richer for the manager/executor.
[run.roles.auditor]
mcp_profile = "audit"

[queue.trios.kimi]
agent = "claude_code"
model = "kimi-k2.7-code:cloud"
mcp_profile = "ops"

[queue.trios.qwen]
agent = "codex"
model = "qwen3.8"
mcp_profile = "audit"

[queue.capacity]
kimi_max = 3
qwen_max = 1
min_healthy_keys = 2
key_health_url = "https://litellm.easybutt0n.ai/health"
poll_seconds = 15
```

The launcher's pre-burn eligibility check resolves the auditor's effective
profile with the same precedence the worker uses
(`mcp_profiles.resolve_profile`): an explicit
`[run.roles.auditor] mcp_profile` wins over the trio's run-wide profile, then
the `LH_HARNESS_WEB_DEFAULT_AUDITOR_MCP_PROFILE` /
`LH_HARNESS_WEB_DEFAULT_MCP_PROFILE` environment variable names (values are
supplied out-of-band), then the built-in default (`audit` for the auditor).
An ineligible combination is refused with the exact supervisor reason
(`roles.auditor.mcp_profile '<name>' is not read-only; auditor roles require
a read-only MCP profile`) appended to the queue entry's `skip_reasons`
without consuming an attempt; eligible launches proceed with their role
specs stripped of `mcp_profile` (cutover 168 reservation rule).

## Queue entry contract

This is the field-level interface the chat agent and any enqueue client code
against. Every queue entry is a `QueueEntry` dataclass
(`src/lh_harness/queue.py:58`–`79`), persisted as one atomic JSON file at
`runs_root/queue/<queue_id>.json` (`_QUEUE_DIR="queue"` `queue.py:23`; `_write`
via `_atomic_bytes_write` `queue.py:324`–`326`). It survives API restarts and is
visible to any caller with the bearer token through `GET /api/queue`.

### Fields

| Field | Type | Default | Validation | Written by |
|---|---|---|---|---|
| `queue_id` | `str` | — (minted) | `q-<16 hex>` from `uuid.uuid4().hex[:16]` (`queue.py:355`); never caller-supplied | Store, at `create` |
| `name` | `str` | — (required) | non-empty after strip; ≤256 chars; no NUL (`_validate_name`) | Caller, at enqueue |
| `task` | `str` | — (required) | non-empty after strip; ≤100,000 chars; no NUL. Supplied as `task` (text) **or** `task_file` (server path read into `task`), not both (`queue.py:232`–`239`) | Caller, at enqueue |
| `workspace` | `str` | — (required) | non-empty after strip; ≤4096 chars; no NUL (`_validate_workspace`) | Caller, at enqueue |
| `max_rounds` | `int` | `25` (`DEFAULT_MAX_ROUNDS`, `types.py:41`) when omitted | integer (bool rejected); `1 ≤ value ≤ 1000` (`MAX_ROUNDS`, `types.py:40`) (`_validate_max_rounds`) | Caller, at enqueue |
| `trio` | `str` | — (required) | one of `kimi`, `qwen` (lower-cased). Supplied as `roles` **or** `trio` (`queue.py:242`) (`_validate_trio`) | Caller, at enqueue |
| `priority` | `int` | `0` when omitted | integer (bool rejected) (`_validate_priority`) | Caller, at enqueue (mutable via `POST /api/queue/{id}/priority` while pending) |
| `requested_by` | `str` | — (required) | non-empty after strip; ≤256 chars (`_validate_requested_by`) | Caller, at enqueue |
| `base_check` | `str` | `""` | string, stripped (`_validate_base_check`) | Caller, at enqueue |
| `status` | `str` | `"pending"` | one of `pending`, `launched`, `done`, `failed` (`_VALID_STATUS` `queue.py:28`) | Store, on every transition |
| `run_id` | `str \| None` | `None` | set when the entry is launched | Store, via `mark_launched` (`queue.py:430`–`439`) |
| `reason` | `str \| None` | `None` | truncated to 4,000 chars (`_MAX_QUEUE_REASON_CHARS` `queue.py:26`) | Store, via `mark_done` (optional) / `mark_failed` (required) |
| `skip_reasons` | `list[str]` | `[]` | appended while `pending` (launcher capacity skips) and while `failed` (so the reason accrues after a retryable failure); each item truncated to 4,000 chars | Store, via `record_skip` (`queue.py:497`–`505`) |
| `created_at` | `float` | `time.time()` at create | epoch seconds | Store, at `create` |
| `updated_at` | `float` | `time.time()` at create | epoch seconds; re-stamped on every write | Store, on every `update` |
| `launched_at` | `float \| None` | `None` | epoch seconds; set at launch | Store, via `mark_launched` (`queue.py:438`) |
| `last_checked_at` | `float \| None` | `None` | epoch seconds; stamped when the launcher evaluates the entry | Launcher (`launcher.py:206`, `:350`, `:365`) — never set by the store or the API |
| `dedup_key` | `str \| None` | `None` | see *Idempotent enqueue* below | Caller, at enqueue |
| `retry_of` | `str \| None` | `None` | queue_id of the failed entry this is a retry of | Store, via `requeue` |
| `attempt` | `int` | `1` | attempt number (1 for original entry) | Store, via `requeue` |
| `failure_cause` | `str \| None` | `None` | cause of failure that triggered retry | Store, via `mark_failed` / `requeue` |
| `not_before` | `float \| None` | `None` | epoch seconds; the launcher does not launch the entry before it (provider-quota backoff, see *Retries and provider-quota backoff*) | Launcher, via `requeue` |
| `wait_reason` | `str \| None` | `None` | why the entry waits (`provider_quota` / `provider_rate_limit`); set only together with `not_before` | Launcher, via `requeue` |
| `time_limit_minutes` | `int \| None` | `None` | wall-clock limit in minutes (1-1440) from `launched_at`; see *Per-task wall-clock limit* | Caller, at enqueue, or `POST /api/runs/{id}/time_limit` |
| `gtm_manager` | `str` | `"overseer1"` | `overseer1` or `overseer1-op`; any other value is refused at enqueue (422); see *The go-to-market manager* | Caller, at enqueue |
| `work_origin` | `dict \| None` | `None` | optional record-only block: `kind` (`ticket`/`goal`/`ops`), `ticket`, `goal_ref`; see *The work-origin block* | Caller, at enqueue |

There is no dedicated `done_at`/`failed_at` field. The terminal time of an entry
is the `updated_at` value at the moment `mark_done` or `mark_failed` runs (both
go through `update`, `queue.py:406`–`409`); the terminal cause is in `reason`.

### Caller-supplied vs. service-owned

A caller supplies thirteen input fields through the enqueue body: `name`, `task` (or
`task_file`), `workspace`, `trio` (or `roles`), `max_rounds`, `priority`,
`base_check`, `requested_by`, `dedup_key`, `requester`, `time_limit_minutes`,
`gtm_manager`, and `work_origin`. Of these, `max_rounds`, `priority`, `base_check`,
`dedup_key`, `time_limit_minutes`, `gtm_manager`, and `work_origin` are optional; the rest are required
(`requested_by` may be omitted when a `requester` block is supplied and no
verified caller is stamped; it is then derived as `name@host [session_ref]`).
`task_file` and `roles` are alternative input keys for `task` and `trio`
respectively, not separate stored fields.

The store owns everything else. At `create` it mints `queue_id`, stamps
`created_at`/`updated_at`, and sets `status="pending"`; `run_id`, `launched_at`,
`reason`, `skip_reasons`, and `last_checked_at` begin at their defaults (`None`
/ `[]`). Status transitions are made only by the store's `mark_launched` /
`mark_done` / `mark_failed` / `record_skip` methods, and `last_checked_at` is
written only by the launcher. A caller cannot set `queue_id`, `status`,
`run_id`, `launched_at`, `reason`, `skip_reasons`, `created_at`, `updated_at`,
or `last_checked_at` through the enqueue body — `QueueStore.create` reads only
the nine input fields via `_normalize_request` (`queue.py:228`–`253`).

## Requester identity block (`requester`, task 300)

Every new queue entry records who asked for it and how to reach them. The block
is a JSON object under the body key `requester`, stored on the entry as a plain
dict, returned by `GET /api/queue`, carried onto requeued successors, and copied
into the `queue.launched` run event.

| key | required | rule |
|---|---|---|
| `kind` | yes | `user`, `ai` or `service` (`unknown` is store-only, see legacy mode) |
| `name` | yes | username, person, or agent/client name; at most 128 chars |
| `host` | yes | device or hostname (`PTAIT09`, `ct110`); at most 128 chars |
| `address` | no | IP or similar the caller claims; at most 128 chars |
| `cwd` | when `kind=ai` | requester working directory; at most 4096 chars |
| `agent` | when `kind=ai` | client token matching `[A-Za-z0-9._-]{1,64}` (`claude`, `codex`, `cursor`, `openwebui`, `hydra`, `chat-overseer`) |
| `session_id` | when `kind=ai` | full session id (Claude Code UUID, Codex/Cursor id); at most 128 chars |
| `session_ref` | no | short ref; derived as the first 6 chars of a hex/UUID `session_id` when absent |
| `notify` | no | where updates should go (`sendmessage:overseer1`, `handoff:<path>`, `open-asks`); default `none`. Stored and shown only; nothing delivers it yet |

Store/API-set keys, which a caller may never send (the request is rejected naming the key):

- `observed_addr`: the client host the REST API saw. The MCP path leaves it unset.
- `verified_caller`: the task-174 verified caller identity, when scoping is on.
- `legacy`: `true` on a block the store synthesized in legacy mode.

Unknown sub-keys are rejected by name (400), like unknown body keys (task 233).
Other violations raise `ValueError("requester.<key> ...")`, which is 422 on REST
and `{"ok": false, "code": 422}` on MCP.

### Rollout flag: `LH_HARNESS_QUEUE_REQUESTER`

- `strict` (default): an enqueue without a block is rejected with
  `requester is required (kind, name, host; agent, session_id, cwd when kind=ai)`.
- `legacy`: a missing block is synthesized as
  `{"kind": "unknown", "name": <requested_by>, "host": "unknown", "notify": "none", "legacy": true}`.
  A supplied block is still fully validated.

The flag is read at enqueue time. It is a rollout aid. Set it to `legacy` on a
node until every enqueue client (notably the gateway `hydrafleet-enqueue_task`
tool) sends a block, then remove it.

The Postgres backend validates and stamps the block but does not persist it
yet, because `harness.queue` has no requester column; a re-read returns
`requester: null`. The file store persists it fully.

## The go-to-market manager (`gtm_manager`, GTM-MANAGER-G1-a)

Every queue entry carries the manager that owns the task: the go-to-market
manager, an overseer. It takes exactly two values — `overseer1` or
`overseer1-op` — and it is **not** a creator field: other agents (codex,
continuity1-op, Paxton's own sessions, CFO1, …) create tasks, so the creator is
not the manager.

```json
{
  "name": "ship the pricing page",
  "task": "...",
  "workspace": "./workspace",
  "requested_by": "openwebui",
  "gtm_manager": "overseer1-op"
}
```

- **Absent** → the default manager `overseer1`. A task created by anyone other
  than the two overseers belongs to `overseer1` until it is reassigned; it
  never belongs to nobody.
- **`overseer1` / `overseer1-op`** → kept as supplied.
- **Anything else** → refused by the enqueue path's own validation error: 422
  on REST, `{"ok": false, "code": 422}` on MCP. The message names the two
  valid values. An unknown manager is never stored.

The field is stored on the entry (`QueueEntry.gtm_manager`), returned by
`GET /api/queue` and `GET /api/queue/{id}`, and carried onto a requeued
successor — a retry of a task owned by `overseer1-op` does not fall back to
the default manager. An entry written before the field existed (an old JSON
file, or a Postgres row written before migration `007`) reads back as the
default manager.

The Postgres backend stores it in the `gtm_manager` column
(`VARCHAR(32) NOT NULL DEFAULT 'overseer1'`, migration
`007_harness_queue_gtm_manager.sql`); the file store persists it in the entry
JSON.

Reassignment (changing the manager of a live entry) and the run-side copy are
separate work: this field is the queue-entry half only.

## The work-origin block (`work_origin`, task easybutt0n-17)

Every new queue entry may record WHERE the work came from: a YouTrack ticket,
a goal-board item, or an operations chore. The block is a JSON object under the
body key `work_origin`, stored on the entry as a plain dict, returned by
`GET /api/queue`, carried onto requeued successors, copied onto the run the
entry launches, and projected into the run summaries.

| key | required | rule |
|---|---|---|
| `kind` | yes | `ticket`, `goal` or `ops`; anything else is refused by name (400) |
| `ticket` | no | the YouTrack issue id; a string or `null`; at most 128 chars |
| `goal_ref` | no | the goal-board item id; a string or `null`; at most 128 chars |

The block is OPTIONAL. An enqueue without it is accepted and the entry carries
no origin (`work_origin: null`); an entry written before the field existed (an
old JSON file, or a Postgres row written before the column) reads back the same
way.

Unknown sub-keys are rejected by name (400), like unknown body keys (task 233).
An unknown body key that is a SIBLING of `work_origin` is still rejected by
name (400) — `work_origin` is the one new accepted body key, and nothing else
becomes acceptable because of it.

**RECORD-ONLY.** The block records where the work came from; it never decides
anything. No gate reads it, no store is added for it, no new write path is
added for it. The Harness queue stays the only execution store and YouTrack
stays the only ticket store; this block is a pointer to a ticket, never a
second copy of the work and never an authorization.

The Postgres backend stores it in the `work_origin` column (`JSONB`, applied
in-code as migration 010 alongside the other in-code columns); the file store
persists it in the entry JSON. Both stores hold the same shape, so a re-read
round-trips the block 1:1.

### The read-only duplicate-work view

`GET /api/queue/duplicate-work` lists the claims held by MORE THAN ONE live
run. A claim is identified by the recorded `ticket` when there is one, then by
the recorded `goal_ref`, and otherwise by the branch the work continues. A run
is live while its lifecycle status is one of the active statuses
(`creating`/`starting`/`running`/`waiting_approval`/`stopping`); a finished or
failed run holds no claim, so
two runs that worked the same ticket at different times (the normal case of a
retry after a crash) are not reported. A queue entry that has not launched yet
is queued work, not work in flight, so it holds no claim either.

The response is `{"ok": true, "duplicates": [...], "count": N}`, where each
group carries `claim_kind` (`ticket`/`goal`/`branch`), `claim`, `count`, and the
`runs` holding it. An empty list means no live run claims the same piece of
work. The route reads the queue and the run records and writes nothing.

## Idempotent enqueue (`dedup_key`)

`dedup_key` is the single-orchestrator floor: two orchestrators (or a retrying
client) asking for the same work resolve to one queue entry, so the work can be
launched at most once. It was added in commit `0de7b2d3`.

**Validation** (`_validate_dedup_key`, `queue.py:213`–`225`):

- `None` → stored as `None` (no key; the entry is never de-duplicated).
- Empty or whitespace-only → `None` (same as omitted). The value is stripped
  before any further check, so `" key "` and `"key"` are the same key.
- Non-string, including `bool` → `ValueError("dedup_key must be a string")`.
- Longer than 256 characters after stripping →
  `ValueError("dedup_key is too long")` (`_MAX_QUEUE_DEDUP_CHARS = 256`,
  `queue.py:27`).
- Contains a NUL byte (`\x00`) → `ValueError("dedup_key contains a NUL byte")`.

**De-duplication** (`QueueStore.create`, `queue.py:328`–`359`):

- When `dedup_key` is a non-empty string, `create` looks for an existing
  **non-terminal** entry (status `pending` or `launched`,
  `_NON_TERMINAL_STATUS` `queue.py:32`) with the same key
  (`_find_non_terminal_by_dedup`, `queue.py:361`–`366`).
- If one exists, `create` returns that existing entry **unchanged** — no new
  `queue_id`, no new file, no status change. Two enqueues with the same key
  therefore yield one entry.
- Otherwise `create` mints a fresh `q-<16 hex>` and writes a new entry.
- A key is freed once its entry reaches a terminal state (`done` or `failed`).
  Reusing the key afterwards creates a **fresh entry** — a retry — rather than
  returning the terminal one.

The launcher's `mark_launched` pending-guard (`queue.py:430`–`439`: it raises
`ValueError("entry is not pending")` unless `status == "pending"`) then ensures
that single entry is launched at most once. Together: same key → one entry → at
most one launch.

**Residual (honest).** The lookup is a read-then-write over the entry directory.
It removes duplicate enqueues from sequential or retrying callers, but a
simultaneous cross-process race — two `create` calls that both miss the lookup
before either writes — is a narrow window this code does **not** close. The full
single-orchestrator guarantee against that window is the **launcher lease**
proposed as **new work** in the migration plan (§4; explicitly `NEW WORK`, and
it collides with task 48). The guarantee today is "harmless via idempotency"
(this commit), not "impossible via lease."

## Enqueue and result behavior

`POST /api/queue` (`create_queue_entry`, `server.py:1030`–`1038`):

- Passes the request body wholesale to `QueueStore.create(body)` — there is no
  server-side field allowlist, so every input field above, including
  `dedup_key`, is forwarded to the store with no `server.py` change.
- On `ValueError` (any validation failure, including an invalid `dedup_key`)
  returns `422` with `detail=str(exc)`.
- Returns `501` if no `runs_root` is configured (no queue store).
- On success returns `{"ok": true, "queue_id": "q-<16hex>"}` — the same shape
  whether a new entry was created or an existing non-terminal entry was returned
  by de-duplication. A caller cannot tell from the response alone which
  happened; it can only observe that the `queue_id` is stable for a given
  `dedup_key`.

`dedup_key` is recoverable after enqueue: `QueueEntry.to_dict` serializes all 21
fields (`queue.py:98`–`103`, via `asdict`), and `GET /api/queue` returns each
entry through `to_dict` (`server.py:1060`, `:1062`), so the key is visible on
entries and groups. This audit-level visibility is established by the dataclass
serialization; it is not asserted by a dedicated endpoint test. The hermetic
test `test_api_dedup_key_passes_through` (`tests/webapi/test_queue_dedup.py`)
proves behavioral forwarding end-to-end — two `POST /api/queue` calls with the
same key yield one entry and a single pending count — but does not assert the
key appears in any response or audit field.

## Asking before a lost executor starts again (`on_lost_executor`, task easybutt0n-493)

| Field | Type | Default | Values |
|---|---|---|---|
| `on_lost_executor` | `str` | `"continue"` | `continue` or `ask`; any other value is refused at enqueue (422) |

A worker can die while its executor is running. The executor's actions may
already have happened, so starting it again can repeat them. With `continue` the
resumed round starts it again and tells it about the lost attempt. With `ask`
the run stops at a gate first: "Start again, check first" or "Stop the run".

`ask` needs no caller permission, it is the stricter way. It travels with every
retry and requeue, and the run's owner record carries it to every resume. A
record that holds any other value refuses the resume; it never falls back to
`continue`. The option asks a person, it does not prevent a repeated effect by
itself.

## Finishing without asking (`on_finish`, `result_files`, task easybutt0n-440)

By default a finished run opens the "Task complete. Continue the run?" approval
and waits for a person. A caller may instead ask for the run to close itself:

| Field | Type | Default | Validation | Written by |
|---|---|---|---|---|
| `on_finish` | `str` | `"ask"` | one of `ask`, `end`; any other value is refused at enqueue (422) with the allowed values named | Caller, at enqueue |
| `result_files` | `list[str]` | `[]` | 1–10 workspace-relative paths, ≤200 chars each; refused when absolute, when it contains `..`, when it is empty, or when it contains a doubled separator (`a\\b` or `a//b`). Required when `on_finish="end"`; allowed and ignored (dropped) when `on_finish="ask"` | Caller, at enqueue |

A missing `on_finish` means `"ask"`, so today's behaviour is unchanged for every
existing client. The values are stored on the queue entry and survive a
requeue, a harness retry and a restart between the enqueue and the launch.

### Who may use `"end"`

`"end"` is not a general option: only the callers an owner names may use it.
The names live in a table of their own, in the project config:

```toml
# config.toml
[on_finish]
end_allowed = ["rfp-connector", "billing-sync"]
```

The list is **empty by default, so nobody may use `"end"` until a name stands
in it**. Opening `"end"` to another caller is the owner's decision, not a code
change: add the name to `end_allowed`, give that caller a secret, and nothing
else changes.

An `"end"` enqueue must carry a **verified signature** from a listed name —
the same HMAC-SHA256 scheme the task-174 `[callers]` table uses
(`HMAC-SHA256(secret, "<caller>:<ts>")`, ±300 s window). The secret is read
from `LH_HARNESS_CALLER_<NAME>_SECRET` in the environment (env `NAME` only),
so the table works while `[callers]` scoping is off. The REST surface carries
it in the `X-Harness-Caller` / `X-Harness-Timestamp` / `X-Harness-Signature`
headers; the MCP tools carry it in the `caller` / `caller_ts` / `caller_sig`
arguments.

The authorized identity is the **verified** one — the name whose signature
checks out, never the text of `requested_by` or `requester`. An `"end"` enqueue
is refused at enqueue, with a message that names the problem, when: no
signature was sent, the signature is wrong, the timestamp is old (outside the
±300 s window), the name is not on the list, the name is on the list but has no
secret in the environment, or the request came from the web form. It is never
silently downgraded to `"ask"`. `"ask"` stays available to everybody with the
plain bearer token.

Note that this table is **not** the `[callers]` table: it has its own loader
and never turns on `[callers]` scoping, so a config that carries only
`[on_finish]` leaves the plain bearer behaviour of every other route intact.
A deployment that does have a `[callers]` table still uses the same list to
decide about `"end"`.

### What an `"end"` run must prove

When a run with `on_finish="end"` reaches a gate trigger, it ends **without
creating an approval**. Each named result file must resolve to a regular file
inside the workspace, with no symlink anywhere in the path, non-empty, at most
20 MB, and a `.json` name must parse. If they are all good the run ends
`done`; otherwise it ends `failed` with the reason `result_missing` or
`result_invalid` and the offending file name.

The other four gate triggers — `max_rounds`, `needs_input`, `needs_human` and
`repeated_failure` — end the run `failed` with the trigger as the reason, with
no extra round and no invented answer. A manual stop is unchanged, and an
operator note typed before the end reaches the run's decision and its
`finished_without_asking` event instead of being dropped.

None of these seven reasons is ever retried: a run that ended this way never
creates a successor entry, even when a result file is named
`rate_limit_429.json` or an older error text looks retryable. The
pre-existing provider-limit retries are unaffected.

The queue entry, the run report and the web run view all show the same one-line
summary (`on_finish=end result_files=report.json`), and the run log carries
exactly one `finished_without_asking` event with the trigger, the outcome and
the reason.

### When the finish policy itself cannot be read

A queued run reads its finish policy from the durable queue entry at **worker
start**, before it spends anything. If that read fails — the store is down, the
record is broken, the entry is gone — the worker retries the read up to three
times with a short pause between the attempts, and then takes the policy off
the run's own owner record (`control/owner.json`), which carries the same
`on_finish` and `result_files` the supervisor stamped on the reservation.

Only if **both** sources fail does the run end, and it ends **before its first
round**: `rounds_run` is 0, so nothing was paid for it, and the reason is the
fixed word `policy_unreadable` with the detail behind a colon
(`policy_unreadable: connection timeout expired`). Only the word is ever
classified, so the detail can never be mistaken for a provider fault and the
run can never be queued again as a second paid attempt.

A run that was **not** launched from the queue has no policy to read, and
keeps asking exactly as before.

An entry that **was read** and is known to carry no `on_finish` is a different
case, and it keeps asking too, byte for byte as before: nothing was lost, the
entry answered, so the run really has no policy to end on.

An entry that could **not** be read — damaged, or gone — is the case above.
The file store answers "not found" for a damaged file and for a missing one
alike, so the two are the same case, and the entry may well have carried
`on_finish="end"`: the run cannot prove that it did not. It therefore stops
**before its first round** rather than asking. Asking is only safe when the
run really has no policy; a run that was told to close itself and cannot
prove it would open the approval and wait for a person forever.

### Where the result files are after the run

The result check and the workspace park are separate things. The check runs in
the worker (`manager._human_gate`, `dashboard.gate._end_without_asking`,
`on_finish.check_result_files`); the park runs in the supervisor
(`supervisor.service._maybe_park_terminal_workspace`,
`workspace_park.park_workspace`) on the run's status alone. Nothing there
orders the check before the park, so this document does not claim it runs
first: a run whose worker died never reaches `check_result_files`.

A workspace **with a git remote** is parked after the run:
`workspace_park.park_workspace` stashes the uncommitted files as `lh-harness
park <run id>`, so the result file is **no longer in the folder** after the
park. It is a `stash push -u`, so an untracked result file is in it too: a
caller gets it back by committing and pushing it in the run, or from the stash.

A workspace **without a remote** is not parked and its files stay:
`workspace_park._detect_default_branch` finds no default branch, so
`park_workspace` fails before it stashes anything. The same holds for a remote
that names no default branch (no `origin/HEAD`, `main` or `master`).
**Exception:** a folder whose name contains `powerplatform` falls back to
`develop`, so its files are stashed first and the park fails only afterwards;
the result file is then in the stash, not in the folder.

A workspace without a remote only starts when the queue entry owns it:
`Launcher._launch` sets `continuation` when the entry has `branch` or
`continue_branch`, and `workspace_guard.resolve_run_base` hands it back
unchanged, with no relocation, stash or fetch.

## Postgres backend and migration order

The file store (atomic JSON files under the runs root) is the default. Setting
`queue_backend="postgres"` plus a `database_url` in the project config selects
`PgQueueStore` (`src/lh_harness/pg_queue.py`), which applies the schema
migrations on first connect. The password is never stored in config or in a
migration file: it comes from the `LH_HARNESS_DB_PASSWORD` environment variable
at connect time.

The migrations live under `migrations/` at the repository root and are applied
in filename order (`001_harness_queue.sql` then `002_harness_queue_events.sql`)
inside one transaction by `PgQueueStore._migrate` (`pg_queue.py:128`–`142`), so
a partial file never leaves the schema half-applied.

Every migration file is safe on both ends of that order:

- **Fresh database** — each file applies cleanly to an empty schema owned by a
  non-superuser role. `001` creates the `harness.queue_status` enum *before*
  the `queue` table and declares `status` as that enum with a
  `'pending'` default directly in `CREATE TABLE`; it never converts an existing
  `VARCHAR` column with a default (that was the shape that failed on a fresh
  database with `ERROR: default for column "status" cannot be cast
  automatically to type queue_status`). `002`'s foreign key is added inside a
  `DO` block that checks `pg_constraint`, because `ADD CONSTRAINT` has no
  `IF NOT EXISTS`.
- **Already-migrated schema** — re-running either file is a no-op: `CREATE
  TYPE` is guarded by a `pg_type` check inside a `DO` block (Postgres has no
  `CREATE TYPE IF NOT EXISTS`), the tables and indexes use `IF NOT EXISTS`, and
  re-running the whole order changes no object definition.

The fresh-apply / re-apply contract is asserted by
`tests/webapi/test_pg_migrations.py`, which applies both files to an empty
scratch database and asserts the final shape (enum `harness.queue_status`,
`status` default `'pending'`, index `harness_queue_dedup_key_idx`), then
re-applies both files and asserts nothing changed. It runs whenever
`LH_HARNESS_DB_URL` names an empty scratch database and skips cleanly
otherwise; the module docstring documents how to run it locally.

## Liveness (queue depth)

The fleet liveness heartbeat reports real queue depth, not a placeholder. When a
`QueueStore` is configured, `_heartbeat` (`server.py:659`–`682`) reports
`queue_len = counts["pending"] + counts["launched"]` from the durable store —
the non-terminal entries waiting for or undergoing launch
(`server.py:677`–`679`). The fleet reporter itself is a fail-open side-car that
starts only when `LH_HARNESS_FLEET_URL` is set (`server.py:645`); with the env
var unset the web server behaves exactly as before. (This is the queue-depth
half of the liveness signal, delivered in commit `3efb79bd`; the launcher
last-tick half is deferred to the migration plan §4 as new work.)

## The optional `glm` trio (Ollama Cloud glm-5.3)

`glm` exists only on a node whose `config.toml` defines it; elsewhere a `glm`
entry stays pending with `glm at capacity`. It is the dev trio on the keyed Ollama Cloud
`glm-5.3:cloud` model, separate from the `kimi` trio (which on CT110 runs the synthetic
provider and must not be changed).

```toml
[queue.trios.glm]
agent = "claude_code"
model = "glm-5.3:cloud"
mcp_profile = "ops"

[queue.capacity]
glm_max = 1
```

## The optional `zai` trio (direct z.ai coding plan)

`zai` is an additional trio. It never replaces `kimi`, `qwen` or `glm`: those keep their models,
and a task opts in to z.ai by asking for trio `zai`. Like `glm` it exists only on a
node whose `config.toml` defines it; elsewhere a `zai` entry stays pending with `zai at capacity`.

```toml
[queue.trios.zai]
agent = "claude_code"
model = "glm-5.3:zai"
mcp_profile = "ops"

[queue.capacity]
zai_max = 5
```

Before defining it on a node, check that the node's gateway key is allowed `glm-5.3:zai`. On
2026-10-11 the CT110 key was not, and every launch failed in seconds with a 403 "key not allowed
to access model".

## The optional `zaiq` trio (mixed: z.ai manager and auditor, local qwen executor)

Any trio may now carry per-role overrides, `<role>_agent` and `<role>_model` for `manager`,
`executor` and `auditor`. A role without an override uses the trio-wide `agent` / `model`.
`zaiq` is the mixed lane Paxton asked for on 2026-10-11: planning and auditing on the z.ai
coding plan, execution on the local qwen lane.

```toml
[queue.trios.zaiq]
agent = "claude_code"
model = "glm-5.3:zai"          # manager and auditor
executor_model = "qwen3.8"     # executor on the local 3090 lanes
mcp_profile = "ops"

[queue.capacity]
zaiq_max = 1
```

Capacity is per trio, so a `zaiq` run's executor occupies a local qwen lane that `qwen_max` does
not know about. On a node with two local lanes keep `qwen_max + zaiq_max <= 2`, or accept that a
third stream queues at the router.

## The optional `minimax` trio (MiniMax M Plan subscription)

An additional lane on the flat-rate MiniMax M Plan, reached through the gateway aliases
`minimax-m3:minimax`, `minimax-m2.7:minimax` and `minimax-m2.7-highspeed:minimax` (registered on
the router 2026-10-12, Anthropic-compatible upstream). It replaces nothing.

```toml
[queue.trios.minimax]
agent = "claude_code"
model = "minimax-m3:minimax"                       # executor
manager_model = "minimax-m2.7-highspeed:minimax"
auditor_model = "minimax-m2.7-highspeed:minimax"
mcp_profile = "ops"

[queue.capacity]
minimax_max = 2
```

On a node whose settings store is already seeded, add the trio and its cap through the runtime
path (store rows), not only the file: the file is read once at the first seed. The node's gateway
key must be allowed the three aliases, or launches fail with 403 "key not allowed to access model".

## Protected trios (Paxton 2026-10-12, LHH-QUEUE-PROTECT-DOCS)

The legacy `kimi` (synthetic), `glm` (cloud) and `qwen` (QA) trios are never
modified at runtime. The `PUT /api/queue/trios` route and the MCP
`set_trio_model` tool refuse any write whose row is on the project config's
`[queue].protected_trios` list with **HTTP 409 / JSON-RPC 409** (and a clear
message naming the trio and the rule), unless the request carries
`force: true` **and** the caller is a verified SSO admin. The audit row then
carries `protected_override: true` and the response names the overridden
trios. **Capacity edits on protected trios stay allowed**: caps are
operational, not modelling choices, so a pause-on-kimi or a `kimi_max` lift
goes through `PUT /api/queue/capacity` without the override gate.

The list is read live from the project config (the same file
`_refresh_queue_config` reads for the launcher's per-pass hot-reload), so
edits take effect on the next request without a service restart:

```toml
[queue]
protected_trios = ["kimi", "glm", "qwen"]   # the default; an empty list disables the rule
```

A missing `protected_trios` key seeds the default. An empty
`protected_trios = []` explicitly opts the node out. The rule fires only
on `set_trio_model`; `set_trio_capacity` (MCP) and `PUT /api/queue/capacity`
bypass it on purpose.

The default `kimi` / `glm` / `qwen` set reflects the standing rule Paxton
issued on 2026-10-12: those are the legacy trios whose model and agent
bindings are stable. Adding a new trio (`zai`, `zaiq`, `minimax`, etc.) does
not require listing it in `protected_trios`; the rule only locks the names
you explicitly name. Renaming a legacy trio is an explicit operator action
that requires editing the project config (and thus goes through the same
release review as the rest of the config).

## Credential and role matrix (Paxton 2026-10-12, LHH-QUEUE-PROTECT-DOCS)

Every queue admin endpoint answers the same way regardless of whether the
caller is a fleet client, an MCP integration, or a REST tool: a single
caller identity and a single rule table, no per-tool shortcuts. The
matrix below is the read-and-write surface for the four queue admin
endpoints (`GET/PUT /api/queue/trios`, `GET/PUT /api/queue/capacity`,
`POST /api/models/refresh`) and their MCP mirrors (`list_trios`,
`set_trio_model`, `set_trio_capacity`, `refresh_models`). The launcher
read path (`_refresh_queue_config`) is **not** a caller-visible endpoint;
it is the per-pass hot-reload the launcher's store readers power.

| Caller | Identifies with | Reads | Writes (non-protected trio) | Writes (protected trio) | Override (`force: true`) | Capacity edits on protected trios |
|---|---|---|---|---|---|---|
| **Unauthenticated** | no headers | 401 from every `/api/queue/*` and `/mcp` path | refused (401) | refused (401) | refused (401) | refused (401) |
| **Bearer-only** (any token) | `Authorization: Bearer <LH_HARNESS_WEB_TOKEN>` | 200 — full trios / capacity snapshot | 200 (rule: non-admin sees `actor="bearer"`, audit row stamped `actor=bearer`) | 409 (refused) | 409 (refused — `force` requires an SSO admin identity) | 200 — capacity edits bypass the protected rule |
| **SSO admin** (on `LH_HARNESS_SETTINGS_ADMINS`) | bearer + `X-LH-Proxy-Auth` (HMAC over `LH_HARNESS_SETTINGS_PROXY_AUTH`) + `X-Auth-Request-Email` (the verified email) + `X-Requested-With: lh-harness` on writes | 200 | 200 (audit row stamped with the verified email) | 409 (refused) | **200** — audit row carries `protected_override: true` and `actor` is the verified admin email; the response names the overridden trios | 200 — same gate as the bearer path |
| **MCP caller, scoping off** (bearer-only dispatch, no caller table) | bearer only; caller is recorded as `mcp` in the audit | 200 | 200 (`actor=mcp`) | 409 (refused) | 409 (refused) | 200 |
| **MCP caller, scoping on, not on the protected set** | bearer + HMAC caller signature (`caller`, `caller_ts`, `caller_sig`) where the resolved `caller` is on the table with the right tools | 200 (when the caller has the read tools) | 200 (when the caller has `set_trio_model` / `set_trio_capacity`); audit row stamped with the caller name | 409 (refused) | 409 (refused — `force` requires an SSO admin identity, which the MCP caller path does not establish) | 200 (same caller tools check) |
| **MCP caller, scoping on, but missing the tool grant** | bearer + valid HMAC signature | 401 (the dispatch path refuses the tool call before any handler runs) | 401 | 401 | 401 | 401 |
| **Signed-in but not an admin** (SSO succeeds, email not on `LH_HARNESS_SETTINGS_ADMINS`) | bearer + proxy + email | 200 (reads) | 403 (the `require_admin` gate refuses — the protected check never runs) | 403 | 403 | 403 |
| **No `LH_HARNESS_SETTINGS_PROXY_AUTH` on the node** | — | reads still answer 200 for SSO, but `is_admin` is False | 403 (`admin is off: LH_HARNESS_SETTINGS_PROXY_AUTH is not set`) | 403 | 403 | 403 |
| **Empty `LH_HARNESS_SETTINGS_ADMINS` list** | — | 200 for reads | 403 (`admin is off: LH_HARNESS_SETTINGS_ADMINS is empty`) | 403 | 403 | 403 |
| **Launcher (read-only, hot-reload)** | reads `queue_trios()` / `queue_capacity_rows()` from the settings store every pass (`_refresh_queue_config`) | reads the store the admin writes update; never refuses | n/a (the launcher never writes the queue admin tables) | n/a | n/a | n/a |

The matrix above is enforced by:

- `PUT /api/queue/trios` and `PUT /api/queue/capacity` go through
  `require_admin(request, write=True)` (`settings_routes.py:106-116`). The
  gate verifies the bearer, the proxy secret, the SSO email and the admin
  list before any other check. A write from a non-admin caller is **403**
  (not 409) because the `require_admin` gate refuses the request before
  the protected check runs.
- The protected check (`_resolve_protected_trios` + the per-row refusal
  in `put_queue_trios`) fires **after** `require_admin` and **before**
  `live_models()`. A refused request never reaches the provider, never
  writes the audit log, and never mutates a row.
- The MCP path mirrors the REST gate in `dispatch_queue_admin_tool`
  (`mcp_tools.py`): the per-row protected check uses
  `_queue_admin_resolve_protected` and the caller-is-admin check uses
  `_queue_admin_caller_is_admin`. The same 409 / 403 split applies.
- The launcher's `_refresh_queue_config` (`launcher.py:804-874`) reads
  `queue_trios()` and `queue_capacity_rows()` from the active
  `SettingsRuntime` and overlays them on the bootstrap config. The
  protected list is **not** enforced on the read path: the launcher only
  reads the values; writes flow through the admin gate. This is by design
  (the read path is not a write surface) and the regression test
  `test_launcher_read_path_sees_the_protected_trio_set_via_mocked_store`
  (`tests/webapi/test_launcher.py`) pins the consistency: the F3
  protected-trio set the admin gate enforces is the same set the launcher
  would never let an operator silently change under a hot reload.

The store's own audit log is the single source of truth for who wrote
what. Every accepted change writes one row keyed to the verified identity
(bearer, mcp, or the SSO admin email). The override flag
(`protected_override: true`) is a structured field on the audit row and on
the response, so the override path is searchable in
`GET /api/admin/audit` and in the response body of a successful
`force: true` write.
