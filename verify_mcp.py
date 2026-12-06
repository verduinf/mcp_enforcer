import json
import ssl
import sys
import time
import urllib.request

URL = "https://127.0.0.1:8765/mcp"
PAYLOAD = json.dumps({
    "jsonrpc": "2.0",
    "id": 1,
    "method": "tools/list",
    "params": {},
}).encode("utf-8")


def main() -> int:
    ctx = ssl._create_unverified_context()
    deadline = time.time() + 15.0
    while time.time() < deadline:
        try:
            req = urllib.request.Request(
                URL, data=PAYLOAD, headers={"Content-Type": "application/json"}
            )
            with urllib.request.urlopen(req, context=ctx, timeout=3) as resp:
                if resp.status == 200 and "result" in json.loads(resp.read().decode("utf-8")):
                    print("[OK] Enforcer MCP Server is ONLINE on :8765 (supervised).")
                    return 0
        except Exception:
            time.sleep(1)
    print(r"[WARN] Server did not respond within 15s. Check D:\Share\mcp_enforcer_logs\ ")
    return 1


if __name__ == "__main__":
    sys.exit(main())
