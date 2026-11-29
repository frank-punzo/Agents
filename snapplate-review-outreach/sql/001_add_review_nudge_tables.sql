-- SnapPlate In-App Review Nudge tables
-- Safe to run multiple times (idempotent). Run as dbadmin on the bastion host
-- AFTER taking an RDS snapshot.

BEGIN;

CREATE TABLE IF NOT EXISTS review_nudge_status (
    customer_id        INTEGER PRIMARY KEY REFERENCES customers(customer_id) ON DELETE CASCADE,
    state              TEXT NOT NULL DEFAULT 'idle'
                           CHECK (state IN ('idle', 'pending', 'reviewed', 'opted_out')),
    eligible_since     TIMESTAMPTZ NULL,
    eligible_until     TIMESTAMPTZ NULL,
    last_prompted_at   TIMESTAMPTZ NULL,
    last_dismissed_at  TIMESTAMPTZ NULL,
    cooldown_until     TIMESTAMPTZ NULL,
    dismiss_count      INTEGER NOT NULL DEFAULT 0 CHECK (dismiss_count >= 0),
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

CREATE TABLE IF NOT EXISTS review_nudge_events (
    event_id     BIGSERIAL PRIMARY KEY,
    customer_id  INTEGER NOT NULL REFERENCES customers(customer_id) ON DELETE CASCADE,
    run_id       UUID NULL,
    event_type   TEXT NOT NULL CHECK (event_type IN (
                     'queued',
                     'expired',
                     'shown',
                     'cta_clicked',
                     'already_reviewed',
                     'dismissed',
                     'opted_out',
                     'manual_reviewed'
                 )),
    platform     TEXT NULL CHECK (platform IN ('ios', 'android', 'unknown')),
    app_version  TEXT NULL,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_review_nudge_events_customer_created
    ON review_nudge_events (customer_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_review_nudge_events_run_id
    ON review_nudge_events (run_id);

-- Record migration if SnapPlate's schema_migrations table exists.
DO $$
BEGIN
    IF to_regclass('public.schema_migrations') IS NOT NULL THEN
        INSERT INTO schema_migrations (filename)
        VALUES ('001_add_review_nudge_tables.sql')
        ON CONFLICT DO NOTHING;
    END IF;
END
$$;

COMMIT;
