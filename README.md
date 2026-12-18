# Millet Mama marketing autopilot

Pilgrim AI Intern Challenge, Track 01. A small marketing operations app for a busy founder: plan, generate, approve and schedule posts that publish to real **Telegram** and **email** (Brevo) test destinations through their official APIs, with the browser closed. LinkedIn and Instagram are drafted, scheduled and tracked here and posted by hand. Design decisions, failure handling and gaps are in [BUILD_LOG.md](BUILD_LOG.md).

## For reviewers: the ten-minute test

1. Open the live app and sign in with the password from the portal's reviewer-access field.
2. **Today → New topic**: type your topic, pick a pillar, **Add topic**.
3. On the topic page, keep **Telegram** and **Email newsletter** ticked, press **Generate** (about 10 seconds).
4. For each draft: read the brand check and the exact preview, press **Approve this version**.
5. **Schedule**: the time box is pre-filled with ten minutes from now (India time). Press **Schedule** on both.
6. Close the browser. An external cron calls the server every minute; posts go out within about a minute of the time.
7. Check the destinations:
   - Telegram: the public test channel (link in the reviewer-access field) opens without an account at `t.me/s/<channel>`.
   - Email: add your address under **Settings → Newsletter test list** before step 5. Because the sending domain is a free `dpdns.org` name, the email may land in **spam**; Brevo's log in the app still shows it as delivered.
8. Back in the app: **Activity** shows each send with provider ids and links; **Performance** shows clicks, reactions and email delivery; **Calendar** shows the month.

To see failure handling: **Activity → Run the scheduler now** runs the same code as the cron. Revoking the Telegram token (we can do it with you in the interview) produces a clear "reconnect" failure on Telegram while email still sends.

## Run locally

```powershell
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
copy .env.example .env   # fill in values; LLM_PROVIDER=ollama uses a local model
.venv\Scripts\python -m uvicorn app.web:app --reload
```

Without `DATABASE_URL` it uses SQLite (`local.db`). Seed data from `data/` loads on start. Run tests with `.venv\Scripts\python -m pytest -q`.

The scheduler is just `POST /internal/tick` with header `X-Tick-Secret: <TICK_SECRET>`; locally, press **Run the scheduler now** on the Activity page.

## Deploy (all free tiers)

1. **Neon**: create a free Postgres project; copy the connection string into `DATABASE_URL`.
2. **Render**: New → Blueprint → this repo (`render.yaml`). Fill the `sync: false` variables. Set `PUBLIC_BASE_URL` to the Render URL.
3. **cron-job.org**: a job every minute, `POST https://<app>/internal/tick`, header `X-Tick-Secret: <TICK_SECRET>`.
4. **Telegram**: create a bot with @BotFather, make it an admin (post messages) of a public channel; set `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID=@channel`. Then **Settings → Register Telegram webhook**.
5. **Brevo**: authenticate the sending domain (Brevo code, DKIM ×2, DMARC), add the sender, create a restricted API key (transactional email, contacts, campaigns: all; account: read).
6. **Settings → Check connections** should show every channel as ok.

## Environment variables

See [.env.example](.env.example). Secrets live only in environment variables; nothing secret is in the repo or sent to the browser.

## API

Every page action is also a JSON endpoint (send `X-API-Key: <APP_PASSWORD>` or use the session cookie):

| Method | Path | What |
| --- | --- | --- |
| GET/POST | `/api/topics` | list / create topics |
| POST | `/api/topics/{id}/generate` | `{"channels": ["telegram","email"]}` |
| GET | `/api/posts/{id}` | post, current revision, brand check, delivery |
| POST | `/api/posts/{id}/revisions` | save an edit (new revision) |
| POST | `/api/posts/{id}/approve` | `{"revision_id": n}` |
| POST | `/api/posts/{id}/schedule` | `{"at": "2026-12-20T18:30"}` (IST) or `{"now": 1}` |
| POST | `/api/posts/{id}/cancel` | cancel a pending send |
| POST | `/api/deliveries/{id}/retry` · `/mark-live` · `/mark-posted` | recovery actions |
| GET | `/api/calendar?start=…&end=…` · `/api/performance` · `/api/alerts` | read models |
| POST | `/internal/tick` | the scheduler (secret header) |
