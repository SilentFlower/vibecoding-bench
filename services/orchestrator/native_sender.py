"""293 原生 sender 的部署合同与构建输入。"""
import json
import os
import re
import shutil
from pathlib import Path

from native_release_record import ASSET, SOURCE_SHA256, SOURCE_VERSION, read, verify_launcher
from resource_budget import isolated_account_limits, memory_bytes

VERSION = 'v0.1.0-beta.7'
SHA256 = '11b466e18b5070812d8ac6fc2ac155a0c4fa3e6ce0efb49384d1acea3f3cabd4'
POOL_MIB = 256
WORKER_MIB = 192
RESTORE_IMAGE_MIB = 108
BYTES = 27392144
LEGACY_RECORD = {'schema_version': 1, 'source_version': SOURCE_VERSION, 'source_sha256': SOURCE_SHA256,
    'asset': ASSET, 'sha256': SHA256, 'bytes': BYTES,
    'image_sha256': '32c4b0903ebe32100ff2350f32949470c58f73ad8aa63b8671048597b939094c', 'image_bytes': 112852152}


def installed_versions(labels: dict) -> tuple[str, ...]:
    """读取镜像明确提供的固定源版本。@param labels 已核验镜像标签。@return 支持版本集合。"""
    value = labels.get('vibebench.native-runtime-versions')
    # 旧双版本镜像也包含相同的 293 制品；账号安装表仅登记当前运行的版本。
    if value is not None and (not isinstance(value, str) or '2.1.293' not in {item.strip() for item in value.split(',')}):
        raise ValueError('账号镜像的原生运行时版本集合无效')
    return ('2.1.293',)


def registered_293(configuration: dict | None) -> dict | None:
    """选取账号实际登记的 293，兼容旧安装表和根配置。

    :param configuration: 原生 sender 配置。
    :return: 293 的独立登记；缺少固定路径或版本不符时返回 None。
    """
    if not isinstance(configuration, dict):
        return None
    runtimes = configuration.get('runtimes', {})
    if not isinstance(runtimes, dict):
        return None
    # 显式登记取代根内核。旧根可能属于 280，其发行与代次均不能混入 293。
    selected = runtimes.get('2.1.293', configuration)
    if (not isinstance(selected, dict) or selected.get('source_version', '2.1.293') != '2.1.293'
            or selected.get('binary_path') != '/usr/local/bin/ccrb-runtime'):
        return None
    return selected


def native_resource_layout(configuration: dict | None) -> dict | None:
    """提取与容器资源布局相关的原生配置。@param configuration 已生效或目标配置。@return 排除各版发行选择后的布局。"""
    if configuration is None:
        return None
    result = {key: value for key, value in configuration.items() if key not in ('release', 'kernel_generation')}
    if result.get('source_version') == '2.1.293':
        result.pop('source_version')
    if 'runtimes' in result:
        runtimes = result['runtimes']
        if not isinstance(runtimes, dict) or set(runtimes) - {'2.1.280', '2.1.293'}:
            raise ValueError('原生运行时安装表无效')
        for version, value in runtimes.items():
            expected = '/usr/local/bin/ccrb-runtime-280' if version == '2.1.280' else '/usr/local/bin/ccrb-runtime'
            if (not isinstance(value, dict) or value.get('binary_path') != expected
                    or set(value) - {'binary_path', 'release', 'kernel_generation'}):
                raise ValueError('原生运行时安装路径或字段无效')
        result['runtimes'] = {version: {key: value for key, value in runtime.items()
            if key not in ('release', 'kernel_generation')} for version, runtime in runtimes.items()}
    return result


def builtin_config(configuration: dict | None, versions: tuple[str, ...]) -> dict | None:
    """按目标镜像归一化内核安装表，保留已经冻结的资源和账号布局。

    :param configuration: 已校验的目标或历史原生配置。
    :param versions: 目标镜像声明中当前获准执行的版本集合。
    :return: 仅引用镜像内置程序的配置；基础后端保持None。
    """
    if versions != ('2.1.293',):
        raise ValueError('原生运行时版本集合无效')
    result = native_resource_layout(configuration)
    if result is None:
        return None
    # 安装表属于目标镜像；沿用旧表会使升级后的首笔API再次要求重建整个环境。
    result['binary_path'] = '/usr/local/bin/ccrb-runtime'
    result.pop('source_version', None)
    result.pop('runtimes', None)
    return result


def criu_enabled() -> bool:
    """读取默认开启的部署恢复选择。@return 缺省/空值开启，精确0关闭；非法配置拒绝。"""
    value = os.environ.get('V3_NATIVE_CRIU', '1') or '1'
    if value not in ('0', '1'):
        raise ValueError('原生 CRIU 开关必须为 0 或 1')
    return value == '1'


def prewarm_account_id(value: str) -> int | None:
    """读取预启动试点账号。

    :param value: 配置中的网关账号 ID；空值表示关闭。
    :return: 已校验的正整数或 None。
    """
    if not value:
        return None
    if not re.fullmatch(r"[1-9][0-9]{0,18}", value) or int(value) > 2**63 - 1:
        raise ValueError("V3_NATIVE_PREWARM_ACCOUNT_ID 必须是有效的网关账号 ID")
    return int(value)


class NativePreparationBlocked(ValueError):
    """携带白名单资源原因，供内部准备状态安全投影。"""

    def __init__(self, reason: str, message: str) -> None:
        """保存受控原因。@param reason 固定故障码。@param message 本地说明。@return None。"""
        super().__init__(message)
        self.reason = reason


def sender_config(configuration: dict, memory: str, swap: str = '0', budget: str | None = None,
                  versions: tuple[str, ...] = ('2.1.293',)) -> dict | None:
    """以权威后端和显式部署预算生成 sender 配置。

    :param configuration: 网关返回的账号后端和标准并发。
    :param memory: 已冻结的账号 RAM 总预算。
    :param swap: 已冻结的额外 swap。
    :param budget: 原生 sender RAM；省略时读取部署环境。
    :param versions: 从已核验镜像标签筛出的受支持版本。
    :return: native293 的原生池配置。legacy 和 tui_v2 使用各自的发送路径，返回 None。
        配置或账号总预算无效时抛出 ValueError。
    """
    backend = configuration.get('request_backend', 'legacy')
    if backend in ('legacy', 'tui_v2'):
        return None
    if backend != 'native293':
        raise ValueError('未知账号请求后端')
    value = os.environ.get('V3_NATIVE_SENDER_MEMORY', '') if budget is None else budget
    unlimited = memory == 'unlimited'
    if not value and not unlimited:
        raise NativePreparationBlocked('native_sender_budget_missing', '原生方式需要显式 V3_NATIVE_SENDER_MEMORY')
    workers = int(configuration.get('concurrency', 3)) * 2
    ram = 0 if unlimited else memory_bytes(value)
    if versions != ('2.1.293',):
        raise ValueError('原生运行时版本集合无效')
    if workers <= 0:
        raise ValueError('原生 sender 的账号并发必须为正数')
    try:
        isolated_account_limits(memory, swap, value)
    except ValueError as error:
        raise NativePreparationBlocked('account_memory_insufficient', str(error)) from error
    return {'binary_path': '/usr/local/bin/ccrb-runtime', 'work_root': '/native',
            'memory_mib': ram // 1024 ** 2, 'max_workers': workers}


def stage_asset(destination: Path, source: str | None = None, version: str = '2.1.293') -> dict:
    """将本仓库已验收制品冻结到本次镜像构建上下文。

    :param destination: 新构建快照内的文件路径。
    :param source: 本仓库准备的本地制品；省略时读取对应构建环境变量。
    :param version: 明确的官方源版本，历史入口为293。
    :return: 已校验的版本、大小及 SHA256 记录。
    """
    if version != '2.1.293':
        raise ValueError('未知原生运行时源版本')
    destination.parent.mkdir(parents=True, exist_ok=True)
    source = source or os.environ.get('V3_NATIVE_RUNTIME_ASSET')
    if not source:
        raise ValueError('请先在本仓库准备293制品，并设置 V3_NATIVE_RUNTIME_ASSET')
    manifest = os.environ.get('V3_NATIVE_RUNTIME_RELEASE')
    record = read(Path(manifest)) if manifest else dict(LEGACY_RECORD)
    shutil.copyfile(source, destination)
    try:
        verify_launcher(destination, record)
        destination.chmod(0o755)
        with destination.with_name('runtime-release.json').open('x') as output:
            json.dump(record, output, sort_keys=True)
            output.write('\n')
    except (OSError, ValueError):
        destination.unlink()
        raise
    return {'version': SOURCE_VERSION if manifest else VERSION, **record}
