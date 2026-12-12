"""Hooks for the staging extension: no fixtures, no scheduler, nothing automatic.

Everything this app does is an explicit whitelisted method the deployment kit calls. It installs no
DocTypes, changes no schema and runs no scheduled job, so `bench uninstall-app` leaves the Site as it
was apart from the role and permission rows the kit recorded and can restore.
"""

from finance_platform_staging import __version__

app_name = "finance_platform_staging"
app_title = "Finance Platform Staging"
app_version = __version__
