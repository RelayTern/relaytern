"""公开文档（T-127）：界面文字和配置名在代码里找得到，中英文两版的命令、步骤和限制对得上。"""

import ast
import json
import re
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DOCS = ("README.md", "README.en.md", "SECURITY.md", "CONTRIBUTING.md")
ZH, EN = ((ROOT / name).read_text(encoding="utf-8") for name in DOCS[:2])
CODE = "\n".join((ROOT / name).read_text(encoding="utf-8") for name in (
    "nexus/static/v5.html", "nexus/doctor.py", "nexus/hub.py", "nexus/web.py", "nexus/tools/attach.py", "nexus/tools/launch.py",
    "templates/auto.toml", "start-nexus.bat"))
NOT_UI = {"给某个函数补一条测试"}  # 举的例子，不是界面文字
WORDS = {"RelayTern 看板：http://127.0.0.1:8766": "RelayTern 看板：http://"}  # 端口是运行时填的


def labels(text):
    """「」里的界面文字；「设置 → 常规」拆成两个。"""
    return {part for quoted in re.findall(r"「([^」]+)」", text) for part in quoted.split(" → ")} - NOT_UI


def commands(text):
    """比较代码块里的命令时，忽略两版提交说明的语言差异。"""
    lines = [line.strip() for block in re.findall(r"```powershell\n(.*?)```", text, re.S) for line in block.splitlines()]
    return [re.sub(r'(?<=-m )"[^"]+"', "X", line) for line in lines]


def shape(text):
    """每一节里有几个编号步骤、几个列表项。"""
    return [(len(re.findall(r"^\d+\. ", part, re.M)), len(re.findall(r"^ *- ", part, re.M))) for part in re.split(r"^## ", text, flags=re.M)]


def test_labels_exist_in_code():
    assert len(labels(ZH)) > 20
    for label in labels(ZH):
        assert WORDS.get(label, label) in CODE, label


def test_both_languages_match():
    assert commands(ZH) == commands(EN)
    assert r"git clone https://github.com/relaytern/relaytern.git D:\nexus" in commands(ZH)
    assert shape(ZH) == shape(EN)
    names = [set(re.findall(r"NEXUS_[A-Z_]+|daily_runs|max_rounds|sandbox = true|`outside`|\.nexus/[a-z./]+|https?://[^\s)`」”]+", text)) for text in (ZH, EN)]
    assert names[0] == names[1]


# 运行时才填上变量的界面文字：英文说明里的写法 → 英文表里的句式
FILLED = {"Auto-start with Claude": "Auto-start with {0}", "RelayTern board: http://127.0.0.1:8766": "RelayTern board: http://127.0.0.1:{0}  project={1}  database={2}"}
FILLED_ZH = {"由 Claude 自动开工": "由 {0} 自动开工", "RelayTern 看板：http://127.0.0.1:8766": "RelayTern 看板：http://127.0.0.1:{0}  项目={1}  数据库={2}"}


def test_english_labels_exist_in_the_english_ui():
    """README.en.md 里的弯引号只用来写界面文字（T-153）：每一个都是英文界面上的原文，而且正好是中文说明里那些按钮的英文，一个不多，一个不少。"""
    table = json.loads((ROOT / "nexus/static/en.json").read_text(encoding="utf-8"))
    tables = [{k: v for k, v in table.items() if isinstance(v, str)}, table["backend"]]
    quoted = {FILLED.get(part, part) for text in re.findall(r"“([^”]+)”", EN) for part in text.split(" → ")}
    assert len(quoted) > 60 and "「" not in EN
    shown = {en for t in tables for en in t.values()}
    assert not quoted - shown  # 英文界面上没有的名字
    wanted = {zh: {t[key] for t in tables if (key := FILLED_ZH.get(zh, zh)) in t} for zh in labels(ZH) - {"人工验收"}}  # 人工验收是规格里的字段，英文写成 `Manual check`
    assert not [zh for zh, english in wanted.items() if not english & quoted]
    assert not quoted - set().union(*wanted.values())
    assert "`Manual check`" in EN and re.search(r"SPEC\.md.*comments in the code.*only available in Chinese", EN)


@pytest.mark.parametrize("name", DOCS)
def test_links_and_wording(name):
    text = (ROOT / name).read_text(encoding="utf-8")
    for link in re.findall(r"\]\((?!https?://)([^)#]+)\)", text):
        assert (ROOT / link).is_file(), link
    assert not re.search(r"完全自动|绝对安全|fully automatic|completely secure", text, re.I)


def test_license_in_pyproject():
    assert tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["license"] == "AGPL-3.0-only"


# ---------- 产品名（T-148） ----------

OLD = re.compile(r"\bNexus\b|\bNEXUS\b(?!_)|\bV6\b")  # NexusData、NEXUS_ 开头的变量是内部名称，不算
SPOKEN = re.compile(r"nexus (?:看板|群聊|任务)|^nexus：")  # 当产品名用的小写写法
PROMPTS = {  # 给 AI 的提示词和以前存进任务库的备注，仍写内部代号：（文件，开头）
    ("nexus/auto/checks.py", "\n\n以下由 Nexus 补充"), ("nexus/auto/scheduler.py", "\n\n以下由 Nexus 按这个任务的实际情况补充"),
    ("nexus/auto/quota.py", "Nexus 识别到额度用完，自动标记限流"), ("nexus/auto/quota.py", "Nexus"),
    ("nexus/chat/runner.py", "## 群聊规则"), ("nexus/mcp_server.py", "群聊成员一律只读，只能用 list_tasks"),
}


def shown(path):
    """文件里会给人看到的文字：（内容，……）。页面去掉注释，Python 只看字符串（不含文档字符串），批处理只看 echo。"""
    text = path.read_text(encoding="utf-8")
    if path.suffix == ".html":
        return [re.sub(r"<!--.*?-->|/\*.*?\*/|(?:^|(?<=\s))//[^\n]*", "", text, flags=re.S)]
    if path.suffix == ".bat":
        return re.findall(r"^\s*echo (.+)$", text, re.M)
    if path.suffix != ".py":
        return [text]
    tree = ast.parse(text)
    docs = {id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Expr)}
    return [node.value for node in ast.walk(tree) if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docs]


def test_old_product_name_is_gone():
    paths = [ROOT / name for name in (*DOCS, "install.bat", "start-nexus.bat")]
    paths += [p for pattern in ("nexus/static/*.html", "nexus/**/*.py", "templates/install*/*.txt") for p in ROOT.glob(pattern)]
    assert len(paths) > 50
    used = set()
    for path in paths:
        name = path.relative_to(ROOT).as_posix()
        for text in shown(path):
            if not (found := OLD.search(text) or SPOKEN.search(text)):
                continue
            allowed = {(file, start) for file, start in PROMPTS if file == name and text.startswith(start)}
            assert allowed, f"{name}：{text[max(found.start() - 30, 0):found.end() + 30]!r}"
            used |= allowed
    assert used == PROMPTS  # 例外不再需要时要删掉


def test_new_product_name_and_version():
    first = [ZH, (ROOT / "SECURITY.md").read_text(encoding="utf-8"),
             *("".join(shown(ROOT / "nexus" / "static" / page)) for page in ("v5.html", "chat.html", "login.html"))]
    for text in first:  # 中文页面第一次出现时带中文名
        assert text[text.index("RelayTern"):].startswith("RelayTern 接力燕鸥"), text[:80]
    assert "0.1 测试版" in first[2] and "0.1 测试版" in ZH and "0.1 test release" in EN
    assert "内部代号是 nexus，所以命令和文件夹还用这个名字。" in ZH and "The internal code name is nexus" in EN
