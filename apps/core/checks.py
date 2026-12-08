"""Deployment readiness checks for production security and configuration."""

from __future__ import annotations

import os
import sys

from django.conf import settings
from django.core.checks import Tags, Warning, register


@register(Tags.security, deploy=True)
def check_production_deployment_secrets(app_configs, **kwargs):
    """Warn on missing critical environment variables during production deployment checks."""
    if getattr(settings, "DEBUG", True) or "test" in sys.argv:
        return []

    warnings = []
    if not (getattr(settings, "CRON_SECRET_TOKEN", "") or "").strip():
        warnings.append(
            Warning(
                "CRON_SECRET_TOKEN is unset; scheduled job endpoints under /api/v1/jobs/ will return 503.",
                id="copup.W001",
            )
        )
    if not (getattr(settings, "IDENTITY_DOCUMENT_ENCRYPTION_KEY", "") or "").strip():
        warnings.append(
            Warning(
                "IDENTITY_DOCUMENT_ENCRYPTION_KEY is unset; identity document uploads/downloads will fail.",
                id="copup.W002",
            )
        )
    db_url = (os.getenv("DATABASE_URL") or "").strip()
    if not db_url or db_url.startswith("sqlite"):
        warnings.append(
            Warning(
                "DATABASE_URL is unset or using SQLite with DEBUG=False; configure PostgreSQL for production.",
                id="copup.W003",
            )
        )
    return warnings
