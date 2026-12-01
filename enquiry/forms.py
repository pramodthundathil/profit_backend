import re

from django import forms
from django.utils import timezone

from home.models import GymBranch
from .models import EnquiryData, EnquiryStatus, OnlineEnrollmentLink

class EnquiryDataForm(forms.ModelForm):
    class Meta:
        model = EnquiryData
        fields = [
            'name', 'phone_number', 'email', 'age',
            'last_follow_up_date', 'next_follow_up_date',
            'status', 'conversion'
        ]
        widgets = {
            'last_follow_up_date': forms.DateInput(attrs={'type': 'date'}),
            'next_follow_up_date': forms.DateInput(attrs={'type': 'date'}),
        }

class EnquiryStatusForm(forms.ModelForm):
    class Meta:
        model = EnquiryStatus
        fields = ['description', 'status', 'call_status']
        widgets = {
            'description': forms.Textarea(attrs={'rows': 4}),
        }

class EnquiryFilterForm(forms.Form):
    search = forms.CharField(required=False, max_length=100)
    
    conversion = forms.ChoiceField(
        required=False,
        choices=[('', 'All'), ('False', 'Pending'), ('True', 'Converted')]
    )
    
    status = forms.ChoiceField(
        required=False,
        choices=[('', 'All')] + EnquiryData.STATUS_CHOICES
    )

    source = forms.ChoiceField(
        required=False,
        choices=[('', 'All sources')] + EnquiryData.SOURCE_CHOICES
    )
    
    start_date = forms.DateField(required=False, widget=forms.DateInput(attrs={'type': 'date'}))
    end_date = forms.DateField(required=False, widget=forms.DateInput(attrs={'type': 'date'}))


PHONE_RE = re.compile(r'^\+?[0-9][0-9 \-]{6,18}$')


def _clean_phone(value, label='Mobile number'):
    value = (value or '').strip()
    if not value:
        return value
    digits = re.sub(r'\D', '', value)
    if not PHONE_RE.match(value) or not 7 <= len(digits) <= 15:
        raise forms.ValidationError(f'Enter a valid {label.lower()}.')
    return ('+' if value.startswith('+') else '') + digits


class OnlineEnrollmentForm(forms.ModelForm):
    """Public join form a prospective member fills in after scanning the gym's QR code."""

    # Honeypot: real people never see or fill this field
    website = forms.CharField(required=False, widget=forms.TextInput(attrs={
        'tabindex': '-1', 'autocomplete': 'off',
    }))
    consent = forms.BooleanField(
        required=True,
        error_messages={'required': 'Please agree so the gym can contact you.'},
    )

    class Meta:
        model = EnquiryData
        fields = [
            'name', 'phone_number', 'email', 'gender', 'date_of_birth', 'address',
            'preferred_branch', 'fitness_goal', 'emergency_contact_name',
            'emergency_contact_number', 'medical_notes', 'message',
        ]
        labels = {
            'name': 'Full name',
            'phone_number': 'Mobile number',
            'email': 'Email',
            'date_of_birth': 'Date of birth',
            'preferred_branch': 'Preferred branch',
            'fitness_goal': 'Your main goal',
            'emergency_contact_name': 'Emergency contact name',
            'emergency_contact_number': 'Emergency contact number',
            'medical_notes': 'Injuries or medical conditions',
            'message': 'Anything else we should know?',
        }
        widgets = {
            'name': forms.TextInput(attrs={'autocomplete': 'name', 'placeholder': 'e.g. Arjun Menon'}),
            'phone_number': forms.TextInput(attrs={'autocomplete': 'tel', 'inputmode': 'tel', 'placeholder': 'e.g. 98765 43210'}),
            'email': forms.EmailInput(attrs={'autocomplete': 'email', 'placeholder': 'you@example.com'}),
            'date_of_birth': forms.DateInput(attrs={'type': 'date'}),
            'address': forms.Textarea(attrs={'rows': 2, 'autocomplete': 'street-address'}),
            'medical_notes': forms.Textarea(attrs={'rows': 2, 'placeholder': 'Leave blank if none'}),
            'message': forms.Textarea(attrs={'rows': 2, 'placeholder': 'Preferred timing, questions…'}),
            'emergency_contact_number': forms.TextInput(attrs={'inputmode': 'tel'}),
        }

    def __init__(self, *args, gym=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['gender'].required = True
        self.fields['gender'].choices = [('', 'Select')] + EnquiryData.GENDER_CHOICES
        self.fields['fitness_goal'].choices = [('', 'Select a goal')] + EnquiryData.GOAL_CHOICES
        branches = GymBranch.objects.filter(gym=gym, is_active=True, is_deleted=False).order_by('name') if gym else GymBranch.objects.none()
        if branches.exists():
            self.fields['preferred_branch'].queryset = branches
            self.fields['preferred_branch'].empty_label = 'Main gym / any branch'
        else:
            del self.fields['preferred_branch']

    def clean_name(self):
        name = ' '.join(self.cleaned_data['name'].split())
        if len(name) < 2:
            raise forms.ValidationError('Enter your full name.')
        return name

    def clean_phone_number(self):
        return _clean_phone(self.cleaned_data.get('phone_number'))

    def clean_emergency_contact_number(self):
        return _clean_phone(self.cleaned_data.get('emergency_contact_number'), 'Emergency contact number')

    def clean_date_of_birth(self):
        dob = self.cleaned_data.get('date_of_birth')
        if dob:
            today = timezone.localdate()
            if dob >= today or dob.year < today.year - 100:
                raise forms.ValidationError('Enter a valid date of birth.')
        return dob


class EnrollmentLinkForm(forms.ModelForm):
    class Meta:
        model = OnlineEnrollmentLink
        fields = ['headline']
        widgets = {'headline': forms.TextInput(attrs={'placeholder': OnlineEnrollmentLink.DEFAULT_HEADLINE})}
