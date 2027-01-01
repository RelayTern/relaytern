"""T-152：后台提示的英文（nexus/lang.py、en.json 的 backend 和 paths 两节）。

每条会显示给人的中文都要有英文：句式由 tests/lang_source.py 从源码里列出，不显示的登记在 HIDDEN，几处拼起来的登记在 JOINED。加了提示就在 en.json 的
backend 里加英文，变量写成 {0}、{1}；变量本身也是后台的提示时，英文里写成 {0:t}，是一串路径时写成 {0:f} 这样，字母是哪一种列表（见 KINDS）。后台加在路径上的说明放在 paths 里，按哪几种列表会有分组。"""

import ctypes
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from nexus import doctor, hub, lang
from nexus.tools import launch
from tests.lang_source import Reader

STATIC = Path(lang.__file__).parent / "static"
BACKEND, GROUPS = map(json.loads(lang.TABLE.read_text(encoding="utf-8")).get, ("backend", "paths"))
PATHS = {zh: en for notes in GROUPS.values() for zh, en in notes.items()}
KIND = {zh: kinds[0] for kinds, notes in GROUPS.items() for zh in notes}  # 每条说明，举一种会有它的列表（大写的是省掉后面时的结尾）
# 哪种列表里后台会加哪些说明。同名的文件只在会有这条说明的列表里才分不清，别的列表里一定原样
KINDS = {"f": "只有文件名（commit._names）", "d": "和评审清单的差别（integrity.drift）", "p": "全量测试前后的核对（checks._moved）", "g": "受保护路径的改动（scheduler.changes 和 _guard）",
         "s": "沙箱里的测试改动了什么（checks._moved，体检时是 Repo.unsaved）", "u": "没提交的内容（Repo.unsaved）", "l": "体检列出的名称（health._list）", "w": "主目录的变化（checks.watched）"}
TABLE = {**PATHS, **BACKEND}
WORD = re.compile(r"[\u4e00-\u9fff]")

ALL = None
# 不用写英文的，按原因分开：「文件 在哪里」→ 其中哪几条（按开头认，前面写 = 的要整句相同），ALL 是全部
HIDDEN = {
    "给 AI 的提示词、交接包和 MCP 工具的回应": {
        "actions.py GUIDE": ALL, "api.py Store.attempt": ("这是一次连接测试",), "auto/checks.py BOXED": ALL, "auto/checks.py NO_TESTS": ALL, "auto/checks.py HINT": ALL,
        "auto/checks.py _findings": ALL, "auto/scheduler.py SYNCED": ALL, "auto/scheduler.py PLACE": ALL, "auto/scheduler.py HINT": ALL, "auto/scheduler.py Auto._launch": ("\n\n以下由 Nexus", "{0}\n\n以下由 Nexus"),
        "chat/images.py *": ALL, "chat/runner.py RULES": ALL, "chat/runner.py Runner._line": ALL, "chat/runner.py Runner._prompt": ALL, "chat/runner.py Runner._summarize": ("请把下面的群聊记录",),
        "chat/agents.py invoke": ("（前文过长",), "claims.py *": ALL,"db.py _check_agent": ALL, "db.py claim": ALL, "db.py view_change": ALL, "db.py submit": ALL, "db.py add_note": ALL, "db.py list_tasks": ALL,
        "gitops.py NOTES_WARNING": ALL, "gitops.py Git.snapshot": ALL, "gitops.py Git._changes_section": ALL, "gitops.py Git._untracked_section": ALL, "gitops.py Git._notes_section": ALL,
        "gitops.py Git.handoff_packet": ALL, "hook_guard.py *": ALL, "mcp_server.py *": ALL, "plans.py FORMAT": ALL, "reply.py TAIL": ALL, "reply.py tail": ALL,
        "tools/sandbox_test.py MARK": ALL, "tools/sandbox_test.py run": ALL, "tools/sandbox_test.py main": ALL},
    "写进文件、任务规格和提交说明的": {
        "api.py SCHEMA": ALL, "db.py SCHEMA": ALL, "spend.py SCHEMA": ALL, "sandbox.py PROBE": ALL, "reply.py WORDS": ALL, "setup.py MESSAGE": ALL,
        "setup.py confirm": ("=chore: 接入 RelayTern",), "projects.py _initialize": ("初始化 RelayTern 项目",), "projects.py register": ALL, "projects.py set_work_root": ("修改允许的",),
        "tools/attach.py plan":("# 已确认",), "tools/attach.py plan.agent_protocol": ALL},
    "只写进日志的": {
        "asks.py record": ALL, "asks.py Watch.look": ALL, "auto/checks.py watched": ("主目录变化",), "auto/checks.py _work": ("=全量测试出错",), "auto/checks.py _execute": ("===== ",),
        "auto/health.py _work": ("体检出错", "体检结果写入失败"), "auto/notify.py Notifier.sync": ALL, "auto/restart.py mark": ALL, "auto/restart.py detect": ALL, "auto/restart.py clear": ALL,
        "auto/scheduler.py Auto._invoke": ALL, "chat/runner.py Runner.stop": ("停止时结束",), "chat/runner.py Runner._loop": ("群聊调用异常",), "chat/runner.py Runner._reply": ("群聊调用异常",),
        "db.py log": ("RelayTern：",), "sandbox.py _clean": ALL, "spend.py Paid._finish": ("这次调用的费用没有记下",), "tools/launch.py run": ("启动看板，端口", "看板已关闭", "重启看板")},
    "用来比较、认字段的": {
        "asks.py MANUAL": ALL, "auto/notify.py PAUSES": ("没有可用的(", "(claude|codex|agy)"), "auto/notify.py HALTS": ("检测到", "计数文件 ", "自动开工记录 "), "auto/notify.py Notifier._events": ("已立即停止",),
        "auto/scheduler.py Auto.review_edit": ALL, "auto/health.py _measure": ("子模块 ",), "auto/quota.py with_usage": ALL, "chat/config.py parse": ("所有人",), "compat.py REASONS": ("秒没有完成",),
        "lang.py LEAST": ALL, "lang.py TAIL": ALL, "lang.py alone": ALL, "lang.py whole.fits": ALL, "lang.py paths": ALL, "plans.py FIELD": ALL, "plans.py FIELDS": ALL, "plans.py ALL_FIELDS": ALL, "plans.py MULTILINE": ALL, "plans.py ENGLISH": ALL, "plans.py SAME": ALL, "plans.py check": ALL,
        "plans.py parse": ("=标题", "^标题", "^(标题", "=依赖", "=建议实现者", "=无", "=验收标准", "=人工验收", "=范围"), "security.py _covers": ALL, "tools/attach.py advice": ("（(", "(?s)")},
    "只是一句话里的一段，合起来的那句有英文": {
        "auto/globals.py origin": ALL, "auto/checks.py WHERE": ALL, "auto/checks.py _moved": ("={0} 等 {1} 项",), "doctor.py both": ("。没登录过的话",), "merge.py AGAIN": ALL, "security.py ONLY_BASE": ALL},
    "只用标点把变量连起来，可能的整句都写在 JOINED 里": {
        "actions.py mount.approve": ("=「{0}」{1}",), "asks.py by_key.check": ("={0}：{1}",), "integrity.py describe": ("={0}：{1}",), "sync.py _save": ("={0} {1} → {2}，{3}",)},
    "只用标点把变量连起来，两段都是没有歧义的提示，分开翻译": {"doctor.py main": ("=[{0}] {1}：{2}",), "hub.py Hub.proxy": ("={0}：{1}",), "tools/attach.py advice": ("={0}。",)},
    "自己带着中英文的": {"hub.py _down": ("<!doctype",)},
    "命令行参数的说明（只在 --help 里）": {"tools/attach.py main": ("指定用于",), "web.py main": ("目标项目 git", "数据库路径", "端口（", "指定看板复制", "由 nexus.tools.launch")},
}
# 源码里分几处写、合起来才是一句的：和列出来的句式一样，每条都要有英文
OVERALL = "提交历史和评审通过时对不上"  # integrity.drift 对不上时可能不是列路径，只有这一句（整句单独写，免得和文件名分不清）
JOINED = ("{0}（来自 {1}）", "没登录过的话，请自己在终端登录：{0}", "会员登录方式不受影响。", "这次什么都没改：密钥、设置和今天占用的额度都还是原来的。", "没有启动，也不会自动改回会员登录。",
          " 等 {0} 项", "「{0}」项目创建成功，已接入、提交并登记。总入口开着时会自动启动它的看板，稍后在「项目」页打开。",
          "{0} {1} → {2}，原来的测试结果继续有效{3}", "{0} {1} → {2}，要重新测试{3}", "{0} {1} → {2}，要重新评审{3}",
          "要由本人选择要不要重新评审：目标分支改了规则文件：{0}", "改动和评审通过时不一致：{0}", "改动和评审通过时不一致：评审通过时没有记录清单", f"改动和评审通过时不一致：{OVERALL}",
          "全量测试启动不了：{0}（{1}）（沙箱外）", "全量测试启动不了：{0} 没有安装 pytest（沙箱外）",  # 「（沙箱外）」不能当成括号里的原因
          "全量测试没有运行：只测试评审过的内容，现在对不上：评审通过时没有记录改动清单", f"全量测试没有运行：只测试评审过的内容，现在对不上：{OVERALL}",
          f"全量测试结果作废：测试期间有变化：{OVERALL}", f"全量测试结果作废：测试期间有变化：{OVERALL}（{{0}}）", f"全量测试结果作废：沙箱里的测试改动了工作目录，沙箱外的测试没有运行：{OVERALL}",
          "{0}：评审通过时没有这处改动", "{0}：任务分支改了 .nexus/ 里的文件，评审时看不到", "{0}：评审通过时已删除，提交里仍然存在", "{0}：评审通过时无法读取这个文件，无法核对",
          "{0}：评审通过时有这个文件，提交里没有", "{0}：提交的内容和评审通过时不一致")
FOUND = Reader().found()


def rules(f) -> list[tuple[str, str]]:
    """登记了这一条的（原因, 哪一项）。"""
    out = []
    for why, places in HIDDEN.items():
        for place, starts in places.items():
            file, top = place.split(" ")
            if file == f.file and top in ("*", f.top) and (starts is ALL or any(f"={f.text}" == s or f.text.startswith(s) for s in starts)):
                out.append((why, place))
    return out


SHOWN = [f for f in FOUND if not rules(f)]


def without_english(table: dict) -> list[str]:
    """table 里没有英文的句式，写明在哪个文件的哪一行；几处拼起来的写明在 JOINED。"""
    places = [*((f"nexus/{f.file}:{f.line} {f.top}", f.text) for f in SHOWN), *(("tests/test_lang.py JOINED", text) for text in JOINED)]
    return [f"{place}：{json.dumps(text, ensure_ascii=False)}" for place, text in places if text not in table]


def test_every_message_people_can_see_has_english():
    """加了提示、没有写英文时在这里失败，列出是哪个文件的哪一行。"""
    missing = without_english(TABLE)
    assert not missing, f"有 {len(missing)} 条后台提示在 en.json 的 backend 里没有英文：\n" + "\n".join(missing)


def test_any_missing_sentence_is_named():
    """每一条都试一次：从英文表里拿掉它，就会指出正是这一句，拼起来的和路径的说明也一样。"""
    everything = without_english({})
    for zh in TABLE:
        assert [line for line in everything if line.endswith(f"：{json.dumps(zh, ensure_ascii=False)}")], zh
    for zh in ("全量测试启动不了：{0}（{1}）", "{0}（沙箱外）", "全量测试异常退出：{0}", "{0}（已提交）", *JOINED):  # 前三条分别在 _execute、measure、_work 里拼起来
        named = without_english({k: v for k, v in TABLE.items() if k != zh})
        assert named and all(json.dumps(zh, ensure_ascii=False) in line for line in named), zh


def test_no_leftovers():
    used = {f.text for f in SHOWN} | set(JOINED)
    assert not [zh for zh in TABLE if zh not in used] and not set(PATHS) & set(BACKEND)  # 源码里已经没有的句式
    hit = {rule for f in FOUND for rule in rules(f)}
    assert not [(why, place) for why, places in HIDDEN.items() for place in places if (why, place) not in hit]


def test_a_new_message_without_english_is_reported(tmp_path):
    """各种写法的提示都列得出来：条件、相加、常量、别的模块的常量、嵌在变量里的。说明文字不算。"""
    (tmp_path / "a.py").write_text('"""说明"""\nWHY, N = "原因不明", 3\n', encoding="utf-8")
    (tmp_path / "b.py").write_text('import a\ndef f(x, y):\n    """说明"""\n    raise Error(f"读不了 {x}（{a.WHY}）" + ("，请重试" if y else "") + f"：{y or \'没有输出\'}")\n'
                                   'def g(x):\n    return "没有 {}".format("、".join(p + " 个文件" for p in x))\n', encoding="utf-8")
    assert {(f.file, f.top, f.line, f.text) for f in Reader(tmp_path).found()} == {
        ("a.py", "WHY", 2, "原因不明"), ("b.py", "f", 4, "读不了 {0}（原因不明），请重试：{1}"), ("b.py", "f", 4, "读不了 {0}（原因不明），请重试：没有输出"),
        ("b.py", "f", 4, "读不了 {0}（原因不明）：{1}"), ("b.py", "f", 4, "读不了 {0}（原因不明）：没有输出"), ("b.py", "g", 6, "没有 {}"), ("b.py", "g", 6, "{0} 个文件")}


def test_joined_messages_are_listed(tmp_path):
    """几个常量拼起来的整句（auto/checks.py 的写法）：连着赋值的常量、文字表里写死的一项、「变量 += 文字」、只用标点连起来的变量。"""
    (tmp_path / "c.py").write_text('ALL = A, B = (\n    "没有运行", "启动不了")\nIN, OUT = "in", "out"\nWHERE = {IN: "（里面）", OUT: "（外面）"}\n'
                                   'def f(x, why):\n    why += WHERE[OUT] if x else ""\n    return f"{B}：{x}（{why}）", f"{x}：{why}", WHERE[x]\n', encoding="utf-8")
    assert {(f.line, f.text) for f in Reader(tmp_path).found() if f.top == "f"} == {(6, "{0}（外面）"), (7, "启动不了：{0}（{1}）"), (7, "{0}：{1}")}


# ---------- 每个句式 ----------

VALUES = {"simple": lambda i: f"v{i}", "titles, paths and commands": lambda i: ["「修复」登录：第 2 步（重要）", r"F:\项目 甲\a（1）.txt", 'git commit -m "a; b"'][i % 3] + f" #{i}",
          "looks like a pattern": lambda i: f"{{0}} {{1:t}} $& \\1 #{i}"}


CODES = ("Antigravity 返回状态 {0}：{1}", "退出码 {0}：{1}")  # 冒号前面只会是状态和退出码，不会是写着冒号的标题


def shortened(zh: str, value):
    """后台至少列出 8 个才会省掉后面的，所以「{1} 等 {2} 项」的 {1} 要填够 8 个。"""
    return lambda i: "、".join([value(i)] * 8) if i == 1 and "{1} 等 {2} 项" in zh else value(i)


def filled(zh: str, value) -> tuple[str, str]:
    """（填好的中文, 应当得到的英文）。英文里接着翻译的变量填「已登录」，其他的（包括路径）填 value(第几个)。"""
    nested = {int(m[1]) for m in lang.HOLE.finditer(TABLE[zh]) if m[2] == "t"}
    value = shortened(zh, value)
    return tuple(lang.HOLE.sub(lambda m, word=word: word if int(m[1]) in nested else value(int(m[1])), text) for text, word in ((zh, "已登录"), (TABLE[zh], "signed in")))


@pytest.mark.parametrize("value", VALUES.values(), ids=VALUES)
def test_every_sentence_is_recognized_and_keeps_its_variables(value):
    """逐句换上示例变量：认得出是这一句，英文里每个变量都原样在，次序对。"""
    wrong = []
    for zh in TABLE:
        text, want = filled(zh, (lambda i: str(i)) if zh in CODES else value)
        if zh.startswith(" 等 "):  # 只接在很长的一串路径后面
            many = "、".join(["已登录"] * 10)
            text, want = many + zh.format(12), many + PATHS[zh].format(12)
        if (got := lang.paths(text, KIND[zh].lower()) if zh in PATHS else lang.translate(text)) != want:
            wrong.append(f"{zh}\n  应当是 {want}\n  实际是 {got}")
    assert not wrong, f"{len(wrong)} 条：\n" + "\n".join(wrong)


def test_unknown_reasons_stay_in_their_own_sentence():
    """接着翻译的变量里是认不出的原文（系统或程序的输出）时，仍然认成这一句，原文照样留着，不会被别的句式抢走。
    known 是仅有的例外，都不丢字：括号里认不出时，和「资料（v2）」这样的文件名分不开，按文件名原样保留。
    前两条的原因只会是代码里固定的几种，都有英文，实际走不到这里；第三条只是括号还是中文的写法。"""
    void = "The full test result is void: something changed during the test: "
    known = {
        "全量测试结果作废：测试期间有变化：{0}（{1}）": void + "{0}（{1}）",
        "全量测试结果作废：测试期间有变化：提交历史和评审通过时对不上（{0}）": void + "提交历史和评审通过时对不上（{0}）",
        "全量测试启动不了：{0}（{1}）（沙箱外）": "The full test could not start: {0}（{1}） (outside the sandbox)",
    }
    wrong = []
    for zh, en in BACKEND.items():
        fill = lambda sentence, value=shortened(zh, "没人写过的话{}".format): lang.HOLE.sub(lambda m: value(int(m[1])), sentence)  # noqa: E731
        if ":t}" in en and (got := lang.translate(fill(zh))) != fill(known.get(zh, en)):
            wrong.append(f"{zh}\n  {got}")
    assert not wrong, f"{len(wrong)} 条：\n" + "\n".join(wrong)


# 几处拼起来的整句，按代码实际写出来的样子：（中文, 英文）
REFUSED = "批处理脚本要经过 cmd.exe 才能运行，请直接写程序和参数"
REAL = [
    ("能用的命令行工具有 3 家（Claude Code、Codex CLI、Antigravity CLI）", "Working command-line tools: 3 (Claude Code, Codex CLI, Antigravity CLI)"),
    ("结论：可以用 RelayTern。另外请看一下这几项：Git、Python、已登录。", "Result: RelayTern is ready to use. Also have a look at these items: Git, Python, signed in."),
    ("任务标题：甲、乙", "Task title: 甲、乙"),
    ("codex 正在 项目甲 T-001、项目乙 T-002 工作", "codex is working on 项目甲 T-001, 项目乙 T-002"),
    ("http 只能用于本机地址（localhost、127.0.0.1），别的地址要用 https", "http is only for addresses on this computer (localhost, 127.0.0.1). Use https for others"),
    (f"全量测试启动不了：./run.cmd（{REFUSED}）", "The full test could not start: ./run.cmd (batch scripts need cmd.exe to run. Write the program and its arguments directly)"),
    (f"全量测试启动不了：./run.cmd（{REFUSED}）（沙箱外）",
     "The full test could not start: ./run.cmd (batch scripts need cmd.exe to run. Write the program and its arguments directly) (outside the sandbox)"),
    ("全量测试启动不了：D:/工具（新）/跑.exe（找不到这个命令）（沙箱外）", "The full test could not start: D:/工具（新）/跑.exe (the command was not found) (outside the sandbox)"),
    ("全量测试启动不了：py（[WinError 5] 拒绝访问。: 'x'）", "The full test could not start: py ([WinError 5] 拒绝访问。: 'x')"),  # 系统给的原文认不出，原样
    ("全量测试启动不了：.venv/python 没有安装 pytest（沙箱外）", "The full test could not start: pytest is not installed for .venv/python (outside the sandbox)"),
    ("全量测试异常退出（退出码 3）", "The full test exited abnormally (exit code 3)"),
    ("全量测试异常退出（退出码 3）（沙箱外）", "The full test exited abnormally (exit code 3) (outside the sandbox)"),
    ("全量测试没有收集到测试（退出码 5）（沙箱外）", "The full test found no tests (exit code 5) (outside the sandbox)"),
    ("全量测试异常退出：找不到这个命令", "The full test exited abnormally: the command was not found"),
    ("全量测试超时：超过 60 秒没有完成，已结束进程树（沙箱外）", "The full test timed out: not finished after 60 seconds, so its processes were ended (outside the sandbox)"),
    ("沙箱不可用，全量测试没有运行：沙箱没有启动：找不到 codex 命令；请确认已安装并在 PATH 中",
     "The sandbox is not available, so the full test did not run: the sandbox did not start: the codex command was not found. Make sure it is installed and in PATH"),
    ("全量测试没有运行：只测试评审过的内容，现在对不上：已登录、AGENTS.md（已提交）、说明.md",
     "The full test did not run: only reviewed content is tested, and it no longer matches: 已登录、AGENTS.md (committed), 说明.md"),
    ("全量测试没有运行：只测试评审过的内容，现在对不上：检查失败（找不到这个命令）", "The full test did not run: only reviewed content is tested, and it no longer matches: the check failed (the command was not found)"),
    ("全量测试结果作废：测试期间有变化：已登录（已提交）", "The full test result is void: something changed during the test: 已登录 (committed)"),
    ("全量测试结果作废：测试期间有变化：HEAD（1a → 2b）、已登录（全量测试异常退出（退出码 3）（沙箱外））",
     "The full test result is void: something changed during the test: HEAD (1a → 2b), 已登录 (The full test exited abnormally (exit code 3) (outside the sandbox))"),
    ("全量测试结果作废：沙箱里的测试改动了工作目录，沙箱外的测试没有运行：未跟踪 已登录、未提交 b.txt",
     "The full test result is void: tests in the sandbox changed the working folder, so tests outside the sandbox did not run: untracked 已登录、uncommitted b.txt"),
    ("main 1a → 2b，要重新评审，人选择了「重新评审」，合并结果里有两边都没有的内容：已登录",
     "main 1a → 2b, review again, a person chose “review again”, the merge result has content that neither side had: 已登录"),
    ("main 1a → 2b，要重新测试", "main 1a → 2b, test again"), ("main 1a → 2b，要重新评审，由人要求", "main 1a → 2b, review again, asked for by a person"),
    ("已登录：评审通过时没有这处改动；b；c.txt：提交的内容和评审通过时不一致；（整体）：评审通过时没有记录清单",
     "已登录: this change was not there when the review passed; b；c.txt: the committed content differs from what passed the review; (Overall): no list was saved when the review passed"),
    ("T-003 现在不能由「助手」提交并完成，什么都没做。还缺：\n· 改动和评审通过时不一致：已登录、b.txt\n· 现在不能提交：暂存区已经有内容，请先清空暂存区：a.txt、已停止；提交说明不能为空",
     None),
    ("已停止：目录不存在", "Stopped: Folder missing"),
    ("「我的接入」：这个密钥现在解不开：可能换过 Windows 账号，或者内容损坏。请换一次密钥。会员登录方式不受影响。",
     "“我的接入”: This key cannot be decrypted. The Windows account may have changed, or the data is damaged. Replace the key. Plan sign-in is not affected."),
]


@pytest.mark.parametrize("zh,en", REAL)
def test_joined_messages_as_the_code_writes_them(zh, en):
    if en is None:  # 前面和其他测试一样，只核对两条原因
        first, *rest = lang.translate(zh).splitlines()
        assert not lang.HAN.search(first.replace("“助手”", "")), first
        assert rest == ["· The changes differ from what passed the review: 已登录、b.txt",
                        "· Cannot commit now: something is already staged. Unstage it first: a.txt、已停止; the commit message is empty"]
    else:
        assert lang.translate(zh) == en


def test_paths_named_like_a_message_are_kept():
    """文件名正好是一句后台提示：不管在哪个句式里、单独一个还是一串，都原样；只有后台加的说明翻译。"""
    names = ["资料（v2）", *(zh for zh in BACKEND if not re.search(r'[\\/:*?"<>|\n{]|。$', zh) and zh not in JOINED and f"{zh}：{{0}}" not in BACKEND)]
    # 上面是 Windows 上能当文件名的。不算以句号结尾的，和后面接着列路径的那几个字（「改动和评审通过时不一致：甲」里，冒号前面是提示还是文件名，字面上完全一样）
    assert len(names) > 250 and {"已登录", "已停止", "没有"} & set(names)
    lists = [(zh, int(m[1]), m[2]) for zh, en in BACKEND.items() for m in lang.HOLE.finditer(en) if m[2] not in (None, "t", "c")]
    assert len(lists) > 25 and {kind for _, _, kind in lists} == {*KINDS} - {"l", "w"}  # 这两种只由接口单独给出
    wrong = []
    for n, name in enumerate(names):
        for text, noted in ((name, name), (f"{name}、b.txt", f"{name}、b.txt"), (f"a（1）.txt、{name}", f"a（1）.txt、{name}"), (f"{name}（已提交）、{name}", f"{name} (committed), {name}")):
            for zh, hole, kind in lists if name in ("已登录", "资料（v2）") else [lists[n % len(lists)]]:
                fill = lambda sentence, path, word, hole=hole: lang.HOLE.sub(lambda m: path if int(m[1]) == hole else word if m[1] in nested else f"v{m[1]}", sentence)  # noqa: E731
                nested = {m[1] for m in lang.HOLE.finditer(BACKEND[zh]) if m[2] == "t"}
                want = noted if kind in "pgs" else text  # 只有这几种列表里后台会写「（已提交）」
                assert lang.paths(text, kind) == want
                more = "".join(f"{i}.txt、" for i in range(8)) if "{1} 等 {2} 项" in zh else ""  # 至少列出 8 个才会省掉后面的
                said = fill(zh, more + text, "已登录")
                if said not in BACKEND and (got := lang.translate(said)) != fill(BACKEND[zh], more + want, "signed in"):  # 正好是另一条完整提示的（见 OVERALL）分不清
                    wrong.append(f"{zh} ← {text}\n  {got}")
    assert not wrong, f"{len(wrong)} 条：\n" + "\n".join(wrong[:20])


def test_long_lists_of_paths():
    ten = "、".join(["已登录", *(f"{i}.txt" for i in range(9))])
    assert lang.translate(f"暂存区已经有内容，请先清空暂存区：{ten} 等 12 个") == f"something is already staged. Unstage it first: {ten} and more, 12 in total"
    assert lang.paths("报告 等 12 个", "f") == "报告 等 12 个"  # 只有一个：这就是文件名
    for tail in (" 等 5 个", " 等 10 个", " 等 几 个", " 等 12 项"):  # 十个里的最后一个叫这个名字：列得出十个又省掉后面的，总数一定大于 10，单位是「个」
        assert lang.paths(ten + tail, "f") == ten + tail
    head, rest = "检测到受保护路径相对 HEAD 有改动：", "。自动流转已暂停，不再调起任何 CLI。处理完以后，点页面顶部的「自动流转」开关重新打开。"
    assert "HEAD: 报告 等 12 项. Autopilot" in lang.translate(f"{head}报告 等 12 项{rest}")
    assert f"HEAD: {ten} and more, 12 in total. Autopilot" in lang.translate(f"{head}{ten} 等 12 项{rest}")


def names_like_notes() -> list[str]:
    """看起来像后台说明的文件名：每条说明填进各种值，单独一个，或者夹在别的文件中间。"""
    many = "、".join(["已登录"] * lang.LEAST["项"])
    return [text for zh in PATHS for value in VALUES.values() for one in [filled(zh, value)[0]] for text in (one, f"已登录、{one}、已停止", many + one)] + ["", "已登录", "报告 等 12 个", "、"]


PLAIN = ("现在的改动和评审通过时不完全相同：", "清单里有受保护路径或提交时会执行的配置：", "清单里有无法读取的文件：", "暂存区已经有内容，请先清空暂存区：")  # commit._check


def test_plain_lists_of_files_keep_every_name():
    """后台只列文件名的地方（commit._names）：文件名和后台的说明写法一样，例如「v0（已提交）」「未提交 v0」，也逐字不变；只翻译末尾省掉了几个。"""
    names = names_like_notes()
    assert {"v0（已提交）", "未提交 v0", "已登录、v0（已提交）、已停止"} <= {*names}
    for zh in PLAIN:
        english = BACKEND[zh + "{0}"].removesuffix("{0:f}")
        for name in names:
            assert lang.translate(zh + name) == english + name
    lists = [zh for zh, en in BACKEND.items() if ":f}" in en]
    assert len(lists) > 20 and {zh + "{0}" for zh in PLAIN} <= {*lists}
    for zh in lists:
        for name in ("v0（已提交）", "未提交 v0", "a.txt、HEAD（1 → 2）、b（索引标记 S）", "检查失败（v2）"):
            fill = lambda sentence, word: lang.HOLE.sub(lambda m: name if f"{{{m[1]}:f}}" in BACKEND[zh] else word if f"{{{m[1]}:t}}" in BACKEND[zh] else f"v{m[1]}", sentence)  # noqa: B023,E731
            assert lang.translate(fill(zh, "已登录")) == fill(BACKEND[zh], "signed in")
    assert lang.translate(f"现在不能提交：{PLAIN[3]}v0（已提交）、未提交 v0；提交说明不能为空") == (  # 和别的提示连在一起时（asks.py）
        "Cannot commit now: something is already staged. Unstage it first: v0（已提交）、未提交 v0; the commit message is empty")
    ten = "、".join(["v0（已提交）", "未提交 v0", *(f"{i}.txt" for i in range(8))])
    assert lang.translate(f"{PLAIN[3]}{ten} 等 12 个") == f"something is already staged. Unstage it first: {ten} and more, 12 in total"


def test_each_kind_of_list_translates_only_its_own_notes():
    """别的列表才有的说明，在这种列表里就是文件名。"""
    assert {kind for kinds in GROUPS for kind in kinds.lower()} == {*KINDS}
    for kinds, notes in GROUPS.items():
        for zh in notes if kinds.islower() else ():
            if zh.startswith("……"):
                continue  # 说一共有几项的两条写法相近，数目由后台写，不带文件名
            text, want = filled(zh, VALUES["simple"])
            for kind in KINDS:
                assert lang.note(text, kind) == lang.paths(text, kind) == (want if kind in kinds else text), (kind, text)
    assert lang.translate("检测到受保护路径相对 HEAD 有改动：未提交 v0、甲（已提交）。自动流转已暂停，不再调起任何 CLI。处理完以后，点页面顶部的「自动流转」开关重新打开。").startswith(
        "Found changes in protected paths, compared with HEAD: 未提交 v0、甲 (committed). Autopilot")
    left = "D:/x 里有还没提交的内容，没有清理（共 3 项）：未跟踪 未提交 v0、未提交 a、b（已提交）、子模块 c"  # 说明后面的整个都是路径
    assert lang.translate(left).endswith(": untracked 未提交 v0、uncommitted a、b（已提交）、submodule c")
    assert lang.translate("改动和评审通过时不一致：HEAD（1a → 2b）、v0（已提交）") == "The changes differ from what passed the review: HEAD (1a → 2b), v0（已提交）"


def test_the_table_itself():
    holes = lambda text: sorted(int(m[1]) for m in lang.HOLE.finditer(text))  # noqa: E731
    keyword = re.compile("建议实现者|T1：标题|「依赖：无」")  # 方案里要照抄的中文写法
    for zh, en in TABLE.items():
        assert holes(zh) == list(range(len(holes(zh)))) and set(holes(en)) == set(holes(zh)), zh  # 变量没有丢
        assert not re.search(r":[a-z]\}", zh) and not lang.HAN.search(keyword.sub("", en)), en
        assert WORD.search(zh) or zh in ("「{0}」：{1}", "HEAD（{0} → {1}）"), zh
    assert len(BACKEND) > 600
    assert len(Path(lang.__file__).read_text(encoding="utf-8").splitlines()) <= 180  # CONFIRMED.md「英文界面」


def test_values_that_are_messages_are_translated_too():
    """变量本身是后台的提示时接着翻译，几条连在一起的也认；里面的用户内容仍然原样。"""
    assert lang.translate("没有调起 codex：沙箱没有启动：找不到 codex 命令；请确认已安装并在 PATH 中") == (
        "codex was not started: the sandbox did not start: the codex command was not found. Make sure it is installed and in PATH")
    assert lang.translate("没有可用的评审方（claude 被标记限流至 2026-01-02T03:04:05Z（来自 other）；找不到命令 agy），等你处理") == (
        "No one is available for this step: Review (claude is limited until 2026-01-02T03:04:05Z (from other); the command agy was not found). It needs you")
    assert lang.translate("超过 60 秒没有回应，已经结束它；请稍后重试。没登录过的话，请自己在终端登录：codex login") == (
        "no answer for 60 seconds, so it was ended. Try again later. If you have never signed in, sign in yourself in a terminal: codex login")
    said = lang.translate("T-003 现在不能由「助手」提交并完成，什么都没做。还缺：\n· 不是待人工确认：现在是 todo，内容和测试要等评审通过以后再看\n· 没有填写验收说明")
    assert said.splitlines()[1:] == ["· Not waiting for approval: it is todo now, and the content and tests are checked after the review passes", "· No check notes were written"]
    assert "“助手”" in said
    assert lang.translate("检测到受保护路径相对 HEAD 有改动：AGENTS.md（运行期间被修改）、.nexus/规则.md（已提交）。自动流转已暂停，不再调起任何 CLI。"
                          "AGENTS.md 是写给 AI 的项目规则，提交过，不要删；想留下改动就提交，不想要就还原。处理完以后，点页面顶部的「自动流转」开关重新打开。") == (
        "Found changes in protected paths, compared with HEAD: AGENTS.md (changed during the run), .nexus/规则.md (committed). Autopilot is paused and starts no CLI. "
        "AGENTS.md is the project rules for the AI. It is committed, so do not delete it. Commit the change to keep it, or undo it. After that, turn “Autopilot” on again at the top of the page.")


@pytest.mark.parametrize("text", ["这句话没有人写过。", "任务标题里写着：已停止了一半", "已停止；这半句认不出来", "plain text", "", "……", "不能推送"])
def test_unknown_text_is_shown_as_it_is(text):
    """认不出的整句原样显示，不会一半英文一半中文。"""
    assert lang.translate(text) == text


def test_user_content_that_looks_like_a_message_is_kept():
    """任务标题正好是一句后台提示、文件正好叫这个名字：在变量里都原样。"""
    assert lang.translate("任务标题：已登录") == "Task title: 已登录"
    assert lang.translate("图片 已停止 不存在。") == "The image 已停止 does not exist."
    assert lang.translate("gh api GET x 失败（退出码 1）：已停止") == "gh api GET x failed (exit code 1): 已停止"


def test_missing_table_means_chinese(tmp_path, monkeypatch):
    for content in (None, "{", "{}"):
        path = tmp_path / f"{content}".replace("{", "a").replace("}", "b")
        if content is not None:
            path.write_text(content, encoding="utf-8")
        monkeypatch.setattr(lang, "TABLE", path)
        for cached in (lang.sentences, lang.translate):
            cached.cache_clear()
        assert lang.translate("已登录") == "已登录"
    for cached in (lang.sentences, lang.translate):
        cached.cache_clear()


# ---------- 用哪种语言 ----------


def test_language_of_the_command_line(monkeypatch):
    """NEXUS_LANG 优先；没写或写错时看 Windows 的显示语言，中文（不分简体繁体）用中文，其他用英文。"""
    for chosen, ui, want in (("en", 0x0804, True), ("ZH ", 0x0409, False), ("", 0x0804, False), ("", 0x0404, False), ("", 0x0409, True), ("fr", 0x0411, True), ("fr", 0x0804, False)):
        monkeypatch.setenv("NEXUS_LANG", chosen)
        monkeypatch.setattr(ctypes, "windll", SimpleNamespace(kernel32=SimpleNamespace(GetUserDefaultUILanguage=lambda ui=ui: ui)), raising=False)
        assert lang.english() is want and lang.say("已登录") == ("signed in" if want else "已登录"), (chosen, ui)


def test_chinese_output_is_unchanged(monkeypatch):
    monkeypatch.setenv("NEXUS_LANG", "zh")
    for f in SHOWN:
        assert lang.say(f.text) is f.text


def test_doctor_prints_the_chosen_language(monkeypatch, capsys):
    """环境检查：中文和以前逐字相同；英文里没有中文，路径和版本号原样。看板用的 inspect() 一直是中文，由页面翻译。"""
    path = r"D:\工具\git.exe"
    items = [("Windows", doctor.OK, "版本 10.0.26300"), (doctor.GIT, doctor.OK, f"版本 2.40.1，位置 {path}"), ("Codex CLI 登录", doctor.BAD, "没有登录；请自己在终端登录：codex login"),
             (doctor.PAIR, doctor.OK, "能用的命令行工具有 2 家（Claude Code、Antigravity CLI）"),
             ("Claude Code 登录", doctor.UNKNOWN, "超过 60 秒没有回应，已经结束它；请稍后重试。没登录过的话，请自己在终端登录：claude auth login（旧版本先运行 claude，再输入 /login）"),
             (doctor.PAIR, doctor.BAD, "能用的命令行工具有 1 家（Claude Code），跨厂商评审至少要两家；请先处理上面没有通过的命令行工具")]
    result = {"ok": False, "text": f"结论：现在还不能用 RelayTern。原因见上面这几项：{doctor.GIT}、{doctor.PAIR}。处理好以后再运行一次。",
              "items": [dict(zip(("name", "state", "text"), item)) for item in items]}
    monkeypatch.setattr(doctor, "inspect", lambda: result)
    monkeypatch.setattr("sys.stdout.reconfigure", lambda **_: None, raising=False)
    monkeypatch.setenv("NEXUS_LANG", "zh")
    assert doctor.main() == 1
    assert capsys.readouterr().out == "正在检查，可能要一两分钟……\n" + "".join(f"[{state}] {name}：{text}\n" for name, state, text in items) + f"\n{result['text']}\n"
    monkeypatch.setenv("NEXUS_LANG", "en")
    assert doctor.main() == 1
    out = capsys.readouterr().out
    assert path in out and not lang.HAN.search(out.replace(path, "")), out
    assert "Working command-line tools: 2 (Claude Code, Antigravity CLI)" in out
    assert "[Problem] Codex CLI sign-in: not signed in, sign in yourself in a terminal: codex login" in out.splitlines()
    assert out.endswith("\nResult: RelayTern cannot be used yet. See these items above: Git command, Cross-company review. Fix them and run this again.\n")


# ---------- 弹框，和后台直接写出来的页面 ----------


@pytest.mark.parametrize("chosen", ["zh", "en"])
def test_startup_dialog(chosen, nexus_data, monkeypatch):
    """启动失败的弹框：中文和以前逐字相同；英文里日志认得出的行也翻译，认不出的和路径原样。日志本身不变。"""
    monkeypatch.setenv("NEXUS_LANG", chosen)
    log, shown = nexus_data / "board.log", []
    log.write_text("--- 旧的\n旧内容\n--- 开始\nRelayTern 看板启动失败：没有这个 API 接入，可能已经删除，请刷新页面。\nTraceback：别的程序写的\n", encoding="utf-8")
    before = log.read_bytes()

    def failed(*_):
        raise launch.Failed("看板启动失败（退出码 2）")
    monkeypatch.setattr(launch, "run", failed)
    monkeypatch.setattr(launch, "WINDOWS", True)
    box = SimpleNamespace(MessageBoxW=lambda _, text, title, flags: shown.append((title, text)))
    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(user32=box), raising=False)
    launch.main()
    if chosen == "zh":
        want = "RelayTern 看板", ("看板没有在运行。\n\n原因：看板启动失败（退出码 2）\n\n日志最后几行：\n开始\nRelayTern 看板启动失败：没有这个 API 接入，可能已经删除，请刷新页面。\nTraceback：别的程序写的\n\n"
                                f"日志位置：{log}\n\n处理好以后再双击 start-nexus.bat。")
    else:
        want = "RelayTern board", ("The board is not running.\n\nReason: The board could not start (exit code 2)\n\nLast lines of the log:\n开始\n"
                                   f"The RelayTern board could not start: This API connection does not exist. It may have been deleted. Refresh the page.\nTraceback：别的程序写的\n\nLog file: {log}\n\nFix the problem, then double-click start-nexus.bat again.")
    assert shown == [want] and log.read_bytes() == before


PICKED = """const code = JSON.parse(process.argv[2]), out = [];
for (const [saved, language] of [[null, "zh-CN"], [null, "en-US"], [null, "zha"], ["zh", "en"], ["en", "zh"], ["x", "zh"]]) {
  const document = { title: "", documentElement: {}, body: { replaceChildren(x) { this.now = x; } }, querySelector: (s) => s === "template" ? { content: "en" } : { textContent: "T" } };
  new Function("localStorage", "navigator", "document", code)({ getItem: () => saved }, { language }, document);
  out.push(document.body.now === "en" && document.title === "T" && document.documentElement.lang === "en");
}
process.stdout.write(JSON.stringify(out));"""


@pytest.mark.skipif(not shutil.which("node"), reason="要有 node")
def test_page_of_a_stopped_project_has_both_languages(tmp_path):
    """没有运行的项目的说明页：正文是中文；浏览器要英文时换成 <template> 里的，规则和登录页相同。"""
    page = hub._down("shop", "目录不存在：恢复或重新建好以后会自动启动，也可以检查数据目录的 projects.json").body.decode("utf-8")
    body, rest = page.split("<template>")
    english, rest = rest.split("</template>")
    assert "<h1>项目 shop 的后台未运行</h1><p>原因：目录不存在：恢复或重新建好以后会自动启动，也可以检查数据目录的 projects.json</p>" in body
    assert "<h1>Project shop is not running</h1>" in english and not lang.HAN.search(english), english
    script = tmp_path / "pick.js"
    script.write_text(PICKED, encoding="utf-8")
    p = subprocess.run([shutil.which("node"), str(script), json.dumps(rest.split("<script data-lang>")[1].split("</script>")[0])], capture_output=True, timeout=60)
    assert p.returncode == 0, p.stderr.decode("utf-8", "replace")
    assert json.loads(p.stdout) == [False, True, True, False, True, False]


# ---------- 页面用同一套规则 ----------


@pytest.mark.skipif(not shutil.which("node"), reason="要有 node")
@pytest.mark.parametrize("page", ["v5.html", "chat.html"])
def test_pages_translate_exactly_like_the_command_line(page, tmp_path):
    """页面里的 trMsg() 和 lang.translate() 逐条比较：全部句式、连在一起的、认不出的。"""
    source = (STATIC / page).read_text(encoding="utf-8")
    code = source[source.index("// 后台提示的英文"):source.index("// 后台提示到这里")]
    texts = [filled(zh, value)[0] for zh in BACKEND for value in VALUES.values()]
    texts += ["；".join(texts[i:i + 3]) for i in range(0, 300, 3)] + [f"{a}。{b}" for a, b in zip(texts[::31], texts[7::31])] + [f"没有调起 x：{t}" for t in texts[::17]]
    texts += ["认不出的一句。", "已停止；认不出", "已停止、已登录", "已停止\n已登录\n", "", "abc", "……", *(zh for zh, _ in REAL)]
    paths = names_like_notes()
    ten = "、".join(["已登录"] * 10)
    texts += [f"{zh}{path}" for zh in (*PLAIN, "改动和评审通过时不一致：", "全量测试结果作废：测试期间有变化：", "D:/x 里有还没提交的内容，没有清理（共 3 项）：") for path in (*paths, f"{ten} 等 12 个", f"{ten} 等 12 项", f"{ten} 等 5 个")]
    singles = [(path, kind) for path in paths for kind in KINDS]  # 接口单独给出的
    script = tmp_path / "say.js"
    script.write_text(f'const EN = JSON.parse(require("fs").readFileSync(process.argv[2], "utf8"));\n{code}\n'
                      'const input = JSON.parse(require("fs").readFileSync(process.argv[3], "utf8"));\n'
                      'process.stdout.write(JSON.stringify([input[0].map((x) => trMsg(x)), input[1].map(([x, kind]) => trMsg.path(x, kind))]));', encoding="utf-8")
    (tmp_path / "texts.json").write_text(json.dumps([texts, singles]), encoding="utf-8")
    p = subprocess.run([shutil.which("node"), str(script), str(lang.TABLE), str(tmp_path / "texts.json")], capture_output=True, timeout=120, env=dict(os.environ))
    assert p.returncode == 0, p.stderr.decode("utf-8", "replace")
    for asked, said, how in zip((texts, singles), json.loads(p.stdout), (lang.translate, lambda one: lang.note(*one)), strict=True):
        assert [(t, a, b) for t, a, b in zip(asked, said, map(how, asked), strict=True) if a != b][:5] == []
