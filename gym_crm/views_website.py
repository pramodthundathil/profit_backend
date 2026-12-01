"""Super admin › Sales › Website enquiries: review landing-page demo requests and convert them into leads."""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from home.decorators import admin_only

from . import services, sync
from .forms import GymLeadForm
from .models import ENQUIRY_OPEN_STATUSES, GymLead, WebsiteEnquiry
from .views import _push, _staff_name

TABS = (
    ('new', 'New', Q(status='NEW')),
    ('contacted', 'Contacted', Q(status='CONTACTED')),
    ('converted', 'Converted', Q(status='CONVERTED')),
    ('closed', 'Closed', Q(status='CLOSED')),
    ('all', 'All', Q()),
)
PER_PAGE = (10, 25, 50, 100)


def _back(request, fallback='web-enquiries'):
    """Redirect to the list page the admin came from (same host only), else the inbox."""
    back = request.POST.get('next', '')
    safe = url_has_allowed_host_and_scheme(back, allowed_hosts={request.get_host()}, require_https=request.is_secure())
    return redirect(back if back and safe else fallback)


def _sync_message(request, lead, created):
    verb = 'created' if created else 'updated'
    if not sync.is_configured():
        messages.success(request, f'Lead {lead.lead_number} {verb}. ByteBoot Day sync is off, so it will sync once it is turned on.')
        return
    _push(request, lead)  # warns by itself if the push failed
    lead.refresh_from_db(fields=['needs_sync'])
    if not lead.needs_sync:
        messages.success(request, f'Lead {lead.lead_number} {verb} and sent to ByteBoot Day.')


@login_required
@admin_only
def enquiry_list(request):
    tab = request.GET.get('tab', 'new')
    tab = tab if tab in {t[0] for t in TABS} else 'new'
    q = request.GET.get('q', '').strip()

    qs = WebsiteEnquiry.objects.select_related('lead')
    if q:
        qs = qs.filter(Q(name__icontains=q) | Q(gym_name__icontains=q) | Q(phone__icontains=q) | Q(city__icontains=q))
    counts = qs.aggregate(**{key: Count('id', filter=cond) for key, _, cond in TABS})
    try:
        per_page = int(request.GET.get('per_page', 25))
    except (TypeError, ValueError):
        per_page = 25
    per_page = per_page if per_page in PER_PAGE else 25
    page = Paginator(qs.filter(dict((t[0], t[2]) for t in TABS)[tab]), per_page).get_page(request.GET.get('page'))

    return render(request, 'admin/crm/website_enquiries.html', {
        'page': page,
        'enquiries': page.object_list,
        'tab': tab,
        'tabs': [(key, label, counts[key]) for key, label, _ in TABS],
        'q': q,
        'per_page': per_page,
        'per_page_options': PER_PAGE,
        'page_range': page.paginator.get_elided_page_range(page.number, on_each_side=1, on_ends=1),
        'sync_configured': sync.is_configured(),
        'today': timezone.localdate(),
    })


@login_required
@admin_only
def enquiry_convert(request, pk):
    enquiry = get_object_or_404(WebsiteEnquiry, pk=pk)
    if not enquiry.is_open:
        messages.info(request, f'This enquiry is already {enquiry.get_status_display().lower()}.')
        return redirect('web-enquiries')

    initial = {
        'gym_name': enquiry.gym_name,
        'contact_person': enquiry.name,
        'phone': enquiry.phone,
        'address': enquiry.city,
        'source': 'Website',
        'priority': 'HIGH',
        'status': 'NEW',
        'assigned_to_name': _staff_name(request.user),
        'next_followup_date': timezone.localtime().replace(second=0, microsecond=0),
        'notes': services.enquiry_summary(enquiry),
    }
    form = GymLeadForm(request.POST or None, initial=initial)
    if request.method == 'POST' and form.is_valid():
        try:
            lead = services.convert_enquiry(enquiry, form.save(commit=False),
                                            user=request.user, staff_name=_staff_name(request.user))
        except services.LeadActionError as exc:
            messages.error(request, str(exc))
            return redirect('web-enquiries')
        _sync_message(request, lead, created=True)
        return redirect('gym-crm-lead-detail', pk=lead.pk)

    return render(request, 'admin/crm/website_enquiry_convert.html', {
        'form': form,
        'enquiry': enquiry,
        'matches': services.matching_open_leads(enquiry)[:5],
        'sync_configured': sync.is_configured(),
    })


@login_required
@admin_only
@require_POST
def enquiry_attach(request, pk, lead_pk):
    enquiry = get_object_or_404(WebsiteEnquiry, pk=pk)
    lead = get_object_or_404(GymLead, pk=lead_pk)
    try:
        services.attach_enquiry(enquiry, lead, user=request.user, staff_name=_staff_name(request.user))
    except services.LeadActionError as exc:
        messages.error(request, str(exc))
        return redirect('web-enquiry-convert', pk=pk) if enquiry.is_open else redirect('web-enquiries')
    _sync_message(request, lead, created=False)
    return redirect('gym-crm-lead-detail', pk=lead.pk)


@login_required
@admin_only
@require_POST
def enquiry_status(request, pk):
    enquiry = get_object_or_404(WebsiteEnquiry, pk=pk)
    action = request.POST.get('action')
    transitions = {
        'contacted': (ENQUIRY_OPEN_STATUSES, 'CONTACTED', 'Marked as contacted.'),
        'close': (ENQUIRY_OPEN_STATUSES, 'CLOSED', 'Enquiry closed.'),
        'reopen': (('CLOSED',), 'NEW', 'Enquiry reopened.'),
    }
    if action not in transitions or enquiry.status not in transitions[action][0]:
        messages.error(request, 'That action is not available for this enquiry.')
    else:
        _, enquiry.status, text = transitions[action]
        note = request.POST.get('note', '').strip()[:500]
        if note:
            stamp = f'{timezone.localtime():%d %b %Y %H:%M} {_staff_name(request.user)}'
            enquiry.admin_notes = (enquiry.admin_notes + '\n' if enquiry.admin_notes else '') + f'{stamp}: {note}'
        enquiry.save(update_fields=['status', 'admin_notes', 'updated_at'])
        messages.success(request, f'{enquiry.gym_name}: {text}')
    return _back(request)


@login_required
@admin_only
@require_POST
def enquiry_delete(request, pk):
    """Permanently delete one enquiry. A lead it was converted into is kept."""
    enquiry = get_object_or_404(WebsiteEnquiry, pk=pk)
    name = enquiry.gym_name
    enquiry.delete()
    messages.success(request, f'{name}: enquiry deleted permanently.')
    return _back(request)


@login_required
@admin_only
@require_POST
def enquiry_bulk_delete(request):
    """Permanently delete the ticked enquiries. Leads they were converted into are kept."""
    ids = [int(i) for i in request.POST.getlist('ids') if i.isdigit()]
    if not ids:
        messages.error(request, 'Select at least one enquiry to delete.')
        return _back(request)
    deleted, _ = WebsiteEnquiry.objects.filter(pk__in=ids).delete()
    messages.success(request, f'{deleted} enquir{"y" if deleted == 1 else "ies"} deleted permanently.')
    return _back(request)
