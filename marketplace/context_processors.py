from django.conf import settings

from .models import Message


def beta_features(request):
    """
    Exposes whether the current viewer can see unlaunched features, for
    templates like base.html that render on every page (nav links) and
    can't rely on each view passing this through explicitly. Mirrors the
    bypass in views.beta_feature — same rule, template-side.
    """
    user = getattr(request, 'user', None)
    can_preview = bool(
        user and user.is_authenticated and user.can_preview_unlaunched_features()
    )
    return {
        'suppliers_visible': settings.SUPPLIERS_ENABLED or can_preview,
    }


def _looks_like_app_webview(user_agent):
    """Best-effort Android WebView detection. Google blocks OAuth inside a
    plain WebView ('disallowed_useragent'), so the button must stay hidden
    there rather than show one that errors — same policy as the rest of this
    flag family. TODO(android): confirm the exact coconutwireless-android-app
    UA string against that repo (see docs/GOOGLE_LOGIN.md) and tighten/replace
    this heuristic once confirmed; 'wv' is the conventional Chromium/Android
    WebView UA token in the meantime."""
    return '; wv)' in (user_agent or '')


def google_login(request):
    """Exposes whether the Google sign-in button should render, mirroring
    beta_features/suppliers_visible above — computed once here so every
    template that might show the button doesn't need each view to pass it
    explicitly. False whenever the feature flag is off OR the request looks
    like it's coming from the Android app's WebView."""
    if not settings.GOOGLE_LOGIN_ENABLED or not settings.GOOGLE_OAUTH_CLIENT_ID:
        return {'google_login_enabled': False, 'google_client_id': ''}
    if _looks_like_app_webview(request.META.get('HTTP_USER_AGENT', '')):
        return {'google_login_enabled': False, 'google_client_id': ''}
    return {'google_login_enabled': True, 'google_client_id': settings.GOOGLE_OAUTH_CLIENT_ID}


def minor_session(request):
    """Exposes whether the current viewer is a Minor User (16-17), for
    templates that must never render sponsor banners/carousels to them
    (Terms §12 / Privacy §9) — same "every page" problem beta_features
    solves above."""
    user = getattr(request, 'user', None)
    return {
        'is_minor_session': bool(user and user.is_authenticated and user.is_minor),
    }


def header_counts(request):
    """Unread-message badge count for the header 💬 icon — exposed on every
    page, same reasoning as beta_features/minor_session above. PlatformNotice
    has no read/seen tracking yet, so there's deliberately no equivalent
    count for 🔔 here — see base.html."""
    user = getattr(request, 'user', None)
    if not (user and user.is_authenticated):
        return {'unread_messages_count': 0}
    return {
        'unread_messages_count': Message.objects.filter(recipient=user, read_at__isnull=True).count(),
    }


def tester_welcome(request):
    """Whether to show the post-signup "Are you an app tester?" welcome
    bubble — queued at signup, or by an admin for existing users."""
    from .models import TESTER_REWARD_CREDIT, TESTER_REWARD_SLOTS
    user = getattr(request, 'user', None)
    if not (user and user.is_authenticated and user.show_tester_welcome):
        return {}
    return {
        'show_tester_welcome': True,
        'tester_reward_slots': TESTER_REWARD_SLOTS,
        'tester_reward_credit': f'{TESTER_REWARD_CREDIT:,.0f}',
    }


def tester_task_due(request):
    """The "today's app tester task is waiting" pop-up bubble: shown on
    whatever page an enrolled tester opens while today's task isn't done,
    with one button straight to the task. Closing it hides it for the rest
    of the day (kept in the session, so a fresh login shows it again). Not
    shown on the tutorial page itself, where the task is already in front
    of them."""
    from django.utils import timezone

    from . import testers
    from .models import TESTER_PROGRAM_DAYS, TesterEnrolment
    user = getattr(request, 'user', None)
    if not (user and user.is_authenticated):
        return {}
    match = getattr(request, 'resolver_match', None)
    if match and match.url_name == 'tester_tutorial':
        return {}
    if request.session.get('tester_task_bubble_dismissed') == timezone.localdate().isoformat():
        return {}
    enrolment = TesterEnrolment.objects.filter(user=user, status=TesterEnrolment.STATUS_ENROLLED).first()
    if not enrolment:
        return {}
    task = testers.todays_task_due(enrolment)
    if not task:
        return {}
    return {
        'tester_task_due': task,
        'tester_task_total_days': TESTER_PROGRAM_DAYS,
        'tester_task_restarted': enrolment.restarted_on == timezone.localdate(),
    }
