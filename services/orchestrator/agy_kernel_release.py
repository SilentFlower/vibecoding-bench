"""反重力产品选项及其同批发行归档的固定身份。"""

from typing import Literal

REGISTRATION_ARCHIVE = 'agy-1.5.20-registered-candidates.tar.gz'
REGISTRATION_IMAGE_PATH = f'/opt/v3/agy-registration/{REGISTRATION_ARCHIVE}'
REGISTRATION_BYTES = 308389
REGISTRATION_SHA256 = '4c635368496b1cf5d52be9db9f3dcb13a83db6dff4f0bd31a68a7648d46c773e'
REGISTRATION_KERNELS = (
    '5b65495f5061e836ac5fae3abcf33664ac386f1cd8a341badad298b3806714a7',
    '1fb64d43c57e493fd3368c8daa95dbcc6c84cadb18c57d04e5451a4d187ce3bf',
)
KernelPreset = Literal['1.5.20-v1', '1.5.20-v2']
PRESET_KERNELS = dict(zip(('1.5.20-v1', '1.5.20-v2'), REGISTRATION_KERNELS, strict=True))
DEFAULT_KERNEL = PRESET_KERNELS['1.5.20-v2']
RETIRED_PRESET = '1.5.9'
RETIRED_KERNEL_ERROR = 'AGY 1.5.9 请求内核已退役，请选择 1.5.20'
