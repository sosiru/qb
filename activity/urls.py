from django.urls import path

from . import views

urlpatterns = [
    path("logs/", views.logs, name="activity-logs"),
    path("logs/<uuid:log_id>/", views.log_detail, name="activity-log-detail"),
    path("stats/", views.stats, name="activity-stats"),
]
