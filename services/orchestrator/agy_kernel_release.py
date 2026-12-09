"""反重力产品选项及其同批发行归档的固定身份。"""

from typing import Literal

REGISTRATION_ARCHIVE = 'agy-1.5.20-registered-candidates.tar.gz'
REGISTRATION_IMAGE_PATH = f'/opt/v3/agy-registration/{REGISTRATION_ARCHIVE}'
REGISTRATION_BYTES = 317329
REGISTRATION_SHA256 = '9f34a0ac2fac4f4fe99d857f81c44643c1cd8b52138fd10eb1cfe395fc675643'
REGISTRATION_KERNELS = (
    '3aba628433125f9a42cbdb81012a8076291647c97f76505cc3cab932a77a15e8',
    '05becc9e29d5add7efdb52958d3fff76730a67b159a2f130384bad02a53428fd',
)
KernelPreset = Literal['1.5.20-v1', '1.5.20-v2']
PRESET_KERNELS = dict(zip(('1.5.20-v1', '1.5.20-v2'), REGISTRATION_KERNELS, strict=True))
DEFAULT_KERNEL = PRESET_KERNELS['1.5.20-v2']
RETIRED_PRESET = '1.5.9'
RETIRED_KERNEL_ERROR = 'AGY 1.5.9 请求内核已退役，请选择 1.5.20'
