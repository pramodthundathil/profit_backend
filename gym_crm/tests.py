import json
import uuid
from datetime import timedelta
from unittest import mock

from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from home.models import CustomUser, GymOffice

from . import services, sync
from .models import GymLead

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
            'email': 'iron@example.com', 'phone': '+91 98765 43210', 'password': 'secret1',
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
        self.assertContains(self.client.get(reverse('gym-crm')), 'Set up sync')
        self.client.post(reverse('gym-crm-sync-settings'),
                         {'byteboot_url': 'http://bb.example/', 'token': 'abc', 'enabled': 'on'})
        self.assertTrue(sync.is_configured())
        self.assertEqual(sync.remote_url(), 'http://bb.example')
        self.client.post(reverse('gym-crm-sync-settings'), {'byteboot_url': 'http://bb.example', 'token': 'abc'})
        self.assertFalse(sync.is_configured())  # switched off

    def test_generate_token_and_test_connection(self):
        self.client.post(reverse('gym-crm-sync-settings'), {'generate_token': '1', 'byteboot_url': 'http://bb'})
        from .models import CrmSyncConfig
        self.assertGreater(len(CrmSyncConfig.load().token), 30)
        with mock.patch.object(sync, '_post', return_value={'ok': True}):
            response = self.client.post(reverse('gym-crm-sync-settings'), {
                'byteboot_url': 'http://bb', 'token': 'abc', 'enabled': 'on', 'test': '1'}, follow=True)
        self.assertContains(response, 'Connected to ByteBoot Day')

    @mock.patch.dict('os.environ', {'CRM_SYNC_TOKEN': TOKEN})
    def test_ping(self):
        response = self.client.post(reverse('crm-sync-ping'), '{}', content_type='application/json',
                                    HTTP_AUTHORIZATION=f'Bearer {TOKEN}')
        self.assertEqual(response.json()['app'], 'profit')
