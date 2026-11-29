from django.contrib import admin
from django.http import JsonResponse
from django.urls import include, path


def health(request):
    """Simple root response so the backend URL isn't a 404."""
    return JsonResponse({
        "ok": True,
        "service": "NoorQuran Academy API",
        "api": "/api/",
        "content": "/api/content/",
        "admin": "/admin/",
    })


urlpatterns = [
    path("", health, name="health"),
    path("admin/", admin.site.urls),
    path("api/", include("academy.urls")),
]
