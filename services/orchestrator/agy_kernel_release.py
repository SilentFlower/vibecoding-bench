"""反重力产品选项及其同批发行归档的固定身份。"""

from typing import Literal

REGISTRATION_ARCHIVE = 'agy-1.5.20-registered-candidates.tar.gz'
REGISTRATION_IMAGE_PATH = f'/opt/v3/agy-registration/{REGISTRATION_ARCHIVE}'
REGISTRATION_BYTES = 276249
REGISTRATION_SHA256 = '952c57046b924bdf1101205dcc8675bf19cec3201c8b62c95f0635562cc18b47'
REGISTRATION_KERNELS = (
    'a932bf085c05a72d0ec956ed6ada63f68d12d39c3e0777cf0e64616071cff70f',
    'f3cea62caa03fba8de8726e47d63bb1d1fd3950c66b5f2cea731d9d1eb61d4b5',
)
KernelPreset = Literal['1.5.9', '1.5.20-v1', '1.5.20-v2']
PRESET_KERNELS = dict(zip(('1.5.9', '1.5.20-v1', '1.5.20-v2'), (None, *REGISTRATION_KERNELS), strict=True))
