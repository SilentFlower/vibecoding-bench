"""反重力产品选项及其同批发行归档的固定身份。"""

from typing import Literal

REGISTRATION_ARCHIVE = 'agy-1.5.20-registered-candidates.tar.gz'
REGISTRATION_IMAGE_PATH = f'/opt/v3/agy-registration/{REGISTRATION_ARCHIVE}'
REGISTRATION_BYTES = 295209
REGISTRATION_SHA256 = '403f0b2ac3baa6e32b535231163ee37bd4cba7028f9f8c0ef3e239db7e0c3ab1'
REGISTRATION_KERNELS = (
    '5b65495f5061e836ac5fae3abcf33664ac386f1cd8a341badad298b3806714a7',
    '50c416f78586f5fb5ac5b0851b5b81cc505400e72d5f86eb02df5f875b7e71b9',
)
KernelPreset = Literal['1.5.9', '1.5.20-v1', '1.5.20-v2']
PRESET_KERNELS = dict(zip(('1.5.9', '1.5.20-v1', '1.5.20-v2'), (None, *REGISTRATION_KERNELS), strict=True))
