use std::sync::Arc;

use chrono::{DateTime, Utc};
use serde_json::Value;
use tokio::runtime::Handle;
use tracing::warn;

use crate::service::usage::MessageUsage;
use crate::service::usage_pricing::calculate_cost;
use crate::store::usage_store::{UsageRecord, UsageStore};

/// 反重力一次真实发送尝试的账本观察器。公开响应和诊断均独立于用量写入。
pub(super) struct AgyUsageRecorder {
    store: Arc<UsageStore>,
    record: Option<UsageRecord>,
    prompt: Option<u64>,
    cached: Option<u64>,
    candidates: Option<u64>,
    thoughts: Option<u64>,
    archive_output: Option<u64>,
    total: Option<u64>,
    saw_generation: bool,
}

impl AgyUsageRecorder {
    /// 创建一次发送尝试的观察器。
    /// @param store 共享的本地账本。
    /// @param attempt_id 已提交作业的唯一尝试编号。
    /// @param account_id 本次执行的账号。
    /// @param model 已解析的实际上游目录型号。
    /// @param started_at 本次发送的开始时刻。
    /// @return 可以独立累积和收口的观察器。
    pub(super) fn new(
        store: Arc<UsageStore>,
        attempt_id: &str,
        account_id: i64,
        model: &str,
        started_at: DateTime<Utc>,
    ) -> Self {
        Self {
            store,
            record: Some(UsageRecord {
                record_id: attempt_id.to_owned(),
                account_id,
                started_at,
                model: model.to_owned(),
                usage: MessageUsage::default(),
                cost_usd: None,
                partial: true,
            }),
            prompt: None,
            cached: None,
            candidates: None,
            thoughts: None,
            archive_output: None,
            total: None,
            saw_generation: false,
        }
    }

    /// 观察已经核对尝试归属的源响应。
    /// @param frame 投影前的 Gemini 模型帧。
    /// @param archive_output 同次受信发送器提供的归档输出计数。
    /// @return 无返回值。
    pub(super) fn observe(&mut self, frame: &Value, archive_output: Option<u64>) {
        if self.record.is_none() || frame.get("error").is_some() {
            return;
        }
        let usage = &frame["usageMetadata"];
        // 上游可能分帧重复报告累计量。保留每项的最大值及明确的零观测。
        self.prompt = self.prompt.max(usage["promptTokenCount"].as_u64());
        self.cached = self.cached.max(usage["cachedContentTokenCount"].as_u64());
        self.candidates = self.candidates.max(usage["candidatesTokenCount"].as_u64());
        self.thoughts = self.thoughts.max(usage["thoughtsTokenCount"].as_u64());
        self.archive_output = self.archive_output.max(archive_output);
        self.total = self.total.max(usage["totalTokenCount"].as_u64());
        self.saw_generation |= frame["candidates"]
            .as_array()
            .is_some_and(|items| !items.is_empty())
            || frame["promptFeedback"].is_object();
    }

    /// 结束本次观测，并将有上游证据的调用异步落库一次。
    /// @param complete 是否已收到正常的生成终态。
    /// @return 无返回值。
    pub(super) fn finish(&mut self, complete: bool) {
        let Some(mut record) = self.record.take() else {
            return;
        };
        let has_priced_counts = [
            self.prompt,
            self.cached,
            self.candidates,
            self.thoughts,
            self.archive_output,
        ]
        .iter()
        .any(Option::is_some);
        if !(has_priced_counts || self.total.is_some() || complete && self.saw_generation) {
            return;
        }
        let cached = self.cached.unwrap_or(0);
        // archive_output 已包含思考量；与 Gemini 元数据的 candidates + thoughts 分别合计后取较大值，避免重复计入思考量。
        let output_tokens = self
            .candidates
            .unwrap_or(0)
            .saturating_add(self.thoughts.unwrap_or(0))
            .max(self.archive_output.unwrap_or(0));
        record.usage = MessageUsage {
            input_tokens: self.prompt.unwrap_or(0).saturating_sub(cached),
            cache_read_input_tokens: cached,
            output_tokens,
            ..Default::default()
        };
        if has_priced_counts {
            record.cost_usd = calculate_cost(&record.model, "", record.usage);
        }
        // agy_tui V2 仅通过归档字段 archive_output 报告含思考总输出（不写 candidates/total）；
        // V1 在思考阶段命中 MAX_TOKENS 时也可能仅报告 thoughtsTokenCount 与 totalTokenCount。
        let has_complete_output = self.archive_output.is_some()
            || ((self.candidates.is_some() || self.thoughts.is_some()) && self.total.is_some());
        record.partial = !(complete && self.prompt.is_some() && has_complete_output);
        if let Ok(runtime) = Handle::try_current() {
            let store = self.store.clone();
            runtime.spawn(async move {
                if let Err(error) = store.record(&record).await {
                    warn!(account_id = record.account_id, %error, "反重力用量写入失败");
                }
            });
        }
    }
}

impl Drop for AgyUsageRecorder {
    fn drop(&mut self) {
        self.finish(false);
    }
}

#[cfg(test)]
mod tests {
    use std::sync::Arc;
    use std::time::Duration;

    use chrono::Utc;
    use serde_json::json;
    use sqlx::Row;
    use sqlx::any::{AnyPoolOptions, install_default_drivers};
    use tokio::time::{sleep, timeout};

    use super::AgyUsageRecorder;
    use crate::store::{db, usage_store::UsageStore};

    #[tokio::test]
    async fn records_maxima_once_on_finish_and_preserves_partial_usage_on_drop() {
        install_default_drivers();
        let pool = AnyPoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .unwrap();
        db::migrate(&pool, "sqlite").await.unwrap();
        sqlx::query(
            "INSERT INTO accounts(id,email,token,device_id) VALUES(1,'usage@example.invalid','synthetic','synthetic')",
        )
        .execute(&pool)
        .await
        .unwrap();
        let store = Arc::new(UsageStore::new(pool.clone()));
        let now = Utc::now();
        let mut full = AgyUsageRecorder::new(store.clone(), "full", 1, "gemini-4-neon", now);
        full.observe(
            &json!({"usageMetadata": {
                "promptTokenCount": 100, "cachedContentTokenCount": 40,
                "candidatesTokenCount": 20, "thoughtsTokenCount": 3, "totalTokenCount": 123
            }}),
            Some(25),
        );
        full.observe(
            &json!({"usageMetadata": {
                "promptTokenCount": 80, "cachedContentTokenCount": 10,
                "candidatesTokenCount": 9, "thoughtsTokenCount": 7, "totalTokenCount": 96
            }}),
            Some(15),
        );
        full.finish(true);
        full.finish(false);
        drop(full);

        let mut partial =
            AgyUsageRecorder::new(store.clone(), "partial", 1, "gemini-5-unknown", now);
        partial.observe(
            &json!({"usageMetadata": {
                "promptTokenCount": 9, "cachedContentTokenCount": 20, "candidatesTokenCount": 3
            }}),
            None,
        );
        drop(partial);

        let mut rejected = AgyUsageRecorder::new(store, "rejected", 1, "gemini-4-neon", now);
        rejected.observe(&json!({"error": {"code": 429}}), None);
        drop(rejected);

        let rows = timeout(Duration::from_secs(5), async {
            loop {
                let rows = sqlx::query(
                    "SELECT record_id,input_tokens,output_tokens,cache_read_tokens,cache_write_tokens,\
                     CAST(COALESCE(cost_usd,-1.0) AS DOUBLE PRECISION) AS cost,partial\
                     \nFROM usage_records ORDER BY record_id",
                )
                .fetch_all(&pool)
                .await
                .unwrap();
                if rows.len() >= 2 {
                    break rows;
                }
                sleep(Duration::from_millis(10)).await;
            }
        })
        .await
        .unwrap();
        assert_eq!(rows.len(), 2);
        let full = &rows[0];
        assert_eq!(full.get::<String, _>("record_id"), "full");
        assert_eq!(full.get::<i64, _>("input_tokens"), 60);
        assert_eq!(full.get::<i64, _>("output_tokens"), 27);
        assert_eq!(full.get::<i64, _>("cache_read_tokens"), 40);
        assert_eq!(full.get::<i64, _>("cache_write_tokens"), 0);
        assert!((full.get::<f64, _>("cost") - 0.000591).abs() < 1e-12);
        assert_eq!(full.get::<i64, _>("partial"), 0);
        let partial = &rows[1];
        assert_eq!(partial.get::<String, _>("record_id"), "partial");
        assert_eq!(partial.get::<i64, _>("input_tokens"), 0);
        assert_eq!(partial.get::<i64, _>("output_tokens"), 3);
        assert_eq!(partial.get::<i64, _>("cache_read_tokens"), 20);
        assert_eq!(partial.get::<f64, _>("cost"), -1.0);
        assert_eq!(partial.get::<i64, _>("partial"), 1);
    }

    /// 核对 agy_tui V2 归档输出与 V1 纯思考截断不误标 partial，且混合输出不重复计入思考量。@return 无。
    #[tokio::test]
    async fn tui_archive_and_thinking_only_usage_record_as_complete_without_double_counting() {
        install_default_drivers();
        let pool = AnyPoolOptions::new()
            .max_connections(1)
            .connect("sqlite::memory:")
            .await
            .unwrap();
        db::migrate(&pool, "sqlite").await.unwrap();
        sqlx::query(
            "INSERT INTO accounts(id,email,token,device_id) VALUES(2,'tui-usage@example.invalid','synthetic','synthetic')",
        )
        .execute(&pool)
        .await
        .unwrap();
        let store = Arc::new(UsageStore::new(pool.clone()));
        let now = Utc::now();

        let mut tui_ok = AgyUsageRecorder::new(store.clone(), "1-tui-ok", 2, "gemini-4-neon", now);
        tui_ok.observe(
            &json!({"usageMetadata": {"promptTokenCount": 100, "cachedContentTokenCount": 40}}),
            Some(25),
        );
        tui_ok.finish(true);

        let mut tui_missing =
            AgyUsageRecorder::new(store.clone(), "2-tui-missing", 2, "gemini-4-neon", now);
        tui_missing.observe(
            &json!({"usageMetadata": {"promptTokenCount": 100, "cachedContentTokenCount": 40}}),
            None,
        );
        tui_missing.finish(true);

        let mut thoughts_only =
            AgyUsageRecorder::new(store.clone(), "3-thoughts-only", 2, "gemini-4-neon", now);
        thoughts_only.observe(
            &json!({"usageMetadata": {"promptTokenCount": 100, "thoughtsTokenCount": 18, "totalTokenCount": 118}}),
            None,
        );
        thoughts_only.finish(true);

        let mut archive_larger =
            AgyUsageRecorder::new(store, "4-archive-larger", 2, "gemini-4-neon", now);
        archive_larger.observe(
            &json!({"usageMetadata": {
                "promptTokenCount": 100, "cachedContentTokenCount": 40,
                "candidatesTokenCount": 10, "thoughtsTokenCount": 5, "totalTokenCount": 115
            }}),
            Some(25),
        );
        archive_larger.finish(true);

        let rows = timeout(Duration::from_secs(5), async {
            loop {
                let rows = sqlx::query(
                    "SELECT record_id,input_tokens,output_tokens,cache_read_tokens,\
                     CAST(COALESCE(cost_usd,-1.0) AS DOUBLE PRECISION) AS cost,partial\
                     \nFROM usage_records ORDER BY record_id",
                )
                .fetch_all(&pool)
                .await
                .unwrap();
                if rows.len() >= 4 {
                    break rows;
                }
                sleep(Duration::from_millis(10)).await;
            }
        })
        .await
        .unwrap();
        assert_eq!(rows.len(), 4);

        assert_eq!(rows[0].get::<String, _>("record_id"), "1-tui-ok");
        assert_eq!(rows[0].get::<i64, _>("input_tokens"), 60);
        assert_eq!(rows[0].get::<i64, _>("cache_read_tokens"), 40);
        assert_eq!(rows[0].get::<i64, _>("output_tokens"), 25);
        assert!((rows[0].get::<f64, _>("cost") - 0.000561).abs() < 1e-12);
        assert_eq!(rows[0].get::<i64, _>("partial"), 0);

        assert_eq!(rows[1].get::<String, _>("record_id"), "2-tui-missing");
        assert_eq!(rows[1].get::<i64, _>("partial"), 1);

        assert_eq!(rows[2].get::<String, _>("record_id"), "3-thoughts-only");
        assert_eq!(rows[2].get::<i64, _>("output_tokens"), 18);
        assert_eq!(rows[2].get::<i64, _>("partial"), 0);

        assert_eq!(rows[3].get::<String, _>("record_id"), "4-archive-larger");
        assert_eq!(rows[3].get::<i64, _>("output_tokens"), 25);
        assert!((rows[3].get::<f64, _>("cost") - 0.000561).abs() < 1e-12);
        assert_eq!(rows[3].get::<i64, _>("partial"), 0);
    }
}
