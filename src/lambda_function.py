import json
import boto3

client = boto3.client("support", region_name="us-east-1")

def lambda_handler(event, context):
    method = event.get("requestContext", {}).get("http", {}).get("method", "")

    # GET is used by the DevOps Agent as a lightweight connectivity / SSE probe.
    if method == "GET":
        return response(200, {"status": "ok"})

    if method != "POST":
        return response(405, {"error": "Method not allowed"})

    try:
        body = json.loads(event.get("body", "{}"))
    except Exception:
        return response(400, {"error": "Invalid JSON"})

    rpc_method = body.get("method")
    rpc_id = body.get("id")

    # JSON-RPC notifications (e.g. notifications/initialized) carry no id and
    # MUST NOT receive a response body. Acknowledge with 202.
    if rpc_method and rpc_method.startswith("notifications/"):
        return {"statusCode": 202, "headers": {"Content-Type": "application/json"}, "body": ""}

    if rpc_method == "ping":
        return response(200, {"jsonrpc": "2.0", "id": rpc_id, "result": {}})

    if rpc_method == "initialize":
        return response(200, {
            "jsonrpc": "2.0",
            "id": rpc_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "trusted-advisor-mcp", "version": "1.0.0"}
            }
        })

    if rpc_method == "tools/list":
        return response(200, {
            "jsonrpc": "2.0",
            "id": rpc_id,
            "result": {
                "tools": [
                    {
                        "name": "list_checks",
                        "description": "Lists all available Trusted Advisor checks. Optional category filter: cost_optimizing, security, performance, fault_tolerance, service_limits.",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "category": {"type": "string", "description": "Optional category filter"}
                            }
                        }
                    },
                    {
                        "name": "get_check_result",
                        "description": "Returns the full result for a specific Trusted Advisor check by check ID.",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "check_id": {"type": "string", "description": "Trusted Advisor check ID"}
                            },
                            "required": ["check_id"]
                        }
                    },
                    {
                        "name": "get_check_summaries",
                        "description": "Returns summary results for all checks, optionally filtered by category.",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "check_ids": {"type": "array", "items": {"type": "string"}, "description": "List of check IDs to summarize"}
                            },
                            "required": ["check_ids"]
                        }
                    },
                    {
                        "name": "refresh_check",
                        "description": "Triggers a refresh for a specific Trusted Advisor check.",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "check_id": {"type": "string", "description": "Trusted Advisor check ID to refresh"}
                            },
                            "required": ["check_id"]
                        }
                    }
                ]
            }
        })

    if rpc_method == "tools/call":
        tool = body.get("params", {}).get("name")
        args = body.get("params", {}).get("arguments", {})

        try:
            result = call_tool(tool, args)
            return response(200, {
                "jsonrpc": "2.0",
                "id": rpc_id,
                "result": {"content": [{"type": "text", "text": json.dumps(result, default=str)}]}
            })
        except Exception as e:
            return response(200, {
                "jsonrpc": "2.0",
                "id": rpc_id,
                "error": {"code": -32000, "message": str(e)}
            })

    return response(400, {
        "jsonrpc": "2.0",
        "id": rpc_id,
        "error": {"code": -32601, "message": f"Method not found: {rpc_method}"}
    })


def call_tool(tool, args):
    if tool == "list_checks":
        resp = client.describe_trusted_advisor_checks(language="en")
        checks = resp["checks"]
        if args.get("category"):
            checks = [c for c in checks if c.get("category") == args["category"]]
        return checks

    if tool == "get_check_result":
        resp = client.describe_trusted_advisor_check_result(
            checkId=args["check_id"],
            language="en"
        )
        return resp["result"]

    if tool == "get_check_summaries":
        resp = client.describe_trusted_advisor_check_summaries(
            checkIds=args["check_ids"]
        )
        return resp["summaries"]

    if tool == "refresh_check":
        resp = client.refresh_trusted_advisor_check(checkId=args["check_id"])
        return resp["status"]

    raise ValueError(f"Unknown tool: {tool}")


def response(status_code, body):
    return {
        "statusCode": status_code,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps(body)
    }
