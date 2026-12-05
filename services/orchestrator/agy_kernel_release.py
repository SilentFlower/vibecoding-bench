"""反重力产品选项及其同批发行归档的固定身份。"""

from typing import Literal

REGISTRATION_ARCHIVE = 'agy-1.5.20-registered-candidates.tar.gz'
REGISTRATION_IMAGE_PATH = f'/opt/v3/agy-registration/{REGISTRATION_ARCHIVE}'
REGISTRATION_BYTES = 277172
REGISTRATION_SHA256 = '3701366ce478673c8afe0a1fcf580fb3b91ed0830f9a38c732a6addbd339de91'
REGISTRATION_KERNELS = (
    'a932bf085c05a72d0ec956ed6ada63f68d12d39c3e0777cf0e64616071cff70f',
    '97fe605568b7dcb9f550a7196f980d92c7ffacb476bbf46f6f26e106e6f45779',
)
KernelPreset = Literal['1.5.9', '1.5.20-v1', '1.5.20-v2']
PRESET_KERNELS = dict(zip(('1.5.9', '1.5.20-v1', '1.5.20-v2'), (None, *REGISTRATION_KERNELS), strict=True))
