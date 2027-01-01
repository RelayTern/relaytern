"""T-145 假程序：代替 PATH 里的 git、py、python。用法：fake_installer.py <目录> <名字> <参数…>。

<目录>/plan.json 是 {名字: 值}：git 的值是退出码；py 和 python 的值是版本，例如 [3, 13]；"venv" 的值是建立 .venv 的退出码。
每次调用记到 <目录>/calls.log。建立 .venv 时真的建一个（不装 pip），之后运行的是真的 .venv\\Scripts\\python.exe。"""

import json
import sys
import venv
from pathlib import Path

home, name, args = Path(sys.argv[1]), sys.argv[2], sys.argv[3:]
plan = json.loads((home / "plan.json").read_text(encoding="utf-8"))
with open(home / "calls.log", "a", encoding="utf-8") as f:
    f.write(f"{name} {'-c' if '-c' in args else ' '.join(args)}\n")
if name == "git":
    print("git version 2.52.0.windows.1")
    sys.exit(plan["git"])
if name == "py":
    assert args.pop(0) == "-3"
version = tuple(plan[name])
if args == ["--version"]:
    print("Python " + ".".join(map(str, version)))
elif args[0] == "-c":  # install.bat 用来看版本的那一句，按假的版本真的运行
    sys.version_info = version
    exec(args[1])
elif args == ["-m", "venv", ".venv"]:
    if plan["venv"]:
        sys.exit("Error: fake venv failure")
    venv.create(".venv", with_pip=False)
else:
    sys.exit(f"unexpected call: {args}")
