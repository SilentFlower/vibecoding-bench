"""按冻结账号策略转换独立系统文本，原始Gemini正文保持可追溯。"""
import hashlib
import json
from functools import lru_cache
from pathlib import Path

from .contract import InputError
from .progress_prompt import PROGRESS_MODES, REMINDER_SYSTEM_INSTRUCTION, project_prompts

RULE_VERSION = 'new-api-homoglyph-v1'
RULE_FILE = Path('/opt/v3/python/agy_runtime/resources/system-prompt-homoglyph-v1.json')
RULE_SHA256 = '5f54c46b6971a51d6199d208afecaa262e792a8a28524c4db48a9bb859106a5f'
POLICY_SOURCE = 'cortex_custom_system'
USER_REMINDER_SOURCE = 'cortex_user_reminder'
NATIVE_DEFAULT_SOURCE = 'cortex_native_default'


def default_policy() -> dict:
    """构造历史请求的关闭策略。@return 独立的版本化策略。"""
    return {'schema_version': 1, 'enabled': False, 'rule_version': RULE_VERSION}


def decode_policy(value) -> dict:
    """严格校验受信策略快照。@param value 私有策略对象。@return 独立快照。"""
    required = {'schema_version', 'enabled', 'rule_version'}
    allowed = required | {'progress_prompt', 'subagent_prompt', 'user_reminder_index', 'use_native_defaults'}
    if not isinstance(value, dict) or not required <= value.keys() <= allowed:
        raise InputError('invalid_system_prompt_policy')
    if type(value['schema_version']) is not int or value['schema_version'] != 1 or type(value['enabled']) is not bool:
        raise InputError('invalid_system_prompt_policy')
    if value['rule_version'] != RULE_VERSION:
        raise InputError('unsupported_system_prompt_rule')
    if 'use_native_defaults' in value and (
        value['use_native_defaults'] is not True or 'user_reminder_index' in value
    ):
        raise InputError('invalid_system_prompt_policy')
    if any(key in value and value[key] not in PROGRESS_MODES for key in ('progress_prompt', 'subagent_prompt')):
        raise InputError('invalid_system_prompt_policy')
    if 'user_reminder_index' in value:
        index = value['user_reminder_index']
        if type(index) is not int or index < 0:
            raise InputError('invalid_system_prompt_policy')
    return dict(value)


@lru_cache(maxsize=1)
def _rule() -> tuple[dict, str]:
    """读取已随镜像核验的单一字符表。@return 固定映射与资源摘要。"""
    # 交互候选只登记 Python 源码，复用只读账号镜像中的冻结规则。
    try:
        raw = RULE_FILE.read_bytes()
    except OSError:
        raise InputError('invalid_system_prompt_rule') from None
    digest = hashlib.sha256(raw).hexdigest()
    if digest != RULE_SHA256:
        raise InputError('invalid_system_prompt_rule')
    value = json.loads(raw)
    mapping = value.get('mapping')
    if value.get('schema_version') != 1 or value.get('rule_version') != RULE_VERSION or not isinstance(mapping, dict) or len(mapping) != 26:
        raise InputError('invalid_system_prompt_rule')
    if any(len(key) != 1 or not key.isascii() or not key.isalpha() or not isinstance(target, str) or len(target) != 1 or target.isascii() or target in mapping for key, target in mapping.items()):
        raise InputError('invalid_system_prompt_rule')
    return mapping, digest


def transform_system(system: str, policy: dict) -> tuple[str, dict]:
    """只转换已解码的系统文本，记录处理事实。@param system 原系统文本。@param policy 冻结策略。@return 提交文本及脱敏回执。"""
    policy = decode_policy(policy)
    mapping, digest = _rule()
    replaced = sum(character in mapping for character in system) if policy['enabled'] else 0
    # 目标字符不再属于源键，所以外部已转换的文本再次经过也保持幂等。
    submitted = system.translate(str.maketrans(mapping)) if replaced else system
    report = {**policy, 'rule_sha256': digest, 'source': POLICY_SOURCE, 'changed': replaced > 0,
        'replaced_codepoints': replaced, 'system_codepoints': len(system)}
    report.pop('user_reminder_index', None)
    return submitted, report


def prepare_system(system: str, contents, policy: dict) -> tuple[str, list, dict, int | None]:
    """构造原生系统段与用户提醒。@param system 原系统文本。@param contents 客户端历史。
    @param policy 冻结策略。@return 原生系统段、原生历史、回执及提醒下标。
    """
    if not isinstance(contents, list) or not contents:
        raise InputError('invalid_gemini_contents')
    submitted, report = transform_system(system, policy)
    if policy.get('use_native_defaults'):
        if system:
            raise InputError('invalid_system_prompt_policy')
        report['source'] = NATIVE_DEFAULT_SOURCE
    index = policy.get('user_reminder_index')
    submitted, projected, reminder_index, progress, subagent = project_prompts(
        submitted, contents, index, policy.get('progress_prompt'), policy.get('subagent_prompt'))
    if index is not None:
        report['source'] = USER_REMINDER_SOURCE
    if 'progress_prompt' in policy:
        report['progress_prompt_applied'] = progress
    if 'subagent_prompt' in policy:
        report['subagent_prompt_applied'] = subagent
    return submitted, projected, report, reminder_index
