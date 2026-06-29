# Auth Deep-Dive: the `403 Forbidden` saga (and how to actually fix it)

This document explains, in detail, why connecting the AWS DevOps Agent to a Lambda Function URL over **AWS SigV4** can fail with a persistent `403 Forbidden`, how to diagnose it rigorously, and what the real root cause turned out to be.

If you only read one section, read **[The root cause](#the-root-cause)**.

---

## TL;DR

- **Symptom:** Registering the MCP server in the DevOps Agent fails with:
  ```
  The MCP Server requires authorization to initialize, but we were not able to get
  authorized with the authentication method provided. Server responded with status 403:
  {"Message":"Forbidden. For troubleshooting Function URL authorization issues, see:
  https://docs.aws.amazon.com/lambda/latest/dg/urls-auth.html"}
  ```
- **Root cause:** The IAM role the agent assumes had only `lambda:InvokeFunctionUrl`. The DevOps Agent's invocation path also requires **`lambda:InvokeFunction`**. Missing that action produces a generic `403` that *looks* like a signing problem but is actually an **authorization deny**.
- **Fix:** Grant **both** `lambda:InvokeFunction` and `lambda:InvokeFunctionUrl` on the function ARN in the agent's invoke policy.
- **Second issue (after auth works):** the MCP client sends `notifications/initialized`. The server must answer with **HTTP 202 and an empty body** — it is a JSON-RPC *notification*, not a request, so returning a JSON-RPC error (`-32601 Method not found`) breaks initialization.

---

## Background: how Function URL IAM auth is evaluated

A Lambda Function URL with `AuthType: AWS_IAM` requires every request to be SigV4-signed. AWS evaluates the request in two independent layers:

1. **Authentication** — is the signature valid? (correct secret key, in-scope region/service, not expired, session token present for temporary credentials)
2. **Authorization** — is the signing principal allowed to perform `lambda:InvokeFunctionUrl` (and, as we learned, `lambda:InvokeFunction`) on this function?

The crucial insight is that **these two failure modes return different response bodies**, and learning to tell them apart is the whole game.

| Situation | Response body |
|-----------|---------------|
| Unsigned request | short `Forbidden` |
| **Signature invalid** (e.g. missing `x-amz-security-token` for temp creds, bad key, clock skew) | a **specific** message, e.g. `'x-amz-security-token' is named as a SignedHeader, but it does not exist in the HTTP request.` |
| **Signature valid but principal not authorized** | the **generic** `{"Message":"Forbidden. For troubleshooting Function URL authorization issues, see: .../urls-auth.html"}` |

The agent's error was the **generic** one → the request was *correctly signed*, but the signer was *not authorized*. That single observation rules out clock skew, missing session tokens, and signing bugs, and points squarely at IAM authorization.

---

## The investigation (what we actually did)

### 1. Prove the backend works at all

Signed a request to the Function URL with long-lived credentials (an admin user) using botocore's SigV4 signer:

```python
import urllib.request, botocore.session
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest

url = "https://<id>.lambda-url.us-east-1.on.aws/"
creds = botocore.session.Session().get_credentials().get_frozen_credentials()

req = AWSRequest(method="GET", url=url)
SigV4Auth(creds, "lambda", "us-east-1").add_auth(req)
r = urllib.request.Request(url, method="GET")
for k, v in req.prepare().headers.items():
    r.add_header(k, v)
print(urllib.request.urlopen(r).read())   # -> 200 {"status": "ok"}
```

**Result: 200.** So the Function URL, the function code, and IAM auth *all work* for a properly-signed, authorized principal. The problem is specific to the agent's principal.

### 2. Confirm the agent actually assumes the role

CloudTrail (`AssumeRole` events) showed the agent **successfully** assuming `trusted-advisor-mcp-devops-agent-role` via `aidevops.amazonaws.com`, session name `sigv4McpServerSession`. So the trust policy was correct and the role was being used.

### 3. Confirm the identity policy allows the action

`iam simulate-principal-policy` for `lambda:InvokeFunctionUrl` on the function ARN returned **`allowed`**. So, for `InvokeFunctionUrl`, the role was authorized.

### 4. Rule out SCPs and boundaries

The account was the **management account** of its AWS Organization, and SCPs do not apply to the management account. No permissions boundary existed on the role. So neither could be the cause.

### 5. Broaden the resource policy — still 403

We added resource-based policy statements on the function granting `InvokeFunctionUrl` to the role, then to the EC2 instance role, then to the **entire account** (`:root`). **Still 403.** This was the key clue: an account-wide grant of `InvokeFunctionUrl` did *not* fix it — so the missing permission was **not** `InvokeFunctionUrl` at all.

### 6. Prove the failure is an authorization deny (not signing)

Using `sts:GetFederationToken`, we minted **valid** credentials scoped to a policy that allowed only `s3:GetObject` (i.e. a correct signature, but no Lambda permission) and signed a request:

```python
import json, boto3, urllib.request
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.credentials import Credentials

sts = boto3.client("sts", region_name="us-east-1")
pol = {"Version":"2012-10-17","Statement":[{"Effect":"Allow","Action":"s3:GetObject","Resource":"*"}]}
fed = sts.get_federation_token(Name="noinvoke-test", Policy=json.dumps(pol))["Credentials"]
creds = Credentials(fed["AccessKeyId"], fed["SecretAccessKey"], fed["SessionToken"])

req = AWSRequest(method="GET", url=url)
SigV4Auth(creds, "lambda", "us-east-1").add_auth(req)
# ... send it ...
# -> 403 {"Message":"Forbidden. For troubleshooting Function URL authorization
#         issues, see: https://docs.aws.amazon.com/lambda/latest/dg/urls-auth.html"}
```

This produced the **exact** generic `Forbidden` the agent reported — **byte-for-byte**. Confirmed beyond doubt: the agent's request is well-signed, but its principal lacks the required Lambda permission.

### 7. Compare against a known-good reference

We compared the IAM policies against a *working* DevOps Agent → Lambda MCP integration (a Jenkins MCP server). Everything matched **except one thing**: the working invoke policy granted

```json
"Action": ["lambda:InvokeFunction", "lambda:InvokeFunctionUrl"]
```

while ours granted only `lambda:InvokeFunctionUrl`. That was the entire difference.

---

## The root cause

**The AWS DevOps Agent's invocation path requires `lambda:InvokeFunction` in addition to `lambda:InvokeFunctionUrl`.**

A *direct* HTTPS call to a Function URL needs only `lambda:InvokeFunctionUrl` (we proved this in step 1). But the DevOps Agent's MCP client evaluates/uses `lambda:InvokeFunction` as part of how it authorizes the call. Because **every** grant we had added was for `InvokeFunctionUrl` only — including the account-wide `:root` grant — none of them satisfied the missing `InvokeFunction`, so the request kept being denied with the generic `403`.

### The fix

Grant both actions in the agent's invoke policy (`policies/devops-agent-invoke-policy.json`):

```json
{
  "Effect": "Allow",
  "Action": [
    "lambda:InvokeFunction",
    "lambda:InvokeFunctionUrl"
  ],
  "Resource": "arn:aws:lambda:YOUR-REGION:YOUR-ACCOUNT-ID:function:trusted-advisor-mcp"
}
```

```bash
aws iam put-role-policy \
  --role-name trusted-advisor-mcp-devops-agent-role \
  --policy-name invoke-trusted-advisor-mcp \
  --policy-document file://policies/devops-agent-invoke-policy.json
```

Re-run the registration → the `403` is gone.

---

## The second issue: `notifications/initialized`

Once auth succeeded, registration failed at the next step with:

```
Failed to send notifications/initialized to MCP server:
{"jsonrpc": "2.0", "id": null, "error": {"code": -32601, "message": "Method not found: notifications/initialized"}}
```

`notifications/initialized` is a JSON-RPC **notification** — it has no `id` and **must not** receive a response body. The fix is to acknowledge any `notifications/*` method with **HTTP 202 and an empty body**:

```python
if rpc_method and rpc_method.startswith("notifications/"):
    return {"statusCode": 202, "headers": {"Content-Type": "application/json"}, "body": ""}
```

We also added a `ping` handler (returns an empty `result`) for completeness. Both are already in `src/lambda_function.py`.

---

## Diagnostic cheat-sheet

When a DevOps Agent ↔ Lambda Function URL SigV4 integration returns `403`:

1. **Read the response body.**
   - Specific message (mentions a header / signature / token) → **signing problem** (clock skew, missing `x-amz-security-token`, wrong region/service in the credential scope).
   - Generic `Forbidden ... urls-auth.html` → **authorization deny**. Continue below.
2. **Reproduce a known-good signed call** with admin creds (step 1 script). If it returns 200, the backend is fine and the problem is the agent's principal/permissions.
3. **Check CloudTrail `AssumeRole`** — is the agent assuming the role you configured? Any `AccessDenied`?
4. **Grant both invoke actions** (`lambda:InvokeFunction` + `lambda:InvokeFunctionUrl`). This is the most common cause.
5. **Confirm same-account evaluation** — for a same-account principal, an Allow in *either* the identity policy *or* the function's resource-based policy is sufficient.
6. **Prove deny vs signing** with the `GetFederationToken` trick (step 6) if you are still unsure.

---

## Why the generic message is so misleading

The DevOps Agent surfaces the raw `403` and suggests *"update the trust policy."* In our case the trust policy was already correct (the role was being assumed successfully — CloudTrail proved it). The actual gap was an **invoke permission**, not trust. Treat the agent's remediation hint as a starting point, not a diagnosis — verify with CloudTrail and the response-body distinction above.
