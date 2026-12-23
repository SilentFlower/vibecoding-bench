//! 发送器与网关共用的纯 Zstd 有界编解码器与正文上限常量。

use std::io::Read;

use zstd::stream::{encode_all, read::Decoder as ZstdDecoder};

/// 公共请求的原始字节和各解码层使用同一入站上限。
pub const INGRESS_BODY_LIMIT: usize = 100 * 1024 * 1024;
/// TUI 内部控制头、工具声明记录及诊断读取沿用独立预算；Messages 请求正文沿用 INGRESS_BODY_LIMIT。
pub const REQUEST_BODY_LIMIT: usize = 10 * 1024 * 1024;

/// 请求编码声明或编解码失败的稳定分类，不携带原始头、正文或库错误。
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum RequestBodyCodecError {
    /// 声明不满足完整 token 语法，或列表片段过多。
    InvalidEncoding,
    /// 编码未知，或实际编码层数超出支持范围。
    UnsupportedEncoding,
    /// 原字节或任意一层解码结果超限。
    TooLarge,
    /// 正文无法在支持范围内完整解码。
    InvalidBody,
    /// 后台 worker 或本地编码器异常。
    Internal,
}

/// 按给定上限从读取器读完全部字节；超出上限立即截断报错。
/// @param reader 输入读取器。@param max_bytes 允许产出的最大字节数。@return 解码结果或错误分类。
pub fn read_limited_with_cap(
    reader: &mut impl Read,
    max_bytes: usize,
) -> Result<Vec<u8>, RequestBodyCodecError> {
    let mut decoded = Vec::new();
    let result = reader
        .take((max_bytes + 1) as u64)
        .read_to_end(&mut decoded);
    if decoded.len() > max_bytes {
        return Err(RequestBodyCodecError::TooLarge);
    }
    result.map_err(|_| RequestBodyCodecError::InvalidBody)?;
    Ok(decoded)
}

/// 使用 Zstd 压缩内部大包字节。@param body 待压缩原始字节。@param level 压缩等级。@return 压缩结果。
pub fn encode_zstd(body: &[u8], level: i32) -> Result<Vec<u8>, RequestBodyCodecError> {
    encode_all(body, level).map_err(|_| RequestBodyCodecError::Internal)
}

/// 按指定字节上限有界解码单帧或多帧 Zstd 数据，并限制解压窗口防止内存放大。
/// @param body 已压缩的 Zstd 输入字节。@param max_bytes 允许产出的最大解码字节数。@return 原始字节。
pub fn decode_zstd_bounded(
    body: &[u8],
    max_bytes: usize,
) -> Result<Vec<u8>, RequestBodyCodecError> {
    if body.is_empty() {
        return Err(RequestBodyCodecError::InvalidBody);
    }
    let mut decoder =
        ZstdDecoder::with_buffer(body).map_err(|_| RequestBodyCodecError::Internal)?;
    // 必须在第一次读取前设限，后续 frame 也沿用该窗口限制。
    decoder
        .window_log_max(24)
        .map_err(|_| RequestBodyCodecError::Internal)?;
    let decoded = read_limited_with_cap(&mut decoder, max_bytes)?;
    if !decoder.get_ref().is_empty() {
        return Err(RequestBodyCodecError::InvalidBody);
    }
    Ok(decoded)
}
