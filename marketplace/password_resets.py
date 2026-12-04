"""
password_resets.py — one place that builds and emails password reset links.

Used by:
  * views.password_reset_request      (a user asks for their own link)
  * UserAdmin "Send password reset link" action   (admin picks users)
  * manage.py send_password_reset_links           (bulk, from a shell / cron)

Links use Django's default_token_generator (User extends AbstractUser), so a
link stops working as soon as the password changes, or after
PASSWORD_RESET_TIMEOUT (Django default: 3 days). Sending a link never changes
anyone's current password — they can keep logging in as normal until they
use it.
"""
from django.conf import settings
from django.contrib.auth.tokens import default_token_generator
from django.core.mail import send_mail
from django.urls import reverse
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode

from .models import SocialAccount

# Outcomes returned by send_password_reset_email(). Anything starting with
# "skipped_" means no email was sent.
SENT_RESET_LINK = 'sent_reset_link'
SENT_GOOGLE_NOTICE = 'sent_google_notice'
SKIPPED_INACTIVE = 'skipped_inactive'
SKIPPED_NO_EMAIL = 'skipped_no_email'
SKIPPED_GOOGLE_ONLY = 'skipped_google_only'
FAILED = 'failed'

_FROM = lambda: getattr(settings, 'DEFAULT_FROM_EMAIL', 'noreply@coconutwireless.fj')  # noqa: E731


class MissingSiteURL(Exception):
    """Raised when a link has to be built outside a request and SITE_URL is unset."""


def is_google_only(user):
    """Signs in with Google and has no password. A reset link would silently
    *add* a password to an account that deliberately has none."""
    return (
        not user.has_usable_password()
        and user.social_accounts.filter(provider=SocialAccount.PROVIDER_GOOGLE).exists()
    )


def build_reset_url(user, request=None, base_url=None):
    path = reverse('password_reset_confirm', args=[
        urlsafe_base64_encode(force_bytes(user.pk)),
        default_token_generator.make_token(user),
    ])
    if request is not None:
        return request.build_absolute_uri(path)
    return f'{resolve_base_url(base_url)}{path}'


def resolve_base_url(base_url=None):
    base = (base_url or getattr(settings, 'SITE_URL', '') or '').strip().rstrip('/')
    if not base:
        # A bare "/password-reset/..." path in an email is not clickable.
        raise MissingSiteURL(
            'SITE_URL is not set, so a full reset link cannot be built. '
            'Set SITE_URL (e.g. https://coconutwireless.fj) or pass --base-url.'
        )
    return base


def _reset_body(user, reset_url, admin_initiated):
    if admin_initiated:
        intro = (
            'The Coconut Wireless Network team has sent you this link so you can set a new '
            'password for your account. Your current password keeps working until you use it.'
        )
        outro = "If you weren't expecting this, you can ignore it or reply to let us know."
    else:
        intro = 'Someone (hopefully you) requested a password reset for your account.'
        outro = "If you didn't request this, you can safely ignore this email."
    return (
        f'Bula {user.first_name},\n\n'
        f'{intro}\n\n'
        f'Reset your password here: {reset_url}\n\n'
        f'This link works once and expires after a while for your security. {outro}\n\n'
        f'Vinaka,\nThe Coconut Wireless Network Team'
    )


def _google_notice_body(user):
    return (
        f'Bula {user.first_name},\n\n'
        f'Someone (hopefully you) tried to reset the password for this email address, '
        f"but your Coconut Wireless Network account signs in with Google and doesn't have a "
        f'password. Use the "Continue with Google" button on the login page instead.\n\n'
        f"If you didn't request this, you can safely ignore this email.\n\n"
        f'Vinaka,\nThe Coconut Wireless Network Team'
    )


def send_password_reset_email(user, *, request=None, base_url=None, admin_initiated=False,
                              fail_silently=True, connection=None):
    """Email one user a reset link. Returns one of the outcome constants above.

    Self-service (admin_initiated=False): a Google-only account gets an
    explanatory email instead of a link, exactly as before.
    Admin-initiated: Google-only accounts are skipped — an unprompted
    "you use Google" email is just noise.
    """
    if not user.is_active or getattr(user, 'account_deleted_at', None):
        return SKIPPED_INACTIVE
    if not user.email:
        return SKIPPED_NO_EMAIL

    if is_google_only(user):
        if admin_initiated:
            return SKIPPED_GOOGLE_ONLY
        subject = 'About your Coconut Wireless Network account'
        body = _google_notice_body(user)
        outcome = SENT_GOOGLE_NOTICE
    else:
        subject = 'Reset your Coconut Wireless Network password'
        body = _reset_body(user, build_reset_url(user, request=request, base_url=base_url), admin_initiated)
        outcome = SENT_RESET_LINK

    try:
        sent = send_mail(
            subject=subject, message=body, from_email=_FROM(),
            recipient_list=[user.email], fail_silently=fail_silently, connection=connection,
        )
    except Exception:
        if not fail_silently:
            raise
        return FAILED
    return outcome if sent else FAILED


def send_bulk_password_resets(users, *, request=None, base_url=None):
    """Send admin-initiated reset links to many users over one SMTP
    connection. Returns {outcome: [user, ...]}. Never raises on a single
    bad address — that user is reported under FAILED and the rest carry on.
    """
    from django.core.mail import get_connection

    if request is None:
        resolve_base_url(base_url)  # fail fast, before anything is sent

    results = {}
    connection = get_connection(fail_silently=True)
    try:
        connection.open()
        for user in users:
            outcome = send_password_reset_email(
                user, request=request, base_url=base_url, admin_initiated=True,
                fail_silently=True, connection=connection,
            )
            results.setdefault(outcome, []).append(user)
    finally:
        connection.close()
    return results
