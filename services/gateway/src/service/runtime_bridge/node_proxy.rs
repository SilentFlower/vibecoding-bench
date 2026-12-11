//! 执行节点代理的公开桥：私有连接只在服务端转换并投递给受控运行时接口。
use std::collections::{HashMap, HashSet};
use std::slice;
use std::time::Duration;

use axum::Json;
use axum::body::Bytes;
use axum::http::{HeaderMap, Method, StatusCode, header};
use axum::response::{IntoResponse, Response};
use serde::Deserialize;
use serde_json::{Value, json};
use tokio::sync::OwnedMutexGuard;

use crate::error::AppError;
use crate::handler::router::AppState;
use crate::model::proxy::ProxyConnection;
use crate::store::proxy_store::ProxyRecord;

const SELECTION_TIMEOUT: Duration = Duration::from_secs(45);
const NODE_PROXIES_TIMEOUT: Duration = Duration::from_secs(5);
const MAX_JSON_BYTES: usize = 4 * 1024 * 1024;

/// 只接受明确目录选择与原节点代理版本。
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct SelectionInput {
    selection_revision: String,
    proxy_id: Value,
    proxy_revision: Option<String>,
}

/// 节点探测或登记请求的预处理上下文；新增节点选择代理时跨请求持有目录写锁。
pub(super) struct PreparedNodeRequest {
    pub(super) body: Bytes,
    record: Option<ProxyRecord>,
    used_proxy: bool,
    is_host_keys: bool,
    _guard: Option<OwnedMutexGuard<()>>,
}

/// 运行时内部节点代理表的解析快照。
struct NodeProxySnapshot {
    connections: HashMap<i64, Result<Option<ProxyConnection>, ()>>,
    complete: bool,
}

/// 解析唯一执行节点代理路径，拒绝零、前导零、负数及额外路径段。
/// @param path 桥内路径。
/// @return 规范正节点 ID。
pub(super) fn identity(path: &str) -> Option<i64> {
    let raw = path
        .strip_prefix("/api/nodes/")?
        .strip_suffix("/proxy-selection")?;
    let id = raw.parse::<i64>().ok()?;
    (id > 0 && id.to_string() == raw).then_some(id)
}

/// 生成代理未知时的降级公开摘要，不阻塞节点列表加载。
/// @return 仅包含公开字段的未知摘要。
fn unknown_summary() -> Value {
    json!({
        "kind": "unknown",
        "name": "代理待读取",
        "public_url": "",
        "status": "unknown",
        "observation": null
    })
}

/// 按目录记录投影单个代理连接的公开摘要，不泄露任何凭据。
/// @param connection 已解析的私有连接；直连时为 None。
/// @param records 批量查得的目录记录集合。
/// @return 公开摘要 JSON。
fn summary(connection: Option<&ProxyConnection>, records: &[ProxyRecord]) -> Value {
    let Some(connection) = connection else {
        return json!({
            "kind": "direct",
            "name": "直连",
            "public_url": "",
            "status": "unknown",
            "observation": null
        });
    };
    if let Some(record) = records
        .iter()
        .find(|row| row.connection.private_url == connection.private_url)
    {
        return json!({
            "kind": "directory",
            "id": record.id,
            "name": record.name,
            "revision": record.revision,
            "public_url": record.connection.public_url,
            "status": record.status,
            "observation": record.observation,
            "checked_at": record.checked_at,
            "expires_at": record.expires_at
        });
    }
    json!({
        "kind": "custom",
        "name": "自定义线路",
        "public_url": connection.public_url,
        "status": "unknown",
        "observation": null
    })
}

/// 把节点探测或新增请求的目录选择转换为私有连接字段，拒绝浏览器直接传入私有连接。
/// @param body 浏览器提交的 JSON 载荷。
/// @param record 已读取的目录线路记录；直连时为 None。
/// @return 去除目录选择字段并按需注入 `proxy_connection` 的上游载荷。
pub(super) fn translate_node_proxy(
    mut body: Value,
    record: Option<&ProxyRecord>,
) -> Result<Value, AppError> {
    let object = body
        .as_object_mut()
        .ok_or_else(|| AppError::BadRequest("节点配置无效".into()))?;
    // 浏览器严禁直接提交私有代理连接，只能经代理目录按版本解析。
    if object.contains_key("proxy_connection") {
        return Err(AppError::BadRequest("节点代理须通过代理目录选择".into()));
    }
    match record {
        Some(proxy) => {
            if object.get("proxy_id").and_then(Value::as_str) != Some(proxy.id.as_str())
                || object.get("proxy_revision").and_then(Value::as_str)
                    != Some(proxy.revision.as_str())
            {
                return Err(AppError::BadRequest("所选代理已变化，请重新选择".into()));
            }
            object.insert(
                "proxy_connection".into(),
                json!(proxy.connection.private_url),
            );
        }
        None => {
            if object.get("proxy_id").is_some_and(|value| !value.is_null()) {
                return Err(AppError::BadRequest("请选择有效代理或直连".into()));
            }
            if object
                .get("proxy_revision")
                .is_some_and(|value| !value.is_null())
            {
                return Err(AppError::BadRequest("直连选择不接受线路版本".into()));
            }
        }
    }
    object.remove("proxy_id");
    object.remove("proxy_revision");
    Ok(body)
}

/// 预处理 `POST /api/nodes` 与 `POST /api/nodes/host-keys` 的代理字段与锁范围。
/// @param state 应用服务状态。
/// @param is_host_keys 是否为主机公钥探测请求。
/// @param body 浏览器原始请求体。
/// @return 准备好的上游请求上下文。
pub(super) async fn prepare_request(
    state: &AppState,
    is_host_keys: bool,
    body: &Bytes,
) -> Result<PreparedNodeRequest, AppError> {
    let value: Value =
        serde_json::from_slice(body).map_err(|_| AppError::BadRequest("节点配置无效".into()))?;
    let object = value
        .as_object()
        .ok_or_else(|| AppError::BadRequest("节点配置无效".into()))?;
    if object.contains_key("proxy_connection") {
        return Err(AppError::BadRequest("节点代理须通过代理目录选择".into()));
    }
    let proxy_id = match object.get("proxy_id") {
        None | Some(Value::Null) => None,
        Some(Value::String(id)) => Some(id.clone()),
        Some(_) => return Err(AppError::BadRequest("请选择有效代理或直连".into())),
    };
    let mut guard = None;
    let record = if let Some(id) = proxy_id {
        if is_host_keys {
            // 主机公钥探测可能涉及外部网络握手，仅短暂加锁读取版本，不跨探测长占目录写锁。
            let _short_guard = state.proxy_svc.mutations.lock().await;
            Some(state.proxy_svc.store.get(&id).await?)
        } else {
            // 节点登记写锁跨越整个上游请求，确保节点完成代理登记前目录无法删改该线路。
            guard = Some(state.proxy_svc.mutations.clone().lock_owned().await);
            Some(state.proxy_svc.store.get(&id).await?)
        }
    } else {
        None
    };
    let translated = translate_node_proxy(value, record.as_ref())?;
    let used_proxy = record.is_some();
    let encoded = Bytes::from(
        serde_json::to_vec(&translated).map_err(|_| AppError::BadRequest("节点配置无效".into()))?,
    );
    Ok(PreparedNodeRequest {
        body: encoded,
        record,
        used_proxy,
        is_host_keys,
        _guard: guard,
    })
}

/// 映射携带代理的节点探测或登记上游失败状态，禁止透传可能含凭据的原始响应体。
/// @param status 上游 HTTP 状态码。
/// @param is_host_keys 是否为主机公钥探测请求。
/// @return 脱敏后的应用错误。
fn map_node_write_error(status: StatusCode, is_host_keys: bool) -> AppError {
    if status.is_server_error() {
        return AppError::ServiceUnavailable(
            if is_host_keys {
                "主机公钥探测暂不可用，请稍后重试"
            } else {
                "节点登记尚未确认，请刷新节点列表后核对"
            }
            .into(),
        );
    }
    let message = if is_host_keys {
        "主机公钥探测失败，请核对主机地址、端口和所选代理"
    } else {
        "节点登记失败，请核对认证材料、主机身份、所选代理和重复节点"
    };
    if !is_host_keys && status == StatusCode::CONFLICT {
        return AppError::Conflict(message.into());
    }
    AppError::BadRequest(message.into())
}

/// 防御性剥离 JSON 对象中意外出现的 `proxy_connection` 字段。
/// @param value 待清洗的 JSON 值。
/// @return 无。
fn strip_proxy_connection(value: &mut Value) {
    if let Some(object) = value.as_object_mut() {
        object.remove("proxy_connection");
    }
}

/// 为新增节点响应附加公开 `proxy` 摘要并剥离任何私有连接字段。
/// @param value 上游返回的节点 JSON。
/// @param record 本次新增使用的目录记录；直连为 None。
/// @return 仅包含公开代理摘要的响应 JSON。
fn attach_created_node_proxy(
    mut value: Value,
    record: Option<&ProxyRecord>,
) -> Result<Value, AppError> {
    let proxy_summary = match record {
        Some(record) => summary(Some(&record.connection), slice::from_ref(record)),
        None => summary(None, &[]),
    };
    let Some(root) = value.as_object_mut() else {
        return Err(AppError::ServiceUnavailable("节点登记回执格式无效".into()));
    };
    root.remove("proxy_connection");
    if let Some(node) = root.get_mut("node").and_then(Value::as_object_mut) {
        node.remove("proxy_connection");
        let proxy = if node.get("kind").and_then(Value::as_str) == Some("local") {
            Value::Null
        } else {
            proxy_summary
        };
        node.insert("proxy".into(), proxy);
    } else {
        let proxy = if root.get("kind").and_then(Value::as_str) == Some("local") {
            Value::Null
        } else {
            proxy_summary
        };
        root.insert("proxy".into(), proxy);
    }
    Ok(value)
}

/// 收口 `POST /api/nodes` 与 `POST /api/nodes/host-keys` 上游响应并释放持有的目录锁。
/// @param prepared 请求预处理上下文。
/// @param upstream 编排器上游响应。
/// @return 返回浏览器的安全 HTTP 响应。
pub(super) async fn finish_request(
    prepared: PreparedNodeRequest,
    upstream: reqwest::Response,
) -> Result<Response, AppError> {
    let status = upstream.status();
    if !status.is_success() {
        // 携带私有代理时，上游 4xx/5xx 可能回显连接串，必须返回固定脱敏错误。
        if prepared.used_proxy {
            return Err(map_node_write_error(status, prepared.is_host_keys));
        }
        return Ok(super::response(upstream));
    }
    if prepared.is_host_keys {
        if !prepared.used_proxy {
            return Ok(super::response(upstream));
        }
        let mut value = bounded_json(upstream).await?;
        strip_proxy_connection(&mut value);
        return Ok((status, Json(value)).into_response());
    }
    let value = bounded_json(upstream).await?;
    let projected = attach_created_node_proxy(value, prepared.record.as_ref())?;
    Ok((status, Json(projected)).into_response())
}

/// 有界读取节点管理 JSON，禁止透传内部或私有响应正文。
/// @param response 内部上游响应。
/// @return 解析后的 JSON 值。
async fn bounded_json(mut response: reqwest::Response) -> Result<Value, AppError> {
    let mut bytes = Vec::new();
    while let Some(chunk) = response
        .chunk()
        .await
        .map_err(|_| AppError::ServiceUnavailable("节点代理读取中断".into()))?
    {
        if bytes.len() + chunk.len() > MAX_JSON_BYTES {
            return Err(AppError::ServiceUnavailable(
                "节点代理响应超出读取范围".into(),
            ));
        }
        bytes.extend_from_slice(&chunk);
    }
    serde_json::from_slice(&bytes)
        .map_err(|_| AppError::ServiceUnavailable("节点代理响应格式无效".into()))
}

/// 校验节点代理切换载荷并构造内部维护接口载荷。
/// @param input 严格反序列化的浏览器输入。
/// @param record 已读取的目录线路；直连时为 None。
/// @return 内部接口 JSON 载荷。
fn build_selection_payload(
    input: &SelectionInput,
    record: Option<&ProxyRecord>,
) -> Result<Value, AppError> {
    if input.selection_revision.len() != 64
        || !input
            .selection_revision
            .bytes()
            .all(|c| c.is_ascii_hexdigit())
    {
        return Err(AppError::BadRequest("节点代理版本无效，请重新读取".into()));
    }
    let connection = if input.proxy_id.is_null() {
        if input.proxy_revision.is_some() {
            return Err(AppError::BadRequest("直连选择不接受线路版本".into()));
        }
        String::new()
    } else {
        let proxy = record.ok_or_else(|| AppError::BadRequest("代理选择无效".into()))?;
        if input.proxy_id.as_str() != Some(proxy.id.as_str())
            || input.proxy_revision.as_deref() != Some(proxy.revision.as_str())
        {
            return Err(AppError::BadRequest("所选代理已变化，请重新选择".into()));
        }
        proxy.connection.private_url.clone()
    };
    Ok(json!({
        "selection_revision": input.selection_revision,
        "connection": connection,
    }))
}

/// 映射节点代理查询/切换上游错误到公开状态码和脱敏文案。
/// @param upstream_status 上游 HTTP 状态码。
/// @param error 可选的上游错误 JSON。
/// @return 对外状态码与固定错误文案。
fn map_selection_error(
    upstream_status: StatusCode,
    error: Option<&Value>,
) -> (StatusCode, &'static str) {
    let status = match upstream_status {
        StatusCode::NOT_FOUND => StatusCode::NOT_FOUND,
        StatusCode::CONFLICT => StatusCode::CONFLICT,
        _ => StatusCode::SERVICE_UNAVAILABLE,
    };
    let code = error.and_then(|value| value["detail"]["code"].as_str());
    let message = if status == StatusCode::NOT_FOUND {
        "执行节点已不可用"
    } else if status == StatusCode::CONFLICT {
        match code {
            Some("busy") => "节点正在安装、移除或维护，请等待完成后重试",
            Some("changed") => "节点配置或代理已变化，请重新读取后选择",
            Some("unsupported") => "本机节点不支持配置 SSH 代理",
            _ => "节点代理切换未完成，请核对节点状态并重试",
        }
    } else {
        "节点代理配置暂不可读取，请稍后重试"
    };
    (status, message)
}

/// 把上游节点代理快照投影为仅包含公开字段的 JSON。
/// @param state 应用服务状态。
/// @param value 上游返回的快照 JSON。
/// @param id 路径中的节点 ID。
/// @return 脱敏后的节点代理快照。
async fn public_snapshot(state: &AppState, value: Value, id: i64) -> Result<Value, AppError> {
    if value["node_id"].as_i64() != Some(id) {
        return Err(AppError::ServiceUnavailable(
            "节点代理身份不一致，请重新读取".into(),
        ));
    }
    let revision = value["selection_revision"]
        .as_str()
        .filter(|s| s.len() == 64 && s.bytes().all(|c| c.is_ascii_hexdigit()))
        .ok_or_else(|| AppError::ServiceUnavailable("节点代理版本暂不可读取".into()))?;
    let raw = value["connection"]
        .as_str()
        .ok_or_else(|| AppError::ServiceUnavailable("节点代理配置暂不可读取".into()))?;
    let connection = if raw.is_empty() {
        None
    } else {
        Some(ProxyConnection::parse(raw)?)
    };
    let records = state
        .proxy_svc
        .store
        .matching(
            &connection
                .iter()
                .map(|c| c.private_url.clone())
                .collect::<Vec<_>>(),
        )
        .await?;
    Ok(json!({
        "node_id": id,
        "name": value["name"],
        "selection_revision": revision,
        "current": summary(connection.as_ref(), &records),
    }))
}

/// 处理 `GET/PUT /api/nodes/{id}/proxy-selection`，`PUT` 期间持有目录写锁防并发删改。
/// @param state 应用服务状态。
/// @param id 规范正整数节点 ID。
/// @param method HTTP 方法（仅 GET/PUT）。
/// @param body 浏览器请求体。
/// @param headers 原管理会话请求头。
/// @return 仅包含公开字段的节点代理快照响应。
pub(super) async fn selection(
    state: AppState,
    id: i64,
    method: Method,
    body: Bytes,
    headers: HeaderMap,
) -> Result<Response, AppError> {
    if !matches!(method, Method::GET | Method::PUT) {
        return Err(AppError::NotFound);
    }
    let _guard = if method == Method::PUT {
        Some(state.proxy_svc.mutations.clone().lock_owned().await)
    } else {
        None
    };
    let payload = if method == Method::PUT {
        let input: SelectionInput = serde_json::from_slice(&body)
            .map_err(|_| AppError::BadRequest("请选择有效代理并重新读取节点版本".into()))?;
        if input.selection_revision.len() != 64
            || !input
                .selection_revision
                .bytes()
                .all(|c| c.is_ascii_hexdigit())
        {
            return Err(AppError::BadRequest("节点代理版本无效，请重新读取".into()));
        }
        let record = if input.proxy_id.is_null() {
            None
        } else {
            let proxy_id = input
                .proxy_id
                .as_str()
                .ok_or_else(|| AppError::BadRequest("代理选择无效".into()))?;
            Some(state.proxy_svc.store.get(proxy_id).await?)
        };
        Some(build_selection_payload(&input, record.as_ref())?)
    } else {
        None
    };
    let (base, token, client) = super::config()?;
    let mut request = client
        .request(method, format!("{base}/api/nodes/{id}/proxy-selection"))
        .bearer_auth(token)
        .header(header::COOKIE, super::cookie(&headers))
        .timeout(SELECTION_TIMEOUT);
    if let Some(payload) = payload {
        request = request.json(&payload);
    }
    let response = request.send().await.map_err(|_| {
        AppError::ServiceUnavailable("节点代理切换结果待核对，请重新读取当前配置".into())
    })?;
    if !response.status().is_success() {
        let upstream_status = response.status();
        let error = bounded_json(response).await.ok();
        let (status, message) = map_selection_error(upstream_status, error.as_ref());
        return Ok((status, Json(json!({ "error": message }))).into_response());
    }
    Ok(Json(public_snapshot(&state, bounded_json(response).await?, id).await?).into_response())
}

/// 解析 `/internal/v3/node-proxies` 的返回结构。
/// @param value 内部接口 JSON。
/// @return 节点代理连接映射及完整性标记；结构非法时返回 None。
fn parse_node_proxies(value: &Value) -> Option<NodeProxySnapshot> {
    let items = value.get("items")?.as_array()?;
    let mut complete = value
        .get("complete")
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let mut connections = HashMap::with_capacity(items.len());
    for item in items {
        let Some(node_id) = item
            .get("node_id")
            .and_then(Value::as_i64)
            .filter(|id| *id > 0)
        else {
            complete = false;
            continue;
        };
        let parsed = match item.get("connection") {
            None | Some(Value::Null) => Ok(None),
            Some(Value::String(raw)) if raw.is_empty() => Ok(None),
            Some(Value::String(raw)) => ProxyConnection::parse(raw).map(Some).map_err(|_| ()),
            Some(_) => Err(()),
        };
        connections.insert(node_id, parsed);
    }
    Some(NodeProxySnapshot {
        connections,
        complete,
    })
}

/// 短超时读取编排器内部节点代理列表，任何失败均返回 None 以触发降级。
/// @return 解析后的节点代理快照。
async fn fetch_node_proxies() -> Option<NodeProxySnapshot> {
    let (base, token, client) = super::config().ok()?;
    let response = client
        .get(format!("{base}/internal/v3/node-proxies"))
        .bearer_auth(token)
        .timeout(NODE_PROXIES_TIMEOUT)
        .send()
        .await
        .ok()?;
    if !response.status().is_success() {
        return None;
    }
    let value = bounded_json(response).await.ok()?;
    parse_node_proxies(&value)
}

/// 把节点代理快照与目录记录批量投影到节点列表 `items` 中，并剥离意外出现的 `proxy_connection`。
/// @param values `GET /api/nodes` 的上游 JSON。
/// @param snapshot 可选的内部节点代理快照。
/// @param records 可选的批量目录查询结果。
/// @return 注入公开 `proxy` 字段后的列表 JSON。
fn project_nodes(
    mut values: Value,
    snapshot: Option<&NodeProxySnapshot>,
    records: Option<&[ProxyRecord]>,
) -> Result<Value, AppError> {
    let rows = values
        .get_mut("items")
        .and_then(Value::as_array_mut)
        .ok_or_else(|| AppError::ServiceUnavailable("执行节点列表格式无效".into()))?;
    for row in rows.iter_mut() {
        strip_proxy_connection(row);
        match row["kind"].as_str() {
            Some("local") => {
                row["proxy"] = Value::Null;
            }
            Some("ssh") => {
                let node_id = row["id"]
                    .as_i64()
                    .or_else(|| row["node_id"].as_i64())
                    .filter(|id| *id > 0);
                let resolved = match (node_id, snapshot) {
                    (Some(id), Some(snapshot)) => match snapshot.connections.get(&id) {
                        Some(Ok(connection)) => Some(connection.as_ref()),
                        Some(Err(())) => None,
                        None if snapshot.complete => Some(None),
                        None => None,
                    },
                    _ => None,
                };
                row["proxy"] = match (resolved, records) {
                    (Some(connection), Some(records)) => summary(connection, records),
                    _ => unknown_summary(),
                };
            }
            _ => {}
        }
    }
    Ok(values)
}

/// 批量投影节点列表的公开代理摘要，内部读取或目录查询失败时降级为未知而不阻塞列表。
/// @param state 应用服务状态。
/// @param upstream `GET /api/nodes` 的上游响应。
/// @return 注入公开 `proxy` 字段后的浏览器响应。
pub(super) async fn nodes(
    state: &AppState,
    upstream: reqwest::Response,
) -> Result<Response, AppError> {
    if !upstream.status().is_success() {
        return Ok(super::response(upstream));
    }
    let values = bounded_json(upstream).await?;
    let has_ssh = values
        .get("items")
        .and_then(Value::as_array)
        .is_some_and(|rows| rows.iter().any(|row| row["kind"].as_str() == Some("ssh")));
    if !has_ssh {
        let projected = project_nodes(values, None, Some(&[]))?;
        return Ok(Json(projected).into_response());
    }
    let snapshot = fetch_node_proxies().await;
    let records = if let Some(snapshot) = snapshot.as_ref() {
        let unique = snapshot
            .connections
            .values()
            .filter_map(|item| item.as_ref().ok().and_then(|conn| conn.as_ref()))
            .map(|conn| conn.private_url.clone())
            .collect::<HashSet<_>>()
            .into_iter()
            .collect::<Vec<_>>();
        state.proxy_svc.store.matching(&unique).await.ok()
    } else {
        None
    };
    let projected = project_nodes(values, snapshot.as_ref(), records.as_deref())?;
    Ok(Json(projected).into_response())
}

#[cfg(test)]
mod tests {
    use super::{
        SelectionInput, attach_created_node_proxy, build_selection_payload, identity,
        map_node_write_error, map_selection_error, parse_node_proxies, project_nodes, summary,
        translate_node_proxy,
    };
    use crate::error::AppError;
    use crate::model::proxy::ProxyConnection;
    use crate::store::proxy_store::ProxyRecord;
    use axum::http::StatusCode;
    use serde_json::{Value, json};

    fn sample_record() -> ProxyRecord {
        ProxyRecord {
            id: "route-1".into(),
            name: "东京线路".into(),
            connection: ProxyConnection::parse(
                "socks5://synthetic-user:synthetic-secret@proxy.invalid:1080",
            )
            .unwrap(),
            expires_at: None,
            revision: "revision-1".into(),
            observation: None,
            checked_at: None,
            status: "ready".into(),
            created_at: "2026-12-01T00:00:00Z".into(),
            updated_at: "2026-12-01T00:00:00Z".into(),
        }
    }

    #[test]
    fn node_proxy_path_and_selection_payload_are_strict() {
        assert_eq!(identity("/api/nodes/2/proxy-selection"), Some(2));
        for path in [
            "/api/nodes/0/proxy-selection",
            "/api/nodes/01/proxy-selection",
            "/api/nodes/-1/proxy-selection",
            "/api/nodes/+1/proxy-selection",
            "/api/nodes/1/extra/proxy-selection",
            "/api/accounts/2/proxy-selection",
        ] {
            assert_eq!(identity(path), None, "{path}");
        }
        let revision = "a".repeat(64);
        for invalid in [
            json!({"selection_revision": revision}),
            json!({"proxy_id": null}),
            json!({"selection_revision": revision, "proxy_id": null, "connection": "private"}),
        ] {
            assert!(serde_json::from_value::<SelectionInput>(invalid).is_err());
        }
        let direct: SelectionInput =
            serde_json::from_value(json!({"selection_revision": revision, "proxy_id": null}))
                .unwrap();
        assert_eq!(
            build_selection_payload(&direct, None).unwrap(),
            json!({"selection_revision": revision, "connection": ""})
        );
        let direct_with_rev: SelectionInput = serde_json::from_value(json!({
            "selection_revision": revision,
            "proxy_id": null,
            "proxy_revision": "revision-1"
        }))
        .unwrap();
        assert!(matches!(
            build_selection_payload(&direct_with_rev, None),
            Err(AppError::BadRequest(msg)) if msg == "直连选择不接受线路版本"
        ));
        let record = sample_record();
        let selected: SelectionInput = serde_json::from_value(json!({
            "selection_revision": revision,
            "proxy_id": "route-1",
            "proxy_revision": "revision-1"
        }))
        .unwrap();
        assert_eq!(
            build_selection_payload(&selected, Some(&record)).unwrap(),
            json!({
                "selection_revision": revision,
                "connection": record.connection.private_url
            })
        );
        let stale: SelectionInput = serde_json::from_value(json!({
            "selection_revision": revision,
            "proxy_id": "route-1",
            "proxy_revision": "stale"
        }))
        .unwrap();
        assert!(build_selection_payload(&stale, Some(&record)).is_err());
    }

    #[test]
    fn translate_node_proxy_rejects_raw_connection_and_validates_revisions() {
        let record = sample_record();
        let translated = translate_node_proxy(
            json!({
                "name": "worker-2",
                "host": "10.0.0.2",
                "proxy_id": "route-1",
                "proxy_revision": "revision-1"
            }),
            Some(&record),
        )
        .unwrap();
        assert_eq!(
            translated["proxy_connection"],
            record.connection.private_url
        );
        assert!(translated.get("proxy_id").is_none());
        assert!(translated.get("proxy_revision").is_none());

        assert!(matches!(
            translate_node_proxy(
                json!({"host": "10.0.0.2", "proxy_connection": "http://u:p@h:80"}),
                None
            ),
            Err(AppError::BadRequest(msg)) if msg == "节点代理须通过代理目录选择"
        ));
        assert!(matches!(
            translate_node_proxy(
                json!({
                    "host": "10.0.0.2",
                    "proxy_id": "route-1",
                    "proxy_revision": "revision-1",
                    "proxy_connection": ""
                }),
                Some(&record)
            ),
            Err(AppError::BadRequest(msg)) if msg == "节点代理须通过代理目录选择"
        ));
        assert!(matches!(
            translate_node_proxy(
                json!({"host": "10.0.0.2", "proxy_id": null, "proxy_revision": "revision-1"}),
                None
            ),
            Err(AppError::BadRequest(msg)) if msg == "直连选择不接受线路版本"
        ));
        assert!(matches!(
            translate_node_proxy(
                json!({"host": "10.0.0.2", "proxy_revision": "revision-1"}),
                None
            ),
            Err(AppError::BadRequest(msg)) if msg == "直连选择不接受线路版本"
        ));
        assert!(
            translate_node_proxy(
                json!({"host": "10.0.0.2", "proxy_id": "route-1", "proxy_revision": "stale"}),
                Some(&record)
            )
            .is_err()
        );
        assert_eq!(
            translate_node_proxy(
                json!({"host": "10.0.0.2", "proxy_id": null, "proxy_revision": null}),
                None
            )
            .unwrap(),
            json!({"host": "10.0.0.2"})
        );
    }

    #[test]
    fn summaries_and_node_projections_hide_credentials_and_degrade_safely() {
        let record = sample_record();
        let records = [record.clone()];
        let dir_summary = summary(Some(&record.connection), &records);
        assert_eq!(dir_summary["kind"], "directory");
        assert_eq!(dir_summary["public_url"], "socks5://proxy.invalid:1080");
        assert!(!dir_summary.to_string().contains("synthetic"));
        assert_eq!(dir_summary["password"], Value::Null);

        let custom_conn =
            ProxyConnection::parse("http://other-user:other-secret@custom.invalid:8080").unwrap();
        let custom_summary = summary(Some(&custom_conn), &records);
        assert_eq!(custom_summary["kind"], "custom");
        assert_eq!(custom_summary["public_url"], "http://custom.invalid:8080");
        assert!(!custom_summary.to_string().contains("other-secret"));

        let created = attach_created_node_proxy(
            json!({"id": 2, "kind": "ssh", "name": "worker-2", "proxy_connection": record.connection.private_url}),
            Some(&record),
        )
        .unwrap();
        assert!(created.get("proxy_connection").is_none());
        assert_eq!(created["proxy"]["kind"], "directory");
        assert!(!created.to_string().contains("synthetic"));

        let created_direct =
            attach_created_node_proxy(json!({"id": 3, "kind": "ssh", "name": "worker-3"}), None)
                .unwrap();
        assert_eq!(created_direct["proxy"]["kind"], "direct");

        let snapshot = parse_node_proxies(&json!({
            "items": [
                {"node_id": 2, "connection": record.connection.private_url},
                {"node_id": 3, "connection": ""},
                {"node_id": 4, "connection": custom_conn.private_url}
            ],
            "complete": true
        }))
        .unwrap();
        let list = json!({
            "items": [
                {"id": 1, "kind": "local", "name": "本机", "proxy_connection": "leaked"},
                {"id": 2, "kind": "ssh", "name": "n2", "proxy_connection": "leaked"},
                {"id": 3, "kind": "ssh", "name": "n3"},
                {"id": 4, "kind": "ssh", "name": "n4"}
            ]
        });
        let projected = project_nodes(list.clone(), Some(&snapshot), Some(&records)).unwrap();
        assert!(!projected.to_string().contains("synthetic"));
        assert!(!projected.to_string().contains("other-secret"));
        assert!(!projected.to_string().contains("leaked"));
        assert_eq!(projected["items"][0]["proxy"], Value::Null);
        assert_eq!(projected["items"][1]["proxy"]["kind"], "directory");
        assert_eq!(projected["items"][2]["proxy"]["kind"], "direct");
        assert_eq!(projected["items"][3]["proxy"]["kind"], "custom");

        let partial_snapshot = parse_node_proxies(&json!({
            "items": [
                {"node_id": 2, "connection": record.connection.private_url}
            ],
            "complete": false
        }))
        .unwrap();
        let partial = project_nodes(list.clone(), Some(&partial_snapshot), Some(&records)).unwrap();
        assert_eq!(partial["items"][1]["proxy"]["kind"], "directory");
        assert_eq!(partial["items"][2]["proxy"]["kind"], "unknown");

        let degraded = project_nodes(list, None, None).unwrap();
        assert_eq!(degraded["items"][0]["proxy"], Value::Null);
        assert_eq!(degraded["items"][1]["proxy"]["kind"], "unknown");
        assert_eq!(degraded["items"][1]["proxy"]["name"], "代理待读取");
        assert!(!degraded.to_string().contains("leaked"));
    }

    #[test]
    fn error_mappings_are_sanitized_and_distinct() {
        assert_eq!(
            map_selection_error(StatusCode::NOT_FOUND, None),
            (StatusCode::NOT_FOUND, "执行节点已不可用")
        );
        assert_eq!(
            map_selection_error(
                StatusCode::CONFLICT,
                Some(&json!({"detail": {"code": "busy"}}))
            ),
            (
                StatusCode::CONFLICT,
                "节点正在安装、移除或维护，请等待完成后重试"
            )
        );
        assert_eq!(
            map_selection_error(
                StatusCode::CONFLICT,
                Some(&json!({"detail": {"code": "changed"}}))
            ),
            (
                StatusCode::CONFLICT,
                "节点配置或代理已变化，请重新读取后选择"
            )
        );
        assert_eq!(
            map_selection_error(
                StatusCode::CONFLICT,
                Some(&json!({"detail": {"code": "unsupported"}}))
            ),
            (StatusCode::CONFLICT, "本机节点不支持配置 SSH 代理")
        );
        assert_eq!(
            map_selection_error(StatusCode::CONFLICT, None),
            (
                StatusCode::CONFLICT,
                "节点代理切换未完成，请核对节点状态并重试"
            )
        );
        assert_eq!(
            map_selection_error(StatusCode::INTERNAL_SERVER_ERROR, None).0,
            StatusCode::SERVICE_UNAVAILABLE
        );
        assert!(matches!(
            map_node_write_error(StatusCode::UNPROCESSABLE_ENTITY, true),
            AppError::BadRequest(msg) if msg == "主机公钥探测失败，请核对主机地址、端口和所选代理"
        ));
        assert!(matches!(
            map_node_write_error(StatusCode::BAD_REQUEST, false),
            AppError::BadRequest(msg) if msg == "节点登记失败，请核对认证材料、主机身份、所选代理和重复节点"
        ));
        assert!(matches!(
            map_node_write_error(StatusCode::BAD_GATEWAY, false),
            AppError::ServiceUnavailable(_)
        ));
    }
}
