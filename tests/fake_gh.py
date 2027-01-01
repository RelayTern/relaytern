"""测试用的假 gh（GitHub 提醒，T-024）：模拟 gh api，不访问网络，也不会调用真实的 gh。

用法：python fake_gh.py api --method <方法> <接口路径> [--input -]。每次调用都在 FAKE_GH_RECORD 指定的文件里追加一行 JSON：
参数、stdin（按 JSON 解析，没有就是 null）、工作目录、环境里的 GH_PROMPT_DISABLED，以及是否带有 GitHub 令牌（布尔值：
gh 认的四个令牌变量有没有一个非空；令牌原值从不写进记录）。行为由环境变量 FAKE_GH_MODE 决定：
  ok（默认）：GET repos/<owner>/<name> 返回 {"private": true}；POST .../issues 返回 {"number": 这是第几次开 issue}；PATCH 返回 {"state": "closed"}；
  public：GET 仓库返回 {"private": false}；fail：往 stderr 写一句后以退出码 1 退出（模拟没登录、网络错误）；
  gone：PATCH 像真实 gh 那样报 HTTP 410（issue 已被人删除）。
"""

import json
import os
import sys
from pathlib import Path

TOKENS = ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")  # gh 认的令牌变量


def main() -> None:
    args = sys.argv[1:]
    raw = sys.stdin.buffer.read().decode("utf-8")
    record = Path(os.environ["FAKE_GH_RECORD"])
    prior = [json.loads(line) for line in record.read_text(encoding="utf-8").splitlines()] if record.exists() else []
    with open(record, "a", encoding="utf-8") as f:
        f.write(json.dumps({"args": args, "input": json.loads(raw) if raw else None, "cwd": os.getcwd(),
                            "prompt": os.environ.get("GH_PROMPT_DISABLED"),
                            "token": any(os.environ.get(name) for name in TOKENS)},  # 只记是否带有令牌，原值从不落盘
                           ensure_ascii=False) + "\n")
    mode, method = os.environ.get("FAKE_GH_MODE", "ok"), args[args.index("--method") + 1]
    if mode == "fail":
        print("error connecting to api.github.com: simulated", file=sys.stderr)
        sys.exit(1)
    if method == "GET":
        out = {"private": mode != "public"}
    elif method == "POST":
        out = {"number": 1 + sum("POST" in p["args"] for p in prior)}
    elif mode == "gone":
        print("gh: This issue was deleted (HTTP 410)", file=sys.stderr)
        sys.exit(1)
    else:
        out = {"state": "closed"}
    print(json.dumps(out))


if __name__ == "__main__":
    main()
