use chrono::{DateTime, Duration, Utc};
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value, json};

use crate::model::account::{AgyGroupWindowReading, AgyQuotaGroup};

/// `accounts.usage_data` 中持久化各窗口水位与重锚状态的顶层键名。
pub const WINDOW_ANCHORS_KEY: &str = "window_anchors";

/// 重锚来源：自动检测到官方周期中途重置或扩容回退。
pub const ANCHOR_REASON_MID_CYCLE_RESET: &str = "mid_cycle_reset";

/// 重锚来源：管理员手动点击重新起算。
pub const ANCHOR_REASON_MANUAL: &str = "manual";

/// 百分比阈值比较的浮点容差，避免 `(1.0 - 0.93) * 100.0` 等二进制浮点误差漏判边界值。
pub const PCT_EPSILON: f64 = 1e-9;

/// 带非零基线重锚后恢复预计总费用所需的最小官方增量百分点。
pub const MIN_ANCHOR_DELTA_PCT: f64 = 1.0;

/// 视为 0% 的极小浮点容差。
pub const ZERO_PCT_TOLERANCE: f64 = 1e-6;

/// AGY 刷新受账号凭据锁严格串行且观测时间单调，下降 >= 1% 即判定为官方中途重置/回退。
pub const AGY_DROP_THRESHOLD_PCT: f64 = 1.0;

/// AGY 归零自动重锚所需的前置已用百分比下限。
pub const AGY_ZERO_FROM_PCT: f64 = 0.5;

/// CC 响应头来自并发在途请求，存在百毫秒级乱序抖动，需下降 >= 5% 才自动判定中途重置。
pub const CC_DROP_THRESHOLD_PCT: f64 = 5.0;

/// CC 归零自动重锚所需的前置已用百分比下限。
pub const CC_ZERO_FROM_PCT: f64 = 2.0;

/// 自然到期切换时对新旧周期边界衔接的时钟/取整容忍秒数。
const ROLLOVER_TOLERANCE_SECS: i64 = 60;

/// 支持自动与手动重锚的规范窗口标识。
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum UsageAnchorWindow {
    /// Claude Code 5 小时窗口。
    FiveHour,
    /// Claude Code 7 天窗口。
    SevenDay,
    /// Antigravity Gemini 5 小时窗口。
    Gemini5h,
    /// Antigravity Gemini 每周窗口。
    GeminiWeekly,
    /// Antigravity Claude/GPT 5 小时窗口。
    ThirdParty5h,
    /// Antigravity Claude/GPT 每周窗口。
    ThirdPartyWeekly,
}

impl UsageAnchorWindow {
    /// 解析对外 API 传入的规范窗口键。
    /// @param raw 窗口键字符串。
    /// @return 匹配的规范窗口枚举；非法值返回 `None`。
    pub fn parse(raw: &str) -> Option<Self> {
        match raw.trim() {
            "five_hour" => Some(Self::FiveHour),
            "seven_day" => Some(Self::SevenDay),
            "gemini-5h" => Some(Self::Gemini5h),
            "gemini-weekly" => Some(Self::GeminiWeekly),
            "3p-5h" => Some(Self::ThirdParty5h),
            "3p-weekly" => Some(Self::ThirdPartyWeekly),
            _ => None,
        }
    }

    /// 返回持久化与对外 API 统一的规范键名。
    /// @return 窗口键静态字符串。
    pub fn as_str(self) -> &'static str {
        match self {
            Self::FiveHour => "five_hour",
            Self::SevenDay => "seven_day",
            Self::Gemini5h => "gemini-5h",
            Self::GeminiWeekly => "gemini-weekly",
            Self::ThirdParty5h => "3p-5h",
            Self::ThirdPartyWeekly => "3p-weekly",
        }
    }

    /// 按反重力模型组与周期生成规范窗口键。
    /// @param group 反重力模型组。
    /// @param weekly 是否为周窗口（`false` 为 5 小时）。
    /// @return 对应的反重力窗口枚举。
    pub fn for_agy(group: AgyQuotaGroup, weekly: bool) -> Self {
        match (group, weekly) {
            (AgyQuotaGroup::Gemini, false) => Self::Gemini5h,
            (AgyQuotaGroup::Gemini, true) => Self::GeminiWeekly,
            (AgyQuotaGroup::ClaudeGpt, false) => Self::ThirdParty5h,
            (AgyQuotaGroup::ClaudeGpt, true) => Self::ThirdPartyWeekly,
        }
    }

    /// 判断是否属于 Claude Code 窗口。
    /// @return 属于 CC 时返回 `true`。
    pub fn is_claude_code(self) -> bool {
        matches!(self, Self::FiveHour | Self::SevenDay)
    }

    /// 判断是否属于 Antigravity 窗口。
    /// @return 属于 AGY 时返回 `true`。
    pub fn is_antigravity(self) -> bool {
        !self.is_claude_code()
    }

    /// 返回窗口标准周期时长（5 小时或 7 天）。
    /// @return 窗口时长。
    pub fn duration(self) -> Duration {
        match self {
            Self::FiveHour | Self::Gemini5h | Self::ThirdParty5h => Duration::hours(5),
            Self::SevenDay | Self::GeminiWeekly | Self::ThirdPartyWeekly => Duration::days(7),
        }
    }

    /// 返回反重力窗口所属的模型组与周期标识。
    /// @return 若为反重力窗口返回 `(group, period)`，否则返回 `None`。
    pub fn agy_group_and_period(self) -> Option<(AgyQuotaGroup, &'static str)> {
        match self {
            Self::Gemini5h => Some((AgyQuotaGroup::Gemini, "5h")),
            Self::GeminiWeekly => Some((AgyQuotaGroup::Gemini, "weekly")),
            Self::ThirdParty5h => Some((AgyQuotaGroup::ClaudeGpt, "5h")),
            Self::ThirdPartyWeekly => Some((AgyQuotaGroup::ClaudeGpt, "weekly")),
            Self::FiveHour | Self::SevenDay => None,
        }
    }
}

/// 窗口重锚基线，仅保存起算时刻、基线占用百分比与触发来源；周期边界由外层 `last_reset_at` 与官方 `reset_at` 统一维护。
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct WindowCycleAnchor {
    pub started_at: DateTime<Utc>,
    pub base_used_pct: f64,
    pub reason: String,
}

/// 单个额度窗口的持久水位与重锚状态。
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct WindowCycleTrack {
    pub last_observed_at: DateTime<Utc>,
    pub last_used_pct: f64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub last_reset_at: Option<DateTime<Utc>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub anchor: Option<WindowCycleAnchor>,
}

/// 单次窗口观测的状态转移结果。
#[derive(Debug, Clone, PartialEq)]
pub struct WindowCycleUpdate {
    /// 本次观测是否按时间单调顺序被接受；为 `false` 时调用方亦不得用旧快照覆写官方窗口读数。
    pub accepted: bool,
    /// 更新后的窗口追踪状态。
    pub track: WindowCycleTrack,
}

/// 从 `usage_data["window_anchors"]` 读取指定窗口的追踪状态。
/// @param usage_data 账号 `usage_data` JSON。
/// @param key 规范窗口键名。
/// @return 有效反序列化结果或 `None`。
pub fn read_window_track(usage_data: &Value, key: &str) -> Option<WindowCycleTrack> {
    let raw = usage_data.get(WINDOW_ANCHORS_KEY)?.get(key)?;
    let track: WindowCycleTrack = serde_json::from_value(raw.clone()).ok()?;
    if !track.last_used_pct.is_finite() || track.last_used_pct < 0.0 {
        return None;
    }
    if track
        .anchor
        .as_ref()
        .is_some_and(|a| !a.base_used_pct.is_finite() || a.base_used_pct < 0.0)
    {
        return None;
    }
    Some(track)
}

/// 将指定窗口的追踪状态写入 `usage_data["window_anchors"]`。
/// @param usage_data 可变账号 `usage_data` JSON。
/// @param key 规范窗口键名。
/// @param track 新的窗口追踪状态。
pub fn write_window_track(usage_data: &mut Value, key: &str, track: &WindowCycleTrack) {
    let Some(root) = usage_data.as_object_mut() else {
        return;
    };
    if !root.get(WINDOW_ANCHORS_KEY).is_some_and(Value::is_object) {
        root.insert(WINDOW_ANCHORS_KEY.into(), Value::Object(Map::new()));
    }
    if let Some(anchors) = root
        .get_mut(WINDOW_ANCHORS_KEY)
        .and_then(Value::as_object_mut)
        && let Ok(encoded) = serde_json::to_value(track)
    {
        anchors.insert(key.to_owned(), encoded);
    }
}

/// 判定某窗口追踪记录中的锚点在当前查询时刻与自然周期边界下是否生效。
/// @param track 持久化的窗口追踪状态。
/// @param natural_start 当前官方周期自然起点（`reset_at - duration`）。
/// @param now 本次查询 UTC 时刻。
/// @return 生效中的锚点引用；若已过期或已被新周期自然覆盖则返回 `None`。
pub fn active_anchor(
    track: Option<&WindowCycleTrack>,
    natural_start: DateTime<Utc>,
    now: DateTime<Utc>,
) -> Option<&WindowCycleAnchor> {
    let anchor = track?.anchor.as_ref()?;
    if anchor.started_at > natural_start && anchor.started_at <= now {
        Some(anchor)
    } else {
        None
    }
}

/// 推进单个额度窗口的水位与重锚状态机。
/// @param prev 上一拍追踪状态（新升级账号可由调用方从历史快照引导构造）。
/// @param observed_at 本次官方快照冻结的 UTC 观测时刻。
/// @param used_pct 本次官方已用百分比（0..=100+）。
/// @param reset_at 本次官方窗口重置时刻。
/// @param duration 窗口标准时长（5 小时或 7 天）。
/// @param drop_threshold 触发自动中途重置重锚的降幅阈值（百分点）。
/// @param zero_from_threshold 归零触发自动重锚的前置已用下限（百分点）。
/// @param allow_drop_anchor 是否允许本样本触发回落重锚（429 拒绝样本必须传 `false`）。
/// @return 是否接受本观测以及更新后的追踪状态。
#[allow(clippy::too_many_arguments)]
pub fn observe_window_cycle(
    prev: Option<WindowCycleTrack>,
    observed_at: DateTime<Utc>,
    used_pct: f64,
    reset_at: Option<DateTime<Utc>>,
    duration: Duration,
    drop_threshold: f64,
    zero_from_threshold: f64,
    allow_drop_anchor: bool,
) -> WindowCycleUpdate {
    if let Some(previous) = prev.as_ref()
        && observed_at < previous.last_observed_at
    {
        // 延迟或乱序到达的旧观测绝不能覆盖较新的水位、重置边界或锚点。
        return WindowCycleUpdate {
            accepted: false,
            track: previous.clone(),
        };
    }

    let valid_used = used_pct.is_finite() && used_pct >= 0.0;
    let valid_reset = reset_at.filter(|r| *r > observed_at && *r <= observed_at + duration);

    let (Some(new_reset), true) = (valid_reset, valid_used) else {
        // 无效或已过期 reset：保留最近有效周期边界；若原周期尚未到期，保留高水位防止中间缺失 reset 的低值抹掉重置检测基准，
        // 若原周期已到期则清空过期锚点。
        let last_reset_at = prev.as_ref().and_then(|t| t.last_reset_at);
        let prev_still_active = last_reset_at.is_some_and(|r| r > observed_at);
        let anchor = prev.as_ref().and_then(|t| {
            if last_reset_at.is_some_and(|r| r <= observed_at) {
                None
            } else {
                t.anchor.clone()
            }
        });
        let last_used_pct = if prev_still_active {
            let prev_used = prev.as_ref().map_or(0.0, |t| t.last_used_pct);
            if valid_used {
                prev_used.max(used_pct)
            } else {
                prev_used
            }
        } else if valid_used {
            used_pct
        } else {
            prev.as_ref().map_or(0.0, |t| t.last_used_pct)
        };
        return WindowCycleUpdate {
            accepted: true,
            track: WindowCycleTrack {
                last_observed_at: observed_at,
                last_used_pct,
                last_reset_at,
                anchor,
            },
        };
    };

    let natural_start = new_reset - duration;
    let natural_rollover = prev
        .as_ref()
        .and_then(|t| t.last_reset_at)
        .is_some_and(|old_reset| old_reset <= observed_at && new_reset > old_reset);

    if natural_rollover {
        let old_reset = prev
            .as_ref()
            .and_then(|t| t.last_reset_at)
            .expect("natural_rollover requires previous reset_at");
        // 正常周期切换时新自然起点不早于旧重置时刻（允许 60 秒时钟/取整抖动），直接清空旧锚点；
        // 若官方给出非满周期的新 reset_at 导致倒推回落进旧周期，则以当前观测点重锚隔离旧消费。
        let anchor = if natural_start >= old_reset - Duration::seconds(ROLLOVER_TOLERANCE_SECS) {
            None
        } else {
            Some(WindowCycleAnchor {
                started_at: observed_at,
                base_used_pct: used_pct,
                reason: ANCHOR_REASON_MID_CYCLE_RESET.into(),
            })
        };
        return WindowCycleUpdate {
            accepted: true,
            track: WindowCycleTrack {
                last_observed_at: observed_at,
                last_used_pct: used_pct,
                last_reset_at: Some(new_reset),
                anchor,
            },
        };
    }

    // 上一拍早于或等于当前周期自然起点时，说明已跨入全新自然周期，旧水位不参与本周期回落对比。
    let prev_in_same_cycle = prev.as_ref().filter(|t| t.last_observed_at > natural_start);

    let dropped = allow_drop_anchor
        && prev_in_same_cycle.is_some_and(|previous| {
            (previous.last_used_pct - used_pct) + PCT_EPSILON >= drop_threshold
                || (used_pct <= ZERO_PCT_TOLERANCE
                    && previous.last_used_pct + PCT_EPSILON >= zero_from_threshold)
        });

    if dropped {
        return WindowCycleUpdate {
            accepted: true,
            track: WindowCycleTrack {
                last_observed_at: observed_at,
                last_used_pct: used_pct,
                last_reset_at: Some(new_reset),
                anchor: Some(WindowCycleAnchor {
                    started_at: observed_at,
                    base_used_pct: used_pct,
                    reason: ANCHOR_REASON_MID_CYCLE_RESET.into(),
                }),
            },
        };
    }

    let kept_anchor = prev_in_same_cycle
        .and_then(|t| t.anchor.clone())
        .filter(|a| a.started_at > natural_start && a.started_at <= observed_at);
    // 同周期内低于阈值的微小回抖保留历史高水位，避免多拍小幅回退侵蚀基准线导致漏检真实重置。
    let next_used_pct = prev_in_same_cycle.map_or(used_pct, |t| t.last_used_pct.max(used_pct));

    WindowCycleUpdate {
        accepted: true,
        track: WindowCycleTrack {
            last_observed_at: observed_at,
            last_used_pct: next_used_pct,
            last_reset_at: Some(new_reset),
            anchor: kept_anchor,
        },
    }
}

/// 从尚未写入 `window_anchors` 的历史 CC `usage_data` 引导构造上一拍追踪状态，实现升级首拍零冷启动检测。
/// @param existing 合并前的 CC `usage_data`。
/// @param key CC 窗口键（`five_hour` / `seven_day`）。
/// @param existing_fetched_at 数据库记录的上次刷新时刻。
/// @param incoming_observed_at 本次新观测时刻（用于无历史采集时刻时保守回退）。
/// @return 可引导构造的上一拍状态或 `None`。
pub fn bootstrap_cc_track(
    existing: &Value,
    key: &str,
    existing_fetched_at: Option<DateTime<Utc>>,
    incoming_observed_at: DateTime<Utc>,
) -> Option<WindowCycleTrack> {
    let window = existing.get(key)?;
    let used_pct = window
        .get("utilization")
        .and_then(Value::as_f64)
        .filter(|pct| pct.is_finite() && *pct >= 0.0)?;
    let reset_at = window
        .get("resets_at")
        .and_then(Value::as_str)
        .and_then(|raw| DateTime::parse_from_rfc3339(raw).ok())
        .map(|dt| dt.with_timezone(&Utc));
    // 存在历史采集时刻时直接沿用，确保蓝绿升级首拍收到早于该时刻的乱序旧观测时能被状态机拒绝。
    let observed_at =
        existing_fetched_at.unwrap_or_else(|| incoming_observed_at - Duration::milliseconds(1));
    Some(WindowCycleTrack {
        last_observed_at: observed_at,
        last_used_pct: used_pct,
        last_reset_at: reset_at,
        anchor: None,
    })
}

/// 按桶 ID 优先、旧组名回退的规则从 `platform_quota.groups` 对象提取指定反重力窗口读数。
/// @param groups `platform_quota.groups` JSON 对象。
/// @param group 反重力模型组。
/// @param period 周期标识（`5h` / `weekly`）。
/// @return 提取的窗口读数或 `None`。
pub fn find_agy_group_window_in_groups(
    groups: &Value,
    group: AgyQuotaGroup,
    period: &str,
) -> Option<AgyGroupWindowReading> {
    let name = group.label();
    let mut fallback = None;
    for item in groups["items"].as_array().into_iter().flatten() {
        for window in item["windows"].as_array().into_iter().flatten() {
            if window["period"].as_str() != Some(period) {
                continue;
            }
            let bucket_group = match (window["id"].as_str(), period) {
                (Some("gemini-5h"), "5h") | (Some("gemini-weekly"), "weekly") => {
                    Some(AgyQuotaGroup::Gemini)
                }
                (Some("3p-5h"), "5h") | (Some("3p-weekly"), "weekly") => {
                    Some(AgyQuotaGroup::ClaudeGpt)
                }
                _ => None,
            };
            if bucket_group == Some(group) {
                return Some(AgyGroupWindowReading::from_value(window));
            }
            if bucket_group.is_none() && item["name"] == name && fallback.is_none() {
                fallback = Some(AgyGroupWindowReading::from_value(window));
            }
        }
    }
    fallback
}

/// 从尚未写入 `window_anchors` 的历史 AGY `usage_data` 引导构造上一拍追踪状态。
/// @param existing_usage_data 合并前的 AGY `usage_data`。
/// @param group 反重力模型组。
/// @param period 周期标识（`5h` / `weekly`）。
/// @return 可引导构造的上一拍状态或 `None`。
pub fn bootstrap_agy_track(
    existing_usage_data: &Value,
    group: AgyQuotaGroup,
    period: &str,
) -> Option<WindowCycleTrack> {
    let groups = &existing_usage_data["platform_quota"]["groups"];
    let observed_ms = groups["observed_at_ms"].as_i64().filter(|ms| *ms > 0)?;
    let observed_at = DateTime::from_timestamp_millis(observed_ms)?;
    let reading = find_agy_group_window_in_groups(groups, group, period)?;
    let remaining = reading.effective_remaining_fraction()?;
    Some(WindowCycleTrack {
        last_observed_at: observed_at,
        last_used_pct: (1.0 - remaining) * 100.0,
        last_reset_at: reading.reset_at,
        anchor: None,
    })
}

/// 当 AGY `platform_quota.groups` 推进到更新观测时，同步推进全部 4 个模型组窗口的水位与自动重锚状态。
/// @param target_usage_data 待落盘的新 `usage_data`（应已复制原 `window_anchors`）。
/// @param previous_usage_data 合并前数据库中的权威 `usage_data`（用于首拍引导）。
/// @param next_groups 本次胜出的 `platform_quota.groups` 对象。
pub fn sync_agy_window_anchors(
    target_usage_data: &mut Value,
    previous_usage_data: &Value,
    next_groups: &Value,
) {
    let Some(observed_ms) = next_groups["observed_at_ms"].as_i64().filter(|ms| *ms > 0) else {
        return;
    };
    let Some(observed_at) = DateTime::from_timestamp_millis(observed_ms) else {
        return;
    };
    if !target_usage_data.is_object() {
        *target_usage_data = json!({"platform": "antigravity"});
    }
    for window in [
        UsageAnchorWindow::Gemini5h,
        UsageAnchorWindow::GeminiWeekly,
        UsageAnchorWindow::ThirdParty5h,
        UsageAnchorWindow::ThirdPartyWeekly,
    ] {
        let Some((group, period)) = window.agy_group_and_period() else {
            continue;
        };
        let key = window.as_str();
        let prev = read_window_track(target_usage_data, key)
            .or_else(|| bootstrap_agy_track(previous_usage_data, group, period));
        let Some(reading) = find_agy_group_window_in_groups(next_groups, group, period) else {
            // 新快照缺少该桶时，仅在原周期已自然到期时清理过期锚点，其余保持原状。
            if let Some(mut previous) = prev
                && previous.last_reset_at.is_some_and(|r| r <= observed_at)
                && previous.anchor.is_some()
            {
                previous.anchor = None;
                write_window_track(target_usage_data, key, &previous);
            }
            continue;
        };
        let Some(remaining) = reading.effective_remaining_fraction() else {
            if let Some(mut previous) = prev
                && previous.last_reset_at.is_some_and(|r| r <= observed_at)
                && previous.anchor.is_some()
            {
                previous.anchor = None;
                write_window_track(target_usage_data, key, &previous);
            }
            continue;
        };
        let used_pct = (1.0 - remaining) * 100.0;
        let update = observe_window_cycle(
            prev,
            observed_at,
            used_pct,
            reading.reset_at,
            window.duration(),
            AGY_DROP_THRESHOLD_PCT,
            AGY_ZERO_FROM_PCT,
            true,
        );
        if update.accepted {
            write_window_track(target_usage_data, key, &update.track);
        }
    }
}

/// 将手动重新起算锚点写入指定窗口，保留更高水位观测时间戳语义且天然幂等。
/// @param usage_data 可变账号 `usage_data` JSON。
/// @param window 目标规范窗口。
/// @param anchor_started_at 选定的起算时刻（优先为当前快照观测时刻）。
/// @param used_pct 当前官方已用百分比。
/// @param reset_at 当前官方窗口重置时刻。
pub fn apply_manual_anchor(
    usage_data: &mut Value,
    window: UsageAnchorWindow,
    anchor_started_at: DateTime<Utc>,
    used_pct: f64,
    reset_at: DateTime<Utc>,
) {
    let key = window.as_str();
    let existing_observed = read_window_track(usage_data, key).map(|t| t.last_observed_at);
    let last_observed_at =
        existing_observed.map_or(anchor_started_at, |prev| prev.max(anchor_started_at));
    let track = WindowCycleTrack {
        last_observed_at,
        last_used_pct: used_pct,
        last_reset_at: Some(reset_at),
        anchor: Some(WindowCycleAnchor {
            started_at: anchor_started_at,
            base_used_pct: used_pct,
            reason: ANCHOR_REASON_MANUAL.into(),
        }),
    };
    write_window_track(usage_data, key, &track);
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn agy_exact_one_percent_drop_from_remaining_fraction_triggers_anchor() {
        // 0.93 -> 0.94 在 IEEE 754 f64 下 `(1.0 - 0.93)*100 - (1.0 - 0.94)*100` 可能存在微小精度偏差，
        // 同时测试 0.92 -> 0.93 等常见浮点边界，验证容差比较不会误漏恰好 1 个百分点的回落。
        let t0 = Utc::now();
        let reset = t0 + Duration::days(4);
        for (before_rem, after_rem) in [(0.93_f64, 0.94_f64), (0.92, 0.93), (0.89, 0.90)] {
            let prev = WindowCycleTrack {
                last_observed_at: t0 - Duration::hours(1),
                last_used_pct: (1.0 - before_rem) * 100.0,
                last_reset_at: Some(reset),
                anchor: None,
            };
            let after_used = (1.0 - after_rem) * 100.0;
            let update = observe_window_cycle(
                Some(prev),
                t0,
                after_used,
                Some(reset),
                Duration::days(7),
                AGY_DROP_THRESHOLD_PCT,
                AGY_ZERO_FROM_PCT,
                true,
            );
            assert!(update.accepted);
            let anchor = update
                .track
                .anchor
                .expect("恰好下降 1 个百分点必须触发 AGY 自动重锚");
            assert_eq!(anchor.started_at, t0);
            assert_eq!(anchor.reason, ANCHOR_REASON_MID_CYCLE_RESET);
            assert!((anchor.base_used_pct - after_used).abs() < 1e-12);
        }
    }

    #[test]
    fn cc_threshold_ignores_small_jitter_and_catches_real_reset_and_zero() {
        let t0 = Utc::now();
        let reset = t0 + Duration::days(3);
        let prev = WindowCycleTrack {
            last_observed_at: t0 - Duration::minutes(1),
            last_used_pct: 42.0,
            last_reset_at: Some(reset),
            anchor: None,
        };
        // 1% 并发微抖：不重锚，且保留 42% 高水位防止连续小抖动侵蚀。
        let jitter = observe_window_cycle(
            Some(prev.clone()),
            t0,
            41.0,
            Some(reset),
            Duration::days(7),
            CC_DROP_THRESHOLD_PCT,
            CC_ZERO_FROM_PCT,
            true,
        );
        assert!(jitter.accepted);
        assert!(jitter.track.anchor.is_none());
        assert_eq!(jitter.track.last_used_pct, 42.0);

        // 恰好 5% 下降（来自 CC 响应头小数比例 0.42 -> 0.37）：触发重锚。
        let drop5 = observe_window_cycle(
            Some(jitter.track),
            t0 + Duration::seconds(10),
            0.37_f64 * 100.0,
            Some(reset),
            Duration::days(7),
            CC_DROP_THRESHOLD_PCT,
            CC_ZERO_FROM_PCT,
            true,
        );
        assert!(drop5.accepted);
        let anchor = drop5.track.anchor.expect("下降 5% 应触发 CC 重锚");
        assert_eq!(anchor.base_used_pct, 37.0);

        // 从 2.0% 直接归零：触发重锚。
        let prev_small = WindowCycleTrack {
            last_observed_at: t0,
            last_used_pct: 2.0,
            last_reset_at: Some(reset),
            anchor: None,
        };
        let to_zero = observe_window_cycle(
            Some(prev_small),
            t0 + Duration::seconds(5),
            0.0,
            Some(reset),
            Duration::days(7),
            CC_DROP_THRESHOLD_PCT,
            CC_ZERO_FROM_PCT,
            true,
        );
        assert!(to_zero.track.anchor.is_some());
        assert_eq!(to_zero.track.anchor.unwrap().base_used_pct, 0.0);
    }

    #[test]
    fn rejected_sample_advances_watermark_without_dropping_anchor_and_stale_is_rejected() {
        let t0 = Utc::now();
        let reset = t0 + Duration::hours(3);
        let prev = WindowCycleTrack {
            last_observed_at: t0,
            last_used_pct: 80.0,
            last_reset_at: Some(reset),
            anchor: None,
        };
        // 429 拒绝样本把 80% 推到 100%，同步更新 last_observed_at。
        let rej = observe_window_cycle(
            Some(prev),
            t0 + Duration::minutes(5),
            100.0,
            Some(reset),
            Duration::hours(5),
            CC_DROP_THRESHOLD_PCT,
            CC_ZERO_FROM_PCT,
            false,
        );
        assert!(rej.accepted);
        assert_eq!(rej.track.last_observed_at, t0 + Duration::minutes(5));
        assert_eq!(rej.track.last_used_pct, 100.0);
        assert!(rej.track.anchor.is_none());

        // 乱序更早观测到达：必须被拒绝，不能倒退时间或触发假锚点。
        let stale = observe_window_cycle(
            Some(rej.track.clone()),
            t0 + Duration::minutes(2),
            50.0,
            Some(reset),
            Duration::hours(5),
            CC_DROP_THRESHOLD_PCT,
            CC_ZERO_FROM_PCT,
            true,
        );
        assert!(!stale.accepted);
        assert_eq!(stale.track, rej.track);

        // 之后官方中途重置为 0% 的正常允许响应：因 429 已推进水位到 100%，立即检出重置。
        let reset_now = observe_window_cycle(
            Some(rej.track),
            t0 + Duration::minutes(10),
            0.0,
            Some(reset),
            Duration::hours(5),
            CC_DROP_THRESHOLD_PCT,
            CC_ZERO_FROM_PCT,
            true,
        );
        assert!(reset_now.accepted);
        assert_eq!(
            reset_now.track.anchor.as_ref().map(|a| a.base_used_pct),
            Some(0.0)
        );
    }

    #[test]
    fn natural_rollover_clears_anchor_and_short_rollover_protects_overlap() {
        let t0 = Utc::now();
        let old_reset = t0 - Duration::minutes(5);
        let anchored = WindowCycleTrack {
            last_observed_at: t0 - Duration::hours(2),
            last_used_pct: 85.0,
            last_reset_at: Some(old_reset),
            anchor: Some(WindowCycleAnchor {
                started_at: t0 - Duration::hours(3),
                base_used_pct: 10.0,
                reason: ANCHOR_REASON_MID_CYCLE_RESET.into(),
            }),
        };
        // 正常满周期切换（允许 30 秒轻微提前取整）：清空旧锚点。
        let normal_next = observe_window_cycle(
            Some(anchored.clone()),
            t0,
            4.0,
            Some(old_reset + Duration::days(7) - Duration::seconds(30)),
            Duration::days(7),
            AGY_DROP_THRESHOLD_PCT,
            AGY_ZERO_FROM_PCT,
            true,
        );
        assert!(normal_next.accepted);
        assert!(normal_next.track.anchor.is_none());
        assert_eq!(normal_next.track.last_used_pct, 4.0);

        // 非满周期新重置时间（倒推 7 天会跨回 old_reset 之前 3 天）：建立新锚点保护隔离。
        let short_next = observe_window_cycle(
            Some(anchored),
            t0,
            6.0,
            Some(t0 + Duration::days(4)),
            Duration::days(7),
            AGY_DROP_THRESHOLD_PCT,
            AGY_ZERO_FROM_PCT,
            true,
        );
        assert!(short_next.accepted);
        let anchor = short_next.track.anchor.expect("非满周期新窗口须自动重锚");
        assert_eq!(anchor.started_at, t0);
        assert_eq!(anchor.base_used_pct, 6.0);
    }

    #[test]
    fn second_mid_cycle_reset_replaces_existing_anchor() {
        let t0 = Utc::now();
        let reset = t0 + Duration::days(4);
        let first = WindowCycleTrack {
            last_observed_at: t0 - Duration::hours(12),
            last_used_pct: 55.0,
            last_reset_at: Some(reset),
            anchor: Some(WindowCycleAnchor {
                started_at: t0 - Duration::days(1),
                base_used_pct: 8.0,
                reason: ANCHOR_REASON_MID_CYCLE_RESET.into(),
            }),
        };
        let second = observe_window_cycle(
            Some(first),
            t0,
            3.0,
            Some(reset),
            Duration::days(7),
            AGY_DROP_THRESHOLD_PCT,
            AGY_ZERO_FROM_PCT,
            true,
        );
        assert!(second.accepted);
        let anchor = second.track.anchor.expect("同周期二次重置应覆盖旧锚点");
        assert_eq!(anchor.started_at, t0);
        assert_eq!(anchor.base_used_pct, 3.0);
    }

    #[test]
    fn missing_reset_during_active_cycle_preserves_high_watermark_and_catches_subsequent_reset() {
        let t0 = Utc::now();
        let reset = t0 + Duration::days(4);
        // 第 1 拍：有效周周期高水位 92%。
        let step1 = observe_window_cycle(
            None,
            t0 - Duration::hours(2),
            92.0,
            Some(reset),
            Duration::days(7),
            AGY_DROP_THRESHOLD_PCT,
            AGY_ZERO_FROM_PCT,
            true,
        );
        assert_eq!(step1.track.last_used_pct, 92.0);
        assert!(step1.track.anchor.is_none());

        // 第 2 拍：官方中途重置后首次返回 8% 但 reset_at 暂时缺失 -> 须保留 92% 高水位与有效边界。
        let step2 = observe_window_cycle(
            Some(step1.track),
            t0 - Duration::hours(1),
            8.0,
            None,
            Duration::days(7),
            AGY_DROP_THRESHOLD_PCT,
            AGY_ZERO_FROM_PCT,
            true,
        );
        assert!(step2.accepted);
        assert_eq!(step2.track.last_used_pct, 92.0);
        assert_eq!(step2.track.last_reset_at, Some(reset));

        // 第 3 拍：恢复有效 reset_at 且已用 9% -> 与保留的 92% 比对，准确检出中途重置。
        let step3 = observe_window_cycle(
            Some(step2.track),
            t0,
            9.0,
            Some(reset),
            Duration::days(7),
            AGY_DROP_THRESHOLD_PCT,
            AGY_ZERO_FROM_PCT,
            true,
        );
        assert!(step3.accepted);
        let anchor = step3
            .track
            .anchor
            .as_ref()
            .expect("恢复有效边界后必须检出 92% -> 9% 重置");
        assert_eq!(anchor.started_at, t0);
        assert_eq!(anchor.base_used_pct, 9.0);

        // 原周期自然到期后出现缺失 reset 的样本：清空过期锚点并更新水位。
        let expired_missing = observe_window_cycle(
            Some(step3.track),
            reset + Duration::minutes(10),
            0.0,
            None,
            Duration::days(7),
            AGY_DROP_THRESHOLD_PCT,
            AGY_ZERO_FROM_PCT,
            true,
        );
        assert!(expired_missing.accepted);
        assert!(expired_missing.track.anchor.is_none());
        assert_eq!(expired_missing.track.last_used_pct, 0.0);
    }
}
