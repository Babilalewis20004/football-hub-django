"""Admin access for personal and conversational data (consolidated brief
E/F): chats, feedback, subscribers and assistant transcripts are visible to
active superusers only and are never edited through the admin, so a staff
account with a stray model permission cannot read or rewrite them, and the
record stays as it was written. Deletion stays possible for superusers
(data-subject requests, retention) and is logged by the admin's LogEntry."""


class SuperuserReadOnlyAdmin:
    allow_delete = True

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
