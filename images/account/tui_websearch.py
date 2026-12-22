"""原版交互 WebSearch 的冻结输入及真实回执投影。"""

from dataclasses import dataclass
from fnmatch import fnmatchcase
from ipaddress import ip_address
import re
from urllib.parse import quote, urlsplit
from uuid import uuid4

from tui_input_policy import InputRejection
from tui_messages import encode


TOOL_TYPE = "web_search_20250305"
QUERY_PREFIX = "Perform a web search for the query: "
_DOMAIN_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_RESULT_ID = re.compile(r"srvtoolu_[A-Za-z0-9_-]+")
_ERROR_CODE = re.compile(r"[a-z_]+")
_PATH_ESCAPE = re.compile(r"%([0-9a-fA-F]{2})")
_BAD_PATH_ESCAPE = re.compile(r"%(?![0-9a-fA-F]{2})")
_UNRESERVED = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")


def _query(messages):
    if (not isinstance(messages, list) or len(messages) != 1 or not isinstance(messages[0], dict)
            or messages[0].get("role") != "user"):
        return None
    content = messages[0].get("content")
    if isinstance(content, list) and content and all(
        isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
        for block in content
    ):
        content = "\n".join(block["text"] for block in content)
    if isinstance(content, str):
        return content.strip().removeprefix(QUERY_PREFIX).strip() or None
    return None


def _domain(text):
    if (not isinstance(text, str) or not text
            or any(c.isspace() or ord(c) < 32 or c in "\\?#" for c in text)):
        raise ValueError("WebSearch 域名无效")
    domain, slash, tail = text.partition("/")
    if any(c in ":@%*" for c in domain):
        raise ValueError("WebSearch 域名无效")
    host = domain.encode("idna").decode("ascii").lower().removesuffix(".")
    try:
        ip_address(host)
    except ValueError:
        if all(_DOMAIN_LABEL.fullmatch(label) for label in host.split(".")):
            return host, _path(slash + tail) if slash else None
    raise ValueError("WebSearch 需要域名")


def _path(path):
    if _BAD_PATH_ESCAPE.search(path):
        raise ValueError("WebSearch 路径编码无效")

    def unreserved(match):
        char = chr(int(match[1], 16))
        return char if char in _UNRESERVED else match[0].upper()

    # 与浏览器路径一致地处理点段，避免 /blog/../outside 命中 /blog 限制。
    path = _PATH_ESCAPE.sub(unreserved, quote(path or "/", safe="/%:@!$&'()*+,;="))
    segments = []
    for part in path.split("/")[1:]:
        if part == "..":
            if segments:
                segments.pop()
        elif part != ".":
            segments.append(part)
    if path.endswith(("/.", "/..")):
        segments.append("")
    return "/" + "/".join(segments)


def _matches(host, path, domains):
    for domain, prefix in domains:
        if host != domain and not host.endswith("." + domain):
            continue
        # 路径前缀在分段边界匹配。声明中的 * 由 fnmatchcase 处理，方括号在路径已编码。
        if prefix is None or fnmatchcase(path, prefix):
            return True
        if fnmatchcase(path, prefix + ("*" if prefix.endswith("/") else "/*")):
            return True
    return False


@dataclass(frozen=True)
class WebSearch:
    """绑定独立搜索的查询和上游工具声明。"""

    query: str
    tool: dict
    allowed: tuple[tuple[str, str | None], ...]
    blocked: tuple[tuple[str, str | None], ...]
    search_required: bool

    @classmethod
    def from_request(cls, body):
        """核验独立搜索声明。@param body 已校验的 Messages 请求。@return 本轮搜索或普通请求标记。"""
        tools = body.get("tools", [])
        if not any(tool.get("type") == TOOL_TYPE for tool in tools):
            return None
        tool = tools[0]
        choice = body.get("tool_choice", {"type": "auto"})
        query = _query(body["messages"])
        if (len(tools) != 1 or tool.get("name") != "web_search" or query is None
                or tool.keys() - {"type", "name", "max_uses", "allowed_domains", "blocked_domains", "user_location"}
                or "allowed_domains" in tool and "blocked_domains" in tool
                or "max_uses" in tool and (type(tool["max_uses"]) is not int or tool["max_uses"] <= 0)
                or not isinstance(choice, dict)
                or choice.get("type") not in ("auto", "any", "tool")
                or choice["type"] == "tool" and choice.get("name") != "web_search"):
            raise InputRejection("invalid_web_search")
        limits = []
        for name in ("allowed_domains", "blocked_domains"):
            domains = tool.get(name, [])
            if not isinstance(domains, list):
                raise InputRejection("invalid_web_search")
            try:
                limits.append(tuple(_domain(domain) for domain in domains))
            except (ValueError, UnicodeError):
                raise InputRejection("invalid_web_search") from None
        return cls(query, tool, *limits, search_required=choice["type"] != "auto")

    def matches_request(self, body, model):
        """验证原版工具生成的唯一可发送请求。@param body 实际出站正文。@param model 账号选择的型号。@return 是否匹配。"""
        return (isinstance(body, dict) and body.get("model") == model and body.get("stream") is True
                and body.get("tools") == [self.tool] and _query(body.get("messages", [])) == self.query)

    def invocation(self, options, betas):
        """构造受信 Mod 的工具调用和逐轮模型选项。@param options 当前模型参数。
        @param betas 本轮已批准的 beta 列表。@return 锁定查询、工具声明和参数。
        """
        arguments = {"tool": "WebSearch", "query": self.query}
        for key in ("allowed_domains", "blocked_domains"):
            if key in self.tool:
                arguments[key] = self.tool[key]
        return {"arguments": arguments, "options": {**options, "tools": [self.tool]}, "betas": betas}

    def blocks(self, receipt, observed=None):
        """按原始顺序投影同轮文本和搜索回执。@param receipt 交互工具的结构化回执。
        @param observed 原始流中的文本、调用终态及计量。@return 内容块、实际用量。
        """
        if not isinstance(receipt, dict) or receipt.get("query") != self.query:
            raise ValueError("原版 WebSearch 回执与查询不匹配")
        count, results = receipt.get("searchCount"), receipt.get("results")
        if (type(count) is not int or count < 0 or not isinstance(results, list)
                or count == 0 and self.search_required
                or "max_uses" in self.tool and count > self.tool["max_uses"]):
            raise ValueError("原版 WebSearch 回执的次数或结构无效")
        hits = {}
        replay = [] if observed is None else None
        for result in results:
            if isinstance(result, str):
                if replay is not None:
                    replay.append({"type": "text", "text": result})
                continue
            if (not isinstance(result, dict) or not isinstance(identifier := result.get("tool_use_id"), str)
                    or not _RESULT_ID.fullmatch(identifier) or identifier in hits
                    or not isinstance(result.get("content"), list)):
                raise ValueError("原版 WebSearch 的结果与服务器调用不匹配")
            hits[identifier] = [source for hit in result["content"] if (source := self._source(hit)) is not None]
            if replay is not None:
                replay.extend(({"type": "server_tool_use", "id": identifier},
                               {"type": "web_search_tool_result", "tool_use_id": identifier, "error_code": None}))

        if replay is not None:
            # 扁平回执中的字符串只有在实际结果已覆盖所有调用时才可作为文本回放。
            if len(hits) != count:
                raise ValueError("扁平 WebSearch 回执缺少同轮结构化工具终态")
            observed = {"blocks": replay}

        if not isinstance(observed, dict):
            raise ValueError("原始搜索调用证明无效")
        order = observed.get("blocks")
        used = observed.get("requests", count)
        if not isinstance(order, list) or type(used) is not int or not 0 <= used <= count:
            raise ValueError("原始搜索调用与原版工具回执的计量不符")
        blocks, calls = [], {}
        for entry in order:
            if not isinstance(entry, dict):
                raise ValueError("原始搜索内容结构无效")
            kind = entry.get("type")
            if kind == "text" and isinstance(text := entry.get("text"), str):
                blocks.append({"type": "text", "text": text})
            elif kind == "server_tool_use":
                identifier = entry.get("id")
                if not isinstance(identifier, str) or not _RESULT_ID.fullmatch(identifier) or identifier in calls:
                    raise ValueError("原始搜索调用 ID 无效或重复")
                calls[identifier] = False
                blocks.append({"type": kind, "id": identifier, "name": "web_search", "input": {"query": self.query}})
            elif kind == "web_search_tool_result":
                identifier = entry.get("tool_use_id")
                if not isinstance(identifier, str) or calls.get(identifier) is not False or "error_code" not in entry:
                    raise ValueError("原始搜索结果缺少对应的待完成调用")
                error = entry["error_code"]
                if error is None and identifier in hits:
                    value = hits.pop(identifier)
                elif isinstance(error, str) and _ERROR_CODE.fullmatch(error) and identifier not in hits:
                    value = {"type": "web_search_tool_result_error", "error_code": error}
                else:
                    raise ValueError("原始搜索调用缺少对应的原版回执")
                calls[identifier] = True
                blocks.append({"type": kind, "tool_use_id": identifier, "content": value})
            else:
                raise ValueError("原始搜索内容类型无效")
        if len(calls) != count or not all(calls.values()) or hits:
            raise ValueError("原始搜索调用与原版工具回执不符")
        if not count and not any(block["text"].strip() for block in blocks):
            raise ValueError("零次搜索缺少真实模型文本")
        return blocks, used

    def _source(self, hit):
        if not isinstance(hit, dict) or not all(isinstance(hit.get(field), str) for field in ("url", "title")):
            raise ValueError("原版 WebSearch 缺少来源标题或链接")
        try:
            if any(c.isspace() or ord(c) < 32 or c == "\\" for c in hit["url"]):
                return None
            url = urlsplit(hit["url"])
            host = url.hostname
            if not host or url.scheme not in ("http", "https") or url.username is not None:
                return None
            host = host.encode("idna").decode("ascii").lower().removesuffix(".")
            path = _path(url.path) if self.allowed or self.blocked else "/"
        except ValueError:
            return None
        if (self.allowed and not _matches(host, path, self.allowed)) or _matches(host, path, self.blocked):
            return None
        return {"type": "web_search_result", "title": hit["title"], "url": hit["url"],
                "encrypted_content": "", "page_age": None}


def search_events(model, blocks, count, usage):
    """编码真实回执的 Messages 事件。@param model 公开模型。@param blocks 已核对的搜索内容。
    @param count 实际次数。@param usage 原生回应的计量字段；未知时为 None。@return 有序事件。
    """
    start_input = usage["input_tokens"] if usage is not None else 0
    yield {"type": "message_start", "message": {
        "id": "msg_" + uuid4().hex, "type": "message", "role": "assistant", "model": model,
        "content": [], "stop_reason": None, "stop_sequence": None,
        "usage": {"input_tokens": start_input, "output_tokens": 0},
    }}
    for index, block in enumerate(blocks):
        start, delta = block, None
        if block["type"] == "text":
            start = {**block, "text": ""}
            delta = {"type": "text_delta", "text": block["text"]}
        elif "input" in block:
            start = {**block, "input": {}}
            delta = {"type": "input_json_delta", "partial_json": encode(block["input"]).decode()}
        yield {"type": "content_block_start", "index": index, "content_block": start}
        if delta is not None:
            yield {"type": "content_block_delta", "index": index, "delta": delta}
        yield {"type": "content_block_stop", "index": index}
    # 缺少真实 token 计数时仅回报 server_tool_use，绝不虚构 0 token；由网关占位头记为未知。
    delta_usage = {**usage, "server_tool_use": {"web_search_requests": count}} if usage is not None else {
        "server_tool_use": {"web_search_requests": count}
    }
    yield {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None},
           "usage": delta_usage}
    yield {"type": "message_stop"}
