"""T-064。隔离看板入口，不监听端口。Git 和 CLI 用进程内替身，GitHub 用 fake_gh。"""

import threading
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import uvicorn

from nexus import config, db, flow, web
from nexus.auto import notify, restart, routes, scheduler, starter
from nexus.auto.scheduler import load_settings
from nexus.chat import agents

from .test_notify import REPO, fake_gh, gh_calls, opened, requests  # noqa: F401
from .test_restart import crash


class Git:
    def __init__(self, project):
        self.project = self.main = project
        self.reads, self.changed, self.files = [], [], {notify.CONFIG: f'[github]\nrepo = "{REPO}"'}

    def _run(self, *args):
        if args[0] == "ls-tree":
            return f"100644 blob abc\t{args[-1]}\0".encode() if args[-1] in self.files else b""
        assert args[0] == "show"
        commit, rel = args[-1].split(":./")
        assert commit == self.head()
        self.reads.append(rel)
        return self.files[rel].encode()

    def _text(self, *args):
        if "status" in args:
            return "".join(f" M {p}\0" for p in self.changed)
        return ""

    def head(self):
        return "a" * 40

    fingerprint = snapshot = head

    def dirty(self):
        return False

    def handoff_packet(self, task, notes):
        return ""


@pytest.fixture
def env(tmp_path, dbp, nexus_data, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    cfg = config.Config(project, dbp, None, 45, 8765)
    git = Git(project)
    monkeypatch.setattr(flow, "_cache", {})  # 假 Git 的提交号是固定的，不能和别的测试共用缓存
    settings = scheduler.Settings(commands={("codex", "review"): ("fake",), ("claude", "implement"): ("fake",)},
                                  templates={"review": "{task}", "first": "{task}"})
    ctx = SimpleNamespace(git=git, cfg=cfg, settings=settings, calls=[])
    monkeypatch.setattr(scheduler, "Git", lambda p: git)
    monkeypatch.setattr(scheduler, "load_settings", lambda p: ctx.settings)
    monkeypatch.setattr(agents, "locate", lambda *a: ("fake", None))
    monkeypatch.setattr(web.usage.Poller, "start", lambda self: None)
    monkeypatch.setattr(notify.Notifier, "start", lambda n: None)
    monkeypatch.setattr(web.chat_routes, "mount", lambda *a: SimpleNamespace(data=SimpleNamespace(root=nexus_data), general=False))
    monkeypatch.setattr(config, "load", lambda **kw: cfg)
    made = []

    def make(*args, interval=None):
        a = scheduler.Auto(project, dbp, nexus_data, interval=interval)
        made.append(a)
        return a

    def start():
        a = make()
        n = notify.Notifier(a)
        n.sync()  # 挂载时即使线程已经运行，也不能提前发重启提醒
        n.startup()
        return a, n

    def invoke(a, agent, role, s, prompt, logfile, gen):
        assert git.reads
        ctx.calls.append((agent, role, prompt))
        db.claim(dbp, git, agent, prompt)
        if role == "review":
            db.submit(dbp, git, agent, prompt, "需修改", "fail", "修改说明")
        else:
            db.submit(dbp, git, agent, prompt, "实现完成")
        return None, ""

    monkeypatch.setattr(scheduler.Auto, "_invoke", invoke)
    monkeypatch.setattr(routes, "Auto", make)
    ctx.make, ctx.start = make, start
    yield ctx
    for a in made:
        a.close()


def review(env):
    path = env.cfg.db
    tid = db.create_task(path, "测试", "测试规格")
    db.claim(path, env.git, "claude", tid)
    db.submit(path, env.git, "claude", tid, "待评审")


def test_web_entry_starts_pending_review_after_lock(env, monkeypatch, nexus_data):
    review(env)
    app = web.create_app(env.cfg)
    assert not app.state.auto.enabled and not env.git.reads
    app.state.auto.close()
    called = threading.Event()
    invoke = scheduler.Auto._invoke

    def fake_cli(*args):
        result = invoke(*args)
        called.set()
        return result

    def serve(app, **kwargs):
        assert web.hub.board_lock(nexus_data, env.cfg.project) is None
        assert app.state.auto.enabled and called.wait(5)
        assert env.calls == [("codex", "review", "T-001")]

    monkeypatch.setattr(routes, "Auto", lambda *args: env.make(interval=0.1))
    monkeypatch.setattr(scheduler.Auto, "_invoke", fake_cli)
    monkeypatch.setattr(uvicorn, "run", serve)
    web.main(["--project", str(env.cfg.project)])
    assert env.git.reads == [".nexus/notify.toml"]


@pytest.mark.parametrize("action", ["off", "stop", "halt", "close", "crash"])
def test_only_once_per_process(env, fake_gh, action):
    a, n = env.start()
    assert a.enabled
    if action == "crash":
        crash(a)
    else:
        if action == "off":
            a.enable(False)
        if action == "stop":
            a.stop()
        if action == "halt":
            review(env)
            env.git.changed = ["AGENTS.md"]
            assert a.tick() is None and "AGENTS.md" in a.board_status()["halt"]
            env.git.changed = []
        if action != "close":
            n.startup()
            assert not a.enabled and a.tick() is None and not env.calls
        a.close()
    a, n = env.start()
    n.sync()
    assert a.enabled and n.config == (REPO, "") and not gh_calls(fake_gh)
    assert len(env.git.reads) == 1  # 提交号没变：重启、再开启都用缓存（T-099）


def test_project_lock_unavailable(env):
    owner, _ = env.start()
    other, n = env.start()
    assert owner.enabled and not other.enabled and "独占锁" in other.board_status()["halt"]
    assert not n.config and len(env.git.reads) == 1


@pytest.mark.parametrize("bad", ["missing", "toml", "counter"])
def test_startup_failure_no_retry_and_dedup(env, monkeypatch, fake_gh, bad):
    a, _ = env.start()
    crash(a)
    load = scheduler.load_settings
    if bad == "counter":
        (a.dir / "state.json").write_text("{", encoding="utf-8")
    else:
        monkeypatch.setattr(scheduler, "load_settings", load_settings)
        if bad == "toml":
            env.git.files[flow.AUTO] = "bad ["
            flow._cache.clear()
    for _ in range(2):
        a, n = env.start()
        assert not a.enabled
        assert {"missing": "未配置自动流转", "toml": "auto.toml", "counter": "计数文件"}[bad] in a.board_status()["halt"]
        n.sync()
        n.sync()
        a.close()
    assert len(opened(fake_gh)) == (0 if bad == "missing" else 1)
    monkeypatch.setattr(scheduler, "load_settings", load)
    (a.dir / "state.json").unlink(missing_ok=True)
    a, n = env.start()
    assert a.enabled
    n.sync()
    if bad == "missing":
        assert not gh_calls(fake_gh)
    else:
        assert "自动流转没能开启" in opened(fake_gh)[0]["title"]
        assert requests(fake_gh)[-1] == ("PATCH", f"repos/{REPO}/issues/1")


@pytest.mark.parametrize("reason", ["paused", "limit", "daily", "protected"])
def test_startup_preserves_dispatch_checks(env, dbp, reason):
    review(env)
    before = env.make()
    if reason == "paused":
        before._pause("T-001", "等待人工处理")
    elif reason == "limit":
        until = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        db.set_agent_limit(dbp, "codex", until, "人工限流")
    elif reason == "daily":
        before._update(lambda st: st.update(day=date.today().isoformat(), runs=env.settings.daily_runs))
    else:
        env.git.changed = [".nexus/notify.toml"]
    before.close()
    a, _ = env.start()
    assert a.tick() is None and not env.calls
    if reason == "protected":
        assert not a.enabled and ".nexus/notify.toml" in a.board_status()["halt"]
    else:
        assert a.enabled


@pytest.mark.parametrize("role", ["review", "first"])
def test_interrupted_needs_human_then_closes(env, dbp, fake_gh, role):
    a, _ = env.start()
    if role == "review":
        review(env)
        a._update(lambda st: st["rounds"].update({"T-001": 2}))
    else:
        starter.create(a, dict(title="测试", spec="测试规格", implementer="claude", auto_start=True))
    agent = "codex" if role == "review" else "claude"
    restart.record(a, a._tasks()[0], role, agent)
    db.claim(dbp, env.git, agent, 1)
    crash(a)
    for _ in range(2):
        a, n = env.start()
        assert a.enabled and a.tick() is None and a.board_status()["interrupted"] == "T-001"
        n.sync()
        n.sync()
        crash(a)
    a, n = env.start()
    assert len(opened(fake_gh)) == 1 and "释放并继续" in opened(fake_gh)[0]["body"]
    assert not env.calls
    restart.recover(a, 1)
    with pytest.raises(db.NexusError):
        restart.recover(a, 1)
    assert a._tasks()[0]["first"] in (None, 0)
    if role == "review":
        assert a.state["rounds"]["T-001"] == 1
    n.sync()
    assert requests(fake_gh)[-1] == ("PATCH", f"repos/{REPO}/issues/1")
    assert a.tick() == f"{agent} {role} T-001"


def test_human_claim_not_interrupted(env, dbp, fake_gh):
    a, _ = env.start()
    review(env)
    db.claim(dbp, env.git, "codex", 1)
    crash(a)
    a, n = env.start()
    assert not a.board_status()["interrupted"]
    n.sync()
    assert not gh_calls(fake_gh)
    with pytest.raises(db.NexusError):
        restart.recover(a, 1)


def test_new_claim_is_not_released_by_stale_recovery(env, dbp):
    a, _ = env.start()
    review(env)
    restart.record(a, a._tasks()[0], "review", "codex")
    db.claim(dbp, env.git, "codex", 1)
    crash(a)
    a, _ = env.start()
    assert restart.interrupted(a) == "T-001"
    db.release(dbp, env.git, 1)
    db.claim(dbp, env.git, "codex", 1)
    assert not restart.interrupted(a)
    with pytest.raises(db.NexusError):
        restart.recover(a, 1)
    assert a._tasks()[0]["status"] == "reviewing"
