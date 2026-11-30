from django.urls import path

from . import views

urlpatterns = [
    path('', views.lead_list, name='gym-crm'),
    path('leads/new/', views.lead_create, name='gym-crm-lead-create'),
    path('leads/<int:pk>/', views.lead_detail, name='gym-crm-lead-detail'),
    path('leads/<int:pk>/edit/', views.lead_edit, name='gym-crm-lead-edit'),
    path('leads/<int:pk>/start-trial/', views.lead_start_trial, name='gym-crm-start-trial'),
    path('leads/<int:pk>/convert/', views.lead_convert, name='gym-crm-convert'),
    path('sync-settings/', views.sync_settings, name='gym-crm-sync-settings'),
    path('sync-now/', views.sync_now, name='gym-crm-sync-now'),
]
