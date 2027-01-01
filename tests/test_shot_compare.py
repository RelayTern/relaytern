"""T-089 审查页的画面对比（nexus/shots.py）：测试通过后收哪些图、两个只读接口。页面的显示在 test_v5_shots.js。

测试命令是假的（fake_tests.py 的 shot 写一张小 PNG），不启动浏览器，也不读真实的 runtime/shots/。
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from nexus import db as nx, shots
from nexus.gitops import Git

from .conftest import commit_all
from .fake_tests import png
from .test_auto import app_client, fake_clis, make, project, status, to_review  # noqa: F401
from .test_checks import REVIEW, TEST, enable_tests, paused, real_test_process, result, use  # noqa: F401
from .test_checks_board import RUN, board, finished, to_approve  # noqa: F401

A, B = "workbench-2560.png", "git-1280.png"


@pytest.fixture
def source(tmp_path) -> Path:
    path = tmp_path / "work" / "runtime" / "shots"
    path.mkdir(parents=True)
    return path


def collect(source: Path, before, tmp_path: Path) -> tuple[dict, dict[str, bytes]]:
    dest = tmp_path / "T-001" / "shots"
    dest.parent.mkdir(exist_ok=True)
    got = shots.collect(source.parents[1], before, dest)
    return got, {p.name: p.read_bytes() for p in dest.iterdir()} if dest.is_dir() else {}


# ---------- 收哪些图 ----------


def test_only_images_made_by_this_run_are_collected(source, tmp_path):
    for name in (A, B):
        (source / name).write_bytes(png("旧"))
    before = shots.existing(tmp_path / "work")
    assert collect(source, before, tmp_path) == ({"files": [], "note": ""}, {})  # 测试没有写新图：旧图不收，也不算问题
    (source / A).unlink()
    (source / A).write_bytes(png("旧"))  # 内容一样，但是这次重新截的
    (source / "tasks-light-1280.png").write_bytes(png("新"))
    assert collect(source, before, tmp_path) == ({"files": ["tasks-light-1280.png", A], "note": ""}, {A: png("旧"), "tasks-light-1280.png": png("新")})
    got, saved = collect(source, shots.existing(tmp_path / "work"), tmp_path)
    assert got["files"] == [] and saved == {}  # 上一次收的先清掉


@pytest.mark.parametrize("name, data", [
    (B, b"MZ this is a program"), (B, b"<html>\x89PNG\r\n\x1a\n"), (B, b""), (B, png()[:-1]), (B, png() + b"<script>"),  # 改名的、截断的、后面加了东西的
    (B, png(size=shots.MAX_BYTES + 1)),  # 真 PNG，但超过 3 MB
    ("Git-1280.png", png()), ("git.png", png()), ("git-1280.png.exe", png()), ("git-1280.jpg", png()), ("画面-1280.png", png()), ("a-b-c-1280.png", png())])
def test_unexpected_files_are_not_collected(source, tmp_path, name, data):
    (source / A).write_bytes(png(size=shots.MAX_BYTES))  # 正好 3 MB 的照收
    (source / name).write_bytes(data)
    got, saved = collect(source, {}, tmp_path)
    assert got["files"] == list(saved) == [A] and name in got["note"] and "1 个新文件没有收" in got["note"]


@pytest.mark.host  # 要建硬链接，沙箱里没有权限
def test_links_and_folders_are_not_followed(source, tmp_path):
    secret = tmp_path / "secret.png"
    secret.write_bytes(png("别处的图"))
    os.link(secret, source / A)
    (source / B).mkdir()
    assert collect(source, {}, tmp_path)[1] == {}


def test_symlinks_are_not_followed(source, tmp_path):
    secret = tmp_path / "secret.png"
    secret.write_bytes(png("别处的图"))
    try:
        (source / A).symlink_to(secret)
    except OSError:
        pytest.skip("当前系统账户不能建符号链接")
    got, saved = collect(source, {}, tmp_path)
    assert saved == {} and A in got["note"]
    assert shots._png(source / A) is None


@pytest.mark.host  # 两组都要建目录联接，沙箱里没有权限
@pytest.mark.parametrize("level", ["shots", "runtime"])
def test_linked_source_folder_is_ignored(source, tmp_path, level):
    """runtime/shots/ 或者 runtime/ 是链接（Windows 上用不需要权限的目录联接）：当作没有截图。"""
    (source / A).write_bytes(png())
    link, target = (source, tmp_path / "elsewhere") if level == "shots" else (source.parent, tmp_path / "elsewhere")
    shutil.move(link, target)
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True, timeout=30)
    else:
        link.symlink_to(target, target_is_directory=True)
    assert (source / A).is_file() and shots.existing(tmp_path / "work") == {}
    assert collect(source, {}, tmp_path) == ({"files": [], "note": ""}, {})


def test_at_most_twenty_four_images(source, tmp_path):
    for i in range(26):
        (source / f"git-{1000 + i}.png").write_bytes(png())
    got, saved = collect(source, {}, tmp_path)
    assert len(saved) == len(got["files"]) == shots.MAX_FILES == 24 and "2 个新文件没有收" in got["note"]


def test_unreadable_source_collects_nothing(source, tmp_path, monkeypatch):
    (source / A).write_bytes(png())
    got, saved = collect(source, None, tmp_path)  # 测试开始前就读不了，分不清新旧
    assert got["files"] == [] and saved == {} and got["note"].startswith("复制截图失败：读不了")

    def denied(self):
        raise PermissionError(13, "拒绝访问")

    monkeypatch.setattr(Path, "iterdir", denied)
    assert shots.existing(tmp_path / "work") is None


# ---------- 跟着全量测试走 ----------


def test_passing_run_keeps_its_new_images(make, project, dbp):  # noqa: F811
    enable_tests(project, f"shot {A} 新", "pass")
    old = project / "runtime" / "shots" / B
    old.parent.mkdir(parents=True)
    old.write_bytes(png("旧"))
    auto = make()
    tid = to_review(dbp, project)
    assert [auto.tick(), auto.tick()] == [REVIEW, TEST] and status(dbp, tid) == "approve"
    assert result(auto)["shots"] == {"files": [A], "note": ""}
    folder = auto.dir / "T-001" / "shots"
    assert [p.name for p in folder.iterdir()] == [A] and (folder / A).read_bytes() == png("新")
    commit_all(project, "feat: 改版本 (T-001)")
    nx.mark_done(dbp, Git(project), tid)
    auto.clean(["T-001"])
    assert not folder.parent.exists()  # 清理日志时一起删除


def test_failed_run_keeps_no_images(make, project, dbp):  # noqa: F811
    enable_tests(project, f"shot {A}", "fail")
    auto = make()
    to_review(dbp, project)
    auto.tick(), auto.tick()
    assert result(auto)["state"] == "fail" and "shots" not in result(auto) and not (auto.dir / "T-001" / "shots").exists()


def test_copy_failure_does_not_change_the_result(make, project, dbp):  # noqa: F811
    enable_tests(project, f"shot {A}", "pass")
    auto = make()
    tid = to_review(dbp, project)
    auto.tick()
    (auto.dir / "T-001" / "shots").write_text("占着位置的文件", encoding="utf-8")
    assert auto.tick() == TEST
    r = result(auto)
    assert (r["state"], status(dbp, tid), paused(auto)) == ("pass", "approve", "")
    assert r["shots"]["files"] == [] and r["shots"]["note"].startswith("复制截图失败：")


def test_project_without_screenshots_is_unchanged(make, project, dbp):  # noqa: F811
    enable_tests(project, "pass")
    auto = make()
    to_review(dbp, project)
    auto.tick(), auto.tick()
    assert result(auto)["state"] == "pass" and result(auto)["shots"] == {"files": [], "note": ""}
    assert not (project / "runtime").exists() and not (auto.dir / "T-001" / "shots").exists()


# ---------- 两个只读接口 ----------


def run_tests(app, client, project, tid: int, *mode: str) -> dict:  # noqa: F811
    use(project, *mode)
    assert client.post(RUN.replace("T-001", nx.fmt_id(tid))).status_code == 200
    finished(app)
    return listing(client, tid)


def listing(client, tid) -> dict:
    response = client.get(f"/api/tasks/{tid}/shots")
    assert response.status_code == 200, response.text
    return response.json()


def finish(dbp, project, tid: int) -> None:  # noqa: F811
    commit_all(project, f"feat: {tid}")
    nx.mark_done(dbp, Git(project), tid)


def next_task(dbp, project, path: str) -> int:  # noqa: F811
    """再走一个任务到待人工确认，改动是新建 path。"""
    g, tid = Git(project), nx.create_task(dbp, "下一个", "## 验收标准\n- 通过")
    nx.claim(dbp, g, "claude", tid)
    (project / path).parent.mkdir(parents=True, exist_ok=True)
    (project / path).write_text("x\n", encoding="utf-8")
    nx.submit(dbp, g, "claude", tid, "完成")
    nx.claim(dbp, g, "codex", tid)
    nx.submit(dbp, g, "codex", tid, "通过", verdict="pass")
    return tid


def test_listing_compares_with_latest_done_task_that_has_images(board, project, dbp):  # noqa: F811
    app, c = board
    to_approve(dbp, project)
    first = run_tests(app, c, project, 1, f"shot {A} 一", f"shot {B} 一", "pass")
    assert first == {"before": None, "note": "", "shots": [{"name": B, "status": "new"}, {"name": A, "status": "new"}]}  # 没有旧图可比
    finish(dbp, project, 1)
    assert next_task(dbp, project, "nothing.py") == 2  # 完成了，但没有截图：不拿来对照
    assert run_tests(app, c, project, 2, "pass") == {"before": None, "note": "这次没有改页面（nexus/static/）", "shots": []}
    finish(dbp, project, 2)
    assert next_task(dbp, project, "nexus/static/v5.html") == 3
    third = run_tests(app, c, project, 3, f"shot {A} 三", f"shot {B} 一", "shot tasks-1280.png 三", "pass")
    assert third == {"before": "T-001", "note": "", "shots": [
        {"name": B, "status": "same"}, {"name": "tasks-1280.png", "status": "new"}, {"name": A, "status": "changed"}]}
    finish(dbp, project, 3)
    assert listing(c, 3) == third and listing(c, "T-001") == first  # 完成以后只和比它早完成的对照


def test_listing_says_why_there_are_no_images(board, project, dbp):  # noqa: F811
    app, c = board
    assert next_task(dbp, project, "nexus/static/v5.html") == 1
    assert listing(c, 1) == {"before": None, "shots": [], "note": "全量测试还没有通过，通过后才有截图"}
    got = run_tests(app, c, project, 1, "pass")
    assert got["shots"] == [] and got["note"].startswith("改了页面，但测试没有生成截图：可能是找不到 Edge 或 Chrome")
    got = run_tests(app, c, project, 1, "write runtime/shots/git-1280.png", "pass")
    assert got["shots"] == [] and "1 个新文件没有收" in got["note"]
    assert run_tests(app, c, project, 1, f"shot {A}", "pass")["shots"] == [{"name": A, "status": "new"}]
    nx.reject(dbp, 1, "打回")  # 图片还在，但不是当前这份改动的
    assert (app.state.auto.dir / "T-001" / "shots" / A).is_file()
    assert listing(c, 1) == {"before": None, "shots": [], "note": "全量测试还没有通过，通过后才有截图"}


def test_listing_without_tests_config(app_client, project, dbp):  # noqa: F811
    to_approve(dbp, project)
    assert listing(app_client[1], 1) == {"before": None, "shots": [], "note": "这个项目没有配置全量测试，不会自动截图"}
    (project / ".nexus" / "auto.toml").unlink()
    assert listing(app_client[1], 1)["note"] == "这个项目没有配置全量测试，不会自动截图"


def test_image_is_served_with_safe_headers(board, project, dbp):  # noqa: F811
    app, c = board
    to_approve(dbp, project)
    run_tests(app, c, project, 1, f"shot {A} 图", "pass")
    for tid in ("1", "T-001"):
        r = c.get(f"/api/tasks/{tid}/shots/{A}")
        assert r.status_code == 200 and r.content == png("图") and r.headers["content-type"] == "image/png"
        assert r.headers["x-content-type-options"] == "nosniff" and r.headers["content-security-policy"] == "default-src 'none'"


def test_bad_task_or_file_names_are_refused(board, project, dbp):  # noqa: F811
    app, c = board
    to_approve(dbp, project)
    run_tests(app, c, project, 1, f"shot {A}", "pass")
    folder = app.state.auto.dir / "T-001"
    (folder.parent / A).write_bytes(png("上级目录里的图"))
    (folder / A).write_bytes(png("上级目录里的图"))
    (folder / "shots" / "fake-1280.png").write_bytes(b"not a png")
    for tid in ("2", "T-002", "999999999", "0", "abc", "-1", "1.0", "T-", "²", "9" * 30, "..", "%2e%2e", "..%5c..", "T-001%5c.."):
        for path in (f"/api/tasks/{tid}/shots", f"/api/tasks/{tid}/shots/{A}"):
            assert c.get(path).status_code in (400, 404), path
    for name in ("tests.json", "%2e%2e%5c", f"..%5c{A}",  # 「..」和空文件名会先被客户端规整成别的地址，到不了这个接口 f"..%2f{A}", f"%2e%2e%2f{A}", f"..%2f..%2f{A}", f"x%5c..%5c{A}", A.upper(), A + "%20", A + ".", A + "%00",
                 f"{A}:stream", "C:%5cWindows%5cwin.ini", "none-1280.png", "fake-1280.png"):
        assert c.get(f"/api/tasks/1/shots/{name}").status_code in (400, 404), name
    assert c.post("/api/tasks/1/shots", json={}).status_code == 400  # 只读：没有写接口


def test_missing_database_is_404(board, project, dbp):  # noqa: F811
    for file in dbp.parent.iterdir():
        file.unlink()
    assert board[1].get("/api/tasks/1/shots").status_code == 404 and not dbp.exists()
