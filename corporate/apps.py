from django.apps import AppConfig


class CorporateConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "corporate"
    verbose_name = "Corporate controls"

    def ready(self):
        from . import signals  # noqa: F401
