"""T-110：claim_task 带 path 和 page，不靠 git 逐个文件、逐页看完整改动；交接包列出改动清单。仓库都在 tmp_path 里。"""

import asyncio
import re
from contextlib import AsyncExitStack
from dataclasses import replace
from pathlib import Path

import pytest
from mcp.server.fastmcp.exceptions import ToolError

from nexus import config, mcp_server, worktree
from nexus import db as nx
from nexus.auto import scheduler
from nexus.gitops import Git

from .conftest import ROOT, commit_all, git, init_repo
from .test_mcp_tools import _call, _call_err, _open
from .test_worktree import link_dir

LIMIT = 20_000


def full_diff(repo: Path, base: str) -> str:
    """git 自己给出的完整差异（已跟踪的文件）。"""
    return git(repo, "-c", "core.quotepath=false", "diff", "--no-renames", base, "--", ".", ":(exclude).nexus")


def content(out: str) -> str:
    """返回结果里差异或全文的原文：围栏第一行之后的「本页 N 字符」。"""
    head, body = out.split("\n\n", 1)
    text = body.split("\n", 1)[1]
    size = int(re.search(r"本页 (\d+) 字符", head)[1])
    assert size <= LIMIT and re.fullmatch(r"\n?`{3,}", text[size:])
    return text[:size]


def pages(out: str) -> int:
    return int(re.search(r"共 (\d+) 页", out)[1])


def listed(packet: str) -> dict[str, str]:
    """交接包的改动清单：路径 → 括号里的状态和大小。"""
    section = packet.split("## 改动清单", 1)[1].split("\n\n", 1)[0]
    return dict(re.fullmatch(r"- (.+)（(.+)）", line).groups() for line in section.splitlines()[2:])


@pytest.fixture
def tid(dbp) -> int:
    return nx.create_task(dbp, "任务", "规格")


@pytest.fixture
def me(repo, dbp, monkeypatch):
    """在本进程里以某个身份调用 MCP 工具。"""
    cfg = config.load(env={"NEXUS_PROJECT": str(repo), "NEXUS_DB": str(dbp), "NEXUS_AGENT": "codex"})

    def use(agent: str) -> None:
        monkeypatch.setattr(mcp_server, "_cfg", replace(cfg, agent=agent))

    use("codex")
    return use


@pytest.fixture
def path(repo, dbp, tid) -> Path:
    """T-001 的任务目录。"""
    git(repo, "branch", "-M", "main")
    return Path(worktree.create_task(dbp, Git(repo), tid)["worktree"])


def look(rel: str) -> str:
    """看一个文件的全部内容，按页拼起来。"""
    first = mcp_server.claim_task("T-001", path=rel)
    return content(first) + "".join(content(mcp_server.claim_task("T-001", path=rel, page=n)) for n in range(2, pages(first) + 1))


# ---------- 真正启动的 MCP 服务 ----------


def test_big_change_over_stdio_equals_git_diff(repo, dbp, tid, path):
    """超过 200 KB 的改动（一部分已提交进任务分支）：评审者逐个文件、逐页取完，拼起来和 git 的完整差异一致。"""
    base = git(path, "rev-parse", "HEAD").strip()
    rows = lambda word, n: "".join(f"{word} {i:05d} 中文内容 ``` {'z' * 40}\n" for i in range(n)).encode()  # noqa: E731
    texts = {"新文件.txt": rows("未跟踪", 1500) + b"\n\n", "windows.txt": rows("crlf", 600).replace(b"\n", b"\r\n") + "没有换行结尾".encode()}

    async def go():
        async with AsyncExitStack() as stack:
            codex, claude = [await _open(stack, name, repo, dbp) for name in ("codex", "claude")]
            assert len((await codex.list_tools()).tools) == 5
            await _call(codex, "claim_task", task_id="T-001")
            (path / "app.py").write_bytes(rows("第一轮", 1000))
            (path / "一行.txt").write_bytes(b"x" * 45_000 + b"\n")
            commit_all(path, "round 1")
            (path / "app.py").write_bytes(rows("第二轮", 1500))
            for rel, data in texts.items():
                (path / rel).write_bytes(data)
            await _call(codex, "submit_work", task_id="T-001", summary="做完")

            packet = await _call(claude, "claim_task", task_id="T-001")
            assert "已截断" in packet and "claim_task 带 path" in packet and "git diff " + base[:12] not in packet.split("## Diff")[1]
            files, before = listed(packet), nx.task_detail(dbp, tid)
            assert set(files) == {"app.py", "一行.txt", *texts}
            got = {}
            for rel in files:
                first = await _call(claude, "claim_task", task_id="T-001", path=rel)
                got[rel] = content(first)
                for n in range(2, pages(first) + 1):
                    out = await _call(claude, "claim_task", task_id="T-001", path=rel, page=n)
                    assert pages(out) == pages(first) and ("还有下一页" in out) == (n < pages(first))
                    got[rel] += content(out)
            whole = full_diff(path, base)
            assert len(whole.encode()) + sum(map(len, texts.values())) > 200 * 1024
            assert "".join(got[rel] for rel in files if rel not in texts) == whole
            assert {rel: got[rel].encode() for rel in texts} == texts

            assert "越界" in await _call_err(claude, "claim_task", task_id="T-001", path="app.py", page=99)
            assert "不是 T-001 的 owner" in await _call_err(codex, "claim_task", task_id="T-001", path="app.py")
            after = nx.task_detail(dbp, tid)
            assert after == {**before, "task": {**before["task"], "last_seen_at": after["task"]["last_seen_at"]}}
            assert "approve" in await _call(claude, "submit_work", task_id="T-001", summary="通过", verdict="pass")  # 指纹没变

    asyncio.run(asyncio.wait_for(go(), timeout=120))


# ---------- 各种改动 ----------


def test_kinds_of_change(repo, dbp, gitops, tid, me):
    for rel, data in {"删掉.txt": "一\n二\n".encode(), "图.bin": b"\0\1", "same": b"file\n", "back.txt": b"old\n", "[a].txt": b"1\n", "a.txt": b"1\n"}.items():
        (repo / rel).write_bytes(data)
    commit_all(repo, "base")
    base = git(repo, "rev-parse", "HEAD").strip()
    assert "改动清单" not in mcp_server.claim_task(tid)  # 没有改动时交接包和以前一样
    (repo / "已提交.txt").write_bytes("第一轮\n".encode())
    (repo / "back.txt").unlink()
    commit_all(repo, "round 1")
    (repo / "删掉.txt").unlink()
    (repo / "图.bin").write_bytes(b"\0\2\3")
    (repo / "same").unlink()
    (repo / "same").mkdir()
    (repo / "same" / "in.txt").write_bytes(b"in\n")
    git(repo, "add", "same")
    (repo / "back.txt").write_bytes(b"new\n")
    (repo / "[a].txt").write_bytes(b"2\n")
    (repo / "a.txt").write_bytes(b"3\n")
    (repo / "中文 新.txt").write_bytes("全文\n".encode())
    (repo / "raw.dat").write_bytes(b"x\0y")
    (repo / "gbk.txt").write_bytes("中文".encode("gbk"))
    (repo / "empty.txt").write_bytes(b"")
    init_repo(repo / "nested")
    (repo / ".nexus").mkdir()
    (repo / ".nexus" / "x.md").write_text("不算改动", encoding="utf-8")

    files = listed(mcp_server.claim_task(tid))
    size = files.pop("nested/")  # 里面是另一个仓库，git 只给出目录
    assert size.startswith("未跟踪，") and files == {
        "[a].txt": "修改，2 字节", "a.txt": "修改，2 字节", "back.txt": "删除后又新建，4 字节", "empty.txt": "未跟踪，0 字节", "gbk.txt": "未跟踪，4 字节",
        "raw.dat": "未跟踪，3 字节", "same": "删除，原来 5 字节", "same/in.txt": "新增，3 字节", "中文 新.txt": "未跟踪，7 字节",
        "删掉.txt": "删除，原来 8 字节", "图.bin": "修改，3 字节", "已提交.txt": "新增，10 字节"}

    new = ("back.txt", "empty.txt", "gbk.txt", "raw.dat", "中文 新.txt")
    parts = ["diff --git " + d for d in full_diff(repo, base).split("diff --git ")[1:]]
    back, = [d for d in parts if "a/back.txt" in d]
    assert "".join(look(rel) for rel in files if rel not in new) == "".join(d for d in parts if d != back)
    assert "-一\n-二\n" in look("删掉.txt") and "+第一轮\n" in look("已提交.txt") and look("中文 新.txt") == "全文\n"
    assert "-old\n" in back and look("back.txt") == back + "new\n"
    assert "Binary files" in look("图.bin") and "二进制文件" in mcp_server.claim_task(tid, "图.bin")
    assert look("raw.dat") == "" and "二进制文件" in mcp_server.claim_task(tid, "raw.dat")
    assert "不是 UTF-8" in mcp_server.claim_task(tid, "gbk.txt") and look("empty.txt") == ""
    assert look("nested/") == "" and "读不了：" in mcp_server.claim_task(tid, "nested/")


def test_unreadable_file_says_why(repo, gitops, tid, me, monkeypatch):
    mcp_server.claim_task(tid)
    (repo / "app.py").write_text("print('hi')\n", encoding="utf-8")
    (repo / "new.txt").write_text("新", encoding="utf-8")
    run, read = Git._run, Path.read_bytes

    def fail_diff(self, *args):
        if args[0] == "diff" and "--name-status" not in args:
            raise nx.NexusError("Permission denied")
        return run(self, *args)

    def fail_read(self):
        if self.name == "new.txt":
            raise PermissionError(13, "被占用")
        return read(self)

    monkeypatch.setattr(Git, "_run", fail_diff)
    monkeypatch.setattr(Path, "read_bytes", fail_read)
    assert "读不了：Permission denied" in mcp_server.claim_task(tid, "app.py")
    assert "读不了：" in (out := mcp_server.claim_task(tid, "new.txt")) and "被占用" in out


@pytest.mark.host  # 要建目录联接，沙箱里没有权限
def test_links_are_not_followed(repo, gitops, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("SECRET", encoding="utf-8")
    link_dir(repo / "linked", outside)
    assert gitops.change(gitops.head(), "linked/secret.txt", "未跟踪") == ("", "读不了：上级目录是链接或目录联接")
    try:
        (repo / "link.txt").symlink_to(outside / "secret.txt")
    except OSError:
        return  # 这台电脑不允许建文件符号链接
    text, _ = gitops.change(gitops.head(), "link.txt", "未跟踪")
    assert text.startswith("符号链接 → ") and "SECRET" not in text


@pytest.mark.parametrize("text", ["", "短", "a\nb", "x" * LIMIT, "x" * (LIMIT + 1), "x" * LIMIT + "\n", ("y" * 99 + "\n") * 500, "\n" * 50_001,
                                  "x" * 30_000 + "\n" + "短\r\n" * 9000], ids=range(9))
def test_pages_join_back(text):
    count = pages(mcp_server._page("t", "f", 1, "修改", text, ""))
    parts = [content(mcp_server._page("t", "f", n, "修改", text, "")) for n in range(1, count + 1)]
    assert "".join(parts) == text and all(parts[1:]) and count <= len(text) // (LIMIT // 2) + 1


# ---------- 拒绝 ----------


@pytest.fixture
def reviewing(repo, dbp, gitops, tid, me):
    """claude 正在评审；返回检查「什么都没变」的函数。"""
    mcp_server.claim_task(tid)
    (repo / "app.py").write_bytes(b"print('hi')\n")
    (repo / "new.txt").write_bytes("新文件\n".encode())
    (repo / ".nexus").mkdir()
    (repo / ".nexus" / "x.md").write_text("不在清单里", encoding="utf-8")
    mcp_server.submit_work(tid, "做完")
    me("claude")
    mcp_server.claim_task(tid)
    before, mark = nx.task_detail(dbp, tid), gitops.fingerprint()

    def same() -> bool:
        now = nx.task_detail(dbp, tid)
        now["task"]["last_seen_at"] = before["task"]["last_seen_at"]
        return now == before and gitops.fingerprint() == mark == before["task"]["review_fp"]

    return same


@pytest.mark.parametrize("rel", ["", ".", "*", ".gitignore", ".nexus/x.md", ".git/config", "nope.txt", "APP.PY", "./app.py", "../repo/app.py", "x/../app.py",
                                 "..", ":(top)app.py", "app.py\0", "C:/Windows/win.ini", "/etc/passwd", "ABS"])
def test_paths_outside_list_refused(repo, tid, reviewing, rel, monkeypatch):
    rel = (repo / "app.py").as_posix() if rel == "ABS" else rel
    monkeypatch.setattr(Git, "change", lambda *_: pytest.fail("不该读取清单外的路径"))
    with pytest.raises(ToolError, match="^项目=repo 身份=claude 改动清单里没有 .*没有读取"):
        mcp_server.claim_task(tid, path=rel)
    assert reviewing()


@pytest.mark.parametrize("page", [0, -1, 2, 10 ** 9])
def test_page_out_of_range_refused(tid, reviewing, page):
    for rel in ("app.py", "new.txt"):
        with pytest.raises(ToolError, match=rf"^项目=repo 身份=claude page={page} 越界：{rel} 共 1 页"):
            mcp_server.claim_task(tid, path=rel, page=page)
    assert reviewing()


def test_view_is_read_only(tid, reviewing):
    assert "+print('hi')\n" in look("app.py") and look("new.txt") == "新文件\n" and reviewing()


def test_not_holder_refused(tid, reviewing, me):
    for agent in ("codex", "agy"):
        me(agent)
        with pytest.raises(ToolError, match=f"你（{agent}）不是 T-001 的 owner（当前 owner=claude）"):
            mcp_server.claim_task(tid, path="app.py")
    assert reviewing()


@pytest.mark.parametrize("args", [{"path": "app.py"}, {"page": 1}, {"path": "app.py", "page": 1}], ids=str)
def test_never_claims(repo, dbp, tid, me, args):
    """没人持有的任务：带了 path 或 page 就只是查看，绝不顺便领取。"""
    before = nx.task_detail(dbp, tid)
    with pytest.raises(ToolError, match="不是 T-001 的 owner"):
        mcp_server.claim_task(tid, **args)
    assert nx.task_detail(dbp, tid) == before


def test_page_without_path_refused(tid, reviewing):
    with pytest.raises(ToolError, match="page 要和 path 一起用"):
        mcp_server.claim_task(tid, page=1)
    assert reviewing()


# ---------- 说明文字、行数预算 ----------


def test_texts_mention_sandbox(repo, dbp, tid, path, me):
    role = mcp_server.claim_task(tid).split("\n\n---\n\n")[0]
    prompt = scheduler.PLACE.format(dir=path, branch="task/T-001", main=repo, python="python", task="T-001")
    for text in (role, prompt):
        assert "沙箱挡住" in text and "不要申请提权" in text and 'claim_task(task_id="T-001", path="改动清单里的路径", page=1)' in text


def test_line_budgets():
    """CONFIRMED.md「同步目标分支 G5」：mcp_server.py 增加不超过 30 行；「安全小修」：gitops.py 不超过 220 行。"""
    size = lambda name: len((ROOT / "nexus" / name).read_text(encoding="utf-8").splitlines())  # noqa: E731
    assert size("gitops.py") <= 220 and size("mcp_server.py") <= 143 + 30
