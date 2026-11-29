# SnapPlate In-App Review Nudge Agent

Deterministic 24-hour Python 3.9+ agent that runs on the SnapPlate Linux bastion host using only the system `python3` and `/usr/bin/psql` (**zero `pip` packages and zero outbound internet required**). It scans `food_entries` from the last 24 hours and flags eligible customers in PostgreSQL (`review_nudge_status`) for a subtle, 1-tap-dismissible in-app review nudge.

- **Zero external runtime dependencies:** Uses Python 3.9+ stdlib + `/usr/bin/psql` (already installed on the bastion).
- **Zero PII / zero email delivery:** Operates strictly on internal `customer_id`.
- **30-day cooldown & no-nag guarantees:** Never re-prompts within 30 days, never prompts users who already reviewed or opted out, and expires unclaimed nudges after 7 days.
- **Safe operations:** Built-in advisory file lock (`flock`), `--dry-run`, `--limit`, `status`, `mark-reviewed`, `mark-opt-out`, and `expire-all` commands.

---

## Step-by-Step Deployment Runbook (Private Bastion — Zero Internet Needed)

### Step 1: Take a Production RDS Backup Snapshot (**PC PowerShell**)

```powershell
aws sso login --profile foodfinder-prod

$SNAPSHOT_ID = "snapplate-prod-before-review-nudge-$(Get-Date -Format 'yyyy-MM-dd-HHmm')"
aws rds create-db-snapshot `
  --profile foodfinder-prod `
  --region us-east-1 `
  --db-instance-identifier snapplate-prod-postgres `
  --db-snapshot-identifier $SNAPSHOT_ID

aws rds wait db-snapshot-available `
  --profile foodfinder-prod `
  --region us-east-1 `
  --db-snapshot-identifier $SNAPSHOT_ID

Write-Host "Snapshot ready: $SNAPSHOT_ID"
```

### Step 2: Generate & Paste the Self-Contained Bundle onto the Bastion

**2a. On PC PowerShell (generates a single copy-pasteable bash block and puts it on your clipboard):**

```powershell
cd C:\HomeStuff\code\Agents\snapplate-review-outreach
python deploy/make_bastion_bundle.py | Set-Clipboard
Write-Host "Bundle copied to clipboard! Paste it into the Linux bastion shell."
```

**2b. On Linux Bastion:** Paste from clipboard and press Enter.

**Confirms success:** `ls -la /opt/src/snapplate-review-outreach` lists `deploy`, `sql`, and `src`.

### Step 3: Connect to Prod PostgreSQL & Verify `food_entries` Timestamp Column (**Linux Bastion**)

```bash
cd /opt/src/snapplate-review-outreach
export PGHOST=snapplate-prod-postgres.c05uuqeiqbsd.us-east-1.rds.amazonaws.com
export PGUSER=dbadmin
export PGDATABASE=snapplate
read -rsp "Prod dbadmin password: " PGPASSWORD && export PGPASSWORD && echo

psql -c "SELECT current_database();"
psql -c "\d food_entries"
```

### Step 4: Apply the Database Migration (**Linux Bastion**)

```bash
psql -v ON_ERROR_STOP=1 -f sql/001_add_review_nudge_tables.sql
psql -c "SELECT to_regclass('review_nudge_status') AS status_tbl, to_regclass('review_nudge_events') AS events_tbl;"
```

### Step 5: Create Least-Privilege DB Role & Install the Agent (**Linux Bastion**)

```bash
chmod +x /opt/src/snapplate-review-outreach/deploy/install_bastion.sh
sudo /opt/src/snapplate-review-outreach/deploy/install_bastion.sh

AGENT_PW=$(openssl rand -hex 24)
psql -v ON_ERROR_STOP=1 -v agent_password="$AGENT_PW" -f sql/002_create_agent_role.sql

sudo sed -i "s|REPLACE_WITH_REVIEW_NUDGE_AGENT_PASSWORD|$AGENT_PW|" /etc/snapplate-review-nudge/agent.env
unset AGENT_PW PGPASSWORD
sudo chmod 640 /etc/snapplate-review-nudge/agent.env
```

*(If `\d food_entries` in Step 3 showed a creation timestamp column other than `created_at`, edit `FOOD_ENTRIES_TIMESTAMP_COL` in `/etc/snapplate-review-nudge/agent.env` with `sudo nano /etc/snapplate-review-nudge/agent.env`.)*

### Step 6: Dry-Run Test & Enable the 24-Hour Timer (**Linux Bastion**)

```bash
# Zero-write dry run
sudo -u snapplate-agent /usr/local/bin/review-nudge \
  --env-file /etc/snapplate-review-nudge/agent.env run --dry-run

# Small capped live test (queues at most 5 users)
sudo -u snapplate-agent /usr/local/bin/review-nudge \
  --env-file /etc/snapplate-review-nudge/agent.env run --limit 5

# Check counts
sudo -u snapplate-agent /usr/local/bin/review-nudge \
  --env-file /etc/snapplate-review-nudge/agent.env status --days 30

# Enable daily 24h timer (14:00 UTC)
sudo systemctl enable --now snapplate-review-nudge.timer
systemctl list-timers snapplate-review-nudge.timer
```

---

## Daily Operations CLI Reference (**Linux Bastion**)

```bash
sudo -u snapplate-agent /usr/local/bin/review-nudge --env-file /etc/snapplate-review-nudge/agent.env run --dry-run
sudo -u snapplate-agent /usr/local/bin/review-nudge --env-file /etc/snapplate-review-nudge/agent.env status --days 30
sudo -u snapplate-agent /usr/local/bin/review-nudge --env-file /etc/snapplate-review-nudge/agent.env mark-reviewed --customer-id 42
sudo -u snapplate-agent /usr/local/bin/review-nudge --env-file /etc/snapplate-review-nudge/agent.env mark-opt-out --customer-id 42
sudo -u snapplate-agent /usr/local/bin/review-nudge --env-file /etc/snapplate-review-nudge/agent.env expire-all
```
