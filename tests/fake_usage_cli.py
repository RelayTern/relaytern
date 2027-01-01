"""T-066 假 CLI。只接受额度查询或固定的 Claude 测试调用。"""

import json
import sys
import time
from pathlib import Path

mode, name, *args = sys.argv[1:]
fixture = json.loads((Path(__file__).parent / "fixtures" / "quota" / f"{name}.json").read_text(encoding="utf-8"))
sample = fixture["sample"]
if mode == "fail":
    sys.exit("private error")
if mode == "slow":
    time.sleep(30)
if mode == "delay":  # T-067：单条命令较慢但不到上限（测试里按比例缩短上限）
    time.sleep(1.5)

if name == "codex":
    assert args == ["app-server"]
    init = json.loads(input())
    assert init["method"] == "initialize" and init["params"]["clientInfo"]["name"]
    print(json.dumps({"id": init["id"], "result": {}}), flush=True)
    assert json.loads(input())["method"] == "initialized"
    request = json.loads(input())
    assert request["method"] == "account/rateLimits/read" and request["id"] == sample["id"]
    print('{"method":"notice"}')
    if mode == "empty":
        sample["result"]["rateLimits"]["primary"].update(usedPercent=100, resetsAt=int(time.time()) + 600)
    print(json.dumps(sample), flush=True)
    time.sleep(30)  # app-server 不自行退出
elif name == "agy":
    if args == ["--version"]:
        print("1.5.21" if mode == "old" else fixture["version"])
    else:
        assert args == ["usage", "--json"] and mode != "old"
        if mode == "empty":
            sample["command"]["data"]["groups"][0]["buckets"][0].update(remaining_fraction=0, reset_time=None)
        print(json.dumps(sample))
else:
    assert name == "claude" and sys.stdin.read() == "T-001"
    assert "--strict-mcp-config" in args and "--mcp-config=.mcp.json" in args
    if "stream-json" in args:
        assert "--verbose" in args
        if mode == "empty":
            sample[0]["rate_limit_info"]["unifiedWindows"]["seven_day"]["utilization"] = 1
        for event in sample:
            print(json.dumps(event))
    print(json.dumps({"type": "result", "result": "ok"}))
