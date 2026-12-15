from django.contrib import admin

from .models import AuditLog


@admin.register(AuditLog)
class AuditLogAdmin(admin.ModelAdmin):
    list_display = (
        "id", "action", "admin_name", "target",
        "target_id", "created_at", "short_sw", "short_en",
    )
    list_filter = ("action", "created_at")
    search_fields = ("admin_name", "target", "details", "details_sw", "details_en")
    readonly_fields = ("created_at",)

    @admin.display(description="Maelezo (SW)")
    def short_sw(self, obj):
        return (obj.details_sw or obj.details)[:80]

    @admin.display(description="Details (EN)")
    def short_en(self, obj):
        return (obj.details_en or "")[:80]

    def has_add_permission(self, request):
        return False
    def has_change_permission(self, request, obj=None):
        return False
    def has_delete_permission(self, request, obj=None):
        return False
    ordering = ("-created_at",)