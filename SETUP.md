# Mpoxel AI accounts

Mpoxel Chat and Iris share Google sign-in, a Python API and Razorpay. They have separate balances and subscriptions. New users start on Free. Open the account panel from the Chat credit balance or from the plan button in Iris.

## Shared chat backend

1. Install the pinned SDK range with `python -m pip install -r requirements.txt`. In Render, open the service that matches `API_BASE_URL` and add `VELONA_API_KEY` to its Environment settings. For local work, export it to the process environment. The sample in `.env.example` is a placeholder. Keep real keys out of source control, HTML, browser storage and chat.
2. Confirm that `openai/gpt-6-luna` is listed for your Velona account before funding it. The Python SDK uses `https://velona.in/v1` and makes a single completion request with up to 500 output tokens. Automatic SDK retries are disabled. An unavailable model returns an error, with no silent switch to a different paid model.
3. Use the same site origin for both apps, for example `https://chat.mpoxel.in/` and `https://chat.mpoxel.in/?iris`. Google sign-in persists across those views. Each call sends a Firebase ID token in the Authorization header. Neither view forwards credentials in a link.
4. Run `python -m unittest -v` for offline SDK and account tests. Validate Google sign-in and a single short prompt in each app with a budget-limited key before enabling paid traffic.

Send a JSON POST to `/api/chat` with the Firebase bearer token. The minimal contract uses the Velona model and returns `{"reply":"..."}`. Set `appSource` to `mpoxel` or `iris`.

```json
{"messages":[{"role":"user","content":"Hello"}],"appSource":"iris"}
```

The server selects the system prompt, accepts only user and assistant turns, and retains the last ten, including the latest user message. Only existing paid tiers and the owner can use Velona. The model picker still offers Gemini, including on Free. The internal model labels remain compatible with saved selections. The Iris UI requests speech, sources, notebook data and updated allowances with `includeIrisDetails`. Chat clients can still request streaming when using Gemini. Chat Pro retains its ten-per-day GPT limit. Iris charges its own reply allowance. The API refunds failed requests when the handler completes.

## Iris rollout

1. Use the same Firebase project for the website and API. Apply the rules in `firestore.rules` to protect `irisAccounts`, `mpoxelSubscriptions`, `mpoxelPrivate` and `mpoxelAccounts`. Remove overlapping client grants. Verify the site origin is authorized in Firebase and in `MPOXEL_ALLOWED_ORIGINS`.
2. On Render, reuse the existing server secrets `FIREBASE_ADMIN_JSON`, `GEMINI_API_KEY`, `RAZORPAY_KEY_ID`, `RAZORPAY_KEY_SECRET` and `RAZORPAY_WEBHOOK_SECRET`. Set `VELONA_API_KEY` in the backend environment for GPT-6 Luna. Keep secrets off the Pages site. The checkout button requires all three Razorpay variables. The server only offers GPT-6 Luna when the Velona key is configured. Verify each enabled model supports JSON output on your provider account before offering paid access.
3. Enable Subscriptions for the merchant. Keep the current signed webhook at `/api/razorpay/webhook` on the API host. Retain `payment.captured` for existing Chat orders. Enable `subscription.authenticated`, `subscription.activated`, `subscription.charged`, `subscription.pending`, `subscription.halted`, `subscription.paused`, `subscription.resumed`, `subscription.cancelled` and `subscription.completed`. Use the matching webhook secret for the environment. The API creates separate monthly plan IDs on first use.
4. Stage the Python API before publishing the frontend. Open `?iris` on the Chat site. The existing `index.html` contains both views and switches between them on page load. This keeps the same sign-in origin. If the API host changes, update `API_BASE_URL` in `index.html`. The Pages workflow runs on pushes to main.
5. Use an isolated Firebase project and Razorpay test credentials for a staging checkout. Update the Firebase browser config, API host and server project ID in `accounts.py` on staging. Check Google sign-in, Free lockout, declined and resumed checkout, trial activation, repeated webhooks, first payment, renewal failures, cancellation and expiry. Verify that Chat balances are unchanged. Check the first debit date and amount in Checkout. Confirm the signed webhook can reach the API before using live credentials. Do not reuse test accounts or subscriptions in production.

### Iris plans

| Tier | Allowance | Models | Tools |
| --- | --- | --- | --- |
| Free | First 30 successful replies per account | Gemini 3.5 Flash Lite | Talk with English or Hindi voice |
| Student · ₹99/month | 50 per rolling hour | Free models plus Gemini 3.6 Flash and GPT-6 Luna | Talk, Hinglish voice, memory, editable notes, MCQ and Q&A |
| Pro · ₹199/month | 100 per rolling hour | Student models plus Gemini Helium and approved `MPOXEL_FUTURE_MODELS` | Student tools plus research, market analysis and customer records |

One seven-day trial is available per Firebase UID across both Iris plans. Authorizing AutoPay unlocks trial access. The first recurring charge is scheduled seven days after checkout creation. A returning subscriber pays on activation. Subscriptions allow up to 60 monthly payments. Cancelling stops renewals and preserves the already granted period. A new plan can start after the existing term ends. Free usage never resets on downgrade. A failed model request releases its reservation. An abandoned server reservation expires after three minutes.

The chat request contains up to ten recent messages, including the current question. When paid memory is enabled, up to 12 recent text exchanges are also stored in Firestore. Users can pause or clear memory. Customer conversations are excluded from saved memory. Pro stores up to 200 contacts per account. A follow-up draft inserts selected details into the message field for review. It does not send customers messages. Notebook, quizzes and Q&A are stored in this browser under the user's UID. Clear local data before sharing a device.

Research and Market analysis send the question and sometimes the topic to DuckDuckGo for public search snippets. Search can be unavailable. Iris displays a notice when no references are returned. Text and any attached Talk camera frame go to the selected AI provider. Browser speech services may process audio online.

## Connect the services

1. In Firebase project mpoxel-ai enable Authentication → Sign-in method → Google. Add the exact frontend hosts under Authentication → Settings → Authorized domains. The supplied browser configuration is already in index.html. Analytics is not loaded.
2. Create the default Cloud Firestore database in production mode. For a new database publish firestore.rules. On an existing database merge both mpoxelPrivate and mpoxelAccounts restrictions with your rules. Remove any overlapping broad allow rules that grant access to these documents. Confirm client reads and writes are denied. The frontend never writes balances.
3. Configure FIREBASE_ADMIN_JSON as a private environment secret in Render with the complete service account JSON for mpoxel-ai. The server needs Firebase Authentication user lookup and Firestore data access. Never put this private JSON into Git, the frontend or a chat. The web configuration does not replace it.
4. Deploy the Python files with requirements.txt and render.yaml. On an existing service set the environment secrets manually. Retain GEMINI_API_KEY, CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN. Use gunicorn server:application --bind 0.0.0.0:$PORT --workers 1 --threads 4 --worker-class gthread --timeout 120. The health endpoint only checks the process. Test sign-in separately.
5. Deploy the frontend after the API. API_BASE_URL in index.html currently points to https://chat-62cg.onrender.com. If the API moved, update that URL. For additional frontend origins add the full HTTPS origins to MPOXEL_ALLOWED_ORIGINS. The supplied workflow publishes only the public assets.
6. Sign in and check Free starts at 100 credits and 100 weekly points. A short successful chat under 300 combined characters should leave 90 credits and 99.9 weekly points. Open the sidebar and verify WORK shows the plan panel. Existing anonymous chat history remains untouched in browser storage and is not assigned to any Google account. New chats are stored locally under the user's UID. This separation does not encrypt local data on shared devices.

## Rules and assumptions

- Free has 100 hourly credits, Pro has 200 and Max is uncapped. An empty tank refills after 3,600 seconds. Free users can spend 10 weekly points to refill when more than 10 remain.
- Weekly points are separate from credits. Free Chat uses 10–15 hourly credits and WORK uses 20–50 depending on message size. Each regular Free message uses 0.1 weekly point. Pro uses one credit and has no weekly limit. An image preparation request uses one credit and rendering uses four. The two calls are counted independently. Unsuccessful requests that deliver no output are refunded when the server finishes handling them. A hard server crash may interrupt a refund.
- Monday 00:00 Asia/Kolkata resets the tank, weekly usage and extra balance. Stored extra credits cover shortfalls after regular credits. Refresh and expiry checks run on each server request.
- Private mpoxelAccounts/{uid} documents use plan values free, pro or max and expiresAt as Unix seconds. Paid access requires a future expiry. No browser API grants entitlements. For QA use an isolated Firebase test project with matching browser and server project IDs. Run python -m unittest -v for offline tests.
- Standard uses MPOXEL_FREE_MODEL or falls back to GEMINI_MODEL. Both Standard and g-little boy default to gemini-3.5-flash-lite. Set MPOXEL_FREE_MODEL to a different supported model for an actual capability difference. Add approved Gemini model IDs to MPOXEL_FUTURE_MODELS separated by commas for Max. Check provider availability before enabling models.

## Owner access

Set MPOXEL_OWNER_EMAIL in Render to the designated Google email. Leaving it unset disables owner access. Keep the existing deny-all Firestore rules if already active. After backend deployment, the first verified Google app session for the designated owner binds its UID in mpoxelPrivate/owner. In both views the verified owner sees Business at ₹0, with Max access in Chat and Pro features and the 100-reply hourly allowance in Iris. No trial, new AutoPay or plan expiry is required. An existing mandate must be managed separately. The provider still charges for usage. The server checks the verified email and the shared UID binding, including when the first visit is to Iris. This is an app role only. It grants no Firebase Console permissions or access to other users' data. A different UID cannot inherit it. To disable this grant set the binding uid to a nonmatching disabled value via trusted administration. Deleting the binding permits first-login binding again.


## Razorpay live webhook recovery

- Register the backend POST URL **https://chat-62cg.onrender.com/api/razorpay/webhook**, not the static site homepage. Keep the existing webhook secret synced with RAZORPAY_WEBHOOK_SECRET on Render. Never paste it into chat or source code.
- Use the existing payment.captured and subscription lifecycle events for both products. Do not enable unrelated event types just to recover earlier failures.
- Verified relevant events receive HTTP 200 only after an atomic create in the private Firestore mpoxelWebhookInbox collection. The event ID deduplicates retries; if the ID is absent the signed body digest is used. The worker processes accepted events asynchronously, leases pending work and retries temporary failures. Payment fulfillment still deduplicates order and payment IDs atomically, verifies the current captured/unrefunded payment from Razorpay, and subscription synchronization fetches the current provider state and verifies the original stored subscription.
- Before re-enabling, verify the Render deploy and send a test delivery from Razorpay with the existing secret. An unsigned test must return 401. If Firestore is unavailable the receiver returns 503 so Razorpay can retry. A free Render instance may take longer than five seconds to wake after inactivity; for reliable payment delivery use an always-on instance when budget permits.
- Replay only missed subscribed events, starting from the failure window, in Razorpay's dashboard. Check Render logs for processed/review/retry outcomes and compare captured payments and active subscriptions with existing customer records. Do not create another order, charge customers, or manually grant credits twice. For older events or persistent review outcomes, compare Razorpay Payments/Subscriptions records with the corresponding Firestore mpoxelOrders, mpoxelPayments, mpoxelSubscriptions and account documents before making a manual adjustment.
- Inbox entries are deliberately retained for deduplication and auditing; do not delete pending entries. No customer names, card data, full event bodies, or secrets are stored in the inbox.
