# Instagram Reporting: first-time setup for employees

This app fills Instagram numbers into **your own Google Sheet** automatically. Paste a Reel or post
link in your sheet, and the views, reach and other numbers appear on their own. Setting up a sheet
takes about 10 minutes, once.

## Before you start
- The **Google account** your admin added to the app (your company account if you have one).
  You cannot sign in until the admin has added that exact email.
- The **Instagram account** you report on. It must be a professional account (Business or Creator),
  and you need to be able to log in to it.
- The **Google Sheet** you keep, with a column for the post links.
- If anything asks for a password or key that is not yours, stop and ask your admin. Never send
  passwords, keys or "secret" links in chat or email.

## 1. Sign in
Open the app's address (your admin sends it) → **Sign in with Google** → choose the account your
admin added. The home page shows a **Getting started** list with what is left to do.
*"This Google account has not been added"?* Ask your admin to add that exact email.

## 2. Connect Instagram (once per Instagram account)
**Connect Instagram** → **Sign in with Instagram** → log in → allow the permissions. On the next page,
tick the account, choose your **client**, and click **Connect selected accounts**.
*Error about permissions or "app not available"?* During the pilot the admin may need to add the
Instagram account as a tester first.

## 3. Connect your sheet (once per sheet)
1. Open **Sheets**. Copy the app's address shown there (it ends in `gserviceaccount.com`).
2. In Google Sheets: **Share** → paste that address → **Editor** → untick *Notify people* → **Send**.
3. Back in the app: choose your client, paste the sheet's link, **Check access**, pick the tab,
   **Connect and inspect**.

You now see the sheet's page with **four steps**. The box at the top always says what to do next.

## 4. The four steps on the sheet's page
1. **Columns.** The app shows what it found, for example *"Reads post links from Q · Fills once, when a
   post is 30 days old: S, T, U · Never changes: every other column"*. If that looks right, click
   **Use these columns**. (Wrong? Click **Change columns**.)
2. **When to fill.** Usually nothing to change. *Fill the "7 days" columns with the value at*:
   **30 days** (the usual choice) or 7 days. *Check for new links and numbers*: how often.
3. **Test run.** Click **Run a test**. It shows what *would* be filled, row by row. **Nothing is
   written.** Look at a few rows.
4. **Turn on filling.** A manager or admin checks the test and clicks **Approve and turn on filling**.
   Send them the sheet's page link.

## Every day
- Paste new Reel or post links into the link column. The numbers appear at the next update.
- Don't type in the columns the app fills. Your own columns are never touched.
- Changed a header? The page says *the sheet's headers changed*: do step 1 again, then a manager approves again.
- Best posts: **Reports** → **Top posts**.

## If something looks wrong
| You see | What to do |
|---|---|
| A link is *not recognised* | Check the link opens the post on Instagram and the account is connected to this client. New posts are found at the next update. |
| *Account needs reconnecting* | Repeat step 2 for that account. |
| *Approved: filling starts when writing is switched on* | Normal during the pilot. The admin switches writing on for the app. |
| *This sheet is being synchronized right now* | Wait a few minutes and try again. |
| A run shows *interrupted* | The server restarted during it. The next update runs normally. |
| Anything else | Send your admin the sheet's page link (not your password) and the time it happened. |
