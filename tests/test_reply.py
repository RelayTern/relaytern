"""T-153：AI 的回复语言（nexus/reply.py）。设成中文、没设过和旧任务库都和以前一样；设成英文时提示词末尾多一段，任务文档、同步的提交说明用英文。
自动流转的提示词在 test_auto_start.py，导入格式在 test_project_actions.py，接入和新建项目的提交在 test_setup.py，规格里的 Manual check 在 test_asks.py。"""

import dataclasses
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from nexus import actions, config, mcp_server, reply, web
from nexus import db as nx
from nexus.chat import agents, config as chat_config
from nexus.chat.runner import Runner
from nexus.chat.store import HUMAN, Store
from nexus.db import NexusError

from .conftest import board, commit_all, git
from .test_chat import OLD_RULES, fake_data
from .test_keys import bearer, make_key
from .test_sync import OTHER, g, go, main, start  # noqa: F401
from .test_auto_sync import advance

LANGS = ("zh", "en")
EMPTY = {"upto": 0, "text": ""}


# ---------- 存在哪里 ----------


def test_no_setting_and_old_databases_are_chinese(dbp, tmp_path):
    assert (reply.lang(dbp), reply.tail(dbp), reply.words(dbp)) == ("zh", "", reply.WORDS["zh"])
    with closing(sqlite3.connect(dbp)) as conn, conn:
        conn.execute("DROP TABLE settings")  # T-153 以前的任务库
    assert reply.lang(dbp) == "zh"
    reply.prepare(dbp, "en")  # 已有的库只升级，不改语言
    assert reply.lang(dbp) == "zh" and reply.choose(dbp, "en") == "en" == reply.lang(dbp)
    broken = tmp_path / "broken.db"
    broken.write_text("不是数据库", encoding="utf-8")
    assert [reply.lang(p) for p in (None, tmp_path / "missing.db", broken)] == ["zh"] * 3  # 读不了不报错，也不顺手建一个
    assert not (tmp_path / "missing.db").exists()


def test_choose_accepts_only_two_values(dbp):
    for value in LANGS + LANGS:
        assert reply.choose(dbp, value) == value == reply.lang(dbp)
    for bad in (None, "", "EN", "fr", 1, True, ["en"], {"en": 1}):
        with pytest.raises(NexusError, match="zh 或 en"):
            reply.choose(dbp, bad)
    assert reply.lang(dbp) == "en"


@pytest.mark.parametrize("shown", LANGS)
def test_new_database_starts_with_the_given_language(tmp_path, monkeypatch, shown):
    monkeypatch.setenv("NEXUS_LANG", shown)
    other = "zh" if shown == "en" else "en"
    for name, first, want in (("a", None, shown), ("b", other, other)):  # 没写时跟命令行的语言
        path = tmp_path / name / "nexus.db"
        path.parent.mkdir()
        reply.prepare(path, first)
        assert reply.lang(path) == want
        reply.prepare(path, "zh" if want == "en" else "en")  # 再启动不改
        assert reply.lang(path) == want


def test_start_leaves_a_used_project_alone(tmp_path):
    for name, first in (("one", "en"), ("two", "zh")):
        reply.start(tmp_path / name, first)
        reply.start(tmp_path / name, "zh" if first == "en" else "en")
        assert reply.lang(tmp_path / name / "runtime" / "nexus.db") == first
    (tmp_path / "file").write_text("", encoding="utf-8")  # 建不了目录
    with pytest.raises(NexusError, match="没有记下 AI 的回复语言"):
        reply.start(tmp_path / "file", "en")


def test_words_are_the_same_set_in_both_languages():
    assert list(reply.WORDS["zh"]) == list(reply.WORDS["en"])
    assert all(v.isascii() for v in reply.WORDS["en"].values())


# ---------- 看板接口 ----------


def test_owner_changes_it_on_the_board(repo, dbp):
    app = web.create_app(config.Config(project=repo, db=dbp, agent=None, stale_min=45, web_port=8765))
    with board(app) as c:
        def now():
            return c.get("/api/state").json()["reply_lang"]

        assert now() == "zh"
        assert c.post("/api/reply-lang", json={"lang": "en"}).json() == {"reply_lang": "en"} and now() == "en"
        assert app.state.chat.runners["main"].board == dbp  # 群聊读的是同一个库，不用重启
        for body in ({"lang": "fr"}, {"lang": None}, {}):
            assert c.post("/api/reply-lang", json=body).status_code in (400, 422)
        key = bearer(app, make_key(app, "Jarvis", "project", "limits")[1])
        assert key.post("/api/reply-lang", json={"lang": "zh"}).status_code == 403 and now() == "en"
        assert key.get("/api/state").json()["reply_lang"] == "en"
        [ask] = c.get("/api/state").json()["asks"]
        assert (ask["via"], ask["action"], ask["name"]) == ("Jarvis", "language", "改 AI 的回复语言")


# ---------- 领取任务时的角色说明 ----------


def test_role_text_gets_the_tail_only_in_english(repo, dbp, monkeypatch):
    monkeypatch.setattr(mcp_server, "_cfg", config.load(env={"NEXUS_PROJECT": str(repo), "NEXUS_DB": str(dbp), "NEXUS_AGENT": "codex"}))
    tid = nx.create_task(dbp, "加功能", "规格")
    first = mcp_server.claim_task(tid)
    header, packet = first.split("\n\n---\n\n", 1)
    role = mcp_server.ROLE_IMPLEMENTER.format(tid="T-001")
    assert header.startswith(f"项目=repo 身份=codex 已领取 T-001（状态=doing）\n\n{role}\n\n") and header.endswith(mcp_server.CODE.partition("{")[2].rpartition("}")[2])
    assert "## Language" not in first
    reply.choose(dbp, "en")
    english = mcp_server.claim_task(tid).split("\n\n---\n\n", 1)
    assert english[0] == header + reply.TAIL and "加功能" in english[1] and "## Language" not in english[1]
    reply.choose(dbp, "zh")
    assert mcp_server.claim_task(tid).split("\n\n---\n\n", 1)[0] == header


# ---------- 群聊 ----------


@pytest.fixture
def chat(tmp_path, dbp, monkeypatch):
    monkeypatch.setattr(agents, "locate", lambda name, untrusted=(): (name, None))
    made = []

    def make(kind: str, at: Path | None = dbp, **member) -> Runner:
        data = fake_data()
        cfg = dataclasses.replace(chat_config.parse(data, kind), recent_messages=1, summary_batch=1, **member)
        made.append(Runner(cfg, Store(tmp_path / f"{len(made)}.jsonl"), tmp_path, board=at))
        return made[-1]

    yield make
    for run in made:
        run.stop(announce=False)


def test_chinese_chat_prompt_word_for_word(chat, dbp):
    """没有任务库、没设过、设成中文，都是 T-153 以前的原文。"""
    for at, choice in ((None, None), (dbp, None), (dbp, "zh")):
        if choice:
            reply.choose(dbp, choice)
        run = chat("project", at)
        codex, line = run.cfg.members["codex"], run._line(run.store.append(HUMAN, "你好"))
        assert run._prompt(codex, 1, EMPTY) == (
            f"# 你是 Codex\n{codex.role}\n\n" + OLD_RULES.replace("{names}", "Claude、Codex、Antigravity") + actions.GUIDE
            + f"\n\n## 最近的群消息\n{line}\n\n## 需要你回复的消息\n{line}\n\n请以 Codex 的身份直接写出你要发到群里的回复。")


@pytest.mark.parametrize("kind", ["project", "general"])
def test_english_chat_prompt(chat, dbp, kind):
    run = chat(kind)
    run.store.append(HUMAN, "这条里的「用中文」是人写的，不换")
    codex = run.cfg.members["codex"]
    before = run._prompt(codex, 1, EMPTY)
    rules, messages = before.split("\n\n## 最近的群消息\n", 1)
    assert "用中文" in rules and rules.count(actions.GUIDE) == (kind == "project")
    reply.choose(dbp, "en")
    after = run._prompt(codex, 1, EMPTY)
    want = rules.replace("用中文", "用英文").replace(actions.GUIDE, actions.GUIDE_EN)
    assert after == f"{want}\n\n## 最近的群消息\n{messages}{reply.TAIL}"
    assert (reply.FORMAT_EN in after) == (kind == "project") and "用中文" not in want
    reply.choose(dbp, "zh")
    assert run._prompt(codex, 1, EMPTY) == before


def test_custom_rules_are_switched_too(chat, dbp):
    run = chat("general", rules="我的规则：{names} 都用中文回答。")
    run.store.append(HUMAN, "你好")
    say = lambda: run._prompt(run.cfg.members["codex"], 1, EMPTY)  # noqa: E731
    assert "都用中文回答" in say()
    reply.choose(dbp, "en")
    assert "Antigravity 都用英文回答。" in say()


def test_summary_prompt(chat, dbp):
    run = chat("project")
    line = run._line(run.store.append(HUMAN, "旧的"))
    run.store.append(HUMAN, "新的")
    sent = []
    run._call = lambda member, prompt, *rest: sent.append(prompt) or agents.Result("", None, 1)
    for choice in LANGS:
        reply.choose(dbp, choice)
        run.summary_path.unlink(missing_ok=True)
        run._summarize(run.calls.gen)
    zh = ("请把下面的群聊记录压缩成摘要，供之后的对话参考。保留：已做的决定、分工、未完成事项、关键文件和结论；去掉寒暄。直接输出摘要正文，不要使用任何工具。\n\n"
          f"## 之前的摘要\n（无）\n\n## 新的记录\n{line}")
    assert sent == [zh, zh + reply.TAIL]


# ---------- 任务文档和提交说明 ----------


def test_task_document_headings(repo, gitops, dbp):
    base, task = gitops.head(), {"id": 1, "title": "加功能", "spec": "范围：写什么就是什么", "status": "approve", "implementers": "codex"}
    notes = [{"kind": "review", "agent": "claude", "created_at": "2026-12-30T00:00:00+00:00", "body": "通过"}]
    text = {x: gitops.render_task(dict(task, base_commit=base), notes, reply.WORDS[x]).read_text(encoding="utf-8") for x in LANGS}
    assert text["zh"] == (f"# T-001 加功能\n\n- 状态：approve\n- 实现者：codex\n- base_commit：{base}\n- 评审通过时 HEAD：{base}\n\n## 规格\n范围：写什么就是什么\n\n"
                          "## 改动统计\n```\n（无改动）\n```\n\n## 笔记\n### [review] claude · 2026-12-30T00:00:00+00:00\n通过\n")
    assert text["en"] == (f"# T-001 加功能\n\n- Status: approve\n- Built by: codex\n- base_commit: {base}\n- HEAD when the review passed: {base}\n\n## Spec\n范围：写什么就是什么\n\n"
                          "## Changes\n```\n(no changes)\n```\n\n## Notes\n### [review] claude · 2026-12-30T00:00:00+00:00\n通过\n")


@pytest.mark.parametrize("choice, headings", [("zh", ["## 规格", "## 改动统计", "## 笔记"]), ("en", ["## Spec", "## Changes", "## Notes"])])
def test_review_pass_writes_the_document_in_the_project_language(repo, gitops, dbp, choice, headings):
    reply.choose(dbp, choice)
    nx.create_task(dbp, "加功能", "规格")
    nx.claim(dbp, gitops, "codex", 1)
    (repo / "app.py").write_text("print('v2')\n", encoding="utf-8")
    nx.submit(dbp, gitops, "codex", 1, "完成")
    nx.claim(dbp, gitops, "claude", 1)
    nx.submit(dbp, gitops, "claude", 1, "通过", "pass")
    lines = (repo / ".nexus" / "tasks" / "T-001.md").read_text(encoding="utf-8").splitlines()
    assert [line for line in lines if line.startswith("## ")] == headings


@pytest.mark.parametrize("choice, word", [("zh", "同步"), ("en", "sync")])
def test_sync_commit_message(main, g, dbp, start, choice, word):  # noqa: F811
    path = start()
    reply.choose(dbp, choice)
    to = advance(main, OTHER)
    go(dbp, g)
    assert git(path, "log", "-1", "--format=%s").strip() == f"merge: {word} main {to[:12]} (T-001)"


def test_rules_sync_message_in_english(main, g, dbp, start):  # noqa: F811
    """「同步规则」：任务分支上已经有自己的提交时产生的合并提交。"""
    from nexus import sync
    path = start()
    commit_all(path, "第一轮")
    nx.reject(dbp, 1, "再改改")
    reply.choose(dbp, "en")
    to = advance(main, {"SPEC.md": "规则改了\n"})
    sync.rules(dbp, g, 1)
    assert git(path, "log", "-1", "--format=%s").strip() == f"merge: sync main {to[:12]} (T-001)"


def test_setting_is_plain_text_in_the_task_database(dbp):
    """MCP 服务不知道数据目录，所以存在任务库里；只有这一行。"""
    reply.choose(dbp, "en")
    with nx._read(dbp) as conn:
        assert json.dumps([tuple(r) for r in conn.execute("SELECT * FROM settings")]) == '[["reply_lang", "en"]]'
