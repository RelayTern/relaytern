"""SPEC 第 1、2 节配置校验（从已删除的 spike 测试中迁出）。"""

from pathlib import Path

import pytest

from nexus import config

ROOT = Path(__file__).resolve().parents[1]


def _env(tmp_path, **kw):
    env = {"NEXUS_PROJECT": str(ROOT), "NEXUS_DB": str(tmp_path / "n.db"), "NEXUS_AGENT": "agy"}
    env.update(kw)
    return {k: v for k, v in env.items() if v is not None}


def test_config_defaults(tmp_path):
    cfg = config.load(env=_env(tmp_path))
    assert cfg.agent == "agy" and cfg.stale_min == 45 and cfg.web_port == 8765


def test_config_db_dir_created(tmp_path):
    cfg = config.load(env=_env(tmp_path, NEXUS_DB=str(tmp_path / "a" / "b" / "n.db")))
    assert cfg.db.parent.is_dir()


@pytest.mark.parametrize(
    "overrides",
    [
        {"NEXUS_AGENT": "gpt"},
        {"NEXUS_AGENT": None},
        {"NEXUS_DB": r"\\server\share\nexus.db"},
        {"NEXUS_DB": r"\\wsl.localhost\Ubuntu\nexus.db"},
        {"NEXUS_DB": "//server/share/nexus.db"},
        {"NEXUS_STALE_MIN": "abc"},
    ],
)
def test_config_rejects(tmp_path, overrides):
    with pytest.raises(config.ConfigError):
        config.load(env=_env(tmp_path, **overrides))


def test_config_web_does_not_need_agent(tmp_path):
    assert config.load(require_agent=False, env=_env(tmp_path, NEXUS_AGENT=None)).agent is None


def test_discover_nearest_attached_project(tmp_path, monkeypatch):
    project = tmp_path / "nested"
    cwd = project / "child" / "src"
    cwd.mkdir(parents=True)
    for root in (tmp_path, project):
        (root / ".git").mkdir()
        (root / ".nexus").mkdir()
    (cwd.parent / ".git").mkdir()
    (cwd / ".nexus").mkdir()
    monkeypatch.chdir(cwd)
    cfg = config.load(env={"NEXUS_AGENT": "agy"})
    assert cfg.project == project
    assert cfg.db == project / "runtime/nexus.db"


def test_discovery_without_attached_ancestor(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    monkeypatch.chdir(tmp_path)
    # 即使 pytest 临时目录位于已接入的仓库中，本例也有独立的祖先环境。
    exists = Path.exists
    monkeypatch.setattr(Path, "exists", lambda p: p.is_relative_to(tmp_path) and exists(p))
    with pytest.raises(config.ConfigError, match="请在已接入 RelayTern 的项目中运行，或设置 NEXUS_PROJECT"):
        config.load(env={"NEXUS_AGENT": "agy"})


def test_explicit_project_wins_over_cwd(tmp_path, monkeypatch):
    monkeypatch.chdir(ROOT)
    (tmp_path / ".git").mkdir()
    assert config.load(env=_env(tmp_path, NEXUS_PROJECT=str(tmp_path))).project == tmp_path


@pytest.mark.parametrize(("folder", "expected"), [
    ("CGM", "cgm"),
    ("demo-b", "demo-b"),
    ("接入 demo", "demo"),
    ("My_App 2!", "my-app-2"),
    ("--A--B--", "a-b"),
    ("中文项目", ""),
    ("ＡＢ１２", ""),
    ("!!!", ""),
    ("K", ""),
])
def test_project_slug(folder, expected):
    assert config.project_slug(Path("F:/work") / folder) == expected
