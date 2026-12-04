"""
Management command: python manage.py send_password_reset_links

Emails a password reset link to users — everyone, just admins, or named
addresses. Nobody's current password changes; it keeps working until the
person uses their link. Links expire after PASSWORD_RESET_TIMEOUT (Django
default 3 days) or as soon as the password changes.

Needs SITE_URL set (e.g. https://coconutwireless.fj) so the links in the
email are clickable, or pass --base-url.

Examples:
  python manage.py send_password_reset_links --all --dry-run
  python manage.py send_password_reset_links --all
  python manage.py send_password_reset_links --admins
  python manage.py send_password_reset_links --email a@example.fj --email b@example.fj

Skipped automatically: inactive/deleted accounts, users with no email,
and Google sign-in-only accounts (they have no password to reset).
"""
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q

from marketplace import password_resets as pr
from marketplace.models import User


class Command(BaseCommand):
    help = 'Email password reset links to all users, admins only, or specific emails.'

    def add_arguments(self, parser):
        who = parser.add_mutually_exclusive_group(required=True)
        who.add_argument('--all', action='store_true', help='Every active user, admins included.')
        who.add_argument('--admins', action='store_true', help='Only staff and superusers.')
        who.add_argument('--email', action='append', metavar='ADDRESS',
                         help='A specific user (repeat for more).')
        parser.add_argument('--base-url', help='Overrides SITE_URL, e.g. https://coconutwireless.fj')
        parser.add_argument('--dry-run', action='store_true', help='List who would get a link; send nothing.')
        parser.add_argument('--yes', action='store_true', help="Don't ask for confirmation.")

    def handle(self, *args, **opts):
        try:
            base = pr.resolve_base_url(opts['base_url'])
        except pr.MissingSiteURL as exc:
            raise CommandError(str(exc))

        users = User.objects.filter(is_active=True, account_deleted_at__isnull=True).exclude(email='')
        if opts['admins']:
            users = users.filter(Q(is_staff=True) | Q(is_superuser=True))
        elif opts['email']:
            wanted = {e.strip().lower() for e in opts['email']}
            users = users.filter(email__in=wanted)
            missing = wanted - set(users.values_list('email', flat=True))
            if missing:
                self.stderr.write(self.style.WARNING(
                    f'No active account for: {", ".join(sorted(missing))}'))
        users = list(users.order_by('pk'))

        eligible = [u for u in users if not pr.is_google_only(u)]
        google_only = len(users) - len(eligible)
        admins = sum(1 for u in eligible if u.is_staff or u.is_superuser)

        self.stdout.write(
            f'{len(eligible)} user(s) will get a reset link ({admins} admin(s)); '
            f'{google_only} Google-only account(s) skipped. Links point to {base}.'
        )
        if opts['dry_run']:
            for u in eligible:
                tag = ' [admin]' if (u.is_staff or u.is_superuser) else ''
                self.stdout.write(f'  {u.email}{tag}')
            self.stdout.write(self.style.SUCCESS('Dry run — nothing sent.'))
            return
        if not eligible:
            return
        if not opts['yes']:
            answer = input(f'Send {len(eligible)} email(s) now? Type "yes" to continue: ')
            if answer.strip().lower() != 'yes':
                raise CommandError('Cancelled — nothing sent.')

        results = pr.send_bulk_password_resets(eligible, base_url=base)
        sent = len(results.get(pr.SENT_RESET_LINK, []))
        self.stdout.write(self.style.SUCCESS(f'Sent {sent} password reset link(s).'))
        failed = results.get(pr.FAILED, [])
        if failed:
            self.stderr.write(self.style.ERROR(f'{len(failed)} failed:'))
            for u in failed:
                self.stderr.write(f'  {u.email}')
