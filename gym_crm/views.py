import secrets
from datetime import datetime, timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.core.paginator import Paginator
from django.db.models import Count, F, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils import timezone
from django.views.decorators.http import require_POST

from home.decorators import admin_only

from . import services, sync
from .forms import ConvertForm, FollowupForm, GymLeadForm, StartTrialForm, SyncConfigForm
from .models import ORIGIN_CHOICES, PRIORITY_CHOICES, CrmSyncConfig, GymLead

TABS = (
    ('open', 'Open'),
    ('today', 'Due today'),
    ('overdue', 'Overdue'),
    ('trial', 'On trial'),
    ('won', 'Converted'),
    ('lost', 'Lost'),
    ('all', 'All'),
)


def _staff_name(user):
    return user.get_full_name() or user.email


def _push(request, lead):
    """Push to ByteBoot Day and tell the admin if it did not go through."""
    if not sync.is_configured():
        return
    if not sync.push_lead(lead):
        reason = sync.last_error or 'ByteBoot Day could not be reached.'
        messages.warning(request, f'Saved here, but not synced to ByteBoot Day: {reason} It will retry automatically.')


def _tab_filter(qs, tab):
    today = timezone.localdate()
    if tab == 'open':
        return qs.exclude(status__in=('WON', 'LOST'))
    if tab == 'today':
        return qs.exclude(status__in=('WON', 'LOST')).filter(next_followup_date__date=today)
    if tab == 'overdue':
        return qs.exclude(status__in=('WON', 'LOST')).filter(next_followup_date__date__lt=today)
    if tab in ('trial', 'won', 'lost'):
        return qs.filter(status=tab.upper())
    return qs


SORTS = {
    'lead': 'lead_number', 'gym': 'gym_name', 'stage': 'status', 'priority': 'priority',
    'next': 'next_followup_date', 'last': 'last_followup_date', 'created': 'created_at', 'value': 'estimated_value',
}
DEFAULT_DIRS = {'next': 'asc', 'gym': 'asc', 'lead': 'asc', 'stage': 'asc', 'priority': 'desc',
                'created': 'desc', 'last': 'desc', 'value': 'desc'}
DATE_FIELDS = (('created', 'Created', 'created_at'), ('next', 'Next follow-up', 'next_followup_date'),
               ('last', 'Last follow-up', 'last_followup_date'))
RANGES = (('today', 'Today'), ('7d', 'Last 7 days'), ('30d', 'Last 30 days'), ('month', 'This month'),
          ('next7', 'Next 7 days'), ('custom', 'Custom'))
PER_PAGE = (10, 25, 50, 100)


def _parse_date(value):
    try:
        return datetime.strptime(value, '%Y-%m-%d').date() if value else None
    except ValueError:
        return None


def _date_window(rng, start, end):
    today = timezone.localdate()
    return {
        'today': (today, today),
        '7d': (today - timedelta(days=6), today),
        '30d': (today - timedelta(days=29), today),
        'month': (today.replace(day=1), today),
        'next7': (today, today + timedelta(days=6)),
    }.get(rng, (start, end))


@login_required
@admin_only
def lead_list(request):
    g = request.GET
    tab = g.get('tab', 'open') if g.get('tab', 'open') in dict(TABS) else 'open'
    q = g.get('q', '').strip()
    priority = g.get('priority', '') if g.get('priority', '') in dict(PRIORITY_CHOICES) else ''
    source = g.get('source', '').strip()
    origin = g.get('origin', '') if g.get('origin', '') in dict(ORIGIN_CHOICES) else ''
    date_field = g.get('date_field', 'created') if g.get('date_field') in {d[0] for d in DATE_FIELDS} else 'created'
    rng = g.get('range', '') if g.get('range', '') in dict(RANGES) else ''
    date_from, date_to = _date_window(rng, _parse_date(g.get('from')), _parse_date(g.get('to')))
    if date_from and date_to and date_from > date_to:
        date_from, date_to = date_to, date_from

    base = GymLead.objects.all()
    filtered = base
    if q:
        filtered = filtered.filter(Q(gym_name__icontains=q) | Q(contact_person__icontains=q) | Q(phone__icontains=q)
                                   | Q(email__icontains=q) | Q(lead_number__icontains=q))
    if priority:
        filtered = filtered.filter(priority=priority)
    if source:
        filtered = filtered.filter(source=source)
    if origin:
        filtered = filtered.filter(origin=origin)
    column = dict((d[0], d[2]) for d in DATE_FIELDS)[date_field]
    if date_from:
        filtered = filtered.filter(**{f'{column}__date__gte': date_from})
    if date_to:
        filtered = filtered.filter(**{f'{column}__date__lte': date_to})

    today = timezone.localdate()
    open_q = ~Q(status__in=('WON', 'LOST'))
    count_spec = dict(
        open=Count('id', filter=open_q),
        today=Count('id', filter=open_q & Q(next_followup_date__date=today)),
        overdue=Count('id', filter=open_q & Q(next_followup_date__date__lt=today)),
        trial=Count('id', filter=Q(status='TRIAL')),
        won=Count('id', filter=Q(status='WON')),
        lost=Count('id', filter=Q(status='LOST')),
        all=Count('id'),
    )
    counts = base.aggregate(**count_spec)            # headline tiles: everything
    tab_counts = filtered.aggregate(**count_spec)    # tabs: within the current filters
    closed = (counts['won'] or 0) + (counts['lost'] or 0)
    conversion_rate = round(counts['won'] * 100 / closed) if closed else 0

    sort = g.get('sort') if g.get('sort') in SORTS else ('next' if tab in ('open', 'today', 'overdue') else 'created')
    direction = g.get('dir') if g.get('dir') in ('asc', 'desc') else DEFAULT_DIRS[sort]
    order = F(SORTS[sort]).desc(nulls_last=True) if direction == 'desc' else F(SORTS[sort]).asc(nulls_last=True)
    leads = _tab_filter(filtered, tab).select_related('gym').order_by(order, '-id')

    try:
        per_page = int(g.get('per_page', 25))
    except ValueError:
        per_page = 25
    per_page = per_page if per_page in PER_PAGE else 25
    page = Paginator(leads, per_page).get_page(g.get('page'))

    chips = []
    if q:
        chips.append(('q', f'Search: {q}'))
    if priority:
        chips.append(('priority', f'Priority: {dict(PRIORITY_CHOICES)[priority]}'))
    if source:
        chips.append(('source', f'Source: {source}'))
    if origin:
        chips.append(('origin', f'From: {dict(ORIGIN_CHOICES)[origin]}'))
    if date_from or date_to:
        label = dict((d[0], d[1]) for d in DATE_FIELDS)[date_field]
        span = dict(RANGES).get(rng) if rng and rng != 'custom' else \
            f"{date_from:%d %b %Y}" + (f" – {date_to:%d %b %Y}" if date_to and date_to != date_from else '') if date_from \
            else f"until {date_to:%d %b %Y}"
        chips.append(('dates', f'{label}: {span}'))

    sources = sorted(set(GymLead.objects.exclude(source='').values_list('source', flat=True)))
    return render(request, 'admin/crm/lead_list.html', {
        'page': page,
        'leads': page.object_list,
        'page_range': page.paginator.get_elided_page_range(page.number, on_each_side=1, on_ends=1),
        'tab': tab,
        'tabs': [(key, label, tab_counts.get(key, 0)) for key, label in TABS],
        'counts': counts,
        'conversion_rate': conversion_rate,
        'q': q, 'priority': priority, 'source': source, 'origin': origin,
        'date_field': date_field, 'range': rng,
        'date_from': date_from.isoformat() if date_from else '', 'date_to': date_to.isoformat() if date_to else '',
        'sort': sort, 'direction': direction, 'default_dirs': DEFAULT_DIRS,
        'per_page': per_page, 'per_page_options': PER_PAGE,
        'priority_choices': PRIORITY_CHOICES, 'origin_choices': ORIGIN_CHOICES, 'sources': sources,
        'date_fields': DATE_FIELDS, 'ranges': RANGES,
        'chips': chips, 'filters_active': bool(chips),
        'sync_configured': sync.is_configured(),
        'pending_sync': base.filter(Q(needs_sync=True) | Q(followups__needs_sync=True)).distinct().count(),
    })


@login_required
@admin_only
def lead_create(request):
    form = GymLeadForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        lead = form.save(commit=False)
        lead.created_by = request.user
        lead.assigned_to_name = lead.assigned_to_name or _staff_name(request.user)
        lead.changed_at = timezone.now()
        lead.needs_sync = True
        lead.save()
        _push(request, lead)
        messages.success(request, f'Lead {lead.lead_number} created.')
        return redirect('gym-crm-lead-detail', pk=lead.pk)
    return render(request, 'admin/crm/lead_form.html', {'form': form, 'title': 'New gym lead'})


@login_required
@admin_only
def lead_edit(request, pk):
    lead = get_object_or_404(GymLead, pk=pk)
    form = GymLeadForm(request.POST or None, instance=lead)
    if request.method == 'POST' and form.is_valid():
        lead = form.save(commit=False)
        lead.changed_at = timezone.now()
        lead.needs_sync = True
        lead.save()
        _push(request, lead)
        messages.success(request, f'Lead {lead.lead_number} updated.')
        return redirect('gym-crm-lead-detail', pk=lead.pk)
    return render(request, 'admin/crm/lead_form.html', {'form': form, 'lead': lead, 'title': f'Edit {lead.gym_name}'})


@login_required
@admin_only
def lead_detail(request, pk):
    lead = get_object_or_404(GymLead.objects.select_related('gym'), pk=pk)
    form = FollowupForm(request.POST or None, lead=lead)
    if request.method == 'POST' and form.is_valid():
        data = form.cleaned_data
        status = data['status'] if data['status'] != lead.status else None
        try:
            services.record_followup(
                lead, method=data['method'], summary=data['summary'], outcome=data['outcome'],
                next_action=data['next_action'], next_followup_date=data['next_followup_date'],
                new_status=status, staff_name=_staff_name(request.user),
            )
        except services.LeadActionError as exc:
            messages.error(request, str(exc))
        else:
            _push(request, lead)
            messages.success(request, 'Follow-up recorded.')
            return redirect('gym-crm-lead-detail', pk=lead.pk)
    return render(request, 'admin/crm/lead_detail.html', {
        'lead': lead,
        'form': form,
        'followups': lead.followups.all(),
        'sync_configured': sync.is_configured(),
    })


@login_required
@admin_only
def lead_start_trial(request, pk):
    lead = get_object_or_404(GymLead, pk=pk)
    if lead.status == 'WON' or lead.gym_id:
        messages.warning(request, 'This lead already has a gym.')
        return redirect('gym-crm-lead-detail', pk=lead.pk)
    form = StartTrialForm(request.POST or None, lead=lead, initial={
        'email': lead.email, 'phone': services.normalize_phone(lead.phone), 'address': lead.address,
    })
    if request.method == 'POST' and form.is_valid():
        data = form.cleaned_data
        try:
            if data['mode'] == 'existing':
                gym, _ = services.link_existing_gym(lead, data['existing_gym'], staff_name=_staff_name(request.user))
                done = f'Lead linked to existing gym "{gym.name}" ({lead.get_status_display()}).'
            else:
                gym, _ = services.start_trial(
                    lead, email=data['email'], phone=data['phone'], password=data['password'],
                    address=data['address'], trial_days=data['trial_days'] or services.DEFAULT_TRIAL_DAYS,
                    staff_name=_staff_name(request.user),
                )
                done = f'Trial started. Gym "{gym.name}" was created.'
        except services.LeadActionError as exc:
            form.add_error(None, str(exc))
        else:
            _push(request, lead)
            messages.success(request, done)
            return redirect('gym-crm-lead-detail', pk=lead.pk)
    return render(request, 'admin/crm/lead_action.html', {
        'lead': lead, 'form': form, 'action': 'trial',
        'title': 'Start trial', 'submit': 'Create gym and start trial',
    })


@login_required
@admin_only
def lead_convert(request, pk):
    lead = get_object_or_404(GymLead.objects.select_related('gym'), pk=pk)
    if lead.status == 'WON':
        messages.warning(request, 'This lead is already converted.')
        return redirect('gym-crm-lead-detail', pk=lead.pk)
    needs_account = not lead.gym or lead.gym.is_deleted
    form = ConvertForm(request.POST or None, lead=lead, needs_account=needs_account, initial={
        'email': lead.email, 'phone': services.normalize_phone(lead.phone), 'address': lead.address,
    })
    if request.method == 'POST' and form.is_valid():
        data = form.cleaned_data
        try:
            with transaction.atomic():
                if data.get('mode') == 'existing':
                    services.link_existing_gym(lead, data['existing_gym'], staff_name=_staff_name(request.user))
                    lead.refresh_from_db()
                if lead.status == 'WON':
                    gym = lead.gym  # linked gym already had an active plan
                else:
                    gym, _ = services.convert(
                        lead, months=data['months'], email=data.get('email', ''), phone=data.get('phone', ''),
                        password=data.get('password', ''), address=data.get('address', ''),
                        staff_name=_staff_name(request.user),
                    )
        except services.LeadActionError as exc:
            form.add_error(None, str(exc))
        else:
            _push(request, lead)
            messages.success(request, f'Lead converted. Gym "{gym.name}" is active.')
            return redirect('gym-office-detail', pk=gym.pk)
    return render(request, 'admin/crm/lead_action.html', {
        'lead': lead, 'form': form, 'action': 'convert',
        'title': 'Convert lead', 'submit': 'Convert and activate gym',
    })


@login_required
@admin_only
@require_POST
def sync_now(request):
    if not sync.is_configured():
        messages.error(request, 'Sync is not set up yet. Enter the ByteBoot Day address and token.')
        return redirect(reverse('admin-settings') + '?tab=integrations')
    everything = request.POST.get('scope') == 'all'
    pushed, failed = sync.push_pending(everything=everything)
    if failed:
        messages.warning(request, f'{pushed} lead(s) synced, {failed} failed: {sync.last_error or "ByteBoot Day could not be reached."}')
    else:
        messages.success(request, f'{pushed} lead(s) synced with ByteBoot Day.')
    next_url = request.POST.get('next', '')
    if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
        return redirect(next_url)
    return redirect('gym-crm')


@login_required
@admin_only
def sync_settings(request):
    """CRM sync now lives in the common super admin Settings page."""
    return redirect(reverse('admin-settings') + '?tab=integrations')
