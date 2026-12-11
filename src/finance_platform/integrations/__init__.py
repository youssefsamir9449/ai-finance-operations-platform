"""Typed HTTP adapters for the external systems.

Every adapter: a typed request and response, an explicit error taxonomy, a timeout, a retry policy
that only retries idempotent operations, and correlation headers. No adapter opens a database
connection to another system.
"""
