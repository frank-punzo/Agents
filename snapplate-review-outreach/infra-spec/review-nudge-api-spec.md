# SnapPlate Review Nudge — Backend API Spec (`foodfinderinfra`)

Add these two authenticated routes to the existing SnapPlate API Gateway HTTP API v2 and VPC Lambda (`api.visioncompllc.com`), using the same Cognito JWT authorizer and `customer_id` resolution already used by `/my/weight-entries` and `/my/coach/*`.

---

## 1. Routes to Add (API Gateway / Terraform)

| Method | Path | Auth | Handler |
|---|---|---|---|
| `GET` | `/my/review-nudge` | Cognito JWT (same authorizer as `/my/*`) | `handle_get_review_nudge(conn, customer_id)` |
| `POST` | `/my/review-nudge/action` | Cognito JWT (same authorizer as `/my/*`) | `handle_post_review_nudge_action(conn, customer_id, body)` |

> **DB permissions:** Ensure the existing Lambda DB role has `SELECT, INSERT, UPDATE` on `review_nudge_status` and `INSERT` on `review_nudge_events` (+ `USAGE, SELECT` on `review_nudge_events_event_id_seq`). If the Lambda already runs as the table owner (`dbadmin` / app owner), it has access automatically.

---

## 2. Endpoint Contracts

### `GET /my/review-nudge`

Returns whether the signed-in user currently has an active, unexpired review nudge.

**Response (`200 OK`):**
- When eligible:
  ```json
  {
    "eligible": true,
    "nudge_key": "2026-11-28T14:00:00+00:00"
  }
  ```
- When not eligible:
  ```json
  {
    "eligible": false
  }
  ```

### `POST /my/review-nudge/action`

Records a user interaction with the in-app review nudge overlay.

**Request Body:**
```json
{
  "action": "shown | cta_clicked | already_reviewed | dismissed | dont_ask_again",
  "platform": "ios | android | unknown",
  "app_version": "4.2.5"
}
```

**Response (`200 OK`):**
```json
{
  "ok": true,
  "state": "idle | pending | reviewed | opted_out"
}
```

**Errors:**
- `400 Bad Request` if `action` is missing or invalid.

---

## 3. Drop-In Python Lambda Handler Reference

```python
import os
from typing import Any

VALID_ACTIONS = frozenset(
    {"shown", "cta_clicked", "already_reviewed", "dismissed", "dont_ask_again"}
)
VALID_PLATFORMS = frozenset({"ios", "android", "unknown"})
COOLDOWN_DAYS = int(os.environ.get("REVIEW_NUDGE_COOLDOWN_DAYS", "30"))
DISMISS_OPT_OUT_CAP = int(os.environ.get("REVIEW_NUDGE_DISMISS_OPT_OUT_CAP", "3"))


def handle_get_review_nudge(conn: Any, customer_id: int) -> tuple[int, dict[str, Any]]:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT eligible_since
            FROM review_nudge_status
            WHERE customer_id = %s
              AND state = 'pending'
              AND (eligible_until IS NULL OR eligible_until > NOW())
              AND (cooldown_until IS NULL OR cooldown_until <= NOW())
              AND (
                  last_prompted_at IS NULL
                  OR last_prompted_at <= NOW() - make_interval(days => %s)
                  OR (eligible_since IS NOT NULL AND last_prompted_at >= eligible_since)
              )
            """,
            (customer_id, COOLDOWN_DAYS),
        )
        row = cur.fetchone()

    if not row:
        return 200, {"eligible": False}

    nudge_key = row[0].isoformat() if row[0] is not None else "active"
    return 200, {"eligible": True, "nudge_key": nudge_key}


def handle_post_review_nudge_action(
    conn: Any,
    customer_id: int,
    body: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    action = str(body.get("action", "")).strip()
    if action not in VALID_ACTIONS:
        return 400, {"error": "Invalid action"}

    platform = str(body.get("platform", "unknown")).strip().lower()
    if platform not in VALID_PLATFORMS:
        platform = "unknown"
    app_version = str(body.get("app_version", "")).strip()[:32] or None

    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO review_nudge_status (customer_id)
            VALUES (%s)
            ON CONFLICT (customer_id) DO NOTHING
            """,
            (customer_id,),
        )
        cur.execute(
            """
            SELECT state, dismiss_count, eligible_since, last_prompted_at
            FROM review_nudge_status
            WHERE customer_id = %s
            FOR UPDATE
            """,
            (customer_id,),
        )
        current_state, dismiss_count, eligible_since, last_prompted_at = cur.fetchone()
        next_state = current_state
        event_type = action

        if action == "shown":
            already_recorded = (
                eligible_since is not None
                and last_prompted_at is not None
                and last_prompted_at >= eligible_since
            )
            if not already_recorded:
                cur.execute(
                    """
                    UPDATE review_nudge_status
                    SET last_prompted_at = NOW(),
                        updated_at = NOW()
                    WHERE customer_id = %s
                    """,
                    (customer_id,),
                )
            else:
                conn.commit()
                return 200, {"ok": True, "state": current_state}

        elif action in ("cta_clicked", "already_reviewed"):
            source = "in_app_cta" if action == "cta_clicked" else "already_reviewed_btn"
            next_state = "reviewed"
            cur.execute(
                """
                UPDATE review_nudge_status
                SET state = 'reviewed',
                    eligible_until = NULL,
                    reviewed_at = COALESCE(reviewed_at, NOW()),
                    reviewed_source = %s,
                    updated_at = NOW()
                WHERE customer_id = %s
                """,
                (source, customer_id),
            )

        elif action == "dismissed":
            new_dismiss_count = int(dismiss_count or 0) + 1
            hit_cap = DISMISS_OPT_OUT_CAP > 0 and new_dismiss_count >= DISMISS_OPT_OUT_CAP
            next_state = "opted_out" if hit_cap else "idle"
            cur.execute(
                """
                UPDATE review_nudge_status
                SET state = %s,
                    eligible_until = NULL,
                    dismiss_count = %s,
                    last_dismissed_at = NOW(),
                    cooldown_until = NOW() + make_interval(days => %s),
                    opted_out_at = CASE WHEN %s THEN COALESCE(opted_out_at, NOW()) ELSE opted_out_at END,
                    opt_out_reason = CASE WHEN %s THEN 'dismiss_cap' ELSE opt_out_reason END,
                    updated_at = NOW()
                WHERE customer_id = %s
                """,
                (next_state, new_dismiss_count, COOLDOWN_DAYS, hit_cap, hit_cap, customer_id),
            )

        elif action == "dont_ask_again":
            next_state = "opted_out"
            event_type = "opted_out"
            cur.execute(
                """
                UPDATE review_nudge_status
                SET state = 'opted_out',
                    eligible_until = NULL,
                    opted_out_at = COALESCE(opted_out_at, NOW()),
                    opt_out_reason = 'dont_ask_again',
                    updated_at = NOW()
                WHERE customer_id = %s
                """,
                (customer_id,),
            )

        cur.execute(
            """
            INSERT INTO review_nudge_events (customer_id, event_type, platform, app_version)
            VALUES (%s, %s, %s, %s)
            """,
            (customer_id, event_type, platform, app_version),
        )

    conn.commit()
    return 200, {"ok": True, "state": next_state}
```
