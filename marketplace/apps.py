from django.apps import AppConfig
from django.contrib.admin import apps as admin_apps  # module import: a bare AdminConfig name here would count as a second default


class MarketplaceConfig(AppConfig):
    # Two AppConfigs live in this module, so mark which one 'marketplace' means.
    default = True
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'marketplace'


class CoconutAdminConfig(admin_apps.AdminConfig):
    """Replaces django.contrib.admin in INSTALLED_APPS so admin.site is the
    grouped-menu site in marketplace/admin_site.py."""
    default = False
    default_site = 'marketplace.admin_site.CoconutAdminSite'
