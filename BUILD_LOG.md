# BUILD_LOG: Millet Mama marketing autopilot

Pilgrim AI Intern Challenge, Track 01. Built by Piyush Das with Claude (implementation) and Codex (independent acceptance testing). This log is honest about what works, what doesn't, and where the AI was wrong.

## 1. The problem, and who it's for

Priya runs a six-person millet snack company. She is the bottleneck for marketing: posts happen at midnight when she remembers, Instagram went quiet for three weeks, LinkedIn has 11 posts, and 2,300 email subscribers haven't heard from the brand since Diwali. She has a few minutes a day, a part-time designer, and under ₹5,000 a month.

What she needs is not "AI that writes posts". It is a system that:

- shows the week and month at a glance and tells her what is short of her own goals (4 Instagram, 3 LinkedIn a week, a newsletter every two weeks);
- turns a one-line idea into channel-shaped drafts in her brand voice, using only facts she can stand behind;
- lets her approve the exact text in a click, or lets boring, safe posts go out on their own;
- publishes on time when nobody is online, never twice, and never anything that breaks the "never say" rules;
- tells her plainly what went out, what failed and why, and what did well.

## 2. How it works

```
             ┌──────────────── Render (free web service) ────────────────┐
 Browser ───►│ FastAPI app                                                │
 (Priya /    │  pages + JSON API ─► services (topics, drafts, approve,   │
  reviewer)  │                       schedule, cancel, retry)            │
             │        │                    │                             │
             │        ▼                    ▼                             │
             │   brand.check  ◄──── llm.generate ──► Gemini API (free)   │
             │   (hard rules,            (Ollama locally)                │
             │    facts, format)                                         │
             │        │                                                  │
             │        ▼                                                  │
             │  Postgres (Neon free): topics, posts, revisions,          │
             │  deliveries, attempts, alerts, metrics, clicks            │
             │        ▲                                                  │
             │        │ claim due rows (conditional UPDATE)              │
             │  dispatcher.tick ◄── POST /internal/tick ◄── cron-job.org │
             │        │                  (every minute, secret header)   │
             └────────┼──────────────────────────────────────────────────┘
                      ├──► Telegram Bot API  (channel post)
                      ├──► Brevo API          (newsletter email)
                      └──► Discord API        (third channel, bot in a test server)
 Telegram webhook ──► /webhooks/telegram/<secret>  (channel posts, reaction counts)
 Post readers ──────► /r/<code> tracked link ──► demo shop (click counted)
```

Data model: `Topic → Post` (one per channel) `→ Revision` (every AI draft and every human edit). `Post.approved_revision_id` pins the exact text approved. `Delivery` is the scheduled send of that revision; each provider call is an `Attempt`. `Alert`, `MetricSnapshot`, `LinkClick` and `ChannelState` feed the founder's screens.

## 3. Key decisions

| Decision | Chosen | Considered | Why |
| --- | --- | --- | --- |
| Real channels | **Telegram + Email (Brevo)**, plus **Discord** as a third live channel | Telegram + Discord, Telegram + LinkedIn, Telegram + Instagram | Email serves two company goals (newsletter, repeat purchase). Telegram stands in for the 900-member WhatsApp community; the brand guide treats them as one channel. |
| LinkedIn / Instagram | **Drafted, scheduled and tracked here; Priya posts them** | Publish by API | Checked live on 19 Dec: LinkedIn Page posting and post metrics need the Community Management API, which LinkedIn only grants to registered businesses after review. Instagram needs a Meta app and an image pipeline. Drafting them still removes most of her work and keeps the goal tracker honest. |
| Email provider | **Brevo** | Resend | Resend rejected the free `dpdns.org` domain ("We don't allow free public domains"). Brevo authenticated `news.milletmama.dpdns.org` (Brevo code, two DKIM records, DMARC). |
| Domain | `milletmama.dpdns.org` (DigitalPlat, free) | Paid domain | Project must stay free. Cost: deliverability (see section 6). |
| Backend | **Python FastAPI + SQLAlchemy** | Cloudflare Workers + D1 (TypeScript) | Workers had better free-tier uptime, but I must explain and change this code in the interview, and Python is my language. |
| Scheduler | **External cron (cron-job.org) calls a secret-protected `/internal/tick` every minute** | In-process scheduler, GitHub Actions cron, Upstash QStash | An in-process timer dies when the free host sleeps. GitHub Actions cron can be 10–30 minutes late. The minute ping also keeps the free Render instance awake. The database, not the cron, holds the schedule, so a missed ping only delays a send. |
| Database | **Neon Postgres (free)**; SQLite locally | Supabase | Supabase free projects pause after inactivity; reviewers may come back weeks later. |
| Draft writer | **Gemini (free tier) in production, local Gemma via Ollama for development** | Claude API | Keeps the project free and saves the free quota for real use. |
| Approval | **Approval binds to one exact revision.** Editing an approved or scheduled post creates a new revision, clears the approval and cancels the pending send. | Approve the post as a whole | Prevents approving one text and publishing another (ACCEPTANCE A05). |
| Low-risk automation | **Autopilot (off by default)**: approves and schedules only fresh AI drafts in Millet 101 / Snack moments (never stories or offers), with no numbers, prices, offers, placeholders or customer content, zero brand warnings, AI risk "low". Never for newsletters, LinkedIn or Instagram. | AI risk score alone; approved templates | Every condition is a rule a person can read and test. The publish-time brand check still runs. |
| Timezone | Stored in UTC, shown and entered in Asia/Kolkata | Browser timezone | One unambiguous business timezone for a Pune company. |

## 4. Publishing, failures, retries and duplicates

The dispatcher runs every minute and does, in order:

1. **Late sends**: anything more than 30 minutes overdue (the scheduler was down) is held as *Missed* with an alert, not fired late.
2. **Crash recovery**: a delivery stuck in *Publishing* past its 2-minute lease, with an attempt recorded as in flight, means the worker died mid-call. It is treated as *ambiguous* (below), never blindly re-sent.
3. **Claim**: due deliveries move to *Publishing* with a conditional `UPDATE` that repeats the full "due" condition (scheduled and its time has come, or waiting to retry and the retry time has come). Only one tick can win the row, so overlapping ticks cannot double-send, and a tick holding a stale list cannot jump a rate-limit wait (found by Codex's independent QA).
4. **Guard**: the delivery must still point at the approved revision, and the rendered text (with the real tracked link) must pass the brand checker again. Otherwise *Blocked*, with an alert, and no provider call.
5. **Attempt record**: written and committed before the provider call.
6. **Outcome**:

| Provider answer | What happens |
| --- | --- |
| Success | *Published*, with the provider's message id and link. Alerts resolve. |
| Rate limited (429) | Wait the provider's `retry_after`, then retry. |
| Never reached the provider (connect error); for Discord and email also a 5xx (both are safe to repeat, see below) | Retry with backoff 1, 2, 4, 8 minutes, up to 5 attempts, then *Failed* with an alert. |
| Token rejected (401) / bot lost rights (403) / channel missing | *Failed*, channel marked as needing reconnection, clear action in the alert. No retry loop against a dead token. After reconnecting, Priya presses **Retry**. |
| Content rejected (400) | *Failed*: "edit the post and approve again". |
| **Ambiguous** (timeout after the request was sent, any Telegram 5xx including a gateway 502/503, worker crash) | **Never blindly re-sent.** Telegram: matched against `channel_post` updates from our webhook; if found, *Published*; otherwise *Check needed* with "It is live" / "Retry" buttons. Discord: re-sent with the same `nonce` + `enforce_nonce` inside Discord's dedupe window; after it, channel history is read first. Email: every message is tagged with the delivery key; a retry reads Brevo's event log and skips recipients already accepted; if the log can't be read, *Check needed*. |

Failures on one channel never affect the other: each channel is its own delivery.

**Who finds out.** Every failure, held send and missed slot raises an alert on the Overview and Activity pages, and, if `ALERT_EMAIL` is set, an email to the founder right after the scheduler run, so it is noticed even when nobody has the app open. The same email reminds her when a LinkedIn or Instagram post is due to be posted by hand. Alert emails are best effort and sent after the run commits, so they can never block or undo a publish. (If Brevo itself is the broken part, the alert stays in the app only.)

## 5. Cases handled (and tested)

`tests/` has 110 automated tests. The mapping to `coordination/ACCEPTANCE.md`:

- **P01 / A09**: schedule both channels ten minutes ahead, nothing sends early, both publish once on time, a second tick does not resend; a double claim is impossible.
- **P03 / A10 / A11**: revoked Telegram token fails visibly with a reconnect action while Discord publishes; rate limit retries; transient errors give up after 5 attempts; after reconnect, Retry sends exactly one post.
- **A12**: Telegram timeout is held, then auto-reconciled from the webhook; connect errors retry safely; Discord timeout re-sent with the same nonce creates one message; after the window, history is read and no third POST is made; worker crash mid-send is held; email partial failure resumes without duplicates; unreadable email log holds the send.
- **A13**: permanent rejection stops and does not leak the token.
- **A04 / A05 / A20**: unapproved posts can't be scheduled; editing after scheduling cancels and needs re-approval; cancel races a running send safely; cancelled posts never send.
- **A08**: past times are rejected with the time shown in IST; late jobs are held.
- **A14 / V01–V06**: health claims (including "keeps blood sugar in check", "good for digestion"), weight loss ("drop a kilo"), sugar-free (all three sweetened SKUs and the "no refined sugar so basically sugar-free" paraphrase), customer content without written permission, competitor names, "baked" for puffed/roasted products, "no maida" where undocumented, protein claims, unsourced prices / offers / years, and `[[confirm: …]]` placeholders all block publishing, both on AI drafts and on human edits, and again at send time.
- **V07–V11**: style warnings (avoid-list words, ALL CAPS, >2 emojis, >5 hashtags), newsletter subject under 50 characters, LinkedIn 120–250 words in first person, Instagram 3–5 hashtags, no Hinglish outside Instagram/Telegram, Telegram once a week (warns, with an explicit override so the reviewer's test is never blocked by our own earlier test posts).
- **A16**: "not measured" shows as a dash, never as zero; link-preview crawlers are not counted as clicks.
- **A18**: empty and duplicate topics are rejected with a reason; an AI failure keeps the topic and says what to do.
- **A19**: pillar mix uses largest-remainder rounding so uneven months don't lose posts; suggestions come from the pillars furthest below target.

Cases we found ourselves: the brand guide's one-Telegram-post-a-week rule would have blocked Pilgrim's own test after our test posts (now a warning with override); Telegram's and Discord's link previews would have fetched our tracked links and inflated clicks (previews disabled, crawler user agents ignored); a "Send now" scheduled in the same second as the tick.

## 5a. Pilgrim's ten-minute test, run on production (19 Dec 2026)

Run against the deployed app (Render + Neon + cron-job.org), not a local copy.

| Step | Time (IST) | Evidence |
|---|---|---|
| New topic "A crunchy desk snack for the afternoon" (Snack moments, Masala Jowar Puffs) | 17:43 | Topic 31 |
| Drafts generated by Gemini for Telegram, Email, Instagram | 17:44 | All three pass the brand check; "puffed not fried" is from `products.csv` |
| Telegram and Email approved (exact version 1) and scheduled for 17:54 | 17:44 | Calendar shows both at 17:54 |
| Browser closed on the app; nothing open but the public channel | 17:45 | Only the server and the every-minute cron were running |
| Telegram published | 17:54:13 | 1 attempt, message 2, https://t.me/milletmama_test/2 (public at https://t.me/s/milletmama_test) |
| Newsletter published | 17:54:13 | 1 attempt, Brevo message id `<202612191224.90795573746@smtp-relay.mailin.fr>`; Brevo event log for the delivery tag: requested 1, delivered 1, bounces 0 |

Second production run (19 Dec, 23:31 IST): a new topic for Email + Discord, approved and scheduled for 23:41 with no browser on the app. Both published at 23:41:09 on the first attempt; Discord holds one copy and Brevo's log shows the newsletter accepted once. A third run fired 8 scheduler requests at the same second as a due Discord post: 5 reached the app, exactly one claimed the post (the others returned `claimed: 0`), and Discord holds one copy. The other 3 were dropped by the free host's proxy before reaching the app.

Discord, live (19 Dec): a post went through the normal path (topic → draft → approve → schedule → scheduler) to the test server's #general on the first attempt. The duplicate guard was then checked against the real API: sending the same delivery twice with the same `nonce` and `enforce_nonce` returned the same message id, and the channel holds one copy.

## 6. What didn't work, and where I corrected the AI

- **LinkedIn**: the first plan treated LinkedIn as a possible starting channel. Checked live on 19 Dec in the developer portal: Page posting and post metrics require the Community Management API, which needs a registered legal business and a review. Fictional Millet Mama can't honestly pass that. LinkedIn became a drafted channel.
- **Resend refused the free domain**: switched to Brevo, which authenticated it.
- **Free domain → spam folder**: the first real newsletter was *delivered* (Brevo log: requested 1, delivered 1) but landed in Gmail spam: brand-new domain, free public suffix, shared IPs, and links that pointed at `localhost` from a local run. Reviewers are told to check spam. The real fix is a paid domain with some sending history.
- **The model was wrong about facts**: a real draft called Millet Namkeen Mix "no maida"; the data only says that about Ragi Chips and Ragi Choco Cookies. Added a rule that blocks it. The AI's own "risk: low" label also said "no prices" on a draft that had a price, which is why the label is only one of several autopilot conditions, never the decider.
- **The model invents stories**: a quality pass on the founder-story topics (T14 "The batch we threw away", T19 "Our first 100 orders…") produced fluent posts about things that never happened ("we almost threw it out… we didn't discard it", invented moisture and temperature checks), labelled "low" risk. Story pillars (Founder journey, Behind the scenes) now get a stricter prompt (write the reflection, don't invent events; at most one `[[confirm: …]]` placeholder), are always at least medium risk whatever the model says, and are never eligible for autopilot.
- **Discord links**: Create Message responses don't include the server id, so the first live post's link fell back to `@me` and didn't open. The adapter now looks the server up once and caches it.
- **Unsubscribe by link scanner**: the unsubscribe link acted on a plain GET, and Gmail and corporate scanners open links in emails on their own, so readers could be unsubscribed without clicking. The link now opens a confirm page; the button (POST) or the mail app's one-click `List-Unsubscribe-Post` does it.
- **Tick secret typo**: the cron got 403 on every tick because the secret stored for Render and the one in the cron header differed by the case of one letter. `/healthz` now shows the last tick, which is how it was spotted.
- **Retired model**: `gemini-2.5-flash` now returns 404 "no longer available to new users", and `gemini-flash-latest` returned 503 under load. Default is now `gemini-3.5-flash-lite` with a fallback chain.
- **Bugs caught by tests**: editing a just-scheduled post didn't cancel it (the new delivery wasn't linked back to its post in memory); the brand checker missed "keeps your blood sugar in check" and accepted ₹149 for the cookies because it was another product's price.
- **Bug caught by watching logs**: generation ran inside an async handler and blocked the whole server, including the scheduler tick, for the length of a model call. Moved to a worker thread.
- **Telegram account restriction**: the first Telegram account could not create bots ("you cannot create new bots at this time", Telegram's spam limit). The bot and channel were created on a second account.
- **Deployment slips**: the first Render deploy ran with no environment variables (the paste hadn't saved), so the app fell back to a temporary database and rejected every password; then cron-job.org got 403 for every tick because Render's `TICK_SECRET` didn't match. `/healthz` now reports the last tick time (`scheduler: running`/`idle`), so both are visible at a glance.
- **UI**: the first design read as generic and machine-made; it was redone twice (sidebar layout, then a plainer espresso and brown theme with fewer elements) after the founder's feedback.
- **Brevo idempotency**: the docs show an `IdempotencyKey` header only as an example, with no promised behaviour, so the app does not rely on it; it reconciles from Brevo's event log instead.

## 7. What's missing or fragile, and what I'd do next

- **Deliverability**: free domain means spam folder for new recipients. Next: a paid domain, a branded link domain, a few weeks of low-volume sending.
- **LinkedIn / Instagram by API**: apply for LinkedIn Community Management (real business) and set up a Meta app with an image step; the drafting, approval and calendar are already in place.
- **Images**: Instagram drafts come with a one-line brief for the designer, not an image.
- **Single shared login**: fine for a founder and reviewers; real use needs per-user accounts and an audit of who approved what (approvals already record founder vs autopilot).
- **Schema changes** use `create_all`; a real deployment would add Alembic migrations.
- **Telegram metrics** are reaction counts only; the Bot API has no view counts.
- **Free hosting**: Render's free instance can cold-start if the cron stops; the database keeps the schedule, so the cost is lateness, and sends more than 30 minutes late are held rather than fired.

## 8. Rough running cost

| Item | Cost |
| --- | --- |
| Render web service (free) | ₹0 |
| Neon Postgres (free) | ₹0 |
| cron-job.org | ₹0 |
| Brevo (free: 300 emails/day) | ₹0 at test volume; the real 2,300-person list fortnightly fits in the free daily limit if split over 8 days, or about ₹800–1,500/month on a starter plan |
| Gemini (free tier) | ₹0; on paid pricing, about ₹0.05–0.2 per draft, so under ₹50/month for ~100 drafts |
| Domain (DigitalPlat free) | ₹0; a real `.in`/`.com` is about ₹150–900/year |
| **Total** | **₹0 for the demo**; well under the ₹5,000/month budget in real use |
