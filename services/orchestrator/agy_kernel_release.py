"""反重力产品选项及其同批发行归档的固定身份。"""

from typing import Literal

REGISTRATION_ARCHIVE = 'agy-1.5.20-registered-candidates.tar.gz'
REGISTRATION_IMAGE_PATH = f'/opt/v3/agy-registration/{REGISTRATION_ARCHIVE}'
REGISTRATION_BYTES = 277050
REGISTRATION_SHA256 = '2f502b0d332ecf6009643ae651165ef37aff227cdb4633aa44af8389c8866e42'
REGISTRATION_KERNELS = (
    'a932bf085c05a72d0ec956ed6ada63f68d12d39c3e0777cf0e64616071cff70f',
    '0ea10acfa44995e4e267ef1e40ce8a622d5ae8c0bc56414acaeb442000938bda',
)
KernelPreset = Literal['1.5.9', '1.5.20-v1', '1.5.20-v2']
PRESET_KERNELS = dict(zip(('1.5.9', '1.5.20-v1', '1.5.20-v2'), (None, *REGISTRATION_KERNELS), strict=True))
