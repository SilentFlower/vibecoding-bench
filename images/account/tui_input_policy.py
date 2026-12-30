"""账号 sender 的原生 Messages 分类与普通 API 请求约定，对照 native293 的 parseInput。"""

import json
import re
from enum import StrEnum
from functools import partial

from tui_cache_policy import ephemeral_marker


_API_FIELDS = {
    "model",
    "messages",
    "system",
    "tools",
    "tool_choice",
    "max_tokens",
    "thinking",
    "temperature",
    "output_config",
    "stream",
    "context_management",
    "metadata",
}
# 这些是 Messages 的模型业务参数。直发可以在同次官方请求中原样传递。
DIRECT_API_FIELDS = frozenset({"top_p", "top_k", "stop_sequences", "service_tier", "cache_control"})
# 这些字段随当前模型步骤交给官方引擎。启动计划只消费自己实际使用的字段。
NATIVE_PROVIDER_FIELDS = frozenset({
    "messages", "tools", "max_tokens", "thinking", "context_management", "output_config", "tool_choice",
    "safeguards", "cache_control", "temperature", "stop_sequences", "top_p", "top_k", "service_tier",
})
_IDENTITIES = {
    "You are Claude Code, Anthropic's official CLI for Claude.",
    "You are a Claude agent, built on Anthropic's Claude Agent SDK.",
}
_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I | re.ASCII)
_BILLING = "x-anthropic-billing-header:"
_CUSTOM_TOOL_NAME = re.compile(r"[A-Za-z0-9_-]+")
_CUSTOM_TOOL_FIELDS = {"type", "name", "input_schema", "description"}
CONTEXT_BETA = "context-management-2025-06-27"
SYSTEM_CLEAR_AT_BETA = "mid-conversation-system-clear-at-2026-08-21"
SYSTEM_EFFORT_BETA = "mid-conversation-output-config-2026-07-01"


class ToolHistoryChangeDetail(StrEnum):
    """私有准备协议允许记录的工具历史分流原因。"""

    REWRITTEN_RECEIPT = "rewritten_receipt"
    INTERRUPTED_RECEIPT = "interrupted_receipt"
    INSTALL_INTERRUPTED_RECEIPT = "install_interrupted_receipt"
    ACTOR_MISSING = "actor_missing"
    # 仅保留给真并发在途认领（存活未发送或同请求已发送尚未收口）；死进程无已发送认领走 ACTOR_MISSING，
    # 存活无认领且 expected 为空走 RECEIPT_MISMATCH，避免向后不兼容新枚举值并在既有网关触发 409 死锁。
    ACTOR_DEAD_OR_CLAIMED = "actor_dead_or_claimed"
    DISTINCT_RECEIPT = "distinct_receipt"
    RECEIPT_MISMATCH = "receipt_mismatch"
    NATIVE_MODE_MISMATCH = "native_mode_mismatch"
    RECEIPT_PLAN_MISMATCH = "receipt_plan_mismatch"
    MISSING_COLD_HISTORY = "missing_cold_history"
    RECEIPT_BOUNDARY_MISMATCH = "receipt_boundary_mismatch"


class InputRejection(ValueError):
    """携带固定公开错误码及可选私有分流原因的入站拒绝。"""

    def __init__(self, code, *, detail: ToolHistoryChangeDetail | None = None):
        """记录拒绝类型。@param code 固定错误码。@param detail 固定分流原因。@return 无。"""
        super().__init__(code)
        self.code = code
        self.detail = detail if code == "tool_history_changed" and isinstance(detail, ToolHistoryChangeDetail) else None


def direct_model_options(body, *, native=False):
    """取得当前交互步骤的提供方参数。@param body 已通过 Messages 结构校验的请求。
    @param native 是否为官方客户端原生结构。@return 参数对象。"""
    options = {key: body[key] for key in DIRECT_API_FIELDS if key in body}
    if "top_p" in body and (type(body["top_p"]) not in (int, float) or not 0 <= body["top_p"] <= 1):
        raise InputRejection("invalid_parameter")
    if "top_k" in body and (type(body["top_k"]) is not int or body["top_k"] < 0):
        raise InputRejection("invalid_parameter")
    if "service_tier" in body and not isinstance(body["service_tier"], str):
        raise InputRejection("invalid_parameter")
    if "cache_control" in body and not isinstance(body["cache_control"], dict):
        raise InputRejection("invalid_parameter")
    if "stop_sequences" in body:
        stops = body["stop_sequences"]
        if not isinstance(stops, list) or not all(isinstance(stop, str) and stop for stop in stops):
            raise InputRejection("invalid_parameter")
    output = body.get("output_config", {})
    if "format" in output:
        schema = output["format"]
        if (not isinstance(schema, dict) or schema.keys() != {"type", "schema"}
                or schema["type"] != "json_schema" or not isinstance(schema["schema"], dict)):
            raise InputRejection("invalid_parameter")
        options["output_config"] = {"format": schema}
    if not native and "effort" in output and isinstance(output["effort"], str):
        options["output_config"] = {**options.get("output_config", {}), "effort": output["effort"]}
    choice = body.get("tool_choice")
    if choice is not None:
        kind = choice.get("type")
        names = [tool["name"] for tool in body.get("tools", [])]
        if native:
            # 原生 CC 可经消息级 system 行的 tool_addition 动态追加工具，tool_choice 校验需一并纳入。
            names.extend(tool["name"] for tool in native_inline_tools(body.get("messages", ())))
        allowed = {"type", "disable_parallel_tool_use"}
        if (kind not in ("auto", "none", "any", "tool")
                or choice.keys() - (allowed | {"name"} if kind == "tool" else allowed)
                or ("disable_parallel_tool_use" in choice and (
                    kind == "none" or type(choice["disable_parallel_tool_use"]) is not bool))
                or (kind == "any" and not names)
                or (kind == "tool" and choice.get("name") not in names)):
            raise InputRejection("invalid_parameter")
        # 默认 auto 沿用引擎设置。显式限制和原来无法保真的选择由本轮单独传入。
        if kind in ("tool", "any") or kind == "none" and names or choice.get("disable_parallel_tool_use"):
            options["tool_choice"] = choice
    if "temperature" in body:
        temperature = body["temperature"]
        if type(temperature) not in (int, float) or not 0 <= temperature <= 1:
            raise InputRejection("invalid_temperature")
        options["temperature"] = temperature
    if not native:
        for key in ("context_management", "thinking", "max_tokens"):
            if key in body:
                options[key] = body[key]
        if "thinking" in options and not isinstance(options["thinking"].get("type"), str):
            raise InputRejection("invalid_parameter")
    return options


def _uuid(value):
    return isinstance(value, str) and _UUID.fullmatch(value) is not None


def ordinary_custom_tool(tool):
    """核对受管 MCP 承接的普通工具。@param tool 客户端声明。@return 是否为普通自定义声明。"""
    return (isinstance(tool, dict) and tool.keys() <= _CUSTOM_TOOL_FIELDS
            and tool.get("type", "custom") == "custom"
            and isinstance(tool.get("name"), str) and _CUSTOM_TOOL_NAME.fullmatch(tool["name"]) is not None
            and isinstance(tool.get("description", ""), str) and isinstance(tool.get("input_schema"), dict))


def native_custom_tool(tool):
    """核对原生 CC 自定义工具声明的基础结构。

    @param tool 顶层 tools 或 tool_addition 中的工具声明。
    @return 是否具备合法自定义工具名称与 schema。
    """
    return (
        isinstance(tool, dict)
        and tool.get("type", "custom") == "custom"
        and isinstance(tool.get("name"), str)
        and bool(tool["name"])
        and isinstance(tool.get("input_schema"), dict)
    )


def native_tool_addition_tool(block):
    """校验原生消息级 system 行中的 tool_addition 块并提取其工具声明。

    支持 inline-tools 的 ``tool_definition`` 包装形态与直接自定义工具形态；
    未知键、非法 ``cache_control`` 或缺损工具定义均返回 None。
    @param block 消息级 system 行的单个内容块。
    @return 提取出的合法自定义工具声明，不合法时返回 None。
    """
    if (
        not isinstance(block, dict)
        or block.get("type") != "tool_addition"
        or block.keys() - {"cache_control"} != {"type", "tool"}
        or ("cache_control" in block and not ephemeral_marker(block["cache_control"]))
    ):
        return None
    tool = block["tool"]
    if not isinstance(tool, dict):
        return None
    if tool.get("type") == "tool_definition":
        if tool.keys() != {"type", "definition"}:
            return None
        tool = tool["definition"]
    return tool if native_custom_tool(tool) else None


def native_inline_tools(messages):
    """提取原生 CC 消息级 system 行中通过 tool_addition 动态追加的客户端工具声明。

    @param messages 已验证基础结构的消息列表。
    @return 按出现顺序去重的合法工具声明列表。
    """
    tools = []
    seen = set()
    for row in messages:
        if not isinstance(row, dict) or row.get("role") != "system":
            continue
        content = row.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            tool = native_tool_addition_tool(block)
            if tool is not None and tool["name"] not in seen:
                seen.add(tool["name"])
                tools.append(tool)
    return tools


def custom_tool_type(tool, *, explicit=False):
    """仅为比较换用等价的工具类型。@param tool 原声明。@param explicit 是否显式表示。
    @return 原声明或等价副本。
    """
    if not ordinary_custom_tool(tool) or ("type" in tool) == explicit:
        return tool
    if explicit:
        return {**tool, "type": "custom"}
    return {key: value for key, value in tool.items() if key != "type"}


def legacy_custom_tool_lists(tools):
    """列出旧回执可直接核对摘要的字段形状。@param tools 当前有序声明。@return 候选列表。
    """
    # 旧回执只有整轮摘要，保留原写法和整组的可核对表示，避免逐工具组合重算大正文。
    seen = [tools]
    yield tools
    for shape in (
        [custom_tool_type(tool) for tool in tools],
        [custom_tool_type(tool, explicit=True) for tool in tools],
        [custom_tool_type(tool, explicit=isinstance(tool, dict) and "type" not in tool) for tool in tools],
    ):
        if shape not in seen:
            seen.append(shape)
            yield shape


def _project_document(block, *, for_terminal):
    source = block.get("source")
    if not isinstance(source, dict) or not isinstance(media := source.get("media_type", ""), str):
        raise InputRejection("invalid_content")
    kind, data, url = source.get("type"), source.get("data"), source.get("url")
    if kind == "text" and isinstance(data, str) and data:
        phrase = data
    elif kind == "base64" and isinstance(data, str) and data:
        phrase = f"[attachment {media}]"
    elif kind == "url" and isinstance(url, str) and url:
        phrase = f"[attachment {media}: {url}]"
    else:
        raise InputRejection("invalid_content")
    text = {"type": "text", "text": phrase}
    if "cache_control" in block:
        mark = block["cache_control"]
        if not ephemeral_marker(mark):
            raise InputRejection("invalid_content")
        if not for_terminal:
            text["cache_control"] = mark
    return text


def project_documents(messages, *, for_terminal=False, placeholder=None):
    """将用户文档投影为文本。@param messages 已核对角色和块类型的历史。
    @param for_terminal 普通 API 的终端投影省略提供方缓存元数据。
    @param placeholder 原生终端的文档占位块生成函数。@return 原历史或只替换文档的新副本。
    """
    project = partial(_project_document, for_terminal=for_terminal) if placeholder is None else placeholder
    projected = messages
    for index, row in enumerate(messages):
        blocks = row["content"]
        if row["role"] != "user" or isinstance(blocks, str):
            continue
        changed = blocks
        for position, block in enumerate(blocks):
            if block["type"] == "document":
                replacement = project(block)
            elif block["type"] == "tool_result" and isinstance(content := block.get("content"), list):
                nested = content
                for offset, item in enumerate(content):
                    if isinstance(item, dict) and item.get("type") == "document":
                        if nested is content:
                            nested = content.copy()
                        nested[offset] = project(item)
                if nested is content:
                    continue
                replacement = {**block, "content": nested}
            else:
                continue
            if changed is blocks:
                changed = blocks.copy()
            changed[position] = replacement
        if changed is not blocks:
            if projected is messages:
                projected = messages.copy()
            projected[index] = {**row, "content": changed}
    return projected


def native_input(body, cli):
    """区分普通 API 与原生正文，并核验声明的原生结构。

    @param body 解码后尚未裁剪的业务正文。@param cli 网关核过的固定 CLI 来源信息。
    @return 正文是否走原生扩展合同。
    """
    system = body.get("system")
    blocks = (
        [{"text": system}]
        if isinstance(system, str)
        else system
        if isinstance(system, list)
        else []
    )
    marked = [
        i
        for i, b in enumerate(blocks)
        if isinstance(b, dict)
        and isinstance(b.get("text"), str)
        and b["text"].lstrip().startswith(_BILLING)
    ]
    if not marked:
        first = blocks[0] if blocks else None
        if not (
            cli
            and isinstance(system, list)
            and isinstance(first, dict)
            and first.get("type") == "text"
            and isinstance(first.get("text"), str)
            and first["text"] in _IDENTITIES
        ):
            return False
        if cli == "claude_code_280":
            raise InputRejection("invalid_native_request")
    else:
        if (
            marked != [0]
            or not isinstance(system, list)
            or blocks[0].get("type") != "text"
            or "cache_control" in blocks[0]
        ):
            raise InputRejection("invalid_native_request")
        # 账单块只是格式声明；缺损或重复的声明不能替代普通 API 的字段校验。
        text = blocks[0]["text"].lstrip()[len(_BILLING) :]
        fields = {}
        for field in filter(None, (v.strip() for v in text.split(";"))):
            match = re.fullmatch(r"([a-z_][a-z0-9_]*)=([^\r\n;]+)", field)
            if not match or match[1] in fields:
                raise InputRejection("invalid_native_request")
            fields[match[1]] = match[2]
        # 客户端版本准入由网关策略负责，此处只识别原生账单声明的格式。
        if (
            not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+\.[0-9a-f]{3}", fields.get("cc_version", ""))
            or fields.get("cc_entrypoint") not in ("cli", "sdk-cli", "claude-vscode")
            or len(re.findall(r"\bcch=", text, re.ASCII)) != int("cch" in fields)
            or ("cch" in fields and not re.fullmatch(r"[0-9a-f]{5}", fields["cch"]))
            or (
                "cc_is_subagent" in fields
                and fields["cc_is_subagent"] not in ("true", "false")
            )
            or ("cc_prompt_id" in fields and not _uuid(fields["cc_prompt_id"]))
            or any(
                k in fields and not re.fullmatch(r"[0-9]+", fields[k])
                for k in ("cc_prompt_index", "cc_turn_index")
            )
        ):
            raise InputRejection("invalid_native_request")
    metadata = body.get("metadata")
    try:
        user = (
            json.loads(metadata["user_id"])
            if isinstance(metadata, dict) and isinstance(metadata.get("user_id"), str)
            else None
        )
    except ValueError:
        user = None
    if not (
        isinstance(user, dict)
        and isinstance(user.get("device_id"), str)
        and re.fullmatch(r"[0-9a-fA-F]{64}", user["device_id"])
        and _uuid(user.get("session_id"))
        and (user.get("account_uuid") == "" or _uuid(user.get("account_uuid")))
    ):
        raise InputRejection("invalid_native_request")
    return True


def native_system_text(blocks):
    """提取经原生输入校验的系统指令。@param blocks 外层 CLI 的系统块。@return 内层会话的指令。"""
    # 账单与原版身份前缀来自实际出站进程。外层指令正文交给会话组装。
    start = int(bool(blocks) and blocks[0]["text"].lstrip().startswith(_BILLING))
    if start < len(blocks) and blocks[start]["text"] in _IDENTITIES:
        start += 1
    return "\n".join(block["text"] for block in blocks[start:])


def _keys(obj, allowed):
    if obj.keys() - allowed:
        raise InputRejection("unsupported_parameter")


def _count(obj, kinds, minimum=0):
    if not (
        isinstance(obj, dict)
        and obj.keys() == {"type", "value"}
        and obj["type"] in kinds
        and type(obj["value"]) in (int, float)
        and minimum <= obj["value"] <= 2**53 - 1
        and obj["value"] == int(obj["value"])
    ):
        raise InputRejection("invalid_context_management")


def _context(value, *, direct=False):
    if not isinstance(value, dict):
        raise InputRejection("invalid_context_management")
    if not direct:
        _keys(value, {"edits"})
    edits = value.get("edits", [])
    if not isinstance(edits, list):
        raise InputRejection("invalid_context_management")
    for index, edit in enumerate(edits):
        if not isinstance(edit, dict):
            raise InputRejection("invalid_context_management")
        if direct:
            if not isinstance(edit.get("type"), str) or not edit["type"]:
                raise InputRejection("invalid_context_management")
            continue
        if edit.get("type") == "clear_thinking_20251015":
            _keys(edit, {"type", "keep"})
            if index != 0:
                raise InputRejection("invalid_context_management")
            if "keep" in edit and edit["keep"] != "all":
                _count(edit["keep"], ("thinking_turns",), 1)
        elif edit.get("type") == "clear_tool_uses_20250919":
            _keys(
                edit,
                {
                    "type",
                    "trigger",
                    "keep",
                    "clear_at_least",
                    "exclude_tools",
                    "clear_tool_inputs",
                },
            )
            for key, kinds in (
                ("trigger", ("input_tokens", "tool_uses")),
                ("keep", ("tool_uses",)),
                ("clear_at_least", ("input_tokens",)),
            ):
                if key in edit:
                    _count(edit[key], kinds)
            if "exclude_tools" in edit and not (
                isinstance(edit["exclude_tools"], list)
                and all(
                    isinstance(item, str) and item for item in edit["exclude_tools"]
                )
            ):
                raise InputRejection("invalid_context_management")
            if (
                "clear_tool_inputs" in edit
                and type(edit["clear_tool_inputs"]) is not bool
            ):
                raise InputRejection("invalid_context_management")
        else:
            raise InputRejection("unsupported_parameter")


def validate_api(body, session_id, *, direct=False):
    """核验普通 API 根字段、会话关联及历史管理指令。

    @param body 已解码的普通 API 正文。@param session_id 网关从本次原文解析的预留会话。
    @param direct 是否由官方 CLI 直发模型业务字段。
    @return 无。
    """
    if "metadata" in body:
        meta = body["metadata"]
        if not isinstance(meta, dict) or (
            "user_id" in meta and not isinstance(meta["user_id"], str)
        ):
            raise InputRejection("invalid_metadata")
        user_id = meta.get("user_id")
        if user_id is not None:
            try:
                obj = json.loads(user_id)
            except ValueError:
                old = re.fullmatch(r"user_.*_session_(.+)", user_id)
                obj = {"session_id": old[1]} if old else None
            if isinstance(obj, dict) and "session_id" in obj:
                value = obj["session_id"]
                if not isinstance(value, str):
                    raise InputRejection("invalid_metadata")
                if session_id is not None and session_id != value:
                    raise InputRejection("context_conflict")
    _keys(body, _API_FIELDS | DIRECT_API_FIELDS if direct else _API_FIELDS)
    if "context_management" in body:
        _context(body["context_management"], direct=direct)


def validate_api_row(row):
    """核对普通 API 消息自己的扩展键。@param row 已确认角色的消息。@return 无。"""
    _keys(
        row,
        {"role", "content", "output_config", "clear_at"}
        if row["role"] == "system"
        else {"role", "content"},
    )
    if row.get("output_config") is not None and not isinstance(
        row["output_config"], dict
    ):
        raise InputRejection("invalid_parameter")
    if row.get("clear_at") not in (None, "next_user_message", "never"):
        raise InputRejection("invalid_parameter")
