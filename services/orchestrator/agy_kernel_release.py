"""反重力产品选项及其同批发行归档的固定身份。"""

from typing import Literal

REGISTRATION_ARCHIVE = 'agy-1.5.20-registered-candidates.tar.gz'
REGISTRATION_IMAGE_PATH = f'/opt/v3/agy-registration/{REGISTRATION_ARCHIVE}'
REGISTRATION_BYTES = 359023
REGISTRATION_SHA256 = '5ce295fe3e878899199d830a81b89428eadcdcda20b9938fc3e3181eb83db1b8'
REGISTRATION_KERNELS = (
    '3184a90c105e63453b55da97ea7b5268eb3f468f5285f5a904c557d6ea76af70',
    '61467997cbc9dc0dcf6c8c79df038645bb27b0bf4f56b482c1d206cbd8a51a3f',
)
KernelPreset = Literal['1.5.20-v1', '1.5.20-v2']
PRESET_KERNELS = dict(zip(('1.5.20-v1', '1.5.20-v2'), REGISTRATION_KERNELS, strict=True))
DEFAULT_KERNEL = PRESET_KERNELS['1.5.20-v2']
RETIRED_PRESET = '1.5.9'
RETIRED_KERNEL_ERROR = 'AGY 1.5.9 请求内核已退役，请选择 1.5.20'
