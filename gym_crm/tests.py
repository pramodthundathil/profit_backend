import json
import uuid
from datetime import timedelta
from unittest import mock

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from home.models import CustomUser, GymOffice

from . import services, sync
from .models import GymLead, WebsiteEnquiry

TOKEN = 'test-token'


def make_lead(**kwargs):
    defaults = dict(gym_name='Iron Den', contact_person='Asha', phone='+919876543210', email='iron@example.com')
    defaults.update(kwargs)
    return GymLead.objects.create(**defaults)


class LifecycleTests(TestCase):
    def test_start_trial_creates_gym_and_keeps_lead_open(self):
        lead = make_lead()
        gym, followup = services.start_trial(lead, email='iron@example.com', phone='+919876543210',
                                             password='secret1', trial_days=10)
        lead.refresh_from_db()
        self.assertEqual(lead.status, 'TRIAL')
        self.assertEqual(lead.gym, gym)
        self.assertTrue(gym.is_trial_active())
        self.assertFalse(gym.is_subscription_active())
        self.assertTrue(CustomUser.objects.filter(email='iron@example.com', role='gym_admin', gym=gym).exists())
        self.assertEqual(followup.method, 'SYSTEM')

    def test_convert_after_trial_activates_same_gym(self):
        lead = make_lead()
        gym, _ = services.start_trial(lead, email='iron@example.com', phone='+919876543210', password='secret1')
        services.convert(lead, months=12)
        gym.refresh_from_db()
        lead.refresh_from_db()
        self.assertEqual(lead.status, 'WON')
        self.assertEqual(GymOffice.objects.count(), 1)
        self.assertFalse(gym.is_trial_active())
        self.assertTrue(gym.is_subscription_active())
        self.assertEqual(gym.subscription_history.count(), 1)

    def test_convert_without_trial_creates_gym(self):
        lead = make_lead()
        gym, _ = services.convert(lead, months=6, email='iron@example.com', phone='9876543210', password='secret1')
        self.assertTrue(gym.is_subscription_active())
        self.assertFalse(gym.is_trial_active())

    def test_trial_and_won_cannot_be_set_by_followup(self):
        lead = make_lead()
        for status in ('TRIAL', 'WON'):
            with self.assertRaises(services.LeadActionError):
                services.record_followup(lead, method='PHONE', summary='x', new_status=status)
        lead.refresh_from_db()
        self.assertEqual(lead.status, 'NEW')
        self.assertIsNone(lead.gym)

    def test_duplicate_email_is_rejected(self):
        CustomUser.objects.create_user(email='taken@example.com', password='x', role='admin', phone_number='9876543210')
        lead = make_lead()
        with self.assertRaises(services.LeadActionError):
            services.start_trial(lead, email='taken@example.com', phone='9876543210', password='secret1')
        self.assertFalse(GymOffice.objects.exists())


@mock.patch.dict('os.environ', {'CRM_SYNC_TOKEN': TOKEN})
class SyncApiTests(TestCase):
    def post(self, name, payload, token=TOKEN, **kwargs):
        return self.client.post(reverse(name, kwargs=kwargs), json.dumps(payload),
                                content_type='application/json', HTTP_AUTHORIZATION=f'Bearer {token}')

    def test_rejects_bad_token(self):
        self.assertEqual(self.post('crm-sync-lead', {'uid': str(uuid.uuid4())}, token='nope').status_code, 401)

    def test_inbound_lead_cannot_set_trial_or_won(self):
        uid = str(uuid.uuid4())
        response = self.post('crm-sync-lead', {'uid': uid, 'name': 'Pulse', 'contact_person': 'Ravi',
                                               'phone': '9876543210', 'status': 'WON'})
        self.assertEqual(response.status_code, 200)
        lead = GymLead.objects.get(sync_uid=uid)
        self.assertEqual(lead.status, 'NEW')
        self.assertEqual(lead.origin, 'BYTEBOOT')
        self.assertFalse(lead.needs_sync)  # inbound changes are not pushed back

    def test_stale_update_is_ignored(self):
        lead = make_lead(status='QUALIFIED')
        old = (lead.changed_at - timedelta(hours=1)).isoformat()
        self.post('crm-sync-lead', {'uid': str(lead.sync_uid), 'name': 'Old', 'status': 'LOST', 'changed_at': old})
        lead.refresh_from_db()
        self.assertEqual(lead.status, 'QUALIFIED')

    def test_remote_start_trial_and_convert(self):
        uid = uuid.uuid4()
        lead_data = {'uid': str(uid), 'name': 'Pulse', 'contact_person': 'Ravi', 'phone': '9876543210',
                     'email': 'pulse@example.com', 'changed_at': timezone.now().isoformat()}
        response = self.post('crm-sync-start-trial', {'lead': lead_data, 'password': 'secret1'}, uid=uid)
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(body['lead']['status'], 'TRIAL')
        self.assertTrue(body['lead']['gym_id'])
        self.assertEqual(len(body['followups']), 1)

        response = self.post('crm-sync-convert', {'months': 12}, uid=uid)
        self.assertEqual(response.json()['lead']['status'], 'WON')
        self.assertEqual(GymOffice.objects.count(), 1)

    def test_detach_closes_lead_but_refuses_with_gym(self):
        lead = make_lead()
        response = self.post('crm-sync-detach', {'staff_name': 'Sales'}, uid=lead.sync_uid)
        self.assertEqual(response.status_code, 200)
        lead.refresh_from_db()
        self.assertEqual(lead.status, 'LOST')
        self.assertIn('ByteBoot Day', lead.lost_reason)
        self.assertEqual(self.post('crm-sync-detach', {}, uid=uuid.uuid4()).json().get('missing'), True)
        with_gym = make_lead(gym_name='G2', email='g2@example.com')
        services.start_trial(with_gym, email='g2@example.com', phone='9876543210', password='secret1')
        self.assertEqual(self.post('crm-sync-detach', {}, uid=with_gym.sync_uid).status_code, 400)

    def test_followup_for_unknown_lead_is_400(self):
        response = self.post('crm-sync-followup', {'uid': str(uuid.uuid4()), 'lead_uid': str(uuid.uuid4())})
        self.assertEqual(response.status_code, 400)


class OutboundTests(TestCase):
    @mock.patch.dict('os.environ', {'BYTEBOOT_CRM_URL': 'http://bb', 'CRM_SYNC_TOKEN': TOKEN})
    def test_push_clears_flags(self):
        lead = make_lead()
        services.record_followup(lead, method='PHONE', summary='Called')
        with mock.patch.object(sync, '_post', return_value={'ok': True}) as post:
            self.assertTrue(sync.push_lead(lead))
        self.assertEqual([c.args[0] for c in post.call_args_list], ['lead/', 'followup/'])
        lead.refresh_from_db()
        self.assertFalse(lead.needs_sync)
        self.assertFalse(lead.followups.filter(needs_sync=True).exists())

    @mock.patch.dict('os.environ', {'BYTEBOOT_CRM_URL': 'http://bb', 'CRM_SYNC_TOKEN': TOKEN})
    def test_failed_push_stays_pending(self):
        lead = make_lead()
        with mock.patch.object(sync, '_post', side_effect=OSError('down')):
            self.assertFalse(sync.push_lead(lead))
        lead.refresh_from_db()
        self.assertTrue(lead.needs_sync)


class WebTests(TestCase):
    def setUp(self):
        self.admin = CustomUser.objects.create_user(email='root@example.com', password='pw', role='admin',
                                                    phone_number='9876543210')
        self.client.force_login(self.admin)

    def test_pages_render(self):
        lead = make_lead()
        for url in (reverse('gym-crm'), reverse('gym-crm-lead-create'), reverse('gym-crm-lead-detail', args=[lead.pk]),
                    reverse('gym-crm-lead-edit', args=[lead.pk]), reverse('gym-crm-start-trial', args=[lead.pk]),
                    reverse('gym-crm-convert', args=[lead.pk]), reverse('gym-crm') + '?tab=trial'):
            self.assertEqual(self.client.get(url).status_code, 200, url)

    def test_edit_form_rejects_won(self):
        lead = make_lead()
        data = {'gym_name': 'Iron Den', 'contact_person': 'Asha', 'phone': '9876543210', 'source': 'Website',
                'priority': 'MEDIUM', 'status': 'WON', 'estimated_value': '0'}
        response = self.client.post(reverse('gym-crm-lead-edit', args=[lead.pk]), data)
        self.assertEqual(response.status_code, 200)  # form error, not saved
        lead.refresh_from_db()
        self.assertEqual(lead.status, 'NEW')

    def test_start_trial_via_web(self):
        lead = make_lead()
        response = self.client.post(reverse('gym-crm-start-trial', args=[lead.pk]), {
            'mode': 'new', 'email': 'iron@example.com', 'phone': '+91 98765 43210', 'password': 'secret1',
            'confirm_password': 'secret1', 'trial_days': 15,
        })
        self.assertRedirects(response, reverse('gym-crm-lead-detail', args=[lead.pk]))
        lead.refresh_from_db()
        self.assertEqual(lead.status, 'TRIAL')


class SyncSettingsTests(TestCase):
    def setUp(self):
        self.admin = CustomUser.objects.create_user(email='root@example.com', password='pw', role='admin',
                                                    phone_number='9876543210')
        self.client.force_login(self.admin)

    @mock.patch.dict('os.environ', {}, clear=False)
    def test_saved_settings_turn_sync_on(self):
        import os
        os.environ.pop('BYTEBOOT_CRM_URL', None); os.environ.pop('CRM_SYNC_TOKEN', None)
        self.assertFalse(sync.is_configured())
        page = self.client.get(reverse('gym-crm'))
        self.assertNotContains(page, 'Sync settings')
        self.assertContains(page, 'Settings › Integrations')
        self.assertRedirects(self.client.get(reverse('gym-crm-sync-settings')),
                             reverse('admin-settings') + '?tab=integrations')
        self.client.post(reverse('admin-settings'), {'section': 'integrations',
                         'byteboot_url': 'http://bb.example/', 'token': 'abc', 'enabled': 'on'})
        self.assertTrue(sync.is_configured())
        self.assertEqual(sync.remote_url(), 'http://bb.example')
        self.client.post(reverse('admin-settings'), {'section': 'integrations', 'byteboot_url': 'http://bb.example', 'token': 'abc'})
        self.assertFalse(sync.is_configured())  # switched off

    def test_generate_token_and_test_connection(self):
        self.client.post(reverse('admin-settings'), {'section': 'integrations', 'generate_token': '1', 'byteboot_url': 'http://bb'})
        from .models import CrmSyncConfig
        self.assertGreater(len(CrmSyncConfig.load().token), 30)
        with mock.patch.object(sync, '_post', return_value={'ok': True}):
            response = self.client.post(reverse('admin-settings'), {'section': 'integrations',
                'byteboot_url': 'http://bb', 'token': 'abc', 'enabled': 'on', 'test': '1'}, follow=True)
        self.assertContains(response, 'Connected to ByteBoot Day')

    @mock.patch.dict('os.environ', {'CRM_SYNC_TOKEN': TOKEN})
    def test_ping(self):
        response = self.client.post(reverse('crm-sync-ping'), '{}', content_type='application/json',
                                    HTTP_AUTHORIZATION=f'Bearer {TOKEN}')
        self.assertEqual(response.json()['app'], 'profit')


class LinkExistingGymTests(TestCase):
    def setUp(self):
        self.admin = CustomUser.objects.create_user(email='root@example.com', password='pw', role='admin',
                                                    phone_number='9876543210')
        self.client.force_login(self.admin)

    def gym(self, **kwargs):
        return GymOffice.objects.create(name=kwargs.pop('name', 'Old Gym'), address='-',
                                        email=kwargs.pop('email', 'old@example.com'), phone='9876543210', **kwargs)

    def test_link_trial_gym_from_start_trial_page(self):
        gym = self.gym()  # default 15-day trial
        lead = make_lead()
        page = self.client.get(reverse('gym-crm-start-trial', args=[lead.pk]))
        self.assertContains(page, 'Link an existing gym account')
        self.assertContains(page, 'Old Gym')
        response = self.client.post(reverse('gym-crm-start-trial', args=[lead.pk]),
                                    {'mode': 'existing', 'existing_gym': gym.pk})
        self.assertRedirects(response, reverse('gym-crm-lead-detail', args=[lead.pk]))
        lead.refresh_from_db()
        self.assertEqual((lead.status, lead.gym), ('TRIAL', gym))
        self.assertEqual(GymOffice.objects.count(), 1)  # nothing new created
        self.assertIn('Linked to existing gym', lead.followups.first().summary)

    def test_link_active_gym_marks_won(self):
        gym = self.gym(subscription_valid_until=timezone.localdate() + timedelta(days=100))
        lead = make_lead()
        services.link_existing_gym(lead, gym)
        lead.refresh_from_db()
        self.assertEqual(lead.status, 'WON')

    def test_gym_linked_to_other_open_lead_is_refused(self):
        gym = self.gym()
        services.link_existing_gym(make_lead(gym_name='A'), gym)
        lead = make_lead(gym_name='B')
        response = self.client.post(reverse('gym-crm-start-trial', args=[lead.pk]),
                                    {'mode': 'existing', 'existing_gym': gym.pk})
        self.assertContains(response, 'already linked to lead')
        lead.refresh_from_db()
        self.assertIsNone(lead.gym)

    def test_convert_by_linking_existing_trial_gym(self):
        gym = self.gym()
        lead = make_lead()
        response = self.client.post(reverse('gym-crm-convert', args=[lead.pk]),
                                    {'mode': 'existing', 'existing_gym': gym.pk, 'months': 12})
        self.assertRedirects(response, reverse('gym-office-detail', args=[gym.pk]), fetch_redirect_response=False)
        lead.refresh_from_db(); gym.refresh_from_db()
        self.assertEqual(lead.status, 'WON')
        self.assertTrue(gym.is_subscription_active())
        self.assertFalse(gym.is_trial_active())

    def test_new_mode_still_requires_account_fields(self):
        lead = make_lead()
        response = self.client.post(reverse('gym-crm-start-trial', args=[lead.pk]), {'mode': 'new'})
        self.assertContains(response, 'required to create a new gym')
        self.assertFalse(GymOffice.objects.exists())


class AdminSettingsPageTests(TestCase):
    def setUp(self):
        self.admin = CustomUser.objects.create_user(email='root@example.com', password='old-pass-123', role='admin',
                                                    phone_number='9876543210')
        self.client.force_login(self.admin)

    def test_tabs_render_and_menu_links(self):
        for tab in ('profile', 'security', 'integrations'):
            response = self.client.get(reverse('admin-settings') + f'?tab={tab}')
            self.assertEqual(response.status_code, 200, tab)
        page = self.client.get(reverse('admin-dashboard'))
        self.assertContains(page, reverse('admin-settings'))  # sidebar + profile menu

    def test_profile_and_password(self):
        self.client.post(reverse('admin-settings'), {'section': 'profile', 'username': 'Pramod', 'phone_number': '9123456789'})
        self.admin.refresh_from_db()
        self.assertEqual((self.admin.username, self.admin.phone_number), ('Pramod', '9123456789'))
        response = self.client.post(reverse('admin-settings'), {'section': 'security', 'old_password': 'old-pass-123',
                                    'new_password1': 'N3w-strong-pass!', 'new_password2': 'N3w-strong-pass!'})
        self.assertRedirects(response, reverse('admin-settings') + '?tab=security')
        self.admin.refresh_from_db()
        self.assertTrue(self.admin.check_password('N3w-strong-pass!'))
        self.assertEqual(self.client.get(reverse('admin-settings')).status_code, 200)  # still signed in

    def test_non_admin_cannot_open(self):
        self.client.logout()
        gym = GymOffice.objects.create(name='G', address='-', email='gym@example.com', phone='9876543210')
        gym_user = CustomUser.objects.create_user(email='g@example.com', password='pw', role='gym_admin',
                                                  phone_number='9876543210', gym=gym)
        self.client.force_login(gym_user)
        self.assertNotEqual(self.client.get(reverse('admin-settings')).status_code, 200)


class LeadListTests(TestCase):
    def setUp(self):
        self.admin = CustomUser.objects.create_user(email='root@example.com', password='pw', role='admin',
                                                    phone_number='9876543210')
        self.client.force_login(self.admin)
        now = timezone.now()
        for i in range(30):
            lead = make_lead(gym_name=f'Gym {i:02d}', priority='HIGH' if i % 3 == 0 else 'LOW',
                             source='Referral' if i % 2 else 'Website', estimated_value=i * 1000,
                             next_followup_date=now + timedelta(days=i))
            GymLead.objects.filter(pk=lead.pk).update(created_at=now - timedelta(days=i))

    def names(self, response):
        return [l.gym_name for l in response.context['leads']]

    def get(self, **params):
        return self.client.get(reverse('gym-crm'), params)

    def test_paginates(self):
        r = self.get()
        self.assertEqual(len(r.context['leads']), 25)
        self.assertEqual(r.context['page'].paginator.count, 30)
        self.assertContains(r, 'Showing 1–25 of 30 leads')
        r = self.get(page=2)
        self.assertEqual(len(r.context['leads']), 5)
        self.assertEqual(len(self.get(per_page=10).context['leads']), 10)
        self.assertEqual(len(self.get(per_page=999).context['leads']), 25)  # invalid falls back

    def test_sorting(self):
        self.assertEqual(self.names(self.get(sort='gym', dir='asc'))[:2], ['Gym 00', 'Gym 01'])
        self.assertEqual(self.names(self.get(sort='gym', dir='desc'))[0], 'Gym 29')
        self.assertEqual(self.names(self.get(sort='value', dir='desc'))[0], 'Gym 29')
        self.assertEqual(self.names(self.get(sort='created', dir='desc'))[0], 'Gym 00')
        r = self.get(sort='gym', dir='asc')
        self.assertContains(r, 'aria-sort="ascending"')

    def test_filters_and_date_range(self):
        r = self.get(priority='HIGH')
        self.assertEqual(r.context['page'].paginator.count, 10)
        self.assertEqual(self.get(source='Referral').context['page'].paginator.count, 15)
        self.assertEqual(self.get(range='7d').context['page'].paginator.count, 7)  # created in last 7 days
        r = self.get(date_field='next', range='custom', **{'from': timezone.localdate().isoformat(),
                     'to': (timezone.localdate() + timedelta(days=2)).isoformat()})
        self.assertEqual(r.context['page'].paginator.count, 3)
        self.assertContains(r, 'Next follow-up:')  # filter chip
        self.assertEqual(self.get(q='Gym 05').context['page'].paginator.count, 1)
        # tab counts follow the filters
        self.assertIn(('all', 'All', 10), self.get(priority='HIGH').context['tabs'])

    def test_bad_params_do_not_crash(self):
        r = self.get(sort='nope', dir='sideways', page='x', range='zzz', **{'from': 'bad-date'})
        self.assertEqual(r.status_code, 200)

    @mock.patch.dict('os.environ', {'BYTEBOOT_CRM_URL': 'http://bb', 'CRM_SYNC_TOKEN': 't'})
    def test_sync_now_does_not_redirect_offsite(self):
        with mock.patch.object(sync, 'push_pending', return_value=(0, 0)):
            r = self.client.post(reverse('gym-crm-sync-now'), {'next': 'https://evil.example/'})
            self.assertRedirects(r, reverse('gym-crm'), fetch_redirect_response=False)
            r = self.client.post(reverse('gym-crm-sync-now'), {'next': '/auth/users/dashboard/crm/?tab=all'})
            self.assertEqual(r['Location'], '/auth/users/dashboard/crm/?tab=all')


class LiveServerHardeningTests(TestCase):
    """Real HTTP against a tiny local server that behaves like Cloudflare / proxies in production."""

    def serve(self, handler_fn):
        import http.server, threading
        seen = {}

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers.get('Content-Length') or 0))
                seen['ua'] = self.headers.get('User-Agent')
                seen['x_token'] = self.headers.get('X-CRM-Sync-Token')
                seen['method'] = 'POST'
                handler_fn(self)

            def do_GET(self):
                seen['method'] = 'GET'
                handler_fn(self)

        server = http.server.HTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        return f'http://127.0.0.1:{server.server_port}', seen

    def configure(self, url):
        from .models import CrmSyncConfig
        CrmSyncConfig.objects.update_or_create(pk=1, defaults={'byteboot_url': url, 'token': 'tok', 'enabled': True})

    def reply(self, code, body=b'', headers=()):
        def fn(h):
            h.send_response(code)
            for k, v in headers:
                h.send_header(k, v)
            h.end_headers()
            h.wfile.write(body)
        return fn

    def test_sends_user_agent_and_token_header(self):
        url, seen = self.serve(self.reply(200, b'{"ok": true}'))
        self.configure(url)
        self.assertEqual(sync.test_connection(), (True, 'Connected to ByteBoot Day.'))
        self.assertNotIn('Python-urllib', seen['ua'])
        self.assertEqual(seen['x_token'], 'tok')

    def test_cloudflare_block_is_explained(self):
        url, _ = self.serve(self.reply(403, b'error code: 1010', [('Server', 'cloudflare')]))
        self.configure(url)
        ok, message = sync.test_connection()
        self.assertFalse(ok)
        self.assertIn('Cloudflare blocked', message)

    def test_redirect_is_not_followed_as_get(self):
        url, seen = self.serve(self.reply(301, headers=[('Location', 'https://example.test/crm-sync/ping/')]))
        self.configure(url)
        ok, message = sync.test_connection()
        self.assertFalse(ok)
        self.assertIn('https://', message)
        self.assertEqual(seen['method'], 'POST')  # never re-sent as GET

    @mock.patch.dict('os.environ', {'CRM_SYNC_TOKEN': TOKEN})
    def test_inbound_accepts_x_token_when_authorization_is_stripped(self):
        response = self.client.post(reverse('crm-sync-ping'), '{}', content_type='application/json',
                                    HTTP_X_CRM_SYNC_TOKEN=TOKEN)
        self.assertEqual(response.status_code, 200)


class SyncErrorReportingTests(LiveServerHardeningTests):
    def test_warning_and_settings_show_real_reason(self):
        url, _ = self.serve(self.reply(403, b'error code: 1010', [('Server', 'cloudflare')]))
        self.configure(url)
        admin = CustomUser.objects.create_user(email='root@example.com', password='pw', role='admin',
                                               phone_number='9876543210')
        self.client.force_login(admin)
        data = {'gym_name': 'Iron Den', 'contact_person': 'Asha', 'phone': '9876543210', 'source': 'Website',
                'priority': 'MEDIUM', 'status': 'NEW', 'estimated_value': '0'}
        response = self.client.post(reverse('gym-crm-lead-create'), data, follow=True)
        self.assertContains(response, 'Cloudflare blocked')
        page = self.client.get(reverse('admin-settings') + '?tab=integrations')
        self.assertContains(page, 'Last sync failed')

    def test_diagnose_command_output(self):
        url, _ = self.serve(self.reply(403, b'error code: 1010', [('Server', 'cloudflare')]))
        self.configure(url)
        ok, lines = sync.diagnose()
        self.assertFalse(ok)
        text = '\n'.join(lines)
        self.assertIn('User-Agent sent:  ProFit-CRM-Sync', text)
        self.assertIn('HTTP 403', text)
        self.assertIn('Cloudflare blocked', text)



class WebsiteEnquiryEndpointTests(TestCase):
    """The landing page "Free demo" form stores enquiries, not leads."""

    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        self.url = reverse('website-demo-request')

    def post(self, ip='10.0.0.1', **data):
        body = dict(name='Arun Kumar', gym='Power House Fitness', phone='98765 43210', city='Kochi', lang='ml')
        body.update(data)
        return self.client.post(self.url, json.dumps(body), content_type='application/json', REMOTE_ADDR=ip)

    def test_creates_new_enquiry_and_no_lead(self):
        self.assertEqual(self.post().status_code, 201)
        e = WebsiteEnquiry.objects.get()
        self.assertEqual((e.gym_name, e.name, e.phone, e.city, e.language, e.status),
                         ('Power House Fitness', 'Arun Kumar', '9876543210', 'Kochi', 'ml', 'NEW'))
        self.assertEqual(e.ip_address, '10.0.0.1')
        self.assertFalse(GymLead.objects.exists())

    def test_repeat_request_bumps_open_enquiry_and_resurfaces_it(self):
        self.post()
        WebsiteEnquiry.objects.update(status='CONTACTED')
        self.assertEqual(self.post(phone='9876543210', gym='Power House Gym').status_code, 200)
        e = WebsiteEnquiry.objects.get()
        self.assertEqual((e.request_count, e.status), (2, 'NEW'))
        self.assertIn('Power House Gym', e.admin_notes)

    def test_closed_or_converted_enquiry_gets_a_fresh_one(self):
        self.post()
        WebsiteEnquiry.objects.update(status='CLOSED')
        self.assertEqual(self.post().status_code, 201)
        self.assertEqual(WebsiteEnquiry.objects.count(), 2)

    def test_validation_errors(self):
        response = self.post(name='', gym=' ', phone='123')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(set(response.json()['fields']), {'name', 'gym', 'phone'})
        self.assertFalse(WebsiteEnquiry.objects.exists())

    def test_rejects_non_json_and_get(self):
        self.assertEqual(self.client.post(self.url, 'nope', content_type='application/json').status_code, 400)
        self.assertEqual(self.client.get(self.url).status_code, 405)

    def test_honeypot_is_silently_dropped(self):
        self.assertEqual(self.post(website='http://spam.example').status_code, 200)
        self.assertFalse(WebsiteEnquiry.objects.exists())

    def test_rate_limited_per_ip(self):
        for i in range(5):
            self.assertIn(self.post(phone=f'98765432{i:02d}').status_code, (200, 201))
        self.assertEqual(self.post(phone='9876543299').status_code, 429)
        self.assertEqual(self.post(ip='10.0.0.2', phone='9876543299').status_code, 201)


class WebsiteEnquiryAdminTests(TestCase):
    def setUp(self):
        # Never reach a real ByteBoot Day from tests, whatever this machine's .env says.
        patcher = mock.patch.object(sync, 'is_configured', return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.admin = CustomUser.objects.create_user(email='boss@example.com', password='pw', role='admin',
                                                    phone_number='9000000001')
        self.client.force_login(self.admin)
        self.enquiry = WebsiteEnquiry.objects.create(name='Arun', gym_name='Power House', phone='9876543210',
                                                     city='Kochi', language='ta')

    def convert_data(self, **extra):
        data = dict(gym_name='Power House Fitness', contact_person='Arun', phone='9876543210', email='',
                    address='Kochi', source='Website', priority='HIGH', status='NEW', estimated_value='15000',
                    assigned_to_name='Boss', next_followup_date='', notes='From website', lost_reason='')
        data.update(extra)
        return data

    def test_inbox_lists_enquiry_and_badge_counts_new(self):
        response = self.client.get(reverse('web-enquiries'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Power House')
        self.assertContains(response, reverse('web-enquiry-convert', args=[self.enquiry.pk]))
        self.assertEqual(response.context['new_website_enquiries'], 1)

    def test_non_admin_is_redirected(self):
        self.client.logout()
        self.assertEqual(self.client.get(reverse('web-enquiries')).status_code, 302)

    def test_convert_page_prefills_lead_form(self):
        response = self.client.get(reverse('web-enquiry-convert', args=[self.enquiry.pk]))
        form = response.context['form']
        self.assertEqual(form.initial['gym_name'], 'Power House')
        self.assertEqual(form.initial['source'], 'Website')
        self.assertIn('Website language: Tamil', form.initial['notes'])

    def test_convert_creates_lead_queues_sync_and_closes_enquiry(self):
        response = self.client.post(reverse('web-enquiry-convert', args=[self.enquiry.pk]), self.convert_data())
        lead = GymLead.objects.get()
        self.assertRedirects(response, reverse('gym-crm-lead-detail', args=[lead.pk]), fetch_redirect_response=False)
        self.assertEqual((lead.gym_name, lead.source, lead.origin, lead.created_by), ('Power House Fitness', 'Website', 'PROFIT', self.admin))
        self.assertTrue(lead.needs_sync)  # picked up by ByteBoot Day sync
        self.assertIn(f'website enquiry #{self.enquiry.pk}', lead.followups.get().summary)
        self.enquiry.refresh_from_db()
        self.assertEqual((self.enquiry.status, self.enquiry.lead, self.enquiry.converted_by), ('CONVERTED', lead, self.admin))

    def test_convert_pushes_to_byteboot_when_sync_is_on(self):
        with mock.patch.object(sync, 'is_configured', return_value=True), \
                mock.patch.object(sync, 'push_lead', return_value=True) as push:
            self.client.post(reverse('web-enquiry-convert', args=[self.enquiry.pk]), self.convert_data())
        push.assert_called_once_with(GymLead.objects.get())

    def test_converted_enquiry_cannot_be_converted_twice(self):
        self.client.post(reverse('web-enquiry-convert', args=[self.enquiry.pk]), self.convert_data())
        self.client.post(reverse('web-enquiry-convert', args=[self.enquiry.pk]), self.convert_data())
        self.assertEqual(GymLead.objects.count(), 1)

    def test_attach_to_existing_open_lead(self):
        lead = make_lead(phone='+91 98765 43210')
        page = self.client.get(reverse('web-enquiry-convert', args=[self.enquiry.pk]))
        self.assertEqual(list(page.context['matches']), [lead])
        self.client.post(reverse('web-enquiry-attach', args=[self.enquiry.pk, lead.pk]))
        self.assertEqual(GymLead.objects.count(), 1)
        lead.refresh_from_db()
        self.assertTrue(lead.needs_sync)
        self.assertIn('added to this lead', lead.followups.get().summary)
        self.enquiry.refresh_from_db()
        self.assertEqual((self.enquiry.status, self.enquiry.lead), ('CONVERTED', lead))

    def test_cannot_attach_to_closed_lead(self):
        lead = make_lead(phone='9876543210', status='LOST')
        self.client.post(reverse('web-enquiry-attach', args=[self.enquiry.pk, lead.pk]))
        self.enquiry.refresh_from_db()
        self.assertEqual(self.enquiry.status, 'NEW')

    def test_status_actions(self):
        url = reverse('web-enquiry-status', args=[self.enquiry.pk])
        self.client.post(url, {'action': 'contacted'})
        self.enquiry.refresh_from_db()
        self.assertEqual(self.enquiry.status, 'CONTACTED')
        self.client.post(url, {'action': 'close', 'note': 'Spam'})
        self.enquiry.refresh_from_db()
        self.assertEqual(self.enquiry.status, 'CLOSED')
        self.assertIn('Spam', self.enquiry.admin_notes)
        self.client.post(url, {'action': 'contacted'})  # not allowed from closed
        self.enquiry.refresh_from_db()
        self.assertEqual(self.enquiry.status, 'CLOSED')
        self.client.post(url, {'action': 'reopen'})
        self.enquiry.refresh_from_db()
        self.assertEqual(self.enquiry.status, 'NEW')

    def test_delete_is_permanent_and_keeps_converted_lead(self):
        lead = make_lead(phone='9876543210')
        self.enquiry.lead, self.enquiry.status = lead, 'CONVERTED'
        self.enquiry.save()
        response = self.client.post(reverse('web-enquiry-delete', args=[self.enquiry.pk]), {'next': '/x/?tab=all'})
        self.assertRedirects(response, '/x/?tab=all', fetch_redirect_response=False)
        self.assertFalse(WebsiteEnquiry.objects.exists())
        self.assertTrue(GymLead.objects.filter(pk=lead.pk).exists())

    def test_delete_requires_post_and_admin(self):
        url = reverse('web-enquiry-delete', args=[self.enquiry.pk])
        self.assertEqual(self.client.get(url).status_code, 405)
        self.client.logout()
        self.client.post(url)
        self.assertTrue(WebsiteEnquiry.objects.exists())

    def test_bulk_delete_only_selected(self):
        other = WebsiteEnquiry.objects.create(name='B', gym_name='Iron', phone='9876500000')
        keep = WebsiteEnquiry.objects.create(name='C', gym_name='Keep', phone='9876500001')
        self.client.post(reverse('web-enquiry-bulk-delete'), {'ids': [self.enquiry.pk, other.pk, 'bad']})
        self.assertEqual(list(WebsiteEnquiry.objects.all()), [keep])

    def test_list_paginates_with_rows_per_page(self):
        for i in range(12):
            WebsiteEnquiry.objects.create(name=f'N{i}', gym_name=f'Gym {i}', phone=f'90000000{i:02d}')
        page = self.client.get(reverse('web-enquiries'), {'per_page': 10}).context['page']
        self.assertEqual((len(page.object_list), page.paginator.num_pages), (10, 2))
        page = self.client.get(reverse('web-enquiries'), {'per_page': 999, 'page': 2}).context['page']
        self.assertEqual(page.paginator.per_page, 25)  # unknown sizes fall back to 25
        self.assertEqual(page.number, 1)

    def test_status_redirect_ignores_external_next(self):
        response = self.client.post(reverse('web-enquiry-status', args=[self.enquiry.pk]),
                                    {'action': 'contacted', 'next': 'https://evil.example/'})
        self.assertRedirects(response, reverse('web-enquiries'), fetch_redirect_response=False)
