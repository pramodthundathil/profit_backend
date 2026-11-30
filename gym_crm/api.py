"""Endpoints ByteBoot Day calls. Authenticated with the shared CRM_SYNC_TOKEN, not user sessions."""
import hmac
import json
from functools import wraps

from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from . import services, sync
from .models import GymLead, GymLeadFollowup


def sync_endpoint(view):
    @csrf_exempt
    @require_POST
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        token = sync.sync_token()
        if not token:
            return JsonResponse({'error': 'CRM sync is not configured on ProFit.'}, status=503)
        sent = (request.headers.get('X-CRM-Sync-Token')
                or request.headers.get('Authorization', '').removeprefix('Bearer ')).strip()
        if not hmac.compare_digest(sent.encode(), token.encode()):
            return JsonResponse({'error': 'Invalid sync token.'}, status=401)
        try:
            data = json.loads(request.body or b'{}')
        except ValueError:
            return JsonResponse({'error': 'Body must be JSON.'}, status=400)
        try:
            return view(request, data, *args, **kwargs)
        except (sync.SyncError, services.LeadActionError) as exc:
            return JsonResponse({'error': str(exc)}, status=400)
    return wrapper


def _result(lead, followups=()):
    # The caller receives these in the response, so they don't need pushing back.
    GymLead.objects.filter(pk=lead.pk).update(needs_sync=False)
    GymLeadFollowup.objects.filter(pk__in=[f.pk for f in followups]).update(needs_sync=False)
    lead.refresh_from_db()
    return JsonResponse({
        'ok': True,
        'lead': sync.lead_payload(lead),
        'followups': [sync.followup_payload(f) for f in followups],
    })


@sync_endpoint
def ping(request, data):
    return JsonResponse({'ok': True, 'app': 'profit'})


@sync_endpoint
def lead_upsert(request, data):
    lead = sync.apply_lead_payload(data)
    return JsonResponse({'ok': True, 'lead': sync.lead_payload(lead)})


@sync_endpoint
def followup_upsert(request, data):
    followup = sync.apply_followup_payload(data)
    return JsonResponse({'ok': True, 'uid': str(followup.sync_uid)})


def _lead_for_action(uid, data):
    if data.get('lead'):
        lead = sync.apply_lead_payload({**data['lead'], 'uid': str(uid)})
    else:
        lead = GymLead.objects.filter(sync_uid=uid).first()
    if not lead:
        raise sync.SyncError('Unknown lead.')
    return lead


@sync_endpoint
def lead_start_trial(request, data, uid):
    lead = _lead_for_action(uid, data)
    _, followup = services.start_trial(
        lead,
        email=(data.get('email') or lead.email or '').strip(),
        phone=data.get('phone') or lead.phone,
        password=data.get('password') or '',
        address=data.get('address') or lead.address,
        trial_days=data.get('trial_days') or services.DEFAULT_TRIAL_DAYS,
        staff_name=data.get('staff_name') or 'ByteBoot Day',
        origin='BYTEBOOT',
    )
    return _result(lead, [followup])


@sync_endpoint
def lead_convert(request, data, uid):
    lead = _lead_for_action(uid, data)
    _, followup = services.convert(
        lead,
        months=data.get('months') or 12,
        email=(data.get('email') or lead.email or '').strip(),
        phone=data.get('phone') or lead.phone,
        password=data.get('password') or '',
        address=data.get('address') or lead.address,
        staff_name=data.get('staff_name') or 'ByteBoot Day',
        origin='BYTEBOOT',
    )
    return _result(lead, [followup])


@sync_endpoint
def lead_detach(request, data, uid):
    lead = GymLead.objects.filter(sync_uid=uid).first()
    if not lead:
        return JsonResponse({'ok': True, 'missing': True})  # never reached ProFit; nothing to close
    followup = services.detach_from_byteboot(lead, staff_name=data.get('staff_name') or '')
    return _result(lead, [followup])
