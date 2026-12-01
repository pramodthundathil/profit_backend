"""Online enrolment: each gym's public join link / QR code, and turning submissions into members.

Flow: a prospective member scans the gym's QR code (or opens its link) -> fills in the join form ->
an EnquiryData row with source='online' lands in that gym's CRM -> staff approve it, which creates
the member and takes them straight to "Add subscription" to record the plan, EMI and payment.
"""
import io

import segno
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.db import transaction
from django.db.models import Count, Q
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.text import slugify
from django.views.decorators.http import require_POST

from members.models import Member
from .forms import EnrollmentLinkForm, OnlineEnrollmentForm
from .models import EnquiryData, EnquiryStatus, OnlineEnrollmentLink
from .views import _create_member_from_enquiry, get_base_queryset

SETTINGS_ROLES = ('gym_admin', 'branch_admin')   # can see the link, QR and poster
EDIT_ROLES = ('gym_admin',)                      # can pause it or issue a new link
APPROVE_ROLES = ('gym_admin', 'branch_admin', 'staff')

SUBMIT_LIMIT = 8            # submissions per IP ...
SUBMIT_WINDOW = 60 * 60     # ... per hour


# ---------------------------------------------------------------- helpers

def _client_ip(request):
    forwarded = request.META.get('HTTP_X_FORWARDED_FOR', '')
    return forwarded.split(',')[0].strip() if forwarded else request.META.get('REMOTE_ADDR', '')


def _age(dob):
    if not dob:
        return None
    today = timezone.localdate()
    return today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))


def _qr(link, request):
    return segno.make(link.public_url(request), error='q')


def _settings_user(request):
    """Return the user's gym when they may manage the enrolment link, else None (with a message)."""
    user = request.user
    if user.role not in SETTINGS_ROLES or not user.gym:
        messages.error(request, 'Only gym administrators can manage online enrolment.')
        return None
    return user.gym


# ---------------------------------------------------------------- public pages

def public_join(request, token):
    link = OnlineEnrollmentLink.objects.select_related('gym').filter(token=token).first()
    gym = link.gym if link else None
    if not link or not link.is_active or gym.is_deleted or not gym.is_active:
        return render(request, 'enquiries/public_join.html', {'closed': True, 'gym': gym}, status=404 if not link else 200)

    form = OnlineEnrollmentForm(request.POST or None, gym=gym)
    if request.method == 'POST':
        if request.POST.get('website'):
            # Honeypot filled in: a bot. Pretend it worked and store nothing.
            return redirect('online-join-done', token=token)

        key = f'online-join:{_client_ip(request)}'
        attempts = cache.get(key, 0)
        if attempts >= SUBMIT_LIMIT:
            form.add_error(None, 'Too many submissions from this device. Please try again in a little while or call the gym.')
        elif form.is_valid():
            cache.set(key, attempts + 1, SUBMIT_WINDOW)
            _save_submission(gym, form)
            request.session['online_join_name'] = form.cleaned_data['name'].split()[0]
            return redirect('online-join-done', token=token)

    return render(request, 'enquiries/public_join.html', {'form': form, 'gym': gym, 'link': link})


@transaction.atomic
def _save_submission(gym, form):
    """Store a submission. A repeat from the same phone updates the open request instead of duplicating it."""
    data = form.cleaned_data
    enquiry = (EnquiryData.objects.select_for_update()
               .filter(gym=gym, phone_number=data['phone_number'], conversion=False)
               .exclude(status__in=['rejected', 'not_required', 'completed'])
               .order_by('-id').first())
    resubmitted = enquiry is not None
    if enquiry:
        for field in form.Meta.fields:
            if field in data:
                setattr(enquiry, field, data[field])
    else:
        enquiry = form.save(commit=False)
        enquiry.gym = gym

    enquiry.source = 'online'
    enquiry.status = 'pending'
    enquiry.submitted_at = timezone.now()
    enquiry.age = _age(enquiry.date_of_birth) or enquiry.age
    enquiry.next_follow_up_date = timezone.localdate()
    enquiry.save()
    EnquiryStatus.objects.create(
        enquiry=enquiry,
        status='pending',
        call_status='follow_up',
        description=('Submitted the online enrolment form again.' if resubmitted
                     else 'Submitted the online enrolment form. Review and approve to add as a member.'),
    )
    return enquiry


def public_join_done(request, token):
    link = get_object_or_404(OnlineEnrollmentLink.objects.select_related('gym'), token=token)
    return render(request, 'enquiries/public_join_done.html', {
        'gym': link.gym,
        'link': link,
        'first_name': request.session.pop('online_join_name', ''),
    })


# ---------------------------------------------------------------- gym settings

@login_required
def enrollment_settings(request):
    gym = _settings_user(request)
    if not gym:
        return redirect('user-dashboard')
    link = OnlineEnrollmentLink.for_gym(gym)
    can_edit = request.user.role in EDIT_ROLES

    form = EnrollmentLinkForm(request.POST or None, instance=link)
    if request.method == 'POST':
        if not can_edit:
            messages.error(request, 'Only the gym owner can change online enrolment.')
        elif form.is_valid():
            link = form.save(commit=False)
            link.updated_by = request.user
            link.save()
            messages.success(request, 'Online enrolment saved.')
        return redirect('enquiries:online_enrollment')

    online = EnquiryData.objects.filter(gym=gym, source='online')
    month_start = timezone.localdate().replace(day=1)
    stats = online.aggregate(
        total=Count('id'),
        this_month=Count('id', filter=Q(date_created__gte=month_start)),
        converted=Count('id', filter=Q(conversion=True)),
        waiting=Count('id', filter=Q(conversion=False) & ~Q(status__in=['rejected', 'not_required', 'completed'])),
    )
    return render(request, 'enquiries/online_enrollment_settings.html', {
        'link': link,
        'form': form,
        'can_edit': can_edit,
        'public_url': link.public_url(request),
        'qr_svg': _qr(link, request).svg_inline(scale=1, border=0, omitsize=True, dark='#17150F'),
        'stats': stats,
    })


@login_required
@require_POST
def enrollment_toggle(request):
    gym = _settings_user(request)
    if not gym:
        return redirect('user-dashboard')
    if request.user.role not in EDIT_ROLES:
        messages.error(request, 'Only the gym owner can pause or resume online enrolment.')
        return redirect('enquiries:online_enrollment')
    link = OnlineEnrollmentLink.for_gym(gym)
    link.is_active = not link.is_active
    link.updated_by = request.user
    link.save(update_fields=['is_active', 'updated_by'])
    messages.success(request, 'Online enrolment is live again.' if link.is_active
                     else 'Online enrolment paused. The link and QR code now show a "not accepting" page.')
    return redirect('enquiries:online_enrollment')


@login_required
@require_POST
def enrollment_regenerate(request):
    gym = _settings_user(request)
    if not gym:
        return redirect('user-dashboard')
    if request.user.role not in EDIT_ROLES:
        messages.error(request, 'Only the gym owner can create a new link.')
        return redirect('enquiries:online_enrollment')
    OnlineEnrollmentLink.for_gym(gym).regenerate(request.user)
    messages.success(request, 'New link and QR code created. The old link and printed QR codes no longer work, so print the new poster.')
    return redirect('enquiries:online_enrollment')


LOGO_MAX_BYTES = 2 * 1024 * 1024
LOGO_FORMATS = {'PNG': 'png', 'JPEG': 'jpg', 'WEBP': 'webp'}


@login_required
@require_POST
def enrollment_logo(request):
    """Let the gym owner set the logo shown on the join page and the QR poster."""
    gym = _settings_user(request)
    if not gym:
        return redirect('user-dashboard')
    if request.user.role not in EDIT_ROLES:
        messages.error(request, 'Only the gym owner can change the logo.')
        return redirect('enquiries:online_enrollment')
    upload = request.FILES.get('logo')
    if not upload:
        messages.error(request, 'Choose an image to upload.')
        return redirect('enquiries:online_enrollment')
    if upload.size > LOGO_MAX_BYTES:
        messages.error(request, 'The logo must be 2 MB or smaller.')
        return redirect('enquiries:online_enrollment')
    try:
        from PIL import Image
        with Image.open(upload) as img:
            img.verify()
            ext = LOGO_FORMATS.get(img.format)
    except Exception:
        ext = None
    if not ext:
        messages.error(request, 'Upload a PNG, JPG or WebP image.')
        return redirect('enquiries:online_enrollment')
    upload.seek(0)
    old = gym.logo.name if gym.logo else None
    gym.logo.save(f'{slugify(gym.name) or "gym"}-logo.{ext}', upload, save=False)
    gym.save(update_fields=['logo', 'updated_at'])
    if old and old != gym.logo.name:
        gym.logo.storage.delete(old)
    messages.success(request, 'Logo updated. It now shows on your join page and poster.')
    return redirect('enquiries:online_enrollment')


@login_required
def enrollment_qr_download(request, fmt):
    gym = _settings_user(request)
    if not gym:
        return redirect('user-dashboard')
    link = OnlineEnrollmentLink.for_gym(gym)
    qr = _qr(link, request)
    buf = io.BytesIO()
    if fmt == 'png':
        qr.save(buf, kind='png', scale=24, border=2, dark='#17150F')
        content_type = 'image/png'
    else:
        qr.save(buf, kind='svg', scale=10, border=2, dark='#17150F')
        content_type = 'image/svg+xml'
    response = HttpResponse(buf.getvalue(), content_type=content_type)
    response['Content-Disposition'] = f'attachment; filename="{slugify(gym.name) or "gym"}-join-qr.{fmt}"'
    return response


@login_required
def enrollment_poster(request):
    gym = _settings_user(request)
    if not gym:
        return redirect('user-dashboard')
    link = OnlineEnrollmentLink.for_gym(gym)
    public_url = link.public_url(request)
    return render(request, 'enquiries/enrollment_poster.html', {
        'gym': gym,
        'link': link,
        'public_url': public_url,
        'short_url': public_url.split('://', 1)[-1],
        'qr_svg': _qr(link, request).svg_inline(scale=1, border=0, omitsize=True, dark='#17150F'),
    })


# ---------------------------------------------------------------- staff decisions

def _decision_enquiry(request, pk):
    if request.user.role not in APPROVE_ROLES or not request.user.gym:
        messages.error(request, 'Only gym staff can approve online enrolments.')
        return None
    return get_object_or_404(get_base_queryset(request.user).select_for_update(), pk=pk)


@login_required
@require_POST
@transaction.atomic
def enrollment_approve(request, pk):
    """Add the person as a member, then send staff to record their plan, EMI and payment."""
    enquiry = _decision_enquiry(request, pk)
    if enquiry is None:
        return redirect('enquiries:enquiry_list')
    user = request.user

    if enquiry.conversion and enquiry.converted_member:
        messages.info(request, f'{enquiry.name} is already a member.')
        return redirect('member-subscription-add', pk=enquiry.converted_member.pk)

    existing = Member.objects.filter(gym=enquiry.gym, mobile_number=enquiry.phone_number).first()
    if existing:
        member = existing
        note = f'Matched existing member {member.member_id} with the same mobile number.'
        messages.info(request, f'{enquiry.name} is already registered as {member.member_id}. Add their new plan below.')
    else:
        # A branch manager can only manage members of their own branch.
        branch = user.branch if user.role == 'branch_admin' else (enquiry.preferred_branch or user.branch)
        member = _create_member_from_enquiry(enquiry.gym, enquiry, branch=branch)
        note = f'Approved by {user.get_full_name() or user.email}. Member {member.member_id} created.'
        messages.success(request, f'Member {member.member_id} created for {enquiry.name}. Now add their plan, EMI and payment.')

    enquiry.conversion = True
    enquiry.converted_member = member
    enquiry.status = 'completed'
    enquiry.next_follow_up_date = None
    enquiry.last_follow_up_date = timezone.localdate()
    enquiry.save()
    EnquiryStatus.objects.create(enquiry=enquiry, status='completed', call_status='converted', description=note)
    return redirect('member-subscription-add', pk=member.pk)


@login_required
@require_POST
@transaction.atomic
def enrollment_decline(request, pk):
    enquiry = _decision_enquiry(request, pk)
    if enquiry is None:
        return redirect('enquiries:enquiry_list')
    if enquiry.conversion:
        messages.error(request, 'This enquiry is already converted to a member.')
        return redirect('enquiries:enquiry_detail', pk=pk)
    reason = request.POST.get('reason', '').strip()[:500]
    enquiry.status = 'rejected'
    enquiry.next_follow_up_date = None
    enquiry.save()
    EnquiryStatus.objects.create(
        enquiry=enquiry, status='rejected', call_status='closed',
        description=f'Enrolment declined by {request.user.get_full_name() or request.user.email}.' + (f' Reason: {reason}' if reason else ''),
    )
    messages.success(request, f'Enrolment from {enquiry.name} declined.')
    return redirect('enquiries:enquiry_detail', pk=pk)
