"""反重力产品选项及其同批发行归档的固定身份。"""

from typing import Literal

REGISTRATION_ARCHIVE = 'agy-1.5.20-registered-candidates.tar.gz'
REGISTRATION_IMAGE_PATH = f'/opt/v3/agy-registration/{REGISTRATION_ARCHIVE}'
REGISTRATION_BYTES = 339216
REGISTRATION_SHA256 = '5c611b75752665ade3d449ed510ee023a1b9a9eb6901ba9fea2139d69fe6b535'
REGISTRATION_KERNELS = (
    '3184a90c105e63453b55da97ea7b5268eb3f468f5285f5a904c557d6ea76af70',
    'c9f2f9f6fcd39dc48d9d0a782d2cc16b9a71d665d34956ecfc4d718be49a8b94',
)
KernelPreset = Literal['1.5.20-v1', '1.5.20-v2']
PRESET_KERNELS = dict(zip(('1.5.20-v1', '1.5.20-v2'), REGISTRATION_KERNELS, strict=True))
DEFAULT_KERNEL = PRESET_KERNELS['1.5.20-v2']
RETIRED_PRESET = '1.5.9'
RETIRED_KERNEL_ERROR = 'AGY 1.5.9 请求内核已退役，请选择 1.5.20'
