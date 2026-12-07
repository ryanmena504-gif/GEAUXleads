# What to set in Render after this update

The site refuses every lead, draft, research call, and send until `APP_PASSWORD` is set. That is on purpose. `/api/health` still answers, so a lock is not a crash.

## Public intake and walkthroughs

On **API service `srv-db2a3qnlot8c73eeufp0`**, set:

| Env var | Value or purpose |
| --- | --- |
| `PUBLIC_APP_URL` | Customer-facing frontend origin, e.g. `https://geauxleads-1.onrender.com`. The static site must rewrite `/start/*` to `/index.html` just like the other React routes. |
| `PUBLIC_BACKEND_URL` | Existing API origin, e.g. `https://geauxleads.onrender.com`; used for photo and calendar links. |
| `MONGO_URL`, `DB_NAME` | Existing MongoDB credentials and database. Use a replica set (including Atlas) or sharded cluster supporting multi-document transactions, and grant database read/write and index creation. Intake uses dedicated collections and a GridFS bucket in this database. |
| `INTAKE_API_KEY` | New random secret for the ops bot. Send as `X-API-Key` on `GET /api/intake/recent?since=2026-12-01T00%3A00%3A00Z`. Use a timezone-bearing ISO timestamp; results include submissions updated since that time, including reschedules. |
| `INTAKE_SOURCE_SECRET` | Separate random secret for the website and inbound email integrations. It only authorizes intake registration. |
| `AIRTABLE_API_KEY` | Existing Airtable token with record read/write and `schema.bases:read` on `appuyAHSSzJrPWlec`. No schema write scope is needed. If unset, Airtable sync is skipped and sends fail closed because suppression cannot be checked. |
| `OWNER_ALERT_PHONE` | Optional Ryan notification destination. Falls back to `OWNER_PHONE`, `LEAD_NOTIFICATION_PHONE`, then `MISSED_CALL_NOTIFY_NUMBER`, not the shop number. |
| `GMAIL_APP_PASSWORD` | Existing Gmail credential, required only to deliver invitations to email-only contacts or through the cold email reply channel. |
| `RYAN_CALENDAR_ICS_URL` | Optional existing calendar feed. Non-recurring busy events are excluded; use blocked dates in Settings for recurring holds that aren't expanded in the feed. |

Keep the existing Twilio account credentials and shop sender (`TWILIO_FROM_NUMBER`
or `MISSED_CALL_FROM_NUMBER`, +1 504-230-0550). The API checks the existing
DNC/STOP rules and the base's **Suppression List** before sending. It recognizes
existing phone/email fields (e.g. Phone, Contact phone, Email, Contact email) or
shared identifier fields (e.g. Destination or Suppression key) and fails closed
if it cannot resolve the applicable channel. The manual action refuses outside
texting hours. Automatic intake notifications wait for the next allowed window.

### Connect the website form and the cold email reply feed

These sources live outside this repo. In the existing website form processor and
the existing inbound **positive reply** automation, register each lead server to
server with `POST /api/intake/sources`, header
`X-Intake-Source-Secret: <INTAKE_SOURCE_SECRET>`, and this JSON shape:

```json
{
  "source": "web_form",
  "source_id": "unique-stable-id-from-your-source",
  "airtable_id": "recXXXXXXXXXXXXXX",
  "name": "Customer name",
  "phone": "+15045550123",
  "email": "customer@example.com"
}
```

Use `cold_email_reply` for replies. Send the Airtable record ID if the lead already
exists, otherwise omit it. At least one contact channel is required. Keep the
secret on the server; never place it in website JavaScript. Retries with the same
source/ID (or Airtable record) reuse the same invitation; the response accepts
registration, not delivery. The app sends the link through Twilio or Gmail as
appropriate. No Make scenarios are changed by deploying this repo.

Use **Settings → Manage walkthrough availability** to edit Chicago-time weekly
windows and block whole dates. Existing lock-in bookings, confirmed intake
slots, and calendar busy blocks are excluded. MongoDB holds the authoritative
intake answer, photo and Job records. Airtable sync uses only existing writable
fields and existing select choices. If the two new lead statuses are not already
valid Airtable choices, they remain exact in MongoDB and are included in Leads
Notes without changing the Airtable schema. Where the table already has a
Photos or Project Photos attachment field, new attachments also populate it
without replacing existing ones. Treat intake and photo URLs as
private links. For delivery troubleshooting, inspect `intake_delivery` task
states; provider failures are logged by type, not retried automatically.

Do these in order. You can do steps 1–3 before you merge, which avoids a locked morning.

## 1. Put a password on the API

1. Open [dashboard.render.com](https://dashboard.render.com).
2. Open the **API** service. It is the one whose address is `https://geauxleads.onrender.com`. It is not the website service.
3. Click **Environment** in the left menu.
4. Click **Add Environment Variable**.
5. Name: `APP_PASSWORD`
6. Value: a password you make up. Use a long one, and write it down somewhere only you have. This is the password the phone will ask for.
7. Click **Save Changes**. Render will redeploy the API. Wait until the deploy is live.

## 2. Set the morning-job secret on the same API

1. Still in that API service, **Environment**.
2. If `WEBHOOK_CRON_SECRET` is already there, leave the value alone and copy it somewhere temporary. You will paste it onto the cron job in step 6.
3. If it is missing, add it. Name: `WEBHOOK_CRON_SECRET`. Value: a second long random string, different from the password. Save.

## 3. Confirm the public address

On the same Environment page, `PUBLIC_BACKEND_URL` should be:

`https://geauxleads.onrender.com`

No `/api` on the end, no trailing slash required. If it is missing, add it and save.

## 4. Merge, then sign in on the phone

1. Merge the pull request. Wait until the API deploy finishes.
2. Open the website.
3. Type the same `APP_PASSWORD`. The phone remembers it.
4. If the page lists the Render steps instead of a password box, step 1 did not land. Add `APP_PASSWORD` and wait for the redeploy. You are not locked out of the server. The site is waiting for that variable.

Signing out is in Settings: **Sign out of this phone**.

## 5. Check the API plan

1. On the API service, open **Settings**.
2. Look at the instance type.
3. If it says **Free**, change it to the smallest always-on plan (Starter, about $7 a month). Free goes to sleep after 15 quiet minutes, and it blocks the port the one-press Gmail send uses.
4. If it already says Starter or anything larger, leave it.

The website (static site) can stay on the free static plan.

## 6. Create the morning research job

The job runs once a day at 13:00 UTC (7:00 AM Central in winter, 8:00 AM Central in summer). The script runs whenever the cron fires. It first files up to 12 new high-fit New Orleans permits and City Planning cases from the free city feed (`PUBLIC_INTAKE_DAILY_CAP`, default 12; set `PUBLIC_INTAKE_ENABLED=false` to pause that pull). Then it researches at most 10 leads. It does not send email or text. A failed paid lookup is not retried, and a failed permit pull does not cancel research.

Render → **New** → **Cron Job**:

1. Connect this repo and use the `main` branch after the merge.
2. Name: `geauxleads-morning-research`
3. Runtime: Python
4. Build command: `python --version`
5. Start command: `python backend/scripts/morning_enrichment.py`
6. Schedule: `0 13 * * *`
7. Instance: the smallest one. Render's minimum for a cron job is about $1 a month.
8. Environment variables, same values as the API:
   - `APP_PASSWORD`
   - `WEBHOOK_CRON_SECRET`
   - `PUBLIC_BACKEND_URL` = `https://geauxleads.onrender.com`
9. Create the job.

`render.yaml` in the repo describes this same cron and nothing else. You can use **New Blueprint** instead of the clicks above. If Render offers to change or recreate the existing website or API, cancel and use the clicks. Fill the three variables when it asks. They are not stored in the file.

## 7. Turn off the old in-website timer

If the API environment has `ENRICHMENT_AUTO_ENABLED`, delete it. The website no longer reads it. Leaving it set does nothing, but deleting it avoids confusion.

The 25-lead Fresh Intel scan is not on a schedule. Leave it that way.

## 8. Airtable plan

Open Airtable → the workspace billing page.

- If the plan is **Free**, move to **Team** (about $20 a month for one person, billed yearly). Free allows 1,000 API calls a month for the whole workspace, and both this app and Make spend from that pile.
- If it is already Team, do nothing.
- Do not buy Business for this.

## 9. Make, when you have a minute

This update does not change Make. In the scenarios that run after a lead already exists, stop them from clearing contact name, phone, email, owner, mailing address, confidence, and the date the contact was checked. Keep the scenario that creates a new row. The clicks are in `docs/MAKE_FIXES.md`.

## 10. Physical address on cold emails

Cold email drafts add an unsubscribe line and a postal address. Set this on the **API** service (the send path reads it when the email goes out) and on the **website** service (mailto drafts are baked in at build time):

- Name on the API: `BUSINESS_MAILING_ADDRESS`
- Name on the website: `REACT_APP_BUSINESS_MAILING_ADDRESS`
- Value: the real street address of the business, one line or several. Do not leave the placeholder from Settings in here.

If either variable is missing, the draft shows `[physical address — set BUSINESS_MAILING_ADDRESS]` instead of inventing a street.

## If the morning email used to fire on its own

The old schedule file from the previous host was not running on Render, and it has been removed. The morning-email address still exists (`POST /api/cron/morning-brief`). It now needs both headers:

- `X-App-Password`: the same value as `APP_PASSWORD`
- `X-Cron-Secret`: the same value as `WEBHOOK_CRON_SECRET`

The **send the brief now** button in Settings works once you are signed in. It does not need the cron secret.
