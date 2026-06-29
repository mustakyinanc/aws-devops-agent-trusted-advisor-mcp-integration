# AWS DevOps Agent — Trusted Advisor MCP Integration

Connect the **AWS DevOps Agent** to **AWS Trusted Advisor** through an MCP server running on a single AWS Lambda function. This gives your agent direct visibility into Trusted Advisor checks — cost optimization, security, fault tolerance, performance, and service limits — so you can ask natural-language questions and build workflows (e.g. weekly TA reports) on top of them.

## Architecture

```
AWS DevOps Agent
      │  HTTPS request, signed with AWS SigV4 (assumes a dedicated IAM role)
      ▼
Lambda Function URL  (AuthType: AWS_IAM)
      │  invoke
      ▼
Lambda  "trusted-advisor-mcp"  (Python 3.13, arm64, us-east-1)
      │  boto3 → support API
      ▼
AWS Trusted Advisor (AWS Support API)
```

A single Lambda function. The Function URL is protected with `AWS_IAM` (SigV4 required — no anonymous access). **No API Gateway.**

> **Region matters:** The Trusted Advisor Support API is only available in `us-east-1`, so the Lambda must run there and the boto3 `support` client must target `us-east-1`.
>
> **Support plan required:** The Support API requires a **Business** or **Enterprise** Support plan. Without it you get `SubscriptionRequiredException`.

## MCP tools exposed

| Tool | Description | Required params |
|------|-------------|-----------------|
| `list_checks` | List all Trusted Advisor checks. Optional `category` filter. | none |
| `get_check_result` | Full result for a specific check, including flagged resources. | `check_id` |
| `get_check_summaries` | Summary results for one or more checks. | `check_ids` |
| `refresh_check` | Trigger a refresh for a refreshable check. | `check_id` |

Categories: `cost_optimizing`, `security`, `fault_tolerance`, `performance`, `service_limits`.

## Repository layout

```
.
├── README.md
├── step-by-step-guide.md          # Full deployment walkthrough
├── docs/
│   └── AUTH-DEEP-DIVE.md           # The auth journey + root cause (read this!)
├── src/
│   └── lambda_function.py          # MCP server — all 4 Trusted Advisor tools
├── policies/
│   ├── lambda-trust-policy.json
│   ├── lambda-execution-policy.json
│   ├── devops-agent-trust-policy.json
│   └── devops-agent-invoke-policy.json
└── .gitignore
```

## Quick start

> Replace `YOUR-ACCOUNT-ID` and `YOUR-REGION` (use `us-east-1`) in the policy files first.

```bash
# 1. Lambda execution role
aws iam create-role \
  --role-name trusted-advisor-mcp-lambda-role \
  --assume-role-policy-document file://policies/lambda-trust-policy.json
aws iam put-role-policy \
  --role-name trusted-advisor-mcp-lambda-role \
  --policy-name trusted-advisor-access \
  --policy-document file://policies/lambda-execution-policy.json

# 2. Package + deploy the function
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

# 3. Function URL with IAM auth
aws lambda create-function-url-config \
  --function-name trusted-advisor-mcp \
  --auth-type AWS_IAM \
  --region us-east-1

# 4. DevOps Agent role (assumed by the agent to sign requests)
aws iam create-role \
  --role-name trusted-advisor-mcp-devops-agent-role \
  --assume-role-policy-document file://policies/devops-agent-trust-policy.json
aws iam put-role-policy \
  --role-name trusted-advisor-mcp-devops-agent-role \
  --policy-name invoke-trusted-advisor-mcp \
  --policy-document file://policies/devops-agent-invoke-policy.json
```

Then register the MCP server in the DevOps Agent console (SigV4 auth). See **[step-by-step-guide.md](step-by-step-guide.md)** for the full walkthrough.

## ⚠️ The one thing that will bite you: auth

Getting SigV4 auth to work was the hard part. The short version:

- The DevOps Agent invoke role needs **both** `lambda:InvokeFunction` **and** `lambda:InvokeFunctionUrl`. Granting only `InvokeFunctionUrl` (the "obvious" permission for a Function URL) results in a persistent **`403 Forbidden`**.
- After auth works, the MCP client sends `notifications/initialized`; the server must answer it with **HTTP 202 and no body** (it is a JSON-RPC notification, not a request).

The full debugging story, the diagnostic method, and the root cause are documented in **[docs/AUTH-DEEP-DIVE.md](docs/AUTH-DEEP-DIVE.md)**. Read it before you open a support case.

## Optional: weekly automated Trusted Advisor audit

Beyond ad-hoc questions, you can create an **Agent** in the DevOps Agent, attach the `ta-mcp` tools, and run it on a **weekly schedule** to produce a recurring, in-depth audit automatically. Each run pulls the latest findings, analyzes risk/impact/remediation (not just a restatement of Trusted Advisor text), creates or updates recommendations, and refreshes a summary report artifact.

The tools appear to the agent with the server-name prefix: `ta-mcp_list_checks`, `ta-mcp_get_check_summaries`, `ta-mcp_get_check_result`, `ta-mcp_refresh_check`.

Use this system prompt for the agent:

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

Scheduled weekly, this gives you a detailed, evolving Trusted Advisor investigation with prioritized recommendations and a running summary report — without manual effort. See **[step-by-step-guide.md](step-by-step-guide.md)** (Step 9) for setup details.

## Security notes

- The Function URL uses `AWS_IAM` auth — every request must be SigV4-signed; there is no anonymous access.
- The Lambda execution role is least-privilege: only the four `support:*TrustedAdvisor*` read/refresh actions plus CloudWatch Logs.
- The DevOps Agent role can invoke **only** this function (resource scoped to the function ARN).
- Trusted Advisor results can be sensitive (they describe weaknesses in your account). Keep the function private and audit access via CloudTrail.

## License

MIT
