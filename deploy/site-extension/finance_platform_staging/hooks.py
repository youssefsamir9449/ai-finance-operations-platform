"""Hooks for the staging extension: no fixtures, no scheduler, nothing automatic.

Everything this app does is an explicit whitelisted method the deployment kit calls. It installs no
DocTypes, changes no schema and runs no scheduled job, so removing it leaves the Site as it was.
"""

app_name = "finance_platform_staging"
app_title = "Finance Platform Staging"
app_version = "0.1.0"
