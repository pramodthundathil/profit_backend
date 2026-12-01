from django.contrib import admin
from django.urls import path, include
from rest_framework_simplejwt.views import TokenRefreshView
from django.conf import settings
from django.conf.urls.static import static

from rest_framework import permissions
from drf_yasg.views import get_schema_view
from drf_yasg import openapi
from home import views_admin
from gym_crm import website as crm_website
from enquiry import views_online as enquiry_online


# Swagger Configuration
schema_view = get_schema_view(
    openapi.Info(
        title="B FIT Gym Management",
        default_version='v1',
        description="""
        # B FIT Gym Management Platform API
        
        Complete API documentation for the B FIT Gym Management platform.
        
        ## Features
        - OTP-based authentication
        - Role-based access control (4 user roles)
    
        
        ## Authentication
        This API uses JWT (JSON Web Tokens) for authentication.
        
        ### Login Flow:
        1. Call /api/v1/auth/generate-otp/ with email/phone
        2. Receive OTP via email/SMS
        3. Call /api/v1/auth/verify-otp/ with OTP
        4. Receive access and refresh tokens
        5. Use access token in Authorization header: Bearer <token>
        
        ## User Roles
        - *Gym admin*: Full access to respective Gym
        - *Gym staff*: Limited access to gym
        - *Trainer*: member view and food log
        
        - *Admin*: Full system access
        """,
        terms_of_service="https://www.byteboot.in/",
        contact=openapi.Contact(email="support@byteboot.in"),
        license=openapi.License(name="Byteboot"),
    ),
    public=True,
    permission_classes=(permissions.AllowAny,),
)

urlpatterns = [
    # Admin
    path('admin/', admin.site.urls),
    
    # API Documentation
    path('api/swagger/', schema_view.with_ui('swagger', cache_timeout=0), name='swagger'),
    path('swagger/', schema_view.with_ui('swagger', cache_timeout=0), name='schema-swagger-ui'),
    path('redoc/', schema_view.with_ui('redoc', cache_timeout=0), name='schema-redoc'),
    path('swagger.json', schema_view.without_ui(cache_timeout=0), name='schema-json'),
    path('swagger.yaml', schema_view.without_ui(cache_timeout=0), name='schema-yaml'),
    
    # API v1
    path('auth/users/', include('home.urls')),
    path('auth/users/dashboard/crm/', include('gym_crm.urls')),
    path('crm-sync/', include('gym_crm.api_urls')),
    # Public: "Free demo" form on the landing page -> Gym CRM lead
    path('website/demo-request/', crm_website.demo_request, name='website-demo-request'),
    path('token/refresh/', TokenRefreshView.as_view(), name='token_refresh'),
    # path('api/v1/applications/', include('applications.urls')),
    path('v1/finance/', include('finance.urls')),
    path('v1/foodlog/', include('foodlog.urls')),
    path('v2/members/', include('members.urls')),
    path('v2/payments/', include('payments.urls')),
    path('v3/utils/', include('utils.urls')),
    path('v4/notifications/', include('notifications.urls')),
    path('enquiries/', include('enquiry.urls')),
    # Public: each gym's online enrolment page (opened from its QR code)
    path('join/<str:token>/', enquiry_online.public_join, name='online-join'),
    path('join/<str:token>/done/', enquiry_online.public_join_done, name='online-join-done'),
    path('v5/member-api/', include('member_api.urls')),
    
    # path('api/v1/reports/', include('reports.urls')),

    #html pages rendering for admin and page users 
    path("",views_admin.signin, name="signin"),
    path("terms-and-conditions/", views_admin.terms_and_conditions, name="terms-and-conditions"),
    path("privacy-policy/", views_admin.privacy_policy, name="privacy-policy"),

]



if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
    urlpatterns += static(settings.STATIC_URL, document_root=settings.STATIC_ROOT)