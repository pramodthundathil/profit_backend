import secrets

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from home.decorators import admin_only

from . import services, sync
from .forms import ConvertForm, FollowupForm, GymLeadForm, StartTrialForm, SyncConfigForm
from .models import CrmSyncConfig, GymLead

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
        messages.warning(request, 'Saved here, but ByteBoot Day could not be reached. It will sync on the next retry.')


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


@login_required
@admin_only
def lead_list(request):
    tab = request.GET.get('tab', 'open')
    if tab not in dict(TABS):
        tab = 'open'
    q = request.GET.get('q', '').strip()

    base = GymLead.objects.all()
    today = timezone.localdate()
    open_q = ~Q(status__in=('WON', 'LOST'))
    counts = base.aggregate(
        open=Count('id', filter=open_q),
        today=Count('id', filter=open_q & Q(next_followup_date__date=today)),
        overdue=Count('id', filter=open_q & Q(next_followup_date__date__lt=today)),
        trial=Count('id', filter=Q(status='TRIAL')),
        won=Count('id', filter=Q(status='WON')),
        lost=Count('id', filter=Q(status='LOST')),
        all=Count('id'),
    )
    closed = (counts['won'] or 0) + (counts['lost'] or 0)
    conversion_rate = round(counts['won'] * 100 / closed) if closed else 0

    leads = _tab_filter(base, tab).select_related('gym')
    if q:
        leads = leads.filter(Q(gym_name__icontains=q) | Q(contact_person__icontains=q) | Q(phone__icontains=q)
                             | Q(email__icontains=q) | Q(lead_number__icontains=q))
    if tab in ('open', 'today', 'overdue'):
        leads = leads.order_by('next_followup_date', '-created_at')

    return render(request, 'admin/crm/lead_list.html', {
        'leads': leads[:500],
        'tab': tab,
        'tabs': [(key, label, counts.get(key, 0)) for key, label in TABS],
        'counts': counts,
        'conversion_rate': conversion_rate,
        'q': q,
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
    form = StartTrialForm(request.POST or None, initial={
        'email': lead.email, 'phone': services.normalize_phone(lead.phone), 'address': lead.address,
    })
    if request.method == 'POST' and form.is_valid():
        data = form.cleaned_data
        try:
            gym, _ = services.start_trial(
                lead, email=data['email'], phone=data['phone'], password=data['password'],
                address=data['address'], trial_days=data['trial_days'], staff_name=_staff_name(request.user),
            )
        except services.LeadActionError as exc:
            form.add_error(None, str(exc))
        else:
            _push(request, lead)
            messages.success(request, f'Trial started. Gym "{gym.name}" was created.')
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
    form = ConvertForm(request.POST or None, needs_account=needs_account, initial={
        'email': lead.email, 'phone': services.normalize_phone(lead.phone), 'address': lead.address,
    })
    if request.method == 'POST' and form.is_valid():
        data = form.cleaned_data
        try:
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
        return redirect('gym-crm-sync-settings')
    everything = request.POST.get('scope') == 'all'
    pushed, failed = sync.push_pending(everything=everything)
    if failed:
        messages.warning(request, f'{pushed} lead(s) synced, {failed} could not reach ByteBoot Day.')
    else:
        messages.success(request, f'{pushed} lead(s) synced with ByteBoot Day.')
    return redirect(request.POST.get('next') or 'gym-crm')


@login_required
@admin_only
def sync_settings(request):
    config = CrmSyncConfig.load()
    if request.method == 'POST':
        if request.POST.get('generate_token'):
            config.token = secrets.token_urlsafe(32)
            config.byteboot_url = request.POST.get('byteboot_url', config.byteboot_url).strip().rstrip('/')
            config.save()
            messages.success(request, 'New token generated. Copy it into ByteBoot Day sync settings.')
            return redirect('gym-crm-sync-settings')
        form = SyncConfigForm(request.POST, instance=config)
        if form.is_valid():
            form.save()
            if request.POST.get('test'):
                ok, message = sync.test_connection()
                (messages.success if ok else messages.error)(request, message)
            else:
                messages.success(request, 'Sync settings saved.')
            return redirect('gym-crm-sync-settings')
    else:
        form = SyncConfigForm(instance=config)
    return render(request, 'admin/crm/sync_settings.html', {
        'form': form,
        'config': config,
        'configured': sync.is_configured(),
        'from_env': not config.pk and sync.is_configured(),
        'pending': GymLead.objects.filter(Q(needs_sync=True) | Q(followups__needs_sync=True)).distinct().count(),
        'total': GymLead.objects.count(),
        'inbound_url': request.build_absolute_uri('/crm-sync/'),
    })
