# Serverless Email Scheduler on AWS

Schedule an email for any future time from a small web UI or REST API. Each email gets its own **one-time Amazon EventBridge Scheduler** schedule, so there is no cron job, no polling and no server to keep running. The whole stack is serverless and fits in the AWS Free Tier for demo use.

## Architecture

```
 Browser / curl
      │  HTTPS
      ▼
 Amazon API Gateway (HTTP API)
      │
      ▼
 ApiFunction (AWS Lambda, Python 3.12)
      ├── put / read / cancel ──► Amazon DynamoDB  (EmailsTable)
      └── create one-time schedule ──► Amazon EventBridge Scheduler
                                              │  at(sendAt)
                                              ▼
                                   SenderFunction (AWS Lambda)
                                      ├── claim SCHEDULED → SENDING (conditional write)
                                      ├── Amazon SES SendEmail  (or log only in dry-run)
                                      └── mark SENT / FAILED in DynamoDB
```

| AWS service | Role |
|---|---|
| API Gateway HTTP API | Public HTTPS endpoint, CORS, throttling |
| Lambda (2 functions) | `api.py` serves the UI and REST API; `sender.py` sends one email |
| DynamoDB | Stores each email and its status (on-demand billing, point-in-time recovery) |
| EventBridge Scheduler | One `at()` schedule per email, auto-deleted after it fires, 3 retries |
| SES | Delivers the email (optional; dry-run mode works without it) |
| IAM | Least-privilege roles; Scheduler may only invoke the sender function |
| CloudWatch / X-Ray | Logs and tracing for both functions |
| AWS SAM / CloudFormation | Entire stack defined in `template.yaml` |

### Design points

- **Exactly-once sending:** the sender claims an email with a conditional DynamoDB update (`SCHEDULED → SENDING`). A retried or duplicate invocation finds the email in another state and skips it.
- **Cancel safely:** `DELETE /emails/{id}` marks the email `CANCELLED` first, then deletes its schedule. Even if the schedule has already fired, the sender will not send a cancelled email.
- **Clean up after itself:** schedules use `ActionAfterCompletion: DELETE`.
- **Validation:** valid recipient, subject ≤ 200 chars, body ≤ 10,000 chars, send time 60 seconds to 1 year ahead.

## REST API

| Method | Path | Description |
|---|---|---|
| GET | `/` | Web UI |
| GET | `/health` | Health check |
| POST | `/emails` | Schedule an email: `{"to","subject","body","sendAt"}` (`sendAt` is ISO-8601) |
| GET | `/emails?status=SCHEDULED` | List emails sorted by send time, optional status filter |
| GET | `/emails/{id}` | Get one email |
| DELETE | `/emails/{id}` | Cancel a scheduled email |

Statuses: `SCHEDULED → SENDING → SENT` or `FAILED`, or `CANCELLED`.

Example:

```bash
curl -X POST "$APP_URL/emails" -H "Content-Type: application/json" \
  -d '{"to":"you@example.com","subject":"Hello","body":"Sent by EventBridge Scheduler","sendAt":"2026-12-31T09:00:00Z"}'
```

## Run the tests (no AWS account needed)

The tests use [moto](https://github.com/getmoto/moto) to mock DynamoDB, EventBridge Scheduler and SES.

```bash
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
pytest -v
```

## Deploy to AWS

Prerequisites: an AWS account, the [AWS CLI](https://aws.amazon.com/cli/) configured (`aws configure`), and the [AWS SAM CLI](https://docs.aws.amazon.com/serverless-application-model/latest/developerguide/install-sam-cli.html).

```bash
sam build
sam deploy --guided        # first time; accept the defaults, keep DryRun=true
```

SAM prints an **AppUrl** output at the end. Open it in a browser, schedule an email 2–3 minutes ahead, and watch its status change to `SENT` (the page refreshes every 15 seconds).

### Send real email with SES

1. In the SES console, verify your sender address (and, while your account is in the SES sandbox, the recipient address too).
2. Redeploy with dry-run off:
   ```bash
   sam deploy --parameter-overrides DryRun=false SenderEmail=you@example.com
   ```

### Logs

```bash
sam logs --stack-name aws-serverless-email-scheduler --tail
```

### Remove everything

```bash
sam delete
```

## CI/CD

- `.github/workflows/ci.yml` runs the tests, `cfn-lint` and `sam validate` on every push and pull request.
- `.github/workflows/deploy.yml` deploys from GitHub Actions when run manually. It signs in to AWS with GitHub OIDC (no stored access keys). Add a repository secret `AWS_DEPLOY_ROLE_ARN` holding the ARN of an IAM role that trusts GitHub's OIDC provider for this repository.

## Project layout

```
├── template.yaml              # AWS SAM / CloudFormation stack
├── samconfig.toml             # Default deploy settings
├── src/
│   ├── api.py                 # API Lambda: routes, validation, scheduling
│   ├── sender.py              # Sender Lambda: idempotent send via SES
│   ├── common.py              # Shared helpers
│   └── static/index.html      # Web UI served by the API Lambda
├── tests/test_scheduler.py    # 14 tests with mocked AWS
├── scripts/demo.sh            # Calls the deployed API from the terminal
└── .github/workflows/         # CI and deploy pipelines
```

## Cost

On-demand DynamoDB, Lambda, HTTP API and EventBridge Scheduler all have free tiers that cover demo traffic. SES charges about $0.10 per 1,000 emails after the free tier. Run `sam delete` when you are done.
