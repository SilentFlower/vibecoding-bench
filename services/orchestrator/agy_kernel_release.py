"""反重力产品选项及其同批发行归档的固定身份。"""

from typing import Literal

REGISTRATION_ARCHIVE = 'agy-1.5.20-registered-candidates.tar.gz'
REGISTRATION_IMAGE_PATH = f'/opt/v3/agy-registration/{REGISTRATION_ARCHIVE}'
REGISTRATION_BYTES = 329699
REGISTRATION_SHA256 = 'a2878b3368bef642018298d3dd91eaee22555d2f6f3d1ee5ef54377b8d6ba11e'
REGISTRATION_KERNELS = (
    '3184a90c105e63453b55da97ea7b5268eb3f468f5285f5a904c557d6ea76af70',
    '70d80596e8cd0e6dc6cc1df8cada0872acf3bf54dce7e156e7c413ee40244350',
)
KernelPreset = Literal['1.5.20-v1', '1.5.20-v2']
PRESET_KERNELS = dict(zip(('1.5.20-v1', '1.5.20-v2'), REGISTRATION_KERNELS, strict=True))
DEFAULT_KERNEL = PRESET_KERNELS['1.5.20-v2']
RETIRED_PRESET = '1.5.9'
RETIRED_KERNEL_ERROR = 'AGY 1.5.9 请求内核已退役，请选择 1.5.20'
