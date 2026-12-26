"""反重力产品选项及其同批发行归档的固定身份。"""

from typing import Literal

REGISTRATION_ARCHIVE = 'agy-1.5.20-registered-candidates.tar.gz'
REGISTRATION_IMAGE_PATH = f'/opt/v3/agy-registration/{REGISTRATION_ARCHIVE}'
REGISTRATION_BYTES = 283665
REGISTRATION_SHA256 = '892dd406d605b5e1d6fafae35b4438a21840b43bc866384096a387ab90c6d6fd'
REGISTRATION_KERNELS = (
    'bbfc2ef8f5ecbbedab3ffb5b3334a39afbfdb0d66ec14786204e673c30aabab3',
)
KernelPreset = Literal['1.6.1-v2']
PRESET_KERNELS = {'1.6.1-v2': REGISTRATION_KERNELS[0]}
PRESET_VERSIONS = {'1.6.1-v2': '1.6.1'}
DEFAULT_KERNEL = PRESET_KERNELS['1.6.1-v2']
RETIRED_PRESET = '1.5.9'
RETIRED_PRESETS = frozenset({RETIRED_PRESET, '1.5.20-v1', '1.5.20-v2'})
RETIRED_KERNEL_ERROR = 'AGY 1.5.20 / V1 / 1.5.9 请求内核已退役，请使用 1.6.1 V2 交互内核'
