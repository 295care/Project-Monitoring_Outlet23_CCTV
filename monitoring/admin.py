from django.contrib import admin

from .models import AuditLog, NvrRecord, Site


class NvrRecordInline(admin.TabularInline):
    model = NvrRecord
    extra = 0
    readonly_fields = ["sn", "channel_capacity", "camera_count", "reason", "note",
                       "installed_at", "removed_at", "recorded_by"]
    can_delete = False


@admin.register(Site)
class SiteAdmin(admin.ModelAdmin):
    list_display = ["router_number", "site_id", "name", "nvr_host", "nvr_port", "probe_target", "nvr_sn",
                    "camera_count", "channel_capacity", "is_active"]
    search_fields = ["name", "site_id", "nvr_host", "probe_target", "nvr_sn"]
    list_filter = ["is_active", "channel_capacity"]
    inlines = [NvrRecordInline]

    def has_change_permission(self, request, obj=None):
        # Perubahan site lewat halaman Kelola Site supaya audit log tercatat.
        return False

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(AuditLog)
class AuditLogAdmin(admin.ModelAdmin):
    list_display = ["at", "user", "action", "summary"]
    list_filter = ["action"]
    search_fields = ["summary"]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
