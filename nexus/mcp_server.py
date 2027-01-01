"""MCP 服务：5 个工具，stdio 传输（stdout 仅用于协议，日志写 stderr）。

对应 SPEC.md 第 7 节（MCP 工具）。本模块只做参数解析和格式化，业务逻辑全部在 nexus.db。
身份只来自 NEXUS_AGENT，工具参数里没有身份字段。入口：python -m nexus.mcp_server
"""

from __future__ import annotations

import logging
import os
import re
import sys
from typing import Any, Callable

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError

from nexus import config, db, exe, reply
from nexus.gitops import Git, _fence

log = logging.getLogger("nexus.mcp")
mcp = FastMCP("nexus")
_cfg: config.Config | None = None
# claim_task 带 path 时的一页（T-110）：不超过 2 万字符，尽量在行尾切，一行就超过一页时从中间切；按顺序拼起来就是原文
PAGE = re.compile(r"[\s\S]{1,20000}\Z|[\s\S]{0,19999}\n|[\s\S]{1,20000}")

ROLE_IMPLEMENTER = """## 你的角色：实现者
- 只修改完成本任务需要的文件；不要 git commit 或 git push；不要修改 .nexus/ 目录。
- 阶段性进展用 add_note 记录。
- 做完后调用 submit_work(task_id="{tid}", summary="做了什么、怎么验证的")。
- 额度快用完或卡住时：先 add_note 写清进度和下一步，再调用 handoff_task。"""

ROLE_REVIEWER = """## 你的角色：评审者
- 只读。不要修改任何文件，包括格式化和生成文件。
- 可以运行测试；如果调起你的提示词对测试另有规定（例如自动流转评审），以提示词为准。
- 评审的依据只有任务规格和 diff。
- 结束时调用 submit_work(task_id="{tid}", summary="评审结论", verdict="pass" 或 "fail", findings="不通过时必须写明问题")。
- 评审期间工作区一旦变化，提交会被拒绝。"""

ROLE_DIR = """## 工作目录：{dir}
- 这个任务在自己的目录里做，分支是 {branch}。它算在「项目目录」之内。主目录 {main} 里的同名文件不是这个任务的，不要读写。
- 先进入工作目录，只在这个目录里读写文件和运行命令（评审者仍然只读）。不要切换分支，也不要提交。
- 这里没有 .venv 等不进 git 的文件：运行测试时当前目录用工作目录，测试程序用主目录的绝对路径，例如 {main}/.venv/Scripts/python.exe。
- 这里的 git 命令可能被 CLI 的沙箱挡住（.git 在主目录里）。挡住时不要申请提权，改用 claim_task(task_id="{tid}", path="改动清单里的路径", page=1) 看完整改动。"""

CODE = """## 领取码：{code}
- 只有现在这个会话能给 {tid} 记笔记、提交和交还，平时不用管它。只有 nexus 服务中途重启过、提示任务由另一个会话持有时，才用 claim_task(task_id="{tid}", code="领取码") 接回。
- 不要把它写进笔记、提交说明或任何文件。"""


def _call(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """记录活跃时间后调用 db；NexusError 和意外异常都转成 MCP 工具错误（模型能看到中文说明）。"""
    cfg = _config()
    try:
        if os.environ.get("NEXUS_CHAT") != "1":
            db.touch_agent(cfg.db, cfg.agent)
        elif fn not in (db.list_tasks, db.active_limit_until):  # 群聊（SPEC 第 12 节）启动的 CLI：只读，只能查看任务
            raise db.NexusError("群聊成员一律只读，只能用 list_tasks 查看任务；claim_task、submit_work、handoff_task、"
                                "add_note 都已禁用，未做任何修改。需要改代码请让人在群外创建 nexus 任务。")
        return fn(*args, **kwargs)
    except db.NexusError as e:
        log.info("%s 被拒绝：%s", getattr(fn, "__name__", fn), e)
        raise ToolError(f"{_tag(cfg)} {e}") from None
    except Exception as e:  # noqa: BLE001 —— 任何意外都不能让服务进程崩溃
        log.exception("%s 发生意外错误", getattr(fn, "__name__", fn))
        raise ToolError(
            f"{_tag(cfg)} nexus 内部错误（{type(e).__name__}: {e}）；请把这条信息告诉人工处理。"
        ) from None


def _config() -> config.Config:
    if _cfg is None:
        raise ToolError("nexus 配置尚未加载；请通过 python -m nexus.mcp_server 启动。")
    return _cfg


def _git() -> Git:
    return Git(_config().project)


def _tag(cfg: config.Config) -> str:
    return f"项目={cfg.project.name} 身份={cfg.agent}" + (" 群聊只读" if os.environ.get("NEXUS_CHAT") == "1" else "")


def _line(t: dict) -> str:
    return (f"{db.fmt_id(t['id'])} [{t['status']}] {t['title']} "
            f"owner={t['owner'] or '-'} stale={'yes' if t.get('stale') else 'no'}")


def _page(tag: str, path: str, page: int, status: str, text: str, why: str) -> str:
    pages = PAGE.findall(text) or [""]
    if not 1 <= page <= len(pages):
        raise ToolError(f"{tag} page={page} 越界：{path} 共 {len(pages)} 页，page 只能是 1 到 {len(pages)}。")
    part = pages[page - 1]
    what = {"未跟踪": "全文", "删除后又新建": "原来内容的删除差异，后面接着现在的全文"}.get(status, "从起点算起的完整差异")
    notes = [why, "有不是 UTF-8 的内容，显示为 \ufffd" * ("\ufffd" in text), f"还有下一页：page={page + 1}" * (page < len(pages))]
    head = f"{tag} 查看改动（只读，任务状态不变）\n{path}（{status}）{what}：第 {page} 页，共 {len(pages)} 页；本页 {len(part)} 字符，全部 {len(text)} 字符"
    mark = _fence(part).partition("\n")[0]
    return "\n".join([head, *filter(None, notes), "", f"{mark}\n{part}" + "\n" * (not part.endswith("\n")) + mark])


@mcp.tool(description="列出任务，每行一个。scope：available=你现在可以领取的（默认），mine=你持有的，all=全部。")
def list_tasks(scope: str = "available") -> str:
    cfg = _config()
    rows = _call(db.list_tasks, cfg.db, cfg.agent, scope, cfg.stale_min)
    until = os.environ.get("NEXUS_API") != "1" and _call(db.active_limit_until, cfg.db, cfg.agent)  # 用 API 的不受会员额度影响（spend.py）
    notice = f"（你的额度被标记为限流至 {until}，建议先 handoff）" if until else ""
    head = f"{_tag(cfg)}{notice} scope={scope} 共 {len(rows)} 个任务"
    return "\n".join([head, *map(_line, rows)]) if rows else head + "（没有符合条件的任务）"


# meta：交接包可能超过 5 万字符，不声明上限时 Claude Code 会把全文存到项目目录外，返工的 agent 读不到（T-080）
@mcp.tool(description="领取任务（如 \"T-003\" 或 \"3\"）：todo 进入实现，review 进入评审。返回交接包和角色说明，当前持有者可再次获取。请严格按角色说明执行。"
                      "当前持有者带 path（交接包改动清单里的路径）和 page（从 1 起）时只返回该文件的完整改动，只读。"
                      "nexus 服务重启过时，带 code（领取时返回的领取码）接回。",
          meta={"anthropic/maxResultSizeChars": 300000})
def claim_task(task_id: str | int, path: str | None = None, page: int | None = None, code: str | None = None) -> str:
    cfg = _config()
    if path is not None or page is not None:  # 只看改动（T-110），绝不走到领取
        return _page(_tag(cfg), path, 1 if page is None else page, *_call(db.view_change, cfg.db, _git(), cfg.agent, task_id, path, code))
    res = _call(db.claim, cfg.db, _git(), cfg.agent, task_id, code)
    tid = db.fmt_id(res["task"]["id"])
    role = (ROLE_IMPLEMENTER if res["role"] == "implementer" else ROLE_REVIEWER).format(tid=tid)
    if own := res.get("workdir"):  # 任务有自己的目录（T-104）
        role += "\n\n" + ROLE_DIR.format(dir=own.project.as_posix(), branch=own.branch, main=own.main.as_posix(), tid=tid)
    if res["code"]:  # 领取码（T-137）只写在这里，不进交接包
        role += "\n\n" + CODE.format(code=res["code"], tid=tid)
    return f"{_tag(cfg)} 已领取 {tid}（状态={res['task']['status']}）\n\n{role}{reply.tail(cfg.db)}\n\n---\n\n{res['packet']}"


@mcp.tool(description="给你持有的任务记一条进展笔记（不超过 4000 字），供交接和评审参考。")
def add_note(task_id: str | int, text: str) -> str:
    cfg = _config()
    note_id = _call(db.add_note, cfg.db, cfg.agent, task_id, text)
    return f"{_tag(cfg)} 已记录笔记 #{note_id} 到 {db.fmt_id(_call(db.parse_id, task_id))}"


@mcp.tool(description="提交你持有的任务。实现阶段只传 summary；评审阶段必须传 verdict=\"pass\" 或 \"fail\"，fail 时 findings 必填。")
def submit_work(task_id: str | int, summary: str, verdict: str | None = None, findings: str | None = None) -> str:
    cfg = _config()
    t = _call(db.submit, cfg.db, _git(), cfg.agent, task_id, summary, verdict, findings)
    nxt = {"review": "等待另一家 agent 评审", "approve": "等待人工 commit 并点完成", "todo": "已打回返工"}
    return f"{_tag(cfg)} {db.fmt_id(t['id'])} 已提交，当前状态={t['status']}（{nxt.get(t['status'], '')}）。不要再修改文件。"


@mcp.tool(description="交还你持有的任务（实现中→todo，评审中→review），reason 写明原因。交还前先用 add_note 记录进度和下一步。")
def handoff_task(task_id: str | int, reason: str) -> str:
    cfg = _config()
    t = _call(db.handoff, cfg.db, _git(), cfg.agent, task_id, reason)
    return f"{_tag(cfg)} {db.fmt_id(t['id'])} 已交还，当前状态={t['status']}。"


def main() -> None:
    global _cfg
    sys.stderr.reconfigure(encoding="utf-8")
    exe.prepare_children()  # 不搜当前目录、不弹窗口：本进程和它启动的 git 都继承
    logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        _cfg = config.load(require_agent=True)
        reply.prepare(_cfg.db)
    except (config.ConfigError, db.NexusError) as e:
        print(f"nexus 配置错误：{e}", file=sys.stderr)
        sys.exit(2)
    log.info("nexus MCP 启动 agent=%s db=%s project=%s", _cfg.agent, _cfg.db, _cfg.project)
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
