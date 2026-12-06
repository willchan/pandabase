# PandaBase — Design

> Living document. Describes **how** PandaBase works. Any PR that changes architecture, schema,
> API contracts, or algorithms updates this file in the same PR. Product intent lives in
> [PRD.md](PRD.md); build sequencing in [PLAN.md](PLAN.md).

## 1. Architecture

```
                         ┌──────────────────────── Vercel ────────────────────────┐
  Will / wife ──Google──▶│  /web  Next.js (App Router) — UI + API routes           │
   (phone)               │        Auth.js v5 (Google, allowlist)                   │
                         │        Drizzle ORM ──────────────▶ Turso (libSQL)       │
                         │        Vercel Schedule: /api/cron/maintenance (daily)   │
                         └───────▲───────────────────▲────────────────────────────┘
                                 │ HTTPS (bearer)    │ HTTPS (bearer)
                                 │ AGENT token       │ WORKER token
  ┌──────────────── Mac Mini (M6, 32GB) — outbound connections only ──────────────┐
  │  OpenClaw gateway (existing, native)  docker-compose                          │
  │   `pandabase` agent (other agents may share the gateway and the skill)        │
  │   ├─ PandaBase skill pack  ◀─────┐     └─ worker (Python)                     │
  │   │   /agent/skills/*/SKILL.md   │          ├─ polls /api/jobs/claim          │
  │   ├─ /agent/tools/*.py           │          ├─ FFmpeg, image prep             │
  │   │   (CDP → `pandabase` profile)│          └─ Ollama client ──┐              │
  │   ├─ cron (Fri/Sat/daily/Sun)    │                             ▼              │
  │   └─ Discord channel ◀──────────────▶ Discord      Ollama (native, Metal)    │
  │  Chrome profile `pandabase` (the cart member's Amazon session)                │
  │  /diagnostics (gitignored; weekly reports + JSONL)                            │
  └───────────────────────────────────────────────────────────────────────────────┘
                     Media: Cloudflare R2 (presigned PUT/GET; no media through Vercel)
```

**Ownership rule:** the State Engine (`/web` + `/db`) owns *all* business logic and is the only
component that touches the database. The worker and agent tools are clients of the HTTP API.

### 1.1 Components

| Component | Runs on | Responsibility |
|-----------|---------|----------------|
| `/web` | Vercel | UI, API, domain logic (velocity, estimation, matching, product choice, cycles), diagnostics rendering, daily maintenance cron |
| `/db` | (package) | Drizzle schema, migrations, seed (`@pandabase/db`) |
| `/worker` | Mac Mini, Docker | Claims media jobs, prepares images/frames, calls Ollama VLM, posts structured results. Stateless. |
| `/agent/skills` | Mac Mini, existing OpenClaw | Natural-language skills: conversation, scheduling, orchestration |
| `/agent/tools` | Mac Mini, invoked by OpenClaw | Deterministic Python: cart injection, receipt parsing, API client |
| Ollama | Mac Mini, native | Local VLM inference (Metal). Not in Docker: Docker on macOS has no GPU access. |
| R2 | Cloudflare | Media + keyframes |

### 1.2 Mac Mini resource budget

32GB shared by: OpenClaw's own model, Chromium (2 profiles, rarely concurrent), and evening Claude
Code sessions. Therefore:

- Worker concurrency = **1**, always.
- **One resident model** (#70): every job runs on **`qwen3.8:27b`** (Qwen3.8 27B: vision, tools,
  thinking; ≈ 18.6GB loaded at a 32K context), the model OpenClaw's agents already keep loaded, so
  a job never swaps out the reply model. `OLLAMA_VLM_MODEL` (receipts, Trash Cam) and
  `OLLAMA_TEXT_MODEL` (`merge_suggest`) both default to it and can still be split (#32 has the
  earlier `qwen3.5:9b` / `qwen3.5:4b` pair).
- Requests match the reply agents' settings for the shared model: `num_ctx` **32768** (on Ollama
  0.40.14 the request that loads a model fixes its context for every later caller, so a job that
  loaded it smaller would shrink OpenClaw's replies) and `keep_alive` **"30m"** (Ollama keeps the last
  request's value, so a shorter one, or none — the 5m default, since the Ollama app doesn't pass a
  host `OLLAMA_KEEP_ALIVE` to its server — would cut the reply model's residency).
- Requests turn thinking off (`think: false`): thinking tokens count against `num_predict`, and at
  `think: "low"` a 40-item batch spent the whole cap thinking. `merge_suggest` answers are capped at
  2048 tokens (`num_predict`, worker `MAX_OUTPUT_TOKENS`; #65). The worker only claims job types whose
  model is pulled (`GET /api/tags`), since every claim costs the job an attempt.
- PandaBase drives one browser profile, `pandabase` (the cart member's Amazon session); the tools
  take a per-profile file lock, so only one command drives it at a time. Members without a
  `profile` get no receipt sweep. Members' personal Chrome profiles belong to their own OpenClaw
  agents, outside PandaBase.
- Host Ollama settings `OLLAMA_NUM_PARALLEL=1` and `OLLAMA_MAX_LOADED_MODELS=1` (re-applied at
  login by a LaunchAgent, §8 *Mac Mini operations*); the README has the full memory budget.

## 2. Data model

All tables have `id` (text, ULID), `created_at`, `updated_at` (UTC ISO-8601 text) unless noted.
Quantities of items are in the item's **base unit** (e.g. eggs, not cartons). Money is integer
cents. Enums are text with CHECK constraints.

Conventions (schema in `db/src/schema/`, one file per subsection below):
- ULIDs are generated app-side. Timestamps are `YYYY-MM-DDTHH:MM:SS.sssZ` (what
  `Date.toISOString()` emits); the column also has an SQL default in the same format, and Drizzle
  bumps `updated_at` on update. Dates without time (`away_period`) are household-TZ `YYYY-MM-DD`.
- Booleans are integer 0/1 with a CHECK; JSON columns are text with `CHECK (json_valid(...))`.
- Exceptions to the `id`/`created_at`/`updated_at` trio: `setting` and `inventory_state` (natural
  primary keys), `system_telemetry` (append-only: no `updated_at`), `idempotency_key` (natural
  key, `created_at` only).
- "Trust" for catalog and receipt rows (`item`, `product.unit_quantity_trust`, `vendor_alias`,
  `receipt_line`) is `confirmed`|`unverified`; inventory events use their own set (§2.3).

### 2.1 People & settings

**member** — `email` (unique), `display_name`, `discord_user_id` (unique), `chromium_profile`,
`amazon_sweep` (`daily`|`weekly`|`off`), `is_cart_account` (bool; exactly one true — the schema
enforces *at most one* with a partial unique index; the app keeps one set).

**setting** — `key` (pk), `value` (json). Household-tunable defaults (thresholds, windows) that the
UI can edit. Code defaults live in `web/lib/config.ts`; a row overrides.

**away_period** — `starts_on`, `ends_on` (dates, household TZ), `note`, `created_by_member_id`.

**pause_period** — cart pauses: the same columns as `away_period`. A build date inside one skips
the cycle (§4.7) and an EMA step across one doesn't learn (§4.1); unlike away, its days still count
as eating, so the inventory projection ignores it. Rows are kept after they end ("resume" moves
`ends_on` to yesterday; one that hasn't started yet is deleted) because they keep freezing the EMA
steps that cross them.

### 2.2 Catalog

**item** — the *need* ("Eggs").
- `canonical_name`, `category`, `default_location`
  (`fridge`|`freezer`|`pantry`|`bathroom`|`utility`|`garden`|`garage`)
- `tracking_type` (`velocity`|`static`), `base_unit` (e.g. `egg`, `count`, `oz`)
- `current_ema_days` (real, nullable — **days one base unit lasts**), `default_ema_days` (seed)
- `ema_outlier_streak` (int), `ema_outlier_direction` (`high`|`low`|null)
- `reorder_threshold` (real, static items), `shelf_life_days` (int, nullable), `audit_hint` (text)
- `switch_threshold` (real, default 0.15) — see §4.4
- `store_pin` (`costco`|`regular`, nullable; no CHECK — §4.8) — "get X at Costco / Whole Foods"
- `trust` (`confirmed`|`unverified`), `merged_into_item_id` (nullable)

**product** — a concrete purchasable thing for an item.
- `item_id`, `vendor` (`amazon`|`wholefoods`|store slug), `asin` (nullable), `title`
- `unit_quantity` (real, base units per purchase unit), `unit_quantity_trust`
- `stance` (`preferred`|`acceptable`|`rejected`), `preference_score` (real)
- `times_bought`, `consecutive_buys`, `last_bought_at`, `last_price_cents`, `last_price_at`
- `vendor_sku` (nullable; Costco's item number, M10.3), `last_price_fulfillment` (the receipt
  `fulfillment` the price came from; no CHECK — §4.8 *Price by channel*)
- unique (`vendor`, `asin`) where asin not null; unique (`vendor`, `vendor_sku`) where not null

**vendor_alias** — maps external strings to products/items.
- `vendor`, `kind` (`receipt_text`|`asin`|`item_number`), `vendor_string` (normalized), unique
  (vendor, kind, vendor_string). `item_number` (Costco, M10.3) is written by receipt-review
  answers on Costco lines; widening the CHECK rebuilt the table (migration 0003, a marked
  contract migration: every column survives and no table references `vendor_alias`)
- `item_id` (nullable only when `ignored`), `product_id` (nullable), `confidence_score` (0–1; 1.0
  when human-confirmed)
- `trust`, `ignored` (bool — the ignore list for ASINs and store fee lines)

### 2.3 Inventory

**inventory_event** — append-only log; the source of truth.
- `item_id`, `location`, `kind` (`acquired`|`observed`|`consumed`|`discarded`|`presumed_discarded`|`moved`)
- `quantity` (base units; for `observed` it's the absolute amount; for `moved` the moved amount),
  `to_location` (set iff `kind = moved`), `status_override` (`critical`|`consumed`|null);
  `quantity ≥ 0`. `quantity` is null only for the **critical flag**: an `observed` event with
  `status_override = critical` that sets the override without moving the anchor (CHECK-enforced).
  "We're out" is a `consumed` event with `status_override = consumed`.
- `occurred_at`, `source` (`digital_receipt`|`paper_receipt`|`manual`|`trash_cam`|`checkin`|`backfill`|`task`|`system`),
  `source_ref` (receipt/job/cycle id)
- `actor_member_id` (nullable), `actor_system` (`agent`|`worker`|`cron`|null)
- `trust` (`confirmed`|`provisional`|`expired`)

**inventory_state** — cached projection, pk (`item_id`, `location`).
- `anchor_qty`, `anchor_at`, `anchor_kind` (`acquired`|`observed`) — nullable (a row may carry
  only an override)
- `status_override`, `frozen_at`, `last_verified_at`

Rebuildable from events at any time (`pnpm db:rebuild-state`; ignores `expired` events. M2 ships a
naive fold; since M3 it calls `projectInventory` from `web/lib/domain/inventory.ts`). Estimates are computed at read time
(§4.2) and never stored.

### 2.4 Receipts

**receipt** — `source` (`digital`|`paper`|`manual`), `vendor`, `account_member_id` (nullable),
`external_order_id` (nullable; Costco: the online order number, or the warehouse receipt's
23-digit barcode), `dedupe_key` (unique: `digital:{account}:{order_id}` /
`paper:{vendor}:{date}:{total}` / `manual:{idempotency key}`), `fulfillment`
(`delivery`|`pickup`|`in_store`|`unknown`), `ordered_at`, `acquired_at`, `subtotal_cents`,
`total_cents`, `totals_check` (`pass`|`fail`|`n/a`), `job_id`, `status` (`applied`|`pending_review`|`partial`).
`acquired_at` is required (it feeds the paper dedupe key and the EMA); `ordered_at` is nullable.

**receipt_hold** (§4.5 *Held receipts*, migration `0004_receipt_holds`; **retired**, §10 #90: nothing
writes a new row, the daily cron releases what's left, and a contract PR drops the table once
production has none `held`) — a digital receipt whose totals check failed, stored but not applied: `dedupe_key` (unique; the receipt's), `source`,
`vendor`, `account_member_id`, `external_order_id`, `acquired_at`, `input` (json: the latest
ingest's `ReceiptInput`), `attempts`, `status` (`held`|`applied`|`expired`), `expires_at`,
`resolved_at` (set iff not `held`, CHECK), `receipt_id` (the receipt it became). A separate table
rather than a `held` receipt status: widening `receipt.status`'s CHECK would rebuild `receipt`.

**receipt_line** — `receipt_id`, `raw_text`, `asin`, `vendor_sku` (Costco item number, M10.3),
`product_id`, `item_id`, `qty` (purchase units), `unit_price_cents`, `line_total_cents`,
`match_method` (`asin`|`alias_exact`|`fuzzy`|`manual`|`none`; `asin` also means "by Costco item
number": widening its CHECK would rebuild `receipt_line`), `match_score`, `trust`, `ignored`.

### 2.5 Jobs, review, labels

**audit_job** — `job_type` (`paper_receipt`|`trash_cam`|`merge_suggest`; `storage_audit` reserved
for v1.1 and already allowed by the CHECK), `status` (`queued`|`claimed`|`completed`|`failed`), `media_r2_key`,
`keyframe_r2_keys` (json), `expected_state_snapshot` (json, nullable), `input` (json),
`raw_model_response` (json), `result` (json), `model`, `prompt_version`, `attempts`,
`claimed_at`, `lease_expires_at`, `error`, `actor_member_id`, `cycle_id`,
`discord_channel_id`, `discord_message_id`, `notified_at`, `completed_at`.

**review_item** — one actionable unit in the Cleanup/This Week UI.
- `kind` (`receipt`|`new_product`|`merge_suggestion`|`unverified_item`|`failed_job`|`trash_cam`)
- `job_id`, `receipt_id`, `item_id`, `payload` (json: detected name, suggestions, delta)
- `urgency` (`this_week`|`cleanup`), `impact_score` (real; higher = affects this week's cart)
- `status` (`pending`|`confirmed`|`corrected`|`dismissed`|`expired`)
- `default_action` (json — what happens on expiry; required), `expires_at` (required except for
  `unverified_item`, which never expires — §4.6)
- `reviewed_by_member_id`, `reviewed_at`

**labeled_observation** — created only from human confirmation/correction.
`source_kind` (`receipt_line`|`trash_cam`|`checkin`), `job_id`, `keyframe_r2_key`, `bbox` (json),
`model_output` (json), `human_label` (json), `model`, `prompt_version`, `member_id`.

### 2.6 Grocery cycle & preferences

**grocery_cycle** — `week_label` (e.g. `2026-W43`), `discord_thread_id`, `status`
(`open`|`building`|`ready`|`closed`|`skipped`|`other_store`), `opened_at`, `nudge_sent_at`,
`built_at`, `closed_at`, `close_reason`, `cart_result` (json: `{vendors, order_ids, lines:
[{item_id, product_id, asin, free_text, quantity, outcome: tier1|tier2|failed, error}],
please_check_item_ids, recorded_at}` — contract `CartResult`). `week_label` is unique (opening is
idempotent per week). At most one *active* cycle (`open`|`building`|`ready`; `closed`, `skipped`
and `other_store` are terminal per §4.7), enforced by a partial unique index.

**costco_trip** — §4.8 (`planned_for`, `status`, `discord_thread_id`, `list`, `receipt_id`,
`closed_at`, `close_reason`; at most one `planned`).

**grocery_cycle_override** — `cycle_id`, `kind` (`add`|`skip`|`qty`|`product`), `item_id`
(nullable), `free_text` (nullable, one-off adds), `quantity`, `product_id`, `actor_member_id`.
Needs `item_id`, or `kind = add` with `free_text`.

**price_quote** — `cycle_id`, `product_id`, `price_cents`, `observed_at`, `source` (`agent`).

**preference_event** — `item_id`, `kind`
(`switch`|`override_to_preferred`|`override_to_cheaper`|`implicit_swap`|`reject`|`auto_promote`),
`from_product_id`, `to_product_id`, `threshold_before`, `threshold_after`, `cycle_id`.

### 2.7 Platform

**system_telemetry** — `source`, `metric_type`, `payload` (json), `created_at`. Retained 180 days.

**idempotency_key** — pk (`key`, `scope`), `response_status`, `response_body` (json), `created_at`.
Retained 24h.

### 2.8 Subscribe & Save

**subscription** — `member_id` (fk), `vendor` (`amazon`), `asin`, `title`, `next_delivery_on`
(household-local date, nullable), `schedule` (the page's text, "3 units every 3 weeks"),
`first_seen_at`, `last_seen_at` (the last sync that listed it), `ended_at` (a later sync didn't;
CHECK `ended_at >= last_seen_at`). Unique (`member_id`, `vendor`, `asin`): re-subscribing reopens
the row. §4.9.

## 3. API

All routes under `/web/app/api`. Payloads defined once as **Zod schemas** in `web/lib/contracts/`.
`pnpm contracts:gen` emits `contracts/openapi.json`; Python models are generated from it
(`datamodel-code-generator`, Pydantic v2) into `worker/src/pandabase_worker/contracts.py` and
`agent/tools/src/pandabase_tools/contracts.py`. CI fails if generated files are stale.

- **Wire format:** snake_case JSON; money in integer cents; timestamps ISO-8601 instants (any
  offset accepted, stored and returned as `toISOString()` UTC); household dates `YYYY-MM-DD`;
  quantities in base units unless a field says purchase units.
- **Route table:** `web/lib/contracts/routes.ts` lists every route (method, path, scopes,
  idempotent, body/query/response schemas). Handlers are built from it (`handle(def, fn)` in
  `web/lib/route.ts`: `withAuth` → Zod-validate query/body → service call → JSON), and the
  OpenAPI document is generated from it, so routes and contracts can't drift.
- **Errors:** `{error, details?}` with 400 (invalid JSON / contract; `details` = issue paths), 401
  (no/invalid credentials), 403 (wrong scope, email not allowed, unknown `actor_discord_id`), 404,
  409 (invalid cycle transition, inactive cycle, stale job attempt), 500.
- **Layers:** route handlers stay thin; orchestration lives in `web/lib/services/*` (shared with
  M5's server actions), reads/writes in `web/lib/repo/*` (Drizzle), rules in `web/lib/domain/*`.
  Each mutating service commits in one transaction and emits its telemetry inside it.
- API routes are never prerendered: `withAuth` awaits Next's `connection()` first, so nothing
  runs (or writes) at build time.

### 3.1 Auth

- **Session** (Auth.js v5, Google, JWT sessions; config in `web/auth.ts`): `signIn` callback
  rejects emails not in `ALLOWED_EMAILS` and Google accounts whose address Google hasn't verified
  (`email_verified`). Session users have every scope except `cron`; an API request with a session is
  re-checked against the allowlist and acts as the member with that email (an allowed email without
  a `member` row → 403 `not a household member`: the row is created by the UI, below, so a session
  can't act through the API before its first page view).
- **Bearer tokens:** `AGENT_API_TOKEN` (scope `agent`), `WORKER_API_TOKEN` (scope `worker`),
  `CRON_SECRET` (scope `cron`). Constant-time compare (SHA-256 then `timingSafeEqual`); an unset
  secret never matches. A bearer header wins over a session. One `withAuth(scopes, handler)`
  wrapper on every route (`web/lib/auth/withAuth.ts`).
- **Actor:** agent writes include `actor_discord_id`; unknown IDs → 403, missing on routes that
  attribute to a human (overrides, inventory events, receipts ingest, jobs, away periods, product
  reject) → 400. Events record `actor_member_id` and `actor_system` (`agent` for the agent acting
  for a member, `worker`, `cron`); session writes record only the member.
- **Idempotency:** mutating routes (every POST except `/api/jobs/claim`, which hands out leases)
  honor `Idempotency-Key` (≤ 200 chars). The key is scoped to `{principal scope}:{METHOD path}`
  with the request's concrete path (`/api/grocery/cycle/<id>/status`, not the route pattern);
  responses with status < 500 are stored and replayed verbatim with `Idempotent-Replayed: true`
  for 24h. Manual receipts and text purchases also use the key as their dedupe key.
- **Dev:** `DEV_AUTH_BYPASS=1` works only when `NODE_ENV=development`: API routes act as the first
  member by email, and the sign-in page adds a "Continue as …" button per `ALLOWED_EMAILS` entry
  (an Auth.js credentials provider `dev` that exists only then; `web/auth.test.ts` proves it's
  absent under `production`/`test`). The e2e suite uses it against `next dev`.
- **UI gate:** `web/proxy.ts` (Next 16's renamed middleware) redirects every non-API path without a
  session to `/sign-in?callbackUrl=…`; pages and actions then resolve the member through
  `currentMember()` (allowlist re-checked). An allowed email with no `member` row gets one on its
  first visit (`ensureMember` in `services/settings.ts`: display name = first word of the Google
  name, else the email's local part; no Discord id, sweep `off`, not the cart account — all
  edited in Settings; concurrent first requests insert once via the unique email). Rejected Google
  accounts land on `/sign-in?error=AccessDenied`.
- **Cron:** `/api/cron/maintenance` requires `Authorization: Bearer ${CRON_SECRET}` (the Vercel
  Schedule `maintenance` in `web/vercel.json`, daily 11:17 UTC; §8 *Daily maintenance*).
- **Latency middleware:** every request logs `api_request {route, method, status, latencyMs,
  scope}` (source `api`); a telemetry failure never fails the request. The one exception is an
  idle `POST /api/jobs/claim` (`{job: null}`): it writes no row (§10 #93), so the weekly report's
  per-route count and latency for that route cover real claims only; worker liveness is the
  `worker_heartbeat`.

### 3.2 Routes (v1)

| Method & path | Scope | Purpose |
|---|---|---|
| `GET /api/grocery/cycle/current` | agent | Current non-closed cycle (or null), plus `pause`: the cart pause covering today or the cycle's build date (or null) |
| `POST /api/grocery/cycle/open` | agent | Open a new cycle (idempotent: returns the active cycle, filling in its thread if the cron opened it); body: `discord_thread_id` |
| `POST /api/grocery/cycle/{id}/overrides` | agent | add/skip/qty/product; free-text adds allowed; a `product` override that differs from the plan's choice teaches the switch threshold (§4.4) |
| `POST /api/grocery/cycle/{id}/status` | agent | §4.7 transitions: `nudged` / `building` (→ `skipped` if away) / `ready` / `skipped` / `other_store` / `closed`, optional reason; invalid → 409 |
| `GET /api/grocery/checkin` | agent | Friday nudge lists: likely_needed, please_check, freezer, pending_review_count |
| `GET /api/predictions?cycle_id=` | agent | Cart plan: lines with item, qty, candidate products, `needs_price_check` |
| `POST /api/grocery/price-quotes` | agent | Agent-observed prices for candidates |
| `GET /api/grocery/cycle/{id}/cart` | agent | Final cart lines (product chosen, reason text) after quotes |
| `POST /api/grocery/cycle/{id}/cart-result` | agent | Per-line injection outcome (tier1/tier2/failed), vendors, order ids; an open/building cycle becomes `ready` |
| `GET /api/costco/trip` | agent | The planned Costco trip (or null) and its live list (§4.8) |
| `POST /api/costco/trip` | agent | "Going to Costco Saturday": plan the trip, or move the planned one; body `planned_for`, optional `discord_thread_id`; returns the list, `created`, `moved_from` |
| `POST /api/costco/trip/{id}/status` | agent | `done` ("back from Costco") or `cancelled`; a repeat is `changed: false`, changing a closed trip 409 |
| `POST /api/items/{id}/store-pin` | agent | "Get X at Costco / Whole Foods": `store` `costco`/`regular`/null; returns the item's choice and the household `costco.switchThreshold` (§4.8 learning) |
| `GET /api/items/lookup?q=` | agent | "Do we have X?" — matches + estimate + confidence text. Each match has `match` (`confident`: the top hit, score ≥ `lookup.confidentScore` 0.9 and ≥ `lookup.confidentLead` 0.1 ahead of the next — the skills act on its `item_id`; else `possible`) and `confidence` (the *estimate's*: high only after a recent count) |
| `POST /api/inventory/events` | agent | Counts (`observed`), `critical` flags, `consumed` ("we're out"), `discarded`, `moved` ("froze the chicken"), text purchases (`acquired` → a manual receipt through `applyReceipt`). `discarded` / `moved` without a `quantity` take everything estimated at `location` |
| `GET /api/freezer/aging?limit=` | agent | Oldest freezer stock |
| `POST /api/away-periods` | agent | Create away period (re-projects `inventory_state`) |
| `POST /api/pauses` | agent | "Pause carts until Mar 1": create a cart pause (`ends_on` ≥ today) |
| `POST /api/pauses/{id}/end` | agent | "Resume carts": a started pause ends yesterday (`pause` returned), one not started before today is removed (`pause: null`); an ended one 409 |
| `POST /api/products/{id}/reject` | agent | "Never buy X": stance `rejected` + `reject` preference event |
| `GET /api/receipts/cursor?account=` | agent | Last ingested `external_order_id`/date for a member's account |
| `POST /api/receipts/ingest` | agent | Digital/manual receipt JSON → resolve, apply, EMA |
| `POST /api/subscriptions/sync` | agent | A member's whole Subscribe & Save list (`account`, `subscriptions[]`: `asin`, `title`, `next_delivery_on`, `schedule`) replaces the stored one: new ASINs added, listed ones refreshed / reopened, unlisted open ones ended; returns `active`/`added`/`ended`/`reopened` (§4.9). `GET /api/predictions` and the cycle cart return the items it left out as `subscribed` |
| `POST /api/catalog/merge-suggestions/run` | agent | Queue `merge_suggest` jobs over the unverified catalog (§4.5); the receipt-scraper skill calls it once at the end of a backfill. Idempotent: while one is queued/claimed it returns those (`skipped: already_queued`); `no_candidates` when nothing is unverified |
| `POST /api/media/upload-url` | agent | R2 presigned PUT for a new media key |
| `POST /api/jobs` | agent | Create audit job (`media_r2_key` must be a `media/…` key from upload-url) |
| `GET /api/jobs/notifications` | agent | Completed/failed jobs not yet replied to in Discord |
| `POST /api/jobs/{id}/notified` | agent | Mark reply sent |
| `POST /api/jobs/claim` | worker | Lease next queued job (+ presigned media GET and keyframe PUT URLs); `{job: null}` when empty. An idle poll is one indexed `LIMIT 1` read (a queued job of a requested type, or an expired lease) with no transaction and no telemetry row |
| `POST /api/jobs/complete` | worker | Result or failure for the claimed attempt (`attempt` echoed; stale → 409) |
| `POST /api/telemetry` | agent, worker | Telemetry events (batched) |
| `GET /api/health/worker` | agent | Latest `worker_heartbeat`: `{heartbeat: {at, version, sha, vlm_model, text_model, ollama_ok} \| null}` (worker-sourced rows only). The Mac Mini deploy health check (§8) waits for one from the new image's `sha` |
| `GET /api/diagnostics/weekly?week=` | agent | Rendered Markdown + JSONL extracts |
| `GET /api/cron/maintenance` | cron | Expire review items, shelf-life discards, release stale leases, purge idempotency/telemetry, open an overdue cycle, expire an unclosed Costco trip (§4.8), weekly merge suggestions (§4.5) |

UI mutations use server actions (`web/app/(app)/**/actions.ts`) that call the same services as
the routes — never the HTTP routes themselves. Services added for the UI (reusable by future agent
routes): `reviews.ts` (`answerReceiptReview`, `mergeItems`, `confirmItem`, `answerTrashCam`,
`dismissReview`, `pendingReviews`, `receiptReviewDetail`), `catalog.ts` (`itemDetail`,
`updateItemSettings`), `costco.ts` (`planCostcoTrip`, `setCostcoTripStatus`, `setStorePin`,
`itemStoreChoice` — This Week's trip section and the item page's pin), `settings.ts` (`updateMember`, `setCartAccount`, `deleteAwayPeriod`,
`updateSettings`) and `inventory.ts#markItem` ("we're out" / "running low" / a count, via
`recordInventoryEvents`). Each action resolves the signed-in member (`web/lib/auth/current.ts`,
which re-checks `ALLOWED_EMAILS` on every request), turns `ApiError`s into an inline form message,
refreshes the page, and logs `ui_action` (source `session`).

The outline's chore routes (`/api/tasks/*`) are deferred to v2 ([ROADMAP.md](ROADMAP.md)).

## 4. Algorithms

All tunables live in `web/lib/config.ts` (`DEFAULT_CONFIG`; a `setting` row whose key is a dotted
path, e.g. `ema.alpha`, overrides it via `withSettings`, which rejects unknown keys and wrong
types). Pure functions in `web/lib/domain/` take plain data and a `Config`, and are table-tested
(≥ 95% line coverage). Learning steps return their telemetry payloads; callers (M4) emit them.

### 4.1 Velocity (EMA)

`current_ema_days` = days one base unit lasts. On each **acquisition event** (after same-day merge)
for a velocity item:

```
elapsed   = days(prev_acquired_at → this_acquired_at) − away_days_in_between
observed  = elapsed / prev_acquired_base_units
if ema is null:
    if default_ema_days: ema = default_ema_days   # seed, then continue to update
    elif first acquisition: record only; stop
    else: ema = observed; stop                     # second acquisition
if observed > 3.0 × ema or observed < 0.25 × ema:   # trip/off-system buy, or stock-up
    streak in same direction += 1
    if streak < 3: log telemetry 'ema_outlier_rejected'; stop
    # 3 in a row = real habit change → accept below
streak = 0
ema = 0.7 × ema + 0.3 × observed
```

- Same-day merge: acquisitions of the same item on the same household-TZ date sum into one (at =
  the earliest). Applied one receipt at a time (`placeAcquisition`), a second acquisition on the
  latest date skips the EMA step (that date's step already ran; the merge only changes the next
  step's `prev_acquired_base_units`, which is recomputed from the event history). A late receipt
  dated before the latest acquisition also skips the EMA (telemetry `ema_skipped`).
- `prev_acquired_*` come from the item's non-expired `acquired` events (no extra item columns).
- Thresholds are strict: `observed` exactly 3× or 0.25× the EMA is not an outlier. A streak in the
  other direction restarts at 1. Telemetry: `ema_updated`, `ema_outlier_rejected`,
  `ema_outlier_accepted` (the third-in-a-row habit change).
- **Cart pauses:** a step whose interval (`prev` date → this date, inclusive) touches a
  `pause_period` returns `paused`: EMA and outlier streak unchanged, telemetry `ema_paused`. The
  purchase still anchors inventory. Paused days are *not* subtracted like away days — the household
  is home and eating, often more, and buying at stores PandaBase doesn't see — so neither the
  interval nor a subtracted one would be a steady-state measurement. The first interval wholly
  after the pause learns again.
- Backfill replays receipts chronologically through the same function (`replayVelocity`).
- Static items never use EMA.
- A one-off product (bought once in the 12-month backfill) creates a `static` item; a second
  purchase within 6 months (`promoteToVelocityWithinDays` = 183) promotes it to `velocity` and
  starts its EMA. Static items with a `reorder_threshold` are static by design and never promoted.

### 4.2 Inventory estimate

Projection per (item, location) from the event log:

- `acquired` → `anchor_qty = estimate_at(t) + qty`, `anchor_at = t`
- `observed` → `anchor_qty = qty` (absolute), `anchor_at = t`, `last_verified_at = t`; a fresh
  count also replaces any earlier override (with its own, usually null)
- `observed` with null quantity + `status_override = critical` → sets the override only
- `consumed` → `anchor_qty = 0` (anchor kind `observed`) and `status_override = consumed`
- `discarded` / `presumed_discarded` → `anchor_qty = estimate_at(t) − qty` (floored at 0)
- `moved` → subtract from source, add to destination; destination freezer stamps `frozen_at`;
  emptying a location clears its `frozen_at`
- the next `acquired` clears `status_override`
- `expired` events are ignored; decay between events uses the item's *current* EMA.

**Frozen reserve:** stock in the freezer of an item whose `default_location` isn't the freezer
doesn't decay and has no shelf life — otherwise splitting stock across locations would double the
consumption rate. Items that live in the freezer decay there normally.

Read-time estimate for velocity items:

```
on_hand(t) = max(0, anchor_qty − days(anchor_at → t, minus away days) / ema)
runout(t)  = anchor_at + anchor_qty × ema (+ away days)
status     = override ?? (on_hand == 0 → out | runout ≤ today+3 → low | stocked)
```

`runout ≤ today+3` compares household-local dates (`lowWithinDays` = 3). A row with no anchor is
`unknown`. Velocity items without an EMA yet don't decay (no runout). Item-level estimates sum
locations; an override anywhere wins (`critical` over `consumed`); runout is when the combined
stock runs out.

Static items: `on_hand = anchor_qty` (no decay); `out` at 0, `low` when `≤ reorder_threshold`.

**Shelf life:** if `shelf_life_days` is set, units acquired more than `shelf_life_days` ago are
dropped from the estimate and a `presumed_discarded` event is logged (trust `provisional`; the
daily cron writes them via `shelfLifeDiscards`). FIFO: what's on hand is assumed to be the newest
units, so `expired = max(0, on_hand − units in batches started at that location within the window)`.
Each `acquired` event starts a batch; a count (`observed` with a quantity) replaces the location's
earlier batches with one batch of the counted units, fresh as of the count — a count replaces the
estimate, so it replaces the freshness clock too (`freshnessBatches`). A null-quantity `critical`
flag counts nothing and leaves the clocks alone. Counted units still age out `shelf_life_days`
after the count.

**Overbuy:** on acquisition of a velocity item, if the stock already on hand would have lasted
`on_hand_before × ema ≥ overbuyDaysOfStock` (default 14 days), log telemetry `overbuy`.
Static items: overbuy if `on_hand_before > reorder_threshold × 2`. No EMA / no threshold → no check.

**Estimate error:** every `observed` event logs `estimate_vs_observed {estimated, observed, item}`.
In v1 this does **not** modify the EMA; it's a diagnostic.

### 4.3 Restock flag (predictions)

An item is in the cart plan if:

```
(velocity and runout ≤ today + 3 and not lapsed)  or  status_override == critical/consumed
or (static and on_hand ≤ reorder_threshold)
```

**Lapsed:** a velocity item whose runout is more than `lapsedAfterDays` (60) days in the past —
it ran out and was never bought again, so the household stopped buying it or buys it where we
don't see. It isn't planned or put on *please check*; buying it again (a new runout) or an `add`
override brings it back. The build logs each lapsed item once per cycle (`item_lapsed`, weekly
report §2) when the cycle moves to `building` (§10 #61).

**Subscribe & Save** (§4.9): a flagged item an active subscription delivers is left out of the
plan and off *please check* (`subscribed`, before store choice), even when critical; an `add`,
`qty` or `product` override puts it back for the week, and a `skip` changes nothing.

then apply cycle overrides (skip removes, qty replaces, add inserts including free text).
Quantity: velocity → enough purchase units of the chosen product to cover `ema`-based need until
the next cycle (min 1): `ceil((cartCoverDays / ema − on_hand) / unit_quantity)`, `cartCoverDays` =
7; static (or no EMA yet) → 1 purchase unit unless overridden. A line with no candidate product is
sized in base units. Overrides apply in order; a `product` override re-sizes the line for the new
pack unless a human set the quantity; `add` / `qty` on an unflagged item inserts it.

**Check-in lists** (`GET /api/grocery/checkin`, PRD §4.1): *likely needed* = plan lines with a
restock reason; *please check* = items not in the plan (nor skipped) whose runout is within
`lowWithinDays + checkin.pleaseCheckMarginDays` (4) days, or that have an `audit_hint` and no count
in `checkin.staleVerifiedDays` (21) — near-runout first, capped at `checkin.pleaseCheckMax` (6);
*freezer* = the `checkin.freezerOldest` (3) oldest freezer rows with stock (by `frozen_at`, else
anchor time). The please-check ids are stored in `cart_result` when the cart is built (review
impact, §4.6). **Lookup** (`GET /api/items/lookup`): canonical names by token-set score
≥ `lookup.minScore` (top `lookup.maxResults`), each with its estimate and a one-line answer —
high confidence after a count within `lookup.freshVerifiedDays`, medium after a confirmed
purchase or an older count, low otherwise (`web/lib/domain/lookup.ts`).

### 4.4 Product choice

Candidates = products of the item with stance ≠ rejected and vendor in the cart vendor set.

1. One candidate → choose it.
2. Several → `needs_price_check = true`; `cart build` reads current prices on the product pages and posts
   `price_quotes`. Missing quotes fall back to `last_price_cents`.
3. `preferred` = stance preferred, else highest `preference_score`, else most `times_bought`
   (ties by id). If the preferred or cheapest price is unknown, choose `preferred`.
4. Choose `cheapest_per_unit` instead of `preferred` iff
   `unit_price(preferred) − unit_price(cheapest) > switch_threshold × unit_price(preferred)`.
5. Emit a reason string ("28% cheaper per egg than your usual Vital Farms").

Learning (each writes a `preference_event`):

| Signal | Effect |
|---|---|
| Override toward pricier preferred | `switch_threshold += 0.05` (cap 0.6) |
| Override toward cheaper / different product | `switch_threshold −= 0.03` (floor 0.0); chosen `preference_score += 1` |
| Receipt shows a different product than the cart line (implicit swap) | as above, plus `implicit_swap` |
| "Never buy X" | stance `rejected` |
| Same product bought 3 consecutive times | stance `preferred` (previous preferred → acceptable) |

New ASINs bought for an item are added as `acceptable`. Thresholds stay on a 0.01 grid. An implicit
swap writes one `implicit_swap` event (not also `override_to_cheaper`). A `rejected` product is
never auto-promoted. Product stats and preference learning only use **confirmed** receipt lines
with a known product. A cart build that picks the cheaper product logs a `switch` event.

### 4.5 Receipt resolution

**Digital:** line ASIN → `vendor_alias(kind=asin)` / `product.asin` → item. Unknown ASIN →
auto-create `product` + `unverified` item (title-derived name, `unit_quantity` parsed from title,
else 1 with trust provisional) + a `new_product` review item (merge/ignore; default on expiry:
keep as is). Ignored ASINs are skipped. The name (`deriveItemName`) drops a leading store brand
(`itemNames.storeBrands`: "365 by Whole Foods Market", "365 Everyday Value", …), then keeps the
text before the first comma/dash, sizes removed, at most 6 words. `pnpm db:rename-items [--apply]`
(Bootstrap `rename-items`) re-derives the names of unverified, unmerged items still named exactly
as the old rule named them from one of their product titles; names a person gave or confirmed are
never touched.

**Learning is rebuilt, not patched (M11.2, §10 #86, #89):** `applyReceipt` still resolves lines,
creates items and products, derives `acquired` events, reviews, cycle closure and telemetry, but
its item / product / preference-event patches aren't written: after the receipt, lines and events
are, `persistReceiptEffects` rebuilds the items the receipt touched (`rebuildItemsIn`,
`web/lib/services/learning.ts`, §4.10) in the same transaction — one read batch
(`readLearningRows` scoped to the items), the fold in memory, one write batch (§8 *Database round
trips*; a Drizzle transaction sends the same few statements one by one). For a receipt that
arrives in order the result is what the patches would have written; when it isn't (a late
receipt, lines answered since, a merge), ingest emits one `learning_rebuilt {scope: "ingest",
…counts, causes}` comparing the rebuild with the patches (report §3). A seeded database's learned
values are synthetic, so the first ingest of a seeded item recomputes it from its seeded history.

**Re-read orders** (`replaceReceiptIn`, M11.2): a **digital** order ingested again (same dedupe
key) whose content differs — header (`fulfillment`, `ordered_at`, `acquired_at`, subtotal, total)
or any line (`raw_text`, ASIN, item number, `qty`, unit price, line total, in order) — **replaces**
the stored receipt in place (same id and `created_at`); the same content again is a duplicate, as
are paper and manual receipts always.
- A line whose content is unchanged keeps its row: its match and any review answer stay. Changed
  and new lines are resolved afresh by `applyReceipt` (new items / products stamped with the
  receipt's `created_at`, as the import reset expects); lines no longer on the order are deleted.
- The receipt's `acquired` events are re-derived from its final lines (`reconcileReceiptEvents`; an
  event with the right item and quantity keeps its row, the rest are deleted and re-inserted; a
  changed `acquired_at` replaces them all). Its open receipt review is re-pointed at the final
  open lines (deleted if none); a new item gets its `new_product` review.
- Every item the order touched before or after is rebuilt (§4.10) and re-projected. No cycle is
  closed and no Costco trip linked again (that happened on the first read). An item a misread
  created and the corrected read no longer names stays, with no purchases (PLAN M11 Notes).
- *Not a worse read:* a stored receipt whose totals check passed isn't replaced by one that fails
  (answered as a duplicate; `receipt_replaced {outcome: kept_passing}`).
- The response has `replaced: true` (`duplicate: false`), the same `receipt_id`, the final lines.
  Telemetry `receipt_replaced {outcome: replaced, receiptId, vendor, linesKept, linesNew,
  linesRemoved, newItems, totalsBefore, totalsAfter, itemsRebuilt, itemsChanged}` → report §3.
- *Idempotency:* the agent sends every ingest under `receipt:{discord id}:{body hash}:{order id}`
  (`ingest_key`), so a changed read is never answered from the 24 h reply store while the same
  read stays idempotent.

**Failing totals** (§10 #90): a **digital** receipt whose totals check fails is applied **as read**,
like a passing one (`status: "applied"`, `totals_check: "fail"`). Its lines are what a parser read
off a page, so some are wrong; a later read of the order that differs replaces it (*Re-read
orders* above), and the agents' sweeps re-read every failing order for two weeks (§6, §4.8), so a
parser fix lands without a reset. The weekly report §3 counts them per store, with a finding and
a `totals_fail_applied` row in the `data_quality` extract. An in-store Whole Foods order's
details page has no subtotal (`n/a`); the sweep reads its printable invoice instead (§6, §10 #94),
and that read, now with a subtotal, replaces the stored receipt (the header differs) and sets its
`totals_check`.

**Refunds after the read** (§10 #95): the sweep reads every done order once more ~10 days
later (§6). Refunded in full by then, it is sent with no lines and a $0 subtotal; the receipt is
replaced like any re-read (lines and `acquired` events deleted, the items rebuilt), so the
refunded item counts as not bought. No State Engine change: `lines` has no minimum, and 0 lines
against a $0 subtotal is a passing totals check.

**Held receipts** (#78/#79, §10 #83 — **retired** by §10 #90; expand → contract). From 2026-11-17
a failing digital receipt from a `receipts.holdVendors` store was stored as a `receipt_hold`
and **not applied** (`status: "held"`, `held_until`), until a re-read added up or 14 days passed.
It existed because an applied misread couldn't be corrected; since M11.2 a re-read replaces one,
and holding cost a lost purchase for up to two weeks (the cart re-bought the item, the order
closed no cycle). The retirement, step 1 (this release):
- Ingest never holds; `holdsReceipt`, `receipts.holdVendors` and `receipts.heldExpireDays` are gone.
- *Holds left on production* (2 Whole Foods ones from 2026-11-18/20, prod copy 2026-11-23): the
  daily cron (`releaseHolds`, maintenance `applied_held_receipts`) applies every hold still
  `held` **as read**, whatever its `expires_at`, through the same ingest path, and marks it
  `expired`; a sweep that re-reads a held order first applies it and marks it `applied`. Either
  way the order then behaves like any applied receipt (a fixed read replaces it). Releasing
  rather than waiting for the expiry (2026-12-02/04) records those purchases now and lets the
  contract step follow within a day.
- *Contracts:* `status: "held"` and `held_until` stay in `ReceiptIngestResponse`, never sent, so
  an agent still parses an older State Engine during the Mac Mini's update window (it treats
  `held` like `totals_check: "fail"`); an older agent against this API sees `applied` and marks
  the order done, losing only the re-read.
- *Telemetry:* `receipt_held` is no longer emitted; `receipt_hold_released {holdId, receiptId,
  vendor, outcome: released|totals_pass|totals_fail|unchecked, attempts, heldDays}` is, for the
  last holds (report §3 line *Held receipts left from before #90*, a finding while any is held,
  and the `data_quality` extract).
- `db:reset-imports` still deletes a store's holds. Step 2 (contract PR) drops `receipt_hold`, the
  release, `resolveHoldIn` and these report lines, once production has 0 `held` rows and no
  deployed code reads the table.

**Paper:** normalize `raw_text` (upper-case, collapse whitespace, strip prices/codes), then:

| Match | Action | Trust |
|---|---|---|
| Exact `vendor_alias(vendor, receipt_text)` with confidence 1.0 | apply | confirmed |
| Fuzzy best ≥ 0.85 (token-set ratio vs this vendor's aliases, then all canonical names) | apply | provisional |
| Else | pending in receipt review item; expires 14 days → no effect | — |
| Ignored alias (bag fee, CRV, tax) | skip | — |

Confirming the receipt review item upgrades provisional lines to confirmed, writes/strengthens
aliases (confidence 1.0), and writes `labeled_observation`s. Correcting a provisional line
reverses its inventory event and applies the corrected one.

All receipts → one `applyReceipt()` path: inventory events, product stats, EMA, implicit-swap
detection against the last cycle's cart, overbuy check, cycle closure if it matches the cycle's
order.

Implementation notes (`web/lib/domain/receipts.ts`):
- `applyReceipt(input, repo, ctx)` reads through a `ReceiptRepository` and **returns effects**
  (rows to insert, patches, reviews, cycle patch, telemetry) without writing; M4 commits them in
  one transaction.
- Auto-created items: `static`, `unverified`, base unit `count`, location `pantry`, category
  `Uncategorized`. Catalog trust has no "provisional", so the product's `unit_quantity_trust` is
  `unverified` whether parsed or defaulted to 1.
- Base units = `qty × unit_quantity` of the line's product, else of the item's preferred product
  at that vendor (12- vs 18-packs normalize to eggs). Lines of one item on a receipt sum into one
  `acquired` event, `provisional` if any of them is.
- EMA and overbuy run on every non-expired acquisition, provisional included (§4.1's outlier guard
  is the safety net; a corrected line's event is reversed but the EMA step isn't).
- Ignored aliases match exactly only (a fuzzy "ignore" could silently drop an item). Fuzzy ties
  (token-set scores subsets as 1.0) break on the plain ratio of the whole strings.
- The receipt review item lists pending *and* provisional lines (impact from the cycle's cart /
  please-check lists). Receipt status: `partial` if some lines pending, `pending_review` if nothing
  applied.
- A receipt is the cycle's order if its vendor is a cart vendor and its order id is in
  `cart_result`'s order ids — or, when none were recorded, it's digital and acquired after the
  build. Only a `ready` cycle closes; implicit swaps are checked for any matching order.
- `resolveReceiptReview` turns a human's answers into effects: confirm → event confirmed + alias
  1.0; correct → event `expired` + corrected line applied; ignore → ignored alias; each answer is a
  `labeled_observation`.
- The review UI answers all open (pending + provisional) lines with one confirm
  (`answerReceiptReview`, `web/lib/services/reviews.ts`). Because lines of one item sum into one
  event, events aren't patched line by line: after the line updates, `reconcileReceiptEvents`
  rebuilds the receipt's `acquired` events from its final lines (base units via `lineBaseUnits`,
  the same rule `applyReceipt` uses) — a matching event keeps its id (trust upgraded), anything else
  is expired and re-inserted. Corrections don't re-run the EMA step. Unanswered pending lines stay
  unmatched; the receipt becomes `applied` / `partial` / `pending_review` accordingly.
- **Merges** (Cleanup → merges; `mergeItems`, rules in `web/lib/domain/merge.ts`): the source
  item's products move to the target as `acceptable` (`NEW_PRODUCT_STANCE`; rejected stays
  rejected), its events, aliases, receipt lines and cycle overrides are re-pointed, and the item gets
  `merged_into_item_id`. An optional pack size (target base units per purchase unit, only for a
  single-product source such as an auto-created ASIN item) confirms the product's `unit_quantity`
  and rescales the moved events. The item's other pending reviews close with it. "Keep as its own
  item" (`confirmItem`) confirms (and optionally renames) an auto-created item and closes its
  `new_product` / `unverified_item` reviews. Pending suggestions that pointed *into* the merged
  item are re-pointed at its target (or closed, if they named the target itself).
- **Suggested merges** (`web/lib/domain/mergeSuggest.ts`, `web/lib/services/mergeSuggest.ts`): a
  backfill leaves one `unverified` item per product, so the State Engine asks the worker's text
  model which of them are an existing item (or each other) under another name.
  - *Triggers:* the receipt-scraper skill calls `POST /api/catalog/merge-suggestions/run` once when a
    backfill finishes; the daily cron queues a run at most every `mergeSuggest.cadenceDays` (7) when
    ≥ `mergeSuggest.minNewItems` (10) unverified items were created since the last merge_suggest job.
    Both queue nothing while a merge_suggest job is still queued or claimed.
  - *Batches* (`planMergeSuggestBatches`): candidates = unverified, unmerged items; targets =
    confirmed, unmerged items; aliases = product titles + receipt texts (≤ `aliasesPerItem`). If
    everything fits `mergeSuggest.batchSize` (40; clamped to the contract's 2–150), one job gets it all;
    otherwise each candidate travels with its `targetsPerItem` closest targets (token-set ratio on
    names) and candidates are grouped by category (their own, else their closest target's), whole
    groups packed per job, so look-alike new items meet. Merged items are never sent. 40 keeps a
    job well inside the worker's 8k text-model context: 150 items with an alias each measured
    ~10k prompt tokens on 2026-11-09, ran past the 240 s Ollama timeout, and when it did finish
    returned junk (dozens of 0.9 pairs, invented ids).
  - *Results* (`mergeSuggestionReviews`): one `merge_suggestion` review per kept suggestion (30d,
    default `none`, `cleanup` urgency). Dropped: unknown ids, self-pairs, a source merged meanwhile (a
    merged target is followed to where it went), two confirmed items, confidence below
    `minConfidence` (0.5), pairs whose names share no meaningful word unless the confidence is ≥
    `unsharedMinConfidence` (0.95; `sharesMeaningfulWord`: the words both names start with — usually
    the brand — and `genericWords` such as "organic" are set aside, plurals folded, one name a
    prefix of the other counts), and pairs (either way round) that already have a pending or
    dismissed suggestion. The unverified side is the one merged away; one suggestion per source item (most
    confident). An expired suggestion may be asked again.
- **Resetting the digital import** (`pnpm db:reset-imports [--vendor V] [--apply]`, `db/src/reset-imports.ts`;
  Bootstrap action `reset-imports`, input `vendor`): ingest dedupes on the order id, so a parser fix can't correct
  rows an earlier import already wrote. The reset deletes the import's footprint so the backfill can
  run again: `source = digital` receipts and their lines; the items those lines reference that the
  import *created* (an item's `created_at` equals a referencing receipt's — ingest stamps both
  alike); those items' products, `vendor_alias`es, inventory events (digital-receipt and system
  ones), `preference_event`s and `price_quote`s; reviews about those receipts or items or from
  merge_suggest jobs, and the merge_suggest jobs themselves; held receipts (`receipt_hold`, any
  status); and the stored replies for `receipt:`
  ingest idempotency keys (the scraper's keys are deterministic, so a re-import within the 24 h
  window would otherwise replay the old responses). `inventory_state` is then rebuilt. Members,
  settings, away periods, grocery cycles (including ones an imported order closed) and telemetry
  are kept. It re-plans inside its transaction and refuses — deleting nothing, exit 3 — if any of
  that is tied to human data: an answered (confirmed / corrected / dismissed or reviewer-stamped)
  review, a `labeled_observation` about an imported receipt, line, item or merge job, a non-import
  inventory event on an imported item, a cycle override, an override or reject preference event,
  a paper/manual receipt line naming an imported item or product, a merge between imported and
  other items, an item with settings (audit hint, shelf life, reorder threshold), or an item a
  digital line matched but didn't create. Without `--apply` it only counts. It prints counts only
  (per table, lines by store, reviews by kind, each blocker), never names, since Actions logs are
  public. A Costco trip a deleted receipt closed is kept, `done`, with its `receipt_id` cleared,
  so the re-imported receipt links it again. `--vendor V` limits all of this to one store's
  `source = digital, vendor = V` receipts (a Costco parser fix needn't re-import Amazon): it keeps
  the merge_suggest jobs, deleting only the merge reviews naming one of its items on either side
  (`item_id` or `merge_into_item_id`), clears only its own (and its held) orders' `receipt:…:{order id}` replies,
  and also refuses if another store's imported lines name an item or product it would delete.
  **Delete-and-rebuild (M11.2, §10 #89):** only items and products the scoped receipts
  *created* (stamp match) and no remaining digital line names are deleted. An item the import
  touched but didn't create, or one another store's import also names, is **kept**: it loses only
  the deleted receipts' lines and their `digital_receipt` acquisitions (plus products the import
  created on it that nothing else names, with their aliases, quotes and preference events), and
  its learning is rebuilt from the receipts left (§4.10) in the reset's transaction, with one
  `learning_rebuilt {scope: "reset", vendor, …counts}` row; `info.itemsKept` counts them. So the
  shared-item refusals (`items_predating_import`, `other_store_lines`), which came from learning
  side effects, are gone; the blockers left are human data about what would be deleted (answered
  reviews, labels, human inventory / preference events, cycle overrides, paper or manual lines,
  merges, item settings). Prod copy 2026-11-23: `--vendor costco` went from refused (14 + 4) to
  6 receipts, 26 lines and 15 items deleted, 4 shared items kept and rebuilt.

### 4.6 Review expiry & trust

Run daily by `/api/cron/maintenance`:

| Review kind | Default on expiry | Window |
|---|---|---|
| receipt (pending lines) | drop pending lines | 14d |
| new_product | keep auto-created item/product | 30d |
| merge_suggestion | do nothing (both items stay; may be suggested again later) | 30d |
| unverified_item | stays unverified | never expires (low priority) |
| failed_job | dismiss | 14d |
| trash_cam (low confidence) | do nothing | 7d |
| held digital receipt (§4.5; a `receipt_hold`, not a review; retired, §10 #90) | apply it as read | next daily cron (was 14d) |

Only human actions create `labeled_observation`s. `impact_score` = 10 if the item is in the current
cart plan, + 3 if in please_check, 1 if neither; Cleanup sorts by it. Reviews scoring above 1 are
`this_week`, the rest `cleanup`. Expired reviews get status `expired` and their default applied.

An import creates its item reviews before any cart plan exists, so a score set only at creation
goes stale (the 2026-11 backfill left all 462 `new_product` reviews at 1, including the 44 in
that week's cart). `reprioritizeReviews` (`web/lib/services/cycles.ts`, rule `reprioritize` in
`web/lib/domain/review.ts`) re-scores pending **item** reviews (`new_product`, `unverified_item`,
`merge_suggestion`, by their `item_id`) against the active cycle's plan and please-check list —
daily in maintenance (`reprioritized_reviews` in its response) and when a cart result is recorded.
Receipt reviews keep their ingest-time score. Changes emit `review_reprioritized {trigger,
raised, lowered}`.

Cleanup leaves out **one-time buys** (`isOneTimeBuy`): `new_product` reviews whose item is
`static` (no usage rate, so the plan never orders it) and `cleanup`. They stay pending and expire to
their default (keep), so nothing changes if nobody looks; a second purchase within
`promoteToVelocityWithinDays` makes the item `velocity`, and a cart plan makes the review
`this_week`, either of which brings it back. The Merges tab says how many are left out.

### 4.7 Grocery cycle state machine

```
          open ──(Fri 6pm nudge)──▶ open ──(Sat 10am build)──▶ building ──▶ ready
           │                                                              │
           ├─ "skip"/away ──▶ skipped                                     ├─ order ingested (picked up/delivered) ──▶ closed
           └─ "other store" ──▶ other_store                               └─ "done" ──▶ closed
closed/skipped/other_store ──▶ engine opens the next cycle at once if its build is the upcoming
                               one (≤ 7 days), else the Monday 9am cron fallback opens it.
```

Opening is idempotent per `week_label`. If an away period covers the build date, the build is a no-op
and the cycle becomes `skipped` (reason `away`); a cart pause does the same with reason `paused`.
While `cycle/current` reports a `pause`, `cycle nudge` prints `NO_REPLY` (no check-in), `cart probe`
loads no page, and `cart build --reply` posts "⏸️ Carts are paused until …".

Details (`web/lib/domain/cycle.ts`): `building ──(cart filled)──▶ ready` is an explicit `built`
event. "skip" and "other store" are accepted from any active state (a built cart can be abandoned —
nothing is checked out). A repeated nudge is a no-op. The cycle to open is the current ISO week's,
unless its build time has passed or its label is taken, then the next free week. Whatever ends a
cycle (an ingested order, or a `skipped` / `other_store` / `closed` status) opens the next one in
the same transaction, without a Discord thread, when `weekLabelToOpenAtOnce` allows it (its build
is within 7 days); telemetry `cycle_opened` with `openedBy: "engine"`. The agent's `cycle/open`
then fills in the thread. A skip before the build doesn't open next week's cycle: the Friday nudge
and Saturday build act on whichever cycle is current, so it would be nudged and built a week early.

### 4.8 Store choice & Costco trips (M10)

`web/lib/domain/storeChoice.ts` and `costcoTrip.ts`, tunables `costco.*` in `config.ts`, service
`web/lib/services/costco.ts`. M10.1 shipped the pure functions; M10.2 calls them from the cart
plan, the trip routes, the item page and telemetry; M10.3 imports Costco receipts (below);
`freezesBulk` is M10.4.

**Store choice** (`chooseStore`), per item, `regular` = the weekly cart's vendors (`cartVendors`):

1. No non-rejected `costco` product → `regular` (`no_costco_product`). Costco products are created
   only from Costco receipts, so an item becomes a candidate after one Costco purchase.
2. `item.store_pin` (`costco`|`regular`) wins (`pinned`).
3. No regular candidate → `costco` (`costco_only`).
4. Costco's product = `pickPreferred` among Costco candidates; regular = §4.4 `chooseProduct`.
   Either unit price unknown → `regular` (`no_price`).
5. `savings = (regular − costco) / regular` per base unit; `≤ costco.switchThreshold` (0.15) →
   `regular` (`not_cheaper_enough`).
6. Spoilage: velocity item with an EMA and a shelf life, not a freezer item, not `freezesBulk`, and
   `costco.unit_quantity × ema_days > shelf_life_days` → `regular` (`spoils_first`).
7. Else `costco` (`cheaper`). Reason strings name the saving or the blocker.

`freezesBulk` is learned in M10.4 from the post-trip freezer answers (part of a Costco pack moved
to the freezer); until then it is false.

**Weekly cart** (`costcoTiming`): an item in the §4.3 plan whose store is `costco` is left out
(`wait`) when a trip is planned on or before its runout date; otherwise it stays in the cart as
usual (`bridge`, the regular product for `cartCoverDays`): no trip planned, the trip is after the
runout, or the item is critical / out. An unknown runout waits for a planned trip.
`planCart` runs `chooseStore` + `costcoTiming` for every restock-flagged item (`storeNote`):
`wait` lines go to `costcoWaiting` (in `PredictionsResponse` / `CartResponse.costco_waiting`, never
on *please check*); `bridge` lines keep the §4.4 product and sizing unchanged, and the cart's
`reason_text` starts "Bridging to Costco: no trip planned / needed now / runs out before the
<date> trip" (`bridging_to_costco: true`). An `add` / `qty` / `product` override on a waiting item
puts it back in this week's cart (bridge, `needed_now`): a human asked for it. A skip of a waiting
item does nothing. `cart_result` records `costco_bridged_item_ids` and `costco_waiting_item_ids`
(optional fields, absent before M10.2), and the Saturday summary names both.

**Trip list** (`costcoListLine`, trip on local date `T`): items whose store is `costco` and that are
critical / consumed, static at or below `reorder_threshold`, or velocity with a runout
`≤ T + costco.tripGapDays` (35; the owner shops about monthly) and not lapsed (§4.3). A critical /
consumed item is left off when `T ≤ today + lowWithinDays`: the weekly cart bridges it ("needed
now"), and listing it too could buy it twice (owner, 2026-11-15); once restocked it is no longer
critical and comes back on later trips by its runout. Quantity:
static or no EMA → `staticCartUnits`; else `ceil((cover / ema − left_at_trip) / unit_quantity)`,
min 1, where `left_at_trip = max(0, on_hand − days_to_trip / ema)` and `cover = tripGapDays`,
capped at `shelf_life_days` for a perishable that isn't a freezer item or `freezesBulk`.

**Learning** (`learnStoreOverride`): "get X at Whole Foods / Costco" sets `item.store_pin`. When it
contradicts a price-based choice (`cheaper` / `not_cheaper_enough`), the household
`costco.switchThreshold` (a `setting` row) moves: away from Costco `+ thresholdStepUp` (0.05, cap
0.6), toward it `− thresholdStepDown` (0.03, floor 0), on the 0.01 grid. Other choices only pin.

**Trips** (`costco_trip`, migration `0002_costco_trips`): `planned_for` (household-local date),
`status` `planned`|`done`|`cancelled`, `discord_thread_id` (the message the list was posted
under), `list` (json: the `CostcoListLine[]` as last posted, refreshed when the trip moves),
`receipt_id` (nullable, M10.3), `closed_at` (set iff not `planned`, CHECK), `close_reason`
(`back_from_costco`, `cancelled`, `expired`, or the human's reason). At most one `planned` trip
(partial unique index `costco_trip_one_planned`). Planning while one is planned moves it (and
fills in its message). A date must be from today to `costco.tripMaxAheadDays` (60) ahead.
`item.store_pin` (nullable `costco`|`regular`) has no CHECK: adding one to the existing `item`
table makes drizzle-kit rebuild it (DROP + RENAME, which the expand-only check refuses); the
route's Zod enum is the only writer. **Default outcome and expiry:** the daily cron closes a
planned trip whose date is more than `costco.tripExpireAfterDays` (7, room for the receipt
sweep's weekly fallback) past, with no receipt, as `cancelled` / `expired`: an unclosed trip in the
past would keep Costco items out of the weekly cart, and nothing says the trip happened.
"Back from Costco" closes it `done` without a receipt until M10.3's sweep links one.
**Pins** (`POST /api/items/{id}/store-pin`): `learnStoreOverride` against the choice PandaBase
would make *without* a pin; a threshold change is upserted as the `setting` row
`costco.switchThreshold`; `null` clears the pin and teaches nothing. A Costco pin on an item with
no Costco product is stored but doesn't apply until one exists (rule 1).
**Receipt link (M10.3):** a Costco warehouse receipt dated on a planned or done trip's date or up
to `costco.tripReceiptWindowDays` (3) after it, on a trip without a receipt, is that trip's
(`tripForReceipt`, latest trip wins): ingest sets `receipt_id` and closes a planned trip `done`
(`close_reason` `receipt`). Online orders never link.
**Telemetry:** `store_choice {cycleId, itemId, store, why, savingsRatio, timing, bridgeCause}`
once per restock-flagged item when the cycle moves to `building`; `costco_trip_planned {tripId,
plannedFor, movedFrom, created, listLines}`; `costco_trip {tripId, plannedFor, outcome:
done|cancelled|expired, listLines, bridged, receiptId}` on close (`bridged` = distinct
`costco_bridged_item_ids` of carts built since the trip was planned; with `bought`, distinct items
on the receipt, when a receipt closes it); `costco_trip_receipt {tripId, plannedFor, receiptId,
closedTrip, lines, bought, listLines}` when a receipt links; `costco_item_renamed {itemId,
changed}`; `receipt_sweep {vendor: "costco", pages, clicks, warehouse, online, duplicates,
pending, unknown_lines, instant_savings, item_fees, totals_fail, trip_receipts, errors, error_kinds, complete}` (no URLs: they
carry the account id); `store_override {itemId, from, to, kind, thresholdBefore, thresholdAfter, store, why}` →
weekly report §6 *Store choice* and the `store_choice` extract.

**Costco receipts (M10.3):** `pandabase-tools receipts sweep --vendor costco [--backfill]`
(`agent/tools/src/pandabase_tools/costco_receipts.py`) on the `pandabase` profile (Playwright over
CDP, like Amazon; the agent itself has no browser, §10 #52). Page shapes are in
`agent/tools/tests/fixtures/costco/README.md` (synthetic copies of owner-saved pages, 2026-11).

- **Pages:** one URL, `…/myaccount/#/app/<account id>/ordersandpurchases`
  (`receipts.costco.orders_url` in the Mac's `pandabase.config.json`, never committed), with an
  **Online** tab (costco.com 2-Day Delivery orders, linked to `…/orderdetails/<order number>`) and
  a **Warehouse** tab (in-store receipt cards; "View Receipt" opens the receipt as a dialog on the
  same page). Both have a period picker ("Last 3 Months", then quarters); a sweep reads the first
  entry, a backfill `receipts.costco.backfill_periods` (9, ~2 years) on both tabs. Same-Day
  delivery is Instacart's, not on these pages, and out of scope (owner doesn't use it).
- **Page loads:** one load of the orders page, then clicks (`CdpDriver.costco_tab`,
  `costco_period`, `costco_open_receipt`, `costco_close_receipt`, located by `automation-id` /
  `id`), and one load per new delivered online order, `throttle_seconds` (4) apart. A local
  `receipts-costco.json` remembers what was ingested, so a repeat sweep opens nothing new (ingest
  dedupes anyway). The guard allows only `costco.com/myaccount/` (cart, checkout, "Buy Items
  Again", product pages and everything else on costco.com are refused) and treats
  `signin.costco.com` / logon pages as signed out. One exception, Costco's silent session refresh
  (seen live 2026-11-16): with an expired token `/myaccount/` redirects through `/LogonForm` to
  `signin.costco.com`, whose page posts straight back to `/OAuthLogonCmd`, which returns to
  `/myaccount/` signed in (~6 s, no typing). During an `open` of an account page the CDP driver
  lets that post through (main frame, POST, at most 2) and waits ≤ 15 s to be back on an account
  page; it never reads or clicks on the sign-in pages, and a sign-in form that waits for a person,
  or a refresh that never signs in, is `not_signed_in`. A page without the order history is signed
  out, or a bot challenge when it reads like one ("Access Denied"): the sweep stops at once and
  reports it, like Amazon's.
- **Privacy:** parsers only see the page with every `data-private="true"` subtree removed; the
  receipt table (marked private too) keeps only item, multi-buy, total and item-count rows (no
  member number, card digits or approval rows). Nothing but receipt data goes to the API, and
  telemetry carries no URLs (they hold the account id).
- **Keys:** online `digital:{account}:{order number}`; warehouse the receipt's 23-digit barcode
  (from the card's id, not the private receipt header) as the order id, `fulfillment`
  `in_store`, `acquired_at` the card's local date and time. Online orders are ingested once
  "Delivered on" (`fulfillment` `delivery`, `acquired_at` that date at local noon); others wait.
- **Timing:** warehouse receipts "appear within 24 hours". `costco done` ("back from Costco", and
  also with no trip planned) writes the next two household dates into `receipts-costco.json`;
  the daily 09:10 command automation `receipts sweep --vendor costco --due --reply` loads nothing
  unless a date is due, drops the dates once its receipt links a trip (else today's), and on the
  last try without one says the weekly sweep will look again. The weekly fallback (Sunday 19:40,
  clear of the 21:00 Amazon sweep on the same profile) sweeps without `--due`. Both are command
  payloads (§10 #60) that print one ops-channel line or `NO_REPLY`; a sign-in / bot-check warning
  repeats at most weekly.
- **Lines:** warehouse rows are item number, abbreviated text ("KS ORG EGGS", `**…**` stripped)
  and `"<line total> <tax flag>"`; a `"N @ unit"` row before a line gives its quantity and unit
  price. Online lines have the full title (product link), "Item N", unit price, quantity and line
  total. The request carries the item number as `vendor_sku` (`ReceiptLineIn.vendor_sku`, digits)
  and `tax_cents`. In `applyReceipt` (`resolveSkuLine`) a Costco line resolves:
  1. by item number — `vendor_alias(kind=item_number)` (an ignore, or a human's answer; leading
     zeros don't count), then `product.vendor_sku` — confirmed, `match_method` `asin`. An alias
     with no product makes that item number the item's new Costco product;
  2. warehouse text only: the paper-receipt match (§4.5). An exact confirmed alias joins that
     item as its new Costco product (confirmed); a fuzzy match applies provisionally with **no**
     product until the receipt review is answered — the answer writes an `item_number` alias
     (confirm / correct → that item, ignore → ignored), so the next receipt resolves by number.
     Online titles skip this step: token-set scoring would put "…Peanut Butter, 28 oz" on an item
     named "Butter", so, like an unknown ASIN, they create an item and merge suggestions find
     duplicates;
  3. else a new unverified item + Costco product (`vendor_sku`, title = online title or warehouse
     text, pack size parsed from it) and a `new_product` review (`item_number` in its payload).
  "Kirkland Signature" / "KS" are in `itemNames.storeBrands`.
- **Renames:** item numbers are shared between the two channels. When an online line resolves to
  an existing product by number and brings a different title, the item is renamed
  (`deriveItemName` of the title) and the product's title replaced — only while the item is
  unverified, unmerged and still has exactly the name its old title gave it (the `db:rename-items`
  rule); `costco_item_renamed` telemetry. Pack sizes aren't re-derived: past events are already in
  base units.
- **Totals:** `totals_check` also wants subtotal + tax = total when `tax_cents` is sent (warehouse
  always; online only without shipping or a "Discount on Order", which sits below the subtotal).
  **Instant savings** (warehouse, seen live 2026-11-16: `<coupon number> / <item number>
  <amount>-` under the item) come off the line with that item number — its line total, and its
  unit price as net ÷ qty — so the line is what was paid and the lines add up to SUBTOTAL
  (§10 #82). **Item fees** online (California's "CA BEP FEE PERCENT", printed inside the item's
  block with its own price, quantity and total) are added to that item's line total; the unit
  price stays the listed one. An order discount isn't spread over the lines. `receipt_sweep`
  counts both (`instant_savings`, `item_fees`). **Unknown lines** — a negative amount naming no
  item on the receipt (or more than that item's line) or a row that isn't an item, multi-buy,
  instant saving or total — are reported, not guessed: the sweep lists them (`unknown_lines`, also "items sold" ≠ units) and doesn't send
  them, so the receipt's lines no longer add up to its subtotal and the totals check fails.
  A receipt whose totals check fails is applied as read (§4.5 *Failing totals*, §10 #90; it links
  its trip): it isn't `done` in `receipts-costco.json` but in `recheck`, so the sweep re-reads it
  for `RECHECK_DAYS` (14) and a fixed read replaces it; it says once in the ops channel that the
  receipt doesn't add up and counts it in `totals_fail`. (An older State Engine's `held` answer is
  treated alike, with "held it" in the message; a state file's old `held` map loads as `recheck`.)
- **Price by channel:** delivered prices run higher than the warehouse's (live: $34.99 vs $29.99
  for the same item number), so a Costco product's `last_price_cents` is its latest **warehouse**
  price: a delivery line's price is written only while `last_price_fulfillment` isn't `in_store`
  (its stats — times bought, last bought — still update). `chooseStore` reads `last_price_cents`
  as before, so it gets warehouse prices without a change. The weekly report's §6 lists the
  *delivery premium* (latest unit price each way, `deliveryPremiums` in `dataQuality.ts`) per item
  number bought both ways, with the sweep's counts.
- **Trips:** see *Receipt link* above. "Back from Costco" still closes the trip at once (the weekly
  cart stops waiting); its receipt links the next morning.

### 4.9 Subscribe & Save

Items the household gets on Amazon Subscribe & Save arrive as ordinary orders, so the receipt import
learns their usage and the plan (§4.3) would buy each one again as it runs low: a redundant
one-time line in the cart (seen live 2026-11: 4 of a week's 5 Amazon lines). `web/lib/domain/
subscriptions.ts`, service `web/lib/services/subscriptions.ts`, table §2.8, tunable
`subscriptions.staleAfterDays` (21).

- **Source:** after each Amazon `receipts sweep`, the agent reads the member's Subscribe & Save page
  (`receipts.subscriptions_url`, `/auto-deliveries`; read-only, nothing clicked) and posts the whole
  list to `POST /api/subscriptions/sync`. A subscription is an element whose `data-edit-url` is the
  page's subscription editor (`/auto-deliveries/ajax/subscription/`) with `subAsin=`; the
  upcoming-delivery cards, the "Subscribe now" recommendations (`data-asin`, `/dp/` links) and the
  page chrome are not. Title from the tile image's `alt`, "Next delivery: Mon D" (a date more than
  31 days back is next year's), "N units every M weeks/months".
- **Only a whole list is synced:** the category pills above the grid count the subscriptions
  ("Grocery (1)"); the sync is sent only when the tiles found equal their sum (`outcome`
  `synced`), because a sync ends every open subscription it doesn't list. `incomplete` (fewer
  tiles than counted), `no_count` (no pills) and `no_tiles` (nothing found, layout changed — or no
  subscriptions, which can't be told apart) post nothing. A sign-in page or bot check stops it as
  for orders; a sweep that already hit one, or a capped `--max-orders` run, doesn't load it.
- **Active** = not ended and `last_seen_at` within `staleAfterDays` (household-local dates): a
  sync that keeps failing, or a member who cancelled everything, stops hiding items after three
  weeks — a missed one-time line is the worse failure, the household notices a doubled one.
- **Matching:** an item is subscribed when any of its products' ASINs (any vendor) has an active
  subscription, from any member's account; the soonest `next_delivery_on` is reported.
- **Plan:** §4.3. The weekly message names them ("🔁 Left out, coming by Subscribe & Save"), the
  cart result stores `subscribed_item_ids`, and builds log `subscription_left_out` per item. The
  Costco trip list (§4.8) doesn't use it.
- **Telemetry:** agent `subscription_page` (`outcome`, `tiles`, `found`, `expected`), State Engine
  `subscription_sync` (`active`, `added`, `ended`, `reopened`) and `subscription_left_out`; weekly
  report §7.

### 4.10 Learning rebuild (M11)

What PandaBase *learns* from receipts is derived from inputs that are kept, so it can be
recomputed: `rebuildItemLearning` (`web/lib/domain/learning.ts`, pure) folds one item's inputs in
time order and returns its derived values; `pnpm db:rebuild-learning [--items ID,…] [--apply]`
(`db/src/rebuild-learning.ts`; Bootstrap action `rebuild-learning`, input `apply`) runs it over
every unmerged item and compares with what is stored. The derived columns stay where they are, as
a cache the rebuild owns: nothing that reads them changes. Since M11.2 ingest, a re-read order's
replacement and the import reset rebuild the items they touched instead of patching them
(`rebuildItemsIn`; §4.5). `readLearningRows(db, items)` reads only those items' inputs (the items
and every merged item, their products, lines, receipts, acquisitions and preference events, all
built cycles, away and pause periods) in one batch; `planFromRows` folds them and
`learningWrites` writes the differences — preference events as a multiset difference, so an
unchanged event keeps its row.

| Inputs (kept) | Derived (rebuilt) |
|---|---|
| `receipt` + its lines with an item, not ignored (current item / product / trust, after merges and review answers) | `product.times_bought`, `consecutive_buys`, `last_bought_at`, `last_price_cents`, `last_price_at`, `last_price_fulfillment`, `stance`, `preference_score` |
| Non-expired `acquired` events; `away_period`, `pause_period` | `item.current_ema_days`, `ema_outlier_streak`, `ema_outlier_direction`, `tracking_type` (promotion only) |
| `preference_event` of kind `override_to_preferred`, `override_to_cheaper`, `reject` (human) | `item.switch_threshold` |
| Built cycles' `cart_result` (implicit swaps) | `preference_event` of kind `auto_promote`, `implicit_swap` (replaced) |
| Item settings (`default_ema_days`, `reorder_threshold`), products' `unit_quantity`, merges | — |

- **Velocity** (§4.1): same-day-merged acquisitions in time order through `updateVelocity`, with
  away periods and cart pauses as at ingest (a step across a pause is `paused`). Every item a
  receipt creates starts `static`; a second purchase within `promoteToVelocityWithinDays`
  promotes it (`shouldPromoteToVelocity`, never with a reorder threshold) and EMA learning starts
  there. An item that is `velocity` now but that the replay never promotes was created that way
  (the seed) and learns from its first acquisition. The rebuild never demotes.
- **Products** (§4.4): receipts by `acquired_at` (ties by ingest time) and human preference events
  by `created_at`, in one timeline, from `NEW_PRODUCT_STANCE`, score 0, no stats and the default
  switch threshold. A receipt: `recordPurchase` per distinct confirmed product of its lines (§4.8
  warehouse-price rule included), then an implicit swap if the last cycle built *before the
  receipt was ingested* (`created_at`) had this order's cart (`receiptMatchesCycleOrder`) with
  another product of the item — what `applyReceipt` saw. A rejection: `rejectProduct`. An override:
  `learnFromOverride` in its recorded direction (the kind is the human's choice, not today's
  preferred product). Human events' own rows are kept; only their effects are replayed.
- **Merges** are folded as if the items had always been one: the target's history includes every
  merged item's lines, events, preference events (by their products' current item) and cart
  lines. The merge's stance reset (moved products become acceptable) isn't replayed — the
  combined history decides stances. `switch` events are a log of what a cart build chose (they
  change no derived value), so they are kept, not regenerated.
- **Dry run** (default): counts per derived column of the rows that would change, the preference
  events that would be removed / added per kind, the EMA replay's step outcomes, and for each
  changed item the known causes its history shows — `late_receipt` (ingested after a receipt
  acquired later: ingest skipped its EMA step and moved `last_bought_at` back),
  `edited_after_ingest` (lines or events changed later, e.g. review answers, which re-run no
  learning at ingest), `expired_acquisition`, `merged`, `human_events`, `paused_step` and `costco`;
  `unexplained` counts changed items with none. Reals compare within 1e-9. Counts only (Actions
  logs are public). `--apply` writes every change in one batch and emits one `learning_rebuilt`
  row (the counts; weekly report §3). Telemetry is never replayed.
- A database whose learning was written directly (`db:seed`) differs everywhere: the seed's stats
  are synthetic, not folded from its receipts. Production's 494 items rebuilt with one difference
  (2026-11-23, a late Costco delivery receipt).

## 5. Media pipeline

1. User posts a photo in `#pandabase`. `discord-intake` classifies (`paper_receipt` | `trash_cam`)
   from text + image; asks once if ambiguous.
2. Agent → `POST /api/media/upload-url` → PUT bytes to R2 (`media/{yyyy}/{mm}/{ulid}.{ext}`).
3. Agent → `POST /api/jobs` with type, key, actor, Discord message/channel, current cycle.
4. Worker loop (every 10s while jobs flow; each empty poll, Ollama outage or API error doubles the wait up to `POLL_MAX_INTERVAL_SECONDS` (120), a job or a restart resets it): `POST /api/jobs/claim` → lease 5 min (`jobs.leaseMinutes`),
   `attempts += 1`; the response carries `attempt`, a presigned media GET and
   `jobs.maxKeyframes` presigned keyframe PUTs (`jobs.presignSeconds` = 900).
   Download via presigned GET, normalize (EXIF rotate, resize to ≤ 2048px), save keyframe(s) to
   `keyframes/{job_id}/{n}.jpg` (R2), call Ollama with the versioned prompt from
   `worker/prompts/{job_type}.v{N}.md`, validate JSON against the contract, post
   `POST /api/jobs/complete`.
   Failures post `{status: failed, error}` (an invalid result counts as a failure); after 3
   attempts (`jobs.maxAttempts`) the job is `failed` and a `failed_job` review item is created.
   Expired leases return to `queued` (on claim and in the daily cron) — except a lease that
   expires on the last attempt, which fails the job. `complete` must echo the current `attempt`:
   a late result from an expired lease is a 409.
5. App applies results in the same transaction as `complete` (`web/lib/services/jobs.ts`):
   paper receipt → `applyReceipt` (vendor = store name slug, e.g. `WHOLE FOODS MARKET` →
   `wholefoods`; acquired at local noon of the receipt date; deduped like any paper receipt);
   Trash Cam → the most confident detection, if ≥ `trashCam.applyConfidence` (0.8) and its name
   fuzzy-matches an item (paper-line rule), becomes a provisional `consumed` event at the job's
   creation time; else a `trash_cam` review item; merge-suggest → one `merge_suggestion` review per
   suggestion.
6. Agent polls `GET /api/jobs/notifications` (finished jobs with a Discord message and no
   `notified_at`, each with a one-line `summary`), replies in a thread under the original
   message, then `POST /api/jobs/{id}/notified`.

**Worker details** (`/worker`): prompts are `worker/prompts/{job_type}.v{N}.md` (system prompt,
a `---user---` line, the user message; highest N wins; `prompt_version` = `{job_type}.v{N}`).
Each model call asks Ollama for JSON matching the job's output schema (`format`), validates it,
and on invalid output sends one repair turn (the bad reply + the validation error); a second
invalid reply fails the attempt (`vlm_parse_failure`). An answer cut off at the job type's output
cap (Ollama `done_reason: "length"`) fails the attempt at once, with no repair turn, and its
`vlm_parse_failure` carries `truncated: true`: at temperature 0 a small model can fall into a
repetition loop, and a repair turn would replay the loop into its context. Every attempt's raw
replies are kept on the job (`raw_model_response`), and a failed job's last reply reaches the `vlm`
extract as `raw_excerpt` (first `diagnostics.rawExcerptChars`) and `raw_chars`; the report counts
cut-off answers and flags them as a finding. The first keyframe is the normalized photo
(EXIF-rotated, ≤ 2048px, re-encoded JPEG, so EXIF/GPS is stripped), uploaded before inference and
listed in `complete` even on failure. `complete` sends `Idempotency-Key: complete:{job_id}:{attempt}`;
a 409 drops the result. SIGTERM finishes the current job, then exits (a second signal exits at
once; the lease then expires).
**merge_suggest input** is the `MergeSuggestInput` contract, set by the State Engine (§4.5; the
worker never reads the catalog): `{items: [{item_id, name (≤ 200), aliases?: [str] (≤ 20)}]}`,
2–150 items; `POST /api/jobs` rejects a merge_suggest job whose `input` doesn't validate. The
worker validates it with the generated model, keeps suggestions between two distinct listed items,
one per pair, and posts `MergeSuggestResult`; the app then applies §4.5's rules.

**Paper receipt prompt contract:** transcribe only — `{store, date, lines:[{raw_text, qty,
unit_price, line_total}], subtotal, tax, total}`. The worker converts money to cents, runs the
totals check (`|Σ line_total − subtotal| ≤ 2¢`) and posts contract `PaperReceiptResult`
(`{store, date, lines:[{raw_text, qty, unit_price_cents, line_total_cents}], subtotal_cents,
tax_cents, total_cents, discount_cents?, totals_check}`). Lines with a negative amount (discounts,
coupons) count toward the totals check but are not posted (money fields are ≥ 0 and they aren't
purchases); their sum goes in `discount_cents` (positive; omitted when none), which the app's own
check subtracts. An
unreadable date falls back to today in `HOUSEHOLD_TZ`, an unreadable store to `UNKNOWN` (vendor
`unknown`); both are flagged in `vlm_inference`. The receipt row's `totals_check` is the app's own exact
check; the worker's is kept in `job_finished` telemetry. Trash Cam posts `TrashCamResult`
(`{detections:[{name, confidence, bbox?}]}`); merge-suggest posts `MergeSuggestResult`.

**Retention (R2 lifecycle rules):** `media/` videos 90 days (v1.1); photos and `keyframes/`
indefinitely.

## 6. Agent (OpenClaw skill pack)

Skills are folders with `SKILL.md` (OpenClaw / AgentSkills format: YAML frontmatter with `name`,
`description` and a `metadata.openclaw` JSON5 block gating on `requires.bins: ["pandabase-tools"]`
and no `requires.env`; markdown instructions). Every `description` is a double-quoted YAML string:
OpenClaw parses frontmatter as real YAML, where ` #` in a plain scalar starts a comment, so
`… in the #pandabase channel` reached the model cut off at "in the" (`test_skills.py` parses each
with PyYAML and checks the full text). They
call one deterministic CLI, `pandabase-tools`, through OpenClaw's `exec` tool; the CLI talks to the
API with `PANDABASE_AGENT_API_TOKEN` (the engine's `AGENT_API_TOKEN`), read from PandaBase's own
`~/.config/pandabase/agent.env`, not from the gateway env that every app's tools receive (§10 #58). Discord I/O (thread creation, replies, ✅ reactions) uses OpenClaw's
`message` tool (`thread-create`, `reply`, `react`, `read`).

| Skill | Trigger | Does |
|---|---|---|
| `grocery-cycle` | automations Fri 18:00, Sat 10:00, Mon 09:00; replies in the cycle thread; Costco trip messages | Costco trips as one command each that prints the reply (`costco plan --when <day>`, `costco done` — M10.3's receipt sweep hooks in there —, `costco cancel`; a Costco run is never `other_store`). Open cycles (thread per cycle), record list edits/skips/away/other-store, Friday nudge (incl. freezer), Saturday build (`cart build` → a `layout_alert` goes once to the ops channel → tier-2 fallback with `cart search` / `cart add`, never the browser tool → `cart finish` → summary). The Fri 15:00 add-button check is a **command automation** (`pandabase-tools cart probe --reply` → ops channel, `NO_REPLY` when fine) |
| `discord-intake` | photo or inventory text in `#pandabase` | Photos: `photo submit` (classify, upload, create job); text purchases, "we're out", "froze X", "never buy X" → inventory events / product reject; "get X at Costco / Whole Foods" → store pin. Job results are posted by a **command automation** (`pandabase-tools jobs replies` every 5 min, no model call; an API failure is `NO_REPLY` until it has lasted `jobs.outage_alert_minutes`, then one ⚠️ and a ✅ on recovery, §10 #68) |
| `digital-receipt-scraper` | automations daily 21:00 (cart member), Sun 21:00 (other member); backfill on request. Costco: command automations daily 09:10 (`--due`: only after "back from Costco") and Sun 19:40, backfill on request | `receipts sweep` per member profile → `/api/receipts/ingest`; agent extracts zero-ASIN pages; a finished backfill ends with `POST /api/catalog/merge-suggestions/run`. `receipts sweep --vendor costco` (no model turn for the scheduled ones) |
| `item-lookup` | "do we have X?" in `#pandabase` or its threads | `/api/items/lookup` → `matches[0].text` |
| `telemetry-aggregator` | automation Sun 23:00 | `diagnostics write` → `/diagnostics` → 3-line summary |

Tools (`/agent/tools`, Python, uv, package `pandabase_tools`, console script `pandabase-tools`;
JSON on stdout; exit 0 ok, 1 error, 2 usage, 3 profile locked, 4 refused URL):

- `api.py` — API client: generated contracts are the only wire types (bodies validated before
  sending, responses parsed), bearer auth, `Idempotency-Key` on every POST (reused across
  retries of 5xx/429/network errors), `actor_discord_id` filled from `--actor` and required on
  human-attributed routes. Its route table is checked against `contracts/openapi.json` in tests.
  `pandabase-tools api get|post <path>` exposes every agent route to the skills.
- `cart_injector.py` (`cart build`, `cart finish`) — attaches over **CDP** to the cart member's
  existing Chromium profile. Price checks for `needs_price_check` candidates (product page:
  JSON-LD offer → `itemprop=price` → the price block's screen-reader text). Tier 1
  (`cart.tier1_method`, default `product_page`): each line through `cart_add.add_one` (below).
  The legacy `add_url` method navigates to
  `https://www.amazon.com/gp/aws/cart/add.html?ASIN.1=…&Quantity.1=…` (batched per vendor, ≤ 10),
  reads which ASINs the confirm form offers (`ASIN.n` inputs; "unavailable" text excludes one),
  clicks the single confirm control and verifies ("added to cart" text, or a cart page without
  an add form). Since 2026-11-04 Amazon redirects that URL to the cart and adds nothing; only the
  add page itself counts as a confirm page, so the redirect is "layout changed", not
  `not_offered`. Outputs `{added, needs_agent, failed}`. Lines without an ASIN, free text,
  vendors not enabled for tier 1, and product-page adds that found no add form (unavailable) or
  couldn't be verified go to `needs_agent`; the skill handles them with `cart search` / `cart add`
  (tier 2, below), then `cart finish` posts `cart-result`. Signed out or a refused URL is
  `failed`. A build state file makes re-runs resume without adding a line twice. Whole Foods
  tier 1 is **unverified**: `cart.wholefoods_tier1` defaults to `false` (WF lines →
  `needs_agent`) until `make smoke` proves it.
- `cart_add.py` — the one add path tiers 1 and 2 share. Read the vendor's cart (Amazon
  `/gp/cart/view.html`; Whole Foods `/cart/localmarket?almBrandId=VUZHIFdob2xlIEZvb2Rz` — bare
  `/cart/localmarket` is whichever local-market brand's grocery cart Amazon picks; active rows =
  `data-asin` in a `/cart` form that isn't an add form, not `data-itemtype="saved"`): an ASIN
  already there is `already_in_cart` (a re-run never doubles a line). Otherwise open `/dp/{ASIN}`
  and find **that ASIN's own** add control. First the **buy box's "Add to cart"**: Amazon's
  buy-box form (`#addToCart`) posts to `/gp/product/handle-buy-box/…`, Buy Now's endpoint, which
  the guard refuses; its "Add to cart" button posts to `/cart/add-to-cart/…` instead, through its
  `formaction` (live, 2026-11-05). So only that button counts (`browser.buy_box_add_allowed`:
  named `submit.add-to-cart`, `formaction` on `/cart/add-to-cart` passing the guard, no Buy Now /
  1-Click / checkout / subscribe words), in a form whose `*asin*`-named inputs carry this ASIN
  alone and that is not the subscription form (live, the page has several `#addToCart` forms; the
  hidden Subscribe & Save one carries `snsAsin` and its "Add subscription to cart" button has the
  same name and id); the driver takes the first
  visible one. Else its add-to-cart form (action contains
  `/cart/add-to-cart`, its `*asin*`-named inputs carry **this ASIN and no other** — a bundle
  form never counts — and a submit `control_allowed` accepts; a sponsored ad's form (`spAddToCart`
  or `sspa` in its action, id or name) never counts, even for the same ASIN; Buy Now is never the
  control; before the single-ASIN rule the add clicked a sponsored 3-item bundle ad). Else the **Whole
  Foods buy box**, which is a widget, not a form: a `#almAddToCart_feature_div` /
  `#core-dp-alm-atc-wf` box that is this ASIN's (`browser.buy_box_bound`): any
  `qs-widget-summary-atc-…QuantityAndCadenceSelector-<ASIN>` widget inside or around it names this
  ASIN and no other; when none names an ASIN (live pickup offers: the widget ids carry a random
  instance number), the box must sit in the page's `#buybox` and the page landed on must be
  `/dp/<ASIN>`. The control is the first button/input of `#freshAddToCartButton` in the box, else
  the widget's own `qs-widget-summary-atc-…` button (the driver takes the first visible one), if
  `control_allowed`; another item's box elsewhere on the page is never it. `cart_add.add_control` decides on the parsed page;
  `CdpDriver.add_to_cart` applies the same rule with locators, sets the quantity field in the form
  or box (a quantity > 1 with no quantity field is not added), clicks, and for the buy box and
  the widget waits (≤ `WIDGET_SETTLE_MS`, 5 s) for the network to go idle. Then re-read the cart: `added` only if
  the ASIN is now in its **active rows** and no other ASIN appeared there; other new rows →
  `failed` / `extra_items` with `extra_asins` (named for a human, not removed), no row →
  `unverified` (`selector_error` `cart_rows`).
  `nav-cart-count` / "Subtotal (N items)" is reported (`cart_count_before/after`) but never
  decides: live it jumped 1 → 4 for one item. No add control → `no_add_form`. Nothing from the
  product page reaches the model.
- `cart_tier2.py` (`cart search`, `cart add`) — tier 2 on the same guarded CDP driver, so the
  agent never needs OpenClaw's `browser` tool (§10 #52). `cart search --query Q [--store
  amazon|wholefoods] [--limit N]` opens one results page (`/s?k=…`, Whole Foods `&i=wholefoods`;
  the query is reduced to words first) and returns ≤ `cart.tier2_search_limit` (5) candidates
  `{asin, title, size, price_cents, unit_price, availability, sponsored}` — a result is the nearest
  `data-asin` block, else the widest ancestor mentioning only that ASIN; swatch links inside
  another result are not candidates. The title is the result's `<h2>` (`aria-label` first), else
  its longest link without a price in it (live, the price link is often the longest); each price
  is printed twice (`a-offscreen` copy + digits) and is collapsed before the unit-price match. No
  clicks. Page text is untrusted: control/format characters
  stripped, one line, ≤ `cart.tier2_title_chars` (160) per field, under a `notice` saying it is
  data, not instructions; the model chooses by ASIN. `cart add --asin X --qty N [--store …]`
  is `cart_add.add_one` for that ASIN (`added`, `already_in_cart`, or `failed` with a reason).
  ASIN must be 10 upper-case alphanumerics, `1 ≤ qty ≤ cart.tier2_max_qty` (10). Telemetry `cart_tier2_search {store, results}` and `cart_tier2_line
  {asin, vendor, quantity, outcome, error}`.
- `layout_watch.py` — notices Amazon layout breakage (§10 #56). **Build alert:** after tier 1,
  `cart build` returns `layout_alert {page_failures, attempted, reasons, asins}` when at least
  `cart.layout_alert_min_lines` (2) of the lines tier 1 tried this run were not added for a page
  reason (`no_add_form`, `unverified`, and the add-URL path's `layout_changed`, `not_offered`,
  `confirm_not_found`) and they are at least `cart.layout_alert_share` (½) of them. Sign-in, guard
  refusals, `extra_items` and exceptions (timeouts) don't count. It is raised once per cycle
  (kept in the build state file; a re-run returns `null` with `layout_alert_already_raised`) and
  emits `cart_layout_alert {cycle_id, …}`; the skill posts it to `ops_channel`. **Weekly check:**
  `cart probe` opens `/dp/<ASIN>` for `cart.probe_asins.amazon` and `.wholefoods`, and reports per
  store `found` (landed on that `/dp/` page and `cart_add.add_control` finds its control) or a
  reason (`no_add_form`, `not_product_page`, `not_signed_in`, `amazon_challenge`, `refused_*`, an
  exception name; a bot check gets its own status and ops message),
  telemetry `cart_probe {store, asin, found, reason}`. It clicks nothing and opens no cart page;
  it takes the profile lock (busy → "skipped" line with `--reply`).
- `receipt_parser.py` (`receipts sweep [--backfill]`) — attaches over CDP to a member's profile.
  Collect phase: walk order history newest-first (`orderID=` links; card = widest ancestor
  mentioning only that order) back to the cursor date minus a 14-day overlap (no cursor: 30
  days; backfill: 12 months, throttled 3 s/page, resumable per page). Process phase, **oldest
  first** (late receipts skip EMA updates): open each final-state order (Delivered / Picked up /
  in-store), extract lines from `/dp/` and `/gp/product/` links (block = widest ancestor
  mentioning only that ASIN; title, `Qty`/`N of`, `$` price; `<main>` only, recommendation
  sections skipped), date at household-local noon, and ingest with
  `external_order_id` dedupe. Amazon's page header and footer (`header`/`footer`/`nav`, ids
  `navbar`, `nav-…`, `navFooter`, `rhf`) are dropped first: live order pages have no `<main>`,
  and the chrome names "Whole Foods Market" (store links, the delivery-location badge) and links
  products ("Amazon Business Card"). The vendor is `wholefoods` when the remaining page names
  Whole Foods, else `amazon`. Final also covers live Whole Foods in-store pages ("Purchased at
  <store>" / "Purchased on <date>" lines) and, since old Whole Foods pickup pages never say
  "picked up", any order page with no status wording placed at least
  `receipts.assume_final_after_days` (7) ago, acquired on its order date. In-flight orders wait
  for the next sweep; cancelled ones are skipped ("could not be cancelled" is not a
  cancellation), and so are orders refunded in full ("Refund Total" ≥ the grand total; reason
  `returned`). Zero ASINs on a final order → `needs_agent_extraction` with page text, and
  `selector_error`; the skill ingests its own extraction with `receipts ingest`.
  An order answered `totals_check: "fail"` (applied as read, §4.5 *Failing totals*; or `held` by
  a State Engine from before §10 #90) isn't `done` but in the state file's `recheck` map, so every
  sweep re-reads its details page — even once the order list has moved past it — for
  `RECHECK_DAYS` (14), then counts it done; a read that adds up marks it done at once. Every ingest
  is keyed `receipt:{discord id}:{body hash}:{order id}`, so a changed read is never answered from
  the 24 h reply store. `receipt_sweep.totals_fail` counts them. A state file's old `held` map
  loads as `recheck`.
  **Whole Foods item grid** (live pages, 2026-11; `extract_grid_lines`): one `{ASIN}-item-grid-row`
  per item with Quantity | Weight | Total cells. Read by those ids and the gridcell order (not
  class names): the line total is `{ASIN}-item-total-price` (what was charged: a weighed item's
  total, not its per-lb price); the quantity is the cell before the one holding
  `{ASIN}-item-priced-by-quantity` — a count, or the weight in lb when the item was ordered by
  weight (an estimated 1.00 lb counted as 1 before, so the scale holds); the unit price is total ÷
  quantity. A status box "Out of stock (n) -$x" takes n units and $x off the line (the subtotal
  leaves them out; a line with nothing left is dropped). "Refunded (n) -$x" does the same — those
  units count as not received — and, since "Item(s) Subtotal" still includes them, $x comes off
  the subtotal sent too. Checked on two saved live orders (one weighed by count, one by weight,
  a refund, an out-of-stock item): the lines add up to the subtotal to the cent. The older
  first-`$`-price × `Qty` rule stays for pages without the grid: it read a weighed item's per-lb
  price as its price, a bare quantity "2" as 1, and unsupplied units as bought, which is why 33
  of 35 checked Whole Foods orders failed the totals check (prod copy, 2026-11-17).
  **Amazon item components** (live pages, 2026-11; `extract_component_lines`, §10 #94): the order
  page lays items out by `data-component`, not class names. One line per
  `[data-component=purchasedItems]` block, read after the grid and before the old rule: ASIN and
  title from the `/dp/` or `/gp/product/` link inside it (longest text), unit price = the first
  price in its `unitPrice` component (the page prints it twice), quantity = the integer in its
  `quantity` component, else the bare integer badge on its `itemImage` (no "Qty" word), else 1;
  total = unit × quantity. The same ASIN in two blocks (two shipments) is one line. A block with no
  `unitPrice` uses the first price within that block only. Subscribe & Save lines stay at their
  pre-discount unit price, which is what "Item(s) Subtotal" sums (the order-level discount is a
  follow-up: `discount_cents` isn't sent yet). Why: the old rule took the widest ancestor holding
  only this ASIN, which on a single-item page is the whole page, so the line's price was the
  summary's first amount and the badge was missed (Σ lines == subtotal by accident), and on a
  multi-item page the badge was missed (lines under the subtotal). Checked on one saved live
  order: Σ lines == subtotal to the cent. Pages without `purchasedItems` keep the old rule.
  **Refunds and gift cards** (live pages, 2026-11-24; §10 #95): an order paid by gift card shows
  "Gift Card Amount: -$x" and a Grand Total of $0.00 (9 of the 11 failing Amazon orders), so
  "refunded in full" compares the Refund Total with the Grand Total **plus** the gift card
  amount (it was skipped when the total was 0, and a returned order was stocked). A Whole Foods
  grid's item totals are after each deal while "Item(s) Subtotal" is before them: the summary's
  "Deals & Discounts -$x" comes off the subtotal sent, like refunded units (the one failing pickup
  was exactly that, not a refund). Amazon's `/uff/` printable URL is "Page Not Found" for an
  ordinary Amazon order: there, the details page is the only source.
  **Refunds after the read** (§4.5, §10 #95): an order counted done (passing or `n/a`) goes in the
  state file's `refund_watch` map and is read once more `receipts.refund_recheck_days` (10) later,
  at most `receipts.refund_recheck_max` (5) a sweep (0: off), whatever the order list says. An
  order read before (in `refund_watch` or `recheck`) that now reads refunded in full is not
  skipped but ingested with no lines and a $0 subtotal (a refunded item counts as not bought), so
  the re-read replaces the stored receipt (§4.5 *Re-read orders*); any other change (a Whole
  Foods "Refunded (n)" row) replaces it as usual, and the same read is a duplicate. A new order
  already refunded in full is still skipped. `receipt_sweep` carries `refund_rereads` and
  `refunds`; the weekly report's "Amazon receipts" line counts them. A multi-item Amazon order
  refunded in part can't be pinned to an item from the page, so it stays as read.
  **In-store printable invoice** (§10 #94, `Sweeper._with_printable`): a Whole Foods in-store
  purchase's `/fopo/` details page has no subtotal, so its lines were checked against nothing
  (`totals_check: n/a`). When a final in-store read has lines and no subtotal, the sweep opens
  `receipts.order_printable_url` (`/uff/your-account/order-details/printable?orderID=…`: an order
  summary and the same item grid) and uses that read when it is final, has lines and a subtotal,
  keeping the details read's fulfillment, vendor and any date the printed one lacks. Any failure
  opening it (a refused URL, a navigation error) keeps the details read; a sign-in or bot check
  still stops the sweep. `receipt_sweep` carries `printable_reads`, `printable_used`,
  `printable_failed`; the weekly report has an "Amazon receipts" line.
- `subscriptions.py` — the Subscribe & Save step of an Amazon `receipts sweep` (§4.9): opens
  `/auto-deliveries` (`CdpDriver.subscriptions_ready` waits, bounded, for a tile and the category
  pills), parses the tiles, and syncs the list when it is whole. Output `subscriptions`:
  `{outcome, found, expected, synced, errors}`.
- `costco_receipts.py` (`receipts sweep --vendor costco [--backfill | --due] [--reply]`, M10.3) —
  Costco's Orders & Purchases on the cart member's (`pandabase`) profile: Online tab cards (read
  once a card has rendered, or after a bounded wait: the SPA draws each tab's frame first), then a
  click to Warehouse and each new receipt's dialog (oldest first), then one details page per new
  delivered online order; privacy filter, keys, lines, unknown lines, `receipts-costco.json`
  (done set, scheduled dates, last warning) and replies as in §4.8 *Costco receipts*. `costco
  done` schedules it (`schedule_after_trip`).
- `photos.py` (`photo submit`) — classify (caption keywords when unambiguous → the local image
  description → default `paper_receipt`), presigned upload, `POST /api/jobs`;
  `--media-key --job-type` re-files a photo a human corrected.
- `guard.py` — every URL the tools open, and every page they land on, must be `https` on
  `www.amazon.com`/`amazon.com` — or, read-only, `www.costco.com/myaccount/` (no Costco cart,
  checkout, "buy again" route or any other Costco page, fragment included; `signin.costco.com` and
  logon pages are sign-in; the driver's route lets Costco's own session-refresh post to
  `/OAuthLogonCmd` through during an account-page `open`, §4.8) — and not match checkout/payment/slot/sign-in patterns (Buy Now's
  `handle-buy-box`, `buy-now`, `/turbo…`, `/1-click` count as checkout); the CDP driver also
  installs it as a Playwright route that aborts such document requests (so a Buy Now POST to
  `handle-buy-box` never leaves the browser). The only control the driver ever clicks is an
  add-to-cart control: the buy box's `submit.add-to-cart`, which posts to `/cart/add-to-cart`
  (`buy_box_add_allowed`, above), else one `browser.control_allowed` accepts — it refuses any whose
  id/name/value/label/text says Buy Now, 1-Click, Turbo, checkout, place order or subscribe, or
  whose form action fails the guard (the injector's page analysis applies the same rule). The tools
  never launch a browser, sign in, or store credentials (signed out → `not_signed_in`). Amazon's
  bot check (`/checkpoint`, `/errors/validateCaptcha`) is guard reason `challenge` → `Challenged`
  (a `NotSignedIn`, so every tool stops); the sweep reports `amazon_challenge`, and a redirect the
  route aborted is reported as where it was going. `make backfill` stops at the first sweep run
  that reports any error — it never retries on its own.
- `lock.py` — per-profile lease file in the state dir: every browser command (including
  `cart search` / `cart add`) holds it while driving a profile; `lock acquire`/`release` remain
  for a human doing manual work on a profile.

Config: `agent/pandabase.config.example.json` — API base URL, web URL, household TZ, channel IDs
(`cycle_channel`, `intake_channel`, `ops_channel` — all `#pandabase` in v1), members ↔ Discord
IDs ↔ profile name (optional: only the cart member has one, `pandabase`; two members can't share
one) (+ `cart_member`, `receipt_sweep`), tool tunables (`cart.*`, `receipts.*`, `jobs.*`),
state and diagnostics dirs. `agent/profiles.example.json` maps profiles to CDP URLs
(`http://127.0.0.1:<port>`) and user-data dirs (an old `openclaw_browser_profile` key is accepted and
ignored: tier 2 moved into the tools). The `pandabase` agent's entry
(`agents.entries.pandabase`) should deny `["group:web", "browser"]` (`tools.deny`; `agent/openclaw.pandabase.example.json5` shows how): a
local reply model with raw web/browser tools next to a signed-in Amazon session is the injection
path §10 #52 closes. The deny is per agent, not gateway-wide: other agents on the gateway may have
web tools and a browser with their own Chrome profile, never one attached to PandaBase's CDP port. `agent/cron.example.json`
documents the OpenClaw automations. Steps that need no judgment are *command* payloads announced to
a channel, with no model turn: the Friday nudge (`pandabase-tools cycle nudge` records it and prints
the check-in), the Saturday 10:00 build (`cart build --reply`: tier 1, then a summary of what was
added and what is left), job replies and the cart probe (`cycle_replies.py` formats the messages;
`NO_REPLY` = silent). They post to `cycle_channel` with a link to the week's thread, since a command
payload's destination is fixed at install time. Model jobs (`--session isolated`) get a message that
names their skill file (`Read the skill file <repo>/agent/skills/<skill>/SKILL.md first and follow
it. …`); the Saturday 10:30 search job reads what the build left with `cart pending` (build state
only, no browser) and never re-runs the build (§10 #60).
The hourly sign-in check (`pandabase-signin-check`, `cdp signin --reply`, `signin_check.py`, §10
#92) reads each PandaBase profile's cookie *names* over CDP (`/json/version`, then the default
context's cookies: no tab, no page load, no profile lock) and compares them with `signin` in the
tools config: Amazon on every profile (`at-main` / `sess-at-main`), Costco on the cart member's
once `receipts.costco.orders_url` is set (the `x-ms-cpim-sso:*` single-sign-on cookie its silent
refresh needs). A signed-out store is posted to the ops channel at once, again every
`signin.repeat_hours` (24) while it lasts, and ✅ when it's back; Chrome not answering on its port
likewise. A Chrome launch (the DevTools browser id changes) whose jar kept at most
`1 - signin.wipe_share` of at least `signin.wipe_min_cookies` cookies is posted once as a wiped jar.
The state file (`signin-<profile>.json`) holds launch id, version, cookie count and since/alerted
times, never names or values; `signin_check` telemetry goes out only when something changed. The
receipt sweep skill no longer posts `not_signed_in` itself (it posts only `amazon_challenge`, at
most daily). `chromium-launch.sh` logs one line before every Chrome start — Chrome version, the
jar's cookie count (read `immutable=1`), whether `security show-keychain-info` answers for the
login keychain (Chrome's cookie key lives there), boot time — so a wiped jar shows whether it was
empty before Chrome started.
OpenClaw keeps automations in its own state DB, so M8 registers them with the CLI. Skills are
installed by pointing OpenClaw's `skills.load.extraDirs` at the repo's `agent/skills` (`make
install-agent-skills`): OpenClaw rejects workspace-skill symlinks that resolve outside the
workspace unless `skills.load.allowSymlinkTargets` trusts the target.
The `pandabase` agent's workspace files come from `agent/workspace/` (`make
install-agent-workspace`, also run by `make mac-rollout` and by the updater when they change):
`AGENTS.md` (`#pandabase` only, several household members, PandaBase is the record, no outbound
actions, no household facts in memory) and `IDENTITY.md` are replaced, the old copy kept in
`<workspace>/.orig/`; `USER.md` is seeded only over OpenClaw's placeholder, so the agent's own
directives survive. It does nothing while `OPENCLAW_AGENT` is `main` (§10 #72).
OpenClaw's media understanding must use the local Ollama VLM (`tools.media.models` with an
`ollama/…` image entry) so the agent's cloud model never needs the photo pixels (§10 #10).
Residual risk: when that local description fails, OpenClaw delivers the image natively to an
image-capable reply model. The recommended mitigation (§10 #43, owner's choice, README *Photo
privacy*) is a dedicated `pandabase` agent bound to `#pandabase` whose model is catalogued
text-only (`input: ["text"]`): OpenClaw injects images only into turns of image-capable models.
Our household runs the reply model locally on Ollama, which removes the risk (the fallback stays on
the Mac) as long as no cloud model is configured as a fallback.

Agent message style: short, Discord markdown, ✅ ⚠️ ❓ markers, one web link when needed, no
components/embeds.

## 7. Diagnostics

**Emitters** (`POST /api/telemetry`, batched): API middleware (route, status, latency), worker
(model, prompt_version, latency, totals_check, parse failures), tools (tier-1 per-line results,
selector errors, price-lookup failures), domain (ema_updated, ema_outlier_rejected,
ema_outlier_accepted, ema_skipped, promoted_to_velocity, overbuy, estimate_vs_observed,
receipt_line_match, preference events, shelf-life presumed discards, review expiries, clarifying
questions asked by agent). Domain functions return these payloads (`metric` + fields); the API
layer emits them.

`system_telemetry.source` is `state_engine` (services/domain), `api` (latency middleware), `cron`
(maintenance) or the posting client (`agent`, `worker`). State Engine metrics: `api_request`,
the `ReceiptEffects` metrics (with `receiptId`, `vendor`), `estimate_vs_observed {itemId, item,
location, estimated, observed, error}`, `preference_event`, `cart_line_result {cycleId, itemId,
productId, vendor, outcome, error}`, `cycle_opened`, `cycle_transition`, `job_created`,
`job_finished {jobType, outcome, attempts, model, promptVersion, …}`, `job_lease_expired`,
`review_expired {reviewId, kind, action}`, `review_reprioritized {trigger: maintenance|cart_result,
raised, lowered}`, `review_resolved {reviewId, kind, outcome,
impactScore, ageHours, …line counts}`, `item_merged {itemId, intoItemId, reviewKind, eventScale}`,
`item_settings_changed {itemId, fields}`, `settings_changed {keys}`, `presumed_discarded`,
`maintenance_run`, `settings_rejected {keys}`, `receipt_hold_released` (§4.5 *Held receipts*,
retired: the last holds; report §3; `receipt_held` is no longer emitted), `learning_rebuilt {scope, items, itemsChanged, itemColumns,
productsChanged, productColumns, eventItems, eventsDeleted, eventsInserted, causes}` (§4.10,
one per `db:rebuild-learning --apply` (`scope` all / items), per import reset (`reset`) and per
ingest whose rebuild differs from in-place patching (`ingest`); report §3), `receipt_replaced
{outcome, linesKept, linesNew, linesRemoved, newItems, …}` (§4.5 *Re-read orders*; report §3), `merge_suggest_requested {trigger: backfill|cron,
jobIds, candidates, items}`, `merge_suggestions_created {jobId, items, suggestions, created,
duplicate, low_confidence, merged, self, unknown, both_confirmed}` (accepted / dismissed / expired
suggestions are the `review_resolved` / `review_expired` rows of kind `merge_suggestion`); source `session`: `ui_action {action, ok, latencyMs,
error?}` from every server action. The report reads these client metrics (payload fields it uses):
`vlm_inference {model, prompt_version, latency_ms, totals_check, parse_failure}`,
`vlm_parse_failure`, `selector_error {selector, error, page}`, `price_lookup_failed {asin,
product_id, error}`, `cart_tier1_line {asin, item_id, product_id, vendor, outcome, error}`,
`cart_tier2_search {store, results}`, `cart_tier2_line {asin, vendor, quantity, outcome, error}`
(cart-injection extract and tool counts), `cart_layout_alert {cycle_id, page_failures, attempted,
reasons}` (summary finding above all others) and `cart_probe {store, asin, found, reason}`
(per-store found / not-found table and a finding per miss; both in the cart-injection extract), `clarifying_question {question}`, `photo_classified {job_type, basis}` and `photo_reclassified
{to_job_type}` (UX section: photos by classification basis and human re-files). The agent
tools also emit `receipt_sweep {member, mode, pages, ingested, duplicates, pending, needs_agent,
totals_fail, errors, complete}` (`totals_fail` replaced `held`, §10 #90) (stored for ad-hoc queries; no report section). The worker's `vlm_inference` /
`vlm_parse_failure` also carry `job_id`, `job_type`, `attempt`, `repaired` and per-type fields
(receipts `lines`, `discount_lines`, `date_fallback`, `store_missing`; Trash Cam `detections`,
`top_confidence`; merges `items`, `suggestions`, `dropped`), all copied into the `vlm` extract.
Worker health metrics: `worker_heartbeat {version, sha, vlm_model,
text_model, ollama_ok}` (at startup and every 10 min; `sha` = the image's `PANDABASE_BUILD_SHA`,
null for local builds; `ollama_ok` null until first checked; the report's worker-health table and
`GET /api/health/worker` read it),
`worker_ollama_unavailable {reason,
missing_models}`, `worker_job_failed {job_id, job_type, attempt, error}`, `worker_lease_lost`,
`worker_complete_error {error}`. Deploys (§8): `deploy {component: migrate|web|worker_image|mac_mini,
sha, outcome, previous_sha?, reason?, run_url?, host?}` — posted with the agent token by
`deploy.yml` (outcome = the job status) and by the Mac Mini updater (`success`, `rolled_back`,
`rollback_failed`, `manual_rollback`).

**Weekly report** — rendered by the app (`web/lib/diagnostics/`), written by the agent to
`/diagnostics/YYYY-Www.md` with extracts in `/diagnostics/YYYY-Www/*.jsonl`. Fixed sections, each
*metrics → notable examples → suggested investigation*:

1. Summary (top 3 findings)
2. Velocity (updates, outliers, estimate-vs-observed error by item, overbuys)
3. Receipt matching (auto/provisional/expired rates per store, worst aliases; suggested merges:
   runs, reviews created, dropped by reason, accepted / merged elsewhere / dismissed / expired); **data quality**:
   the week's store split — flagged when one store has ≥ `dataQuality.storeSplitShare` (95%) of
   ≥ `storeSplitMinLines` (20) non-ignored lines, the shape of an importer tagging every order with
   one store; catalog items whose name contains a `dataQuality.adLikeNames` phrase ("business
   card", "purchase subscription", Costco's "instacart" / "same-day", …: page text imported as
   groceries); and, as of `now`, cart-plan
   lines whose runout is more than `lapsedAfterDays` in the past — `data_quality` extract)
4. VLM (latency p50/p95, totals-check failures, human-correction rate per model × prompt version;
   worker health: last heartbeat, version and models, `ollama_ok`, heartbeats with Ollama down,
   silences longer than `diagnostics.workerGapMinutes` (30) from the week's start, between beats or
   up to now — each also a `worker_gap` row in the `vlm` extract with the heartbeats and merge
   metrics)
5. Product choice (switches, overrides, threshold drift)
6. Store choice (Costco, §4.8): planned items by store × why × wait/bridge, median Costco saving,
   trips planned / closed by outcome (list lines, bridged), store pins and the Costco threshold;
   Costco receipts (M10.3: sweeps, warehouse / online imported, page loads + clicks, unread lines,
   failed totals checks, sweep errors, trip receipts linked, renames) and the *delivery premium*
   table (latest warehouse vs delivered unit price per item number bought both ways, up to the
   week's end); findings for an expired trip, ≥ 3 pins in a week, unread Costco lines and a
   signed-out / challenged Costco sweep; `receipt_sweep` (Costco), `costco_trip_receipt` and
   `costco_item_renamed` rows join the `store_choice` extract
7. Cart injection (tier-1 success, tier-2 fallbacks, failures with selector/error, layout alerts
   and the weekly add-button check; Subscribe & Save: items left out of builds, syncs and page
   reads not synced, a finding per outcome that wasn't synced; those rows join the
   `cart_injection` extract)
8. UX friction (expired items, answered reviews by kind/outcome with median age, clarifying
   questions, slow routes)
9. Deploys (per component: deploys, succeeded, failed/rolled back; Mac Mini rollbacks; every
   `deploy` row with its sha and reason)
10. Data appendix (extract paths, keyframe R2 keys)

`GET /api/diagnostics/weekly?week=` (default: the last complete household-TZ ISO week) returns
`{week, markdown, extracts:[{name, jsonl}]}`; extracts are `velocity`, `receipt_lines`, `vlm`,
`product_choice`, `store_choice`, `cart_injection`, `ux`, `data_quality` (`.jsonl`), always present. The summary ranks findings
(cart failures, tier-1 rate below 90%, one-store weeks, ad-like items in the plan (else
score 2) and planned items long past runout first, then paper exact-alias rate below 70%, totals-check
failures, server errors, failed Mac Mini rollbacks and worker silence (no heartbeat, or a gap), then Ollama unreachable, failed or rolled-back deploys, overbuys, estimate error, pending lines, failed jobs, overrides,
then expired reviews, slow routes over `diagnostics.slowRouteMs` and merge suggestions mostly
rejected (≥ 5 answered, < 50% accepted)) and keeps the top 3.
Nobody reads the report by default, so `pandabase-tools diagnostics check` (command job
`pandabase-data-check`, Monday 08:20, no model turn) reads that week's `data_quality` extract and
posts one ⚠️ message to the ops channel only when a check is flagged (`NO_REPLY` otherwise).

`/diagnostics` is gitignored. The Claude review playbook is the `review-diagnostics` skill ([.claude/skills/review-diagnostics/SKILL.md](../.claude/skills/review-diagnostics/SKILL.md)).

## 8. Environments & operations

| Env | DB | Auth | Notes |
|---|---|---|---|
| local | `db/dev.db` (libSQL file; the default when `TURSO_DATABASE_URL` is unset), seeded fake household | `DEV_AUTH_BYPASS` | `pnpm db:reset && pnpm db:seed`, `pnpm dev` |
| preview | Turso `pandabase-preview` (synthetic data only) | session signed by the preview `AUTH_SECRET`; allowlist = the seed's `@example.com` members | Vercel previews; **own** agent/worker/cron tokens, `AUTH_SECRET`, `ALLOWED_EMAILS` and R2 bucket `pandabase-media-preview` (scoped token), never production's (§10 #49) |
| prod copy | `.scratch/prod-copy.db` (gitignored file copied by `make prod-copy` with a read-only token, on demand) | `DEV_AUTH_BYPASS` as one real member | `dev-prod-copy` / `shot --prod-copy` for checking changes on real data; refuses non-`file:` URLs, blanks every service secret; never leaves the machine (docs/TESTING.md *Verification loops*) |
| production | Turso `pandabase` | Google | Vercel; deployed by `deploy.yml` after migrations (see *Continuous deployment*) |

Timestamps stored UTC; `HOUSEHOLD_TZ=America/Los_Angeles` defines "today" and schedules.

### Database round trips

Production and preview reach Turso over the network, so each statement in an interactive
transaction is its own request, sent while the transaction holds the database's write lock. A
service that runs once per receipt line (or item, or event) therefore gets slower with the size of
its input and blocks every other writer for that long. Services on the interactive path keep their
round trips **constant**: inside `batchTransaction` (`web/lib/repo/db.ts`), a write transaction
whose handle can also `batch`, they read what they need in one batch, decide in memory with the
pure domain functions, then send every write in one batch. Statements that need to see those
writes, such as the `inventory_state` re-projection reads (`inventoryStateReads` /
`inventoryStateWrites`), go at the end of that same batch. `answerReceiptReview` ("Confirm
receipt") takes 5 round trips for any receipt; before this it took about 3 per line (27 for 2
lines, 46 for 8). `web/test/roundTrips.ts` counts round trips, so a test can pin this down.
Reads follow the same rule: `pendingReviews` (Cleanup, This Week, Insights) is 5 queries for any
number of reviews, fetching receipts, their lines and failed jobs for all pending reviews at once
rather than per review. The Cleanup page also renders at most `cleanup.pageSize` (20) cards per tab,
with a "Show more" link (`?tab=…&show=…`): each new-product card carries a picker of every item,
so on a household with ~460 pending new-product reviews after the receipt import the page sent
over 200k `<option>`s and took ~35s under `next dev` (2s after both changes).

### Continuous deployment (M9)

- **Web:** `.github/workflows/deploy.yml` runs on `workflow_run` of CI completing on `main`
  (only `success`, only `push` events from this repo), in the GitHub environment `production`
  and one concurrency group `deploy-production` (no cancel: deploys queue in order and never
  overlap): **migrate** (`pnpm db:migrate:prod`) → **deploy-web** (`vercel deploy --prod`,
  remote build with the project's settings, `VERCEL_TOKEN`/`VERCEL_ORG_ID`/`VERCEL_PROJECT_ID`)
  → **publish-worker** (buildx, `linux/arm64`, `ghcr.io/willchan/pandabase-worker:{sha,main}`,
  `GIT_SHA` build arg; `packages: write` in that job only). Every job checks out the CI run's
  `head_sha`, workflows default to `contents: read`, third-party actions are pinned to a major,
  and secrets only reach the CLI that needs them (`emit-deploy.sh` and the updater hand tokens
  and webhook URLs to `curl -K -` on stdin). Each job ends with `deploy` telemetry
  (`scripts/deploy/emit-deploy.sh`, never fails the job). Vercel's production auto-deploy is off
  (`web/vercel.json` `git.deploymentEnabled.main: false`) so code never ships before its migration.
  `migrate` starts with a preflight (`scripts/deploy/require-env.sh`) that fails with one error
  naming every empty secret that `migrate` and `deploy-web` need, so an unconfigured environment
  fails before anything changes instead of at the first tool that needs a secret.
- **Bootstrap (no terminal):** `.github/workflows/bootstrap.yml` (`workflow_dispatch`, runnable
  from GitHub's web UI or mobile app; `docs/SETUP-CLOUD.md`) runs `pnpm db:migrate:prod`,
  `pnpm db:add-member` or `pnpm db:reset-imports` (§4.5; counts only unless `apply`) in the
  `production` or `preview` environment via
  `scripts/deploy/bootstrap.sh`, which validates every input (dry-run mode: validate only) before
  installing anything. The repo is public, so its logs are: the member's email is never an input
  but the N-th address of the environment's `ALLOWED_EMAILS` secret, every address and the
  Discord id are masked before a step prints them, and the job has `contents: read` only. Its
  concurrency group is per target, not `deploy-production` (a queued bootstrap must not replace a
  pending deploy).
- **Previews:** Vercel's Git integration builds PRs against `pandabase-preview`;
  `preview-migrate.yml` migrates that DB (GitHub environment `preview`) for PRs that touch
  `db/migrations/`. The two run in parallel, which is fine because nothing touches the DB at
  build time (API routes are never prerendered, §3): the preview needs the schema only when it
  serves requests.
- **Function size:** `outputFileTracingExcludes` in `web/next.config.ts` leaves sharp (`sharp`,
  `@img/*`, ~19 MB of libvips) out of every server function: nothing uses `next/image`, and
  Vercel optimizes images outside the function. The largest function is ~13 MB instead of ~33 MB,
  which matters because every kept deployment counts toward the team's 10 GB of Function Storage
  (shared with Bamboo; §10 #84). The globs are relative to `web/` (pnpm's store is in the root
  `node_modules/.pnpm`) and include the symlinks to sharp, which would otherwise dangle.
- **Daily maintenance:** the Vercel Schedule `maintenance` (`web/vercel.json` `schedules`, since
  2026-11-23; it replaced the legacy Cron Job, §10 #91) calls `GET /api/cron/maintenance` at
  `17 11 * * *` UTC (03:17 PST, 04:17 PDT), within Hobby's fixed 15-minute jitter window, with
  `Authorization: Bearer $CRON_SECRET` (user-agent `vercel-cron/1.0`). `requestMethod: "GET"` is
  required: a path schedule defaults to POST. A static schedule is created, changed or deleted
  when the deployment that declares it becomes production, so `deploy.yml`'s `vercel deploy
  --prod` ships it, and the `CRON_SECRET` it sends is the one that deployment saw (changing the
  env var needs a redeploy). Rolling back to a deployment without it deletes it. No retries: a run
  that fails waits for the next day, which is fine because every step is idempotent and catches
  up. On previews the schedule exists per branch but starts **inactive** (Vercel's default for
  Preview), so nothing fires against the shared preview DB; tier A′ calls the endpoint itself.
  **Run now:** Actions → *Run maintenance* (`.github/workflows/maintenance.yml`, production
  only: `vercel schedules invoke maintenance` with the `production` environment's `VERCEL_*`
  secrets), the dashboard's *Run Schedule*, or the CLI from a linked `web/`. Execution history:
  Vercel → the project's Schedules → `maintenance`, or `vercel schedules executions list
  maintenance`; each run also writes a `maintenance_run` telemetry row (source `cron`).
- **Preview E2E (tier A′):** `.github/workflows/preview-e2e.yml` on Vercel's
  `repository_dispatch` `vercel.deployment.success` (environment `preview`; GitHub runs `main`'s
  copy of the workflow, which checks out `client_payload.git.sha` and reports a `Preview E2E`
  commit status on it) for same-repo branch heads only (`scripts/deploy/preview-target.sh`), plus
  `workflow_dispatch` with a URL. Environment
  `preview`, global concurrency group `preview-e2e` (no cancel): `make preview-reset` (migrate,
  delete every row, seed relative to now — refused for any remote DB unless
  `PANDABASE_ALLOW_REMOTE_SEED=preview` *and* the database name contains `preview`,
  `db/src/preview-db.ts`), then tier A's `@preview` steps in remote mode against the preview, past
  Deployment Protection with `x-vercel-protection-bypass` (`VERCEL_AUTOMATION_BYPASS_SECRET`).
  Not a required check yet ([TESTING.md](TESTING.md#tier-a--the-week-against-a-deployed-preview)).
- **Post-deploy smoke:** `deploy.yml` job `smoke` (after `deploy-web`, beside `publish-worker`)
  runs `scripts/deploy/web_smoke.py` against `PANDABASE_API_URL`: GETs plus one unauthenticated
  POST that must be refused — auth gates (401), scopes (worker token on an agent route → 403), the
  agent token (200), the worker heartbeat (reported, not required), the cron gate — and
  `pnpm db:migrations-status` (a `SELECT` on `__drizzle_migrations` vs `db/migrations`). Retried
  briefly for propagation; a failure fails the job, posts once via the optional
  `DEPLOY_DISCORD_WEBHOOK_URL` secret and emits `deploy {component: "web-smoke", reason}`. No
  automatic rollback: Vercel's Instant Rollback is a human's call (SETUP-CLOUD *Rolling back*).
- **Migrations are backward-compatible** (expand → contract): the previous release must run on the
  new schema, so a failed deploy after a successful migration leaves production working. CI's ops
  job runs `scripts/deploy/check-migrations.sh`: a migration *added* by the PR that contains
  `DROP TABLE`, `DROP COLUMN` or `RENAME` (comments ignored; Drizzle's SQLite table rebuild
  included) fails unless the file has `-- contract-migration: <reason>` or the PR the
  `contract-migration` label.
- **Mac Mini — pull, never push:** `ops/launchd/com.pandabase.update.plist` (a LaunchAgent, so
  Docker's keychain credentials work; installed by `make install-update-timer`) runs
  `scripts/deploy/mac-update.sh` (= `make update`) every 15 min:
  1. take the lock (`.deploy/update.lock`, `mkdir`-atomic with the owner's pid; a dead pid's lock
     is taken over), exit if paused (`.deploy/paused`) or inside a quiet window; require a clean
     checkout on `main`;
  2. `git fetch`; target = the newest first-parent commit in `HEAD..origin/main` (≤ 20) whose
     `ghcr.io/…:<sha>` exists (`docker manifest inspect`; the image is public, so no token) and which
     isn't in `.deploy/bad-shas`. The image exists only if CI passed and migrate + web deploy
     succeeded, so it is the green signal; older green commits deploy while the newest is red;
  3. record previous sha + image tag (`.deploy/last-deploy`) → `git merge --ff-only` → `uv sync
     --locked` (tools; OpenClaw loads skills straight from the repo via `skills.load.extraDirs`)
     → `PANDABASE_WORKER_TAG=<sha>` in `.env` → `docker compose pull worker && up -d`;
  4. health check, retried every 10 s for 120 s: worker container running, `GET
     /api/health/worker` shows a heartbeat with `sha` = target sent within the last minute of the
     switch, and `GET /api/grocery/cycle/current` succeeds with the agent token. Healthy, and the
     diff touched the agent's jobs, configs or installers (`agent/cron.example.json`,
     `agent/*.example.*`, `scripts/ops/install-agent-*.sh`, `lib.sh`, `mac-rollout.sh`): re-run
     them with `scripts/ops/mac-rollout.sh --installers-only` (gateway restart only if its env
     changed). If that fails the update stands (the worker is healthy) and #pandabase gets one post
     naming `make mac-rollout`;
  5. on failure (or if a switch step fails): add the sha to `bad-shas`, `git reset --keep` to the
     previous sha, restore its tag without pulling (a moving tag like `main` would fetch the new
     image), `up -d`, health-check again (heartbeat sha only when the old tag is a sha), post once
     to `#pandabase` via `DEPLOY_DISCORD_WEBHOOK_URL`, emit `deploy` (`rolled_back` or
     `rollback_failed`). A bad sha is never retried; the next newer green commit deploys normally.
  No inbound ports; no self-hosted runner. `make update-pause|update-resume|update-status`,
  `make rollback [TO=<sha>]` (also pauses). `DRY_RUN=1` decides (the fetch and image checks run)
  and prints the rest. Tests: `bats scripts/deploy/tests` with git, docker, uv, curl, sleep and
  `pandabase-tools` stubbed.
- **Quiet windows:** no Mac Mini updates Fri 17:30–19:00 or Sat 09:30–12:00 (`HOUSEHOLD_TZ` wall
  clock, so they follow DST), around the nudge and cart build. `UPDATE_QUIET_WINDOWS` overrides
  (`"<ISO weekday> HHMM-HHMM;…"`). The web deploy has no quiet window: it is atomic on Vercel and
  migrations are backward-compatible.
- Every deploy emits `deploy {component, sha, outcome}` telemetry; the weekly report has a *Deploys*
  section.

**Env vars** — web: `TURSO_DATABASE_URL`, `TURSO_AUTH_TOKEN`, `AUTH_SECRET`, `AUTH_GOOGLE_ID`,
`AUTH_GOOGLE_SECRET`, `ALLOWED_EMAILS`, `AGENT_API_TOKEN`, `WORKER_API_TOKEN`, `CRON_SECRET`,
`R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `R2_BUCKET`, `HOUSEHOLD_TZ`,
`DEV_AUTH_BYPASS`, `R2_ENDPOINT` (optional S3 origin override; only the system test's local R2 stub
sets it). Worker: `PANDABASE_API_URL`, `WORKER_API_TOKEN`, `OLLAMA_URL`
(`http://host.docker.internal:11434`), `OLLAMA_VLM_MODEL` (`qwen3.8:27b`), `OLLAMA_TEXT_MODEL`
(`qwen3.8:27b`), `POLL_INTERVAL_SECONDS` (10), `POLL_MAX_INTERVAL_SECONDS` (120, idle backoff ceiling), `HOUSEHOLD_TZ`, `PROMPTS_DIR` (set by the image).
Agent tools: `PANDABASE_API_URL`, `PANDABASE_AGENT_API_TOKEN` (`.env`'s `AGENT_API_TOKEN`),
`PANDABASE_CONFIG`, from `~/.config/pandabase/agent.env` (mode 600; `PANDABASE_AGENT_ENV` overrides
the path); the process env wins. Mac Mini updater (`.env`):
`PANDABASE_WORKER_TAG` (written by it), `DEPLOY_DISCORD_WEBHOOK_URL`; worker image:
`PANDABASE_BUILD_SHA` (from the `GIT_SHA` build arg). GitHub environment `production`: secrets
`TURSO_DATABASE_URL`, `TURSO_AUTH_TOKEN`, `VERCEL_TOKEN`, `VERCEL_ORG_ID`, `VERCEL_PROJECT_ID`,
`AGENT_API_TOKEN`, `ALLOWED_EMAILS` (bootstrap only), `WORKER_API_TOKEN` and
`DEPLOY_DISCORD_WEBHOOK_URL` (smoke, optional), variable `PANDABASE_API_URL`; environment
`preview`: the **preview** values of `TURSO_*`, `AGENT_API_TOKEN`, `WORKER_API_TOKEN`,
`CRON_SECRET`, `AUTH_SECRET`, `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`,
`R2_BUCKET` (+ `ALLOWED_EMAILS`, optional), and `VERCEL_AUTOMATION_BYPASS_SECRET` for
`preview-e2e.yml`. Vercel shares only `AUTH_GOOGLE_ID`, `AUTH_GOOGLE_SECRET`, `R2_ACCOUNT_ID` and
`HOUSEHOLD_TZ` between Production and Preview. Preview reset/seed:
`PANDABASE_ALLOW_REMOTE_SEED=preview`.

### Mac Mini operations (M8)

Setup is the README checklist; every step is a `make` target over an idempotent script in
`scripts/ops/` (shellcheck-clean, `DRY_RUN=1` prints instead of acting):

- **Secrets:** `make secrets` writes the repo-root `.env` (Mac Mini runtime, from
  `ops/mac.env.example`: the two machine tokens + worker/agent settings) and `.env.vercel`
  (`AUTH_SECRET`, `CRON_SECRET`), mode 600, filling only empty values and printing names only.
  `make vercel-env` adds them to the linked Vercel project. The Mac Mini holds no DB credentials.
- **Compose** (`docker-compose.yml`) runs only the worker: `env_file: .env` (optional, so
  `docker compose config` works on a fresh checkout), `host.docker.internal:host-gateway`,
  `stop_grace_period: 5m`, read-only root + `/tmp` tmpfs, no ports or volumes, all capabilities
  dropped. The image is `${PANDABASE_WORKER_IMAGE:-ghcr.io/willchan/pandabase-worker}:${PANDABASE_WORKER_TAG:-main}`
  (M9); `docker-compose.build.yml` builds `./worker` locally instead (`make up-local`, CI). OpenClaw stays native (it is the household's
  existing agent, drives host Chromium over CDP and reads `~/.openclaw`), so there is no
  `openclaw` compose service; `/diagnostics` is the repo's gitignored `diagnostics/`, written by
  the native agent (macOS has no writable `/diagnostics`), so the worker needs no volume.
- **Agent install:** `make install-agent-tools` (uv sync, `pandabase-tools` linked into
  `~/.local/bin`, configs from the examples with `diagnostics_dir` = `<repo>/diagnostics`);
  `make install-agent-skills` (backs up `openclaw.json`, appends `<repo>/agent/skills` to
  `skills.load.extraDirs` (applied live; the gateway keeps running), writes the tools' settings to
  `~/.config/pandabase/agent.env` and removes PandaBase's keys from `~/.openclaw/.env`);
  `make install-agent-cron` (list, then `edit` by name or `add`; receipt sweeps generated per
  member from `receipt_sweep`; the job-replies command payload runs `scripts/ops/agent-run.sh`,
  which reads the token from `.env` so it isn't stored in OpenClaw's automation DB). Gateway
  config (Discord channel policy, Ollama media model) is a reviewed `openclaw config patch` from
  `agent/openclaw.pandabase.example.json5`, which describes the **`pandabase` agent**; its
  `tools.deny` for web/browser and its `skills` allowlist (the five PandaBase skills) are set on
  that agent's own entry, `agents.entries.pandabase`, with `config set` (OpenClaw 2026.10.10; no
  patch touches the agents or `bindings`, an array other agents share). `#pandabase` is bound to
  it explicitly, ahead of the gateway's catch-all; its threads follow the channel. The gateway
  can host other agents on the same bot, routed by channel and DM sender; they may have the
  PandaBase skill and token, and keep their own tools. `OPENCLAW_AGENT` (env, else `.env`, else
  `main`) names the `pandabase` agent for `install-agent-cron` and `skills check`.
- **launchd:** one browser LaunchAgent per profile, today just `pandabase` (`ops/launchd/com.pandabase.chromium.plist.template`;
  Google Chrome by default via `CHROMIUM_BIN`, any Chromium build works; loopback-only DevTools
  port, `KeepAlive`, window named `PandaBase · <profile>`; headless through
  `scripts/ops/chromium-launch.sh` unless installed with `HEADED=1`, §10 #81), and `com.pandabase.ollama-env`
  re-applying `OLLAMA_NUM_PARALLEL=1` / `OLLAMA_MAX_LOADED_MODELS=1` / `OLLAMA_NO_CLOUD=1` at
  login (§10 #53). `install-chromium` warns about (but doesn't stop) a `com.pandabase.chromium.*`
  agent whose profile left `profiles.json`, e.g. after the `will` → `pandabase` rename.
- **Container network (Colima):** the VM's `provision:` adds an iptables `DOCKER-USER` rule so
  containers reach the host gateway only on tcp/11434 (Ollama); every other host port, including
  the browsers' CDP ports and the OpenClaw gateway, is rejected (docs/SETUP-MAC.md).
- **First run:** members are created on first sign-in (§3.1). `pnpm db:add-member` (or the
  Bootstrap workflow) still upserts a member by email, e.g. to set the browser profile, which
  Settings doesn't edit, keeping exactly one cart account.
- **`make backfill`** repeats `receipts sweep --backfill` per member until `complete` (waits on a
  busy profile lock; members with no profile are skipped), then calls `POST /api/catalog/merge-suggestions/run` once, like the skill. **`make update`** is the M9 updater
  (*Continuous deployment* above); M8's manual `scripts/ops/update.sh` is gone.
- **`make smoke`** (`scripts/smoke/run.sh`): env, agent-token round trip, worker running, models
  pulled, Ollama host settings, the worker image's VLM path on a synthetic receipt
  (`scripts/smoke/vlm_check.py`, < 60s), `jobs replies` → `NO_REPLY` (skipped while replies are
  pending), CDP attach per member + loopback-only listener, worker stop/start. Opt-in: tier-1
  cart for one Amazon + one Whole Foods ASIN with the real `inject`, then deleting them
  (`scripts/smoke/cart_check.py`; refuses ASINs already in the cart), and an end-to-end Trash Cam
  job on a blank synthetic photo (marks it notified; leaves one Trash Cam review).

## 9. Repository layout

```
/web            Next.js app (UI, API, domain logic)        pnpm workspace
                  app/(app)/** pages + actions.ts, app/(auth)/sign-in, components/ (shadcn/ui in
                  components/ui), proxy.ts (sign-in gate), e2e/ (Playwright)
/db             @pandabase/db: Drizzle schema, migrations, seed   pnpm workspace
/contracts      openapi.json (generated by scripts/gen-contracts.ts)
/scripts        repo-level scripts: contract generation; ops/ (Mac Mini make targets), smoke/,
                  deploy/ (Mac Mini updater, migration check, deploy telemetry; tests/ = bats)
/ops            Mac Mini templates: mac.env.example, launchd/ plists
/worker         Python worker (uv) + Dockerfile + prompts/
/agent/skills   OpenClaw SKILL.md folders
/agent/tools    Python tools (uv)
/diagnostics    gitignored; written by the agent on the Mac Mini
/docs           PRD, DESIGN, ROADMAP, PLAN
docker-compose.yml (+ docker-compose.build.yml), Makefile, CLAUDE.md, README.md,
.github/workflows/{ci,deploy,preview-migrate,preview-e2e,bootstrap,agent-eval}.yml
```

## 10. Key decisions & rationale

| # | Decision | Why |
|---|---|---|
| 1 | One household, `member` table, Google allowlist | Two users; no tenancy complexity; need Discord↔Google identity mapping for attribution |
| 2 | Ship a skill pack for the existing OpenClaw, not a new deployment | Family agent already runs on the Mac Mini; OpenClaw skills are `SKILL.md`, not YAML workflows |
| 3 | Cart tier 1 = add by known ASIN (was the add-to-cart URL; now the product page's own add form, #54); tier 2 = the agent picks an ASIN from guarded search results (was: agent's LLM browser; #52) | Minimizes DOM coupling; the model only judges which product matches |
| 4 | Tools attach via CDP to existing logged-in profiles | No credential/2FA handling in PandaBase; shares the agent's session |
| 5 | Cart only, never checkout | Safety; humans keep control of spend |
| 6 | Ingest only Delivered/Picked-up orders; dedupe by order id | Substitutions are reflected; acquisition date is real; retries safe |
| 7 | EMA of days-per-base-unit with outlier guard, away subtraction, seeds | Quantity-aware, robust to trips/stock-ups, useful from day one |
| 8 | API-only DB access; Turso-backed job queue with leases, worker polls | Vercel can't reach the Mac Mini; durable, observable, crash-safe |
| 9 | Ollama native, worker in Docker | Docker on macOS has no Metal GPU access |
| 10 | Local models only, no cloud escalation | Owner preference; privacy |
| 11 | Keyframes kept forever, raw video 90d | Labels need frames, not video; video of the home is sensitive |
| 12 | Improvement = HITL labels + diagnostics + periodic Claude review | Simple; no reference-image prompting or fine-tuning infra until data says so |
| 13 | Running-list cycle thread; Fri nudge; Sat build | Gives time to add one-offs and to check uncertain items |
| 14 | Nothing blocks on a human; three trust levels; ask once | Busy household; only confirmed data trains |
| 15 | Item (need) vs Product (SKU) with per-item `switch_threshold` | Brand switching on sale; learn per-item price sensitivity |
| 16 | Inventory = event log + anchored estimate | Consumption is rarely observed; observations should override |
| 17 | 12-month backfill | Cold start would otherwise take weeks |
| 18 | Two scoped machine tokens + actor attribution + idempotency | Blast-radius control; LLM agents retry |
| 19 | One Discord channel, threads per cycle/upload; channel IDs per purpose in config | Simple now, splittable later |
| 20 | Latest stable Next.js, Auth.js v5, Drizzle + libSQL | Next 14 is past support; Drizzle has first-class Turso support |
| 21 | Zod → OpenAPI → Pydantic codegen, drift checked in CI | One contract source across TS and Python |
| 22 | Chores, video audits deferred | Groceries first as MVP |
| 23 | Daily Vercel Cron for maintenance (a Vercel Schedule since #91) | App stays healthy even if the Mac Mini is off |
| 24 | Invariants as DB constraints (enum/bool/JSON CHECKs, partial uniques); drizzle-kit migrations, schema drift checked in CI | A backstop under domain code; one active cycle / one cart account can't be violated by a buggy caller |
| 25 | Domain functions return effects; repositories only read | Business rules testable without a DB; M4 commits each operation in one transaction |
| 26 | EMA learns from provisional acquisitions; product preference only from confirmed lines | Paper receipts are mostly provisional and EMA has an outlier guard; a wrong product match would teach the wrong brand |
| 27 | One route table (`web/lib/contracts/routes.ts`) drives handlers and the OpenAPI document; orchestration in `web/lib/services` | Scopes, idempotency and contracts can't drift between code and docs; server actions (M5) reuse the same services |
| 28 | Snake_case wire format; Pydantic models generated from OpenAPI 3.1 with nullable unions flattened | Python clients read naturally; generated models stay plain (`str \| None`, no wrapper root models) |
| 29 | Text purchases become manual receipts | One `applyReceipt` path, so velocity, overbuy and product stats learn from "bought milk" too |
| 30 | CD: one workflow (`workflow_run` after CI on `main`, environment `production`, one concurrency group) migrates Turso, then `vercel deploy --prod`, then publishes the worker image; migrations backward-compatible, enforced for new migrations by a CI check with an explicit `contract-migration` opt-out | Code never ships ahead of its schema; a half-failed deploy can't break production; the check is cheap and the opt-out keeps the later "contract" PR possible |
| 31 | Mac Mini updates are pulled by a `launchd` timer with health check, rollback and quiet windows | No inbound ports or self-hosted runner on a home machine; never disrupt the Friday nudge or Saturday build |
| 32 | Worker VLM `qwen3.5:9b` (Q4), text `qwen3.5:4b`, Ollama JSON-schema output + one repair turn (models superseded by #70) | Best OCR-capable vision model that fits ~8GB next to OpenClaw's model; one family keeps prompts portable; schema-constrained output makes repair rare and bounded |
| 33 | One `pandabase-tools` CLI for every skill; generic `api get/post` plus composite browser commands | One binary to allowlist in OpenClaw's exec policy; skills can't drift from the contracts (tests parse every command a skill names) |
| 34 | Photo classification is deterministic (caption → local VLM description → default receipt), correctable by one reply | Agent's cloud model never sees photos; a wrong guess costs a review item, not a blocked human |
| 35 | Photo-job replies via an OpenClaw command automation, not an agent poll | No model call every few minutes; `NO_REPLY` keeps it silent |
| 36 | Receipt sweeps re-walk a 14-day overlap and ingest oldest-first | Dedupe makes overlap free; in-flight orders aren't skipped by the cursor; EMA skips out-of-order receipts |
| 37 | Whole Foods tier 1 off until smoke-verified | A silent mis-add to the Amazon cart is worse than an agent fallback |
| 38 | Web UI: server components + server actions over the shared services, shadcn/ui on Tailwind 4, system light/dark, native selects, phone-first bottom tabs | One code path with the agent; a minute-at-a-time household tool should feel native on a phone and work without client state |
| 39 | Dev sign-in is an Auth.js credentials provider registered only under `NODE_ENV=development` + `DEV_AUTH_BYPASS=1` | The real session/proxy path is exercised in dev and e2e (the gate is testable), and the bypass can't exist in a production build |
| 40 | Suggested merges are queued by the State Engine (agent route at backfill end + weekly cron), with a typed `MergeSuggestInput` | The worker can't read the catalog; the app owns which items are asked about, dedupes answers and never blocks on them (30-day no-op default) |
| 41 | Compose runs only the worker; OpenClaw, Ollama and Chromium stay native | OpenClaw is the household's existing native agent (host Chromium over CDP, `~/.openclaw` state); Ollama needs Metal; a containerized OpenClaw would be a second agent to keep in sync |
| 42 | Members are created on their first sign-in, for emails in `ALLOWED_EMAILS` (was: bootstrapped with `pnpm db:add-member`) | The allowlist already decides who may sign in, so a separate creation step added a terminal/workflow chore without adding a check; the allowlist stays an env var (a redeploy to change), so a bug or stolen session can't add a person. `db:add-member` remains for fields Settings doesn't edit |
| 43 | Inbound photos: local `tools.media.models` description always; the native-delivery fallback is made safe by a local reply model (our choice) or, with a cloud reply model, a text-only PandaBase agent | Keeps §10 #10 without forcing a model change on the family agent; the fallback is OpenClaw behavior we can't turn off by config |
| 44 | The Mac Mini's "green" signal is the GHCR image `:<sha>` existing, not the GitHub checks API; the image is public | deploy.yml pushes it only after CI, the migration and the web deploy succeeded, so it also orders the Mac after the web app. Public like the repo it's built from (code only, no secrets), so the Mac needs no GitHub token at all |
| 45 | Deploy health = a heartbeat carrying the new image's build sha (`GET /api/health/worker`) + an agent-token round trip; a failed sha is remembered and never retried | Proves the *new* worker reached the API (not just that a container runs); remembering bad shas stops a rollback loop every 15 min and keeps the Discord alert to one post |
| 46 | PR previews keep Vercel's Git integration; a parallel GitHub job migrates the shared preview DB | Nothing reads the DB at build time, so no ordering is needed; reusing Vercel previews avoids a second deploy path |
| 47 | Cross-component behavior is tested by a deterministic system test (tier A) on every PR; the real OpenClaw agent is evaluated nightly on a local model (tier B) and reports a pass rate instead of gating | Each milestone tested against contracts in isolation, so the bugs were at the seams; an LLM in the loop is too slow and non-deterministic to gate merges ([TESTING.md](TESTING.md)) |
| 48 | Name resolution in the skills uses the lookup's `match` (name score + lead), not `confidence` | `confidence` describes the stock estimate; acting only on "high" made almost every list edit and text purchase fall back to free text |
| 49 | Vercel Preview has its own API tokens, cron secret, `AUTH_SECRET`, allowlist and R2 bucket (scoped token); only the Google client, R2 account id and time zone are shared | Previews run unreviewed PR code, so a preview secret must be worthless on production and previews must not reach the household's photos; the Google secret alone can't sign anyone in (redirect URIs + `AUTH_SECRET`) |
| 50 | PR previews are tested end to end (tier A′) by re-running tier A's steps in a remote mode against the real deployment, triggered by Vercel's `repository_dispatch` (reported as a commit status), on a preview DB that each run resets — guarded by two independent "preview" signals; reported, not required yet | Tier A can't see Vercel, Turso or R2; reusing its steps keeps one test of the week; the dispatch waits for the real build without polling, and runs `main`'s workflow definition; requiring it waits until it has proven stable |
| 51 | Production gets a read-only smoke after every web deploy that reports (job, Discord, telemetry) but never rolls back | A smoke that can write could damage the household's data; rollback has side effects (Vercel stops auto-promoting, old env vars) that a human should choose; the Mac Mini already rolls back its own worker |
| 52 | Tier 2 runs only through `pandabase-tools cart search` / `cart add` on the guarded CDP driver; the `pandabase` agent's `agents.list` entry denies `group:web` and `browser` (per agent since 2026-11: other agents on the gateway keep theirs, with their own Chrome profiles, never PandaBase's CDP port) | A local model with a raw browser on the signed-in Amazon profile could be steered by product-page text to Buy Now / checkout (OpenClaw's browser has no URL denylist; audit `models.small_params`). Search returns size-limited, labelled-untrusted JSON; add is by ASIN through tier 1's guarded path with Buy Now controls deny-listed and the ASIN verified in the cart's active rows |
| 53 | Mac mini defaults: Google Chrome for PandaBase's browser, Colima allowed for Docker, the containers may reach the host only on Ollama's port, and Ollama runs with `OLLAMA_NO_CLOUD=1` | Homebrew disabled its `chromium` cask (2026-09-01) and any Chromium build speaks CDP; the worker needs only Ollama, while CDP on the host is full control of signed-in Amazon sessions; with a local reply model (photo privacy option C) no PandaBase or agent request should be able to reach a cloud model |
| 54 | Tier 1 adds each line from its product page (`/dp/{ASIN}`, that ASIN's own add control: the buy box's `submit.add-to-cart` button, else its own single-ASIN `/cart/add-to-cart` form, or for Whole Foods its buy-box widget — never Buy Now, a subscription, a bundle or a sponsored ad), verified by the ASIN appearing in that vendor's cart's active rows (not the cart count); the batch add URL stays as `cart.tier1_method: add_url` | `/gp/aws/cart/add.html` began redirecting to the cart without adding (live smoke, 2026-11-04). One shared, verified path for tiers 1 and 2; the cart check makes re-runs idempotent per ASIN. Live (2026-11-04) `nav-cart-count` jumped 1 → 4 for one item, and Whole Foods pages have no add form of their own. The buy-box form posts to `handle-buy-box` (Buy Now's endpoint, still refused), but its "Add to cart" button posts to `/cart/add-to-cart` through `formaction`, so that one button is used (owner decision, 2026-11-05): refusing the whole buy box left only sponsored forms, and one added a 3-item bundle |
| 55 | Interactive services do a constant number of database round trips: read in one batch, decide in memory, write in one batch inside `batchTransaction` (§8 *Database round trips*) | Each statement against remote Turso is a network request made while holding the write lock; a sequential statement per receipt line made "Confirm receipt" take seconds on long receipts (Preview E2E step 07b timed out) |
| 56 | Amazon layout breakage is watched two ways: a build alert (≥ 2 tier-1 lines and ≥ half of them failed for a page reason, once per cycle, to the ops channel) and a Friday 15:00 add-button check on one Amazon and one Whole Foods page that clicks nothing | Amazon changes pages without notice (the add URL died 2026-11-04); one odd line is noise, most of a build is a layout. The check reuses tier 1's own `add_control` rule, so it tests what Saturday will do, and runs a day early with two page loads (live runs had already drawn a `/checkpoint`) |
| 57 | On the Mac, PandaBase's agent token is `PANDABASE_AGENT_API_TOKEN` (the engine, `.env`, Vercel and GitHub keep `AGENT_API_TOKEN`) | `~/.openclaw/.env` is loaded into every tool OpenClaw runs, for every app. An unprefixed name there leaks one app's token into another's tools, and an app that lets the environment override its own file (Bamboo did) then sends the wrong token to the wrong server. App-specific keys on the Mac carry the app's prefix; shared ones (Discord bot, Ollama) don't |
| 58 | PandaBase's Mac-side settings live in its own `~/.config/pandabase/agent.env`, read by `pandabase-tools`; the skills gate on the binary only (no `requires.env`); `~/.openclaw/.env` keeps only shared keys | The same pattern as Bamboo, so every app on the Mac works one way: no app's secrets are handed to every other app's tools, a token change needs no gateway restart, and adding or removing an app doesn't touch OpenClaw's env. Not a security boundary: every app runs as `openclaw-agent`. The installer no longer adds a placeholder `OLLAMA_API_KEY` there (2026-11-19): in OpenClaw 2026.10.10 any value switches on the hosted `ollama-cloud` provider, which 401s on it, and local Ollama, vision included, already authenticates through `models.providers.ollama.apiKey` (PLAN M8 Notes) |
| 59 | On a host whose Ollama other apps share, the host owns Ollama's settings (`OLLAMA_NUM_PARALLEL`, `OLLAMA_MAX_LOADED_MODELS`, `OLLAMA_NO_CLOUD`), which models are pulled and the memory budget; PandaBase states its model needs and `make install-ollama-env` is for a PandaBase-only Mac. The Ollama app overrides `OLLAMA_NO_CLOUD` from its Airplane mode setting, so no-cloud needs Airplane mode on too. | The settings and the RAM are shared: two apps each installing their own would fight over them, and a model choice is really a memory decision for the whole Mac (found when Bamboo joined PandaBase on one Ollama, 2026-11-07). Airplane mode: the server ran with `OLLAMA_NO_CLOUD=0` despite launchd's 1 |
| 60 | Scheduled steps that need no judgment (Friday nudge, Saturday tier 1 + summary) run as OpenClaw command payloads; the model gets only tier 2, the Monday thread and the receipt/diagnostics skills, each told its skill file's path. A tier-1 add that isn't in the tagged store's cart is looked for in the other store's cart | Live 2026-11-06/07: told "Use $grocery-cycle: …", the local model never opened the skill, posted a cart made up from old memory notes, and both automations reported "ok". The same build showed five Amazon items tagged Whole Foods landing in the Amazon cart and counted as failures (a false layout alert; a re-run would have added them twice) |
| 61 | A velocity item that ran out more than 60 days ago and wasn't bought again is *lapsed*: left out of the cart plan and the Friday check-in until it's bought or added again | The 12-month receipt import (live, Nov 2026) filled the first real cart with items last bought 5–11 months earlier ("runs out 315 days ago"): an EMA learned from two purchases a year ago never expires. 60 days is past any weekly item's cycle and still keeps slow consumables (air filters, brush heads) whose runout is recent |
| 62 | A buggy digital import is undone by a one-off reset (delete the import's footprint, then re-run the backfill), not by re-ingesting or patching rows | Ingest dedupes on the order id, so a re-import can't correct rows; patching by hand would have to redo matching, EMA learning and reviews. The reset refuses when it finds human-entered data, so nothing a person did is lost silently |
| 63 | Auto-created item names drop a configured list of store brands, not any first segment that looks like a brand | Whole Foods house-brand titles lead with the brand ("365 By Whole Foods Market, Organic Peeled Garlic"), which named items after the brand; a generic "brand, product" rule misreads titles like "Annie's Bunny Grahams, Chocolate Chip". Other brands' names are left to merge suggestions and people |
| 64 | A merge suggestion needs a meaningful word shared by the two names (brand prefix and generic words aside) unless the model is ≥ 0.95 sure; batches are 40 items | The 4B text model's confidence isn't calibrated: it paired floss with cutting-board oil, a jar opener with a dish brush (both "OXO Good Grips") and pant liners with dish soap at 0.7–0.9, and a stricter prompt traded those for new wrong pairs (bananas with apples, and a pair primed by its own example). A deterministic check drops all of those while keeping the right pairs it found; true synonyms with no word in common ("kleenex" / "facial tissues") need ≥ 0.95. 150-item batches overflowed the 8k context and timed out |
| 65 | `merge_suggest` answers are capped at 2048 tokens; an answer cut off at the cap fails the attempt with no repair turn | With no cap, a 40-item batch that looped (temperature 0, 4B model) ran until the 8K context filled — the full 240 s timeout, three times over (2026-11-09). The cap makes a loop fail in about a minute so the retry gets a fresh chance; repairing a looped answer would feed the loop back in. Failed jobs' output now reaches the weekly `vlm` extract so the loop can be read before choosing a fix (`maxItems` in the schema, or Ollama's repeat penalty) |
| 66 | Cleanup renders a page of cards per tab (`cleanup.pageSize`, 20) with "Show more", and `pendingReviews` reads in a constant number of queries | Live data after the receipt import had ~490 pending reviews: a query per receipt/job review and a whole-catalog picker on every new-product card made Cleanup take ~35s. Highest impact sorts first, so the first page is what matters; the rest expire to their default anyway |
| 67 | Item reviews are re-scored against the current plan (daily and on cart result), and Cleanup leaves out new products bought once | After the 12-month re-import (2026-11-09) Cleanup held 462 new-product reviews, all scored 1: the 44 in that week's cart never reached This Week, and 276 were one-off buys whose answer changes nothing (their default, keep, applies on expiry). Re-scoring beats scoring at ingest, which can't know next Saturday's plan; hiding beats not creating, because a later purchase or plan brings the review back without a new code path in receipt ingest |
| 68 | A polling command automation stays silent through an API outage (`NO_REPLY`, state-dir marker) and posts one readable ⚠️ only after `jobs.outage_alert_minutes` (60), then ✅ on recovery; a failed `notified` ack posts only the replies already acked | Its stdout goes straight to Discord: a 2:36 AM network timeout was posted to `#pandabase` as raw error JSON (2026-11-10). Unacked jobs stay queued, so the next run loses nothing; `api_outage` telemetry records each outage. `pandabase-tools` diagnostics (API and telemetry failures) go to `<state_dir>/pandabase-tools.log`, never stderr: OpenClaw's announce posts stderr beside stdout even when stdout is `NO_REPLY` (a 0-minute blip reached `#pandabase` that way, 2026-12-05) |
| 69 | PandaBase drives one browser profile, `pandabase` (the cart member's Amazon session; was `will`), and describes only the **`pandabase` agent** on a gateway that may host others (routed by channel and DM sender). `profile` is optional per member, two members can't share one, and `OPENCLAW_AGENT` names the `pandabase` agent | The gateway gained a member's personal agent with web tools, the browser and its own Chrome profile (2026-11). A profile named after a member was easy to confuse with that one, and members' own profiles now belong to their agents, not PandaBase. A shared profile would sweep one Amazon account's orders as two members'. The web/browser deny moved from gateway-wide `tools` to the `pandabase` agent's entry, so other agents keep their tools |
| 70 | Every worker job runs on the reply agents' model, `qwen3.8:27b`, at their `num_ctx` (32768) and `keep_alive` (30m), with `think: false` | With `OLLAMA_MAX_LOADED_MODELS=1` each 9B/4B job evicted the 27B reply model, so the next Discord reply cold-loaded. Synthetic checks on the Mac (2026-11-14): the 27B matched the 9B on receipts and Trash Cam, found 8/8 planted duplicates in a 40-item merge batch against the 4B's 1/8, and took 5–20 s warm (the 9B 4–12 s); at `think: "low"` the merge batch hit the 2048-token cap. The last request's `keep_alive` wins, so the worker sends OpenClaw's: a host `OLLAMA_KEEP_ALIVE` would be cleaner, but the Ollama app (0.40.14) doesn't pass it to its server (tried 2026-11-14) |
| 71 | PandaBase works only in `#pandabase` and its threads: only the `pandabase` agent has PandaBase's skills, and the gateway's default (`main`) and members' personal agents don't (item lookups included) | One agent with PandaBase's token, local-only model and no web or browser tools keeps the household's data and automations in one place; a lookup from the store aisle goes to `#pandabase` instead of any channel |
| 72 | The `pandabase` agent's `AGENTS.md` and `IDENTITY.md` are owned by this repo (`agent/workspace/`) and replaced on install; `USER.md` is only seeded | `openclaw agents add` writes a personal assistant's generic files: check email and calendar, reach out after 8 quiet hours, send messages freely, and ~10k characters in every turn's prompt (2026-11-14). A household channel needs its own rules, and repo ownership keeps them reviewed and the same after a rebuild. `USER.md` is where the agent records preferences it learns, so the installer never overwrites real directives |
| 73 | The State Engine opens the next cycle itself when a cycle ends and the next build is within 7 days; the agent only gives it a Discord thread, and the Monday 9am cron stays the fallback | Live 2026-11-11: W45's order was ingested on a Wednesday by the 9pm receipt sweep, whose local model never ran "open the next cycle"; the cron waits for the Monday after a close, so W46 got no Friday check-in and no Saturday cart. Same lesson as #60: steps that need no judgment don't belong to the model. The 7-day limit keeps a mid-week skip from opening next week's cycle, which the Friday/Saturday automations would act on a week early |
| 74 | Costco is a second store chosen per item by unit price, spoilage and trip timing, with a list instead of a cart, prices only from receipts, and overrides that pin the item | The household shops Costco in store about monthly: a cart would be automation against Costco's bot checks for a store we mostly walk. Bulk is only cheaper if it's used up, so the shelf-life check decides, and trip timing decides whether the weekly cart bridges. Prices from receipts cost no page loads; an item is a candidate once bought there. A pin is the predictable reading of "get X at Whole Foods"; the household threshold still learns from overrides that go against price |
| 75 | A Costco trip nobody closes is cancelled (`expired`) by the daily cron a week after its date; "back from Costco" closes it `done` even before receipts are read; store pins have no CHECK constraint | CLAUDE.md: nothing blocks on a human. An open trip in the past would keep Costco items out of the weekly cart forever, and without a receipt nothing says the trip happened, so the safe default is to stop waiting (the cart then bridges). A week leaves room for the receipt sweep's weekly fallback. A CHECK on the new `item` column would make drizzle-kit rebuild the table, which the expand-only rule refuses; the API's enum is its only writer |
| 76 | Costco item numbers get their own `vendor_alias.kind` (`item_number`), which rebuilt `vendor_alias` in a marked contract migration; products carry `vendor_sku`; `receipt_line.match_method` stays `asin` for item-number matches | Reusing kind `asin` or keeping item numbers only on products would have avoided the rebuild, but an alias is where a human's answer ("this number is bananas", "ignore this number") lives, as for ASINs. The rebuild is safe here: every column is copied, no table references `vendor_alias`, and the previous release reads the same columns (owner agreed, 2026-11-15). `match_method` would need a `receipt_line` rebuild for a word |
| 77 | Costco lines resolve by item number, then (warehouse abbreviations only) the paper-receipt text match, else a new item; a fuzzy match gets no Costco product until a person answers the receipt review | Item numbers are stable across both channels. Warehouse text is paper-receipt-like, but an online title fuzzy-matched by token set lands on any one-word item it contains ("Peanut Butter" → "Butter"), so online lines behave like unknown ASINs. A product created from a guess would make store choice trust a price for the wrong item |
| 78 | A Costco product's price for store choice is its latest warehouse price (`last_price_fulfillment`); a delivered price is used only while there is no warehouse one | The owner buys in store; delivered prices run higher (live $34.99 vs $29.99), so comparing them with Whole Foods would understate Costco. Keeping one `last_price_cents` means `chooseStore` is unchanged; the delivery premium is reported instead |
| 79 | "Back from Costco" schedules the receipt sweep locally (next morning + one retry, `receipts-costco.json`), run by a daily command automation that loads nothing unless due, plus a weekly fallback; a warehouse receipt within 3 days after a trip links (and closes) it | Receipts "appear within 24 hours" and Costco has bot checks, so a sweep right away would find nothing and a daily sweep would load pages for nothing. A local schedule needs no new API or model reasoning (§10 #60). Linking by date covers going a day or two late and an unplanned run's receipt closing nothing |
| 80 | The Costco sweep never reads `data-private` content except receipt rows, and an unreadable receipt line is reported (sweep reply, telemetry, failed totals check), never mapped to an item | Member and card numbers, address and contact details are on the same pages; the State Engine needs none of them. No discount line has been seen yet: guessing its format could subtract a saving from the wrong item or drop a purchase silently |
| 81 | PandaBase's Chrome runs headless (`--headless`, headed Chrome's user agent for the installed major version, a 1920×1080 screen); `HEADED=1 make install-chromium` gives a window for signing in by hand | A headed window in the agent account's background login session stops painting once the display sleeps, so Playwright clicks wait forever for a "stable" element (first Costco sweep, 2026-11-16); pandaden's OpenClaw profile hit the same thing. Chrome 157 headless still says `HeadlessChrome` in its user agent and reports an 800×600 screen, both easy bot-check tells, while its client hints are the normal brands; the launcher reads the version at each start so the user agent keeps matching them after Chrome updates. Anti-backgrounding flags alone were the alternative, but a sleeping display stops frames regardless |
| 82 | A Costco instant saving comes off the line of the item it names (line total and unit price); an online item's fee is added to its item's line total; an online "Discount on Order" isn't spread over the lines | The coupon row names its item number, so the paid price is known exactly: store choice then compares what the household paid, and the lines add up to SUBTOTAL. A receipt-level `discount_cents` (Amazon's way) would leave every Costco price high. A fee belongs to buying that item, but isn't its price per unit. An order discount names no item; with several items any split would be a guess, so it only switches off the subtotal + tax = total check |
| 83 | *Superseded by #90.* A Costco (`receipts.holdVendors`) digital receipt whose totals check fails is held — stored, not applied — until a re-read of the order adds up, or for 14 days, then applied as read (§4.5 *Held receipts*) | In the first Costco sweep (2026-11-16) the two receipts with wrong lines were exactly the two whose totals failed, and applying them changed shared items (buy streaks, stances, usage rates) that an order-id-deduped re-ingest can't correct; `db:reset-imports --vendor` then refused because those items were shared with Amazon's import. Holding costs nothing when the parser is fixed in time. Never applying would lose the purchase for good (the item looks unbought and is ordered again), and both live failures had their items right, so the default after two weeks is to apply as read. Costco only for now: 33 of 35 checked Whole Foods orders failed the check because the parser misread the item grid (§6), so holding them would have held nearly every order, the weekly cart's included. A separate `receipt_hold` table, not a `held` receipt status: widening `receipt.status`'s CHECK would rebuild `receipt` |
| 84 | Server functions leave out sharp (§8 *Function size*) | Function Storage on the free Vercel team (shared with Bamboo) reached 75% of 10 GB in 2026-11; every kept deployment holds its functions, and sharp was over half of each one while nothing here uses it. Previews stay on (tier A′ needs them); the team's retention policy deletes old deployments |
| 85 | A cart pause is its own period, not an away period: no cart, no Friday check-in, no EMA learning across it, days still count as eating | Parental leave (2026-11): home all day and shopping at 99 Ranch without receipts. An away period would subtract those days and make rates look faster afterwards; letting the EMA run would accept three "slow" gaps in a row as a habit change. Freezing keeps the pre-leave rates, which are the best guess for when life is back to normal |
| 86 | Learning from receipts is derived, not accumulated: product stats, auto-promoted stances, usage rates, tracking promotion and switch thresholds are recomputed from receipts and recorded human decisions (`db:rebuild-learning`, §4.10), with the columns kept as a cache (PLAN M11: the rebuild in M11.1, ingest and reset use it from M11.2) | Receipts are applied once as in-place edits and ingest dedupes on the order id, so a misread receipt can't be corrected and one store's import can't be removed once it touched a shared item: Amazon needed a full reset (#62), and Costco's reset refuses on production because two misread receipts moved Amazon products' buy streaks and stances (2026-11-16). Every new store's parser is wrong at first on live pages, so this recurs per store. Inventory already works this way (`db:rebuild-state`); the learning functions are pure, so replaying them is mostly bookkeeping. Kept the columns (expand-only) so nothing that reads them changes |
| 87 | Subscribe & Save items are read from the member's `/auto-deliveries` page each sweep and left out of the cart; only a list whose tiles match the page's category counts is synced, and a subscription not confirmed for 21 days stops counting (§4.9) | The household's carts filled with one-time buys of items already delivered by subscription (2026-11). Flagging S&S lines on order pages would miss subscriptions until they deliver and never notice a cancellation; a manual per-item switch would need the household to keep it in step with Amazon. The page is the source of truth and costs one read-only load per sweep. Replacing the list makes cancellations visible, so a short read would wrongly end live subscriptions: hence the count check. The stale window bounds the opposite failure (a broken sync hiding items for good) |
| 88 | The learning rebuild folds merged items as one item, replays a human override in its recorded direction, compares an implicit swap with the cart built before the receipt was ingested, treats every receipt-created item as born `static`, and keeps `switch` events (§4.10) | Each choice reproduces what ingest did for a history that arrived in order — on the production copy (2026-11-23) 493 of 494 items rebuilt to exactly their stored values, the one difference a late receipt — while letting a late or corrected receipt take its place. A merge's stance reset was a side effect of moving products, not a preference; replaying "the item as it is now" is what a rebuild after any merge needs anyway. The override kind is the human's choice; recomputing "toward preferred" from rebuilt stances could flip its sign. No input records an item's original tracking type, and ingest only ever creates `static` items. `switch` events change no derived value and need the build's quotes to regenerate |
| 89 | Ingest, a re-read order and the import reset rebuild the touched items' learning from their receipts instead of patching it; a digital order read again with different content replaces the stored receipt (unchanged lines and their answers kept), and `db:reset-imports` keeps shared items and rebuilds them instead of refusing | A parser fix can now correct a receipt already written and one store's import can be removed alone; a late receipt learns as if it had arrived in order. Rebuilding in the ingest transaction costs one read and one write batch whatever the receipt's size (§8) |
| 90 | Held receipts (#83) are retired: a failing digital receipt is applied as read, the sweeps re-read a `totals_check: fail` order for 14 days, and a differing read replaces it; holds left on production are released (applied as read) by the next daily cron, then `receipt_hold` is dropped in a contract PR (§4.5 *Failing totals*, *Held receipts*) | They existed because an applied misread couldn't be corrected (§10 #83); since M11.2 a re-read replaces it. Holding costs a lost purchase for up to 14 days (the cart re-buys the item, no cycle closure). Expand → contract: stop holding and move the agent's re-read from `held` to `totals_check: fail` first, keep reading the table, then drop it. Releasing the last holds at once rather than waiting for their expiry: applying as read is what this decision does for every new failing receipt, and it records the purchases ~10 days sooner. The re-read is bounded (14 days, then `done`) because a re-read costs a page load per sweep, and only a deployed parser fix changes the read |
| 91 | Daily maintenance runs from a Vercel Schedule (`schedules` in `web/vercel.json`, a `GET` path target, same time and `CRON_SECRET` bearer check), not a legacy Cron Job; production only; run on demand by the *Run maintenance* workflow (§8 *Daily maintenance*) | Vercel marks Cron Jobs legacy (Schedules public beta, 2026-11-05; no removal date yet). Schedules ship with the `vercel deploy --prod` that `deploy.yml` already runs, so they stay in code. Same path and auth means no route change and no new secret. The schedule and the cron are swapped in one deploy, because keeping both runs the job twice. Preview schedules start inactive, which keeps the shared preview DB to tier A′'s own calls. UTC rather than `America/Los_Angeles`, to keep today's time exactly (03:17 PST / 04:17 PDT) |
| 92 | An hourly command job checks the browser's sign-ins from cookie names over CDP (no page load) and posts a sign-out at once, then daily, and ✅ on recovery; a Chrome restart that wipes the jar is posted once; the sweep skill no longer posts sign-outs | After the 2026-11-21 reboot (also Chrome's first launch on 158) the profile came back with no cookies at all; the daily Amazon sweep failed `not_signed_in` for days with one post (the skill's weekly limit) and two held Whole Foods orders went unread. A sweep only learns of a sign-out when it runs, and loading a page to check costs bot-check risk; cookie names cost nothing |
| 93 | An idle worker backs off (10 s doubling to 120 s), an empty `jobs/claim` is one indexed read with no transaction and no `api_request` row, and expired leases are still swept whenever the read finds one | Vercel's free tier gives 4 h/month of Fluid Active CPU and had used 3h41m (2026-11-24); `/api/jobs/claim` dominated the project: ~8,640 calls/day, almost all empty, each opening a transaction, sweeping leases, reading every queued job and writing a telemetry row. Now ≤ 720 calls/day idle (−92%), each a single read. A lease that expires with nothing queued is found by the same read, so re-queueing is no slower than a poll; the worst-case wait to pick up a new job is 2 min. Idle polls are no longer in the weekly report's route counts (the `worker_heartbeat` is the liveness signal) |
| 94 | Amazon lines are read from each item's `purchasedItems` component; an in-store order with no subtotal is read from its printable invoice (§6 *Amazon item components*) | The old rule took the widest ancestor holding only this ASIN: on a single-item page that is the whole page (its price was the order summary's first amount, the quantity badge on the image missed, the totals check passing by accident), on a multi-item page the badge was missed. 11 Amazon orders failed the totals check (prod copy, 2026-11-23). In-store details pages have no subtotal, so 33 receipts were never checked; the printable invoice has one. Cost: one extra page load per in-store order, only when the details page lacks a subtotal. A re-read with a subtotal replaces the stored receipt (§4.5), so no State Engine change |
| 95 | A refunded item counts as not bought: an order is re-read once ~10 days after it's done, and one refunded in full since is sent with no lines (replacing the receipt); "refunded in full" adds the gift card amount to the Grand Total; a Whole Foods grid's deals come off the subtotal sent (§6 *Refunds and gift cards*, *Refunds after the read*) | Live pages (2026-11-24): the 11 failing Amazon orders all add up under #94's rule (old reads, fixed by a re-read); one of them was refunded in full but paid by gift card (Grand Total $0.00), which the old rule couldn't see; the failing Whole Foods pickup's gap was exactly its "Deals & Discounts". A passing order was never read again, so a refund for a wrong item issued days after pickup was lost. Will (2026-11-24): refunded items are generally unusable, so they don't go in the pantry. Cost: one page load per order ~10 days later, capped per sweep. A partial refund on a multi-item Amazon order isn't attributable to an item from the page and stays as read |
