from django.urls import path

from . import views, views_website

urlpatterns = [
    path('', views.lead_list, name='gym-crm'),
    path('leads/new/', views.lead_create, name='gym-crm-lead-create'),
    path('leads/<int:pk>/', views.lead_detail, name='gym-crm-lead-detail'),
    path('leads/<int:pk>/edit/', views.lead_edit, name='gym-crm-lead-edit'),
    path('leads/<int:pk>/start-trial/', views.lead_start_trial, name='gym-crm-start-trial'),
    path('leads/<int:pk>/convert/', views.lead_convert, name='gym-crm-convert'),
    # Website "Free demo" enquiries: reviewed here, converted into leads on demand
    path('website-enquiries/', views_website.enquiry_list, name='web-enquiries'),
    path('website-enquiries/<int:pk>/convert/', views_website.enquiry_convert, name='web-enquiry-convert'),
    path('website-enquiries/<int:pk>/attach/<int:lead_pk>/', views_website.enquiry_attach, name='web-enquiry-attach'),
    path('website-enquiries/<int:pk>/status/', views_website.enquiry_status, name='web-enquiry-status'),
    path('website-enquiries/<int:pk>/delete/', views_website.enquiry_delete, name='web-enquiry-delete'),
    path('website-enquiries/delete/', views_website.enquiry_bulk_delete, name='web-enquiry-bulk-delete'),
    path('sync-settings/', views.sync_settings, name='gym-crm-sync-settings'),
    path('sync-now/', views.sync_now, name='gym-crm-sync-now'),
]
