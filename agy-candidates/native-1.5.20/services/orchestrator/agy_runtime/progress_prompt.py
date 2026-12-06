"""组装账号进度提示与用户提醒。"""
from .contract import InputError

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


def project_progress(system, contents, index, mode):
    """确定系统段和提醒落点。@param system 转换后的客户端系统词。@param contents 原历史。
    @param index 客户端系统词的提醒位置。@param mode 冻结进度模式。
    @return 系统词、发送历史、提醒下标和实际应用模式。
    """
    submitted, reminder, applied = system, '', 'off'
    if index is not None:
        if not system or index >= len(contents) or not _user_parts(contents[index]):
            raise InputError('invalid_system_reminder_target')
        reminder = system
        submitted = REMINDER_CONTEXT
        if mode in (None, 'system'):
            submitted, applied = REMINDER_SYSTEM_INSTRUCTION, 'system'
    elif mode == 'system' and system.strip():
        # 空自定义段交给内核组装原生默认指令，保留动态身份和工作区信息。
        submitted, applied = f'{system}\n\n{PROGRESS_INSTRUCTION}', 'system'

    if mode == 'user_reminder':
        if index is None:
            index = _first_user_message(contents)
        if index is not None:
            reminder = f'{reminder}\n\n{PROGRESS_INSTRUCTION}' if reminder else PROGRESS_INSTRUCTION
            applied = mode
    if index is None:
        return submitted, contents, None, applied

    message = contents[index]
    projected = list(contents)
    # 用户历史保留原字段和顺序。只在发送副本添加受信提醒。
    projected[index] = {**message, 'parts': [*message['parts'],
        {'text': f'<system-reminder>\n{reminder}\n</system-reminder>'}]}
    return submitted, projected, index, applied
