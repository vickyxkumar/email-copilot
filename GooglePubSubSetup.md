# Gmail Pub/Sub + ngrok — setup via Google Cloud Console

Everything done through the web UI at https://console.cloud.google.com —
no `gcloud` CLI required.

Use this when the push subscription has been deleted or expired, when the
ngrok URL changes, or when setting up on a new machine.

---

## How the pieces connect

```
New mail arrives in a user's Gmail
        │   (a Gmail watch is registered per user at /auth/callback)
        ▼
Gmail publishes to the Pub/Sub TOPIC
        │   payload: { emailAddress, historyId }  (base64)
        ▼
The PUSH SUBSCRIPTION delivers it over HTTPS
        │   POST <endpoint>?token=<WEBHOOK_VERIFY_TOKEN>
        ▼
ngrok tunnel  →  http://localhost:8000/gmail/webhook
        ▼
_process_for_user() → per-user Gmail service → ingest → save historyId
```

Three things must exist and agree:

| Thing | Lives in | Must match |
|---|---|---|
| Topic | Pub/Sub | `PUBSUB_TOPIC_NAME` in `.env` |
| Push subscription | Pub/Sub | the current public webhook URL |
| Gmail watch | the `users` table | the topic's full path |

Deleting a subscription breaks delivery but leaves the topic and per-user
watches intact — recreating the subscription is usually all that's needed.

---

## Step 0 — confirm the two APIs are enabled

1. Open the console and make sure the correct project is selected in the
   picker at the top — it must equal `PUBSUB_PROJECT_ID` in `.env`.
2. Go to **APIs & Services → Library**.
3. Search **Gmail API** → open it → it should read *API enabled*. If not,
   click **Enable**.
4. Search **Cloud Pub/Sub API** → same check.

---

## Step 1 — start the ngrok tunnel first

The subscription needs a live public URL, so the tunnel must exist before you
create it.

### Install (Linux)

```bash
curl -sSL https://ngrok-agent.s3.amazonaws.com/ngrok.asc \
  | sudo tee /etc/apt/trusted.gpg.d/ngrok.asc >/dev/null \
  && echo "deb https://ngrok-agent.s3.amazonaws.com buster main" \
  | sudo tee /etc/apt/sources.list.d/ngrok.list \
  && sudo apt update && sudo apt install ngrok
```

### Authenticate

Copy your token from https://dashboard.ngrok.com/get-started/your-authtoken

```bash
ngrok config add-authtoken YOUR_NGROK_AUTHTOKEN
```

### Claim a free static domain — do this now

On the ngrok dashboard go to **Domains → + Create Domain**. The free plan
includes one static domain. Without it the URL changes on every restart and
you have to edit the subscription each time.

```bash
ngrok http 8000 --domain=your-name.ngrok-free.app
```

Your webhook endpoint is that URL plus `/gmail/webhook`.

Leave the tunnel running in its own terminal.

---

## Step 2 — create or verify the topic

1. Left nav → **Pub/Sub → Topics**
   (or search "Pub/Sub" in the top search bar)
2. If a topic named `gmail-notifications` is already listed, skip to Step 3.
3. Click **CREATE TOPIC**.
4. **Topic ID**: `gmail-notifications` — this must exactly match
   `PUBSUB_TOPIC_NAME` in `.env`.
5. Leave **Add a default subscription** *unchecked*. The default is a pull
   subscription; you need a push subscription, which you create in Step 4.
6. Leave encryption and schema at their defaults.
7. Click **CREATE**.

---

## Step 3 — grant Gmail permission to publish

The step that is missed most often. Gmail publishes as a fixed Google-owned
service account. Without the Publisher role on your topic, `users().watch()`
fails with *Error sending test message to Cloud PubSub*.

1. **Pub/Sub → Topics** → click `gmail-notifications`.
2. Open the **PERMISSIONS** tab (on some layouts it's an info panel on the
   right — click **SHOW INFO PANEL** at top right if you don't see it).
3. Click **ADD PRINCIPAL**.
4. **New principals**:
   ```
   gmail-api-push@system.gserviceaccount.com
   ```
   This address is identical for every Google Cloud project. You do not
   create it, and it is not a typo.
5. **Select a role** → filter for `Pub/Sub Publisher` → choose it.
6. Click **SAVE**.

Verify: the Permissions tab should now list
`gmail-api-push@system.gserviceaccount.com` under **Pub/Sub Publisher**.

> **If "Pub/Sub Publisher" doesn't appear in the role picker** — this happens
> in some projects. Go to **IAM & Admin → IAM**, click **GRANT ACCESS**, enter
> the same service account, and pick the role there instead. Project-level
> works equally well for this purpose.

---

## Step 4 — create the push subscription

1. Left nav → **Pub/Sub → Subscriptions**.
2. Click **CREATE SUBSCRIPTION**.
3. Fill in:

| Field | Value |
|---|---|
| **Subscription ID** | `gmail-push-sub` |
| **Select a Cloud Pub/Sub topic** | `projects/YOUR_PROJECT_ID/topics/gmail-notifications` |
| **Delivery type** | **Push** |
| **Endpoint URL** | `https://your-name.ngrok-free.app/gmail/webhook?token=YOUR_WEBHOOK_VERIFY_TOKEN` |
| **Enable authentication** | leave **off** |
| **Message retention duration** | `1 hour` (or `10 minutes`) |
| **Expiration period** | **Never expire** ← important |
| **Acknowledgement deadline** | `30` seconds |
| **Retry policy** | Retry after exponential backoff delay |

4. Click **CREATE**.

### Why these values

**Endpoint URL** — must include the `?token=` query parameter. The webhook
rejects any request whose token doesn't match `WEBHOOK_VERIFY_TOKEN` in `.env`
and returns `{"status": "invalid_token"}`. No trailing slash.

**Enable authentication off** — that option adds an OIDC bearer token signed
by a service account. Your webhook authenticates with the query-parameter
token instead, so leave it off.

**Expiration period: Never expire** — the default deletes the subscription
after 31 days of inactivity. **This is almost certainly why yours disappeared.**
Scroll down in the create form to find it; it's below the retention setting.

**Message retention 1 hour** — short is correct here. An hours-old notification
is worthless because the webhook re-reads the live `historyId` from the Gmail
profile anyway.

**Ack deadline 30s** — how long Pub/Sub waits for a 2xx before retrying. The
webhook returns immediately and ingests in a background task, so this is ample.

---

## Step 5 — updating the endpoint later

When the ngrok URL changes (or you move to a real domain), there's no need to
delete and recreate:

1. **Pub/Sub → Subscriptions** → click `gmail-push-sub`.
2. Click **EDIT** at the top.
3. Replace the **Endpoint URL**.
4. Click **UPDATE**.

---

## Step 6 — check `.env` matches

```bash
PUBSUB_PROJECT_ID=your-project-id
PUBSUB_TOPIC_NAME=gmail-notifications
WEBHOOK_VERIFY_TOKEN=the-same-token-used-in-the-endpoint-url
```

`setup_gmail_watch()` builds the topic path as
`projects/{PUBSUB_PROJECT_ID}/topics/{PUBSUB_TOPIC_NAME}`. If either value is
wrong the watch call fails.

---

## Step 7 — re-register the Gmail watch

A watch expires after 7 days. Deleting the subscription doesn't affect it, but
re-registering confirms the whole chain works.

The scheduler treats `watch_active=False` as "expiring soon", so a restart
usually handles it:

```bash
source venv/bin/activate
uvicorn api.main:app --reload --port 8000
```

To force it immediately for your own account:

```bash
curl -X POST http://localhost:8000/gmail/watch/start
```

A successful response carries a `history_id` and an `expiration` about 7 days out.

---

## Step 8 — end-to-end test

With `ngrok` running in one terminal and `uvicorn` in another, send yourself an
email from a different account. The uvicorn terminal should print:

```
[Webhook] Notification for you@gmail.com historyId=310700
[Webhook] Processing you@gmail.com: 310648 → 310700 (pub/sub said 310700)
[Webhook] Found 1 event(s) for you@gmail.com
[Webhook] Ingested thread 19f4...: 1 emails, 3 chunks created (full)
[Webhook] Done: ingested=1 skipped=0 errors=0 historyId=310648 → 310700
```

Then confirm the chunks landed in the right per-user collection:

```bash
python -c "
import asyncio, os
from dotenv import load_dotenv
load_dotenv()

async def check(email):
    from db.database import AsyncSessionFactory
    from db.user_store import get_user_by_email
    from storage.chroma_store import ChromaStore
    async with AsyncSessionFactory() as db:
        user = await get_user_by_email(db, email)
    store = ChromaStore(
        persist_directory=os.getenv('CHROMA_DB_PATH', 'storage/chroma_data'),
        collection_name=user.collection_name,
    )
    print('collection:', user.collection_name)
    print('chunks    :', store.count())
    print('historyId :', user.gmail_history_id)

asyncio.run(check('you@gmail.com'))
"
```

---

## Where to look when something breaks

**ngrok inspector — http://127.0.0.1:4040**
Shows every incoming request with full headers and body. The fastest way to
tell whether Google is reaching you at all, and what status your app returned.

**Subscription metrics — console**
**Pub/Sub → Subscriptions** → click `gmail-push-sub` → **METRICS** tab.
*Push request count* and *Push request latency* show whether Pub/Sub is
delivering and what responses it's getting. A rising *unacked message count*
means your endpoint isn't returning 2xx.

**Topic metrics**
**Pub/Sub → Topics** → `gmail-notifications` → **METRICS**.
If *Publish message count* stays flat when mail arrives, the problem is
upstream — the Gmail watch isn't active, or the IAM grant from Step 3 is missing.

---

## Troubleshooting

**Nothing arrives at the webhook**
Open the ngrok inspector. No requests at all → Pub/Sub isn't reaching the
tunnel; check the subscription's Endpoint URL against the live ngrok URL.
Requests arriving with a 4xx → the app rejected them; check the token.

**`{"status": "invalid_token"}`**
The `?token=` in the endpoint doesn't match `WEBHOOK_VERIFY_TOKEN` in `.env`.
Fix one to match the other and update the subscription.

**`Error sending test message to Cloud PubSub` from `watch()`**
Step 3 was skipped, or was applied to a different topic. Re-check the
Permissions tab on the topic.

**Webhook fires but logs `No new messages`**
The stored `historyId` is outside Gmail's ~30-day history window. The webhook
saves the live profile `historyId` and moves on, so the *next* email works.
To pull in what's already there, run a manual sync of recent threads.

**The same notification arrives twice**
Normal — Pub/Sub guarantees at-least-once delivery and retries from several
front ends. Harmless: ingestion deduplicates by thread and incremental mode
skips chunks that already exist.

**The subscription vanished again**
Open it and check **Expiration period**. If it isn't *Never expire*, edit it.

---

## Moving off ngrok

Once the backend is on a public host (Oracle Cloud VM, Fly.io):

1. **Pub/Sub → Subscriptions** → `gmail-push-sub` → **EDIT**
2. Set the Endpoint URL to
   `https://your-domain.example.com/gmail/webhook?token=YOUR_TOKEN`
3. **UPDATE**, then stop the tunnel.

The production endpoint needs a valid TLS certificate — Pub/Sub refuses
self-signed certs — must be reachable from the public internet with no
sleeping, and must return 2xx within the ack deadline.

Also update `GOOGLE_REDIRECT_URI` in `.env` and the authorised redirect URI
under **APIs & Services → Credentials → your OAuth client** when the domain
changes.

---

## Console quick reference

| Task | Path |
|---|---|
| Enable APIs | APIs & Services → Library |
| Create/list topics | Pub/Sub → Topics |
| Grant Gmail publisher | Topics → *topic* → Permissions → Add principal |
| Create/edit subscription | Pub/Sub → Subscriptions |
| Delivery metrics | Subscriptions → *sub* → Metrics |
| Publish metrics | Topics → *topic* → Metrics |
| OAuth redirect URIs | APIs & Services → Credentials |