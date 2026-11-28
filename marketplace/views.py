"""
views.py — all marketplace views.

Privacy rule enforced here:
  PrivateReview is NEVER imported into this file.
  It only lives in admin.py.
"""
from django.contrib import messages as flash
from django.contrib.auth import authenticate, login, logout
from datetime import datetime
from decimal import Decimal
from functools import wraps
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.views.decorators.http import require_POST
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import DatabaseError, connection, transaction
from django.db.models import Avg, Count, F, Q
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme

from .constants import (
    MARKET_FOUNDING_CREDIT,
    MARKET_FOUNDING_SLOTS,
    PRIVATE_REVIEW_CRITERIA,
    PUBLIC_REVIEW_CRITERIA,
    TOWN_CHOICES,
)
from .forms import (
    AddSupplierRoleForm,
    AddTradieRoleForm,
    ChangePasswordForm,
    DeleteTaskForm,
    ClearLinkedLoginForm,
    ClientRegistrationForm,
    ContactSupportForm,
    ContentReportForm,
    DeleteAccountForm,
    GoogleSignupCompleteForm,
    LoginForm,
    MergeAccountForm,
    MarketListingForm,
    MarketOrderForm,
    MessageForm,
    NotificationPreferencesForm,
    PasswordResetRequestForm,
    PrivateReviewForm,
    PublicReviewForm,
    QuoteForm,
    QuotingAppointmentForm,
    ServiceAreaForm,
    SetNewPasswordForm,
    SupplierEnquiryForm,
    SupplierQuoteResponseForm,
    SupplierRegistrationForm,
    SupplyCategoriesForm,
    TaskDateForm,
    TaskForm,
    TradesForm,
    TradieRegistrationForm,
)
from .models import (
    TESTER_PROGRAM_DAYS,
    TesterEnrolment,
    TesterTask,
    ContentReport,
    ContractorReferral,
    Invoice,
    LinkedAccount,
    MarketListing,
    MarketOrder,
    Message,
    PlatformNotice,
    PlatformSettings,
    PromoCode,
    PublicReview,
    Quote,
    QuotingAppointment,
    QuotingAppointmentSlot,
    ServiceSearch,
    SocialAccount,
    SupportMessage,
    Sponsor,
    UserBlock,
    SupplierEnquiry,
    SupplierProfile,
    SupplierMessage,
    SupplierQuote,
    SupplyCategory,
    Task,
    TermsAcceptance,
    TradeCategory,
    TradieProfile,
    User,
)
from . import testers, workspaces
from google.auth.transport import requests as google_requests
from google.oauth2 import id_token as google_id_token
from .utils import (
    calculate_market_price_per_unit,
    calculate_market_take_home,
    calculate_platform_fee,
    calculate_quote_from_take_home,
    create_platform_fee_for_task,
    get_active_platform_settings,
    get_tradie_billing_summary,
    notify_admin,
    notify_buyer_market_order_update,
    notify_client_new_quote,
    notify_client_new_supplier_quote,
    notify_matching_tradies_new_job,
    notify_message_recipient,
    notify_seller_new_market_order,
    notify_supplier_new_enquiry,
    notify_supplier_quote_response,
    send_fcm_push,
    send_welcome_notice,
)


# ── Helpers ───────────────────────────────────────────────────────────────────

def _pagination_querystring_prefix(request):
    """The current GET querystring with `page` stripped out, so pagination
    links can preserve active filters (?q=...&town=...) instead of
    resetting them when moving between pages."""
    qs = request.GET.copy()
    qs.pop('page', None)
    encoded = qs.urlencode()
    return f'{encoded}&' if encoded else ''


def _client_ip(request):
    return request.META.get('REMOTE_ADDR') or 'unknown'


def _rate_limited(request, key_prefix, max_attempts, window_seconds):
    """Simple cache-based rate limiter, keyed by client IP. Uses Django's
    configured cache (LocMemCache by default here — per-process, not
    perfectly precise across multiple gunicorn workers, but a real
    deterrent against scripted abuse with zero new infrastructure).
    Returns True if this caller has exceeded the limit and should be
    blocked."""
    from django.core.cache import cache
    key = f'ratelimit:{key_prefix}:{_client_ip(request)}'
    try:
        attempts = cache.incr(key)
    except ValueError:
        cache.set(key, 1, window_seconds)
        attempts = 1
    return attempts > max_attempts


def _require_role(request, role):
    if not request.user.is_authenticated or request.user.role != role:
        raise PermissionDenied


def beta_feature(flag_name):
    """
    Gate a view behind a not-yet-launched settings flag, with a bypass for
    staff and users flagged User.is_tester=True — the "let testers preview
    unlaunched features" mechanism. 404s rather than redirecting, matching
    the existing FACEBOOK_LOGIN_ENABLED-style flags elsewhere in this file:
    a gated URL should look like it doesn't exist yet to anyone who isn't
    allowed to see it, not like a locked door.
    """
    def decorator(view_func):
        @wraps(view_func)
        def wrapped(request, *args, **kwargs):
            if getattr(settings, flag_name) or (
                request.user.is_authenticated and request.user.can_preview_unlaunched_features()
            ):
                return view_func(request, *args, **kwargs)
            raise Http404
        return wrapped
    return decorator


def _require_task_poster(request):
    """Gate for actions on a task the requesting user posted. Both clients
    and local professionals can post tasks — a tradie who needs another
    local pro doesn't need a second account for it — so this allows either
    role. Ownership of the specific task is still enforced separately by
    each view's client=request.user queryset filter."""
    if not request.user.is_authenticated or request.user.role not in (User.ROLE_CLIENT, User.ROLE_TRADIE):
        raise PermissionDenied


def _get_tradie_profile(user):
    try:
        return user.tradie_profile
    except TradieProfile.DoesNotExist:
        return None


def _require_quoting_tradie(request):
    """Gate for actions that place a quote/appointment request. Pending
    tradies are allowed through (they can quote while awaiting verification —
    clients see a pending badge) — only rejected/suspended accounts, and
    Electrical/Plumbing/Aircon tradies whose safety documents haven't been reviewed
    yet, are blocked. See TradieProfile.can_quote()/quote_block_reason()."""
    if not request.user.is_authenticated:
        raise PermissionDenied
    if request.user.role != User.ROLE_TRADIE:
        flash.error(request, 'Only local professional accounts can access this action.')
        return redirect('dashboard')
    profile = _get_tradie_profile(request.user)
    if not profile:
        flash.warning(request, 'Your local professional profile could not be found. Please contact support.')
        return redirect('tradie_dashboard')
    if not profile.can_quote():
        flash.error(request, profile.quote_block_reason())
        return redirect('tradie_dashboard')
    return None


def _task_conversation_parties(task):
    """Everyone eligible to message about this task: the client, the
    assigned tradie, anyone who's quoted, and anyone who's requested a
    quoting appointment — regardless of quote/appointment status, since a
    withdrawn/rejected quote shouldn't retroactively lock someone out of
    a conversation they were already legitimately part of."""
    ids = {task.client_id}
    if task.assigned_tradie_id:
        ids.add(task.assigned_tradie_id)
    ids.update(task.quotes.values_list('tradie_id', flat=True))
    ids.update(task.quoting_appointments.values_list('provider_id', flat=True))
    return ids


def _build_conversations(user):
    """Return a list of dicts describing each unique (task, other_user) conversation,
    ordered by most-recent message first."""
    msgs = (
        Message.objects.filter(Q(sender=user) | Q(recipient=user))
        .select_related('task', 'sender', 'recipient')
        .order_by('-created_at')
    )
    seen = set()
    convs = []
    for msg in msgs:
        other = msg.recipient if msg.sender == user else msg.sender
        key = (msg.task_id, other.pk)
        if key not in seen:
            seen.add(key)
            convs.append({'task': msg.task, 'other': other, 'last_msg': msg})
    return convs


# ── Static pages ─────────────────────────────────────────────────────────────

def home(request):
    return render(request, 'marketplace/home.html', {
        'sponsors': Sponsor.get_active_for_placement('homepage'),
    })


def how_it_works(request):
    return render(request, 'marketplace/how_it_works.html', {
        'sponsors': Sponsor.get_active_for_placement('how_it_works'),
    })


def terms(request):
    return render(request, 'marketplace/terms.html')


def privacy(request):
    return render(request, 'marketplace/privacy.html')


def child_safety(request):
    return render(request, 'marketplace/child_safety.html')


def contact_support(request):
    """
    Sitewide "Contact" page (footer link, and a dashboard sidebar link for
    logged-in users since the footer is hidden inside the dashboard layout).
    Includes a "Report a problem" topic alongside general inquiries. Lets
    clients and local professionals send a message straight to the admin
    inbox, Reply-To set to their own address so replying from the admin's
    inbox goes directly back to them.
    """
    if request.method == 'POST':
        if _rate_limited(request, 'contact_support', max_attempts=5, window_seconds=3600):
            flash.error(request, "You've sent several messages recently — please wait a bit before sending another.")
            return redirect('contact_support')
        form = ContactSupportForm(request.POST)
        if form.is_valid():
            cd = form.cleaned_data
            if request.user.is_authenticated:
                who = f'{request.user.full_name} ({request.user.email}, {request.user.get_role_display()})'
            else:
                who = f'{cd["name"]} ({cd["email"]}) — not logged in'
            # Saved first so the admin Support Inbox always has it, even if the
            # alert email below fails or ADMIN_EMAIL isn't configured.
            support_message = SupportMessage.objects.create(
                topic=cd['topic'],
                name=cd['name'],
                email=cd['email'],
                subject=cd['subject'],
                message=cd['message'],
                user=request.user if request.user.is_authenticated else None,
            )
            is_child_safety = support_message.is_child_safety
            topic_label = support_message.get_topic_display()
            subject_prefix = 'URGENT — Child safety concern' if is_child_safety else topic_label
            admin_url = request.build_absolute_uri(
                reverse('admin:marketplace_supportmessage_change', args=[support_message.pk])
            )
            sent = notify_admin(
                subject=f'[{subject_prefix}] {cd["subject"]}',
                body=(
                    f'From: {who}\n'
                    f'Topic: {topic_label}\n'
                    f'Time: {timezone.now().strftime("%d %B %Y, %H:%M")} UTC\n\n'
                    f'{cd["message"]}\n\n'
                    f'Open in the Support Inbox: {admin_url}\n'
                    'Reply to this email to answer the sender directly.'
                ),
                reply_to=[cd['email']],
                # Same routing as child safety Content Reports: straight to
                # the designated child safety contact.
                to_email=settings.CHILD_SAFETY_CONTACT_EMAIL if is_child_safety else None,
            )
            if sent:
                SupportMessage.objects.filter(pk=support_message.pk).update(email_alert_sent=True)
            flash.success(request, "Thanks for reaching out — we've been notified and will be in touch soon.")
            return redirect('contact_support')
        for error_list in form.errors.values():
            for message in error_list:
                flash.error(request, message)
    else:
        initial = {}
        if request.user.is_authenticated:
            initial = {'name': request.user.full_name, 'email': request.user.email}
        requested_topic = request.GET.get('topic')
        if requested_topic in dict(ContactSupportForm.TOPIC_CHOICES):
            initial['topic'] = requested_topic
        form = ContactSupportForm(initial=initial)

    return render(request, 'marketplace/support_contact.html', {'form': form})


def healthz(request):
    try:
        with connection.cursor() as cursor:
            cursor.execute('SELECT 1')
            cursor.fetchone()
    except DatabaseError:
        return JsonResponse({'status': 'error'}, status=503)
    return JsonResponse({'status': 'ok'})


# ── Auth ──────────────────────────────────────────────────────────────────────

AGE_GATE_RETRY_LOCKOUT_SECONDS = 24 * 60 * 60


def _age_gate_locked(request):
    """True if this session already failed the under-16 age floor within
    the last 24h — Google Play's age-screen neutrality requirement expects
    a rejected session not be able to just retry with a different DOB
    hoping for a passing answer."""
    failed_at = request.session.get('age_gate_failed_at')
    if not failed_at:
        return False
    return (timezone.now() - datetime.fromisoformat(failed_at)).total_seconds() < AGE_GATE_RETRY_LOCKOUT_SECONDS


# ── Google Sign-In ────────────────────────────────────────────────────────────
# Google Identity Services hands the browser a signed ID token (JWT); this
# verifies it server-side with google-auth and never trusts anything else the
# browser sends alongside it. Provider-generic model (SocialAccount) and a
# JSON-in/JSON-out endpoint so the same plumbing serves the eventual Facebook
# Login work and the Android app's native Google Sign-In unchanged.

PENDING_SOCIAL_SIGNUP_TTL_SECONDS = 30 * 60


def _google_audiences():
    return [aud for aud in (settings.GOOGLE_OAUTH_CLIENT_ID, settings.GOOGLE_OAUTH_ANDROID_CLIENT_ID) if aud]


def _google_nonce(request):
    """Session-held, single-use-per-render nonce checked against the GIS
    token's own nonce claim — closes a token-replay gap. Only touches the
    session on the auth pages that actually render the button, not globally,
    so turning the feature on doesn't hand every anonymous visitor a session
    cookie on every page."""
    if not settings.GOOGLE_LOGIN_ENABLED:
        return ''
    nonce = request.session.get('google_auth_nonce', '')
    if not nonce:
        import secrets
        nonce = secrets.token_urlsafe(16)
        request.session['google_auth_nonce'] = nonce
    return nonce


def _safe_google_redirect(request, next_url):
    if next_url and url_has_allowed_host_and_scheme(
        next_url, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return next_url
    return reverse('dashboard')


def _verify_google_credential(credential, expected_nonce):
    """Raises ValueError (caught by the caller, logged to Sentry, never
    surfaced to the user) on any failure: bad signature, expired token
    (both from verify_oauth2_token itself), wrong issuer, wrong audience, or
    a nonce that doesn't match this session's."""
    claims = google_id_token.verify_oauth2_token(credential, google_requests.Request())
    if claims.get('iss') not in ('accounts.google.com', 'https://accounts.google.com'):
        raise ValueError(f"unexpected issuer: {claims.get('iss')!r}")
    if claims.get('aud') not in _google_audiences():
        raise ValueError(f"unexpected audience: {claims.get('aud')!r}")
    if expected_nonce and claims.get('nonce') != expected_nonce:
        raise ValueError('nonce mismatch')
    return claims


def _split_google_name(claims, email):
    given_name = (claims.get('given_name') or '').strip()
    family_name = (claims.get('family_name') or '').strip()
    if not given_name and not family_name:
        parts = (claims.get('name') or '').strip().split(' ', 1)
        given_name = parts[0] if parts and parts[0] else ''
        family_name = parts[1] if len(parts) > 1 else ''
    if not given_name:
        given_name = email.split('@', 1)[0]
    return given_name, family_name


def google_auth(request):
    """POST /auth/google/ — receives the GIS ID token from the browser (or,
    later, the Android app) and resolves it to a login, an account link, or
    a hand-off to google_signup_complete. Returns JSON always, even on
    failure, so the calling JS can show an inline error without a page
    flash. 404s (not 403) when unlaunched, matching the FACEBOOK_LOGIN_ENABLED-
    style flags elsewhere: an unlaunched feature should look like it doesn't
    exist yet."""
    if not settings.GOOGLE_LOGIN_ENABLED or not settings.GOOGLE_OAUTH_CLIENT_ID:
        raise Http404
    if request.user.is_authenticated:
        return JsonResponse({'redirect': reverse('dashboard')})

    from django.core.cache import cache
    limit_key = f'ratelimit:google_auth:{_client_ip(request)}'
    if cache.get(limit_key, 0) >= 10:
        return JsonResponse({'error': 'Too many attempts. Please wait a few minutes and try again.'}, status=429)

    import json
    try:
        payload = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({'error': 'Invalid request.'}, status=400)

    credential = (payload.get('credential') or '').strip()
    next_url = payload.get('next') or ''
    role_hint = payload.get('role') or ''
    if not credential:
        return JsonResponse({'error': 'Missing Google credential.'}, status=400)

    def _record_failure():
        try:
            cache.incr(limit_key)
        except ValueError:
            cache.set(limit_key, 1, 900)

    generic_error = JsonResponse({'error': "We couldn't sign you in with Google. Please try again."}, status=400)

    expected_nonce = request.session.get('google_auth_nonce', '')
    request.session.pop('google_auth_nonce', None)
    try:
        claims = _verify_google_credential(credential, expected_nonce)
    except ValueError as exc:
        try:
            import sentry_sdk
            sentry_sdk.capture_exception(exc)
        except ImportError:
            pass
        _record_failure()
        return generic_error

    email = (claims.get('email') or '').lower()
    if not email:
        _record_failure()
        return generic_error
    if not claims.get('email_verified'):
        # Never let an unverified email match an existing account — that's
        # an account-takeover path, not just a UX nicety.
        _record_failure()
        return JsonResponse({'error': "We couldn't verify that Google account's email address."}, status=400)

    sub = claims['sub']

    # Outcome A: known SocialAccount — log straight in.
    social = SocialAccount.objects.filter(
        provider=SocialAccount.PROVIDER_GOOGLE, provider_uid=sub,
    ).select_related('user').first()
    if social:
        user = social.user
        if not user.is_active:
            _record_failure()
            return generic_error
        login(request, user)
        request.session.set_expiry(None)  # no "remember me" checkbox on the Google button
        social.last_login_at = timezone.now()
        social.save(update_fields=['last_login_at'])
        cache.delete(limit_key)
        flash.success(request, 'Signed in with Google.')
        return JsonResponse({'redirect': _safe_google_redirect(request, next_url)})

    # Outcome B: no SocialAccount, but a User exists with that email — link
    # and log in, EXCEPT staff/superuser accounts, which must never be
    # silently linkable (that would hand an attacker who registers a
    # matching Google address the admin account outright). Staff can still
    # link Google from account settings while already logged in.
    existing_user = User.objects.filter(email=email).first()
    if existing_user:
        if existing_user.is_active and not existing_user.is_staff and not existing_user.is_superuser:
            SocialAccount.objects.create(
                user=existing_user, provider=SocialAccount.PROVIDER_GOOGLE,
                provider_uid=sub, email=email, last_login_at=timezone.now(),
            )
            login(request, existing_user)
            request.session.set_expiry(None)
            cache.delete(limit_key)
            flash.success(request, 'Signed in with Google. Your existing Coconut Wireless account is now linked.')
            return JsonResponse({'redirect': _safe_google_redirect(request, next_url)})
        _record_failure()
        return JsonResponse({'error': 'Please sign in with your email and password.'}, status=400)

    # Outcome C: no match at all — new signup. Don't create a User yet; hold
    # the verified claims in session and hand off to the completion step.
    given_name, family_name = _split_google_name(claims, email)
    request.session['pending_social_signup'] = {
        'provider': SocialAccount.PROVIDER_GOOGLE,
        'uid': sub,
        'email': email,
        'first_name': given_name,
        'last_name': family_name,
        'created_at': timezone.now().isoformat(),
    }
    cache.delete(limit_key)
    complete_url = reverse('google_signup_complete')
    if role_hint in dict(GoogleSignupCompleteForm.ROLE_CHOICES):
        complete_url = f'{complete_url}?role={role_hint}'
    return JsonResponse({'redirect': complete_url})


def google_signup_complete(request):
    """GET/POST /auth/google/complete/ — collects what a brand-new Google
    signup still needs (role, DOB/guardian consent, mobile, town, terms)
    before the User row is actually created. Requires pending_social_signup
    in session; a missing/expired one sends the user back to log in again
    rather than rendering a form with nothing to complete."""
    if not settings.GOOGLE_LOGIN_ENABLED or not settings.GOOGLE_OAUTH_CLIENT_ID:
        raise Http404
    if request.user.is_authenticated:
        return redirect('dashboard')

    pending = request.session.get('pending_social_signup')
    stale = False
    if pending:
        created_at = datetime.fromisoformat(pending['created_at'])
        stale = (timezone.now() - created_at).total_seconds() > PENDING_SOCIAL_SIGNUP_TTL_SECONDS
    if not pending or stale:
        request.session.pop('pending_social_signup', None)
        flash.error(request, 'That took too long — please try signing in with Google again.')
        return redirect('login')

    email = pending['email']
    supplier_enabled = settings.SUPPLIERS_ENABLED
    role_param = request.GET.get('role', '')
    initial_role = role_param if role_param in dict(GoogleSignupCompleteForm.ROLE_CHOICES) else GoogleSignupCompleteForm.ROLE_CLIENT
    form_kwargs = dict(
        supplier_enabled=supplier_enabled,
        email=email,
        # The account created here is always a Client account regardless of
        # the role chosen below (tradie/supplier need document uploads a
        # Google token can't supply) — so the Client beta gate is the one
        # that applies, matching register_client.
        beta_gate_enabled=settings.BETA_GATE_CLIENT_SIGNUPS,
        initial={'role': initial_role},
    )

    if request.method == 'POST' and _age_gate_locked(request):
        flash.error(request, 'You must be at least 16 years old to create an account. If you entered your date of birth incorrectly, contact us via the Support page.')
        return render(request, 'marketplace/social_signup_complete.html', {
            'form': GoogleSignupCompleteForm(**form_kwargs), 'email': email, 'town_choices': TOWN_CHOICES,
        })

    form = GoogleSignupCompleteForm(request.POST or None, request.FILES or None, **form_kwargs)
    if request.method == 'POST' and form.is_valid():
        cd = form.cleaned_data
        with transaction.atomic():
            user = User.objects.create_user(
                email=email,
                password=None,
                first_name=pending.get('first_name') or '',
                last_name=pending.get('last_name') or '',
                mobile=cd['mobile'],
                town=cd['town'],
                role=User.ROLE_CLIENT,
                date_of_birth=cd['date_of_birth'],
                photo_id=cd['photo_id'],
            )
            if user.is_minor:
                user.guardian_name = cd.get('guardian_name', '').strip()
                user.guardian_contact = cd.get('guardian_contact', '').strip()
                user.guardian_consent_at = timezone.now()
                user.guardian_consent_ip = request.META.get('REMOTE_ADDR')
                user.save(update_fields=['guardian_name', 'guardian_contact', 'guardian_consent_at', 'guardian_consent_ip'])
            workspaces.ensure_user_capability(user)
            workspaces.create_client_workspace(user)
            SocialAccount.objects.create(
                user=user, provider=SocialAccount.PROVIDER_GOOGLE,
                provider_uid=pending['uid'], email=email, last_login_at=timezone.now(),
            )
            settings_obj = PlatformSettings.get_active()
            TermsAcceptance.objects.create(
                user=user,
                terms_version=settings_obj.terms_version if settings_obj else '1.0',
                ip_address=request.META.get('REMOTE_ADDR'),
                user_agent=request.META.get('HTTP_USER_AGENT', ''),
            )
        login(request, user)
        request.session.set_expiry(None)
        send_welcome_notice(user)
        testers.queue_welcome_prompt(request)
        del request.session['pending_social_signup']

        role = cd['role']
        if role == GoogleSignupCompleteForm.ROLE_TRADIE:
            flash.success(request, f'Bula, {user.first_name}! Your account is ready — next, set up your local professional profile.')
            return redirect('add_role_tradie')
        if role == GoogleSignupCompleteForm.ROLE_SUPPLIER:
            flash.success(request, f'Bula, {user.first_name}! Your account is ready — next, set up your supplier profile.')
            return redirect('add_role_supplier')
        flash.success(request, f'Bula, {user.first_name}! Your account is ready.')
        return redirect('client_dashboard')

    if request.method == 'POST' and getattr(form, 'under_age_rejected', False):
        request.session['age_gate_failed_at'] = timezone.now().isoformat()

    return render(request, 'marketplace/social_signup_complete.html', {
        'form': form, 'email': email, 'town_choices': TOWN_CHOICES,
    })


def register_client(request):
    if request.user.is_authenticated:
        return redirect('dashboard')
    if request.method == 'POST' and _age_gate_locked(request):
        flash.error(request, 'You must be at least 16 years old to create an account. If you entered your date of birth incorrectly, contact us via the Support page.')
        return render(request, 'marketplace/register_client.html', {
            'form': ClientRegistrationForm(),
            'closed_beta_enabled': settings.CLOSED_BETA_ENABLED,
            'beta_gate_clients': settings.BETA_GATE_CLIENT_SIGNUPS,
            'google_nonce': _google_nonce(request),
        })
    form = ClientRegistrationForm(request.POST or None, request.FILES or None)
    if request.method == 'POST' and form.is_valid():
        user = form.save(request=request)
        settings_obj = PlatformSettings.get_active()
        TermsAcceptance.objects.create(
            user=user,
            terms_version=settings_obj.terms_version if settings_obj else '1.0',
            ip_address=request.META.get('REMOTE_ADDR'),
            user_agent=request.META.get('HTTP_USER_AGENT', ''),
        )
        login(request, user)
        send_welcome_notice(user)
        testers.queue_welcome_prompt(request)
        flash.success(request, f'Bula, {user.first_name}! Your client account is ready.')
        if request.GET.get('next'):
            return redirect(_safe_google_redirect(request, request.GET['next']))
        return redirect('client_dashboard')
    if request.method == 'POST' and getattr(form, 'under_age_rejected', False):
        request.session['age_gate_failed_at'] = timezone.now().isoformat()
    return render(request, 'marketplace/register_client.html', {
        'form': form,
        'closed_beta_enabled': settings.CLOSED_BETA_ENABLED,
        'beta_gate_clients': settings.BETA_GATE_CLIENT_SIGNUPS,
        'google_nonce': _google_nonce(request),
    })


def register_tradie(request):
    if request.user.is_authenticated:
        return redirect('dashboard')
    form = TradieRegistrationForm(request.POST or None, request.FILES or None)
    if request.method == 'POST' and form.is_valid():
        try:
            user = form.save()
        except Exception as exc:
            import sys
            import traceback
            print(f'register_tradie: form.save() failed: {exc!r}', flush=True)
            traceback.print_exc()
            sys.stderr.flush()
            try:
                import sentry_sdk
                sentry_sdk.capture_exception(exc)
            except ImportError:
                pass
            flash.error(
                request,
                'Something went wrong creating your account (likely a document upload issue). '
                'Please try again — if it keeps failing, contact support.',
            )
            return render(request, 'marketplace/register_tradie.html', {
                'form': form,
                'trade_choices': TradeCategory.get_choices(),
                'town_choices': TOWN_CHOICES,
                'closed_beta_enabled': settings.CLOSED_BETA_ENABLED,
                'beta_gate_tradies': settings.BETA_GATE_TRADIE_SIGNUPS,
                'google_nonce': _google_nonce(request),
            })
        settings_obj = PlatformSettings.get_active()
        TermsAcceptance.objects.create(
            user=user,
            terms_version=settings_obj.terms_version if settings_obj else '1.0',
            ip_address=request.META.get('REMOTE_ADDR'),
            user_agent=request.META.get('HTTP_USER_AGENT', ''),
            accepted_platform_circumvention=form.cleaned_data.get('accepted_platform_circumvention', False),
            accepted_invoicing_terms=form.cleaned_data.get('accepted_invoicing_terms', False),
        )
        login(request, user)
        send_welcome_notice(user)
        testers.queue_welcome_prompt(request)
        try:
            approve_url = request.build_absolute_uri(
                reverse('admin:marketplace_tradieprofile_change', args=[user.tradie_profile.pk])
            )
        except Exception:
            approve_url = '(check /admin/marketplace/tradieprofile/)'
        notify_admin(
            subject=f'New local professional signup awaiting approval: {user.full_name}',
            body=(
                f'{user.full_name} ({user.email}) just registered as a local professional in {user.town}.\n\n'
                f'Their documents are pending review. Approve or reject here:\n{approve_url}'
            ),
        )
        flash.success(request, f'Bula, {user.first_name}! Your local professional account is created and pending document verification.')
        return redirect('tradie_dashboard')
    return render(request, 'marketplace/register_tradie.html', {
        'form': form,
        'trade_choices': TradeCategory.get_choices(),
        'town_choices': TOWN_CHOICES,
        'closed_beta_enabled': settings.CLOSED_BETA_ENABLED,
        'beta_gate_tradies': settings.BETA_GATE_TRADIE_SIGNUPS,
        'google_nonce': _google_nonce(request),
    })


def login_view(request):
    if request.user.is_authenticated:
        return redirect('dashboard')
    form = LoginForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        # Only failed attempts count against the limit — a user who
        # mistypes their password once shouldn't get blocked, but
        # unlimited guesses per IP was a real brute-force gap. Checked
        # (read-only) before the attempt, only incremented on failure,
        # cleared on success — not the generic _rate_limited() helper,
        # since that always increments on every call.
        from django.core.cache import cache
        limit_key = f'ratelimit:login:{_client_ip(request)}'
        if cache.get(limit_key, 0) >= 10:
            flash.error(request, 'Too many failed login attempts. Please wait a few minutes and try again.')
            return render(request, 'marketplace/login.html', {'form': form, 'google_nonce': _google_nonce(request)})
        cd   = form.cleaned_data
        user = authenticate(request, username=cd['email'], password=cd['password'])
        if user:
            login(request, user)
            # Unchecked -> session cookie, gone when the browser/app closes.
            # Checked -> persists for SESSION_COOKIE_AGE (Django default: 2
            # weeks), which is what keeps the Android WebView app's session
            # alive long enough to matter for message push notifications —
            # FCM delivery itself doesn't need a live session, but re-opening
            # the app to read/reply to what the notification was about does.
            request.session.set_expiry(0 if not cd.get('remember_me') else None)
            cache.delete(limit_key)
            # Same host-checked fallback as Google sign-in, so ?next= can't
            # bounce someone to an outside site after logging in.
            return redirect(_safe_google_redirect(request, request.GET.get('next', '')))
        else:
            try:
                cache.incr(limit_key)
            except ValueError:
                cache.set(limit_key, 1, 900)
            # Fires only for an account that genuinely has no usable
            # password AND has a Google login linked — never for a wrong
            # password on a real password account, so this can't be used to
            # enumerate which addresses are registered with passwords (it
            # only ever confirms "this address signs in with Google", which
            # is the specific thing we want to tell that person).
            candidate = User.objects.filter(email=cd['email'].lower()).first()
            if candidate and not candidate.has_usable_password() and candidate.social_accounts.filter(provider=SocialAccount.PROVIDER_GOOGLE).exists():
                flash.error(request, 'This account uses Google sign-in — tap Continue with Google above.')
            else:
                flash.error(request, 'Incorrect email or password.')
    return render(request, 'marketplace/login.html', {'form': form, 'google_nonce': _google_nonce(request)})


def logout_view(request):
    logout(request)
    return redirect('home')


def password_reset_request(request):
    """
    Deliberately shows the same success message whether or not the email
    matches an account, so this can't be used to enumerate registered
    emails. Uses Django's own token generator (User already extends
    AbstractUser) rather than inventing a new token scheme — the token is
    automatically invalidated once the password actually changes, since
    it's derived in part from the password hash.
    """
    if request.user.is_authenticated:
        return redirect('dashboard')
    form = PasswordResetRequestForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        if _rate_limited(request, 'password_reset_request', max_attempts=5, window_seconds=3600):
            # Same generic message as success, deliberately — this endpoint
            # must never reveal *why* an email wasn't sent, on top of never
            # revealing whether the address is registered.
            flash.success(request, "If that email is registered, we've sent a password reset link to it.")
            return redirect('login')
        email = form.cleaned_data['email'].lower()
        user = User.objects.filter(email=email).first()
        if user and user.is_active:
            from django.core.mail import send_mail

            # A Google-only account (no usable password) sends an
            # informational email instead of a reset link — never a reset
            # link, which would let this flow silently *add* a password to
            # an account that deliberately has none. The outward HTTP
            # response stays identical either way (see the flash below) so
            # this can't be used to enumerate which addresses use Google.
            if not user.has_usable_password() and user.social_accounts.filter(provider=SocialAccount.PROVIDER_GOOGLE).exists():
                send_mail(
                    subject='About your Coconut Wireless Network account',
                    message=(
                        f'Bula {user.first_name},\n\n'
                        f'Someone (hopefully you) tried to reset the password for this email address, '
                        f"but your Coconut Wireless Network account signs in with Google and doesn't have a "
                        f'password. Use the "Continue with Google" button on the login page instead.\n\n'
                        f"If you didn't request this, you can safely ignore this email.\n\n"
                        f'Vinaka,\nThe Coconut Wireless Network Team'
                    ),
                    from_email=getattr(settings, 'DEFAULT_FROM_EMAIL', 'noreply@coconutwireless.fj'),
                    recipient_list=[user.email],
                    fail_silently=True,
                )
            else:
                from django.contrib.auth.tokens import default_token_generator
                from django.utils.encoding import force_bytes
                from django.utils.http import urlsafe_base64_encode

                uidb64 = urlsafe_base64_encode(force_bytes(user.pk))
                token = default_token_generator.make_token(user)
                reset_url = request.build_absolute_uri(
                    reverse('password_reset_confirm', args=[uidb64, token])
                )
                send_mail(
                    subject='Reset your Coconut Wireless Network password',
                    message=(
                        f'Bula {user.first_name},\n\n'
                        f'Someone (hopefully you) requested a password reset for your account.\n\n'
                        f'Reset your password here: {reset_url}\n\n'
                        f"This link works once and expires after a while for your security. "
                        f"If you didn't request this, you can safely ignore this email.\n\n"
                        f'Vinaka,\nThe Coconut Wireless Network Team'
                    ),
                    from_email=getattr(settings, 'DEFAULT_FROM_EMAIL', 'noreply@coconutwireless.fj'),
                    recipient_list=[user.email],
                    fail_silently=True,
                )
        flash.success(request, "If that email is registered, we've sent a password reset link to it.")
        return redirect('login')
    return render(request, 'marketplace/password_reset_request.html', {'form': form})


def password_reset_confirm(request, uidb64, token):
    from django.contrib.auth.tokens import default_token_generator
    from django.utils.encoding import force_str
    from django.utils.http import urlsafe_base64_decode

    try:
        uid = force_str(urlsafe_base64_decode(uidb64))
        user = User.objects.get(pk=uid)
    except (TypeError, ValueError, OverflowError, User.DoesNotExist):
        user = None

    if user is None or not default_token_generator.check_token(user, token):
        flash.error(request, 'This password reset link is invalid or has expired. Please request a new one.')
        return redirect('password_reset_request')

    form = SetNewPasswordForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        user.set_password(form.cleaned_data['password'])
        user.save(update_fields=['password'])
        flash.success(request, 'Your password has been reset. You can now log in.')
        return redirect('login')
    return render(request, 'marketplace/password_reset_confirm.html', {'form': form})


@login_required
def dashboard(request):
    if request.user.role == User.ROLE_TRADIE:
        return redirect('tradie_dashboard')
    elif request.user.role == 'supplier':
        return redirect('supplier_dashboard')
    return redirect('client_dashboard')


# ── Client dashboard ──────────────────────────────────────────────────────────

@login_required
def client_dashboard(request):
    _require_role(request, User.ROLE_CLIENT)
    tasks = request.user.tasks.filter(removed_at__isnull=True).prefetch_related('quotes')
    ctx = {
        'open_tasks':      tasks.filter(status=Task.STATUS_OPEN),
        'assigned_tasks':  tasks.filter(status=Task.STATUS_ASSIGNED),
        'completed_tasks': tasks.filter(status=Task.STATUS_COMPLETED),
        'total_tasks':     tasks.count(),
        'new_quotes':      Quote.objects.filter(
            task__client=request.user, status=Quote.STATUS_PENDING
        ).count(),
        'appointments':    QuotingAppointment.objects.filter(client=request.user).select_related('task', 'provider').prefetch_related('slots').order_by('-created_at'),
        'sponsors':        Sponsor.get_active_for_placement('client_dashboard'),
        'role_tabs':       workspaces.get_role_tabs(request.user),
    }
    return render(request, 'marketplace/client_dashboard.html', ctx)


# ── Tradie dashboard ──────────────────────────────────────────────────────────

@login_required
def tradie_dashboard(request):
    _require_role(request, User.ROLE_TRADIE)
    profile = _get_tradie_profile(request.user)
    if not profile:
        flash.warning(request, 'Your local professional profile could not be found. Please contact support.')
        return redirect('contact_support')
    tradie_can_quote = profile.can_quote()

    nearby = Task.objects.none()
    if tradie_can_quote and profile.service_towns:
        nearby = (
            Task.objects.filter(
                status=Task.STATUS_OPEN,
                town__in=profile.service_towns,
            )
            .exclude(quotes__tradie=request.user)
            .exclude(client=request.user)  # local pros can post jobs too — don't suggest quoting on their own
            .order_by('-created_at')[:10]
        )

    my_quotes = (
        request.user.quotes
        .select_related('task', 'task__client')
        .order_by('-created_at')
    )

    # Local pros can post jobs too (e.g. needing another local pro themselves)
    # instead of needing a second client account — same Task.client FK either way.
    posted_tasks = request.user.tasks.filter(removed_at__isnull=True).prefetch_related('quotes')

    provider_appointments = request.user.provider_quoting_appointments.select_related('task', 'client').prefetch_related('slots').order_by('-created_at')
    ctx = {
        'profile':         profile,
        'pending_quotes':  my_quotes.filter(status=Quote.STATUS_PENDING),
        'accepted_quotes': my_quotes.filter(status=Quote.STATUS_ACCEPTED),
        'completed_tasks': request.user.assigned_tasks.filter(status=Task.STATUS_COMPLETED),
        'nearby_tasks':    nearby,
        'posted_open_tasks':      posted_tasks.filter(status=Task.STATUS_OPEN),
        'posted_assigned_tasks':  posted_tasks.filter(status=Task.STATUS_ASSIGNED),
        'posted_completed_tasks': posted_tasks.filter(status=Task.STATUS_COMPLETED),
        'posted_new_quotes':      Quote.objects.filter(task__client=request.user, status=Quote.STATUS_PENDING).count(),
        'review_count':    PublicReview.objects.filter(ratee=request.user).count(),
        'avg_rating':      (
            PublicReview.objects.filter(ratee=request.user)
            .aggregate(
                a=Avg('reliability_punctuality'), b=Avg('quote_price_accuracy'), c=Avg('value_for_money'),
                d=Avg('service_quality_workmanship'), e=Avg('communication_after_service'),
            )
        ),
        'appointments':    provider_appointments,
        'sponsors':        Sponsor.get_active_for_placement('tradie_dashboard'),
        'tradie_can_quote': tradie_can_quote,
        'role_tabs':       workspaces.get_role_tabs(request.user),
    }
    return render(request, 'marketplace/tradie_dashboard.html', ctx)


@login_required
def edit_service_area(request):
    _require_role(request, User.ROLE_TRADIE)
    profile = _get_tradie_profile(request.user)
    if not profile:
        flash.warning(request, 'Your local professional profile could not be found. Please contact support.')
        return redirect('tradie_dashboard')

    form = ServiceAreaForm(request.POST or None, instance=profile)
    if request.method == 'POST' and form.is_valid():
        form.save()
        flash.success(request, 'Your service area has been updated.')
        return redirect('tradie_dashboard')
    return render(request, 'marketplace/edit_service_area.html', {
        'form': form,
        'town_choices': TOWN_CHOICES,
    })


@login_required
def edit_trades(request):
    _require_role(request, User.ROLE_TRADIE)
    profile = _get_tradie_profile(request.user)
    if not profile:
        flash.warning(request, 'Your local professional profile could not be found. Please contact support.')
        return redirect('tradie_dashboard')

    form = TradesForm(request.POST or None, instance=profile)
    if request.method == 'POST' and form.is_valid():
        form.save()
        flash.success(request, 'Your services have been updated.')
        return redirect('tradie_dashboard')
    return render(request, 'marketplace/edit_categories.html', {
        'form': form,
        'field': form['trades'],
        'choices': TradeCategory.get_choices(),
        'page_title': 'My services',
        'page_sub': 'Select every service you offer. Jobs posted in these categories show up on your dashboard.',
        'save_label': 'Save services',
        'back_url': 'tradie_dashboard',
    })


@login_required
def billing(request):
    _require_role(request, User.ROLE_TRADIE)

    invoices = (
        request.user.invoices
        .prefetch_related('lines', 'lines__task', 'notifications')
        .order_by('-created_at')
    )

    ctx = {
        'invoices': invoices,
        'summary': get_tradie_billing_summary(request.user),
    }
    return render(request, 'marketplace/billing.html', ctx)


# ── Browse tasks ──────────────────────────────────────────────────────────────

def browse_tasks(request):
    qs = Task.objects.filter(status=Task.STATUS_OPEN).select_related('client').annotate(quote_count_annotated=Count('quotes')).order_by('-created_at')
    category = request.GET.get('category', '').strip()
    keyword  = request.GET.get('q', '').strip()
    town     = request.GET.get('town', '').strip()
    if category:
        # A task can carry the filtered trade either as its primary category
        # or in its additional categories (M2M) — match either, not just the
        # primary, or a tradie filtering by a secondary trade wrongly sees
        # nothing. distinct() because the M2M join can duplicate rows.
        qs = qs.filter(Q(category=category) | Q(categories__slug=category)).distinct()
    if keyword:
        qs = qs.filter(Q(title__icontains=keyword) | Q(description__icontains=keyword))
    if town:
        qs = qs.filter(town=town)
    page_obj = Paginator(qs, 20).get_page(request.GET.get('page'))
    return render(request, 'marketplace/browse_tasks.html', {
        'tasks':           page_obj,
        'page_obj':        page_obj,
        'querystring_prefix': _pagination_querystring_prefix(request),
        'category_filter': category,
        'keyword_filter':  keyword,
        'town_filter':     town,
        'category_choices': TradeCategory.get_choices(),
        'town_choices':    TOWN_CHOICES,
        'sponsors':        Sponsor.get_active_for_placement('browse_tasks_sidebar'),
    })


# ── Browse local professionals ──────────────────────────────────────────────────

def resolve_trade_from_text(text):
    """Best-effort match of free text (e.g. 'electrician') to a TradeCategory,
    so a homepage search for a profession narrows the provider directory by
    trade rather than only keyword-matching provider names/bios. Returns the
    matched TradeCategory.slug, or None. The category list is small, so one
    light query beats trying to reuse get_choices()'s cached icon-prefixed
    labels, which aren't suitable for text matching.

    Tries, in order: exact name match, exact slug match, then — only when
    the whole query is a single word — substring either direction and a
    shared-prefix check.

    The prefix check exists because category names are stored in
    adjective/trade form ("Electrical", "Plumbing") while people search in
    profession-noun form ("electrician", "plumber") — those share a long
    common prefix but neither is a substring of the other, so substring
    matching alone misses the single most common real-world search pattern.

    The fuzzy tiers (substring, prefix) are restricted to single-word input
    because a multi-word business name that happens to mention a trade —
    "Joe's Plumbing" contains the substring "plumbing" — must NOT hijack
    that search into a bare category filter; it needs to fall through to
    the keyword/business-name search instead. A single exact word carries
    no such risk, so the exact-match tiers above are never restricted.
    """
    text = (text or '').strip().lower()
    if not text:
        return None
    categories = list(TradeCategory.objects.filter(active=True).values_list('slug', 'name'))
    for slug, name in categories:
        if name.lower() == text:
            return slug
    for slug, name in categories:
        if slug.lower() == text:
            return slug
    if len(text.split()) > 1:
        return None
    for slug, name in categories:
        name_lower = name.lower()
        if name_lower in text or text in name_lower:
            return slug
    for slug, name in categories:
        name_lower = name.lower()
        prefix_len = 0
        for a, b in zip(text, name_lower):
            if a != b:
                break
            prefix_len += 1
        shorter_len = min(len(text), len(name_lower))
        if prefix_len >= 4 and shorter_len and prefix_len / shorter_len >= 0.7:
            return slug
    return None


def browse_tradies(request):
    # Trade/town are JSONField lists — same cross-DB portability limitation
    # noted elsewhere (Sponsor.placements, MarketListing.available_dates):
    # containment queries don't behave identically on SQLite vs Postgres, so
    # those two filters are applied in Python over the already-narrowed
    # (optionally keyword-filtered) queryset rather than at the DB level.
    #
    # Pending tradies are shown too (with a "Pending verification" badge in
    # the template) — same "browse while awaiting verification" policy as
    # quoting itself (TradieProfile.can_quote()). Rejected/suspended accounts
    # are excluded outright.
    category = request.GET.get('category', '').strip()
    town     = request.GET.get('town', '').strip()
    keyword  = request.GET.get('q', '').strip()

    # An explicit ?category= (e.g. from the homepage's Popular services
    # cards) always wins. Otherwise, try to resolve free text like
    # "electrician" to a trade so the directory narrows by profession
    # instead of only keyword-matching provider names/bios.
    matched_trade = None
    matched_trade_obj = None
    resolved_slug = None
    if not category and keyword:
        resolved_slug = resolve_trade_from_text(keyword)
        if resolved_slug:
            category = resolved_slug
            matched_trade_obj = TradeCategory.objects.filter(slug=resolved_slug).first()
            matched_trade = matched_trade_obj.name if matched_trade_obj else None

    qs = (
        TradieProfile.objects.filter(
            verification_status__in=[TradieProfile.VERIFICATION_PENDING, TradieProfile.VERIFICATION_APPROVED]
        )
        .select_related('user')
        .order_by('verification_status', 'business_name')
    )
    if keyword and not resolved_slug:
        # Only fall back to the keyword search when it didn't resolve to a
        # trade — otherwise "electrician" would also filter out every
        # profile whose bio/name doesn't literally contain that word.
        qs = qs.filter(
            Q(business_name__icontains=keyword) | Q(bio__icontains=keyword)
            | Q(user__first_name__icontains=keyword) | Q(user__last_name__icontains=keyword)
        )

    profiles = list(qs)
    if category:
        profiles = [p for p in profiles if category in (p.trades or [])]
    if town:
        profiles = [p for p in profiles if town in (p.service_towns or [])]

    result_count = len(profiles)  # before pagination — the real match count for a search

    # Best-effort search logging for recruitment analytics (Privacy Policy —
    # first-party only, no IP/new personal data). One row per search, not
    # per pagination click, and only when a search was actually made.
    if (keyword or category or town) and not request.GET.get('page'):
        try:
            ServiceSearch.objects.create(
                query_text=keyword,
                matched_trade=matched_trade_obj,
                town=town,
                result_count=result_count,
                user=request.user if request.user.is_authenticated else None,
            )
        except Exception:
            pass

    page_obj = Paginator(profiles, 20).get_page(request.GET.get('page'))
    profiles = list(page_obj)

    # Bulk-aggregate ratings in a single query rather than the two per-profile
    # queries get_public_rating_breakdown()/public_completed_job_count() would
    # otherwise run (N+1) — scoped to just this page's profiles now that the
    # directory is paginated.
    rating_rows = (
        PublicReview.objects.filter(ratee_id__in=[p.user_id for p in profiles])
        .values('ratee_id')
        .annotate(
            avg_reliability=Avg('reliability_punctuality'), avg_price=Avg('quote_price_accuracy'),
            avg_value=Avg('value_for_money'), avg_quality=Avg('service_quality_workmanship'),
            avg_comm=Avg('communication_after_service'), avg_timeline=Avg('timeline_schedule_delivery'),
            review_count=Count('id'),
        )
    )
    rating_map = {}
    for row in rating_rows:
        total = sum(row[k] for k in (
            'avg_reliability', 'avg_price', 'avg_value', 'avg_quality', 'avg_comm', 'avg_timeline'
        ))
        rating_map[row['ratee_id']] = {'overall': round(total / 6, 1), 'count': row['review_count']}

    for p in profiles:
        r = rating_map.get(p.user_id)
        p.overall_rating = r['overall'] if r else None
        p.review_count = r['count'] if r else 0

    return render(request, 'marketplace/browse_tradies.html', {
        'profiles':         profiles,
        'page_obj':         page_obj,
        'querystring_prefix': _pagination_querystring_prefix(request),
        'category_filter':  category,
        'town_filter':      town,
        'keyword_filter':   keyword,
        'matched_trade':    matched_trade,
        'category_choices': TradeCategory.get_choices(),
        'town_choices':     TOWN_CHOICES,
    })


# ── Post task ─────────────────────────────────────────────────────────────────

@login_required
def post_task(request):
    _require_task_poster(request)
    form = TaskForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        budget = form.cleaned_data.get('budget')
        if request.user.is_minor and budget is not None and budget > settings.MINOR_TASK_BUDGET_CAP_FJD:
            flash.error(request, f'Client accounts for 16-17 year olds are capped at FJD ${settings.MINOR_TASK_BUDGET_CAP_FJD:.2f} per task.')
            return render(request, 'marketplace/post_task.html', {
                'form': form,
                'category_choices': TradeCategory.get_choices(),
            })
        task = form.save(commit=False)
        task.client = request.user
        task.client_workspace = workspaces.resolve_client_workspace_for_write(request.user, 'post_task')
        task.save()
        form.save_m2m()
        notify_matching_tradies_new_job(task)
        flash.success(request, 'Task posted! Local pros will start sending quotes soon.')
        return redirect('task_detail', pk=task.pk)
    return render(request, 'marketplace/post_task.html', {
        'form': form,
        'category_choices': TradeCategory.get_choices(),
    })


_EDITABLE_DATE_STATUSES = (Task.STATUS_OPEN, Task.STATUS_ASSIGNED, Task.STATUS_IN_PROGRESS)


@login_required
def edit_task_dates(request, pk):
    _require_task_poster(request)
    task = get_object_or_404(Task, pk=pk, client=request.user)
    if task.status not in _EDITABLE_DATE_STATUSES:
        flash.error(request, "This job's dates can no longer be changed.")
        return redirect('task_detail', pk=pk)
    form = TaskDateForm(request.POST or None, instance=task)
    if request.method == 'POST' and form.is_valid():
        form.save()
        flash.success(request, 'Job dates updated.')
        return redirect('task_detail', pk=pk)
    return render(request, 'marketplace/edit_task_dates.html', {'form': form, 'task': task})


@login_required
def delete_task(request, pk):
    """
    Let a poster delete their own open task, giving a reason. The task is
    kept (status cancelled, removed_at set) rather than erased, so quotes
    and messages stay on record for any circumvention review.

    "Found help elsewhere" + consent saves a ContractorReferral for the team
    to invite. "Found help elsewhere" without consent, or "Prefer not to
    say", quietly sets the platform circumvention flag and emails the admin;
    the poster sees the same confirmation either way.
    """
    _require_task_poster(request)
    task = get_object_or_404(Task, pk=pk, client=request.user, removed_at__isnull=True)
    if task.status != Task.STATUS_OPEN:
        flash.error(request, "This task can't be deleted because a local professional has already been hired.")
        return redirect('task_detail', pk=pk)

    form = DeleteTaskForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        cd = form.cleaned_data
        reason = cd['reason']
        reason_label = dict(Task.REMOVAL_REASON_CHOICES)[reason]
        shared_contractor = reason == Task.REMOVAL_FOUND_ELSEWHERE and cd['invite_contractor'] == 'yes'
        possible_circumvention = (
            reason == Task.REMOVAL_PREFER_NOT
            or (reason == Task.REMOVAL_FOUND_ELSEWHERE and cd['invite_contractor'] == 'no')
        )
        bidders = sorted({q.tradie.full_name or q.tradie.email for q in task.quotes.select_related('tradie')})

        with transaction.atomic():
            task.status = Task.STATUS_CANCELLED
            task.removed_at = timezone.now()
            task.removed_by = request.user
            task.removal_reason_code = reason
            task.removal_reason = f'Deleted by poster: {reason_label}'
            referral = None
            if shared_contractor:
                referral = ContractorReferral.objects.create(
                    task=task, referred_by=request.user,
                    contractor_name=cd['contractor_name'].strip(),
                    contractor_contact=cd['contractor_contact'].strip(),
                )
            if possible_circumvention:
                detail = ("declined to share the contractor's details"
                          if reason == Task.REMOVAL_FOUND_ELSEWHERE else 'chose not to give a reason')
                task.backdoor_monitoring_flag = True
                task.backdoor_reviewed = False
                task.backdoor_monitoring_note = (
                    f'Poster deleted this task and {detail}. '
                    f'Quotes received: {len(bidders)}{" (" + ", ".join(bidders) + ")" if bidders else ""}.'
                )
            task.save()
            task.quotes.filter(status=Quote.STATUS_PENDING).update(status=Quote.STATUS_DECLINED)
            task.quoting_appointments.filter(status__in=[
                QuotingAppointment.STATUS_REQUESTED,
                QuotingAppointment.STATUS_ALTERNATIVE_PROPOSED,
                QuotingAppointment.STATUS_ACCEPTED,
            ]).update(status=QuotingAppointment.STATUS_CANCELLED)

        task_admin_url = request.build_absolute_uri(reverse('admin:marketplace_task_change', args=[task.pk]))
        if referral:
            notify_admin(
                f'Contractor referral: {referral.contractor_name}',
                f'{request.user.full_name} ({request.user.email}) deleted "{task.title}" after finding help '
                f'elsewhere, and agreed we can invite their contractor to join.\n\n'
                f'Contractor: {referral.contractor_name}\n'
                f'Contact: {referral.contractor_contact}\n\n'
                f'Task: {task_admin_url}',
            )
        if possible_circumvention:
            notify_admin(
                f'Possible platform circumvention: "{task.title}"',
                f'{request.user.full_name} ({request.user.email}) deleted "{task.title}" '
                f'with reason "{reason_label}". {task.backdoor_monitoring_note}\n\n'
                f'The task has been flagged for circumvention review: {task_admin_url}',
            )
        flash.success(request, 'Your task has been deleted.')
        return redirect('dashboard')

    return render(request, 'marketplace/delete_task.html', {'form': form, 'task': task})


# ── Task detail ───────────────────────────────────────────────────────────────

def task_detail(request, pk):
    task   = get_object_or_404(Task, pk=pk)
    quotes = task.quotes.select_related('tradie', 'tradie__tradie_profile').order_by('created_at')

    user_quote        = None
    can_quote         = False
    tradie_can_quote  = False
    can_accept        = False
    can_complete      = False
    can_rate_tradie   = False
    can_rate_client   = False
    client_has_rated  = False
    tradie_has_rated  = False

    founding_credit_balance = Decimal('0.00')
    if request.user.is_authenticated:
        u = request.user
        tradie_profile = _get_tradie_profile(u) if u.role == User.ROLE_TRADIE else None
        tradie_can_quote = tradie_profile.can_quote() if tradie_profile else False
        if tradie_profile and tradie_profile.is_founding_member:
            founding_credit_balance = tradie_profile.founding_member_credit_balance
        if u.role == User.ROLE_TRADIE and tradie_can_quote and task.status == Task.STATUS_OPEN and u != task.client:
            try:
                user_quote = quotes.get(tradie=u)
            except Quote.DoesNotExist:
                can_quote = True

        if u == task.client:
            if task.status == Task.STATUS_OPEN:
                can_accept = True
            if task.status == Task.STATUS_ASSIGNED:
                can_complete = True

    can_edit_dates = (
        request.user.is_authenticated
        and request.user == task.client
        and task.status in _EDITABLE_DATE_STATUSES
    )
    can_delete_task = (
        request.user.is_authenticated
        and request.user == task.client
        and task.status == Task.STATUS_OPEN
        and task.removed_at is None
    )

    appointments = task.quoting_appointments.select_related('provider', 'client', 'selected_slot').prefetch_related('slots').order_by('-created_at')
    can_book_appointment = (
        request.user.is_authenticated
        and request.user.role == User.ROLE_TRADIE
        and tradie_can_quote
        and task.status == Task.STATUS_OPEN
        and request.user != task.client
    )
    user_has_appointment = request.user.is_authenticated and appointments.filter(provider=request.user).exists()

    can_message_client = (
        request.user.is_authenticated and request.user != task.client and (
            bool(user_quote) or user_has_appointment or request.user == task.assigned_tradie
        )
    )

    if request.user.is_authenticated and task.status == Task.STATUS_COMPLETED:
        client_has_rated = PublicReview.objects.filter(task=task, rater=task.client).exists()
        if u == task.client:
            can_rate_tradie = not client_has_rated
        if task.assigned_tradie:
            tradie_has_rated = PublicReview.objects.filter(
                task=task, rater=task.assigned_tradie
            ).exists()
            # NOTE: tradie rates client via PrivateReview — that form is at rate_client URL
            if u == task.assigned_tradie:
                # Check via separate import-free approach: query PrivateReview via model
                from .models import PrivateReview as _PR
                tradie_has_rated = _PR.objects.filter(task=task, rater=u).exists()
                can_rate_client = not tradie_has_rated

    # Quotes: client sees all; tradie sees only their own; others see none
    visible_quotes = []
    if request.user.is_authenticated:
        if request.user == task.client:
            visible_quotes = list(quotes)
        elif request.user.role == User.ROLE_TRADIE:
            visible_quotes = [q for q in quotes if q.tradie == request.user]

    # Who posted a job is only shown to local pros (who need it to decide
    # whether to quote) and to the poster themselves — not to other clients
    # or anonymous visitors browsing open tasks.
    can_see_poster_identity = (
        request.user.is_authenticated
        and (request.user.role == User.ROLE_TRADIE or request.user == task.client)
    )

    return render(request, 'marketplace/task_detail.html', {
        'task':            task,
        'can_see_poster_identity': can_see_poster_identity,
        'quotes':          visible_quotes,
        'user_quote':      user_quote,
        'can_quote':       can_quote,
        'can_accept':      can_accept,
        'can_complete':    can_complete,
        'can_edit_dates':  can_edit_dates,
        'can_delete_task': can_delete_task,
        'can_rate_tradie': can_rate_tradie,
        'can_rate_client': can_rate_client,
        'client_has_rated': client_has_rated,
        'tradie_has_rated': tradie_has_rated,
        'quote_form':      QuoteForm() if can_quote else None,
        'platform_settings': get_active_platform_settings(),
        'submit_quote_url': reverse('submit_quote', args=[task.pk]),
        'appointments':    appointments,
        'can_book_appointment': can_book_appointment,
        'user_has_appointment': user_has_appointment,
        'can_message_client': can_message_client,
        'tradie_can_participate': tradie_can_quote,
        'sponsors':        Sponsor.get_active_for_placement('task_detail_sidebar'),
        'founding_credit_balance': founding_credit_balance,
        'check_promo_code_url': reverse('check_promo_code', args=[task.pk]),
        'is_blocked_with_client': (
            request.user.is_authenticated and UserBlock.exists_between(request.user, task.client)
        ),
    })


# ── Submit quote ──────────────────────────────────────────────────────────────

@login_required
def submit_quote(request, pk):
    approval_redirect = _require_quoting_tradie(request)
    if approval_redirect:
        return approval_redirect
    task = get_object_or_404(Task, pk=pk, status=Task.STATUS_OPEN)
    if task.client == request.user:
        flash.error(request, "You can't quote on your own job posting.")
        return redirect('task_detail', pk=pk)
    if Quote.objects.filter(task=task, tradie=request.user).exists():
        flash.error(request, 'You have already quoted on this task.')
        return redirect('task_detail', pk=pk)
    if task.client.is_minor and not request.POST.get('acknowledged_minor_client'):
        flash.error(request, 'You must confirm the under-18 client acknowledgement before quoting on this task.')
        return redirect('task_detail', pk=pk)
    form = QuoteForm(request.POST)
    if form.is_valid():
        q = form.save(commit=False)
        q.task   = task
        q.tradie = request.user
        q.acknowledged_minor_client = task.client.is_minor
        q.provider_workspace = workspaces.resolve_individual_provider_workspace_for_write(request.user, 'submit_quote')
        q.customer_facing_quote = q.price
        q.client_quote_total = q.price
        q.minimum_take_home_amount = form.cleaned_data.get('minimum_take_home_amount')

        # Discount selection — mutually exclusive, validated server-side
        # regardless of what the client-side calculator showed.
        promo_input = (form.cleaned_data.get('promo_code_input') or '').strip()
        if q.used_founding_credit and promo_input:
            flash.error(request, 'Choose either your founding member credit or a promo code, not both.')
            return redirect('task_detail', pk=pk)

        if q.used_founding_credit:
            profile = _get_tradie_profile(request.user)
            if not profile or not profile.is_founding_member or profile.founding_member_credit_balance <= 0:
                flash.error(request, 'Your founding member credit is not available.')
                return redirect('task_detail', pk=pk)

        promo = None
        if promo_input:
            promo = PromoCode.objects.filter(code__iexact=promo_input).first()
            if not promo or not promo.is_valid_now():
                flash.error(request, f'"{promo_input}" is not a valid or active promo code.')
                return redirect('task_detail', pk=pk)
            q.promo_code = promo

        settings = get_active_platform_settings()
        totals = None
        if q.price is not None and q.price > 0:
            fee_rate, fee_cap, _ = calculate_platform_fee(q.price, settings)
            q.success_fee_rate_at_quote_time = fee_rate
            q.success_fee_cap_at_quote_time = fee_cap
            q.large_job_threshold_at_quote_time = settings.large_job_threshold
            q.large_job_fee_rate_at_quote_time = settings.large_job_fee_rate
            q.fee_rule_applied = ''

            if q.price > settings.large_job_threshold:
                q.fee_rule_applied = f'Large job {settings.large_job_fee_rate}%'
            else:
                estimated_fee = (q.price * q.success_fee_rate_at_quote_time) / 100
                if estimated_fee > q.success_fee_cap_at_quote_time:
                    q.fee_rule_applied = f'Standard {q.success_fee_rate_at_quote_time}% / FJD ${q.success_fee_cap_at_quote_time} cap'
                else:
                    q.fee_rule_applied = f'Standard {q.success_fee_rate_at_quote_time}%'

            q.estimated_platform_fee = (q.price * (q.success_fee_rate_at_quote_time if q.price <= settings.large_job_threshold else q.large_job_fee_rate_at_quote_time) / 100)
            if q.price <= settings.large_job_threshold and q.estimated_platform_fee > q.success_fee_cap_at_quote_time:
                q.estimated_platform_fee = q.success_fee_cap_at_quote_time
            q.estimated_platform_fee = q.estimated_platform_fee.quantize(Decimal('0.01'))

            discount = Decimal('0.00')
            if q.used_founding_credit:
                profile = _get_tradie_profile(request.user)
                discount = min(profile.founding_member_credit_balance, q.estimated_platform_fee)
            elif promo:
                discount = promo.calculate_discount(q.estimated_platform_fee)
            q.estimated_discount_amount = discount.quantize(Decimal('0.01'))

            effective_fee = q.estimated_platform_fee - q.estimated_discount_amount
            after_fee = q.price - effective_fee
            # Mirror the live client-side calculator (task_detail.html), which
            # deducts VAT from what's left after the platform fee — VAT is
            # money the tradie collects on the client's behalf, not real
            # take-home. Previously this was only done in the JS preview,
            # so the number shown while quoting didn't match what was saved.
            if q.vat_applicable and q.vat_rate:
                vat_multiplier = Decimal('1') - (q.vat_rate / Decimal('100'))
                after_fee = after_fee * vat_multiplier
            q.estimated_provider_take_home = after_fee.quantize(Decimal('0.01'))
            q.estimated_tradie_take_home = q.estimated_provider_take_home
        q.save()
        notify_client_new_quote(q)
        flash.success(request, 'Quote submitted! The client will be in touch.')
    else:
        for error_list in form.errors.values():
            for message in error_list:
                flash.error(request, message)
    return redirect('task_detail', pk=pk)


@login_required
def check_promo_code(request, pk):
    """
    AJAX endpoint for the quote calculator: validate a promo code and report
    back its discount type/value so the client-side calculator can preview
    the discount. The real, authoritative check happens again in
    submit_quote() — this is UI feedback only, not the source of truth.
    """
    code = (request.GET.get('code') or '').strip()
    if not code:
        return JsonResponse({'valid': False, 'message': 'Enter a code.'})
    promo = PromoCode.objects.filter(code__iexact=code).first()
    if not promo or not promo.is_valid_now():
        return JsonResponse({'valid': False, 'message': 'Not a valid or active promo code.'})
    return JsonResponse({
        'valid': True,
        'discount_type': promo.discount_type,
        'discount_value': str(promo.discount_value),
        'message': (
            f'{promo.discount_value}% off the platform fee'
            if promo.discount_type == PromoCode.DISCOUNT_PERCENT
            else f'FJD ${promo.discount_value} off the platform fee'
        ),
    })


# ── Book quoting appointment ─────────────────────────────────────────────────

@login_required
def book_quoting_appointment(request, pk):
    approval_redirect = _require_quoting_tradie(request)
    if approval_redirect:
        return approval_redirect
    task = get_object_or_404(Task, pk=pk, status=Task.STATUS_OPEN)
    if task.client == request.user:
        flash.error(request, "You can't request a quoting appointment on your own job posting.")
        return redirect('task_detail', pk=pk)
    existing_appointments = task.quoting_appointments.filter(provider=request.user).prefetch_related('slots').order_by('-created_at')
    form = QuotingAppointmentForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        form.save(task, request.user)
        flash.success(request, 'Appointment request sent. The client can choose one of your proposed times.')
        return redirect('task_detail', pk=pk)
    return render(request, 'marketplace/book_quoting_appointment.html', {
        'task': task,
        'form': form,
        'existing_appointments': existing_appointments,
    })


@login_required
@require_POST
def accept_quoting_appointment_slot(request, pk, appt_pk, slot_pk):
    _require_task_poster(request)
    task = get_object_or_404(Task, pk=pk, client=request.user)
    appointment = get_object_or_404(QuotingAppointment, pk=appt_pk, task=task, status=QuotingAppointment.STATUS_REQUESTED)
    slot = get_object_or_404(QuotingAppointmentSlot, pk=slot_pk, quoting_appointment=appointment)
    appointment.status = QuotingAppointment.STATUS_ACCEPTED
    appointment.selected_slot = slot
    appointment.save()
    appointment.slots.update(is_selected=False)
    slot.is_selected = True
    slot.save()
    flash.success(request, 'Quoting appointment confirmed. Your local professional will see the accepted slot.')
    return redirect('task_detail', pk=pk)


@login_required
@require_POST
def decline_quoting_appointment(request, pk, appt_pk):
    _require_task_poster(request)
    task = get_object_or_404(Task, pk=pk, client=request.user)
    appointment = get_object_or_404(QuotingAppointment, pk=appt_pk, task=task, status=QuotingAppointment.STATUS_REQUESTED)
    appointment.status = QuotingAppointment.STATUS_DECLINED
    appointment.save()
    flash.success(request, 'You declined the appointment request. The local professional can send a new request if needed.')
    return redirect('task_detail', pk=pk)


@login_required
def suggest_alternative_appointment_times(request, pk, appt_pk):
    """The client's alternative to a flat decline: instead of rejecting the
    provider's proposed times outright, counter with 1-3 of their own.
    Reuses QuotingAppointmentForm — same shape (up to 3 date/start/end
    options plus a note) as the provider's original request, just tagged
    onto the existing appointment as PROPOSED_BY_CLIENT slots rather than
    creating a new QuotingAppointment."""
    _require_task_poster(request)
    task = get_object_or_404(Task, pk=pk, client=request.user)
    appointment = get_object_or_404(QuotingAppointment, pk=appt_pk, task=task, status=QuotingAppointment.STATUS_REQUESTED)
    form = QuotingAppointmentForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        for slot in form.cleaned_data['slots']:
            QuotingAppointmentSlot.objects.create(
                quoting_appointment=appointment,
                proposed_date=slot['date'], start_time=slot['start'], end_time=slot['end'],
                proposed_by=QuotingAppointmentSlot.PROPOSED_BY_CLIENT,
            )
        appointment.alternative_note = form.cleaned_data.get('appointment_note', '')
        appointment.status = QuotingAppointment.STATUS_ALTERNATIVE_PROPOSED
        appointment.save(update_fields=['alternative_note', 'status', 'updated_at'])
        flash.success(request, 'Your alternative times have been sent to the local professional.')
        return redirect('task_detail', pk=pk)
    return render(request, 'marketplace/suggest_alternative_appointment_times.html', {
        'task': task,
        'appointment': appointment,
        'form': form,
    })


@login_required
@require_POST
def accept_alternative_slot(request, pk, appt_pk, slot_pk):
    """Symmetric to accept_quoting_appointment_slot, reversed: the provider
    accepting one of the client's counter-proposed times instead."""
    approval_redirect = _require_quoting_tradie(request)
    if approval_redirect:
        return approval_redirect
    appointment = get_object_or_404(
        QuotingAppointment, pk=appt_pk, task__pk=pk, provider=request.user,
        status=QuotingAppointment.STATUS_ALTERNATIVE_PROPOSED,
    )
    slot = get_object_or_404(
        QuotingAppointmentSlot, pk=slot_pk, quoting_appointment=appointment,
        proposed_by=QuotingAppointmentSlot.PROPOSED_BY_CLIENT,
    )
    appointment.status = QuotingAppointment.STATUS_ACCEPTED
    appointment.selected_slot = slot
    appointment.save()
    appointment.slots.update(is_selected=False)
    slot.is_selected = True
    slot.save()
    flash.success(request, 'Quoting appointment confirmed at the client’s suggested time.')
    return redirect('task_detail', pk=pk)


@login_required
@require_POST
def decline_alternative_appointment(request, pk, appt_pk):
    """Provider declines the client's counter-proposed times too — ends
    this appointment request; they can send a fresh one if they still want
    to quote this job."""
    approval_redirect = _require_quoting_tradie(request)
    if approval_redirect:
        return approval_redirect
    appointment = get_object_or_404(
        QuotingAppointment, pk=appt_pk, task__pk=pk, provider=request.user,
        status=QuotingAppointment.STATUS_ALTERNATIVE_PROPOSED,
    )
    appointment.status = QuotingAppointment.STATUS_DECLINED
    appointment.save()
    flash.success(request, "You declined the client's alternative times. You can send a new appointment request if needed.")
    return redirect('task_detail', pk=pk)


@login_required
@require_POST
def cancel_quoting_appointment(request, pk, appt_pk):
    approval_redirect = _require_quoting_tradie(request)
    if approval_redirect:
        return approval_redirect
    appointment = get_object_or_404(QuotingAppointment, pk=appt_pk, task__pk=pk, provider=request.user, status=QuotingAppointment.STATUS_REQUESTED)
    appointment.status = QuotingAppointment.STATUS_CANCELLED
    appointment.save()
    flash.success(request, 'Your quoting appointment request has been cancelled.')
    return redirect('task_detail', pk=pk)


# ── Accept quote ──────────────────────────────────────────────────────────────

@login_required
def accept_quote(request, pk, qpk):
    _require_task_poster(request)
    task  = get_object_or_404(Task, pk=pk, client=request.user, status=Task.STATUS_OPEN)
    quote = get_object_or_404(Quote, pk=qpk, task=task, status=Quote.STATUS_PENDING)
    # Accept this quote, decline all others
    task.quotes.exclude(pk=qpk).update(status=Quote.STATUS_DECLINED)
    quote.status = Quote.STATUS_ACCEPTED
    quote.save()
    task.status          = Task.STATUS_ASSIGNED
    task.assigned_tradie = quote.tradie
    task.assigned_provider_workspace = quote.provider_workspace
    task.save()
    flash.success(request, f'Quote accepted! {quote.tradie.first_name} is assigned.')
    return redirect('task_detail', pk=pk)


# ── Complete task ─────────────────────────────────────────────────────────────

@login_required
def complete_task(request, pk):
    _require_task_poster(request)
    task = get_object_or_404(Task, pk=pk, client=request.user, status=Task.STATUS_ASSIGNED)
    task.status = Task.STATUS_COMPLETED
    task.completed_at = timezone.now()
    accepted_quote = task.quotes.filter(status=Quote.STATUS_ACCEPTED).first()
    if accepted_quote:
        task.final_job_value = accepted_quote.price
    task.save()
    if task.final_job_value is not None and not task.has_platform_fee():
        create_platform_fee_for_task(task, task.final_job_value)
    flash.success(request, 'Task marked as complete. Please leave a review!')
    return redirect('task_detail', pk=pk)


# ── Rate tradie (public review, client → tradie) ──────────────────────────────

@login_required
def rate_tradie(request, pk):
    _require_task_poster(request)
    task = get_object_or_404(Task, pk=pk, client=request.user, status=Task.STATUS_COMPLETED)
    if PublicReview.objects.filter(task=task, rater=request.user).exists():
        flash.info(request, 'You have already reviewed this job.')
        return redirect('task_detail', pk=pk)
    if not task.assigned_tradie:
        flash.error(request, 'This task has no assigned local professional to review.')
        return redirect('task_detail', pk=pk)
    form = PublicReviewForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        cd = form.cleaned_data
        PublicReview.objects.create(
            task=task,
            rater=request.user,
            ratee=task.assigned_tradie,
            reviewer_workspace=workspaces.resolve_client_workspace_for_write(request.user, 'rate_tradie:reviewer'),
            reviewed_workspace=workspaces.resolve_individual_provider_workspace_for_write(task.assigned_tradie, 'rate_tradie:reviewed'),
            reliability_punctuality   = int(cd['reliability_punctuality']),
            quote_price_accuracy      = int(cd['quote_price_accuracy']),
            value_for_money           = int(cd['value_for_money']),
            service_quality_workmanship = int(cd['service_quality_workmanship']),
            communication_after_service  = int(cd['communication_after_service']),
            timeline_schedule_delivery   = int(cd['timeline_schedule_delivery']),
            comment                    = cd.get('comment', ''),
        )
        flash.success(request, 'Vinaka! Your review has been posted.')
        return redirect('tradie_profile', pk=task.assigned_tradie.pk)
    return render(request, 'marketplace/rate_tradie.html', {
        'task':     task,
        'form':     form,
        'criteria': PUBLIC_REVIEW_CRITERIA,
    })


# ── Rate client (private review, tradie → client) ────────────────────────────
# PrivateReview is imported here only via the models layer; no template ever sees it.

@login_required
def rate_client(request, pk):
    _require_role(request, User.ROLE_TRADIE)
    task = get_object_or_404(Task, pk=pk, assigned_tradie=request.user, status=Task.STATUS_COMPLETED)
    # Import PrivateReview locally so it CANNOT accidentally be passed to context
    from .models import PrivateReview
    if PrivateReview.objects.filter(task=task, rater=request.user).exists():
        flash.info(request, 'You have already submitted your feedback for this job.')
        return redirect('task_detail', pk=pk)
    form = PrivateReviewForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        cd = form.cleaned_data
        PrivateReview.objects.create(
            task=task,
            rater=request.user,
            ratee=task.client,
            reviewer_workspace=workspaces.resolve_individual_provider_workspace_for_write(request.user, 'rate_client:reviewer'),
            reviewed_workspace=workspaces.resolve_client_workspace_for_write(task.client, 'rate_client:reviewed'),
            access_readiness = int(cd['access_readiness']),
            scope_clarity    = int(cd['scope_clarity']),
            communication    = int(cd['communication']),
            payment          = int(cd['payment']),
            conduct          = int(cd['conduct']),
            comment          = cd.get('comment', ''),
        )
        flash.success(request, 'Feedback recorded. Vinaka!')
        return redirect('task_detail', pk=pk)
    # Pass criteria but NOT the PrivateReview model or any queryset
    return render(request, 'marketplace/rate_client.html', {
        'task':     task,
        'form':     form,
        'criteria': PRIVATE_REVIEW_CRITERIA,
    })


# ── Tradie profile ────────────────────────────────────────────────────────────

def tradie_profile(request, pk):
    tradie  = get_object_or_404(User, pk=pk, role=User.ROLE_TRADIE)
    profile = get_object_or_404(TradieProfile, user=tradie)
    reviews = PublicReview.objects.filter(ratee=tradie).select_related('rater', 'task').order_by('-created_at')
    count   = reviews.count()

    raw_avgs = reviews.aggregate(
        reliability_punctuality   = Avg('reliability_punctuality'),
        quote_price_accuracy      = Avg('quote_price_accuracy'),
        value_for_money           = Avg('value_for_money'),
        service_quality_workmanship = Avg('service_quality_workmanship'),
        communication_after_service  = Avg('communication_after_service'),
        timeline_schedule_delivery   = Avg('timeline_schedule_delivery'),
    )

    criteria_data = []
    total = 0
    for c in PUBLIC_REVIEW_CRITERIA:
        avg = raw_avgs.get(c['field']) or 0
        total += avg
        criteria_data.append({
            'label': c['label'],
            'field': c['field'],
            'avg':   round(avg, 1),
            'pct':   round(avg / 5 * 100),
        })
    overall = round(total / 6, 1) if count else 0

    is_blocked = request.user.is_authenticated and UserBlock.exists_between(request.user, tradie)
    return render(request, 'marketplace/tradie_profile.html', {
        'tradie':        tradie,
        'profile':       profile,
        'reviews':       reviews,
        'review_count':  count,
        'criteria_data': criteria_data,
        'overall':       overall,
        'jobs_done':     tradie.assigned_tasks.filter(status=Task.STATUS_COMPLETED).count(),
        'is_blocked':    is_blocked,
    })


# ── Notices ───────────────────────────────────────────────────────────────────

@login_required
def notices(request):
    return render(request, 'marketplace/notices.html', {
        'notices': PlatformNotice.objects.filter(recipient=request.user).order_by('-sent_at'),
    })


@login_required
def tester_tutorial(request):
    """The app tester's 14-day tutorial: today's task, every unlocked task,
    and their progress/streak. Testers who requested but aren't confirmed
    yet see a "waiting for confirmation" state."""
    enrolment = TesterEnrolment.objects.filter(user=request.user).first()
    if not enrolment:
        raise Http404
    testers.sync_streak(enrolment)  # a missed day puts them back on Day 1
    today_day = enrolment.current_day()
    completions = {c.task.day: c for c in enrolment.completions.select_related('task')}
    on_time = enrolment.on_time_days()
    days = []
    for task in TesterTask.objects.all():
        days.append({
            'task': task,
            'unlocked': task.day <= today_day,
            'is_today': task.day == today_day,
            'date': enrolment.date_for_day(task.day),
            'completion': completions.get(task.day),
            'on_time': task.day in on_time,
        })
    return render(request, 'marketplace/tester_tutorial.html', {
        'enrolment': enrolment,
        'days': days,
        'today_day': today_day,
        'total_days': TESTER_PROGRAM_DAYS,
        'completed_count': len(completions),
        'days_left': TESTER_PROGRAM_DAYS - len(completions),
        'restarted_today': enrolment.restarted_on == timezone.localdate(),
    })


@login_required
@require_POST
def tester_task_bubble_dismiss(request):
    """Closes the "today's task is waiting" pop-up bubble for the rest of
    today (it comes back tomorrow, or sooner on a fresh login)."""
    request.session['tester_task_bubble_dismissed'] = timezone.localdate().isoformat()
    return redirect(_safe_google_redirect(request, request.POST.get('next', '')))


@login_required
@require_POST
def tester_welcome(request):
    """Answers from the post-signup welcome bubble:
      yes       — "Are you an app tester?" Yes
      join      — "Do you want to be one?" Yes, with both requirements ticked
      no_thanks — not a tester and doesn't want to be (or closed the bubble)
    Every answer except an incomplete "join" dismisses the bubble."""
    choice = request.POST.get('choice', '')
    back = _safe_google_redirect(request, request.POST.get('next', ''))
    if choice == 'join':
        play_email = request.POST.get('confirmed_play_email') == 'on'
        android = request.POST.get('confirmed_android_device') == 'on'
        if not (play_email and android):
            flash.error(request, 'To become an app tester, please tick both requirements.')
            return redirect(back)
        testers.request_enrolment(
            request.user, request, source=TesterEnrolment.SOURCE_VOLUNTEER,
            confirmed_play_email=True, confirmed_android_device=True,
        )
    elif choice == 'yes':
        testers.request_enrolment(request.user, request, source=TesterEnrolment.SOURCE_INVITED)
    elif choice != 'no_thanks':
        return redirect(back)
    testers.dismiss_welcome_bubble(request.user)
    if choice in ('yes', 'join'):
        flash.success(request, "Vinaka! We'll confirm your app tester status and let you know when your 14 days start.")
    return redirect(back)


@login_required
@require_POST
def tester_complete_task(request, day):
    enrolment = get_object_or_404(TesterEnrolment, user=request.user)
    task = get_object_or_404(TesterTask, day=day)
    if testers.complete_task(enrolment, task, request.POST.get('feedback', '')[:2000]):
        flash.success(request, f'Day {day} marked as done — vinaka!')
    else:
        flash.error(request, "That task isn't available — only today's task can be marked as done.")
    return redirect('tester_tutorial')


@login_required
def notification_settings(request):
    form = NotificationPreferencesForm(request.POST or None, instance=request.user)
    if request.method == 'POST' and form.is_valid():
        form.save()
        flash.success(request, 'Notification preferences updated.')
        return redirect('notification_settings')
    return render(request, 'marketplace/notification_settings.html', {'form': form})


@login_required
@require_POST
def register_fcm_token(request):
    """Receive the FCM device token from the Android WebView app and store it."""
    import json
    try:
        data = json.loads(request.body)
        token = data.get('fcm_token', '').strip()
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({'ok': False, 'error': 'invalid json'}, status=400)
    if token:
        request.user.fcm_token = token
        request.user.save(update_fields=['fcm_token'])
    return JsonResponse({'ok': True})


@login_required
def change_password(request):
    form = ChangePasswordForm(request.POST or None, user=request.user)
    if request.method == 'POST' and form.is_valid():
        request.user.set_password(form.cleaned_data['new_password'])
        request.user.save(update_fields=['password'])
        # Without this, changing your own password logs you out immediately
        # afterward — Django compares the session's stored auth hash
        # (derived from the password) against the new one on the next
        # request and finds a mismatch.
        from django.contrib.auth import update_session_auth_hash
        update_session_auth_hash(request, request.user)
        flash.success(request, 'Your password has been changed.')
        return redirect('dashboard')
    return render(request, 'marketplace/change_password.html', {'form': form})


@login_required
def delete_account(request):
    """
    Self-service account deletion — required by both Apple's and Google's
    developer policies (an in-app *and* web-reachable way to delete an
    account, not just a support-ticket request). The row is anonymized and
    deactivated, never hard-deleted: Task/Quote/Invoice/PlatformFee/
    reviews/etc. all reference User and must survive for the financial and
    dispute record-keeping the Privacy Policy promises to retain.
    """
    form = DeleteAccountForm(request.POST or None, user=request.user)
    if request.method == 'POST' and form.is_valid():
        user = request.user
        with transaction.atomic():
            if hasattr(user, 'tradie_profile'):
                profile = user.tradie_profile
                profile.business_name = ''
                profile.tin = ''
                profile.bio = ''
                for field_name in ('tin_letter', 'business_licence', 'public_liability_insurance',
                                    'electrical_contractors_licence', 'plumber_licence', 'aircon_licence'):
                    file_field = getattr(profile, field_name)
                    if file_field:
                        file_field.delete(save=False)
                profile.save()
            if hasattr(user, 'supplier_profile'):
                profile = user.supplier_profile
                profile.business_name = ''
                profile.tin = ''
                profile.bio = ''
                for field_name in ('tin_letter', 'business_registration', 'import_export_licence'):
                    file_field = getattr(profile, field_name)
                    if file_field:
                        file_field.delete(save=False)
                profile.save()

            if user.photo_id:
                user.photo_id.delete(save=False)
            TesterEnrolment.objects.filter(user=user).exclude(
                status=TesterEnrolment.STATUS_COMPLETED,
            ).update(status=TesterEnrolment.STATUS_WITHDRAWN)
            user.email      = f'deleted-user-{user.pk}@deleted.coconutwireless.fj'
            user.first_name = ''
            user.last_name  = ''
            user.mobile     = ''
            user.town       = ''
            user.fcm_token  = ''
            user.set_unusable_password()
            user.is_active  = False
            user.account_deleted_at = timezone.now()
            user.save()
            # Deletion must actually be meaningful — a linked partner's tab-
            # switcher must never remain a side channel into this account
            # afterward. get_linked_users() also filters account_deleted_at
            # as a backstop, but removing the rows outright keeps the
            # LinkedAccount table itself free of stale references.
            LinkedAccount.objects.filter(Q(user_a=user) | Q(user_b=user)).delete()
        logout(request)
        flash.success(request, 'Your account has been deleted.')
        return redirect('home')
    return render(request, 'marketplace/delete_account.html', {'form': form})


# ── Multi-role accounts & account linking ────────────────────────────────────
# "Add a role" lets an existing user pick up a second profile (client/tradie/
# supplier) on the SAME User row — see workspaces.get_own_available_roles/
# switch_own_role. "Merge" links a second, already-existing User row via
# LinkedAccount — see workspaces.link_accounts/get_linked_users — after which
# switch_tab can swap the session's identity between them.

@login_required
def account_linking_hub(request):
    other_social_exists = SocialAccount.objects.filter(user=request.user).exclude(provider=SocialAccount.PROVIDER_GOOGLE).exists()
    return render(request, 'marketplace/account_linking_hub.html', {
        'held_roles': workspaces.get_own_available_roles(request.user),
        'google_account': request.user.social_accounts.filter(provider=SocialAccount.PROVIDER_GOOGLE).first(),
        'google_login_can_link': settings.GOOGLE_LOGIN_ENABLED and bool(settings.GOOGLE_OAUTH_CLIENT_ID),
        'google_nonce': _google_nonce(request),
        'can_unlink_google': request.user.has_usable_password() or other_social_exists,
    })


@login_required
@require_POST
def link_google_account(request):
    """POST /account/link/google/link/ — links Google to the CURRENT
    session's account. Requires a fresh verified token even though the user
    is already authenticated — this is deliberately the only way a staff
    account can gain a SocialAccount, since google_auth refuses to
    silently link staff/superuser accounts (see its outcome B)."""
    if not settings.GOOGLE_LOGIN_ENABLED or not settings.GOOGLE_OAUTH_CLIENT_ID:
        raise Http404
    import json
    try:
        payload = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return JsonResponse({'error': 'Invalid request.'}, status=400)

    credential = (payload.get('credential') or '').strip()
    if not credential:
        return JsonResponse({'error': 'Missing Google credential.'}, status=400)

    expected_nonce = request.session.get('google_auth_nonce', '')
    request.session.pop('google_auth_nonce', None)
    try:
        claims = _verify_google_credential(credential, expected_nonce)
    except ValueError as exc:
        try:
            import sentry_sdk
            sentry_sdk.capture_exception(exc)
        except ImportError:
            pass
        return JsonResponse({'error': "We couldn't verify that Google account. Please try again."}, status=400)

    if not claims.get('email_verified'):
        return JsonResponse({'error': "We couldn't verify that Google account's email address."}, status=400)

    sub = claims['sub']
    if SocialAccount.objects.filter(provider=SocialAccount.PROVIDER_GOOGLE, provider_uid=sub).exclude(user=request.user).exists():
        return JsonResponse({'error': 'That Google account is already linked to a different Coconut Wireless account.'}, status=400)

    SocialAccount.objects.update_or_create(
        provider=SocialAccount.PROVIDER_GOOGLE, user=request.user,
        defaults={'provider_uid': sub, 'email': (claims.get('email') or '').lower(), 'last_login_at': timezone.now()},
    )
    flash.success(request, 'Your Google account is now linked.')
    return JsonResponse({'redirect': reverse('account_linking_hub')})


@login_required
@require_POST
def unlink_google_account(request):
    social = SocialAccount.objects.filter(user=request.user, provider=SocialAccount.PROVIDER_GOOGLE).first()
    if not social:
        flash.error(request, 'No Google account is linked.')
        return redirect('account_linking_hub')
    other_social_exists = SocialAccount.objects.filter(user=request.user).exclude(pk=social.pk).exists()
    if not request.user.has_usable_password() and not other_social_exists:
        flash.error(request, 'Set a password first — unlinking Google would leave you with no way to log in.')
        return redirect('account_linking_hub')
    social.delete()
    flash.success(request, 'Your Google account has been unlinked.')
    return redirect('account_linking_hub')


@login_required
def add_role_choose(request):
    held = set(workspaces.get_own_available_roles(request.user))
    can_add_tradie = User.ROLE_TRADIE not in held
    can_add_supplier = User.ROLE_SUPPLIER not in held and (
        settings.SUPPLIERS_ENABLED or request.user.can_preview_unlaunched_features()
    )
    return render(request, 'marketplace/add_role_choose.html', {
        'can_add_tradie': can_add_tradie,
        'can_add_supplier': can_add_supplier,
        'nothing_to_add': not can_add_tradie and not can_add_supplier,
    })


@login_required
def add_role_tradie(request):
    if hasattr(request.user, 'tradie_profile'):
        raise PermissionDenied
    if request.user.is_minor:
        flash.error(request, "Local Professional accounts require you to be 18 or over. If you're 16 or 17 you can create a Client account.")
        return redirect('account_linking_hub')
    form = AddTradieRoleForm(request.POST or None, request.FILES or None, user=request.user)
    if request.method == 'POST' and form.is_valid():
        user = form.save()
        settings_obj = PlatformSettings.get_active()
        TermsAcceptance.objects.create(
            user=user,
            terms_version=settings_obj.terms_version if settings_obj else '1.0',
            ip_address=request.META.get('REMOTE_ADDR'),
            user_agent=request.META.get('HTTP_USER_AGENT', ''),
            accepted_platform_circumvention=form.cleaned_data.get('accepted_platform_circumvention', False),
            accepted_invoicing_terms=form.cleaned_data.get('accepted_invoicing_terms', False),
        )
        workspaces.switch_own_role(request, User.ROLE_TRADIE)
        flash.success(request, 'Your local professional account is set up and pending document verification.')
        return redirect('tradie_dashboard')
    return render(request, 'marketplace/add_role_tradie.html', {
        'form': form,
        'trade_choices': TradeCategory.get_choices(),
        'town_choices': TOWN_CHOICES,
    })


@beta_feature('SUPPLIERS_ENABLED')
@login_required
def add_role_supplier(request):
    if hasattr(request.user, 'supplier_profile'):
        raise PermissionDenied
    if request.user.is_minor:
        flash.error(request, "Supplier accounts require you to be 18 or over. If you're 16 or 17 you can create a Client account.")
        return redirect('account_linking_hub')
    form = AddSupplierRoleForm(request.POST or None, request.FILES or None, user=request.user)
    if request.method == 'POST' and form.is_valid():
        user = form.save()
        settings_obj = PlatformSettings.get_active()
        TermsAcceptance.objects.create(
            user=user,
            terms_version=settings_obj.terms_version if settings_obj else '1.0',
            ip_address=request.META.get('REMOTE_ADDR'),
            user_agent=request.META.get('HTTP_USER_AGENT', ''),
            accepted_platform_circumvention=False,
            accepted_invoicing_terms=False,
        )
        workspaces.switch_own_role(request, User.ROLE_SUPPLIER)
        flash.success(request, 'Your supplier account is set up and pending document verification.')
        return redirect('supplier_dashboard')
    return render(request, 'marketplace/add_role_supplier.html', {
        'form': form,
        'supply_choices': SupplyCategory.get_choices(),
        'town_choices': TOWN_CHOICES,
    })


@login_required
def merge_account(request):
    form = MergeAccountForm(request.POST or None, user=request.user)
    if request.method == 'POST':
        # Dual rate limiting: this endpoint is effectively a second login
        # form (it looks up an arbitrary email and checks a password), so a
        # logged-in attacker could otherwise use it as a password-guessing
        # oracle against target accounts they don't own. Both IP and the
        # requesting user's own id are limited.
        if _rate_limited(request, 'merge_account_ip', max_attempts=10, window_seconds=900) or \
           _rate_limited(request, f'merge_account_user:{request.user.pk}', max_attempts=10, window_seconds=900):
            flash.error(request, 'Too many attempts. Please wait a few minutes and try again.')
            return render(request, 'marketplace/merge_account.html', {'form': form})
        if form.is_valid():
            form.save()
            flash.success(request, 'Accounts linked — either login now reaches both.')
            return redirect('dashboard')
    return render(request, 'marketplace/merge_account.html', {'form': form})


@login_required
@require_POST
def switch_tab(request):
    """State-changing session-identity operation — POST only, never a GET
    link. The only input is target_user_id/target_role, both checked
    against a server-derived set (get_linked_users/get_own_available_roles)
    before anything happens — ownership of the target account was already
    proven once, at merge time, not re-checked here."""
    target_user_id = request.POST.get('target_user_id', '')
    target_role = request.POST.get('target_role', '')
    linked = {u.pk: u for u in workspaces.get_linked_users(request.user)}
    target_user = linked.get(int(target_user_id)) if target_user_id.isdigit() else None
    if not target_user or target_role not in workspaces.get_own_available_roles(target_user):
        raise PermissionDenied
    if target_user.pk != request.user.pk:
        login(request, target_user, backend='django.contrib.auth.backends.ModelBackend')
    workspaces.switch_own_role(request, target_role)
    return redirect('dashboard')


@login_required
def manage_linked_logins(request):
    linked = workspaces.get_linked_users(request.user)
    usable_count = sum(1 for u in linked if u.has_usable_password())
    rows = [{
        'user': u,
        'is_self': u.pk == request.user.pk,
        'usable': u.has_usable_password(),
        'can_clear': u.has_usable_password() and usable_count > 1,
        'form': ClearLinkedLoginForm(user=request.user),
    } for u in linked]
    return render(request, 'marketplace/manage_linked_logins.html', {'rows': rows})


@login_required
@require_POST
def clear_linked_login(request, user_id):
    linked = {u.pk: u for u in workspaces.get_linked_users(request.user)}
    target = linked.get(user_id)
    if not target:
        raise PermissionDenied
    # Recomputed fresh on every request — never trust a cached/stale count
    # for a decision this consequential (locking the account owner out).
    usable_count = sum(1 for u in linked.values() if u.has_usable_password())
    if target.has_usable_password() and usable_count <= 1:
        flash.error(request, 'At least one login must remain active.')
        return redirect('manage_linked_logins')
    form = ClearLinkedLoginForm(request.POST, user=request.user)
    if form.is_valid():
        target.set_unusable_password()
        target.save(update_fields=['password'])
        flash.success(request, f'{target.email} can no longer be used to log in directly.')
    else:
        flash.error(request, 'Incorrect password.')
    return redirect('manage_linked_logins')


# ── Content reporting & blocking ─────────────────────────────────────────────

@login_required
@require_POST
def report_content(request):
    """
    Generic report submission, posted from a "Report" button on a task,
    profile, or message thread (a hidden reported_user/report_type/task_id
    field identifies what's being reported). Always tied to a
    reported_user — the person whose conduct is being flagged — so staff
    always have someone to review in the admin.
    """
    reported_user_id = request.POST.get('reported_user')
    report_type = request.POST.get('report_type', ContentReport.TYPE_USER)
    task_id = request.POST.get('task_id')
    reference_note = (request.POST.get('reference_note') or '').strip()[:255]
    next_url = request.POST.get('next') or reverse('dashboard')

    reported_user = User.objects.filter(pk=reported_user_id).first() if reported_user_id else None
    if not reported_user or reported_user == request.user:
        flash.error(request, "Couldn't submit that report.")
        return redirect(next_url)

    task = Task.objects.filter(pk=task_id).first() if task_id else None

    form = ContentReportForm(request.POST)
    if form.is_valid():
        is_child_safety = form.cleaned_data['reason'] == ContentReport.REASON_CHILD_SAFETY
        report = ContentReport.objects.create(
            reporter=request.user,
            reported_user=reported_user,
            report_type=report_type if report_type in dict(ContentReport.TYPE_CHOICES) else ContentReport.TYPE_USER,
            task=task,
            reference_note=reference_note,
            reason=form.cleaned_data['reason'],
            details=form.cleaned_data['details'],
            escalated_at=timezone.now() if is_child_safety else None,
        )
        if is_child_safety:
            # Child safety reports are prioritised ahead of all other report
            # types (Terms §13.7 / Child Safety Standard) — notify the
            # designated child safety contact immediately rather than
            # waiting for the admin queue to be checked.
            notify_admin(
                subject=f'[URGENT — Child safety report #{report.pk}]',
                body=(
                    f'Reporter: {request.user.full_name} ({request.user.email})\n'
                    f'Reported user: {reported_user.full_name} ({reported_user.email})\n'
                    f'Type: {report.get_report_type_display()}\n'
                    f'Task: {task.title if task else "—"}\n'
                    f'Details: {form.cleaned_data["details"] or "(none provided)"}\n\n'
                    'Review immediately: '
                    f'{request.build_absolute_uri(reverse("admin:marketplace_contentreport_change", args=[report.pk]))}'
                ),
                to_email=settings.CHILD_SAFETY_CONTACT_EMAIL,
            )
        flash.success(request, 'Thanks — your report has been sent to our team for review.')
    else:
        flash.error(request, 'Please select a reason for your report.')
    return redirect(next_url)


@login_required
@require_POST
def block_user(request, pk):
    target = get_object_or_404(User, pk=pk)
    next_url = request.POST.get('next') or reverse('dashboard')
    if target == request.user:
        flash.error(request, "You can't block yourself.")
        return redirect(next_url)
    UserBlock.objects.get_or_create(blocker=request.user, blocked=target)
    flash.success(request, f'{target.full_name} has been blocked. You will no longer be able to message each other.')
    return redirect(next_url)


@login_required
@require_POST
def unblock_user(request, pk):
    UserBlock.objects.filter(blocker=request.user, blocked_id=pk).delete()
    flash.success(request, 'User unblocked.')
    return redirect(request.POST.get('next') or reverse('blocked_users'))


@login_required
def blocked_users(request):
    blocks = UserBlock.objects.filter(blocker=request.user).select_related('blocked').order_by('-created_at')
    return render(request, 'marketplace/blocked_users.html', {'blocks': blocks})


# ── Messages inbox ────────────────────────────────────────────────────────────

@login_required
def inbox(request):
    convs = _build_conversations(request.user)
    return render(request, 'marketplace/messages.html', {
        'conversations':  convs,
        'active_task':    None,
        'active_other':   None,
        'chat_messages':  [],
        'compose_form':   None,
    })


@login_required
def conversation(request, tpk, opk):
    task        = get_object_or_404(Task, pk=tpk)
    other_user  = get_object_or_404(User, pk=opk)
    # Both the requester AND the other party must actually be part of this
    # task — otherwise a logged-in user could message (or read messages
    # with) a complete stranger by guessing a user pk in the URL.
    u = request.user
    party_ids = _task_conversation_parties(task)
    if u.pk not in party_ids or other_user.pk not in party_ids:
        raise PermissionDenied

    blocked = UserBlock.exists_between(u, other_user)

    if request.method == 'POST':
        if blocked:
            flash.error(request, "You can't message this user.")
            return redirect('conversation', tpk=tpk, opk=opk)
        form = MessageForm(request.POST)
        if form.is_valid():
            msg = Message.objects.create(
                task=task, sender=u, recipient=other_user,
                body=form.cleaned_data['body'],
            )
            notify_message_recipient(msg)
        else:
            flash.error(request, "Message wasn't sent — it can't be empty.")
        return redirect('conversation', tpk=tpk, opk=opk)

    chat_messages = Message.objects.filter(
        task=task
    ).filter(
        Q(sender=u, recipient=other_user) | Q(sender=other_user, recipient=u)
    ).order_by('created_at')

    # Mark unread incoming messages as delivered + read now that the recipient is viewing them
    _now = timezone.now()
    unread_qs = chat_messages.filter(recipient=u, read_at__isnull=True)
    unread_qs.filter(delivered_at__isnull=True).update(delivered_at=_now)
    unread_qs.update(read_at=_now)

    convs = _build_conversations(u)
    return render(request, 'marketplace/messages.html', {
        'conversations': convs,
        'active_task':   task,
        'active_other':  other_user,
        'chat_messages': chat_messages,
        'compose_form':  MessageForm(),
        'is_blocked':    blocked,
    })


@login_required
@require_POST
def edit_message(request, pk):
    # Scoped to sender=request.user — only the author can edit their own
    # message, not the recipient or anyone else on the thread.
    message = get_object_or_404(Message, pk=pk, sender=request.user)
    if message.deleted_at:
        raise PermissionDenied
    new_body = request.POST.get('body', '').strip()
    if not new_body:
        flash.error(request, "Message can't be empty.")
    elif new_body != message.body:
        # The prior version is archived, never overwritten away — same
        # "keep the real record regardless of what either party did"
        # rationale as the soft-delete below.
        message.edit_history.append({'body': message.body, 'edited_at': timezone.now().isoformat()})
        message.edited_at = timezone.now()
        message.body = new_body
        message.save(update_fields=['body', 'edited_at', 'edit_history'])
    return redirect('conversation', tpk=message.task_id, opk=message.recipient_id)


@login_required
@require_POST
def delete_message(request, pk):
    message = get_object_or_404(Message, pk=pk, sender=request.user)
    if not message.deleted_at:
        # Soft delete only — body is left exactly as-is in the row. Only
        # deleted_at changes, which is what the template checks to show
        # "This message was deleted" instead of the real text.
        message.deleted_at = timezone.now()
        message.save(update_fields=['deleted_at'])
    return redirect('conversation', tpk=message.task_id, opk=message.recipient_id)


@login_required
def conversation_poll(request, tpk, opk):
    """
    Lightweight polling endpoint so an open thread picks up new messages
    (and read/delivered status changes on your own messages) without the
    full-page-reload this app otherwise relies on. Not websockets — the
    client just calls this every few seconds while the tab is open and
    visible. Same authorization as conversation() itself.
    """
    task = get_object_or_404(Task, pk=tpk)
    other_user = get_object_or_404(User, pk=opk)
    u = request.user
    party_ids = _task_conversation_parties(task)
    if u.pk not in party_ids or other_user.pk not in party_ids:
        raise PermissionDenied

    try:
        after_id = int(request.GET.get('after', 0))
    except (TypeError, ValueError):
        after_id = 0

    thread = Message.objects.filter(task=task).filter(
        Q(sender=u, recipient=other_user) | Q(sender=other_user, recipient=u)
    )

    new_ids = list(thread.filter(pk__gt=after_id).order_by('created_at').values_list('pk', flat=True))
    if new_ids:
        now = timezone.now()
        thread.filter(pk__in=new_ids, recipient=u, delivered_at__isnull=True).update(delivered_at=now)
        thread.filter(pk__in=new_ids, recipient=u, read_at__isnull=True).update(read_at=now)
    new_messages = Message.objects.filter(pk__in=new_ids).select_related('sender').order_by('created_at')

    # My own recent messages, re-rendered every poll so a Sent → Delivered →
    # Read transition shows up live too. There's no cheap way to know
    # exactly which ones the client's cached copy is now stale on (the
    # client only tracks the newest id it has, not a per-message status) —
    # so this just re-sends a bounded recent window every time rather than
    # trying to track deltas server-side. Cheap at this scale, and the
    # client only replaces DOM nodes whose content actually changed.
    own_recent = thread.filter(sender=u).exclude(pk__in=new_ids).select_related('sender').order_by('-created_at')[:20]

    def render_bubble(m):
        return render_to_string('marketplace/_message_bubble.html', {
            'msg': m, 'user': u, 'edit_url_name': 'edit_message', 'delete_url_name': 'delete_message',
        }, request=request)

    return JsonResponse({
        'new_html': ''.join(render_bubble(m) for m in new_messages),
        'updates': {m.pk: render_bubble(m) for m in own_recent},
        'latest_id': new_ids[-1] if new_ids else after_id,
    })


# ── Market (local professionals selling items/serves) ──────────────────────────

def market_browse(request):
    # Status + stock filtered at the DB level rather than loading every
    # active listing and checking in Python — same class of fix as the
    # earlier category_label N+1. Whether a listing's available_dates have
    # all lapsed can't be pushed into a JSONField query cross-DB (same
    # limitation as Sponsor.placements), so that one check runs in Python —
    # but only over the already-narrowed (active, in-stock) result set.
    listings = (
        MarketListing.objects.filter(status=MarketListing.STATUS_ACTIVE)
        .filter(units_sold__lt=F('units_available'))
        .select_related('seller')
    )
    category = request.GET.get('category', '').strip()
    food_type = request.GET.get('food_type', '').strip()
    if category:
        listings = listings.filter(category=category)
    if category == MarketListing.CATEGORY_FOOD and food_type:
        listings = listings.filter(food_type=food_type)
    listings = [l for l in listings if l.has_future_dates()]
    page_obj = Paginator(listings, 20).get_page(request.GET.get('page'))
    return render(request, 'marketplace/market_browse.html', {
        'listings': page_obj,
        'page_obj': page_obj,
        'querystring_prefix': _pagination_querystring_prefix(request),
        'category_choices': MarketListing.CATEGORY_CHOICES,
        'food_type_choices': MarketListing.FOOD_TYPE_CHOICES,
        'category_filter': category,
        'food_type_filter': food_type,
        'can_sell': request.user.is_authenticated and request.user.role in (User.ROLE_TRADIE, User.ROLE_CLIENT),
    })


def market_listing_detail(request, pk):
    listing = get_object_or_404(MarketListing.objects.select_related('seller'), pk=pk)
    order_form = None
    user_orders = []

    if request.user.is_authenticated:
        user_orders = list(
            MarketOrder.objects.filter(listing=listing, buyer=request.user).order_by('-created_at')
        )
        # Clients can now sell on the Market too, so a client viewing their
        # own listing must not see an order form for it.
        if request.user.role == User.ROLE_CLIENT and request.user != listing.seller and listing.is_purchasable():
            if request.method == 'POST':
                order_form = MarketOrderForm(request.POST, listing=listing)
                if order_form.is_valid():
                    cd = order_form.cleaned_data
                    with transaction.atomic():
                        locked = MarketListing.objects.select_for_update().get(pk=listing.pk)
                        if cd['quantity'] > locked.units_remaining():
                            flash.error(request, f'Only {locked.units_remaining()} left — someone may have just ordered.')
                            return redirect('market_listing_detail', pk=pk)
                        total_price = (locked.price_per_unit * cd['quantity']).quantize(Decimal('0.01'))
                        fee_amount = (total_price * locked.fee_rate_at_listing / Decimal('100')).quantize(Decimal('0.01'))
                        if locked.use_founding_credit:
                            seller_locked = User.objects.select_for_update().get(pk=locked.seller_id)
                            if seller_locked.is_market_founding_member and seller_locked.market_founding_credit_balance > 0:
                                discount = min(seller_locked.market_founding_credit_balance, fee_amount)
                                fee_amount -= discount
                                seller_locked.market_founding_credit_balance -= discount
                                seller_locked.save(update_fields=['market_founding_credit_balance'])
                        fee_amount -= testers.apply_fee_credit(locked.seller_id, fee_amount)
                        order = MarketOrder.objects.create(
                            listing=locked,
                            buyer=request.user,
                            quantity=cd['quantity'],
                            unit_price_at_order=locked.price_per_unit,
                            total_price=total_price,
                            platform_fee_amount=fee_amount,
                            fulfillment_method=cd['fulfillment_method'],
                            delivery_town=cd.get('delivery_town', ''),
                            requested_date=datetime.strptime(cd['requested_date'], '%Y-%m-%d').date(),
                            status=(
                                MarketOrder.STATUS_ACCEPTED
                                if locked.order_mode == MarketListing.ORDER_MODE_AUTO
                                else MarketOrder.STATUS_PENDING
                            ),
                        )
                        locked.units_sold += cd['quantity']
                        locked.save(update_fields=['units_sold'])
                    notify_seller_new_market_order(order)
                    flash.success(request, 'Order placed! ' + (
                        'Auto-accepted — the seller has been notified.'
                        if order.status == MarketOrder.STATUS_ACCEPTED
                        else 'Waiting on the seller to accept.'
                    ))
                    return redirect('market_listing_detail', pk=pk)
            else:
                order_form = MarketOrderForm(listing=listing)

    return render(request, 'marketplace/market_listing_detail.html', {
        'listing': listing,
        'order_form': order_form,
        'user_orders': user_orders,
        'can_order': (
            request.user.is_authenticated and request.user.role == User.ROLE_CLIENT
            and request.user != listing.seller and listing.is_purchasable()
        ),
    })


@login_required
def create_market_listing(request):
    # Both local professionals and clients can sell on the Market. Tradies
    # still go through the same verification gate as quoting (rejected/
    # suspended blocked); clients have no equivalent profile/status concept,
    # so any authenticated client account is allowed straight through.
    if request.user.role == User.ROLE_TRADIE:
        approval_redirect = _require_quoting_tradie(request)
        if approval_redirect:
            return approval_redirect
    elif request.user.role != User.ROLE_CLIENT:
        raise PermissionDenied

    # First MARKET_FOUNDING_SLOTS sellers to post a listing become Market
    # founding members — this is their first-ever listing and a slot is
    # still open. Only used to decide whether to show the credit checkbox;
    # the actual grant is re-checked for real (race-safe) at save time below.
    is_new_founder_eligible = (
        not request.user.is_market_founding_member
        and not MarketListing.objects.filter(seller=request.user).exists()
        and User.objects.filter(is_market_founding_member=True).count() < MARKET_FOUNDING_SLOTS
    )
    show_founding_credit = is_new_founder_eligible or (
        request.user.is_market_founding_member and request.user.market_founding_credit_balance > 0
    )

    form = MarketListingForm(request.POST or None, request.FILES or None)
    if not show_founding_credit:
        form.fields.pop('use_founding_credit', None)

    if request.method == 'POST' and form.is_valid():
        with transaction.atomic():
            listing = form.save(commit=False)
            listing.seller = request.user
            if is_new_founder_eligible:
                # Re-check under lock at save time — two sellers hitting
                # "first listing" concurrently must not both slip in under
                # the slot cap. Locking only the acting user's own row isn't
                # enough (two different users lock two different rows and
                # neither blocks the other) — lock the PlatformSettings
                # singleton as a shared mutex so the count-then-set check
                # below is fully serialized across every concurrent caller.
                PlatformSettings.objects.select_for_update().filter(pk=get_active_platform_settings().pk).exists()
                locked_user = User.objects.select_for_update().get(pk=request.user.pk)
                if (
                    not locked_user.is_market_founding_member
                    and User.objects.filter(is_market_founding_member=True).count() < MARKET_FOUNDING_SLOTS
                ):
                    locked_user.is_market_founding_member = True
                    locked_user.market_founding_credit_balance = Decimal(MARKET_FOUNDING_CREDIT)
                    locked_user.save(update_fields=['is_market_founding_member', 'market_founding_credit_balance'])
                    flash.success(request, f"You're one of our first {MARKET_FOUNDING_SLOTS} Market sellers — FJD ${MARKET_FOUNDING_CREDIT} platform fee credit added to your account!")
            listing.save()
        flash.success(request, 'Listing posted to the Market!')
        return redirect('my_market_listings')
    founding_credit_amount = (
        request.user.market_founding_credit_balance
        if request.user.is_market_founding_member
        else Decimal(MARKET_FOUNDING_CREDIT)
    )
    return render(request, 'marketplace/create_market_listing.html', {
        'form': form, 'show_founding_credit': show_founding_credit,
        'founding_credit_amount': founding_credit_amount,
    })


@login_required
def my_market_listings(request):
    if request.user.role not in (User.ROLE_TRADIE, User.ROLE_CLIENT):
        raise PermissionDenied
    listings = (
        MarketListing.objects.filter(seller=request.user)
        .prefetch_related('orders', 'orders__buyer')
    )
    return render(request, 'marketplace/my_market_listings.html', {'listings': listings})


@login_required
@require_POST
def market_order_respond(request, pk, action):
    if action == 'fulfill':
        order = get_object_or_404(MarketOrder, pk=pk, listing__seller=request.user, status=MarketOrder.STATUS_ACCEPTED)
        order.status = MarketOrder.STATUS_FULFILLED
        flash.success(request, 'Order marked as fulfilled.')
        order.save(update_fields=['status'])
        notify_buyer_market_order_update(order)
        return redirect('my_market_listings')

    order = get_object_or_404(MarketOrder, pk=pk, listing__seller=request.user, status=MarketOrder.STATUS_PENDING)
    if action == 'accept':
        order.status = MarketOrder.STATUS_ACCEPTED
        flash.success(request, 'Order accepted.')
    elif action == 'decline':
        order.status = MarketOrder.STATUS_DECLINED
        with transaction.atomic():
            locked = MarketListing.objects.select_for_update().get(pk=order.listing_id)
            locked.units_sold = max(locked.units_sold - order.quantity, 0)
            locked.save(update_fields=['units_sold'])
        flash.success(request, 'Order declined — units returned to stock.')
    else:
        raise PermissionDenied
    order.save(update_fields=['status'])
    notify_buyer_market_order_update(order)
    return redirect('my_market_listings')


@login_required
@require_POST
def market_order_cancel(request, pk):
    order = get_object_or_404(MarketOrder, pk=pk, buyer=request.user)
    if order.status not in (MarketOrder.STATUS_PENDING, MarketOrder.STATUS_ACCEPTED):
        flash.error(request, 'This order can no longer be cancelled.')
        return redirect('my_market_orders')
    order.status = MarketOrder.STATUS_CANCELLED
    order.save(update_fields=['status'])
    with transaction.atomic():
        locked = MarketListing.objects.select_for_update().get(pk=order.listing_id)
        locked.units_sold = max(locked.units_sold - order.quantity, 0)
        locked.save(update_fields=['units_sold'])
    flash.success(request, 'Order cancelled.')
    return redirect('my_market_orders')


@login_required
def my_market_orders(request):
    _require_role(request, User.ROLE_CLIENT)
    orders = (
        MarketOrder.objects.filter(buyer=request.user)
        .select_related('listing', 'listing__seller')
    )
    return render(request, 'marketplace/my_market_orders.html', {'orders': orders})


@login_required
def calculate_market_price(request):
    """AJAX endpoint mirroring check_promo_code — live preview only, the
    authoritative calculation happens again server-side in MarketListingForm."""
    direction = request.GET.get('direction', 'take_home')
    vat_applicable = request.GET.get('vat_applicable') == 'true'
    vat_rate = request.GET.get('vat_rate', '').strip()
    vat_rate = Decimal(vat_rate) if (vat_applicable and vat_rate) else None

    try:
        units = int(request.GET.get('units_available', '').strip() or '0')
    except ValueError:
        units = 0
    if units <= 0:
        return JsonResponse({'valid': False, 'error': 'units'})

    try:
        if direction == 'price':
            price = Decimal(request.GET.get('price_per_unit', '').strip() or '0')
            breakdown = calculate_market_take_home(price, units, vat_rate)
        else:
            total_take_home = Decimal(request.GET.get('take_home_total', '').strip() or '0')
            breakdown = calculate_market_price_per_unit(total_take_home, units, vat_rate)
        if not breakdown:
            return JsonResponse({'valid': False})
        return JsonResponse({'valid': True, **{k: str(v) for k, v in breakdown.items()}})
    except Exception:
        return JsonResponse({'valid': False})


# ── Supplier registration ──────────────────────────────────────────────────────

@beta_feature('SUPPLIERS_ENABLED')
def register_supplier(request):
    if request.user.is_authenticated:
        return redirect('dashboard')
    form = SupplierRegistrationForm(request.POST or None, request.FILES or None)
    supply_choices = SupplyCategory.get_choices()
    if request.method == 'POST' and form.is_valid():
        user = form.save(request=request)
        settings_obj = PlatformSettings.get_active()
        TermsAcceptance.objects.create(
            user=user,
            terms_version=settings_obj.terms_version if settings_obj else '1.0',
            ip_address=request.META.get('REMOTE_ADDR'),
            user_agent=request.META.get('HTTP_USER_AGENT', ''),
            accepted_platform_circumvention=False,
            accepted_invoicing_terms=False,
        )
        login(request, user)
        send_welcome_notice(user)
        testers.queue_welcome_prompt(request)
        notify_admin(
            f'New supplier pending approval: {user.full_name}',
            f'Supplier {user.full_name} ({user.email}) registered and is pending document verification.',
        )
        flash.success(request, 'Your supplier account is created and pending document verification.')
        return redirect('supplier_dashboard')
    return render(request, 'marketplace/register_supplier.html', {
        'form': form,
        'supply_choices': supply_choices,
        'town_choices': TOWN_CHOICES,
        'google_nonce': _google_nonce(request),
    })


# ── Supplier dashboard ─────────────────────────────────────────────────────────

@beta_feature('SUPPLIERS_ENABLED')
@login_required
def supplier_dashboard(request):
    if request.user.role != 'supplier':
        return redirect('dashboard')
    try:
        profile = request.user.supplier_profile
    except SupplierProfile.DoesNotExist:
        return redirect('home')

    enquiries = SupplierEnquiry.objects.filter(supplier=request.user).select_related('client')
    pending  = [e for e in enquiries if e.status == SupplierEnquiry.STATUS_OPEN]
    quoted   = [e for e in enquiries if e.status == SupplierEnquiry.STATUS_QUOTED]
    accepted = [e for e in enquiries if e.status == SupplierEnquiry.STATUS_ACCEPTED]
    closed   = [e for e in enquiries if e.status == SupplierEnquiry.STATUS_CLOSED]

    return render(request, 'marketplace/supplier_dashboard.html', {
        'profile': profile,
        'pending_enquiries': pending,
        'quoted_enquiries': quoted,
        'accepted_enquiries': accepted,
        'closed_enquiries': closed,
        'total_enquiries': enquiries.count(),
        'role_tabs': workspaces.get_role_tabs(request.user),
    })


@beta_feature('SUPPLIERS_ENABLED')
@login_required
def edit_supply_categories(request):
    if request.user.role != User.ROLE_SUPPLIER:
        return redirect('dashboard')
    try:
        profile = request.user.supplier_profile
    except SupplierProfile.DoesNotExist:
        flash.warning(request, 'Your supplier profile could not be found. Please contact support.')
        return redirect('home')

    form = SupplyCategoriesForm(request.POST or None, instance=profile)
    if request.method == 'POST' and form.is_valid():
        form.save()
        flash.success(request, 'Your supply categories have been updated.')
        return redirect('supplier_dashboard')
    return render(request, 'marketplace/edit_categories.html', {
        'form': form,
        'field': form['supply_categories'],
        'choices': SupplyCategory.get_choices(),
        'page_title': 'My categories',
        'page_sub': 'Select every category you supply. Clients browsing suppliers by category will find you under these.',
        'save_label': 'Save categories',
        'back_url': 'supplier_dashboard',
    })


# ── Browse suppliers ───────────────────────────────────────────────────────────

@beta_feature('SUPPLIERS_ENABLED')
def browse_suppliers(request):
    keyword  = request.GET.get('q', '').strip()
    category = request.GET.get('category', '').strip()
    town     = request.GET.get('town', '').strip()

    profiles = SupplierProfile.objects.filter(
        verification_status__in=[SupplierProfile.VERIFICATION_PENDING, SupplierProfile.VERIFICATION_APPROVED]
    ).select_related('user')

    if keyword:
        profiles = profiles.filter(
            Q(business_name__icontains=keyword) |
            Q(bio__icontains=keyword) |
            Q(user__first_name__icontains=keyword) |
            Q(user__last_name__icontains=keyword)
        )

    profiles = list(profiles.order_by('verification_status', 'business_name'))

    if category:
        profiles = [p for p in profiles if category in (p.supply_categories or [])]
    if town:
        profiles = [p for p in profiles if town in (p.service_towns or [])]

    paginator = Paginator(profiles, 20)
    page_obj  = paginator.get_page(request.GET.get('page'))
    page_profiles = list(page_obj)
    pids = [p.user_id for p in page_profiles]
    rating_data = (
        PublicReview.objects.filter(ratee_id__in=pids)
        .values('ratee_id')
        .annotate(
            overall=Avg('reliability_punctuality'),
            count=Count('id'),
        )
    )
    rating_map = {r['ratee_id']: r for r in rating_data}
    for p in page_profiles:
        rd = rating_map.get(p.user_id, {})
        p.overall_rating = round(rd.get('overall') or 0, 1)
        p.review_count   = rd.get('count', 0)

    qs = request.GET.copy()
    qs.pop('page', None)
    querystring_prefix = ('&' + qs.urlencode()) if qs else ''

    return render(request, 'marketplace/browse_suppliers.html', {
        'profiles': page_profiles,
        'page_obj': page_obj,
        'querystring_prefix': querystring_prefix,
        'category_filter': category,
        'town_filter': town,
        'keyword_filter': keyword,
        'category_choices': SupplyCategory.get_choices(),
        'town_choices': TOWN_CHOICES,
    })


# ── Supplier public profile ────────────────────────────────────────────────────

@beta_feature('SUPPLIERS_ENABLED')
def supplier_profile(request, pk):
    supplier_user = get_object_or_404(User, pk=pk, role=User.ROLE_SUPPLIER)
    profile = get_object_or_404(SupplierProfile, user=supplier_user)
    if profile.is_moved_to_provider():
        raise Http404
    breakdown = profile.get_public_rating_breakdown()
    criteria_data = []
    if breakdown:
        for key, label in PUBLIC_REVIEW_CRITERIA:
            avg = breakdown.get(key) or 0
            criteria_data.append({'label': label, 'avg': round(avg, 1), 'pct': round(avg / 5 * 100, 1)})
    reviews = PublicReview.objects.filter(ratee=supplier_user).select_related('rater', 'task').order_by('-created_at')
    can_enquire = (
        request.user.is_authenticated
        and request.user != supplier_user
        and profile.can_receive_enquiries()
    )
    is_blocked = request.user.is_authenticated and UserBlock.exists_between(request.user, supplier_user)
    return render(request, 'marketplace/supplier_profile.html', {
        'supplier': supplier_user,
        'profile': profile,
        'breakdown': breakdown,
        'criteria_data': criteria_data,
        'reviews': reviews,
        'can_enquire': can_enquire,
        'is_blocked': is_blocked,
    })


# ── Send enquiry ───────────────────────────────────────────────────────────────

@beta_feature('SUPPLIERS_ENABLED')
@login_required
def send_enquiry(request, supplier_pk):
    supplier_user = get_object_or_404(User, pk=supplier_pk, role=User.ROLE_SUPPLIER)
    profile = get_object_or_404(SupplierProfile, user=supplier_user)
    if not profile.can_receive_enquiries():
        flash.error(request, 'This supplier is not currently accepting enquiries.')
        return redirect('supplier_profile', pk=supplier_pk)
    if request.user == supplier_user:
        raise PermissionDenied

    form = SupplierEnquiryForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        cd = form.cleaned_data
        enquiry = SupplierEnquiry.objects.create(
            client=request.user,
            supplier=supplier_user,
            title=cd['title'],
            description=cd['description'],
            town=cd['town'],
        )
        notify_supplier_new_enquiry(enquiry)
        flash.success(request, 'Your enquiry has been sent.')
        return redirect('enquiry_detail', pk=enquiry.pk)

    return render(request, 'marketplace/send_enquiry.html', {
        'form': form,
        'supplier': supplier_user,
        'profile': profile,
        'town_choices': TOWN_CHOICES,
    })


# ── Enquiry detail ─────────────────────────────────────────────────────────────

@beta_feature('SUPPLIERS_ENABLED')
@login_required
def enquiry_detail(request, pk):
    enquiry = get_object_or_404(SupplierEnquiry, pk=pk)
    if request.user not in (enquiry.client, enquiry.supplier):
        raise PermissionDenied
    quotes = enquiry.quotes.select_related('supplier').order_by('created_at')
    messages_qs = enquiry.messages.select_related('sender').order_by('created_at')
    is_supplier = (request.user == enquiry.supplier)

    response_form = None
    if not is_supplier:
        response_form = SupplierQuoteResponseForm()

    return render(request, 'marketplace/enquiry_detail.html', {
        'enquiry': enquiry,
        'quotes': quotes,
        'chat_messages': messages_qs,
        'is_supplier': is_supplier,
        'response_form': response_form,
    })


# ── Submit supplier quote ──────────────────────────────────────────────────────

@beta_feature('SUPPLIERS_ENABLED')
@login_required
@require_POST
def submit_supplier_quote(request, pk):
    enquiry = get_object_or_404(SupplierEnquiry, pk=pk, supplier=request.user)
    if request.user.role != 'supplier':
        raise PermissionDenied
    try:
        profile = request.user.supplier_profile
    except SupplierProfile.DoesNotExist:
        raise PermissionDenied
    if not profile.can_receive_enquiries():
        flash.error(request, profile.enquiry_block_reason())
        return redirect('enquiry_detail', pk=pk)
    if enquiry.status != SupplierEnquiry.STATUS_OPEN:
        # Mirrors the UI, which only ever shows the quote form while the
        # enquiry is open — enforced here too so a stale tab (or a direct
        # POST) can't silently revert an already-accepted/closed enquiry
        # back to 'quoted' out from under the client.
        flash.error(request, 'This enquiry is no longer open for new quotes.')
        return redirect('enquiry_detail', pk=pk)

    import json as _json
    from decimal import ROUND_HALF_UP

    try:
        items_raw = _json.loads(request.POST.get('items_json', '[]'))
    except (_json.JSONDecodeError, ValueError):
        items_raw = []

    items = []
    vep_subtotal = Decimal('0.00')
    for row in items_raw:
        try:
            qty   = Decimal(str(row.get('qty', 0)))
            price = Decimal(str(row.get('unit_price_vep', 0)))
            line  = (qty * price).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        except Exception:
            continue
        items.append({
            'description':     str(row.get('description', '')).strip(),
            'qty':             str(qty),
            'unit_price_vep':  str(price),
            'line_total_vep':  str(line),
        })
        vep_subtotal += line

    if not items:
        flash.error(request, 'Please add at least one line item.')
        return redirect('enquiry_detail', pk=pk)

    try:
        vat_rate = Decimal(str(request.POST.get('vat_rate', '9'))).quantize(Decimal('0.01'))
    except Exception:
        vat_rate = Decimal('9.00')

    platform_fee_rate = Decimal('3.00')
    vat_amount          = (vep_subtotal * vat_rate / 100).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    platform_fee_amount = (vep_subtotal * platform_fee_rate / 100).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    total = vep_subtotal + vat_amount + platform_fee_amount

    quote = SupplierQuote.objects.create(
        enquiry=enquiry,
        supplier=request.user,
        items=items,
        vep_subtotal=vep_subtotal,
        vat_rate=vat_rate,
        vat_amount=vat_amount,
        platform_fee_rate=platform_fee_rate,
        platform_fee_amount=platform_fee_amount,
        total=total,
        message=request.POST.get('message', '').strip(),
        lead_time=request.POST.get('lead_time', '').strip(),
        valid_until=request.POST.get('valid_until') or None,
    )
    enquiry.status = SupplierEnquiry.STATUS_QUOTED
    enquiry.save(update_fields=['status'])
    notify_client_new_supplier_quote(quote)
    flash.success(request, 'Quote sent successfully.')
    return redirect('enquiry_detail', pk=pk)


# ── Respond to supplier quote ──────────────────────────────────────────────────

@beta_feature('SUPPLIERS_ENABLED')
@login_required
@require_POST
def respond_to_quote(request, enquiry_pk, quote_pk):
    enquiry = get_object_or_404(SupplierEnquiry, pk=enquiry_pk, client=request.user)
    quote   = get_object_or_404(SupplierQuote, pk=quote_pk, enquiry=enquiry)
    form = SupplierQuoteResponseForm(request.POST)
    if not form.is_valid():
        flash.error(request, 'Invalid response.')
        return redirect('enquiry_detail', pk=enquiry_pk)

    cd = form.cleaned_data
    quote.status = cd['status']
    quote.modification_note = cd.get('modification_note', '')
    quote.save(update_fields=['status', 'modification_note'])

    if cd['status'] == SupplierQuote.STATUS_ACCEPTED:
        enquiry.status = SupplierEnquiry.STATUS_ACCEPTED
    elif cd['status'] in (SupplierQuote.STATUS_MODIFICATION_REQUESTED, SupplierQuote.STATUS_REJECTED):
        enquiry.status = SupplierEnquiry.STATUS_OPEN
    enquiry.save(update_fields=['status'])

    notify_supplier_quote_response(quote)
    flash.success(request, f'Quote {quote.get_status_display().lower()}.')
    return redirect('enquiry_detail', pk=enquiry_pk)


# ── Supplier enquiry messages ──────────────────────────────────────────────────

@beta_feature('SUPPLIERS_ENABLED')
@login_required
def supplier_enquiry_messages(request, pk):
    enquiry = get_object_or_404(SupplierEnquiry, pk=pk)
    if request.user not in (enquiry.client, enquiry.supplier):
        raise PermissionDenied
    other = enquiry.supplier if request.user == enquiry.client else enquiry.client
    blocked = UserBlock.exists_between(request.user, other)
    if request.method == 'POST':
        if blocked:
            flash.error(request, "You can't message this user.")
            return redirect('supplier_enquiry_messages', pk=pk)
        body = request.POST.get('body', '').strip()
        if body:
            SupplierMessage.objects.create(
                enquiry=enquiry,
                sender=request.user,
                recipient=other,
                body=body,
            )
            subject = f'New message from {request.user.full_name}'
            notice_body = (
                f'Bula {other.first_name},\n\n'
                f'{request.user.full_name} sent you a message about "{enquiry.title}":\n\n'
                f'{body}\n\n'
                f'Log in to reply.\n\n'
                f'Vinaka,\nThe Coconut Wireless Network Team'
            )
            if other.notify_email_new_message:
                from .utils import _send_email_notice
                _send_email_notice(other, subject, notice_body, PlatformNotice.TYPE_NEW_MESSAGE)
            send_fcm_push(other, subject, f'{request.user.full_name}: {body[:80]}')
        return redirect('supplier_enquiry_messages', pk=pk)

    messages_qs = enquiry.messages.select_related('sender').order_by('created_at')

    # Mark unread incoming messages as delivered + read
    _now = timezone.now()
    unread_sm = messages_qs.filter(recipient=request.user, read_at__isnull=True)
    unread_sm.filter(delivered_at__isnull=True).update(delivered_at=_now)
    unread_sm.update(read_at=_now)

    return render(request, 'marketplace/supplier_enquiry_messages.html', {
        'enquiry': enquiry,
        'chat_messages': messages_qs,
        'other': other,
        'is_blocked': blocked,
    })


@beta_feature('SUPPLIERS_ENABLED')
@login_required
@require_POST
def edit_supplier_message(request, pk):
    message = get_object_or_404(SupplierMessage, pk=pk, sender=request.user)
    if message.deleted_at:
        raise PermissionDenied
    new_body = request.POST.get('body', '').strip()
    if not new_body:
        flash.error(request, "Message can't be empty.")
    elif new_body != message.body:
        message.edit_history.append({'body': message.body, 'edited_at': timezone.now().isoformat()})
        message.edited_at = timezone.now()
        message.body = new_body
        message.save(update_fields=['body', 'edited_at', 'edit_history'])
    return redirect('supplier_enquiry_messages', pk=message.enquiry_id)


@beta_feature('SUPPLIERS_ENABLED')
@login_required
@require_POST
def delete_supplier_message(request, pk):
    message = get_object_or_404(SupplierMessage, pk=pk, sender=request.user)
    if not message.deleted_at:
        message.deleted_at = timezone.now()
        message.save(update_fields=['deleted_at'])
    return redirect('supplier_enquiry_messages', pk=message.enquiry_id)


@beta_feature('SUPPLIERS_ENABLED')
@login_required
def supplier_enquiry_messages_poll(request, pk):
    """See conversation_poll — same polling contract, for the supplier
    enquiry thread instead of a task conversation."""
    enquiry = get_object_or_404(SupplierEnquiry, pk=pk)
    u = request.user
    if u not in (enquiry.client, enquiry.supplier):
        raise PermissionDenied

    try:
        after_id = int(request.GET.get('after', 0))
    except (TypeError, ValueError):
        after_id = 0

    thread = enquiry.messages.all()
    new_ids = list(thread.filter(pk__gt=after_id).order_by('created_at').values_list('pk', flat=True))
    if new_ids:
        now = timezone.now()
        thread.filter(pk__in=new_ids, recipient=u, delivered_at__isnull=True).update(delivered_at=now)
        thread.filter(pk__in=new_ids, recipient=u, read_at__isnull=True).update(read_at=now)
    new_messages = SupplierMessage.objects.filter(pk__in=new_ids).select_related('sender').order_by('created_at')

    own_recent = thread.filter(sender=u).exclude(pk__in=new_ids).select_related('sender').order_by('-created_at')[:20]

    def render_bubble(m):
        return render_to_string('marketplace/_message_bubble.html', {
            'msg': m, 'user': u, 'edit_url_name': 'edit_supplier_message', 'delete_url_name': 'delete_supplier_message',
        }, request=request)

    return JsonResponse({
        'new_html': ''.join(render_bubble(m) for m in new_messages),
        'updates': {m.pk: render_bubble(m) for m in own_recent},
        'latest_id': new_ids[-1] if new_ids else after_id,
    })
