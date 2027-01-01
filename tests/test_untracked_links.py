"""T-118：交接包正文和评审指纹读取未跟踪文件时，不跟随符号链接和目录联接。仓库和外面的目录都在 tmp_path 里。"""

import os
from pathlib import Path

import pytest

from nexus import db as nx
from nexus.gitops import LINKED_PARENT, TEXT_LIMIT

from .conftest import init_repo
from .test_worktree import link_dir


@pytest.fixture
def outside(tmp_path) -> Path:
    """工作目录外面的两个目录，文件名相同，内容不同。"""
    for name in ("one", "two"):
        (tmp_path / "outside" / name).mkdir(parents=True)
        (tmp_path / "outside" / name / "secret.txt").write_text(f"SECRET {name}", encoding="utf-8")
    return tmp_path / "outside"


@pytest.fixture
def packet(dbp, gitops):
    tid = nx.create_task(dbp, "任务", "规格")
    return lambda: gitops.handoff_packet(*nx._load(dbp, tid))


@pytest.fixture
def reads(monkeypatch) -> list[Path]:
    """记下读过内容的文件。"""
    seen, real = [], Path.read_bytes
    monkeypatch.setattr(Path, "read_bytes", lambda self: seen.append(self) or real(self))
    return seen


def file_link(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("这台电脑不允许建文件符号链接")


def fake_link(monkeypatch, link: Path, target: list[str]) -> None:
    """没有建符号链接的权限时也能测：把普通文件 link 当成指向 target[0] 的符号链接。"""
    is_symlink, readlink = Path.is_symlink, os.readlink
    monkeypatch.setattr(Path, "is_symlink", lambda self: self == link or is_symlink(self))
    monkeypatch.setattr(os, "readlink", lambda p, **kw: target[0] if Path(p) == link else readlink(p, **kw))


def section(packet: str) -> str:
    return packet.split("## 未跟踪文件\n", 1)[1].split("\n\n## 笔记", 1)[0]


def test_file_link_shows_only_its_text(repo, gitops, outside, packet, reads):
    link = repo / "link.txt"
    file_link(link, outside / "one" / "secret.txt")
    text = packet()
    assert "SECRET" not in text and f"### link.txt\n```\n符号链接 → {os.readlink(link)}\n```" in text
    first = gitops.fingerprint()
    (outside / "one" / "secret.txt").write_text("别的内容", encoding="utf-8")
    assert gitops.fingerprint() == first and reads == []  # 目标的内容不读，也不算进指纹
    link.unlink()
    link.symlink_to(outside / "two" / "secret.txt")
    assert gitops.fingerprint() != first


def test_file_link_without_privilege(repo, gitops, packet, reads, monkeypatch):
    link, target = repo / "link.txt", ["C:/outside/one"]
    link.write_text("SECRET", encoding="utf-8")
    plain = gitops.fingerprint()
    reads.clear()
    fake_link(monkeypatch, link, target)
    text, first = packet(), gitops.fingerprint()
    assert "SECRET" not in text and "### link.txt\n```\n符号链接 → C:/outside/one\n```" in text
    assert gitops.change(gitops.head(), "link.txt", "未跟踪") == ("符号链接 → C:/outside/one", "")
    target[0] = "C:/outside/two"
    assert len({plain, first, gitops.fingerprint()}) == 3 and reads == []


def test_link_differs_from_file_with_same_text(repo, gitops, monkeypatch):
    """普通文件的内容恰好是链接文字：换成链接后指纹仍然会变。"""
    (repo / "link.txt").write_bytes("符号链接 → x".encode())
    plain = gitops.fingerprint()
    fake_link(monkeypatch, repo / "link.txt", ["x"])
    assert gitops.fingerprint() != plain


@pytest.mark.host  # 两组都要建目录联接，沙箱里没有权限
@pytest.mark.parametrize("where", ["linked", "sub/linked"])
def test_linked_parent_is_not_read(repo, gitops, outside, packet, reads, where):
    link = repo / where
    link.parent.mkdir(exist_ok=True)
    link_dir(link, outside / "one")
    rel = f"{where}/secret.txt"
    if rel not in gitops.untracked():  # 有的 git 版本把链接本身当成一个文件，不进到里面
        gitops.untracked = lambda: [rel]
    text, first = packet(), gitops.fingerprint()
    assert section(text) == f"- {rel}（没有读取内容：{LINKED_PARENT}）" and "SECRET" not in text
    assert gitops.change(gitops.head(), rel, "未跟踪") == ("", f"读不了：{LINKED_PARENT}")
    (link.rmdir if os.name == "nt" else link.unlink)()
    link_dir(link, outside / "two")
    assert gitops.fingerprint() != first and reads == []


@pytest.mark.host  # 要建目录联接，沙箱里没有权限
def test_link_to_directory_itself(repo, gitops, outside, packet, reads):
    """联接指向另一个仓库时，git 只给出联接本身（linked/）：写链接文本，改指别处时指纹会变。"""
    for name in ("one", "two"):
        init_repo(outside / name / "repo")
    link = repo / "linked"
    link_dir(link, outside / "one" / "repo")
    rel, = gitops.untracked()
    assert rel.rstrip("/") == "linked"
    text, first = section(packet()), gitops.fingerprint()
    assert f"### {rel}\n```\n" in text and f" → {os.readlink(link)}\n```" in text
    (link.rmdir if os.name == "nt" else link.unlink)()
    link_dir(link, outside / "two" / "repo")
    assert gitops.fingerprint() != first and reads == []


def test_plain_files_unchanged(repo, gitops, packet):
    """普通未跟踪文件：交接包这一节和改动前逐字相同。"""
    (repo / "pkg").mkdir()
    for rel, data in {"a.txt": "中文\r\n```\n".encode(), "b.bin": b"x\0y", "big.txt": b"y" * TEXT_LIMIT, "empty.txt": b"",
                      "gbk.txt": "中文".encode("gbk"), "pkg/max.txt": b"z" * (TEXT_LIMIT - 1)}.items():
        (repo / rel).write_bytes(data)
    assert section(packet()) == "\n".join([
        "- a.txt", "- b.bin", "- big.txt", "- empty.txt", "- gbk.txt", "- pkg/max.txt",
        "", "### a.txt", "````\n中文\r\n```\n````", "", "### empty.txt", "```\n\n```", "", "### pkg/max.txt", f"```\n{'z' * (TEXT_LIMIT - 1)}\n```"])


def test_big_file_is_not_read_for_packet_but_fully_hashed(repo, gitops, packet, reads):
    big = repo / "big.txt"
    big.write_bytes(b"y" * 300_000 + b"1")
    assert section(packet()) == "- big.txt" and reads == []
    first = gitops.fingerprint()
    big.write_bytes(b"y" * 300_000 + b"2")  # 只有最后一个字节不同
    assert gitops.fingerprint() != first and reads == [big, big]


def test_unreadable_link_is_skipped(repo, gitops, packet, reads, monkeypatch):
    """判断不了是不是链接时不读内容，交接包和指纹照常生成。"""
    (repo / "new.txt").write_text("SECRET", encoding="utf-8")
    real = Path.is_symlink

    def boom(self):
        if self.name == "new.txt":
            raise PermissionError(13, "被占用")
        return real(self)

    monkeypatch.setattr(Path, "is_symlink", boom)
    assert section(packet()) == "- new.txt" and gitops.fingerprint() and reads == []
