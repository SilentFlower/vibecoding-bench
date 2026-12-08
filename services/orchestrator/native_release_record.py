"""验证构建、镜像和发布共用的 Claude 原生运行时身份。"""
import hashlib
import json
import os
import re
from pathlib import Path

SOURCE_VERSION = '2.1.293'
SOURCE_SHA256 = '8968405e26db478af44eabc4635ab5ca557057b702a54460a59c13e1b253e978'
ASSET = 'ccrb-runtime-linux-x64'
IMAGE_LABEL = 'vibebench.native-runtime-identity'
MAX_LAUNCHER_BYTES = 27_933_052
MAX_IMAGE_BYTES = 128 * 1024 * 1024


def _digest(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch('[a-f0-9]{64}', value) is not None


def validate(value: object, source_sha256: str = SOURCE_SHA256) -> dict:
    """核对固定源与制品边界。@param value 原始清单。@param source_sha256 固定官方来源。@return 经校验的身份。"""
    if (not isinstance(value, dict) or set(value) != {
            'schema_version', 'source_version', 'source_sha256', 'asset', 'sha256', 'bytes',
            'image_sha256', 'image_bytes'}
            or type(value['schema_version']) is not int or value['schema_version'] != 1
            or value['source_version'] != SOURCE_VERSION or value['source_sha256'] != source_sha256
            or value['asset'] != ASSET or not _digest(value['sha256']) or not _digest(value['image_sha256'])
            or type(value['bytes']) is not int or not 0 < value['bytes'] <= MAX_LAUNCHER_BYTES
            or type(value['image_bytes']) is not int or not 0 < value['image_bytes'] <= MAX_IMAGE_BYTES):
        raise ValueError('原生运行时身份清单无效')
    return value


def read(path: Path) -> dict:
    """读取有界身份清单。@param path 已验收制品的清单。@return 经验证的身份。"""
    with path.open('rb') as stream:
        raw = stream.read(4097)
    return validate(json.loads(raw) if len(raw) <= 4096 else None)


def verify_launcher(path: Path, record: dict) -> None:
    """核对分发文件的精确字节。@param path 待检查文件。@param record 已校验的身份。@return 无。"""
    with path.open('rb') as stream:
        if os.fstat(stream.fileno()).st_size != record['bytes'] or hashlib.file_digest(stream, 'sha256').hexdigest() != record['sha256']:
            raise ValueError('原生运行时制品身份不匹配')


def from_labels(labels: dict) -> dict | None:
    """读取已核对账号镜像上的身份。@param labels 镜像标签。@return 已登记身份或历史镜像空值。"""
    raw = labels.get(IMAGE_LABEL)
    if raw is None:
        return None
    return validate(json.loads(raw) if isinstance(raw, str) and len(raw) <= 4096 else None)
