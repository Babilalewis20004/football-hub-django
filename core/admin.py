from django.contrib import admin

from .admin_mixins import SuperuserReadOnlyAdmin
from .models import OutboxEvent


@admin.register(OutboxEvent)
class OutboxEventAdmin(SuperuserReadOnlyAdmin, admin.ModelAdmin):
    """Shows announcements that failed or whose result is unclear. Acting on
    one is `manage.py outbox_dispatch --retry` or `--settle`."""

    allow_delete = False
    list_display = ("id", "kind", "state", "attempts", "last_error", "created_at", "finished_at")
    list_filter = ("state", "kind")
    search_fields = ("key",)
