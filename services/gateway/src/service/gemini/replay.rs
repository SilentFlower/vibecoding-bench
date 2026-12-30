//! 已受理工具续轮的提交回执和短期响应缓存。

use std::mem::size_of;
use std::ops::Deref;
use std::sync::{Arc, Mutex, OnceLock};

use futures_util::{Stream, stream};
use serde::ser::{Serialize, SerializeMap, Serializer};
use serde_json::Value;
use sha2::{Digest, Sha256};
use tokio::sync::{OwnedSemaphorePermit, Semaphore, watch};
use tokio::time::{Instant, timeout_at};

use crate::error::AppError;
use crate::service::gateway::AutoModeSafeguardMode;
use crate::service::system_update::InferenceCutover;

use super::{AGY_TOOL_WAIT_LIMIT, SubmittedToolInput, agy_generation_timeout};

/// 重试比对使用入站 JSON，原生历史的归一化不改变它。
#[derive(Clone, PartialEq, Eq, Hash)]
pub(super) struct ReplayKey {
    token_id: i64,
    model: String,
    body_digest: [u8; 32],
}

impl ReplayKey {
    /// 计算已鉴权请求的正文身份，不保留正文副本。
    /// @param token_id 入口令牌 ID。@param model 公开模型。@param body 完整入站 JSON。
    /// @return 用于定位已受理响应的身份。
    pub(super) fn new(token_id: i64, model: &str, body: &Value) -> Result<Self, AppError> {
        let mut digest = Sha256::new();
        serde_json::to_writer(&mut digest, &SortedJson(body))
            .map_err(|_| AppError::BadRequest("Gemini正文无效".into()))?;
        Ok(Self {
            token_id,
            model: model.to_owned(),
            body_digest: digest.finalize().into(),
        })
    }

    /// 编码持久回执的正文摘要。@return 固定十六进制。
    pub(super) fn digest(&self) -> String {
        self.body_digest
            .iter()
            .map(|byte| format!("{byte:02x}"))
            .collect()
    }
}

pub(super) struct SortedJson<'a>(pub(super) &'a Value);

impl Serialize for SortedJson<'_> {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        match self.0 {
            Value::Object(object) => {
                // 只排序借用的字段，避免改写实际入站或为大正文保留额外副本。
                let mut ordered: Vec<_> = object.iter().collect();
                ordered.sort_unstable_by_key(|(name, _)| *name);
                let mut map = serializer.serialize_map(Some(ordered.len()))?;
                for (name, value) in ordered {
                    map.serialize_entry(name, &SortedJson(value))?;
                }
                map.end()
            }
            Value::Array(items) => serializer.collect_seq(items.iter().map(SortedJson)),
            value => value.serialize(serializer),
        }
    }
}

struct StoredFrame {
    encoded: Box<[u8]>,
    _reservation: OwnedSemaphorePermit,
}

/// 有界保留实际原生历史，供有物理收口证明的失败恢复。
pub(super) struct RuntimeContents {
    pub(super) value: Arc<Value>,
    _reservation: OwnedSemaphorePermit,
}

#[derive(Default)]
struct ReplayState {
    frames: Vec<Arc<StoredFrame>>,
    tui_sse_keepalive: bool,
    unavailable: bool,
    terminal: Option<Result<(), AppError>>,
    first_output_deadline: Option<Instant>,
    closing: bool,
    attempt: Option<ReplayAttempt>,
}

/// 已进入发送边界的原尝试。观察到模型启动后才能确认原生已执行。
#[derive(Clone)]
pub(super) struct ReplayAttempt {
    pub(super) id: String,
    pub(super) model_observed: bool,
    tool_results_delivered: bool,
}

/// 同一生成的已交付帧、出站边界和读者进度。
pub(super) struct ToolReplay {
    pub(super) account_id: i64,
    pub(super) request_id: String,
    pub(super) derived_session_id: Option<String>,
    pub(super) session_scope: Option<String>,
    pub(super) body_key: String,
    pub(super) submitted_input: OnceLock<SubmittedToolInput>,
    safeguard_mode: OnceLock<AutoModeSafeguardMode>,
    runtime: Mutex<Option<Arc<RuntimeContents>>>,
    planned_deadline: Instant,
    sender_deadline: OnceLock<Instant>,
    pub(super) cutover: Option<InferenceCutover>,
    budget: Arc<Semaphore>,
    _receipt_reservation: Option<OwnedSemaphorePermit>,
    frames: Mutex<ReplayState>,
    changes: watch::Sender<()>,
}

impl ToolReplay {
    /// 在工具轮领取时冻结响应归属和预算。
    /// @param account_id 原账号。@param request_id 接续轮 HTTP 根。
    /// @param derived_session_id 工具原归属的派生会话。@param deadline 接续轮截止。
    /// @param cutover 维护清理信号。@param budget 共享帧缓存预算。
    /// @return 等待发送的响应记录。
    pub(super) fn new(
        account_id: i64,
        request_id: String,
        derived_session_id: Option<String>,
        deadline: Instant,
        cutover: Option<InferenceCutover>,
        budget: Arc<Semaphore>,
    ) -> Self {
        Self {
            account_id,
            request_id,
            derived_session_id,
            session_scope: None,
            body_key: String::new(),
            submitted_input: OnceLock::new(),
            safeguard_mode: OnceLock::new(),
            runtime: Mutex::default(),
            planned_deadline: deadline,
            sender_deadline: OnceLock::new(),
            cutover,
            budget,
            _receipt_reservation: None,
            frames: Mutex::new(ReplayState::default()),
            changes: watch::channel(()).0,
        }
    }

    /// 在首次生成派发上游前冻结本次共享回放使用的 `AutoModeSafeguardMode`（不纳入重连键）。
    ///
    /// @param mode 首次生成请求冻结的模式。
    /// @return 无；重复调用保持首次冻结值不变。
    pub(super) fn freeze_safeguard_mode(&self, mode: AutoModeSafeguardMode) {
        let _ = self.safeguard_mode.set(mode);
    }

    /// 读取本次共享回放冻结的 `AutoModeSafeguardMode`。
    ///
    /// @return 已冻结模式，未设置时回落 `Passthrough`。
    pub(super) fn safeguard_mode(&self) -> AutoModeSafeguardMode {
        self.safeguard_mode
            .get()
            .copied()
            .unwrap_or(AutoModeSafeguardMode::Passthrough)
    }

    /// 保留需要复用的已规范化历史。@param value 原生历史。@param permit 字节预算。@return 无。
    pub(super) fn keep_runtime_contents(&self, value: Arc<Value>, permit: OwnedSemaphorePermit) {
        *self
            .runtime
            .lock()
            .unwrap_or_else(|error| error.into_inner()) = Some(Arc::new(RuntimeContents {
            value,
            _reservation: permit,
        }));
    }

    /// 返回失败恢复需要的原生历史。@return 可用时持有预算的快照。
    pub(super) fn runtime_contents(&self) -> Option<Arc<RuntimeContents>> {
        self.runtime
            .lock()
            .unwrap_or_else(|error| error.into_inner())
            .clone()
    }

    /// 成功或明确终止恢复后释放历史字节，回执摘要继续保留。@return 无。
    pub(super) fn discard_runtime_contents(&self) {
        self.runtime
            .lock()
            .unwrap_or_else(|error| error.into_inner())
            .take();
    }

    /// 冻结实际协商的 sender 截止。@param deadline 同一生成的单调截止。@return 无。
    pub(super) fn set_sender_deadline(&self, deadline: Instant) {
        // 已选发送器的流式预算可能长于选号和准备阶段；重读须跟到同一次生成结束。
        let _ = self.sender_deadline.set(deadline);
        self.changes.send_replace(());
    }

    /// 读取已知的真实生成截止。@return 原准备或实际 sender 截止。
    pub(super) fn deadline(&self) -> Instant {
        self.sender_deadline
            .get()
            .copied()
            .unwrap_or(self.planned_deadline)
    }

    /// 返回轻量内存回执清理时刻。@return 原生成及工具等待窗口。
    pub(super) fn receipt_deadline(&self) -> Instant {
        self.deadline() + AGY_TOOL_WAIT_LIMIT
    }

    /// 在领取原批次之前为提交回执保留共享内存预算。
    /// @param key 规范化的重读键。@param budget 轻量回执独立预算。@return 可接纳回填时成功。
    pub(super) fn reserve_receipt(
        &mut self,
        key: &str,
        budget: &Arc<Semaphore>,
    ) -> Result<(), AppError> {
        // 原尝试与 HTTP 根同为 UUID，键还需由到期任务保存一份。
        let bytes = size_of::<Self>()
            + 2 * (key.len() + self.request_id.len())
            + self.body_key.len()
            + self.derived_session_id.as_ref().map_or(0, String::len)
            + self.session_scope.as_ref().map_or(0, String::len);
        let bytes = u32::try_from(bytes).map_err(|_| AppError::AgyToolReplayUnavailable)?;
        self._receipt_reservation = Some(
            budget
                .clone()
                .try_acquire_many_owned(bytes)
                .map_err(|_| AppError::AgyToolReplayUnavailable)?,
        );
        Ok(())
    }

    /// 在撤销原待续归属时登记原尝试。@param id 首次发送编号。@return 无。
    pub(super) fn mark_sending(&self, id: &str) {
        self.frames
            .lock()
            .unwrap_or_else(|error| error.into_inner())
            .attempt = Some(ReplayAttempt {
            id: id.to_owned(),
            model_observed: false,
            tool_results_delivered: false,
        });
        self.changes.send_replace(());
    }

    /// 等待当前准备者取得实际发送权，或在准备撤销后让读者重新定位本轮。
    /// @param until 当前读者的准备截止。@return 可以订阅当前发送时为真。
    pub(super) async fn wait_submission(&self, until: Instant) -> Result<bool, AppError> {
        let mut changes = self.changes.subscribe();
        loop {
            {
                let state = self
                    .frames
                    .lock()
                    .unwrap_or_else(|error| error.into_inner());
                if state.attempt.is_some() {
                    return Ok(true);
                }
                if state.terminal.is_some() {
                    return Ok(false);
                }
            }
            if !matches!(timeout_at(until, changes.changed()).await, Ok(Ok(()))) {
                return Err(AppError::AgyToolReplayUnavailable);
            }
        }
    }

    /// 确认原生工具结果实际送达。@param id 已发送的续答尝试 ID。@return 命中该尝试时为真。
    pub(super) fn mark_tool_results_delivered(&self, id: &str) -> bool {
        let mut state = self
            .frames
            .lock()
            .unwrap_or_else(|error| error.into_inner());
        let Some(attempt) = state.attempt.as_mut().filter(|attempt| attempt.id == id) else {
            return false;
        };
        attempt.tool_results_delivered = true;
        true
    }

    /// 以受信原生事件确认已开始模型调用。@param id 原生尝试 ID。@return 无。
    pub(super) fn mark_model_observed(&self, id: &str) {
        let mut state = self
            .frames
            .lock()
            .unwrap_or_else(|error| error.into_inner());
        if let Some(attempt) = state.attempt.as_mut().filter(|attempt| attempt.id == id) {
            attempt.model_observed = true;
        }
    }

    /// 读取轻量的提交状态。@return 已进入发送边界的原尝试。
    pub(super) fn attempt(&self) -> Option<ReplayAttempt> {
        self.frames
            .lock()
            .unwrap_or_else(|error| error.into_inner())
            .attempt
            .clone()
    }

    /// 在执行期限之外，仅保留已进入发送边界的回执。
    /// @param now 当前单调时刻。@return 重试仍可定位原归属时为真。
    pub(super) fn retained(&self, now: Instant) -> bool {
        now < self.deadline() || (now < self.receipt_deadline() && self.attempt().is_some())
    }

    /// 判断失败回执的原响应是否已实际结束。@return 本地读取端仍在等待终态时为真。
    pub(super) fn pending(&self) -> bool {
        self.frames
            .lock()
            .unwrap_or_else(|error| error.into_inner())
            .terminal
            .is_none()
    }

    /// 按订阅数区分重读者与仅持有缓存的回执。@param self 原响应。@return 当前有重读订阅者时为真。
    pub(super) fn has_readers(&self) -> bool {
        self.changes.receiver_count() > 0
    }

    /// 等待所有活跃的重读订阅者退出（`watch::Sender::closed()` 在订阅数为 0 时就绪）。
    /// @return 所有重读订阅者均已断开。
    pub(super) async fn wait_no_readers(&self) {
        self.changes.closed().await;
    }

    /// 在状态锁内原子核验当前无重读订阅者并置位收口标志，消除与并发同文重读订阅之间的竞态。
    /// @return 成功抢占收口权时为真；若此时已有并发重读者持锁订阅则返回假。
    pub(super) fn try_mark_closing_if_no_readers(&self) -> bool {
        let mut state = self
            .frames
            .lock()
            .unwrap_or_else(|error| error.into_inner());
        if self.changes.receiver_count() > 0 {
            return false;
        }
        state.closing = true;
        true
    }

    /// 同步首输出截止，让重读者直接看到期限变化。@param deadline 当前首输出截止或空。@return 无。
    pub(super) fn set_first_output_deadline(&self, deadline: Option<Instant>) {
        self.frames
            .lock()
            .unwrap_or_else(|error| error.into_inner())
            .first_output_deadline = deadline;
    }

    /// 标记已开始取消收口，让重读者等原回执结算。@return 无。
    pub(super) fn mark_closing(&self) {
        self.frames
            .lock()
            .unwrap_or_else(|error| error.into_inner())
            .closing = true;
    }

    fn is_closing_locked(&self, state: &ReplayState, now: Instant) -> bool {
        state.terminal.is_none()
            && (state.closing
                || now >= self.deadline()
                || state
                    .first_output_deadline
                    .is_some_and(|deadline| now >= deadline))
    }

    fn text_history_readable_locked(&self, state: &ReplayState) -> bool {
        state.terminal.is_none()
            || matches!(state.terminal, Some(Ok(()))) && self.unavailable_error(state).is_none()
    }

    /// 首输出或生成截止当下即进入收口，避免读到仍在等待取消的原响应。
    /// @param now 当前单调时刻。@return 未终结且需要等待收口时为真。
    pub(super) fn is_closing(&self, now: Instant) -> bool {
        let state = self
            .frames
            .lock()
            .unwrap_or_else(|error| error.into_inner());
        self.is_closing_locked(&state, now)
    }

    /// 判断同文续问是否可以订阅原流或读取成功回复。@return 原响应仍可重读时为真。
    pub(super) fn text_history_readable(&self) -> bool {
        let state = self
            .frames
            .lock()
            .unwrap_or_else(|error| error.into_inner());
        self.text_history_readable_locked(&state)
    }

    /// 在状态锁内原子完成未收口/可读核验并持有 `watch::Receiver` 订阅守卫，
    /// 防止规划层判定可读后、响应流开始读取前与写前断连取消交错导致 503。
    /// @param now 当前单调时刻。@return 成功订阅时返回携带守卫的回放句柄；已收口或不可读时返回 `None`。
    pub(super) fn try_subscribe_text_history(
        self: &Arc<Self>,
        now: Instant,
    ) -> Option<ReplayHandle> {
        let state = self
            .frames
            .lock()
            .unwrap_or_else(|error| error.into_inner());
        if self.is_closing_locked(&state, now) || !self.text_history_readable_locked(&state) {
            return None;
        }
        // 在仍持有 frames 锁时创建 watch 订阅，使 try_mark_closing_if_no_readers 必然观察到活跃读者。
        let changes = self.changes.subscribe();
        Some(ReplayHandle {
            replay: self.clone(),
            changes: Some(changes),
            closing_wait: false,
        })
    }

    /// 为同一 V2 生成的任意 SSE 读者启用保活。@return 无。
    pub(super) fn enable_tui_sse_keepalive(&self) {
        self.frames
            .lock()
            .unwrap_or_else(|error| error.into_inner())
            .tui_sse_keepalive = true;
    }

    /// 读取原调用协商的保活能力。@return 已启用长流式时为真。
    pub(super) fn tui_sse_keepalive(&self) -> bool {
        self.frames
            .lock()
            .unwrap_or_else(|error| error.into_inner())
            .tui_sse_keepalive
    }

    /// 保留一份紧凑帧。容量不足只关闭重读，首笔仍沿原通道交付。
    /// @param frame 可公开的源帧。@return 无。
    pub(super) fn push(&self, frame: &Value) {
        let mut state = self
            .frames
            .lock()
            .unwrap_or_else(|error| error.into_inner());
        if state.terminal.is_some() || state.unavailable || Instant::now() >= self.deadline() {
            return;
        }
        let stored = serde_json::to_vec(frame).ok().and_then(|encoded| {
            let encoded = encoded.into_boxed_slice();
            // 预算同时覆盖每帧的分配与向量槽，防止极小帧绕过字节限制。
            let bytes = encoded.len() + size_of::<StoredFrame>() + 4 * size_of::<usize>();
            let reservation = self
                .budget
                .clone()
                .try_acquire_many_owned(bytes.try_into().ok()?)
                .ok()?;
            Some(Arc::new(StoredFrame {
                encoded,
                _reservation: reservation,
            }))
        });
        if let Some(stored) = stored {
            state.frames.push(stored);
        } else {
            state.frames = Vec::new();
            state.unavailable = true;
        }
        self.changes.send_replace(());
    }

    /// 唤醒读者并保留首个终态。@param result 原生成的终态。@return 无。
    pub(super) fn finish(&self, result: Result<(), AppError>) {
        if result.is_ok() {
            self.discard_runtime_contents();
        }
        let mut state = self
            .frames
            .lock()
            .unwrap_or_else(|error| error.into_inner());
        if state.terminal.is_none() {
            state.terminal = Some(result);
            self.changes.send_replace(());
        }
    }

    /// 回收响应字节并通知读者。提交状态和原终态继续由回执持有。@return 无。
    pub(super) fn expire_frames(&self) {
        let mut state = self
            .frames
            .lock()
            .unwrap_or_else(|error| error.into_inner());
        state.frames = Vec::new();
        state.unavailable = true;
        self.changes.send_replace(());
    }

    fn unavailable_error(&self, state: &ReplayState) -> Option<AppError> {
        let expired = Instant::now() >= self.deadline();
        if !expired && !state.unavailable {
            return None;
        }
        Some(match state.terminal.as_ref() {
            Some(Err(error)) => error.clone(),
            None if expired
                && state
                    .attempt
                    .as_ref()
                    .is_some_and(|attempt| attempt.tool_results_delivered) =>
            {
                // 作业仍在等收口。让客户端可重试并核对账本中的一次历史恢复权。
                agy_generation_timeout()
            }
            _ if expired => AppError::AgyToolResponseExpired,
            _ => AppError::AgyToolReplayUnavailable,
        })
    }

    /// 返回字节已回收时的公开结果。@return 原失败、明确过期或短期缓存故障。
    pub(super) fn response_error(&self) -> Option<AppError> {
        let state = self
            .frames
            .lock()
            .unwrap_or_else(|error| error.into_inner());
        self.unavailable_error(&state)
    }

    /// 等原作业与回执结算留出的有界时间，终态到达后可重读持久回执。
    /// @param until 收口等待截止。@return 无。
    pub(super) async fn wait_terminal(&self, until: Instant) {
        let mut changes = self.changes.subscribe();
        loop {
            let finished = self
                .frames
                .lock()
                .unwrap_or_else(|error| error.into_inner())
                .terminal
                .is_some();
            if finished || !matches!(timeout_at(until, changes.changed()).await, Ok(Ok(()))) {
                return;
            }
        }
    }

    /// 从首帧读取，慢读者仅保留自身游标。
    /// @return 带原终态及原截止的响应流。
    pub(super) fn read(self: &Arc<Self>) -> impl Stream<Item = Result<Value, AppError>> + use<> {
        self.read_with_changes(self.changes.subscribe())
    }

    /// 沿已预先持锁订阅的 `watch::Receiver` 读取共享帧流。
    /// @param changes 规划阶段已订阅的变更通知句柄。@return 带原终态及原截止的响应流。
    pub(super) fn read_with_changes(
        self: &Arc<Self>,
        changes: watch::Receiver<()>,
    ) -> impl Stream<Item = Result<Value, AppError>> + use<> {
        let cursor = (self.clone(), changes, 0);
        stream::unfold(Some(cursor), |cursor| async move {
            let (replay, mut changes, index) = cursor?;
            loop {
                let (frame, terminal) = {
                    let state = replay
                        .frames
                        .lock()
                        .unwrap_or_else(|error| error.into_inner());
                    if let Some(error) = replay.unavailable_error(&state) {
                        return Some((Err(error), None));
                    }
                    (state.frames.get(index).cloned(), state.terminal.clone())
                };
                if let Some(frame) = frame {
                    let value = serde_json::from_slice(&frame.encoded)
                        .map_err(|_| AppError::AgyToolReplayUnavailable);
                    return Some((value, Some((replay, changes, index + 1))));
                }
                if let Some(terminal) = terminal {
                    return terminal.err().map(|error| (Err(error), None));
                }
                if !matches!(
                    timeout_at(replay.deadline(), changes.changed()).await,
                    Ok(Ok(()))
                ) {
                    return Some((
                        Err(replay
                            .response_error()
                            .unwrap_or(AppError::AgyToolReplayUnavailable)),
                        None,
                    ));
                }
            }
        })
    }
}

/// 携带可选预订阅守卫的共享回放句柄；使规划层到响应流建立之间保持活跃读者计数不断档。
#[derive(Clone)]
pub(super) struct ReplayHandle {
    replay: Arc<ToolReplay>,
    changes: Option<watch::Receiver<()>>,
    closing_wait: bool,
}

impl ReplayHandle {
    /// 构造需要调用方先等待收口结算的回放句柄（用于同步 `begin_history` 遇到并发收口时）。
    /// @param replay 正在收口的原共享回放。@return 携带等待收口标记的句柄。
    pub(super) fn closing(replay: Arc<ToolReplay>) -> Self {
        Self {
            replay,
            changes: None,
            closing_wait: true,
        }
    }

    /// 判断是否因竞态落入已收口原流而需先等待原作业结算再重查。@return 为真时调用方应 `wait_terminal` 后重试。
    pub(super) fn needs_close_wait(&self) -> bool {
        self.closing_wait
    }

    /// 消费句柄并构造带预订阅守卫的共享响应流。
    /// @return 带原终态及原截止的响应流。
    pub(super) fn into_stream(self) -> impl Stream<Item = Result<Value, AppError>> + use<> {
        let changes = self.changes.unwrap_or_else(|| self.replay.changes.subscribe());
        self.replay.read_with_changes(changes)
    }
}

impl From<Arc<ToolReplay>> for ReplayHandle {
    fn from(replay: Arc<ToolReplay>) -> Self {
        Self {
            replay,
            changes: None,
            closing_wait: false,
        }
    }
}

impl Deref for ReplayHandle {
    type Target = Arc<ToolReplay>;

    fn deref(&self) -> &Self::Target {
        &self.replay
    }
}

#[cfg(test)]
mod tests {
    use super::{ReplayKey, ToolReplay};
    use crate::error::AppError;
    use axum::http::StatusCode;
    use futures_util::{StreamExt, poll};
    use serde_json::json;
    use std::sync::Arc;
    use std::time::Duration;
    use tokio::sync::Semaphore;
    use tokio::time::Instant;

    fn response(budget: Arc<Semaphore>, deadline: Instant) -> Arc<ToolReplay> {
        Arc::new(ToolReplay::new(
            1,
            "request".into(),
            None,
            deadline,
            None,
            budget,
        ))
    }

    #[test]
    fn replay_key_covers_the_complete_json_model_and_token() {
        let first = json!({"tools": [], "contents": [{"role": "user", "text": "合成"}]});
        let same = json!({"contents": [{"text": "合成", "role": "user"}], "tools": []});
        let changed =
            json!({"contents": [{"role": "user", "text": "合成"}], "tools": [{"name": "other"}]});
        let key = ReplayKey::new(1, "model", &first).unwrap();
        assert!(key == ReplayKey::new(1, "model", &same).unwrap());
        assert!(key != ReplayKey::new(1, "model", &changed).unwrap());
        assert!(key != ReplayKey::new(2, "model", &first).unwrap());
        assert!(key != ReplayKey::new(1, "another-model", &first).unwrap());
    }

    /// 核对截止当刻和显式取消进入收口，只有原终态能结束收口等待。@return 无。
    #[test]
    fn replay_is_closing_at_deadline_or_after_explicit_mark() {
        let now = Instant::now();
        let first_output = now + Duration::from_secs(120);
        let generation = now + Duration::from_secs(1800);
        let replay = response(Arc::new(Semaphore::new(8192)), generation);
        assert!(replay.is_closing(generation));
        replay.set_first_output_deadline(Some(first_output));
        assert!(!replay.is_closing(first_output - Duration::from_nanos(1)));
        assert!(replay.is_closing(first_output));
        replay.set_first_output_deadline(None);
        assert!(!replay.is_closing(first_output));
        replay.mark_closing();
        assert!(replay.is_closing(now));
        replay.finish(Err(AppError::AgyToolReplayUnavailable));
        assert!(!replay.is_closing(generation));
    }

    /// 准备期间的读者跟随首次实际发送，撤销时回到选号流程。@return 无。
    #[tokio::test]
    async fn replay_subscribers_distinguish_submission_from_preparation_withdrawal() {
        let deadline = Instant::now() + Duration::from_secs(10);
        for sent in [false, true] {
            let replay = response(Arc::new(Semaphore::new(8192)), deadline);
            let mut subscribed = Box::pin(replay.wait_submission(deadline));
            assert!(poll!(&mut subscribed).is_pending());
            if sent {
                replay.mark_sending("actual");
            } else {
                replay.finish(Err(AppError::AgyToolReplayUnavailable));
            }
            assert_eq!(subscribed.await.unwrap(), sent);
            assert_eq!(replay.wait_submission(deadline).await.unwrap(), sent);
        }
    }

    #[tokio::test]
    async fn replay_stream_keeps_order_and_the_actual_failure() {
        let deadline = Instant::now() + Duration::from_secs(10);
        let response = response(Arc::new(Semaphore::new(8192)), deadline);
        let first = json!({"text": "首帧"});
        let second = json!({"text": "次帧"});
        response.push(&first);
        let mut early = Box::pin(response.read());
        assert_eq!(early.next().await.unwrap().unwrap(), first);
        assert!(poll!(early.next()).is_pending());
        response.push(&second);
        response.finish(Err(AppError::AgyControl(StatusCode::BAD_REQUEST)));
        assert_eq!(early.next().await.unwrap().unwrap(), second);
        let mut late = Box::pin(response.read());
        assert_eq!(late.next().await.unwrap().unwrap(), first);
        assert_eq!(late.next().await.unwrap().unwrap(), second);
        for reader in [&mut early, &mut late] {
            assert!(matches!(
                reader.next().await,
                Some(Err(AppError::AgyControl(StatusCode::BAD_REQUEST)))
            ));
            assert!(reader.next().await.is_none());
        }
    }

    #[tokio::test]
    async fn shared_budget_and_expiry_reclaim_frames_for_other_responses() {
        let capacity = 1536 * 1024;
        let budget = Arc::new(Semaphore::new(capacity));
        let deadline = Instant::now() + Duration::from_secs(10);
        let first = response(budget.clone(), deadline);
        let second = response(budget.clone(), deadline);
        let frame = json!({"text": "a".repeat(1024 * 1024)});
        first.push(&frame);
        second.push(&frame);
        let mut blocked = Box::pin(second.read());
        assert!(matches!(
            blocked.next().await,
            Some(Err(AppError::AgyToolReplayUnavailable))
        ));
        first.expire_frames();
        assert_eq!(budget.available_permits(), capacity);
        let third = response(budget.clone(), deadline);
        third.push(&frame);
        third.finish(Ok(()));
        let mut reader = Box::pin(third.read());
        assert_eq!(reader.next().await.unwrap().unwrap(), frame);
        assert!(reader.next().await.is_none());
        let expired = response(budget, Instant::now());
        let mut reader = Box::pin(expired.read());
        assert!(matches!(
            reader.next().await,
            Some(Err(AppError::AgyToolResponseExpired))
        ));
    }

    #[test]
    fn committed_receipt_outlives_response_frames_and_preserves_the_actual_failure() {
        let now = Instant::now();
        let budget = Arc::new(Semaphore::new(8192));
        let failed = response(budget.clone(), now - Duration::from_secs(1));
        assert!(!failed.retained(now));
        failed.mark_sending("first-attempt");
        assert!(failed.retained(now));
        failed.mark_model_observed("foreign-attempt");
        assert!(!failed.attempt().unwrap().model_observed);
        failed.mark_model_observed("first-attempt");
        failed.finish(Err(AppError::AgyControl(StatusCode::INTERNAL_SERVER_ERROR)));
        failed.expire_frames();
        assert_eq!(failed.attempt().unwrap().id, "first-attempt");
        assert!(failed.attempt().unwrap().model_observed);
        assert!(matches!(
            failed.response_error(),
            Some(AppError::AgyControl(StatusCode::INTERNAL_SERVER_ERROR))
        ));
        assert!(!failed.retained(failed.receipt_deadline()));

        let succeeded = response(budget, now - Duration::from_secs(1));
        succeeded.mark_sending("original-success");
        succeeded.finish(Ok(()));
        assert!(succeeded.retained(now));
        assert!(matches!(
            succeeded.response_error(),
            Some(AppError::AgyToolResponseExpired)
        ));
    }

    /// 区分生成到期后的可重试等待和已成功但过期的响应。@return 无。
    #[test]
    fn delivered_tool_replay_remains_retryable_during_expired_generation_settlement() {
        let replay = response(
            Arc::new(Semaphore::new(8192)),
            Instant::now() - Duration::from_secs(1),
        );
        replay.mark_sending("continuation-attempt");
        assert!(!replay.mark_tool_results_delivered("foreign-attempt"));
        assert!(matches!(
            replay.response_error(),
            Some(AppError::AgyToolResponseExpired)
        ));
        assert!(replay.mark_tool_results_delivered("continuation-attempt"));
        replay.expire_frames();
        assert!(matches!(
            replay.response_error(),
            Some(AppError::ServiceUnavailable(_))
        ));
        replay.finish(Ok(()));
        assert!(matches!(
            replay.response_error(),
            Some(AppError::AgyToolResponseExpired)
        ));
    }
}
