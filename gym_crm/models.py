import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone


STATUS_CHOICES = (
    ('NEW', 'New'),
    ('CONTACTED', 'Contacted'),
    ('FOLLOW_UP', 'Follow-up Required'),
    ('QUALIFIED', 'Qualified'),
    ('PROPOSAL_SENT', 'Proposal Sent'),
    ('NEGOTIATION', 'Negotiation'),
    ('TRIAL', 'On Trial'),
    ('WON', 'Won'),
    ('LOST', 'Lost'),
)

# TRIAL and WON are only reachable through the Start Trial and Convert actions,
# because each of them creates or activates a real gym.
ACTION_ONLY_STATUSES = ('TRIAL', 'WON')
MANUAL_STATUS_CHOICES = tuple(c for c in STATUS_CHOICES if c[0] not in ACTION_ONLY_STATUSES)

PRIORITY_CHOICES = (
    ('LOW', 'Low'),
    ('MEDIUM', 'Medium'),
    ('HIGH', 'High'),
    ('URGENT', 'Urgent'),
)

METHOD_CHOICES = (
    ('PHONE', 'Phone Call'),
    ('WHATSAPP', 'WhatsApp Message'),
    ('EMAIL', 'Email'),
    ('MEETING', 'In-Person Meeting'),
    ('VIDEO', 'Video Call'),
    ('SYSTEM', 'System Update'),
)

ORIGIN_CHOICES = (
    ('PROFIT', 'ProFit super admin'),
    ('BYTEBOOT', 'ByteBoot Day CRM'),
)


class GymLead(models.Model):
    """A prospective gym, followed up by the platform team and mirrored to ByteBoot Day."""

    sync_uid = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    lead_number = models.CharField(max_length=30, unique=True)

    gym_name = models.CharField(max_length=255)
    contact_person = models.CharField(max_length=255)
    phone = models.CharField(max_length=50)
    email = models.EmailField(blank=True)
    address = models.TextField(blank=True)
    source = models.CharField(max_length=100, default='Website')
    priority = models.CharField(max_length=20, choices=PRIORITY_CHOICES, default='MEDIUM')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='NEW')
    estimated_value = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    notes = models.TextField(blank=True)
    lost_reason = models.TextField(blank=True)
    assigned_to_name = models.CharField(max_length=255, blank=True)

    next_followup_date = models.DateTimeField(null=True, blank=True)
    last_followup_date = models.DateTimeField(null=True, blank=True)

    gym = models.ForeignKey(
        'home.GymOffice', on_delete=models.SET_NULL, null=True, blank=True, related_name='crm_leads'
    )
    trial_started_at = models.DateTimeField(null=True, blank=True)
    converted_at = models.DateTimeField(null=True, blank=True)

    origin = models.CharField(max_length=10, choices=ORIGIN_CHOICES, default='PROFIT')
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+'
    )
    # When the synced content last changed, on whichever side changed it.
    # Inbound updates older than this are ignored (last write wins).
    changed_at = models.DateTimeField(default=timezone.now)
    needs_sync = models.BooleanField(default=True)
    last_synced_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['status']),
            models.Index(fields=['next_followup_date']),
            models.Index(fields=['needs_sync']),
        ]

    def __str__(self):
        return f"{self.lead_number} - {self.gym_name}"

    def save(self, *args, **kwargs):
        if not self.lead_number:
            self.lead_number = self._next_lead_number()
        super().save(*args, **kwargs)

    @staticmethod
    def _next_lead_number():
        last = GymLead.objects.order_by('-id').values_list('id', flat=True).first() or 0
        number = 10001 + last
        while GymLead.objects.filter(lead_number=f"GL-{number}").exists():
            number += 1
        return f"GL-{number}"

    @property
    def is_closed(self):
        return self.status in ('WON', 'LOST')

    @property
    def followup_state(self):
        if self.is_closed:
            return 'closed'
        if not self.next_followup_date:
            return 'unscheduled'
        today = timezone.localdate()
        due = timezone.localtime(self.next_followup_date).date()
        if due < today:
            return 'overdue'
        if due == today:
            return 'today'
        return 'upcoming'


class GymLeadFollowup(models.Model):
    sync_uid = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    lead = models.ForeignKey(GymLead, on_delete=models.CASCADE, related_name='followups')
    method = models.CharField(max_length=20, choices=METHOD_CHOICES, default='PHONE')
    summary = models.TextField()
    outcome = models.CharField(max_length=255, blank=True)
    next_action = models.CharField(max_length=255, blank=True)
    next_followup_date = models.DateTimeField(null=True, blank=True)
    interaction_time = models.DateTimeField(default=timezone.now)
    staff_name = models.CharField(max_length=255, blank=True)
    origin = models.CharField(max_length=10, choices=ORIGIN_CHOICES, default='PROFIT')
    needs_sync = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-interaction_time']

    def __str__(self):
        return f"{self.lead.lead_number} follow-up ({self.get_method_display()})"


class CrmSyncConfig(models.Model):
    """Single row holding the ByteBoot Day connection, editable from the super admin panel."""
    enabled = models.BooleanField(default=True)
    byteboot_url = models.CharField(max_length=255, blank=True, help_text='ByteBoot Day address, e.g. https://day.byteboot.in')
    token = models.CharField(max_length=128, blank=True, help_text='Shared secret; must match ByteBoot Day')
    last_error = models.TextField(blank=True)
    last_error_at = models.DateTimeField(null=True, blank=True)
    last_success_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'CRM sync settings'

    @classmethod
    def load(cls):
        return cls.objects.order_by('pk').first() or cls(pk=1)


ENQUIRY_STATUS_CHOICES = (
    ('NEW', 'New'),
    ('CONTACTED', 'Contacted'),
    ('CONVERTED', 'Converted to lead'),
    ('CLOSED', 'Closed'),
)
ENQUIRY_OPEN_STATUSES = ('NEW', 'CONTACTED')
ENQUIRY_LANGUAGES = {'ml': 'Malayalam', 'en': 'English', 'hi': 'Hindi', 'ta': 'Tamil'}


class WebsiteEnquiry(models.Model):
    """A "Free demo" request from the marketing website.

    Kept apart from GymLead: the super admin reviews it first and converts the
    real ones into a lead, which is what syncs to ByteBoot Day.
    """

    name = models.CharField(max_length=255)
    gym_name = models.CharField(max_length=255)
    phone = models.CharField(max_length=50, db_index=True)
    city = models.CharField(max_length=255, blank=True)
    language = models.CharField(max_length=5, blank=True, help_text='Website language the visitor used')
    status = models.CharField(max_length=20, choices=ENQUIRY_STATUS_CHOICES, default='NEW')
    request_count = models.PositiveIntegerField(default=1)
    last_requested_at = models.DateTimeField(default=timezone.now)
    admin_notes = models.TextField(blank=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)

    lead = models.ForeignKey(GymLead, on_delete=models.SET_NULL, null=True, blank=True,
                             related_name='website_enquiries')
    converted_at = models.DateTimeField(null=True, blank=True)
    converted_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
                                     null=True, blank=True, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-last_requested_at']
        verbose_name_plural = 'website enquiries'
        indexes = [models.Index(fields=['status', '-last_requested_at'])]

    def __str__(self):
        return f"{self.gym_name} ({self.name}) - {self.get_status_display()}"

    @property
    def is_open(self):
        return self.status in ENQUIRY_OPEN_STATUSES

    @property
    def language_name(self):
        return ENQUIRY_LANGUAGES.get(self.language, self.language)

    @property
    def whatsapp_number(self):
        digits = ''.join(ch for ch in self.phone if ch.isdigit())
        return f'91{digits}' if len(digits) == 10 else digits
