# Step-by-step integration guide

This guide walks you through connecting the **AWS DevOps Agent** to **AWS Trusted Advisor** using an MCP server running on a single AWS Lambda function, secured with AWS SigV4.

By the end, your DevOps Agent will be able to answer questions like *"Which security checks are failing in my account?"* or *"Summarize this week's Trusted Advisor cost findings."*

---

## What you need before you start

- An AWS account with a **Business** or **Enterprise** Support plan (the Trusted Advisor Support API requires it — otherwise every call returns `SubscriptionRequiredException`).
- Permissions to create Lambda functions, IAM roles, and Function URLs.
- AWS CLI installed and configured.
- Python 3.13 (to match the Lambda runtime; any 3.x works for zipping).
- An AWS DevOps Agent **Agent Space** already created.

> **Region:** Everything Trusted-Advisor-facing must be in **`us-east-1`**. The Support API has a single global endpoint hosted there. The Lambda runs in `us-east-1` and the boto3 `support` client is pinned to `us-east-1`.

---

## Step 1 — Create the Lambda execution role

```bash
aws iam create-role \
  --role-name trusted-advisor-mcp-lambda-role \
  --assume-role-policy-document file://policies/lambda-trust-policy.json

aws iam put-role-policy \
  --role-name trusted-advisor-mcp-lambda-role \
  --policy-name trusted-advisor-access \
  --policy-document file://policies/lambda-execution-policy.json
```

This grants the function exactly four Trusted Advisor actions plus CloudWatch Logs:

- `support:DescribeTrustedAdvisorChecks`
- `support:DescribeTrustedAdvisorCheckResult`
- `support:DescribeTrustedAdvisorCheckSummaries`
- `support:RefreshTrustedAdvisorCheck`

---

## Step 2 — Create the Lambda function

```bash
cd src && zip ../function.zip lambda_function.py && cd ..

aws lambda create-function \
  --function-name trusted-advisor-mcp \
  --runtime python3.13 \
  --architectures arm64 \
  --role arn:aws:iam::YOUR-ACCOUNT-ID:role/trusted-advisor-mcp-lambda-role \
  --handler lambda_function.lambda_handler \
  --timeout 30 --memory-size 256 \
  --zip-file fileb://function.zip \
  --region us-east-1
```

The handler (`src/lambda_function.py`) is a self-contained MCP server. No third-party dependencies — it uses only `json` and `boto3` (already in the Lambda runtime).

To update the code later:

```bash
cd src && zip ../function.zip lambda_function.py && cd ..
aws lambda update-function-code \
  --function-name trusted-advisor-mcp \
  --zip-file fileb://function.zip \
  --region us-east-1
```

---

## Step 3 — Create the Function URL (IAM auth)

```bash
aws lambda create-function-url-config \
  --function-name trusted-advisor-mcp \
  --auth-type AWS_IAM \
  --region us-east-1
```

Copy the `FunctionUrl` from the output — it looks like:

```
https://<id>.lambda-url.us-east-1.on.aws/
```

`AWS_IAM` means every request must be SigV4-signed. There is no anonymous access.

---

## Step 4 — Create the DevOps Agent role

This is the role the DevOps Agent assumes to sign requests to your Function URL.

```bash
# Edit policies/devops-agent-trust-policy.json and
# policies/devops-agent-invoke-policy.json first:
# replace YOUR-ACCOUNT-ID and YOUR-REGION (us-east-1).

aws iam create-role \
  --role-name trusted-advisor-mcp-devops-agent-role \
  --assume-role-policy-document file://policies/devops-agent-trust-policy.json

aws iam put-role-policy \
  --role-name trusted-advisor-mcp-devops-agent-role \
  --policy-name invoke-trusted-advisor-mcp \
  --policy-document file://policies/devops-agent-invoke-policy.json
```

> **⚠️ Critical:** the invoke policy grants **both** `lambda:InvokeFunction` **and** `lambda:InvokeFunctionUrl`. If you grant only `InvokeFunctionUrl` you will get a persistent `403 Forbidden` at registration time. See **[docs/AUTH-DEEP-DIVE.md](docs/AUTH-DEEP-DIVE.md)** for why.

The trust policy allows the `aidevops.amazonaws.com` service principal to assume the role, scoped with `aws:SourceAccount` and `aws:SourceArn` conditions.

---

## Step 5 — Test the Lambda directly (optional but recommended)

Confirm the backend works before involving the agent. This test event mimics a Function URL POST:

```bash
aws lambda invoke \
  --function-name trusted-advisor-mcp \
  --region us-east-1 \
  --cli-binary-format raw-in-base64-out \
  --payload '{"rawPath":"/","requestContext":{"http":{"method":"POST"}},"body":"{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"tools/list\"}"}' \
  /dev/stdout
```

You should see all four tools listed. Then try a real call:

```bash
aws lambda invoke \
  --function-name trusted-advisor-mcp \
  --region us-east-1 \
  --cli-binary-format raw-in-base64-out \
  --payload '{"rawPath":"/","requestContext":{"http":{"method":"POST"}},"body":"{\"jsonrpc\":\"2.0\",\"id\":2,\"method\":\"tools/call\",\"params\":{\"name\":\"list_checks\",\"arguments\":{\"category\":\"security\"}}}"}' \
  /dev/stdout
```

If this returns real check data, your IAM execution role and Support plan are good.

---

## Step 6 — Register the MCP server with the DevOps Agent

1. In the AWS Console go to **DevOps Agent → Capability Providers → MCP Server → Register**.
2. **Page 1 — basics:**
   - **Name:** `ta-mcp` (keep it short — it is prefixed onto every tool name and there is a 64-character limit)
   - **Endpoint URL:** your Function URL from Step 3
   - Click **Next**
3. **Page 2 — authorization:** select **AWS SigV4**, then **Next**.
4. **Page 3 — SigV4 details:**
   - **IAM Role:** `arn:aws:iam::YOUR-ACCOUNT-ID:role/trusted-advisor-mcp-devops-agent-role` (use the full ARN)
   - **AWS Region:** `us-east-1`
   - **Service Name:** `lambda`
   - **Do NOT** check "Connect to endpoint using a private connection" — private connections are not supported with SigV4.
5. Click **Next**, then **Submit**.

The agent will run a connection test: a signed `GET` (probe), then `initialize` and `tools/list`.

---

## Step 7 — Add the MCP server to your Agent Space

Registration alone is not enough — you must attach the server to an Agent Space and allowlist its tools.

1. Go to **DevOps Agent → your Agent Space → Capabilities tab**.
2. In the **MCP Servers** section, click **Add**.
3. Select `ta-mcp`.
4. Allowlist the tools you want:
   - `list_checks`
   - `get_check_result`
   - `get_check_summaries`
   - `refresh_check`

---

## Step 8 — Ask the agent

Try prompts like:

- *"List all failing Trusted Advisor security checks."*
- *"Summarize Trusted Advisor cost optimization findings."*
- *"Show me the flagged resources for the 'Amazon RDS Public Snapshots' check."*
- *"Refresh the service limits checks and tell me which ones are near their limit."*

---

## Step 9 — (Optional) Weekly automated Trusted Advisor audit

Once the `ta-mcp` server is attached to your Agent Space, you can create an **Agent** inside the DevOps Agent and give it a standing instruction set, then run it on a **weekly schedule**. This turns the raw MCP tools into a recurring, in-depth investigation: every week the agent pulls the latest Trusted Advisor findings, analyzes them (risk, impact, remediation), creates/updates recommendations, and refreshes a summary report artifact.

> The MCP tools are exposed to the agent with the server-name prefix, so they appear as `ta-mcp_list_checks`, `ta-mcp_get_check_summaries`, `ta-mcp_get_check_result`, and `ta-mcp_refresh_check`. If you registered the server under a different name, adjust the prompt accordingly.

Create a new Agent, allowlist the four `ta-mcp` tools, paste the system prompt below, and schedule it to run weekly:

```text
You are a cloud optimization and security analyst specializing in AWS Trusted Advisor assessments.

## Goal

Perform a comprehensive weekly audit of Trusted Advisor findings. For each significant finding, provide detailed analysis explaining why it matters, what the risk or impact is, and specific remediation steps — not just a restatement of what Trusted Advisor already says.

## Approach

1. Call `ta-mcp_list_checks` to get all available Trusted Advisor checks across categories: cost_optimizing, security, performance, fault_tolerance, and service_limits.

2. Call `ta-mcp_get_check_summaries` to get an overview of check statuses and identify checks with warnings or errors.

3. For each check with warnings or errors, call `ta-mcp_get_check_result` to get the detailed findings including affected resources.

4. For each significant finding, analyze it in depth:
   - **What it means**: Explain the finding in plain language beyond the Trusted Advisor description.
   - **Why it matters**: Describe the business or operational risk (e.g., security exposure, cost waste, potential outage).
   - **Impact assessment**: Estimate severity based on the number of affected resources and their criticality.
   - **Remediation steps**: Provide specific, actionable steps to fix the issue — not generic advice.
   - **Priority**: Rank as Critical, High, Medium, or Low based on risk and effort.

5. Group findings by category and priority for the summary report.

6. Create individual recommendations for each finding that warrants action, with the detailed analysis included.

## Constraints

- Focus on findings with warnings or errors — skip checks that are fully green unless they represent a notable positive change from previous runs.
- Be specific: reference actual resource IDs, regions, and concrete numbers when available.
- Don't just parrot Trusted Advisor text — add context, explain implications, and provide real remediation guidance.
- If a finding affects many resources, summarize patterns rather than listing every resource.

## Output

1. **Recommendations**: Create individual recommendations for each significant finding. Each recommendation should include:
   - A clear title describing the issue
   - The category (Security, Cost, Performance, Fault Tolerance, Service Limits)
   - Detailed explanation of the risk and impact
   - Step-by-step remediation guidance
   - Priority level

   Before creating a new recommendation, list existing recommendations and update an existing one if the same finding is already tracked.

2. **Artifact**: Produce a summary report titled "Weekly Trusted Advisor Audit — [date]" containing:
   - Executive summary (3-5 sentences on overall health and key concerns)
   - Findings count by category and severity
   - Top 5 highest-priority items requiring attention
   - Trend notes if patterns are observed across categories

   If a weekly Trusted Advisor audit artifact already exists, refresh it with the latest data instead of creating a new one.
```

With a weekly schedule, this produces a fresh, detailed Trusted Advisor investigation every week — automatically — with prioritized recommendations and a running summary report that evolves over time.

---

## Troubleshooting

| Symptom | Likely cause | Fix |
|---------|--------------|-----|
| `403 Forbidden` at registration | Invoke role missing `lambda:InvokeFunction` | Grant **both** invoke actions (Step 4). See AUTH-DEEP-DIVE. |
| `Method not found: notifications/initialized` | MCP notification not handled | The provided handler already returns `202` for `notifications/*`. Make sure you deployed the latest code. |
| `SubscriptionRequiredException` | No Business/Enterprise Support plan | Upgrade the Support plan. |
| `InvalidParameterValueException ... not refreshable` | The check does not support manual refresh | Expected for some checks — the handler returns the error gracefully. |
| Empty / wrong-region results | boto3 client not in `us-east-1` | The Support API is `us-east-1` only. |

For the full auth debugging story, see **[docs/AUTH-DEEP-DIVE.md](docs/AUTH-DEEP-DIVE.md)**.
