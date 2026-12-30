"""保存交互监督器的有界输入诊断。"""
import re

from runtime_files import atomic_json

from .contract import InputError
from .credentials import read_private
from .gemini_contract import validate_safety_settings


ATTEMPT_ID = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}')
# 数组下标来自受私有协议 64 MiB 上限约束的请求。
INDEX = r'(?:0|[1-9][0-9]{0,7})'
STANDARD_FIELD = re.compile(
    r'/body(?:/cachedContent|/labels|/safetySettings'
    r'|/generationConfig(?:/(?:maxOutputTokens|responseModalities|candidateCount|responseMimeType|stopSequences'
    r'|temperature|topP|topK|thinkingConfig|responseSchema|responseJsonSchema|seed|presencePenalty|frequencyPenalty'
    r'|responseLogprobs|logprobs|mediaResolution))?'
    rf'|/contents(?:/{INDEX}(?:/role|/parts(?:/{INDEX}(?:/(?:text|thought|(?:inlineData|inline_data)(?:/(?:mimeType|mime_type|data))?|fileData|functionCall'
    rf'|functionResponse(?:/parts(?:/{INDEX}/(?:inlineData|inline_data)(?:/(?:mimeType|mime_type|data))?)?|/response/result/{INDEX}/source(?:/(?:data|media_type))?)?|thoughtSignature|executableCode|codeExecutionResult|videoMetadata))?)?)?)?'
    rf'|/systemInstruction(?:/role|/parts(?:/{INDEX}(?:/text)?)?)?'
    rf'|/tools(?:/{INDEX}(?:/functionDeclarations(?:/{INDEX}(?:/(?:name|description|behavior|parameters|parametersJsonSchema))?)?)?)?'
    r'|/toolConfig(?:/functionCallingConfig(?:/(?:mode|allowedFunctionNames))?)?)?')

CODE_FIELDS = {
    'agy_max_output_tokens_unsupported': '/body/generationConfig/maxOutputTokens',
    'agy_tui_caller_tools_unsupported': '/body/tools',
    'agy_tui_external_history_unsupported': '/body/contents',
    'agy_tui_history_cancelled': '/body/contents',
    'agy_tui_history_mismatch': '/body/contents',
    'agy_tui_history_unverified': '/body/contents',
    'agy_tui_visible_history_required': '/body/contents',
    'agy_tui_input_unsupported': '/body',
    'invalid_history_tool_record': '/body/contents',
    'invalid_history_tool_parts': '/body/contents',
    'agy_tui_history_reader_required': '/body/toolConfig/functionCallingConfig',
    'agy_tui_operation_unsupported': None,
    'agy_tui_projection_invalid': None,
    'agy_tui_session_busy': None,
    'agy_tui_session_invalid': None,
    'agy_tui_session_uncertain': None,
    'agy_tui_text_timeout_replay': None,
    'agy_tui_start_failed': None,
    'agy_tui_system_prompt_session_changed': '/body/systemInstruction',
    'agy_tui_system_prompt_unsupported': '/body/systemInstruction',
    'agy_tui_system_reminder_history_mismatch': '/body/contents',
    'agy_tui_tool_system_prompt_changed': '/body/systemInstruction',
    'conflicting_function_schema': '/body/tools',
    'credential_binding_mismatch': None,
    'gemini_pending_results_mismatch': '/body/tools',
    'invalid_access_snapshot': None,
    'invalid_auto_compact_override': None,
    'invalid_caller_identity': None,
    'invalid_capture_policy': None,
    'invalid_function_declarations': '/body/tools',
    'invalid_gemini_media': '/body/contents',
    'invalid_gemini_png': '/body/contents',
    'unsupported_gemini_media_type': '/body/contents',
    'pdf_conversion_limit': '/body/contents',
    'media_too_large': '/body/contents',
    'agy_pdf_renderer_unavailable': None,
    'invalid_gemini_contents': '/body/contents',
    'invalid_gemini_object': '/body',
    'invalid_gemini_safety_settings': '/body/safetySettings',
    'invalid_gemini_tools': '/body/tools',
    'invalid_media_policy': None,
    'invalid_model_or_body': None,
    'invalid_request_deadline': None,
    'invalid_safety_policy': None,
    'invalid_schema_properties': '/body/tools',
    'invalid_submission': None,
    'invalid_supervisor_input': None,
    'invalid_system_parts': '/body/systemInstruction/parts',
    'invalid_system_prompt_policy': None,
    'invalid_system_prompt_rule': None,
    'invalid_system_reminder_target': '/body/contents',
    'invalid_text': None,
    'invalid_tool_name': '/body/tools',
    'invalid_tool_schema': '/body/tools',
    'request_already_registered': None,
    'reserved_tool_summary': '/body/tools',
    'stale_credential_generation': None,
    'tool_continuation_identity': None,
    'unsupported_gemini_field': '/body',
    'unsupported_gemini_safety_settings': '/body/safetySettings',
    'unsupported_gemini_tool_mode': '/body/toolConfig/functionCallingConfig',
    'unsupported_system_prompt_rule': None,
    'unsupported_system_role': '/body/systemInstruction/role',
    'unsupported_tool_schema': '/body/tools',
}
RECENT_LIMIT = 16


def _safe_row(row):
    request_id, code, field = (row.get(key) for key in ('request_id', 'code', 'field'))
    if not isinstance(request_id, str) or not ATTEMPT_ID.fullmatch(request_id):
        return None
    if not isinstance(code, str) or code not in CODE_FIELDS:
        return None
    if not isinstance(field, str) or not STANDARD_FIELD.fullmatch(field):
        field = CODE_FIELDS[code]
    return {'request_id': request_id, 'code': code, 'field': field}


def public_fields(error):
    """提取可随拒绝事件发送的标准字段和分类。@param error 当前输入错误。@return 公开字段字典。"""
    if not isinstance(error, InputError):
        return {}
    if str(error) == 'agy_tui_session_uncertain' and error.diagnostic_code == 'agy_tui_text_timeout_replay':
        # 原拒绝码继续供旧网关投影 409。新网关凭可选字段选择同会话提示。
        return {'tui_text_timeout_replay': True}
    if ((str(error) == 'gemini_pending_results_mismatch'
            and error.diagnostic_code == 'agy_tui_history_unavailable')
            or (str(error) in ('agy_tui_session_busy', 'agy_tui_session_uncertain')
                and error.diagnostic_code == 'agy_tui_distinct_text_history')):
        return {'tui_history_fork_allowed': True}
    if not isinstance(error.field, str) or not STANDARD_FIELD.fullmatch(error.field):
        return {}
    code = error.diagnostic_code or str(error).partition(':')[0]
    if code not in CODE_FIELDS:
        return {}
    return {'input_field': error.field, 'input_code': code}


def record(path, request_id, error):
    """原子保存最新的受控拒绝。@param path 私有诊断文件。@param request_id 网关尝试 ID。@param error 本地错误。@return 无。"""
    code, field = 'invalid_supervisor_input', None
    if isinstance(error, InputError):
        code = error.diagnostic_code or str(error).partition(':')[0]
        if code not in CODE_FIELDS:
            code = 'invalid_supervisor_input'
        field = error.field
    latest = _safe_row({'request_id': request_id, 'code': code, 'field': field})
    _append(path, latest, _safe_row)


def safety_policy(requested):
    """生成原厂默认过滤的受控策略回执。@param requested 已验证的客户端阈值。@return 可诊断字段。"""
    return {'field': 'safetySettings', 'requested': requested, 'policy': 'native_default',
            'effective': 'native_default', 'custom_thresholds_applied': False}


def _safe_policy_row(row):
    identifier, requested = row.get('request_id'), row.get('requested')
    if not isinstance(identifier, str) or not ATTEMPT_ID.fullmatch(identifier) or not requested:
        return None
    try:
        validate_safety_settings(requested)
    except InputError:
        return None
    return {'request_id': identifier, **safety_policy(requested)}


def record_safety_policy(path, request_id, requested):
    """保存实际模型响应对应的安全策略。@param path 私有诊断文件。@param request_id 网关尝试 ID。@param requested 客户端阈值。@return 无。"""
    latest = _safe_policy_row({'request_id': request_id, 'requested': requested})
    _append(path, latest, _safe_policy_row)


def _append(path, latest, sanitize):
    if latest is None:
        return
    try:
        previous = read_private(path)
    except (OSError, ValueError):
        previous = {}
    records = previous.get('recent')
    recent = []
    if previous.get('schema_version') == 1 and isinstance(records, list):
        for row in records[-RECENT_LIMIT:]:
            if isinstance(row, dict):
                safe = sanitize(row)
                if safe and safe['request_id'] != latest['request_id']:
                    recent.append(safe)
    atomic_json(path, {'schema_version': 1, 'recent': [*recent[-(RECENT_LIMIT - 1):], latest]})
