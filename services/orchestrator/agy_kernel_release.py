"""反重力产品选项及其同批发行归档的固定身份。"""

from typing import Literal

REGISTRATION_ARCHIVE = 'agy-1.5.20-registered-candidates.tar.gz'
REGISTRATION_IMAGE_PATH = f'/opt/v3/agy-registration/{REGISTRATION_ARCHIVE}'
REGISTRATION_BYTES = 281180
REGISTRATION_SHA256 = 'b4501081aaca6fa60cd9ec00477b9ef43bbb6327b65beda998e805cbc8223a95'
REGISTRATION_KERNELS = (
    'a932bf085c05a72d0ec956ed6ada63f68d12d39c3e0777cf0e64616071cff70f',
    '41d6192e368058fdca203dfe5189acd2cc6a142ecb4cd1f0ad2e8b0e1c50d9f6',
)
KernelPreset = Literal['1.5.9', '1.5.20-v1', '1.5.20-v2']
PRESET_KERNELS = dict(zip(('1.5.9', '1.5.20-v1', '1.5.20-v2'), (None, *REGISTRATION_KERNELS), strict=True))
