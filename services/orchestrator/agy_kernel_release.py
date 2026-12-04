"""反重力产品选项及其同批发行归档的固定身份。"""

from typing import Literal

REGISTRATION_ARCHIVE = 'agy-1.5.20-registered-candidates.tar.gz'
REGISTRATION_IMAGE_PATH = f'/opt/v3/agy-registration/{REGISTRATION_ARCHIVE}'
REGISTRATION_BYTES = 264064
REGISTRATION_SHA256 = '9b3cf100bdb305fc654ca7aa824d091c646f4b1bb3f42e075d8d281715beb04c'
REGISTRATION_KERNELS = (
    '0cb31c82bccbe260862311e25bf4c2bad8d8ef49d920c43de1572285754320c5',
    '9fab3eaed256e8f33b45289ce41ec23639b00eb1828d8a27a39155be49ddc526',
)
KernelPreset = Literal['1.5.9', '1.5.20-v1', '1.5.20-v2']
PRESET_KERNELS = dict(zip(('1.5.9', '1.5.20-v1', '1.5.20-v2'), (None, *REGISTRATION_KERNELS), strict=True))
