# Mpoxel AI accounts

This build adds Google login, account limits and server-side plan enforcement. It does not process payments, create subscriptions, renew plans or sell top-ups. Prices are informational. New users receive Free. The account panel opens from the credit balance under WORK.

## Connect the services

1. In Firebase project mpoxel-ai enable Authentication → Sign-in method → Google. Add the exact frontend hosts under Authentication → Settings → Authorized domains. The supplied browser configuration is already in index.html. Analytics is not loaded.
2. Create the default Cloud Firestore database in production mode. For a new database publish firestore.rules. On an existing database merge both mpoxelPrivate and mpoxelAccounts restrictions with your rules. Remove any overlapping broad allow rules that grant access to these documents. Confirm client reads and writes are denied. The frontend never writes balances.
3. Configure FIREBASE_ADMIN_JSON as a private environment secret in Render with the complete service account JSON for mpoxel-ai. The server needs Firebase Authentication user lookup and Firestore data access. Never put this private JSON into Git, the frontend or a chat. The web configuration does not replace it.
4. Deploy the Python files with requirements.txt and render.yaml. On an existing service set the environment secrets manually. Retain GEMINI_API_KEY, CLOUDFLARE_ACCOUNT_ID and CLOUDFLARE_API_TOKEN. Use gunicorn server:application --bind 0.0.0.0:$PORT --workers 1 --threads 4 --worker-class gthread --timeout 120. The health endpoint only checks the process. Test sign-in separately.
5. Deploy the frontend after the API. API_BASE_URL in index.html currently points to https://chat-62cg.onrender.com. If the API moved, update that URL. For additional frontend origins add the full HTTPS origins to MPOXEL_ALLOWED_ORIGINS. The supplied workflow publishes only the public assets.
6. Sign in and check Free starts at 100 credits and 100 weekly points. An ordinary successful chat should leave 99 credits and 99.9 weekly points. Open the sidebar and verify WORK shows the plan panel. Existing anonymous chat history remains untouched in browser storage and is not assigned to any Google account. New chats are stored locally under the user's UID. This separation does not encrypt local data on shared devices.

## Rules and assumptions

- All plans have a 100-credit tank. At zero it refills after 3,600 seconds. Free and Pro can refill an empty tank immediately by spending 10 weekly points if more than 10 remain. Max has no weekly points to spend and uses timed refills. No automatic top-up is enabled.
- Weekly points are separate from credits. A chat uses one credit and 0.1 weekly point. An image preparation request uses one credit and rendering uses four. The two calls are counted independently. Unsuccessful requests that deliver no output are refunded when the server finishes handling them. A hard server crash may interrupt a refund.
- Monday 00:00 Asia/Kolkata resets the tank, weekly usage and extra balance. Stored extra credits cover shortfalls after regular credits. Refresh and expiry checks run on each server request.
- Private mpoxelAccounts/{uid} documents use plan values free, pro or max and expiresAt as Unix seconds. Paid access requires a future expiry. No browser API grants entitlements. For QA use an isolated Firebase test project with matching browser and server project IDs. Run python -m unittest -v for offline tests.
- Standard uses MPOXEL_FREE_MODEL or falls back to GEMINI_MODEL. Both Standard and g-little boy default to gemini-3.5-flash-lite. Set MPOXEL_FREE_MODEL to a different supported model for an actual capability difference. Add approved Gemini model IDs to MPOXEL_FUTURE_MODELS separated by commas for Max. Check provider availability before enabling models.

## Owner access

Set MPOXEL_OWNER_EMAIL in Render to the designated Google email. Leaving it unset disables owner access. Keep the existing deny-all Firestore rules if already active. After backend deployment, the first verified Google app session for the designated owner binds its UID in mpoxelPrivate/owner. The matching verified account receives permanent MAX with an Admin label, normal MAX tank refills and no weekly cap. This is an app role only. It grants no Firebase Console permissions or access to other users' data. A different UID cannot inherit it. To disable this grant set the binding uid to a nonmatching disabled value via trusted administration. Deleting the binding permits first-login binding again.
