# intern-mail — ERP CDC monitor

Personal tool that watches the IIT Kharagpur CDC noticeboard and company
listing on the institute ERP and emails me the moment something new appears,
running unattended on GitHub Actions every ~10 minutes. Built on
[iitkgp-erp-login](https://github.com/proffapt/iitkgp-erp-login-pypi) for
authentication, with endpoint/parsing knowledge borrowed from
[metakgp/mftp](https://github.com/metakgp/mftp).

> **Disclaimer:** this is a personal-use tool for my own CDC alerts only.
> It is not to be shared publicly, hosted for others, or used to forward
> CDC notices outside the institute. Keep the repository **private** — it
> carries your secrets configuration and monitor state.

## How it works

```
main.py:  erp_session.py ──> fetch.py ──> diff.py ──> apply.py ──> notify.py
          (login, OTP        (noticeboard   (compare vs   (opt-in     (Gmail SMTP
           via Gmail API)     + companies)   snapshot)     CV1 apply)   alerts)
```

- One email per run: `[CDC] 2 new: CompanyX, CompanyY` with company, role,
  deadline, and direct ERP link per item.
- First ever run sends a single "Monitoring started (N existing items)"
  email instead of N alerts.
- Any failure (login, fetch, parse) triggers a distinct
  `[CDC] MONITOR FAILURE (...)` email — the system never fails silently.
- State lives in `data/snapshot.json`, committed back to the repo by the
  workflow after each run that changes it.

## Setup

### 1. Gmail app password (for *sending* alerts)

Used by `notify.py` over SMTP. This is your normal Gmail account (or a
dedicated one):

1. Go to <https://myaccount.google.com/security> and turn on
   **2-Step Verification** (app passwords require it).
2. Go to <https://myaccount.google.com/apppasswords>.
3. App name: anything, e.g. `cdc-monitor` → **Create**.
4. Copy the 16-character password shown (spaces don't matter). That's
   `SMTP_PASS`; the account's address is `SMTP_USER`.

### 2. Gmail API credentials (for *reading* the ERP OTP mail)

`iitkgp-erp-login` polls the Gmail account that receives your ERP OTP mails
("OTP for Sign In in ERP Portal of IIT Kharagpur") through the Gmail API
with read-only scope. This must be **the Gmail account registered with the
ERP** for OTP delivery.

1. Go to <https://console.cloud.google.com/> (logged in as that account) →
   project picker (top-left) → **New project** → name it `cdc-monitor` →
   **Create**, then select it.
2. **APIs & Services → Library** → search "Gmail API" → **Enable**.
3. **APIs & Services → OAuth consent screen** → user type **External** →
   **Create**. Fill only the required fields (app name `cdc-monitor`, your
   email twice) → **Save and continue** through the remaining screens.
4. Still in the consent screen: **Audience → Test users → Add users** → add
   your own Gmail address.
   - *Important:* while the app is in "Testing" status, Google expires
     refresh tokens after **7 days** and the monitor will start failing
     with an OTP error. Once everything works, click **Publish app**
     (verification is not needed for your own account with a read-only
     scope) so the token stops expiring.
5. **APIs & Services → Credentials → Create credentials → OAuth client ID**
   → application type **Desktop app** → **Create** → **Download JSON**.
   Save it as `credentials.json` in the repo root (it is gitignored).
6. Generate `token.json` (one-time, opens a browser for consent) — run
   **from the repo root**:

   ```bash
   python3 -c "from iitkgp_erp_login.utils import generate_token; generate_token()"
   ```

   Approve the read-only Gmail access. `token.json` appears in the repo
   root (also gitignored). Its contents become the `GMAIL_TOKEN_JSON`
   secret; CI needs only this file, not `credentials.json`.

### 3. Local `.env`

```bash
cp .env.example .env   # then fill it in
```

`ERP_SECURITY_ANSWERS` is a one-line JSON object whose keys must match the
security questions **exactly** as the ERP login page shows them. If a
question is missing you'll get an error naming it — paste it in verbatim.
If all three answers are identical, you can just set `ERP_SECURITY_ANSWER`
instead.

### 4. Local test (do this before deploying!)

```bash
pip install -r requirements.txt
make test          # 29 unit tests, no network needed
make fixture-test  # full pipeline against saved fixtures, prints the email
make local-test    # THE real-world test: login → live fetch → dry-run pipeline
```

`make local-test` validates every `# ASSUMPTION:` marker in `fetch.py`
against the real ERP. If parsing looks wrong (garbled companies, missing
deadlines), save the raw response and adjust the cell positions — see
Troubleshooting.

Optional: `python notify.py --test` sends a real test email to `ALERT_TO`.

### 5. GitHub deployment

1. Push this repo to GitHub as a **private** repository.
2. **Settings → Secrets and variables → Actions → New repository secret**,
   one per row:

   | Secret | Value |
   |---|---|
   | `ERP_ROLL_NUMBER` | your roll number |
   | `ERP_PASSWORD` | your ERP password |
   | `ERP_SECURITY_ANSWERS` | the one-line JSON from your `.env` |
   | `ERP_SECURITY_ANSWER` | *(optional)* catch-all answer |
   | `GMAIL_TOKEN_JSON` | full contents of `token.json` |
   | `GMAIL_CREDENTIALS_JSON` | *(optional)* contents of `credentials.json` |
   | `SMTP_USER` | Gmail address that sends alerts |
   | `SMTP_PASS` | the 16-char app password from step 1 |
   | `ALERT_TO` | where alerts go (comma-separate for several) |

3. **Settings → Actions → General → Workflow permissions** → select
   **Read and write permissions** (the workflow commits the snapshot back).
4. **Actions** tab → enable workflows → pick **CDC Monitor** →
   **Run workflow** for a first manual run. Expect the
   "Monitoring started (N existing items)" email and a
   `Update CDC snapshot [skip ci]` commit.

After that the cron takes over. Note: scheduled workflows on repos with no
pushes for 60 days get disabled by GitHub — the snapshot commits keep the
repo active during the season, but re-enable it manually after long gaps.

## Auto-apply with CV1 (optional, opt-in)

`apply.py` can submit **Apply with CV1** for every newly detected company
still open for application (`applied == "N"`). It is **off by default** and,
once on, **irreversible** — it fires real CDC applications unattended. Turn it
on only if you accept that and understand the CDC application-limit and
withdrawal rules.

**It stays inert until you do both of these:**

1. **Capture the real apply request** (once). The ERP's `applyJNF()` handler is
   client-side JS, not in this repo, and must not be guessed. In your browser:
   log in → company listing → **DevTools → Network** (tick *Preserve log*) →
   click **Apply** on a company and pick **CV1** and submit → find the request
   that fires on submit → **Copy as cURL**. From it, fill the constants at the
   top of `apply.py`:
   - `APPLY_URL` — the endpoint it POSTs to (use `{jnf_id}`/`{com_id}`/`{year}`
     placeholders where those appear),
   - `CV_FIELD` / `CV1_VALUE` — the form field and value that select CV1,
   - `EXTRA_FIELDS` — any other constant fields the request carries.

   Until `APPLY_URL`/`CV_FIELD` are set, an enabled run records
   `Auto-apply: not configured` per item and submits nothing.

2. **Enable it.** Set `CDC_AUTO_APPLY=1` in `.env` (local) or as an Actions
   secret/variable (CI). Test first with a dry run — it logs `WOULD apply …`
   and submits nothing:

   ```bash
   python main.py --fixture fixtures/companies.xml --dry-run   # CDC_AUTO_APPLY=1
   ```

The alert email reports the outcome per item (`Auto-apply: applied` /
`would apply (dry-run)` / `failed: …`). The apply outcome is transient — it is
never written to `data/snapshot.json`, so it can't distort change detection.

## Troubleshooting

**Stuck at "Waiting for OTP" / timed out fetching OTP**
- First, run the diagnostic (locally with your `.env`, or read the Actions
  log — the monitor prints the same info):

  ```bash
  python erp_session.py --check-gmail
  ```

  It prints **which Google account `token.json` reads** and whether that
  mailbox contains any ERP OTP mails. The most common cause: the token was
  generated for the wrong account. ERP sends OTPs to the address registered
  in ERP (often the institute `@kgpian.iitkgp.ac.in` mail, not a personal
  Gmail). Log into *that* Google account, redo README step 2 there
  (it's Google Workspace, so Gmail API setup works the same), regenerate
  `token.json`, and update the `GMAIL_TOKEN_JSON` secret.
- If the OAuth app is still in "Testing" status the token dies after 7
  days — publish the app (step 2.4) and regenerate `token.json`, then
  update the `GMAIL_TOKEN_JSON` secret.
- The monitor searches spam/trash too and gives up after `OTP_TIMEOUT`
  seconds (default 300), sending a failure alert instead of hanging.

**Parsing looks wrong / "Skipping malformed row" / ERP layout changed**
- The cell positions in `fetch.py` mirror metakgp/mftp; if the ERP changes
  its tables they break. Log in via `python erp_session.py --check-login`,
  then dump the raw XML with a short script (or add a temporary
  `print(r.text)` in `fetch.py`) and compare against `fixtures/*.xml`.
- Every guessed detail is marked `# ASSUMPTION:` in `fetch.py` and the
  fixture headers — start there.

**Actions run delayed or skipped**
- Normal. GitHub cron is best-effort; delays of 5–30 minutes are common at
  busy times. Nothing to fix — the next run picks everything up because
  detection is snapshot-based, not time-based.
- No runs at all for days → check the Actions tab: the schedule may have
  been auto-disabled (60-day inactivity) or a workflow error is repeating —
  in the latter case you'll have MONITOR FAILURE emails.

**"LOGIN FAILED: Invalid Security Question Answer"**
- The JSON key doesn't exactly match the asked question, or the answer
  differs — ERP answers are usually case-sensitive as registered.

**A flood of "new" alerts / bogus "Monitoring started" email**
- The snapshot was lost or reset (e.g. history rewrite on `data/`). The
  monitor re-baselines automatically; it's noisy once, then correct.
