import secrets

from django.conf import settings
from django.db import models
from django.urls import reverse
from django.utils import timezone

from home.models import GymOffice, GymBranch


def new_enrollment_token():
    """Short, unguessable, URL-safe code that identifies one gym's join page."""
    return secrets.token_urlsafe(9)


class EnquiryData(models.Model):
    SOURCE_CHOICES = [
        ('manual', 'Added by staff'),
        ('online', 'Online enrolment'),
    ]
    GENDER_CHOICES = [
        ('Male', 'Male'),
        ('Female', 'Female'),
        ('Other', 'Other'),
    ]
    GOAL_CHOICES = [
        ('weight_loss', 'Weight loss'),
        ('muscle_gain', 'Muscle gain'),
        ('fitness', 'General fitness'),
        ('strength', 'Strength training'),
        ('endurance', 'Stamina & endurance'),
        ('other', 'Other'),
    ]

    gym = models.ForeignKey(GymOffice, on_delete=models.CASCADE, related_name='enquiries')
    date_created = models.DateField(auto_now_add=True)
    date_updated = models.DateField(auto_now=True)
    name = models.CharField(max_length=250)
    phone_number = models.CharField(max_length=20)
    email = models.EmailField(null=True, blank=True)
    age = models.IntegerField(null=True, blank=True)
    number_of_followup = models.IntegerField(default=0)

    # Filled in by the member on the public online enrolment form
    source = models.CharField(max_length=20, choices=SOURCE_CHOICES, default='manual', db_index=True)
    gender = models.CharField(max_length=20, choices=GENDER_CHOICES, blank=True)
    date_of_birth = models.DateField(null=True, blank=True)
    address = models.TextField(max_length=500, blank=True)
    fitness_goal = models.CharField(max_length=30, choices=GOAL_CHOICES, blank=True)
    preferred_branch = models.ForeignKey(
        GymBranch, on_delete=models.SET_NULL, null=True, blank=True, related_name='enquiries'
    )
    emergency_contact_name = models.CharField(max_length=255, blank=True)
    emergency_contact_number = models.CharField(max_length=20, blank=True)
    medical_notes = models.TextField(max_length=1000, blank=True)
    message = models.TextField(max_length=1000, blank=True)
    submitted_at = models.DateTimeField(null=True, blank=True)

    last_follow_up_date = models.DateField(null=True, blank=True)
    next_follow_up_date = models.DateField(null=True, blank=True)

    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('completed', 'Completed'),
        ('in_progress', 'In Progress'),
        ('not_required', 'Not Required'),
        ('rejected', 'Rejected'),
    ]
    status = models.CharField(max_length=30, choices=STATUS_CHOICES, default='pending')
    conversion = models.BooleanField(default=False)
    converted_member = models.ForeignKey(
        'members.Member',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='converted_from_enquiries'
    )

    class Meta:
        verbose_name_plural = "Enquiry Data"

    def __str__(self):
        return f"Enquiry - {self.name} ({self.gym.name})"

    @property
    def is_online(self):
        return self.source == 'online'

    @property
    def is_open(self):
        return not self.conversion and self.status not in ('rejected', 'not_required', 'completed')


class OnlineEnrollmentLink(models.Model):
    """One public join link (and QR code) per gym. Regenerating the token retires old QR codes."""

    gym = models.OneToOneField(GymOffice, on_delete=models.CASCADE, related_name='enrollment_link')
    token = models.CharField(max_length=32, unique=True, default=new_enrollment_token, editable=False)
    is_active = models.BooleanField(default=True)
    headline = models.CharField(
        max_length=80, blank=True,
        help_text="Short line shown on the join page and the QR poster, e.g. 'Your fitness journey starts here'."
    )
    created_at = models.DateTimeField(auto_now_add=True)
    regenerated_at = models.DateTimeField(null=True, blank=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+'
    )

    DEFAULT_HEADLINE = 'Your fitness journey starts here'

    def __str__(self):
        return f"Online enrolment link - {self.gym.name}"

    @classmethod
    def for_gym(cls, gym):
        link, _ = cls.objects.get_or_create(gym=gym)
        return link

    def regenerate(self, user=None):
        self.token = new_enrollment_token()
        self.regenerated_at = timezone.now()
        self.updated_by = user
        self.save(update_fields=['token', 'regenerated_at', 'updated_by'])

    @property
    def display_headline(self):
        return self.headline or self.DEFAULT_HEADLINE

    def get_absolute_url(self):
        return reverse('online-join', args=[self.token])

    def public_url(self, request=None):
        path = self.get_absolute_url()
        if settings.PUBLIC_BASE_URL:
            return settings.PUBLIC_BASE_URL + path
        return request.build_absolute_uri(path) if request else path


class EnquiryStatus(models.Model):
    enquiry = models.ForeignKey(EnquiryData, on_delete=models.CASCADE, related_name='statuses')
    date_of_status = models.DateTimeField(auto_now_add=True)
    description = models.TextField(blank=True, null=True)

    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('completed', 'Completed'),
        ('in_progress', 'In Progress'),
        ('not_required', 'Not Required'),
        ('rejected', 'Rejected'),
    ]
    status = models.CharField(max_length=30, choices=STATUS_CHOICES, default='pending')

    LEAD_STATUS_CHOICES = [
        ('rnr', 'RNR'),
        ('callback', 'Callback'),
        ('interested', 'Interested'),
        ('not_interested', 'Not Interested'),
        ('converted', 'Converted'),
        ('follow_up', 'Follow Up'),
        ('closed', 'Closed'),
    ]
    call_status = models.CharField(max_length=30, choices=LEAD_STATUS_CHOICES, default='rnr')

    class Meta:
        verbose_name_plural = "Enquiry Statuses"

    def __str__(self):
        return f"Status for {self.enquiry.name} on {self.date_of_status.date()}"
