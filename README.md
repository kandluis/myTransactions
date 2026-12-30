# Set-Up

## Environment Variables

To set up the Plaid-backed scraper and web service, create a `.env` file at the
top-level directory (never commit `.env` to git):

```sh
# Required for Google Sheets access (service account JSON as a single string)
GOOGLE_SHEETS_CREDENTIALS=<TODO>

# Required for Plaid sync (production default)
PLAID_CLIENT_ID=<TODO>
PLAID_SECRET=<TODO>
PLAID_ENV=production
PLAID_STATE_KEY=<strong-random-secret>
PLAID_REDIRECT_URI=https://mint-scraper.fly.dev/plaid/oauth/redirect

# Required for the Fly.io web service and Apps Script sidebar
REPORT_TOKEN=<strong-random-secret>
REPORT_BASE_URL=https://mint-scraper.fly.dev
FLASK_SESSION_SECRET=<strong-random-secret>
FLY_API_TOKEN=<app-scoped-fly-deploy-token>
```

Optional tuning environment variables:

- `REPORT_OUTPUT_DIR`: directory for generated report files (defaults to
  `/data/reports` on Fly).
- `SCRAPE_FRESHNESS_SECONDS`: freshness window before `/scrape` queues a new run
  (default: `900`).
- `SCRAPE_JOB_STALE_SECONDS`: staleness threshold for marking an interrupted
  durable scrape job as failed (default: `900`).
- `SCRAPE_WORKER_START_GRACE_SECONDS`: grace window before checking whether a
  running worker Machine has stopped (default: `30`).

`GOOGLE_SHEETS_CREDENTIALS` should contain the contents of your Google Cloud
service account `keys.json` file as a single JSON string.

Note that `pipenv` automatically loads variables from `.env` into your local
environment. If you are not using `pipenv`, export them in your shell or set
them via `fly secrets set`.

### Legacy Empower Fallback

When `PLAID_CLIENT_ID` and `PLAID_SECRET` are not set, `scraper.py` falls back
to the legacy Empower flow, which uses:

```sh
ACCOUNT_USERNAME=<TODO>
PASSWORD=<TODO>
# Optional headless SMS auth or saved session path
SMS_CODE=<optional-one-time-code>
SMS_COMMAND=<optional-command-printing-code>
SESSION_FILE_PATH=.session.pkl
```


## Python Requirements

### `pipenv` and `pyenv`

As of the latest update, we recommend leveraging `pipenv` and `pyenv` to maintain a hermetic static for dependencies. The other options are left here only for reference as they are not maintained/tested often.

On Mac, make sure you have [Homebrew](https://brew.sh/) installed. You can install `pipenv` and `pyenv` with:

```sh
brew install pipenv
brew install pyenv
```

After installing, you navigate to the root of the project directory, and run:

```sh
pipenv install
```

This will install all the required dependencies as well as the appropriate Python version (using pyenv). You can then run:

```sh
pipenv run python scraper.py --types=all
```

To run the script with these installs, or you can jump into the installed Python environment at the shell bevel with:

```sh
pipenv shell
```

# Scripts

## Scrape Transactions and Accounts

Use `scraper.py` to retrieve data from Empower and write it to the configured
Google Sheet.

```sh
pipenv run python scraper.py --types=all
```

The `--types` option can be one of:

- `all`: scrape transactions and accounts.
- `transactions`: scrape only transactions.
- `accounts`: scrape only accounts.

In Plaid mode, accounts-only runs do not consume transaction cursors. A run
with failed institutions retains successful updates but reports a failure so
the missing institutions can be retried. Partial and accounts-only updates do
not advance the full-scrape freshness timestamp in `Settings!D5`.
If any account fetch fails, the previous complete account snapshot is retained.

The confirmed StarOne Toyota ACH sign error is corrected only for the account
and recurring amount configured in `PLAID_TOYOTA_DEBIT_SIGN_CORRECTIONS`, with
the exact `TOYOTA ACH RTL WEB` descriptor. The Toyota backfill recognizes older
Savings-labeled payments with a posting-date difference of up to three days,
so it preserves those rows when recovering a missing Checking payment.

Useful flags:

- `--dry_run`: retrieve and process data without updating Google Sheets.
- `--debug`: write local CSV snapshots such as `transactions.csv` and
  `accounts.csv`.

Example:

```sh
pipenv run python scraper.py --types='transactions' --dry_run --debug
```

### Check Empower Access Without Scraping

Use the session diagnostic before retrying after an Empower or Cloudflare
failure. It loads the configured session file, makes exactly one account API
request, does not attempt password login, and does not print account data:

```sh
pipenv run python scripts/check_empower_access.py
```

Exit codes distinguish the result:

- `0`: the saved session passed the API check.
- `1`: the check failed for another reason or the session file could not load.
- `2`: Empower returned a Cloudflare browser challenge; wait before retrying.
- `3`: the saved session is expired and must be refreshed with MFA.

Do not repeatedly run the diagnostic when it reports a challenge. Cloudflare
challenge responses are detected from the `cf-mitigated: challenge` header and
are not treated as ordinary expired sessions.

## Reapply Category Rules

Use `updater.py` when transaction data already exists in Google Sheets and you
want to reapply the category rules in `config.yaml` without scraping new data.
This is the safest way to validate category-map changes before writing them
back to the sheet.

```sh
pipenv run python updater.py --dry_run
```

In dry-run mode, the updater writes `transactions_updated.csv` locally and does
not update Google Sheets. After reviewing the output, run without `--dry_run` to
write the cleaned transactions back:

```sh
pipenv run python updater.py
```

Use `--debug` with a real update to also write `transactions_updated.csv`.

## Generate Interactive Spend Charts

Use `scripts/generate_spend_charts.py` to create an interactive Plotly HTML
profile of historical spend by category. The report includes a total rolling
spend trend, a stacked rolling category view, a 100% stacked rolling category
share view, and a monthly category heatmap. Categories are assigned with the
same rules in `config.yaml` used by `updater.py`; the chart script does not
maintain separate hard-coded plotting categories.

The safest local flow is to first generate a cleaned CSV without writing
changes back to Google Sheets:

```sh
pipenv run python updater.py --dry_run
```

This writes `transactions_updated.csv`, which the chart generator uses by
default:

```sh
pipenv run python scripts/generate_spend_charts.py
```

By default, the chart keeps the top 10 categories and groups the rest as
`Other` so hover labels stay usable. You can also pass another CSV path and tune
the rolling-average window or category display:

```sh
pipenv run python scripts/generate_spend_charts.py --input data/transactions.csv --window 31 --top-n-categories 12
```

The normalized share chart is based on rolling displayed spend, so it uses the
same smoothing and visual capping as the absolute rolling category chart. Days
with no displayed rolling spend are shown as gaps instead of a misleading
category mix.

For faster local memory iteration on the chart pipeline, use the benchmark
script. It runs in-process against a local cached export of the full Sheet
transaction list when available, and prints elapsed time and peak RSS as JSON:

```sh
pipenv run python scripts/benchmark_spend_chart.py --refresh-from-sheets
```

The first run can refresh `data/benchmark_transactions.csv` from Sheets. After
that, the benchmark reuses that cached export automatically. You can also point
it at another CSV and keep the output if you want to inspect the generated
HTML:

```sh
pipenv run python scripts/benchmark_spend_chart.py \
  --input /path/to/transactions.csv \
  --output /tmp/spend-profile.html
```

To compare memory across the compact report variants, run the 8-way sweep:

```sh
pipenv run python scripts/benchmark_spend_chart.py \
  --sweep-compact-matrix \
  --input data/benchmark_transactions.csv
```

For datasets with large one-off expenses, the chart applies an automatic
visual-only cap to unusually large daily category totals. The cap affects chart
scaling and rolling averages, while hover labels and outlier reports keep the
raw values available for review. You can override the automatic cap and write an
outlier CSV:

```sh
pipenv run python scripts/generate_spend_charts.py --cap-daily-spend 1000 --outlier-report outliers.csv
```

To read transactions directly from the configured Google Sheet, use Sheets mode:

```sh
pipenv run python scripts/generate_spend_charts.py --source sheets --output spend_profile.html
```

Useful flags:

- `--output`: HTML output path, defaulting to `spend_profile.html`.
- `--start-date` and `--end-date`: limit the chart to a date range.
- `--exclude-category`: omit a category; repeat the flag for multiple
  categories.
- `--top-n-categories`: keep the largest categories and group the rest as
  `Other`; defaults to `10`.
- `--cap-daily-spend`: override the automatic cap for displayed daily category
  spend before rolling averages, without changing raw spend values.
- `--no-auto-cap`: disable the automatic visual cap.
- `--outlier-report`: write a CSV of transactions on capped or statistically
  unusual high-spend days.
- `--skip-cleanup`: keep ignored categories/accounts in the chart for debugging.

## Publish Hosted Spend Report

Use `scripts/publish_spend_report.py` to generate both `spend_profile.html` and
`outliers.csv` into a directory for serving. On Fly, the web service stores
these files under `/data/reports` so they survive restarts.

```sh
REPORT_TOKEN=<secret> REPORT_BASE_URL=https://mint-scraper.fly.dev \
  pipenv run python scripts/publish_spend_report.py --source sheets --update-sheet
```

For local testing:

```sh
pipenv run python scripts/publish_spend_report.py \
  --source sheets \
  --output-dir /tmp/spend-report \
  --base-url http://localhost:8080 \
  --token test \
  --update-sheet
```

The publisher writes report status to `Settings!F1:G6`, including the latest
tokenized report URLs, generation timestamp, status, source, and error text.
If generation fails, it preserves the last successful report URLs when they are
already present in the sheet.
The `/generate` endpoint returns immediately and produces the full report. The
background job writes the sheet status when it finishes.

## Trigger Scraper From Sheets

Use `POST /scrape?token=<REPORT_TOKEN>` to kick off a background scraper run
against the live sheet. The endpoint checks `Settings!D5` first and skips the
run when the last successful scrape is still within the freshness window
(`15` minutes by default). When a scrape succeeds, the app writes a
machine-readable UTC timestamp into `Settings!D5` so both the endpoint and a
Sheets script can make the same freshness decision.

The scrape job reuses the existing scraper flow and the shared `REPORT_TOKEN`.
Completion-status writes are retried before the worker reports success. If
those retries fail, the worker exits with an error instead of silently losing
the completion result.
It is safe to invoke from a menu item or button in Google Sheets:

```javascript
function triggerScrape() {
  const token = PropertiesService.getScriptProperties().getProperty('REPORT_TOKEN');
  const url = 'https://mint-scraper.fly.dev/scrape?token=' + encodeURIComponent(token);
  const response = UrlFetchApp.fetch(url, { method: 'post', muteHttpExceptions: true });
  if (response.getResponseCode() >= 300) {
    throw new Error(response.getContentText());
  }
}
```

You can optionally read `Settings!D5` in Apps Script first and skip the
network call when the scrape is already fresh. The server still enforces the
freshness check and coordinates manual runs through durable Sheet-backed job
state dispatched to the one-shot `scraper` Fly Machine (`SCRAPER_MACHINE_ID`).
All web endpoints enforce HTTPS (`force_https = true` on port 80) and accept
authentication via `?token=<REPORT_TOKEN>` or the `X-Report-Token` header.

The Fly web service exposes:

- `GET /health`: unauthenticated health check.
- `POST /generate?token=<REPORT_TOKEN>`: enqueue report generation from Sheets
  and return `202` immediately.
- `GET /generate/status?token=<REPORT_TOKEN>`: poll the latest job state and
  result after enqueueing.
- `GET /reports/spend_profile.html?token=<REPORT_TOKEN>`: open the latest
  HTML report.
- `GET /reports/outliers.csv?token=<REPORT_TOKEN>`: download the latest
  outlier CSV.
- `POST /scrape?token=<REPORT_TOKEN>`: enqueue a scraper run when the last
  successful scrape is stale enough.
- `GET /scrape/status?token=<REPORT_TOKEN>`: poll the latest scrape job state.

When Empower returns a Cloudflare browser challenge, scrape status uses
`error_code: "empower_cloudflare_challenge"` and a concise retry-later message.
The scheduled `scraper` process has a `never` restart policy so one failed daily
run stops instead of retrying ten times; the next scheduled run remains
eligible to start normally.

Set Fly secrets before deploying:

```sh
fly secrets set REPORT_TOKEN=<secret> REPORT_BASE_URL=https://mint-scraper.fly.dev
fly deploy
```

Manual Plaid scrapes are dispatched to the existing stopped `scraper` Machine,
so the web machine is never kept running just to finish a background sync. The
web service needs an app-scoped Fly token to start that one Machine:

```sh
fly tokens create deploy --app mint-scraper --name mint-scraper-scrape-worker --json
# Store the returned token as FLY_API_TOKEN without printing it again.
fly secrets set --app mint-scraper FLY_API_TOKEN=<token>
```

`FLY_API_TOKEN` is a secret and must not be committed. The scraper Machine ID
is deployment configuration in `fly.toml`; update `SCRAPER_MACHINE_ID` if the
one-shot worker is ever recreated.

To trigger generation from Google Sheets, use the bound Apps Script in
`apps_script/`. It adds the **Mint Tools** menu and its sidebar includes report,
scrape, and Plaid controls.

```javascript
function generateSpendReport() {
  const token = PropertiesService.getScriptProperties().getProperty('REPORT_TOKEN');
  const url = 'https://mint-scraper.fly.dev/generate?token=' + encodeURIComponent(token);
  const response = UrlFetchApp.fetch(url, { method: 'post', muteHttpExceptions: true });
  if (response.getResponseCode() >= 300) {
    throw new Error(response.getContentText());
  }
}
```

### Deploying the bound Apps Script

The bound project is tracked with [clasp](https://developers.google.com/apps-script/guides/clasp).
Its project ID is stored in `.clasp.json`; it is an identifier, not a credential.
The deploy workflow only runs when `apps_script/` changes.

One-time setup from a machine signed into the Google account that owns the
spreadsheet:

```sh
npm install --global @google/clasp
clasp login
clasp status
```

Enable the Apps Script API for the Google account/project if prompted. Review
the output of `clasp status` before the first push; it should list only the
expected `Code.gs`, `Sidebar.html`, and `appsscript.json` files. Then add the
contents of `~/.clasprc.json` as the GitHub repository secret `CLASPRC_JSON`.
Never commit that file: it contains the authorization used to update the bound
script.

After adding the secret, run **Deploy Apps Script** manually once from GitHub
Actions. Later changes under `apps_script/` deploy automatically after they
land on `main`. Reload the spreadsheet after a deployment to load its newest
menu and sidebar.

## Generate Merchant Category Maps

Use `scripts/generate_keyword_map.py` to refresh category coverage from the
merchant list in `data/unique_merchants.csv`.

```sh
pipenv run python scripts/generate_keyword_map.py
```

The generator reads:

- `config.yaml`: the existing keyword category map.
- `data/unique_merchants.csv`: unique merchants to measure coverage against.
  The file may be a single-column CSV or include a `merchant` header.
- `data/merchant_category_overrides_2025_2026.yaml`: curated labels for known
  merchants that are not reliably handled by broad keywords.

It updates two sections in `config.yaml`:

- `MERCHANT_TO_CATEGORY_MAP`: reusable keyword-based rules.
- `EXACT_MERCHANT_TO_CATEGORY_MAP`: exact fallback rules for merchants still
  not covered by keywords.

After running the generator, review the `config.yaml` diff. Keywords should be
reusable merchant or category signals; one-off or artifact-like names should
stay in the exact map instead.

Recommended validation flow:

```sh
pipenv run python scripts/generate_keyword_map.py
pipenv run python updater.py --dry_run
pipenv run pytest
```

# Type Checking

For development purposes, you want to also install the dev dependencies by running `pipenv install -d`.

You should be able to type check by running:

```sh
pipenv run mypy .
```

# Unit Tests

You can run all unit tests with the command:
```sh
pipenv run pytest
```

# Formatting

You can run all formatting with the command:
```sh
pipenv run black .
```

# CI Checks

GitHub Actions runs formatting, linting, type checking, and tests. To run the
same local checks before pushing:

```sh
pipenv run black . --check
pipenv run flake8 . --count --select=E9,F63,F7,F82 --show-source --statistics
pipenv run flake8 . --count --max-complexity=10 --max-line-length=88 --statistics
pipenv run mypy .
pipenv run pytest --cov --cov-report=xml
```

# Deploy to fly.io

## Setup

The first thing you want to do is install `flyctl`. You can do this on Mac trivially if you have `brew` installed using:

```sh
brew install flyctl
```

## Deployment
We migrated our Heroku stack. We now leverage a custom-built Docker container
(Python 3.12 slim, running as non-root `appuser` with locked dependencies via
`pipenv install --system --deploy`) deployed to `fly.io`.

Deployment happens automatically via GitHub Actions on pushes to `main` (never
on pull requests) after CI checks pass, and waits for Fly.io rollout and
`/health` checks to succeed. `fly.toml` enforces HTTPS redirection on port 80
(`force_https = true`), checks `GET /health`, and uses `SIGTERM` with a `30s`
graceful shutdown window.

> Note: When upgrading an existing Fly deployment to the non-root `appuser`
> container, ensure any pre-existing `/data` volume directories previously
> created by `root` are writable by `appuser`.

### Wait, I need to deploy manually!

We recommend you build it remotely. This happens by default when simply running. You can install `flyctl` with `brew install flyctl`:

```sh
flyctl deploy --remote-only
```

### Testing Locally
You can build this container locally and run it:
```sh
docker build -t mint_scraper .
```

Once built, you can test locally by running the image. Note that it might fail due to binary incompatibitlies between the driver versions.
```sh
docker run --env-file=.env mint_scraper:latest python scraper.py --types=all
```

## Managing 2FA Session on Fly.io

The scraper relies on a persistent session file to bypass 2FA. If the session expires, you need to refresh it manually.

1.  **Run Locally:** Execute the scraper locally to complete the 2FA challenge. This generates a valid `.session.pkl` file in your directory.
2.  **Find VM:** Identify the Fly Machine attached to your volume:
    ```sh
    fly volumes list
    ```
    Copy the `ATTACHED VM` ID (e.g., `9080e52b`).
3.  **Sleep Machine:** Update the machine to run a sleep command so it stays alive for maintenance:
    ```sh
    fly machine update <VM_ID> --entrypoint /bin/sleep --command infinity
    ```
4.  **Start Machine:**
    ```sh
    fly machine start <VM_ID>
    ```
5.  **Upload Session:** Connect via SFTP and upload the new session file:
    ```sh
    fly sftp shell -s <VM_ID>
    >> put .session.pkl /data/.session.pkl
    >> exit
    ```
6.  **Restore:** Redeploy the app to reset the machine to its normal scraper command:
    ```sh
    fly deploy
    ```

## Debugging

If you're running into issues, you want to debug by ssh'ing into the machine. 

1. Download and install [Wireguard](https://www.wireguard.com/install/).
2. Run `flyctl wireguard create` and use the output config for a new tunnel in Wireguard. Activate this tunnel.
3. Run `flyctl ssh issue --agent` to populate a 24hr certificate in your local agent.
4. Run `flyctl ssh console --app mint-scraper`

For the last command, you can replace `mint-scraper` with the name of the app. This will connect to a running instance of `mint-scraper` using a basic shell. You can now debug to your heart's content.


# Version

3.0.0
# Plaid migration configuration

The deployed sync uses Plaid when `PLAID_CLIENT_ID` and `PLAID_SECRET` are set.
Set these Fly secrets along with `PLAID_ENV=production`, a strong
`PLAID_STATE_KEY`, `FLASK_SESSION_SECRET`, and
`PLAID_REDIRECT_URI=https://mint-scraper.fly.dev/plaid/oauth/redirect`.
Keep `GOOGLE_SHEETS_CREDENTIALS` and `REPORT_TOKEN` unchanged. `Plaid State`
is created as a hidden sheet and contains only encrypted state; do not copy its
contents into logs or issue reports. Link one institution, review its initial
90-day reconciliation, and approve it before it becomes part of daily sync.

## Debugging scrape failures

Read recent worker and web logs with `flyctl logs -a mint-scraper --no-tail`.
For a Plaid failure, find `Plaid item failed` for the Item ID, operation, and
`request_id`, then match that ID to `Plaid API failure` for the endpoint, HTTP
status, original Plaid error code/type, and redacted message. The request ID is
also useful when investigating through Plaid. Transport failures report their
exception class and redacted reason; invalid responses report the endpoint and
HTTP status without dumping the response body.

`Plaid scrape incomplete` reports whether transactions and accounts were written
before the run failed. `Scrape stage failed` includes a traceback and identifies
state loading, transaction reading, data writing, or state/status persistence.
In particular, `save_plaid_state_after_data_write` means the data write returned
successfully but saving its cursors failed. Manual job and dispatch failures
include `job_id`, which can be matched to `/scrape/status`. Successful Plaid
requests and stages do not emit logs at INFO level.

If Plaid reports `NO_ACCOUNTS` (`account_access_required` in scrape status), open
**Manage Plaid connections** from Sheets and choose **Reconnect account access**
for the affected connection. Select the original accounts when the bank asks
which accounts to share. The app verifies that they are accessible before
clearing the error. Then run the scraper again. Reconnecting keeps the existing
cursor and account mappings; if the bank returns different account identifiers,
the app leaves the error in place so the mappings can be reviewed.
