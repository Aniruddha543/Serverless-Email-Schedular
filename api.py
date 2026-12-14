"""HTTP API Lambda: create, list, read and cancel scheduled emails.

Each scheduled email is stored in DynamoDB and gets its own one-time
Amazon EventBridge Scheduler schedule that invokes the sender Lambda
at the requested time. No polling, no cron.
"""
import base64
import json
import logging
import os
import re
import uuid
from datetime import timedelta
from pathlib import Path

from botocore.exceptions import ClientError

from common import client, parse_iso, response, table, to_iso, utc_now

log = logging.getLogger()
log.setLevel(logging.INFO)

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
MIN_LEAD = timedelta(seconds=60)
MAX_LEAD = timedelta(days=365)
STATIC_INDEX = Path(__file__).parent / "static" / "index.html"


def schedule_name(email_id):
    return f"email-{email_id}"


def _body(event):
    raw = event.get("body") or "{}"
    if event.get("isBase64Encoded"):
        raw = base64.b64decode(raw).decode()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        raise ValueError("Body must be valid JSON")
    if not isinstance(data, dict):
        raise ValueError("Body must be a JSON object")
    return data


def validate(data):
    errors = []
    to = str(data.get("to", "")).strip()
    subject = str(data.get("subject", "")).strip()
    body = str(data.get("body", ""))
    send_at_raw = data.get("sendAt")

    if not EMAIL_RE.match(to):
        errors.append("'to' must be a valid email address")
    if not subject or len(subject) > 200:
        errors.append("'subject' is required (max 200 characters)")
    if len(body) > 10_000:
        errors.append("'body' must be at most 10,000 characters")

    send_at = None
    if not send_at_raw:
        errors.append("'sendAt' is required (ISO-8601, e.g. 2026-12-31T09:00:00Z)")
    else:
        try:
            send_at = parse_iso(str(send_at_raw))
        except ValueError:
            errors.append("'sendAt' must be an ISO-8601 timestamp")
    if send_at:
        now = utc_now()
        if send_at < now + MIN_LEAD:
            errors.append("'sendAt' must be at least 60 seconds in the future")
        elif send_at > now + MAX_LEAD:
            errors.append("'sendAt' must be within one year")

    if errors:
        raise ValueError("; ".join(errors))
    return {"to": to, "subject": subject, "body": body, "sendAt": send_at}


def create_email(event):
    try:
        data = validate(_body(event))
    except ValueError as exc:
        return response(400, {"error": str(exc)})

    email_id = str(uuid.uuid4())
    send_at = data["sendAt"].replace(microsecond=0)
    item = {
        "id": email_id,
        "to": data["to"],
        "subject": data["subject"],
        "body": data["body"],
        "sendAt": to_iso(send_at),
        "status": "SCHEDULED",
        "createdAt": to_iso(utc_now()),
    }
    table().put_item(Item=item)

    try:
        client("scheduler").create_schedule(
            Name=schedule_name(email_id),
            GroupName=os.environ["SCHEDULE_GROUP"],
            ScheduleExpression=f"at({send_at.strftime('%Y-%m-%dT%H:%M:%S')})",
            ScheduleExpressionTimezone="UTC",
            FlexibleTimeWindow={"Mode": "OFF"},
            ActionAfterCompletion="DELETE",
            Target={
                "Arn": os.environ["SENDER_FUNCTION_ARN"],
                "RoleArn": os.environ["SCHEDULER_ROLE_ARN"],
                "Input": json.dumps({"id": email_id}),
                "RetryPolicy": {"MaximumRetryAttempts": 3},
            },
        )
    except ClientError:
        log.exception("Could not create schedule for %s", email_id)
        table().delete_item(Key={"id": email_id})
        return response(502, {"error": "Could not create the schedule"})

    log.info("Scheduled %s for %s", email_id, item["sendAt"])
    return response(201, item)


def list_emails(event):
    params = event.get("queryStringParameters") or {}
    status = (params.get("status") or "").upper()
    items, kwargs = [], {}
    while True:
        page = table().scan(**kwargs)
        items.extend(page.get("Items", []))
        if "LastEvaluatedKey" not in page or len(items) >= 500:
            break
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]
    if status:
        items = [i for i in items if i.get("status") == status]
    items.sort(key=lambda i: i["sendAt"])
    return response(200, {"items": items, "count": len(items)})


def get_email(email_id):
    item = table().get_item(Key={"id": email_id}).get("Item")
    if not item:
        return response(404, {"error": "Email not found"})
    return response(200, item)


def cancel_email(email_id):
    try:
        table().update_item(
            Key={"id": email_id},
            UpdateExpression="SET #s = :cancelled, cancelledAt = :now",
            ConditionExpression="attribute_exists(id) AND #s = :scheduled",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={
                ":cancelled": "CANCELLED",
                ":scheduled": "SCHEDULED",
                ":now": to_iso(utc_now()),
            },
        )
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
            existing = table().get_item(Key={"id": email_id}).get("Item")
            if not existing:
                return response(404, {"error": "Email not found"})
            return response(409, {"error": f"Email is already {existing['status']}"})
        raise

    try:
        client("scheduler").delete_schedule(
            Name=schedule_name(email_id), GroupName=os.environ["SCHEDULE_GROUP"]
        )
    except ClientError as exc:
        # Already fired or deleted: the sender skips non-SCHEDULED items anyway.
        if exc.response["Error"]["Code"] != "ResourceNotFoundException":
            raise
    return get_email(email_id)


def handler(event, context):
    route = event.get("routeKey", "")
    path_params = event.get("pathParameters") or {}
    log.info("Route %s", route)
    try:
        if route == "GET /":
            return response(200, STATIC_INDEX.read_text(), "text/html; charset=utf-8")
        if route == "GET /health":
            return response(200, {"ok": True, "time": to_iso(utc_now())})
        if route == "POST /emails":
            return create_email(event)
        if route == "GET /emails":
            return list_emails(event)
        if route == "GET /emails/{id}":
            return get_email(path_params["id"])
        if route == "DELETE /emails/{id}":
            return cancel_email(path_params["id"])
        return response(404, {"error": f"No route for {route}"})
    except Exception:
        log.exception("Unhandled error")
        return response(500, {"error": "Internal server error"})
