from django.contrib import admin
from .models import ScheduledEmail


@admin.register(ScheduledEmail)
class ScheduledEmailAdmin(admin.ModelAdmin):
    list_display = ("edition", "email", "status", "created_at")
    list_filter = ("status", "edition")
    readonly_fields = list_display

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
