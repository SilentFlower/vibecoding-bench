"""反重力产品选项及其同批发行归档的固定身份。"""

from typing import Literal

REGISTRATION_ARCHIVE = 'agy-1.5.20-registered-candidates.tar.gz'
REGISTRATION_IMAGE_PATH = f'/opt/v3/agy-registration/{REGISTRATION_ARCHIVE}'
REGISTRATION_BYTES = 351368
REGISTRATION_SHA256 = '4592b3ed4aa9f84e2cab096eb3c49a229d426dd248091f868ac9ec665bb2ab5b'
REGISTRATION_KERNELS = (
    '3184a90c105e63453b55da97ea7b5268eb3f468f5285f5a904c557d6ea76af70',
    '83c309bcbab0851ef6c217f4c038b68595f3f3f13b363c0fcbfb839058bcf7bf',
)
KernelPreset = Literal['1.5.20-v1', '1.5.20-v2']
PRESET_KERNELS = dict(zip(('1.5.20-v1', '1.5.20-v2'), REGISTRATION_KERNELS, strict=True))
DEFAULT_KERNEL = PRESET_KERNELS['1.5.20-v2']
RETIRED_PRESET = '1.5.9'
RETIRED_KERNEL_ERROR = 'AGY 1.5.9 请求内核已退役，请选择 1.5.20'
