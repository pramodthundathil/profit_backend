from django.urls import path

from . import api

urlpatterns = [
    path('ping/', api.ping, name='crm-sync-ping'),
    path('lead/', api.lead_upsert, name='crm-sync-lead'),
    path('followup/', api.followup_upsert, name='crm-sync-followup'),
    path('leads/<uuid:uid>/start-trial/', api.lead_start_trial, name='crm-sync-start-trial'),
    path('leads/<uuid:uid>/detach/', api.lead_detach, name='crm-sync-detach'),
    path('leads/<uuid:uid>/convert/', api.lead_convert, name='crm-sync-convert'),
]
