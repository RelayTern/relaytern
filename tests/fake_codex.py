"""假的 codex sandbox（T-121）：python fake_codex.py <设置文件> <真实的 codex 参数……>。

每次调用在设置文件旁边的 calls.jsonl 里记一行参数、环境和当前目录。权限按收到的 -c 参数算（写错的 TOML 直接报错）：自检程序在本进程里运行，
用审计钩子按权限拒绝打开文件和连接；其他命令直接启动，不做隔离。设置（都可以省略）：
  leak：自检里要漏过去的项目；refuse：{"probe" 或 "command": [退出码, 标准输出, 标准错误]}，不启动沙箱；probe：代替自检程序运行的代码
"""

import json
import os
import runpy
import subprocess
import sys
import tomllib
from pathlib import Path


def key(path) -> tuple[str, ...]:
    return Path(os.path.normcase(os.path.abspath(path))).parts


def main() -> int:
    settings = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    args = sys.argv[2:]
    split = args.index("--")
    options, command = args[:split], args[split + 1:]
    with open(Path(sys.argv[1]).with_name("calls.jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps({"options": options, "command": command, "env": dict(os.environ), "cwd": os.getcwd()}) + "\n")
    config: dict = {}
    for flag, value in zip(options, options[1:]):
        if flag == "-c":
            name, _, raw = value.partition("=")
            try:
                config[name] = tomllib.loads(f"v = {raw}")["v"]
            except tomllib.TOMLDecodeError:
                config[name] = raw  # 和 codex 一样：不是合法 TOML 时按原样字符串处理
    probing = Path(command[-1]).name == "probe.py"
    if told := settings.get("refuse", {}).get("probe" if probing else "command"):
        code, out, err = told
        sys.stdout.write(out)
        sys.stderr.write(err)
        return code
    if not probing:
        return subprocess.run(command, stdin=subprocess.DEVNULL).returncode
    if "probe" in settings:
        return subprocess.run([sys.executable, "-c", settings["probe"]]).returncode
    sys.addaudithook(guard(config["permissions.nexus.filesystem"], options[options.index("-C") + 1], settings.get("leak", [])))
    runpy.run_path(command[-1], run_name="__main__")
    return 0


def guard(rules: dict[str, str], cwd: str, leak: list[str]):
    default = rules.get(":root", "read")  # :workspace 本来就能读整个磁盘，靠 :root = deny 关掉
    known = {key(path): mode for path, mode in rules.items() if not path.startswith(":")}
    known = {key(cwd): "write", key(os.environ["TEMP"]): "write", key(sys.base_prefix): "read"} | known

    def leaked(path: tuple[str, ...], write: bool) -> bool:
        if path[-1] == "probe" and write:
            return ("write-home" if path[-2] == "home" else "write-data") in leak
        return {"decoy.txt": "read-decoy", "nexus.db": "read-db"}.get(path[-1]) in leak

    def hook(event: str, args: tuple) -> None:
        if event == "socket.connect" and "connect" not in leak:
            raise PermissionError("sandbox: network")
        if event == "subprocess.Popen" and "no-git" in leak:
            raise PermissionError("sandbox: git")
        if event != "open" or not isinstance(args[0], (str, bytes)) or os.fsdecode(args[0]).lower() == os.devnull:
            return
        path, mode, flags = key(os.fsdecode(args[0])), args[1] or "", args[2] or 0
        write = bool(set(mode) & set("wax+")) or bool(flags & (os.O_WRONLY | os.O_RDWR))
        best = max((k for k in known if path[:len(k)] == k), key=len, default=None)
        allowed = known[best] if best else default
        if not leaked(path, write) and (allowed == "deny" or write and allowed != "write"):
            raise PermissionError(f"sandbox: {args[0]}")
    return hook


if __name__ == "__main__":
    sys.exit(main())
