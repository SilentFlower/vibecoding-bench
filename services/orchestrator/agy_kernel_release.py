"""反重力产品选项及其同批发行归档的固定身份。"""

from typing import Literal

REGISTRATION_ARCHIVE = 'agy-1.5.20-registered-candidates.tar.gz'
REGISTRATION_IMAGE_PATH = f'/opt/v3/agy-registration/{REGISTRATION_ARCHIVE}'
REGISTRATION_BYTES = 264070
REGISTRATION_SHA256 = 'b60bd790573cd281660988a11f4755dd8d7de11cdc441dc5633027a03c29c8e6'
REGISTRATION_KERNELS = (
    '0cb31c82bccbe260862311e25bf4c2bad8d8ef49d920c43de1572285754320c5',
    'b4506a0a0fec0ceca02d931e792473e8194f99d0823951fd052afd20e3bfad4b',
)
KernelPreset = Literal['1.5.9', '1.5.20-v1', '1.5.20-v2']
PRESET_KERNELS = dict(zip(('1.5.9', '1.5.20-v1', '1.5.20-v2'), (None, *REGISTRATION_KERNELS), strict=True))
