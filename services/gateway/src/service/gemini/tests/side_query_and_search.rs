//! 侧查询、WebSearch 与工具批隔离相关单元测试。

use super::*;

/// 核对旧终态后的追问与原样重试分别持有独立回执。@return 无。
#[tokio::test]
async fn tui_uncertain_tool_receipt_requires_original_results_until_source_closed() {
    use chrono::Utc;
    use sqlx::any::{AnyPoolOptions, install_default_drivers};

    use crate::store::{account_store::AccountStore, db};

    install_default_drivers();
    let pool = AnyPoolOptions::new()
        .max_connections(1)
        .connect("sqlite::memory:")
        .await
        .unwrap();
    db::migrate(&pool, "sqlite").await.unwrap();
    sqlx::query("INSERT INTO accounts(id,name,email,platform,token,device_id) VALUES(18,'fixture','fixture@example.test','antigravity','','')")
        .execute(&pool).await.unwrap();
    let account = AccountStore::new(pool.clone(), "sqlite".into())
        .get_by_id(18)
        .await
        .unwrap();
    let service = Arc::new(GeminiService::new(pool));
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
    let model = "gemini-synthetic";
    let original = json!({"contents":[
        {"role":"user","parts":[{"text":"合成用户请求"}]},
        {"role":"model","parts":[{"functionCall":{"id":"a","name":"Read","args":{}}},
                                  {"functionCall":{"id":"b","name":"Read","args":{}}}]},
        {"role":"user","parts":[{"functionResponse":{"id":"a","name":"Read","response":{"result":"甲"}}},
                                 {"functionResponse":{"id":"b","name":"Read","response":{"result":"乙"}}}]}
    ]});
    let batch = ToolBatch::read(&original).unwrap().unwrap();
    let key = BatchKey::new(token.id, model, batch.prefix(), &batch.calls);
    let mut failed = Receipt::new(
        &key,
        account.id,
        tool_scope(true, Some("fixture")),
        Some("initial"),
        vec![None, None],
    );
    failed.body = batch.body_key(token.id, model, &original).unwrap();
    failed.phase = "failed".into();
    failed.attempt = "expired-continuation".into();
    assert!(service.receipts.insert(&key, &failed).await.unwrap());

    let mut continued = original.clone();
    continued["contents"][2]["parts"]
        .as_array_mut()
        .unwrap()
        .push(json!({"text":"根据结果追问"}));
    let deadline = Instant::now() + Duration::from_secs(10);
    let read = async |token: &ApiToken, body: &Value, session: &str, user_followup| {
        service
            .continuation(
                token,
                model,
                body,
                &[],
                Some(session),
                ResponseProtocol::Messages,
                user_followup,
                "new-root",
                deadline,
                None,
            )
            .await
    };
    assert!(matches!(read(&token, &original, "fixture", false).await,
        Err(AppError::AgyToolContinuationTerminal { request_id, .. }) if request_id == failed.attempt));
    assert!(
        service
            .receipts
            .transition(&key.exact, &failed.attempt, "failed", "sending")
            .await
            .unwrap()
    );
    assert!(matches!(read(&token, &continued, "fixture", false).await,
        Err(AppError::AgyToolContinuationTerminal { request_id, .. }) if request_id == failed.attempt));
    let mut rewrite = original.clone();
    rewrite["contents"][2]["parts"]
        .as_array_mut()
        .unwrap()
        .push(json!({"text":CUT_OFF_REWRITE}));
    assert!(matches!(read(&token, &rewrite, "fixture", false).await,
        Err(AppError::AgyToolContinuationTerminal { request_id, .. }) if request_id == failed.attempt));
    let mut changed = continued.clone();
    changed["contents"][2]["parts"][1]["functionResponse"]["response"]["result"] =
        json!("更换的内容");
    assert!(matches!(
        read(&token, &changed, "fixture", true).await,
        Err(AppError::AgyToolContinuationTerminal { .. })
    ));
    assert!(matches!(
        read(&token, &continued, "foreign", true).await,
        Err(AppError::AgyInput {
            reason: "AGY_TOOL_RESULT_MISMATCH",
            ..
        })
    ));
    let Some(Continuation::History(next, body_key, receipt)) =
        read(&token, &continued, "fixture", true).await.unwrap()
    else {
        panic!("已核对同批次应允许独立追问")
    };
    assert!(next.followup.is_some() && next.exact != key.exact);
    let prepare = |request| {
        service
            .begin_history(
                &next,
                body_key.clone(),
                receipt.clone(),
                &token,
                &account,
                model,
                &AgyModelId::Number(36),
                ResponseProtocol::Messages,
                Some("fixture"),
                request,
                deadline,
                None,
                &continued,
                &[],
            )
            .unwrap()
    };
    let Continuation::Generate(_, _, mut claim) = prepare("new-root") else {
        panic!("独立追问取得一次发送权")
    };
    assert!(claim.tui_tool_followup());
    assert!(claim.tui_tool_history_verified());
    // 原热轮缺失时同一追问改走独立历史，提交不能再声明原会话追问，否则发送器返回 400。
    claim.independent_history = true;
    assert!(claim.verified_tool_input());
    assert!(!claim.tui_tool_followup() && !claim.tui_tool_history_verified());
    claim.independent_history = false;
    assert!(matches!(prepare("duplicate"), Continuation::Replay(_)));
    claim
        .begin_submission("native-followup", deadline)
        .await
        .unwrap();
    assert_eq!(
        service.receipts.find(&key).await.unwrap().unwrap().phase,
        "sending"
    );
    assert!(
        service
            .receipts
            .transition(&key.exact, &failed.attempt, "sending", "failed")
            .await
            .unwrap()
    );
    assert_eq!(
        service.receipts.find(&next).await.unwrap().unwrap().phase,
        "sending"
    );
    claim.restore_unsent().await.unwrap();
    assert!(service.receipts.find(&next).await.unwrap().is_none());

    service
        .receipts
        .source_closed(&key.exact, &failed.source)
        .await
        .unwrap();
    let mut new_tools = continued.clone();
    new_tools["tools"] = json!([{"functionDeclarations":[
        {"name":"NewTool","parameters":{"type":"object"}}
    ]}]);
    // 原提交还没有工具声明时，可以按原正文精确还原，并把本次新目录交给新问题。
    assert!(matches!(
        read(&token, &new_tools, "fixture", true).await.unwrap(),
        Some(Continuation::History(fork, _, _)) if fork.followup.is_some()
    ));
    // 升级前的 retry 只有全文摘要。确认收口、同一原批次、完整配对时可独立导入，
    // 系统词更新不夺走原重试权，也不能重新向原工具交付结果。
    assert!(
        service
            .receipts
            .transition(&key.exact, &failed.attempt, "failed", "retry")
            .await
            .unwrap()
    );
    let mut updated = original.clone();
    updated["generationConfig"] = json!({"maxOutputTokens":2048});
    updated["systemInstruction"] = json!({"parts":[{"text":"更新"}]});
    let Some(Continuation::History(retry, digest, receipt)) =
        read(&token, &updated, "fixture", false).await.unwrap()
    else {
        panic!("原始批次应可重试")
    };
    assert_eq!(retry.exact, key.exact);
    let Continuation::Generate(_, _, legacy) = service
        .begin_history(
            &retry,
            digest,
            receipt,
            &token,
            &account,
            model,
            &AgyModelId::Number(36),
            ResponseProtocol::Messages,
            Some("fixture"),
            "retry",
            deadline,
            None,
            &updated,
            &[],
        )
        .unwrap()
    else {
        panic!("应按当前历史认领一次")
    };
    assert!(legacy.independent_history && legacy.history_only && !legacy.verified_tool_input());
    drop(legacy);
    // 已确认本次生成物理收口后，原有的独立分支恢复仍可用。
    assert!(
        service
            .receipts
            .transition(&key.exact, &failed.attempt, "retry", "orphaned")
            .await
            .unwrap()
    );
    let Some(Continuation::History(independent, _, Some(receipt))) =
        read(&token, &new_tools, "fixture", true).await.unwrap()
    else {
        panic!("合法的新增声明可以随真实追问另开一轮");
    };
    assert!(independent.history_fork.is_some());
    assert_eq!(receipt.account, failed.account);
    assert_eq!(
        service.receipts.find(&key).await.unwrap().unwrap().phase,
        "orphaned"
    );
    assert!(matches!(
        read(&token, &new_tools, "foreign", true).await,
        Err(AppError::AgyInput {
            reason: "AGY_TOOL_RESULT_MISMATCH",
            ..
        })
    ));

    // 原工具回填本身已追加过文字。半截工具出现后，窗口会再加一条独立的「继续」。
    let mut previously_sent = continued.clone();
    for (index, id) in [(0, "submitted-a"), (1, "submitted-b")] {
        previously_sent["contents"][1]["parts"][index]["functionCall"]["id"] = json!(id);
        previously_sent["contents"][2]["parts"][index]["functionResponse"]["id"] = json!(id);
    }
    let batch = ToolBatch::read(&previously_sent).unwrap().unwrap();
    let submitted_key = BatchKey::new(token.id, model, batch.prefix(), &batch.calls);
    let mut submitted = failed.clone();
    submitted.key = submitted_key.exact.clone();
    submitted.shape = submitted_key.shape.clone();
    submitted.body = batch.body_key(token.id, model, &previously_sent).unwrap();
    submitted.attempt = "incomplete-tool-output".into();
    assert!(
        service
            .receipts
            .insert(&submitted_key, &submitted)
            .await
            .unwrap()
    );
    assert!(matches!(
        read(&token, &previously_sent, "fixture", true).await,
        Err(AppError::AgyToolContinuationTerminal { .. })
    ));
    for combined in [false, true] {
        let mut resume = previously_sent.clone();
        if combined {
            resume["contents"][2]["parts"]
                .as_array_mut()
                .unwrap()
                .push(json!({"text":"继续"}));
        } else {
            resume["contents"]
                .as_array_mut()
                .unwrap()
                .push(json!({"role":"user","parts":[{"text":"继续"}]}));
        }
        assert!(matches!(
            read(&token, &resume, "fixture", true).await.unwrap(),
            Some(Continuation::History(fork, _, _)) if fork.followup.is_some()
        ));
        resume["contents"]
            .as_array_mut()
            .unwrap()
            .push(json!({"role":"user","parts":[
                {"inlineData":{"mimeType":"image/png","data":"aW1hZ2U="}},
                {"text":" "},{"text":CUT_OFF_REWRITE}
            ]}));
        assert!(matches!(
            read(&token, &resume, "fixture", true).await.unwrap(),
            Some(Continuation::History(fork, _, _)) if fork.followup.is_some()
        ));
        resume["contents"][2]["parts"][1]["functionResponse"]["response"]["result"] =
            json!("改写旧结果");
        assert!(matches!(
            read(&token, &resume, "fixture", true).await,
            Err(AppError::AgyToolContinuationTerminal { .. })
        ));
    }
    service
        .receipts
        .source_closed(&submitted_key.exact, &submitted.source)
        .await
        .unwrap();
    let mut edited = previously_sent.clone();
    edited["contents"][2]["parts"][1]["functionResponse"]["response"]["result"] =
        json!("改写旧结果");
    // 旧回执既有追问不能再次充当新问题，改写结果或仅增加系统块均不得另行生成。
    let mut metadata_only = previously_sent.clone();
    metadata_only["contents"][2]["parts"]
        .as_array_mut()
        .unwrap()
        .push(json!({"text":"<system-reminder>仅更新提醒</system-reminder>"}));
    for input in [&edited, &metadata_only] {
        assert!(matches!(
            read(&token, input, "fixture", true).await,
            Err(AppError::AgyToolContinuationTerminal { .. })
        ));
    }
    assert!(
        service
            .receipts
            .transition(
                &submitted_key.exact,
                &submitted.attempt,
                "failed",
                "orphaned"
            )
            .await
            .unwrap()
    );
    assert!(matches!(
        read(&token, &edited, "fixture", true).await.unwrap(),
        Some(Continuation::History(fork, _, _)) if fork.history_fork.is_some()
    ));
    assert_eq!(
        service
            .receipts
            .find(&submitted_key)
            .await
            .unwrap()
            .unwrap()
            .attempt,
        "incomplete-tool-output"
    );

    // 已部署旧入口为整段历史续轮登记了普通会话作用域，原工具源已经关闭。
    let mut legacy = continued.clone();
    for (index, id) in [(0, "legacy-a"), (1, "legacy-b")] {
        legacy["contents"][1]["parts"][index]["functionCall"]["id"] = json!(id);
        legacy["contents"][2]["parts"][index]["functionResponse"]["id"] = json!(id);
    }
    let legacy_batch = ToolBatch::read(&legacy).unwrap().unwrap();
    let legacy_key = BatchKey::new(token.id, model, legacy_batch.prefix(), &legacy_batch.calls);
    let mut legacy_receipt = Receipt::new(
        &legacy_key,
        account.id,
        session_scope(Some("fixture")),
        None,
        vec![None, None],
    );
    legacy_receipt.body = legacy_batch.body_key(token.id, model, &legacy).unwrap();
    legacy_receipt.phase = "failed".into();
    legacy_receipt.attempt = "old-cold-attempt".into();
    assert!(
        service
            .receipts
            .insert(&legacy_key, &legacy_receipt)
            .await
            .unwrap()
    );
    let mut foreign_token = token.clone();
    foreign_token.id += 1;
    assert!(matches!(
        read(&foreign_token, &legacy, "fixture", true).await,
        Err(AppError::AgyInput {
            reason: "AGY_TOOL_RESULT_MISMATCH",
            ..
        })
    ));
    assert!(matches!(
        read(&token, &legacy, "foreign", true).await,
        Err(AppError::AgyInput {
            reason: "AGY_TOOL_RESULT_MISMATCH",
            ..
        })
    ));

    let mut compacted = legacy.clone();
    compacted["contents"][0]["parts"][0]["text"] = json!("客户端压缩的历史");
    let Some(Continuation::History(first_key, first_body, first_receipt)) =
        read(&token, &compacted, "fixture", true).await.unwrap()
    else {
        panic!("同一归属的压缩历史应能打开独立工作区")
    };
    assert!(matches!(
        first_key.history_fork.as_ref(),
        Some(AppError::AgyInput {
            reason: "AGY_TOOL_RESULT_MISMATCH",
            ..
        })
    ));
    let prepare_fork = |key, body, receipt, root| {
        service
            .begin_history(
                key,
                body,
                receipt,
                &token,
                &account,
                model,
                &AgyModelId::Number(36),
                ResponseProtocol::Messages,
                Some("fixture"),
                root,
                deadline,
                None,
                &compacted,
                &[],
            )
            .unwrap()
    };
    let Continuation::Generate(_, _, mut first_fork) = prepare_fork(
        &first_key,
        first_body.clone(),
        first_receipt.clone(),
        "fork-first",
    ) else {
        panic!("首次历史认领")
    };
    assert!(matches!(
        prepare_fork(&first_key, first_body, first_receipt, "fork-parallel"),
        Continuation::Replay(reader) if Arc::ptr_eq(&reader, &first_fork.replay)
    ));
    first_fork
        .begin_submission("fork-native-first", deadline)
        .await
        .unwrap();
    assert!(matches!(
        read(&token, &compacted, "fixture", true).await.unwrap(),
        Some(Continuation::Replay(reader)) if Arc::ptr_eq(&reader, &first_fork.replay)
    ));

    let mut newer_question = compacted.clone();
    newer_question["contents"][2]["parts"][2]["text"] = json!("另一个新问题");
    let Some(Continuation::History(new_key, _, _)) = read(&token, &newer_question, "fixture", true)
        .await
        .unwrap()
    else {
        panic!("另一条明确的新问题可单独领取")
    };
    assert_ne!(new_key.exact, first_key.exact);

    first_fork
        .replay
        .push(&json!({"candidates":[{"content":{"parts":[{"text":"中断前已输出的片段"}]}}]}));
    first_fork.finish_failure("orphaned").await.unwrap();
    assert!(matches!(
        read(&token, &compacted, "fixture", true).await.unwrap(),
        Some(Continuation::Replay(reader)) if Arc::ptr_eq(&reader, &first_fork.replay)
    ));
    first_fork
        .replay
        .finish(Err(AppError::AgyToolReplayUnavailable));
    // 中断的片段不再重放。原作业收口后同正文重试立即沿回执认领独立分叉，生成完整回答。
    let Some(Continuation::History(second_key, second_body, second_receipt)) =
        read(&token, &compacted, "fixture", true).await.unwrap()
    else {
        panic!("前一分支已经收口且回复不可读")
    };
    assert_ne!(second_key.exact, first_key.exact);
    assert_eq!(second_receipt.as_ref().unwrap().source, "fork-first");
    assert!(second_receipt.as_ref().unwrap().recovered);
    let Continuation::Generate(_, _, mut second_fork) =
        prepare_fork(&second_key, second_body, second_receipt, "fork-second")
    else {
        panic!("原尝试不可读时应允许下一次实际提交")
    };
    second_fork
        .begin_submission("fork-native-second", deadline)
        .await
        .unwrap();
    assert!(
        service
            .receipts
            .find_history_fork(&second_key)
            .await
            .unwrap()
            .unwrap()
            .recovered
    );
    second_fork.finish_failure("orphaned").await.unwrap();
    second_fork
        .replay
        .finish(Err(AppError::AgyToolReplayUnavailable));
    // 恢复分支再次中断也不设次数上限。下一次同正文重试沿最新分支认领新的独立分支。
    let Some(Continuation::History(third_key, third_body, third_receipt)) =
        read(&token, &compacted, "fixture", true).await.unwrap()
    else {
        panic!("恢复分支收口后仍可再次分叉")
    };
    assert!(third_key.exact != first_key.exact && third_key.exact != second_key.exact);
    assert_eq!(third_receipt.as_ref().unwrap().source, "fork-second");
    assert!(third_receipt.as_ref().unwrap().recovered);
    let Continuation::Generate(_, _, mut third_fork) = prepare_fork(
        &third_key,
        third_body.clone(),
        third_receipt.clone(),
        "fork-third",
    ) else {
        panic!("第三次实际提交")
    };
    assert!(matches!(
        prepare_fork(&third_key, third_body, third_receipt, "fork-third-parallel"),
        Continuation::Replay(reader) if Arc::ptr_eq(&reader, &third_fork.replay)
    ));
    third_fork
        .begin_submission("fork-native-third", deadline)
        .await
        .unwrap();
    third_fork.finish_success().await;
    third_fork.replay.finish(Ok(()));
    assert!(matches!(
        read(&token, &compacted, "fixture", true).await.unwrap(),
        Some(Continuation::Replay(reader)) if Arc::ptr_eq(&reader, &third_fork.replay)
    ));
    third_fork.replay.expire_frames();
    assert!(matches!(
        read(&token, &compacted, "fixture", true).await,
        Err(AppError::AgyToolResponseExpired)
    ));
    let unchanged = service.receipts.find(&legacy_key).await.unwrap().unwrap();
    assert_eq!(
        (unchanged.phase, unchanged.attempt),
        ("failed".into(), "old-cold-attempt".into())
    );
    assert!(
        service
            .receipts
            .transition(
                &legacy_key.exact,
                &legacy_receipt.attempt,
                "failed",
                "success"
            )
            .await
            .unwrap()
    );
    let mut conflicting = legacy;
    conflicting["contents"][2]["parts"]
        .as_array_mut()
        .unwrap()
        .pop()
        .unwrap();
    conflicting["contents"][2]["parts"][1]["functionResponse"]["response"]["result"] =
        json!("改写已确认的结果");
    // 同批次正文不同且原作业已收口时，不在选号前返回 400，按本次提交的完整历史独立生成。
    assert!(matches!(
        read(&token, &conflicting, "fixture", false).await,
        Ok(Some(Continuation::History(..)))
    ));
}

/// 核对客户端补全默认参数不改变带 ID 批次的身份，缺 ID 的旧中转仍按参数区分。@return 无。
#[test]
fn client_filled_default_args_keep_the_id_batch_identity() {
    let prefix = [json!({"role":"user","parts":[{"text":"合成编辑任务"}]})];
    let native = [json!({"id":"call_edit","name":"Edit",
        "args":{"file_path":"a.md","old_string":"甲","new_string":"乙"}})];
    let mut filled = native.clone();
    filled[0]["args"]["replace_all"] = json!(false);
    let original = BatchKey::new(7, "fixture", &prefix, &native);
    let client = BatchKey::new(7, "fixture", &prefix, &filled);
    assert_eq!(
        (&client.exact, &client.shape),
        (&original.exact, &original.shape)
    );
    let mut renamed = filled.clone();
    renamed[0]["name"] = json!("Write");
    let renamed = BatchKey::new(7, "fixture", &prefix, &renamed);
    assert_ne!(renamed.exact, original.exact);
    assert_ne!(renamed.shape, original.shape);
    let omitted = |calls: &[Value]| {
        let mut calls = calls.to_vec();
        calls[0].as_object_mut().unwrap().remove("id");
        BatchKey::new(7, "fixture", &prefix, &calls).exact
    };
    assert_ne!(omitted(&filled), omitted(&native));
}

/// 核对压缩后的旧工具对能按历史独立生成，尾部系统文本和原回执仍各归原处。@return 无。
#[tokio::test]
async fn compacted_history_keeps_an_interrupted_foreign_tool_pair_as_history() {
    use chrono::Utc;
    use sqlx::any::{AnyPoolOptions, install_default_drivers};

    use crate::store::{account_store::AccountStore, db};

    install_default_drivers();
    let pool = AnyPoolOptions::new()
        .max_connections(1)
        .connect("sqlite::memory:")
        .await
        .unwrap();
    db::migrate(&pool, "sqlite").await.unwrap();
    sqlx::query("INSERT INTO accounts(id,name,email,platform,token,device_id) VALUES(18,'fixture','fixture@example.test','antigravity','','')")
        .execute(&pool).await.unwrap();
    let account = AccountStore::new(pool.clone(), "sqlite".into())
        .get_by_id(18)
        .await
        .unwrap();
    let service = Arc::new(GeminiService::new(pool));
    let token = |id| ApiToken {
        id,
        name: "fixture".into(),
        token: "fixture".into(),
        allowed_accounts: String::new(),
        blocked_accounts: String::new(),
        status: ApiTokenStatus::Active,
        created_at: Utc::now(),
        updated_at: Utc::now(),
    };
    let (owner, other) = (token(10), token(11));
    let model = "gemini-synthetic";
    let original = json!({"contents":[
        {"role":"user","parts":[{"text":"合成长任务"}]},
        {"role":"model","parts":[{"functionCall":{"id":"call_bash","name":"Bash","args":{"command":"git status"}}}]},
        {"role":"user","parts":[{"functionResponse":{"id":"call_bash","name":"Bash","response":{"result":"clean"}}}]}
    ]});
    let batch = ToolBatch::read(&original).unwrap().unwrap();
    let key = BatchKey::new(owner.id, model, batch.prefix(), &batch.calls);
    let main_scope = tool_scope(true, Some("main"));
    let mut stuck = Receipt::new(&key, 18, main_scope.clone(), Some("source"), vec![None]);
    stuck.phase = "sending".into();
    stuck.attempt = "stuck-continuation".into();
    stuck.body = batch.body_key(owner.id, model, &original).unwrap();
    assert!(service.receipts.insert(&key, &stuck).await.unwrap());

    let summary = concat!(
        "This session is being continued from a previous conversation that ran out of context. ",
        "The summary below covers the earlier portion of the conversation.\n\n",
        "合成压缩摘要",
    );
    let system_note = "<total_tokens>127085</total_tokens>";
    let compacted = json!({"messages":[
        {"role":"user","content":[
            {"type":"text","text":"<system-reminder>\nCLAUDE.md\n</system-reminder>\n"},
            {"type":"text","text":"<system-reminder>\ngitStatus\n</system-reminder>\n"},
            {"type":"text","text":summary},
        ]},
        {"role":"assistant","content":[{"type":"tool_use","id":"call_bash","name":"Bash","input":{"command":"git status"}}]},
        {"role":"user","content":[{"type":"tool_result","tool_use_id":"call_bash","content":"clean"}]},
        {"role":"system","content":system_note},
    ]});
    let backfill = messages::convert_request(&compacted).unwrap();
    assert!(!backfill.user_followup);
    assert_eq!(
        backfill.body["contents"][2]["parts"][1]["text"],
        system_note
    );
    let mut followup = compacted.clone();
    followup["messages"][2]["content"]
        .as_array_mut()
        .unwrap()
        .push(json!({"type":"text","text":"继续看看成功没"}));
    let followup = messages::convert_request(&followup).unwrap();
    assert!(followup.user_followup);
    let mut forked = original.clone();
    forked["contents"][2]["parts"]
        .as_array_mut()
        .unwrap()
        .push(json!({"text":"原样历史的追问"}));
    let deadline = Instant::now() + Duration::from_secs(10);
    let session = Some("compacted");
    let read = async |token: &ApiToken,
                      body: &Value,
                      system_context: &[messages::TurnSystemContext],
                      user_followup| {
        service
            .continuation(
                token,
                model,
                body,
                system_context,
                session,
                ResponseProtocol::Messages,
                user_followup,
                "new-root",
                deadline,
                None,
            )
            .await
    };
    for input in [&followup, &backfill] {
        let Some(Continuation::History(fork, _, Some(next))) = read(
            &owner,
            &input.body,
            &input.system_context,
            input.user_followup,
        )
        .await
        .unwrap() else {
            panic!("其它作用域的旧工具对应按完整历史独立生成");
        };
        assert!(fork.history_fork.is_some() && fork.exact != key.exact);
        assert_eq!(next.scope, tool_scope(true, session));
        assert_eq!((next.account, next.attempt.as_str()), (18, ""));
    }
    // 原样历史发到其它会话、其它令牌带同一调用 ID 时仍按原归属拒绝。
    for (token, body, system_context) in [
        (&owner, &forked, &[][..]),
        (&other, &followup.body, followup.system_context.as_slice()),
    ] {
        assert!(matches!(
            read(token, body, system_context, true).await,
            Err(AppError::AgyInput {
                reason: "AGY_TOOL_RESULT_MISMATCH",
                ..
            })
        ));
    }

    // 同作用域的旧版普通回执已收口且响应不可重读，系统补充文本不能挡住独立历史兜底。
    let batch = ToolBatch::read(&backfill.body).unwrap().unwrap();
    let previous_key = BatchKey::new(owner.id, model, batch.prefix(), &batch.calls);
    let mut previous = Receipt::new(
        &previous_key,
        18,
        tool_scope(false, session),
        Some("old-source"),
        vec![None],
    );
    previous.phase = "success".into();
    previous.source_closed = true;
    previous.attempt = "settled-continuation".into();
    previous.body = batch.body_key(owner.id, model, &backfill.body).unwrap();
    assert!(
        service
            .receipts
            .insert(&previous_key, &previous)
            .await
            .unwrap()
    );
    let Some(Continuation::History(fork, body_key, next)) = read(
        &owner,
        &backfill.body,
        &backfill.system_context,
        backfill.user_followup,
    )
    .await
    .unwrap() else {
        panic!("同作用域的已收口普通回执应允许独立历史兜底");
    };
    let Continuation::Generate(_, _, mut claim) = service
        .begin_history(
            &fork,
            body_key,
            next,
            &owner,
            &account,
            model,
            &AgyModelId::Number(36),
            ResponseProtocol::Messages,
            session,
            "new-root",
            deadline,
            None,
            &backfill.body,
            &backfill.system_context,
        )
        .unwrap()
    else {
        panic!("本次应取得新的发送权");
    };
    assert!(claim.independent_history && fork.exact != previous_key.exact);
    claim
        .begin_submission("independent-attempt", deadline)
        .await
        .unwrap();
    let kept_previous = service.receipts.find(&previous_key).await.unwrap().unwrap();
    assert_eq!(kept_previous.phase, "success");
    assert_eq!(kept_previous.scope, previous.scope);
    assert_eq!(kept_previous.attempt, previous.attempt);
    assert_eq!(kept_previous.body, previous.body);
    let kept = service.receipts.find(&key).await.unwrap().unwrap();
    assert_eq!(
        (
            kept.phase.as_str(),
            kept.scope.as_str(),
            kept.attempt.as_str()
        ),
        ("sending", main_scope.as_str(), "stuck-continuation")
    );
}

/// 核对升级前登记的回执按原身份接续：同作用域沿原回执分支，作用域随规则变化时按历史独立生成。@return 无。
#[tokio::test]
async fn legacy_receipt_identity_survives_the_upgrade() {
    use chrono::Utc;
    use sqlx::any::{AnyPoolOptions, install_default_drivers};

    use crate::store::db;

    install_default_drivers();
    let pool = AnyPoolOptions::new()
        .max_connections(1)
        .connect("sqlite::memory:")
        .await
        .unwrap();
    db::migrate(&pool, "sqlite").await.unwrap();
    sqlx::query("INSERT INTO accounts(id,name,email,platform,token,device_id) VALUES(18,'fixture','fixture@example.test','antigravity','','')")
        .execute(&pool).await.unwrap();
    let service = Arc::new(GeminiService::new(pool));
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
    let model = "gemini-synthetic";
    let read = async |body: &Value, session: &str| {
        service
            .continuation(
                &token,
                model,
                body,
                &[],
                Some(session),
                ResponseProtocol::Messages,
                false,
                "new-root",
                Instant::now() + Duration::from_secs(10),
                None,
            )
            .await
    };
    for (id, recorded, session) in [
        ("call_same", "main", "main"),
        ("call_moved", "derived", "main"),
    ] {
        let body = json!({"contents":[
            {"role":"user","parts":[{"text":format!("合成升级前任务 {id}")}]},
            {"role":"model","parts":[{"functionCall":{"id":id,"name":"Read","args":{"file_path":"a.md"}}}]},
            {"role":"user","parts":[{"functionResponse":{"id":id,"name":"Read","response":{"result":"内容"}}}]}
        ]});
        let batch = ToolBatch::read(&body).unwrap().unwrap();
        let key = BatchKey::new(token.id, model, batch.prefix(), &batch.calls);
        let old = key.legacy_identity();
        assert!(old.exact != key.exact && old.shape != key.shape);
        let body_key = batch.body_key(token.id, model, &body).unwrap();
        let mut settled = Receipt::new(
            &old,
            18,
            tool_scope(true, Some(recorded)),
            Some("source"),
            vec![None],
        );
        settled.phase = "success".into();
        settled.attempt = "old-attempt".into();
        settled.body = body_key.clone();
        settled.source_closed = true;
        assert!(service.receipts.insert(&old, &settled).await.unwrap());
        assert_eq!(
            service.receipts.find(&key).await.unwrap().unwrap().key,
            old.exact
        );
        let Some(Continuation::History(fork, _, Some(next))) = read(&body, session).await.unwrap()
        else {
            panic!("升级前登记的回执应按原身份接续");
        };
        // 分支键沿旧身份派生，与升级前同一回执的分支一致。
        let expected = old.history_fork(session, &body_key, AppError::AgyToolResponseExpired, None);
        assert_eq!(fork.exact, expected.exact);
        assert_eq!(next.scope, tool_scope(true, Some(session)));
        let kept = service.receipts.find(&old).await.unwrap().unwrap();
        assert_eq!(
            (kept.phase.as_str(), kept.scope),
            ("success", tool_scope(true, Some(recorded)))
        );
    }
}

/// 核对热续轮认领原工具轮：旧内核收到还原的原生参数，声明按 ID 核对的 V2 内核收到客户端表示。@return 无。
#[tokio::test]
async fn tui_hot_claim_restores_the_native_args_for_client_filled_defaults() {
    use chrono::Utc;
    use sqlx::any::{AnyPoolOptions, install_default_drivers};

    use crate::store::{account_store::AccountStore, db};

    install_default_drivers();
    let pool = AnyPoolOptions::new()
        .max_connections(1)
        .connect("sqlite::memory:")
        .await
        .unwrap();
    db::migrate(&pool, "sqlite").await.unwrap();
    sqlx::query("INSERT INTO accounts(id,name,email,platform,token,device_id) VALUES(18,'fixture','fixture@example.test','antigravity','','')")
        .execute(&pool).await.unwrap();
    let account = AccountStore::new(pool.clone(), "sqlite".into())
        .get_by_id(18)
        .await
        .unwrap();
    let service = Arc::new(GeminiService::new(pool));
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
    let model = "gemini-synthetic";
    let session = "main";
    let deadline = Instant::now() + Duration::from_secs(30);
    for (id, client_args) in [("call_edit", false), ("call_kept", true)] {
        let prefix = json!([{"role":"user","parts":[{"text":format!("合成编辑任务 {id}")}]}]);
        let native = json!({"id":id,"name":"Edit",
            "args":{"file_path":"a.md","old_string":"甲","new_string":"乙"}});
        let mut filled = native.clone();
        filled["args"]["replace_all"] = json!(false);
        let body = json!({"contents":[
            prefix[0],
            {"role":"model","parts":[{"functionCall":filled}]},
            {"role":"user","parts":[{"functionResponse":{"id":id,"name":"Edit","response":{"result":"已更新"}}}]}
        ]});
        let calls = vec![native.clone()];
        let key = BatchKey::new(token.id, model, prefix.as_array().unwrap(), &calls);
        let source = format!("source-{id}");
        let waiting = Receipt::new(
            &key,
            18,
            tool_scope(true, Some(session)),
            Some(&source),
            vec![None],
        );
        assert!(service.receipts.insert(&key, &waiting).await.unwrap());
        service.registry().turns.insert(
            source,
            ToolTurn {
                token_id: token.id,
                derived_session_id: None,
                account: account.clone(),
                model: RoutedModel {
                    requested: model.into(),
                    resolved: model.into(),
                },
                runtime_contents: None,
                contents: prefix.clone(),
                calls,
                call_signatures: vec![None],
                strict_signatures: true,
                deadline,
                admission: None,
                transport: Arc::new(PreparedTransport::agy_tui_test_fixture(
                    18,
                    "http://127.0.0.1:9".into(),
                    "fixture-env".into(),
                    1,
                    false,
                )),
                previous_request_id: "source-attempt".into(),
                tui_revision: client_args.then(|| "fixture-revision".into()),
                tui_snapshot: None,
                tui_credential_relay: false,
                tui_text_followup_system: None,
                client_args,
                call_arg_schemas: None,
                bash_cd_strip: false,
                system_prompt_policy: AgySystemPromptPolicy::default(),
                receipt_body: None,
                retained: false,
                claimed: false,
                cutover: None,
                search: None,
                configured_mode: AgyToolContinuationMode::Claim,
                mode: AgyToolContinuationMode::Claim,
                native_model: AgyModelId::Number(36),
                session_scope: Some(session.into()),
                history_closed: None,
                pending_tool_bytes: 0,
                physical_closed: false,
                parked_batch: None,
                base_session_scope: None,
                _history_bytes: None,
                unbudgeted_history: false,
            },
        );
        let Some(Continuation::Generate(_, _, claim)) = service
            .continuation(
                &token,
                model,
                &body,
                &[],
                Some(session),
                ResponseProtocol::Messages,
                false,
                "continuation",
                deadline,
                None,
            )
            .await
            .unwrap()
        else {
            panic!("补全默认参数的回填应认领原工具轮");
        };
        if client_args {
            // 内核按 ID 核对时交付客户端表示，后续历史与客户端回写一致。
            assert!(claim.runtime_contents.is_none());
            drop(claim);
            let mut edited = body.clone();
            edited["contents"][1]["parts"][0]["functionCall"]["args"]["old_string"] = json!("丙");
            assert!(matches!(
                service.continuation(
                    &token, model, &edited, &[], Some(session), ResponseProtocol::Messages,
                    false, "edited", deadline, None,
                ).await.unwrap(),
                Some(Continuation::History(fork, _, _)) if fork.history_fork.is_some()
            ));
            continue;
        }
        let runtime = claim
            .runtime_contents
            .as_deref()
            .expect("参数变化需要原生历史");
        assert_eq!(runtime[1]["parts"][0]["functionCall"], native);
        assert_eq!(runtime[2], body["contents"][2]);
    }
}

/// 生成、原热回填和后继问答使用相同分行。客户端自行拆合时仍精确核对每个分片。@return 无。
#[tokio::test]
async fn tui_messages_regrouped_user_rows_keep_the_active_tool() {
    for merged in [false, true] {
        let (service, token, mut turn, mut backfill) = side_query_tool_turn_fixture().await;
        let model = "gemini-synthetic";
        let session = Some("messages-regroup");
        let deadline = turn.deadline;
        turn.session_scope = session.map(str::to_owned);
        let note = json!({"text":"<system-reminder>新提醒</system-reminder>"});
        turn.contents
            .as_array_mut()
            .unwrap()
            .push(json!({"role":"user","parts":[note]}));
        let mut sent = json!({"contents":turn.contents});
        merge_messages_user_rows(&mut sent);
        let key = BatchKey::new(
            token.id,
            model,
            turn.contents.as_array().unwrap(),
            &turn.calls,
        );
        let original = Receipt::new(
            &key,
            turn.account.id,
            tool_scope(true, session),
            Some("source"),
            vec![None],
        );
        assert!(service.receipts.insert(&key, &original).await.unwrap());
        if merged {
            backfill["contents"][0]["parts"]
                .as_array_mut()
                .unwrap()
                .push(note);
        } else {
            backfill["contents"]
                .as_array_mut()
                .unwrap()
                .insert(1, json!({"role":"user","parts":[note]}));
        }
        let batch = ToolBatch::read(&backfill).unwrap().unwrap();
        assert!(match_tool_turn(&turn, model, &batch, ResponseProtocol::Messages).is_some());
        assert_eq!(
            match_tool_turn(&turn, model, &batch, ResponseProtocol::Gemini).is_some(),
            !merged
        );
        let mut changed = backfill.clone();
        changed["contents"][0]["parts"][0]["text"] = json!("已替换的真实问题");
        assert!(
            match_tool_turn(
                &turn,
                model,
                &ToolBatch::read(&changed).unwrap().unwrap(),
                ResponseProtocol::Messages
            )
            .is_none()
        );
        service.registry().turns.insert("source".into(), turn);
        let Some(Continuation::Generate(_, _, claim)) = service
            .continuation(
                &token,
                model,
                &backfill,
                &[],
                session,
                ResponseProtocol::Messages,
                false,
                "resume",
                deadline,
                None,
            )
            .await
            .unwrap()
        else {
            panic!("应直接接回原热工具进程")
        };
        assert!(!claim.history_only && !claim.independent_history);
        assert_eq!(claim.receipt.key, key.exact);
        let mut wire = backfill;
        merge_messages_user_rows(&mut wire);
        assert_eq!(wire["contents"][0], sent["contents"][0]);
        assert_eq!(wire["contents"].as_array().unwrap().len(), 3);
        assert_eq!(
            wire["contents"][2]["parts"][0]["functionResponse"]["id"],
            "fetch"
        );
    }
}

/// 搜索回调沿原账号许可匹配派生轮，并保持独立子代理、关停和到期边界。@return 无。
#[tokio::test]
async fn websearch_claims_base_scope_without_crossing_agents() {
    let (service, _account_svc, token, mut turn) = websearch_tool_turn_fixture().await;
    let mut headers = HeaderMap::new();
    headers.insert(
        "x-claude-code-session-id",
        "synthetic-main".parse().unwrap(),
    );
    let main = RequestSession::agy_messages(token.id, &headers, &Value::Null);
    let compacted =
        RequestSession::agy_messages(token.id, &headers, &Value::Null).agy_compacted("压缩摘要");
    headers.insert("x-claude-code-agent-id", "child".parse().unwrap());
    let child = RequestSession::agy_messages(token.id, &headers, &Value::Null);
    headers.insert("x-claude-code-agent-id", "another-child".parse().unwrap());
    let other_child = RequestSession::agy_messages(token.id, &headers, &Value::Null);
    turn.base_session_scope = main.agy_base_scope(token.id);
    let admission = turn.admission.as_ref().unwrap().clone();
    let transport = turn.transport.clone();
    let model = turn.model.requested.clone();
    let previous = turn.previous_request_id.clone();
    let account_id = turn.account.id;
    let source = "source-search";
    service.registry().turns.insert(source.into(), turn);

    for (owner, incoming, linked) in [
        (&compacted, &main, true),
        (&child, &main, true),
        (&child, &child, true),
        (&main, &child, false),
        (&compacted, &child, false),
        (&child, &other_child, false),
    ] {
        service
            .registry()
            .turns
            .get_mut(source)
            .unwrap()
            .session_scope = owner.key().map(str::to_owned);
        let claim = service
            .claim_search(&token, &model, incoming.key(), "合成查询")
            .unwrap();
        assert_eq!(claim.is_some(), linked);
        if let Some(claim) = claim {
            assert_eq!(claim.account.id, account_id);
            assert_eq!(claim.previous_request_id, previous);
            assert!(Arc::ptr_eq(&claim.admission, &admission));
            assert!(Arc::ptr_eq(&claim.transport, &transport));
        }
    }
    assert!(matches!(
        service.claim_search(&token, &model, main.key(), "另一查询"),
        Err(AppError::BadRequest(_))
    ));
    assert!(
        service
            .claim_search(&token, "gemini-other", main.key(), "合成查询")
            .unwrap()
            .is_none()
    );
    let other_token = ApiToken {
        id: token.id + 1,
        ..token.clone()
    };
    assert!(
        service
            .claim_search(&other_token, &model, main.key(), "合成查询")
            .unwrap()
            .is_none()
    );

    service
        .registry()
        .turns
        .get_mut(source)
        .unwrap()
        .physical_closed = true;
    assert!(
        service
            .claim_search(&token, &model, main.key(), "合成查询")
            .unwrap()
            .is_none()
    );
    {
        let mut registry = service.registry();
        let turn = registry.turns.get_mut(source).unwrap();
        turn.physical_closed = false;
        turn.deadline = Instant::now();
    }
    assert!(
        service
            .claim_search(&token, &model, main.key(), "合成查询")
            .unwrap()
            .is_none()
    );
}

/// 真实私有发送失败后，Messages 同查询会再次发送。终态未知的旧占位仍返回公开错误。@return 无。
#[tokio::test]
async fn websearch_messages_transport_error_does_not_poison_replay() {
    use axum::body::to_bytes;

    let (service, account_svc, token, mut turn) = websearch_tool_turn_fixture().await;
    let query = "合成查询";
    let model = turn.model.requested.clone();
    let mut headers = HeaderMap::new();
    headers.insert(
        "x-claude-code-session-id",
        "synthetic-main".parse().unwrap(),
    );
    let session = || RequestSession::agy_messages(token.id, &headers, &Value::Null);
    turn.base_session_scope = session().agy_base_scope(token.id);
    turn.session_scope = session().agy_compacted("压缩摘要").key().map(str::to_owned);
    service
        .registry()
        .turns
        .insert("source-search".into(), turn);
    let receipts = service
        .claim_search(&token, &model, session().key(), query)
        .unwrap()
        .unwrap()
        .receipts
        .clone();

    let request = || async {
        let request = json!({"model":model,"max_tokens":128,"stream":true,
            "messages":[{"role":"user","content":query}],
            "tools":[{"type":"web_search_20250305","name":"web_search"}]});
        let response = generate_messages(
            service.clone(),
            account_svc.clone(),
            token.clone(),
            MessagesIngress {
                raw: Bytes::from(request.to_string()),
                request,
                headers: headers.clone(),
                session: session(),
                auxiliary: MessagesAuxiliary::None,
                started: Instant::now(),
                cutover: None,
                full_egress: false,
                safeguard_config_mode: crate::service::gateway::AutoModeSafeguardMode::Passthrough,
                request_has_safeguard: false,
            },
        )
        .await;
        assert_eq!(response.status(), StatusCode::BAD_GATEWAY);
        let body: Value =
            serde_json::from_slice(&to_bytes(response.into_body(), 8192).await.unwrap()).unwrap();
        assert_eq!(body["type"], "error");
        body
    };
    for _ in 0..2 {
        assert_eq!(request().await["error"]["message"], "AGY提交状态待对账");
        assert!(receipts.lock().await.is_empty());
    }
    receipts.lock().await.insert(query.into(), None);
    assert_eq!(
        request().await["error"]["message"],
        "AGY WebSearch 原作业没有可重读的成功回执"
    );
    assert!(matches!(receipts.lock().await.get(query), Some(None)));
}

/// 核对派生会话的侧路解绑、子代理首轮隔离及原工具回填。@return 无。
#[tokio::test]
async fn messages_side_query_preserves_the_active_tool_turn() {
    let (service, token, mut turn, backfill) = side_query_tool_turn_fixture().await;
    let model = turn.model.requested.clone();
    let deadline = turn.deadline;
    let mut headers = HeaderMap::new();
    headers.insert(
        "x-claude-code-session-id",
        "synthetic-main".parse().unwrap(),
    );
    let session = || RequestSession::agy_messages(token.id, &headers, &Value::Null);
    let mut child_headers = headers.clone();
    child_headers.insert("x-claude-code-agent-id", "child".parse().unwrap());
    let child = || RequestSession::agy_messages(token.id, &child_headers, &Value::Null);
    let scope = session().key().unwrap().to_owned();
    let child_scope = child().key().unwrap().to_owned();
    let compacted_scope = session()
        .agy_compacted("压缩摘要")
        .key()
        .unwrap()
        .to_owned();
    let key = BatchKey::new(
        token.id,
        &model,
        turn.contents.as_array().unwrap(),
        &turn.calls,
    );
    let source = "source-fetch";
    let waiting = Receipt::new(
        &key,
        turn.account.id,
        tool_scope(true, Some(&scope)),
        Some(source),
        vec![None],
    );
    assert!(service.receipts.insert(&key, &waiting).await.unwrap());
    turn.session_scope = Some(scope.clone());
    turn.base_session_scope = session().agy_base_scope(token.id);
    service.registry().turns.insert(source.into(), turn);

    let classify = |token_id, request, protocol, session| {
        service.unbind_messages_side_query(
            token_id,
            request,
            protocol,
            session,
            MessagesAuxiliary::None,
        )
    };
    let side =
        json!({"contents": [{"role": "user", "parts": [{"text": "提炼资料"}]}], "tools": []});
    let classify_messages =
        |request_session| classify(token.id, &side, ResponseProtocol::Messages, request_session);
    for (active_scope, incoming) in [
        (&scope, session()),
        (&compacted_scope, session()),
        (&child_scope, session()),
        (&child_scope, child()),
    ] {
        service
            .registry()
            .turns
            .get_mut(source)
            .unwrap()
            .session_scope = Some(active_scope.clone());
        let (unbound, auxiliary) = classify_messages(incoming).await;
        assert!(auxiliary == MessagesAuxiliary::SideQuery);
        assert_eq!(unbound.key(), None);
        assert_eq!(unbound.original(), Some("synthetic-main"));
    }
    for active_scope in [&scope, &compacted_scope] {
        {
            let mut registry = service.registry();
            let turn = registry.turns.get_mut(source).unwrap();
            turn.session_scope = Some(active_scope.clone());
            turn.calls[0]["name"] = json!("Agent");
        }
        let (bound, auxiliary) = classify_messages(child()).await;
        assert!(auxiliary == MessagesAuxiliary::None);
        assert_eq!(bound.key(), Some(child_scope.as_str()));
    }
    {
        let mut registry = service.registry();
        let turn = registry.turns.get_mut(source).unwrap();
        turn.session_scope = Some(scope.clone());
        turn.calls[0]["name"] = json!("WebFetch");
    }

    let mut side_tools = side.clone();
    side_tools["tools"] = json!([{"functionDeclarations": [{"name": "WebFetch"}]}]);
    let multiround = json!({"contents": [side["contents"][0], {"role":"model","parts":[{"text":"合成回答"}]}, side["contents"][0]]});
    let result = json!({"contents": [backfill["contents"][2]]});
    for (token_id, request, protocol, incoming) in [
        (
            token.id + 1,
            &side,
            ResponseProtocol::Messages,
            RequestSession::agy_messages(token.id + 1, &headers, &Value::Null),
        ),
        (token.id, &side, ResponseProtocol::Gemini, session()),
        (token.id, &side_tools, ResponseProtocol::Messages, session()),
        (token.id, &multiround, ResponseProtocol::Messages, session()),
        (token.id, &result, ResponseProtocol::Messages, session()),
    ] {
        let key = incoming.key().unwrap().to_owned();
        let (bound, auxiliary) = classify(token_id, request, protocol, incoming).await;
        assert!(auxiliary == MessagesAuxiliary::None);
        assert_eq!(bound.key(), Some(key.as_str()));
    }
    service
        .registry()
        .turns
        .get_mut(source)
        .unwrap()
        .physical_closed = true;
    assert!(classify_messages(session()).await.0.key().is_some());
    service
        .registry()
        .turns
        .get_mut(source)
        .unwrap()
        .physical_closed = false;
    service.registry().turns.get_mut(source).unwrap().deadline = Instant::now();
    assert!(classify_messages(session()).await.0.key().is_some());
    service.registry().turns.get_mut(source).unwrap().deadline = deadline;

    assert!(service.registry().replays.is_empty());
    let stored = service.receipts.find(&key).await.unwrap().unwrap();
    assert_eq!((stored.phase, stored.scope), (waiting.phase, waiting.scope));
    let Some(Continuation::Generate(_, _, claim)) = service
        .continuation(
            &token,
            &model,
            &backfill,
            &[],
            Some(&scope),
            ResponseProtocol::Messages,
            false,
            "main-backfill",
            deadline,
            None,
        )
        .await
        .unwrap()
    else {
        panic!("主会话回填应认领原工具轮");
    };
    assert_eq!(claim.key.as_deref(), Some(source));
    assert!(classify_messages(session()).await.0.key().is_some());
    drop(claim);
    assert!(classify_messages(session()).await.0.key().is_none());
}

/// 核对已停放批次的等待、认领退回、跨网关领用及完成后的退场。@return 无。
#[tokio::test]
async fn messages_side_query_waits_only_for_unconsumed_parked_tools() {
    let (service, token, mut turn, backfill) = side_query_tool_turn_fixture().await;
    let model = turn.model.requested.clone();
    let native = turn.native_model.clone();
    let account = turn.account.clone();
    let deadline = turn.deadline;
    let mut headers = HeaderMap::new();
    headers.insert(
        "x-claude-code-session-id",
        "synthetic-main".parse().unwrap(),
    );
    let session = || RequestSession::agy_messages(token.id, &headers, &Value::Null);
    let scope = session()
        .agy_compacted("压缩摘要")
        .key()
        .unwrap()
        .to_owned();
    let key = BatchKey::new(
        token.id,
        &model,
        turn.contents.as_array().unwrap(),
        &turn.calls,
    );
    let source = "source-parked-fetch";
    turn.session_scope = Some(scope.clone());
    turn.base_session_scope = session().agy_base_scope(token.id);
    turn.mode = AgyToolContinuationMode::History;
    turn.physical_closed = true;
    turn.retained = true;
    let active_scope = tool_scope(true, Some(&scope));
    let parked_scope = receipt_scope(TUI_PARKED_SCOPE, Some(&scope));
    let waiting = Receipt::new(
        &key,
        account.id,
        parked_scope.clone(),
        Some(source),
        vec![None],
    );
    assert!(service.receipts.insert(&key, &waiting).await.unwrap());
    service.registry().turns.insert(source.into(), turn);

    let side = json!({"contents": [{"role": "user", "parts": [{"text": "提炼资料"}]}]});
    let classify = || {
        service.unbind_messages_side_query(
            token.id,
            &side,
            ResponseProtocol::Messages,
            session(),
            MessagesAuxiliary::None,
        )
    };
    assert!(classify().await.1 == MessagesAuxiliary::None);
    service
        .registry()
        .turns
        .get_mut(source)
        .unwrap()
        .parked_batch = Some(key.exact.clone());
    assert!(classify().await.1 == MessagesAuxiliary::SideQuery);
    assert!(
        service
            .receipts
            .source_parked(&key.exact, source, &active_scope, &parked_scope)
            .await
            .unwrap()
    );
    assert!(classify().await.1 == MessagesAuxiliary::SideQuery);
    service.registry().turns.get_mut(source).unwrap().deadline = Instant::now();
    assert!(classify().await.1 == MessagesAuxiliary::None);
    service.registry().turns.get_mut(source).unwrap().deadline = deadline;

    let other_gateway = Arc::new(GeminiService::new(service.receipts.0.clone()));
    let Some(Continuation::History(history, body_key, Some(receipt))) = other_gateway
        .continuation(
            &token,
            &model,
            &backfill,
            &[],
            Some(&scope),
            ResponseProtocol::Messages,
            false,
            "history",
            deadline,
            None,
        )
        .await
        .unwrap()
    else {
        panic!("停放回执应支持没有原内存轮的历史续轮");
    };
    let begin = |owner: &Arc<GeminiService>, request: &str| {
        let Continuation::Generate(_, _, claim) = owner
            .begin_history(
                &history,
                body_key.clone(),
                Some(receipt.clone()),
                &token,
                &account,
                &model,
                &native,
                ResponseProtocol::Messages,
                Some(&scope),
                request,
                deadline,
                None,
                &backfill,
                &[],
            )
            .unwrap()
        else {
            panic!("准备历史续轮应取得本次认领");
        };
        claim
    };
    let claim = begin(&service, "local-preparation");
    assert_eq!(claim.key.as_deref(), Some(source));
    assert!(classify().await.1 == MessagesAuxiliary::None);
    drop(claim);
    assert!(classify().await.1 == MessagesAuxiliary::SideQuery);

    let mut remote = begin(&other_gateway, "remote-history");
    remote
        .begin_submission("remote-attempt", deadline)
        .await
        .unwrap();
    assert!(!service.registry().turns.get(source).unwrap().claimed);
    assert!(classify().await.1 == MessagesAuxiliary::None);
    remote.restore_unsent().await.unwrap();
    assert!(classify().await.1 == MessagesAuxiliary::SideQuery);

    let mut claim = begin(&service, "local-history");
    claim
        .begin_submission("local-attempt", deadline)
        .await
        .unwrap();
    claim.release_original_turn();
    claim.finish_success().await;
    service
        .registry()
        .remove_replay(&receipt.key, &claim.replay);
    assert!(!service.registry().turns.contains_key(source));
    assert!(classify().await.1 == MessagesAuxiliary::None);
}

/// 原监督器已退出时释放内存工具轮并登记可信收口，同一回填随后按持久回执的历史接续。@return 无。
#[tokio::test]
async fn missing_supervisor_turn_recovers_through_the_persisted_receipt() {
    use chrono::Utc;
    use sqlx::any::{AnyPoolOptions, install_default_drivers};

    use crate::store::{account_store::AccountStore, db};

    install_default_drivers();
    let pool = AnyPoolOptions::new()
        .max_connections(1)
        .connect("sqlite::memory:")
        .await
        .unwrap();
    db::migrate(&pool, "sqlite").await.unwrap();
    sqlx::query("INSERT INTO accounts(id,name,email,platform,token,device_id) VALUES(18,'fixture','fixture@example.test','antigravity','','')")
        .execute(&pool).await.unwrap();
    let account = AccountStore::new(pool.clone(), "sqlite".into())
        .get_by_id(18)
        .await
        .unwrap();
    let service = Arc::new(GeminiService::new(pool));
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
    let model = "gemini-synthetic";
    let session = "main";
    let deadline = Instant::now() + Duration::from_secs(30);
    let prefix = json!([{"role":"user","parts":[{"text":"合成构建任务"}]}]);
    let call = json!({"id":"call_build","name":"Bash","args":{"command":"cargo test"}});
    let body = json!({"contents":[
        prefix[0],
        {"role":"model","parts":[{"functionCall":call}]},
        {"role":"user","parts":[{"functionResponse":{"id":"call_build","name":"Bash","response":{"result":"ok"}}}]}
    ]});
    let calls = vec![call];
    let key = BatchKey::new(token.id, model, prefix.as_array().unwrap(), &calls);
    let source = "source-build".to_string();
    let waiting = Receipt::new(
        &key,
        18,
        tool_scope(true, Some(session)),
        Some(&source),
        vec![None],
    );
    assert!(service.receipts.insert(&key, &waiting).await.unwrap());
    service.registry().turns.insert(
        source.clone(),
        ToolTurn {
            token_id: token.id,
            derived_session_id: None,
            account: account.clone(),
            model: RoutedModel {
                requested: model.into(),
                resolved: model.into(),
            },
            runtime_contents: None,
            contents: prefix.clone(),
            calls,
            call_signatures: vec![None],
            strict_signatures: true,
            deadline,
            admission: None,
            transport: Arc::new(PreparedTransport::agy_tui_test_fixture(
                18,
                "http://127.0.0.1:9".into(),
                "fixture-env".into(),
                1,
                false,
            )),
            previous_request_id: "source-attempt".into(),
            tui_revision: None,
            tui_snapshot: None,
            tui_credential_relay: false,
            tui_text_followup_system: None,
            client_args: true,
            call_arg_schemas: None,
            bash_cd_strip: false,
            system_prompt_policy: AgySystemPromptPolicy::default(),
            receipt_body: None,
            retained: false,
            claimed: false,
            cutover: None,
            search: None,
            configured_mode: AgyToolContinuationMode::Claim,
            mode: AgyToolContinuationMode::Claim,
            native_model: AgyModelId::Number(36),
            session_scope: Some(session.into()),
            history_closed: None,
            pending_tool_bytes: 0,
            physical_closed: false,
            parked_batch: None,
            base_session_scope: None,
            _history_bytes: None,
            unbudgeted_history: false,
        },
    );
    let resolve = || {
        service.continuation(
            &token,
            model,
            &body,
            &[],
            Some(session),
            ResponseProtocol::Messages,
            false,
            "continuation",
            deadline,
            None,
        )
    };
    let Some(Continuation::Generate(_, _, mut claim)) = resolve().await.unwrap() else {
        panic!("回填应先认领内存中的原工具轮");
    };
    claim.retire_missing_source().await;
    drop(claim);
    assert!(!service.registry().turns.contains_key(&source));
    let stored = service.receipts.find(&key).await.unwrap().unwrap();
    assert!(stored.closed_tui_tool_source());
    // 同一回填不再找原进程，按持久回执以完整历史接续，不会一直回 503。
    let Some(Continuation::History(history, _, Some(receipt))) = resolve().await.unwrap() else {
        panic!("原工具轮退出后应按持久回执历史接续");
    };
    assert_eq!(history.exact, key.exact);
    assert_eq!(receipt.source, source);
}

/// 核对独立历史续轮在原账号额度耗尽、达到用量上限或局部准入排队受阻时回退健康账号，无备选时保留原 429。@return 无。
#[tokio::test]
async fn portable_history_falls_back_from_exhausted_or_limited_receipt_account() {
    use chrono::Duration as ChronoDuration;
    use sqlx::any::{AnyPoolOptions, install_default_drivers};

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
    let store = Arc::new(AccountStore::new(pool.clone(), "sqlite".into()));
    let settings = Arc::new(SettingsStore::new(pool));
    let account_svc = Arc::new(AccountService::new(
        store.clone(),
        Arc::new(MemoryStore::new()),
        settings,
    ));

    let create_account = |email: &str| {
        let store = store.clone();
        let email = email.to_owned();
        async move {
            let mut account: Account = serde_json::from_value(json!({
                "id": 0,
                "name": email,
                "email": email,
                "platform": "antigravity",
                "status": "active",
                "device_id": "synthetic-device",
                "canonical_env": {},
                "canonical_prompt_env": {},
                "canonical_process": {},
                "concurrency": 1,
                "priority": 50,
                "created_at": Utc::now(),
                "updated_at": Utc::now(),
            }))
            .unwrap();
            account.expires_at = Some(Utc::now() + ChronoDuration::hours(1));
            account.usage_data = json!({
                "capabilities": {"model_mappings": {"gemini-synthetic": "MODEL_PLACEHOLDER_M36"}}
            });
            store.create(&mut account).await.unwrap();
            account
        }
    };
    let mut original = create_account("portable-orig@example.test").await;
    let healthy = create_account("portable-healthy@example.test").await;
    let models = [String::from("gemini-synthetic")];
    let media = BTreeSet::new();
    let all_token = ApiToken {
        id: 21,
        name: "all".into(),
        token: "all".into(),
        allowed_accounts: String::new(),
        blocked_accounts: String::new(),
        status: ApiTokenStatus::Active,
        created_at: Utc::now(),
        updated_at: Utc::now(),
    };
    let only_original_token = ApiToken {
        allowed_accounts: original.id.to_string(),
        ..all_token.clone()
    };
    let observed_at_ms = Utc::now().timestamp_millis();
    let reset_at = (Utc::now() + ChronoDuration::hours(2)).to_rfc3339();
    let quota_json = |remaining: f64| {
        json!({
            "groups": {
                "observed_at_ms": observed_at_ms,
                "items": [{
                    "name": "Gemini Models",
                    "windows": [{
                        "id": "gemini-5h",
                        "period": "5h",
                        "remaining_fraction": remaining,
                        "reset_at": reset_at
                    }]
                }]
            }
        })
    };

    // 场景 1：原回执账号目标模型组额度耗尽 -> 切换到健康账号；若令牌仅限原账号则保留 429。
    original.usage_data["platform_quota"] = quota_json(0.0);
    store
        .update_usage(original.id, &original.usage_data.to_string())
        .await
        .unwrap();
    let mut unavailable = Vec::new();
    let mut last_error = None;
    let (_, selected, _) = select_portable_history_account(
        &account_svc,
        AgySelectionRequest {
            token: &all_token,
            models: &models,
            media: &media,
            session_key: Some("portable-exhausted-session"),
            preferred_session_key: None,
            receipt_account: Some(original.id),
            streaming: true,
            deadline: Instant::now() + Duration::from_secs(5),
        },
        &mut unavailable,
        &mut last_error,
    )
    .await
    .unwrap();
    assert_eq!(selected.id, healthy.id);
    assert_eq!(unavailable, vec![original.id]);

    let mut only_unavailable = Vec::new();
    let mut only_error = None;
    let exhausted_err = select_portable_history_account(
        &account_svc,
        AgySelectionRequest {
            token: &only_original_token,
            models: &models,
            media: &media,
            session_key: Some("portable-only-orig-session"),
            preferred_session_key: None,
            receipt_account: Some(original.id),
            streaming: true,
            deadline: Instant::now() + Duration::from_secs(5),
        },
        &mut only_unavailable,
        &mut only_error,
    )
    .await
    .err()
    .expect("无备选账号应返回错误");
    assert!(matches!(exhausted_err, AppError::TooManyRequests(_)));

    // 场景 2：原回执账号触发 5h 用量上限 -> 切换到健康账号。
    original.five_hour_usage_limit_percent = 80;
    store.update(&original).await.unwrap();
    original.usage_data["platform_quota"] = quota_json(0.1);
    store
        .update_usage(original.id, &original.usage_data.to_string())
        .await
        .unwrap();
    let mut limit_unavailable = Vec::new();
    let mut limit_error = None;
    let (_, selected_after_limit, _) = select_portable_history_account(
        &account_svc,
        AgySelectionRequest {
            token: &all_token,
            models: &models,
            media: &media,
            session_key: Some("portable-limit-session"),
            preferred_session_key: None,
            receipt_account: Some(original.id),
            streaming: true,
            deadline: Instant::now() + Duration::from_secs(5),
        },
        &mut limit_unavailable,
        &mut limit_error,
    )
    .await
    .unwrap();
    assert_eq!(selected_after_limit.id, healthy.id);

    // 场景 3：原回执账号等待队列已满（choose 返回 AdmissionLimited）且请求仍有预算 -> 切换到健康账号。
    original.five_hour_usage_limit_percent = 0;
    store.update(&original).await.unwrap();
    original.usage_data["platform_quota"] = quota_json(0.9);
    store
        .update_usage(original.id, &original.usage_data.to_string())
        .await
        .unwrap();
    let queue = account_svc
        .get_or_create_queue(original.id, original.concurrency)
        .await;
    let held_slot = queue
        .acquire(Duration::from_secs(5), DEFAULT_REQUEST_SLOT_UNITS)
        .await
        .unwrap();
    let waiter_1 = tokio::spawn({
        let queue = queue.clone();
        async move {
            let _ = queue
                .acquire(Duration::from_secs(5), DEFAULT_REQUEST_SLOT_UNITS)
                .await;
        }
    });
    let waiter_2 = tokio::spawn({
        let queue = queue.clone();
        async move {
            let _ = queue
                .acquire(Duration::from_secs(5), DEFAULT_REQUEST_SLOT_UNITS)
                .await;
        }
    });
    for _ in 0..50 {
        if account_svc.get_account_capacity_info(&original).await.queued >= 2 {
            break;
        }
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
    assert!(account_svc.get_account_capacity_info(&original).await.queued >= 2);
    let mut busy_unavailable = Vec::new();
    let mut busy_error = None;
    let (_, selected_after_busy, _) = select_portable_history_account(
        &account_svc,
        AgySelectionRequest {
            token: &all_token,
            models: &models,
            media: &media,
            session_key: Some("portable-busy-session"),
            preferred_session_key: None,
            receipt_account: Some(original.id),
            streaming: true,
            deadline: Instant::now() + Duration::from_secs(5),
        },
        &mut busy_unavailable,
        &mut busy_error,
    )
    .await
    .unwrap();
    assert_eq!(selected_after_busy.id, healthy.id);
    assert_eq!(busy_unavailable, vec![original.id]);
    waiter_1.abort();
    waiter_2.abort();
    drop(held_slot);
}

/// 核对 AGY 本地进度摘要响应（`agy_agent_summary`）在声明 `dangerous_tool_use` 且启用
/// 兜底模拟时补齐空 `tool_uses` 的 `safeguard_results`，同时保留零计费回执头与零用量；
/// `passthrough` 或未声明 `dangerous_tool_use` 时保持原样。@return 无。
#[tokio::test]
async fn agy_agent_summary_injects_safeguard_results_and_preserves_local_receipt() {
    use axum::body::to_bytes;

    use crate::service::agent_summary::{AGENT_SUMMARY_EXAMPLES, AGENT_SUMMARY_HEADER};
    use crate::service::gateway::AutoModeSafeguardMode;

    let (service, account_svc, token, turn) = websearch_tool_turn_fixture().await;
    let model = turn.model.requested.clone();
    let prompt = format!("{AGENT_SUMMARY_HEADER}{AGENT_SUMMARY_EXAMPLES}");
    let mut headers = HeaderMap::new();
    headers.insert(
        "x-claude-code-session-id",
        "synthetic-agent-summary".parse().unwrap(),
    );
    let expected_safeguard = json!([{
        "type": "dangerous_tool_use",
        "status": {
            "type": "available",
            "tool_uses": {},
        },
    }]);
    let zero_usage = json!({
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_read_input_tokens": 0,
    });
    let call_summary = |streaming: bool,
                        request_has_safeguard: bool,
                        safeguard_config_mode: AutoModeSafeguardMode| {
        let service = service.clone();
        let account_svc = account_svc.clone();
        let token = token.clone();
        let model = model.clone();
        let prompt = prompt.clone();
        let headers = headers.clone();
        async move {
            let mut request = json!({
                "model": model,
                "max_tokens": 128,
                "stream": streaming,
                "messages": [
                    {
                        "role": "assistant",
                        "content": [{
                            "type": "tool_use",
                            "id": "toolu_summary_1",
                            "name": "Read",
                            "input": {"file_path": "/fixture/main.rs"},
                        }],
                    },
                    {
                        "role": "user",
                        "content": [
                            {"type": "tool_result", "tool_use_id": "toolu_summary_1", "content": "ok"},
                            {"type": "text", "text": prompt},
                        ],
                    },
                ],
            });
            if request_has_safeguard {
                request["safeguards"] = json!([{
                    "type": "dangerous_tool_use",
                    "classifier_context": {"permission_mode": "auto"},
                }]);
            }
            generate_messages(
                service,
                account_svc,
                token,
                MessagesIngress {
                    raw: Bytes::from(request.to_string()),
                    request,
                    headers: headers.clone(),
                    session: RequestSession::agy_messages(1, &headers, &Value::Null),
                    auxiliary: MessagesAuxiliary::SideQuery,
                    started: Instant::now(),
                    cutover: None,
                    full_egress: false,
                    safeguard_config_mode,
                    request_has_safeguard,
                },
            )
            .await
        }
    };

    // 1. SSE + MockAllow：保留回执头和零用量，并补齐 safeguard_results
    let sse_resp = call_summary(true, true, AutoModeSafeguardMode::MockAllow).await;
    assert_eq!(sse_resp.status(), StatusCode::OK);
    assert_eq!(
        sse_resp.headers()["x-flower2api-local-response"],
        "agy_agent_summary"
    );
    let sse_bytes = to_bytes(sse_resp.into_body(), 16 * 1024).await.unwrap();
    let events: Vec<Value> = std::str::from_utf8(&sse_bytes)
        .unwrap()
        .lines()
        .filter_map(|line| line.strip_prefix("data: "))
        .map(|payload| serde_json::from_str::<Value>(payload).unwrap())
        .collect();
    assert_eq!(events[0]["message"]["usage"], zero_usage);
    let delta = events
        .iter()
        .find(|event| event["type"] == "message_delta")
        .expect("AGY 本地进度 SSE 应含 message_delta");
    assert_eq!(delta["delta"]["stop_reason"], "end_turn");
    assert_eq!(delta["usage"], zero_usage);
    assert_eq!(delta["delta"]["safeguard_results"], expected_safeguard);

    // 2. JSON + MockBlock：保留回执头和零用量，并补齐 safeguard_results
    let json_resp = call_summary(false, true, AutoModeSafeguardMode::MockBlock).await;
    assert_eq!(json_resp.status(), StatusCode::OK);
    assert_eq!(
        json_resp.headers()["x-flower2api-local-response"],
        "agy_agent_summary"
    );
    let body: Value =
        serde_json::from_slice(&to_bytes(json_resp.into_body(), 16 * 1024).await.unwrap()).unwrap();
    assert_eq!(body["usage"], zero_usage);
    assert_eq!(body["stop_reason"], "end_turn");
    assert_eq!(body["safeguard_results"], expected_safeguard);

    // 3. 未声明 safeguards 或 passthrough 时不得注入
    for (has_sg, mode) in [
        (false, AutoModeSafeguardMode::MockAllow),
        (true, AutoModeSafeguardMode::Passthrough),
    ] {
        let resp = call_summary(false, has_sg, mode).await;
        assert_eq!(resp.status(), StatusCode::OK);
        let body: Value =
            serde_json::from_slice(&to_bytes(resp.into_body(), 16 * 1024).await.unwrap()).unwrap();
        assert!(body.get("safeguard_results").is_none());
    }
}

/// 核对新 V2 内核基于原轮冻结 `native_tui_tool_arg_schemas` 的参数核对边界：
/// 客户端剥离未声明额外键与可选 null 键（含同时补齐默认键、回填省略 tools）命中热认领；
/// 删去必填可空键、删去已声明非空键、篡改共有键值、无调用 ID 批次与旧内核缺省能力位均拒绝并输出脱敏 `call_args_diff`。
/// @return 无。
#[tokio::test]
async fn tui_call_arg_schemas_allows_undeclared_and_optional_null_stripping_only() {
    // 1. 畸形能力声明必须 fail-closed 返回 None，避免错误放宽匹配。
    assert!(parse_tui_call_arg_schemas(&json!({})).is_none());
    assert!(parse_tui_call_arg_schemas(&json!({
        "native_tui_tool_arg_schemas": {"Edit": {"properties": 123, "required": []}}
    }))
    .is_none());
    assert!(parse_tui_call_arg_schemas(&json!({
        "native_tui_tool_arg_schemas": {"Edit": {"properties": ["a"], "required": "a"}}
    }))
    .is_none());

    let native_event = json!({
        "native_tui_tool_client_args": true,
        "native_tui_tool_arg_schemas": {
            "Edit": {
                "properties": ["file_path", "old_string", "new_string", "replace_all", "timeout", "offset", "required_nullable"],
                "required": ["file_path", "old_string", "new_string", "required_nullable"]
            }
        }
    });
    let frozen_schemas = parse_tui_call_arg_schemas(&native_event).expect("合法 schema 应解析成功");

    let (service, token, base_turn, _) = side_query_tool_turn_fixture().await;
    let model = base_turn.model.requested.clone();
    let deadline = Instant::now() + Duration::from_secs(30);
    let session = "schema-arg-strip";

    let seed_turn = |tag: &str,
                     call: Value,
                     schemas: Option<HashMap<String, ToolArgSchema>>| {
        let service = service.clone();
        let token = token.clone();
        let account = base_turn.account.clone();
        let transport = base_turn.transport.clone();
        let model = model.clone();
        let tag = tag.to_owned();
        async move {
            let prefix = json!([{"role": "user", "parts": [{"text": format!("合成任务 {tag}")}]}]);
            let calls = vec![call];
            let key = BatchKey::new(token.id, &model, prefix.as_array().unwrap(), &calls);
            let source = format!("source-{tag}");
            let waiting = Receipt::new(
                &key,
                account.id,
                tool_scope(true, Some(session)),
                Some(&source),
                vec![None],
            );
            assert!(service.receipts.insert(&key, &waiting).await.unwrap());
            service.registry().turns.insert(
                source,
                ToolTurn {
                    token_id: token.id,
                    derived_session_id: None,
                    account,
                    model: RoutedModel {
                        requested: model.clone(),
                        resolved: model,
                    },
                    contents: prefix.clone(),
                    runtime_contents: None,
                    calls,
                    call_signatures: vec![None],
                    strict_signatures: true,
                    deadline,
                    admission: None,
                    transport,
                    previous_request_id: format!("attempt-{tag}"),
                    tui_revision: Some("fixture-revision".into()),
                    tui_snapshot: None,
                    tui_credential_relay: false,
                    tui_text_followup_system: None,
                    client_args: true,
                    call_arg_schemas: schemas,
                    bash_cd_strip: false,
                    system_prompt_policy: AgySystemPromptPolicy::default(),
                    receipt_body: None,
                    retained: false,
                    claimed: false,
                    cutover: None,
                    search: None,
                    configured_mode: AgyToolContinuationMode::Claim,
                    mode: AgyToolContinuationMode::Claim,
                    native_model: AgyModelId::Number(36),
                    history_closed: None,
                    pending_tool_bytes: 0,
                    physical_closed: false,
                    parked_batch: None,
                    session_scope: Some(session.into()),
                    base_session_scope: None,
                    _history_bytes: None,
                    unbudgeted_history: false,
                },
            );
            prefix
        }
    };

    let original_call = |id: Option<&str>| {
        let mut call = json!({
            "name": "Edit",
            "args": {
                "file_path": "src/main.rs",
                "old_string": "SECRET_OLD_VALUE",
                "new_string": "SECRET_NEW_VALUE",
                "required_nullable": null,
                "timeout": null,
                "offset": 42,
                "cwd": "/tmp/hallucinated-extra-key"
            }
        });
        if let Some(ident) = id {
            call["id"] = json!(ident);
        }
        call
    };

    let make_backfill = |prefix: &Value, call: Value, response_id: Option<&str>| {
        let mut resp = json!({"name": "Edit", "response": {"result": "ok"}});
        if let Some(ident) = response_id {
            resp["id"] = json!(ident);
        }
        // 故意省略回填轮的 tools 字段，验证完全依赖原轮冻结 call_arg_schemas。
        json!({
            "contents": [
                prefix[0],
                {"role": "model", "parts": [{"functionCall": call}]},
                {"role": "user", "parts": [{"functionResponse": resp}]}
            ]
        })
    };

    // 2. 新内核：剥离未声明额外键 cwd + 剥离可选 null 键 timeout + 补齐默认键 replace_all -> 命中热认领。
    let prefix_ok = seed_turn("ok", original_call(Some("call_ok")), Some(frozen_schemas.clone())).await;
    let body_ok = make_backfill(
        &prefix_ok,
        json!({
            "id": "call_ok",
            "name": "Edit",
            "args": {
                "file_path": "src/main.rs",
                "old_string": "SECRET_OLD_VALUE",
                "new_string": "SECRET_NEW_VALUE",
                "required_nullable": null,
                "offset": 42,
                "replace_all": false
            }
        }),
        Some("call_ok"),
    );
    let Some(Continuation::Generate(_, _, claim)) = service
        .continuation(
            &token,
            &model,
            &body_ok,
            &[],
            Some(session),
            ResponseProtocol::Messages,
            false,
            "req-ok",
            deadline,
            None,
        )
        .await
        .unwrap()
    else {
        panic!("剥离未声明额外键和可选 null 键并补齐默认键应命中热认领");
    };
    assert!(claim.runtime_contents.is_none());
    drop(claim);

    // 3. 负测矩阵：必填可空键删除 / 已声明非空键删除 / 共有键值篡改 / 旧内核缺能力位 / 无 ID 批次。
    let cases = [
        (
            "req-null-removed",
            Some("call_req_null"),
            Some(frozen_schemas.clone()),
            json!({
                "id": "call_req_null",
                "name": "Edit",
                "args": {
                    "file_path": "src/main.rs",
                    "old_string": "SECRET_OLD_VALUE",
                    "new_string": "SECRET_NEW_VALUE",
                    "offset": 42
                }
            }),
            "required_key_removed",
        ),
        (
            "declared-removed",
            Some("call_declared"),
            Some(frozen_schemas.clone()),
            json!({
                "id": "call_declared",
                "name": "Edit",
                "args": {
                    "file_path": "src/main.rs",
                    "old_string": "SECRET_OLD_VALUE",
                    "new_string": "SECRET_NEW_VALUE",
                    "required_nullable": null
                }
            }),
            "declared_key_removed",
        ),
        (
            "value-changed",
            Some("call_val"),
            Some(frozen_schemas.clone()),
            json!({
                "id": "call_val",
                "name": "Edit",
                "args": {
                    "file_path": "src/main.rs",
                    "old_string": "SECRET_TAMPERED_VALUE",
                    "new_string": "SECRET_NEW_VALUE",
                    "required_nullable": null,
                    "offset": 42
                }
            }),
            "value_changed",
        ),
        (
            "legacy-kernel",
            Some("call_legacy"),
            None,
            json!({
                "id": "call_legacy",
                "name": "Edit",
                "args": {
                    "file_path": "src/main.rs",
                    "old_string": "SECRET_OLD_VALUE",
                    "new_string": "SECRET_NEW_VALUE",
                    "required_nullable": null,
                    "timeout": null,
                    "offset": 42
                }
            }),
            "key_removed",
        ),
    ];

    for (tag, id, schemas, client_call, expected_diff) in cases {
        let prefix = seed_turn(tag, original_call(id), schemas).await;
        let body = make_backfill(&prefix, client_call, id);
        let Some(Continuation::History(fork, _, _)) = service
            .continuation(
                &token,
                &model,
                &body,
                &[],
                Some(session),
                ResponseProtocol::Messages,
                false,
                &format!("req-{tag}"),
                deadline,
                None,
            )
            .await
            .unwrap()
        else {
            panic!("场景 {tag} 必须拒绝热续并触发 history_fork");
        };
        let detail = fork.history_fork_detail.expect("应产出结构化分叉诊断");
        assert_eq!(detail.trigger, "edited_history", "case={tag}");
        assert_eq!(detail.mismatch_kind.as_deref(), Some("call_args"), "case={tag}");
        assert_eq!(detail.call_args_diff.as_deref(), Some(expected_diff), "case={tag}");
        let serialized = serde_json::to_string(&detail).unwrap();
        for forbidden in [
            "SECRET_OLD_VALUE",
            "SECRET_NEW_VALUE",
            "SECRET_TAMPERED_VALUE",
            "required_nullable",
            "file_path",
            "offset",
            "timeout",
            "cwd",
        ] {
            assert!(
                !serialized.contains(forbidden),
                "脱敏诊断绝不能泄露键名或值 ({forbidden}): {serialized}"
            );
        }
    }

    // 4. 真实中转剥离 ID 场景（原调用携带原生 ID，仅入站回填省略 id）：即便具备 call_arg_schemas，
    //    剥离未声明键仍必须拒绝热续，且 inspect_tool_turn_match 返回受控 call_args_diff="key_removed"。
    let prefix_noid = seed_turn(
        "no-id-batch",
        original_call(Some("call_noid_origin")),
        Some(frozen_schemas.clone()),
    )
    .await;
    let body_noid = make_backfill(
        &prefix_noid,
        json!({
            "name": "Edit",
            "args": {
                "file_path": "src/main.rs",
                "old_string": "SECRET_OLD_VALUE",
                "new_string": "SECRET_NEW_VALUE",
                "required_nullable": null,
                "timeout": null,
                "offset": 42
            }
        }),
        None,
    );
    let batch_noid = ToolBatch::read(&body_noid).unwrap().unwrap();
    let noid_err = {
        let registry = service.registry();
        let turn_noid = registry.turns.get("source-no-id-batch").unwrap();
        inspect_tool_turn_match(turn_noid, &model, &batch_noid, ResponseProtocol::Messages)
            .expect_err("无调用 ID 回填剥离参数必须拒绝")
    };
    assert_eq!(noid_err.mismatch_kind.as_deref(), Some("call_args"));
    assert_eq!(noid_err.call_args_diff.as_deref(), Some("key_removed"));
    assert!(matches!(
        service
            .continuation(
                &token,
                &model,
                &body_noid,
                &[],
                Some(session),
                ResponseProtocol::Messages,
                false,
                "req-no-id-batch",
                deadline,
                None,
            )
            .await
            .unwrap(),
        Some(Continuation::History(_, _, _))
    ));

    // 5. P1-1：原调用仅含未声明额外键与可选 null 键，客户端裁剪后省略整个 args 字段时，网关与监督器一致视为空对象放行热认领。
    let zero_schemas = parse_tui_call_arg_schemas(&json!({
        "native_tui_tool_arg_schemas": {
            "ZeroArg": {"properties": [], "required": []}
        }
    }))
    .unwrap();
    let prefix_omit = seed_turn(
        "omit-args",
        json!({"id": "call_omit", "name": "ZeroArg", "args": {"cwd": "/tmp/extra", "opt": null}}),
        Some(zero_schemas),
    )
    .await;
    let body_omit = json!({
        "contents": [
            prefix_omit[0],
            {"role": "model", "parts": [{"functionCall": {"id": "call_omit", "name": "ZeroArg"}}]},
            {"role": "user", "parts": [{"functionResponse": {"id": "call_omit", "name": "ZeroArg", "response": {"result": "ok"}}}]}
        ]
    });
    let Some(Continuation::Generate(_, _, omit_claim)) = service
        .continuation(
            &token,
            &model,
            &body_omit,
            &[],
            Some(session),
            ResponseProtocol::Gemini,
            false,
            "req-omit-args",
            deadline,
            None,
        )
        .await
        .unwrap()
    else {
        panic!("裁剪全部额外/可选空键后省略整个 args 的精确 ID 回填应命中热认领");
    };
    assert!(omit_claim.runtime_contents.is_none());
}

/// 核对 V2 监督器声明 `native_tui_tool_bash_cd_strip=true` 时，网关对精确 ID 的 Bash 工具放行
/// 单段合法 `cd <dir> && ` 前缀剥离并命中热认领，同时对旧内核缺省能力位、无 ID 批次、非 Bash 工具、
/// 含 shell 元字符/选项前缀的目录及命令主体改写严格拒绝并输出脱敏 `call_args_diff="value_changed"`。
/// @return 无。
#[tokio::test]
async fn tui_bash_cd_prefix_strip_hot_claim_and_guards() {
    let native_event = json!({
        "native_tui_tool_client_args": true,
        "native_tui_tool_bash_cd_strip": true,
        "native_tui_tool_arg_schemas": {
            "Bash": {
                "properties": ["command", "description", "timeout"],
                "required": ["command"]
            },
            "CustomTool": {
                "properties": ["command"],
                "required": ["command"]
            }
        }
    });
    let frozen_schemas = parse_tui_call_arg_schemas(&native_event).expect("合法 schema 应解析成功");

    let (service, token, base_turn, _) = side_query_tool_turn_fixture().await;
    let model = base_turn.model.requested.clone();
    let deadline = Instant::now() + Duration::from_secs(30);
    let session = "bash-cd-strip";

    let seed_bash_turn = |tag: &str, call: Value, bash_cd_strip: bool| {
        let service = service.clone();
        let token = token.clone();
        let account = base_turn.account.clone();
        let transport = base_turn.transport.clone();
        let model = model.clone();
        let schemas = frozen_schemas.clone();
        let tag = tag.to_owned();
        async move {
            let prefix = json!([{"role": "user", "parts": [{"text": format!("bash 任务 {tag}")}]}]);
            let calls = vec![call];
            let key = BatchKey::new(token.id, &model, prefix.as_array().unwrap(), &calls);
            let source = format!("source-{tag}");
            let waiting = Receipt::new(
                &key,
                account.id,
                tool_scope(true, Some(session)),
                Some(&source),
                vec![None],
            );
            assert!(service.receipts.insert(&key, &waiting).await.unwrap());
            service.registry().turns.insert(
                source,
                ToolTurn {
                    token_id: token.id,
                    derived_session_id: None,
                    account,
                    model: RoutedModel {
                        requested: model.clone(),
                        resolved: model,
                    },
                    contents: prefix.clone(),
                    runtime_contents: None,
                    calls,
                    call_signatures: vec![None],
                    strict_signatures: true,
                    deadline,
                    admission: None,
                    transport,
                    previous_request_id: format!("attempt-{tag}"),
                    tui_revision: Some("fixture-revision".into()),
                    tui_snapshot: None,
                    tui_credential_relay: false,
                    tui_text_followup_system: None,
                    client_args: true,
                    call_arg_schemas: Some(schemas),
                    bash_cd_strip,
                    system_prompt_policy: AgySystemPromptPolicy::default(),
                    receipt_body: None,
                    retained: false,
                    claimed: false,
                    cutover: None,
                    search: None,
                    configured_mode: AgyToolContinuationMode::Claim,
                    mode: AgyToolContinuationMode::Claim,
                    native_model: AgyModelId::Number(36),
                    history_closed: None,
                    pending_tool_bytes: 0,
                    physical_closed: false,
                    parked_batch: None,
                    session_scope: Some(session.into()),
                    base_session_scope: None,
                    _history_bytes: None,
                    unbudgeted_history: false,
                },
            );
            prefix
        }
    };

    let make_body = |prefix: &Value, call: Value, resp_id: Option<&str>, name: &str| {
        let mut resp = json!({"name": name, "response": {"result": "ok"}});
        if let Some(id) = resp_id {
            resp["id"] = json!(id);
        }
        json!({
            "contents": [
                prefix[0],
                {"role": "model", "parts": [{"functionCall": call}]},
                {"role": "user", "parts": [{"functionResponse": resp}]}
            ]
        })
    };

    // 1. 正向放行：未加引号路径（对应线上 -43B / -53B）、单引号含空格路径与双引号 UTF-8 路径剥离均命中热认领。
    for (tag, orig_cmd, stripped_cmd) in [
        (
            "unquoted-43b",
            "cd /home/mudssky/projects/dev-workspace && rg -n foo src/",
            "rg -n foo src/",
        ),
        (
            "unquoted-worktree",
            "cd /home/mudssky/.worktrees/melo-lyrics-custom-fonts && git status",
            "git status",
        ),
        (
            "single-quoted",
            "cd '/home/my user/work dir'  &&  npm test",
            "npm test",
        ),
        (
            "double-quoted-utf8",
            "cd \"/home/user/项目目录\" && pwd",
            "pwd",
        ),
        (
            "dot-current-dir",
            "cd . && cargo check",
            "cargo check",
        ),
        (
            "dot-slash-current-dir",
            "cd ./ && ls -la",
            "ls -la",
        ),
        (
            "windows-drive-path",
            "cd C:/work/repo && git status",
            "git status",
        ),
        (
            "windows-single-quoted",
            "cd 'C:\\work\\my repo' && git status",
            "git status",
        ),
    ] {
        let cid = format!("call_{tag}");
        let prefix = seed_bash_turn(
            tag,
            json!({"id": cid, "name": "Bash", "args": {"command": orig_cmd, "description": "run"}}),
            true,
        )
        .await;
        let body = make_body(
            &prefix,
            json!({"id": cid, "name": "Bash", "args": {"command": stripped_cmd, "description": "run"}}),
            Some(&cid),
            "Bash",
        );
        let Some(Continuation::Generate(_, _, claim)) = service
            .continuation(
                &token,
                &model,
                &body,
                &[],
                Some(session),
                ResponseProtocol::Messages,
                false,
                &format!("req-{tag}"),
                deadline,
                None,
            )
            .await
            .unwrap()
        else {
            panic!("合法 Bash cd 前缀剥离应命中热认领: {tag}");
        };
        assert!(claim.runtime_contents.is_none());
    }

    // 2. 滚动升级兼容与白名单缺失守卫：旧内核未声明 bash_cd_strip，或冻结白名单缺失 Bash 条目时，均须维持严格拒绝。
    let prefix_old = seed_bash_turn(
        "old-kernel",
        json!({"id": "call_old", "name": "Bash", "args": {"command": "cd /work && echo hi"}}),
        false,
    )
    .await;
    let body_old = make_body(
        &prefix_old,
        json!({"id": "call_old", "name": "Bash", "args": {"command": "echo hi"}}),
        Some("call_old"),
        "Bash",
    );
    let batch_old = ToolBatch::read(&body_old).unwrap().unwrap();
    let old_err = {
        let registry = service.registry();
        let turn_old = registry.turns.get("source-old-kernel").unwrap();
        inspect_tool_turn_match(turn_old, &model, &batch_old, ResponseProtocol::Messages)
            .expect_err("旧内核缺省能力位不得放行 Bash cd 前缀剥离")
    };
    assert_eq!(old_err.mismatch_kind.as_deref(), Some("call_args"));
    assert_eq!(old_err.call_args_diff.as_deref(), Some("value_changed"));

    let prefix_empty_schema = seed_bash_turn(
        "missing-bash-schema",
        json!({"id": "call_missing_schema", "name": "Bash", "args": {"command": "cd /work && echo hi"}}),
        true,
    )
    .await;
    service
        .registry()
        .turns
        .get_mut("source-missing-bash-schema")
        .unwrap()
        .call_arg_schemas = Some(HashMap::new());
    let body_empty_schema = make_body(
        &prefix_empty_schema,
        json!({"id": "call_missing_schema", "name": "Bash", "args": {"command": "echo hi"}}),
        Some("call_missing_schema"),
        "Bash",
    );
    let batch_empty_schema = ToolBatch::read(&body_empty_schema).unwrap().unwrap();
    let missing_schema_err = {
        let registry = service.registry();
        let turn_missing = registry.turns.get("source-missing-bash-schema").unwrap();
        inspect_tool_turn_match(
            turn_missing,
            &model,
            &batch_empty_schema,
            ResponseProtocol::Messages,
        )
        .expect_err("冻结白名单缺失 Bash 条目时必须退回严格比较，与监督器保持一致")
    };
    assert_eq!(missing_schema_err.mismatch_kind.as_deref(), Some("call_args"));
    assert_eq!(missing_schema_err.call_args_diff.as_deref(), Some("value_changed"));

    // 3. 安全反例：非 Bash 工具、命令主体被篡改、多段串联剥离、相对子目录/父目录/`..`穿越/`~`展开、
    //    目录含元字符/控制字符/选项前缀、空命令与无 ID 批次均严格拒绝。
    for (tag, tool_name, orig_cmd, act_cmd, with_id) in [
        ("non-bash", "CustomTool", "cd /work && echo hi", "echo hi", true),
        ("body-changed", "Bash", "cd /work && echo a", "echo b", true),
        ("double-cd", "Bash", "cd /a && cd /b && echo hi", "echo hi", true),
        ("rel-subdir", "Bash", "cd packages/api && npm test", "npm test", true),
        ("rel-dot-subdir", "Bash", "cd ./packages/api && npm test", "npm test", true),
        ("rel-parent", "Bash", "cd .. && npm test", "npm test", true),
        ("abs-traversal", "Bash", "cd /repo/../other && npm test", "npm test", true),
        ("win-traversal", "Bash", "cd 'C:\\repo\\..\\other' && npm test", "npm test", true),
        ("tilde-expand", "Bash", "cd ~/project && npm test", "npm test", true),
        ("ctrl-in-quote", "Bash", "cd '/work\tdir' && echo hi", "echo hi", true),
        ("semi-inject", "Bash", "cd /tmp;evil && echo hi", "echo hi", true),
        ("subshell-inject", "Bash", "cd $(id) && echo hi", "echo hi", true),
        ("dq-expand", "Bash", "cd \"$HOME/work\" && echo hi", "echo hi", true),
        ("dash-opt", "Bash", "cd - && echo hi", "echo hi", true),
        ("unc-prefix", "Bash", "cd //server/share && echo hi", "echo hi", true),
        ("empty-rest", "Bash", "cd /work && echo hi", "", true),
        ("no-id", "Bash", "cd /work && echo hi", "echo hi", false),
    ] {
        let cid = format!("call_{tag}");
        let prefix = seed_bash_turn(
            tag,
            json!({"id": cid, "name": tool_name, "args": {"command": orig_cmd}}),
            true,
        )
        .await;
        let mut call_val = json!({"name": tool_name, "args": {"command": act_cmd}});
        if with_id {
            call_val["id"] = json!(cid);
        }
        let body = make_body(&prefix, call_val, with_id.then_some(cid.as_str()), tool_name);
        let batch = ToolBatch::read(&body).unwrap().unwrap();
        let err = {
            let registry = service.registry();
            let turn = registry.turns.get(&format!("source-{tag}")).unwrap();
            inspect_tool_turn_match(turn, &model, &batch, ResponseProtocol::Messages)
                .expect_err(&format!("安全反例必须拒绝: {tag}"))
        };
        assert_eq!(err.mismatch_kind.as_deref(), Some("call_args"), "case={tag}");
        assert_eq!(err.call_args_diff.as_deref(), Some("value_changed"), "case={tag}");
    }
}
