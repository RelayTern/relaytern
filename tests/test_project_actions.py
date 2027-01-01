"""新建项目与方案导入。使用独立目录、空任务库和本地消息存储，不启动群聊成员。"""

import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from nexus import actions, config, db, flow as rules, plans, projects, reply, web  # 下面的 fixture 也叫 flow
from nexus.chat.files import Data
from nexus.chat.store import Store
from nexus.gitops import Git
from nexus.tools import attach

from .conftest import board, together

PLAN = """### T1：建表
范围：数据层
验收标准：
- 可以写入
- 可以读取
依赖：无

**T2 接口**
- 范围：服务端
- 验收标准：返回列表
- 依赖：T1
T3
标题：页面
范围：前端
验收标准：能显示列表
依赖关系：T1、T2"""


@pytest.fixture
def flow(tmp_path, dbp, nexus_data, monkeypatch):
    store = Store(tmp_path / "group.jsonl")
    run = SimpleNamespace(store=store, cfg=SimpleNamespace(group="main", kind="project", members={"codex": None}),
                          system=lambda text, mid: store.append("system", text, reply_to=mid))
    chat = SimpleNamespace(data=SimpleNamespace(root=nexus_data), project=tmp_path, get=lambda group: run, general=False)
    monkeypatch.setattr(web.chat_routes, "mount", lambda *args: chat)
    monkeypatch.setattr(web.auto_routes, "mount", lambda *args: None)
    cfg = config.Config(project=tmp_path, db=dbp, agent=None, stale_min=45, web_port=8765)
    with board(web.create_app(cfg)) as client:
        yield run, client


@pytest.fixture
def fake_init(monkeypatch):
    calls, real = [], projects._git

    def fake(path, *args):
        calls.append(args)
        if args[0] == "init":  # 接入要认得出这是仓库根目录，所以真的初始化
            return real(path, *args)
        if args[0] == "add":
            assert args[1:3] == ("--force", "--") and all((path / name).is_file() for name in args[3:])
        return b""

    monkeypatch.setattr(projects, "_git", fake)
    return calls


def write_root(data: Path, root: Path | str):
    (data / "work-root.json").write_text(json.dumps(str(root)), encoding="utf-8")


def test_work_root_cannot_be_changed_from_board(flow, tmp_path, nexus_data):
    _, client = flow
    path = nexus_data / "work-root.json"
    state = client.get("/api/state").json()
    assert state["work_root"] == "" and state["work_root_file"] == str(path)
    assert not path.exists()
    write_root(nexus_data, tmp_path)
    assert client.get("/api/state").json()["work_root"] == str(tmp_path)
    response = client.post("/api/settings/work-root", json={"root": ""})
    assert response.status_code == 404
    assert projects.work_root(nexus_data) == str(tmp_path)


def test_general_group_rejects_all_actions_without_side_effects(flow, tmp_path, nexus_data, dbp, fake_init):
    run, client = flow
    write_root(nexus_data, tmp_path)
    dest = tmp_path / "work" / "demo"
    msg = run.store.append("codex", json.dumps(
        dict(action="create_project", name="Demo", path=str(dest), template="default")))
    plan = run.store.append("codex", PLAN)
    create_url = f"/api/chat/messages/{msg['id']}/create_project"
    base = f"/api/chat/messages/{plan['id']}"
    # 只改变群类型，保留原消息和有效凭据，确保拒绝原因不是校验失败。
    approve = dict(confirmed=True, token=actions.proposal(run, msg)["token"])
    confirm = dict(confirmed=True, token=client.get(base + "/plan").json()["token"])
    run.cfg.kind = "general"
    assert actions.proposal(run, msg) is None
    for response in (client.post(create_url, json=approve), client.get(base + "/plan"),
                     client.post(base + "/import", json=confirm)):
        assert response.status_code == 400
        assert "只有项目群" in response.json()["error"]
    assert not fake_init and not dest.parent.exists()
    assert not (nexus_data / "project-audit.jsonl").exists()
    assert not projects.registry(nexus_data) and not db.list_tasks(dbp, "", "all")
    assert run.store.all() == [msg, plan]


def test_card_only_for_model_and_approval_bound_to_message(flow, tmp_path, nexus_data, fake_init, monkeypatch):
    run, client = flow
    dest = tmp_path / "work" / "app"
    payload = dict(action="create_project", name="Demo", path=str(dest), template="default")
    text = json.dumps(payload)
    for sender in ("me", "system", "unknown"):
        assert actions.proposal(run, run.store.append(sender, text)) is None
    assert actions.proposal(run, run.store.append("codex", text[:-1] + ',"path":"fake"}')) is None
    msg = run.store.append("codex", text)
    card = actions.proposal(run, msg)
    assert card["path"] == str(dest) and card["name"] == "Demo" and len(card["steps"]) == 6
    url = f"/api/chat/messages/{msg['id']}/create_project"
    body = dict(token=card["token"], confirmed=True)
    assert client.post(url, json={**body, "confirmed": False}).status_code == 400
    assert client.post(url, json={**body, "path": str(tmp_path)}).status_code == 422
    with monkeypatch.context() as patch:
        patch.setattr(actions, "_PREVIEW_KEY", b"another-board")
        assert client.post(url, json=body).status_code == 400
    assert not (nexus_data / "project-audit.jsonl").exists()
    msg["text"] = json.dumps({**payload, "path": str(tmp_path)})
    assert client.post(url, json=body).status_code == 400
    msg["text"] = text
    assert not fake_init and not dest.exists() and not projects.work_root(nexus_data)
    assert client.post(url, json=body).status_code == 400
    failure = run.store.all()[-1]
    assert failure["from"] == "system" and failure["reply_to"] == msg["id"]
    assert "工作根目录" in failure["text"] and "\n" not in failure["text"]
    write_root(nexus_data, tmp_path)
    for _ in range(2):
        assert client.post(url, json=body).status_code == 200
    assert [a[0] for a in fake_init] == ["init", "add", "commit", "status"]
    assert "--initial-branch=main" in fake_init[0]
    assert "nexus-demo_nexus" in (dest / "AGENTS.md").read_text(encoding="utf-8")
    assert (dest / ".gitignore").read_text(encoding="utf-8").splitlines() == ["runtime/", ".nexus/chat/", ".claude/settings.local.json"]
    assert card["steps"][3] == "写入 .gitignore（runtime/、.nexus/chat/、.claude/settings.local.json）"
    assert projects.registry(nexus_data) == [dict(name="Demo", path=str(dest))]  # 没有 template：总入口用登记的名称启动看板（T-147）
    Data(nexus_data, tmp_path, dest)
    assert len(projects.registry(nexus_data)) == 1
    log = [json.loads(line) for line in (nexus_data / "project-audit.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(log) == 3 and "工作根" in log[0]["result"] and "成功" in log[1]["result"] and "已登记" in log[2]["result"]
    assert all(r["model"] == "codex" and r["approver"] == "human" and r["time"] and r["path"] == str(dest) for r in log)
    write_root(nexus_data, "")
    assert projects.work_root(nexus_data) == ""


def test_registry_lock_error_is_reported_and_audited(flow, tmp_path, nexus_data, monkeypatch, fake_init):
    run, client = flow
    dest = tmp_path / "demo"
    msg = run.store.append("codex", json.dumps(
        dict(action="create_project", name="Demo", path=str(dest), template="default")))
    body = {"confirmed": True, "token": actions.proposal(run, msg)["token"]}
    monkeypatch.setattr(projects, "locked", Mock(side_effect=db.NexusError("项目登记表暂时无法锁定。")))
    response = client.post(f"/api/chat/messages/{msg['id']}/create_project", json=body)
    assert response.status_code == 400 and not fake_init and not dest.exists()
    event = json.loads((nexus_data / "project-audit.jsonl").read_text(encoding="utf-8"))
    assert event["path"] == str(dest) and "锁定" in event["result"]
    assert run.store.all()[-1]["text"] == "新建项目失败：" + event["result"]


def test_chat_process_cannot_create(tmp_path, nexus_data, monkeypatch, fake_init):
    write_root(nexus_data, tmp_path)
    monkeypatch.setenv("NEXUS_CHAT", "1")
    with pytest.raises(db.NexusError, match="只能提议"):
        projects.create_project(nexus_data, "codex", "demo", str(tmp_path / "demo"), "default")
    assert projects.work_root(nexus_data) == str(tmp_path)
    assert not fake_init and not projects.registry(nexus_data) and not list(tmp_path.iterdir())


def test_parallel_approvals_initialize_once(tmp_path, nexus_data, fake_init):
    dest = tmp_path / "app"
    dest.mkdir()
    write_root(nexus_data, tmp_path)
    results = together(*[lambda: projects.create_project(nexus_data, "codex", "demo", str(dest), "default")] * 2)
    assert sum("创建成功" in result for result in results) == sum("已登记" in result for result in results) == 1
    assert len(projects.registry(nexus_data)) == 1 and [a[0] for a in fake_init].count("init") == 1
    assert len((nexus_data / "project-audit.jsonl").read_text(encoding="utf-8").splitlines()) == 2


def test_legacy_registry_ignores_unusable_entries_without_discarding_them(tmp_path, nexus_data):
    old = tmp_path / "first"
    items = [str(old), None, "relative", {"unknown": 1}]
    table = nexus_data / "projects.json"
    table.write_text(json.dumps(items), encoding="utf-8")
    project = tmp_path / "second"
    Data(nexus_data, project, project)
    Data(nexus_data, project, project)
    assert json.loads(table.read_text(encoding="utf-8")) == [*items, str(project)]


def test_forbidden_targets_and_existing_files(tmp_path, nexus_data, fake_init):
    root, outside = tmp_path / "root", tmp_path / "root2"
    root.mkdir()
    outside.mkdir()
    write_root(nexus_data, root)
    occupied = root / "old"
    occupied.mkdir()
    (occupied / "keep").write_text("untouched", encoding="utf-8")
    for path in (root, outside / "app", root / ".." / "root2" / "app", root / ".git" / "sub",
                 root / ".nexus" / "sub", Path("relative"), occupied, occupied / "keep"):
        with pytest.raises(db.NexusError):
            projects.create_project(nexus_data, "codex", "demo", str(path), "default")
    with pytest.raises(db.NexusError, match="模板"):
        projects.create_project(nexus_data, "codex", "demo", str(root / "new"), "../default")
    assert not fake_init and not list(outside.iterdir()) and (occupied / "keep").read_text(encoding="utf-8") == "untouched"


@pytest.mark.parametrize("kept", [".git", ".nexus", ".GIT", ".Nexus"])
@pytest.mark.parametrize("deep", ["", "hooks", "modules/sub"])
def test_existing_folders_inside_another_repository_are_refused(tmp_path, nexus_data, fake_init, kept, deep):
    """目标上面已有的每一段目录都要看，不只是还没建的那几段（T-149）：别的仓库的 .git、.nexus 里面，包括工作根目录就在里面的时候。"""
    inside = tmp_path / "shop" / kept / deep
    inside.mkdir(parents=True)
    home = tmp_path / "install"
    home.mkdir()
    for root, by_owner in ((tmp_path, None), (inside, None), ("", home)):  # 工作根目录在外面、在里面；本人直接新建，不看工作根目录
        write_root(nexus_data, root)
        for target in (inside / "app", inside / "new" / "app"):
            with pytest.raises(db.NexusError, match="保留目录") as e:
                projects.create_project(nexus_data, "", "demo", str(target), "default", by_owner)
            assert str(tmp_path / "shop" / kept) in str(e.value)  # 写明是哪一个
    assert not fake_init and not list(inside.iterdir()) and not projects.registry(nexus_data)
    near = tmp_path / "shop" / f"{kept}hub" / "app"  # 名字只是像
    assert "创建成功" in projects.create_project(nexus_data, "", "demo", str(near), "default", home)


@pytest.mark.host  # 要建目录联接，沙箱里没有权限
def test_forbidden_link_and_link_parent(tmp_path, nexus_data, fake_init):
    root, outside = tmp_path / "root", tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    write_root(nexus_data, root)
    link = root / "link"
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(outside), str(link))
    else:
        link.symlink_to(outside, target_is_directory=True)
    for path in (link, link / "app"):
        with pytest.raises(db.NexusError, match="链接|联接点"):
            projects.create_project(nexus_data, "codex", "demo", str(path), "default")
    assert not fake_init and not list(outside.iterdir())


def test_audit_failure_restores_legacy_registry(tmp_path, nexus_data, fake_init):
    old = tmp_path / "old"
    old.mkdir()
    Data(nexus_data, old, old)
    write_root(nexus_data, tmp_path)
    (nexus_data / "project-audit.jsonl").mkdir()
    with pytest.raises(db.NexusError, match="审计"):
        projects.create_project(nexus_data, "codex", "demo", str(tmp_path / "app"), "default")
    assert projects.registry(nexus_data) == [str(old)]
    assert not (tmp_path / "app").exists()


@pytest.mark.parametrize("existing", [True, False])
@pytest.mark.parametrize("step", ["init", "template", "add", "commit", "dirty", "register"])
def test_failure_rolls_back_only_new_content(tmp_path, nexus_data, fake_init, monkeypatch, step, existing):
    write_root(nexus_data, tmp_path)
    dest = tmp_path / "sub" / "app"
    if existing:
        dest.mkdir(parents=True)
    original = projects._git

    def fail(path, *args):
        if args[0] == step:
            raise db.NexusError("步骤失败")
        if args[0] == "status":
            assert path == dest and (path / ".git").is_dir()
        return b"dirty" if step == "dirty" and args[0] == "status" else original(path, *args)

    monkeypatch.setattr(projects, "_git", fail)
    if step == "template":
        monkeypatch.setattr(attach, "INSTALL", tmp_path / "missing")
    if step == "register":
        monkeypatch.setattr(projects, "_save", Mock(side_effect=OSError))
    with pytest.raises(db.NexusError):
        projects.create_project(nexus_data, "codex", "demo", str(dest), "default")
    assert not projects.registry(nexus_data)
    assert not list(dest.iterdir()) if existing else not dest.parent.exists()


def _approve(dbp, git, tid):
    db.claim(dbp, git, "codex", tid)
    db.submit(dbp, git, "codex", tid, "完成")
    db.claim(dbp, git, "claude", tid)
    db.submit(dbp, git, "claude", tid, "通过", "pass")


def test_preview_confirmation_then_unlock_after_all_done(flow, dbp, monkeypatch):
    monkeypatch.setattr(rules, "current", lambda _: rules.Flow())  # 假 git 没有仓库，读不了 flow.toml：当作没有启用任务目录（T-107）
    run, client = flow
    msg = run.store.append("codex", PLAN)
    url = f"/api/chat/messages/{msg['id']}"
    preview = client.get(url + "/plan").json()
    assert preview["tasks"][0]["acceptance"] == "- 可以写入\n- 可以读取"
    assert preview["tasks"][2]["dependencies"] == ["T1", "T2"]
    body = dict(token=preview["token"], confirmed=True)
    assert client.post(url + "/import", json={**body, "confirmed": False}).status_code == 400
    msg["text"] += "\n"
    assert client.post(url + "/import", json=body).status_code == 400
    msg["text"] = PLAN
    assert not db.list_tasks(dbp, "", "all")
    db.create_task(dbp, "已存在", "旧任务")
    ids = client.post(url + "/import", json=body).json()["ids"]
    assert ids == {"T1": "T-002", "T2": "T-003", "T3": "T-004"}

    def statuses():
        return [t["status"] for t in db.list_tasks(dbp, "", "all")[1:]]

    assert statuses() == ["todo", "blocked", "blocked"]
    assert db.list_tasks(dbp, "", "all")[-1]["waiting_for"] == ["T-002", "T-003"]
    with pytest.raises(db.NexusError, match="前置任务"):
        db.unblock(dbp, 3)
    git = Mock(spec=Git)
    git.dirty.return_value = False
    git.fingerprint.return_value = git.head.return_value = "abc"
    git._run.return_value = b""
    git.untracked.return_value = []
    _approve(dbp, git, 2)
    assert statuses() == ["approve", "blocked", "blocked"]
    git.dirty.return_value = True
    with pytest.raises(db.NexusError, match="工作区"):
        db.mark_done(dbp, git, 2)
    git.dirty.return_value = False
    db.mark_done(dbp, git, 2)
    assert statuses() == ["done", "todo", "blocked"]
    assert db.list_tasks(dbp, "", "all")[-1]["waiting_for"] == ["T-003"]
    _approve(dbp, git, 3)
    db.mark_done(dbp, git, 3)
    assert statuses() == ["done", "done", "todo"]
    assert db.task_detail(dbp, 4)["events"][-1]["action"] == "unlock"  # H6b：依赖解锁与人工解除阻塞（unblock）区分
    assert db.task_detail(dbp, 4)["task"]["spec"].endswith(f"\n来源：main#{msg['id']}")


def _confirm(client, run, text=PLAN):
    msg = run.store.append("codex", text)
    url = f"/api/chat/messages/{msg['id']}"
    return url + "/import", dict(confirmed=True, token=client.get(url + "/plan").json()["token"])


@pytest.mark.parametrize("change", [
    {"implementer": "agy"}, {"implementer": "antigravity", "auto_start": False}, {"implementer": "Codex"},
    {"implementer": "gemini"}, {"implementer": ""}, {"implementer": None}, {"implementer": ["claude"]},
    {"auto_start": "true"}, {"auto_start": 1}, {"auto_start": None}, {"auto_start": "false"},
    {"extra": 1}, {"tasks": []}, {"implementer": "claude", "auto_start": False, "agent": "agy"},
])
def test_import_rejects_bad_options_and_creates_nothing(flow, dbp, change):
    run, client = flow
    url, body = _confirm(client, run)
    assert client.post(url, json={**body, **change}).status_code in (400, 422)
    assert not db.list_tasks(dbp, "", "all")


def test_import_without_auto_start_unchanged_and_auto_start_needs_this_board(flow, dbp):
    """本看板不负责自动流转（没有调度器）时：勾选导入整个拒绝、什么都不建；不勾选照常导入。"""
    run, client = flow
    url, body = _confirm(client, run)
    r = client.post(url, json={**body, "implementer": "codex", "auto_start": True})
    assert r.status_code == 400 and "不负责自动流转" in r.json()["error"] and not db.list_tasks(dbp, "", "all")
    assert client.post(url, json={**body, "implementer": "codex", "auto_start": False}).json()["ids"] == {
        "T1": "T-001", "T2": "T-002", "T3": "T-003"}
    assert [t["status"] for t in db.list_tasks(dbp, "", "all")] == ["todo", "blocked", "blocked"]


def test_same_message_imports_only_once(flow, dbp):
    run, client = flow
    url, body = _confirm(client, run)
    first = client.post(url, json=body).json()["ids"]
    for options in ({}, {"implementer": "codex", "auto_start": False}):
        r = client.post(url, json={**body, **options})
        assert r.status_code == 400 and all(k in r.json()["error"] for k in first.values()), r.text
        assert "只能导入一次" in r.json()["error"] and len(db.list_tasks(dbp, "", "all")) == 3
    other_url, other = _confirm(client, run)  # 同样内容的另一条消息仍可导入
    assert list(client.post(other_url, json=other).json()["ids"].values()) == ["T-004", "T-005", "T-006"]


@pytest.mark.parametrize("text,reason", [
    ("无任务块", "第 1 行"), (PLAN.replace("范围：数据层", ""), "缺少范围"),
    (PLAN.replace("依赖：无", "依赖：T8"), "第 6 行"), (PLAN.replace("依赖：无", "依赖：T3"), "循环依赖"),
    (PLAN.replace("T3\n", "T1\n"), "编号重复"), (PLAN + "\n错别字", "第 17 行"),
    (PLAN.replace("验收标准：返回列表", "验收标准："), "第 10 行：T2 缺少验收标准"),
])
def test_parse_error_reports_source_line(text, reason):
    with pytest.raises(db.NexusError, match=reason) as e:
        plans.parse(text)
    assert "原文第" in str(e.value)


def test_plan_guide_example_parses_verbatim():
    assert plans.FORMAT in actions.GUIDE
    assert r".\.venv\Scripts\python -m pytest" in plans.FORMAT
    example = plans.FORMAT.split("示例：\n", 1)[1]
    first, second = plans.parse(example)
    assert [(t["key"], t["dependencies"]) for t in (first, second)] == [("T1", []), ("T2", ["T1"])]
    assert second["implementer"] and "人工验收（由人检查，评审不判）：" in second["acceptance"]


SINGLE = "T1：页面\n范围：看板\n验收标准：能显示列表\n依赖：无"


@pytest.mark.parametrize("body,expected", [
    ("查看布局", "查看布局"), ("\n  查看布局\n  调整宽度", "查看布局\n  调整宽度"),
])
def test_plan_manual_acceptance(body, expected):
    task, = plans.parse(SINGLE + "\n人工验收：" + body)
    assert task["acceptance"] == "能显示列表\n人工验收（由人检查，评审不判）：" + expected
    old, = plans.parse(SINGLE.replace("\n依赖", "\n  人工验收：" + body + "\n依赖"))
    assert old["acceptance"] == "能显示列表\n  人工验收：" + body


@pytest.mark.parametrize("name", ["Claude", "codex", "CoDeX", None])
def test_plan_implementer_in_spec(dbp, name):
    task, = plans.parse(SINGLE + ("\n建议实现者：" + name if name else ""))
    assert task["implementer"] == (name.lower() if name else None)
    ids = plans.import_tasks(dbp, [task])
    spec = db.task_detail(dbp, ids["T1"])["task"]["spec"]
    assert [line for line in spec.splitlines() if line.startswith("建议实现者")] == (
        ["建议实现者：" + name.capitalize()] if name else [])


@pytest.mark.parametrize("name", ["Antigravity", "其他", "", "Claude / Codex"])
def test_plan_invalid_implementer(name):
    with pytest.raises(db.NexusError, match="原文第 5 行.*Claude.*Codex"):
        plans.parse(SINGLE + "\n建议实现者：" + name)


@pytest.mark.parametrize("key", ["T4a", "T1.1"])
def test_plan_invalid_key(key):
    text = SINGLE.replace("T1", key)
    with pytest.raises(db.NexusError, match="原文第 1 行.*任务编号只能是 T 加数字，如 T4") as exc:
        plans.parse(text)
    assert plans.check(text) == {"ok": False, "error": str(exc.value)}


def test_plan_unknown_field_lists_options():
    with pytest.raises(db.NexusError, match="原文第 5 行") as exc:
        plans.parse(SINGLE + "\n优先级：高")
    for field in ("标题", "范围", "验收标准", "依赖", "人工验收", "建议实现者"):
        assert field in str(exc.value)


def test_plan_preserves_task_and_field_names_in_multiline_text():
    text = """T1：验证
范围：数据层
  T2 使用这个接口
验收标准：
- 依赖：显示前置任务
- 标题：显示任务名
依赖：无
T2：界面
- 范围：看板
- 验收标准：
  - 依赖：T1 显示为已完成
  - T1 可查看
- 依赖：T1"""
    first, second = plans.parse(text)
    assert first["scope"] == "数据层\n  T2 使用这个接口"
    assert first["acceptance"] == "- 依赖：显示前置任务\n- 标题：显示任务名"
    assert first["dependencies"] == []
    assert second["acceptance"].splitlines()[0] == "- 依赖：T1 显示为已完成"
    assert second["dependencies"] == ["T1"]
    with pytest.raises(db.NexusError, match="原文第 1 行：T1 缺少依赖"):
        plans.parse(text.replace("依赖：无\n", ""))


# ---------- 英文字段（T-153） ----------

ENGLISH = """T1: Page
Scope: the board
Acceptance: shows the list
Depends on: none
Manual check: look at a narrow screen
Implementer: Codex

T2: Export
Scope: one button
Acceptance: writes a file
Depends on: T1"""
MIXED = """### T1：Page
Scope：the board
验收标准: shows the list
依赖：none
manual  CHECK: look at a narrow screen
建议实现者：codex

**T2** Export
- 范围: one button
- acceptance：writes a file
- DEPENDS ON: T1"""


@pytest.mark.parametrize("text", [ENGLISH, MIXED], ids=["english", "mixed"])
def test_english_and_mixed_fields(text):
    first, second = plans.parse(text)
    assert (first["title"], first["scope"], first["dependencies"], first["implementer"]) == ("Page", "the board", [], "codex")
    assert first["acceptance"] == "shows the list\n人工验收（由人检查，评审不判）：look at a narrow screen"
    assert (second["title"], second["scope"], second["acceptance"], second["dependencies"], second["implementer"]) == ("Export", "one button", "writes a file", ["T1"], None)
    assert plans.check(text) == {"ok": True, "count": 2}


def test_english_guide_example_parses_verbatim():
    assert reply.FORMAT_EN in actions.GUIDE_EN and plans.FORMAT not in actions.GUIDE_EN
    first, second = plans.parse(reply.FORMAT_EN.split("Example:\n", 1)[1], reply.WORDS["en"]["manual"])
    assert [(t["key"], t["dependencies"], t["implementer"]) for t in (first, second)] == [("T1", [], "codex"), ("T2", ["T1"], "claude")]
    assert "\nManual check (a person checks this, the review does not judge it): Look at" in second["acceptance"]


@pytest.mark.parametrize("field, name", [("Scope", "Scope"), ("Acceptance", "Acceptance"), ("Depends on", "Depends on")])
@pytest.mark.parametrize("how", ["gone", "empty"])
def test_missing_english_field_is_named(field, name, how):
    kept = [line for line in ENGLISH.split("\n\n")[0].splitlines() if not line.startswith(field)]
    text = "\n".join(kept + [f"{field}:"] * (how == "empty"))
    with pytest.raises(db.NexusError) as e:
        plans.parse(text)
    hint = "没有依赖请写「Depends on: none」。" if field == "Depends on" else ""
    assert str(e.value) == f"原文第 {1 if how == 'gone' else 6} 行：T1 缺少{name}。{hint}"


def test_missing_title_and_field_in_a_mixed_plan_are_named():
    with pytest.raises(db.NexusError, match="T1 缺少Title"):
        plans.parse(ENGLISH.replace("T1: Page", "T1"))
    with pytest.raises(db.NexusError, match="T2 缺少验收标准。"):  # 中文字段名多一些，就用中文的叫法
        plans.parse(PLAN.replace("- 验收标准：返回列表\n", "").replace("- 范围：服务端", "- Scope: 服务端"))


@pytest.mark.parametrize("change, reason", [
    (("Implementer: Codex", "Implementer: Antigravity"), "第 6 行：Implementer只能是 Claude 或 Codex。"),
    (("Implementer: Codex", "Scope: again"), "第 6 行：T1 的Scope重复。"),
    (("Implementer: Codex", "范围：again"), "第 6 行：T1 的Scope重复。"),
    (("Implementer: Codex", "Priority: high"), "第 6 行：无法识别该行。请用 T1: Title 开始任务块，多行正文请缩进。可用字段：Title、Scope、Acceptance、Depends on、Manual check、Implementer"),
    (("Depends on: T1", "Depends on: T9"), "第 11 行：T2 的依赖「T9」不是本方案中的任务。"),
])
def test_english_plan_errors(change, reason):
    with pytest.raises(db.NexusError) as e:
        plans.parse(ENGLISH.replace(*change))
    assert str(e.value) == "原文" + reason


def test_text_without_a_plan_is_told_in_its_own_language():
    for text, start in (("Just some text", "T1: Title"), ("只是一句话", "T1：标题"), ("", "T1")):
        with pytest.raises(db.NexusError, match="原文第 1 行.*" + start):
            plans.parse(text)
    assert plans.check("The scope: nothing here") is None is plans.check("Scope: no task number")


CHINESE_SPEC = "范围：看板\n验收标准：能显示列表\n人工验收（由人检查，评审不判）：看一眼\n方案编号：T1\n依赖：无\n建议实现者：Codex\n来源：main#1"
ENGLISH_SPEC = ("Scope: 看板\nAcceptance: 能显示列表\nManual check (a person checks this, the review does not judge it): 看一眼\n"
                "Plan number: T1\nDepends on: none\nImplementer: Codex\nSource: main#1")


@pytest.mark.parametrize("lang, spec", [(None, CHINESE_SPEC), ("zh", CHINESE_SPEC), ("en", ENGLISH_SPEC)])
def test_imported_spec_word_for_word(flow, dbp, lang, spec):
    """中文项目（没设过的也是）和 T-153 以前一字不差；英文项目的小标题用英文，内容原样。"""
    if lang:
        reply.choose(dbp, lang)
    run, client = flow
    url, body = _confirm(client, run, SINGLE + "\n人工验收：看一眼\n建议实现者：Codex\nT2：下一步\n范围：看板\n验收标准：好用\n依赖：T1\nT3：再下一步\n范围：看板\n验收标准：好用\n依赖：T1、T2")
    client.post(url, json=body)
    specs = [db.task_detail(dbp, i)["task"]["spec"] for i in (1, 2, 3)]
    assert specs[0] == spec
    deps = [next(line for line in s.splitlines() if line.startswith(("依赖", "Depends on"))) for s in specs[1:]]
    assert deps == (["Depends on: T1", "Depends on: T1, T2"] if lang == "en" else ["依赖：T1", "依赖：T1、T2"])


@pytest.mark.parametrize("first, then", [("zh", "en"), ("en", "zh")])
def test_same_message_imports_only_once_after_switching_language(flow, dbp, first, then):
    run, client = flow
    reply.choose(dbp, first)
    url, body = _confirm(client, run, SINGLE)
    assert client.post(url, json=body).status_code == 200
    reply.choose(dbp, then)
    again = client.get(url.replace("/import", "/plan")).json()["token"]
    r = client.post(url, json={**body, "token": again})
    assert r.status_code == 400 and "只能导入一次" in r.json()["error"] and "T-001" in r.json()["error"]
    assert len(db.list_tasks(dbp, "", "all")) == 1


@pytest.mark.parametrize("body, message, lang", [({}, "初始化 RelayTern 项目", "zh"), ({"lang": "zh"}, "初始化 RelayTern 项目", "zh"), ({"lang": "en"}, "Set up the RelayTern project", "en")])
def test_approved_project_starts_with_the_board_language(flow, tmp_path, nexus_data, fake_init, body, message, lang):
    run, client = flow
    write_root(nexus_data, tmp_path)
    dest = tmp_path / "work" / "app"
    msg = run.store.append("codex", json.dumps(dict(action="create_project", name="Demo", path=str(dest), template="default")))
    url, sent = f"/api/chat/messages/{msg['id']}/create_project", dict(token=actions.proposal(run, msg)["token"], confirmed=True, **body)
    assert client.post(url, json={**sent, "lang": "fr"}).status_code == 422 and not fake_init
    assert client.post(url, json=sent).status_code == 200
    assert ("commit", "-m", message) in fake_init and reply.lang(dest / "runtime" / "nexus.db") == lang


def test_batch_rolls_back_invalid_second_task(dbp):
    with pytest.raises(db.NexusError, match="标题"):
        db.create_batch(dbp, {"T1": ("标题", "范围", []), "T2": ("", "范围", ["T1"])})
    assert not db.list_tasks(dbp, "", "all")


@pytest.mark.parametrize("mid", ["+1", "1.0", "１", "-1", "9007199254740992"])
def test_actions_only_accept_safe_message_ids(flow, mid):
    run, client = flow
    run.store.append("codex", PLAN)
    url = f"/api/chat/messages/{mid}"
    body = dict(token="", confirmed=True)
    for response in (client.get(url + "/plan"), client.post(url + "/import", json=body),
                     client.post(url + "/create_project", json=body)):
        assert response.status_code == 400 and "消息编号" in response.json()["error"]


def test_new_project_uses_lf(tmp_path, nexus_data, fake_init):
    write_root(nexus_data, tmp_path)
    dest = tmp_path / "demo"
    projects.create_project(nexus_data, "codex", "demo", str(dest), "default")
    for name in ("AGENTS.md", ".gitignore"):
        content = (dest / name).read_bytes()
        assert b"\n" in content and b"\r" not in content


FILES = sorted([".agents/plugins/nexus-demo/mcp_config.json", ".agents/plugins/nexus-demo/plugin.json", ".claude/settings.json", ".codex/config.toml",
                ".gitignore", ".mcp.json", ".nexus/CONFIRMED.md", ".nexus/auto.toml", ".nexus/auto/first.md", ".nexus/auto/implement.md",
                ".nexus/auto/review.md", ".nexus/chat.toml", "AGENTS.md", "CLAUDE.md", "start-nexus.bat"])  # 和接入命令写的一样


def test_real_git_staging_and_rollback_before_commit(tmp_path, nexus_data, monkeypatch):
    """只在临时目录里初始化和暂存，提交前核对分支、忽略规则、文件清单并注入失败。"""
    dest = tmp_path / "项目 1"
    write_root(nexus_data, tmp_path)
    git = projects._git

    def before_commit(path, *args):
        if args[0] in ("init", "add"):
            return git(path, *args)
        assert args[0] == "commit" and path.parent == tmp_path
        assert git(path, "symbolic-ref", "--short", "HEAD").strip() == b"main"
        assert git(path, "ls-files").decode().splitlines() == FILES
        assert git(path, "check-ignore", ".nexus/chat/test.jsonl", "runtime/test.log").splitlines() == [
            b".nexus/chat/test.jsonl", b"runtime/test.log"]
        raise db.NexusError("在提交前停止")

    monkeypatch.setattr(projects, "_git", before_commit)
    with pytest.raises(db.NexusError, match="在提交前停止"):
        projects.create_project(nexus_data, "codex", "demo", str(dest), "default")
    assert not list(tmp_path.iterdir()) and not projects.registry(nexus_data)


def test_real_initial_commit_and_mark_done(tmp_path, nexus_data, dbp):
    """真实 Git 集成，仅在允许执行临时仓库初始提交的环境里运行。"""
    dest = tmp_path / "app"
    dest.mkdir()
    write_root(nexus_data, tmp_path)
    projects.create_project(nexus_data, "codex", "demo", str(dest), "default")
    git = Git(dest)
    assert git._text("symbolic-ref", "--short", "HEAD").strip() == "main"
    assert git._text("ls-files").splitlines() == FILES
    assert not git.dirty()
    tid = db.create_task(dbp, "核对工作区", "无文件改动")
    _approve(dbp, git, tid)
    assert db.mark_done(dbp, git, tid)["status"] == "done"
    # 评审通过时渲染的任务卡不再被忽略，可以随一键提交一起 git add。
    assert git._text("status", "--porcelain", "--untracked-files=all").splitlines() == [
        f"?? .nexus/tasks/{db.fmt_id(tid)}.md"]


def test_new_project_gitignore_keeps_nexus_docs_trackable(tmp_path, nexus_data):
    """新项目的 .gitignore 只有 runtime/、.nexus/chat/ 和本机的 Claude 设置（T-154）：任务卡和 CONFIRMED.md 能被 git 看到，群聊记录仍被忽略。"""
    dest = tmp_path / "app"
    write_root(nexus_data, tmp_path)
    projects.create_project(nexus_data, "codex", "demo", str(dest), "default")
    assert (dest / ".gitignore").read_text(encoding="utf-8").splitlines() == ["runtime/", ".nexus/chat/", ".claude/settings.local.json"]
    assert projects.STEPS[3] == "写入 .gitignore（runtime/、.nexus/chat/、.claude/settings.local.json）"
    for name in (".nexus/CONFIRMED.md", ".nexus/tasks/T-001.md", ".nexus/chat/main.jsonl", "runtime/nexus.db", ".claude/settings.local.json"):
        (dest / name).parent.mkdir(parents=True, exist_ok=True)
        (dest / name).write_text("x\n", encoding="utf-8")
    git = Git(dest)
    status = git._text("status", "--porcelain", "--untracked-files=all").splitlines()
    assert sorted(line[3:] for line in status) == [".nexus/CONFIRMED.md", ".nexus/tasks/T-001.md"]
    ignored = git._text("status", "--porcelain", "--ignored", "--untracked-files=all").splitlines()
    assert sorted(line[3:] for line in ignored if line.startswith("!!")) == [
        ".claude/settings.local.json", ".nexus/chat/main.jsonl", "runtime/nexus.db"]
