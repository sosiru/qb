from django.contrib import admin
from django.http import JsonResponse
from django.urls import include, path


def healthz(request):
    """Unauthenticated liveness probe (no database). /api/v1/health/ requires auth, so probes use this."""
    return JsonResponse({"status": "ok", "service": "quickbills-backend"})


urlpatterns = [
    path("admin/", admin.site.urls),
    path("api/v1/", include("api.urls")),
    path("_activity/", include("activity.urls")),
    path("healthz", healthz, name="healthz"),
    path("healthz/", healthz),
]
