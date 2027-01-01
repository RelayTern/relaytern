"""新建空项目：由人在看板上批准群聊里的提议，或者在「添加项目」、向导里直接填（T-147）。建好就已经接入并提交，接入文件由 nexus/tools/attach.py 决定。
工作根、登记表和审计记录均在 Nexus 数据目录。"""

import hashlib
import json
import os
import subprocess
import tempfile
import threading
import time
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path

from fastapi import Body, FastAPI

from nexus import db, exe, reply
from nexus.chat.agents import child_env
from nexus.chat.config import RESERVED
from nexus.chat.files import remove_tree, within
from nexus.config import project_slug
from nexus.db import NexusError
from nexus.tools import attach

STEPS = ["创建或使用空目录", "初始化 Git（main）", "写入接入文件（AGENTS.md、.mcp.json、.nexus/ 等）",
         "写入 .gitignore（runtime/、.nexus/chat/、.claude/settings.local.json）", "提交初始版本", "登记项目，启动它的看板"]
OUTSIDE = "目录不在允许的工作根目录里"
_mutex, _opening = threading.Lock(), threading.Lock()


@contextmanager
def locked(data: Path):
    from nexus.auto.scheduler import _lock

    with _mutex:
        for _ in range(100):
            if handle := _lock(data / "projects.lock"):
                with handle:
                    yield
                return
            time.sleep(0.05)
        raise NexusError("项目登记表暂时无法锁定，请稍后重试。")


def _save(path: Path, value) -> None:
    f = tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8")
    try:
        tmp = Path(f.name)
        with f:
            json.dump(value, f, ensure_ascii=False, indent=1)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def registry(data: Path) -> list:
    """旧条目只有绝对路径。在看板上接入和新建的还记录名称；T-147 以前新建的另有模板（template），那时没有写接入文件。"""
    try:
        items = json.loads((data / "projects.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (ValueError, OSError):
        raise NexusError("项目登记表读取失败，请检查 projects.json。") from None
    if not isinstance(items, list):
        raise NexusError("项目登记表格式错误，请检查 projects.json。")
    return items


def path_of(item) -> Path | None:
    """和旧登记表一样忽略不可用的条目，追加项目时保留原数据。"""
    raw = item.get("path") if isinstance(item, dict) else item
    if isinstance(raw, str) and "\0" not in raw and Path(raw).is_absolute():
        return Path(raw)
    return None


def board_name(path: Path, label=None) -> str:
    """项目在总入口里的名称，接入文件里用的也是它：先看登记的名称，再看目录名，都没有英文字母和数字时用路径的短哈希。"""
    name = (isinstance(label, str) and project_slug(path, name=label)) or project_slug(path)
    return name or "p-" + hashlib.sha1(str(path.resolve()).casefold().encode()).hexdigest()[:8]


def remember(data: Path, project: Path) -> None:
    with locked(data):
        items = registry(data)
        if all(path_of(i) != project for i in items):
            _save(data / "projects.json", [*items, str(project)])


def register(data: Path, project: Path, name: str) -> None:
    """登记在看板上接入的项目（nexus/setup.py）。以前登记过、还没接入的，换成新的条目。"""
    via = {"via": who.name} if (who := db.VIA.get()) else {}
    with locked(data):
        items = [i for i in registry(data) if (old := path_of(i)) is None or old.resolve() != project]
        _save(data / "projects.json", [*items, dict(name=name, path=str(project))])
        _audit(data, dict(time=db.now(), approver=db.HUMAN, name=name, path=str(project), **via), "接入已有项目，已登记")


def work_root_file(data: Path) -> Path:
    return data / "work-root.json"


def work_root(data: Path) -> str:
    try:
        root = json.loads(work_root_file(data).read_text(encoding="utf-8"))
        return root if isinstance(root, str) else ""
    except (OSError, ValueError):
        return ""


def set_work_root(data: Path, raw: str, home: Path) -> str:
    """只由本人在设置页调用（T-146）。空串是清除，之后专用密钥不能新建和添加项目。home 是 Nexus 安装目录。"""
    _require_board()
    root = ""
    if raw:
        path = _absolute(raw)
        if not path.is_dir():
            raise NexusError(f"没有这个目录：{path}。请先建好再设置。")
        if (real := path.resolve(strict=True)) != path or any(p.is_symlink() or p.is_junction() for p in (path, *path.parents)):
            raise NexusError(f"路径经过链接、联接点、映射的盘符或短文件名，请改填真实的完整路径：{real}")
        if within(real, data) or within(real, home):
            raise NexusError("工作根目录不能放在 RelayTern 的安装目录或数据目录里。")
        root = str(real)
    with locked(data):
        _save(work_root_file(data), root)
        _audit(data, dict(time=db.now(), approver=db.HUMAN, work_root=root), "修改允许的工作根目录")
    return root


def _absolute(raw: str) -> Path:
    path = Path(raw)
    if (not path.is_absolute() or raw.replace("\\", "/").startswith("//") or ".." in path.parts
            or any(not c.isprintable() for c in raw)
            or (os.name == "nt" and any(_reserved(p) for p in path.parts[1:]))):
        raise NexusError("请使用本地完整绝对路径，不能含有 ..、设备名或特殊字符。")
    return path


def _reserved(part: str) -> bool:
    if hasattr(os.path, "isreserved"):
        return os.path.isreserved(part)
    return bool(set(part) & set(':*?"<>|') or part.endswith((" ", ".")) or RESERVED.fullmatch(part.split(".")[0].rstrip()))


def _require_board() -> None:
    if os.environ.get("NEXUS_CHAT") == "1":
        raise NexusError("群聊成员只能提议，请由用户在看板批准。")


def _target(data: Path, raw: str, home: Path | None = None) -> tuple[Path, Path]:
    """检查新项目的位置，返回（从哪个已有的目录往下建, 目标）。home 是 Nexus 安装目录，只在本人直接新建时传：这时不限允许的工作根目录。"""
    target = _absolute(raw)
    if kept := next((p for p in (target, *target.parents) if p.name.casefold() in (".git", ".nexus")), None):  # 从盘符起每一段都看，已有的上级目录也算
        raise NexusError(f"目标在保留目录 {kept} 里面，这里只放 Git 或 RelayTern 自己的文件，拒绝创建。请换一个位置。")
    if home:
        root = next((p for p in target.parents if p.is_dir()), None)
        if root is None:
            raise NexusError(f"没有这个盘，或者填的是整个盘：{target}。请填新项目的完整路径。")
        if (real := root.resolve(strict=True)) != root:
            raise NexusError(f"路径经过链接、联接点、映射的盘符或短文件名，请改填真实的完整路径：{real / target.relative_to(root)}")
    else:
        if not (saved := work_root(data)):
            raise NexusError("还没有设置允许的工作根目录，请由本人在设置页的「项目」里设置。")
        root = _absolute(saved)
        if root not in target.parents or root.resolve(strict=True) != root or not root.is_dir():
            raise NexusError("目标必须在允许的工作根目录内，请检查路径和设置。")
    current = root
    for part in target.relative_to(root).parts:
        current /= part
        if current.is_symlink() or current.is_junction():
            raise NexusError("目标路径经过链接或联接点，拒绝创建。")
    resolved = target.resolve()
    if root not in resolved.parents or resolved != target:
        raise NexusError("目标路径解析后越界，请检查路径。")
    if any(within(resolved, d) or within(d, resolved) for d in (data, attach.INSTALL, home or data)):
        raise NexusError("目标路径与 RelayTern 的安装目录或数据目录重叠，请换一个位置。")
    return root, resolved


def require_root(data: Path, raw: str) -> None:
    """专用密钥新建和添加的项目，只能放在允许的工作根目录里。"""
    try:
        _target(data, raw)
    except (NexusError, OSError) as e:
        raise db.Denied(f"专用密钥只能添加允许的工作根目录里的项目，什么都没做。{e}", [OUTSIDE]) from None


def _git(path: Path, *args: str) -> bytes:
    env = child_env(chat=False)
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0")
    program = exe.git(path)
    try:
        return subprocess.run([program, "-c", "user.name=RelayTern", "-c", "user.email=nexus@localhost", *args],
                              cwd=path, env=env, stdin=subprocess.DEVNULL, capture_output=True,
                              timeout=30, check=True).stdout
    except (OSError, subprocess.SubprocessError):
        raise NexusError(f"Git {args[0]} 失败，请检查 Git 和目录权限。") from None


def _initialize(path: Path, slug: str, final: Path, lang: reply.Lang) -> None:
    """在临时目录 path 里初始化并接入，提交一次。写进配置的是最终位置 final，和接入命令在那里写的完全一样。
    lang 是这个项目 AI 的回复语言（T-153），记在它的任务库里，不进 Git。"""
    _git(path, "init", "--initial-branch=main", "--template=")
    if not (path / ".git").is_dir() or (path / ".git").resolve() != path / ".git":
        raise NexusError("未在新目录中找到独立 Git 仓库，已停止。")
    plan = attach.plan(path, attach.PORT, name=None if slug == project_slug(final) else slug, final=final)
    for change in plan.changes:
        attach.write(change)
    # --force：用户自己的全局忽略规则里可能有 .claude/ 这样的目录，也要提交
    _git(path, "add", "--force", "--", *(c.path.relative_to(plan.project).as_posix() for c in plan.changes))
    _git(path, "commit", "-m", "Set up the RelayTern project" if lang == "en" else "初始化 RelayTern 项目")
    reply.start(path, lang)


def _undo(path: Path, directory: bool = False) -> None:
    if path.resolve() != path:
        raise NexusError("回滚时路径已变化，请人工检查。")
    if directory:
        path.rmdir()  # 只移除本次创建且仍为空的目录
    else:
        remove_tree(path)


def _create(data: Path, name: str, raw: str, template: str, rollback: ExitStack, home: Path | None, lang: reply.Lang) -> str:
    if template != "default":
        raise NexusError("未知模板，目前仅支持 default。")
    root, target = _target(data, raw, home)
    occupied = target.exists() and (not target.is_dir() or any(target.iterdir()))
    slug, items, others = board_name(target, name), registry(data), []
    for item in items:
        path = path_of(item)
        if path == target and not occupied:
            continue  # 登记过，但目录已经没了或者是空的：重新建，换掉旧的登记
        others.append(item)
        if path is None:
            continue
        label = item["name"] if isinstance(item, dict) and isinstance(item.get("name"), str) else path.name
        if path == target and label == name and not home:
            return "项目已登记，无需重复创建。"
        if path == target or label == name or board_name(path, label) == slug:
            raise NexusError(f"项目名称或路径已被其他项目使用：{path}。请换一个。")
    if slug in {project_slug(d) for d in (attach.INSTALL, home) if d} or _reserved(slug):
        raise NexusError(f"名称 {slug} 已经被总入口使用，或者是系统保留名，请换一个英文名。")
    if occupied:
        raise NexusError("目标已存在且不是空目录，请换一个路径。")
    # 在同级临时目录完成初始化，初始提交失败时不触碰原空目录。
    current = root
    for part in target.relative_to(root).parts:
        current /= part
        if not current.exists():
            current.mkdir()
            rollback.callback(_undo, current, True)
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".nexus-init-") as tmp:
        _initialize(Path(tmp), slug, target, lang)
        _target(data, raw, home)
        if any(target.iterdir()):
            raise NexusError("目标目录已发生变化，请重新确认。")
        for entry in sorted(Path(tmp).iterdir(), key=lambda p: p.name == ".git"):  # .git 最后搬
            dest = target / entry.name
            entry.rename(dest)
            rollback.callback(_undo, dest)
    if _git(target, "status", "--porcelain"):
        raise NexusError("初始提交后工作区不干净，请检查 Git 配置。")
    table = data / "projects.json"
    existed = table.exists()
    _save(table, [*others, dict(name=name, path=str(target))])
    if existed:
        rollback.callback(_save, table, items)
    else:
        rollback.callback(table.unlink)
    return "项目创建成功，已接入、提交并登记。总入口开着时会自动启动它的看板，稍后在「项目」页打开。"


def _audit(data: Path, entry: dict, result: str) -> None:
    try:
        with (data / "project-audit.jsonl").open("a", encoding="utf-8") as audit:
            audit.write(json.dumps(dict(entry, result=result), ensure_ascii=False) + "\n")
    except OSError as e:
        raise NexusError("项目审计日志写入失败，请检查数据目录权限。") from e


def create_project(data: Path, model: str, name: str, path: str, template: str, home: Path | None = None, lang: reply.Lang = "zh") -> str:
    """只由看板调用：批准群聊里 model 的提议，或者人直接新建（model 是空串，home 见 _target）。lang 是当时的界面语言。登记和成功日志均落盘后才解除回滚。"""
    _require_board()
    via = {"via": who.name} if (who := db.VIA.get()) else {}  # 由有授权的专用密钥批准的（T-135）
    entry = dict(time=db.now(), model=model, approver=db.HUMAN, name=name, path=path, template=template, **via)
    try:
        with locked(data), ExitStack() as rollback:
            result = _create(data, name, path, template, rollback, home, lang)
            _audit(data, entry, result)
            rollback.pop_all()
            return result
    except NexusError as e:
        _audit(data, entry, str(e))
        raise
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as e:
        result = "请检查目标路径和目录权限。"
        _audit(data, entry, result)
        raise NexusError(result) from e


# ---------- 只在总入口用：直接新建，和启动看板 ----------


def made_id(path: Path) -> int:
    """.git 的文件编号，没有时是 0。目录删掉重新建过，编号就不一样。"""
    with suppress(OSError):
        return (path / ".git").stat().st_ino
    return 0


def open_board(hub, path: Path) -> dict:
    """把登记好的项目加进总入口的列表，启动它的看板。已经在启动或运行的不重复启动；目录重新建过的，原来的看板用不了新的任务库，换掉。"""
    with _opening:
        child = next((c for c in list(hub.children) if c.path == path), None)
        if child and (child.status == "starting" or child.status == "running" and child.made == made_id(path)):
            return child.view()
        if child and child.status == "running":
            hub._kill(child)
        return hub.add(path)


def adopt(hub) -> None:
    """总入口每 10 秒巡查一次，加进列表并启动：在项目看板的群聊里批准新建的（那边只能登记）；目录消失过或没接入，又在原处建好的（T-149）。"""
    from nexus.hub import attached

    with suppress(NexusError, OSError):
        with locked(hub.data):  # 锁着读：不会正好挡住别的进程替换登记表，也不会看到建了一半的项目
            items, children = registry(hub.data), list(hub.children)
            listed, known = {path_of(i) for i in items}, {hub.home, *(c.path for c in children)}
            paths = [path_of(i) for i in items if isinstance(i, dict) and "template" not in i]
            back = [c.path for c in children if c.path in listed and (c.status in ("missing", "unattached") or c.made and c.status in ("running", "stopped"))
                    and made_id(c.path) not in (0, c.made) and attached(c.path)]
        for path in back + [p for p in paths if p and p not in known]:
            open_board(hub, path)


def create_blank(hub, raw: str, typed: str, lang: reply.Lang = "zh") -> dict:
    """「新建项目」表单：建一个空项目并启动它的看板。本人不限位置，专用密钥只能放在允许的工作根目录里。返回的内容和接入已有项目一样。"""
    raw, who = raw.strip().strip('"'), db.VIA.get()
    if who:
        require_root(hub.data, raw)
    path = _absolute(raw)
    if not (name := project_slug(path, name=typed.strip() or None)):
        raise NexusError("请填一个英文名，要有英文字母或数字。" + ("" if typed.strip() else "目录名里没有能用的字。"))
    create_project(hub.data, "", name, str(path), "default", None if who else hub.home, lang)
    project, problem = None, ""
    try:
        project = open_board(hub, path)
    except (NexusError, OSError) as e:
        problem = f"项目已经建好并提交，但看板没有启动成功：{e} 请重启总入口再看。"
    return {"name": name, "path": str(path), "commit": _git(path, "rev-parse", "HEAD").decode().strip(), "uncommitted": "", "manual": [],
            "plugin": attach.plugin_command(path, name), "project": project, "problem": problem}


def mount(app: FastAPI, hub) -> None:
    @app.post("/api/hub/create")
    def create(path: str = Body("", embed=True), name: str = Body("", embed=True), lang: reply.Lang = Body("zh", embed=True)) -> dict:
        return create_blank(hub, path, name, lang)
