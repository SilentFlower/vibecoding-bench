//! Messages 协议、系统提示词与提醒位置相关单元测试。

use super::*;

#[test]
fn agy_subagent_prompt_only_reaches_supported_main_turns() {
    use axum::http::HeaderValue;

    let mut headers = HeaderMap::new();
    for mode in [
        AccountPromptPlacement::System,
        AccountPromptPlacement::UserReminder,
    ] {
        assert_eq!(
            agy_subagent_prompt(false, MessagesAuxiliary::None, &headers, mode),
            None
        );
        assert_eq!(
            agy_subagent_prompt(true, MessagesAuxiliary::None, &headers, mode),
            Some(mode)
        );
        assert_eq!(
            agy_progress_prompt(false, MessagesAuxiliary::None, mode),
            None
        );
        assert_eq!(
            agy_progress_prompt(true, MessagesAuxiliary::None, mode),
            Some(mode)
        );
        for auxiliary in [
            MessagesAuxiliary::TextTitle,
            MessagesAuxiliary::JsonTitle,
            MessagesAuxiliary::Suggestion,
            MessagesAuxiliary::AwaySummary,
            MessagesAuxiliary::Compaction,
            MessagesAuxiliary::QuotaProbe,
            MessagesAuxiliary::SideQuery,
        ] {
            assert_eq!(
                agy_subagent_prompt(true, auxiliary, &headers, mode),
                Some(AccountPromptPlacement::Off)
            );
            assert_eq!(
                agy_progress_prompt(true, auxiliary, mode),
                Some(AgyProgressPrompt::Off)
            );
        }
    }
    headers.insert(
        "x-claude-code-agent-id",
        HeaderValue::from_static("synthetic-child"),
    );
    assert_eq!(
        agy_subagent_prompt(
            true,
            MessagesAuxiliary::None,
            &headers,
            AccountPromptPlacement::System
        ),
        Some(AccountPromptPlacement::Off)
    );
    headers.insert("x-claude-code-agent-id", HeaderValue::from_static(""));
    assert_eq!(
        agy_subagent_prompt(
            true,
            MessagesAuxiliary::None,
            &headers,
            AccountPromptPlacement::System
        ),
        Some(AccountPromptPlacement::System)
    );
}

/// 对照 V2 实际生效的输入以及从同一父回执派生的认领键。@return 无。
#[test]
fn tui_verified_followup_deduplicates_only_ignored_options() {
    let make = |system: &str, turn: &str, tokens: i64| {
        messages::convert_request(&json!({
            "system":system, "max_tokens":tokens, "temperature":0.25, "top_k":3, "top_p":0.6,
            "messages":[
                {"role":"user","content":"读取"},
                {"role":"assistant","content":[{"type":"tool_use","id":"r","name":"Read","input":{}}]},
                {"role":"user","content":[{"type":"tool_result","tool_use_id":"r","content":"资料"},{"type":"text","text":"继续"}]},
                {"role":"system","content":turn}
            ]
        })).unwrap()
    };
    let first = make("顶层甲", "补充甲", 1024);
    let batch = ToolBatch::read(&first.body).unwrap().unwrap();
    let parent = BatchKey::new(1, "model", batch.prefix(), &batch.calls);
    let original = Receipt::new(
        &parent,
        9,
        tool_scope(true, Some("fixture")),
        None,
        vec![None],
    );
    let key = |input: &messages::ConvertedRequest, ignore| {
        let raw = ReplayKey::new(1, "model", &input.body).unwrap().digest();
        let batch = ToolBatch::read(&input.body).unwrap().unwrap();
        let next = tui_followup_key(
            &original,
            &parent.exact,
            &raw,
            &batch,
            &input.body,
            &input.system_context,
        );
        let keys = next.followup.unwrap();
        if ignore { keys.ignored } else { keys.applied }
    };
    let mut changed = make("顶层乙", "补充乙", 2048);
    let dynamic_first = make(
        "规则甲\n<total_tokens>100</total_tokens>",
        "补充\n<system-reminder>状态甲</system-reminder>",
        2048,
    );
    let dynamic_next = make(
        "规则甲\n<total_tokens>80 tokens left</total_tokens>\n<system-reminder>新提醒</system-reminder>",
        "补充\n<system-reminder>状态乙</system-reminder>",
        4096,
    );
    assert_eq!(key(&dynamic_first, false), key(&dynamic_next, false));
    assert_eq!(
        key(&dynamic_first, false),
        key(&make("规则甲", "补充", 4096), false)
    );
    assert_ne!(
        key(&dynamic_first, false),
        key(&make("规则乙", "补充", 4096), false)
    );
    assert_ne!(
        key(&dynamic_first, false),
        key(
            &make("规则甲<total_tokens>80</total_tokens>", "补充", 4096),
            false
        )
    );
    assert_ne!(
        key(&dynamic_first, false),
        key(
            &make("规则甲\n<total_tokens>自定义</total_tokens>", "补充", 4096),
            false
        )
    );
    assert_eq!(key(&first, true), key(&changed, true));
    assert_ne!(key(&first, false), key(&changed, false));
    assert_eq!(
        key(&first, false),
        key(&make("顶层甲", "补充甲", 2048), false)
    );
    changed.body["generationConfig"]["stopSequences"] = json!(["终止"]);
    assert_ne!(key(&first, true), key(&changed, true));
    changed.body["generationConfig"]
        .as_object_mut()
        .unwrap()
        .shift_remove("stopSequences");
    changed.body["tools"] =
        json!([{"functionDeclarations":[{"name":"ExtraLookup","parameters":{"type":"object"}}]}]);
    assert_ne!(key(&first, true), key(&changed, true));
    assert_eq!(first.body["generationConfig"]["maxOutputTokens"], 1024);
    assert_eq!(first.body["contents"][2]["parts"][2]["text"], "补充甲");
}

/// 三项开关逐个决定重读身份，含工具前后的用户提醒以及首问和末轮消息级补充。@return 无。
#[test]
fn client_extension_followup_tracks_only_visible_changes() {
    let convert = |top: &str, model: &str, author: &str, count: &str, rule: &str| {
        let git = format!(
            "<system-reminder>\nAttribution for git commits and pull requests you create from here on (this replaces Claude Code's own earlier attribution guidance):\n- End git commit messages with:\n{author}\n</system-reminder>"
        );
        messages::convert_request(&json!({
            "system":top,
            "messages":[
                {"role":"user","content":[{"type":"text","text":git},{"type":"text","text":"首问"}]},
                {"role":"system","content":format!("You are powered by the model named X. The exact model ID is {model}.")},
                {"role":"assistant","content":[{"type":"tool_use","id":"read","name":"Read","input":{}}]},
                {"role":"user","content":[{"type":"tool_result","tool_use_id":"read","content":"原结果"},
                    {"type":"text","text":format!("<system-reminder>CLAUDE.md\n{rule}</system-reminder>")},
                    {"type":"text","text":"请继续"}]},
                {"role":"system","content":format!("<total_tokens>{count}</total_tokens>\n\nUserPromptSubmit hook additional context: 保留")}
            ]
        })).unwrap()
    };
    let first = convert("顶层", "model-1", "署名", "100", "项目规则");
    let batch = ToolBatch::read(&first.body).unwrap().unwrap();
    let key = BatchKey::new(1, "model", batch.prefix(), &batch.calls);
    let parent = Receipt::new(&key, 9, tool_scope(true, Some("fixture")), None, vec![None]);
    let keys = |request: &messages::ConvertedRequest| {
        let batch = ToolBatch::read(&request.body).unwrap().unwrap();
        let key = BatchKey::new(1, "model", batch.prefix(), &batch.calls);
        let raw = batch.body_key(1, "model", &request.body).unwrap();
        tui_followup_key(
            &parent,
            &key.exact,
            &raw,
            &batch,
            &request.body,
            &request.system_context,
        )
        .followup
        .unwrap()
    };
    let base = keys(&first);
    for (bit, input) in [
        (0, convert("另一顶层", "model-1", "署名", "100", "项目规则")),
        (1, convert("顶层", "model-2", "署名", "100", "项目规则")),
        (2, convert("顶层", "model-1", "新署名", "100", "项目规则")),
        (4, convert("顶层", "model-1", "署名", "200", "项目规则")),
        (8, convert("顶层", "model-1", "署名", "100", "另一规则")),
    ] {
        let changed = keys(&input);
        for mask in 0..8 {
            let selection = AgyClientExtensions::from_mask(mask);
            assert_eq!(
                changed.ids().any(|id| id == base.extension(selection)),
                bit != 8 && mask & bit == 0,
                "选择 {mask}，变化 {bit}"
            );
        }
    }
}

/// 用客户端首轮混合块和次轮独立 Hook 核对四种策略的来源、位置及重试幂等性。@return 无。
#[test]
fn messages_client_extension_context_distinguishes_top_level_and_turns() {
    let mixed = "SessionStart: START_ONE\n# Environment\n- exact-Skill: DESC_ONE\nUserPromptSubmit hook additional context: HOOK_ONE";
    let hook = "UserPromptSubmit hook additional context: HOOK_TWO";
    for top in [
        json!("TOP_CUSTOM\nTOP_APPEND"),
        json!([{"type":"text","text":"TOP_CUSTOM"},{"type":"text","text":"TOP_APPEND"}]),
    ] {
        let input = messages::convert_request(&json!({
            "system":top,
            "messages":[
                {"role":"user","content":[{"type":"text","text":"CLAUDE.md PROJECT_ONE"},{"type":"text","text":"QUESTION_ONE"}]},
                {"role":"system","content":[{"type":"text","text":mixed}]},
                {"role":"assistant","content":"ANSWER_ONE"},
                {"role":"user","content":"/exact-Skill BODY_TWO"},
                {"role":"system","content":hook}
            ],
            "tools":[{"name":"Skill","input_schema":{"type":"object"}}]
        }))
        .unwrap();
        for enabled in [false, true] {
            for (native, reminder, extensions) in [
                (false, false, false),
                (false, true, false),
                (true, false, false),
                (true, false, true),
            ] {
                let mut policy = AgySystemPromptPolicy::new(enabled);
                policy.use_native_defaults = native;
                policy.client_extensions = extensions.then(AgyClientExtensions::default);
                if reminder {
                    policy.user_reminder_index = system_reminder_target(&input.body);
                }
                let project = |policy: &mut AgySystemPromptPolicy| {
                    agy_model_body(input.body.clone(), policy, &input.system_context, true).unwrap()
                };
                let wire = project(&mut policy);
                assert_eq!(wire, project(&mut policy));
                assert_eq!(wire.get("systemInstruction").is_none(), native);
                assert_eq!(policy.user_reminder_index, reminder.then_some(0));
                assert_eq!(policy.client_extensions_present, extensions);
                assert_eq!(policy.client_extension_offset, extensions.then_some(2));
                assert_eq!(wire["tools"], input.body["tools"]);
                let serialized = wire.to_string();
                for marker in ["TOP_CUSTOM", "TOP_APPEND"] {
                    assert_eq!(serialized.matches(marker).count(), usize::from(!native));
                }
                for marker in ["PROJECT_ONE", "QUESTION_ONE", "BODY_TWO", "ANSWER_ONE"] {
                    assert_eq!(serialized.matches(marker).count(), 1);
                }
                for marker in ["START_ONE", "DESC_ONE", "HOOK_ONE", "HOOK_TWO"] {
                    assert_eq!(
                        serialized.matches(marker).count(),
                        usize::from(!native || extensions)
                    );
                }
                if extensions {
                    let rows = &wire["contents"];
                    assert!(
                        rows[0]["parts"][2]["text"]
                            .as_str()
                            .unwrap()
                            .contains("- exact-Skill: DESC_ONE")
                    );
                    assert!(
                        rows[0]["parts"][3]["text"]
                            .as_str()
                            .unwrap()
                            .contains("HOOK_ONE")
                    );
                    assert!(rows[2]["parts"][1]["text"].as_str().unwrap().contains(hook));
                    assert_eq!(rows[1], input.body["contents"][1]);
                } else if !native {
                    assert_eq!(wire, input.body);
                }
            }
        }
    }
}

/// 核对 Gemini 原生入口在第四档（`native_with_extensions`）下保留 `systemInstruction` 为首轮 `<system-reminder>`、
/// 多轮缓存前缀字节一致、`ignore`/`user_reminder`/`independent` 各自回归正常，且修改 `systemInstruction` 必改变 `body_key`（P1-6）。
/// @return 无。
#[test]
fn gemini_native_with_extensions_preserves_system_instruction_and_keeps_full_body_key() {
    let turn1 = json!({
        "systemInstruction": {"parts": [{"text": "你是严谨的架构师"}, {"text": "只输出中文"}]},
        "contents": [{"parts": [{"text": "帮我分析架构"}]}]
    });
    let turn2 = json!({
        "systemInstruction": {"parts": [{"text": "你是严谨的架构师"}, {"text": "只输出中文"}]},
        "contents": [
            {"role": "user", "parts": [{"text": "帮我分析架构"}]},
            {"role": "model", "parts": [{"text": "首轮答复"}]},
            {"role": "user", "parts": [{"text": "继续第二轮"}]}
        ]
    });

    // 第四档：移除顶层 systemInstruction，注入到首条普通用户消息末尾并补齐 role="user"，多轮 contents[0] 字节一致。
    let mut policy1 = AgySystemPromptPolicy::default();
    policy1.use_native_defaults = true;
    policy1.client_extensions = Some(AgyClientExtensions::default());
    let wire1 = agy_model_body(turn1.clone(), &mut policy1, &[], false).unwrap();
    assert!(wire1.get("systemInstruction").is_none());
    assert!(policy1.client_extensions_present);
    assert_eq!(policy1.client_extension_offset, None);
    assert_eq!(wire1["contents"][0]["role"], "user");
    assert_eq!(
        wire1["contents"][0]["parts"][1]["text"],
        "\n\n<system-reminder>\n你是严谨的架构师\n只输出中文\n</system-reminder>"
    );

    let mut policy2 = AgySystemPromptPolicy::default();
    policy2.use_native_defaults = true;
    policy2.client_extensions = Some(AgyClientExtensions::default());
    let wire2 = agy_model_body(turn2.clone(), &mut policy2, &[], false).unwrap();
    assert!(wire2.get("systemInstruction").is_none());
    assert!(policy2.client_extensions_present);
    assert_eq!(policy2.client_extension_offset, None);
    assert_eq!(wire1["contents"][0], wire2["contents"][0]);

    // ignore 档位继续省略顶层 systemInstruction 且不注入提醒。
    let mut ignore_policy = AgySystemPromptPolicy::default();
    ignore_policy.use_native_defaults = true;
    let wire_ignore = agy_model_body(turn1.clone(), &mut ignore_policy, &[], false).unwrap();
    assert!(wire_ignore.get("systemInstruction").is_none());
    assert_eq!(wire_ignore["contents"][0]["parts"].as_array().unwrap().len(), 1);

    // independent 与 user_reminder 档位保持顶层 systemInstruction 供下游按各自策略处理。
    let mut indep_policy = AgySystemPromptPolicy::default();
    let wire_indep = agy_model_body(turn1.clone(), &mut indep_policy, &[], false).unwrap();
    assert_eq!(wire_indep["systemInstruction"], turn1["systemInstruction"]);
    let mut reminder_policy = AgySystemPromptPolicy::default();
    reminder_policy.user_reminder_index = system_reminder_target(&turn1);
    let wire_reminder = agy_model_body(turn1.clone(), &mut reminder_policy, &[], false).unwrap();
    assert_eq!(wire_reminder["systemInstruction"], turn1["systemInstruction"]);
    assert_eq!(wire_reminder["contents"][0]["role"], "user");

    // P1-6：Gemini 入口修改 systemInstruction 时，完整 body_key 必须变化，绝不误命中旧回执。
    let tool_body_a = json!({
        "systemInstruction": {"parts": [{"text": "系统词 A"}]},
        "contents": [
            {"role": "user", "parts": [{"text": "hi"}]},
            {"role": "model", "parts": [{"functionCall": {"id": "c1", "name": "Read", "args": {}}}]},
            {"role": "user", "parts": [{"functionResponse": {"id": "c1", "name": "Read", "response": {"ok": true}}}]}
        ]
    });
    let mut tool_body_b = tool_body_a.clone();
    tool_body_b["systemInstruction"]["parts"][0]["text"] = json!("系统词 B");
    let key_a = ToolBatch::read(&tool_body_a)
        .unwrap()
        .unwrap()
        .body_key(1, "gemini-4-neon", &tool_body_a)
        .unwrap();
    let key_b = ToolBatch::read(&tool_body_b)
        .unwrap()
        .unwrap()
        .body_key(1, "gemini-4-neon", &tool_body_b)
        .unwrap();
    assert_ne!(key_a, key_b);
}

/// 核对 Gemini 入口工具结果角色归一化：
/// - `role: "function"` 纯 `functionResponse` 转为 `"user"`；
/// - 紧跟含 `functionCall` 的 `model` 轮之后的 `role: "model"` 纯 `functionResponse`（AGY CLI / Go SDK 形态，含单条、并行多条与多轮历史）转为 `"user"` 并可正常配对；
/// - 混合文本/空分片、无前置 `functionCall`、前轮为纯文本 `model`、或中间夹杂用户文本的错位 `role: "model"` 继续保持原样交由后续 400 拒绝（P1-5）。
/// @return 无。
#[test]
fn gemini_role_function_ingress_normalization_and_invalid_rejection() {
    let mut valid = json!({
        "contents": [
            {"parts": [{"text": "请查询"}]},
            {"role": "model", "parts": [{"functionCall": {"name": "lookup", "args": {"k": "v"}}}]},
            {"role": "function", "parts": [{"functionResponse": {"name": "lookup", "response": {"ok": true}}}]}
        ]
    });
    normalize_gemini_function_roles(&mut valid);
    // 省略 role 的条目保留原貌供升级前存量回执 legacy_prefix 查找；合法 role="function" 归一为 "user"。
    assert!(valid["contents"][0].get("role").is_none());
    assert_eq!(valid["contents"][2]["role"], "user");
    let batch = ToolBatch::read(&valid).unwrap().unwrap();
    assert_eq!(batch.responses.len(), 1);
    assert!(batch.pair(&batch.calls).is_some());

    // AGY CLI（Go google-genai-sdk）在 functionCall 之后以 role="model" 回传纯 functionResponse（含单轮、并行拆分与多轮历史）。
    let mut agy_cli_multi_turn = json!({
        "contents": [
            {"role": "user", "parts": [{"text": "先查 A 再查 B"}]},
            {"role": "model", "parts": [
                {"text": "先查 A"},
                {"functionCall": {"id": "call_1", "name": "lookup", "args": {"k": "a"}}, "thoughtSignature": "c2tpcF90aG91Z2h0X3NpZ25hdHVyZV92YWxpZGF0b3I="}
            ]},
            {"role": "model", "parts": [{"functionResponse": {"id": "call_1", "name": "lookup", "response": {"ok": true}}}]},
            {"role": "model", "parts": [{"text": "已拿到 A，继续并发查 B 和 C"},
                {"functionCall": {"id": "call_2", "name": "lookup", "args": {"k": "b"}}},
                {"functionCall": {"id": "call_3", "name": "lookup", "args": {"k": "c"}}}
            ]},
            {"role": "model", "parts": [{"functionResponse": {"id": "call_2", "name": "lookup", "response": {"ok": true}}}]},
            {"role": "model", "parts": [{"functionResponse": {"id": "call_3", "name": "lookup", "response": {"ok": true}}}]}
        ]
    });
    normalize_gemini_function_roles(&mut agy_cli_multi_turn);
    assert_eq!(agy_cli_multi_turn["contents"][1]["role"], "model");
    assert_eq!(agy_cli_multi_turn["contents"][2]["role"], "user");
    assert_eq!(agy_cli_multi_turn["contents"][3]["role"], "model");
    assert_eq!(agy_cli_multi_turn["contents"][4]["role"], "user");
    assert_eq!(agy_cli_multi_turn["contents"][5]["role"], "user");
    let cli_batch = ToolBatch::read(&agy_cli_multi_turn).unwrap().unwrap();
    assert_eq!(cli_batch.model_index, 3);
    assert_eq!(cli_batch.responses.len(), 2);
    assert!(cli_batch.pair(&cli_batch.calls).is_some());

    // 混合文本与 functionResponse 的非法 role="function" / role="model" 不应被归一化。
    let mut mixed = json!({
        "contents": [
            {"role": "user", "parts": [{"text": "请查询"}]},
            {"role": "model", "parts": [{"functionCall": {"name": "lookup", "args": {}}}]},
            {"role": "function", "parts": [
                {"functionResponse": {"name": "lookup", "response": {"ok": true}}},
                {"text": "非法混合文本"}
            ]}
        ]
    });
    normalize_gemini_function_roles(&mut mixed);
    assert_eq!(mixed["contents"][2]["role"], "function");
    assert!(ToolBatch::read(&mixed).is_err());

    let mut mixed_model = json!({
        "contents": [
            {"role": "user", "parts": [{"text": "请查询"}]},
            {"role": "model", "parts": [{"functionCall": {"name": "lookup", "args": {}}}]},
            {"role": "model", "parts": [
                {"functionResponse": {"name": "lookup", "response": {"ok": true}}},
                {"text": "非法混合文本"}
            ]}
        ]
    });
    normalize_gemini_function_roles(&mut mixed_model);
    assert_eq!(mixed_model["contents"][2]["role"], "model");
    assert!(ToolBatch::read(&mixed_model).unwrap().is_none());

    // 空 parts 的 role="function" 与 role="model" 均保持拒绝。
    let mut empty = json!({
        "contents": [
            {"role": "user", "parts": [{"text": "请查询"}]},
            {"role": "model", "parts": [{"functionCall": {"name": "lookup", "args": {}}}]},
            {"role": "function", "parts": []}
        ]
    });
    normalize_gemini_function_roles(&mut empty);
    assert_eq!(empty["contents"][2]["role"], "function");
    assert!(ToolBatch::read(&empty).is_err());

    let mut empty_model = json!({
        "contents": [
            {"role": "user", "parts": [{"text": "请查询"}]},
            {"role": "model", "parts": [{"functionCall": {"name": "lookup", "args": {}}}]},
            {"role": "model", "parts": []}
        ]
    });
    normalize_gemini_function_roles(&mut empty_model);
    assert_eq!(empty_model["contents"][2]["role"], "model");
    assert!(ToolBatch::read(&empty_model).unwrap().is_none());

    // 无前置 functionCall、前轮为纯文本 model、或中间夹杂用户文本时，role="model" 的 functionResponse 不得被误归一化。
    let mut wrong_model = json!({
        "contents": [
            {"role": "user", "parts": [{"text": "请查询"}]},
            {"role": "model", "parts": [{"functionResponse": {"name": "lookup", "response": {"ok": true}}}]}
        ]
    });
    normalize_gemini_function_roles(&mut wrong_model);
    assert_eq!(wrong_model["contents"][1]["role"], "model");
    assert!(ToolBatch::read(&wrong_model).unwrap().is_none());

    let mut after_text_model = json!({
        "contents": [
            {"role": "user", "parts": [{"text": "请查询"}]},
            {"role": "model", "parts": [{"text": "纯文本回复"}]},
            {"role": "model", "parts": [{"functionResponse": {"name": "lookup", "response": {"ok": true}}}]}
        ]
    });
    normalize_gemini_function_roles(&mut after_text_model);
    assert_eq!(after_text_model["contents"][2]["role"], "model");
    assert!(ToolBatch::read(&after_text_model).unwrap().is_none());

    let mut interrupted_by_user = json!({
        "contents": [
            {"role": "user", "parts": [{"text": "请查询"}]},
            {"role": "model", "parts": [{"functionCall": {"name": "lookup", "args": {}}}]},
            {"role": "user", "parts": [{"text": "打断的普通文本"}]},
            {"role": "model", "parts": [{"functionResponse": {"name": "lookup", "response": {"ok": true}}}]}
        ]
    });
    normalize_gemini_function_roles(&mut interrupted_by_user);
    assert_eq!(interrupted_by_user["contents"][3]["role"], "model");
    assert!(ToolBatch::read(&interrupted_by_user).unwrap().is_none());
}

/// 核对 Gemini 工具续轮在无 ID 中转 + 占位绕过签名下直接走原批次热认领（非冷分叉，P1-1）、
/// 补齐双侧原生 ID 并剥离占位签名、原真签名不放宽（P2-1）、停放后无 ID 恢复走原停放回执、
/// 以及无显式头首轮匿名工具链在多轮派生作用域下正确收口且不被显式会话跨界认领（P1-2）。
/// @return 无。
#[tokio::test]
async fn gemini_continuation_idless_bypass_signature_hot_claim_parked_resume_and_unbound_origin() {
    let session = "c1d2e3f4a5b6c1d2e3f4a5b6c1d2e3f4a5b6c1d2e3f4a5b6c1d2e3f4a5b6c1d2";
    let model = "gemini-synthetic";
    let deadline = Instant::now() + Duration::from_secs(120);

    // 1. 显式会话热续轮：带原生 ID 登记的 V2 工具轮，客户端剥离双侧 ID + 注入明文/base64 占位签名 + 补齐缺省 role="user"。
    for bypass_sig in [
        "context_engineering_is_the_way_to_go",
        "skip_thought_signature_validator",
        "Y29udGV4dF9lbmdpbmVlcmluZ19pc190aGVfd2F5X3RvX2dv",
        "c2tpcF90aG91Z2h0X3NpZ25hdHVyZV92YWxpZGF0b3I=",
    ] {
        let (service, token, mut turn, _) = side_query_tool_turn_fixture().await;
        turn.contents = json!([{"parts": [{"text": "请读取资料"}]}]);
        turn.calls = vec![json!({"id": "call_native_1", "name": "WebFetch", "args": {"url": "https://example.test"}})];
        turn.call_signatures = vec![None];
        turn.strict_signatures = true;
        turn.tui_revision = Some("r".repeat(64));
        turn.session_scope = Some(session.into());
        let source_id = format!("src-hot-{bypass_sig}");
        let orig_key = BatchKey::new(
            token.id,
            model,
            turn.contents.as_array().unwrap(),
            &turn.calls,
        );
        let orig_receipt = Receipt::new(
            &orig_key,
            turn.account.id,
            tool_scope(true, Some(session)),
            Some(&source_id),
            vec![None],
        );
        assert!(service.receipts.insert(&orig_key, &orig_receipt).await.unwrap());
        service.registry().turns.insert(source_id.clone(), turn);

        let proxied_backfill = json!({
            "contents": [
                {"role": "user", "parts": [{"text": "请读取资料"}]},
                {"role": "model", "parts": [{
                    "functionCall": {"name": "WebFetch", "args": {"url": "https://example.test"}},
                    "thoughtSignature": bypass_sig
                }]},
                {"role": "user", "parts": [{
                    "functionResponse": {"name": "WebFetch", "response": {"result": "ok"}}
                }]}
            ]
        });
        let Some(Continuation::Generate(_, _, claim)) = service
            .continuation(
                &token,
                model,
                &proxied_backfill,
                &[],
                Some(session),
                ResponseProtocol::Gemini,
                false,
                "req-proxied-hot",
                deadline,
                None,
            )
            .await
            .unwrap()
        else {
            panic!("无 ID + 占位签名 ({bypass_sig}) 应直接走原批次热认领 Continuation::Generate，不得退化为冷分叉");
        };
        assert_eq!(claim.receipt.key, orig_key.exact);
        assert!(!claim.history_only);
        assert!(!claim.independent_history);
        let runtime = claim
            .runtime_contents
            .as_deref()
            .expect("无 ID 与占位签名必须构造 runtime_contents");
        assert_eq!(runtime[0], json!({"parts": [{"text": "请读取资料"}]}));
        assert_eq!(runtime[1]["parts"][0]["functionCall"]["id"], "call_native_1");
        assert!(runtime[1]["parts"][0].get("thoughtSignature").is_none());
        assert_eq!(runtime[2]["parts"][0]["functionResponse"]["id"], "call_native_1");
        // 客户端原始正文保持原貌供后续前缀匹配。
        assert!(proxied_backfill["contents"][1]["parts"][0]["functionCall"].get("id").is_none());
        assert_eq!(
            proxied_backfill["contents"][1]["parts"][0]["thoughtSignature"],
            bypass_sig
        );
    }

    // 1b. AGY CLI 真包形态：保留原生 ID + Go SDK base64 占位签名 + role="model" 纯 functionResponse，
    // 经 normalize_gemini_function_roles 后在匿名首轮派生作用域下直接热认领并剥离占位签名。
    {
        let (service, token, mut turn, _) = side_query_tool_turn_fixture().await;
        turn.contents = json!([{"role": "user", "parts": [{"text": "今天是什么好日子"}]}]);
        turn.calls = vec![json!({
            "id": "call_6980662901510011336",
            "name": "search_web",
            "args": {"query": "2026年12月22日"}
        })];
        turn.call_signatures = vec![None];
        turn.strict_signatures = true;
        turn.tui_revision = Some("r".repeat(64));
        turn.session_scope = None;
        let orig_key = BatchKey::new(
            token.id,
            model,
            turn.contents.as_array().unwrap(),
            &turn.calls,
        );
        let orig_receipt = Receipt::new(
            &orig_key,
            turn.account.id,
            tool_scope(true, None),
            Some("src-agy-cli-hot"),
            vec![None],
        );
        assert!(service.receipts.insert(&orig_key, &orig_receipt).await.unwrap());
        service.registry().turns.insert("src-agy-cli-hot".into(), turn);

        let mut agy_cli_backfill = json!({
            "contents": [
                {"role": "user", "parts": [{"text": "今天是什么好日子"}]},
                {"role": "model", "parts": [
                    {"text": "我先帮你查一下。"},
                    {
                        "functionCall": {
                            "id": "call_6980662901510011336",
                            "name": "search_web",
                            "args": {"query": "2026年12月22日"}
                        },
                        "thoughtSignature": "c2tpcF90aG91Z2h0X3NpZ25hdHVyZV92YWxpZGF0b3I="
                    }
                ]},
                {"role": "model", "parts": [{
                    "functionResponse": {
                        "id": "call_6980662901510011336",
                        "name": "search_web",
                        "response": {"output": "冬至"}
                    }
                }]}
            ]
        });
        normalize_gemini_function_roles(&mut agy_cli_backfill);
        let derived = RequestSession::gemini(token.id, &HeaderMap::new(), model, &agy_cli_backfill);
        let allow_unbound_origin =
            derived.original().and(derived.key()).is_none() && derived.agy_effective_session().is_some();
        assert!(allow_unbound_origin);
        let Some(Continuation::Generate(_, _, claim)) = service
            .continuation_with_scope(
                &token,
                model,
                &agy_cli_backfill,
                &[],
                derived.agy_effective_session(),
                ResponseProtocol::Gemini,
                false,
                "req-agy-cli-hot",
                deadline,
                None,
                allow_unbound_origin,
            )
            .await
            .unwrap()
        else {
            panic!("AGY CLI role=\"model\" 纯 functionResponse + base64 占位签名应直接热认领 Continuation::Generate");
        };
        assert_eq!(claim.receipt.key, orig_key.exact);
        assert!(!claim.history_only);
        assert!(!claim.independent_history);
        let runtime = claim
            .runtime_contents
            .as_deref()
            .expect("带 base64 占位签名必须构造剥离后的 runtime_contents");
        assert!(runtime[1]["parts"][1].get("thoughtSignature").is_none());
        assert_eq!(runtime[2]["role"], "user");
        assert_eq!(
            runtime[2]["parts"][0]["functionResponse"]["id"],
            "call_6980662901510011336"
        );
    }

    // 2. P2-1：原调用存在真实签名时，占位签名不得放行（保留 strict_signatures 语义）。
    {
        let (service, token, mut turn, _) = side_query_tool_turn_fixture().await;
        turn.calls = vec![json!({"id": "call_signed", "name": "WebFetch", "args": {}})];
        turn.call_signatures = vec![Some("cmVhbC1zaWc=".into())];
        turn.strict_signatures = true;
        turn.tui_revision = Some("r".repeat(64));
        turn.session_scope = Some(session.into());
        let orig_key = BatchKey::new(
            token.id,
            model,
            turn.contents.as_array().unwrap(),
            &turn.calls,
        );
        let sig_digest = Some(receipts::digest(&json!("cmVhbC1zaWc=")));
        let orig_receipt = Receipt::new(
            &orig_key,
            turn.account.id,
            tool_scope(true, Some(session)),
            Some("src-signed"),
            vec![sig_digest],
        );
        assert!(service.receipts.insert(&orig_key, &orig_receipt).await.unwrap());
        service.registry().turns.insert("src-signed".into(), turn);

        let fake_bypass = json!({
            "contents": [
                {"role": "user", "parts": [{"text": "请读取资料"}]},
                {"role": "model", "parts": [{
                    "functionCall": {"name": "WebFetch", "args": {}},
                    "thoughtSignature": "context_engineering_is_the_way_to_go"
                }]},
                {"role": "user", "parts": [{
                    "functionResponse": {"name": "WebFetch", "response": {"result": "ok"}}
                }]}
            ]
        });
        let outcome = service
            .continuation(
                &token,
                model,
                &fake_bypass,
                &[],
                Some(session),
                ResponseProtocol::Gemini,
                false,
                "req-signed-bypass",
                deadline,
                None,
            )
            .await
            .unwrap();
        assert!(
            !matches!(outcome, Some(Continuation::Generate(..))),
            "原调用带真实签名时绝不能被占位签名热认领"
        );
    }

    // 3. 停放并释放内存热轮后，无 ID + 占位签名回来仍归并原主键走停放检查点恢复（非冷分叉）。
    {
        let (service, token, turn, _) = side_query_tool_turn_fixture().await;
        let orig_key = BatchKey::new(
            token.id,
            model,
            turn.contents.as_array().unwrap(),
            &turn.calls,
        );
        let parked_scope = receipt_scope(TUI_PARKED_SCOPE, Some(session));
        let mut parked_receipt = Receipt::new(
            &orig_key,
            turn.account.id,
            tool_scope(true, Some(session)),
            Some("src-parked-gone"),
            vec![None],
        );
        parked_receipt.scope = parked_scope.clone();
        parked_receipt.phase = "ready".into();
        parked_receipt.source_closed = true;
        assert!(service.receipts.insert(&orig_key, &parked_receipt).await.unwrap());
        assert!(
            service
                .receipts
                .source_parked(
                    &orig_key.exact,
                    "src-parked-gone",
                    &parked_scope,
                    &parked_scope
                )
                .await
                .unwrap()
        );

        let idless_resume = json!({
            "contents": [
                {"role": "user", "parts": [{"text": "请读取资料"}]},
                {"role": "model", "parts": [{
                    "functionCall": {"name": "WebFetch", "args": {}},
                    "thoughtSignature": "context_engineering_is_the_way_to_go"
                }]},
                {"role": "user", "parts": [{
                    "functionResponse": {"name": "WebFetch", "response": {"result": "parked-ok"}}
                }]}
            ]
        });
        let Some(Continuation::History(resumed_key, _, Some(resumed_receipt))) = service
            .continuation(
                &token,
                model,
                &idless_resume,
                &[],
                Some(session),
                ResponseProtocol::Gemini,
                false,
                "req-idless-parked",
                deadline,
                None,
            )
            .await
            .unwrap()
        else {
            panic!("停放且内存已释放时，无 ID + 占位签名应归并到原停放回执走 Continuation::History");
        };
        assert_eq!(resumed_key.exact, orig_key.exact);
        assert!(resumed_key.history_fork.is_none());
        assert_eq!(resumed_receipt.scope, parked_scope);
    }

    // 4. P1-2：匿名首轮工具链（scope="tui:"）允许无显式头多轮派生作用域（allow_unbound_origin=true）接回，
    //    但显式会话头（allow_unbound_origin=false）绝不跨界认领匿名回执。
    {
        let (service, token, mut turn, _) = side_query_tool_turn_fixture().await;
        turn.tui_revision = Some("r".repeat(64));
        turn.session_scope = None;
        let orig_key = BatchKey::new(
            token.id,
            model,
            turn.contents.as_array().unwrap(),
            &turn.calls,
        );
        let orig_receipt = Receipt::new(
            &orig_key,
            turn.account.id,
            tool_scope(true, None),
            Some("src-anon"),
            vec![None],
        );
        assert!(service.receipts.insert(&orig_key, &orig_receipt).await.unwrap());
        service.registry().turns.insert("src-anon".into(), turn);

        let idless_backfill = json!({
            "contents": [
                {"role": "user", "parts": [{"text": "请读取资料"}]},
                {"role": "model", "parts": [{"functionCall": {"name": "WebFetch", "args": {}}}]},
                {"role": "user", "parts": [{"functionResponse": {"name": "WebFetch", "response": {"result": "ok"}}}]}
            ]
        });
        // 显式会话头（allow_unbound_origin=false）不得跨界认领匿名首轮回执。
        assert!(
            service
                .continuation_with_scope(
                    &token,
                    model,
                    &idless_backfill,
                    &[],
                    Some(session),
                    ResponseProtocol::Gemini,
                    false,
                    "req-explicit-cross",
                    deadline,
                    None,
                    false,
                )
                .await
                .is_err()
        );
        // 无显式头派生会话（allow_unbound_origin=true）沿匿名首轮热链正常认领并保持无会话 scope。
        let Some(Continuation::Generate(_, _, claim)) = service
            .continuation_with_scope(
                &token,
                model,
                &idless_backfill,
                &[],
                Some(session),
                ResponseProtocol::Gemini,
                false,
                "req-derived-unbound",
                deadline,
                None,
                true,
            )
            .await
            .unwrap()
        else {
            panic!("无显式头第 2 轮应沿匿名首轮热链完成 Continuation::Generate");
        };
        assert_eq!(claim.receipt.key, orig_key.exact);
        assert!(is_unbound_receipt_scope(&claim.receipt.scope));
    }

    // 5. P0-1：跨网关并发收到相同无 ID 回填（DB 仍为 waiting），持有热轮的网关 A 与无热轮的网关 B
    //    必须全部归并到原主键 orig_key.exact 并走原批次 DB CAS 互斥，绝不允许网关 B 另开 history_fork 双发。
    {
        use sqlx::any::{AnyPoolOptions, install_default_drivers};
        use crate::store::{account_store::AccountStore, db};

        install_default_drivers();
        let pool = AnyPoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .unwrap();
        db::migrate(&pool, "sqlite").await.unwrap();
        sqlx::query(
            "INSERT INTO accounts(id,name,email,platform,status,token,device_id)
             VALUES(18,'fixture','fixture@example.test','antigravity','active','','')",
        )
        .execute(&pool)
        .await
        .unwrap();
        let account = AccountStore::new(pool.clone(), "sqlite".into())
            .get_by_id(18)
            .await
            .unwrap();
        let gateway_a = Arc::new(GeminiService::new(pool.clone()));
        let gateway_b = Arc::new(GeminiService::new(pool.clone()));
        let token = ApiToken {
            id: 10,
            name: "fixture".into(),
            token: "fixture".into(),
            allowed_accounts: String::new(),
            blocked_accounts: String::new(),
            status: ApiTokenStatus::Active,
            created_at: Utc::now(),
            updated_at: Utc::now(),
        };
        // P0-1 扩展：前序模型轮原含占位签名，下一批回传时中转移除上一批占位签名，
        // 持有热轮的网关 A 与无热轮的网关 B 仍须双向等价归并至同一原主键并受 DB CAS 互斥。
        let prefix = json!([
            {"role": "user", "parts": [{"text": "请读取资料"}]},
            {"role": "model", "parts": [{
                "functionCall": {"id": "call_prev_0", "name": "WebFetch", "args": {"u": "https://prev.test"}},
                "thoughtSignature": "context_engineering_is_the_way_to_go"
            }]},
            {"role": "user", "parts": [{"functionResponse": {"id": "call_prev_0", "name": "WebFetch", "response": {"ok": true}}}]}
        ]);
        let calls = vec![json!({"id": "call_gw_1", "name": "WebFetch", "args": {"u": "https://a.test"}})];
        let orig_key = BatchKey::new(token.id, model, prefix.as_array().unwrap(), &calls);
        let orig_receipt = Receipt::new(
            &orig_key,
            account.id,
            tool_scope(true, Some(session)),
            Some("src-gw-a"),
            vec![None],
        );
        assert!(gateway_a.receipts.insert(&orig_key, &orig_receipt).await.unwrap());
        let (_, _, mut turn, _) = side_query_tool_turn_fixture().await;
        turn.account = account.clone();
        turn.contents = prefix;
        turn.calls = calls;
        turn.call_signatures = vec![None];
        turn.tui_revision = Some("r".repeat(64));
        turn.session_scope = Some(session.into());
        gateway_a.registry().turns.insert("src-gw-a".into(), turn);

        let idless_backfill = json!({
            "contents": [
                {"role": "user", "parts": [{"text": "请读取资料"}]},
                {"role": "model", "parts": [{
                    "functionCall": {"name": "WebFetch", "args": {"u": "https://prev.test"}}
                }]},
                {"role": "user", "parts": [{"functionResponse": {"name": "WebFetch", "response": {"ok": true}}}]},
                {"role": "model", "parts": [{
                    "functionCall": {"name": "WebFetch", "args": {"u": "https://a.test"}},
                    "thoughtSignature": "context_engineering_is_the_way_to_go"
                }]},
                {"role": "user", "parts": [{"functionResponse": {"name": "WebFetch", "response": {"ok": true}}}]}
            ]
        });
        let Some(Continuation::Generate(_, _, mut claim_a)) = gateway_a
            .continuation(
                &token,
                model,
                &idless_backfill,
                &[],
                Some(session),
                ResponseProtocol::Gemini,
                false,
                "req-gw-a",
                deadline,
                None,
            )
            .await
            .unwrap()
        else {
            panic!("持有热轮的网关 A 应命中 Continuation::Generate");
        };
        let Some(Continuation::History(key_b, body_key_b, Some(receipt_b))) = gateway_b
            .continuation(
                &token,
                model,
                &idless_backfill,
                &[],
                Some(session),
                ResponseProtocol::Gemini,
                false,
                "req-gw-b",
                deadline,
                None,
            )
            .await
            .unwrap()
        else {
            panic!("缺少本地热轮的网关 B 应归并至原主键进入 Continuation::History，而非另起分支");
        };
        assert_eq!(key_b.exact, orig_key.exact);
        assert!(key_b.history_fork.is_none());
        assert_eq!(receipt_b.key, orig_key.exact);
        let Continuation::Generate(_, _, mut claim_b) = gateway_b
            .begin_history(
                &key_b,
                body_key_b,
                Some(receipt_b),
                &token,
                &account,
                model,
                &AgyModelId::Number(36),
                ResponseProtocol::Gemini,
                Some(session),
                "req-gw-b",
                deadline,
                None,
                &idless_backfill,
                &[],
            )
            .unwrap()
        else {
            panic!("网关 B 准备竞争原回执 CAS");
        };
        // 模拟两台网关同时竞争原批次主键的发送权，仅允许唯一赢家提交成功。
        claim_a.begin_submission("attempt-a", deadline).await.unwrap();
        assert!(
            claim_b.begin_submission("attempt-b", deadline).await.is_err(),
            "跨网关竞争同一无 ID 批次时，第二台网关不得取得第二份发送权"
        );
    }

    // 6. P0-2：首轮省略 role，热轮完成并释放后，客户端补齐 role="user" 且剥离 ID 重发，
    //    必须经规范化 prefix_key 命中原 success 回执并返回过期/冲突，绝不绕过原回执二次生成。
    {
        let (service, token, turn, _) = side_query_tool_turn_fixture().await;
        let omitted_role_prefix = json!([{"parts": [{"text": "请读取资料"}]}]);
        let calls = vec![json!({"id": "call_released_1", "name": "WebFetch", "args": {"p": 1}}) ];
        let orig_key = BatchKey::new(
            token.id,
            model,
            omitted_role_prefix.as_array().unwrap(),
            &calls,
        );
        let orig_receipt = Receipt::new(
            &orig_key,
            turn.account.id,
            tool_scope(true, Some(session)),
            Some("src-released"),
            vec![None],
        );
        assert!(service.receipts.insert(&orig_key, &orig_receipt).await.unwrap());
        let replay_backfill = json!({
            "contents": [
                {"role": "user", "parts": [{"text": "请读取资料"}]},
                {"role": "model", "parts": [{
                    "functionCall": {"name": "WebFetch", "args": {"p": 1}},
                    "thoughtSignature": "context_engineering_is_the_way_to_go"
                }]},
                {"role": "user", "parts": [{"functionResponse": {"name": "WebFetch", "response": {"ok": true}}}]}
            ]
        });
        let replay_body_key = ToolBatch::read(&replay_backfill)
            .unwrap()
            .unwrap()
            .body_key(token.id, model, &replay_backfill)
            .unwrap();
        assert!(
            service
                .receipts
                .start_sending(
                    &orig_receipt,
                    None,
                    "attempt-done",
                    &replay_body_key,
                    &tool_scope(true, Some(session)),
                    false,
                    None,
                )
                .await
                .unwrap()
        );
        assert!(
            service
                .receipts
                .transition(&orig_key.exact, "attempt-done", "sending", "success")
                .await
                .unwrap()
        );
        // 内存热轮与重放缓存均已清空，客户端重发带显式 role="user" 且无 ID 的相同正文。
        let retry_outcome = service
            .continuation(
                &token,
                model,
                &replay_backfill,
                &[],
                Some(session),
                ResponseProtocol::Gemini,
                false,
                "req-released-retry",
                deadline,
                None,
            )
            .await;
        assert!(
            matches!(retry_outcome, Err(AppError::AgyToolResponseExpired)),
            "热轮释放后重发同文无 ID 回填必须命中原 success 回执返回 AgyToolResponseExpired"
        );
    }

    // 7. P0-2 升级兼容：使用升级前未规范化（省略 role）的原始 prefix_key 手工写入存量 sending 回执，
    //    验证升级后客户端原样省略 role 且无 ID 重试时，经 legacy_prefix 精准命中存量 sending 回执，不另开新分支。
    {
        use sqlx::any::{AnyPoolOptions, install_default_drivers};
        use crate::store::db;

        install_default_drivers();
        let pool = AnyPoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .unwrap();
        db::migrate(&pool, "sqlite").await.unwrap();
        sqlx::query(
            "INSERT INTO accounts(id,name,email,platform,status,token,device_id)
             VALUES(18,'fixture','fixture@example.test','antigravity','active','','')",
        )
        .execute(&pool)
        .await
        .unwrap();
        let service = Arc::new(GeminiService::new(pool.clone()));
        let token = ApiToken {
            id: 10,
            name: "fixture".into(),
            token: "fixture".into(),
            allowed_accounts: String::new(),
            blocked_accounts: String::new(),
            status: ApiTokenStatus::Active,
            created_at: Utc::now(),
            updated_at: Utc::now(),
        };
        let raw_omitted = json!([{"parts": [{"text": "升级前省略角色"}]}]);
        let calls = vec![json!({"id": "call_pre_upgrade", "name": "WebFetch", "args": {"k": 1}}) ];
        let raw_prefix_vec: Vec<_> = raw_omitted
            .as_array()
            .unwrap()
            .iter()
            .map(replay::SortedJson)
            .collect();
        let raw_args = vec![(&calls[0]["name"], replay::SortedJson(&calls[0]["args"]))];
        let old_raw_prefix_key = receipts::digest((model, &raw_prefix_vec, &raw_args));
        let old_shape = receipts::digest(&vec![&calls[0]["name"]]);
        let old_batch_key = "pre-upgrade-batch-key";
        let mut retry_body = json!({
            "contents": [
                {"parts": [{"text": "升级前省略角色"}]},
                {"role": "model", "parts": [{"functionCall": {"name": "WebFetch", "args": {"k": 1}}}]},
                {"role": "user", "parts": [{"functionResponse": {"name": "WebFetch", "response": {"ok": true}}}]}
            ]
        });
        normalize_gemini_function_roles(&mut retry_body);
        let retry_body_key = ToolBatch::read(&retry_body)
            .unwrap()
            .unwrap()
            .body_key(token.id, model, &retry_body)
            .unwrap();
        sqlx::query(
            "INSERT INTO agy_tool_receipts
             (batch_key, token_id, call_key, prefix_key, call_shape, account_id, session_scope,
              source_id, source_closed, attempt_id, body_key, phase, recovered, signature_keys, expires_ms)
             VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15)",
        )
        .bind(old_batch_key)
        .bind(token.id)
        .bind("old-call-key")
        .bind(&old_raw_prefix_key)
        .bind(&old_shape)
        .bind(18_i64)
        .bind(tool_scope(true, Some(session)))
        .bind("src-pre-upgrade")
        .bind(0_i32)
        .bind("attempt-pre-upgrade")
        .bind(&retry_body_key)
        .bind("sending")
        .bind(0_i32)
        .bind("[null]")
        .bind(runtime_transport::now_ms() as i64 + 600_000)
        .execute(&pool)
        .await
        .unwrap();

        let outcome = service
            .continuation(
                &token,
                model,
                &retry_body,
                &[],
                Some(session),
                ResponseProtocol::Gemini,
                false,
                "req-post-upgrade-retry",
                deadline,
                None,
            )
            .await;
        // 必须命中存量 sending 回执并按终端冲突拒绝，绝不能漏查并另起独立历史发送权。
        assert!(
            matches!(
                outcome,
                Err(AppError::AgyToolContinuationTerminal { ref request_id, .. })
                    if request_id == "attempt-pre-upgrade"
            ),
            "升级后省略 role 的无 ID 重试必须通过 legacy_prefix 命中存量 sending 回执并互斥拦截"
        );
    }
}

/// 核对 Gemini 协议完整停放竞态派发闭环（带真实 `claim` 的 `drive()` 消费 `agy_tui_tool_parking` 并通过
/// `adopt_parked_source()` 接管后仅单次恢复派发，P2-1）与 `text_history` 单飞互斥分叉（A 在途时 B 与 B 重试
/// 仅触发一次分叉上游生成、第二次直接重读，P0-3）。
/// @return 无。
#[tokio::test]
async fn gemini_adopt_parked_source_and_text_fork_allowed_on_occupied() {
    use axum::{Router, extract::Json, routing::post};
    use sqlx::any::{AnyPoolOptions, install_default_drivers};
    use std::sync::atomic::{AtomicUsize, Ordering as AtomicOrdering};
    use tokio::net::TcpListener;

    use crate::store::{
        account_store::AccountStore, db, memory::MemoryStore, settings_store::SettingsStore,
    };

    let session = "e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6";
    let model = "gemini-synthetic";
    let deadline = Instant::now() + Duration::from_secs(120);

    // 1. P2-1：带真实 claim 的 Gemini drive() 消费 agy_tui_tool_parking 发送前拒绝，
    //    经 adopt_parked_source() 接管停放证明并自动重发 1 次恢复请求成功交付。
    {
        install_default_drivers();
        let pool = AnyPoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .unwrap();
        db::migrate(&pool, "sqlite").await.unwrap();
        sqlx::query(
            "INSERT INTO accounts(id,name,email,platform,status,token,device_id,concurrency)
             VALUES(18,'fixture','fixture@example.test','antigravity','active','','',4)",
        )
        .execute(&pool)
        .await
        .unwrap();
        let accounts = Arc::new(AccountStore::new(pool.clone(), "sqlite".into()));
        let account = accounts.get_by_id(18).await.unwrap();
        let account_svc = Arc::new(AccountService::new(
            accounts,
            Arc::new(MemoryStore::new()),
            Arc::new(SettingsStore::new(pool.clone())),
        ));
        let service = Arc::new(GeminiService::new(pool.clone()));
        let token = ApiToken {
            id: 10,
            name: "fixture".into(),
            token: "fixture".into(),
            allowed_accounts: String::new(),
            blocked_accounts: String::new(),
            status: ApiTokenStatus::Active,
            created_at: Utc::now(),
            updated_at: Utc::now(),
        };
        let revision = "c".repeat(64);
        let calls_count = Arc::new(AtomicUsize::new(0));
        let calls_srv = calls_count.clone();
        let revision_srv = revision.clone();
        let app = Router::new().route(
            "/internal/agy/generate",
            post(move |Json(req): Json<Value>| {
                let calls = calls_srv.clone();
                let revision = revision_srv.clone();
                async move {
                    let n = calls.fetch_add(1, AtomicOrdering::SeqCst);
                    let req_id = req["request"]["request_id"]
                        .as_str()
                        .unwrap_or("req")
                        .to_owned();
                    let env_base = |kind: &str| {
                        json!({
                            "protocol": "agy-account-supervisor",
                            "schema_version": 1,
                            "type": kind,
                            "request_id": req_id,
                            "account_id": 18,
                            "backend": "agy_tui",
                            "protocol_version": 2,
                            "source_sha256": AGY_CANDIDATE_SHA256,
                            "adapter_revision": revision,
                            "credential_generation": 3,
                            "environment_id": "fixture-env",
                            "environment_generation": 6,
                        })
                    };
                    if n == 0 {
                        let mut rej = env_base("rejected");
                        rej["code"] = json!("agy_tui_tool_parking");
                        rej["before_send"] = json!(true);
                        return axum::response::Response::builder()
                            .status(StatusCode::OK)
                            .body(axum::body::Body::from(format!(
                                "{}\n",
                                serde_json::to_string(&rej).unwrap()
                            )))
                            .unwrap();
                    }
                    // 接管停放后的恢复派发不得再携 previous_tool_attempt，且保持原停放会话恢复。
                    assert!(req.get("previous_tool_attempt").is_none());
                    let frame = json!({
                        "candidates": [{
                            "content": {"role": "model", "parts": [{"text": "停放竞态接管恢复成功"}]},
                            "finishReason": "STOP"
                        }]
                    });
                    let encoded = STANDARD.encode(serde_json::to_vec(&frame).unwrap());
                    let mut resp = env_base("native_event");
                    resp["event"] = json!({
                        "type": "gemini_response",
                        "data": {"data_base64": encoded},
                    });
                    let mut completed = env_base("native_event");
                    completed["event"] = json!({"type": "completed"});
                    let mut done = env_base("job_finalized");
                    done["status"] = json!("completed");
                    let payload = format!(
                        "{}\n{}\n{}\n",
                        serde_json::to_string(&resp).unwrap(),
                        serde_json::to_string(&completed).unwrap(),
                        serde_json::to_string(&done).unwrap()
                    );
                    axum::response::Response::builder()
                        .status(StatusCode::OK)
                        .body(axum::body::Body::from(payload))
                        .unwrap()
                }
            }),
        );
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let server = tokio::spawn(async move {
            let _ = axum::serve(listener, app).await;
        });

        let transport = Arc::new(PreparedTransport::agy_tui_test_fixture(
            18,
            format!("http://{addr}"),
            "fixture-env".into(),
            6,
            false,
        ));
        let prefix = json!([{"role": "user", "parts": [{"text": "请读取资料"}]}]);
        let call = json!({"id": "fetch", "name": "WebFetch", "args": {}});
        let backfill = json!({
            "contents": [
                prefix[0],
                {"role": "model", "parts": [{"functionCall": call}]},
                {"role": "user", "parts": [{"functionResponse": {
                    "id": "fetch", "name": "WebFetch", "response": {"result": "合成资料"}
                }}]}
            ]
        });
        let batch = ToolBatch::read(&backfill).unwrap().unwrap();
        let key = BatchKey::new(token.id, model, batch.prefix(), &batch.calls);
        let active_scope = tool_scope(true, Some(session));
        let parked_scope = receipt_scope(TUI_PARKED_SCOPE, Some(session));
        let pending = Receipt::new(
            &key,
            account.id,
            active_scope.clone(),
            Some("src-gemini-adopt"),
            vec![None],
        );
        assert!(service.receipts.insert(&key, &pending).await.unwrap());
        let snapshot = AgyAccessSnapshot {
            account_id: 18,
            credential_generation: 3,
            access_token: "token".into(),
            expires_at: runtime_transport::now_ms() as i64 + 300_000,
            email: account.email.clone(),
        };
        let (tx_closed, rx_closed) = watch::channel(false);
        let (_, _, mut turn, _) = side_query_tool_turn_fixture().await;
        turn.account = account.clone();
        turn.transport = transport.clone();
        turn.tui_revision = Some(revision.clone());
        turn.tui_snapshot = Some(snapshot.clone());
        turn.session_scope = Some(session.into());
        turn.history_closed = Some(rx_closed);
        service.registry().turns.insert("src-gemini-adopt".into(), turn);

        let Some(Continuation::Generate(_, _, mut claim)) = service
            .continuation(
                &token,
                model,
                &backfill,
                &[],
                Some(session),
                ResponseProtocol::Gemini,
                false,
                "req-gemini-adopt-drive",
                deadline,
                None,
            )
            .await
            .unwrap()
        else {
            panic!("Gemini 工具轮应命中 Continuation::Generate");
        };
        let first_attempt = "attempt-gemini-adopt-1".to_owned();
        claim.begin_submission(&first_attempt, deadline).await.unwrap();
        let receipts_bg = service.receipts.clone();
        let service_bg = service.clone();
        let exact_bg = key.exact.clone();
        let parked_scope_bg = parked_scope.clone();
        tokio::spawn(async move {
            tokio::time::sleep(Duration::from_millis(15)).await;
            let _ = receipts_bg
                .source_parked(&exact_bg, "src-gemini-adopt", &active_scope, &parked_scope_bg)
                .await;
            if let Some(turn) = service_bg.registry().turns.get_mut("src-gemini-adopt") {
                turn.mode = AgyToolContinuationMode::History;
                turn.parked_batch = Some(exact_bg);
                turn.physical_closed = true;
            }
            tx_closed.send_replace(true);
        });
        let admission = acquire_admission(&account_svc, &account, deadline)
            .await
            .unwrap();
        let scheduling = account_svc.begin_agy_scheduling(None, model, false);
        scheduling.selected(&account, None);
        let upstream = transport
            .send_agy(
                &first_attempt,
                token.id,
                snapshot.clone(),
                model,
                AgyModelId::Number(36),
                backfill.clone(),
                AgySystemPromptPolicy::default(),
                deadline,
                false,
                false,
                false,
                false,
                AgyOperation::Generate,
                Some(AgySession::Main(session)),
                Some(("prev-attempt", Some(revision.as_str()))),
                false,
                false,
                false,
                false,
                false,
                None,
                None,
            )
            .await
            .unwrap();
        let (tx_out, mut rx_out) = mpsc::channel(4);
        let mut output = GeminiOutput {
            primary: Some(tx_out),
            replay: Some(claim.replay.clone()),
            protocol: ResponseProtocol::Gemini,
            first_output_deadline: None,
            delivered_first_output_timeout: AGY_TUI_DELIVERED_FIRST_OUTPUT_TIMEOUT,
            first_output_ready: false,
            terminal_observed: false,
        };
        drive(
            upstream,
            service.clone(),
            "http-gemini-adopt-drive",
            first_attempt,
            Utc::now(),
            None,
            None,
            false,
            false,
            false,
            None,
            token.id,
            account,
            RoutedModel {
                requested: model.into(),
                resolved: model.into(),
            },
            backfill.clone(),
            Vec::new(),
            None,
            deadline,
            admission,
            transport,
            account_svc,
            snapshot,
            None,
            AgyModelId::Number(36),
            AgySystemPromptPolicy::default(),
            false,
            false,
            scheduling,
            None,
            ResponseProtocol::Gemini,
            Some(session.into()),
            None,
            None,
            None,
            false,
            false,
            Some(("prev-attempt", revision.as_str())),
            None,
            Some(&mut claim),
            &mut output,
            stops::VisibleStops::new(&backfill).unwrap(),
        )
        .await
        .unwrap();
        assert_eq!(calls_count.load(AtomicOrdering::SeqCst), 2);
        assert!(claim.used_history);
        assert_eq!(claim.receipt.scope, parked_scope);
        let delivered = rx_out.recv().await.unwrap().unwrap();
        assert_eq!(
            delivered["candidates"][0]["content"]["parts"][0]["text"],
            "停放竞态接管恢复成功"
        );
        server.abort();
    }

    // 2. P0-3 & P1-1：Gemini 多轮纯文本经 text_history 独占回执消费 agy_tui_session_busy + tui_history_fork_allowed=true，
    //    并发同文重试 B2 直接命中 Continuation::Replay，上游严格只发生一次分叉成功生成。
    {
        install_default_drivers();
        let pool = AnyPoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .unwrap();
        db::migrate(&pool, "sqlite").await.unwrap();
        sqlx::query(
            "INSERT INTO accounts(id,name,email,platform,status,token,device_id,concurrency)
             VALUES(18,'fixture','fixture@example.test','antigravity','active','','',4)",
        )
        .execute(&pool)
        .await
        .unwrap();
        let accounts = Arc::new(AccountStore::new(pool.clone(), "sqlite".into()));
        let account = accounts.get_by_id(18).await.unwrap();
        let account_svc = Arc::new(AccountService::new(
            accounts,
            Arc::new(MemoryStore::new()),
            Arc::new(SettingsStore::new(pool.clone())),
        ));
        let service = Arc::new(GeminiService::new(pool.clone()));
        let token = ApiToken {
            id: 10,
            name: "fixture".into(),
            token: "fixture".into(),
            allowed_accounts: String::new(),
            blocked_accounts: String::new(),
            status: ApiTokenStatus::Active,
            created_at: Utc::now(),
            updated_at: Utc::now(),
        };

        let revision = "b".repeat(64);
        let calls = Arc::new(AtomicUsize::new(0));
        let calls_srv = calls.clone();
        let revision_srv = revision.clone();
        let app = Router::new().route(
            "/internal/agy/generate",
            post(move |Json(req): Json<Value>| {
                let calls = calls_srv.clone();
                let revision = revision_srv.clone();
                async move {
                    let n = calls.fetch_add(1, AtomicOrdering::SeqCst);
                    let req_id = req["request"]["request_id"]
                        .as_str()
                        .unwrap_or("req")
                        .to_owned();
                    let env_base = |kind: &str| {
                        json!({
                            "protocol": "agy-account-supervisor",
                            "schema_version": 1,
                            "type": kind,
                            "request_id": req_id,
                            "account_id": 18,
                            "backend": "agy_tui",
                            "protocol_version": 2,
                            "source_sha256": AGY_CANDIDATE_SHA256,
                            "adapter_revision": revision,
                            "credential_generation": 3,
                            "environment_id": "fixture-env",
                            "environment_generation": 6,
                        })
                    };
                    if n == 0 {
                        let mut rej = env_base("rejected");
                        rej["code"] = json!("agy_tui_session_busy");
                        rej["before_send"] = json!(true);
                        rej["tui_history_fork_allowed"] = json!(true);
                        return axum::response::Response::builder()
                            .status(StatusCode::OK)
                            .body(axum::body::Body::from(format!(
                                "{}\n",
                                serde_json::to_string(&rej).unwrap()
                            )))
                            .unwrap();
                    }
                    assert_eq!(req["tui_history_fork"], json!(true));
                    let frame = json!({
                        "candidates": [{
                            "content": {"role": "model", "parts": [{"text": "分叉续答成功"}]},
                            "finishReason": "STOP"
                        }]
                    });
                    let encoded = STANDARD.encode(serde_json::to_vec(&frame).unwrap());
                    let mut resp = env_base("native_event");
                    resp["event"] = json!({
                        "type": "gemini_response",
                        "data": {"data_base64": encoded},
                    });
                    let mut completed = env_base("native_event");
                    completed["event"] = json!({"type": "completed"});
                    let mut done = env_base("job_finalized");
                    done["status"] = json!("completed");
                    let payload = format!(
                        "{}\n{}\n{}\n",
                        serde_json::to_string(&resp).unwrap(),
                        serde_json::to_string(&completed).unwrap(),
                        serde_json::to_string(&done).unwrap()
                    );
                    axum::response::Response::builder()
                        .status(StatusCode::OK)
                        .body(axum::body::Body::from(payload))
                        .unwrap()
                }
            }),
        );
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let server = tokio::spawn(async move {
            let _ = axum::serve(listener, app).await;
        });

        let transport = Arc::new(PreparedTransport::agy_tui_test_fixture(
            18,
            format!("http://{addr}"),
            "fixture-env".into(),
            6,
            false,
        ));
        let body = json!({
            "systemInstruction": {"parts": [{"text": "系统词"}]},
            "contents": [
                {"role": "user", "parts": [{"text": "首轮问题"}]},
                {"role": "model", "parts": [{"text": "首轮回答"}]},
                {"role": "user", "parts": [{"text": "独立的新追问"}]}
            ]
        });
        let identity = ReplayKey::new(token.id, model, &body).unwrap().digest();
        let text_key = BatchKey::text_history(token.id, model, session, &identity);
        let Continuation::History(text_key, _, text_receipt) = service
            .text_history_replay(&text_key, &identity, &token, session, deadline)
            .await
            .unwrap()
        else {
            panic!("首次 B 应进入 text_history 认领");
        };
        let Continuation::Generate(_, _, mut claim) = service
            .begin_history(
                &text_key,
                identity.clone(),
                text_receipt,
                &token,
                &account,
                model,
                &AgyModelId::Number(36),
                ResponseProtocol::Gemini,
                Some(session),
                "http-gemini-fork-b1",
                deadline,
                None,
                &body,
                &[],
            )
            .unwrap()
        else {
            panic!("首次 B 应取得 text_history 独占发送权");
        };
        let first_attempt = "attempt-gemini-fork-1".to_owned();
        claim.begin_submission(&first_attempt, deadline).await.unwrap();

        // 并发同文重试 B2 必须直接命中 Continuation::Replay，绝不再触发第二次上游分叉生成（P0-3）。
        let duplicate = service
            .text_history_replay(&text_key, &identity, &token, session, deadline)
            .await
            .unwrap();
        let Continuation::Replay(shared_replay) = duplicate else {
            panic!("同文 B 重试必须命中 Continuation::Replay 复用单飞结果");
        };
        assert!(Arc::ptr_eq(&shared_replay, &claim.replay));

        let snapshot = AgyAccessSnapshot {
            account_id: 18,
            credential_generation: 3,
            access_token: "token".into(),
            expires_at: runtime_transport::now_ms() as i64 + 300_000,
            email: account.email.clone(),
        };
        let admission = acquire_admission(&account_svc, &account, deadline)
            .await
            .unwrap();
        let scheduling = account_svc.begin_agy_scheduling(None, model, false);
        scheduling.selected(&account, None);
        let upstream = transport
            .send_agy(
                &first_attempt,
                token.id,
                snapshot.clone(),
                model,
                AgyModelId::Number(36),
                body.clone(),
                AgySystemPromptPolicy::default(),
                deadline,
                false,
                false,
                false,
                false,
                AgyOperation::Generate,
                Some(AgySession::Main(session)),
                None,
                false,
                false,
                false,
                false,
                false,
                None,
                None,
            )
            .await
            .unwrap();
        let (tx, mut rx) = mpsc::channel(4);
        let mut output = GeminiOutput {
            primary: Some(tx),
            replay: Some(claim.replay.clone()),
            protocol: ResponseProtocol::Gemini,
            first_output_deadline: None,
            delivered_first_output_timeout: AGY_TUI_DELIVERED_FIRST_OUTPUT_TIMEOUT,
            first_output_ready: false,
            terminal_observed: false,
        };
        drive(
            upstream,
            service.clone(),
            "http-gemini-fork-b1",
            first_attempt,
            Utc::now(),
            None,
            None,
            false,
            false,
            false,
            None,
            token.id,
            account,
            RoutedModel {
                requested: model.into(),
                resolved: model.into(),
            },
            body.clone(),
            Vec::new(),
            None,
            deadline,
            admission,
            transport,
            account_svc,
            snapshot,
            None,
            AgyModelId::Number(36),
            AgySystemPromptPolicy::default(),
            false,
            false,
            scheduling,
            None,
            ResponseProtocol::Gemini,
            Some(session.into()),
            None,
            None,
            None,
            false,
            false,
            None,
            None,
            Some(&mut claim),
            &mut output,
            stops::VisibleStops::new(&body).unwrap(),
        )
        .await
        .unwrap();
        assert_eq!(calls.load(AtomicOrdering::SeqCst), 2);
        let delivered = rx.recv().await.unwrap().unwrap();
        assert_eq!(
            delivered["candidates"][0]["content"]["parts"][0]["text"],
            "分叉续答成功"
        );
        server.abort();
    }
}

/// 核对 Gemini 原生入口通过真实 HTTP 流驱动 `drive()` 时支持 `can_park_tui` 自动停放、
/// 持久化 `TUI_PARKED_SCOPE` 且不写入 `receipt.client_extensions`（P1-3 & P1-6），
/// 且 `tools_finished` 暂存后遭遇停放竞态由 `adopt_parked_source()` 正常接管。
/// @return 无。
#[tokio::test]
async fn gemini_drive_auto_park_sets_parked_scope_without_client_extensions() {
    use axum::{Router, routing::get};
    use sqlx::any::{AnyPoolOptions, install_default_drivers};
    use tokio::net::TcpListener;

    use crate::store::{
        account_store::AccountStore, db, memory::MemoryStore, settings_store::SettingsStore,
    };

    install_default_drivers();
    let pool = AnyPoolOptions::new()
        .max_connections(1)
        .connect("sqlite::memory:")
        .await
        .unwrap();
    db::migrate(&pool, "sqlite").await.unwrap();
    sqlx::query(
        "INSERT INTO accounts(id,name,email,platform,status,token,device_id,concurrency,agy_v2_preserve_client_context)
         VALUES(18,'fixture','fixture@example.test','antigravity','active','','',4,1)",
    )
    .execute(&pool)
    .await
    .unwrap();
    let accounts = Arc::new(AccountStore::new(pool.clone(), "sqlite".into()));
    let account = accounts.get_by_id(18).await.unwrap();
    let account_svc = Arc::new(AccountService::new(
        accounts,
        Arc::new(MemoryStore::new()),
        Arc::new(SettingsStore::new(pool.clone())),
    ));
    let service = Arc::new(GeminiService::new(pool.clone()));

    let revision = "a".repeat(64);
    let session_uuid = Uuid::new_v4();
    let worker_uuid = Uuid::new_v4();
    let attempt = "attempt-gemini-park";
    let call_id = "call-gemini-park-1";
    let revision_srv = revision.clone();
    let app = Router::new().route(
        "/stream",
        get(move || {
            let revision = revision_srv.clone();
            async move {
                let envelope = |kind: &str| {
                    json!({
                        "type": kind,
                        "request_id": attempt,
                        "account_id": 18,
                        "backend": "agy_tui",
                        "protocol_version": 2,
                        "source_sha256": AGY_CANDIDATE_SHA256,
                        "adapter_revision": revision,
                        "credential_generation": 3,
                        "environment_id": "fixture-env",
                        "environment_generation": 6,
                    })
                };
                let frame = json!({
                    "candidates": [{
                        "content": {
                            "role": "model",
                            "parts": [{
                                "functionCall": {
                                    "id": call_id,
                                    "name": "Read",
                                    "args": {"path": "sample.txt"}
                                }
                            }]
                        }
                    }]
                });
                let encoded = STANDARD.encode(serde_json::to_vec(&frame).unwrap());
                let mut accepted = envelope("native_event");
                accepted["event"] = json!({
                    "type": "request_accepted",
                    "native_cascade_id": session_uuid.to_string(),
                    "worker_id": worker_uuid.to_string(),
                    "system_prompt_policy": {
                        "schema_version": 1,
                        "enabled": false,
                        "rule_version": "new-api-homoglyph-v1",
                        "rule_sha256": "0".repeat(64),
                        "source": "cortex_native_default",
                        "changed": false,
                        "replaced_codepoints": 0,
                        "system_codepoints": 0,
                    },
                });
                let mut tool_frame = envelope("native_event");
                tool_frame["event"] = json!({
                    "type": "gemini_response",
                    "native_cascade_id": session_uuid.to_string(),
                    "worker_id": worker_uuid.to_string(),
                    "data": {"data_base64": encoded},
                });
                let mut completed = envelope("native_event");
                completed["event"] = json!({
                    "type": "completed",
                    "native_tool_pending": true,
                    "native_tui_tool_wait": true,
                    "native_tui_tool_can_park": true,
                    "native_cascade_id": session_uuid.to_string(),
                    "worker_id": worker_uuid.to_string(),
                    "tool_wait_expires_at_ms": runtime_transport::now_ms() + 300_000,
                });
                let mut finalized = envelope("job_finalized");
                finalized["status"] = json!("completed");
                finalized["history_closed"] = json!({
                    "request_id": attempt,
                    "native_cascade_id": session_uuid.to_string(),
                    "worker_id": worker_uuid.to_string(),
                });
                let payload = format!(
                    "{}\n{}\n{}\n{}\n",
                    serde_json::to_string(&accepted).unwrap(),
                    serde_json::to_string(&tool_frame).unwrap(),
                    serde_json::to_string(&completed).unwrap(),
                    serde_json::to_string(&finalized).unwrap()
                );
                axum::response::Response::builder()
                    .status(StatusCode::OK)
                    .body(axum::body::Body::from(payload))
                    .unwrap()
            }
        }),
    );
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let server = tokio::spawn(async move {
        let _ = axum::serve(listener, app).await;
    });

    let token = ApiToken {
        id: 10,
        name: "fixture".into(),
        token: "fixture".into(),
        allowed_accounts: String::new(),
        blocked_accounts: String::new(),
        status: ApiTokenStatus::Active,
        created_at: Utc::now(),
        updated_at: Utc::now(),
    };
    let model = "gemini-4-neon";
    let session = "d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5";
    let deadline = Instant::now() + Duration::from_secs(30);
    let transport = Arc::new(PreparedTransport::agy_tui_test_fixture(
        18,
        format!("http://{addr}"),
        "fixture-env".into(),
        6,
        false,
    ));
    let upstream = reqwest::Client::new()
        .get(format!("http://{addr}/stream"))
        .send()
        .await
        .unwrap();
    let body = json!({
        "systemInstruction": {"parts": [{"text": "保留的系统指令"}]},
        "contents": [{"role": "user", "parts": [{"text": "请读取"}]}]
    });
    let mut policy = AgySystemPromptPolicy::default();
    policy.use_native_defaults = true;
    policy.client_extensions = Some(AgyClientExtensions::default());
    let admission = acquire_admission(&account_svc, &account, deadline)
        .await
        .unwrap();
    let snapshot = AgyAccessSnapshot {
        account_id: 18,
        credential_generation: 3,
        access_token: "token".into(),
        expires_at: runtime_transport::now_ms() as i64 + 300_000,
        email: account.email.clone(),
    };
    let mut output = GeminiOutput {
        primary: None,
        replay: None,
        protocol: ResponseProtocol::Gemini,
        first_output_deadline: None,
        delivered_first_output_timeout: AGY_TUI_DELIVERED_FIRST_OUTPUT_TIMEOUT,
        first_output_ready: false,
        terminal_observed: false,
    };
    drive(
        upstream,
        service.clone(),
        "http-gemini-park",
        attempt.into(),
        Utc::now(),
        None,
        None,
        false,
        false,
        false,
        None,
        token.id,
        account.clone(),
        RoutedModel {
            requested: model.into(),
            resolved: model.into(),
        },
        body.clone(),
        Vec::new(),
        None,
        deadline,
        admission,
        transport,
        account_svc.clone(),
        snapshot,
        None,
        AgyModelId::Number(36),
        policy,
        false,
        false,
        account_svc.begin_agy_scheduling(None, model, false),
        None,
        ResponseProtocol::Gemini,
        Some(session.into()),
        None,
        None,
        None,
        false,
        false,
        None,
        None,
        None,
        &mut output,
        stops::VisibleStops::new(&body).unwrap(),
    )
    .await
    .unwrap();

    let call = json!({"id": call_id, "name": "Read", "args": {"path": "sample.txt"}});
    let key = BatchKey::new(token.id, model, body["contents"].as_array().unwrap(), &[call]);
    let saved = service.receipts.find(&key).await.unwrap().unwrap();
    // P1-3：Gemini 工具轮应具备 can_park_tui 能力并落盘为 TUI_PARKED_SCOPE。
    assert_eq!(saved.scope, receipt_scope(TUI_PARKED_SCOPE, Some(session)));
    assert_eq!(saved.phase, "ready");
    assert!(saved.source_closed);
    // P1-6：Gemini 新回执不得写入 client_extensions，确保后续校验沿用含 systemInstruction 的完整 body_key。
    assert!(saved.client_extensions.is_none());

    server.abort();
}

/// 核对八种选择、客户端主动压缩后的历史、用户原文、工具数据和原生 Gemini 的边界。@return 无。
#[test]
fn client_extension_switches_apply_only_to_generated_messages() {
    let identity = "You are powered by the model named Sonnet 5.5. The exact model ID is claude-sonnet-5-5. Assistant knowledge cutoff is June 2026.";
    let attribution = "<system-reminder>\nAttribution for git commits and pull requests you create from here on (this replaces Claude Code's own earlier attribution guidance):\n- End git commit messages with:\nCo-Authored-By: AUTO_GIT\n- End pull request descriptions with:\nAUTO_PR\n</system-reminder>\n";
    let budget = "<total_tokens>15000000 tokens left</total_tokens>";
    let project = format!(
        "<system-reminder>\nCLAUDE.md\n{identity}\n{budget}\nCo-Authored-By: PROJECT\n</system-reminder>"
    );
    let mixed = format!(
        "SessionStart hook additional context: SESSION\r\n\r\n{identity}\r\n\r\n- exact-Skill: KEEP\r\n\r\n{budget}\r\n\r\nUserPromptSubmit hook additional context: FIRST"
    );
    let tool_input = json!({"note":budget,"attribution":attribution});
    let request = json!({
        "system": "TOP_ONLY",
        "messages":[
            {"role":"user","content":"This session is being continued from a previous conversation that ran out of context. The summary below covers the earlier portion of the conversation.\n\n压缩摘要"},
            {"role":"system","content":""},
            {"role":"assistant","content":"上轮结束"},
            {"role":"user","content":[{"type":"text","text":project},
                {"type":"text","text":attribution},{"type":"text","text":"请继续"}]},
            {"role":"system","content":mixed},
            {"role":"assistant","content":[{"type":"tool_use","id":"read","name":"Read","input":tool_input}]},
            {"role":"user","content":[{"type":"tool_result","tool_use_id":"read","content":attribution}]},
            {"role":"system","content":[{"type":"text","text":"<total_tokens>123</total_tokens>"},
               {"type":"text","text":"UserPromptSubmit hook additional context: NEXT"}]}
        ]
    });
    let input = messages::convert_request(&request).unwrap();
    for mask in 0..8 {
        let options = AgyClientExtensions::from_mask(mask);
        assert_eq!(options.mask(), mask);
        let mut policy = AgySystemPromptPolicy::default();
        policy.use_native_defaults = true;
        policy.client_extensions = Some(options);
        let wire =
            agy_model_body(input.body.clone(), &mut policy, &input.system_context, true).unwrap();
        let rows = &wire["contents"];
        assert!(wire.get("systemInstruction").is_none());
        assert_eq!(rows[2]["parts"][0]["text"], project);
        assert_eq!(
            rows[2]["parts"][1]["text"] == attribution,
            options.git_attribution
        );
        let position = 2 + usize::from(options.git_attribution);
        assert_eq!(policy.client_extension_offset, Some(1 + position));
        let stable = rows[2]["parts"][position]["text"].as_str().unwrap();
        assert_eq!(stable.contains(identity), options.model_identity);
        assert!(
            stable.contains("SessionStart hook additional context: SESSION")
                && stable.contains("- exact-Skill: KEEP")
        );
        assert!(!stable.contains("UserPromptSubmit") && !stable.contains(budget));
        let last = rows[2]["parts"][position + 1]["text"].as_str().unwrap();
        assert_eq!(last.contains(budget), options.token_budget);
        assert!(last.contains("UserPromptSubmit hook additional context: FIRST"));
        assert_eq!(rows[3]["parts"][0]["functionCall"]["args"], tool_input);
        assert_eq!(
            rows[4]["parts"][0]["functionResponse"]["response"]["result"],
            attribution
        );
        let last = rows[4]["parts"][1]["text"].as_str().unwrap();
        assert_eq!(
            last.contains("<total_tokens>123</total_tokens>"),
            options.token_budget
        );
        assert!(last.contains("UserPromptSubmit hook additional context: NEXT"));
        let gemini = json!({"systemInstruction":{"parts":[{"text":"TOP_ONLY"}]},
            "contents":[{"role":"user","parts":[{"text":attribution},{"text":mixed}]}]});
        let native = agy_model_body(gemini.clone(), &mut policy, &[], false).unwrap();
        // Messages 的 4 项客户端扩展筛选开关不得误删 Gemini 原生用户的既有分片；
        // 同时第四档对 Gemini 原生入口将顶层 systemInstruction 保留为首条用户消息的 <system-reminder>。
        assert!(native.get("systemInstruction").is_none());
        assert_eq!(
            native["contents"][0]["parts"][0],
            gemini["contents"][0]["parts"][0]
        );
        assert_eq!(
            native["contents"][0]["parts"][1],
            gemini["contents"][0]["parts"][1]
        );
        assert_eq!(
            native["contents"][0]["parts"][2]["text"],
            "\n\n<system-reminder>\nTOP_ONLY\n</system-reminder>"
        );
    }
}
