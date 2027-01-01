"""任务的页面截图（T-089）：全量测试通过后收进 auto-runs/<项目>/<任务>/shots/，审查页对照改动前后。只供人参考，不影响能不能提交。

- 图片来自项目的 runtime/shots/（tests/test_shots.py 写的）。nexus/auto/checks.py 在测试前调用 existing()、通过后调用 collect()，只收这次测试
  新生成的；收了哪些记在 tests.json 里，和评审清单绑定，打回之后留下的旧图不会冒充新图。
- 有独立目录的任务（T-105）从它自己的目录收；没有新图时留着上一轮的并写明：内容提交进任务分支后，页面相对 HEAD 没有改动，测试不再截图。
- 测试代码由 agent 编写，那个目录里的东西都不可信：文件名、大小、类型逐个核对，不跟随链接。
- 两个接口只读，任务号和文件名都按格式校验，拼不出 shots 目录以外的路径。图片跟着任务目录一起被「清理日志」删除。"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import Response

from nexus import db

SOURCE, PAGES, DIR = "runtime/shots", "nexus/static/", "shots"  # 测试把图写在哪；改了哪里才会截图；任务目录里放图片的子目录
TASK, NAME = re.compile(r"(?:T-)?[0-9]{1,9}"), re.compile(r"[a-z]{1,30}(?:-[a-z]{1,30})?-[0-9]{3,4}\.png")  # 页面[-主题]-宽度.png
MAX_BYTES, MAX_FILES = 3 * 1024 * 1024, 24
NO_TESTS = "这个项目没有配置全量测试，不会自动截图"
HEAD, TAIL = b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR", b"\0\0\0\0IEND\xaeB`\x82"


def existing(project: Path) -> dict[str, tuple] | None:
    """runtime/shots/ 里现有的文件，用来分辨新旧。没有这个目录、它自己或上一级是链接，都当作空的；读不了返回 None。"""
    folder = Path(project) / SOURCE
    try:
        if any(p.is_symlink() or p.is_junction() for p in (folder.parent, folder)) or not folder.is_dir():
            return {}
        return {p.name: ((s := p.lstat()).st_mtime_ns, s.st_size, s.st_ino) for p in folder.iterdir()}
    except OSError:
        return None


def _png(path: Path) -> bytes | None:
    """图片内容。不是普通文件、是链接、太大、不是完整的 PNG、读不了，都返回 None。"""
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink > 1 or info.st_size > MAX_BYTES:
            return None
        with os.fdopen(os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)), "rb") as f:
            data = f.read(MAX_BYTES + 1) if os.path.samestat(info, os.fstat(f.fileno())) else b""  # 检查之后被换掉的不读
    except OSError:
        return None
    return data if len(data) <= MAX_BYTES and data.startswith(HEAD) and data.endswith(TAIL) else None


def collect(project: Path, before: dict[str, tuple] | None, dest: Path, keep: bool = False) -> dict:
    """把测试新生成的图片复制到 dest（先清空上一次的；keep：收到新图才清空），返回 {"files": 收了哪些, "note": 有没收的或出错时的说明}。不抛异常。"""
    files, skipped, note = [], [], ""
    try:
        if not keep and os.path.lexists(dest):
            shutil.rmtree(dest)
        if before is None or (now := existing(project)) is None:
            raise OSError(f"读不了 {SOURCE}/，分不清哪些是新图")
        for name in sorted(n for n in now if before.get(n) != now[n]):
            if not NAME.fullmatch(name) or len(files) >= MAX_FILES or (data := _png(Path(project) / SOURCE / name)) is None:
                skipped.append(name)
                continue
            if keep and not files and os.path.lexists(dest):  # 第一张新图
                shutil.rmtree(dest)
            dest.mkdir(exist_ok=True)
            (dest / name).write_bytes(data)
            files.append(name)
        if skipped:
            note = f"有 {len(skipped)} 个新文件没有收（名称不对、不是 PNG、超过 3 MB 或 {MAX_FILES} 张）：" + "、".join(skipped[:5])[:300]
    except Exception as e:  # 截图只供参考：出任何错都不能影响测试结果
        note = f"复制截图失败：{e}"
    if keep and not files and (files := sorted(p.name for p in dest.glob("*.png") if NAME.fullmatch(p.name))):
        note = "；".join(filter(None, [note, "这次测试没有生成新截图，这些是上一轮的"]))
    return {"files": files, "note": note}


def _taken(auto, task) -> tuple[Path, list[str], str]:
    """这个任务当前评审清单的截图：(目录, 图片名, 说明)。一张都没有时，说明里是原因。"""
    from nexus.auto import checks, restart, scheduler
    folder = auto.dir / db.fmt_id(task["id"]) / DIR
    if result := checks.passed(auto.db, auto.git, task):
        got = result.get("shots") or {"files": [], "note": ""}
        files = [n for n in got["files"] if NAME.fullmatch(n) and (folder / n).is_file()]
        changed = any(path.startswith(PAGES) for path in json.loads(task["approve_manifest"])["files"])
        why = "改了页面，但测试没有生成截图：可能是找不到 Edge 或 Chrome，或者浏览器启动不了" if changed else f"这次没有改页面（{PAGES}）"
        return folder, files, got["note"] or ("" if files else why)
    try:
        tests = (auto.settings if auto.enabled else scheduler.load_settings(auto.project)).tests
    except db.NexusError as e:  # 配置还没提交或者有问题：写明原因，不当作没有配置
        return folder, [], NO_TESTS if str(e) == restart.UNCONFIGURED else f"读不到全量测试的配置：{e}"
    return folder, [], "全量测试还没有通过，通过后才有截图" if tests else NO_TESTS


def _id(task_id: str) -> int:
    return db.parse_id(task_id if TASK.fullmatch(task_id) else "")  # 格式不对时由 parse_id 报错（400）


def router(auto) -> APIRouter:
    r = APIRouter()

    @r.get("/api/tasks/{task_id}/shots")
    def listing(task_id: str) -> dict:
        """before：对照用的任务，即最近一个已完成且有截图的（本任务也已完成时只看更早的）。status：changed / same / new（没有旧图）。"""
        with db._read(auto.db) as conn:
            folder, files, note = _taken(auto, task := db._task(conn, _id(task_id)))
            done = [i for i, in conn.execute("SELECT t.id FROM tasks t JOIN events e ON e.task_id = t.id WHERE t.status = 'done' "
                                             "AND e.to_status = 'done' GROUP BY t.id ORDER BY MAX(e.id) DESC")]
            done = done[done.index(task["id"]) + 1:] if task["id"] in done else done
            old = next((i for i in done if (auto.dir / db.fmt_id(i) / DIR).is_dir() and _taken(auto, db._task(conn, i))[1]), None) if files else None
        pairs = [(n, _png(folder / n), old and _png(auto.dir / db.fmt_id(old) / DIR / n)) for n in files]
        return {"before": old and db.fmt_id(old), "note": note,
                "shots": [{"name": n, "status": "new" if not b else "same" if a == b else "changed"} for n, a, b in pairs]}

    @r.get("/api/tasks/{task_id}/shots/{name}")
    def image(task_id: str, name: str) -> Response:
        path = auto.dir / db.fmt_id(_id(task_id)) / DIR / name
        if not NAME.fullmatch(name) or (data := _png(path)) is None:
            raise HTTPException(404, "没有这张截图")
        return Response(data, media_type="image/png", headers={
            "X-Content-Type-Options": "nosniff", "Content-Security-Policy": "default-src 'none'", "Cache-Control": "no-store"})

    return r
