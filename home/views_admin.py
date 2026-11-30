from django.shortcuts import render,redirect
from django.http import HttpResponse
from django.views.decorators.csrf import csrf_exempt
from django.contrib import messages
from django.db.models import Count, Q
from django.utils import timezone
from datetime import timedelta

#auth imports

from .models import CustomUser, GymOffice, GymBranch
from django.contrib.auth import login,logout,authenticate
from django.contrib.auth.decorators import login_required


# self imports 

from .platform_alerts import plan_state
from .decorators import is_authenticated_user, admin_only



# @is_authenticated_user
def signin(request):
    if request.user.is_authenticated:
        if request.user.role == "admin":
            return redirect("admin-dashboard")
        elif request.user.role == "trainer":
            return redirect("trainer-dashboard")
        else:
            return redirect("user-dashboard")
    else:       
        if request.method == "POST":
            email = request.POST.get('email')
            password = request.POST.get('password')
            user = authenticate(request, email=email, password=password)
            if user is not None:
                login(request, user)
                if user.role == "admin":
                    return redirect("admin-dashboard")
                elif user.role == "trainer":
                    return redirect("trainer-dashboard")
                else:
                    return redirect("user-dashboard")
            else:
                messages.error(request, 'Invalid credentials')
    return render(request,"login.html")



def signout(request):
    logout(request)
    return redirect('signin')


def terms_and_conditions(request):
    return render(request, "terms.html")


def privacy_policy(request):
    return render(request, "privacy.html")



@login_required
@admin_only
def admin_dashboard(request):
    gyms = list(
        GymOffice.objects.filter(is_deleted=False)
        .select_related('license_key')
        .annotate(member_count=Count('members', filter=Q(members__is_deleted=False), distinct=True))
        .order_by('-created_at')
    )

    plan_counts = {'active': 0, 'trial': 0, 'expired': 0, 'disabled': 0}
    for gym in gyms:
        if not gym.is_active:
            plan_counts['disabled'] += 1
        elif gym.is_subscription_active():
            plan_counts['active'] += 1
        elif gym.is_trial_active():
            plan_counts['trial'] += 1
        else:
            plan_counts['expired'] += 1

    today = timezone.now().date()
    validity = []
    for gym in gyms:
        end = plan_state(gym)[1]
        days = (end - today).days if end else 0
        if gym.is_active and end and gym.can_access_service():
            validity.append({
                'gym': gym, 'days': days, 'end': end,
                'percent': max(2, min(100, round(days * 100 / 365))),
                'level': 'danger' if days <= 7 else 'warning' if days <= 30 else 'success',
            })
    validity.sort(key=lambda row: row['days'])

    top_gyms = sorted(gyms, key=lambda g: g.member_count, reverse=True)[:6]
    most = max((g.member_count for g in top_gyms), default=0)
    for gym in top_gyms:
        gym.member_percent = round(gym.member_count * 100 / most) if most else 0

    context = {
        'validity': validity[:6],
        'top_gyms': top_gyms,
        'members_count': sum(g.member_count for g in gyms),
        'gym_offices_count': len(gyms),
        'active_branches_count': GymBranch.objects.filter(
            is_active=True, is_deleted=False, gym__is_deleted=False
        ).count(),
        'users_count': CustomUser.objects.filter(is_deleted=False).exclude(role='admin').count(),
        'plan_counts': plan_counts,
        'recent_gyms': gyms[:5],
    }
    return render(request, "admin/dashboard.html", context)



from .forms import GymOfficeForm, GymBranchForm, GymUserForm, GymOfficeCreationForm

@login_required
@admin_only
def gym_office_list(request):
    # Only show non-deleted gyms
    gym_offices = GymOffice.objects.filter(is_deleted=False).prefetch_related('gym_branches')
    return render(request, "admin/gym/gym_office_list.html", {'gym_offices': gym_offices})

@login_required
@admin_only
def add_gym_office(request):
    if request.method == 'POST':
        form = GymOfficeCreationForm(request.POST, request.FILES)
        if form.is_valid():
            # Save GymOffice (trial_ends_at is handled in model.save)
            gym = form.save()
            
            # Create CustomUser
            password = form.cleaned_data['password']
            email = form.cleaned_data['email'] 
            
            try:
                user = CustomUser.objects.create_user(
                    email=email,
                    password=password,
                    role='gym_admin',
                    gym=gym,
                    phone_number=gym.phone, # Use gym phone for user or let it be empty? Model says required.
                    is_active=True
                )
                messages.success(request, f"Gym '{gym.name}' and Admin User created successfully with 15 days trial.")
                return redirect('gym-office-list')
            except Exception as e:
                # If user creation fails, we might want to rollback gym creation or just warn.
                # For simplicity, we'll warn and maybe user can be added manually.
                messages.warning(request, f"Gym created but user creation failed: {str(e)}")
                return redirect('gym-office-detail', pk=gym.pk)
        else:
             messages.error(request, "Please correct the errors below.")
    else:
        form = GymOfficeCreationForm()
    
    return render(request, "admin/gym/add_gym_office.html", {'form': form})

@login_required
@admin_only
def gym_office_detail(request, pk):
    try:
        gym = GymOffice.objects.get(pk=pk, is_deleted=False)
    except GymOffice.DoesNotExist:
        messages.error(request, "Gym Office not found.")
        return redirect('gym-office-list')
        
    branches = gym.gym_branches.filter(is_deleted=False)
    users = gym.users.filter(is_deleted=False)
    subscriptions = gym.subscription_history.filter(is_deleted=False).order_by('-created_at')
    payments = gym.payment_transactions.filter(is_deleted=False).order_by('-created_at')
    
    def usage(label, used, limit):
        return {
            'label': label, 'used': used, 'limit': limit,
            'percent': min(100, round(used * 100 / limit)) if limit else 0,
            'full': bool(limit) and used >= limit,
        }

    limits = []
    if gym.license_key:
        limits = [
            usage('Branches', branches.filter(is_active=True).count(), gym.license_key.max_branches),
            usage('Members', gym.members.filter(is_deleted=False).count(), gym.license_key.max_members),
            usage('Staff', users.filter(role__in=['staff', 'trainer'], is_active=True).count(), gym.license_key.max_staff),
        ]

    context = {
        'limits': limits,
        'gym': gym,
        'branches': branches,
        'users': users,
        'subscriptions': subscriptions,
        'payments': payments,
    }
    return render(request, "admin/gym/gym_office_detail.html", context)

@login_required
@admin_only
def gym_office_edit(request, pk):
    try:
        gym = GymOffice.objects.get(pk=pk, is_deleted=False)
    except GymOffice.DoesNotExist:
        messages.error(request, "Gym Office not found.")
        return redirect('gym-office-list')

    if request.method == 'POST':
        form = GymOfficeForm(request.POST, request.FILES, instance=gym)
        if form.is_valid():
            form.save()
            messages.success(request, f"Gym '{gym.name}' updated successfully.")
            return redirect('gym-office-detail', pk=pk)
    else:
        form = GymOfficeForm(instance=gym)
    
    return render(request, "admin/gym/gym_office_form.html", {'form': form, 'gym': gym})

@login_required
@admin_only
def add_gym_branch(request, gym_id):
    try:
        gym = GymOffice.objects.get(pk=gym_id, is_deleted=False)
    except GymOffice.DoesNotExist:
        messages.error(request, "Gym Office not found.")
        return redirect('gym-office-list')
        
    if request.method == 'POST':
        form = GymBranchForm(request.POST)
        form.instance.gym = gym
        if form.is_valid():
            branch = form.save()
            messages.success(request, f"Branch '{branch.name}' added successfully.")
            return redirect('gym-office-detail', pk=gym_id)
        else:
            messages.error(request, "Please correct the errors below.")
    else:
        form = GymBranchForm()
        
    return render(request, "admin/gym/add_branch_form.html", {'form': form, 'gym': gym})

@login_required
@admin_only
def add_gym_user(request, gym_id):
    try:
        gym = GymOffice.objects.get(pk=gym_id, is_deleted=False)
    except GymOffice.DoesNotExist:
        messages.error(request, "Gym Office not found.")
        return redirect('gym-office-list')
        
    if request.method == 'POST':
        form = GymUserForm(request.POST, gym=gym)
        form.instance.gym = gym
        if form.is_valid():
            user = form.save()
            messages.success(request, f"User '{user.get_full_name()}' added successfully.")
            return redirect('gym-office-detail', pk=gym_id)
        else:
            messages.error(request, "Please correct the errors below.")
    else:
        form = GymUserForm(gym=gym)
        
    return render(request, "admin/gym/add_user_form.html", {'form': form, 'gym': gym})

@login_required
@admin_only
def gym_office_delete(request, pk):
    if request.method == "POST":
        try:
            gym = GymOffice.objects.get(pk=pk, is_deleted=False)
            gym.soft_delete()
            messages.success(request, f"Gym '{gym.name}' has been deleted successfully.")
        except GymOffice.DoesNotExist:
            messages.error(request, "Gym Office not found.")
    return redirect('gym-office-list')


from .forms import LicenseKeyForm
from .models import LicenseKey

@login_required
@admin_only
def add_license_key(request, gym_id):
    try:
        gym = GymOffice.objects.get(pk=gym_id, is_deleted=False)
    except GymOffice.DoesNotExist:
        messages.error(request, "Gym Office not found.")
        return redirect('gym-office-list')
    
    if gym.license_key:
        messages.warning(request, "This gym already has a license key assigned. You can edit it instead.")
        return redirect('gym-office-detail', pk=gym_id)

    if request.method == 'POST':
        form = LicenseKeyForm(request.POST)
        if form.is_valid():
            license_key = form.save(commit=False)
            license_key.assigned_to = gym
            license_key.save()
            
            gym.license_key = license_key
            gym.save()
            
            messages.success(request, f"License key generated and assigned successfully.")
            return redirect('gym-office-detail', pk=gym_id)
        else:
            messages.error(request, "Please correct the errors below.")
    else:
        # Default defaults
        initial_data = {
            'valid_until': timezone.now().date() + timedelta(days=365),
            'fetcher_attendance': True,
            'fetcher_payment': True,
            'max_staff': 5
        }
        form = LicenseKeyForm(initial=initial_data)
        
    return render(request, "admin/gym/license_form.html", {
        'form': form, 
        'gym': gym,
        'title': 'Generate License Key'
    })

@login_required
@admin_only
def edit_license_key(request, gym_id):
    try:
        gym = GymOffice.objects.get(pk=gym_id, is_deleted=False)
        if not gym.license_key:
             messages.error(request, "No license key found for this gym.")
             return redirect('gym-office-detail', pk=gym_id)
        license_key = gym.license_key
    except GymOffice.DoesNotExist:
        messages.error(request, "Gym Office not found.")
        return redirect('gym-office-list')

    if request.method == 'POST':
        form = LicenseKeyForm(request.POST, instance=license_key)
        if form.is_valid():
            form.save()
            messages.success(request, "License key updated successfully.")
            return redirect('gym-office-detail', pk=gym_id)
        else:
             messages.error(request, "Please correct the errors below.")
    else:
        form = LicenseKeyForm(instance=license_key)
    
    return render(request, "admin/gym/license_form.html", {
        'form': form, 
        'gym': gym,
        'title': 'Edit License Key'
    })

@login_required
@admin_only
def delete_license_key(request, gym_id):
    if request.method == "POST":
        try:
            gym = GymOffice.objects.get(pk=gym_id, is_deleted=False)
            if gym.license_key:
                license_key = gym.license_key
                # Soft delete license
                license_key.soft_delete()
                
                # Unassign from gym
                gym.license_key = None
                gym.save()
                
                messages.success(request, "License key deleted and removed from gym.")
            else:
                messages.error(request, "No license key to delete.")
        except GymOffice.DoesNotExist:
            messages.error(request, "Gym Office not found.")
            
    return redirect('gym-office-detail', pk=gym_id)

import os
import threading
from django.conf import settings
from django.core.files.storage import FileSystemStorage
from django.core.management import call_command
from .forms import LegacyMigrationForm

@login_required
@admin_only
def migrate_legacy_data(request, gym_id):
    try:
        gym = GymOffice.objects.get(pk=gym_id, is_deleted=False)
    except GymOffice.DoesNotExist:
        messages.error(request, "Gym Office not found.")
        return redirect('gym-office-list')
        
    if request.method == 'POST':
        form = LegacyMigrationForm(request.POST, request.FILES)
        if form.is_valid():
            uploaded_file = request.FILES['sqlite_db']
            fs = FileSystemStorage(location=os.path.join(settings.MEDIA_ROOT, 'migrations'))
            # Save file with safe name
            filename = fs.save(f"gym_{gym.id}_legacy.sqlite3", uploaded_file)
            file_path = fs.path(filename)
            
            # Run migration in background thread
            def run_migration():
                try:
                    call_command('migrate_legacy_gym', legacy_db=file_path, gym_id=gym.id)
                except Exception as e:
                    print(f"Migration failed for Gym {gym.id}: {str(e)}")
                    
            thread = threading.Thread(target=run_migration)
            thread.daemon = True
            thread.start()
            
            messages.success(request, f"Legacy data migration for '{gym.name}' has started in the background. Please check back in a few minutes.")
            return redirect('gym-office-detail', pk=gym_id)
        else:
            messages.error(request, "Please upload a valid SQLite database file.")
    else:
        form = LegacyMigrationForm()
        
    return render(request, "admin/gym/migrate_legacy.html", {
        'form': form,
        'gym': gym
    })


# ---------------------------------------------------------------- common settings

from django import forms as dj_forms
from django.contrib.auth import update_session_auth_hash
from django.contrib.auth.forms import PasswordChangeForm


class AdminProfileForm(dj_forms.ModelForm):
    class Meta:
        model = CustomUser
        fields = ['username', 'phone_number']
        labels = {'username': 'Display name', 'phone_number': 'Phone number'}
        widgets = {
            'username': dj_forms.TextInput(attrs={'class': 'form-control'}),
            'phone_number': dj_forms.TextInput(attrs={'class': 'form-control'}),
        }


SETTINGS_TABS = (('profile', 'Profile'), ('security', 'Password'), ('integrations', 'Integrations'))


@login_required
@admin_only
def admin_settings(request):
    """Common super admin settings: profile, password and integrations (ByteBoot Day CRM sync)."""
    import secrets
    from django.urls import reverse
    from gym_crm import sync
    from gym_crm.forms import SyncConfigForm
    from gym_crm.models import CrmSyncConfig, GymLead

    tab = request.GET.get('tab', 'profile')
    if tab not in dict(SETTINGS_TABS):
        tab = 'profile'
    section = request.POST.get('section') if request.method == 'POST' else None
    here = lambda t: redirect(f"{reverse('admin-settings')}?tab={t}")

    profile_form = AdminProfileForm(request.POST if section == 'profile' else None, instance=request.user)
    password_form = PasswordChangeForm(request.user, request.POST if section == 'security' else None)
    for field in password_form.fields.values():
        field.widget.attrs['class'] = 'form-control'
    config = CrmSyncConfig.load()
    sync_form = SyncConfigForm(request.POST if section == 'integrations' and not request.POST.get('generate_token')
                               else None, instance=config)

    if section == 'profile':
        tab = 'profile'
        if profile_form.is_valid():
            profile_form.save()
            messages.success(request, 'Profile updated.')
            return here('profile')
    elif section == 'security':
        tab = 'security'
        if password_form.is_valid():
            user = password_form.save()
            update_session_auth_hash(request, user)
            messages.success(request, 'Password changed.')
            return here('security')
    elif section == 'integrations':
        tab = 'integrations'
        if request.POST.get('generate_token'):
            config.token = secrets.token_urlsafe(32)
            url = request.POST.get('byteboot_url', config.byteboot_url).strip().rstrip('/')
            if url.startswith(('http://', 'https://')) or not url:
                config.byteboot_url = url
            config.save()
            messages.success(request, 'New token generated. Paste it into ByteBoot Day: Settings › Company Settings › Gym CRM.')
            return here('integrations')
        if sync_form.is_valid():
            sync_form.save()
            if request.POST.get('test'):
                ok, message = sync.test_connection()
                (messages.success if ok else messages.error)(request, message)
            else:
                messages.success(request, 'Integration settings saved.')
            return here('integrations')

    return render(request, 'admin/settings.html', {
        'tab': tab,
        'tabs': SETTINGS_TABS,
        'profile_form': profile_form,
        'password_form': password_form,
        'sync_form': sync_form,
        'sync_config': config,
        'sync_failing': bool(config.last_error_at and (not config.last_success_at
                                                      or config.last_error_at > config.last_success_at)),
        'sync_configured': sync.is_configured(),
        'sync_from_env': not config.pk and sync.is_configured(),
        'sync_pending': GymLead.objects.filter(Q(needs_sync=True) | Q(followups__needs_sync=True)).distinct().count(),
        'sync_total': GymLead.objects.count(),
    })
