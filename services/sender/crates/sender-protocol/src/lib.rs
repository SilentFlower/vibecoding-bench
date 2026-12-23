//! 网关与账号发送器共享的线协议、TLS 指纹、请求契约与纯投影核心。
#![allow(dead_code)]

pub mod agy_contract;
pub mod background;
pub mod error;
pub mod helpers;
pub mod model;
pub mod native_capture;
pub mod native_contract;
pub mod native_error;
pub mod native_signature_repair;
pub mod raw_json;
pub mod stream_error;
pub mod tlsfp;
pub mod tui_sender_response;
pub mod tui_tool_history;
pub mod wire;
pub mod zstd_codec;
