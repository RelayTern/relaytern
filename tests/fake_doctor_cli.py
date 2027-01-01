"""T-126 假程序：代替 git、claude、codex、agy。用法：fake_doctor_cli.py <目录> <名字> <参数…>。

<目录>/plan.json 是 {名字: {参数: [退出码, 标准输出, 标准错误]}}，写 "slow" 表示一直不回应。每次调用的参数记到 <目录>/<名字>.log。"""

import json
import os
import sys
import time
from pathlib import Path

home, name, args = Path(sys.argv[1]), sys.argv[2], " ".join(sys.argv[3:])
with open(home / f"{name}.log", "a", encoding="utf-8") as f:
    f.write(args + "\n")
answer = json.loads((home / "plan.json").read_text(encoding="utf-8"))[name].get(args, [99, "", "Traceback: unexpected call"])
if answer == "slow":
    (home / f"{name}.pid").write_text(str(os.getpid()), encoding="utf-8")  # 测试据此看它有没有被结束
    time.sleep(120)
code, out, err = answer
sys.stdout.buffer.write(out.encode())
sys.stderr.buffer.write(err.encode())
sys.exit(code)
