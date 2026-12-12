"""Hooks for the staging extension: no fixtures, no scheduler, nothing automatic.

Frappe 15's get_versions() reads app_title and app_description directly from app hooks.
The application version itself has one source in __init__.py.
"""

from finance_platform_staging import __version__

app_name = "finance_platform_staging"
app_title = "Finance Platform Staging"
app_description = (
    "Controlled staging deployment operations for Finance Platform integration accounts."
)
app_version = __version__
