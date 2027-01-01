"""兼容接口（T-143）：API 接入填了「接口地址」时，让官方的 claude 或 codex 去请求别的服务方，或者本机的模型。Nexus 自己不请求这个地址。

- 地址只能是 https，本机可以用 http；里面没有 cmd.exe 的特殊字符，也不能带用户名、密码、参数和 #（problem）。
- Claude Code：地址、密钥、各档默认模型都用环境变量给（claude）。Codex：用 -c 给一个只在这次启动有效的供应商（provider），密钥放在 KEY 里。
  两家都不改用户的配置文件。Claude 的设置文件会盖过这些变量，所以启动前只看变量名，有冲突就不启动（settings）。
- 命令行工具只知道官方的价格，所以费用按填的单价算；Claude Code 的用量由 usage 换成和 Codex 一样的写法，在 spend.cost 里算。
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

from nexus.chat.config import number
from nexus.db import NexusError

URL = re.compile(r"(?P<scheme>https?)://(?P<host>[A-Za-z0-9][A-Za-z0-9._-]*)(?::(?P<port>[0-9]{1,5}))?(?:/[A-Za-z0-9._:/-]*)?")
URL_MAX, HERE = 200, ("127.0.0.1", "localhost")
KEY = "NEXUS_COMPAT_KEY"  # Codex 从这个变量读密钥：名字里有 KEY，Codex 运行的命令拿不到它（api.POLICY）
NO_KEY = "nexus-no-key"  # 没填密钥的本机接口也要给 Claude Code 一个值：不给的话，它会把本机的会员登录凭据发到这个地址
MODELS = ("ANTHROPIC_DEFAULT_OPUS_MODEL", "ANTHROPIC_DEFAULT_SONNET_MODEL", "ANTHROPIC_DEFAULT_HAIKU_MODEL", "ANTHROPIC_DEFAULT_FABLE_MODEL",
          "ANTHROPIC_SMALL_FAST_MODEL", "CLAUDE_CODE_SUBAGENT_MODEL", "CLAUDE_CODE_AUTO_MODE_MODEL")  # 后台小任务、子任务用的模型；对话本身用 --model
LOGIN = re.compile(r"ANTHROPIC_(API_KEY|AUTH_TOKEN|BASE_URL|CUSTOM_HEADERS|UNIX_SOCKET)|CLAUDE_CODE_(OAUTH_\w+|SKIP_\w+_AUTH|SUBPROCESS_ENV_SCRUB|"
                   r"PROVIDER_MANAGED_BY_HOST|USE_(BEDROCK|VERTEX|FOUNDRY|MANTLE|ANTHROPIC_\w+))", re.I)  # 会改变登录方式、接口地址，或者关掉密钥清理


# ---------- 接口地址 ----------


def clean(value: object) -> object:
    """去掉首尾的空白和末尾的 /。没填是空串，表示官方；不是文字、只有 / 的原样返回，由 problem 拒绝，不能当作没填。"""
    if isinstance(value, str):
        value = value.strip()
        return value.rstrip("/") or value
    return "" if value is None else value


def problem(url: object) -> str:
    """地址哪里不对，没有问题是空串。不写出收到的内容：里面可能有密码。"""
    found = URL.fullmatch(url) if isinstance(url, str) and len(url) <= URL_MAX else None
    if not found:
        return f"要以 https:// 开头，不能带用户名、密码、参数和 #，只能有字母、数字和 . _ : / -，最多 {URL_MAX} 个字符"
    if found["port"] and not 0 < int(found["port"]) < 65536:
        return "端口要在 1 到 65535 之间"
    return "" if found["scheme"] == "https" or local(url) else f"http 只能用于本机地址（{'、'.join(HERE)}），别的地址要用 https"


def local(url: object) -> bool:
    """是不是本机地址：可以用 http，也可以不填密钥。"""
    found = URL.fullmatch(url) if isinstance(url, str) else None
    return bool(found) and found["host"].lower() in HERE


# ---------- 启动 ----------


def settings(folders: tuple[Path, ...], url: str = "") -> None:
    """Claude 设置文件（用户的、folders 里的、托管的）的 env 会盖过 Nexus 传的变量，里面有影响登录的就抛 NexusError；填了接口地址时，改默认模型的也算。
    解析时就丢掉所有的值，只留变量名。"""
    user, managed = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude"), Path(os.environ.get("PROGRAMFILES") or "C:/Program Files") / "ClaudeCode"
    for path in filter(Path.exists, (user / "settings.json", *(f / ".claude" / name for f in folders for name in ("settings.json", "settings.local.json")),
                                     managed / "managed-settings.json", *sorted((managed / "managed-settings.d").glob("*.json")))):
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=lambda kv: {k: v if isinstance(v, dict) else None for k, v in kv})
        except (OSError, ValueError, RecursionError) as e:
            raise NexusError(f"读不了 Claude Code 的设置文件 {path}（{type(e).__name__}），不能确认它会不会改掉登录方式。没有启动，请先修好它。") from None
        if names := [k for k in (isinstance(data, dict) and data.get("env")) or () if LOGIN.fullmatch(k) or url and k.upper() in MODELS]:
            raise NexusError(f"Claude Code 的设置文件 {path} 的 env 里写了 {'、'.join(names)}，会盖过这个 API 接入。没有启动，请先从文件里去掉。")


def _direct(url: str) -> dict[str, str]:
    """本机地址不走代理：在看板原来的 NO_PROXY 后面补上。"""
    return {"NO_PROXY": ",".join(filter(None, (os.environ.get("NO_PROXY"), *HERE)))} if local(url) else {}


def claude(url: str, key: str, model: str) -> dict[str, str]:
    """给 Claude Code 的环境变量。"""
    return {"ANTHROPIC_BASE_URL": url, "ANTHROPIC_AUTH_TOKEN": key or NO_KEY, "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB": "1", **dict.fromkeys(MODELS, model), **_direct(url)}


def provider(url: str, *more: str) -> tuple[str, ...]:
    """给 Codex 的 -c 参数：接口换成 url，只在这次启动有效。more 写怎么带密钥。"""
    return tuple(a for pair in ("model_provider=nexus", *(f"model_providers.nexus.{x}" for x in ("name=nexus", f"base_url={url}", *more))) for a in ("-c", pair))


def responses(url: str, keyed: bool = True) -> tuple[str, ...]:
    """Responses 接口的供应商。密钥只写变量名；keyed 为 False 时不带登录信息。"""
    return provider(url, "wire_api=responses", "requires_openai_auth=false", *([f"env_key={KEY}"] if keyed else []))


def codex(url: str, key: str) -> dict[str, str]:
    """给 Codex 的环境变量，和 responses 一起用。"""
    return {**({KEY: key} if key else {}), **_direct(url)}


# ---------- 「试一下」没成功的原因，官方接入也用（T-141） ----------


REASONS = (  # 看得懂的原因，和认出它的写法：取第一条对得上的
    ("超时：等了太久没有回答，已经结束它。请检查网络和代理后再试；这次可能已经产生费用。", "秒没有完成"),
    ("余额不足：这个账号没有可用的额度。请到官网充值，或者检查账号的用量上限。", "credit balance|insufficient_quota|exceeded your current quota|quota exceeded|billing_error|billing details"),
    ("密钥错误：官网不认这个密钥，可能填错了、已经作废，或者不是这一家的。请换一次密钥。",
     r"(invalid|incorrect).{0,12}api.?key|authentication_error|failed to authenticate|unauthorized|not logged in|(status|error|code)\W{0,3}401"),
    ("模型名不对：没有这个模型，或者这个账号不能用它。请修改模型名。", "model_not_found|not_found_error|model.{0,100}(not exist|not found|not have access|not supported)"))
UNREACHED = re.compile(r"connection ?refused|connection error|unable to connect|error sending request|fetch failed|ENOTFOUND|(status|error|code)\W{0,3}404", re.I)


def reason(text: str, url: str) -> str:
    if why := next((why for why, pattern in REASONS if re.search(pattern, text, re.I)), ""):
        return why
    if url and UNREACHED.search(text):
        return "接口地址不对：连不上，或者那里没有需要的接口。请确认服务已经启动，再核对地址；地址要改的话，请另外添加一个接入。"
    return "没有成功，原因见下面的原文。"


# ---------- 用量 ----------


def _total(parts: list, names: tuple[str, str, str, str]) -> dict | None:
    """names 依次是输入、读缓存、写缓存、输出的字段名。缺输入或输出、数字不对时是 None。"""
    fresh = read = created = wrote = 0
    for part in parts:
        counts = [number(part.get(name, 0 if i in (1, 2) else None)) for i, name in enumerate(names)] if isinstance(part, dict) else [None]
        if None in counts:
            return None
        fresh += counts[0]
        read += counts[1]
        created += counts[2]
        wrote += counts[3]
    return {"input_tokens": fresh, "cache_read_input_tokens": read, "cache_creation_input_tokens": created, "output_tokens": wrote}


def claude_tokens(events: list[dict]) -> dict | None:
    """modelUsage 包含子任务，usage 不包含。多个结果是累计值，取用量最大的一份。"""
    found = []
    for o in (o for o in events if o.get("type") == "result"):
        if isinstance(models := o.get("modelUsage"), dict) and models:
            found.append(_total([*models.values()], ("inputTokens", "cacheReadInputTokens", "cacheCreationInputTokens", "outputTokens")))
        found.append(_total([o.get("usage")], ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens")))
    return max(filter(None, reversed(found)), key=lambda t: sum(t.values()), default=None)


def usage(events: list[dict]) -> list[dict]:
    """计费沿用包含缓存的总输入，写缓存按输入价算。"""
    if not (t := claude_tokens(events)):
        return []
    total = t["input_tokens"] + t["cache_read_input_tokens"] + t["cache_creation_input_tokens"]
    return [{"input_tokens": total, "cached_input_tokens": t["cache_read_input_tokens"], "output_tokens": t["output_tokens"]}]
