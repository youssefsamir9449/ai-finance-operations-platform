import json
import logging

from finance_platform.logging import (
    JsonFormatter,
    correlation_context,
    current_correlation_id,
    redact,
)


def test_redaction_removes_secret_keys_at_any_depth():
    payload = {
        "authorization": "Bearer abc",
        "nested": {"api_secret": "shh", "safe": 1},
        "list": [{"password": "x"}],
    }
    cleaned = redact(payload)
    assert cleaned["authorization"] == "[redacted]"
    assert cleaned["nested"]["api_secret"] == "[redacted]"
    assert cleaned["nested"]["safe"] == 1
    assert cleaned["list"][0]["password"] == "[redacted]"


def test_correlation_id_is_bound_and_reset():
    assert current_correlation_id() is None
    with correlation_context() as correlation_id:
        assert correlation_id.startswith("fin-")
        assert current_correlation_id() == correlation_id
    assert current_correlation_id() is None


def test_json_formatter_includes_correlation_and_redacts():
    formatter = JsonFormatter("finance-platform")
    record = logging.LogRecord(
        name="test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="called external system",
        args=(),
        exc_info=None,
    )
    with correlation_context("fin-abc"):
        from finance_platform.logging import CorrelationFilter

        CorrelationFilter().filter(record)
        record.token = "secret-value"
        line = formatter.format(record)
    payload = json.loads(line)
    assert payload["correlation_id"] == "fin-abc"
    assert payload["service"] == "finance-platform"
    assert payload["token"] == "[redacted]"
    assert "secret-value" not in line
