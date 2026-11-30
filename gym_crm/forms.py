from datetime import timedelta

from django import forms
from django.utils import timezone

from .models import MANUAL_STATUS_CHOICES, METHOD_CHOICES, CrmSyncConfig, GymLead
from .services import DEFAULT_TRIAL_DAYS, normalize_phone, validate_gym_account

TEXT = {'class': 'form-control'}
SELECT = {'class': 'form-select'}


class GymLeadForm(forms.ModelForm):
    status = forms.ChoiceField(choices=MANUAL_STATUS_CHOICES, widget=forms.Select(attrs=SELECT))

    class Meta:
        model = GymLead
        fields = ['gym_name', 'contact_person', 'phone', 'email', 'address', 'source', 'priority',
                  'status', 'estimated_value', 'assigned_to_name', 'next_followup_date', 'notes', 'lost_reason']
        labels = {
            'gym_name': 'Gym name', 'assigned_to_name': 'Assigned to',
            'estimated_value': 'Estimated value', 'next_followup_date': 'Next follow-up',
        }
        widgets = {
            'gym_name': forms.TextInput(attrs=TEXT),
            'contact_person': forms.TextInput(attrs=TEXT),
            'phone': forms.TextInput(attrs=TEXT),
            'email': forms.EmailInput(attrs=TEXT),
            'address': forms.Textarea(attrs={**TEXT, 'rows': 2}),
            'source': forms.Select(attrs=SELECT, choices=[(s, s) for s in (
                'Website', 'Referral', 'Cold Call', 'Social Media', 'Walk-in', 'Trade Show', 'ByteBoot Day')]),
            'priority': forms.Select(attrs=SELECT),
            'estimated_value': forms.NumberInput(attrs={**TEXT, 'step': '0.01'}),
            'assigned_to_name': forms.TextInput(attrs=TEXT),
            'next_followup_date': forms.DateTimeInput(attrs={**TEXT, 'type': 'datetime-local'}, format='%Y-%m-%dT%H:%M'),
            'notes': forms.Textarea(attrs={**TEXT, 'rows': 3}),
            'lost_reason': forms.Textarea(attrs={**TEXT, 'rows': 2}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        lead = self.instance
        if lead.pk and lead.status in ('TRIAL', 'WON'):
            # Keep the action-only stage visible; it can still move to Lost (trial) but not be set by hand.
            current = (lead.status, lead.get_status_display())
            choices = [current] if lead.status == 'WON' else [current, *MANUAL_STATUS_CHOICES]
            self.fields['status'].choices = choices

    def clean(self):
        data = super().clean()
        if data.get('status') == 'LOST':
            data['next_followup_date'] = None
        return data


class FollowupForm(forms.Form):
    method = forms.ChoiceField(choices=[c for c in METHOD_CHOICES if c[0] != 'SYSTEM'],
                               widget=forms.Select(attrs=SELECT), label='Channel')
    status = forms.ChoiceField(choices=MANUAL_STATUS_CHOICES, widget=forms.Select(attrs=SELECT), label='Stage')
    summary = forms.CharField(widget=forms.Textarea(attrs={**TEXT, 'rows': 3}), label='What was discussed')
    outcome = forms.CharField(required=False, max_length=255, widget=forms.TextInput(attrs=TEXT))
    next_action = forms.CharField(required=False, max_length=255, widget=forms.TextInput(attrs=TEXT), label='Next action')
    next_followup_date = forms.DateTimeField(
        required=False, label='Next follow-up',
        widget=forms.DateTimeInput(attrs={**TEXT, 'type': 'datetime-local'}, format='%Y-%m-%dT%H:%M'),
        input_formats=['%Y-%m-%dT%H:%M'],
    )

    def __init__(self, *args, lead=None, **kwargs):
        super().__init__(*args, **kwargs)
        if lead is not None:
            if lead.status == 'TRIAL':
                self.fields['status'].choices = [('TRIAL', 'On Trial'), *MANUAL_STATUS_CHOICES]
            elif lead.status == 'WON':
                self.fields['status'].choices = [('WON', 'Won')]
            self.initial.setdefault('status', lead.status)
            self.initial.setdefault('next_followup_date',
                                    (timezone.localtime() + timedelta(days=1)).replace(hour=10, minute=0))


class GymAccountForm(forms.Form):
    """Login details for the gym that a trial or conversion creates."""
    email = forms.EmailField(widget=forms.EmailInput(attrs=TEXT), label='Gym login email')
    phone = forms.CharField(widget=forms.TextInput(attrs=TEXT), label='Gym phone')
    address = forms.CharField(required=False, widget=forms.Textarea(attrs={**TEXT, 'rows': 2}))
    password = forms.CharField(widget=forms.PasswordInput(attrs=TEXT), min_length=6)
    confirm_password = forms.CharField(widget=forms.PasswordInput(attrs=TEXT), label='Confirm password')

    def clean(self):
        data = super().clean()
        if data.get('password') != data.get('confirm_password'):
            raise forms.ValidationError('Passwords do not match.')
        data['phone'] = normalize_phone(data.get('phone'))
        for error in validate_gym_account(data.get('email'), data.get('phone'), data.get('password')):
            self.add_error(None, error)
        return data


class StartTrialForm(GymAccountForm):
    trial_days = forms.IntegerField(min_value=1, max_value=90, initial=DEFAULT_TRIAL_DAYS,
                                    widget=forms.NumberInput(attrs=TEXT), label='Trial length (days)')


class ConvertForm(GymAccountForm):
    months = forms.IntegerField(min_value=1, max_value=60, initial=12,
                                widget=forms.NumberInput(attrs=TEXT), label='Plan length (months)')

    def __init__(self, *args, needs_account=True, **kwargs):
        super().__init__(*args, **kwargs)
        self.needs_account = needs_account
        if not needs_account:
            for name in ('email', 'phone', 'address', 'password', 'confirm_password'):
                del self.fields[name]

    def clean(self):
        if not self.needs_account:
            return forms.Form.clean(self)
        return super().clean()


class SyncConfigForm(forms.ModelForm):
    # Plain text so internal hosts like http://byteboot:8000 are accepted.
    byteboot_url = forms.CharField(required=False, label='ByteBoot Day address',
                                   widget=forms.TextInput(attrs={**TEXT, 'placeholder': 'https://day.byteboot.in'}))

    class Meta:
        model = CrmSyncConfig
        fields = ['enabled', 'byteboot_url', 'token']
        labels = {'enabled': 'Sync turned on', 'byteboot_url': 'ByteBoot Day address', 'token': 'Sync token'}
        widgets = {
            'enabled': forms.CheckboxInput(attrs={'class': 'form-check-input'}),
            'byteboot_url': forms.URLInput(attrs={**TEXT, 'placeholder': 'https://day.byteboot.in'}),
            'token': forms.TextInput(attrs={**TEXT, 'autocomplete': 'off', 'spellcheck': 'false'}),
        }

    def clean_byteboot_url(self):
        url = (self.cleaned_data.get('byteboot_url') or '').strip().rstrip('/')
        if url and not url.startswith(('http://', 'https://')):
            raise forms.ValidationError('The address must start with http:// or https://.')
        return url
