"""反重力产品选项及其同批发行归档的固定身份。"""

from typing import Literal

REGISTRATION_ARCHIVE = 'agy-1.5.20-registered-candidates.tar.gz'
REGISTRATION_IMAGE_PATH = f'/opt/v3/agy-registration/{REGISTRATION_ARCHIVE}'
REGISTRATION_BYTES = 265280
REGISTRATION_SHA256 = 'a741c3b4b41785c81d74eb68114557f4b09225862de179c429ddda9a076bc014'
REGISTRATION_KERNELS = (
    '0cb31c82bccbe260862311e25bf4c2bad8d8ef49d920c43de1572285754320c5',
    'ebe9120ae84ee4af44823d9146953925dd78d142f7fe995220b292245abad66e',
)
KernelPreset = Literal['1.5.9', '1.5.20-v1', '1.5.20-v2']
PRESET_KERNELS = dict(zip(('1.5.9', '1.5.20-v1', '1.5.20-v2'), (None, *REGISTRATION_KERNELS), strict=True))
