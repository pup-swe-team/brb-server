"""Core HTTP middleware utilities."""

from __future__ import annotations

from django.http import HttpRequest, HttpResponse


class ApiNoCacheMiddleware:
    """Prevent stale client/proxy caching of dynamic API and Admin Portal responses (BE-BUG-6002)."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        response = self.get_response(request)
        if request.path.startswith(("/api/", "/portal/")):
            response.setdefault(
                "Cache-Control",
                "no-store, no-cache, must-revalidate, max-age=0",
            )
            response.setdefault("Pragma", "no-cache")
        return response
