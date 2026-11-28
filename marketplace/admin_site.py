"""
Custom admin site: groups the admin side menu and index page by what an admin
is trying to do instead of one long alphabetical "Marketplace" list.

Each group lists models by their object name (the model class name). Entries
with a `filter` show a pre-filtered list of an existing model (for example
Clients means Users filtered to role=client), so they need no extra admin
class. Any registered model that isn't listed in GROUPS goes into "Other" at
the bottom, so a new model is never hidden from the menu.

Wired up in marketplace/apps.py (CoconutAdminConfig) and settings.INSTALLED_APPS.
"""
from django.contrib import admin
from django.db import DatabaseError


# (group name, [(object_name, label or None to keep the model's name, filter querystring or None)])
GROUPS = [
    ('Admin', [
        ('SupportMessage',            'Support inbox',            None),
        ('ContentReport',             'Child safety reports',     'reason__exact=child_safety'),
        ('ContentReport',             'All content reports',      None),
        ('PlatformCircumventionCase', 'Circumvention cases',      None),
        ('UserBlock',                 'User blocks',              None),
        ('PlatformNotice',            'Platform notices',         None),
        ('Invoice',                   'Invoices',                 None),
        ('PlatformFee',               'Platform fees',            None),
        ('InvoiceNotification',       'Invoice notifications',    None),
        ('InvoiceLine',               'Invoice line items',       None),
        ('PromoCode',                 'Promo codes',              None),
        ('Sponsor',                   'Sponsors / ad banners',    None),
        ('PlatformSettings',          'Platform settings',        None),
    ]),
    ('Users', [
        ('User',                'All users',                    None),
        ('User',                'Clients',                      'role__exact=client'),
        ('TradieProfile',       'Tradies (Local Pros)',         None),
        ('SupplierProfile',     'Suppliers',                    None),
        ('BusinessProfile',     'Business profiles',            None),
        ('Workspace',           'Workspaces',                   None),
        ('WorkspaceMembership', 'Workspace members',            None),
        ('LinkedAccount',       'Linked accounts',              None),
        ('UserCapability',      'User capabilities',            None),
        ('TermsAcceptance',     'Terms acceptances',            None),
        ('ContractorReferral',  'Contractor referrals',         None),
    ]),
    ('Jobs', [
        ('Task',                   'Tasks',                       None),
        ('Quote',                  'Quotes',                      None),
        ('QuotingAppointment',     'Quoting appointments',        None),
        ('QuotingAppointmentSlot', 'Quoting appointment slots',   None),
        ('Message',                'Job messages',                None),
        ('TaskPhoto',              'Task photos',                 None),
        ('PublicReview',           'Public reviews',              None),
        ('PrivateReview',          None,                          None),
        ('ServiceSearch',          'Service searches',            None),
    ]),
    ('Market & suppliers', [
        ('MarketListing',    'Market listings',    None),
        ('MarketOrder',      'Market orders',      None),
        ('SupplierEnquiry',  'Supplier enquiries', None),
        ('SupplierQuote',    'Supplier quotes',    None),
        ('SupplierMessage',  'Supplier messages',  None),
    ]),
    ('Categories', [
        ('TradeCategory',  'Service categories', None),
        ('SupplyCategory', 'Supply categories',  None),
    ]),
    ('App testers', [
        ('TesterEnrolment', 'Tester enrolments', None),
        ('TesterTask',      'Tester tasks',      None),
    ]),
    ('Staff permissions', [
        ('Group', 'Staff groups', None),
    ]),
]


def _open_counts():
    """Badge counts for the Admin group, so an admin can see at a glance what
    needs attention. Cheap indexed counts; never allowed to break the admin."""
    from .models import ContentReport, SupportMessage
    try:
        return {
            'Support inbox': SupportMessage.objects.filter(status=SupportMessage.STATUS_NEW).count(),
            'Child safety reports': ContentReport.objects.filter(
                reason=ContentReport.REASON_CHILD_SAFETY, status=ContentReport.STATUS_OPEN).count(),
            'All content reports': ContentReport.objects.filter(status=ContentReport.STATUS_OPEN).count(),
        }
    except DatabaseError:
        return {}


class CoconutAdminSite(admin.AdminSite):
    site_header = 'Coconut Wireless admin'
    site_title = 'Coconut Wireless admin'
    index_title = 'Run the site'

    def get_app_list(self, request, app_label=None):
        # The per-app page (/admin/marketplace/) keeps Django's own listing.
        if app_label:
            return super().get_app_list(request, app_label)

        # Every model this user may see, keyed by object name.
        available = {}
        for app in self._build_app_dict(request).values():
            for model in app['models']:
                available[model['object_name']] = model

        counts = _open_counts()
        used = set()
        grouped = []
        for group_name, entries in GROUPS:
            models = []
            for object_name, label, query in entries:
                base = available.get(object_name)
                if not base:
                    continue  # not registered, or no permission
                used.add(object_name)
                entry = dict(base)
                if label:
                    entry['name'] = label
                if query:
                    entry['admin_url'] = f'{base["admin_url"]}?{query}'
                    entry['add_url'] = None  # "Add" belongs on the full list
                count = counts.get(entry['name'])
                if count:
                    entry['name'] = f'{entry["name"]} ({count})'
                models.append(entry)
            if models:
                grouped.append(self._group(group_name, models))

        leftovers = sorted(
            (m for name, m in available.items() if name not in used),
            key=lambda m: m['name'].lower(),
        )
        if leftovers:
            grouped.append(self._group('Other', leftovers))
        return grouped

    @staticmethod
    def _group(name, models):
        # Shape matches Django's app dicts so the stock templates render it.
        # app_url is an anchor on the admin home page rather than an app page
        # (which would show the old ungrouped list). A '#' URL is never inside
        # request.path, so the stock "current-app" highlight doesn't misfire.
        from django.urls import reverse
        app_label = name.lower().replace(' & ', '_').replace(' ', '_')
        return {
            'name': name,
            'app_label': app_label,
            'app_url': f'{reverse("admin:index")}#{app_label}',
            'has_module_perms': True,
            'models': models,
        }
