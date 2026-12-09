"""声明 1.5.20 内核的账号子代理提示能力。"""
SUBAGENT_PROMPT_PROTOCOL = 1
SUBAGENT_INSTRUCTION = (
    "When the user explicitly asks to use subagents, use them as requested. "
    "Otherwise, work directly in the current conversation and delegate only when necessary to complete the task."
)
