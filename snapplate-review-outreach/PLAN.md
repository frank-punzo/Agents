# SnapPlate In-App Review Nudge Agent — Implementation Plan

**Status:** Draft (v2 — pivoted from email to in-app nudge) — Awaiting approval before writing code  
**Agent Directory:** `C:\HomeStuff\code\Agents\snapplate-review-outreach\` *(can rename to `snapplate-review-nudge` before Phase 1 if preferred)*  
**Runtime Target:** AWS Linux bastion host (VPC access to `snapplate-prod-postgres` RDS + IAM access to Secrets Manager)  
**Schedule:** Every 24 hours via `systemd` timer (with `cron` fallback)

---

## 1. Goal & Why In-App Nudge Beats Email

Instead of emailing users externally, a deterministic 24-hour Python agent running on the Linux bastion host scans the production PostgreSQL database for active food loggers and sets an eligibility flag in PostgreSQL. When an eligible user next lands on SnapPlate's main screen, the mobile app displays a non-blocking, 1-tap-dismissible fly-over banner (matching the existing `CoachCheckInOverlay` pattern) that invokes the native iOS/Android in-app review sheet (`expo-store-review`).

### Key Advantages Over Email
- **Zero PII / email handling:** Operates strictly on internal integer `customer_id`. No Cognito email lookups, no Apple Private Relay rejections, no Amazon SES setup/DKIM/bounce management, and no CAN-SPAM unsubscribe infrastructure.
- **Privacy-aligned:** No user data leaves SnapPlate's existing AWS database/API boundary, no new third-party vendors are added, and the UI nudge never references specific foods or health metrics.
- **Higher conversion, lower friction:** Native OS review sheets let users submit a star rating in seconds without leaving SnapPlate, while a prominent `✕` button lets uninterested users dismiss it immediately.
- **Centralized server control:** Because the 24-hour bastion agent drives eligibility in PostgreSQL, you can pause outreach, adjust lookback/minimum-entry rules, or inspect metrics centrally without shipping a mobile app update, and state persists across reinstalls and multiple devices.

### Eligibility Rules (all must hold)
1. **Active food logger (last 24 hours):** At least one row in `food_entries` created in the last `LOOKBACK_HOURS` (default `24`; configurable to `25` to protect against timer jitter without duplicate risk).
2. **Not already reviewed:** `state != 'reviewed'` (permanently suppressed once the user taps **Leave a Review**, taps **Already reviewed**, or is marked reviewed via CLI).
3. **Not opted out:** `state != 'opted_out'` (e.g., manual opt-out or hitting the optional auto-opt-out dismissal cap, default 3 dismissals).
4. **30-day cooldown:** Neither prompted nor dismissed within the last 30 days (`cooldown_until IS NULL OR cooldown_until <= NOW()`, and `last_prompted_at IS NULL OR last_prompted_at <= NOW() - INTERVAL '30 days'`).
5. **Not already queued:** Not already in `state = 'pending'` with an unexpired window.

---

## 2. Architecture Overview

```text
                (Every 24h via systemd timer)
              ┌───────────────────────────────┐
              │   AWS Linux Bastion Host      │
              │   snapplate-review-nudge      │
              │   (Python 3.11+, flock lock)  │
              └───────────────┬───────────────┘
                              │ 1. Expire stale pending nudges
                              │ 2. Scan food_entries (last 24h)
                              │ 3. Mark eligible users 'pending'
                              ▼
                ┌───────────────────────────┐
                │ RDS PostgreSQL (snapplate)│
                │ - food_entries (SELECT)   │
                │ - review_nudge_status     │
                │ - review_nudge_events     │
                └─────────────▲─────────────┘
                              │
                2. Authenticated API (existing JWT auth)
                   GET  /my/review-nudge
                   POST /my/review-nudge/action
                              │
              ┌───────────────┴───────────────┐
              │ SnapPlate API Lambda          │
              │ (api.visioncompllc.com)       │
              │ [foodfinderinfra repo]        │
              └───────────────▲───────────────┘
                              │
              ┌───────────────┴───────────────┐
              │ SnapPlate Mobile App          │
              │ [foodfinder repo]             │
              │ - ReviewNudgeOverlay (1-tap ✕)│
              │ - expo-store-review + fallback│
              └───────────────────────────────┘
```

### Work Across Repositories
1. **`C:\HomeStuff\code\Agents\snapplate-review-outreach\`** — 24h Linux bastion agent, SQL migrations, CLI admin tools, `systemd` units, unit tests, and backend API spec.
2. **`foodfinderinfra`** — Two lightweight authenticated routes (`GET /my/review-nudge`, `POST /my/review-nudge/action`) in the existing VPC Lambda (specified cleanly in `infra-spec/review-nudge-api-spec.md`).
3. **`c:\HomeStuff\code\foodfinder`** — `expo-store-review`, `services/reviewNudgeService.js`, `src/components/ReviewNudgeOverlay.js`, main-screen integration with collision guards, Jest tests, and `vendor-manifest.json` update (on a new git branch + PR per `AGENTS.md`).

---

## 3. Store Policy & UX Guardrails

### Apple App Store & Google Play Compliance
- **No review gating:** Both Apple HIG and Google Play In-App Review guidelines prohibit asking an opinion-filtering question (*"Do you love SnapPlate? Yes → Store / No → Private feedback"*) to filter out unhappy users before showing the review prompt.
- **Compliant copy:** Keep the fly-over banner warm and neutral:
  - **Title:** `Enjoying SnapPlate?`
  - **Body:** `A quick review helps others discover SnapPlate.`
  - **Primary button:** `Leave a Review`
  - **Secondary subtle action:** `Already reviewed`
  - **Close button:** Large `✕` (top-right, generous `hitSlop`, 1-tap dismiss → 30-day cooldown)
- **Native review sheet behavior & fallback:**
  - When the user taps **Leave a Review**, the app checks `StoreReview.isAvailableAsync()`.
  - If available, it calls `StoreReview.requestReview()` (iOS `SKStoreReviewController` / Android Play In-App Review).
  - *Important platform note:* Both iOS (max 3 prompts per 365 days) and Android enforce OS-level quotas and resolve `requestReview()` silently if suppressed, without telling the app whether the sheet appeared or if a rating was submitted.
  - If `StoreReview.isAvailableAsync()` is false or throws, the app falls back to `Linking.openURL(...)` (`https://apps.apple.com/app/id<APP_ID>?action=write-review` on iOS; `https://play.google.com/store/apps/details?id=com.snapplate.app` on Android).
  - *(Optional nice-to-have)* Add a manual **"Rate SnapPlate"** link in Profile/Settings that always opens the direct Store URL (Apple HIG explicitly recommends direct URLs for user-initiated settings buttons).

### Non-Intrusive UX Rules
- Modeled directly on [CoachCheckInOverlay.js](file:///c:/HomeStuff/code/foodfinder/src/components/CoachCheckInOverlay.js): floats at the top of the main screen (`position: 'absolute'`, dark `#252545` surface, `#FFD700` accent), never shifts layout, never blocks food logging.
- **Collision guard:** Never renders simultaneously with `CoachCheckInOverlay`, `WhatsNewModal`, `ConsentScreen`, `PaywallModal`, or while camera/entry modals are open. If a Coach Check-in is active, the review nudge waits until the next main-screen render after the check-in is closed.
- **At most once per app session:** Local in-memory guard ensures it never re-appears during the same session after dismissal.
- **Fail-silent:** If `GET /my/review-nudge` times out, errors, or returns 404 (e.g., before backend deployment), the app silently skips the banner with zero impact on food logging.

---

## 4. Database Schema Design (Prod PostgreSQL `snapplate`)

### Phase 0: Pre-Implementation Schema Verification (Read-Only)
Before finalizing the SQL queries, verify exact column names on the bastion:
```sql
\d customers
\d food_entries
```
Specifically confirming the UTC server insertion timestamp column on `food_entries` (e.g., `created_at` rather than user-editable `entry_date`, so backdated logs aren't treated as recent activity).

### Table 1: `review_nudge_status` (`sql/001_add_review_nudge_tables.sql`)
```sql
CREATE TABLE IF NOT EXISTS review_nudge_status (
    customer_id        INTEGER PRIMARY KEY REFERENCES customers(customer_id) ON DELETE CASCADE,
    state              TEXT NOT NULL DEFAULT 'idle'
                           CHECK (state IN ('idle', 'pending', 'reviewed', 'opted_out')),
    eligible_since     TIMESTAMPTZ NULL,
    eligible_until     TIMESTAMPTZ NULL,
    last_prompted_at   TIMESTAMPTZ NULL,
    last_dismissed_at  TIMESTAMPTZ NULL,
    cooldown_until     TIMESTAMPTZ NULL,
    dismiss_count      INTEGER NOT NULL DEFAULT 0,
    reviewed_at        TIMESTAMPTZ NULL,
    reviewed_source    TEXT NULL
                           CHECK (reviewed_source IN ('in_app_cta', 'already_reviewed_btn', 'manual_cli')),
    opted_out_at       TIMESTAMPTZ NULL,
    opt_out_reason     TEXT NULL
                           CHECK (opt_out_reason IN ('dismiss_cap', 'dont_ask_again', 'manual_cli')),
    created_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_review_nudge_status_state_cooldown
    ON review_nudge_status (state, cooldown_until, eligible_until);
```
> `ON DELETE CASCADE` ensures deleting a SnapPlate account automatically deletes all review nudge records.

### Table 2: `review_nudge_events` (append-only audit & funnel log)
```sql
CREATE TABLE IF NOT EXISTS review_nudge_events (
    event_id     BIGSERIAL PRIMARY KEY,
    customer_id  INTEGER NOT NULL REFERENCES customers(customer_id) ON DELETE CASCADE,
    run_id       UUID NULL,
    event_type   TEXT NOT NULL CHECK (event_type IN (
                     'queued', 'expired', 'shown', 'cta_clicked',
                     'already_reviewed', 'dismissed', 'opted_out', 'manual_reviewed'
                 )),
    platform     TEXT NULL CHECK (platform IN ('ios', 'android', 'unknown')),
    app_version  TEXT NULL,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_review_nudge_events_customer_created
    ON review_nudge_events (customer_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_review_nudge_events_run_id
    ON review_nudge_events (run_id);
```

### State Machine Transitions

| Current State | Trigger | Next State | Side Effects |
|---|---|---|---|
| *(no row)* or `idle` | 24h agent sees food entry in last 24h & cooldown expired | `pending` | `eligible_since = NOW()`, `eligible_until = NOW() + 7 days`; log `queued` |
| `pending` | 7-day window expires without user opening app | `idle` | Clear `eligible_until`; log `expired` (user can be re-queued next time they log food) |
| `pending` | App renders banner (`action: shown`) | `pending` | Set `last_prompted_at = NOW()` (if null for current window); log `shown` |
| `pending` | User taps **`✕`** (`action: dismissed`) | `idle` *(or `opted_out` if `dismiss_count >= 3`)* | `dismiss_count += 1`, `last_dismissed_at = NOW()`, `cooldown_until = NOW() + 30 days`, clear `eligible_until`; log `dismissed` |
| `pending` | User taps **Leave a Review** (`action: cta_clicked`) | `reviewed` | `reviewed_at = NOW()`, `reviewed_source = 'in_app_cta'`, clear `eligible_until`; log `cta_clicked` |
| `pending` | User taps **Already reviewed** (`action: already_reviewed`) | `reviewed` | `reviewed_at = NOW()`, `reviewed_source = 'already_reviewed_btn'`, clear `eligible_until`; log `already_reviewed` |
| Any | Admin CLI `mark-reviewed` / `mark-opt-out` | `reviewed` / `opted_out` | Clear `eligible_until`; set timestamp/source; log event |

### Dedicated Least-Privilege DB Role (`sql/002_create_agent_role.sql`)
- Role `review_nudge_agent` granted only:
  - `SELECT` on `customers`, `food_entries`
  - `SELECT, INSERT, UPDATE` on `review_nudge_status`
  - `SELECT, INSERT` on `review_nudge_events` (+ sequence `USAGE, SELECT`)
- Password stored in **AWS Secrets Manager** (`snapplate/prod/review-nudge-agent`) and loaded via bastion IAM role at runtime.

---

## 5. Bastion Agent Execution Flow (Every 24 Hours)

1. **Acquire `flock` lock** so a manual run and scheduled timer can never overlap.
2. **Load config & DB credentials** from `/etc/snapplate-review-nudge/agent.env` + AWS Secrets Manager.
3. **Expire stale pending nudges:** Move `state = 'pending' AND eligible_until < NOW()` back to `idle` and log `expired`.
4. **Find eligible active food loggers:**
   - Distinct `customer_id` from `food_entries` where `<created_ts_col> >= NOW() - make_interval(hours => :lookback_hours)` (default `24`, configurable to `25`).
   - Optional configurable quality gates (all default to match your exact request, tunable later without an app release):
     - `MIN_ENTRIES_IN_WINDOW=1`
     - `MIN_LIFETIME_ENTRIES=1` (can bump to e.g. `3` later so brand-new 1st-meal users aren't nudged too early)
     - `EXCLUDE_CUSTOMER_IDS` (demo/test accounts)
     - `MAX_QUEUED_PER_RUN=500` (safety cap)
   - Filter out anyone with `state IN ('pending', 'reviewed', 'opted_out')`, or `cooldown_until > NOW()`, or `last_prompted_at > NOW() - make_interval(days => :cooldown_days)` (default `30`).
5. **Dry-run branch (`--dry-run`):** Log counts of expired nudges and eligible `customer_id`s without mutating the DB.
6. **Commit updates atomically:** Upsert `review_nudge_status` to `state = 'pending'` (`eligible_since = NOW()`, `eligible_until = NOW() + make_interval(days => :pending_ttl_days)` default `7`) and insert `'queued'` rows into `review_nudge_events`.
7. **Structured JSON summary log** to `journald` (`run_id`, `expired_count`, `eligible_count`, `queued_count`, `duration_ms`).

---

## 6. Backend API Contract (`foodfinderinfra`)

Two authenticated endpoints (same Cognito JWT authorizer as `/my/weight-entries` and `/my/coach/*`):

### `GET /my/review-nudge`
- Checks `review_nudge_status` for the authenticated `customer_id`.
- Returns `200 OK`:
  ```json
  { "eligible": true, "nudge_key": "2026-11-28T15:00:00Z" }
  ```
  only when `state = 'pending'` AND (`eligible_until IS NULL OR eligible_until > NOW()`) AND (`cooldown_until IS NULL OR cooldown_until <= NOW()`).
- Otherwise returns `{ "eligible": false }`.

### `POST /my/review-nudge/action`
- Request body:
  ```json
  {
    "action": "shown | cta_clicked | already_reviewed | dismissed",
    "platform": "ios | android",
    "app_version": "4.2.5"
  }
  ```
- Updates `review_nudge_status` inside a `SELECT ... FOR UPDATE` transaction and appends to `review_nudge_events`.
- Returns `200 OK` `{ "ok": true, "state": "idle | pending | reviewed | opted_out" }`.
- For `shown`: if `last_prompted_at` is already set after `eligible_since`, no-ops cleanly (idempotent). Note: if a user sees the banner and force-quits the app without tapping `✕`, `last_prompted_at` still enforces the 30-day cooldown once the 7-day pending window expires (or we can treat `shown` as setting a 30-day cooldown directly — see Open Question #2 below!).

---

## 7. Mobile App Changes (`c:\HomeStuff\code\foodfinder`)

*(Implemented on a new local git branch + Pull Request per `AGENTS.md`)*

1. **Install `expo-store-review`** (compatible with Expo SDK 54) and update `docs/legal/vendor-manifest.json` (`no_network_dependencies` / store API entry) so `src/config/__tests__/vendorManifest.test.js` passes.
2. **Add `services/reviewNudgeService.js`:**
   - `fetchReviewNudgeEligibility(accessToken)` → calls `GET /my/review-nudge`, fails silent (`{ eligible: false }`) on network/HTTP error.
   - `reportReviewNudgeAction(accessToken, action)` → fire-and-forget `POST /my/review-nudge/action` with `Platform.OS` and `Constants.expoConfig.version`.
   - `triggerNativeReviewOrStoreFallback()` → calls `StoreReview.requestReview()` when `StoreReview.isAvailableAsync()` is true, falling back to `Linking.openURL(storeReviewUrl)` otherwise.
3. **Add `src/components/ReviewNudgeOverlay.js`:**
   - Styled consistently with `CoachCheckInOverlay.js` (fly-over banner, dark theme, gold accent, prominent `✕` close button, accessible roles/labels, smooth slide-in animation).
   - Buttons: **Leave a Review**, **Already reviewed**, and **`✕`**.
4. **Integrate on Main Screen (`App.js`):**
   - Check eligibility once per authenticated app session (after consent gate passes).
   - Collision guard: only display when no blocking modal (`ConsentScreen`, `WhatsNewModal`, `PaywallModal`) and no `CoachCheckInOverlay` is currently active.
   - Track `shown` on first render and immediately hide locally on any button tap (`✕`, `Already reviewed`, `Leave a Review`).
5. **Jest Unit Tests:**
   - `src/components/__tests__/ReviewNudgeOverlay.test.js` (render, 1-tap `✕`, `Already reviewed`, `Leave a Review`, accessibility).
   - `services/__tests__/reviewNudgeService.test.js` (API contract, fail-silent error handling, `expo-store-review` invocation + URL fallback).
6. **Release Reminder (`AGENTS.md`):** Because `expo-store-review` adds a native module, bump `expo.version` and `android.versionCode` in `app.config.js` before running production EAS builds.

---

## 8. Planned Directory Structure (`C:\HomeStuff\code\Agents\snapplate-review-outreach\`)

```text
snapplate-review-outreach/
├── PLAN.md                                # This plan
├── README.md                              # Setup, deployment, systemd & CLI operations runbook
├── pyproject.toml                         # Python 3.11+ package config & pytest config
├── sql/
│   ├── 001_add_review_nudge_tables.sql    # Prod DB migration (idempotent + schema_migrations)
│   └── 002_create_agent_role.sql          # Least-privilege Postgres role grants
├── src/
│   └── review_nudge/
│       ├── __init__.py
│       ├── config.py                      # Env + AWS Secrets Manager loader
│       ├── db.py                          # Postgres eligibility query, expire/queue upserts, CLI ops
│       ├── runner.py                      # 24h orchestration loop + flock lock + JSON logging
│       └── cli.py                         # CLI: run, status, mark-reviewed, mark-opt-out, expire-all
├── deploy/
│   ├── env.example                        # Documented config variables (no secrets)
│   ├── snapplate-review-nudge.service     # systemd oneshot unit
│   ├── snapplate-review-nudge.timer       # systemd 24h timer
│   └── install_bastion.sh                 # Bastion venv + systemd installer
├── infra-spec/
│   └── review-nudge-api-spec.md           # Exact Lambda/API Gateway spec for foodfinderinfra
└── tests/
    ├── test_eligibility_and_runner.py     # 24h window, 30d cooldown, reviewed/opt-out, TTL expiry, dry-run
    └── test_cli.py                        # Admin CLI commands & status reporting
```

---

## 9. Phased Implementation & Rollout

| Phase | Deliverables | Verification |
|---|---|---|
| **Phase 0: Schema Check** | Run read-only `\d food_entries` and `\d customers` on bastion to confirm exact timestamp column name; confirm Apple App Store numeric ID for fallback URL. | Verified column names & store URLs. |
| **Phase 1: Bastion Agent & SQL** | Build Python agent, SQL migrations, CLI, `systemd` units, `infra-spec/review-nudge-api-spec.md`, and full `pytest` suite in `C:\HomeStuff\code\Agents\...`. | `pytest` passes 100%. |
| **Phase 2: Backend API (`foodfinderinfra`)** | Apply `001` & `002` SQL migrations to dev/prod RDS (after RDS snapshot); deploy `GET /my/review-nudge` and `POST /my/review-nudge/action` Lambda routes. | `curl` / integration tests pass against dev. |
| **Phase 3: Mobile App (`foodfinder`)** | Branch from `main`, add `expo-store-review`, `reviewNudgeService.js`, `ReviewNudgeOverlay.js`, `App.js` wiring, Jest tests, and `vendor-manifest.json`; open PR. | `npm test` passes; tested on iOS & Android preview builds. |
| **Phase 4: Bastion Go-Live** | Install agent on bastion, run `review-nudge run --dry-run`, verify counts, run once with `--limit 10`, then enable `snapplate-review-nudge.timer`. | Monitor `journalctl` and `review-nudge status` for 3 days. |

---

## 10. Quick Confirmation Before Phase 1 Coding

1. **Directory name:** Keep `C:\HomeStuff\code\Agents\snapplate-review-outreach\` or rename it to `C:\HomeStuff\code\Agents\snapplate-review-nudge\`?
2. **Minimum activity & dismissal cap defaults:**
   - Default `MIN_LIFETIME_ENTRIES=1` (nudge anyone with ≥ 1 food entry in last 24h) — or would you prefer e.g. `3` lifetime entries so first-time users settle in first?
   - Default auto-opt-out after **3 dismissals (`✕`)** (so after 3 separate 30-day cycles of closing it, we stop asking permanently) — sound good?
3. **Exact `food_entries` timestamp column:** Please share `\d food_entries` from the bastion (or let me know if you want me to make the column name configurable in `env` with `created_at` as default until verified).
4. **Live Apple App Store URL/ID:** Please confirm the numeric Apple App ID for the direct-link fallback (`docs/APPLE_APP_STORE_LAUNCH.md` mentions `12036891596`).
