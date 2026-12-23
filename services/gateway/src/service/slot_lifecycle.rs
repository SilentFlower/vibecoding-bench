//! 控制面蓝绿槽位生命周期管理：
//! - 持久化读取 `/run/v3-updates/gate/ingress-upstream.json` 决定启动阶段（活跃槽重启自动恢复 `Active`，非活跃槽进入零写入 `Standby`）；
//! - 支持三阶段推进（`Standby -> Serving -> Active`），避免预热期间多进程争写 SQLite 或双活后台调度；
//! - 管理蓝组有界暂存排空（`slot-drain` 带自愈超时与持久排空切换、`slot-resume` 回退）与 SSE/WS 分桶计数；
//! - 向绿组提供排空中蓝组地址 `draining_gateway_url()`，支撑 P0 跨网关 AGY `sending` 回执防双发守卫。

use std::path::Path;
use std::sync::atomic::{AtomicU64, AtomicU8, Ordering};
use std::sync::{LazyLock, Mutex};
use std::time::Duration;

use serde::{Deserialize, Serialize};
use tokio::sync::Notify;
use tokio::time::{Instant, sleep};

/// 持久写入只读门禁目录 `/run/v3-updates/gate/ingress-upstream.json` 的权威槽位路由记录。
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
pub struct IngressUpstreamRecord {
    pub schema_version: u32,
    pub active_slot: String,
    pub active_gateway_url: String,
    #[serde(default)]
    pub draining_slot: Option<String>,
    #[serde(default)]
    pub draining_gateway_url: Option<String>,
    #[serde(default)]
    pub activation_epoch: u64,
}

/// 槽位运行三阶段：待机（0 DB 写/0 后台）→ 接单预热（无后台循环）→ 完整活跃。
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
#[repr(u8)]
pub enum SlotStage {
    Standby = 0,
    Serving = 1,
    Active = 2,
}

impl SlotStage {
    fn from_u8(val: u8) -> Self {
        match val {
            0 => Self::Standby,
            1 => Self::Serving,
            _ => Self::Active,
        }
    }

    /// 返回公开状态字符串。@return `"standby"` / `"serving"` / `"active"`。
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Standby => "standby",
            Self::Serving => "serving",
            Self::Active => "active",
        }
    }
}

#[derive(Default)]
struct DrainState {
    draining: bool,
    persistent: bool,
    epoch: u64,
    deadline: Option<Instant>,
}

static STAGE: AtomicU8 = AtomicU8::new(SlotStage::Active as u8);
static SERVING_NOTIFY: LazyLock<Notify> = LazyLock::new(Notify::new);
static ACTIVE_NOTIFY: LazyLock<Notify> = LazyLock::new(Notify::new);
static DRAIN: LazyLock<Mutex<DrainState>> = LazyLock::new(|| Mutex::new(DrainState::default()));
static SSE_ACTIVE: AtomicU64 = AtomicU64::new(0);
static WS_ACTIVE: AtomicU64 = AtomicU64::new(0);
static DRAINING_URL_OVERRIDE: LazyLock<Mutex<Option<Option<String>>>> =
    LazyLock::new(|| Mutex::new(None));

/// 读取本实例所属槽位名称（`blue` / `green`）；未配置 `V3_SLOT` 时为单槽兼容模式。
/// @return 槽位名或 `None`。
pub fn current_slot() -> Option<String> {
    std::env::var("V3_SLOT")
        .ok()
        .map(|v| v.trim().to_ascii_lowercase())
        .filter(|v| matches!(v.as_str(), "blue" | "green"))
}

/// 从只读门禁目录读取 `ingress-upstream.json`。
/// @return 已校验的持久化槽位路由记录，不存在或格式无效时返回 `None`。
pub fn read_ingress_upstream() -> Option<IngressUpstreamRecord> {
    let dir = std::env::var("V3_UPDATE_GATE_DIR").ok()?;
    if dir.is_empty() {
        return None;
    }
    read_ingress_upstream_from(&Path::new(&dir).join("ingress-upstream.json"))
}

/// 从指定路径读取并校验 `ingress-upstream.json`。
/// @param path 文件路径。@return 有效记录或 `None`。
pub fn read_ingress_upstream_from(path: &Path) -> Option<IngressUpstreamRecord> {
    let raw = std::fs::read(path).ok()?;
    let record: IngressUpstreamRecord = serde_json::from_slice(&raw).ok()?;
    if record.schema_version != 1
        || !matches!(record.active_slot.as_str(), "blue" | "green")
        || !record.active_gateway_url.starts_with("http://")
    {
        return None;
    }
    Some(record)
}

/// 按 `V3_SLOT` 与持久化 `ingress-upstream.json` 计算进程启动时的初始阶段：
/// 活跃槽重启直接进入 `Active`（防崩溃或宿主机重启后卡死在待机态），非活跃槽进入零写入 `Standby`。
/// @return 初始化后的阶段。
pub fn init_from_environment() -> SlotStage {
    let Some(my_slot) = current_slot() else {
        STAGE.store(SlotStage::Active as u8, Ordering::SeqCst);
        return SlotStage::Active;
    };
    let stage = match read_ingress_upstream() {
        Some(record) if record.active_slot == my_slot => SlotStage::Active,
        Some(_) => SlotStage::Standby,
        // 首次启动尚未生成 ingress-upstream.json 时，默认 blue 为活跃槽、green 为待机槽。
        None => {
            if my_slot == "blue" {
                SlotStage::Active
            } else {
                SlotStage::Standby
            }
        }
    };
    STAGE.store(stage as u8, Ordering::SeqCst);
    stage
}

/// 读取当前槽位阶段。@return 当前 `SlotStage`。
pub fn current_stage() -> SlotStage {
    SlotStage::from_u8(STAGE.load(Ordering::SeqCst))
}

/// 推进至 `Serving` 阶段（允许承接代理请求与幂等初始化，仍不启动后台循环）。
/// @return 推进后的阶段。
pub fn activate_serving() -> SlotStage {
    let cur = current_stage();
    if cur == SlotStage::Standby {
        STAGE.store(SlotStage::Serving as u8, Ordering::SeqCst);
        SERVING_NOTIFY.notify_waiters();
        SlotStage::Serving
    } else {
        cur
    }
}

/// 推进至 `Active` 阶段（仅在蓝组确认停新调度后调用，唤醒并接管全部后台调度循环）。
/// @return 推进后的阶段。
pub fn activate_background() -> SlotStage {
    let prev = current_stage();
    if prev != SlotStage::Active {
        STAGE.store(SlotStage::Active as u8, Ordering::SeqCst);
        SERVING_NOTIFY.notify_waiters();
        ACTIVE_NOTIFY.notify_waiters();
    }
    SlotStage::Active
}

/// 等待槽位进入 `Serving` 或 `Active`。@return 无。
pub async fn wait_until_serving() {
    loop {
        let notified = SERVING_NOTIFY.notified();
        tokio::pin!(notified);
        notified.as_mut().enable();
        if current_stage() != SlotStage::Standby {
            return;
        }
        notified.await;
    }
}

/// 等待槽位进入完整 `Active` 后再启动后台循环。@return 无。
pub async fn wait_until_active() {
    loop {
        let notified = ACTIVE_NOTIFY.notified();
        tokio::pin!(notified);
        notified.as_mut().enable();
        if current_stage() == SlotStage::Active {
            return;
        }
        notified.await;
    }
}

/// 将本槽位置入切流排空态：非持久模式下携带短租期 `drain_hold_ms`（如 4000ms < hold_timeout 5000ms），
/// 若更新器在切流前崩溃则自动恢复接单，避免暂存释放回不可用蓝组；切流确认后设 `persistent=true` 转为持久排空。
/// @param drain_hold_ms 非持久排空的自愈租期（毫秒）。@param persistent 是否已切流确认进入持久排空。
/// @return 无。
pub fn enter_slot_drain(drain_hold_ms: u64, persistent: bool) {
    let epoch = {
        let mut guard = DRAIN.lock().unwrap();
        guard.draining = true;
        guard.persistent = persistent;
        guard.epoch = guard.epoch.wrapping_add(1);
        guard.deadline = if persistent {
            None
        } else {
            let clamped = drain_hold_ms.clamp(200, 30_000);
            Some(Instant::now() + Duration::from_millis(clamped))
        };
        guard.epoch
    };
    if !persistent {
        let clamped = drain_hold_ms.clamp(200, 30_000);
        tokio::spawn(async move {
            sleep(Duration::from_millis(clamped)).await;
            let mut guard = DRAIN.lock().unwrap();
            if guard.draining && !guard.persistent && guard.epoch == epoch {
                guard.draining = false;
                guard.deadline = None;
            }
        });
    }
}

/// 切前校验失败时撤销蓝组排空态，无缝恢复接单。@return 无。
pub fn resume_slot() {
    let mut guard = DRAIN.lock().unwrap();
    guard.draining = false;
    guard.persistent = false;
    guard.epoch = guard.epoch.wrapping_add(1);
    guard.deadline = None;
}

/// 查询当前槽位是否处于蓝绿排空态（新请求被拒，既有流继续排空）。@return 是否排空中。
pub fn is_slot_draining() -> bool {
    let mut guard = DRAIN.lock().unwrap();
    if guard.draining
        && !guard.persistent
        && guard
            .deadline
            .is_some_and(|until| Instant::now() >= until)
    {
        guard.draining = false;
        guard.deadline = None;
    }
    guard.draining
}

/// 返回排空中对端蓝组网关的内部 HTTP 地址（用于绿组 P0 防 AGY 跨网关双发核验）。
/// 若本机无排空对端、或 `draining_slot == current_slot()`，则返回 `None`。
/// @return 排空蓝组网关 URL 或 `None`。
pub fn draining_gateway_url() -> Option<String> {
    if let Some(overridden) = DRAINING_URL_OVERRIDE.lock().unwrap().clone() {
        return overridden;
    }
    let record = read_ingress_upstream()?;
    let url = record.draining_gateway_url?;
    if url.trim().is_empty() || !url.starts_with("http://") {
        return None;
    }
    if let (Some(mine), Some(draining)) = (current_slot(), record.draining_slot.as_deref())
        && mine == draining
    {
        return None;
    }
    Some(url.trim_end_matches('/').to_string())
}

/// 供跨网关并发测试显式注入或清空 `draining_gateway_url`，不影响生产文件路径。
#[cfg(test)]
pub(crate) fn set_draining_gateway_url_for_test(url: Option<String>) {
    *DRAINING_URL_OVERRIDE.lock().unwrap() = Some(url);
}

#[cfg(test)]
pub(crate) fn clear_draining_gateway_url_override_for_test() {
    *DRAINING_URL_OVERRIDE.lock().unwrap() = None;
}

#[cfg(test)]
pub(crate) fn set_stage_for_test(stage: SlotStage) {
    STAGE.store(stage as u8, Ordering::SeqCst);
}

/// SSE 活跃流 RAII 计数器。
pub struct SseGuard;
impl SseGuard {
    pub fn enter() -> Self {
        SSE_ACTIVE.fetch_add(1, Ordering::SeqCst);
        Self
    }
}
impl Drop for SseGuard {
    fn drop(&mut self) {
        SSE_ACTIVE.fetch_sub(1, Ordering::SeqCst);
    }
}

/// WebSocket 活跃连接 RAII 计数器。
pub struct WsGuard;
impl WsGuard {
    pub fn enter() -> Self {
        WS_ACTIVE.fetch_add(1, Ordering::SeqCst);
        Self
    }
}
impl Drop for WsGuard {
    fn drop(&mut self) {
        WS_ACTIVE.fetch_sub(1, Ordering::SeqCst);
    }
}

/// 当前活跃 SSE 流数量。@return 活跃 SSE 数。
pub fn sse_active() -> u64 {
    SSE_ACTIVE.load(Ordering::SeqCst)
}

/// 当前活跃 WebSocket 隧道数量。@return 活跃 WS 数。
pub fn ws_active() -> u64 {
    WS_ACTIVE.load(Ordering::SeqCst)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;
    use uuid::Uuid;

    #[test]
    fn ingress_upstream_persistence_restores_active_slot_and_standby_peer() {
        let dir = std::env::temp_dir().join(format!("slot-lifecycle-{}", Uuid::new_v4()));
        fs::create_dir_all(&dir).unwrap();
        let file = dir.join("ingress-upstream.json");
        let rec = IngressUpstreamRecord {
            schema_version: 1,
            active_slot: "green".into(),
            active_gateway_url: "http://172.20.0.12:5674".into(),
            draining_slot: Some("blue".into()),
            draining_gateway_url: Some("http://172.20.0.11:5674".into()),
            activation_epoch: 7,
        };
        fs::write(&file, serde_json::to_vec(&rec).unwrap()).unwrap();
        let parsed = read_ingress_upstream_from(&file).unwrap();
        assert_eq!(parsed, rec);
        let _ = fs::remove_dir_all(&dir);
    }

    #[tokio::test]
    async fn slot_drain_auto_resumes_when_non_persistent_and_stays_when_persistent() {
        resume_slot();
        assert!(!is_slot_draining());
        enter_slot_drain(200, false);
        assert!(is_slot_draining());
        sleep(Duration::from_millis(280)).await;
        assert!(!is_slot_draining(), "非持久排空超时后必须自动恢复接单");

        enter_slot_drain(200, true);
        assert!(is_slot_draining());
        // P1-07 回归：排空期必须暂停后台轮询（background_admission -> None），但不得误伤已入场的在途请求（admission -> Ok）。
        assert!(
            crate::service::system_update::background_admission()
                .unwrap()
                .is_none(),
            "slot-drain 期间后台轮询必须暂停"
        );
        assert!(
            crate::service::system_update::admission().is_ok(),
            "slot-drain 期间已入场在途请求获取槽位后的 admission 必须放行"
        );
        sleep(Duration::from_millis(260)).await;
        assert!(is_slot_draining(), "切流确认后的持久排空不得自动恢复");
        resume_slot();
        assert!(!is_slot_draining());
    }
}
