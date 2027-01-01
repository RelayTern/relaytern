"""SPEC 第 6 节 handoff_packet：包含 diff、未跟踪文件内容、笔记提示；超过 60KB 的 diff 截断。"""

from nexus import db as nx
from nexus.gitops import DIFF_LIMIT, NOTES_WARNING, Git

from .conftest import commit_all, init_repo


def test_packet_contains_diff_untracked_and_notes(dbp, gitops, repo):
    tid = nx.create_task(dbp, "加问候", "把 hello 改成 你好")
    nx.claim(dbp, gitops, "codex", tid)
    (repo / "app.py").write_text("print('你好 MARKER_TRACKED')\n", encoding="utf-8")
    (repo / "pkg").mkdir()
    (repo / "pkg" / "helper.py").write_text("UNTRACKED_CONTENT = '```三个反引号```'\n", encoding="utf-8")
    (repo / "blob.bin").write_bytes(b"\x00\x01binary")
    (repo / "big.txt").write_text("y" * (25 * 1024), encoding="utf-8")
    nx.add_note(dbp, "codex", tid, "做到一半，下一步写测试")
    nx.handoff(dbp, gitops, "codex", tid, "额度用完")

    packet = nx.claim(dbp, gitops, "claude", tid)["packet"]
    assert "# T-001 加问候" in packet and "把 hello 改成 你好" in packet
    assert "-print('hello')" in packet and "+print('你好 MARKER_TRACKED')" in packet
    assert "app.py" in packet.split("## Diff")[0]  # diff --stat
    assert "- pkg/helper.py" in packet and "UNTRACKED_CONTENT" in packet
    assert "- blob.bin" in packet and "- big.txt" in packet
    assert "### blob.bin" not in packet and "### big.txt" not in packet  # 二进制和 ≥20KB 只列名字
    assert NOTES_WARNING in packet
    notes_part = packet.split(NOTES_WARNING)[1]
    assert notes_part.index("[note] codex") < notes_part.index("[handoff] codex") < notes_part.index("[snapshot] codex")
    assert "已截断" not in packet


def _reject(dbp, gitops, tid, findings):
    nx.claim(dbp, gitops, "codex", tid)
    nx.submit(dbp, gitops, "codex", tid, "做完了")
    nx.claim(dbp, gitops, "claude", tid)
    nx.submit(dbp, gitops, "claude", tid, "不通过", "fail", findings)


def test_packet_puts_latest_finding_before_spec(dbp, gitops, repo):
    """T-080：两次评审不通过，规格前面只放最新一条意见的全文；「笔记」一节照旧列出全部。"""
    tid = nx.create_task(dbp, "返工", "SPEC_BODY")
    latest = "第二次意见\n\n" + "长" * 5000 + "\nLATEST_END"
    _reject(dbp, gitops, tid, "第一次意见")
    _reject(dbp, gitops, tid, latest)

    task, notes = nx._load(dbp, tid)
    packet = gitops.handoff_packet(task, notes)
    before, after = packet.split("\n\n## 规格\nSPEC_BODY\n", 1)
    head, section = before.split("\n\n## 最近一次评审意见\n", 1)
    assert head == f"# T-001 返工\n项目：{repo.name}（{repo.as_posix()}）"
    note = [n for n in notes if n["kind"] == "finding"][-1]
    assert section == f"{NOTES_WARNING}\n\n### [finding] claude · {note['created_at']}\n{latest}"
    notes_part = after.split("## 笔记\n", 1)[1]
    assert notes_part.startswith(NOTES_WARNING) and "第一次意见" in notes_part and latest in notes_part

    # 去掉所有 finding 后，除了这一节和笔记里的 finding，其余内容不变
    plain = gitops.handoff_packet(task, [n for n in notes if n["kind"] != "finding"])
    assert plain.split("## 笔记\n")[0] == packet.replace(f"\n\n## 最近一次评审意见\n{section}", "", 1).split("## 笔记\n")[0]


def test_packet_without_finding_is_unchanged(dbp, gitops, repo):
    """T-080：没有 finding（只有其他种类的笔记）时，交接包和原来逐字一致。"""
    tid = nx.create_task(dbp, "首次实现", "SPEC_BODY")
    nx.claim(dbp, gitops, "codex", tid)
    nx.add_note(dbp, "codex", tid, "进度")
    task, notes = nx._load(dbp, tid)
    head = gitops.head()
    assert gitops.handoff_packet(task, notes) == "\n".join([
        "# T-001 首次实现", f"项目：{repo.name}（{repo.as_posix()}）",
        "", "## 规格", "SPEC_BODY",
        "", "## 代码基线", f"- base_commit: {head}", f"- 当前 HEAD: {head}",
        "", f"## 改动统计（git diff --stat {head[:12]}）", "```", "（无改动）", "```",
        "", f"## Diff（相对 {head[:12]}，不含 .nexus/）", "```diff", "（无）", "```",
        "", "## 未跟踪文件", "（无）",
        "", "## 笔记", NOTES_WARNING, "", f"### [note] codex · {notes[0]['created_at']}", "进度", ""])


def test_packet_names_main_project_when_worktree_differs(dbp, gitops, repo, tmp_path):
    """T-098：工作目录叫 T-091 时，项目名和路径仍是主项目的，另写一行工作目录；改动取自工作目录。"""
    work = init_repo(tmp_path / "wt" / "T-091")
    tid = nx.create_task(dbp, "换目录", "SPEC_BODY")
    git = Git(work, main=repo)
    nx.claim(dbp, git, "codex", tid)
    (work / "app.py").write_text("print('IN_WORKTREE')\n", encoding="utf-8")
    (repo / "app.py").write_text("print('IN_MAIN')\n", encoding="utf-8")
    packet = nx.claim(dbp, git, "codex", tid)["packet"]  # 持有者再次领取：拿到最新的交接包
    head = f"# T-001 换目录\n项目：{repo.name}（{repo.as_posix()}）\n工作目录：{work.as_posix()}\n\n## 规格\n"
    assert packet.startswith(head) and "IN_WORKTREE" in packet and "IN_MAIN" not in packet

    task, notes = nx._load(dbp, tid)
    assert Git(work, main=repo, name="CGM").handoff_packet(task, notes) == packet.replace(f"项目：{repo.name}（", "项目：CGM（", 1)
    # 主目录和工作目录相同（包括换一种写法）：与不传时逐字一致，没有工作目录这一行
    plain = gitops.handoff_packet(task, notes)
    assert "工作目录：" not in plain and plain.startswith(f"# T-001 换目录\n项目：{repo.name}（{repo.as_posix()}）\n\n## 规格\n")
    assert Git(repo, main=repo).handoff_packet(task, notes) == plain
    assert Git(work / ".." / ".." / repo.name, main=repo).handoff_packet(task, notes) == plain


def test_packet_uses_base_commit_after_commits(dbp, gitops, repo):
    tid = nx.create_task(dbp, "x", "y")
    nx.claim(dbp, gitops, "codex", tid)
    (repo / "app.py").write_text("print('step1')\n", encoding="utf-8")
    commit_all(repo, "人工中途提交")
    packet = nx.task_detail(dbp, tid, gitops)["packet"]
    assert "+print('step1')" in packet  # 相对 base_commit，已提交的改动也在 diff 里


def test_large_diff_truncated(dbp, gitops, repo):
    tid = nx.create_task(dbp, "大改动", "y")
    nx.claim(dbp, gitops, "codex", tid)
    lines = "".join(f"line {i:06d} {'z' * 60}\n" for i in range(2000))  # ~140KB
    (repo / "app.py").write_text(lines, encoding="utf-8")
    packet = nx.task_detail(dbp, tid, gitops)["packet"]
    assert "已截断" in packet and "60KB" in packet
    diff_part = packet.split("## Diff")[1].split("## 未跟踪文件")[0]
    assert len(diff_part.encode("utf-8")) < DIFF_LIMIT + 2048
    assert "line 000000" in diff_part and "line 001999" not in diff_part
