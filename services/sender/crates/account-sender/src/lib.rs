//! 独立账号容器的 HTTP/TLS/AGY/Native/V2 发送器库与入口导出。
#![allow(dead_code)]

#[cfg(all(target_os = "linux", target_arch = "x86_64"))]
pub mod agy_runtime;
#[cfg(not(all(target_os = "linux", target_arch = "x86_64")))]
#[path = "agy_runtime_unsupported.rs"]
pub mod agy_runtime;
#[cfg(all(target_os = "linux", target_arch = "x86_64"))]
mod native_criu;
#[cfg(all(target_os = "linux", target_arch = "x86_64"))]
mod native_release;
#[cfg(all(target_os = "linux", target_arch = "x86_64"))]
pub mod native_runtime;
#[cfg(not(all(target_os = "linux", target_arch = "x86_64")))]
#[path = "native_runtime_unsupported.rs"]
pub mod native_runtime;
#[cfg(all(target_os = "linux", target_arch = "x86_64"))]
mod native_tls_observer;
#[cfg(test)]
#[path = "native_runtime_unsupported.rs"]
#[allow(dead_code, unused_imports)]
mod native_unsupported_smoke;
pub mod server;
#[cfg(target_os = "linux")]
mod tui_sender;

pub use sender_protocol as protocol;
#[cfg(any(test, feature = "test-support"))]
pub use server::sender_components_for_test;
pub use server::{sender_router, serve_sender};
