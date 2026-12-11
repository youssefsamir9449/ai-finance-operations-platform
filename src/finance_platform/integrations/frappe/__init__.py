"""One Frappe Site over its REST API: the shared transport CRM and ERPNext both use."""

from finance_platform.integrations.frappe.client import API_VERSIONS, FrappeClient

__all__ = ["API_VERSIONS", "FrappeClient"]
