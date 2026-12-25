use std::collections::BTreeMap;

use once_cell::sync::Lazy;
use serde::Deserialize;

use crate::service::usage::MessageUsage;

/// 随网关打包的多厂商价格快照，供业务请求离线计价。
#[derive(Deserialize)]
struct PriceCatalog {
    version: String,
    prices: BTreeMap<String, Price>,
}

/// 单个模型的美元／Token 价格；字段沿用参考目录的名称。
#[derive(Deserialize)]
struct Price {
    input_cost_per_token: f64,
    output_cost_per_token: f64,
    #[serde(default)]
    cache_creation_input_token_cost: f64,
    #[serde(default)]
    cache_read_input_token_cost: f64,
    #[serde(default)]
    cache_creation_input_token_cost_above_1hr: f64,
    #[serde(default)]
    input_cost_per_token_priority: f64,
    #[serde(default)]
    output_cost_per_token_priority: f64,
    #[serde(default)]
    cache_creation_input_token_cost_priority: f64,
    #[serde(default)]
    cache_read_input_token_cost_priority: f64,
    #[serde(default)]
    fast_multiplier: Option<f64>,
    #[serde(default)]
    long_context_input_token_threshold: u64,
    #[serde(default)]
    long_context_input_cost_multiplier: f64,
    #[serde(default)]
    long_context_output_cost_multiplier: f64,
    #[serde(default)]
    input_cost_per_token_above_200k_tokens: f64,
    #[serde(default)]
    output_cost_per_token_above_200k_tokens: f64,
    #[serde(default)]
    cache_creation_input_token_cost_above_200k_tokens: f64,
    #[serde(default)]
    cache_read_input_token_cost_above_200k_tokens: f64,
    #[serde(default)]
    input_cost_per_token_above_200k_tokens_priority: f64,
    #[serde(default)]
    output_cost_per_token_above_200k_tokens_priority: f64,
    #[serde(default)]
    cache_creation_input_token_cost_above_200k_tokens_priority: f64,
    #[serde(default)]
    cache_read_input_token_cost_above_200k_tokens_priority: f64,
    #[serde(default)]
    cache_creation_input_token_cost_above_1hr_above_200k_tokens: f64,
}

static CATALOG: Lazy<PriceCatalog> = Lazy::new(|| {
    serde_json::from_str(include_str!("model-pricing.json")).expect("内置模型价格快照必须有效")
});

/// 返回落库费用所采用的价格版本。
/// @return 内置价格快照的版本标识。
pub fn price_version() -> &'static str {
    &CATALOG.version
}

/// 查找经规范化的型号和有确定基础价的别名。
/// @param model 上游实际模型名称。
/// @return 目录条目，未知型号返回 None。
fn model_price(model: &str) -> Option<&'static Price> {
    let normalized = model.trim().to_ascii_lowercase().replace('.', "-");
    let model = normalized.strip_prefix("models/").unwrap_or(&normalized);
    let mut candidate = model.strip_suffix("[1m]").unwrap_or(model);
    let mut stripped_date = false;
    let mut stripped_thinking_tier = false;
    loop {
        let key = match candidate {
            "gpt-oss-120b" => "gpt-oss:120b",
            "gpt-oss-20b" => "gpt-oss:20b",
            name => name,
        };
        // 保留显式上游条目的价格。日期与思考档位各最多剥离一次，避免任意裁剪到已知型号。
        if let Some(price) = CATALOG.prices.get(key) {
            return Some(price);
        }
        let (base, suffix) = candidate.rsplit_once('-')?;
        match suffix {
            "high" | "low" | "medium" | "tiered" | "xhigh" if !stripped_thinking_tier => {
                stripped_thinking_tier = true;
            }
            date if !stripped_date
                && date.len() == 8
                && date.bytes().all(|c| c.is_ascii_digit()) =>
            {
                stripped_date = true;
            }
            _ => return None,
        }
        candidate = base;
    }
}

/// 按参考目录计算标准 API 折算费用；未知型号或模式不猜价。
/// @param model 上游实际模型名称。
/// @param speed 上游 usage 声明的 speed／service_tier。
/// @param usage 上游已观察的 Token 摘要。
/// @return 有依据的美元金额，无法定价时为 None。
pub fn calculate_cost(model: &str, speed: &str, usage: MessageUsage) -> Option<f64> {
    let price = model_price(model)?;
    let priority = match speed {
        "" | "standard" | "default" => false,
        "fast" | "priority" => true,
        _ => return None,
    };
    let write_total = cache_write_tokens(usage);
    let context = usage
        .input_tokens
        .checked_add(usage.cache_read_input_tokens)?
        .checked_add(write_total)?;
    let above_200k = context > 200_000;
    let has_priority = price.input_cost_per_token_priority > 0.0
        || price.output_cost_per_token_priority > 0.0
        || price.cache_creation_input_token_cost_priority > 0.0
        || price.cache_read_input_token_cost_priority > 0.0
        || (above_200k
            && (price.input_cost_per_token_above_200k_tokens_priority > 0.0
                || price.output_cost_per_token_above_200k_tokens_priority > 0.0
                || price.cache_creation_input_token_cost_above_200k_tokens_priority > 0.0
                || price.cache_read_input_token_cost_above_200k_tokens_priority > 0.0));
    let use_priority = priority && has_priority && price.fast_multiplier.is_none();
    let tier_multiplier = if priority && !use_priority {
        price.fast_multiplier.unwrap_or(2.0)
    } else {
        1.0
    };
    let tier_price = |standard: f64, fast: f64| {
        if use_priority && fast > 0.0 {
            fast
        } else {
            standard
        }
    };
    let long_context = price.long_context_input_token_threshold > 0
        && context > price.long_context_input_token_threshold;
    let input_multiplier = if long_context {
        price.long_context_input_cost_multiplier.max(1.0)
    } else {
        1.0
    };
    let output_multiplier = if long_context {
        price.long_context_output_cost_multiplier.max(1.0)
    } else {
        1.0
    };
    let context_price = |base_rates: (f64, f64), long_rates: (f64, f64), legacy_multiplier: f64| {
        let long_price = tier_price(long_rates.0, long_rates.1);
        if above_200k && long_price > 0.0 {
            // 阶梯单价已包含长上下文溢价。缺少该类阶梯单价时沿用历史倍率。
            long_price
        } else {
            tier_price(base_rates.0, base_rates.1) * legacy_multiplier
        }
    };
    let mut write_5m = usage.cache_creation_ephemeral_5m_input_tokens;
    let mut write_1h = usage.cache_creation_ephemeral_1h_input_tokens;
    let details = write_5m.checked_add(write_1h)?;
    if usage.cache_creation_input_tokens > 0 && details > write_total {
        write_5m = ((write_total as f64 * write_5m as f64 / details as f64).round() as u64)
            .min(write_total);
        write_1h = write_total - write_5m;
    }
    let has_write_ttl =
        price.cache_creation_input_token_cost_above_1hr > price.cache_creation_input_token_cost;
    // 有 TTL 拆价的 Claude 沿用按时长计价的约定。其它模型按对应的服务档位计价。
    let (write_priority, long_write_priority) = if has_write_ttl {
        (0.0, 0.0)
    } else {
        (
            price.cache_creation_input_token_cost_priority,
            price.cache_creation_input_token_cost_above_200k_tokens_priority,
        )
    };
    let write_price = context_price(
        (price.cache_creation_input_token_cost, write_priority),
        (
            price.cache_creation_input_token_cost_above_200k_tokens,
            long_write_priority,
        ),
        input_multiplier,
    );
    let write_cost = if has_write_ttl {
        // 已知总量大于 TTL 明细时，未拆分的部分仍按默认 5m 计价，避免漏算。
        let write_1h_price = context_price(
            (price.cache_creation_input_token_cost_above_1hr, 0.0),
            (
                price.cache_creation_input_token_cost_above_1hr_above_200k_tokens,
                0.0,
            ),
            input_multiplier,
        );
        write_total.saturating_sub(write_1h) as f64 * write_price + write_1h as f64 * write_1h_price
    } else {
        write_total as f64 * write_price
    };
    let input_price = context_price(
        (
            price.input_cost_per_token,
            price.input_cost_per_token_priority,
        ),
        (
            price.input_cost_per_token_above_200k_tokens,
            price.input_cost_per_token_above_200k_tokens_priority,
        ),
        input_multiplier,
    );
    let read_price = context_price(
        (
            price.cache_read_input_token_cost,
            price.cache_read_input_token_cost_priority,
        ),
        (
            price.cache_read_input_token_cost_above_200k_tokens,
            price.cache_read_input_token_cost_above_200k_tokens_priority,
        ),
        input_multiplier,
    );
    let output_price = context_price(
        (
            price.output_cost_per_token,
            price.output_cost_per_token_priority,
        ),
        (
            price.output_cost_per_token_above_200k_tokens,
            price.output_cost_per_token_above_200k_tokens_priority,
        ),
        output_multiplier,
    );
    let cost = (usage.input_tokens as f64 * input_price
        + usage.cache_read_input_tokens as f64 * read_price
        + write_cost
        + usage.output_tokens as f64 * output_price)
        * tier_multiplier;
    (cost.is_finite() && cost >= 0.0).then_some(cost)
}

/// 返回缓存写入总量，避免 TTL 分项与 aggregate 重复累计。
/// @param usage 上游用量摘要。
/// @return 已知 aggregate；缺少 aggregate 时使用两个 TTL 分项之和。
pub fn cache_write_tokens(usage: MessageUsage) -> u64 {
    if usage.cache_creation_input_tokens > 0 {
        usage.cache_creation_input_tokens
    } else {
        usage
            .cache_creation_ephemeral_5m_input_tokens
            .saturating_add(usage.cache_creation_ephemeral_1h_input_tokens)
    }
}

#[cfg(test)]
mod tests {
    use super::{MessageUsage, cache_write_tokens, calculate_cost, price_version};

    /// 按目录单价计算夹具的折算费用并核对浮点结果。
    /// @param model 上游实际模型名称。
    /// @param speed 请求的计价档位。
    /// @param usage 测试用量。
    /// @param expected 预期美元金额。
    /// @return 无返回值。
    fn assert_cost(model: &str, speed: &str, usage: MessageUsage, expected: f64) {
        let actual = calculate_cost(model, speed, usage);
        assert!(
            actual.is_some_and(|cost| (cost - expected).abs() < 1e-9),
            "{model} {speed} 的费用为 {actual:?}，预期为 {expected}"
        );
    }

    #[test]
    fn known_prices_separate_cache_ttls_and_versions() {
        let usage = MessageUsage {
            input_tokens: 1_000_000,
            output_tokens: 100_000,
            cache_read_input_tokens: 2_000_000,
            cache_creation_input_tokens: 1_000_000,
            cache_creation_ephemeral_5m_input_tokens: 600_000,
            cache_creation_ephemeral_1h_input_tokens: 400_000,
        };
        let cost = calculate_cost("claude-fable-5-1[1m]", "standard", usage).unwrap();
        assert!((cost - 31.0).abs() < 1e-9);
        assert!((calculate_cost("claude-fable-5", "", usage).unwrap() - 32.5).abs() < 1e-9);
        assert!(calculate_cost("claude-fable-99", "", usage).is_none());
        assert!(calculate_cost("claude-fable-5", "unknown", usage).is_none());
        assert_eq!(cache_write_tokens(usage), 1_000_000);
        assert_eq!(
            price_version(),
            "model-price-repo-7d9f0ab97-sub2api-main-cc354-helium"
        );
    }

    #[test]
    fn fast_aliases_and_long_context_use_reference_policies() {
        let usage = MessageUsage {
            input_tokens: 100_001,
            output_tokens: 10_000,
            ..Default::default()
        };
        let cost = calculate_cost("claude-haiku-5-5", "", usage).unwrap();
        assert!((cost - 0.0750005).abs() < 1e-9);
        let usage = MessageUsage {
            input_tokens: 1_000_000,
            ..Default::default()
        };
        assert_eq!(calculate_cost("claude-opus-5-5", "fast", usage), Some(8.0));
        assert_eq!(
            calculate_cost("claude-opus-5-5", "priority", usage),
            Some(8.0)
        );
        assert_eq!(
            calculate_cost("claude-opus-4.6-20260205", "", usage),
            Some(5.0)
        );
        assert_eq!(calculate_cost("claude-sonnet-5", "", usage), Some(3.0));
        let usage = MessageUsage {
            input_tokens: 1_000_000,
            output_tokens: 100_000,
            ..Default::default()
        };
        assert!((calculate_cost("claude-sonnet-4-5", "", usage).unwrap() - 8.25).abs() < 1e-9);
    }

    #[test]
    fn catalog_prices_supported_models_and_spelling_aliases() {
        let usage = MessageUsage {
            input_tokens: 100_000,
            output_tokens: 100_000,
            ..Default::default()
        };
        for (model, cost) in [
            ("gemini-2.5-pro", 1.125),
            ("gemini-3-pro-preview", 1.4),
            ("gemini-3.6-flash", 0.45),
            ("gemini-3-6-flash", 0.45),
            ("gemini-4-neon", 1.8),
            ("  MODELS/Gemini-4-Neon[1M] ", 1.8),
            ("gemini-4-argon", 2.4),
            ("gemini-4-carbon", 2.4),
            ("gemini-4-hydrogen", 0.9),
            ("gemini-helium", 0.9),
            ("claude-fable-5-2", 4.8),
            ("claude-fable-latest", 4.8),
            ("gpt-5.6-sol", 3.5),
            ("gpt-6.2-astra", 4.8),
        ] {
            assert_cost(model, "", usage, cost);
        }
        // 上游快照调整过 Sonnet 5.5 的缓存读单价，现有网关单价须兼容。
        assert_cost(
            "claude-sonnet-5-5",
            "",
            MessageUsage {
                cache_read_input_tokens: 1_000_000,
                ..Default::default()
            },
            0.2,
        );
        // 2.1.354 新增 5.6 与 Fable 5.2 快速档位按官方费率表精确计价。
        let full_usage = MessageUsage {
            input_tokens: 1_000_000,
            output_tokens: 100_000,
            cache_read_input_tokens: 2_000_000,
            cache_creation_input_tokens: 1_000_000,
            cache_creation_ephemeral_5m_input_tokens: 600_000,
            cache_creation_ephemeral_1h_input_tokens: 400_000,
        };
        // Opus 5.6: 4 + 2 + 0.4 + 3 + 3.2 = 12.6；fast 2x = 25.2
        assert_cost("claude-opus-5-6", "", full_usage, 12.6);
        assert_cost("claude-opus-5-6[1m]", "fast", full_usage, 25.2);
        // Sonnet 5.6: 2 + 1 + 0.2(0.1/MTok) + 1.5 + 1.6 = 6.3
        assert_cost("claude-sonnet-5-6", "", full_usage, 6.3);
        assert_cost(
            "claude-sonnet-5-6",
            "",
            MessageUsage {
                cache_read_input_tokens: 1_000_000,
                ..Default::default()
            },
            0.1,
        );
        // Fable 5.2 / Mythos 5.2: 8 + 4 + 0.4 + 6 + 6.4 = 24.8；fast 2x = 49.6
        assert_cost("claude-fable-5-2", "", full_usage, 24.8);
        assert_cost("claude-fable-5-2", "fast", full_usage, 49.6);
        assert_cost("claude-mythos-5-2", "priority", full_usage, 49.6);
    }

    #[test]
    fn context_over_200k_uses_explicit_token_rates_per_service_tier() {
        let at_boundary = MessageUsage {
            input_tokens: 100_000,
            output_tokens: 50_000,
            cache_read_input_tokens: 80_000,
            cache_creation_input_tokens: 20_000,
            ..Default::default()
        };
        let above_boundary = MessageUsage {
            input_tokens: 100_001,
            ..at_boundary
        };
        for (model, speed, base_cost, long_cost) in [
            ("gemini-2.5-pro", "", 0.66, 1.0700025),
            ("gemini-3-pro-preview", "", 0.856, 1.412004),
            ("gemini-3-pro-preview", "priority", 1.5408, 2.5416072),
            ("gemini-4-neon", "", 1.122, 1.122003),
        ] {
            assert_cost(model, speed, at_boundary, base_cost);
            assert_cost(model, speed, above_boundary, long_cost);
        }

        let with_cache_ttls = MessageUsage {
            cache_creation_ephemeral_5m_input_tokens: 12_000,
            cache_creation_ephemeral_1h_input_tokens: 8_000,
            ..above_boundary
        };
        let model = "claude-sonnet-4-5-20250929-v1:0";
        assert_cost(model, "", with_cache_ttls, 1.959006);
        assert_cost(model, "fast", with_cache_ttls, 3.918012);
    }

    #[test]
    fn thinking_tiers_and_dates_only_inherit_catalogued_prices() {
        let usage = MessageUsage {
            input_tokens: 100_000,
            ..Default::default()
        };
        for tier in ["high", "low", "medium", "tiered"] {
            assert_cost(&format!("gemini-3.6-flash-{tier}"), "", usage, 0.075);
            assert!(calculate_cost(&format!("gemini-5-unknown-{tier}"), "", usage).is_none());
        }
        assert_cost("claude-opus-5-5-high", "", usage, 0.4);
        assert_cost("gemini-4-neon-xhigh", "", usage, 0.3);
        for tier in ["low", "medium", "high", "xhigh"] {
            assert_cost(&format!("gemini-helium-{tier}"), "", usage, 0.15);
        }
        assert_cost(
            "gemini-helium-xhigh",
            "",
            MessageUsage {
                cache_read_input_tokens: 1_000_000,
                ..Default::default()
            },
            0.075,
        );
        assert_cost("gemini-3.6-flash-20261130-tiered", "", usage, 0.075);
        assert_cost("gemini-3.6-flash-low-20261130", "", usage, 0.075);
        for model in [
            "gemini-5-unknown",
            "gemini-5-unknown-xhigh",
            "gemini-4-neon-2026113",
            "gemini-3.6-flash-high-low",
            "gemini-4-live-translate",
        ] {
            assert_eq!(calculate_cost(model, "", usage), None, "{model}");
        }
    }

    #[test]
    fn gpt_oss_requires_an_explicit_model_size() {
        let usage = MessageUsage {
            input_tokens: 1_000_000,
            output_tokens: 500_000,
            cache_read_input_tokens: 100_000,
            ..Default::default()
        };
        for (model, cost) in [
            ("gpt-oss:120b", 0.4514),
            ("gpt-oss-120b", 0.4514),
            ("gpt-oss:20b", 0.2235),
            ("gpt-oss-20b", 0.2235),
        ] {
            assert_cost(model, "", usage, cost);
        }
        for model in [
            "gpt-oss",
            "gpt-oss-high",
            "gpt-oss:80b",
            "gpt-oss-120b-cloud",
        ] {
            assert_eq!(calculate_cost(model, "", usage), None, "{model}");
        }
    }
}
