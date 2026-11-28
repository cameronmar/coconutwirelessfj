# Coconut Wireless Runbook

## Incident Response Basics

1. Confirm scope:
   - Is outage global or partial?
   - Is `/healthz/` failing?
2. Check latest deploy and CI status.
3. Review platform logs for startup/configuration/database errors.
4. Run smoke checks:
   - `/`
   - `/healthz/`
   - `/admin/login/`
5. If `SENTRY_DSN` is configured, inspect Sentry for top exceptions and release markers.

## First-Line Mitigations

- Restart app instance.
- Verify required env vars are set correctly (`DJANGO_ENV`, `DEBUG`, `SECRET_KEY`, `ALLOWED_HOSTS`, `CSRF_TRUSTED_ORIGINS`, `DATABASE_URL`).
- Verify database availability and credentials.
- Verify object storage settings are valid (`OBJECT_STORAGE_BACKEND=s3`, bucket, keys, endpoint if applicable).
- Verify SMTP settings are valid (`EMAIL_HOST`, `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD`).

## Rollback

1. Select the previous known-good deploy in the hosting platform.
2. Redeploy that version.
3. Re-run smoke checks and `python manage.py check --deploy`.
4. Communicate status update and record timeline.

## Escalation

- Escalate persistent data-layer failures immediately.
- Escalate repeated 5xx responses after rollback.
- Open a follow-up issue with:
  - trigger time
  - impact
  - root cause (if known)
  - remediation and prevention actions

## Admin menu and Support Inbox

The admin side menu is grouped by job: **Admin** (support inbox, reports, notices, billing, settings), **Users** (all users, clients, tradies, suppliers), **Jobs**, **Market & suppliers**, **Categories**, **App testers** and **Staff permissions**. The groups are set in `marketplace/admin_site.py`. A newly registered model shows up under **Other** until it's added to a group there.

Every Contact page message is saved to **Admin → Support inbox**. The menu shows how many are New. Each message also sends an alert email to `ADMIN_EMAIL` with a link to the saved message. Child safety messages go to `CHILD_SAFETY_CONTACT_EMAIL` instead. Reply from the email or from the **Reply by email** button, then set the status to In progress or Resolved. If the "Email alert sent" box is off, the alert email failed or `ADMIN_EMAIL` isn't set; the message is still in the inbox.

**Admin → Child safety reports** is the Content Reports list filtered to child safety reports. Its alert emails also link straight to the report.

## Tradie Verification Operations

Use Django Admin → **Tradie Profiles** for verification decisions:

- `pending`: default state after provider signup; provider cannot quote or request appointments
- `approved`: documents accepted; provider can quote and book appointments
- `rejected`: provider blocked pending remediation
- `suspended`: provider blocked after approval due to risk/compliance concerns

Recommended verification cadence:

- Closed beta: review pending submissions at least once per business day
- High onboarding periods: review twice daily

Minimum review checklist for each provider:

1. Photo ID uploaded, legible, and the name matches the account (shown on the profile under Verification Documents)
2. TIN letter or card uploaded and legible
3. If Electrical selected, electrical licence uploaded
4. If Plumbing selected, plumber licence uploaded
5. If Air Conditioning selected, air conditioning / refrigeration licence uploaded
6. Business details and service towns look valid
7. Verification notes updated in admin when rejecting/suspending

## App tester program (14-day tutorial)

Google Play needs closed-test testers using the app for 14 days in a row before production release.

1. **Signup bubble.** Right after signing up, every new user sees a welcome bubble asking "Are you an app tester and have you submitted your Google Play email to our support team?". If they answer No, it asks whether they'd like to be one, lists the requirements to tick (email linked to their Google Play account, an Android device) and states the reward: the first 15 testers to finish all 14 days get FJD $1,000 credit on all platform fees.
2. **Confirm.** Either yes emails `ADMIN_EMAIL` with "Confirm app tester status: <name>". Add their email to the Google Play closed test, then open **Admin → Tester Enrolments**, select them, and run **Enrol in 14-day tutorial**. You can also add a user directly with status "Enrolled". Enrolling sends an in-app, push and email confirmation, plus the Day 1 task.
3. **Daily notifications.** Schedule `python manage.py send_tester_daily_tasks` as a Railway Cron Job with the schedule `0 7,19 * * *` (UTC), which is 7pm and 7am Fiji time. **Nothing is sent after Day 1 until this cron job exists.** Each message goes out as an email, an Android push and an in-app notice:
   - **7am Fiji:** "You have an app testing task to complete today", to every enrolled tester.
   - **7pm Fiji:** "There is still time to complete your app testing task", only to testers who haven't done that day's task.

   The command works out what is due from the Fiji clock and sends each message at most once a day, so running it hourly (`0 * * * *`) is also fine and catches up after a missed run.
4. **Pop-up.** While today's task isn't done, an enrolled tester sees a pop-up bubble on whatever page they open, with one button straight to the task. Closing it hides it until they next log in or the next day.
5. **14 days in a row.** Only today's task can be marked as done. If a day ends without its task done, the tester goes back to Day 1 automatically (the next time they open the app, or when the cron runs) and the next 7am message tells them. Any feedback they left is copied into the enrolment's admin notes, and "Restart count" shows how often it has happened.
6. **Track.** Testers mark tasks done at `/testers/` (the pop-up, or Account menu → App tester tasks). The enrolment list shows the day, days in a row and restarts. Each enrolment page shows a 14-day grid plus any feedback testers left.
7. **Reward.** Finishing all 14 tasks on 14 consecutive days marks the enrolment Completed. While slots remain, it also adds the FJD $1,000 to `User.tester_fee_credit_balance`, which comes off job and Market platform fees automatically.

**Existing users and testing it yourself.** In **Admin → Users**, select people (or yourself) and run:
- **Show app tester welcome bubble on next visit**: they see the same bubble as a new signup the next time they open any page. You can also tick "Show app tester welcome bubble" on a user's page under Beta Access. It switches off once they answer.
- **Enrol in 14-day app tester tutorial now**: skips the bubble and the confirm step, and starts them on Day 1 today.

To run through it again, use **Restart from Day 1 today** in Tester Enrolments. Staff accounts never use up one of the 15 reward slots.

Edit the 14 tasks under **Admin → Tester Tutorial Tasks**. Set `SITE_URL` (e.g. `https://your-domain`) so emails sent by the cron contain full links.
