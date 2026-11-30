"""
Two-way CRM sync with ByteBoot Day.

Both apps keep their own copy of a lead, matched by ``sync_uid``. Each side
pushes its changes to the other with a shared bearer token:

    POST {BYTEBOOT_CRM_URL}/crm-sync/lead/       lead upsert
    POST {BYTEBOOT_CRM_URL}/crm-sync/followup/   follow-up upsert

Inbound updates are applied without pushing back, so changes never loop.
A failed push leaves ``needs_sync=True``; ``manage.py crm_sync_push`` retries.

Settings (environment):
    BYTEBOOT_CRM_URL   e.g. https://day.byteboot.in   (no trailing slash)
    CRM_SYNC_TOKEN     shared secret, the same value in both apps
"""
import json
import logging
import os
import urllib.error
import urllib.request
from datetime import datetime
from decimal import Decimal, InvalidOperation

from django.utils import timezone
from django.utils.dateparse import parse_datetime

from .models import (
    ACTION_ONLY_STATUSES, METHOD_CHOICES, PRIORITY_CHOICES, STATUS_CHOICES,
    GymLead, GymLeadFollowup,
)

logger = logging.getLogger(__name__)

TIMEOUT_SECONDS = 6


def _config():
    from .models import CrmSyncConfig
    try:
        return CrmSyncConfig.load()
    except Exception:  # table missing before migrate
        return None


def remote_url():
    """Saved settings first (super admin > Gym CRM > Sync settings), then the environment."""
    config = _config()
    if config and config.pk and not config.enabled:
        return ''
    url = (config.byteboot_url if config else '') or os.environ.get('BYTEBOOT_CRM_URL', '')
    return url.strip().rstrip('/')


def sync_token():
    config = _config()
    return ((config.token if config else '') or os.environ.get('CRM_SYNC_TOKEN', '')).strip()


def is_configured():
    return bool(remote_url() and sync_token())


def test_connection():
    """Returns (ok, message) after calling ByteBoot Day's ping endpoint with the token."""
    if not is_configured():
        return False, 'Enter the ByteBoot Day address and token first.'
    try:
        _post('ping/', {})
    except urllib.error.HTTPError as exc:
        return False, describe_http_error(exc)
    except urllib.error.URLError as exc:
        reason = str(getattr(exc, 'reason', exc))
        if 'CERTIFICATE_VERIFY_FAILED' in reason:
            return False, f'ByteBoot Day\'s SSL certificate could not be verified ({reason}). Fix the certificate chain on that server.'
        return False, f'Could not reach ByteBoot Day at {remote_url()}: {reason}. Check the address, DNS and that this server can make outbound HTTPS calls.'
    except (OSError, ValueError) as exc:
        return False, f'Could not reach ByteBoot Day: {exc}'
    return True, 'Connected to ByteBoot Day.'


# ---------------------------------------------------------------- payloads

def _iso(value):
    return value.isoformat() if value else None


def _dt(value):
    if not value:
        return None
    parsed = parse_datetime(value) if isinstance(value, str) else value
    if isinstance(parsed, datetime) and timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed)
    return parsed


def lead_payload(lead):
    return {
        'uid': str(lead.sync_uid),
        'name': lead.gym_name,
        'contact_person': lead.contact_person,
        'phone': lead.phone,
        'email': lead.email,
        'address': lead.address,
        'source': lead.source,
        'priority': lead.priority,
        'status': lead.status,
        'estimated_value': str(lead.estimated_value),
        'notes': lead.notes,
        'lost_reason': lead.lost_reason,
        'next_followup_date': _iso(lead.next_followup_date),
        'last_followup_date': _iso(lead.last_followup_date),
        'gym_id': lead.gym_id,
        'trial_ends_at': _iso(lead.gym.trial_ends_at) if lead.gym and lead.status == 'TRIAL' else None,
        'changed_at': _iso(lead.changed_at),
    }


def followup_payload(followup):
    return {
        'uid': str(followup.sync_uid),
        'lead_uid': str(followup.lead.sync_uid),
        'method': followup.method,
        'summary': followup.summary,
        'outcome': followup.outcome,
        'next_action': followup.next_action,
        'next_followup_date': _iso(followup.next_followup_date),
        'interaction_time': _iso(followup.interaction_time),
        'staff_name': followup.staff_name,
    }


# ---------------------------------------------------------------- inbound

class SyncError(Exception):
    pass


def apply_lead_payload(data):
    """Create or update a lead from ByteBoot Day. Returns the lead.

    This side owns the gym link and the TRIAL/WON stages, so inbound data
    cannot set those: they change only through start_trial / convert.
    """
    uid = data.get('uid')
    if not uid:
        raise SyncError('uid is required')

    lead = GymLead.objects.filter(sync_uid=uid).first()
    changed_at = _dt(data.get('changed_at')) or timezone.now()
    if lead and changed_at < lead.changed_at:
        return lead  # stale update; ours is newer

    if not lead:
        lead = GymLead(sync_uid=uid, origin='BYTEBOOT')

    lead.gym_name = (data.get('name') or lead.gym_name or '').strip()[:255] or 'Unnamed gym'
    lead.contact_person = (data.get('contact_person') or lead.contact_person or '').strip()[:255] or '-'
    lead.phone = (data.get('phone') or lead.phone or '').strip()[:50]
    lead.email = (data.get('email') or '').strip()
    lead.address = data.get('address') or ''
    lead.source = (data.get('source') or lead.source or 'Website')[:100]
    if data.get('priority') in dict(PRIORITY_CHOICES):
        lead.priority = data['priority']
    try:
        lead.estimated_value = Decimal(str(data.get('estimated_value') or '0'))
    except InvalidOperation:
        pass
    lead.notes = data.get('notes') or ''
    lead.lost_reason = data.get('lost_reason') or ''

    status = data.get('status')
    if (status in dict(STATUS_CHOICES) and status not in ACTION_ONLY_STATUSES
            and lead.status != 'WON'):
        lead.status = status

    lead.next_followup_date = None if lead.status == 'LOST' else _dt(data.get('next_followup_date'))
    if data.get('last_followup_date'):
        lead.last_followup_date = _dt(data['last_followup_date'])

    lead.changed_at = changed_at
    lead.needs_sync = False
    lead.last_synced_at = timezone.now()
    lead.save()
    return lead


def apply_followup_payload(data):
    uid = data.get('uid')
    lead = GymLead.objects.filter(sync_uid=data.get('lead_uid')).first()
    if not uid or not lead:
        raise SyncError('unknown lead')
    followup, _ = GymLeadFollowup.objects.update_or_create(
        sync_uid=uid,
        defaults={
            'lead': lead,
            'method': data.get('method') if data.get('method') in dict(METHOD_CHOICES) else 'PHONE',
            'summary': data.get('summary') or '',
            'outcome': (data.get('outcome') or '')[:255],
            'next_action': (data.get('next_action') or '')[:255],
            'next_followup_date': _dt(data.get('next_followup_date')),
            'interaction_time': _dt(data.get('interaction_time')) or timezone.now(),
            'staff_name': (data.get('staff_name') or '')[:255],
            'origin': 'BYTEBOOT',
            'needs_sync': False,
        },
    )
    return followup


# ---------------------------------------------------------------- outbound

# Cloudflare (and some WAFs) block Python's default "Python-urllib" user agent with
# a 403 "error code: 1010", so identify ourselves explicitly.
USER_AGENT = 'ProFit-CRM-Sync/1.0 (+server-to-server)'


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Don't follow redirects: urllib turns a redirected POST into a GET and drops the body."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, f'Redirected to {newurl}', headers, fp)


_opener = urllib.request.build_opener(_NoRedirect)


def _post(path, payload):
    token = sync_token()
    request = urllib.request.Request(
        f"{remote_url()}/crm-sync/{path}",
        data=json.dumps(payload).encode(),
        headers={
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'User-Agent': USER_AGENT,
            'Authorization': f"Bearer {token}",
            # Some servers (Apache/mod_wsgi, certain proxies) strip Authorization.
            'X-CRM-Sync-Token': token,
        },
        method='POST',
    )
    with _opener.open(request, timeout=TIMEOUT_SECONDS) as response:
        return json.loads(response.read() or b'{}')


def describe_http_error(exc, other='ByteBoot Day'):
    """A plain explanation of why the other server refused the call."""
    try:
        body = exc.read().decode(errors='replace')[:300]
    except Exception:
        body = ''
    server = ' '.join(exc.headers.get_all('Server') or []).lower() if exc.headers else ''
    location = exc.headers.get('Location', '') if exc.headers else ''
    if exc.code in (301, 302, 303, 307, 308):
        hint = ' Use the https:// address.' if location.startswith('https://') else ''
        return f'{other} redirected the request to {location or "another address"}.{hint} Enter the final address in settings.'
    if exc.code == 401:
        return f'{other} rejected the token. Use exactly the same token in both apps.'
    cf = 'cloudflare' in server or 'error code' in body or bool(exc.headers and exc.headers.get('CF-Mitigated'))
    if exc.code == 403 and cf:
        return (f'Cloudflare blocked the request before it reached {other} ({body.strip() or "403"}). '
                f'Allow server-to-server calls to /crm-sync/ in Cloudflare (WAF skip rule or turn off Browser Integrity Check for that path).')
    if exc.code == 403:
        return f'{other} refused the request (403). A firewall or security rule is blocking /crm-sync/.'
    if exc.code == 404:
        return f'{other} was reached, but /crm-sync/ was not found. Deploy the latest code there and check the address.'
    if exc.code == 405:
        return f'{other} answered 405: the request arrived as GET. Usually an http→https redirect; use the https:// address.'
    if exc.code == 503:
        return f'{other} says sync is not configured there. Save the same token in its settings.'
    if exc.code >= 500:
        return f'{other} had a server error (HTTP {exc.code}). Check its error log; run migrations there if needed.'
    return f'{other} returned HTTP {exc.code}.'
def mark_changed(lead):
    """Record a local change so it wins over older remote data and gets pushed."""
    lead.changed_at = timezone.now()
    lead.needs_sync = True
    lead.save(update_fields=['changed_at', 'needs_sync', 'updated_at'])


def explain(exc):
    """One-line reason for a failed call, suitable for showing to the admin."""
    if isinstance(exc, urllib.error.HTTPError):
        return describe_http_error(exc)
    reason = str(getattr(exc, 'reason', exc))
    if 'CERTIFICATE_VERIFY_FAILED' in reason:
        return f"ByteBoot Day's SSL certificate could not be verified ({reason})."
    return f'Could not reach ByteBoot Day at {remote_url()}: {reason}'


def _record(error=None):
    """Remember the latest outcome so Settings › Integrations can show it."""
    from .models import CrmSyncConfig
    config = CrmSyncConfig.objects.order_by('pk').first()
    if not config:
        return
    now = timezone.now()
    if error:
        CrmSyncConfig.objects.filter(pk=config.pk).update(last_error=error[:2000], last_error_at=now)
    else:
        CrmSyncConfig.objects.filter(pk=config.pk).update(last_success_at=now)


last_error = None  # reason of the most recent failure in this process (for the warning message)


def push_lead(lead):
    """Push a lead and its unsynced follow-ups. Returns True when everything went through."""
    global last_error
    last_error = None
    if not is_configured():
        return False
    try:
        _post('lead/', lead_payload(lead))
    except (urllib.error.URLError, OSError, ValueError) as exc:
        last_error = explain(exc)
        logger.warning('CRM sync: pushing lead %s failed: %s', lead.lead_number, last_error)
        _record(last_error)
        return False
    GymLead.objects.filter(pk=lead.pk, changed_at=lead.changed_at).update(
        needs_sync=False, last_synced_at=timezone.now()
    )
    ok = True
    for followup in lead.followups.filter(needs_sync=True).order_by('interaction_time'):
        try:
            _post('followup/', followup_payload(followup))
        except (urllib.error.URLError, OSError, ValueError) as exc:
            last_error = explain(exc)
            logger.warning('CRM sync: pushing follow-up %s failed: %s', followup.sync_uid, last_error)
            _record(last_error)
            ok = False
            continue
        GymLeadFollowup.objects.filter(pk=followup.pk).update(needs_sync=False)
    if ok:
        _record()
    return ok


def diagnose():
    """Step-by-step connection report for `manage.py crm_sync_check` (no lead data is sent)."""
    import socket
    import ssl
    from urllib.parse import urlparse
    lines = [f'User-Agent sent:  {USER_AGENT}', f'ByteBoot address: {remote_url() or "(not set)"}',
             f'Token set:        {"yes (" + str(len(sync_token())) + " chars)" if sync_token() else "no"}']
    if not is_configured():
        lines.append('RESULT: not configured.')
        return False, lines
    parsed = urlparse(remote_url())
    host, port = parsed.hostname, parsed.port or (443 if parsed.scheme == 'https' else 80)
    try:
        addrs = sorted({a[4][0] for a in socket.getaddrinfo(host, port)})
        lines.append(f'DNS:              {host} -> {", ".join(addrs)}')
        with socket.create_connection((host, port), timeout=8) as sock:
            if parsed.scheme == 'https':
                with ssl.create_default_context().wrap_socket(sock, server_hostname=host) as tls:
                    lines.append(f'TLS:              ok ({tls.version()})')
            else:
                lines.append('TCP:              ok (plain http - use https:// if the site has SSL)')
    except Exception as exc:
        lines.append(f'Network:          FAILED - {exc}')
        return False, lines
    request = urllib.request.Request(
        f"{remote_url()}/crm-sync/ping/", data=b'{}', method='POST',
        headers={'Content-Type': 'application/json', 'User-Agent': USER_AGENT,
                 'Authorization': f'Bearer {sync_token()}', 'X-CRM-Sync-Token': sync_token()})
    try:
        with _opener.open(request, timeout=TIMEOUT_SECONDS) as response:
            lines.append(f'POST /crm-sync/ping/: HTTP {response.status} {response.read()[:120]!r}')
            lines.append('RESULT: connected.')
            return True, lines
    except urllib.error.HTTPError as exc:
        headers = exc.headers or {}
        body = exc.read()[:200]
        lines.append(f'POST /crm-sync/ping/: HTTP {exc.code}')
        for name in ('Server', 'CF-Ray', 'CF-Mitigated', 'Location'):
            if headers.get(name):
                lines.append(f'  {name}: {headers.get(name)}')
        lines.append(f'  Body: {body!r}')
        exc.read = lambda: body  # already consumed
        lines.append('RESULT: ' + describe_http_error(exc))
        return False, lines
    except Exception as exc:
        lines.append(f'RESULT: {explain(exc)}')
        return False, lines


def push_pending(everything=False):
    """Retry everything that has not reached ByteBoot Day yet (or resend all leads)."""
    pushed = failed = 0
    if everything:
        GymLeadFollowup.objects.update(needs_sync=True)
        leads = GymLead.objects.all()
    else:
        leads = GymLead.objects.filter(needs_sync=True) | GymLead.objects.filter(followups__needs_sync=True)
    for lead in leads.distinct():
        if push_lead(lead):
            pushed += 1
        else:
            failed += 1
    return pushed, failed
