"""
Management command: python manage.py send_tester_daily_tasks

Sends enrolled app testers their 14-day tutorial notifications (in-app
notice + Android push + email), based on the time in Fiji when it runs:

  from 7am  "You have an app testing task to complete today"
  from 7pm  "There is still time to complete your task" (only to testers
            who haven't done today's task yet)

It also puts anyone who missed a day back to Day 1. Each message is sent at
most once a day per tester, so it is safe to run as often as you like.

Schedule it for 7am and 7pm Fiji time. Fiji is UTC+12, so as a Railway
Cron Job that is `0 7,19 * * *` (UTC). Running it hourly (`0 * * * *`)
also works and catches up if a run is ever missed.
"""
from django.core.management.base import BaseCommand

from marketplace.testers import run_scheduled_notifications


class Command(BaseCommand):
    help = "Send app testers today's task (from 7am Fiji) and the still-time reminder (from 7pm Fiji)."

    def handle(self, *args, **options):
        tasks, reminders = run_scheduled_notifications()
        self.stdout.write(self.style.SUCCESS(
            f'Sent {tasks} tester task notification(s) and {reminders} evening reminder(s).'
        ))
