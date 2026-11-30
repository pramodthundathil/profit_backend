"""Lead lifecycle on the gym side. Trials and conversions create real gyms here."""
import re
from datetime import datetime, time, timedelta

from dateutil.relativedelta import relativedelta
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from home.models import CustomUser, GymOffice, SubscriptionHistory

from .models import ACTION_ONLY_STATUSES, STATUS_CHOICES, GymLeadFollowup

DEFAULT_TRIAL_DAYS = 15
PHONE_RE = re.compile(r'^\+?1?\d{9,15}$')


class LeadActionError(Exception):
    pass


def normalize_phone(value):
    value = (value or '').strip()
    digits = re.sub(r'\D', '', value)
    return f"+{digits}" if value.startswith('+') else digits


def validate_gym_account(email, phone, password):
    """Errors that would stop a gym and its admin login from being created."""
    errors = []
    if not email:
        errors.append('A login email is required to create the gym.')
    elif GymOffice.objects.filter(email__iexact=email).exists():
        errors.append(f'A gym with the email {email} already exists.')
    elif CustomUser.objects.filter(email__iexact=email).exists():
        errors.append(f'A user with the email {email} already exists.')
    if not PHONE_RE.match(phone or ''):
        errors.append('Phone must be 9 to 15 digits, optionally starting with +.')
    if not password or len(password) < 6:
        errors.append('Password must be at least 6 characters.')
    return errors


def _create_gym(lead, *, email, phone, password, address, trial_ends_at):
    errors = validate_gym_account(email, phone, password)
    if errors:
        raise LeadActionError(' '.join(errors))
    gym = GymOffice.objects.create(
        name=lead.gym_name,
        address=address or lead.address or '-',
        email=email,
        phone=phone,
        is_active=True,
        trial_ends_at=trial_ends_at,
    )
    try:
        CustomUser.objects.create_user(
            email=email, password=password, role='gym_admin', gym=gym, phone_number=phone, is_active=True,
        )
    except (ValidationError, ValueError) as exc:
        raise LeadActionError(f'Could not create the gym admin login: {exc}')
    return gym


def _log(lead, summary, staff_name, origin='PROFIT'):
    return GymLeadFollowup.objects.create(
        lead=lead, method='SYSTEM', summary=summary, staff_name=staff_name, origin=origin,
    )


def validate_link(lead, gym):
    """Errors that stop a lead from being linked to an existing gym account."""
    errors = []
    if gym is None or gym.is_deleted:
        errors.append('That gym no longer exists.')
        return errors
    other = gym.crm_leads.exclude(status='LOST')
    if lead is not None and lead.pk:
        other = other.exclude(pk=lead.pk)
    other = other.first()
    if other:
        errors.append(f'{gym.name} is already linked to lead {other.lead_number} ({other.gym_name}).')
    return errors


@transaction.atomic
def link_existing_gym(lead, gym, *, staff_name='', origin='PROFIT'):
    """Connect a lead to a gym that already exists (e.g. added directly, or trial started earlier).

    The lead takes the gym's real state: an active plan or license makes it WON,
    otherwise it is ON TRIAL (an expired trial stays in TRIAL so you keep following up).
    """
    if lead.status == 'WON' and lead.gym_id:
        raise LeadActionError('This lead is already converted.')
    if lead.gym_id and lead.gym_id != gym.pk:
        raise LeadActionError('This lead is already linked to another gym.')
    errors = validate_link(lead, gym)
    if errors:
        raise LeadActionError(' '.join(errors))

    now = timezone.now()
    status = gym.get_subscription_status()
    lead.gym = gym
    if status['is_subscription_active']:
        lead.status = 'WON'
        lead.converted_at = lead.converted_at or now
        lead.next_followup_date = None
        state = 'an active plan, so the lead is marked Won'
    else:
        lead.status = 'TRIAL'
        lead.trial_started_at = lead.trial_started_at or gym.trial_started_at or now
        if gym.trial_ends_at and gym.trial_ends_at > now:
            reminder = max(gym.trial_ends_at - timedelta(days=2), now)
            if not lead.next_followup_date or lead.next_followup_date > reminder:
                lead.next_followup_date = reminder
            state = f'a trial until {timezone.localtime(gym.trial_ends_at):%d %b %Y}'
        else:
            lead.next_followup_date = lead.next_followup_date or now
            state = 'an expired trial; follow up to convert'
    lead.changed_at = now
    lead.needs_sync = True
    lead.save()

    followup = _log(lead, f'Linked to existing gym "{gym.name}" (ID {gym.id}), which has {state}.', staff_name, origin)
    return gym, followup


@transaction.atomic
def start_trial(lead, *, email, phone, password, address='', trial_days=DEFAULT_TRIAL_DAYS,
                staff_name='', origin='PROFIT'):
    """Create the gym on a free trial. The lead stays open in the TRIAL stage."""
    if lead.status == 'WON':
        raise LeadActionError('This lead is already converted.')
    if lead.gym_id:
        raise LeadActionError('This lead already has a gym on trial.')
    trial_days = max(1, min(int(trial_days or DEFAULT_TRIAL_DAYS), 90))
    now = timezone.now()
    trial_ends_at = now + timedelta(days=trial_days)

    gym = _create_gym(lead, email=email, phone=normalize_phone(phone), password=password,
                      address=address, trial_ends_at=trial_ends_at)

    lead.gym = gym
    lead.status = 'TRIAL'
    lead.trial_started_at = now
    # Follow up two days before the trial runs out, unless already scheduled sooner.
    reminder = trial_ends_at - timedelta(days=2)
    if not lead.next_followup_date or lead.next_followup_date > reminder:
        lead.next_followup_date = max(reminder, now)
    lead.changed_at = now
    lead.needs_sync = True
    lead.save()

    followup = _log(
        lead,
        f'Trial started: gym "{gym.name}" (ID {gym.id}) created with a {trial_days}-day trial '
        f'until {timezone.localtime(trial_ends_at):%d %b %Y}. Admin login: {email}.',
        staff_name, origin,
    )
    return gym, followup


@transaction.atomic
def convert(lead, *, months=12, email='', phone='', password='', address='', staff_name='', origin='PROFIT'):
    """Convert the lead: create the gym if there is none, end any trial and start the paid plan."""
    if lead.status == 'WON':
        raise LeadActionError('This lead is already converted.')
    months = max(1, min(int(months or 12), 60))
    now = timezone.now()
    today = timezone.localdate()

    gym = lead.gym
    created = False
    if gym is None or gym.is_deleted:
        gym = _create_gym(lead, email=email, phone=normalize_phone(phone), password=password,
                          address=address, trial_ends_at=now)
        created = True

    valid_until = today + relativedelta(months=months)
    previous = gym.subscription_valid_until
    gym.trial_ends_at = min(gym.trial_ends_at, now) if gym.trial_ends_at else now
    gym.subscription_started_at = gym.subscription_started_at or now
    gym.subscription_valid_until = max(valid_until, previous) if previous else valid_until
    gym.is_active = True
    gym.save()

    tz = timezone.get_current_timezone()
    SubscriptionHistory.objects.create(
        gym=gym,
        started_at=now,
        expires_at=timezone.make_aware(datetime.combine(gym.subscription_valid_until, time.min), tz),
        previous_expires_at=timezone.make_aware(datetime.combine(previous, time.min), tz) if previous else None,
        plan_name=f'CRM conversion - {months} month{"s" if months > 1 else ""}',
        amount_paid=lead.estimated_value or 0,
        is_extension=bool(previous),
    )

    lead.gym = gym
    lead.status = 'WON'
    lead.converted_at = now
    lead.next_followup_date = None
    lead.changed_at = now
    lead.needs_sync = True
    lead.save()

    followup = _log(
        lead,
        f'Converted: gym "{gym.name}" (ID {gym.id}) {"created and " if created else ""}activated '
        f'with a {months}-month plan until {gym.subscription_valid_until:%d %b %Y}.',
        staff_name, origin,
    )
    return gym, followup


@transaction.atomic
def record_followup(lead, *, method, summary, outcome='', next_action='', next_followup_date=None,
                    new_status=None, staff_name=''):
    now = timezone.now()
    if new_status in ACTION_ONLY_STATUSES:
        raise LeadActionError('Use Start Trial or Convert to move a lead to Trial or Won.')
    if new_status and new_status in dict(STATUS_CHOICES) and lead.status != 'WON':
        lead.status = new_status
    if lead.status == 'LOST':
        next_followup_date = None

    followup = GymLeadFollowup.objects.create(
        lead=lead, method=method, summary=summary, outcome=outcome, next_action=next_action,
        next_followup_date=next_followup_date, staff_name=staff_name, interaction_time=now,
    )
    lead.last_followup_date = now
    if lead.status == 'LOST':
        lead.next_followup_date = None
    elif next_followup_date:
        lead.next_followup_date = next_followup_date
    lead.changed_at = now
    lead.needs_sync = True
    lead.save()
    return followup


@transaction.atomic
def detach_from_byteboot(lead, *, staff_name='', reason='Removed from the Gym CRM in ByteBoot Day.'):
    """ByteBoot Day turned this back into a normal lead: close it here, keeping its history."""
    if lead.gym_id:
        raise LeadActionError(f'This lead has gym "{lead.gym.name}" (ID {lead.gym_id}) and cannot be removed.')
    now = timezone.now()
    lead.status = 'LOST'
    lead.lost_reason = reason
    lead.next_followup_date = None
    lead.changed_at = now
    lead.needs_sync = False
    lead.save()
    return _log(lead, f'Closed: {reason}', staff_name or 'ByteBoot Day', 'BYTEBOOT')
