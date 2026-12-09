from django.contrib import admin

from bubble.ledger.models import GlashausSync


@admin.register(GlashausSync)
class GlashausSyncAdmin(admin.ModelAdmin):
    """Read-only view of what reached Glashaus; re-send with ``glashaus_sync``."""

    list_display = ["transaction", "status", "attempts", "updated_at"]
    list_filter = ["status"]
    search_fields = ["transaction__id", "glashaus_ids", "error"]
    readonly_fields = [
        "transaction",
        "status",
        "glashaus_ids",
        "error",
        "attempts",
        "updated_at",
    ]

    def has_add_permission(self, request):
        return False
