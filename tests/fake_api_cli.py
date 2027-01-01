"""T-141 假程序：代替 claude、codex。用法：fake_api_cli.py <目录> <名字> <参数…>。

<目录>/plan.json 是 {名字: {参数: [退出码, 标准输出, 标准错误]}}；没有列出的参数用 "run" 那一项。输出里的 {KEY} 换成环境变量里的密钥，
{ESCAPED} 换成它的另一种 JSON 写法（每个字符都写成 \\uXXXX）。第 4 项写 "slow" 时，输出以后一直不结束。
每次调用的参数、环境变量、当前目录、目录里的文件和标准输入记到 <目录>/<名字>.log，一行一条 JSON。
参数里有 ping 时（核对认不认放密钥的变量，接口换成了本机的假接口），不看上面那些，往那个地址发一次请求再以 1 退出；plan.json 的 "auth" 是带的 Authorization，null 是不带，false 是不发请求。"""

import http.client
import json
import os
import sys
import time
from pathlib import Path

home, name, args = Path(sys.argv[1]), sys.argv[2], sys.argv[3:]
env = {k.upper(): v for k, v in os.environ.items()}
codex_home = env.get("CODEX_HOME")
with open(home / f"{name}.log", "a", encoding="utf-8") as f:
    f.write(json.dumps({"args": args, "env": env, "cwd": os.getcwd(), "files": os.listdir(), "stdin": sys.stdin.buffer.read().decode("utf-8"),
                        "codex_home": os.listdir(codex_home) if codex_home else None}) + "\n")
plan = json.loads((home / "plan.json").read_text(encoding="utf-8"))[name]
key = next(filter(None, map(env.get, ("ANTHROPIC_API_KEY", "CODEX_API_KEY", "ANTHROPIC_AUTH_TOKEN", "NEXUS_COMPAT_KEY"))), "no-key")
if "ping" in args:
    url = next(a.partition("=")[2] for a in args if ".base_url=" in a)
    if plan["auth"] is False:
        sys.exit(1)
    host, _, path = url.removeprefix("http://").partition("/")
    link = http.client.HTTPConnection(host, timeout=20)
    link.request("POST", f"/{path}/responses", b"{}", {"Authorization": plan["auth"].replace("{KEY}", key)} if plan["auth"] else {})
    sys.exit(1 if link.getresponse().status == 401 else 3)
code, out, err, *slow = plan.get(" ".join(args)) or plan["run"]
for stream, text in ((sys.stdout, out), (sys.stderr, err)):
    stream.buffer.write(text.replace("{KEY}", key).replace("{ESCAPED}", "".join(f"\\u{ord(c):04x}" for c in key)).encode())
    stream.buffer.flush()
if slow:
    time.sleep(120)
sys.exit(code)
