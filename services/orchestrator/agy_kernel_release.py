"""反重力产品选项及其同批发行归档的固定身份。"""

from typing import Literal

REGISTRATION_ARCHIVE = 'agy-1.5.20-registered-candidates.tar.gz'
REGISTRATION_IMAGE_PATH = f'/opt/v3/agy-registration/{REGISTRATION_ARCHIVE}'
REGISTRATION_BYTES = 273774
REGISTRATION_SHA256 = 'da88c860c81c9babfa6416b70e8e4a8eb98d64401f70c63f13d157968b781b25'
REGISTRATION_KERNELS = (
    '4e653248e520cc7900e03282dcb6c31dbfe72edb48bff6d524a8fa1d012d3db7',
    '6ede31509aec91b9f54215211dfbde4b6c7a7f63c3fc3ee16c5f68ca314db64a',
)
KernelPreset = Literal['1.5.9', '1.5.20-v1', '1.5.20-v2']
PRESET_KERNELS = dict(zip(('1.5.9', '1.5.20-v1', '1.5.20-v2'), (None, *REGISTRATION_KERNELS), strict=True))
