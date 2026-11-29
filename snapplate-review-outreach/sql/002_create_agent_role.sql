-- Create least-privilege PostgreSQL role for the 24-hour bastion review-nudge agent.
-- Pass the password via psql variable so it is never hardcoded in files:
--   psql -v ON_ERROR_STOP=1 -v agent_password="$AGENT_PW" -f sql/002_create_agent_role.sql

BEGIN;

SELECT set_config('app.agent_password', :'agent_password', true);

DO $$
DECLARE
    pw TEXT := current_setting('app.agent_password');
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'review_nudge_agent') THEN
        EXECUTE format('CREATE ROLE review_nudge_agent LOGIN PASSWORD %L', pw);
    ELSE
        EXECUTE format('ALTER ROLE review_nudge_agent WITH LOGIN PASSWORD %L', pw);
    END IF;
END
$$;

REVOKE ALL ON DATABASE snapplate FROM review_nudge_agent;
GRANT CONNECT ON DATABASE snapplate TO review_nudge_agent;
GRANT USAGE ON SCHEMA public TO review_nudge_agent;

-- Read-only access to the minimum tables needed for eligibility
GRANT SELECT ON TABLE public.customers TO review_nudge_agent;
GRANT SELECT ON TABLE public.food_entries TO review_nudge_agent;

-- Read/write access strictly to the review nudge tables
GRANT SELECT, INSERT, UPDATE ON TABLE public.review_nudge_status TO review_nudge_agent;
GRANT SELECT, INSERT ON TABLE public.review_nudge_events TO review_nudge_agent;
GRANT USAGE, SELECT ON SEQUENCE public.review_nudge_events_event_id_seq TO review_nudge_agent;

COMMIT;
