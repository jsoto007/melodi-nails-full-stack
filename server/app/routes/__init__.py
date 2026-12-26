"""The JSON API.

Helpers live in base, media, catalog, scheduling, checkout and serializers; the
other modules hold the endpoints. Importing them registers their routes on api_bp.
"""

from . import (  # noqa: F401 - imported for their routes
    account,
    admin_appointments,
    admin_dashboard,
    admin_gallery,
    admin_pricing,
    admin_schedule,
    admin_users,
    appointments,
    auth,
    payments,
    public,
    uploads,
)
from .base import api_bp

__all__ = ["api_bp"]
