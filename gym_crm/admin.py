from django.contrib import admin

from .models import GymLead, GymLeadFollowup


class FollowupInline(admin.TabularInline):
    model = GymLeadFollowup
    extra = 0


@admin.register(GymLead)
class GymLeadAdmin(admin.ModelAdmin):
    list_display = ('lead_number', 'gym_name', 'contact_person', 'status', 'next_followup_date', 'gym', 'needs_sync')
    list_filter = ('status', 'origin', 'needs_sync')
    search_fields = ('lead_number', 'gym_name', 'contact_person', 'phone', 'email')
    inlines = [FollowupInline]
