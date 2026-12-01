import io
import shutil
import tempfile

from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from PIL import Image

from home.models import CustomUser, GymBranch, GymOffice
from members.models import Member
from .models import EnquiryData, EnquiryStatus, OnlineEnrollmentLink

TEMP_MEDIA = tempfile.mkdtemp()


def make_user(gym, role, email, branch=None):
    return CustomUser.objects.create_user(
        email=email, phone_number='+919876500000', password='pass12345', role=role, gym=gym, branch=branch,
    )


def join_data(**overrides):
    data = {
        'name': '  Arjun   Menon ', 'phone_number': '+91 98765 43210', 'email': 'arjun@example.com',
        'gender': 'Male', 'date_of_birth': '1995-06-15', 'address': 'MG Road',
        'fitness_goal': 'muscle_gain', 'emergency_contact_name': 'Meera',
        'emergency_contact_number': '98470 12345', 'medical_notes': 'Knee surgery 2022',
        'message': 'Evenings', 'consent': 'on', 'website': '',
    }
    data.update(overrides)
    return data


@override_settings(MEDIA_ROOT=TEMP_MEDIA, PUBLIC_BASE_URL='')
class OnlineEnrollmentTests(TestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(TEMP_MEDIA, ignore_errors=True)

    def setUp(self):
        cache.clear()
        self.gym = GymOffice.objects.create(name='Iron Gym', address='x', email='iron@example.com', phone='+919800000000')
        self.other_gym = GymOffice.objects.create(name='Power House', address='y', email='power@example.com')
        self.owner = make_user(self.gym, 'gym_admin', 'owner@example.com')
        self.link = OnlineEnrollmentLink.for_gym(self.gym)
        self.join_url = reverse('online-join', args=[self.link.token])

    # ------------------------------------------------------------ links

    def test_each_gym_gets_its_own_unique_link(self):
        other = OnlineEnrollmentLink.for_gym(self.other_gym)
        self.assertNotEqual(self.link.token, other.token)
        self.assertEqual(OnlineEnrollmentLink.for_gym(self.gym), self.link)  # stable, not re-created

    def test_public_url_uses_configured_base(self):
        with self.settings(PUBLIC_BASE_URL='https://app.example.com'):
            self.assertEqual(self.link.public_url(), f'https://app.example.com/join/{self.link.token}/')

    # ------------------------------------------------------------ public form

    def test_join_page_shows_gym_branding(self):
        response = self.client.get(self.join_url)
        self.assertContains(response, 'Iron Gym')
        self.assertContains(response, 'Powered by')
        self.assertNotContains(response, 'name="preferred_branch"')  # no branches, no picker

    def test_branch_picker_lists_only_this_gyms_active_branches(self):
        GymBranch.objects.create(name='Kakkanad', address='a', email='b1@example.com', gym=self.gym)
        GymBranch.objects.create(name='Elsewhere', address='a', email='b2@example.com', gym=self.other_gym)
        response = self.client.get(self.join_url)
        self.assertContains(response, 'Kakkanad')
        self.assertNotContains(response, 'Elsewhere')

    def test_submission_lands_in_that_gyms_crm(self):
        response = self.client.post(self.join_url, join_data())
        self.assertRedirects(response, reverse('online-join-done', args=[self.link.token]), fetch_redirect_response=False)
        enquiry = EnquiryData.objects.get()
        self.assertEqual((enquiry.gym, enquiry.source, enquiry.status), (self.gym, 'online', 'pending'))
        self.assertEqual(enquiry.name, 'Arjun Menon')
        self.assertEqual(enquiry.phone_number, '+919876543210')
        self.assertIsNotNone(enquiry.age)
        self.assertIsNotNone(enquiry.next_follow_up_date)
        self.assertEqual(enquiry.statuses.count(), 1)
        self.assertContains(self.client.get(response.url), 'Thank you, Arjun')

    def test_resubmission_updates_the_open_request(self):
        self.client.post(self.join_url, join_data())
        self.client.post(self.join_url, join_data(fitness_goal='weight_loss'))
        enquiry = EnquiryData.objects.get()
        self.assertEqual(enquiry.fitness_goal, 'weight_loss')
        self.assertEqual(enquiry.statuses.count(), 2)

    def test_validation_errors(self):
        response = self.client.post(self.join_url, join_data(phone_number='12', consent='', gender=''))
        self.assertEqual(response.status_code, 200)
        form = response.context['form']
        self.assertIn('phone_number', form.errors)
        self.assertIn('consent', form.errors)
        self.assertIn('gender', form.errors)
        self.assertFalse(EnquiryData.objects.exists())

    def test_honeypot_stores_nothing(self):
        response = self.client.post(self.join_url, join_data(website='http://spam.example'))
        self.assertEqual(response.status_code, 302)
        self.assertFalse(EnquiryData.objects.exists())

    def test_rate_limit_per_device(self):
        for i in range(8):
            self.client.post(self.join_url, join_data(phone_number=f'98765000{i:02d}'))
        response = self.client.post(self.join_url, join_data(phone_number='9876500099'))
        self.assertEqual(response.status_code, 200)
        self.assertIn('Too many submissions', str(response.context['form'].non_field_errors()))
        self.assertEqual(EnquiryData.objects.count(), 8)

    def test_paused_and_unknown_links(self):
        self.link.is_active = False
        self.link.save()
        response = self.client.get(self.join_url)
        self.assertContains(response, 'paused')
        self.client.post(self.join_url, join_data())
        self.assertFalse(EnquiryData.objects.exists())
        self.assertEqual(self.client.get(reverse('online-join', args=['nope'])).status_code, 404)

    def test_regenerated_link_retires_old_qr(self):
        old_url = self.join_url
        self.link.regenerate()
        self.assertEqual(self.client.get(old_url).status_code, 404)
        self.assertEqual(self.client.get(reverse('online-join', args=[self.link.token])).status_code, 200)

    # ------------------------------------------------------------ settings

    def test_settings_page_qr_and_poster(self):
        self.client.force_login(self.owner)
        response = self.client.get(reverse('enquiries:online_enrollment'))
        self.assertContains(response, f'/join/{self.link.token}/')
        self.assertContains(response, '<svg')
        poster = self.client.get(reverse('enquiries:online_enrollment_poster'))
        self.assertContains(poster, 'Iron Gym')
        self.assertContains(poster, 'Scan to join')
        self.assertContains(poster, 'bfit-logo-horizontal-dark.svg')
        png = self.client.get(reverse('enquiries:online_enrollment_qr', args=['png']))
        self.assertEqual(png['Content-Type'], 'image/png')
        self.assertTrue(png.content.startswith(b'\x89PNG'))
        svg = self.client.get(reverse('enquiries:online_enrollment_qr', args=['svg']))
        self.assertIn('iron-gym-join-qr.svg', svg['Content-Disposition'])

    def test_owner_can_pause_regenerate_and_set_headline(self):
        self.client.force_login(self.owner)
        old = self.link.token
        self.client.post(reverse('enquiries:online_enrollment'), {'headline': 'Train hard'})
        self.client.post(reverse('enquiries:online_enrollment_toggle'))
        self.client.post(reverse('enquiries:online_enrollment_regenerate'))
        self.link.refresh_from_db()
        self.assertEqual(self.link.headline, 'Train hard')
        self.assertFalse(self.link.is_active)
        self.assertNotEqual(self.link.token, old)

    def test_staff_and_branch_admin_cannot_change_link(self):
        staff = make_user(self.gym, 'staff', 'staff@example.com')
        self.client.force_login(staff)
        self.assertRedirects(self.client.get(reverse('enquiries:online_enrollment')), reverse('user-dashboard'), fetch_redirect_response=False)
        branch = GymBranch.objects.create(name='Kakkanad', address='a', email='b1@example.com', gym=self.gym)
        manager = make_user(self.gym, 'branch_admin', 'mgr@example.com', branch=branch)
        self.client.force_login(manager)
        self.assertEqual(self.client.get(reverse('enquiries:online_enrollment')).status_code, 200)
        token = self.link.token
        self.client.post(reverse('enquiries:online_enrollment_regenerate'))
        self.client.post(reverse('enquiries:online_enrollment_toggle'))
        self.link.refresh_from_db()
        self.assertEqual((self.link.token, self.link.is_active), (token, True))

    def test_logo_upload_accepts_images_only(self):
        self.client.force_login(self.owner)
        buf = io.BytesIO()
        Image.new('RGB', (40, 40), 'orange').save(buf, 'PNG')
        self.client.post(reverse('enquiries:online_enrollment_logo'),
                         {'logo': SimpleUploadedFile('l.png', buf.getvalue(), 'image/png')})
        self.gym.refresh_from_db()
        self.assertTrue(self.gym.logo.name.endswith('.png'))
        self.client.post(reverse('enquiries:online_enrollment_logo'),
                         {'logo': SimpleUploadedFile('x.svg', b'<svg onload="alert(1)"/>', 'image/svg+xml')})
        self.gym.refresh_from_db()
        self.assertTrue(self.gym.logo.name.endswith('.png'))

    # ------------------------------------------------------------ staff decision

    def _submitted(self, **overrides):
        self.client.post(self.join_url, join_data(**overrides))
        self.client.logout()
        return EnquiryData.objects.latest('id')

    def test_crm_list_filters_online_enrolments(self):
        self._submitted()
        EnquiryData.objects.create(gym=self.gym, name='Walk In', phone_number='9000000000')
        self.client.force_login(self.owner)
        response = self.client.get(reverse('enquiries:enquiry_list'), {'source': 'online', 'conversion': 'False'})
        names = [e.name for e in response.context['enquiries']]
        self.assertEqual(names, ['Arjun Menon'])
        self.assertContains(response, reverse('enquiries:enrollment_approve', args=[EnquiryData.objects.get(source='online').pk]))

    def test_approve_creates_member_and_opens_add_subscription(self):
        branch = GymBranch.objects.create(name='Kakkanad', address='a', email='b1@example.com', gym=self.gym)
        enquiry = self._submitted(preferred_branch=branch.pk)
        staff = make_user(self.gym, 'staff', 'staff@example.com')
        self.client.force_login(staff)
        response = self.client.post(reverse('enquiries:enrollment_approve', args=[enquiry.pk]))
        member = Member.objects.get()
        self.assertRedirects(response, reverse('member-subscription-add', args=[member.pk]), fetch_redirect_response=False)
        self.assertEqual((member.first_name, member.last_name, member.gender), ('Arjun', 'Menon', 'Male'))
        self.assertEqual(member.branch, branch)
        self.assertEqual(member.emergency_contact_name, 'Meera')
        self.assertEqual(member.medical_history, 'Knee surgery 2022')
        self.assertEqual(str(member.date_of_birth), '1995-06-15')
        enquiry.refresh_from_db()
        self.assertTrue(enquiry.conversion)
        self.assertEqual(enquiry.converted_member, member)
        self.assertTrue(enquiry.statuses.filter(call_status='converted').exists())
        # approving again does not create a second member
        self.client.post(reverse('enquiries:enrollment_approve', args=[enquiry.pk]))
        self.assertEqual(Member.objects.count(), 1)

    def test_approve_links_existing_member_with_same_mobile(self):
        existing = Member.objects.create(gym=self.gym, first_name='Arjun', last_name='M', mobile_number='+919876543210', gender='Male')
        enquiry = self._submitted()
        self.client.force_login(self.owner)
        response = self.client.post(reverse('enquiries:enrollment_approve', args=[enquiry.pk]))
        self.assertRedirects(response, reverse('member-subscription-add', args=[existing.pk]), fetch_redirect_response=False)
        self.assertEqual(Member.objects.count(), 1)

    def test_branch_manager_approval_uses_their_branch(self):
        mine = GymBranch.objects.create(name='Mine', address='a', email='b1@example.com', gym=self.gym)
        other = GymBranch.objects.create(name='Other', address='a', email='b2@example.com', gym=self.gym)
        enquiry = self._submitted(preferred_branch=other.pk)
        self.client.force_login(make_user(self.gym, 'branch_admin', 'mgr@example.com', branch=mine))
        self.client.post(reverse('enquiries:enrollment_approve', args=[enquiry.pk]))
        self.assertEqual(Member.objects.get().branch, mine)

    def test_decline_and_permissions(self):
        enquiry = self._submitted()
        trainer = make_user(self.gym, 'trainer', 'trainer@example.com')
        self.client.force_login(trainer)
        self.client.post(reverse('enquiries:enrollment_approve', args=[enquiry.pk]))
        self.assertFalse(Member.objects.exists())

        outsider = make_user(self.other_gym, 'gym_admin', 'other@example.com')
        self.client.force_login(outsider)
        self.assertEqual(self.client.post(reverse('enquiries:enrollment_decline', args=[enquiry.pk])).status_code, 404)

        self.client.force_login(self.owner)
        self.assertEqual(self.client.get(reverse('enquiries:enrollment_approve', args=[enquiry.pk])).status_code, 405)
        self.client.post(reverse('enquiries:enrollment_decline', args=[enquiry.pk]), {'reason': 'Duplicate'})
        enquiry.refresh_from_db()
        self.assertEqual(enquiry.status, 'rejected')
        self.assertIn('Duplicate', enquiry.statuses.latest('id').description)
        self.assertFalse(Member.objects.exists())

    def test_detail_page_shows_review_actions(self):
        enquiry = self._submitted()
        self.client.force_login(self.owner)
        response = self.client.get(reverse('enquiries:enquiry_detail', args=[enquiry.pk]))
        self.assertContains(response, 'Approve &amp; add member')
        self.assertContains(response, 'Knee surgery 2022')

    def test_member_list_offers_add_plan(self):
        Member.objects.create(gym=self.gym, first_name='New', last_name='One', mobile_number='9111111111', gender='Male')
        self.client.force_login(self.owner)
        response = self.client.get(reverse('member-list'))
        self.assertContains(response, 'Add plan')
