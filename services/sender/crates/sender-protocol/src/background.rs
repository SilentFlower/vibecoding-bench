//! 节点允许承接的受限后台动作协议常量与目标校验。

use crate::error::AppError;
use crate::helpers::OAUTH_TOKEN_URL;

/// 私有后台发送动作头名。
pub const BACKGROUND_HEADER: &str = "x-v3-background-purpose";
/// Anthropic OAuth 用量查询固定目标地址。
pub const USAGE_URL: &str = "https://api.anthropic.com/api/oauth/usage";
/// Anthropic 令牌探测固定目标地址。
pub const TOKEN_TEST_URL: &str = "https://api.anthropic.com/v1/messages?beta=true";

/// 节点允许承接的固定后台动作，目标与方法由服务端常量决定。
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum BackgroundPurpose {
    OAuthRefresh,
    Usage,
    TokenTest,
}

impl BackgroundPurpose {
    /// 返回内部固定动作标识。@return 固定私有头值。
    pub fn as_str(self) -> &'static str {
        match self {
            Self::OAuthRefresh => "oauth-refresh",
            Self::Usage => "usage",
            Self::TokenTest => "token-test",
        }
    }

    /// 解析服务端固定动作。@param value 私有头值。@return 合法动作或发送前拒绝。
    pub fn parse(value: &str) -> Result<Self, AppError> {
        match value {
            "oauth-refresh" => Ok(Self::OAuthRefresh),
            "usage" => Ok(Self::Usage),
            "token-test" => Ok(Self::TokenTest),
            _ => Err(AppError::BadRequest("后台发送动作无效".into())),
        }
    }

    pub fn target(self) -> String {
        match self {
            Self::OAuthRefresh => OAUTH_TOKEN_URL.into(),
            Self::Usage => USAGE_URL.into(),
            Self::TokenTest => TOKEN_TEST_URL.into(),
        }
    }

    /// 核对精确固定目的地，并提供原通用绑定校验所需的 origin。
    /// @param method 原请求方法。@param target 原完整 URL。@return 已核对的固定 origin。
    pub fn validate(self, method: &str, target: &str) -> Result<String, AppError> {
        let expected = self.target();
        let expected_method = if self == Self::Usage { "GET" } else { "POST" };
        if method != expected_method || target != expected {
            return Err(AppError::BadRequest(
                "后台发送方法或目标与固定动作不一致".into(),
            ));
        }
        let url = reqwest::Url::parse(&expected)
            .map_err(|_| AppError::Internal("后台发送固定目标无效".into()))?;
        Ok(url.origin().ascii_serialization())
    }
}
