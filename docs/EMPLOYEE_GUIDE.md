# Instagram Reporting: first-time setup for employees

This app fills Instagram numbers into **your own Google Sheet** automatically. Paste a Reel or post
link in your sheet, and the views, reach and other numbers appear on their own, every hour to once a
day. You do this setup once per sheet; it takes about 15 minutes.

## Before you start
- The **Google account** your admin added to the app (your company account if you have one).
  You cannot sign in until the admin has added that exact email.
- The **Instagram account** you report on. It must be a professional account (Business or Creator),
  and you need to be able to log in to it.
- The **Google Sheet** you keep. It needs a column with the post links (the *post-link column*).
- If anything below asks for a password or key that is not yours, stop and ask your admin. Never
  send passwords, keys or "secret" links in chat or email.

## 1. Sign in
Open the app's address (your admin sends it) → **Sign in with Google** → choose the account your
admin added.
*"This Google account has not been added"?* Ask your admin to add that exact email.
*Signed in but nothing shown?* Your admin has not given you access to a client yet.

## 2. Connect Instagram (once per Instagram account)
Left menu **Connect Instagram** → **Sign in with Instagram** → log in to the Instagram account →
allow the permissions it asks for. You return to **Accounts**, which shows the account as connected.
*Error about permissions or "app not available"?* While the app is in its pilot, your admin may need
to add the Instagram account as a tester first. Ask them.

## 3. Share your sheet with the app (once per sheet)
Left menu **Sheets**. At the top you see the app's address that looks like an email (ending in
`gserviceaccount.com`), with a **Copy** button.
In Google Sheets: **Share** → paste that address → choose **Editor** → untick *Notify people* → **Send**.
*Google says you cannot share outside the company?* Ask your admin to allow this one address.

## 4. Connect the sheet
On **Sheets**: choose your client → paste the sheet's link → **Check access** → pick the tab →
**Connect and inspect**. The sheet is connected **read-only**: the app does not change anything yet.

## 5. Check the columns
The app reads your header row and suggests what each column is. Check the suggestions; the post-link
column is required. Then click **Confirm mapping**.
- **Views – total so far (latest fetch)** and similar: the newest numbers, updated every sync.
- **Previous** and **Change**: the value at the sync before and how much it changed since.
- **Views – at 7 or 30 days** and similar (for example Dabur's "7 days ageing" columns): the number
  when the post is 30 days old (or 7 days, if the sheet is set to that, see step 6). It is filled
  **once** and never changed after that.
- **Views – at 90 days** (optional): the number when the post is 3 months old, also filled once.
- Columns with formulas or numbers you type by hand are never touched.

Missing some of these columns? Type the headers yourself in empty columns (e.g. `Views – total so far`),
click **Re-inspect sheet** and map them. Once writes are fully on for the sheet (step 7),
**Add missing columns** can do this for you: it adds the headers in empty columns to the right and
changes nothing else (you then do a dry run and approve again).

## 6. Turn on automatic sync and do a test run
Same page, **Automatic sync** panel: tick **Synchronize automatically** → choose how often (every
hour, 6 hours, 12 hours or 24 hours) → **Save sync settings**.
Check **Fill the "7-day" columns with the value at**: 30 days (the usual choice) or 7 days.
Click **Sync now**. This is a **dry run**: the page refreshes by itself and then shows, row by row,
what the app *would* write. Nothing is written. Check a few rows against Instagram.

## 7. Ask a manager to allow and approve writes
1. Do a dry run that looks right (step 6). Then send your manager or admin the sheet's page link.
2. They turn on **Allow writes to this sheet**, check the dry run (no older than 7 days) and click
   **Approve writes for this sheet**. Only managers and admins can do these two steps.
3. From then on, each scheduled sync fills in the numbers, as long as the company has switched writing
   on for the server. The page always tells you why a run is still a dry run.

## Every day
- Paste the new Reel or post link in the post-link column. The numbers appear after the next sync.
- Don't type in the app's columns; it will update them. Your own columns are never touched.
- Renamed or moved a header? The sheet shows **drifted** and syncing stops. Open the sheet's page,
  check the columns and **Confirm mapping** again; then do a dry run and approve writes again.
- Best posts: left menu **Reports** → **Top posts**.

## If something looks wrong
| You see | What to do |
|---|---|
| A row says *not discovered yet* or *unmatched* | Check the link opens the post on Instagram and belongs to this client's account. New posts are found within the next sync. |
| *Account needs reconnecting* | Repeat step 2 for that account. |
| *Writes are not allowed for this sheet* | Ask a manager to turn on **Allow writes to this sheet**. |
| *Sheet writes are disabled on this server* | Normal during the pilot: everything stays a dry run until the company switches writing on. |
| *This sheet is being synchronized right now* | Wait a few minutes and try again. |
| A sync shows *interrupted* | The server restarted during it. The next sync runs normally. |
| Anything else | Send your admin the sheet's page link (not your password) and the time it happened. |
