"""Hooks for the staging extension: no fixtures, no scheduler, nothing automatic.

Frappe 15 and Frappe 16 read app_title and app_description directly from app hooks in
`frappe.utils.change_log.get_versions()`, and both take the application version from the
app package's own `__version__` attribute (`frappe.get_attr(app + ".__version__")`), which
falls back to "0.0.1" only when the attribute is missing. The application version therefore
has one source in __init__.py.
"""

from finance_platform_staging import __version__

app_name = "finance_platform_staging"
app_title = "Finance Platform Staging"
app_description = (
    "Controlled staging deployment operations for Finance Platform integration accounts."
)
app_version = __version__
