//! 平台镜像内置制品的固定执行合同。

use serde::Deserialize;
use std::path::PathBuf;
use std::sync::OnceLock;

/// 内置程序的精确分发与执行映像身份。
pub(super) struct ReleaseArtifact {
    pub path: PathBuf,
    pub launcher_sha256: String,
    pub launcher_bytes: u64,
    pub image_sha256: String,
    pub image_bytes: u64,
}


/// 构建时从已验收制品清单嵌入的字节身份。
#[derive(Deserialize)]
pub(super) struct NativeReleaseIdentity {
    #[serde(rename = "sha256")]
    pub launcher_sha256: String,
    #[serde(rename = "bytes")]
    pub launcher_bytes: u64,
    pub image_sha256: String,
    pub image_bytes: u64,
}

/// 读取编译时冻结的身份。源码测试继续使用历史基线。@return 当前程序信任的身份。
pub(super) fn native_release_identity() -> &'static NativeReleaseIdentity {
    static IDENTITY: OnceLock<NativeReleaseIdentity> = OnceLock::new();
    IDENTITY.get_or_init(|| {
        if let Some(manifest) = option_env!("V3_NATIVE_RUNTIME_RELEASE_JSON") {
            return serde_json::from_str(manifest).expect("构建提供的原生运行时清单无效");
        }
        NativeReleaseIdentity {
            launcher_sha256: "11b466e18b5070812d8ac6fc2ac155a0c4fa3e6ce0efb49384d1acea3f3cabd4".into(),
            launcher_bytes: 27_392_144,
            image_sha256: "32c4b0903ebe32100ff2350f32949470c58f73ad8aa63b8671048597b939094c".into(),
            image_bytes: 112_852_152,
        }
    })
}
