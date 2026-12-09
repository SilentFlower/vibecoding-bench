"""组装账号附加提示与用户提醒。"""
from .contract import InputError
from .subagent_prompt import SUBAGENT_INSTRUCTION

PROGRESS_MODES = ('off', 'system', 'user_reminder')
REMINDER_CONTEXT = "Use the provided context to answer the user's request."
PROGRESS_INSTRUCTION = (
    "When working on multi-step tasks or calling tools, briefly share your progress and explain what you are doing and why. "
    "For strict-format requests such as JSON-only output, or auxiliary tasks such as compaction, summaries, titles, and classification, "
    "return only the requested output."
)
REMINDER_SYSTEM_INSTRUCTION = f'{REMINDER_CONTEXT} {PROGRESS_INSTRUCTION}'


def _user_parts(message):
    if not isinstance(message, dict) or message.get('role', 'user') != 'user':
        return None
    parts = message.get('parts')
    if not isinstance(parts, list) or not parts or any(
        not isinstance(part, dict) or 'functionResponse' in part for part in parts
    ):
        return None
    return parts


def _first_user_message(contents):
    for index, message in enumerate(contents):
        for part in _user_parts(message) or ():
            text = part.get('text')
            if isinstance(text, str) and text.strip():
                return index
            if any(isinstance(part.get(key), dict) for key in ('inlineData', 'inline_data', 'fileData', 'file_data')):
                return index
    return None


def project_prompts(system, contents, index, progress, subagent):
    """组装账号提示落点。@param system 转换后的客户端系统词。@param contents 原历史。
    @param index 客户端系统词的提醒位置。@param progress 冻结进度模式。@param subagent 冻结子代理模式。
    @return 系统词、发送历史、提醒下标和两项实际落点。
    """
    submitted, reminder, applied = system, [], ['off', 'off']
    if index is not None:
        if not system or index >= len(contents) or not _user_parts(contents[index]):
            raise InputError('invalid_system_reminder_target')
        reminder.append(system)
        submitted = REMINDER_CONTEXT
        if progress in (None, 'system'):
            # 保留旧检查点中上下文和进度指令的原始分隔。
            submitted = REMINDER_SYSTEM_INSTRUCTION
            progress, applied[0] = 'off', 'system'
    elif 'user_reminder' in (progress, subagent):
        index = _first_user_message(contents)

    for slot, (mode, instruction) in enumerate(((progress, PROGRESS_INSTRUCTION), (subagent, SUBAGENT_INSTRUCTION))):
        if mode == 'system' and submitted.strip():
            # 空系统段交给内核生成原生默认指令。
            submitted = f'{submitted}\n\n{instruction}'
            applied[slot] = mode
        elif mode == 'user_reminder' and index is not None:
            reminder.append(instruction)
            applied[slot] = mode
    if index is None:
        return submitted, contents, None, *applied

    message = contents[index]
    projected = list(contents)
    text = '\n\n'.join(reminder)
    # 用户历史保留原字段和顺序。只在发送副本添加受信提醒。
    projected[index] = {**message, 'parts': [*message['parts'],
        {'text': f'<system-reminder>\n{text}\n</system-reminder>'}]}
    return submitted, projected, index, *applied
