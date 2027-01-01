"""有任务目录的任务「提交并完成」（T-106，SPEC 第 5、6 节，docs/design/github-flow.md 3.1）。

依次：① 在任务目录提交并核对清单（nexus/commit.py）；② 记为就绪提交；③ 在主目录合并；④ 核对合并结果；⑤ 标记完成；⑥ 清理任务目录和任务分支。
做到哪一步都从任务库和 git 里看得出来，再点一次从断的地方接着做，不重复提交、不重复合并。没有任务目录的任务原样交给 commit.py 和 db.py。
第四个执行 git 写操作的模块，只在主目录执行这两种（CONFIRMED.md G4 裁定），保留提交钩子：
  merge --no-ff -m <说明> <就绪提交>、merge --abort（只撤回自己刚才没做完的合并）
不切换分支、不改历史、不回滚已经完成的合并。只有人在看板上点按钮才会调用；MCP 工具里没有这个功能。
"""

from __future__ import annotations

import contextlib
import sqlite3
from pathlib import Path
from typing import Any

from nexus import commit, db, flow, integrity, worktree
from nexus.db import NexusError
from nexus.gitops import Git

TIMEOUT = 600  # 合并要检出文件、运行钩子，大仓库可能很慢
AGAIN = "处理好以后再点一次「提交并完成」，会从这里接着做，不会重复提交。"


def preview(dbp: Path, git: Git, task_id: Any) -> dict:
    """提交确认框（只读）。和下面几个看板入口一样，git 指向主目录。有任务目录时另有 committed（内容已经提交过，只剩合并）、merge（目标分支、
    现在不能合并的原因）和 confirm_tests（没有可用的测试结果，不勾选「我已跑过全量测试」就会被拒绝）。sync 由 nexus/sync.py 的 preview 加上。"""
    out = commit.preview(dbp, worktree.git_for(dbp, git, task_id), task_id)
    if row := worktree.record(dbp, task_id):
        ready = _tip(git, row)
        merged = out["committed"] and _find(git, row, ready)
        out["merge"] = {"target": row["target"], "problems": [] if merged else _blockers(git, row, ready)}
        out["confirm_tests"] = not out["tests"] and (not out["committed"] or db.must_test(dbp, task_id))
    return out


def commit_done(dbp: Path, git: Git, task_id: Any, message: Any, tests_confirmed: Any, check=lambda: None) -> dict:
    """「提交并完成」。check 和 commit.commit 的相同，只有专用密钥的合并才传（T-136）。"""
    if not worktree.record(dbp, task_id):
        return commit.commit(dbp, git, task_id, message, tests_confirmed, check)
    return _run(dbp, git, task_id, lambda at: commit.write(dbp, at, task_id, message, tests_confirmed), confirmed=tests_confirmed, check=check)


def done(dbp: Path, git: Git, task_id: Any, force: bool = False, tests_confirmed: Any = False, check=None) -> dict:
    """「完成」：人自己在任务目录里提交过时用，不再提交。force：核对不一致时人确认「仍然完成」，不能代替测试（见 _untested）。check 同上。"""
    if not worktree.record(dbp, task_id):
        if check is None:
            return db.mark_done(dbp, git, task_id, force=force)
        with commit.locked():
            return db.mark_done(dbp, git, task_id, accept=check())
    out = _run(dbp, git, task_id, None, force, tests_confirmed, check or (lambda: None))
    return {**out["task"], "clean": out["clean"]}


def clean(dbp: Path, git: Git, task_id: Any) -> dict:
    """清理已完成任务的目录和分支。出什么错都不影响任务完成，标为「待清理」，可以重试；没清掉之前 task_git 记录一直在。"""
    task = db.task_detail(dbp, task_id)["task"]
    if task["status"] != "done" or not worktree.record(dbp, task_id):
        raise NexusError(f"{db.fmt_id(task['id'])} 没有要清理的任务目录（只清理已完成的任务），什么都没做。")
    try:
        out = worktree.clean_task(dbp, git, task_id)
    except (NexusError, OSError, sqlite3.Error) as e:
        out = {"status": "待清理", "reason": str(e), "branch_kept": None}
    return {**out, "status": "待清理", "reason": out["branch_kept"]} if out["branch_kept"] else out


def steps(dbp: Path, git: Git, tasks: list[dict]) -> dict[int, dict]:
    """看板用（只读）：有任务目录的任务做到哪一步了，{任务: {"merge": {"step", "text"}}}。还没提交的、读不到的不列。"""
    with db._read(dbp) as conn:
        rows = {r["task_id"]: dict(r) for r in conn.execute("SELECT * FROM task_git")}
    out = {}
    for t in (t for t in tasks if t["id"] in rows):
        row, step, text = rows[t["id"]], "", ""
        if t["status"] == "done":
            step, text = "clean", f"已完成，待清理：任务目录 {row['worktree']}，分支 {row['branch']}"
        elif t["status"] == "approve" and (m := commit._manifest(t)):
            with contextlib.suppress(NexusError, OSError):
                tip = _tip(git, row)
                synced = row["ready_commit"] is None and tip != row["sync_commit"]  # 同步以后就绪提交是空的（T-112）
                if tip != m["head"] or not m["files"] and (tip == row["ready_commit"] or synced):
                    step, text = "committed", f"已提交到任务分支 {row['branch']}（{tip[:12]}），还没有合并到 {row['target']}"
                    if merged := _find(git, row, tip):
                        step, text = "merged", f"已合并到 {row['target']}（{merged[:12]}），还没有标记完成"
        if step:
            out[t["id"]] = {"merge": {"step": step, "text": text}}
    return out


def _run(dbp: Path, git: Git, task_id: Any, write, force: bool = False, confirmed: Any = False, check=lambda: None) -> dict:
    with commit.locked():  # 清理自己会取这把锁
        accept = check()
        task, row = db.task_detail(dbp, task_id)["task"], worktree.record(dbp, task_id)
        ready = row and row["ready_commit"]
        if row and task["status"] != "done":  # 已完成的（上次在清理之前断了）直接去清理
            db._require(task, "approve", doing="提交、合并或标记完成")
            at = worktree.git_for(dbp, git, task_id)
            ready = _ready(dbp, at, task, row, write, force)
            merged = _merge(git, row, ready, task, [] if confirmed is True else _untested(dbp, at, task))
            task = db.mark_done(dbp, at, task["id"], force=True, merged=merged, accept=accept)  # 不一致的在 _ready 里已经由人确认过，这里只是记下来
    return {"task": task, "commit": ready, "merge": task["done_commit"], "clean": clean(dbp, git, task_id)}


def _ready(dbp: Path, at: Git, task: dict, row: dict, write, force: bool) -> str:
    """评审过的内容都在任务分支上并且核对过，返回就绪提交。write：还没提交时用它提交，None 表示只认已经提交的。"""
    key, m = db.fmt_id(task["id"]), commit._manifest(task)
    md = commit._task_md(at, key)[0]
    if not (m and commit.committed(at, m, md)):
        if write:
            write(at)
        elif m or at.dirty():
            raise NexusError(f"{key} 评审通过的内容还没有全部提交到任务分支 {at.branch}；请点「提交并完成」，"
                             f"或者在任务目录 {at.project} 里自己提交以后再点「完成」。")
    if commit.loose(at, md):
        raise NexusError(f"{key} 的任务文档 {md} 还没有提交；请在任务目录 {at.project} 里把它也提交，再点一次。")
    head = at.head()
    if head != row["ready_commit"]:
        bad = integrity.verify(at, task["approve_manifest"], head)
        if bad and not force:
            raise integrity.Mismatch(f"{key} 任务分支上的提交和评审通过时不一致（{len(bad)} 处），还没有合并；"
                                     "请核对后再决定是否「仍然完成（记为未核对）」。", bad)
        db.set_task_git(dbp, task["id"], head)
    return head


def _untested(dbp: Path, at: Git, task: dict) -> list[str]:
    """同步后要重测、或者重新评审过的任务（T-112），没有对应现在这份清单的全量测试通过结果时的原因。没同步过的任务不查，照旧。"""
    if not db.must_test(dbp, task["id"]) or commit._check(dbp, at, task["id"])[4]:
        return []
    return ["同步目标分支以后，现在的内容还没有全量测试通过的结果：请等自动测试通过，或者点「运行全量测试」；自己跑过的要勾选「我已跑过全量测试」"]


def _tip(main: Git, row: dict) -> str:
    return main._text("rev-parse", "--verify", f"refs/heads/{row['branch']}").strip()


def _find(main: Git, row: dict, ready: str) -> str | None:
    """目标分支上已经做好的那次合并：两个父提交正好是同步点和就绪提交。没有东西可合并时就是同步点本身。"""
    if ready == (sync := row["sync_commit"]):
        return sync
    lines = main._text("rev-list", "--first-parent", "--parents", f"{sync}..refs/heads/{row['target']}").splitlines()
    return next((c[0] for c in map(str.split, lines) if c[1:] == [sync, ready]), None)


def _merging(main: Git) -> str:
    """主目录正在合并哪个提交，没有在合并时为空。"""
    path = Path(main._text("rev-parse", "--path-format=absolute", "--git-path", "MERGE_HEAD").strip())
    return path.read_text(encoding="utf-8").strip() if path.exists() else ""


def _blockers(main: Git, row: dict, ready: str) -> list[str]:
    """现在不能合并的原因和处理办法，空列表才可以合并。目标分支放在最后看，离合并越近越好，但写在最前面。"""
    target, sync, out = row["target"], row["sync_commit"], []
    if doing := _merging(main):
        out.append("主目录里有一次没做完的合并" + ("，是这个任务上次中断的：请在主目录运行 git merge --abort" if doing == ready
                                      else "：请先完成它（git commit）或放弃它（git merge --abort）"))
    else:  # .nexus/ 下未跟踪的不算（看板自己会生成 chat.toml 等），真要覆盖它们时 git 会拒绝；已跟踪的改动都算
        changed = integrity._split(main._run("status", "--porcelain=v1", "-z", "--untracked-files=all", "--no-renames"))
        if changed := [e[3:] for e in changed if not e.startswith("?? .nexus/")]:
            out.append(f"主目录有未提交的改动，请先提交或移走：{commit._names(changed)}")
    hit, added = [], integrity._split(main._run("diff", "--name-only", "-z", "--no-renames", "--diff-filter=A", sync, ready))
    for i in range(0, len(added), integrity.CHUNK):  # 被忽略的同名文件 git status 不显示，合并时 git 会直接覆盖
        paths = [f":(literal){rel}" for rel in added[i:i + integrity.CHUNK]]
        hit += integrity._split(main._run("ls-files", "--others", "--ignored", "--exclude-standard", "-z", "--", *paths))
    if hit:
        out.append(f"主目录里有被忽略的同名文件，合并会覆盖它们，请先移走：{commit._names(hit)}")
    try:
        if (now := flow.target_commit(main, target)) != sync:
            out.insert(0, f"目标分支 {target} 现在是 {now[:12]}，不是这个任务的同步点 {sync[:12]}（多半是任务开始或上次同步以后又有了新提交）："
                          f"请先「同步」，把 {target} 的新提交合进任务分支，再按结论重新测试或重新评审")
    except NexusError as e:
        out.insert(0, str(e).rstrip("。"))
    return out


def _merge(main: Git, row: dict, ready: str, task: dict, untested: list[str]) -> str:
    """把就绪提交合并到目标分支（已经合并过就不再合并），核对后返回合并提交。untested：还没有测试结果的原因，已经合并过的也要拒绝。"""
    key, target, sync = db.fmt_id(task["id"]), row["target"], row["sync_commit"]
    found = _find(main, row, ready)
    if why := untested if found else _blockers(main, row, ready) + untested:
        raise NexusError(f"{key} 的内容已经提交到任务分支 {row['branch']}（{ready[:12]}），{'还没有标记完成' if found else f'还没有合并到 {target}'}：\n· "
                         + "\n· ".join(why) + f"\n{AGAIN}")
    if not found:
        title, error = " ".join(str(task["title"]).replace("\0", "").split())[:200], ""
        try:
            commit._git(main, ["merge", "--no-ff", "-m", f"merge: {title} ({key})", ready], TIMEOUT)
        except NexusError as e:
            error = f"git 输出：\n{e}"
        if not (found := _find(main, row, ready)):  # 超时但其实已经合并好的，照常往下做
            raise NexusError(f"{key} 没有合并到 {target}，任务状态不变，任务分支上的提交 {ready[:12]} 还在。"
                             f"{_undo(main, target, sync, ready)}{AGAIN}{error}")
    if len(set(main._text("rev-parse", f"{found}^{{tree}}", f"{ready}^{{tree}}").split())) != 1:
        files = integrity._split(main._run("diff", "--name-only", "-z", "--no-renames", ready, found))
        raise NexusError(f"{key} 已经合并到 {target}（{found[:12]}），但合并结果和就绪提交 {ready[:12]} 的内容不同：{commit._names(files)}。"
                         f"没有回滚，也没有标记完成，请人工核对（多半是合并时的钩子改了文件）。要重新合并，请先在主目录用 "
                         f"git reset --keep {sync[:12]} 退回同步点。{AGAIN}")
    return found


def _undo(main: Git, target: str, sync: str, ready: str) -> str:
    """合并没有做成之后的收尾：只撤回自己这次没做完的合并。返回主目录现在的情况。"""
    if _merging(main) == ready:
        try:
            commit._git(main, ["merge", "--abort"], TIMEOUT)
            return "已撤回没做完的合并，主目录恢复原样。"
        except NexusError as e:
            return f"撤回没做完的合并也失败了，请在主目录运行 git merge --abort（{e}）。"
    now = main._text("rev-parse", "--verify", f"refs/heads/{target}").strip()
    return "" if now == sync else f"{target} 变成了 {now[:12]}，它的父提交不是同步点和就绪提交；没有回滚，请人工检查。"
