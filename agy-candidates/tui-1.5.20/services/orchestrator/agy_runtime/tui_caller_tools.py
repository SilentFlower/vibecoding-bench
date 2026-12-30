"""通过官方工具发现和原生会话步骤把调用方结果交给同一 MCP 调用。"""
from contextlib import closing
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from uuid import UUID

from . import tui_caller_stdio
from .tool_schema import caller_arguments, extend_mcp_declarations, mcp_declarations
from .contract import InputError
from .gemini_contract import checked_fields, definitions
from .headless_search import FRAME_LIMIT, _fields, _only
from .tui_caller_stdio import RESOURCE_PREFIX, SERVER, publish


CALLER_DB_TIMEOUT = .1
INTERNAL_TOOL_DB_TIMEOUT = 1.5
MCP_PREFIX = 'mcp_' + SERVER + '_'
INTERNAL_TOOLS = frozenset(('manage_task', 'list_resources', 'read_resource'))
# 原厂二进制内置 Mendel 默认 tool-output-max-bytes = 10240，且 1.5.20 会先拼约 68B 的时间戳前缀再判定截断。
MCP_OUTPUT_MAX_BYTES = 10_240
MCP_OUTPUT_OVERHEAD_BYTES = 128
MCP_OUTPUT_BUDGET = MCP_OUTPUT_MAX_BYTES - MCP_OUTPUT_OVERHEAD_BYTES
# 写前降级走普通 MCP 触发 10KB 中段截断时，原厂保留头部约 4.8KB；安全头部预算留出时间戳与边界余量。
MCP_HEAD_SAFE_BYTES = 3_584
OUTPUT_FOLLOWS = '[The output this tool returned is in the next message.]'
EAGER_TOKEN_BUDGET = 17500
# 原厂 1.5.30 起将内置技能移出 20K CustomizationTokenBudget；经真机 1.6.1 多形态边界实测，
# 19,000 在保留 1,000+ token 安全裕量的前提下全场景零裁剪，1.5.20 继续维持 17,500。
EAGER_TOKEN_BUDGET_161 = 19000
EAGER_OVERHEAD_BYTES = 300
LAZY_OVERHEAD_BYTES = 60
# Claude Code 2.1.354 的延迟工具占位符必须固定归入 Lazy：既不挤占 19,000 Eager 预算，
# 又确保首轮即在原厂激活 call_mcp_tool / read_resource，为 ToolSearch 零缓存丢失热增铺平通道。
ALWAYS_LAZY_TOOLS = frozenset(('DeferredToolPlaceholder',))
CORE_EAGER_TOOLS = (
    'Read', 'Edit', 'Write', 'MultiEdit', 'Glob', 'Grep', 'LS',
    'Bash', 'PowerShell',
    'Agent', 'Task', 'AskUserQuestion', 'SendMessage', 'Skill',
    'WebFetch', 'WebSearch', 'ToolSearch', 'ListAgents', 'TaskStop', 'TaskOutput',
    'TodoWrite', 'TodoRead', 'TaskCreate', 'TaskUpdate', 'TaskList', 'TaskGet',
    'NotebookEdit', 'LSP',
    'EnterPlanMode', 'ExitPlanMode', 'EnterWorktree', 'ExitWorktree',
    'Monitor',
    'CronCreate', 'CronDelete', 'CronList', 'ScheduleWakeup',
    'PushNotification', 'ReportFindings', 'Workflow', 'StructuredOutput',
)


@dataclass(frozen=True)
class SteerPlan:
    """描述本批超 10KB 工具回包或含媒体附件回包的 MCP 占位替身与待插队正文/图片计划。"""

    mcp_results: list[dict]
    steer_text: str
    replaced_texts: tuple[str, ...]
    steered_indices: frozenset[int]
    steer_images: tuple[dict, ...] = ()
    chunks: tuple[str, ...] = ()
    fallback_reason: str | None = None
    reminder_steered: bool = False


def format_response_text(response):
    """按 MCP 回包文本规则序列化单笔工具响应。@param response 工具响应字典。@return (序列化纯文本, 是否错误)。"""
    is_error = response.get('is_error') is True or 'error' in response
    text = (response['content'] if set(response) <= {'content', 'is_error'} and isinstance(response.get('content'), str)
            else json.dumps(response, ensure_ascii=False, separators=(',', ':')))
    return text, is_error


def mcp_reply_blocks(result):
    """按抗截断顺序组装单笔 MCP 文本块（紧凑提示 → 用户插话 → 长规则 → 工具正文）。
    @param result 单笔工具回填字典。@return (文本块列表, 是否无前插块, 是否错误)。
    """
    text, is_error = format_response_text(result['response'])
    prefix = []
    if result.get('system_reminder'):
        # 远程压缩或目录变更发生在工具循环中途时，将紧凑纠偏指引置于最前，确保降级截断也不被吞掉。
        prefix.append(result['system_reminder'])
    if result.get('user_followup'):
        # 注明来源的用户中途插话紧随紧凑提示之后、排在可能长达数十 KB 的长规则之前。
        prefix.append('[工具结果之后的用户消息]\n' + result['user_followup'])
    if result.get('tool_reminder'):
        # 长规则块排在紧凑提示与用户插话之后，避免降级截断时挤占头部保留窗。
        prefix.append(result['tool_reminder'])
    return [*prefix, text], not prefix, is_error


def mcp_reply_bytes(result):
    """计算单笔 MCP 回包按原厂换行拼接后的精确 UTF-8 字节数。@param result 单笔工具回填字典。@return 字节数。"""
    blocks, _, _ = mcp_reply_blocks(result)
    return len('\n'.join(blocks).encode('utf-8'))


def reminder_fits_mcp_without_truncation(result):
    """判定普通 MCP 回包内的 tool_reminder 是否不会被原厂 10KB 中段截断吞掉。
    @param result 含 tool_reminder 的工具回填字典。@return True 表示完整落入安全窗口。
    """
    blocks, _, _ = mcp_reply_blocks(result)
    if len('\n'.join(blocks).encode('utf-8')) <= MCP_OUTPUT_BUDGET:
        return True
    # 触发 10KB 截断时，仅当 tool_reminder 结束偏移仍处于头部安全窗内才视为完整保留。
    return len('\n'.join(blocks[:-1]).encode('utf-8')) <= MCP_HEAD_SAFE_BYTES


def plan_steer(results):
    """对整批工具回填做超 10KB 与媒体附件检测，按单笔隔离与分级预算拆分出 MCP 回包与 TUI steer 切片计划。
    @param results 有序工具回填列表。
    @return 全部在安全预算内且无附件时返回 None；否则返回含已验证切片与隔离回退原因的 SteerPlan。
    """
    if not results or all(mcp_reply_bytes(item) <= MCP_OUTPUT_BUDGET and not item.get('_steer_images') for item in results):
        return None
    # interactive 在模块顶层导入本模块，此处按调用期延迟导入以避免循环依赖。
    from . import interactive
    native_text = interactive.native_text
    prepare_chunks = interactive.prepare_steer_chunks
    # prepare_steer_chunks 单片正文预算固定为 STEER_CHUNK_BUDGET - 256，总片数上限为 STEER_MAX_CHUNKS。
    max_total_bytes = interactive.STEER_MAX_CHUNKS * (interactive.STEER_CHUNK_BUDGET - 256)
    # 极端多字节与换行边界回退下，低于总预算 1/4 的单笔不可能独立撑爆 8 片；高于该阈值才单独预检。
    single_chunk_check_threshold = max_total_bytes // 4

    all_steer_images = []
    image_entries = {}
    t1_candidates = []
    t2_candidates = []
    t2_raw = {}
    t2_sections = {}
    rejected_reasons = set()

    for index, item in enumerate(results):
        item_images = item.get('_steer_images') or ()
        item_notes = item.get('_steer_notes') or ()
        if mcp_reply_bytes(item) <= MCP_OUTPUT_BUDGET and not item_images:
            continue
        if item_images:
            start = len(all_steer_images) + 1
            all_steer_images.extend(item_images)
            end = len(all_steer_images)
            span = str(start) if start == end else f'{start}-{end}'
            has_video = any(media.get('type') == 'video' for media in item_images)
            attachment_lines = [
                (f"[工具调用 {item['name']} (tool call {item['id']}) 返回的视频/媒体已作为本条消息的第 {span} 个媒体附件按顺序附上，请结合附件编号查看。]"
                 if has_video else
                 f"[工具调用 {item['name']} (tool call {item['id']}) 返回的文档/图片已作为本条消息的第 {span} 张图片附件按顺序附上，请结合附件编号查看。]")
            ]
            attachment_lines.extend(item_notes)
            image_entries[index] = '\n'.join(attachment_lines)
        for priority, field in ((0, 'system_reminder'), (1, 'tool_reminder'), (2, 'user_followup')):
            raw = item.get(field)
            if not raw:
                continue
            if raw.strip() and not native_text(raw):
                # 元数据非空白但经 PTY 粘贴过滤后全空，保留在原 MCP 回包避免静默丢失。
                rejected_reasons.add('unnormalizable')
                continue
            section = ('[工具结果之后的用户消息]\n' + raw) if field == 'user_followup' else raw
            norm = native_text(section)
            if not norm:
                continue
            norm_bytes = len(norm.encode('utf-8'))
            if norm_bytes > max_total_bytes or (norm_bytes > single_chunk_check_threshold and prepare_chunks(section) is None):
                rejected_reasons.add('budget_exceeded')
                continue
            t1_candidates.append((priority, index, field, section, norm_bytes))
        text, is_error = format_response_text(item['response'])
        if len(text.encode('utf-8')) > MCP_OUTPUT_BUDGET:
            if text.strip() and not native_text(text):
                # 仅隔离该笔纯控制序列响应回普通 MCP，绝不连坐同批其他正常大回包或附件。
                rejected_reasons.add('unnormalizable')
                continue
            section = f"[From the result of {item['name']} (tool call {item['id']}):]\n{text}"
            norm = native_text(section)
            if not norm:
                rejected_reasons.add('unnormalizable')
                continue
            norm_bytes = len(norm.encode('utf-8'))
            if norm_bytes > max_total_bytes or (norm_bytes > single_chunk_check_threshold and prepare_chunks(section) is None):
                rejected_reasons.add('budget_exceeded')
                continue
            t2_raw[index] = (text, is_error)
            t2_sections[index] = section
            t2_candidates.append((norm_bytes, index, section))

    def build_steer_text(selected_t1, selected_t2):
        # 无论装填筛选顺序如何，最终正文仍严格按原始调用顺序与 reminders → outputs → followups 布局拼接。
        reminders = []
        outputs = []
        followups = []
        for idx, item in enumerate(results):
            if (idx, 'system_reminder') in selected_t1:
                reminders.append(item['system_reminder'])
            if (idx, 'tool_reminder') in selected_t1:
                reminders.append(item['tool_reminder'])
            if idx in selected_t2:
                outputs.append(t2_sections[idx])
            if idx in image_entries:
                outputs.append(image_entries[idx])
            if (idx, 'user_followup') in selected_t1:
                followups.append('[工具结果之后的用户消息]\n' + item['user_followup'])
        return '\n\n'.join([*reminders, *outputs, *followups])

    def pick_fallback_reason():
        if 'budget_exceeded' in rejected_reasons:
            return 'budget_exceeded'
        if 'unnormalizable' in rejected_reasons:
            return 'unnormalizable'
        return None

    if not image_entries and not t1_candidates and not t2_candidates:
        return SteerPlan(
            mcp_results=list(results),
            steer_text='',
            replaced_texts=(),
            steered_indices=frozenset(),
            steer_images=(),
            chunks=(),
            fallback_reason=pick_fallback_reason() or 'chunks_rejected',
            reminder_steered=False,
        )

    t0_bytes = sum(len(native_text(text).encode('utf-8')) for text in image_entries.values())
    all_t1_keys = {(idx, field) for _, idx, field, _, _ in t1_candidates}
    all_t2_keys = {idx for _, idx, _ in t2_candidates}
    all_count = len(image_entries) + len(t1_candidates) + len(t2_candidates)
    all_lower_bytes = (
        t0_bytes
        + sum(entry[4] for entry in t1_candidates)
        + sum(entry[0] for entry in t2_candidates)
        + max(0, all_count - 1) * 2
    )

    selected_t1 = set()
    selected_t2 = set()
    final_text = ''
    final_chunks = ()
    fast_accepted = False
    if all_lower_bytes <= max_total_bytes:
        # 快路径：常规批次全部候选一次性经真实切片器校验通过，零额外开销。
        full_text = build_steer_text(all_t1_keys, all_t2_keys)
        full_chunks = prepare_chunks(full_text)
        if full_chunks is not None:
            selected_t1 = all_t1_keys
            selected_t2 = all_t2_keys
            final_text = full_text
            final_chunks = full_chunks
            fast_accepted = True

    if not fast_accepted:
        # 分级装填路径：先保 Tier 0（媒体附件），再装 Tier 1（提醒/插话），最后按小体积优先装 Tier 2（大正文）。
        if image_entries:
            t0_text = build_steer_text(selected_t1, selected_t2)
            t0_chunks = prepare_chunks(t0_text)
            if t0_chunks is None:
                # 含已抽离图片附件却连附件说明本身也无法切片时，保留 steer_images 交 _deliver 走 fail-closed。
                rejected_reasons.add('budget_exceeded')
                return SteerPlan(
                    mcp_results=list(results),
                    steer_text=t0_text,
                    replaced_texts=(),
                    steered_indices=frozenset(image_entries),
                    steer_images=tuple(all_steer_images),
                    chunks=(),
                    fallback_reason=pick_fallback_reason() or 'budget_exceeded',
                    reminder_steered=False,
                )
            final_text = t0_text
            final_chunks = t0_chunks
        used_bytes = t0_bytes
        used_count = len(image_entries)

        for _, idx, field, _, norm_bytes in sorted(t1_candidates, key=lambda entry: (entry[0], entry[4], entry[1])):
            sep = 2 if used_count > 0 else 0
            if used_bytes + sep + norm_bytes > max_total_bytes:
                rejected_reasons.add('budget_exceeded')
                continue
            trial_t1 = selected_t1 | {(idx, field)}
            trial_text = build_steer_text(trial_t1, selected_t2)
            trial_chunks = prepare_chunks(trial_text)
            if trial_chunks is not None:
                selected_t1 = trial_t1
                final_text = trial_text
                final_chunks = trial_chunks
                used_bytes += sep + norm_bytes
                used_count += 1
            else:
                rejected_reasons.add('budget_exceeded')

        ordered_t2 = sorted(t2_candidates, key=lambda entry: (entry[0], entry[1]))
        cap = 0
        acc_bytes = used_bytes
        acc_count = used_count
        for norm_bytes, _, _ in ordered_t2:
            sep = 2 if acc_count > 0 else 0
            if acc_bytes + sep + norm_bytes > max_total_bytes:
                break
            acc_bytes += sep + norm_bytes
            acc_count += 1
            cap += 1
        if cap < len(ordered_t2):
            rejected_reasons.add('budget_exceeded')
        if cap > 0:
            cap_keys = {entry[1] for entry in ordered_t2[:cap]}
            cap_text = build_steer_text(selected_t1, cap_keys)
            cap_chunks = prepare_chunks(cap_text)
            if cap_chunks is not None:
                selected_t2 = cap_keys
                final_text = cap_text
                final_chunks = cap_chunks
            else:
                rejected_reasons.add('budget_exceeded')
                # 换行边界回退导致理论最大前缀略超 8 片，先二分定位最大可行连续前缀。
                lo, hi = 0, cap - 1
                while lo < hi:
                    mid = (lo + hi + 1) // 2
                    mid_keys = {entry[1] for entry in ordered_t2[:mid]}
                    mid_text = build_steer_text(selected_t1, mid_keys)
                    mid_chunks = prepare_chunks(mid_text)
                    if mid_chunks is not None:
                        lo = mid
                        selected_t2 = mid_keys
                        final_text = mid_text
                        final_chunks = mid_chunks
                    else:
                        hi = mid - 1
                # 统计连续前缀已用字节下界，跳过刚确认装不下的第 lo 项，继续对剩余预算内换行更密的候选补位。
                for norm_bytes, _, _ in ordered_t2[:lo]:
                    sep = 2 if used_count > 0 else 0
                    used_bytes += sep + norm_bytes
                    used_count += 1
                for norm_bytes, idx, _ in ordered_t2[lo + 1:]:
                    sep = 2 if used_count > 0 else 0
                    if used_bytes + sep + norm_bytes > max_total_bytes:
                        break
                    trial_t2 = selected_t2 | {idx}
                    trial_text = build_steer_text(selected_t1, trial_t2)
                    trial_chunks = prepare_chunks(trial_text)
                    if trial_chunks is not None:
                        selected_t2 = trial_t2
                        final_text = trial_text
                        final_chunks = trial_chunks
                        used_bytes += sep + norm_bytes
                        used_count += 1

    if not final_chunks:
        return SteerPlan(
            mcp_results=list(results),
            steer_text='',
            replaced_texts=(),
            steered_indices=frozenset(),
            steer_images=tuple(all_steer_images),
            chunks=(),
            fallback_reason=pick_fallback_reason() or 'chunks_rejected',
            reminder_steered=False,
        )

    mcp_results = []
    replaced_texts = []
    steered_indices = set()
    for idx, item in enumerate(results):
        t2_selected = idx in selected_t2
        has_img = idx in image_entries
        stripped_fields = {
            field for field in ('system_reminder', 'tool_reminder', 'user_followup')
            if (idx, field) in selected_t1
        }
        if has_img:
            stripped_fields.update(('_steer_images', '_steer_notes'))
        if not t2_selected and not stripped_fields:
            mcp_results.append(item)
            continue
        # 只要该笔相对原始结果被占位替换或剥离了元数据/图片字段，就纳入 steered_indices 以精确守护不可逆边界。
        steered_indices.add(idx)
        if t2_selected:
            text, is_error = t2_raw[idx]
            placeholder = {'content': OUTPUT_FOLLOWS}
            if is_error:
                placeholder['is_error'] = True
            # 若该笔同时携带了未能入 steer 的元数据字段，原样保留在 MCP 回包内防止静默丢失。
            kept = {
                k: v for k, v in item.items()
                if k not in ('id', 'name', 'response', '_steered_placeholder', *stripped_fields)
            }
            mcp_results.append({
                'id': item['id'],
                'name': item['name'],
                'response': placeholder,
                '_steered_placeholder': True,
                **kept,
            })
            replaced_texts.append(text)
        else:
            # 工具本身响应保留直走 MCP（可能是短输出或被隔离的超限输出），仅剥离已抽入 steer 的字段。
            mcp_results.append({k: v for k, v in item.items() if k not in stripped_fields})

    tool_reminder_indices = {idx for idx, item in enumerate(results) if item.get('tool_reminder')}
    reminder_steered = bool(tool_reminder_indices) and all(
        (idx, 'tool_reminder') in selected_t1 for idx in tool_reminder_indices
    )
    return SteerPlan(
        mcp_results=mcp_results,
        steer_text=final_text,
        replaced_texts=tuple(replaced_texts),
        steered_indices=frozenset(steered_indices),
        steer_images=tuple(all_steer_images),
        chunks=final_chunks,
        fallback_reason=pick_fallback_reason(),
        reminder_steered=reminder_steered,
    )


def tool_definitions(body, notices=None):
    """生成当前轮唯一可见的 MCP 声明。@param body 调用方 Gemini 输入。
    @param notices 可选兼容性说明列表，用于向 request_accepted.parameter_policy 透传降级记录。
    @return 标准 MCP 列表。
    """
    config = body.get('toolConfig', {})
    checked_fields(config, {'functionCallingConfig'}, '/body/toolConfig')
    policy = config.get('functionCallingConfig', {})
    checked_fields(policy, {'mode', 'allowedFunctionNames'}, '/body/toolConfig/functionCallingConfig')
    mode = policy.get('mode', 'AUTO')
    if mode == 'NONE':
        return []
    # VALIDATED 与 AUTO 同为模型自主决定输出文本或调用工具（仅要求参数按 Schema 约束解码）；
    # ANY 在 AGY V2 底层降级为 AUTO +（若有）allowedFunctionNames 过滤，解除客户端 400 阻塞。
    if mode not in ('AUTO', 'MODE_UNSPECIFIED', 'VALIDATED', 'ANY'):
        raise InputError('unsupported_gemini_tool_mode', field='/body/toolConfig/functionCallingConfig/mode')
    if mode == 'ANY' and notices is not None:
        notices.append({'field': 'toolConfig.functionCallingConfig.mode', 'policy': 'downgraded_any_to_auto'})
    allowed = policy.get('allowedFunctionNames')
    if allowed is not None and (not isinstance(allowed, list) or not all(isinstance(name, str) for name in allowed)):
        raise InputError('unsupported_gemini_tool_mode', field='/body/toolConfig/functionCallingConfig/allowedFunctionNames')
    if allowed == []:
        return []
    names = set(allowed) if allowed is not None else None
    items = definitions(body, [], names, notices=notices)
    if names is not None and names != {item['name'] for item in items}:
        raise InputError('unsupported_gemini_tool_mode', field='/body/toolConfig/functionCallingConfig/allowedFunctionNames')
    # 普通 Gemini Schema 沿现有适配的类型映射。显式 JSON Schema 本身就是 MCP 输入格式。
    originals = {entry['name']: entry['parametersJsonSchema'] for group in body.get('tools', [])
                 for entry in group.get('functionDeclarations', []) if isinstance(entry, dict) and isinstance(entry.get('name'), str)
                 and (names is None or entry['name'] in names) and entry.get('parametersJsonSchema')}
    return [{'name': item['name'], 'description': item['description'],
             'inputSchema': (originals[item['name']] if item['name'] in originals and '$ref' not in originals[item['name']]
                             else item['input_schema'])}
            for item in items]


def eager_token_budget() -> int:
    """按当前 V2 内核绑定的原厂执行体版本返回 Eager 工具预算上限。
    @return 1.5.20 返回 17,500；1.6.1 及以上返回 19,000。
    """
    # interactive 在模块顶层导入本模块，此处按调用期延迟导入以避免循环依赖。
    from . import interactive
    return EAGER_TOKEN_BUDGET if interactive.SOURCE_VERSION == '1.5.20' else EAGER_TOKEN_BUDGET_161


def _select_eager(registered, names) -> frozenset[str]:
    priorities = {name: index for index, name in enumerate(CORE_EAGER_TOOLS)}
    costs = []
    always_lazy = set()
    for item in registered:
        wire = item['name']
        original, _ = names[wire]
        schema = json.dumps(item['inputSchema'], ensure_ascii=False, separators=(',', ':'))
        raw_bytes = len(f"{wire}\n{item.get('description', '')}\n{schema}".encode())
        eager_cost = (raw_bytes + EAGER_OVERHEAD_BYTES + 2) // 3
        lazy_cost = (len(wire.encode()) + LAZY_OVERHEAD_BYTES + 2) // 3
        if original in ALWAYS_LAZY_TOOLS:
            always_lazy.add(wire)
        costs.append((original.startswith('mcp__'), priorities.get(original, len(priorities)), eager_cost, lazy_cost, wire))

    # 为所有工具预留名称占位，转为 eager 时只加计差额；强制 Lazy 占位符绝不转入 Eager。
    budget = eager_token_budget()
    used = sum(cost[3] for cost in costs)
    eager = set()
    for _, _, eager_cost, lazy_cost, wire in sorted(costs, key=lambda cost: cost[:3]):
        if wire in always_lazy:
            continue
        extra = eager_cost - lazy_cost
        if used + extra <= budget:
            eager.add(wire)
            used += extra
    return frozenset(eager)


def has_lazy_tools(tools) -> bool:
    """判断本轮是否有工具需要按需加载。@param tools 调用方 MCP 声明。@return 是否超出全量预加载预算。"""
    registered, names = mcp_declarations(tools, max_name_length=64 - len(MCP_PREFIX))
    return len(_select_eager(registered, names)) < len(names)


def monotonic_tool_delta(previous_tools, incoming_tools) -> list[dict] | None:
    """判定入站工具声明相对于既有工具声明是否满足严格单调增量（旧工具集 ⊆ 新工具集且旧 Schema 未变）。
    @param previous_tools 原工具声明列表。
    @param incoming_tools 本轮入站工具声明列表。
    @return 无变化返回 []，严格单调新增返回按入站顺序排列的新增工具列表；删除、修改、重名或空旧集扩容返回 None。
    """
    prev = previous_tools or []
    inc = incoming_tools or []
    if inc == prev:
        return []
    if not prev:
        return None
    prev_by_name = {}
    for item in prev:
        name = item.get('name') if isinstance(item, dict) else None
        if not isinstance(name, str) or name in prev_by_name:
            return None
        prev_by_name[name] = item
    inc_by_name = {}
    for item in inc:
        name = item.get('name') if isinstance(item, dict) else None
        if not isinstance(name, str) or name in inc_by_name:
            return None
        inc_by_name[name] = item
    if not (prev_by_name.keys() <= inc_by_name.keys()):
        return None
    for name, prev_def in prev_by_name.items():
        if not _same_json(inc_by_name[name], prev_def):
            return None
    return [item for item in inc if item['name'] not in prev_by_name]


def same_tool_definitions(first, second) -> bool:
    """按工具名集合与规范化 JSON 判定两份工具声明列表是否等价（忽略排列顺序）。
    @param first 第一份标准化工具声明列表。
    @param second 第二份标准化工具声明列表。
    @return 集合与全部 Schema 完全等价时返回 True。
    """
    left = first or []
    right = second or []
    if left == right:
        return True
    if len(left) != len(right):
        return False
    return monotonic_tool_delta(left, right) == []


def tool_reference_names(results) -> set[str]:
    """提取有序工具回包（或 Gemini functionResponse 列表）中全部 tool_reference 声明的工具名。
    @param results 工具回填项列表，每项可为 {'response': ...} 或直接的 response 字典。
    @return 引用到的去重工具名集合。
    """
    names = set()
    if not results:
        return names
    for item in results:
        resp = item.get('response') if isinstance(item, dict) and 'response' in item else item
        items = resp.get('result') if isinstance(resp, dict) else None
        if not isinstance(items, list):
            continue
        for block in items:
            if (isinstance(block, dict) and block.get('type') == 'tool_reference'
                    and isinstance(block.get('tool_name'), str) and block['tool_name']):
                names.add(block['tool_name'])
    return names


def _make_reference_entry(item, original, wrapped, *, eager):
    """构造单条 tool_reference 展开所需的元信息。@param item 原厂声明。@param original 原始工具名。
    @param wrapped 是否因同名 toolSummary 包装参数。@param eager 是否为首轮 Eager 工具。@return 元信息字典。
    """
    return {
        'wire': item['name'],
        'original': original,
        'wrapped': wrapped,
        'eager': eager,
        'description': item.get('description', ''),
        'inputSchema': item['inputSchema'],
    }


def build_tool_reference_lookup(frozen_tools, extra_tools=()):
    """基于首轮冻结工具集与热增工具集构造按原始工具名索引的展开查表（与 CallerTools wire 分配完全一致）。
    @param frozen_tools 首轮冻结工具列表。
    @param extra_tools 单调热增工具列表。
    @return original_name -> 展开元信息字典。
    """
    if not frozen_tools:
        return {}
    registered, names = mcp_declarations(frozen_tools, max_name_length=64 - len(MCP_PREFIX))
    eager = _select_eager(registered, names)
    lookup = {}
    for item in registered:
        wire = item['name']
        original, wrapped = names[wire]
        lookup[original] = _make_reference_entry(item, original, wrapped, eager=wire in eager)
    if extra_tools:
        extra_registered, extra_names = extend_mcp_declarations(
            names, extra_tools, max_name_length=64 - len(MCP_PREFIX),
        )
        for item in extra_registered:
            wire = item['name']
            original, wrapped = extra_names[wire]
            lookup[original] = _make_reference_entry(item, original, wrapped, eager=False)
    return lookup


def _format_tool_reference(info) -> str:
    """将单条已登记工具元信息格式化为供模型直接调用的 Schema 与调用指引文本。
    @param info 工具展开元信息字典。@return 清晰纯文本块。
    """
    wire = info['wire']
    original = info['original']
    header = f'Tool: {original}' if wire == original else f'Tool: {original} (wire ToolName: "{wire}")'
    if info['eager']:
        invoke = (
            f'Invoke via {MCP_PREFIX}{wire}(...) '
            f'or call_mcp_tool(ServerName="{SERVER}", ToolName="{wire}", Arguments={{...}}).'
        )
    else:
        invoke = (
            f'Invoke via call_mcp_tool(ServerName="{SERVER}", ToolName="{wire}", Arguments={{...}}). '
            f'You may also re-read its schema via read_resource(ServerName="{SERVER}", Uri="{RESOURCE_PREFIX}{wire}").'
        )
    lines = [header, invoke]
    if info['wrapped']:
        lines.append(
            'Note: This tool defines a "toolSummary" parameter; '
            'wrap all business parameters inside Arguments: {"arguments": {...}}.'
        )
    description = info.get('description')
    if isinstance(description, str) and description:
        lines.append(f'Description: {description}')
    schema_text = json.dumps(info['inputSchema'], ensure_ascii=False, separators=(',', ':'))
    lines.append(f'InputSchema: {schema_text}')
    return '\n'.join(lines)


def expand_response_tool_references(response, lookup):
    """展开单笔 tool_result 响应中的 tool_reference 块，非 tool_reference 响应原样返回。
    @param response 工具响应字典（如 {"result": [{"type": "tool_reference", "tool_name": "..."}]}）。
    @param lookup 按原始工具名索引的元信息查表。
    @return 展开后的新响应字典或原对象。
    """
    if not lookup or not isinstance(response, dict):
        return response
    items = response.get('result')
    if not isinstance(items, list) or not any(
            isinstance(block, dict) and block.get('type') == 'tool_reference'
            and isinstance(block.get('tool_name'), str)
            for block in items):
        return response
    sections = []
    expanded = False
    for block in items:
        if (isinstance(block, dict) and block.get('type') == 'tool_reference'
                and isinstance(block.get('tool_name'), str)):
            info = lookup.get(block['tool_name'])
            if info is not None:
                sections.append(_format_tool_reference(info))
                expanded = True
                continue
        elif isinstance(block, dict) and block.get('type') == 'text' and isinstance(block.get('text'), str):
            sections.append(block['text'])
            continue
        sections.append(json.dumps(block, ensure_ascii=False, separators=(',', ':')))
    if not expanded:
        return response
    # 使用纯文本 content 交付，避免二次 JSON 转义，且超过 10KB 时自然衔接 plan_steer 无损分片。
    out = {'content': '\n\n'.join(sections)}
    if response.get('is_error') is True:
        out['is_error'] = True
    return out


def expand_tool_references(results, caller):
    """对即将交付的有序工具回包列表按 CallerTools 白名单展开其中的 tool_reference 块。
    @param results 有序工具回填列表。
    @param caller 当前活进程的 CallerTools（含首轮冻结与热增白名单）。
    @return 仅浅拷贝受影响条目的结果列表；无命中时返回原列表。
    """
    if not results or caller is None:
        return results
    lookup_fn = getattr(caller, 'tool_reference_lookup', None)
    lookup = lookup_fn() if callable(lookup_fn) else None
    if not isinstance(lookup, dict) or not lookup:
        return results
    changed = False
    out = []
    for item in results:
        expanded = expand_response_tool_references(item.get('response'), lookup)
        if expanded is not item.get('response'):
            changed = True
            out.append({**item, 'response': expanded})
        else:
            out.append(item)
    return out if changed else results


def _canonicalize_json(value):
    if isinstance(value, dict):
        return {key: _canonicalize_json(item) for key, item in value.items()
                if not (key == 'caller' and item == {'type': 'direct'}
                        or key == 'cache_control' and isinstance(item, dict) and item.get('type') == 'ephemeral')}
    if isinstance(value, list):
        return [_canonicalize_json(item) for item in value]
    # 超出安全整数范围的浮点表示可能已被舍入，保留原类型。
    if isinstance(value, float) and abs(value) <= (1 << 53) - 1 and value.is_integer():
        return int(value)
    return value


def _same_json(first, second):
    # 使用 JSON 编码区分布尔和数字，保留字符串原值。
    return (json.dumps(_canonicalize_json(first), sort_keys=True, allow_nan=False)
            == json.dumps(_canonicalize_json(second), sort_keys=True, allow_nan=False))


def _match_arguments(actual, expected, *, either_side=False):
    """核对已声明调用的实参及补齐的字段。@param actual 实收参数。@param expected 原参数。
    @param either_side 两侧档案均可省略默认字段。@return 共有字段一致且符合补齐方向时为真。
    """
    def matches(left, right):
        if isinstance(left, dict) and isinstance(right, dict):
            # 默认值只能补齐一侧已有的参数集合，避免把互相缺失的业务键视为等价。
            if not (right.keys() <= left.keys() or either_side and left.keys() <= right.keys()):
                return False
            return all(matches(left[key], right[key]) for key in left.keys() & right.keys())
        if isinstance(left, list) and isinstance(right, list):
            return len(left) == len(right) and all(matches(a, b) for a, b in zip(left, right))
        return type(left) is type(right) and left == right

    return matches(_canonicalize_json(actual), _canonicalize_json(expected))


def _without_summary(args):
    # 同名业务字段已包在 arguments 里，只移除原厂写在 MCP 外层的摘要。
    return {key: value for key, value in args.items() if key != 'toolSummary'}


def _has_summary(args):
    wrapped = args.get('Arguments')
    return 'toolSummary' in args or isinstance(wrapped, dict) and 'toolSummary' in wrapped


def _public_call(native, names):
    name, args = native.get('name'), native.get('args')
    if not isinstance(name, str) or not isinstance(args, dict):
        raise InputError('agy_tui_native_tool_mismatch', diagnostic_code='native_tool_arguments')
    if name.startswith(MCP_PREFIX):
        tool = name[len(MCP_PREFIX):]
    elif name == 'call_mcp_tool' and args.get('ServerName') == SERVER:
        tool, arguments = args.get('ToolName'), args.get('Arguments')
        args = {} if arguments is None else arguments
    else:
        raise InputError('agy_tui_native_tool_mismatch', diagnostic_code='native_tool_declaration')
    if not isinstance(tool, str) or tool not in names or not isinstance(args, dict):
        raise InputError('agy_tui_native_tool_mismatch', diagnostic_code='native_tool_declaration')
    original, arguments = caller_arguments(names, tool, _without_summary(args))
    return {'name': original, 'args': arguments}


def is_internal_call(call):
    """识别不向调用方交付的原生工具。@param call 计划或转录中的工具。@return 是否为合法内置工具形态。"""
    return (isinstance(call, dict) and isinstance(call.get('name'), str) and call['name'] in INTERNAL_TOOLS
            and isinstance(call.get('args', {}), dict))


def _planned_call(call, names):
    if not isinstance(call, dict):
        raise InputError('agy_tui_native_tool_mismatch', diagnostic_code='native_tool_plan')
    if is_internal_call(call):
        return {'name': call['name'], 'args': call.get('args', {})}
    return _public_call(call, names)


def _native_call(raw):
    fields = _fields(raw)
    return {'id': _only(fields, 1).decode(), 'name': _only(fields, 2).decode(),
            'args': json.loads(_only(fields, 3))}


def _creation_inherit_mcp(blob, session, agent):
    fields = _fields(blob)
    if _only(fields, 6) != session.encode() or _only(_fields(_only(fields, 4)), 1) != agent.encode():
        return None
    # 1.5.20 在轨迹 10.18.4.3.1 冻结有效继承选项。改写 Agent 文件后恢复仍保留创会值。
    blob = _only(fields, 10)
    for number in (18, 4, 3):
        blob = _only(_fields(blob), number)
    flag = _fields(blob).get(1)
    return flag == [1] if flag in ([0], [1]) else None


def session_mcp_capability(home: Path, session: str, checkpoint: int, agent: str) -> bool | None:
    """读取旧会话的实际 MCP 能力。
    @param home 原检查点的私有 HOME。@param session 原生会话。@param checkpoint 已确认的末步。
    @param agent 固定原生 Agent 名称。@return 创会能力、旧档案中真实执行的证明或未知。
    """
    if not isinstance(session, str) or type(checkpoint) is not int or checkpoint < 0:
        return None
    try:
        if str(UUID(session)) != session:
            return None
        database = home / '.gemini/antigravity-cli/conversations' / (session + '.db')
        if not database.is_file() or database.resolve() != database:
            return None
        # 此处只读取已结束会话。库暂忙时保留原会话，避免拖住监督器调度锁。
        with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True, timeout=0)) as db:
            db.execute('BEGIN')
            if not db.execute('SELECT 1 FROM trajectory_meta WHERE cascade_id=?', (session,)).fetchone():
                return None
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='trajectory_metadata_blob'").fetchone():
                row = db.execute("SELECT data FROM trajectory_metadata_blob WHERE id='main' AND length(data)<=?",
                                 (FRAME_LIMIT,)).fetchone()
                if row and isinstance(row[0], bytes):
                    try:
                        capability = _creation_inherit_mcp(row[0], session, agent)
                    except (TypeError, ValueError):
                        capability = None
                    if capability is not None:
                        return capability
            # 早期档案也可以用已确认的真实执行证明能力。用户文案和计划中的工具名不构成证据。
            rows = db.execute("""SELECT metadata FROM steps
                WHERE idx<=? AND step_type=132 AND status=3 AND step_format=0 AND length(metadata)<=?
                AND (instr(metadata, ?) > 0 OR instr(metadata, ?) > 0)""",
                (checkpoint, FRAME_LIMIT, MCP_PREFIX.encode(), b'call_mcp_tool'))
            for (metadata,) in rows:
                try:
                    call = _native_call(_only(_fields(metadata), 4))
                except (TypeError, ValueError):
                    continue
                name, args = call['name'], call['args']
                if call['id'] and isinstance(args, dict) and (
                        name.startswith(MCP_PREFIX) and len(name) > len(MCP_PREFIX)
                        or name == 'call_mcp_tool' and args.get('ServerName') == SERVER
                        and isinstance(args.get('ToolName'), str) and args['ToolName']
                        and (args.get('Arguments') is None or isinstance(args['Arguments'], dict))):
                    return True
    except (OSError, sqlite3.Error, ValueError):
        pass
    return None


def _task_completion(database, session, step, following, transcript, timeout):
    if not database.is_file():
        return None
    if database.resolve() != database:
        return False
    # 同一读快照绑定模型计划和工具执行。转录的 GENERIC 行本身没有调用 ID。
    with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True, timeout=timeout)) as db:
        db.execute('BEGIN')
        row = db.execute("""SELECT step_payload FROM steps
            WHERE idx=? AND step_type=15 AND status=3 AND step_format=0 AND length(step_payload)<=?
            AND EXISTS (SELECT 1 FROM trajectory_meta WHERE cascade_id=?)""",
            (step, FRAME_LIMIT, session)).fetchone()
        if not row:
            return None
        planned = [_native_call(value) for value in _fields(_only(_fields(row[0]), 20)).get(7, [])]
        # 1.5.20 已向模型返回的执行结果包括 DONE、INVALID 和 ERROR。
        rows = db.execute("""SELECT metadata FROM steps
            WHERE idx>? AND idx<? AND step_type=132 AND status IN (3, 4, 7) AND step_format=0 AND length(metadata)<=?""",
            (step, following, FRAME_LIMIT))
        executed = [_native_call(_only(_fields(metadata), 4)) for (metadata,) in rows]
    if not all(is_internal_call(call) for call in transcript):
        # 同批 MCP 已单独绑定。内置工具可以排在 MCP 回包后执行，下一模型步出现时才核对。
        planned = [call for call in planned if is_internal_call(call)]
        executed = [call for call in executed if is_internal_call(call)]
        transcript = [call for call in transcript if is_internal_call(call)]
    expected = {call['id']: call for call in planned}
    actual = {call['id']: call for call in executed}
    listed = [{'name': call.get('name'), 'args': call.get('args', {})} for call in transcript]
    if (not expected or '' in expected or len(planned) != len(expected) or len(executed) != len(actual)
            or len(listed) != len(planned) or not (actual.keys() <= expected.keys())):
        return False
    for reported, target in zip(listed, planned):
        if (reported['name'] != target['name']
                or not isinstance(reported['args'], dict) or not isinstance(target['args'], dict)):
            return False
        # 内置工具在转录、计划与执行步骤间可能出现 toolSummary 或默认字段补齐，按 _bind() 同口径核对实参。
        reported_args = _without_summary(reported['args'])
        target_args = _without_summary(target['args'])
        if not _match_arguments(reported_args, target_args, either_side=True):
            return False
        done = actual.get(target['id'])
        if done is not None:
            if done['name'] != target['name'] or not isinstance(done['args'], dict):
                return False
            done_args = _without_summary(done['args'])
            if (not _match_arguments(done_args, target_args, either_side=True)
                    or not _match_arguments(reported_args, done_args, either_side=True)):
                return False
    return True if len(actual) == len(expected) else None


def _mailbox_step(db, session, params):
    """核对原生信箱的会话与轨迹。@param db 同一只读快照。@param session 原生会话。
    @param params MCP 信箱请求。@return 真实执行步号。
    """
    meta = params.get('_meta', {})
    if (meta.get('antigravity.google/conversation_id') != session
            or meta.get('antigravity.google/root_conversation_id') != session):
        raise InputError('agy_tui_native_tool_mismatch', diagnostic_code='native_tool_conversation')
    trajectory, sep, suffix = str(meta.get('progressToken', '')).rpartition(':')
    if not sep or not suffix.isascii() or not suffix.isdecimal() or len(suffix) > 9:
        raise InputError('agy_tui_native_tool_mismatch', diagnostic_code='native_tool_progress')
    if not db.execute('SELECT 1 FROM trajectory_meta WHERE cascade_id=? AND trajectory_id=?',
                      (session, trajectory)).fetchone():
        raise InputError('agy_tui_native_tool_mismatch', diagnostic_code='native_tool_trajectory')
    return int(suffix)


@dataclass(frozen=True)
class _LocalPlan:
    """同一原生读快照下，外部调用已确认作废的原始位置与其余执行状态。"""

    invalid: frozenset[int] = frozenset()
    rejected: bool = False
    validating: bool = False
    all_external_invalid: bool = False


def _plan_state(db, session, step, transcript, caller, planned):
    # 信箱可能已经属于纠正后的另一计划。执行条目必须落在相邻用户或模型步之前。
    following = db.execute('SELECT min(idx) FROM steps WHERE idx>? AND step_type IN (14,15)',
                           (step,)).fetchone()[0]
    rows = db.execute("""SELECT idx,status,step_format,CASE WHEN length(metadata)<=? THEN metadata END
        FROM steps WHERE idx>? AND (? IS NULL OR idx<?) AND step_type=132""",
        (FRAME_LIMIT, step, following, following)).fetchall()
    positions = {call['id']: index for index, call in enumerate(planned)}
    if not positions or '' in positions or len(positions) != len(planned):
        return _LocalPlan()
    # 转录可能先于原生校验。只等本服务器的错误包装名，同名真实业务声明仍按普通调用绑定。
    validating = set()
    if caller is not None and following is None and 'call_mcp_tool' not in caller.names:
        validating = {i for i, (call, reported) in enumerate(zip(planned, transcript))
                      if call['name'] == MCP_PREFIX + 'call_mcp_tool' and isinstance(reported, dict)
                      and reported.get('name') == call['name'] and _same_json(reported.get('args'), call['args'])}
    invalid, invalid_steps, seen = set(), set(), set()
    rejected = False
    for index, status, fmt, metadata in rows:
        if fmt != 0 or not isinstance(metadata, bytes):
            return _LocalPlan()
        receipt = _native_call(_only(_fields(metadata), 4))
        position = positions.get(receipt['id'])
        if position is None or position in seen:
            return _LocalPlan()
        seen.add(position)
        call = planned[position]
        if status != 8:
            validating.discard(position)
        if is_internal_call(call) or status not in (4, 7):
            continue
        # ERROR 可能发生在实际执行后。只有原生 INVALID 且三方内容一致，才有未执行证明。
        if status != 4 or not transcript or len(planned) != len(transcript):
            rejected = True
            continue
        report = transcript[position]
        if (not isinstance(report, dict) or not isinstance(report.get('args', {}), dict)
                or call['name'] != report.get('name') or not _same_json(call['args'], report.get('args', {}))
                or not _same_json(call, receipt)
                or not (call['name'].startswith(MCP_PREFIX)
                        or call['name'] == 'call_mcp_tool' and call['args'].get('ServerName') == SERVER)):
            rejected = True
            continue
        invalid.add(position)
        invalid_steps.add(index)
    # 作废范围由原生计划决定。转录单方面把未完成的外部调用改写成内置工具时，不能跳过该槽位。
    all_external_invalid = bool(invalid) and not rejected and all(
        i in invalid or is_internal_call(call) and is_internal_call(transcript[i])
        for i, call in enumerate(planned))
    if invalid and caller is not None:
        batch = caller.batch
        if (any(planned[i]['id'] in caller.used_ids for i in invalid)
                or batch and batch['step'] == step and (batch['bound'] or batch['results'] is not None)):
            raise InputError('agy_tui_native_tool_mismatch', diagnostic_code='native_tool_binding')
        for path in set(caller.folder.glob('call-*')) - caller.handled:
            index = _mailbox_step(db, session, json.loads(path.read_bytes()))
            # 纠正信箱可能早于下一步 SQLite 提交。当前及已确认作废的执行步不能再收到来信。
            if (index in invalid_steps or all_external_invalid
                    and index <= (following if following is not None else max(invalid_steps))):
                raise InputError('agy_tui_native_tool_mismatch', diagnostic_code='native_tool_binding')
    return _LocalPlan(frozenset(invalid), rejected, bool(validating), all_external_invalid)


def _local_plan(database, session, step, transcript, caller):
    if not database.is_file() or database.resolve() != database:
        return _LocalPlan()
    try:
        with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True, timeout=0)) as db:
            db.execute('BEGIN')
            row = db.execute("""SELECT step_payload FROM steps
                WHERE idx=? AND step_type=15 AND status=3 AND step_format=0 AND length(step_payload)<=?
                AND EXISTS (SELECT 1 FROM trajectory_meta WHERE cascade_id=?)""",
                (step, FRAME_LIMIT, session)).fetchone()
            if row:
                planned = [_native_call(value) for value in _fields(_only(_fields(row[0]), 20)).get(7, [])]
                return _plan_state(db, session, step, transcript, caller, planned)
    except InputError as error:
        if str(error) == 'agy_tui_native_tool_mismatch':
            raise
    except (OSError, sqlite3.Error, TypeError, ValueError):
        pass
    return _LocalPlan()


def locally_invalid_plan(home: Path, session: str, step: int, transcript: list[dict], caller) -> bool:
    """确认整批外部调用均已在原生本地作废。@param home 原生 HOME。@param session 原会话。
    @param step 模型步号。@param transcript 该步转录调用。@param caller 本轮信箱，核对历史时为空。
    @return 所有外部调用均有本步内归属明确的 INVALID 执行凭据。
    """
    database = home / '.gemini/antigravity-cli/conversations' / (session + '.db')
    return _local_plan(database, session, step, transcript, caller).all_external_invalid


def internal_tools_completed(home: Path, session: str, step: int, following: int, transcript: list[dict]) -> bool:
    """确认 CLI 已在同一会话完成中间工具步骤。
    @param home 原生 HOME。@param session 会话。@param step 工具计划。@param following 后续模型步骤。
    @param transcript 转录中的调用。@return 原生库证实同批调用已全部执行。
    """
    database = home / '.gemini/antigravity-cli/conversations' / (session + '.db')
    deadline = monotonic() + INTERNAL_TOOL_DB_TIMEOUT
    while (remaining := deadline - monotonic()) > 0:
        try:
            completed = _task_completion(database, session, step, following, transcript, remaining)
            if completed is not None:
                return completed
        except sqlite3.OperationalError as error:
            code = getattr(error, 'sqlite_errorcode', 0)
            if (code & 0xff) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                return False
        except (OSError, sqlite3.Error, TypeError, ValueError):
            return False
        # 转录与执行库分别写入。释放旧快照后再读取，两个写入次序都能核对。
        remaining = deadline - monotonic()
        if remaining > 0:
            sleep(min(.01, remaining))
    return False


class CallerTools:
    """保管单个 PTY 的 stdio 信箱、模型调用批次及真实执行步。
    @param folder 本会话根。@param tools 首轮冻结工具声明。@param extra_tools 恢复时预装的热增工具声明。
    @return 当前 PTY 的调用方工具绑定。
    """

    def __init__(self, folder, tools, *, extra_tools=()):
        """准备一次进程私有目录。@param folder 本会话根。@param tools 首轮冻结声明。@param extra_tools 可选热增声明。@return 无。"""
        self.temp = TemporaryDirectory(dir=folder, prefix='caller-')
        self.folder = Path(self.temp.name)
        # CLI 按拼接了服务名的完整名称检查 64 字符上限。
        registered, self.names = mcp_declarations(tools, max_name_length=64 - len(MCP_PREFIX))
        self.eager = _select_eager(registered, self.names)
        self.lazy = frozenset(self.names) - self.eager
        # 首轮 tools/list 永久冻结在 listed_names；configure 与 listed 就绪检查只遍历该集合，避免停放/重启等待热增工具超时。
        self.listed_names = frozenset(self.eager | self.lazy)
        self.can_add_tools = bool(self.lazy)
        self.extra_registered = []
        self._reference_lookup = {
            self.names[item['name']][0]: _make_reference_entry(
                item, self.names[item['name']][0], self.names[item['name']][1], eager=item['name'] in self.eager,
            )
            for item in registered
        }
        publish(self.folder / 'definitions.json', registered)
        if self.lazy:
            publish(self.folder / 'lazy.json', sorted(self.lazy))
        self.handled = set()
        self.used_ids = set()
        self.batch = None
        if extra_tools:
            self.add_tools(extra_tools)

    def tool_reference_lookup(self):
        """返回按原始工具名索引的只读展开查表。@return original_name -> 展开元信息字典。"""
        return self._reference_lookup

    def add_tools(self, new_tools):
        """在不改写冻结首轮 definitions.json 的前提下，原子热增可经 call_mcp_tool / read_resource 访问的工具白名单。
        @param new_tools 经单调增量校验的新增标准 MCP 声明列表。
        @return 本次新增的 wire 声明列表。
        """
        if not new_tools:
            return []
        if not self.can_add_tools:
            raise InputError('gemini_pending_results_mismatch')
        added_registered, added_names = extend_mcp_declarations(
            self.names, new_tools, max_name_length=64 - len(MCP_PREFIX),
        )
        if not added_registered:
            return []
        self.names.update(added_names)
        self.extra_registered.extend(added_registered)
        for item in added_registered:
            wire = item['name']
            original, wrapped = added_names[wire]
            self._reference_lookup[original] = _make_reference_entry(item, original, wrapped, eager=False)
        publish(self.folder / 'extra_definitions.json', self.extra_registered)
        return added_registered

    def configure(self, home, settings):
        """安装固定 stdio 服务并仅放行托管本地服务，内部白名单由私有脚本与监督器双层拦截。@param home 原生 HOME。@param settings 原权限设置。@return 无。"""
        config = home / '.gemini/config'
        config.mkdir(parents=True, exist_ok=True)
        # 客户端声明只进入 MCP 列表。可执行文件、脚本、参数和权限规则均由适配包生成；
        # mcp_config.json 仅写冻结的首轮 listed_names，配合服务级通配权限免审批放行经白名单核验的热增工具。
        server = {'command': sys.executable, 'args': ['-I', '-B', str(Path(tui_caller_stdio.__file__).resolve()), str(self.folder)],
                  'tools': {name: {'eager': name in self.eager} for name in self.listed_names}}
        publish(config / 'mcp_config.json', {'mcpServers': {SERVER: server}})
        settings['permissions'] = {'deny': [rule for rule in settings['permissions']['deny'] if rule != 'mcp(*)'],
                                   'allow': ['mcp(' + SERVER + '/*)']}

    def listed(self, home):
        """检查官方首轮工具列表已落入本轮缓存（绝不等待未进入 tools/list 的热增工具）。@param home 本轮 HOME。@return 是否已可提交输入。"""
        cached = home / '.gemini/antigravity-cli/mcp' / SERVER
        return (self.folder / 'listed').is_file() and all((cached / (name + '.json')).is_file() for name in self.listed_names)

    def live_call(self, raw):
        """读取生成中已落库的首调用。@param raw 原生工具字段。@return 经本轮声明核对的完整调用或空。"""
        try:
            call = _native_call(raw)
            if not call['id'] or call['id'] in self.used_ids or is_internal_call(call):
                return None
            public = _public_call(call, self.names)
            # 直连 MCP 的原生摘要可能尚未生成。只延后首帧，真实信箱已归属时照常交付业务参数。
            if call['name'].startswith(MCP_PREFIX) and 'toolSummary' not in call['args']:
                return None
            return {'id': call['id'], **public}
        except (TypeError, ValueError):
            # 生成态尚可继续更新，等到完成档案后再判定不完整字段。
            return None

    def observe(self, home, answer, *, diagnostic=None):
        """交叉核对当前模型步骤、执行步骤与 stdio 调用。@param home 会话 HOME。
        @param answer 已匹配本轮的转录步骤。@param diagnostic 本次尝试的受控诊断。
        @return 已有真实执行的完整模型调用批次或空。
        """
        if self.batch is None:
            database = home / '.gemini/antigravity-cli/conversations' / (answer['session'] + '.db')
            if not (set(self.folder.glob('call-*')) - self.handled):
                # 模型转录与执行库独立落盘。重新核对读档之后才完成的原生校验。
                calls = answer['native_calls']
                state = _local_plan(database, answer['session'], answer['step'], calls, self)
                if state.rejected:
                    raise InputError('agy_tui_native_tool_mismatch', diagnostic_code='native_tool_rejected_locally')
                if state.validating or state.all_external_invalid:
                    return None
                for i, call in enumerate(calls):
                    if i not in state.invalid:
                        _planned_call(call, self.names)
                return None
            if not database.is_file() or database.resolve() != database:
                return None
            self.batch = {'database': database, 'session': answer['session'], 'step': answer['step'],
                          'transcript': answer['native_calls'], 'plan': None, 'calls': [], 'bound': {},
                          'step_indices': {}, 'results': None}
        self._bind(diagnostic)
        if not self.batch or not self.batch['bound']:
            # 尚未公开和绑定时不冻结槽位。迟到的执行库可能已经把信箱归属到下一计划。
            self.batch = None
            return None
        # AGY 1.5.20 串行逐笔派发 MCP 调用。首个调用确认归属后立即交付整批计划副本，
        # 其余调用在 deliver() 收到前一笔回包后继续逐笔绑定，避免互等触发原厂 3 分钟超时。
        return list(self.batch['calls'])

    def native_turn_expired(self, home: Path, session: str | None, after_planner: int | None) -> bool:
        """只读检查原厂工具等待轮是否已提前结束或超时，防止向已失效步骤投递结果。
        @param home 原生 HOME。@param session 原生会话 ID 或空。@param after_planner 当前工具计划步号或空。
        @return 已观测到原厂推进至后续模型步或未回复工具步提前终结时为真。
        """
        if not isinstance(session, str) or type(after_planner) is not int or after_planner < 0:
            return False
        try:
            if str(UUID(session)) != session:
                return False
        except ValueError:
            return False
        database = home / '.gemini/antigravity-cli/conversations' / (session + '.db')
        try:
            if database.is_file() and database.resolve() == database:
                # 瞬时读锁异常静默忽略，避免写并发造成误判。
                with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True, timeout=0)) as db:
                    if db.execute(
                            'SELECT 1 FROM steps WHERE idx>? AND step_type=15 '
                            'AND EXISTS (SELECT 1 FROM trajectory_meta WHERE cascade_id=?) LIMIT 1',
                            (after_planner, session),
                    ).fetchone():
                        return True
                    batch = self.batch
                    if batch and db.execute(
                            'SELECT 1 FROM trajectory_meta WHERE cascade_id=?', (session,)).fetchone():
                        step_indices = batch.get('step_indices') or {}
                        for index, path in batch.get('bound', {}).items():
                            if path in self.handled:
                                continue
                            step_idx = step_indices.get(index)
                            if type(step_idx) is int and db.execute(
                                    'SELECT 1 FROM steps WHERE idx=? AND step_type=132 AND status IN (3, 4, 7)',
                                    (step_idx,),
                            ).fetchone():
                                return True
        except (OSError, sqlite3.Error, ValueError):
            pass
        transcript = home / '.gemini/antigravity-cli/brain' / session / '.system_generated/logs/transcript_full.jsonl'
        try:
            if (transcript.is_file() and not transcript.is_symlink()
                    and transcript.resolve().is_relative_to(home.resolve())):
                with transcript.open('rb') as stream:
                    for line in stream:
                        if not line.endswith(b'\n'):
                            break
                        row = json.loads(line)
                        if (isinstance(row, dict) and row.get('type') == 'PLANNER_RESPONSE'
                                and type(row.get('step_index')) is int and row['step_index'] > after_planner):
                            return True
        except (OSError, ValueError, TypeError):
            pass
        return False

    def _bind(self, diagnostic=None):
        batch = self.batch
        pending = set(self.folder.glob('call-*')) - self.handled - set(batch['bound'].values())
        if batch['plan'] is not None and not pending:
            return
        with closing(sqlite3.connect(batch['database'].as_uri() + '?mode=ro', uri=True, timeout=CALLER_DB_TIMEOUT)) as db:
            # 同一只读快照避免在原厂提交下一步的同时混用两个时间点的轨迹内容。
            db.execute('BEGIN')
            row = db.execute('SELECT step_payload FROM steps WHERE idx=? AND step_type=15 AND status=3 '
                             'AND step_format=0 AND length(step_payload)<=?', (batch['step'], FRAME_LIMIT)).fetchone()
            if not row:
                return
            planned = [_native_call(value) for value in _fields(_only(_fields(row[0]), 20)).get(7, [])]
            if batch['plan'] is None:
                state = _plan_state(db, batch['session'], batch['step'], batch['transcript'], self, planned)
                if state.rejected:
                    raise InputError('agy_tui_native_tool_mismatch', diagnostic_code='native_tool_rejected_locally')
                if state.validating or state.all_external_invalid:
                    # 纠正批次的信箱早于转录到达，交回下一次同轮读档，以新计划归属。
                    self.batch = None
                    return
                batch['invalid'] = state.invalid
            # 只在首次公开前移除有作废凭据的槽位。其余尚未发来的串行调用仍按完整顺序交付。
            valid = [(call, native) for i, (call, native) in enumerate(zip(planned, batch['transcript']))
                     if i not in batch['invalid']]
            checked = [(call, _planned_call(call, self.names), _planned_call(native, self.names), native)
                       for call, native in valid]
            external = [item for item in checked if not is_internal_call(item[0])]
            calls = [{'id': call['id'], **public} for call, public, _, _ in external]
            ids = {call['id'] for call in planned}
            if (not calls or len(ids) != len(planned) or '' in ids or ids & self.used_ids
                    or len(planned) != len(batch['transcript'])
                    or any(reported['name'] != public['name']
                           or (not _same_json(reported, public) if is_internal_call(call)
                               else not _match_arguments(reported['args'], public['args'], either_side=True))
                           for call, public, reported, _ in checked)
                    or batch['plan'] is not None and not _same_json(batch['plan'], planned)):
                raise InputError('agy_tui_native_tool_mismatch', diagnostic_code='native_tool_plan')
            if batch['plan'] is None:
                batch['plan'], batch['calls'] = planned, calls
                # 保留整个原始计划供停放恢复核对，公开索引只对应真实外部调用。
                batch['planner_sha256'] = hashlib.sha256(row[0]).hexdigest()
            # 执行步可能被内置工具或其他原生步骤隔开，计划 ID 才能稳定定位回调。
            planned_ids = {call['id']: index for index, (call, _, _, _) in enumerate(external)}
            for path in pending:
                params = json.loads(path.read_bytes())
                step = _mailbox_step(db, batch['session'], params)
                if step <= batch['step'] or db.execute(
                        'SELECT 1 FROM steps WHERE idx>? AND idx<? AND step_type IN (14,15) LIMIT 1',
                        (batch['step'], step)).fetchone():
                    raise InputError('agy_tui_native_tool_mismatch', diagnostic_code='native_tool_trajectory')
                receipt = db.execute('SELECT metadata FROM steps WHERE idx=? AND step_type=132 '
                                     'AND step_format=0 AND length(metadata)<=?', (step, FRAME_LIMIT)).fetchone()
                if not receipt:
                    continue
                actual = _native_call(_only(_fields(receipt[0]), 4))
                index = planned_ids.get(actual['id'])
                wire_name, wire_args = params.get('name'), params.get('arguments')
                wire_args = {} if wire_args is None else wire_args
                if index is None or index in batch['bound'] or wire_name not in self.names or not isinstance(wire_args, dict):
                    raise InputError('agy_tui_native_tool_mismatch', diagnostic_code='native_tool_binding')
                planned_call, public, reported, native_report = external[index]
                executed = _public_call(actual, self.names)
                name, args = caller_arguments(self.names, wire_name, _without_summary(wire_args))
                sources = [public['args'], reported['args'], executed['args'], args]
                if (name != public['name'] or executed['name'] != name
                        or any(not _match_arguments(left, right, either_side=True)
                               for i, left in enumerate(sources) for right in sources[i + 1:])):
                    raise InputError('agy_tui_native_tool_mismatch', diagnostic_code='native_tool_binding')
                if diagnostic is not None and (
                        any(_has_summary(item) for item in (planned_call['args'], actual['args'],
                                                            native_report['args'], wire_args))
                        or any(not _same_json(item, args) for item in sources[:-1])):
                    # 原始参数只用于本地比对，终态诊断只带是否发生过对齐。
                    diagnostic.facts['native_tool_arguments_aligned'] = True
                batch['calls'][index] = {'id': actual['id'], 'name': name, 'args': args}
                batch['bound'][index] = path
                batch.setdefault('step_indices', {})[index] = step

    @staticmethod
    def _validate_results(batch, results):
        if not isinstance(results, list) or len(results) != len(batch['calls']):
            raise InputError('gemini_pending_results_mismatch')
        for result, call in zip(results, batch['calls']):
            if (not isinstance(result, dict) or result.get('id') != call['id'] or result.get('name') != call['name']
                    or not isinstance(result.get('response'), dict)):
                raise InputError('gemini_pending_results_mismatch')

    def accept(self, results):
        """一次性接收原调用有序结果。@param results 原模型 ID/名称/结果列表。@return 无。"""
        batch = self.batch
        if not batch or batch['results'] is not None:
            raise InputError('gemini_pending_results_mismatch')
        self._validate_results(batch, results)
        batch['results'] = results

    def reset_results(self, results):
        """写前 steer 降级时恢复本批原始结果列表。@param results 原始有序结果列表。@return 无。"""
        batch = self.batch
        if not batch:
            raise InputError('gemini_pending_results_mismatch')
        self._validate_results(batch, results)
        batch['results'] = results

    def all_bound(self):
        """检查当前批次是否已绑定全部原生调用。@return 全部已绑定时为真。"""
        batch = self.batch
        return isinstance(batch, dict) and bool(batch.get('calls')) and len(batch['bound']) == len(batch['calls'])

    def has_handled_any(self, indices):
        """检查给定索引集合中是否已有调用发布过 MCP 回包。@param indices 调用下标集合。@return 任一已发布时为真。"""
        batch = self.batch
        if not isinstance(batch, dict) or not indices:
            return False
        bound = batch.get('bound', {})
        return any(index in bound and bound[index] in self.handled for index in indices)

    def deliver(self, *, hold_last=False):
        """按匹配的 stdio 请求逐笔交付已签收结果。
        @param hold_last 为真时在全批绑齐后暂扣尚未发布的末笔回包，供写前 steer 保持原厂阻塞在 MCP 等待态。
        @return 本批是否已完全交付。
        """
        batch = self.batch
        if len(batch['bound']) < len(batch['calls']):
            self._bind()
        # 单次 _bind() 后基于同一份 bound 快照决定发布：全批已绑齐且要求暂扣时立刻停止，
        # 避免并行批次或末笔串行调用在 steer 之前被提前写盘放行原厂。
        if hold_last and len(batch['bound']) == len(batch['calls']):
            return False
        for index, path in batch['bound'].items():
            if path in self.handled:
                continue
            result = batch['results'][index]
            blocks, pure, is_error = mcp_reply_blocks(result)
            reply = {'content': [{'type': 'text', 'text': block} for block in blocks], 'isError': is_error}
            if pure and not result.get('_steered_placeholder'):
                reply['structuredContent'] = result['response']
            publish(self.folder / ('reply-' + path.name[5:]), reply)
            self.handled.add(path)
        if hold_last:
            return False
        # 信箱写入只代表入队。全部原 JSON-RPC 响应已经从 stdio 刷出时才通知宿主完成回填。
        if (len(batch['bound']) == len(batch['calls'])
                and all((self.folder / ('sent-' + path.name[5:])).is_file() for path in batch['bound'].values())):
            self.used_ids.update(call['id'] for call in batch['calls'])
            self.batch = None
            return True
        return False

    def close(self):
        """清除本进程的工具信箱和待交付结果。@return 无。"""
        self.temp.cleanup()
