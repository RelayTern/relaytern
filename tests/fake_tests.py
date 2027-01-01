"""测试用的假测试命令（T-068）：python tests/fake_tests.py，由 .nexus/auto.toml 的 [tests] 调起，不运行真实的 pytest。

行为由项目根目录的 mode.txt 决定（测试把它写进 .git/info/exclude，不算改动），可以写多行：前面的行依次执行，最后一行决定结果。
  pass：3 个通过，退出码 0；fail / error：退出码 1 / 2；long：很长的失败输出，退出码 1；
  empty：退出码 5；crash：退出码 3；noname：像没装 pytest 那样退出；hang：拉起一个孙进程后睡 120 秒；
  shot <文件名> [内容]：在 runtime/shots/ 写一张 PNG，内容不同图片就不同；write <路径>：改写或新建文件；commit：改 app.py 并提交（HEAD 变了）；wait：等 go.txt 出现再继续，最多 60 秒。
每次调用在 runs.txt 追加一行，内容是工作目录和环境变量名；进程号写进 pid.txt（hang 时加上孙进程的）。这些文件也都不算改动。
"""

import json
import os
import subprocess
import sys
import time
import zlib
from pathlib import Path


def png(text: str = "", size: int = 0, shape: tuple = (1, 1), gray: int = 0) -> bytes:
    """一张纯灰色的真 PNG（宽、高是 shape）。text 写在图片的说明块里；size：用说明块补到这么多字节。"""
    def chunk(kind: bytes, data: bytes) -> bytes:
        return len(data).to_bytes(4, "big") + kind + data + zlib.crc32(kind + data).to_bytes(4, "big")
    head = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", shape[0].to_bytes(4, "big") + shape[1].to_bytes(4, "big") + bytes([8, 0, 0, 0, 0]))
    tail = chunk(b"IDAT", zlib.compress((b"\0" + bytes([gray]) * shape[0]) * shape[1])) + chunk(b"IEND", b"")
    note = b"Comment\0" + text.encode("unicode_escape")
    return head + chunk(b"tEXt", note.ljust(size - len(head) - len(tail) - 12, b" ")) + tail


def finish(code: int, *lines: str) -> None:
    print("\n".join(lines), flush=True)
    sys.exit(code)


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    with open("runs.txt", "a", encoding="utf-8") as f:
        f.write(json.dumps({"cwd": os.getcwd(), "env": sorted(os.environ), "args": sys.argv[1:]}) + "\n")
    Path("pid.txt").write_text(str(os.getpid()), encoding="utf-8")
    *steps, mode = Path("mode.txt").read_text(encoding="utf-8").split("\n")
    for step in steps:
        verb, _, arg = step.partition(" ")
        if verb == "write":
            Path(arg).parent.mkdir(parents=True, exist_ok=True)
            Path(arg).write_text("测试改的\n", encoding="utf-8")
        elif verb == "shot":
            name, _, text = arg.partition(" ")
            folder = Path("runtime/shots")
            folder.mkdir(parents=True, exist_ok=True)
            (folder / name).write_bytes(png(text))
        elif verb == "commit":
            Path("app.py").write_text("print('测试提交的')\n", encoding="utf-8")
            subprocess.run(["git", "commit", "-q", "--no-verify", "-m", "by tests", "--", "app.py"], check=True, capture_output=True, timeout=30)
        elif verb == "wait":
            deadline = time.monotonic() + 60
            while not Path("go.txt").exists():
                if time.monotonic() > deadline:
                    sys.exit("60 秒内没有等到 go.txt")
                time.sleep(0.05)
    if mode == "pass":
        finish(0, "...", "\x1b[32m===== \x1b[1m3 passed\x1b[0m, 1 skipped in 72.50s (0:01:12) =====\x1b[0m")
    if mode == "fail":
        finish(1, "ERROR    root:app.py:1 日志里的一行，不是用例名", "E  assert 'v2' == 'v3'", "=== short test summary info ===",
               "FAILED tests/test_app.py::test_version[v 3] - AssertionError: assert 'v2' == 'v3'",
               "ERROR tests/test_db.py::test_open - OSError: 打不开", "1 failed, 2 passed, 1 error in 0.40s")
    if mode == "error":
        finish(2, "=== short test summary info ===", "ERROR tests/test_bad.py - SyntaxError: invalid syntax",
               "!!! Interrupted: 1 error during collection !!!", "1 error in 0.10s")
    if mode == "long":
        finish(1, "x" * 20000, "=== short test summary info ===",
               *(f"FAILED tests/test_many.py::test_{i} - {'说明' * 200}" for i in range(50)), "末尾标记", "50 failed in 9.00s")
    if mode == "empty":
        finish(5, "no tests ran in 0.01s")
    if mode == "crash":
        finish(3, "INTERNALERROR> boom")
    if mode == "noname":
        print("python.exe: No module named pytest", file=sys.stderr)
        finish(1)
    if mode == "hang":
        print("跑到一半", flush=True)
        kid = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
        Path("pid.txt").write_text(f"{os.getpid()} {kid.pid}", encoding="utf-8")
        time.sleep(120)


if __name__ == "__main__":
    main()
