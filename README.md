# Exam Notice Monitor

Watches exam and admission portals, detects **newly added** notices, and posts them to a Telegram channel. It runs for ₹0/month on free tiers.

```
GitHub Actions (cron, 3x/day)
   │  python monitor.py
   ├─ per site: HTTP fetch ──(blocked / empty?)──► headless Chromium (Playwright)
   │              └─► CSS-selector extraction ─► normalise ─► fingerprint
   ├─ Supabase Postgres: INSERT … ON CONFLICT DO NOTHING  (returns only NEW rows)
   └─ Telegram Bot API: one batched message per site ─► mark notified_at
```

Optional second runner (Termux / home PC) for portals that only respond to Indian IPs.

## What's in the box

| File | Purpose |
|---|---|
| `monitor.py` | The whole agent: fetch, extract, dedup, alert, `--inspect`, `--dry-run` |
| `sites.yaml` | Your portals. **Every site ships disabled** until its selector is confirmed |
| `schema.sql` | Supabase tables (`notices`, `site_state`) |
| `.github/workflows/monitor-fast.yml` | 5-min cron for priority sites (`tier: fast`) |
| `.github/workflows/monitor.yml` | 30-min cron for all other sites (`tier: normal`) |
| `.github/workflows/keepalive.yml` | Best-effort guard against GitHub's 60-day inactivity pause |
| `requirements*.txt`, `.env.example` | Dependencies and secrets template |
| `tests/test_core.py` | Unit tests (`pytest`) |

> **Status.** The dedup, alert, baseline and flood-guard logic was tested end to end against mock Supabase and Telegram servers. The selectors in `sites.yaml` have **not** been tested against the live portals. That tuning is Step 6 and is the one part only you can do.

---

## Step 1. Supabase (database)

1. Go to [supabase.com](https://supabase.com) → **New project** (free plan). Pick the Mumbai/Singapore region. Save the database password somewhere safe.
2. Open **SQL Editor → New query**, paste all of `schema.sql`, click **Run**.
3. Go to **Project Settings → API** and copy:
   - **Project URL** → `SUPABASE_URL`
   - the **secret / service_role key** → `SUPABASE_SERVICE_KEY`

   The script accepts both the new `sb_secret_…` keys and the legacy `service_role` key (Project Settings → API Keys → *Legacy*). If you get HTTP 401 with one, try the other.

> The service key bypasses Row Level Security. It lives only in GitHub Secrets and your private `.env`, never in the repo and never in a student-facing app.

## Step 2. Telegram (alerts)

1. In Telegram, open **@BotFather** → `/newbot` → follow the prompts. Copy the token → `TELEGRAM_BOT_TOKEN`.
2. Create a **channel** for students (e.g. "NHEC Exam Updates"). Add your bot as an **administrator** with *Post messages* permission.
3. Get the chat id → `TELEGRAM_CHAT_ID`:
   - **Public channel:** use `@your_channel_username`.
   - **Private channel:** post any message in it, then open
     `https://api.telegram.org/bot<TOKEN>/getUpdates` and copy the `"chat":{"id":-100…}` value.
4. Get your **personal** chat id for failure alerts → `TELEGRAM_ADMIN_CHAT_ID`: send `/start` to your bot, reload `getUpdates`, and copy `message.from.id`. Keeping this separate stops error messages from reaching students.

> **WhatsApp.** The WhatsApp Cloud API needs pre-approved templates for business-initiated messages and is not reliably free. Simplest approach: students join the Telegram channel, and you forward important notices to your WhatsApp community manually.

## Step 3. Push the project to GitHub

```bash
cd exam-monitor
git init && git add . && git commit -m "exam monitor"
# create an empty repo on github.com (e.g. exam-monitor), then:
git remote add origin https://github.com/<you>/exam-monitor.git
git branch -M main && git push -u origin main
```

- **Public repo:** unlimited Actions minutes. Nobody can see your secrets, only `sites.yaml` and the code.
- **Private repo:** 2,000 free minutes/month. At 3 runs/day × ~5 min you use about 450.

Then **Settings → Secrets and variables → Actions → New repository secret** and add all five:
`SUPABASE_URL`, `SUPABASE_SERVICE_KEY`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `TELEGRAM_ADMIN_CHAT_ID`.

## Step 4. Local setup (for tuning selectors)

```bash
python -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
playwright install chromium
cp .env.example .env        # fill in values
set -a; source .env; set +a
python -m pytest -q         # 9 tests should pass
python monitor.py --test-telegram    # you should get a message in both chats
```

## Step 5. Confirm each portal can be fetched from GitHub's network

Indian government portals are sometimes slow or restrictive toward foreign datacenter IPs. Test this from the real runner first:

1. GitHub → **Actions → monitor → Run workflow**, tick **Dry run**, and set `only` to a site id once you have one enabled (Step 6).
2. Read the log. A site that says `blocked/challenge` or `timed out` from Actions is a candidate for the **India runner** (Step 9).

## Step 6. Tune `sites.yaml` (one site at a time)

For each portal:

```bash
# 1. Ask the script to suggest selectors
python monitor.py --inspect https://cetcell.mahacet.org/notices/
python monitor.py --inspect https://jeemain.nta.nic.in/ --browser     # for JS-rendered pages
```

Output looks like:

```
item: "div.notices > ul > li > a"   (24 links)
    e.g. MHT-CET 2027 Schedule Released
```

```yaml
# 2. Paste it into sites.yaml and enable the site
  - id: cetcell
    enabled: true
    item: "div.notices > ul > li > a"
    min_items: 5
```

```bash
# 3. Verify titles and links look right (no DB, no Telegram)
python monitor.py --dry-run --only cetcell
```

If `--inspect` finds nothing useful, open the page in Chrome, press F12, right-click the first notice → **Inspect**, and write the selector yourself. Also check **Network → Fetch/XHR**: if the notices come from a JSON URL, tell me the URL and I'll add a JSON mode, which is more stable than scraping.

### `sites.yaml` field reference

| Field | Meaning |
|---|---|
| `id` | Short slug. **Never rename later**: it's part of the dedup key |
| `mode` | `auto` (HTTP, then browser), `static` (HTTP only), `browser` (skip HTTP) |
| `item` | CSS selector for each notice (an `<a>`, or a wrapper holding one `<a>`) |
| `title` | Optional selector inside `item` for the title text |
| `wait_for` | Selector the browser must see before reading the page (JS-rendered lists) |
| `min_items` | Sanity floor. Fewer items means a parse failure and **nothing is stored or alerted** |
| `exclude` | Regex; matching titles are ignored |
| `tags` | `{tag: regex}` routing for shared pages. Notices matching no tag are dropped |
| `verify_ssl` | `false` for portals with broken certificate chains |
| `runner` | `cloud` (default) or `india` |
| `tier` | `fast` (5-min cron) or `normal` (default, 30-min cron) |

**Tip for shared pages:** MHT CET and B.Sc Nursing CET are the same URL, so they are one site (`cetcell`) with two tags. Delete the `tags` block to receive every CET Cell notice.

## Step 7. First real run

1. Enable the sites you've tuned, commit, and push.
2. **Actions → monitor → Run workflow** (dry run **off**).
3. **Run 1 is a silent baseline.** Every notice currently on each page is stored as already-notified, so students aren't flooded with old items.
4. Prove the pipeline end to end: in Supabase **Table Editor → notices**, delete one row for a site, then run the workflow again. You should get **exactly one** alert for that notice. Run it a third time and you should get none.

From here the cron schedules take over (`*/5 * * * *` for `tier: fast`, `2,32 * * * *` for `tier: normal`).

## Step 8. Daily operation

| I want to… | Do this |
|---|---|
| Change how often it runs | Edit `cron` in `monitor-fast.yml` (`tier: fast`) or `monitor.yml` (`tier: normal`). High-frequency crons are practical on a public repo; a private repo will exceed 2,000 min/month |
| Add a portal | Add an entry to `sites.yaml` (Step 6), push |
| Pause one portal | `enabled: false` |
| Re-baseline a portal (after a redesign) | SQL: `delete from notices where site_id='cetcell'; delete from site_state where site_id='cetcell';` then run once |
| Re-send one notice | Delete its row in `notices` and re-run |
| Check health | `select site_id, last_ok_at, last_count, consecutive_failures, last_error from site_state order by consecutive_failures desc;` |
| See unsent alerts | `select * from notices where notified_at is null;` (they retry on the next run) |

**What alerts you automatically (to `TELEGRAM_ADMIN_CHAT_ID`):**
- A portal fails **3 runs in a row** (blocked, selector broken, timeout). You get one message, not one per run.
- **Flood guard:** more than 15 "new" items in a single run (default; set env `FLOOD_LIMIT`) usually means a redesign changed every URL. Those are held back from the student channel and sent to you with a sample.

## Step 9. Optional: Indian-IP runner (Termux or a home PC)

Use this only for sites that fail from GitHub's network.

1. In `sites.yaml`, set `runner: india` and `mode: static` on those sites. This runner has **no browser tier**, because Chromium doesn't run reliably on Termux.
2. On the device:
   ```bash
   pkg install python git
   git clone https://github.com/<you>/exam-monitor.git && cd exam-monitor
   pip install -r requirements-termux.txt
   cp .env.example .env     # fill in the same values
   ```
3. Cron (you already use cronie):
   ```
   30 8,14,20 * * * cd ~/exam-monitor && set -a && . ./.env && set +a && RUNNER=india python monitor.py >> run.log 2>&1
   ```
   Run `termux-wake-lock` so Android doesn't kill the job, and keep the phone's timezone on IST.

Both runners share the same Supabase database. The fingerprint is unique, so a notice is never alerted twice even if both runners see it.

## Troubleshooting

| Symptom | Likely cause / fix |
|---|---|
| `Missing environment variable` | A secret is missing or misspelled (Step 3) |
| `blocked/challenge (HTTP 403)` | WAF is blocking the datacenter IP. Try `mode: browser`; if it persists, use the India runner or find an RSS/JSON source |
| `challenge page did not clear` | Interactive challenge (CAPTCHA). Don't fight it. Move the site to the India runner or an alternate source |
| `parse sanity check failed: 0 items` | Selector wrong, or the list renders late. Re-run `--inspect --browser`, add `wait_for` |
| `SSL: CERTIFICATE_VERIFY_FAILED` | Set `verify_ssl: false` for that site |
| HTTP 401 from Supabase | Wrong key type. Try the legacy `service_role` key (Step 1) |
| Telegram `400 chat not found` | Bot isn't an admin of the channel, or the chat id is wrong |
| Telegram `400 can't parse entities` | Should not happen (titles are escaped and split). If it does, open an issue with the offending title |
| Same notice alerted twice | It shouldn't be possible via `fingerprint unique`. Check you haven't changed a site `id`, which re-baselines it |
| Scheduled runs stopped | Public repos pause schedules after 60 days of inactivity. Click **Enable workflow** in the Actions tab |
| Supabase "project paused" | Free projects pause after about a week with no activity. Daily runs prevent this, but un-pause it in the dashboard if you stopped the monitor for a while |

## Good-citizen notes

- 3 requests/day per portal is gentle. Keep it that way, and don't poll every minute.
- Don't use CAPTCHA-solving or aggressive anti-bot evasion. If a site actively refuses automation, use an official alternative (RSS, email alerts, the agency's own Telegram/X) instead.
- Alerts link back to the official notice; students should always verify on the official site.
