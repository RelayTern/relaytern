"""T-029：群聊图片随引用发送。人发的消息回复（reply_to）了带图消息、或正文里写了本群带图消息的 #编号 时，被引用消息的图片和
这条消息自己的图片一起交给被 @ 的成员；路径由消息记录里的服务端文件名重新拼出并经 files.check 校验，不依赖看板进程的内存。
三家 CLI 用 tests/fake_cli.py 模拟：Codex（image = arg）收到 --image=<路径>，Claude（path）在提示词里读路径，Antigravity 看不到图。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from nexus.chat import agents, files as files_mod, images
from nexus.chat.store import HUMAN, SYSTEM

from .test_chat import ai, fake_clis, fake_data, make, settle  # noqa: F401（fake_clis、make 是 fixture）
from .test_chat_images import PNG, b64

EMPTY = {"upto": 0, "text": ""}


@pytest.fixture
def argvs(monkeypatch) -> list[list[str]]:
    """记下每次启动成员 CLI 的命令行（在 fake_clis 换掉可执行文件之前）。"""
    seen: list[list[str]] = []
    inner = agents.Tree
    monkeypatch.setattr(agents, "Tree", lambda argv, cwd, stdin, chat=True, *env: (seen.append(list(argv)), inner(argv, cwd, stdin, chat, *env))[1])
    return seen


def pics(n: int = 1) -> list[tuple[bytes, str]]:
    return files_mod.decode([b64(PNG)] * n, 10)


def path(run, mid: int, i: int) -> str:
    """第 mid 条消息的第 i 张图在磁盘上的路径（由消息记录里的文件名拼出）。"""
    return str(run.files.dir(run.cfg.group, mid) / run.store.get(mid)["images"][i - 1])


def reply_to(run, mid: int, who: str = "codex") -> dict:
    return next(m for m in ai(settle(run)) if m["reply_to"] == mid and m["from"] == who)


def image_args(argv: list[str]) -> list[str]:
    return [a.split("=", 1)[1] for a in argv if a.startswith("--image=")]


def write_history(tmp_path: Path, group: str, lines: list[dict]) -> None:
    hist = tmp_path / ".nexus" / "chat" / f"{group}.jsonl"
    hist.parent.mkdir(parents=True, exist_ok=True)
    base = {"mentions": [], "timestamp": "2026-12-11T00:00:00+00:00", "reply_to": None}
    hist.write_text("".join(json.dumps({**base, **x}, ensure_ascii=False) + "\n" for x in lines), encoding="utf-8")


def test_history_tags_number_each_image(make):
    run = make()
    run.post("两张截图", images=pics(2))
    run.post("没有图")
    assert run._line(run.store.get(1)).endswith("两张截图 [图片 #1-1] [图片 #1-2]")
    assert run._line(run.store.get(2)).endswith("没有图")


def test_reply_to_image_message_sends_its_images(make, argvs):
    run = make()
    run.post("看板截图", images=pics(2))  # 没有 @：AI 不回复
    msg = run.post("@Codex 看图 按这张改", reply_to=1)
    reply = reply_to(run, msg["id"])
    assert "[看到 2 张 ok=True" in reply["text"] and reply["seen_images"] == ["1-1", "1-2"]
    assert image_args(argvs[-1]) == [path(run, 1, 1), path(run, 1, 2)]
    prompt = run._prompt(run.cfg.members["codex"], msg["id"], EMPTY, images.pick(run.store, run.files, "main", msg["id"]))
    assert "这条消息带了 2 张图片（#1-1、#1-2" in prompt and "已按这个顺序随这条消息一起附上" in prompt


def test_hash_reference_in_text_and_own_images(make, argvs):
    run = make()
    run.post("图 A", images=pics())
    run.post("图 B", images=pics())
    msg = run.post("@Codex 看图 对比 #1的图和#2；abc#2 ##1 #2a T-001 C:/Windows/win.ini - ../../secret.png 不算", images=pics())
    reply = reply_to(run, msg["id"])
    assert reply["seen_images"] == ["3-1", "2-1", "1-1"]  # 自己的在前，引用来的按消息从新到旧
    assert image_args(argvs[-1]) == [path(run, 3, 1), path(run, 2, 1), path(run, 1, 1)]
    assert not [a for a in argvs[-1] if "secret" in a or "win.ini" in a]  # 正文里的文字不会被当成路径
    # Claude（path）：提示词里列出路径，每条消息的附件目录各加一个 --add-dir
    msg = run.post("@Claude 看图 #1 #2")
    reply = reply_to(run, msg["id"], "claude")
    assert "[看到 2 张 ok=True add-dir=2" in reply["text"] and reply["seen_images"] == ["2-1", "1-1"]
    assert [a for a in argvs[-1] if a.startswith("--add-dir=")] == [f"--add-dir={Path(path(run, m, 1)).parent}" for m in (2, 1)]


def test_reply_and_hash_together_are_deduplicated(make, argvs):
    run = make()
    run.post("截图", images=pics())
    msg = run.post("@Codex 看图 #1 还是 #1", reply_to=1)
    reply = reply_to(run, msg["id"])
    assert reply["seen_images"] == ["1-1"] and image_args(argvs[-1]) == [path(run, 1, 1)]


def test_referenced_images_capped_at_four_newest_first(make, argvs):
    run = make()
    run.post("三张 A", images=pics(3))
    run.post("三张 B", images=pics(3))
    msg = run.post("@Codex 看图 #1 #2", images=pics(2))  # 自己的 2 张不算在 4 张里
    reply = reply_to(run, msg["id"])
    assert reply["seen_images"] == ["3-1", "3-2", "2-1", "2-2", "2-3", "1-1"]
    assert len(image_args(argvs[-1])) == 6
    picked = images.pick(run.store, run.files, "main", msg["id"])
    assert picked.omitted == 2
    assert "[引用的图片超过 4 张，只附上了最新的 4 张，省略了 2 张]" in run._prompt(run.cfg.members["codex"], msg["id"], EMPTY, picked)


def test_ai_or_other_group_messages_are_not_referenced(make, argvs, tmp_path):
    """被引用的消息是 AI 发的（历史里伪造了 images 也一样）不生效；引用编号只在本群里找，另一个群的同号消息不算。"""
    run = make()
    run.post("主群的图", images=pics())
    name = run.store.get(1)["images"][0]
    run.stop(announce=False)
    # AI 的消息带了（伪造的）图片，文件也真实存在：回复它、#编号引用它都不生效
    real = run.files.save("main", 2, pics())[0].name
    lines = [{"id": 1, "from": HUMAN, "text": "主群的图", "images": [name]},
             {"id": 2, "from": "claude", "text": "我的图", "images": [real]}]
    write_history(tmp_path, "main", lines)
    run = make()
    msg = run.post("@Codex 看图 #2", reply_to=2)
    reply = reply_to(run, msg["id"])
    assert "[看到 0 张" in reply["text"] and "seen_images" not in reply and not image_args(argvs[-1])
    # 另一个群：它的 #1 没有图；它的 #2 伪造了主群图片的文件名，但路径按本群拼出，文件不存在
    write_history(tmp_path, "other", [{"id": 1, "from": HUMAN, "text": "没有图"}, {"id": 2, "from": HUMAN, "text": "伪造", "images": [name]}])
    other = make(fake_data(group="other"))
    msg = other.post("@Codex 看图 #1 #2")
    reply = reply_to(other, msg["id"])
    assert "[看到 0 张" in reply["text"] and "seen_images" not in reply and not image_args(argvs[-1])
    prompt = other._prompt(other.cfg.members["codex"], msg["id"], EMPTY, images.pick(other.store, other.files, "other", msg["id"]))
    assert "[图片 #2-1 已不存在]" in prompt and str(run.files.root) not in prompt


def test_hash_in_ai_reply_does_not_trigger(make, argvs, tmp_path):
    """AI 回复里的 #编号和回复关系不触发：以 AI 消息为触发（例如它 @ 了别人）时不带任何引用来的图片。"""
    run = make()
    run.post("截图", images=pics())
    name = run.store.get(1)["images"][0]
    run.stop(announce=False)
    write_history(tmp_path, "main", [{"id": 1, "from": HUMAN, "text": "截图", "images": [name]},
                                     {"id": 2, "from": "claude", "text": "@Codex 看图 参考 #1", "reply_to": 1}])
    run = make()
    run._enqueue(["codex"], 2)
    reply = reply_to(run, 2)
    assert "[看到 0 张" in reply["text"] and "seen_images" not in reply and not image_args(argvs[-1])
    assert images.pick(run.store, run.files, "main", 2) == images.Picked()


def test_deleted_file_is_explained_not_an_error(make, argvs):
    run = make()
    run.post("两张", images=pics(2))
    Path(path(run, 1, 1)).unlink()
    msg = run.post("@Codex 看图 #1")
    msgs = settle(run)
    reply = reply_to(run, msg["id"])
    assert reply["seen_images"] == ["1-2"] and image_args(argvs[-1]) == [path(run, 1, 2)]
    assert not [m for m in msgs if m["from"] == SYSTEM]  # 不报错
    prompt = run._prompt(run.cfg.members["codex"], msg["id"], EMPTY, images.pick(run.store, run.files, "main", msg["id"]))
    assert "[图片 #1-1 已不存在]" in prompt and "#1-2" in prompt


def test_references_survive_board_restart(make, argvs):
    """看板重启（新建 Runner，内存里什么都没有）后，回复和 #编号引用照样能把旧图发给成员。"""
    first = make()
    first.post("重启前的图", images=pics())
    first.stop(announce=False)
    run = make()
    msg = run.post("@Codex 看图 #1")
    assert reply_to(run, msg["id"])["seen_images"] == ["1-1"] and image_args(argvs[-1]) == [path(run, 1, 1)]
    msg = run.post("@Codex 看图 回复它", reply_to=1)
    assert reply_to(run, msg["id"])["seen_images"] == ["1-1"]


def test_member_without_images_gets_the_note(make, argvs):
    run = make()
    run.post("截图", images=pics())
    msg = run.post("@Antigravity 看图", reply_to=1)
    msgs = settle(run)
    reply = reply_to(run, msg["id"], "agy")
    assert "看不到=True" in reply["text"] and "seen_images" not in reply
    assert not [a for a in argvs[-1] if "--image" in a or "--add-dir" in a]
    notes = [m["text"] for m in msgs if m["from"] == SYSTEM and m["reply_to"] == msg["id"]]
    assert len(notes) == 1 and notes[0].startswith("Antigravity 看不到这张图：")
