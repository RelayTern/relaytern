"""T-035：看板一键推送（真实的临时 git 仓库 + 本地临时裸仓库当 origin；不联网，gh 用替身）。"""

import subprocess
from pathlib import Path

import pytest

from nexus import commit, config, exe, push, web
from nexus.db import NexusError

from .conftest import board, git

FAKE_GH = "C:/fake/bin/gh.exe"
needs_push = pytest.mark.host  # fixture origin 要真的 git push 到本地裸仓库，git 靠 sh 启动接收的一端，沙箱里启动不了 sh


@pytest.fixture
def origin(repo, tmp_path) -> tuple[Path, str]:
    """裸仓库 origin，当前分支已推送并设置上游。返回 (裸仓库, 分支名)。"""
    bare = tmp_path / "origin.git"
    br = git(repo, "symbolic-ref", "--short", "HEAD").strip()  # 模板按本机的默认分支名建，这里的裸仓库不读本机配置：明确用同一个名字
    git(tmp_path, "init", "-q", "--bare", "-b", br, str(bare))
    git(repo, "remote", "add", "origin", str(bare))
    git(repo, "push", "-q", "-u", "origin", br)
    return bare, br


@pytest.fixture
def client(dbp, repo):
    cfg = config.Config(project=repo, db=dbp, agent=None, stale_min=45, web_port=8765)
    with board(web.create_app(cfg)) as c:
        yield c


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch, tmp_path):
    """不受本机环境和全局 / 系统 git 配置（URL 重写、全局钩子、core.sshCommand 等）影响。"""
    for k in ("GIT_SSH_COMMAND", "GIT_SSH", "GIT_ASKPASS", "SSH_ASKPASS", "GH_HOST"):
        monkeypatch.delenv(k, raising=False)
    (tmp_path / "empty.gitconfig").write_text("", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "empty.gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


def _work(repo, n=2, prefix="f"):
    for i in range(n):
        (repo / f"{prefix}{i}.txt").write_text(f"{i}\n", encoding="utf-8")
        git(repo, "add", "--", f"{prefix}{i}.txt")  # 只提交这个文件（看板启动时会生成 .nexus/chat.toml）
        git(repo, "commit", "-q", "--no-verify", "-m", f"{prefix} commit {i}")


def _refs(path) -> str:
    return git(path, "for-each-ref", "--format=%(refname) %(objectname)")


def _post(client, confirmed=True, public_ok=True, target=None, **kw):
    """像页面一样：先取 preview 的 target（人看到的目标），再带上它推送。"""
    target = target or client.get("/api/push/preview").json()["target"]
    return client.post("/api/push", json={"confirmed": confirmed, "public_ok": public_ok, "target": target}, **kw)


def _target(g):
    return push.preview(g)["target"]


def _refused(client, repo, bare, reason, **kw):
    """前置检查不通过：400 + 对应原因；裸仓库和本地引用都没有变化。"""
    before = (_refs(bare), _refs(repo))
    r = _post(client, **kw)
    assert r.status_code == 400, r.text
    assert reason in r.json()["error"] and "没有执行推送" in r.json()["error"]
    assert (_refs(bare), _refs(repo)) == before
    return r.json()["error"]


def _fake_gh(monkeypatch, *, rc=0, out=b"", err=b"", exc=None):
    """gh 替身：agents.locate 返回假路径；对它的 subprocess.run 调用被记录并按参数返回，其他调用照常执行。"""
    calls, real = [], subprocess.run
    monkeypatch.setattr(push.agents, "locate", lambda name, untrusted=(): (FAKE_GH, None))

    def run(argv, **kw):
        if argv[0] != FAKE_GH:
            return real(argv, **kw)
        calls.append((argv, kw))
        if exc:
            raise exc
        return subprocess.CompletedProcess(argv, rc, out, err)

    monkeypatch.setattr(push.subprocess, "run", run)
    return calls


# ---------- 1–2 正常推送、只推当前分支 ----------

@needs_push
def test_normal_push(client, repo, origin):
    bare, br = origin
    _work(repo)
    git(repo, "tag", "v-local")
    s = client.get("/api/push/status").json()
    assert s == {"branch": br, "remote": "origin", "upstream": br, "ahead": 2, "behind": 0, "problem": None}
    p = client.get("/api/push/preview").json()
    assert p["problems"] == [] and p["remote_url"] == str(bare) and p["visibility"] == "unknown"
    assert [c["subject"] for c in p["commits"]] == ["f commit 1", "f commit 0"] and p["more_commits"] == 0
    assert sorted(p["files"]) == ["f0.txt", "f1.txt"] and p["more_files"] == 0
    r = _post(client)
    assert r.status_code == 200, r.text
    assert r.json()["ahead"] == 0 and r.json()["pushed"] == 2 and r.json()["problem"] == "没有要推送的提交"
    assert git(bare, "rev-parse", f"refs/heads/{br}") == git(repo, "rev-parse", "HEAD")
    assert git(bare, "tag") == "" and "v-local" in git(repo, "tag")
    assert client.get("/api/push/status").json()["ahead"] == 0


@needs_push
def test_only_current_branch(client, repo, origin):
    bare, br = origin
    git(repo, "checkout", "-q", "-b", "other")
    _work(repo, 1, "o")
    git(repo, "push", "-q", "origin", "other")
    _work(repo, 1, "p")  # other 本地又有一个没推的提交
    git(repo, "checkout", "-q", br)
    _work(repo, 1)
    other = git(bare, "rev-parse", "refs/heads/other")
    assert _post(client).status_code == 200
    assert git(bare, "rev-parse", "refs/heads/other") == other != git(repo, "rev-parse", "other")
    assert git(bare, "rev-parse", f"refs/heads/{br}") == git(repo, "rev-parse", "HEAD")


@needs_push
def test_limits_reported(client, repo, origin, monkeypatch):
    monkeypatch.setattr(push, "MAX_COMMITS", 1)
    monkeypatch.setattr(push, "MAX_FILES", 1)
    _work(repo, 3)
    p = client.get("/api/push/preview").json()
    assert (len(p["commits"]), p["more_commits"], len(p["files"]), p["more_files"]) == (1, 2, 1, 2)


# ---------- 3 前置检查 1–6 ----------

@needs_push
def test_check1_detached(client, repo, origin):
    bare, _ = origin
    _work(repo, 1)
    git(repo, "checkout", "-q", "--detach")
    assert client.get("/api/push/status").json()["problem"].startswith("当前不在任何分支上")
    _refused(client, repo, bare, "detached HEAD")


@needs_push
@pytest.mark.parametrize("how", ["unset", "merge_not_heads", "remote_dot"])
def test_check2_no_upstream(client, repo, origin, how):
    bare, br = origin
    _work(repo, 1)
    if how == "unset":
        git(repo, "branch", "--unset-upstream")
    elif how == "merge_not_heads":
        git(repo, "config", f"branch.{br}.merge", "refs/tags/v1")
    else:
        git(repo, "config", f"branch.{br}.remote", ".")
    _refused(client, repo, bare, "没有设置上游远程分支")


@needs_push
def test_check2_mirror_remote(client, repo, origin):
    bare, _ = origin
    _work(repo, 1)
    git(repo, "config", "remote.origin.mirror", "true")
    _refused(client, repo, bare, "镜像推送")


@needs_push
def test_check3_nothing_to_push(client, repo, origin):
    bare, _ = origin
    assert client.get("/api/push/status").json()["ahead"] == 0
    _refused(client, repo, bare, "没有要推送的提交")


@needs_push
def test_check4_behind(client, repo, origin, tmp_path):
    bare, br = origin
    other = tmp_path / "other"
    git(tmp_path, "clone", "-q", str(bare), str(other))
    git(other, "config", "user.name", "O")
    git(other, "config", "user.email", "o@example.invalid")
    _work(other, 1, "x")
    git(other, "push", "-q", "origin", br)
    _work(repo, 1)
    git(repo, "fetch", "-q", "origin")  # 本地记录里远程有新提交
    s = client.get("/api/push/status").json()
    assert (s["ahead"], s["behind"]) == (1, 1)
    _refused(client, repo, bare, "请先在命令行拉取并合并")


@needs_push
@pytest.mark.parametrize("confirmed", [False, "true", 1, None])
def test_check5_not_confirmed(client, repo, origin, confirmed):
    bare, _ = origin
    _work(repo, 1)
    _refused(client, repo, bare, "我已确认要推送这些提交", confirmed=confirmed)


@needs_push
@pytest.mark.parametrize("public_ok", [False, "true", 1, None])
@pytest.mark.parametrize("vis", ["public", "unknown"])
def test_check6_not_private_needs_public_ok(client, repo, origin, monkeypatch, vis, public_ok):
    bare, _ = origin
    _work(repo, 1)
    monkeypatch.setattr(push, "visibility", lambda g, urls: (vis, "替身"))
    _refused(client, repo, bare, "仍然推送", public_ok=public_ok)


@needs_push
def test_check6_private_needs_no_public_ok(client, repo, origin, monkeypatch):
    bare, br = origin
    _work(repo, 1)
    monkeypatch.setattr(push, "visibility", lambda g, urls: ("private", "替身"))
    assert _post(client, public_ok=False).status_code == 200
    assert git(bare, "rev-parse", f"refs/heads/{br}") == git(repo, "rev-parse", "HEAD")


@needs_push
def test_missing_body_fields_refused(client, repo, origin):
    bare, _ = origin
    _work(repo, 1)
    before = _refs(bare)
    r = client.post("/api/push", json={})
    assert r.status_code == 400 and "我已确认要推送这些提交" in r.json()["error"] and push.CHANGED in r.json()["error"]
    assert _refs(bare) == before


# ---------- 4 远程拒绝 ----------

@needs_push
def test_remote_rejects(client, repo, origin, tmp_path):
    bare, br = origin
    other = tmp_path / "other"
    git(tmp_path, "clone", "-q", str(bare), str(other))
    git(other, "config", "user.name", "O")
    git(other, "config", "user.email", "o@example.invalid")
    _work(other, 1, "x")
    git(other, "push", "-q", "origin", br)
    _work(repo, 1)
    s = client.get("/api/push/status").json()
    assert (s["ahead"], s["behind"], s["problem"]) == (1, 0, None)  # 本地记录里远程没有新提交
    before_bare, before_local = _refs(bare), _refs(repo)
    r = _post(client)
    assert r.status_code == 400
    err = r.json()["error"]
    assert push.REJECTED in err and "rejected" in err
    assert _refs(bare) == before_bare and _refs(repo) == before_local  # 本地远程跟踪分支没变：没有同步远程


@needs_push
def test_push_failure_not_retried(client, repo, origin, monkeypatch):
    """其他失败（如 pre-push 钩子）：400 + git 输出，只调用一次推送。"""
    _work(repo, 1)
    hook = repo / ".git" / "hooks" / "pre-push"
    hook.write_text("#!/bin/sh\necho PRE-PUSH-SAYS-NO >&2\nexit 1\n", encoding="utf-8", newline="\n")
    hook.chmod(0o755)
    calls, real = [], subprocess.run
    monkeypatch.setattr(push.subprocess, "run", lambda argv, **kw: (calls.append(argv) if "push" in argv[:4] else None,
                                                                     real(argv, **kw))[1])
    r = _post(client)
    assert r.status_code == 400 and "PRE-PUSH-SAYS-NO" in r.json()["error"] and "没有重试" in r.json()["error"]
    assert len(calls) == 1


@needs_push
def test_push_timeout(dbp, gitops, repo, origin, monkeypatch):
    _work(repo, 1)
    real = subprocess.run

    def fake(argv, **kw):
        if argv[3:4] == ["push"]:
            raise subprocess.TimeoutExpired(argv, kw["timeout"], output=b"A" * 5000 + b"OUT", stderr=b"ERR")
        return real(argv, **kw)

    monkeypatch.setattr(push.subprocess, "run", fake)
    with pytest.raises(NexusError) as ei:
        push.push(gitops, True, True, _target(gitops))
    assert "超过 120 秒" in str(ei.value) and "OUT" in str(ei.value) and "ERR" in str(ei.value)
    assert "A" * 2001 not in str(ei.value)


@needs_push
def test_rejection_detected_before_truncation(gitops, repo, origin, monkeypatch):
    """拒绝标记在完整输出的开头、被后面的长输出挤出最后 2000 字时，仍然识别为远程拒绝。"""
    _work(repo, 1)
    real = subprocess.run

    def fake(argv, **kw):
        if argv[3:4] == ["push"]:
            out = b"To origin\n!\trefs/heads/a:refs/heads/a\t[rejected] (fetch first)\nDone\n"
            return subprocess.CompletedProcess(argv, 1, out, b"hint: " + b"y" * 5000)
        return real(argv, **kw)

    monkeypatch.setattr(push.subprocess, "run", fake)
    with pytest.raises(NexusError) as ei:
        push.push(gitops, True, True, _target(gitops))
    assert push.REJECTED in str(ei.value) and "[rejected]" not in str(ei.value) and "y" * 2000 in str(ei.value)


@needs_push
def test_failure_output_hides_credentials(client, repo, origin, monkeypatch):
    """钩子或 git 的错误输出里的凭据（地址里的用户信息、GitHub 令牌）不返回给看板；超时时同样处理。"""
    _work(repo, 1)
    tok = "ghp_" + "A1b2" * 9
    hook = repo / ".git" / "hooks" / "pre-push"
    hook.write_text(f"#!/bin/sh\necho 'fatal: https://user:s3cret@example.invalid/o/r.git {tok}' >&2\nexit 1\n",
                    encoding="utf-8", newline="\n")
    hook.chmod(0o755)
    r = _post(client)
    err = r.json()["error"]
    assert r.status_code == 400 and "https://***@example.invalid/o/r.git" in err
    assert "s3cret" not in err and tok not in err and "user:" not in err
    real = subprocess.run

    def fake(argv, **kw):
        if argv[3:4] == ["push"]:
            raise subprocess.TimeoutExpired(argv, 120, output=b"https://x-access-token:s3cret@github.com/o/r", stderr=tok.encode())
        return real(argv, **kw)

    monkeypatch.setattr(push.subprocess, "run", fake)
    err = _post(client).json()["error"]
    assert "超过 120 秒" in err and "https://***@github.com/o/r" in err and "s3cret" not in err and tok not in err


@needs_push
def test_config_values_masked_in_responses(client, repo, origin):
    """branch.<分支>.remote 本身是带密码的地址时，status、preview 和推送的 400 都不把密码返回给看板。"""
    bare, br = origin
    _work(repo, 1)
    tok = "ghp_" + "Z9y8" * 9
    for remote in ("https://user:s3cret@example.invalid/o/r.git", tok):
        git(repo, "config", f"branch.{br}.remote", remote)
        s, p = client.get("/api/push/status").json(), client.get("/api/push/preview").json()
        err = _refused(client, repo, bare, "没有执行推送")
        for text in (str(s), str(p), err):
            assert "s3cret" not in text and tok not in text and "user:" not in text, text
        assert s["problem"] and "***" in s["remote"] and "***" in s["problem"] and "***" in err


@needs_push
@pytest.mark.parametrize("bad", ["log", "diff"])
def test_preflight_git_failure_masked_and_truncated(client, gitops, repo, origin, monkeypatch, bad):
    """预检里 git log / diff 失败：400 + 中文原因 + 先脱敏再截断的最后 2000 字，不推送。"""
    bare, _ = origin
    _work(repo, 1)
    target, real = _target(gitops), push.Git._run

    def fake(self, *args):
        if args[0] == bad:
            raise NexusError("git 执行失败：" + "q" * 5000 + " https://user:s3cret@example.invalid/o/r TAIL")
        return real(self, *args)

    monkeypatch.setattr(push.Git, "_run", fake)
    before = (_refs(bare), _refs(repo))
    r = client.get("/api/push/preview")
    with pytest.raises(NexusError) as ei:
        push.push(gitops, True, True, target)
    for err in (r.json()["error"], str(ei.value)):
        assert "读取要推送的提交或文件失败" in err and "没有执行推送" in err and err.endswith("TAIL")
        assert "https://***@example.invalid/o/r" in err and "s3cret" not in err and "q" * 2000 not in err and len(err) < OUT_LEN
    assert r.status_code == 400 and (_refs(bare), _refs(repo)) == before


OUT_LEN = push.OUT_MAX + 200  # 中文原因 + 最后 2000 字


@needs_push
@pytest.mark.parametrize("change", ["branch", "pushurl", "commit"])
def test_target_must_match_preview(client, repo, origin, tmp_path, change):
    """确认框打开后分支、推送地址或要推送的提交变了：即使新状态能通过前置检查也拒绝，要求重新打开确认框。"""
    bare, br = origin
    _work(repo, 1)
    seen = client.get("/api/push/preview").json()["target"]
    second = tmp_path / "second.git"
    git(tmp_path, "clone", "-q", "--bare", str(bare), str(second))
    if change == "branch":
        git(repo, "checkout", "-q", "-b", "side")
        git(repo, "push", "-q", "-u", "origin", "side")
        _work(repo, 1, "s")
    elif change == "pushurl":
        git(repo, "remote", "set-url", "--push", "origin", str(second))
    else:
        _work(repo, 1, "n")
    assert client.get("/api/push/preview").json()["problems"] == []  # 新状态本身没问题
    before = _refs(second)
    _refused(client, repo, bare, push.CHANGED, target=seen)
    assert _refs(second) == before


def _spy_push(monkeypatch, on_gh=None):
    """替身：gh 查询返回私有（查询时先调用 on_gh）；记录 push 调用但不真正执行（不联网）；其他 git 调用照常执行。"""
    pushes, real = [], subprocess.run
    monkeypatch.setattr(push.agents, "locate", lambda name, untrusted=(): (FAKE_GH, None))

    def run(argv, **kw):
        if argv[0] == FAKE_GH:
            if on_gh:
                on_gh()
            return subprocess.CompletedProcess(argv, 0, b"true\n", b"")
        if argv[3:4] == ["push"]:
            pushes.append(argv)
            return subprocess.CompletedProcess(argv, 1, b"", b"")
        return real(argv, **kw)

    monkeypatch.setattr(push.subprocess, "run", run)
    return pushes


@needs_push
def test_pushurl_changed_during_gh_query(client, repo, origin, monkeypatch):
    """POST 里 gh 查询可见性期间推送地址被改成另一个（公开）仓库：推送前再读一次地址，不一致就 400，不调用 push。"""
    _work(repo, 1)
    git(repo, "remote", "set-url", "--push", "origin", "git@github.com:octo/private-a.git")
    armed = []
    move = lambda: armed and git(repo, "remote", "set-url", "--push", "origin", "git@github.com:octo/public-b.git")  # noqa: E731
    pushes = _spy_push(monkeypatch, move)
    seen = client.get("/api/push/preview").json()
    assert (seen["visibility"], seen["problems"]) == ("private", [])
    armed.append(1)  # 下一次 gh 查询（POST 里那次）时改地址
    before = _refs(repo)
    r = _post(client, public_ok=False, target=seen["target"])
    assert r.status_code == 400 and push.MOVED in r.json()["error"] and "没有执行推送" in r.json()["error"], r.text
    assert pushes == [] and _refs(repo) == before
    assert git(repo, "remote", "get-url", "--push", "origin").strip() == "git@github.com:octo/public-b.git"


@needs_push
def test_unreadable_commit_ids_refused(client, repo, origin, monkeypatch):
    """预览和推送时两次都读不到提交号（rev-parse 失败），中间又多了一个提交：记为预检问题，400，不调用 push。"""
    bare, _ = origin
    _work(repo, 1)
    pushes, real = _spy_push(monkeypatch), push.Git._run

    def fake(self, *args):
        if args[0] == "rev-parse":
            raise NexusError("git rev-parse 执行失败")
        return real(self, *args)

    monkeypatch.setattr(push.Git, "_run", fake)
    seen = client.get("/api/push/preview").json()
    assert any("有效提交号" in m for m in seen["problems"]), seen
    _work(repo, 1, "n")  # 确认框打开之后又多了一个提交
    err = _refused(client, repo, bare, "有效提交号", target=seen["target"])
    assert push.CHANGED not in err and pushes == []  # 提交号读不到时 target 看不出变化，靠预检问题拒绝


# ---------- 5 命令和环境变量 ----------

@pytest.mark.host  # 对照部分要让 git 用 sh 运行弹窗脚本，沙箱里启动不了 sh
def test_askpass_not_called(gitops, repo, tmp_path, monkeypatch):
    """GIT_ASKPASS 和 core.askPass 都设置了弹窗程序时，推送用的环境不会调用它：需要输入时直接失败。"""
    marker, script = tmp_path / "asked", tmp_path / "askpass.sh"
    script.write_text(f"#!/bin/sh\necho called > '{marker.as_posix()}'\necho x\n", encoding="utf-8", newline="\n")
    script.chmod(0o755)
    monkeypatch.setenv("GIT_ASKPASS", script.as_posix())
    git(repo, "config", "core.askPass", script.as_posix())
    argv, inp = ["git", "-c", "credential.helper=", "credential", "fill"], b"protocol=https\nhost=example.invalid\n\n"
    subprocess.run(argv, cwd=repo, input=inp, capture_output=True, timeout=30)
    assert marker.exists()  # 对照：不加这些环境变量时会调用弹窗程序
    marker.unlink()
    r = subprocess.run(argv, cwd=repo, input=inp, capture_output=True, timeout=30, env=push._env(gitops))
    assert r.returncode != 0 and not marker.exists() and b"terminal prompts disabled" in r.stderr


@needs_push
@pytest.mark.parametrize("ssh", ["none", "env", "config"])
def test_push_command_and_env(client, repo, origin, monkeypatch, tmp_path, ssh):
    bare, br = origin
    _work(repo, 1)
    monkeypatch.setenv("GIT_ASKPASS", "some-gui-askpass")  # 例如编辑器设置的弹窗，推送时要被关掉
    if ssh == "env":
        monkeypatch.setenv("GIT_SSH_COMMAND", "my-ssh -x")
    elif ssh == "config":
        git(repo, "config", "core.sshCommand", "cfg-ssh")
    calls, real = [], subprocess.run

    def spy(argv, **kw):
        if argv[3:4] == ["push"]:
            assert "shell" not in kw
            calls.append((argv, kw["stdin"], kw["timeout"], kw["env"]))
        return real(argv, **kw)

    monkeypatch.setattr(push.subprocess, "run", spy)
    assert _post(client).status_code == 200
    [(argv, stdin, timeout, env)] = calls
    assert argv == [exe.git(repo), "-c", "push.followTags=false", "push", "--porcelain", "--recurse-submodules=no",
                    "origin", f"refs/heads/{br}:refs/heads/{br}"]
    assert (stdin, timeout, env["GIT_TERMINAL_PROMPT"], env["GCM_INTERACTIVE"]) == (subprocess.DEVNULL, 120, "0", "never")
    assert (env["GIT_ASKPASS"], env["SSH_ASKPASS_REQUIRE"]) == ("", "never")
    expect = {"none": "ssh -o BatchMode=yes", "env": "my-ssh -x", "config": None}[ssh]
    assert env.get("GIT_SSH_COMMAND") == expect


# ---------- 6 可见性 ----------

@pytest.mark.parametrize("url", ["git@github.com:octo-org/my.repo.git", "git@github.com:octo-org/my.repo",
                                 "https://github.com/octo-org/my.repo.git", "https://github.com/octo-org/my.repo",
                                 "ssh://git@github.com/octo-org/my.repo.git"])
def test_parse_github(url):
    assert push.parse_github(url) == "octo-org/my.repo"


@pytest.mark.parametrize("url", ["https://gitlab.com/o/r.git", "git@github.com:-bad/r.git", "https://github.com/o/r/x",
                                 "/tmp/origin.git", "https://github.com.evil.example/o/r"])
def test_parse_github_rejects(url):
    assert push.parse_github(url) is None


@pytest.mark.parametrize("out,rc,expect", [(b"true\n", 0, "private"), (b"false\n", 0, "public"), (b"", 1, "unknown")])
def test_visibility_with_fake_gh(gitops, monkeypatch, out, rc, expect):
    monkeypatch.setenv("GH_HOST", "ghe.example.invalid")  # 继承的 GH_HOST 不能让查询跑到别的主机
    calls = _fake_gh(monkeypatch, rc=rc, out=out, err=b"HTTP 401: Bad credentials")
    vis, reason = push.visibility(gitops, ["git@github.com:octo/repo.git"])
    assert vis == expect and reason
    [(argv, kw)] = calls
    assert argv == [FAKE_GH, "api", "--hostname", "github.com", "repos/octo/repo", "--jq", ".private"] and kw["timeout"] == 15
    assert kw["env"]["GH_PROMPT_DISABLED"] == "1" and kw["stdin"] == subprocess.DEVNULL and "GH_HOST" not in kw["env"]
    if expect == "unknown":
        assert "Bad credentials" in reason


def test_visibility_unknown_cases(gitops, monkeypatch):
    calls = _fake_gh(monkeypatch, exc=subprocess.TimeoutExpired("gh", 15))
    assert push.visibility(gitops, ["https://github.com/octo/repo"])[0] == "unknown" and len(calls) == 1
    assert push.visibility(gitops, ["https://gitlab.com/octo/repo.git"])[0] == "unknown"
    assert push.visibility(gitops, ["https://github.com/a/b", "https://github.com/c/d"])[0] == "unknown"
    assert len(calls) == 1  # 不是 github.com、多个地址时不调用 gh
    monkeypatch.setattr(push.agents, "locate", lambda name, untrusted=(): (None, None))  # gh 没装
    vis, reason = push.visibility(gitops, ["https://github.com/octo/repo"])
    assert vis == "unknown" and "找不到 gh" in reason


@needs_push
def test_preview_uses_push_url(client, repo, origin, monkeypatch):
    _work(repo, 1)
    git(repo, "remote", "set-url", "--push", "origin", "git@github.com:octo/repo.git")
    calls = _fake_gh(monkeypatch, out=b"true\n")
    p = client.get("/api/push/preview").json()
    assert (p["remote_url"], p["visibility"]) == ("git@github.com:octo/repo.git", "private") and len(calls) == 1


@needs_push
def test_preview_masks_userinfo(client, repo, origin):
    git(repo, "remote", "set-url", "--push", "origin", "https://user:secret@example.invalid/o/r.git")
    assert client.get("/api/push/preview").json()["remote_url"] == "https://***@example.invalid/o/r.git"


# ---------- 7 只读接口没有副作用 ----------

@needs_push
def test_status_and_preview_have_no_side_effects(client, repo, origin, tmp_path):
    bare, br = origin
    _work(repo, 2)
    snap = lambda: (_refs(repo), _refs(bare), git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all"),
                    git(repo, "ls-files", "-s"))
    before = snap()
    for path in ("/api/push/status", "/api/push/preview"):
        assert client.get(path).status_code == 200
    assert snap() == before
    other = tmp_path / "other"  # 有问题（behind）时同样没有副作用
    git(tmp_path, "clone", "-q", str(bare), str(other))
    git(other, "config", "user.name", "O")
    git(other, "config", "user.email", "o@example.invalid")
    _work(other, 1, "x")
    git(other, "push", "-q", "origin", br)
    git(repo, "fetch", "-q", "origin")
    before = snap()
    assert client.get("/api/push/preview").json()["problems"]
    assert client.get("/api/push/status").json()["behind"] == 1
    assert snap() == before


# ---------- 8 接口、锁 ----------

@needs_push
def test_api_guard(client, repo, origin):
    bare, _ = origin
    _work(repo, 1)
    before = _refs(bare)
    r = _post(client, headers={"Origin": ""})
    assert r.status_code == 403 and "Origin" in r.json()["error"]
    for path in ("/api/push/status", "/api/push/preview"):
        assert client.get(path, headers={"Host": "evil.example"}).status_code == 403
    assert _refs(bare) == before


@needs_push
def test_lock_shared_with_commit(gitops, repo, origin):
    bare, _ = origin
    _work(repo, 1)
    before = _refs(bare)
    assert commit._lock.acquire(blocking=False)  # 一键提交进行中
    try:
        with pytest.raises(NexusError, match="另一个提交或推送"):
            push.push(gitops, True, True, _target(gitops))
    finally:
        commit._lock.release()
    assert _refs(bare) == before
    push.push(gitops, True, True, _target(gitops))
    assert _refs(bare) != before


# ---------- 9 静态断言 ----------

def test_source_has_no_dangerous_words():
    src = Path(push.__file__).read_text(encoding="utf-8")
    for word in ("--force", "--tags", "--mirror", "--delete", "fetch", "pull"):
        assert word not in src, word
