"""把目标分支的新提交合进任务分支（T-111，SPEC 第 5、6 节，docs/design/github-flow.md 1.4、3.1 到 3.3）。

rules() 是「同步规则」（T-113）：任务待领取或待评审、没有 agent 持有时用，不提交任何东西，没提交的内容原样留着，见文件末尾。

其余的只处理待人工确认、有任务目录的任务。judge() 只读：目标分支多了什么、两边各改了哪些文件、同步以后要做什么。sync() 依次：① 在任务目录提交并核对
清单（nexus/commit.py、merge._ready）；② 在任务目录合并目标提交；③ 核对两个父提交和内容；④ 在一个事务里更新同步点、清单和状态（db.synced）。
做到哪一步都从任务库和 git 里看得出来，断了再执行一次就接着做。rereview() 是「重新评审」：有冲突时人在任务目录里合并、改好并提交以后用。
第五个执行 git 写操作的模块，只在任务目录执行，启动方式和 commit.py 相同，保留提交钩子。CONFIRMED.md G5 裁定允许这三种：
  merge --no-ff -m <说明> <目标提交>、merge --abort（只撤回自己刚才没做完的合并）、merge --ff-only <目标提交>（只用于「同步规则」）
只由人在看板上触发（preview、request、rereview，T-112；rules，T-113）；MCP 工具里没有这个功能，自动流转也不调用。
"""

from __future__ import annotations

import hashlib
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path
from typing import Any

from nexus import commit, db, flow, integrity, merge, reply, worktree
from nexus.db import NexusError
from nexus.gitops import Git

NONE, KEEP, TEST, REVIEW, CHOOSE, CONFLICT = "none", "keep", "test", "review", "choose", "conflict"
TEXT = {KEEP: "原来的测试结果继续有效", TEST: db.RETEST, REVIEW: "要重新评审"}
RULES = {".nexus/confirmed.md", "spec.md", "agents.md"}  # 目标分支改了这些，由人选择要不要重新评审（比较时不区分大小写）
UNRELATED = "unrelated"  # 人的选择：和本任务无关；另一个选择就是 REVIEW
SHOWN = (".nexus", "AGENTS.md", "CLAUDE.md", "SPEC.md")  # 「同步规则」列出的规则文件，另加 auto.toml 追加的受保护路径（比较时不区分大小写）
RECORDS = ".nexus/tasks/"  # 每完成一个任务都会多一份的任务记录，不是规则


def preview(dbp: Path, git: Git, task_id: Any) -> dict:
    """提交确认框（只读）：merge.preview，有任务目录时另有 sync，就是 judge 的结果；看不成时它的 result 是 None，problem 是原因。"""
    out = merge.preview(dbp, git, task_id)
    try:
        return {**out, "sync": {**judge(dbp, git, task_id), "problem": ""}} if "merge" in out else out
    except NexusError as e:
        return {**out, "sync": {"result": None, "problem": str(e)}}


def request(dbp: Path, git: Git, task_id: Any, message: Any, tests_confirmed: Any, choice: str | None) -> dict:
    """看板的「同步」。choice 是 preview 给的凭据（choices），认得出人看到的是不是现在的目标提交；请求里不收提交号，合并哪个总是由后端定。"""
    info = judge(dbp, git, task_id) if choice else {"choices": {}, "commit": None}
    if choice and choice not in info["choices"].values():
        raise NexusError("这个选择对不上目标分支现在的提交，多半是它又前进了；请重新打开确认框，看过新的改动以后再选，什么都没做。")
    return sync(dbp, git, task_id, message, tests_confirmed, next((k for k, v in info["choices"].items() if v == choice), None), info["commit"])


def judge(dbp: Path, git: Git, task_id: Any) -> dict:
    """只读。git 和下面几个入口一样指向主目录。result 是 3.2 节的表从上往下第一条命中的结论：none 不用同步，keep 不用重测，test 要重测，
    review 要重新评审，choose 要人选择（then 是选「和本任务无关」以后的结论，choices 是两种选择各自的凭据）。commit 是要合并的目标提交，count 是
    它比同步点多几个提交，ours、theirs、both 是本任务改的、目标分支改的、两边都改过的文件；merged：任务分支里已经合并过它，只是还没记下来。
    会不会有冲突，要到合并时才知道。"""
    return _look(dbp, git, task_id)[3]


def sync(dbp: Path, git: Git, task_id: Any, message: Any, tests_confirmed: Any, choice: str | None = None, seen: str | None = None) -> dict:
    """提交并同步。message、tests_confirmed 和「提交并完成」的相同，内容已经提交过时用不到。结论是 choose 时要传 choice（unrelated 或 review）
    和 seen（人看到的 judge 结果里的 commit），没传 choice 就什么都不做。返回 judge 的各项，另有 done（同步好了没有）、task、
    conflicts（有冲突的文件，这时 result 是 conflict，合并已经撤回）、behind（目标分支又多了几个提交，不为 0 时要再同步一次）。"""
    with _locked():
        task, row, at, info = _look(dbp, git, task_id)
        key, old, to = db.fmt_id(task["id"]), row["sync_commit"], info["commit"]
        if choice not in (None, UNRELATED, REVIEW):
            raise NexusError(f"choice 只能是 {UNRELATED}（和本任务无关）或 {REVIEW}（重新评审），什么都没做。")
        if info["result"] == NONE or info["result"] == CHOOSE and not choice:
            return _out(at, row, task, info, False)
        if info["result"] == CHOOSE and seen != to:
            raise NexusError(f"{key} 的目标分支 {row['target']} 现在是 {to[:12]}，不是你选择时看到的那个提交；请看过新的改动以后重新选择，什么都没做。")
        if info["merged"] and not info["ours_merge"]:  # 人自己合并的，或者合并以后又有别的提交
            return _again(dbp, at, task, row, info)
        ready = row["ready_commit"]
        if not info["merged"]:
            _clear(at, key, old, to, info)
            ready = merge._ready(dbp, at, task, row, lambda a: commit.write(dbp, a, task_id, message, tests_confirmed), False)
            if files := _merge(dbp, at, key, row["target"], ready, to):
                db.set_task_git(dbp, task["id"], "")  # 人解决以后一定要重新评审，不能认成 Nexus 自己合并的
                return {**_out(at, row, task, info, False), "result": CONFLICT, "conflicts": files}
        head, ours, theirs = at.head(), _names(at, old, ready), _names(at, old, to)
        result, how = info["result"], ""
        if result == CHOOSE:
            result, how = (info["then"], "，人选择了「和本任务无关」") if choice == UNRELATED else (REVIEW, "，人选择了「重新评审」")
        # 两边没有改过同一个文件时，合并结果里每个文件都应当和改过它的那一边相同；多出来的（钩子加的、git 按目录改名移动的等）都没评审过
        if odd := sorted(_names(at, ready, head) - theirs | _names(at, to, head) - ours):
            result, how = REVIEW, f"{how}，合并结果里有两边都没有的内容：{commit._names(odd)}"
        if at.dirty():
            raise NexusError(f"{key} 已经合并了目标提交 {to[:12]}，但任务目录 {at.project} 里又有没提交的改动（多半是合并时的钩子改的），"
                             "没有更新任务；请处理好以后再执行一次，会从这里接着做。")
        manifest = {KEEP: task["approve_manifest"], TEST: integrity.dumps({"head": head, "files": {}})}.get(result)
        return _save(dbp, at, task, row, {**info, "result": result}, manifest, how)


def rereview(dbp: Path, git: Git, task_id: Any) -> dict:
    """「重新评审」：人在任务目录里自己合并、改好并提交以后用。工作区干净、目标分支现在的提交已经在任务分支里，才回到待评审。"""
    with _locked():
        task, row, at, info = _look(dbp, git, task_id)
        return _again(dbp, at, task, row, info)


@contextmanager
def _locked():
    if not commit._lock.acquire(blocking=False):
        raise NexusError("另一个提交、推送或独立目录操作正在进行；请等它结束后再试。")
    try:
        yield
    finally:
        commit._lock.release()


def _open(dbp: Path, git: Git, task: dict, *statuses: str) -> tuple[dict, Git, str, str]:
    """两种同步共同的检查，只读。返回 (task_git 记录, 指向任务目录的 Git, 目标分支现在的提交, 任务分支的 HEAD)。"""
    key, row = db.fmt_id(task["id"]), worktree.record(dbp, task["id"])
    if not row:
        raise NexusError(f"{key} 没有任务目录，是在主目录里做的，不能同步目标分支，什么都没做。")
    db._require(task, *statuses, doing="同步目标分支或重新评审")
    at, target, old = worktree.git_for(dbp, git, task["id"]), row["target"], row["sync_commit"]
    if merge._merging(at):
        raise NexusError(f"任务目录 {at.project} 里有一次没做完的合并：请在那里完成它（git commit）或放弃它（git merge --abort），再试一次。")
    now, head = flow.target_commit(git, target), at.head()
    for name, tip in ((f"目标分支 {target}", now), (f"任务分支 {row['branch']}", head)):
        if _ahead(at, tip, old):
            raise NexusError(f"{name} 现在的提交 {tip[:12]} 里没有 {key} 的同步点 {old[:12]}，多半是改过历史；什么都没做，请人工检查。")
    return row, at, now, head


def _look(dbp: Path, git: Git, task_id: Any) -> tuple[dict, dict, Git, dict]:
    """只读检查，返回 (任务, task_git 记录, 指向任务目录的 Git, judge 的结果)。不能同步时抛 NexusError，什么都没做。"""
    task = db.task_detail(dbp, task_id)["task"]
    row, at, now, head = _open(dbp, git, task, "approve")
    key, target, old = db.fmt_id(task["id"]), row["target"], row["sync_commit"]
    base = at._text("merge-base", head, now).strip()  # 任务分支里已经包含的、最新的目标分支提交
    if base == head != old:
        raise NexusError(f"{key} 任务分支上的提交都已经在目标分支 {target} 里了，不用同步；请点「提交并完成」，会从那里接着做。")
    merged, ready, m = base != old, row["ready_commit"], commit._manifest(task)
    to, md = base if merged else now, commit._task_md(at, key)[0]
    # 上次合并以后断了：两个父提交正好是核对过的就绪提交和目标提交。返工过又有新改动的不算
    own = merged and bool(ready) and _parents(at, head) == [ready, to] and not at.dirty()
    if own:
        ours = _names(at, old, ready)
    elif merged:
        ours = _names(at, to) | {*at.untracked()}
    else:
        ours = _names(at, old) | {*at.untracked(), *([md] if md else [])}
    theirs = _names(at, old, to)
    folded = {f.casefold() for f in ours}
    both = sorted(f for f in theirs if f.casefold() in folded)
    rules = sorted(f for f in theirs if f.casefold() in RULES)
    light = all(f.casefold().startswith(".nexus/") for f in theirs) and _tests(at, old) == _tests(at, to)
    then = KEEP if light else TEST
    # 核对时对不上、由人确认「仍然完成」的提交：评审没看过
    checked = own or not merged and m and head == ready and commit.committed(at, m, md)
    unseen = bool(checked and integrity.verify(at, task["approve_manifest"], ready))
    if to == old:
        result = NONE
    elif merged and not own or both or unseen:
        result = REVIEW
    else:
        result = CHOOSE if rules else then
    choices = {c: f"{c}-{hashlib.sha256(f'{c} {to}'.encode()).hexdigest()[:16]}" for c in (UNRELATED, REVIEW)} if result == CHOOSE else {}
    return task, row, at, {"target": target, "sync": old, "commit": to, "count": _ahead(at, old, to), "ours": sorted(ours), "theirs": sorted(theirs),
                           "both": both, "rules": rules, "merged": merged, "ours_merge": own, "result": result, "then": then, "choices": choices}


def _names(git: Git, *revs: str) -> set[str]:
    """两个提交之间（只给一个时是它到工作区）改过的文件，含 .nexus/。改名算删除加新增。"""
    return set(integrity._split(git._run("diff", "--name-only", "-z", "--no-renames", *revs)))


def _ahead(git: Git, old: str, new: str) -> int:
    """new 比 old 多几个提交；0 就是 old 里已经包含 new。"""
    return int(git._text("rev-list", "--count", f"{old}..{new}"))


def _parents(git: Git, rev: str) -> list[str]:
    return git._text("rev-list", "--parents", "-n", "1", rev).split()[1:]


def _tests(git: Git, rev: str) -> Any:
    """提交 rev 里 auto.toml 的 [tests]，没有就是 None。读不了的互相都不相等：当作变了，要重新测试。"""
    try:
        return (flow.Rules(git, rev).toml(flow.AUTO) or {}).get("tests")
    except NexusError as e:
        return e


def _clear(at: Git, key: str, old: str, to: str, info: dict) -> None:
    """提交和合并之前看任务目录里有没有会挡住合并、或者会被合并覆盖的内容，有就拒绝。"""
    changed = integrity._split(at._run("status", "--porcelain=v1", "-z", "--untracked-files=all", "--no-renames", "--", ".nexus"))
    if changed := [e[3:] for e in changed if not e.startswith("??") and e[3:] != f".nexus/tasks/{key}.md"]:
        raise NexusError(f"任务目录 {at.project} 的 .nexus/ 里有没提交的改动，它们不会随任务提交，请先处理：{commit._names(changed)}。什么都没做。")
    both = {rel.casefold() for rel in info["both"]}
    if hit := [rel for rel in _untracked(at, old, to) if rel.casefold() not in both]:  # 任务自己新增的会先提交，之后按冲突处理
        raise NexusError(f"任务目录 {at.project} 里有没提交的同名文件，合并会覆盖它们，请先移走：{commit._names(hit)}。什么都没做。")


def _untracked(at: Git, old: str, to: str) -> list[str]:
    """任务目录里没跟踪的、和目标分支从 old 到 to 新增的文件同名的。git 会拒绝合并；被忽略的则会直接覆盖，撤回合并也找不回来。"""
    hit, added = [], integrity._split(at._run("diff", "--name-only", "-z", "--no-renames", "--diff-filter=A", old, to))
    for i in range(0, len(added), integrity.CHUNK):
        hit += integrity._split(at._run("ls-files", "--others", "-z", "--", *(f":(icase,literal){rel}" for rel in added[i:i + integrity.CHUNK])))
    return hit


def _merge(dbp: Path, at: Git, key: str, target: str, ready: str, to: str, ff: bool = False) -> list[str]:
    """在任务目录把目标提交合进来，核对两个父提交。有冲突时撤回，返回冲突的文件；合并好了返回空列表。
    ff：任务分支还没有自己的提交，直接前进到目标提交，不产生合并提交（只用于「同步规则」）。"""
    error = ""
    try:
        if ff:
            commit._git(at, ["merge", "--ff-only", to], merge.TIMEOUT)
        else:
            commit._git(at, ["merge", "--no-ff", "-m", f"merge: {reply.words(dbp)['sync']} {target} {to[:12]} ({key})", to], merge.TIMEOUT)
    except NexusError as e:
        error = f"git 输出：\n{e}"
    head = at.head()
    if head == to if ff else _parents(at, head) == [ready, to]:  # 超时但其实已经合并好的，照常往下做
        return []
    if head != ready:
        raise NexusError(f"{key} 的任务分支变成了 {head[:12]}，它的父提交不是就绪提交 {ready[:12]} 和目标提交 {to[:12]}；没有回滚，"
                         f"任务状态不变，请人工检查。{error}")
    files = integrity._split(at._run("diff", "--name-only", "-z", "--no-renames", "--diff-filter=U"))
    if merge._merging(at) == to:
        try:
            commit._git(at, ["merge", "--abort"], merge.TIMEOUT)
        except NexusError as e:
            raise NexusError(f"{key} 没有合并成，撤回也失败了，任务状态不变；请在任务目录 {at.project} 运行 git merge --abort（{e}）。{error}") from None
    if not files:
        raise NexusError(f"{key} 没有把 {target} 的新提交 {to[:12]} 合进任务分支，任务状态不变，任务分支上的提交 {ready[:12]} 还在。"
                         f"处理好以后再执行一次，会从这里接着做。{error}")
    return sorted(files)


def _again(dbp: Path, at: Git, task: dict, row: dict, info: dict) -> dict:
    """回到待评审。内容不和旧清单核对：评审方会从新的同步点看起，把任务分支上的全部改动重新看一遍。"""
    key, target = db.fmt_id(task["id"]), row["target"]
    if at.dirty():
        raise NexusError(f"任务目录 {at.project} 里还有没提交的改动，{key} 不能重新评审；请在那里提交以后再试。")
    if n := _ahead(at, at.head(), f"refs/heads/{target}"):
        raise NexusError(f"任务分支 {row['branch']} 里还没有目标分支 {target} 最新的 {n} 个提交，{key} 不能重新评审；"
                         f"请在任务目录 {at.project} 里合并 {target}、改好并提交以后再试。")
    return _save(dbp, at, task, row, {**info, "result": REVIEW}, None, "，由人合并并提交" if info["merged"] else "，由人要求")


def _save(dbp: Path, at: Git, task: dict, row: dict, info: dict, manifest: str | None, how: str) -> dict:
    old, to = row["sync_commit"], info["commit"]
    detail = f"{row['target']} {old[:12]} → {to[:12]}，{TEXT[info['result']]}{how}"
    return _out(at, row, db.synced(dbp, task, old, to, manifest, detail), info, True)


def _out(at: Git, row: dict, task: dict, info: dict, done: bool) -> dict:
    return {**info, "done": done, "task": task, "conflicts": [], "behind": _ahead(at, info["commit"], f"refs/heads/{row['target']}")}


# ---------- 任务做到一半时同步新规则（T-113，设计稿 1.4） ----------


@lru_cache(maxsize=256)
def compare(main: Path, old: str, tip: str) -> dict:
    """只读：目标分支从同步点 old 到 tip 多了几个提交（count），其中改过哪些规则文件（rules）；problem 是看不成的原因。
    两个提交不变结果就不变，按它们缓存：看板反复刷新时，目标分支没有新提交就不启动 git。返回的字典是共用的，不能改。"""
    git, out = Git(main), {"count": 0, "rules": [], "problem": ""}
    if tip == old:
        return out
    if _ahead(git, tip, old):
        return {**out, "problem": f"目标分支现在的提交 {tip[:12]} 里没有这个任务的同步点 {old[:12]}，多半是改过历史，请人工检查"}
    flow.show(git, tip, flow.AUTO)  # git 出错在这里抛出，不缓存，也不当成没有追加
    try:
        extra = (flow.Rules(git, tip).toml(flow.AUTO) or {})["auto"]["protected"]
    except (NexusError, KeyError, TypeError):  # 没有追加，或者格式不对
        extra = []
    heads = [p.casefold().rstrip("/") for p in (*SHOWN, *(extra if isinstance(extra, list) else [])) if isinstance(p, str)]
    changed = [f for f in _names(git, old, tip) if any(f"{f}/".casefold().startswith(f"{p}/") for p in heads)
               and not f.casefold().startswith(RECORDS)]
    return {**out, "count": _ahead(git, old, tip), "rules": sorted(changed)}


def rules(dbp: Path, git: Git, task_id: Any, hold=lambda take: take()) -> dict:
    """「同步规则」。先占住任务（db.hold_sync）：做完之前不能领取；hold 由看板传入，保证自动流转没有正要调起它。然后合并，在一个事务里更新
    同步点并放开。没做成就什么都没变，也放开；只有已经合并、还没更新同步点就断了的继续占着，再执行一次会接着做。"""
    with _locked():
        key, again, at, head = db.fmt_id(db.parse_id(task_id)), db.syncing(dbp, task_id), None, ""
        hold(lambda: db.hold_sync(dbp, key))
        try:
            row, at, to, head = _open(dbp, git, db.task_detail(dbp, key)["task"], "todo", "review")
            old, info = row["sync_commit"], compare(git.main, row["sync_commit"], to)
            if _ahead(at, head, to):  # 0 就是已经在任务分支里：没有新提交，或者上次断了、人自己合并过，只差更新同步点
                _bring(dbp, at, key, row["target"], head, to)
            if to != old:
                db.rules_synced(dbp, key, old, to, f"{row['target']} {old[:12]} → {to[:12]}，改过的规则文件：{commit._names(info['rules']) or '没有'}")
        finally:
            half = at and (again or at.head() != head) and (
                at._text("merge-base", "HEAD", f"refs/heads/{row['target']}").strip() != worktree.record(dbp, key)["sync_commit"])
            if not (half if at else again):
                db.hold_sync(dbp, key, False)
        return {**info, "done": to != old, "commit": to, "task": db.task_detail(dbp, key)["task"]}


def _bring(dbp: Path, at: Git, key: str, target: str, head: str, to: str) -> None:
    """合并，不动没提交的内容。它和目标分支改了同一个文件时 git 会拒绝，所以先查出来，列出文件，什么都不做。"""
    base = at._text("merge-base", head, to).strip()
    theirs = {f.casefold() for f in _names(at, base, to)}
    if hit := {*_untracked(at, base, to), *(f for f in _names(at, "HEAD") if f.casefold() in theirs)}:
        why = f"没提交的内容和 {target} 的新提交改了同一个文件：{commit._names(sorted(hit), 50)}"
    elif files := _merge(dbp, at, key, target, head, to, ff=not _ahead(at, to, head)):
        why = f"任务分支上的提交和 {target} 的新提交有冲突，合并已经撤回：{commit._names(files, 50)}"
    else:
        return
    raise NexusError(f"{key} 没有同步规则。{why}。什么都没改；请在任务目录 {at.project} 里人工处理（例如自己提交、合并 {target}），再点一次「同步规则」。")
