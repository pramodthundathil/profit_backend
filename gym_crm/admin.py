from django.contrib import admin

from .models import GymLead, GymLeadFollowup, WebsiteEnquiry


class FollowupInline(admin.TabularInline):
    model = GymLeadFollowup
    extra = 0


@admin.register(GymLead)
class GymLeadAdmin(admin.ModelAdmin):
    list_display = ('lead_number', 'gym_name', 'contact_person', 'status', 'next_followup_date', 'gym', 'needs_sync')
    list_filter = ('status', 'origin', 'needs_sync')
    search_fields = ('lead_number', 'gym_name', 'contact_person', 'phone', 'email')
    inlines = [FollowupInline]


@admin.register(WebsiteEnquiry)
class WebsiteEnquiryAdmin(admin.ModelAdmin):
    list_display = ('gym_name', 'name', 'phone', 'city', 'language', 'status', 'request_count', 'last_requested_at', 'lead')
    list_filter = ('status', 'language')
    search_fields = ('gym_name', 'name', 'phone', 'city')
    raw_id_fields = ('lead', 'converted_by')
    readonly_fields = ('created_at', 'updated_at', 'converted_at', 'ip_address')
