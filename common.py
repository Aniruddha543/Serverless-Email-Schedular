"""Shared helpers for the API and sender Lambda functions."""
import json
import os
from datetime import datetime, timezone
from decimal import Decimal

import boto3

_clients = {}


def client(name):
    """Create boto3 clients lazily so tests and cold starts stay cheap."""
    if name not in _clients:
        _clients[name] = boto3.client(name)
    return _clients[name]


def table():
    if "table" not in _clients:
        _clients["table"] = boto3.resource("dynamodb").Table(os.environ["TABLE_NAME"])
    return _clients["table"]


def reset_clients():
    """Used by tests to drop cached clients between mocked AWS sessions."""
    _clients.clear()


def utc_now():
    return datetime.now(timezone.utc)


def to_iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(value):
    """Parse an ISO-8601 timestamp; naive values are treated as UTC."""
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _default(o):
    if isinstance(o, Decimal):
        return int(o) if o == o.to_integral_value() else float(o)
    raise TypeError(f"Not serializable: {type(o)}")


def response(status, body=None, content_type="application/json"):
    if content_type == "application/json":
        payload = json.dumps(body if body is not None else {}, default=_default)
    else:
        payload = body
    return {
        "statusCode": status,
        "headers": {"Content-Type": content_type},
        "body": payload,
    }
