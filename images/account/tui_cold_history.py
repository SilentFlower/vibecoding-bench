"""固定 2.1.293 交互 CLI 的普通 Messages 历史导入与受管 MCP 描述。"""

from base64 import b64decode
from contextlib import ExitStack
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from itertools import chain, groupby, islice, zip_longest
from pathlib import Path
from struct import unpack_from
from tempfile import TemporaryDirectory
from uuid import uuid4

import runtime_files
from runtime_files import atomic_text
from tui_cache_policy import ephemeral_marker, model_body
from tui_input_policy import (
    DIRECT_API_FIELDS, NATIVE_PROVIDER_FIELDS, custom_tool_type, legacy_custom_tool_lists, native_custom_tool,
    native_inline_tools, native_system_text, native_tool_addition_tool, ordinary_custom_tool, project_documents,
)
from tui_messages import encode, same_json_value
from tui_reconnect import digest
from tui_workspace_launch import IMPORT_BOUNDARY, WorkspaceLaunchObservation, publish_workspace_history


MCP_SERVER = "flower"
MCP_PREFIX = f"mcp__{MCP_SERVER}__"
RESUME_PROMPT = "Continue from where you left off."
SIGNED_THINKING_TYPES = ("thinking", "redacted_thinking")
_EMPTY_REPAIRED_MESSAGE = "(content removed)"
_CACHEABLE_BLOCK_TYPES = ("text", "tool_use", "tool_result", "image", "document")
_NESTED_CACHEABLE_BLOCK_TYPES = ("text", "image", "document", "tool_reference")
_IMAGE_HEADERS = {
    "image/png": (b"\x89PNG\r\n\x1a\n",),
    "image/jpeg": (b"\xff\xd8\xff",),
    "image/gif": (b"GIF87a", b"GIF89a"),
    "image/webp": (b"RIFF",),
}
# 固定 CLI 的文件粘贴超出像素或字节边界会重采样或重编码。已有历史不经过粘贴。
_MAX_PASTE_IMAGE_EDGE = 2000
_MAX_PASTE_IMAGE_BYTES = 512_000
_FIXED_THINKING_MODELS = ("claude-sonnet-4-6", "claude-opus-4-6")
_ADAPTIVE_THINKING_MODELS = ("claude-sonnet-4-6", "claude-opus-5-5")
_CLEAR_THINKING_KEEP_ALL = {"edits": [{"type": "clear_thinking_20251015", "keep": "all"}]}
_NATIVE_PLAN_FIELDS = {"model", "messages", "tools", "max_tokens", "thinking", "output_config", "tool_choice",
                       "context_management", "stream", "temperature"}
_NATIVE_EFFORT = ("low", "medium", "high", "xhigh", "max")
# Anthropic 单次 Messages 请求允许的 cache_control 总断点上限（含顶层 cache_control、tools、system 与 messages）。
_MAX_CACHE_BREAKPOINTS = 4
# 经 Claude 2.1.293 源码（P5r/xpr）实证：启用自动缓存时，内层 CLI 对 system 最多添加 2 个断点。
_NATIVE_SYSTEM_CACHE_BREAKPOINTS = 2


def _history_payload(parts):
    # 热内核可运行于旧账号宿主；旧发布器仍接收原完整文本，新宿主才逐行消费。
    return parts if getattr(runtime_files, "ATOMIC_TEXT_PARTS_PROTOCOL", 0) >= 1 else "".join(parts)


def _blocks(row):
    content = row["content"]
    return [{"type": "text", "text": content}] if isinstance(content, str) else content


def _user_prompt_text(value):
    text = value.strip() if isinstance(value, str) else ""
    return (bool(text) and not (text.startswith("<system-reminder>") and text.endswith("</system-reminder>"))
            and not (text.startswith("<task-notification>") and text.endswith("</task-notification>"))
            and not text.startswith("[SYSTEM NOTIFICATION - NOT USER INPUT]"))


def _user_prompt_blocks(blocks):
    return any(block["type"] in ("image", "document")
               or (block["type"] == "text" and _user_prompt_text(block.get("text"))) for block in blocks)


def _append_reminder_block(blocks, reminder):
    """将提醒块附到用户内容末尾，并顺移末尾块上的缓存断点以维持前缀缓存。
    :param blocks: 原用户内容块列表。
    :param reminder: 已包装的提醒正文。
    :return: 追加后的新内容块列表；若已存在同一提醒则返回 None。
    """
    if any(existing["type"] == "text" and existing.get("text") == reminder for existing in blocks):
        return None
    block = {"type": "text", "text": reminder}
    # 末尾块带 cache_control 时将断点移到提醒块上，避免提醒落到断点之外产生未缓存尾块。
    if blocks and "cache_control" in blocks[-1]:
        shifted = {key: value for key, value in blocks[-1].items() if key != "cache_control"}
        return [*blocks[:-1], shifted, {**block, "cache_control": blocks[-1]["cache_control"]}]
    return [*blocks, block]


def append_subagent_reminder(messages, reminder):
    """将子代理提醒锚定到首条真实用户输入，避免多轮对话移动提醒破坏前缀缓存。
    :param messages: 发送副本。
    :param reminder: 已包装的提醒。
    :return: 模型消息列表。
    """
    for index, row in enumerate(messages):
        if row["role"] != "user":
            continue
        blocks = _blocks(row)
        if not _user_prompt_blocks(blocks):
            continue
        updated = _append_reminder_block(blocks, reminder)
        if updated is None:
            return messages
        result = list(messages)
        result[index] = {**row, "content": updated}
        return result
    return messages


def _plain_text(block):
    return (block.keys() == {"type", "text"} and block["type"] == "text"
            and isinstance(block["text"], str) and bool(block["text"]))


def _history_text(block):
    if "cache_control" not in block:
        return _plain_text(block)
    return (_plain_text({key: value for key, value in block.items() if key != "cache_control"})
            and ephemeral_marker(block["cache_control"]))


def _text_citations_valid(value):
    """校验文本块可选 citations 字段是否为 null 或引用对象数组。

    @param value 候选 citations 字段值。
    @return 是否符合 Messages TextBlock 协议结构。
    """
    return value is None or (isinstance(value, list) and all(isinstance(item, dict) for item in value))


def _text_with_citations(block):
    """识别携带合法 citations 的非空文本块（允许同时带合法 cache_control）。

    @param block 候选内容块。
    @return 是否为仅额外携带合法 citations 的历史文本块。
    """
    return (
        isinstance(block, dict)
        and "citations" in block
        and _text_citations_valid(block["citations"])
        and _history_text({key: value for key, value in block.items() if key != "citations"})
    )


def _strip_text_citations(block):
    """将带合法 citations 的非空文本块投影为内层 CLI 可读的文本块，保留原 cache_control。

    @param block 候选内容块。
    @return 原块或移除 citations 后的副本。
    """
    if not _text_with_citations(block):
        return block
    return {key: value for key, value in block.items() if key != "citations"}


def _empty_text_block(block):
    """识别断流残留的空文本块（允许合法 cache_control 与 citations）。

    @param block 候选内容块。
    @return 是否为可安全剥离的空文本块。
    """
    return (
        isinstance(block, dict)
        and block.get("type") == "text"
        and block.keys() <= {"type", "text", "cache_control", "citations"}
        and block.get("text") == ""
        and ("cache_control" not in block or ephemeral_marker(block["cache_control"]))
        and ("citations" not in block or _text_citations_valid(block["citations"]))
    )


def _direct_custom_tool(tool):
    if not isinstance(tool, dict):
        return False
    if "cache_control" in tool and not ephemeral_marker(tool["cache_control"]):
        return False
    if "defer_loading" in tool and type(tool["defer_loading"]) is not bool:
        return False
    # MCP 登记使用标准名称和 schema。提供方的加载选项保存在原声明，随当次模型请求送达。
    return ordinary_custom_tool({k: v for k, v in tool.items() if k not in ("defer_loading", "cache_control")})


def _native_tool_declarations(tools):
    # 原生工具由外层客户端执行。延迟装载、输入示例等提供方选项应随原声明传给模型。
    return all(native_custom_tool(tool) for tool in tools)


def _native_system_row(row, *, allow_tool_addition=False):
    # 消息级系统控制由外层原位传给提供方，终端投影放行文本及原生动态工具追加块。
    return all(
        isinstance(block, dict) and (
            block.get("type") == "text" and isinstance(block.get("text"), str)
            or allow_tool_addition and native_tool_addition_tool(block) is not None
        )
        for block in _blocks(row)
    )


def terminal_dialogue(messages, *, native_cc=False):
    """为本机终端提供启动输入。@param messages 客户端原消息。@param native_cc 是否为原生 CC 请求。@return 本机对话投影或空。"""
    dialogue = []
    for row in messages:
        if row["role"] == "system":
            if not _native_system_row(row, allow_tool_addition=native_cc):
                return None
        else:
            dialogue.append(row)
    if dialogue and dialogue[-1]["role"] == "assistant" and all(
        _history_text(b) or _text_with_citations(b) for b in _blocks(dialogue[-1])
    ):
        # 终端需要用户输入才能发起模型步骤；真正的提供方请求仍以客户端原 assistant 结尾。
        dialogue.append({"role": "user", "content": RESUME_PROMPT})
    return dialogue if dialogue and dialogue[-1]["role"] == "user" else None


def current_cache_markers(messages):
    """识别当前用户图文上的缓存断点。@param messages 客户端消息。@return 是否有可保真的原位标记。"""
    return messages[-1]["role"] == "user" and any(
        "cache_control" in block and (_history_text(block) or _text_with_citations(block) or _inline_image(block))
        for block in _blocks(messages[-1])
    )


def native_dialogue(body):
    """只为内层终端提取可导入的对话，出站沿用完整消息。@param body 已核验的原生正文。@return 有效对话或空。"""
    if (body.keys() - NATIVE_PROVIDER_FIELDS - {"model", "stream", "system", "metadata", "mcp_servers"}
            or not _native_tool_declarations(body.get("tools", []))):
        return None
    return terminal_dialogue(body["messages"], native_cc=True)


def _jpeg_dimensions(data):
    offset = 2
    while offset + 4 <= len(data) and data[offset] == 0xff:
        marker = data[offset + 1]
        if marker == 0xff:
            offset += 1
            continue
        if marker in (0xd9, 0xda):
            break
        size, = unpack_from(">H", data, offset + 2)
        if size < 2 or offset + 2 + size > len(data):
            break
        # 只从开始帧读取尺寸。应用数据里的相同字节可能属于 EXIF 或其他元数据。
        if 0xc0 <= marker <= 0xcf and marker not in (0xc4, 0xc8, 0xcc) and size >= 8:
            height, width = unpack_from(">HH", data, offset + 5)
            return width, height
        offset += 2 + size
    return None


def _image_dimensions(media_type, data):
    if media_type == "image/png" and len(data) >= 24 and data[12:16] == b"IHDR":
        return unpack_from(">II", data, 16)
    if media_type == "image/gif" and len(data) >= 10:
        return unpack_from("<HH", data, 6)
    if media_type == "image/jpeg":
        return _jpeg_dimensions(data)
    if media_type == "image/webp":
        chunk = data[12:16]
        if chunk == b"VP8X" and len(data) >= 30:
            return int.from_bytes(data[24:27], "little") + 1, int.from_bytes(data[27:30], "little") + 1
        if chunk == b"VP8L" and len(data) >= 25 and data[20] == 0x2f:
            packed, = unpack_from("<I", data, 21)
            return (packed & 0x3fff) + 1, ((packed >> 14) & 0x3fff) + 1
        if chunk == b"VP8 " and len(data) >= 30 and data[23:26] == b"\x9d\x01\x2a":
            width, height = unpack_from("<HH", data, 26)
            return width & 0x3fff, height & 0x3fff
    return None


def _inline_image(block, *, for_paste=False, oversized=False):
    # 缓存断点属于内容块元数据，图片源和粘贴边界继续按原合同核对。
    if (block.keys() - {"cache_control"} != {"type", "source"} or block["type"] != "image"
            or "cache_control" in block and not ephemeral_marker(block["cache_control"])):
        return False
    source = block["source"]
    if (not isinstance(source, dict) or source.keys() != {"type", "media_type", "data"}
            or source["type"] != "base64" or not isinstance(source["media_type"], str)
            or source["media_type"] not in _IMAGE_HEADERS
            or not isinstance(source["data"], str)):
        return False
    try:
        decoded = b64decode(source["data"], validate=True)
    except ValueError:
        return False
    media_type = source["media_type"]
    if not decoded.startswith(_IMAGE_HEADERS[media_type]) or (media_type == "image/webp" and decoded[8:12] != b"WEBP"):
        return False
    if not (for_paste or oversized):
        return True
    dimensions = _image_dimensions(media_type, decoded)
    if not dimensions or min(dimensions) <= 0:
        return False
    exceeds = len(decoded) > _MAX_PASTE_IMAGE_BYTES or max(dimensions) > _MAX_PASTE_IMAGE_EDGE
    return exceeds if oversized else not exceeds


def _result_blocks(content, *, allow_images):
    return isinstance(content, list) and all(
        isinstance(block, dict) and (_history_text(block) or (allow_images and _inline_image(block)))
        for block in content
    )


def tool_result_has_images(block):
    """识别结果中的图片块。@param block 工具结果。@return 是否包含图片。"""
    content = block.get("content")
    return isinstance(content, list) and any(isinstance(nested, dict) and nested.get("type") == "image"
                                             for nested in content)


def tool_result_is_empty(block):
    """识别无内容的工具结果。@param block 已核对的工具结果。@return 内容是否缺省、为空串或为空数组。"""
    return block.get("content", "") in ("", [])


def tool_result_has_text_blocks(block):
    """识别可恢复的纯文本数组。@param block 工具结果。@return 是否为非空文本数组，允许内层缓存标记。"""
    content = block.get("content")
    return isinstance(content, list) and bool(content) and all(
        isinstance(nested, dict) and _history_text(nested) for nested in content
    )


def tool_result_has_cache_marker(block):
    """识别结果外层的显式缓存断点。@param block 工具结果。@return 是否为受支持的断点。"""
    return ephemeral_marker(block.get("cache_control"))


def _historical_image_results(rows):
    return [(row["role"], block) for row in rows for block in _blocks(row)
            if block.get("type") == "tool_result" and tool_result_has_images(block)]


def _matches_history_results(native, expected):
    # 带外层断点的整块统一按生效 TTL 由缓存断点核验。
    expected = [(role, block) for role, block in expected if "cache_control" not in block]
    if not expected:
        return True
    ids = {block["tool_use_id"] for _, block in expected}
    observed = [(row["role"], block) for row in native["messages"] for block in _blocks(row)
                if block.get("type") == "tool_result" and block.get("tool_use_id") in ids]
    return same_json_value(observed, expected, ignore_transport=False)


def _marked_blocks(content):
    for index, block in enumerate(content):
        if "cache_control" in block:
            yield index, None, None, block
        nested = block.get("content")
        if block.get("type") == "tool_result" and isinstance(nested, list):
            for offset, inner in enumerate(nested):
                if isinstance(inner, dict) and "cache_control" in inner:
                    yield index, offset, block.get("tool_use_id"), inner


def _history_with_ttl(history, cache_ttl, *, client_marks=False):
    if cache_ttl == "off":
        return history
    # 账号 TTL 只重写直接标记。工具结果内层标记沿原发送策略保留。
    return model_body({"messages": history}, {"sub2api": False, "ttl": cache_ttl, "adaptive": False},
                      native=False, client_marks=client_marks)["messages"]


def _message_cache_markers(messages, *, ignore_system_rows=False):
    """收集消息列表中所有协议级 cache_control 断点，含消息级 system 行与嵌套内容块。

    @param messages 生效正文策略后的消息列表。
    @param ignore_system_rows 是否忽略消息级 system 行的内容块。
    @return 全部非空 cache_control 断点列表。
    """
    markers = []
    for row in messages:
        content = row.get("content")
        if not isinstance(content, list):
            continue
        if ignore_system_rows and row.get("role") == "system":
            # ignore 策略仅剥离消息级 system 的文本指令，tool_addition 工具声明及其断点仍会出站。
            content = [block for block in content if native_tool_addition_tool(block) is not None]
            if not content:
                continue
        pending = [content]
        while pending:
            for block in pending.pop():
                if not isinstance(block, dict):
                    continue
                if block.get("cache_control") is not None:
                    markers.append(block["cache_control"])
                # 工具参数与 input_schema 可能含同名业务字段，仅沿协议内容块向下遍历。
                if isinstance(block.get("type"), str) and isinstance(block.get("content"), list):
                    pending.append(block["content"])
    return markers


def _marker_ttl(mark):
    """取得单个缓存断点的生效 TTL。@param mark 断点对象。@return '1h' 或 '5m'。"""
    return "1h" if isinstance(mark, dict) and mark.get("ttl") == "1h" else "5m"


def native_provider_cache_incompatible(body, cache_ttl, *, body_policy=None, ignore_system_rows=False):
    """判定原生 CC 提供方正文是否与内层 CLI 的自动 system 缓存断点冲突。

    native_cc=True 时，messages 与 tools 通过 CLAUDE_CODE_EXTRA_BODY 完整覆盖内层 CLI 生成的内容，
    DISABLE_PROMPT_CACHING 仅影响内层 CLI 为 system（含 billing_cch）自动添加的最多 2 个断点。
    仅当提供方显式断点数与 system 自动断点之和超过 4 上限，或 TTL 顺序（tools -> system -> messages）
    可能出现 1h 位于 5m 之后时，才必须禁用内层自动缓存以避免触发上游 400。

    @param body 原生 CC 请求正文。
    @param cache_ttl 内层 CLI 本轮缓存时长设置（'off' / '5m' / '1h'）。
    @param body_policy 可选，账号正文策略，按与出站一致的 model_body 规则计算生效断点。
    @param ignore_system_rows 是否按 system_policy='ignore' 跳过消息级 system 行。
    @return 是否与内层自动 system 缓存断点冲突。
    """
    effective = model_body(
        body,
        {**(body_policy or {"sub2api": False, "adaptive": False}), "ttl": cache_ttl},
        native=True,
        client_marks=True,
    )
    tool_marks = [
        tool["cache_control"]
        for tool in effective.get("tools", ())
        if isinstance(tool, dict) and tool.get("cache_control") is not None
    ]
    message_marks = _message_cache_markers(
        effective.get("messages", ()),
        ignore_system_rows=ignore_system_rows,
    )
    root_mark = effective.get("cache_control")
    trailing_marks = [*message_marks, *([root_mark] if root_mark is not None else ())]
    if len(tool_marks) + len(trailing_marks) + _NATIVE_SYSTEM_CACHE_BREAKPOINTS > _MAX_CACHE_BREAKPOINTS:
        return True
    # 前缀顺序固定为 tools -> system -> messages（含顶层自动缓存）：
    # - tools 含 5m 断点时，仅 cache_ttl='5m' 能保证 system 不输出 1h；
    # - messages/顶层含 1h 断点时，cache_ttl='5m' 会强制 system 输出 5m 导致 5m->1h 400（'off' 在订阅态默认 1h）。
    if any(_marker_ttl(mark) != "1h" for mark in tool_marks) and cache_ttl != "5m":
        return True
    if any(_marker_ttl(mark) == "1h" for mark in trailing_marks) and cache_ttl == "5m":
        return True
    return False


def _automatic_tools(choice):
    return (isinstance(choice, dict) and choice.get("type") == "auto"
            and choice.keys() <= {"type", "disable_parallel_tool_use"}
            and choice.get("disable_parallel_tool_use", False) is False)


def equivalent_auto_tool_choices(choice):
    """列出普通工具自动选择的等价形状。@param choice 工具选项，空表示省略。
    @return 先列显式 auto，再列其它等价形状。
    """
    if choice is None or _automatic_tools(choice):
        return ({"type": "auto"}, {"type": "auto", "disable_parallel_tool_use": False}, None)
    return ()


def _signed_thinking(block):
    if block["type"] == "redacted_thinking":
        return block.keys() == {"type", "data"} and isinstance(block.get("data"), str) and bool(block["data"])
    return (block["type"] == "thinking" and block.keys() == {"type", "thinking", "signature"}
            and isinstance(block.get("thinking"), str) and isinstance(block.get("signature"), str)
            and bool(block["signature"]))


def _signed_group(blocks, *, native_names=False):
    group = []
    for block in blocks:
        if block["type"] in SIGNED_THINKING_TYPES:
            group.append(block)
        elif block["type"] == "tool_use":
            name = block["name"]
            if not isinstance(name, str):
                raise ValueError("原生助手工具名称必须为字符串")
            tool = {**block, "name": name.removeprefix(MCP_PREFIX) if native_names else name}
            # 缓存断点由客户端在后续轮次移动，不参与工具身份和原模型签名组的比对。
            if ephemeral_marker(tool.get("cache_control")):
                tool.pop("cache_control")
            if tool.get("caller") == {"type": "direct"}:
                tool.pop("caller")
            group.append(tool)
    return group


def _archive_models(rows, fingerprints):
    def response_key(row):
        message = row.get("message", {})
        if row["type"] != "assistant" or not isinstance(message, dict) or message.get("role") != "assistant":
            return None
        model, response = message.get("model"), message.get("id")
        if isinstance(model, str) and model and isinstance(response, str) and response:
            return response, model
        return None

    observed = {}
    for identity, response_rows in groupby(rows, response_key):
        if identity is None:
            continue
        # 一个响应的原生归档可把签名和工具分成相邻行。冷导入行没有响应 ID。
        group = _signed_group(
            (block for row in response_rows for block in _blocks(row["message"])), native_names=True,
        )
        if any(block["type"] in SIGNED_THINKING_TYPES for block in group):
            fingerprint = digest(group)
            if fingerprint in fingerprints:
                observed.setdefault(fingerprint, set()).add(identity[1])
    return observed


def _bound_signature_models(read_history, requested):
    expected = {index: digest(_signed_group(content)) for index, content in requested.items()}
    fingerprints = set(expected.values())
    observed = {}
    for archive in read_history(lambda rows: _archive_models(rows, fingerprints)):
        for fingerprint, models in archive.items():
            observed.setdefault(fingerprint, set()).update(models)
    return {index: next(iter(models)) for index, fingerprint in expected.items()
            if len(models := observed.get(fingerprint, ())) == 1}


def _closed_history(rows, *, result_types=(str,), signed_rows=(), native_cc=False):
    pending, seen, results = set(), set(), set()
    for index, row in enumerate(rows):
        for block in _blocks(row):
            if (_history_text(block) or (row["role"] == "user" and _inline_image(block))
                    or (index in signed_rows and row["role"] == "assistant" and _signed_thinking(block))):
                continue
            if (row["role"] == "assistant" and block.get("type") == "tool_use"
                    and block.keys() - {"cache_control"} == {"type", "id", "name", "input"}
                    and ("cache_control" not in block or native_cc and ephemeral_marker(block["cache_control"]))
                    and isinstance(block["id"], str) and block["id"]
                    and block["id"] not in seen and isinstance(block["name"], str)
                    and isinstance(block["input"], dict)):
                seen.add(block["id"])
                pending.add(block["id"])
            elif (row["role"] == "user" and block.get("type") == "tool_result"
                    and block.keys() <= {"type", "tool_use_id", "content", "is_error", "cache_control"}
                    and ("cache_control" not in block or tool_result_has_cache_marker(block))
                    and isinstance(block.get("tool_use_id"), str)
                    and block["tool_use_id"] not in results
                    and (isinstance(block.get("content", ""), str if "cache_control" in block else result_types)
                         or _result_blocks(block.get("content"), allow_images=True))
                    and type(block.get("is_error", False)) is bool):
                results.add(block["tool_use_id"])
            else:
                return False
        if row["role"] == "user" and (index + 1 == len(rows) or rows[index + 1]["role"] != "user"):
            # Messages 将相邻同角色消息视为同一轮。整组历史回传闭合后才推进到下一助理轮。
            if results != pending:
                return False
            pending.clear()
            results.clear()
    return not pending


def _interrupted_calls(messages):
    """找出调用后已改问或进入下一轮的缺失回执。@param messages 原始对话。
    @return 每个用户行缺少的工具 ID 与原调用位置，保留声明顺序。
    """
    missing = {}
    calls = {}
    # 与 split_reply 一致：两条 assistant 之间的 user 与消息级 system 属于同一回复段，
    # 避免夹在并行 tool_result 之间的 system 行提前拆组并伪造重复错误回执。
    for is_assistant, group in groupby(enumerate(messages), lambda item: item[1]["role"] == "assistant"):
        if is_assistant:
            calls = {}
            for index, row in group:
                for pos, block in enumerate(_blocks(row)):
                    if (block.get("type") == "tool_use" and isinstance(block.get("id"), str) and block["id"]
                            and isinstance(block.get("name"), str) and isinstance(block.get("input"), dict)):
                        if block["id"] in calls:
                            return {}
                        calls[block["id"]] = (index, pos)
        elif calls:
            segment = list(group)
            rows = [(index, row) for index, row in segment if row["role"] == "user"]
            if not rows:
                continue
            answers = {b["tool_use_id"] for _, row in rows for b in _blocks(row)
                       if b.get("type") == "tool_result" and isinstance(b.get("tool_use_id"), str)}
            first = rows[0][0]
            # 当前组仍在交真实回执时，原调用方继续逐 ID 认领；只修复已离开的历史。
            if segment[-1][0] < len(messages) - 1 or (not answers and any(
                    b.get("type") == "text" and b.get("text") for _, row in rows for b in _blocks(row))):
                absent = {tool_id: pos for tool_id, pos in calls.items() if tool_id not in answers}
                if absent:
                    missing[first] = absent
            calls = {}
    return missing


def paired_provider_messages(messages):
    """补齐已中断的历史调用。@param messages 生效策略下的业务消息。@return 提供方消息。"""
    missing = _interrupted_calls(messages)
    if not missing:
        return messages
    rows = list(messages)
    for index, ids in missing.items():
        errors = [{"type": "tool_result", "tool_use_id": tool_id, "is_error": True,
                   "content": "The tool call was interrupted before a result was received."} for tool_id in ids]
        rows[index] = {**rows[index], "content": [*errors, *_blocks(rows[index])]}
    return rows


def _document_placeholder(block):
    return {"type": "text", "text": f"[document {digest(block)}]"}


def _tool_reference_block(block):
    """校验原生工具结果中的 ToolSearch tool_reference 块。

    @param block 工具结果内容块。
    @return 是否为合法的 tool_reference 结构。
    """
    return (
        isinstance(block, dict)
        and block.keys() - {"cache_control"} == {"type", "tool_name"}
        and block["type"] == "tool_reference"
        and isinstance(block["tool_name"], str)
        and bool(block["tool_name"])
        and ("cache_control" not in block or ephemeral_marker(block["cache_control"]))
    )


def _project_native_tool_references(messages):
    """将原生 CC 历史中的 tool_reference 块投影为终端文本占位，出站仍保留原块。

    @param messages 已核对角色和块类型的原生消息。
    @return 原历史或仅替换嵌套 tool_reference 的新副本。
    """
    projected = messages
    for index, row in enumerate(messages):
        blocks = row["content"]
        if row["role"] != "user" or isinstance(blocks, str):
            continue
        changed = blocks
        for position, block in enumerate(blocks):
            if block.get("type") != "tool_result" or not isinstance(content := block.get("content"), list):
                continue
            nested = content
            for offset, item in enumerate(content):
                if _tool_reference_block(item):
                    if nested is content:
                        nested = content.copy()
                    # 内层 CLI 读取 --resume 历史时不依赖外部延迟工具声明，用稳定摘要占位以兼容多版本 CLI。
                    nested[offset] = {"type": "text", "text": f"[tool_reference {digest(item)}]"}
            if nested is content:
                continue
            if changed is blocks:
                changed = blocks.copy()
            changed[position] = {**block, "content": nested}
        if changed is not blocks:
            if projected is messages:
                projected = messages.copy()
            projected[index] = {**row, "content": changed}
    return projected


def _project_text_citations(messages):
    """将消息及嵌套工具结果中的合法文本 citations 字段从终端投影中剥离，出站仍保留原块。

    @param messages 已核对角色和块类型的消息列表。
    @return 原历史或仅剥离 citations 后的新副本。
    """
    projected = messages
    for index, row in enumerate(messages):
        content = row["content"]
        if isinstance(content, str):
            continue
        changed = content
        for position, block in enumerate(content):
            replacement = _strip_text_citations(block)
            if (replacement is block and row["role"] == "user"
                    and block.get("type") == "tool_result" and isinstance(nested := block.get("content"), list)):
                updated = nested
                for offset, item in enumerate(nested):
                    stripped = _strip_text_citations(item)
                    if stripped is not item:
                        if updated is nested:
                            updated = nested.copy()
                        updated[offset] = stripped
                if updated is not nested:
                    replacement = {**block, "content": updated}
            if replacement is block:
                continue
            if changed is content:
                changed = content.copy()
            changed[position] = replacement
        if changed is not content:
            if projected is messages:
                projected = messages.copy()
            projected[index] = {**row, "content": changed}
    return projected


def _carry_cache_control(blocks, marker, allowed_types):
    """将被剥离空文本块上的缓存断点顺移到同消息前序最近的可缓存块。

    @param blocks 已清洗后的非空块列表副本。
    @param marker 被剥离块上的合法 ephemeral 断点。
    @param allowed_types 允许挂载 cache_control 的块类型集合。
    @return 无。
    """
    for index in range(len(blocks) - 1, -1, -1):
        target = blocks[index]
        if target.get("type") in allowed_types and "cache_control" not in target:
            blocks[index] = {**target, "cache_control": marker}
            return


def _repair_incomplete_thinking(block):
    """定向修复断流残留的无签名或带流式 display 字段的思考块，不改动合法签名思考块。

    @param block 未通过 _signed_thinking 校验的 thinking 或 redacted_thinking 块。
    @return 二元组 (是否命中可修复形状, 修复后的块或 None 表示移除)。
    """
    kind = block.get("type")
    if kind == "thinking":
        if (block.keys() - {"type", "thinking", "signature", "display"}
                or not isinstance(block.get("thinking", ""), str)
                or (block.get("signature") is not None and not isinstance(block.get("signature"), str))
                or ("display" in block and not isinstance(block["display"], str))):
            return False, block
        signature = block.get("signature") or ""
        thinking_text = block.get("thinking", "")
        if signature:
            # 签名本身完整，仅剥离流式开块残留的 display 元数据以保住原签名与缓存。
            return True, {"type": "thinking", "thinking": thinking_text, "signature": signature}
        # 缺失或空签名无法通过上游校验：与 native_signature_repair.rs 同口径，非空转普通文本、空块移除。
        return True, ({"type": "text", "text": thinking_text} if thinking_text else None)
    if kind == "redacted_thinking":
        if block.keys() <= {"type", "data"} and block.get("data") in (None, ""):
            return True, None
    return False, block


def _sanitize_nested_tool_result(block):
    """清理 tool_result.content[] 内嵌的空文本块，避免触发上游空块拒绝。

    @param block 用户消息中的单个内容块。
    @return 原块或清理内嵌空文本后的新副本。
    """
    content = block.get("content")
    if block.get("type") != "tool_result" or not isinstance(content, list):
        return block
    sanitized = []
    changed = False
    carried_cache = None
    for item in content:
        if _empty_text_block(item):
            changed = True
            if "cache_control" in item:
                carried_cache = item["cache_control"]
            continue
        sanitized.append(item)
    if not changed:
        return block
    if carried_cache is not None and sanitized:
        _carry_cache_control(sanitized, carried_cache, _NESTED_CACHEABLE_BLOCK_TYPES)
    return {**block, "content": sanitized}


def sanitize_native_provider_messages(messages):
    """定点清洗原生 CC 断流残留的无签名思考块、空文本块及空助手消息。

    仅修改实际损坏的单个内容块或空助手行，正常历史原对象返回以避免破坏前序 Prompt Cache。
    @param messages 已核对基础结构的原生消息列表。
    @return 原消息列表或定点清洗后的新副本。
    """
    projected = messages
    for index, row in enumerate(messages):
        role = row["role"]
        if role not in ("user", "assistant"):
            continue
        content = row["content"]
        if isinstance(content, str):
            if role == "assistant" and not content:
                if projected is messages:
                    projected = messages.copy()
                projected[index] = {**row, "content": [{"type": "text", "text": _EMPTY_REPAIRED_MESSAGE}]}
            continue
        if not content:
            if role == "assistant":
                if projected is messages:
                    projected = messages.copy()
                projected[index] = {**row, "content": [{"type": "text", "text": _EMPTY_REPAIRED_MESSAGE}]}
            continue
        sanitized = []
        changed = False
        carried_cache = None
        for block in content:
            if _empty_text_block(block):
                changed = True
                if "cache_control" in block:
                    carried_cache = block["cache_control"]
                continue
            if role == "assistant" and block.get("type") in SIGNED_THINKING_TYPES and not _signed_thinking(block):
                repaired, replacement = _repair_incomplete_thinking(block)
                if repaired:
                    changed = True
                    if replacement is not None:
                        sanitized.append(replacement)
                    continue
            if role == "user":
                nested = _sanitize_nested_tool_result(block)
                if nested is not block:
                    changed = True
                    sanitized.append(nested)
                    continue
            sanitized.append(block)
        if not changed:
            continue
        if not sanitized:
            if role != "assistant":
                # 不替空用户消息伪造输入；留给后续校验按原规则拒绝。
                continue
            placeholder = {"type": "text", "text": _EMPTY_REPAIRED_MESSAGE}
            if carried_cache is not None:
                placeholder["cache_control"] = carried_cache
            sanitized = [placeholder]
        elif carried_cache is not None:
            _carry_cache_control(sanitized, carried_cache, _CACHEABLE_BLOCK_TYPES)
        if projected is messages:
            projected = messages.copy()
        projected[index] = {**row, "content": sanitized}
    return projected


def repair_native_provider_messages(messages):
    """在原生 CC 出站前先定点清洗断流残缺块，再补齐已中断的历史工具回执。

    @param messages 生效正文策略后的原生提供方消息列表。
    @return 原消息列表或修复后的新副本。
    """
    return paired_provider_messages(sanitize_native_provider_messages(messages))


def _terminal_projection(messages, *, native_cc):
    projected = _project_text_citations(messages)
    if native_cc:
        # 先清洗残缺块再计算 _interrupted_calls，避免移除前置空块后导致 tool_use 下标错位。
        projected = _project_native_tool_references(
            project_documents(
                sanitize_native_provider_messages(projected),
                placeholder=_document_placeholder,
            )
        )
    missing = {pos for group in _interrupted_calls(projected).values() for pos in group.values()}
    for index, row in enumerate(projected):
        blocks = _blocks(row)
        changed = blocks
        for position, block in enumerate(blocks):
            kind = block["type"]
            # 本地终端不重放旧工具，也不把外部签名写成自己观察到的模型签名。
            # 真实消息随同一预留传给模型，只有终端占位内容使用摘要。
            external = (row["role"] == "assistant" and (
                (index, position) in missing
                or (not native_cc and kind in SIGNED_THINKING_TYPES and _signed_thinking(block))))
            if index == len(projected) - 1 and row["role"] == "user" and kind == "image":
                external = _inline_image(block, oversized=True)
            if external:
                if changed is blocks:
                    changed = list(blocks)
                changed[position] = {"type": "text", "text": f"[{kind} {digest(block)}]"}
        if changed is not blocks:
            if projected is messages:
                projected = list(messages)
            projected[index] = {**row, "content": changed}
    return projected


def direct_input_rejection(messages, *, native_cc):
    """说明无法建立原生输入计划的具体边界。
    @param messages 已验证的消息。@param native_cc 是否为完整官方外层请求。
    @return 受信准备源可公开的固定错误码。
    """
    if any(
        row["role"] == "system" and (not native_cc or not _native_system_row(row, allow_tool_addition=True))
        for row in messages
    ):
        return "direct_message_system_unsupported"
    current = _blocks(messages[-1])
    if not native_cc and any(block["type"] == "text" and "cache_control" in block for block in current):
        return "direct_current_cache_unsupported"
    if any(_inline_image(block) and not _inline_image(block, for_paste=True) for block in current):
        return "direct_current_image_unsupported"
    if not native_cc and any(block["type"] in SIGNED_THINKING_TYPES for row in messages for block in _blocks(row)):
        return "direct_signed_history_unsupported"
    return "direct_input_unsupported"


@dataclass(frozen=True)
class ColdHistory:
    """记录已确认的普通输入、当前内容以及该会话的 MCP 工具映射。"""

    history: list
    model: str
    prompt: str
    system: str | None
    tools: dict
    max_tokens: int | None
    thinking: dict | None
    system_policy: str
    effort: str | None = None
    current_blocks: tuple[dict, ...] = ()
    tool_choice: dict | None = None
    cache_ttl: str = "off"
    recovered_models: tuple[tuple[int, str], ...] = ()
    context_management: dict | None = None
    native_cc: bool = False
    projected_messages: bool = False
    client_mark_ttls: bool = False
    subagent_prompt: tuple[str, str] | None = None
    native_explicit_cache: bool = False

    @classmethod
    def from_request(cls, body, system_policy="append", *, cache_ttl="off", read_history=None, signed_models=None,
                     direct_options=None, native_cc=False):
        """识别普通文本、内嵌图像及受支持的闭合历史。
        @param body 已校验的请求。@param system_policy 本轮冻结的账号系统指令动作。
        @param cache_ttl 经账号预留核对的 CLI 缓存时长。
        @param read_history 可选，同一绑定发布的原生档案只读回调。
        @param signed_models 可选，原工具回执已冻结的签名来源。
        @param direct_options 已校验且由实际 CLI 在每个步骤单独使用的提供方参数。
        @param native_cc 是否为外层官方客户端导入。
        @return 原生输入计划或空。
        """
        options = dict(cache_ttl=cache_ttl, read_history=read_history, signed_models=signed_models,
                       direct_options=direct_options, native_cc=native_cc)
        if direct_options is not None and not native_cc:
            messages = project_documents(body["messages"], for_terminal=True)
            if messages is not body["messages"]:
                body = {**body, "messages": messages}
        plan = cls._from_terminal(body, system_policy, **options)
        if plan is not None or direct_options is None or signed_models:
            return plan
        messages = _terminal_projection(body["messages"], native_cc=native_cc)
        if messages is body["messages"]:
            return None
        plan = cls._from_terminal({**body, "messages": messages}, system_policy, **options)
        return replace(plan, projected_messages=True) if plan is not None else None

    @classmethod
    def _from_terminal(cls, body, system_policy, *, cache_ttl, read_history, signed_models, direct_options, native_cc):
        fields = {"model", "max_tokens", "thinking", "system", "messages", "tools", "stream", "output_config",
                  "tool_choice", "context_management"}
        if body.keys() - fields - (DIRECT_API_FIELDS | {"temperature"} if direct_options is not None else set()):
            return None
        maximum = body.get("max_tokens")
        if "max_tokens" in body or direct_options is None:
            if type(maximum) is not int or maximum <= 0:
                return None
        thinking = body.get("thinking")
        if native_cc or direct_options is not None and "thinking" in direct_options:
            # 直发请求直接传递思考配置；模型版本与预算组合由实际提供方决定。
            if thinking is not None and not isinstance(thinking, dict):
                return None
        elif isinstance(thinking, dict) and thinking.get("type") == "enabled":
            budget = thinking.get("budget_tokens")
            # 这两个模型允许关闭自适应。CLI 会将更大的配置钳制为输出上限或思考预算上限。
            if (body["model"] not in _FIXED_THINKING_MODELS or type(budget) is not int
                    or maximum is None or not 1024 <= budget < maximum <= 128_000
                    or thinking.keys() != {"type", "budget_tokens", "display"}
                    or thinking["display"] not in ("updates", "summarized")):
                return None
        elif thinking not in (None, {"type": "disabled"}):
            # 普通 API 由固定 CLI 组装显示模式。原生请求可沿用省略显示字段的原写法。
            supported = ({"type": "adaptive", "display": "updates"}, {"type": "adaptive", "display": "summarized"})
            if body["model"] not in _ADAPTIVE_THINKING_MODELS or thinking not in supported:
                return None
        context_management = body.get("context_management")
        # 固定 CLI 在这两款模型的 updates 模式用同一形状声明保留全部思考。
        if not native_cc and "context_management" in body and not (direct_options and "context_management" in direct_options) and (
                context_management != _CLEAR_THINKING_KEEP_ALL
                or thinking != {"type": "adaptive", "display": "updates"}
                or body["model"] not in _ADAPTIVE_THINKING_MODELS):
            return None
        output = body.get("output_config", {})
        if not isinstance(output, dict):
            return None
        if direct_options and "output_config" in direct_options:
            output = {key: value for key, value in output.items() if key != "format"}
        efforts = _NATIVE_EFFORT if native_cc or direct_options is not None else ("low", "medium", "high", "max")
        if output and (output.keys() != {"effort"} or output["effort"] not in efforts):
            return None
        *history, current = body["messages"]
        if (current["role"] != "user" or (history and history[0]["role"] != "user")
                or any(row["role"] not in ("user", "assistant") or not _blocks(row) for row in history)):
            return None
        requested, signed_rows = {}, set()
        for index, (role, rows) in enumerate(groupby(enumerate(history), lambda item: item[1]["role"])):
            if role != "assistant":
                continue
            content = []
            for position, row in rows:
                blocks = _blocks(row)
                if any(block["type"] in SIGNED_THINKING_TYPES for block in blocks):
                    signed_rows.add(position)
                content.extend(blocks)
            if not native_cc and any(block["type"] in SIGNED_THINKING_TYPES for block in content):
                if not any(block["type"] == "tool_use" for block in content):
                    return None
                requested[index] = content
        if not _closed_history(history, signed_rows=signed_rows, native_cc=native_cc):
            return None
        content = _blocks(current)
        text_block = _history_text if native_cc else _plain_text
        if not content or not all(text_block(block) or _inline_image(block, for_paste=True) for block in content):
            return None
        declared = body.get("tools", [])
        if not native_cc:
            # 普通 API 在终端内重建缓存布局。原生客户端由提供方请求的原消息定位断点。
            if direct_options is not None and cache_ttl != "off":
                declared = model_body({"tools": declared}, {"sub2api": False, "ttl": cache_ttl, "adaptive": False},
                                      native=False, client_marks=True)["tools"]
            cache_blocks = [
                *(tool for tool in declared if "cache_control" in tool and _direct_custom_tool(tool)),
                *(block for row in _history_with_ttl(history, cache_ttl, client_marks=direct_options is not None) for _, _, _, block in _marked_blocks(_blocks(row))),
            ]
            if len(cache_blocks) > 4:
                return None
            ttls = [block["cache_control"].get("ttl", "5m") for block in cache_blocks]
            if ttls != sorted(ttls, key=lambda ttl: ttl != "1h"):
                return None
        choice = body.get("tool_choice")
        if direct_options and "tool_choice" in direct_options:
            choice = None
        elif "tool_choice" in body and not (_automatic_tools(choice) if declared else choice == {"type": "none"}):
            return None
        if not native_cc and not all(ordinary_custom_tool(tool) or (direct_options is not None and _direct_custom_tool(tool))
                                     for tool in declared):
            return None
        system = None if system_policy == "ignore" else body.get("system")
        if isinstance(system, list):
            if any(block.keys() != {"type", "text"} and not (
                    direct_options is not None and block.keys() == {"type", "text", "cache_control"}
                    and ephemeral_marker(block["cache_control"])) for block in system):
                return None
            system = "\n".join(block["text"] for block in system)
        if system_policy not in ("replace", "ignore"):
            system = system or ""
        tools = {(tool["name"] if native_cc else MCP_PREFIX + tool["name"]): tool for tool in declared}
        if requested and signed_models is None and read_history is not None:
            signed_models = _bound_signature_models(read_history, requested)
        signed_models = signed_models or {}
        if requested.keys() != signed_models.keys():
            return None
        return cls(history, body["model"], content[0].get("text", ""), system, tools, maximum,
                   thinking, system_policy, output.get("effort"),
                   tuple(content) if len(content) > 1 or not _plain_text(content[0]) else (), choice, cache_ttl,
                   tuple(sorted(signed_models.items())), context_management=context_management, native_cc=native_cc,
                   client_mark_ttls=direct_options is not None)

    @classmethod
    def from_cc(cls, body, *, restoring_receipt=False, cache_ttl="off", read_history=None, direct_options,
                ignore_system_prompt=False, body_policy=None):
        """把官方客户端已授权的输入交给内层交互引擎。
        @param body 已识别的完整 CC 业务正文。@param restoring_receipt 是否按原检查点恢复回执。
        @param cache_ttl 账号本轮的缓存选项。@param read_history 可选的同绑定历史读取。
        @param direct_options 已校验的逐步提供方参数。
        @param ignore_system_prompt 是否由内层 CLI 生成默认系统指令。
        @param body_policy 可选，账号正文策略，用于核对生效断点数量与 TTL 顺序。
        @return 可通过原生历史和 MCP 表示的输入计划。
        """
        dialogue = native_dialogue(body)
        if dialogue is None:
            return None
        history, current = dialogue[:-1], _blocks(dialogue[-1])
        if restoring_receipt:
            history = dialogue
            current = [{"type": "text", "text": RESUME_PROMPT}]
        else:
            split = next((i for i, b in enumerate(current) if b["type"] != "tool_result"), len(current))
            if split:
                # 分支必须从已闭合的原工具调用继续。只把新增内容送入当前交互提示。
                history = [*history, {"role": "user", "content": current[:split]}]
                current = current[split:]
        request = {key: value for key, value in body.items() if key in _NATIVE_PLAN_FIELDS}
        # 终端只接收它认得的 effort 参数，完整 output_config 由该步的模型请求原样使用。
        if "output_config" in request:
            effort = request["output_config"].get("effort")
            request["output_config"] = {"effort": effort} if effort in _NATIVE_EFFORT else {}
        if not request.get("tools") and native_inline_tools(body["messages"]) and _automatic_tools(request.get("tool_choice")):
            request.pop("tool_choice", None)
        request.update(messages=[*history, {"role": "user", "content": current}],
                       system=None if ignore_system_prompt else native_system_text(body["system"]) or None)
        plan = cls.from_request(request, "ignore" if ignore_system_prompt else "replace",
                                cache_ttl=cache_ttl, read_history=read_history,
                                direct_options=direct_options, native_cc=True)
        if plan is None:
            return None
        provider_body = body
        if plan.projected_messages:
            repaired = repair_native_provider_messages(body["messages"])
            if repaired is not body["messages"]:
                provider_body = {**body, "messages": repaired}
        return replace(
            plan,
            native_explicit_cache=native_provider_cache_incompatible(
                provider_body, cache_ttl, body_policy=body_policy, ignore_system_rows=ignore_system_prompt,
            ),
        )

    def provider_messages(self, messages):
        """组装普通 API 需逐块保留的模型消息。@param messages 生效缓存策略下的原文。@return 模型角色及内容。"""
        result = []
        reminder = self.system_policy == "user_reminder" and bool(self.system)
        for row in messages:
            blocks = _blocks(row)
            if row["role"] == "assistant" and any(b["type"] == "tool_use" for b in blocks):
                blocks = [{**b, "name": MCP_PREFIX + b["name"]} if b["type"] == "tool_use" else b for b in blocks]
                row = {**row, "content": blocks}
            if reminder and row["role"] == "user" and all(b["type"] != "tool_result" for b in blocks):
                updated = _append_reminder_block(blocks, self._reminder())
                if updated is not None:
                    row = {**row, "content": updated}
                reminder = False
            result.append(row)
        return result

    def system_argument(self):
        """选择原生 CLI 提示词文件选项。@return 参数和文件正文，或缺省值。"""
        flag = None
        if self.system_policy == "replace" and self.system is not None:
            flag = "--system-prompt-file"
        elif self.system_policy == "append" and self.system:
            flag = "--append-system-prompt-file"
        if self.subagent_prompt is not None and self.subagent_prompt[0] == "system":
            text = self.subagent_prompt[1]
            return flag or "--append-system-prompt-file", f"{self.system}\n\n{text}" if flag and self.system else text
        return (flag, self.system) if flag else None

    def subagent_reminder(self):
        """读取本轮设置的用户提醒。@return 有标签的提示或空。"""
        if self.subagent_prompt is not None and self.subagent_prompt[0] == "user_reminder":
            return f"<system-reminder>\n{self.subagent_prompt[1]}\n</system-reminder>"
        return None

    def observed_instruction_location(self, native):
        """在固定 CLI 已组装的正文中核对普通顶层业务指令。
        @param native 同次认领的 CLI 请求对象。@return 已匹配的角色落点，或未观测。
        """
        if not self.system or not self.system.strip():
            return None
        if self.system_policy != "user_reminder":
            root = native.get("system")
            if isinstance(root, str):
                texts = (root,)
            elif isinstance(root, list):
                texts = (block.get("text") for block in root
                         if isinstance(block, dict) and block.get("type") == "text")
            else:
                return None
            # 固定 CLI 将追加文件接到原生系统文本末尾，中间使用双换行。
            system = self.system_argument()
            instruction = system[1] if system is not None else self.system
            suffix = "\n\n" + instruction if self.system_policy == "append" else None
            for text in texts:
                if text == instruction or (suffix and isinstance(text, str) and text.endswith(suffix)):
                    return "system"
            return None
        # 当前单文本可能整体提交到 CLI。历史和分块提交使用独立的提醒块。
        reminder = self._reminder()
        expected = {reminder, reminder + "\n"}
        if not self.history and not self.current_blocks:
            submitted = self.submitted_prompt()
            expected.update((submitted, submitted + "\n"))
        for row in native["messages"]:
            if isinstance(row, dict) and row.get("role") == "user" and isinstance(row.get("content"), (str, list)):
                for block in _blocks(row):
                    if (isinstance(block, dict) and block.get("type") == "text" and
                            isinstance(text := block.get("text"), str) and text in expected):
                        return "user_reminder"
        return None

    def submitted_prompt(self):
        """取得单文本提交内容。@return 正文，必要时包含用户提醒。"""
        prompt = self.prompt
        if self._reminder_index() == len(self.history):
            prompt = f"{prompt}\n\n{self._reminder()}"
        if self._subagent_reminder_index() == len(self.history) and _user_prompt_text(self.prompt):
            return f"{prompt}\n\n{self.subagent_reminder()}"
        return prompt

    def submitted_blocks(self):
        """取得原生用户行的有序内容块。@return 本轮图文，以及适用的用户提醒。"""
        if not self.current_blocks:
            return [{"type": "text", "text": self.submitted_prompt()}]
        blocks = list(self.current_blocks)
        if self._reminder_index() == len(self.history):
            blocks.append({"type": "text", "text": self._reminder()})
        if self._subagent_reminder_index() == len(self.history) and _user_prompt_blocks(blocks):
            reminder = self.subagent_reminder()
            if not any(block["type"] == "text" and block.get("text") == reminder for block in blocks):
                blocks.append({"type": "text", "text": reminder})
        return blocks

    def _comparison_tools(self):
        return {name: custom_tool_type(tool) for name, tool in self.tools.items()}

    def _scope(self, *, tools=None):
        scope = (self.model, self.system_policy, self.system,
                 self.tools if tools is None else tools, self.max_tokens, self.thinking)
        # 缺省沿用既有工作区和等待回执的摘要。
        if self.effort is not None:
            scope = (*scope, self.effort)
        if self.tool_choice is not None:
            scope = (*scope, self.tool_choice)
        if self.recovered_models:
            scope = (*scope, self.recovered_models)
        if self.context_management is not None:
            scope = (*scope, {"context_management": self.context_management})
        if self.native_cc:
            scope = (*scope, {"native_cc": True})
        return scope if self.cache_ttl == "off" else (*scope, self.cache_ttl)

    def matches_tool_choice(self, native):
        """核对显式工具选择及并行许可。@param native CLI 已生成的请求。@return 是否维持原选择。"""
        if self.tool_choice is None and not self.tools:
            return True
        if self.tool_choice == {"type": "none"}:
            # Messages 无工具时缺省选择为 none，须一并核对 CLI 没有添加任何工具。
            return native.get("tools", []) == [] and native.get("tool_choice", self.tool_choice) == self.tool_choice
        # 有工具声明时，Messages 省略 tool_choice 表示 auto 并允许并行调用。
        tools = native.get("tools")
        return isinstance(tools, list) and bool(tools) and _automatic_tools(native.get("tool_choice", {"type": "auto"}))

    def matches_receipt_plan(self, plan):
        """核对同一工具轮的根输入。@param plan 客户端回传的根轮计划。@return 是否匹配原轮。"""
        if plan is None:
            return False
        expected = {**vars(self), "tools": self._comparison_tools()}
        received = {**vars(plan), "tools": plan._comparison_tools()}
        if same_json_value(expected, received):
            return True
        return bool(self.tools) and any(
            same_json_value({**expected, "tool_choice": choice}, received)
            for choice in equivalent_auto_tool_choices(self.tool_choice)
        )

    def receipt_boundary(self, *, legacy=False):
        """冻结必须随原工具回执复用的根轮输入。@param legacy 是否核对旧版按原字段生成的摘要。
        @return 不含客户原文的边界。
        """
        current = self.current_blocks or self.prompt
        if self.current_blocks and all(block["type"] == "text" for block in self.current_blocks):
            # 已签发的纯文本多块回执仍沿用原摘要。
            current = tuple(block["text"] for block in self.current_blocks)
        boundary = {
            "prompt_index": len(self.history) + 1,
            "system_policy": self.system_policy,
            "digest": digest([self._scope(tools=None if legacy else self._comparison_tools()), self.history, current]),
        }
        if self.recovered_models:
            boundary["bound_signature_models"] = [list(item) for item in self.recovered_models]
        return boundary

    @staticmethod
    def _receipt_roots(body, system_policy, prompt_index):
        messages = body["messages"]
        if system_policy == "ignore":
            messages = terminal_dialogue(messages)
        if messages:
            yield {**body, "messages": messages[:prompt_index]}
        dialogue = terminal_dialogue(body["messages"])
        prefix = dialogue[:prompt_index - 1] if dialogue else []
        if prefix and prefix[-1]["role"] == "user" and any(
                block["type"] == "tool_result" for block in _blocks(prefix[-1])):
            # 独立历史的启动提示仅交给终端。根摘要用同一投影复算，公开回执无需带回该提示。
            yield {**body, "messages": [*prefix, {"role": "user", "content": RESUME_PROMPT}]}

    def receipt_plan(self, body, *, direct_options=None):
        """用已绑定的根输入核对续轮。@param body 公开回执。@param direct_options 逐步提供方参数。
        @return 已匹配的计划或空。
        """
        for root in self._receipt_roots(body, self.system_policy, len(self.history) + 1):
            plan = self.from_request(root, self.system_policy, cache_ttl=self.cache_ttl,
                                     signed_models=dict(self.recovered_models), direct_options=direct_options)
            if self.matches_receipt_plan(plan):
                return plan
        return None

    @classmethod
    def from_receipt_boundary(cls, body, boundary, *, direct_options=None):
        """从持久摘要恢复已冻结的根轮。@param body 回执原始输入。@param boundary 原生根轮边界。
        @param direct_options 已校验的逐步提供方参数。@return 已匹配计划或空。"""
        signed_models = dict(boundary.get("bound_signature_models", ()))
        # TTL 已参与旧摘要。按私有协议的三个取值核对原始输入，持久格式继续兼容已有回执。
        for root in cls._receipt_roots(body, boundary["system_policy"], boundary["prompt_index"]):
            for ttl in ("off", "5m", "1h"):
                plan = cls.from_request(root, boundary["system_policy"], cache_ttl=ttl, signed_models=signed_models,
                                        direct_options=direct_options)
                if plan is None:
                    continue
                alternatives = [plan]
                if plan.tools:
                    alternatives.extend(replace(plan, tool_choice=choice)
                                        for choice in equivalent_auto_tool_choices(plan.tool_choice)
                                        if choice != plan.tool_choice)
                for candidate in alternatives:
                    if candidate.receipt_boundary() == boundary:
                        return candidate
                canonical = plan._comparison_tools()
                # 旧摘要只接受可复算的原表示。命中后沿用旧计划的工作区摘要。
                for tools in legacy_custom_tool_lists(list(plan.tools.values())):
                    declarations = dict(zip(plan.tools, tools, strict=True))
                    if declarations == canonical:
                        continue
                    for candidate in alternatives:
                        original = replace(candidate, tools=declarations)
                        if original.receipt_boundary(legacy=True) == boundary:
                            return original
        return None

    def resume_receipts(self, messages, *, signed_tool_models=None, prompt=RESUME_PROMPT):
        """将已认领的原生工具组纳入恢复历史。
        @param messages 已核对原历史、调用和回执的完整公开消息。
        @param signed_tool_models 账号亲自观测并按工具 ID 保存的模型名。
        @param prompt 完成原组后交给本次 CLI 的指令。@return 本次原生恢复计划。
        """
        history = []
        receipt_calls = []
        provider_messages = messages
        if self.system_policy == "ignore":
            messages = terminal_dialogue(messages, native_cc=self.native_cc)
            if messages is None:
                return None
        if self.client_mark_ttls and not self.native_cc:
            messages = project_documents(messages, for_terminal=True)
        if self.projected_messages:
            # 摘要已确认根输入。恢复时复用同一段终端投影，再接入后续工具及当前回执。
            messages = [*self.history, *messages[len(self.history):]]
        projected_native = self.projected_messages
        if self.native_cc:
            projected = _project_native_tool_references(
                project_documents(
                    sanitize_native_provider_messages(_project_text_citations(messages)),
                    placeholder=_document_placeholder,
                )
            )
            projected_native = projected_native or (projected is not messages)
            messages = projected
        elif self.client_mark_ttls:
            projected = _project_text_citations(messages)
            projected_native = projected_native or (projected is not messages)
            messages = projected
        for index, row in enumerate(messages):
            role = row["role"]
            if role not in ("user", "assistant"):
                return None
            content = _blocks(row)
            if role == "assistant" and index > len(self.history):
                for block in content:
                    if block["type"] == "tool_use":
                        if MCP_PREFIX + block["name"] not in self.tools:
                            return None
                        receipt_calls.append(block)
            if role == "user":
                # 只接纳可直接嵌入的图片；模型按原回执读取错误标志和图文序列。
                if any(block["type"] == "tool_result" and tool_result_has_images(block)
                       and not _result_blocks(block["content"], allow_images=True)
                       for block in content):
                    return None
            if history and history[-1]["role"] == role:
                history[-1]["content"] += content
            else:
                history.append({"role": role, "content": list(content)})
        models = dict(self.recovered_models)
        if signed_tool_models:
            for index, row in enumerate(history):
                content = row["content"]
                if (index in models or row["role"] != "assistant"
                        or not any(block["type"] in SIGNED_THINKING_TYPES for block in content)):
                    continue
                reported = {signed_tool_models.get(block["id"]) for block in content if block["type"] == "tool_use"}
                if len(reported) != 1:
                    return None
                (model,) = reported
                if not isinstance(model, str) or not model:
                    return None
                models[index] = model
        if not _closed_history(history, result_types=(str, list), signed_rows=models, native_cc=self.native_cc):
            return None
        receipt_ids = {block["id"] for block in receipt_calls}
        # 签名组使用公开工具名核对，发布档案时统一加一层 CLI 前缀。
        for index, row in enumerate(history):
            if index not in models and row["role"] == "assistant":
                row["content"] = [
                    {**block, "name": MCP_PREFIX + block["name"]}
                    if block["type"] == "tool_use" and block["id"] in receipt_ids else block
                    for block in row["content"]
                ]
        # 交互 CLI 从闭合的工具结果开始读取。新模型步骤仍由受管 PTY 标记认领。
        resumed = replace(self, history=history, prompt=prompt, current_blocks=(),
                          recovered_models=tuple(models.items()), projected_messages=projected_native)
        if self.native_cc:
            effective_provider = (
                repair_native_provider_messages(provider_messages) if projected_native else provider_messages
            )
            resumed = replace(
                resumed,
                native_explicit_cache=native_provider_cache_incompatible(
                    {"tools": list(self.tools.values()), "messages": effective_provider},
                    self.cache_ttl,
                    ignore_system_rows=self.system_policy == "ignore",
                ),
            )
        return resumed

    def matches_imported_receipts(self, native, receipts):
        """核对闭合工具结果的真实投递。@param native CLI 正文。
        @param receipts 已核对的完整回执组。@return 原顺序和原结果是否保留。
        """
        return _matches_history_results(native, [("user", block) for block in receipts])

    def matches_recovered_signatures(self, native):
        """核对原生出站是否保留已认证的签名及工具组。@param native CLI 正文。@return 核对结果。"""
        if not self.recovered_models:
            return True

        def signed_groups(rows, *, native_names=False):
            groups, current = [], []
            for row in rows:
                if row["role"] == "assistant":
                    current.extend(_blocks(row))
                elif current:
                    groups.append(current)
                    current = []
            if current:
                groups.append(current)
            return [digest(_signed_group(content, native_names=native_names)) for content in groups
                    if any(block["type"] in SIGNED_THINKING_TYPES for block in content)]

        return signed_groups(native["messages"], native_names=True) == signed_groups(self.history)

    def _reminder(self):
        return f"<system-reminder>\n{self.system}\n</system-reminder>"

    def _reminder_index(self):
        if self.system_policy != "user_reminder" or not self.system:
            return None
        for index, row in enumerate(self.history):
            if row["role"] == "user" and all(block["type"] != "tool_result" for block in _blocks(row)):
                return index
        return len(self.history)

    def _subagent_reminder_index(self):
        if self.subagent_reminder() is None:
            return None
        for index, row in enumerate(self.history):
            if row["role"] == "user" and _user_prompt_blocks(_blocks(row)):
                return index
        return len(self.history)

    def _grouped_history(self):
        reminder_index = self._reminder_index()
        subagent_index = self._subagent_reminder_index()
        subagent_reminder = self.subagent_reminder()
        history = []
        for index, row in enumerate(_history_with_ttl(self.history, self.cache_ttl, client_marks=self.client_mark_ttls)):
            blocks = _blocks(row)
            if self.native_cc and row["role"] == "assistant":
                # 终端重建可见对话；实际模型请求沿用原生 messages，包括原签名和思考块。
                blocks = [block for block in blocks if block["type"] not in SIGNED_THINKING_TYPES]
                if not blocks:
                    continue
            if index == reminder_index:
                updated = _append_reminder_block(blocks, self._reminder())
                if updated is not None:
                    blocks = updated
            if index == subagent_index and subagent_reminder is not None:
                updated = _append_reminder_block(blocks, subagent_reminder)
                if updated is not None:
                    blocks = updated
            if history and history[-1][0] == row["role"]:
                # 固定 CLI 逐行检查工具配对。同一完整工具组必须在原生一轮中载入。
                history[-1][1].extend(blocks)
            else:
                history.append((row["role"], list(blocks)))
        for index, _ in self.recovered_models:
            role, content = history[index]
            history[index] = role, [
                {**block, "name": MCP_PREFIX + block["name"]}
                if block["type"] == "tool_use" and not self.native_cc else block
                for block in content
            ]
        return history

    def has_history_cache_markers(self):
        """检查已确认的历史是否带显式缓存标记。@return 是否需关闭 CLI 自动断点。"""
        return any(marker for row in self.history for marker in _marked_blocks(_blocks(row)))

    def explicit_cache(self):
        """检查是否由客户明确选择断点并需禁用引擎自动布点。@return 是否需要注入 DISABLE_PROMPT_CACHING=1。"""
        if self.native_cc:
            # native_cc 下 messages 与 tools 由 CLAUDE_CODE_EXTRA_BODY 完整接管，内层 CLI 自动缓存仅作用于 system；
            # 保留 system 自动断点以免 away_summary/冷历史整段 tools+system 失效，仅在超 4 断点或 TTL 冲突时禁用。
            return self.native_explicit_cache
        return self.has_history_cache_markers() or any("cache_control" in tool for tool in self.tools.values())

    def configured_tool_declarations(self, selected=None):
        """取得本轮普通客户端的模型工具声明。@param selected 本轮点名的模型端名称。@return 有序声明或空。"""
        if self.native_cc:
            return None
        if selected is not None:
            # 仅缩小本轮模型所见的工具目录。后续自动选择及在途回执仍用原会话的 MCP 注册。
            return [{**self.tools[selected], "name": selected}]
        if any("cache_control" in tool or "defer_loading" in tool for tool in self.tools.values()):
            return [{**tool, "name": name} for name, tool in self.tools.items()]
        return None

    def matches_history_tool_images(self, native):
        """核对旧工具图文结果。@param native CLI 实际正文。@return 已确认图文仍按原工具 ID 交付。"""
        return _matches_history_results(native, _historical_image_results(self.history))

    def matches_history_empty_tool_results(self, native):
        """核对历史及纳入恢复记录的空结果。@param native CLI 实际正文。@return 原结果块是否保留。"""
        expected = [(row["role"], block) for row in self.history for block in _blocks(row)
                    if block.get("type") == "tool_result" and tool_result_is_empty(block)]
        return _matches_history_results(native, expected)

    def matches_history_tool_text_blocks(self, native):
        """按调用 ID 核对文本及内层缓存标记。@param native CLI 实际正文。@return 原结果块是否保留。"""
        expected = [(row["role"], block) for row in self.history for block in _blocks(row)
                    if block.get("type") == "tool_result" and tool_result_has_text_blocks(block)]
        return _matches_history_results(native, expected)

    def matches_history_cache_markers(self, native):
        """核对原生出站的历史断点。@param native CLI 实际生成的请求。@return 原位置与标记是否完整保留。"""
        if not self.has_history_cache_markers():
            return True

        history = self._grouped_history()

        def positions(rows):
            return [(index, role, offset, inner, tool_id, block) for index, (role, content) in enumerate(rows)
                    for offset, inner, tool_id, block in _marked_blocks(content)
                    # 只核对计划已载入的前缀。仍在线交回的工具结果不属于该前缀。
                    if inner is None or (index < len(history) and offset < len(history[index][1]))]

        # 按位置区分重复文本，并按 JSON 值核对标记块中的布尔字段。
        return ("cache_control" not in native
                and not any("cache_control" in block for field in ("system", "tools")
                            for block in native.get(field, []) if isinstance(block, dict))
                and same_json_value(
                    positions((row["role"], _blocks(row)) for row in native["messages"]),
                    positions(history),
                    ignore_transport=False,
                ))

    def import_session(
        self, config, work, native_id, *, replay_resources: ExitStack | None = None,
        observation: WorkspaceLaunchObservation | None = None,
        fixed_session: bool = False,
    ):
        """在已绑定的工作区选择新会话或发布已完成的外部历史。
        @param config 私有配置。@param work 已核验工作目录。@param native_id 绑定的原生会话。
        @param replay_resources 可选，交互进程退出后清理本轮使用的临时确认前缀。
        @param observation 可选，本轮使用外部输入发布历史时更新本机来源。
        @param fixed_session 池绑定要求冷分支继续使用原生运行 ID，旧历史单独归档。
        @return 本次启动的原生会话 UUID，或 UUID 与本轮临时确认前缀。
        """
        history = self._grouped_history()

        boundary = digest((*self._scope(), history))

        def replay(rows, session_id):
            kept = list(islice(rows, len(history)))
            if not self._matches_history(iter(kept), history, boundary):
                return None
            question = next(rows, {}).get("message", {})
            if (not isinstance(question, dict) or question.get("role") != "user" or "content" not in question
                    or _blocks(question) != self.submitted_blocks()):
                return None
            last = {}
            for row in rows:
                last = row.get("message", {})
            if (not isinstance(last, dict) or last.get("role") != "assistant"
                    or last.get("stop_reason") in (None, "tool_use")):
                return None
            # 固定版 CLI 会向 --resume 的目标追加。本轮只携带客户端确认的前缀，原档案保持原字节。
            directory = replay_resources.enter_context(TemporaryDirectory(prefix="history-replay-", dir=config))
            path = Path(directory) / (session_id + ".jsonl")
            models = dict(self.recovered_models)
            for index, (row, (role, content)) in enumerate(zip(kept, history, strict=True)):
                row["message"] = {"role": role, "content": content}
                if index in models:
                    row["message"]["model"] = models[index]
            atomic_text(path, _history_payload(encode(row).decode() + "\n" for row in kept), replace=False)
            return path

        return publish_workspace_history(
            config, work, native_id, lambda rows: self._matches_history(rows, history, boundary),
            (lambda session_id: _history_payload(self._transcript(work, session_id, history, boundary))) if history else None,
            boundary=boundary, replay=replay if history and replay_resources is not None else None,
            observation=observation,
            **({"fixed_session": True} if fixed_session else {}),
        )

    def _matches_history(self, rows, history, boundary):
        first = next(rows)
        # 旧导入文件只记录了当时使用的请求模型。按原条件读回，保留已存在的文件。
        legacy = IMPORT_BOUNDARY not in first
        matches = legacy or first[IMPORT_BOUNDARY] == boundary
        models = dict(self.recovered_models)
        parent = None
        for index, (row, expected) in enumerate(zip_longest(chain((first,), rows), history)):
            # 直接恢复要求文件正好停在确认边界。本轮问题由新轮提交。
            if row is None or expected is None or row["type"] != expected[0]:
                matches = False
                continue
            message = row.get("message", {})
            if (row.get("parentUuid") != parent or not isinstance(row.get("uuid"), str)
                    or (message.get("role"), message.get("content")) != expected
                    or index in models and message.get("model") != models[index]
                    or legacy and row["type"] == "assistant" and message.get("model") != self.model):
                matches = False
            parent = row.get("uuid")
        return matches

    def _transcript(self, work, session_id, history, boundary):
        timestamp = datetime.now(timezone.utc).isoformat()
        parent = None
        models = dict(self.recovered_models)
        for index, (role, content) in enumerate(history):
            uid = str(uuid4())
            message = {"role": role, "content": content}
            if index in models:
                # 2.1.293 需要真实助手模型来读取已签名的工具组。
                message["model"] = models[index]
            record = {
                "parentUuid": parent, "uuid": uid, "sessionId": session_id, "cwd": str(work),
                "type": role, "message": message, "isSidechain": False,
                "userType": "external", "timestamp": timestamp,
            }
            if parent is None:
                # 本轮设置的摘要属于导入记录，不是历史消息的模型或用量。
                record[IMPORT_BOUNDARY] = boundary
            # 每行沿同一父链和时间戳生成，由原子发布器消费，避免整份历史字符串副本。
            yield encode(record).decode() + "\n"
            parent = uid

    def mcp(self, data):
        """应答已授权 CLI 的 MCP 握手和工具声明。@param data MCP 请求。@return 响应对象或通知的空值。"""
        if not isinstance(data, dict) or data.get("jsonrpc") != "2.0":
            raise ValueError("无效的受管 MCP 请求")
        method = data.get("method")
        if isinstance(method, str) and method.startswith("notifications/") and "id" not in data:
            return None
        reply = {"jsonrpc": "2.0", "id": data["id"]}
        if method == "initialize":
            reply["result"] = {"protocolVersion": "2025-03-26",
                               "capabilities": {"tools": {}},
                               "serverInfo": {"name": MCP_SERVER, "version": "1"}}
        elif method == "tools/list":
            reply["result"] = {"tools": [
                {"name": name.removeprefix(MCP_PREFIX), "description": tool.get("description", ""),
                 "inputSchema": tool["input_schema"]} for name, tool in self.tools.items()
            ]}
        elif method == "ping":
            reply["result"] = {}
        else:
            # 原调用 ID 只由受管 Mod 和工具回执账本核对。MCP 回调没有独立执行权限。
            reply["error"] = {"code": -32601, "message": "工具由客户端执行"}
        return reply
