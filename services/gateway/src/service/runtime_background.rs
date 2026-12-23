//! 绑定账号的受限后台发送，复用原账号节点、HTTP/TLS客户端及提交未知边界。

use std::time::Duration;

use reqwest::{Client, Request, Response};

use crate::error::AppError;
use crate::model::account::Account;
use crate::service::runtime_transport::{self, PreparedRequest};
use crate::service::tui_backend::TUI_V2;
use crate::tlsfp::TlsProfileId;
pub(crate) use sender_protocol::background::{
    BACKGROUND_HEADER, BackgroundPurpose, TOKEN_TEST_URL, USAGE_URL,
};

/// 经原账号通道执行一次后台请求，v3准备失败保留关闭状态。
/// @param account 已确定的原账号。
/// @param client 原HTTP/TLS客户端，独立部署继续使用它。
/// @param request 原已构造的请求和正文。
/// @param purpose 原固定后台动作。
/// @param tls_profile 原调用冻结的TLS画像。
/// @return 原响应或明确的提交边界错误。
pub(crate) async fn execute(
    account: &Account,
    client: Client,
    request: Request,
    purpose: BackgroundPurpose,
    tls_profile: TlsProfileId,
) -> Result<Response, AppError> {
    if purpose == BackgroundPurpose::TokenTest && account.request_backend == TUI_V2 {
        return Err(AppError::BadRequest("V2 账号请用 OAuth 用量接口检查凭据".into()));
    }
    let v3 = !std::env::var("V3_RUNTIME_URL")
        .unwrap_or_default()
        .is_empty()
        || !std::env::var("V3_DEPLOYMENT_ID")
            .unwrap_or_default()
            .is_empty();
    if !v3 {
        return client
            .execute(request)
            .await
            .map_err(|_| AppError::BadGateway("后台请求提交结果未知".into()));
    }
    purpose.validate(request.method().as_str(), request.url().as_str())?;
    let body = match request.body() {
        None => Vec::new(),
        Some(body) => body
            .as_bytes()
            .ok_or_else(|| AppError::BadRequest("后台发送只接受原有界正文".into()))?
            .to_vec(),
    };
    let headers = request
        .headers()
        .iter()
        .map(|(name, value)| {
            value
                .to_str()
                .map(|value| (name.to_string(), value.to_string()))
                .map_err(|_| AppError::BadRequest("后台发送头格式无效".into()))
        })
        .collect::<Result<Vec<_>, _>>()?;
    let prepared = PreparedRequest {
        account_id: account.id,
        environment_id: String::new(),
        generation: 0,
        request_id: String::new(),
        deadline_unix_ms: 0,
        method: request.method().to_string(),
        target_url: request.url().to_string(),
        headers,
        preserve_header_casing: false,
        tls_profile,
    };
    runtime_transport::prepare(account, Duration::from_secs(120))
        .await?
        .submit_background(prepared, &body, Duration::from_secs(30), purpose)
        .await
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn purpose_requires_exact_original_method_url_and_query() {
        for purpose in [
            BackgroundPurpose::OAuthRefresh,
            BackgroundPurpose::Usage,
            BackgroundPurpose::TokenTest,
        ] {
            assert_eq!(BackgroundPurpose::parse(purpose.as_str()).unwrap(), purpose);
            let method = if purpose == BackgroundPurpose::Usage {
                "GET"
            } else {
                "POST"
            };
            assert!(purpose.validate(method, &purpose.target()).is_ok());
            assert!(purpose.validate("DELETE", &purpose.target()).is_err());
            assert!(
                purpose
                    .validate(method, &(purpose.target() + "&extra=1"))
                    .is_err()
            );
            assert!(
                purpose
                    .validate(method, "http://169.254.169.254/api/metadata")
                    .is_err()
            );
        }
        assert!(BackgroundPurpose::parse("arbitrary-url").is_err());
    }
}
