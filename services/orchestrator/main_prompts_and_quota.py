"""CLI 版本/Effort 选择、自然主题 Prompt 生成、运行窗口与额度格式化辅助模块。"""
from __future__ import annotations

from account_runtime import AccountRuntime
from account_runtime import V3_DEFAULT_TIMEZONE
from collections import deque
from datetime import datetime
from datetime import timezone
from fastapi import HTTPException
from pathlib import Path
from run_windows import normalize_run_window
from topic_library import decode_followups
from topic_library import encode_followups
from typing import Literal
from typing import Optional
from typing import Sequence
from zoneinfo import ZoneInfo
from zoneinfo import ZoneInfoNotFoundError
import hashlib
import json
import random
import re
import sqlite3
import uuid
from main_runtime_bridge import main_module as _m


def _ensure_run_claude_code_version(run: dict) -> str:
    """
    确保历史 run 在继续对话前拥有稳定的 Claude Code 版本快照。

    :param run: `runs` 表行字典
    :return: 已存在或刚补写的版本快照
    """
    version = _m()._normalize_claude_code_version(
        run.get("claude_code_version"),
        "run.claude_code_version",
    )
    if version:
        return version

    recorded_version = None
    if _m().account_runtime and run.get('environment_id') and run.get('execution_source'):
        connection = _m().get_db()
        try:
            environment = connection.execute('SELECT * FROM account_environments WHERE environment_id=? AND account_id=?',
                (run['environment_id'], run['account_id'])).fetchone()
        finally:
            connection.close()
        if environment:
            root = _m().account_runtime._root(dict(environment)) / 'runtime'
            source = run['execution_source']
            for path in (root / 'execution.json', root / 'executions' / (hashlib.sha256(source.encode()).hexdigest() + '.json')):
                if not path.is_file() or path.is_symlink():
                    continue
                proof = json.loads(path.read_text())
                if (proof.get('source') == source and proof.get('generation') == run.get('environment_generation')
                        and proof.get('container_id') == environment['container_id']):
                    recorded_version = _m()._normalize_claude_code_version(proof.get('version'), 'execution.claude_code_version')
                    if recorded_version:
                        break
    with _m()._db_lock:
        conn = _m().get_db()
        try:
            with conn:
                row = conn.execute(
                    "SELECT claude_code_version, claude_code_version_source, account_id FROM runs WHERE id=?",
                    (run["id"],),
                ).fetchone()
                if not row:
                    raise ValueError(f"运行 {run['id']} 不存在")
                version = _m()._normalize_claude_code_version(
                    row["claude_code_version"],
                    "run.claude_code_version",
                )
                if not version:
                    # 历史行没有快照时只补写一次，避免后续页面配置变化再次影响该会话。
                    account = conn.execute("SELECT * FROM accounts WHERE id=?", (row["account_id"],)).fetchone()
                    if recorded_version:
                        version, source = recorded_version, 'legacy-execution'
                    else:
                        version, source = _m()._resolve_account_cli_version(dict(account) if account else {})
                        source = "legacy-" + source
                    conn.execute(
                        "UPDATE runs SET claude_code_version=?, claude_code_version_source=? "
                        "WHERE id=? AND (claude_code_version IS NULL OR trim(claude_code_version)='')",
                        (version, source, run["id"]),
                    )
                    run["claude_code_version_source"] = source
                else:
                    run["claude_code_version_source"] = row["claude_code_version_source"]
        finally:
            conn.close()
    run["claude_code_version"] = version
    return version


def _resolve_run_claude_effort_level(value: Optional[str]) -> str:
    """
    解析 run 已保存的思考预算，兼容缺少快照的旧内部调用。

    :param value: run 或调度 payload 中的思考预算快照
    :return: 规范化后的快照；空值时返回 `.env` 默认预算
    """
    return (
        _m()._normalize_claude_effort_level(value, "run.claude_effort_level")
        or _m().CLAUDE_CODE_EFFORT_LEVEL
    )


def _ensure_run_claude_effort_level(run: dict) -> str:
    """
    确保历史 run 在继续对话前拥有稳定的思考预算快照。

    :param run: `runs` 表行字典
    :return: 已存在或刚补写的思考预算快照
    """
    effort_level = _m()._normalize_claude_effort_level(
        run.get("claude_effort_level"),
        "run.claude_effort_level",
    )
    if effort_level:
        return effort_level

    fallback_effort_level = _m().CLAUDE_CODE_EFFORT_LEVEL
    with _m()._db_lock:
        conn = _m().get_db()
        try:
            with conn:
                row = conn.execute(
                    "SELECT claude_effort_level FROM runs WHERE id=?",
                    (run["id"],),
                ).fetchone()
                if not row:
                    raise ValueError(f"运行 {run['id']} 不存在")
                effort_level = _m()._normalize_claude_effort_level(
                    row["claude_effort_level"],
                    "run.claude_effort_level",
                )
                if not effort_level:
                    # 旧版继续会话固定使用 .env；历史行因此只按该值补写一次。
                    effort_level = fallback_effort_level
                    conn.execute(
                        "UPDATE runs SET claude_effort_level=? "
                        "WHERE id=? AND claude_effort_level IS NULL",
                        (effort_level, run["id"]),
                    )
        finally:
            conn.close()
    run["claude_effort_level"] = effort_level
    return effort_level


def save_runtime_claude_code_version_setting(value: Optional[str]) -> Optional[str]:
    """
    保存或清除 WebUI Claude Code 版本覆盖值。

    :param value: 用户提交的版本号；空值表示清除覆盖并回退到 `.env`
    :return: 保存后的版本号；清除覆盖时返回 None
    """
    try:
        version = _m()._normalize_claude_code_version(value, "claude_code_version")
    except ValueError as e:
        raise HTTPException(400, str(e))

    with _m()._db_lock:
        conn = _m().get_db()
        try:
            with conn:
                if version is None:
                    conn.execute(
                        "DELETE FROM app_settings WHERE key=?",
                        (_m()._RUNTIME_CLAUDE_CODE_VERSION_SETTING_KEY,),
                    )
                    return None
                conn.execute(
                    "INSERT INTO app_settings(key, value, updated_at) VALUES(?,?,julianday('now')) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=julianday('now')",
                    (_m()._RUNTIME_CLAUDE_CODE_VERSION_SETTING_KEY, version),
                )
                return version
        finally:
            conn.close()


TopicPromptMode = Literal["natural", "canonical"]
CapturePermissionMode = Literal[
    "manual",
    "acceptEdits",
    "plan",
    "auto",
    "dontAsk",
    "bypassPermissions",
]
_CAPTURE_PERMISSION_MODES = (
    "manual",
    "acceptEdits",
    "plan",
    "auto",
    "dontAsk",
    "bypassPermissions",
)


def _resolve_capture_permission_mode(value: Optional[str]) -> str:
    """
    解析抓包 run 保存的权限模式，兼容没有该快照的历史记录。

    :param value: API、调度 payload 或 runs 行中的权限模式
    :return: Claude Code CLI 支持的规范权限模式
    """
    mode = value.strip() if isinstance(value, str) else ""
    if not mode:
        return "bypassPermissions"
    if mode not in _m()._CAPTURE_PERMISSION_MODES:
        raise ValueError(
            "capture permission mode 无效：只允许 manual, acceptEdits, plan, "
            "auto, dontAsk, bypassPermissions"
        )
    return mode

_NATURAL_TOPIC_PROMPT_CANDIDATE_COUNT = 12
_NATURAL_TOPIC_PROMPT_HISTORY_LIMIT = 64
_NATURAL_TOPIC_PROMPT_NGRAM_SIZE = 4

_NATURAL_TOPIC_PROMPT_STYLE_KEYWORDS = (
    ("data_ai", ("AI Applications", "AI Agents", "Data Visualization", "Data Operations", "Dashboard")),
    ("engineering", ("Writing and Document Workbenches", "Rule-Based Workflow Workbenches")),
    ("creative", ("Games", "Content Creation", "Education", "Creative", "Creativity")),
    (
        "product",
        ("Web", "Browser Extensions", "Collaboration", "Business", "Industry", "Team Knowledge", "Community", "Recordkeeping"),
    ),
    (
        "engineering",
        ("Command-Line", "Automation", "Developer Tools", "Hardware", "Edge", "Security", "Operations"),
    ),
)

_NATURAL_TOPIC_PROMPT_STYLE_OPENERS = {
    "engineering": (
        "I want to build {title}, a tool in the {category} category.",
        "Please implement {title} as a {category} project.",
        "I need a practical {category} project called {title}.",
        "Start with a usable version of {title} for the {category} space.",
    ),
    "product": (
        "I want to turn a {category} idea into a product called {title}.",
        "Please build the first version of {title} for the {category} space.",
        "The product requirement is {title}, aimed at a {category} use case.",
        "Create an initial release of {title}, positioned as a {category} product.",
    ),
    "data_ai": (
        "Build {title} for data or intelligent processing in the {category} space.",
        "The data project for this task is {title}, in the {category} category.",
        "Implement the core workflow for the {category} project {title}.",
        "Create a {category} project named {title}.",
    ),
    "creative": (
        "Build an interactive version of {title} in the {category} category.",
        "Turn the {category} idea {title} into a working project.",
        "Create a small {category} project called {title}.",
        "Implement {title} as a demonstrable {category} experience.",
    ),
    "generic": (
        "I want to implement {title}, in the {category} category.",
        "The project for this task is {title}, which belongs to {category}.",
        "Please turn this requirement into a working project: {title} ({category}).",
        "Start with a complete first version of {title} for the {category} use case.",
    ),
}

_NATURAL_TOPIC_PROMPT_REQUIREMENTS = (
    "The main problem to solve is: {description}",
    "The core requirement is: {description}",
    "It should cover the following workflow: {description}",
    "The requested capabilities are: {description}",
    "The requirement can be summarized as follows: {description}",
)

_NATURAL_TOPIC_PROMPT_DELIVERIES = (
    "Implement the core workflow in the current workspace and deliver a runnable first version.",
    "Write the code in the existing directory and make the primary workflow usable end to end.",
    "Complete a version in this workspace that can be launched and demonstrated.",
    "Deliver a working first version that runs in the current project.",
    "Build a runnable version in the current directory, prioritizing a complete core workflow.",
)

_NATURAL_TOPIC_PROMPT_REPORTS = (
    "When finished, include the launch command, the scenarios you verified, and the trade-offs used to control scope.",
    "Explain how to run it, which inputs and outputs you tested, and which capabilities were intentionally deferred.",
    "Describe the run steps, validation results, and the key implementation trade-offs in the final report.",
    "Provide usage commands and test results, and explain what the first version leaves out.",
    "After completing it, state how to launch it, which paths you checked, and how you kept the scope manageable.",
)

_NATURAL_TOPIC_PROMPT_LAYOUTS = (
    "{opening}\n\n{requirement}\n\n{delivery} {report}",
    "{requirement}\n\n{opening}\n\n{delivery}\n{report}",
    "{opening} {requirement}\n\n{delivery}\n\n{report}",
    "{opening}\n{requirement}\n\n{delivery}\n\n{report}",
    "{opening}\n\n{requirement} {delivery}\n\n{report}",
)


def _topic_prompt_values(topic: dict) -> tuple[str, str, str]:
    """
    读取生成 prompt 使用的标准 topic 字段。

    :param topic: topic 行字典
    :return: `(title, category, description)`
    """
    title = str(topic["title"]).strip()
    category = str(topic.get("category") or "Uncategorized").strip()
    description = str(topic.get("description") or "").strip()
    return title, category, description


def _topic_prompt_style(category: str) -> str:
    """
    把题库分类映射到自然 prompt 的表达风格。

    :param category: topic 分类
    :return: 已定义的风格名称；未命中时返回 `generic`
    """
    for style, keywords in _m()._NATURAL_TOPIC_PROMPT_STYLE_KEYWORDS:
        if any(keyword.casefold() in category.casefold() for keyword in keywords):
            return style
    return "generic"


def _build_natural_topic_prompt_candidates(topic: dict) -> list[str]:
    """
    从独立片段组合出一组语义等价的自然 prompt 候选。

    :param topic: topic 行字典
    :return: 不重复的自然 prompt 候选列表
    """
    title, category, description = _m()._topic_prompt_values(topic)
    openers = _m()._NATURAL_TOPIC_PROMPT_STYLE_OPENERS[_m()._topic_prompt_style(category)]
    fragment_groups = (
        openers,
        _m()._NATURAL_TOPIC_PROMPT_REQUIREMENTS,
        _m()._NATURAL_TOPIC_PROMPT_DELIVERIES,
        _m()._NATURAL_TOPIC_PROMPT_REPORTS,
        _m()._NATURAL_TOPIC_PROMPT_LAYOUTS,
    )
    signature_count = 1
    for group in fragment_groups:
        signature_count *= len(group)
    selected_indexes = random.sample(
        range(signature_count),
        k=min(_m()._NATURAL_TOPIC_PROMPT_CANDIDATE_COUNT, signature_count),
    )
    candidates: list[str] = []
    for selected_index in selected_indexes:
        offsets: list[int] = []
        # 直接解码组合索引，避免每个 topic 都先构造完整的笛卡尔积。
        for group in reversed(fragment_groups):
            selected_index, offset = divmod(selected_index, len(group))
            offsets.append(offset)
        opening, requirement, delivery, report, layout = (
            group[offset]
            for group, offset in zip(fragment_groups, reversed(offsets))
        )
        candidates.append(layout.format(
            opening=opening.format(title=title, category=category),
            requirement=requirement.format(description=description),
            delivery=delivery,
            report=report,
        ))
    return list(dict.fromkeys(candidates))


def _normalize_topic_prompt_fingerprint(prompt: str, topic: dict) -> str:
    """
    弱化 topic 专属文本，保留公共包装措辞用于相似度比较。

    :param prompt: 已生成或已持久化的 prompt
    :param topic: prompt 对应的 topic 行字典
    :return: 去除空白和标点后的归一化文本
    """
    title, category, description = _m()._topic_prompt_values(topic)
    normalized = str(prompt)
    # 长字段先替换，避免标题同时出现在描述中时留下正文碎片。
    topic_values = sorted(
        {value for value in (description, title, category) if value},
        key=len,
        reverse=True,
    )
    for value in topic_values:
        normalized = normalized.replace(value, "topic content")
    return re.sub(r"[\W_]+", "", normalized.casefold())


def _topic_prompt_ngrams(text: str) -> frozenset[str]:
    """
    生成固定长度字符 n-gram 集合。

    :param text: 已归一化的 prompt 文本
    :return: 用于 Jaccard 比较的 n-gram 集合
    """
    if not text:
        return frozenset()
    if len(text) <= _m()._NATURAL_TOPIC_PROMPT_NGRAM_SIZE:
        return frozenset({text})
    return frozenset(
        text[index:index + _m()._NATURAL_TOPIC_PROMPT_NGRAM_SIZE]
        for index in range(len(text) - _m()._NATURAL_TOPIC_PROMPT_NGRAM_SIZE + 1)
    )


def _topic_prompt_fingerprint(prompt: str, topic: dict) -> frozenset[str]:
    """
    生成已弱化 topic 正文的 prompt 指纹。

    :param prompt: prompt 文本
    :param topic: prompt 对应的 topic 行字典
    :return: 归一化后的 n-gram 集合
    """
    return _m()._topic_prompt_ngrams(_m()._normalize_topic_prompt_fingerprint(prompt, topic))


def _topic_prompt_similarity(
    left: frozenset[str],
    right: frozenset[str],
) -> float:
    """
    计算两个 prompt 指纹的 Jaccard 相似度。

    :param left: 左侧 prompt 指纹
    :param right: 右侧 prompt 指纹
    :return: 0 到 1 的相似度
    """
    if not left or not right:
        return 0.0
    if len(left) > len(right):
        left, right = right, left
    # 只遍历较小集合计数交集，避免每次比较都分配临时交集和并集。
    overlap = sum(1 for gram in left if gram in right)
    return overlap / (len(left) + len(right) - overlap)


def _select_low_similarity_topic_prompt(
    topic: dict,
    candidates: Sequence[str],
    recent_fingerprints: Sequence[frozenset[str]],
) -> str:
    """
    从候选中选择与近期公共措辞最不相似的一条。

    :param topic: 当前 topic 行字典
    :param candidates: 自然 prompt 候选
    :param recent_fingerprints: 近期持久化 prompt 的指纹
    :return: 最大历史相似度最低的候选；平分时随机选择
    """
    if not candidates:
        raise ValueError("自然 prompt 候选不能为空")
    if not recent_fingerprints:
        return random.choice(list(candidates))
    scored: list[tuple[float, str]] = []
    for candidate in candidates:
        fingerprint = _m()._topic_prompt_fingerprint(candidate, topic)
        max_similarity = max(
            _m()._topic_prompt_similarity(fingerprint, recent)
            for recent in recent_fingerprints
        )
        scored.append((max_similarity, candidate))
    best_score = min(score for score, _ in scored)
    return random.choice([
        candidate
        for score, candidate in scored
        if score == best_score
    ])


def _load_recent_topic_prompt_fingerprints(
    conn: sqlite3.Connection,
    limit: int = _NATURAL_TOPIC_PROMPT_HISTORY_LIMIT,
) -> deque[frozenset[str]]:
    """
    从现有 task 与 batch item 读取近期 topic prompt 指纹。

    :param conn: 当前 SQLite 连接
    :param limit: 最大指纹数量
    :return: 从旧到新排列的固定长度指纹窗口
    """
    safe_limit = max(1, int(limit))
    rows = conn.execute(
        "SELECT prompt, title, description, category FROM ("
        "SELECT ta.prompt, tp.title, tp.description, tp.category, "
        "ta.created_at, ta.id AS source_id "
        "FROM tasks ta JOIN topics tp ON ta.topic_id=tp.id "
        "WHERE ta.batch_id IS NULL "
        "UNION ALL "
        "SELECT bi.prompt, tp.title, tp.description, tp.category, "
        "bi.created_at, bi.id AS source_id "
        "FROM task_batch_items bi JOIN topics tp ON bi.topic_id=tp.id"
        ") recent ORDER BY created_at DESC, source_id DESC LIMIT ?",
        (safe_limit,),
    ).fetchall()
    fingerprints: deque[frozenset[str]] = deque(maxlen=safe_limit)
    for row in reversed(rows):
        fingerprints.append(_m()._topic_prompt_fingerprint(
            row["prompt"],
            {
                "title": row["title"],
                "description": row["description"],
                "category": row["category"],
            },
        ))
    return fingerprints


def build_topic_prompt(
    topic: dict,
    mode: TopicPromptMode = "natural",
    recent_fingerprints: Optional[Sequence[frozenset[str]]] = None,
) -> str:
    """
    按 topic 和表达模式生成默认 Claude prompt。

    :param topic: topic 行字典
    :param mode: `natural` 随机选择自然表达，`canonical` 使用稳定规范模板
    :param recent_fingerprints: 近期 prompt 指纹；仅用于自然模式降低重复措辞
    :return: 默认 prompt 文本
    """
    title, category, description = _m()._topic_prompt_values(topic)
    if mode == "canonical":
        return (
            f"Topic: {title}\n"
            f"Category: {category}\n"
            f"Description: {description}\n\n"
            "Implement a runnable MVP in the current directory.\n"
            "When finished, explain how to launch it, how you validated it, and the main trade-offs."
        )
    if mode != "natural":
        raise ValueError(f"不支持的 topic prompt 模式：{mode}")
    candidates = _m()._build_natural_topic_prompt_candidates(topic)
    return _m()._select_low_similarity_topic_prompt(
        topic,
        candidates,
        recent_fingerprints or (),
    )


def _resolve_topic_prompt(
    topic: dict,
    prompt_override: Optional[str],
    mode: TopicPromptMode,
    recent_fingerprints: Optional[Sequence[frozenset[str]]] = None,
) -> str:
    """
    解析任务最终使用的 prompt，自定义文本始终优先。

    :param topic: topic 行字典
    :param prompt_override: 用户提交的完整 prompt 覆盖
    :param mode: 未覆盖时使用的默认 prompt 表达模式
    :param recent_fingerprints: 近期 prompt 指纹；仅在默认自然模式下使用
    :return: 应持久化并下发给 worker 的最终 prompt
    """
    return prompt_override or _m().build_topic_prompt(topic, mode, recent_fingerprints)


def _topic_followup_candidates(topic: dict, prompt_override: Optional[str], mode: TopicPromptMode) -> str:
    """与初始需求同时冻结自然模式补充，保留规范和自定义输入的单轮语义。

    :param topic: 原题库数据库行。
    :param prompt_override: 用户完整覆盖文本。
    :param mode: 初始题面表达模式。
    :return: 零至两条候选的规范 JSON。
    """
    if mode != "natural" or prompt_override:
        return "[]"
    return encode_followups(decode_followups(topic.get("followups_json")))


def _should_load_topic_prompt_history(
    prompt_override: Optional[str],
    mode: TopicPromptMode,
) -> bool:
    """
    判断当前请求是否需要读取近期自然 prompt 指纹。

    :param prompt_override: 用户提交的完整 prompt 覆盖
    :param mode: 未覆盖时使用的默认 prompt 表达模式
    :return: 仅默认自然模式返回 True
    """
    return not prompt_override and mode == "natural"


def normalize_claude_model_override(value: Optional[str]) -> Optional[str]:
    """
    规范化抓包 run 的一次性 Claude 模型覆盖。

    :param value: 用户提交的模型名或别名
    :return: trim 后的模型名；空值返回 None
    """
    try:
        return _m()._normalize_claude_model_name(value, "model_override")
    except ValueError as e:
        raise HTTPException(400, str(e))


def _usage_window(value: object) -> Optional[dict]:
    """
    读取 usage 窗口对象，避免上游返回 null / 字符串时前端拿到不稳定结构。

    :param value: 原始 usage 窗口值
    :return: 合法窗口 dict；非法时返回 None
    """
    return value if isinstance(value, dict) else None


def _scoped_weekly_usage_window(usage: dict, model_name: str) -> Optional[dict]:
    """
    从新版 usage `limits` 数组里提取指定模型的周用量窗口。

    :param usage: OAuth usage API 返回对象
    :param model_name: `scope.model.display_name` 里的模型展示名
    :return: `{utilization, resets_at}` 窗口；未命中时返回 None
    """
    limits = usage.get("limits")
    if not isinstance(limits, list):
        return None
    expected = model_name.casefold()
    for item in limits:
        if not isinstance(item, dict):
            continue
        scope = item.get("scope")
        model = scope.get("model") if isinstance(scope, dict) else None
        if not isinstance(model, dict):
            continue
        display_name = model.get("display_name")
        model_id = model.get("id")
        matches_name = isinstance(display_name, str) and display_name.casefold() == expected
        matches_id = isinstance(model_id, str) and expected in model_id.casefold()
        if not (matches_name or matches_id):
            continue
        kind = item.get("kind")
        group = item.get("group")
        if kind != "weekly_scoped" and group != "weekly":
            continue
        percent = item.get("percent")
        if not isinstance(percent, (int, float)):
            continue
        reset_at = item.get("resets_at")
        return {
            "utilization": percent,
            "resets_at": reset_at if isinstance(reset_at, str) else None,
        }
    return None


def _usage_window_with_scoped_fallback(usage: dict, key: str, model_name: str) -> Optional[dict]:
    """
    优先读取顶层窗口，缺失时从 `limits` scoped 结构回填。

    :param usage: OAuth usage API 返回对象
    :param key: 顶层窗口字段名
    :param model_name: scoped limit 里的模型展示名
    :return: 前端可展示的用量窗口
    """
    return _m()._usage_window(usage.get(key)) or _m()._scoped_weekly_usage_window(usage, model_name)


def _format_quota_result(raw: dict) -> dict:
    """
    把 OAuth usage API 原始 JSON 转成前端稳定字段。

    :param raw: OAuth usage API 返回对象，或 worker 探测错误对象
    :return: 额度展示对象
    """
    if not isinstance(raw, dict):
        return {
            "ok": False,
            "message": "usage unavailable",
            "five_hour": None,
            "seven_day": None,
            "seven_day_sonnet": None,
            "seven_day_fable": None,
            "raw": raw,
        }
    usage = raw.get("usage") if isinstance(raw.get("usage"), dict) else raw
    if not isinstance(usage, dict):
        return {
            "ok": False,
            "message": raw.get("error") if isinstance(raw, dict) else "usage unavailable",
            "five_hour": None,
            "seven_day": None,
            "seven_day_sonnet": None,
            "seven_day_fable": None,
            "raw": raw,
        }
    if raw.get("error"):
        message = str(raw.get("error"))
        retry_after = raw.get("retry_after_sec")
        if isinstance(retry_after, int) and retry_after > 0:
            message = f"{message}；请等待约 {retry_after}s 后再查"
        return {
            "ok": False,
            "message": message,
            "five_hour": None,
            "seven_day": None,
            "seven_day_sonnet": None,
            "seven_day_fable": None,
            "raw": raw,
        }
    five_hour = _m()._usage_window(usage.get("five_hour"))
    seven_day = _m()._usage_window(usage.get("seven_day"))
    return {
        "ok": bool(five_hour or seven_day),
        "message": "" if five_hour or seven_day else "usage API 未返回 5h/7d 额度窗口",
        "five_hour": five_hour,
        "seven_day": seven_day,
        "seven_day_sonnet": _m()._usage_window(usage.get("seven_day_sonnet")),
        "seven_day_fable": _m()._usage_window_with_scoped_fallback(usage, "seven_day_fable", "Fable"),
        "raw": raw,
    }


def _quota_account_error(result: dict) -> str | None:
    """从手动额度失败的结构化错误中识别明确永久账号状态。

    :param result: 既有标准化查询结果，包含原始 error/status
    :return: account_on_hold、invalid_grant 或 None；普通状态码不推断封禁
    """
    raw = result.get("raw")
    if result.get("ok") or not isinstance(raw, dict):
        return None
    status = raw.get("status")
    if status is not None and (type(status) is not int or not 400 <= status < 500 or status == 429):
        return None
    error = raw.get("error")
    if isinstance(error, str) and error.startswith("HTTP "):
        try:
            body = json.loads(error.partition(": ")[2])
            error = body.get("error") if isinstance(body, dict) else None
        except ValueError:
            return None
    code = (error.get("code") or error.get("type")) if isinstance(error, dict) else error
    return code if code in ("account_on_hold", "invalid_grant") else None


# ============== 账号指纹派生 ==============
# 让 Anthropic 端遥测看到的设备画像满足:同账号跨 run 一致 / 跨账号不同。
# 派生纯函数 stateless,同名输入必出同结果;输入由 _ACC_NAME_RE 收紧字符集
# 后再传入,所以这里不再二次校验。
#
# 候选池规模(锁定):TZ 10 × LANG 5 = 50 组合,足够覆盖 <50 账号场景。
# 刻意排除:
#   - LANG: zh_CN.UTF-8 —— 出口 IP 已偏中文区,locale 再叠中文 = 关联信号放大
#   - TZ:  Asia/Shanghai —— 同上,时区与 IP 相关性会让差异化失效
# 详见 .trellis/tasks/05-25-account-env-fingerprint-isolation/design.md §2
_TZ_POOL = [
    "Asia/Tokyo", "Asia/Singapore", "Asia/Seoul",
    "Australia/Sydney", "Europe/London", "Europe/Berlin", "Europe/Paris",
    "America/Los_Angeles", "America/New_York", "America/Chicago",
]
_ACCOUNT_TIMEZONES = ["UTC", *_TZ_POOL]
_LANG_POOL = [
    "en_US.UTF-8", "ja_JP.UTF-8", "ko_KR.UTF-8",
    "de_DE.UTF-8", "fr_FR.UTF-8",
]
# Docker mem_limit 池(给 worker 容器),刻意避开 2g 防止 compile/test 重题 OOM
# 走 cgroup 后 Node 的 process.constrainedMemory() / os.totalmem() 都会读到此值
_MEM_POOL = ["4g", "8g", "16g", "32g"]


def derive_fingerprint(account_name: str) -> dict[str, str]:
    """
    按账号名 sha256 派生稳定的环境指纹。

    :param account_name: 账号名(调用前已被 _ACC_NAME_RE 校验)
    :return: dict 包含 hostname / mac / tz / lang / machine_id / mem
             - hostname: "vb-<8 hex>",11 字符,符合 Docker hostname / DNS label
             - mac: "02:xx:xx:xx:xx:xx",高位 0x02 = 本地管理 + individual
             - tz: IANA 时区名(_TZ_POOL 之一)
             - lang: locale 字符串(_LANG_POOL 之一)
             - machine_id: 32 位小写 hex,写入容器内 /etc/machine-id
             - mem: Docker mem_limit 字符串("4g"/"8g"/"16g"/"32g"),让 cgroup
                    层面 Node 读到的 totalmem / constrainedMemory 按账号差异化
    """
    digest = hashlib.sha256(account_name.encode("utf-8")).digest()
    # hostname / MAC 用 seed[0:4] / seed[1:6] 故意 1 字节重叠 —— 视觉弱关联,
    # 但不会造成熵冲突(两者各自取的独立字节组合空间仍 > 2^32)
    hostname = "vb-" + digest[0:4].hex()
    mac_bytes = bytes([0x02]) + digest[1:6]
    mac = ":".join(f"{b:02x}" for b in mac_bytes)
    return {
        "hostname": hostname,
        "mac": mac,
        "tz": _m()._TZ_POOL[digest[6] % len(_m()._TZ_POOL)],
        "lang": _m()._LANG_POOL[digest[7] % len(_m()._LANG_POOL)],
        "machine_id": digest.hex()[:32],
        "mem": _m()._MEM_POOL[digest[8] % len(_m()._MEM_POOL)],
    }


def _normalize_account_timezone(value: Optional[str]) -> Optional[str]:
    """
    规范化账号显式时区，空值表示沿用账号名派生。

    :param value: 前端或 DB 传入的时区值
    :return: 允许列表内的 IANA 时区名；空值返回 None
    """
    if value is None:
        return None
    timezone = value.strip()
    if not timezone:
        return None
    if timezone not in _m()._ACCOUNT_TIMEZONES:
        raise ValueError(
            "invalid account timezone: must be one of "
            + ", ".join(_m()._ACCOUNT_TIMEZONES)
        )
    return timezone


def _effective_account_timezone(
    account_or_name: dict | str,
    explicit_timezone: Optional[str] = None,
) -> str:
    """
    计算账号实际用于 worker 环境变量的时区。

    :param account_or_name: accounts 表行字典或账号名
    :param explicit_timezone: 临时显式时区；None 时读取账号行 `timezone`
    :return: v3 已固化时区、首次默认或旧模式派生时区
    """
    if isinstance(account_or_name, str):
        account_name = account_or_name
        timezone = explicit_timezone
    else:
        account_name = str(account_or_name["name"])
        timezone = (
            explicit_timezone
            if explicit_timezone is not None
            else account_or_name.get("timezone")
        )
    normalized = _m()._normalize_account_timezone(timezone)
    if _m().account_runtime:
        # 页面和旧 Runner 的准备阶段只读已有记录，不能为展示创建新环境。
        connection = _m().account_runtime.database()
        try:
            account_id = account_or_name.get("id") if isinstance(account_or_name, dict) else None
            row = connection.execute("SELECT fingerprint_json FROM account_environments WHERE account_id=? OR name=?",
                (account_id, account_name)).fetchone()
        finally:
            connection.close()
        return AccountRuntime.execution_environment(dict(row))["TZ"] if row else normalized or V3_DEFAULT_TIMEZONE
    return normalized or _m().derive_fingerprint(account_name)["tz"]


def _account_run_window(account: dict, *, public: bool = False, zone: Optional[str] = None) -> dict:
    """读取账号当地窗口，未启用的执行快速路径不查询环境或申请资源。

    :param account: 最新账号行。
    :param public: 是否包含时钟和完整公开配置。
    :param zone: 页面已有的有效时区，避免重复读取。
    :return: 准入、下次边界和公开提示；损坏配置拒绝新执行。
    """
    try:
        raw = account.get("run_window_json")
        configuration = normalize_run_window(json.loads(raw) if raw is not None else None)
        if not public and (not _m().account_runtime or not configuration["enabled"]):
            return {"enabled": False, "allowed": True, "next_open_at": None, "message": "未限制运行时段"}
        return _m().run_window_snapshot(configuration, zone or _m()._effective_account_timezone(account), _m().time.time())
    except (ValueError, TypeError, ZoneInfoNotFoundError):
        return {"enabled": True, "allowed": False, "timezone": zone or account.get("timezone"),
            "server_now": _m().time.time(), "local_time": None, "next_open_at": None, "next_close_at": None,
            "config": None, "message": "运行时段配置或时区无效，请检查账号设置"}


def _window_message(policy: dict) -> str:
    """生成明确的当地休息提示，不把时间等待误记为额度耗尽。

    :param policy: 已计算的公开窗口摘要。
    :return: 用户可见消息。
    """
    opening = policy.get("next_open_at")
    if opening:
        local = datetime.fromtimestamp(opening, timezone.utc).astimezone(ZoneInfo(policy["timezone"]))
        return f"{policy['message']}；下次开放：{local:%Y-%m-%d %H:%M}（{policy['timezone']}）"
    return policy["message"]


def _wait_sidecar_ready(client: "docker.DockerClient", sidecar_id: str) -> None:
    """
    等 sidecar 自己的透明代理与通用 DNS resolver 就绪。

    :param client: Docker client
    :param sidecar_id: sidecar 容器 ID
    :return: None
    """
    deadline = _m().time.monotonic() + _m().SIDECAR_READY_TIMEOUT
    last_output = ""
    while _m().time.monotonic() < deadline:
        try:
            ex = client.api.exec_create(
                sidecar_id,
                [
                    "sh",
                    "-lc",
                    (
                        "if [ -f /tmp/sidecar-ready ]; then exit 0; fi; "
                        f"if {_m()._SIDECAR_DNS_READY_SH}; then exit 0; fi; "
                        "tail -30 /var/log/unbound.log 2>/dev/null || true; "
                        "tail -30 /var/log/mitmdump.log 2>/dev/null || true; "
                        "exit 1"
                    ),
                ],
                stdout=True,
                stderr=True,
                environment={"DNS_READY_HOST": _m().DNS_READY_HOST},
            )
            raw = client.api.exec_start(ex["Id"])
            inspected = client.api.exec_inspect(ex["Id"])
            last_output = raw.decode("utf-8", errors="replace").strip()
            if inspected.get("ExitCode") == 0:
                return
        except Exception as exc:
            last_output = str(exc)
        _m().time.sleep(1)
    raise RuntimeError(
        f"sidecar network/DNS not ready after {int(_m().SIDECAR_READY_TIMEOUT)}s: "
        f"{last_output[-1000:]}"
    )

# ============== 被动额度状态 ==============
def _quota_identity(account: dict) -> str:
    """读取稳定账号身份；不把轮换中的 AT/RT 当成新账号。"""
    identity = {"account_id": int(account["id"]), "binding": account.get("cc2api_account_id")}
    try:
        top = json.loads((_m().PROFILES_DIR / account["name"] / ".claude.json").read_text())
        oauth = top.get("oauthAccount") or {}
        if not oauth.get("accountUuid"):
            raise ValueError("账号身份暂不可读")
        identity.update(uuid=oauth.get("accountUuid"), org=oauth.get("organizationUuid"))
    except (OSError, ValueError, AttributeError):
        # 临时文件不可读时沿用同一绑定的已知身份，不能意外清空耗尽证据。
        conn = _m().get_db()
        try:
            row = conn.execute("SELECT identity FROM account_quota_states WHERE account_id=?",
                               (account["id"],)).fetchone()
            previous = json.loads(row["identity"]) if row else {}
            if all(previous.get(key) == value for key, value in identity.items()):
                return row["identity"] if row else json.dumps(identity, sort_keys=True)
        finally:
            conn.close()
    return json.dumps(identity, sort_keys=True)


def _write_quota_json(path: Path, payload: dict) -> None:
    """原子发布内部额度文件，目录挂载使替换后的文件对子容器可见。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + f".{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
