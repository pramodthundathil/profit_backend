from django.urls import path, re_path
from . import views, views_online

app_name = 'enquiries'

urlpatterns = [
    path('dashboard/', views.enquiries_dashboard, name='dashboard'),
    path('todays-followups/', views.todays_followups, name='todays_followups'),
    path('list/', views.enquiry_list, name='enquiry_list'),
    path('create/', views.enquiry_create, name='enquiry_create'),
    path('<int:pk>/', views.enquiry_detail, name='enquiry_detail'),
    path('<int:pk>/update/', views.enquiry_update, name='enquiry_update'),
    path('<int:pk>/add-status/', views.add_status_update, name='add_status_update'),
    path('<int:pk>/approve/', views_online.enrollment_approve, name='enrollment_approve'),
    path('<int:pk>/decline/', views_online.enrollment_decline, name='enrollment_decline'),

    # Gym settings: online enrolment link, QR code and printable poster
    path('online-enrolment/', views_online.enrollment_settings, name='online_enrollment'),
    path('online-enrolment/toggle/', views_online.enrollment_toggle, name='online_enrollment_toggle'),
    path('online-enrolment/regenerate/', views_online.enrollment_regenerate, name='online_enrollment_regenerate'),
    path('online-enrolment/logo/', views_online.enrollment_logo, name='online_enrollment_logo'),
    path('online-enrolment/poster/', views_online.enrollment_poster, name='online_enrollment_poster'),
    re_path(r'^online-enrolment/qr\.(?P<fmt>svg|png)$', views_online.enrollment_qr_download, name='online_enrollment_qr'),
]
