"""Admin access for personal and conversational data (consolidated brief
E/F): chats, feedback, subscribers and assistant transcripts are visible to
active superusers only and are never edited through the admin, so a staff
account with a stray model permission cannot read or rewrite them, and the
record stays as it was written. Deletion stays possible for superusers
(data-subject requests) and is recorded twice: in the admin's LogEntry, which
the site's own database role could change, and in the security log."""
from .security_events import SUCCESS, emit

# Ids named in one security event; the count is always complete.
LISTED_IDS = 20


class SuperuserReadOnlyAdmin:
    allow_delete = True

    def delete_model(self, request, obj):
        pk = obj.pk
        super().delete_model(request, obj)
        self._record_deletion(request, [pk])

    def delete_queryset(self, request, queryset):
        ids = list(queryset.values_list('pk', flat=True))
        super().delete_queryset(request, queryset)
        self._record_deletion(request, ids)

    def _record_deletion(self, request, ids):
        emit('admin.record_delete', SUCCESS, request=request, model=self.model._meta.label_lower,
             records=len(ids), ids=','.join(str(pk) for pk in ids[:LISTED_IDS]))

    def _superuser(self, request):
        return request.user.is_active and request.user.is_superuser

    def has_module_permission(self, request):
        return self._superuser(request)

    def has_view_permission(self, request, obj=None):
        return self._superuser(request)

    def has_add_permission(self, request, *args):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return self.allow_delete and self._superuser(request)
