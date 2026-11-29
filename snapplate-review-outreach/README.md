# SnapPlate In-App Review Nudge Agent

Deterministic 24-hour Python agent that runs on the SnapPlate Linux bastion host, scans `food_entries` from the last 24 hours, and flags eligible customers in PostgreSQL (`review_nudge_status`) for a subtle, 1-tap-dismissible in-app review nudge.

- **Zero PII / zero email delivery:** Operates strictly on internal `customer_id`.
- **30-day cooldown & no-nag guarantees:** Never re-prompts within 30 days, never prompts users who already reviewed or opted out, and expires unclaimed nudges after 7 days.
- **Safe operations:** Built-in advisory file lock (`flock`), `--dry-run`, `--limit`, `status`, `mark-reviewed`, `mark-opt-out`, and `expire-all` commands.

---

## Step-by-Step Deployment Runbook

Each step states where to run it (**PC PowerShell** vs. **Linux Bastion**).

### Step 1: Take a Production RDS Backup Snapshot (PC PowerShell)

Sign in to AWS SSO, create a manual snapshot of `snapplate-prod-postgres`, and wait until it completes (usually 5–15 minutes):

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

**Expected output:** Command exits with no error and prints `Snapshot ready: snapplate-prod-before-review-nudge-...`.

---

### Step 2: Push the Agent to GitHub (PC PowerShell) & Clone on the Bastion (Linux Bastion)

**2a. Commit and push from your PC (PC PowerShell):**

```powershell
cd C:\HomeStuff\code\Agents
git fetch origin
git pull origin main
git add snapplate-review-outreach
git commit -m "feat: add SnapPlate 24h in-app review nudge bastion agent"
git push origin main
```

**Expected output:** `git push` succeeds with `main -> main` on `https://github.com/frank-punzo/Agents.git`.

**2b. Install `git` (if missing) and clone on the bastion (Linux Bastion):**

```bash
if ! command -v git >/dev/null 2>&1; then
  if command -v dnf >/dev/null 2>&1; then sudo dnf install -y git
  elif command -v yum >/dev/null 2>&1; then sudo yum install -y git
  elif command -v apt-get >/dev/null 2>&1; then sudo apt-get update && sudo apt-get install -y git
  fi
fi

git --version
sudo mkdir -p /opt/src
sudo chown "$(whoami):$(id -gn)" /opt/src
cd /opt/src
git clone https://github.com/frank-punzo/Agents.git
ls -la /opt/src/Agents/snapplate-review-outreach
```

*(If `frank-punzo/Agents` is private, `git clone` prompts for your GitHub username `frank-punzo` and a fine-grained Personal Access Token with **Contents: Read-only** access on `Agents`.)*

**Expected output:** `ls` shows `PLAN.md`, `README.md`, `pyproject.toml`, `sql/`, `src/`, `deploy/`, and `tests/`.

---

### Step 3: Connect to Prod PostgreSQL and Verify `food_entries` Columns (Linux Bastion)

Run these commands from the bastion Linux shell (not inside `psql`):

```bash
cd /opt/src/Agents/snapplate-review-outreach
export PGHOST=snapplate-prod-postgres.c05uuqeiqbsd.us-east-1.rds.amazonaws.com
export PGUSER=dbadmin
export PGDATABASE=snapplate
read -rsp "Prod dbadmin password: " PGPASSWORD && export PGPASSWORD && echo

psql -c "SELECT current_database();"
psql -c "\d food_entries"
```

**What to check:**
- First command prints `snapplate`.
- In `\d food_entries`, confirm the UTC creation timestamp column name (default is `created_at`). If your table uses a different column name (e.g., `logged_at`), note it for Step 6 (`FOOD_ENTRIES_TIMESTAMP_COL`).

---

### Step 4: Apply the Database Migration (Linux Bastion)

Create `review_nudge_status` and `review_nudge_events` (idempotent, wrapped in a transaction):

```bash
psql -v ON_ERROR_STOP=1 -f sql/001_add_review_nudge_tables.sql
```

Verify both tables exist:

```bash
psql -c "SELECT to_regclass('review_nudge_status') AS status_tbl, to_regclass('review_nudge_events') AS events_tbl;"
```

**Expected output:** Both columns return their table names (not blank/`NULL`).

---

### Step 5: Create Least-Privilege DB Role & Store Password in AWS Secrets Manager (Linux Bastion)

Generate a random password, create the `review_nudge_agent` PostgreSQL role, store the password in Secrets Manager, and clear passwords from your shell:

```bash
AGENT_PW=$(openssl rand -base64 32 | tr -d '\n')

psql -v ON_ERROR_STOP=1 -v agent_password="'$AGENT_PW'" -f sql/002_create_agent_role.sql

aws secretsmanager create-secret \
  --region us-east-1 \
  --name snapplate/prod/review-nudge-agent \
  --description "Least-privilege DB password for SnapPlate 24h review nudge bastion agent" \
  --secret-string "{\"password\":\"$AGENT_PW\"}"

unset AGENT_PW PGPASSWORD
```

*(If the secret already exists and you are rotating the password, replace `create-secret` with `put-secret-value --secret-id snapplate/prod/review-nudge-agent --secret-string "{\"password\":\"$AGENT_PW\"}"`.)*

Verify the bastion's IAM role can read the secret:

```bash
aws secretsmanager get-secret-value \
  --region us-east-1 \
  --secret-id snapplate/prod/review-nudge-agent \
  --query Name --output text
```

**Expected output:** `snapplate/prod/review-nudge-agent`. *(If you get `AccessDeniedException`, attach an inline IAM policy allowing `secretsmanager:GetSecretValue` on that secret ARN to the bastion's EC2 IAM role.)*

---

### Step 6: Install the Agent and Configure `/etc/snapplate-review-nudge/agent.env` (Linux Bastion)

```bash
chmod +x /opt/src/Agents/snapplate-review-outreach/deploy/install_bastion.sh
sudo /opt/src/Agents/snapplate-review-outreach/deploy/install_bastion.sh
```

Review `/etc/snapplate-review-nudge/agent.env` (especially `FOOD_ENTRIES_TIMESTAMP_COL` from Step 3 and `EXCLUDE_CUSTOMER_IDS` if you want to exclude internal/demo accounts):

```bash
sudo nano /etc/snapplate-review-nudge/agent.env
```

---

### Step 7: Deploy the 2 Backend API Routes in `foodfinderinfra`

Before enabling live nudges, add `GET /my/review-nudge` and `POST /my/review-nudge/action` to your API Lambda and API Gateway using the drop-in Python handlers in [infra-spec/review-nudge-api-spec.md](infra-spec/review-nudge-api-spec.md).

---

### Step 8: Dry-Run Test & Enable the 24-Hour `systemd` Timer (Linux Bastion)

1. Run a **zero-write dry run** first to confirm DB connectivity, Secrets Manager auth, and eligible user count:
   ```bash
   sudo -u snapplate-agent /opt/snapplate-review-nudge/.venv/bin/review-nudge \
     --env-file /etc/snapplate-review-nudge/agent.env run --dry-run
   ```
   **Expected output:** JSON summary with `"dry_run": true`, `"expired_count"`, and `"eligible_count"`.

2. Run one small capped live test (queues at most 5 eligible users):
   ```bash
   sudo -u snapplate-agent /opt/snapplate-review-nudge/.venv/bin/review-nudge \
     --env-file /etc/snapplate-review-nudge/agent.env run --limit 5
   ```

3. Check current state counts:
   ```bash
   sudo -u snapplate-agent /opt/snapplate-review-nudge/.venv/bin/review-nudge \
     --env-file /etc/snapplate-review-nudge/agent.env status --days 30
   ```

4. Enable the 24-hour `systemd` timer:
   ```bash
   sudo systemctl enable --now snapplate-review-nudge.timer
   systemctl list-timers snapplate-review-nudge.timer
   journalctl -u snapplate-review-nudge.service -n 50 --no-pager
   ```

*(If your Linux server uses `cron` instead of `systemd`, run `sudo crontab -u snapplate-agent -e` and add:)*
```cron
0 14 * * * /opt/snapplate-review-nudge/.venv/bin/review-nudge --env-file /etc/snapplate-review-nudge/agent.env run
```

---

## Daily Operations CLI Reference (Linux Bastion)

```bash
# Dry run (zero DB writes)
sudo -u snapplate-agent /opt/snapplate-review-nudge/.venv/bin/review-nudge \
  --env-file /etc/snapplate-review-nudge/agent.env run --dry-run

# View 30-day state & funnel metrics
sudo -u snapplate-agent /opt/snapplate-review-nudge/.venv/bin/review-nudge \
  --env-file /etc/snapplate-review-nudge/agent.env status --days 30

# Permanently mark a customer as reviewed or opted out
sudo -u snapplate-agent /opt/snapplate-review-nudge/.venv/bin/review-nudge \
  --env-file /etc/snapplate-review-nudge/agent.env mark-reviewed --customer-id 42

sudo -u snapplate-agent /opt/snapplate-review-nudge/.venv/bin/review-nudge \
  --env-file /etc/snapplate-review-nudge/agent.env mark-opt-out --customer-id 42

# Emergency pause: clear all currently pending nudges back to idle
sudo -u snapplate-agent /opt/snapplate-review-nudge/.venv/bin/review-nudge \
  --env-file /etc/snapplate-review-nudge/agent.env expire-all
```

---

## Local Development & Unit Tests (PC PowerShell)

```powershell
cd C:\HomeStuff\code\Agents\snapplate-review-outreach
python -m pytest -v
```
