"""Public endpoint behind the "Free demo" form on the marketing landing page.

Each request is stored as a WebsiteEnquiry (Super admin › Sales › Website
enquiries). It is not a CRM lead until an admin converts it; conversion is
what creates the GymLead and syncs it to ByteBoot Day.

A repeat request from the same phone number while an enquiry is still open
bumps that enquiry (count + time) instead of creating a duplicate.
"""
import ipaddress
import json
import logging
import re

from django.core.cache import cache
from django.db import transaction
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from . import services
from .models import ENQUIRY_LANGUAGES, ENQUIRY_OPEN_STATUSES, WebsiteEnquiry

logger = logging.getLogger(__name__)

RATE_LIMIT = 5            # requests per IP ...
RATE_WINDOW = 60 * 60     # ... per hour


def _client_ip(request):
    forwarded = request.META.get('HTTP_X_FORWARDED_FOR', '')
    return (forwarded.split(',')[0].strip() if forwarded else '') or request.META.get('REMOTE_ADDR', '')


def _rate_limited(ip):
    key = f'website-enquiry:{ip}'
    if cache.add(key, 1, RATE_WINDOW):
        return False
    try:
        count = cache.incr(key)
    except ValueError:  # expired between add() and incr()
        cache.set(key, 1, RATE_WINDOW)
        return False
    return count > RATE_LIMIT


def _clean(data, field, limit):
    return re.sub(r'\s+', ' ', str(data.get(field) or '')).strip()[:limit]


def _valid_ip(value):
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        return None


@csrf_exempt
@require_POST
def demo_request(request):
    try:
        data = json.loads(request.body or b'{}')
        if not isinstance(data, dict):
            raise ValueError
    except ValueError:
        return JsonResponse({'ok': False, 'error': 'invalid_body'}, status=400)

    # Honeypot: a hidden field real visitors never fill in. Pretend success to bots.
    if data.get('website'):
        return JsonResponse({'ok': True})

    ip = _client_ip(request)
    if _rate_limited(ip):
        return JsonResponse({'ok': False, 'error': 'rate_limited'}, status=429)

    name = _clean(data, 'name', 255)
    gym_name = _clean(data, 'gym', 255)
    city = _clean(data, 'city', 255)
    phone = services.normalize_phone(_clean(data, 'phone', 30))
    lang = _clean(data, 'lang', 5)
    lang = lang if lang in ENQUIRY_LANGUAGES else ''

    errors = {}
    if not name:
        errors['name'] = 'required'
    if not gym_name:
        errors['gym'] = 'required'
    if not 10 <= len(phone.lstrip('+')) <= 15:
        errors['phone'] = 'invalid'
    if errors:
        return JsonResponse({'ok': False, 'error': 'validation', 'fields': errors}, status=400)

    now = timezone.now()
    with transaction.atomic():
        enquiry = (WebsiteEnquiry.objects.select_for_update()
                   .filter(phone=phone, status__in=ENQUIRY_OPEN_STATUSES)
                   .order_by('-last_requested_at').first())
        if enquiry:
            enquiry.request_count += 1
            enquiry.last_requested_at = now
            enquiry.status = 'NEW'  # asked again: bring it back to the top of the inbox
            if (gym_name, name, city) != (enquiry.gym_name, enquiry.name, enquiry.city):
                enquiry.admin_notes = (enquiry.admin_notes + '\n' if enquiry.admin_notes else '') + \
                    f'{timezone.localtime(now):%d %b %Y %H:%M} asked again as: {name}, {gym_name}' + (f', {city}' if city else '')
            enquiry.save()
            created = False
        else:
            enquiry = WebsiteEnquiry.objects.create(
                name=name, gym_name=gym_name, phone=phone, city=city, language=lang,
                last_requested_at=now, ip_address=_valid_ip(ip),
            )
            created = True

    logger.info('Website enquiry %s #%s', 'created' if created else 'repeated', enquiry.pk)
    return JsonResponse({'ok': True}, status=201 if created else 200)
