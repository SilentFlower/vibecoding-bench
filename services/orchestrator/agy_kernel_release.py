"""反重力产品选项及其同批发行归档的固定身份。"""

from typing import Literal

REGISTRATION_ARCHIVE = 'agy-1.5.20-registered-candidates.tar.gz'
REGISTRATION_IMAGE_PATH = f'/opt/v3/agy-registration/{REGISTRATION_ARCHIVE}'
REGISTRATION_BYTES = 301142
REGISTRATION_SHA256 = '497e5a5a3d4c01b5178af51a1eb036c2e0bceb6fd95a3733db4eb8196d1ebb96'
REGISTRATION_KERNELS = (
    '5b65495f5061e836ac5fae3abcf33664ac386f1cd8a341badad298b3806714a7',
    '15ec89d621eadfb6feb760070f8162f6dda5f3feb9c73cd6c16ede62b2bea2f7',
)
KernelPreset = Literal['1.5.20-v1', '1.5.20-v2']
PRESET_KERNELS = dict(zip(('1.5.20-v1', '1.5.20-v2'), REGISTRATION_KERNELS, strict=True))
DEFAULT_KERNEL = PRESET_KERNELS['1.5.20-v2']
RETIRED_PRESET = '1.5.9'
RETIRED_KERNEL_ERROR = 'AGY 1.5.9 请求内核已退役，请选择 1.5.20'
