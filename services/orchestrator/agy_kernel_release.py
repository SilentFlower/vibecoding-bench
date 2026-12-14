"""反重力产品选项及其同批发行归档的固定身份。"""

from typing import Literal

REGISTRATION_ARCHIVE = 'agy-1.5.20-registered-candidates.tar.gz'
REGISTRATION_IMAGE_PATH = f'/opt/v3/agy-registration/{REGISTRATION_ARCHIVE}'
REGISTRATION_BYTES = 353071
REGISTRATION_SHA256 = '0637a333491fa93b76079cccabcff4fcdd0e50160c25fe49e11cda96cba1e0ca'
REGISTRATION_KERNELS = (
    '3184a90c105e63453b55da97ea7b5268eb3f468f5285f5a904c557d6ea76af70',
    'b47bc18484ff78ebfef7826e579e8709a6d15ba9d6602f45f23d0a9eefebf8b4',
)
KernelPreset = Literal['1.5.20-v1', '1.5.20-v2']
PRESET_KERNELS = dict(zip(('1.5.20-v1', '1.5.20-v2'), REGISTRATION_KERNELS, strict=True))
DEFAULT_KERNEL = PRESET_KERNELS['1.5.20-v2']
RETIRED_PRESET = '1.5.9'
RETIRED_KERNEL_ERROR = 'AGY 1.5.9 请求内核已退役，请选择 1.5.20'
