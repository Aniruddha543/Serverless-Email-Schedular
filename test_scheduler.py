"""End-to-end tests against mocked AWS services (moto). No AWS account needed."""
import json
import os
import sys
from datetime import timedelta
from pathlib import Path

import boto3
import pytest
from moto import mock_aws

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import api  # noqa: E402
import common  # noqa: E402
import sender  # noqa: E402

REGION = "us-east-1"
GROUP = "test-emails"


@pytest.fixture(autouse=True)
def aws(monkeypatch):
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("TABLE_NAME", "emails")
    monkeypatch.setenv("SCHEDULE_GROUP", GROUP)
    monkeypatch.setenv("SENDER_FUNCTION_ARN", f"arn:aws:lambda:{REGION}:123456789012:function:sender")
    monkeypatch.setenv("SCHEDULER_ROLE_ARN", "arn:aws:iam::123456789012:role/scheduler")
    monkeypatch.setenv("DRY_RUN", "true")
    with mock_aws():
        common.reset_clients()
        boto3.client("dynamodb").create_table(
            TableName="emails",
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        boto3.client("scheduler").create_schedule_group(Name=GROUP)
        yield
        common.reset_clients()


def call(route, body=None, path_id=None, query=None):
    event = {"routeKey": route, "body": json.dumps(body) if body is not None else None,
             "pathParameters": {"id": path_id} if path_id else None,
             "queryStringParameters": query}
    res = api.handler(event, None)
    is_json = res["headers"]["Content-Type"] == "application/json"
    return res["statusCode"], (json.loads(res["body"]) if is_json else res["body"])


def future(minutes=5):
    return common.to_iso(common.utc_now() + timedelta(minutes=minutes))


def new_email(**overrides):
    payload = {"to": "jane@example.com", "subject": "Hi", "body": "Hello", "sendAt": future()}
    payload.update(overrides)
    return call("POST /emails", payload)


def test_create_stores_item_and_one_time_schedule():
    status, item = new_email()
    assert status == 201
    assert item["status"] == "SCHEDULED"

    schedule = boto3.client("scheduler").get_schedule(Name=f"email-{item['id']}", GroupName=GROUP)
    assert schedule["ScheduleExpression"].startswith("at(")
    assert json.loads(schedule["Target"]["Input"]) == {"id": item["id"]}

    status, fetched = call("GET /emails/{id}", path_id=item["id"])
    assert status == 200 and fetched["to"] == "jane@example.com"


@pytest.mark.parametrize("override, fragment", [
    ({"to": "not-an-email"}, "'to'"),
    ({"subject": ""}, "'subject'"),
    ({"sendAt": "yesterday"}, "ISO-8601"),
    ({"sendAt": common.to_iso(common.utc_now() - timedelta(minutes=1))}, "future"),
    ({"sendAt": common.to_iso(common.utc_now() + timedelta(days=400))}, "one year"),
])
def test_validation_errors(override, fragment):
    status, body = new_email(**override)
    assert status == 400
    assert fragment in body["error"]


def test_invalid_json_is_rejected():
    res = api.handler({"routeKey": "POST /emails", "body": "{oops"}, None)
    assert res["statusCode"] == 400


def test_list_is_sorted_by_send_time_and_filterable():
    new_email(subject="later", sendAt=future(30))
    new_email(subject="sooner", sendAt=future(10))
    status, body = call("GET /emails")
    assert status == 200
    assert [i["subject"] for i in body["items"]] == ["sooner", "later"]
    _, filtered = call("GET /emails", query={"status": "sent"})
    assert filtered["count"] == 0


def test_sender_marks_sent_and_is_idempotent():
    _, item = new_email()
    assert sender.handler({"id": item["id"]}, None)["result"] == "sent"
    assert sender.handler({"id": item["id"]}, None)["result"] == "skipped"  # duplicate fire
    _, fetched = call("GET /emails/{id}", path_id=item["id"])
    assert fetched["status"] == "SENT"
    assert fetched["dryRun"] is True


def test_sender_uses_ses_when_not_dry_run(monkeypatch):
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.setenv("SENDER_EMAIL", "noreply@example.com")
    boto3.client("ses").verify_email_identity(EmailAddress="noreply@example.com")
    _, item = new_email()
    result = sender.handler({"id": item["id"]}, None)
    assert result["result"] == "sent"
    assert not result["messageId"].startswith("dry-run")
    assert boto3.client("ses").get_send_quota()["SentLast24Hours"] == 1


def test_sender_records_ses_failure(monkeypatch):
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.setenv("SENDER_EMAIL", "unverified@example.com")  # not verified -> SES rejects
    _, item = new_email()
    assert sender.handler({"id": item["id"]}, None)["result"] == "failed"
    _, fetched = call("GET /emails/{id}", path_id=item["id"])
    assert fetched["status"] == "FAILED" and fetched["error"]


def test_cancel_removes_schedule_and_blocks_sending():
    _, item = new_email()
    status, cancelled = call("DELETE /emails/{id}", path_id=item["id"])
    assert status == 200 and cancelled["status"] == "CANCELLED"
    with pytest.raises(Exception):
        boto3.client("scheduler").get_schedule(Name=f"email-{item['id']}", GroupName=GROUP)
    assert sender.handler({"id": item["id"]}, None)["result"] == "skipped"
    status, _ = call("DELETE /emails/{id}", path_id=item["id"])
    assert status == 409


def test_unknown_ids_and_routes():
    assert call("GET /emails/{id}", path_id="nope")[0] == 404
    assert call("DELETE /emails/{id}", path_id="nope")[0] == 404
    assert call("PATCH /emails")[0] == 404
    assert sender.handler({"id": "nope"}, None)["result"] == "skipped"


def test_index_page_and_health():
    status, html = call("GET /")
    assert status == 200 and "Serverless Email Scheduler" in html
    status, body = call("GET /health")
    assert status == 200 and body["ok"] is True
