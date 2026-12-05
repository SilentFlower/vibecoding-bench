//! 账号发送器在首次提交时确定工作区，续轮从私有卷读取同一绑定。

use std::fs::{self, DirBuilder, File, OpenOptions};
use std::io::{self, BufReader, Write};
use std::os::unix::fs::{DirBuilderExt, OpenOptionsExt};
use std::path::Path;

use serde::{Deserialize, Deserializer, Serialize};
use serde_json::{Map, Value, json};
use sha2::{Digest, Sha256};
use uuid::Uuid;

use super::{Identity, submission_log};
use crate::error::AppError;
use crate::service::runtime_transport::tui_session_uuid;

/// 首次提交前的目录线索。取消预留时随连接释放。
pub(super) struct Candidate {
    client_path: Option<String>,
    new_turn: bool,
    branch: Option<String>,
    pool_mutable: bool,
}

/// 身份与目录保存在账号私有文件中，原生会话号由服务端创建。
#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Binding {
    session_key: String,
    client_path: Option<String>,
    native_session_id: String,
}

/// 上游 ID 单独保存，原工作区记录继续兼容旧发送器的严格解析。
#[derive(Deserialize, Serialize)]
struct PoolBinding {
    version: u32,
    native_session_id: String,
    upstream_session_id: Option<String>,
    #[serde(default, deserialize_with = "deserialize_pool_history_ids")]
    history_session_ids: Vec<Value>,
    #[serde(flatten)]
    extensions: Map<String, Value>,
}

fn deserialize_pool_history_ids<'de, D>(deserializer: D) -> Result<Vec<Value>, D::Error>
where
    D: Deserializer<'de>,
{
    // 旧历史列表只用来查找档案。当前目录与运行身份按各自字段核对。
    Ok(match Value::deserialize(deserializer)? {
        Value::Array(ids) => ids,
        _ => Vec::new(),
    })
}

fn pool_binding(
    base: &Path,
    binding: &Binding,
    new_turn: bool,
    target: Option<&str>,
) -> Result<Option<String>, AppError> {
    let path = base.join(format!("{}.pool.json", binding.session_key));
    let mut record = match OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(&path)
    {
        Ok(file) => {
            submission_log::private_file(&file).map_err(|_| super::unavailable())?;
            let record: PoolBinding =
                serde_json::from_reader(BufReader::new(file)).map_err(|_| super::unavailable())?;
            if record.version != 1
                || !record
                    .native_session_id
                    .eq_ignore_ascii_case(&binding.native_session_id)
                || record
                    .upstream_session_id
                    .as_deref()
                    .is_some_and(|id| !tui_session_uuid(id))
            {
                return Err(super::unavailable());
            }
            record
        }
        Err(error) if error.kind() == io::ErrorKind::NotFound => {
            if target.is_none() {
                return Ok(None);
            }
            PoolBinding {
                version: 1,
                native_session_id: binding.native_session_id.clone(),
                upstream_session_id: None,
                history_session_ids: vec![json!(binding.native_session_id)],
                extensions: Map::new(),
            }
        }
        Err(_) => return Err(super::unavailable()),
    };
    if !new_turn {
        if target.is_some_and(|target| {
            !record
                .upstream_session_id
                .as_deref()
                .is_some_and(|id| id.eq_ignore_ascii_case(target))
        }) {
            return Err(AppError::ServiceUnavailable(
                "V2 上游绑定与原进程不符".into(),
            ));
        }
        return Ok(record.upstream_session_id);
    }
    if target.is_some_and(|id| !tui_session_uuid(id)) {
        return Err(super::invalid_identity());
    }
    // 相同 UUID 的写法差异不改变已落盘的运行 ID，保证旧历史文件仍按原名称恢复。
    let next = target.map(|id| {
        record
            .upstream_session_id
            .as_deref()
            .filter(|old| old.eq_ignore_ascii_case(id))
            .unwrap_or(id)
            .to_owned()
    });
    // 变更当前身份之前保存已核对的旧 ID，旧条目缺失时仍能查验其私有归档。
    for id in record.upstream_session_id.iter().chain(next.iter()) {
        if !record
            .history_session_ids
            .iter()
            .filter_map(Value::as_str)
            .any(|old| old.eq_ignore_ascii_case(id))
        {
            record.history_session_ids.push(json!(id));
        }
    }
    record.upstream_session_id = next;
    let pending = base.join(".pool-binding.pending");
    match fs::remove_file(&pending) {
        Ok(()) => (),
        Err(error) if error.kind() == io::ErrorKind::NotFound => (),
        Err(_) => return Err(super::unavailable()),
    }
    let mut file = OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(&pending)
        .map_err(|_| super::unavailable())?;
    file.write_all(&serde_json::to_vec(&record).map_err(|_| super::unavailable())?)
        .and_then(|_| file.sync_all())
        .map_err(|_| super::unavailable())?;
    fs::rename(&pending, &path)
        .and_then(|_| File::open(base)?.sync_all())
        .map_err(|_| super::unavailable())?;
    Ok(record.upstream_session_id)
}

fn absolute_client_path(text: &str) -> bool {
    let b = text.as_bytes();
    let drive =
        b.len() >= 3 && b[0].is_ascii_alphabetic() && b[1] == b':' && matches!(b[2], b'/' | b'\\');
    let unc = text
        .strip_prefix(r"\\")
        .and_then(|tail| tail.split_once('\\'))
        .is_some_and(|(server, rest)| {
            !matches!(server, "" | "?" | ".")
                && rest
                    .split('\\')
                    .next()
                    .is_some_and(|share| !share.is_empty())
        });
    (text.starts_with('/') || drive || unc) && !text.chars().any(char::is_control)
}

// 只接受有边界的环境声明。路径说明工具执行地，绝不用于查找或挂载宿主目录。
fn declared(text: &str, in_user: bool) -> Option<&str> {
    let text = text.trim();
    let reminder = text
        .strip_prefix("<system-reminder>")
        .and_then(|v| v.strip_suffix("</system-reminder>"));
    let context = text
        .strip_prefix("<environment_context>")
        .and_then(|v| v.strip_suffix("</environment_context>"));
    if let Some(context) = context.or_else(|| (!in_user).then_some(text)) {
        let mut declarations = context.match_indices("<cwd>");
        if let Some((i, tag)) = declarations.next() {
            let (dir, tail) = context[i + tag.len()..].split_once("</cwd>")?;
            if !context[..i].rsplit('\n').next()?.trim().is_empty()
                || !tail.split('\n').next()?.trim().is_empty()
            {
                return None;
            }
            let dir = dir.trim();
            return (declarations.next().is_none() && absolute_client_path(dir)).then_some(dir);
        }
    }
    let mut lines = reminder
        .or_else(|| (!in_user).then_some(text))?
        .trim()
        .lines();
    if lines.next()?.trim() != "# Environment" {
        return None;
    }
    let mut paths = lines.filter_map(|line| {
        line.trim()
            .strip_prefix("- ")
            .unwrap_or(line.trim())
            .strip_prefix("Primary working directory:")
            .map(str::trim)
    });
    let path = paths.next()?;
    (absolute_client_path(path) && paths.next().is_none()).then_some(path)
}

fn from_content(content: &Value, in_user: bool) -> Option<&str> {
    if let Some(text) = content.as_str() {
        return declared(text, in_user);
    }
    content.as_array()?.iter().find_map(|block| {
        (block["type"] == "text")
            .then(|| block["text"].as_str())
            .flatten()
            .and_then(|s| declared(s, in_user))
    })
}

fn initial_path(body: &Value) -> Option<&str> {
    if let Some(dir) = from_content(&body["system"], false) {
        return Some(dir);
    }
    let mut first_user_seen = false;
    for msg in body["messages"].as_array()? {
        match msg["role"].as_str() {
            Some("system") => {
                if let Some(dir) = from_content(&msg["content"], false) {
                    return Some(dir);
                }
            }
            Some("user") if !first_user_seen => {
                first_user_seen = true;
                if let Some(dir) = from_content(&msg["content"], true) {
                    return Some(dir);
                }
            }
            _ => break,
        }
    }
    None
}

fn scoped_key(fields: impl Serialize) -> String {
    hex::encode(Sha256::digest(
        serde_json::to_vec(&fields).expect("仅编码身份元组"),
    ))
}

fn create_private(path: &Path) -> io::Result<File> {
    match DirBuilder::new().mode(0o700).create(path) {
        Ok(()) => File::open(path.parent().expect("账号卷子目录"))?.sync_all()?,
        Err(e) if e.kind() == io::ErrorKind::AlreadyExists => (),
        Err(e) => return Err(e),
    }
    submission_log::directory(path)
}

impl Candidate {
    /// 标记已确认冷启动可更新上游绑定。@param mutable 是否创建新的原生 actor。@return 当前目录候选。
    pub(super) fn with_pool_admission(mut self, mutable: bool) -> Self {
        self.pool_mutable = mutable;
        self
    }
    /// 仅解析投递到支持工作区的事件源的 Messages 正文。
    /// @param body 已冻结的入站正文。@param new_turn 是否允许首次创建。
    /// @param branch 由已绑定源生成的子会话 UUID。@return 准备阶段的目录线索。
    pub(super) fn from_request(
        body: &[u8],
        new_turn: bool,
        branch: Option<String>,
    ) -> Result<Self, AppError> {
        if !new_turn || branch.is_some() {
            // 恢复只接受已有绑定。忽略本轮正文里的目录更新，也免去解析整段工具历史。
            return Ok(Self {
                client_path: None,
                new_turn,
                branch,
                pool_mutable: new_turn,
            });
        }
        let parsed: Value = serde_json::from_slice(body).map_err(|_| super::invalid_identity())?;
        Ok(Self {
            client_path: initial_path(&parsed).map(str::to_owned),
            new_turn,
            branch,
            pool_mutable: new_turn,
        })
    }

    /// 原子绑定或读取已有会话。跨进程争用时采用已落盘的首轮目录。
    /// @param root 账号私有卷。@param identity 已校验的账号、主体与会话。@return 交给源的启动资料位置及原生会话号。
    #[cfg(test)]
    pub(super) fn bind(self, root: &Path, identity: &Identity) -> Result<Value, AppError> {
        self.bind_upstream(root, identity, None)
    }

    /// 将运行 ID 与独立存储目录绑定。@param root 账号卷。@param identity 已鉴权身份。
    /// @param upstream 本轮选定的池 ID。@return 从实际持久绑定读回的启动资料。
    pub(super) fn bind_upstream(
        self,
        root: &Path,
        identity: &Identity,
        upstream: Option<&str>,
    ) -> Result<Value, AppError> {
        let unavailable = |_| AppError::ServiceUnavailable("V2 工作区绑定存储不可用".into());
        let missing = || {
            if identity.continuation_only {
                // 原工具组已通过准备校验。绑定暂缺发生在 Unix send 之前，交由网关归还认领。
                AppError::ServiceUnavailable("V2 原会话工作区绑定暂不可用".into())
            } else {
                AppError::BadRequest("V2 原会话缺少可核对的工作区绑定".into())
            }
        };
        submission_log::directory(root).map_err(unavailable)?;
        // 已发布的绑定只在首次创建时原子写入。续轮读取不应等待不相关的提交或取消写入账本。
        let _lock = (self.new_turn || self.pool_mutable)
            .then(|| submission_log::lock(root))
            .transpose()
            .map_err(unavailable)?;
        let scope = (
            identity.account_id,
            &identity.environment_id,
            identity.principal_id,
        );
        // 分支目录由已核验的源 UUID 决定，保持与父会话及兄弟的 HOME、工作区隔离。
        let session = self.branch.as_deref().unwrap_or(&identity.session_id);
        let session_key = scoped_key((scope, session));
        let base = root.join("tui-workspaces");
        let directory = if self.new_turn {
            create_private(&base).map_err(unavailable)?
        } else {
            submission_log::directory(&base).map_err(|error| {
                if error.kind() == io::ErrorKind::NotFound {
                    missing()
                } else {
                    unavailable(error)
                }
            })?
        };
        let path = base.join(format!("{session_key}.json"));
        let file = OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
            .open(&path);
        let (binding, create) = match file {
            Ok(f) => {
                submission_log::private_file(&f).map_err(unavailable)?;
                let b: Binding =
                    serde_json::from_reader(BufReader::new(f)).map_err(|_| super::unavailable())?;
                if b.session_key != session_key
                    || !Uuid::parse_str(&b.native_session_id).is_ok_and(|id| {
                        id.get_version_num() == 4 && id.to_string() == b.native_session_id
                    })
                {
                    return Err(super::unavailable());
                }
                (b, false)
            }
            Err(e) if e.kind() == io::ErrorKind::NotFound && self.new_turn => (
                Binding {
                    session_key,
                    native_session_id: Uuid::new_v4().to_string(),
                    client_path: self.client_path,
                },
                true,
            ),
            Err(e) if e.kind() == io::ErrorKind::NotFound => {
                return Err(missing());
            }
            Err(e) => return Err(unavailable(e)),
        };
        // 未声明项目时按会话分配。不同主体即使传入同一路径也只会获得各自的运行目录。
        let project = match &binding.client_path {
            Some(client) => scoped_key((scope, "project", client)),
            None => scoped_key((scope, "session", session)),
        };
        let cwd = base.join(project);
        if create {
            create_private(&cwd).map_err(unavailable)?;
            // 与提交账本共用账号文件锁。崩溃时下次持锁者可覆盖尚未发布的临时文件。
            let pending = base.join(".binding.pending");
            match fs::remove_file(&pending) {
                Ok(()) => (),
                Err(e) if e.kind() == io::ErrorKind::NotFound => (),
                Err(e) => return Err(unavailable(e)),
            }
            let mut f = OpenOptions::new()
                .write(true)
                .create_new(true)
                .mode(0o600)
                .open(&pending)
                .map_err(unavailable)?;
            let bytes = serde_json::to_vec(&binding).map_err(|_| super::unavailable())?;
            f.write_all(&bytes)
                .and_then(|_| f.sync_all())
                .map_err(unavailable)?;
            fs::rename(&pending, &path)
                .and_then(|_| directory.sync_all())
                .map_err(unavailable)?;
        } else {
            submission_log::directory(&cwd).map_err(unavailable)?;
        }
        // 原文可能超过控制帧预算。源可从私有绑定文件读取完整目录，控制通道只传固定长度字段。
        let upstream = pool_binding(&base, &binding, self.pool_mutable, upstream)?;
        let mut launch = json!({"version":1, "work_dir":cwd, "binding_file":path, "native_session_id":binding.native_session_id});
        if let Some(id) = upstream {
            launch["upstream_session_id"] = json!(id);
        }
        Ok(launch)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::env::temp_dir;
    use std::sync::{Arc, Barrier};

    /// 坏旧条目兼容当前绑定，解绑后保留已核验的恢复来源。@return 无。
    #[test]
    fn pool_binding_accepts_bad_old_history_and_keeps_current_recovery_source() {
        let root = temp_dir().join(format!("pooled-old-history-{}", Uuid::new_v4()));
        DirBuilder::new().mode(0o700).create(&root).unwrap();
        let who = turn(1, &Uuid::new_v4().to_string());
        let target = "AB12CD34-EF56-4789-8ABC-0123DEF45678";
        let lower = target.to_ascii_lowercase();
        let bind = |id| {
            Candidate::from_request(b"{}", true, None)
                .unwrap()
                .bind_upstream(&root, &who, id)
        };
        let original = bind(Some(target)).unwrap();
        let side =
            Path::new(original["binding_file"].as_str().unwrap()).with_extension("pool.json");
        let mut record: Value = serde_json::from_slice(&fs::read(&side).unwrap()).unwrap();
        let bad = json!([null, 17, {"old":true}, "旧的坏条目"]);
        record["history_session_ids"] = bad.clone();
        fs::write(&side, serde_json::to_vec(&record).unwrap()).unwrap();
        assert_eq!(bind(Some(&lower)).unwrap(), original);
        let cleared = bind(None).unwrap();
        assert!(cleared.get("upstream_session_id").is_none());
        let mut saved: Value = serde_json::from_slice(&fs::read(&side).unwrap()).unwrap();
        assert!(saved["upstream_session_id"].is_null());
        assert_eq!(
            &saved["history_session_ids"].as_array().unwrap()[..4],
            bad.as_array().unwrap().as_slice()
        );
        assert_eq!(
            saved["history_session_ids"]
                .as_array()
                .unwrap()
                .last()
                .unwrap(),
            target
        );
        saved["history_session_ids"] = bad.clone();
        fs::write(&side, serde_json::to_vec(&saved).unwrap()).unwrap();
        assert_eq!(bind(None).unwrap(), cleared);
        let saved: Value = serde_json::from_slice(&fs::read(&side).unwrap()).unwrap();
        assert_eq!(saved["history_session_ids"], bad);
        for history in [Some(Value::Null), Some(json!({"old": true})), None] {
            let mut damaged = saved.clone();
            damaged["upstream_session_id"] = json!(target);
            if let Some(history) = history {
                damaged["history_session_ids"] = history;
            } else {
                damaged
                    .as_object_mut()
                    .unwrap()
                    .remove("history_session_ids");
            }
            fs::write(&side, serde_json::to_vec(&damaged).unwrap()).unwrap();
            let continued = Candidate::from_request(b"{}", false, None)
                .unwrap()
                .bind_upstream(&root, &who, Some(&lower))
                .unwrap();
            assert_eq!(continued, original);
            assert_eq!(bind(None).unwrap(), cleared);
            let normalized: Value = serde_json::from_slice(&fs::read(&side).unwrap()).unwrap();
            assert_eq!(normalized["history_session_ids"], json!([target]));
        }
        fs::remove_dir_all(root).unwrap();
    }

    /// 大写旧绑定及扩展字段继续可读，同值大小写续轮保留原运行 ID。@return 无。
    #[test]
    fn pooled_binding_accepts_uuid_case_and_preserves_extensions() {
        let root = std::env::temp_dir().join(format!("pooled-case-{}", Uuid::new_v4()));
        DirBuilder::new().mode(0o700).create(&root).unwrap();
        let who = turn(1, &Uuid::new_v4().to_string());
        let target = "AB12CD34-EF56-4789-8ABC-0123DEF45678";
        let bind = |new, id: &str| {
            Candidate::from_request(br#"{"messages":[]}"#, new, None)
                .unwrap()
                .with_pool_admission(new)
                .bind_upstream(&root, &who, Some(id))
        };
        let original = bind(true, target).unwrap();
        let side =
            Path::new(original["binding_file"].as_str().unwrap()).with_extension("pool.json");
        let mut record: Value = serde_json::from_slice(&fs::read(&side).unwrap()).unwrap();
        record["future"] = json!({"nested": [1, {"enabled": true}], "label": "扩展元数据"});
        let history = record["history_session_ids"].as_array_mut().unwrap();
        history.extend([json!("损坏的旧记录"), Value::Null]);
        record["native_session_id"] = json!(
            record["native_session_id"]
                .as_str()
                .unwrap()
                .to_ascii_uppercase()
        );
        fs::write(&side, serde_json::to_vec(&record).unwrap()).unwrap();
        assert_eq!(bind(false, &target.to_ascii_lowercase()).unwrap(), original);
        assert_eq!(bind(true, &target.to_ascii_lowercase()).unwrap(), original);
        let saved: Value = serde_json::from_slice(&fs::read(&side).unwrap()).unwrap();
        assert_eq!(saved["future"], record["future"]);
        assert_eq!(saved["upstream_session_id"], target);
        assert_eq!(saved["history_session_ids"], record["history_session_ids"]);
        assert!(bind(false, &Uuid::new_v4().to_string()).is_err());
        for (field, value) in [
            ("version", json!(2)),
            ("native_session_id", json!(Uuid::new_v4().to_string())),
        ] {
            let mut invalid = saved.clone();
            invalid[field] = value;
            fs::write(&side, serde_json::to_vec(&invalid).unwrap()).unwrap();
            assert!(bind(false, target).is_err());
        }
        fs::remove_dir_all(root).unwrap();
    }

    /// 多个聊天共享上游 ID 时保留不同存储与旧记录格式，续轮拒绝更换 ID。@return 无。
    #[test]
    fn pooled_runtime_is_separate_from_storage_and_cold_rebinding() {
        let root = std::env::temp_dir().join(format!("pooled-workspace-{}", Uuid::new_v4()));
        DirBuilder::new().mode(0o700).create(&root).unwrap();
        let pooled = Uuid::new_v4().to_string();
        let first = turn(1, &Uuid::new_v4().to_string());
        let second = turn(1, &Uuid::new_v4().to_string());
        let bind = |who: &Identity, new, mutable, id: Option<&str>| {
            Candidate::from_request(br#"{"messages":[]}"#, new, None)
                .unwrap()
                .with_pool_admission(mutable)
                .bind_upstream(&root, who, id)
        };
        let a = bind(&first, true, true, Some(&pooled)).unwrap();
        let b = bind(&second, true, true, Some(&pooled)).unwrap();
        assert_ne!(a["native_session_id"], b["native_session_id"]);
        assert_eq!(a["upstream_session_id"], b["upstream_session_id"]);
        let old: Binding =
            serde_json::from_slice(&fs::read(a["binding_file"].as_str().unwrap()).unwrap())
                .unwrap();
        assert_eq!(
            old.native_session_id,
            a["native_session_id"].as_str().unwrap()
        );
        assert_eq!(bind(&first, false, false, Some(&pooled)).unwrap(), a);
        let next = Uuid::new_v4().to_string();
        assert!(bind(&first, false, false, Some(&next)).is_err());
        let changed = bind(&first, false, true, Some(&next)).unwrap();
        assert_eq!(changed["native_session_id"], a["native_session_id"]);
        assert_eq!(changed["upstream_session_id"], next);
        let side = Path::new(a["binding_file"].as_str().unwrap()).with_extension("pool.json");
        let record: PoolBinding = serde_json::from_slice(&fs::read(side).unwrap()).unwrap();
        assert!(record.history_session_ids.contains(&json!(pooled)));
        assert!(record.history_session_ids.contains(&json!(next)));
        fs::remove_dir_all(root).unwrap();
    }

    fn turn(principal: i64, session: &str) -> Identity {
        Identity {
            account_id: 7,
            principal_id: principal,
            environment_id: "env".into(),
            generation: 1,
            session_id: session.into(),
            reservation_id: Uuid::new_v4().to_string(),
            deadline_unix_ms: 0,
            continuation_only: false,
            receipt_generation: None,
            agent_hint: None,
            agent_summary: false,
        }
    }

    fn example(path: &str) -> Value {
        json!({"messages":[{"role":"user","content":[{"type":"text","text":format!("<system-reminder>\n# Environment\n - Primary working directory: {path}\n</system-reminder>")},{"type":"text","text":"你好"}]}]})
    }

    /// 由可信源分配的子分支不能继承父目录，续轮仍可读自己的唯一布局。
    #[test]
    fn agent_workspace_keeps_a_private_stable_branch() {
        let root = std::env::temp_dir().join(format!("workspace-{}", Uuid::new_v4()));
        DirBuilder::new().mode(0o700).create(&root).unwrap();
        let request = serde_json::to_vec(&example("/outer/project")).unwrap();
        let identity = turn(1, "shared");
        let parent = Candidate::from_request(&request, true, None)
            .unwrap()
            .bind(&root, &identity)
            .unwrap();
        let branch = Uuid::new_v4().to_string();
        let child = Candidate::from_request(&request, true, Some(branch.clone()))
            .unwrap()
            .bind(&root, &identity)
            .unwrap();
        let resume = Candidate::from_request(&request, false, Some(branch))
            .unwrap()
            .bind(&root, &identity)
            .unwrap();
        assert_eq!(child, resume);
        for field in ["native_session_id", "work_dir", "binding_file"] {
            assert_ne!(child[field], parent[field]);
        }
        fs::remove_dir_all(&root).unwrap();
    }

    /// 既有会话读回独立于提交账本写锁，且始终核对原主体。@return 无。
    #[test]
    fn workspace_resume_reads_published_binding_while_ledger_is_locked() {
        let root = std::env::temp_dir().join(format!("workspace-{}", Uuid::new_v4()));
        DirBuilder::new().mode(0o700).create(&root).unwrap();
        let identity = turn(1, "same");
        let initial = Candidate::from_request(b"{}", true, None)
            .unwrap()
            .bind(&root, &identity)
            .unwrap();
        let path = initial["binding_file"].as_str().unwrap();
        let before = fs::read(path).unwrap();
        let lock = submission_log::lock(&root).unwrap();
        let resume = || Candidate::from_request(b"{}", false, None).unwrap();
        assert_eq!(resume().bind(&root, &identity).unwrap(), initial);
        assert!(matches!(
            resume().bind(&root, &turn(2, "same")),
            Err(AppError::BadRequest(_))
        ));
        assert_eq!(fs::read(path).unwrap(), before);
        drop(lock);
        fs::remove_dir_all(&root).unwrap();
    }

    #[test]
    fn first_environment_keeps_the_callers_path() {
        for path in [
            r"C:\Work\团队 A",
            r"\\host\share\团队 A",
            "D:/Work/Team A",
            "/Users/李/项目",
            "/home/me/project",
            "/mnt/c/Work/团队 A",
        ] {
            assert_eq!(initial_path(&example(path)), Some(path));
        }
        for p in [
            "relative",
            r"C:project",
            r"\project",
            r"\\server",
            r"\\?\C:\test",
        ] {
            assert_eq!(initial_path(&example(p)), None);
        }
        let mut body = example("/a");
        body["messages"].as_array_mut().unwrap().extend([
            json!({"role":"assistant","content":"好"}),
            example("/b")["messages"][0].clone(),
        ]);
        assert_eq!(initial_path(&body), Some("/a"));
        body["messages"][0]["content"][0]["text"] =
            json!("举例：Primary working directory: /quoted");
        assert_eq!(initial_path(&body), None);
        body["system"] = json!([{"type":"text","text":"普通文本引用 <cwd>/example</cwd>"}]);
        assert_eq!(initial_path(&body), None);
        body["system"] = json!([{"type":"text","text":"<cwd>\nC:\\外层\\项目\n</cwd>"}]);
        assert_eq!(initial_path(&body), Some(r"C:\外层\项目"));
    }

    #[test]
    fn first_commit_survives_concurrent_claims_restart_and_same_path_other_principal() {
        let root = std::env::temp_dir().join(format!("workspace-{}", Uuid::new_v4()));
        DirBuilder::new().mode(0o700).create(&root).unwrap();
        let barrier = Arc::new(Barrier::new(2));
        let mut threads = Vec::new();
        for p in [r"C:\Work\同时", r"\\host\share\并发"] {
            let barrier = barrier.clone();
            let root = root.clone();
            threads.push(std::thread::spawn(move || {
                barrier.wait();
                Candidate {
                    client_path: Some(p.into()),
                    new_turn: true,
                    branch: None,
                    pool_mutable: true,
                }
                .bind(&root, &turn(1, "same"))
                .unwrap()
            }));
        }
        let winners: Vec<_> = threads.into_iter().map(|t| t.join().unwrap()).collect();
        assert_eq!(winners[0], winners[1]);
        let first = &winners[0];
        let saved: Binding =
            serde_json::from_slice(&fs::read(first["binding_file"].as_str().unwrap()).unwrap())
                .unwrap();
        let bind = |who, session, p, new_turn| {
            Candidate {
                client_path: p,
                new_turn,
                branch: None,
                pool_mutable: new_turn,
            }
            .bind(&root, &turn(who, session))
        };
        assert_eq!(
            *first,
            bind(1, "same", Some("/after-cd".into()), false).unwrap()
        );
        let second = bind(2, "same", saved.client_path.clone(), true).unwrap();
        assert_ne!(first["native_session_id"], second["native_session_id"]);
        assert_ne!(first["work_dir"], second["work_dir"]);
        let independent = bind(1, "separate", saved.client_path, true).unwrap();
        assert_eq!(first["work_dir"], independent["work_dir"]);
        assert_ne!(first["native_session_id"], independent["native_session_id"]);
        assert!(bind(3, "same", None, false).is_err());
        let unspecified = bind(3, "same", None, true).unwrap();
        assert_eq!(
            unspecified,
            bind(3, "same", Some("/later".into()), false).unwrap()
        );
        assert_ne!(
            unspecified["work_dir"],
            bind(3, "separate", None, true).unwrap()["work_dir"]
        );
        fs::remove_dir_all(&root).unwrap();
    }
}
