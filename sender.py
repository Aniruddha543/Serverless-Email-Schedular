"""Sender Lambda, invoked by EventBridge Scheduler at each email's send time.

It claims the email with a conditional update (SCHEDULED -> SENDING) so a
retried or duplicate invocation can never send the same email twice, then
sends it through Amazon SES (or only logs it when DRY_RUN is "true").
"""
import logging
import os

from botocore.exceptions import ClientError

from common import client, table, to_iso, utc_now

log = logging.getLogger()
log.setLevel(logging.INFO)


def _set_status(email_id, status, **extra):
    names = {"#s": "status"}
    values = {":s": status}
    sets = ["#s = :s"]
    for key, value in extra.items():
        names[f"#{key}"] = key
        values[f":{key}"] = value
        sets.append(f"#{key} = :{key}")
    table().update_item(
        Key={"id": email_id},
        UpdateExpression="SET " + ", ".join(sets),
        ExpressionAttributeNames=names,
        ExpressionAttributeValues=values,
    )


def handler(event, context):
    email_id = event.get("id")
    if not email_id:
        log.error("Event without id: %s", event)
        return {"result": "ignored"}

    try:
        claimed = table().update_item(
            Key={"id": email_id},
            UpdateExpression="SET #s = :sending",
            ConditionExpression="attribute_exists(id) AND #s = :scheduled",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={":sending": "SENDING", ":scheduled": "SCHEDULED"},
            ReturnValues="ALL_NEW",
        )["Attributes"]
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
            log.info("Skipping %s: not in SCHEDULED state", email_id)
            return {"result": "skipped"}
        raise

    dry_run = os.environ.get("DRY_RUN", "true").lower() == "true"
    try:
        if dry_run:
            log.info("[DRY RUN] would send %s to %s: %s",
                     email_id, claimed["to"], claimed["subject"])
            message_id = f"dry-run-{email_id}"
        else:
            result = client("ses").send_email(
                Source=os.environ["SENDER_EMAIL"],
                Destination={"ToAddresses": [claimed["to"]]},
                Message={
                    "Subject": {"Data": claimed["subject"], "Charset": "UTF-8"},
                    "Body": {"Text": {"Data": claimed.get("body", ""), "Charset": "UTF-8"}},
                },
            )
            message_id = result["MessageId"]
    except ClientError as exc:
        log.exception("Send failed for %s", email_id)
        _set_status(email_id, "FAILED", error=exc.response["Error"].get("Message", "send failed"),
                    failedAt=to_iso(utc_now()))
        return {"result": "failed"}

    _set_status(email_id, "SENT", sentAt=to_iso(utc_now()), messageId=message_id,
                dryRun=dry_run)
    log.info("Sent %s (message %s)", email_id, message_id)
    return {"result": "sent", "messageId": message_id}
