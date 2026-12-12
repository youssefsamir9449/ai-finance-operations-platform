"""Onboarding: the one path that turns a CRM opportunity into an agency customer."""

from finance_platform.onboarding.customer_lifecycle import (
    CustomerBindingStore,
    CustomerLifecycle,
    CustomerLinkConflict,
)

__all__ = ["CustomerBindingStore", "CustomerLifecycle", "CustomerLinkConflict"]
