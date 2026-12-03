"""反重力产品选项及其同批发行归档的固定身份。"""

from typing import Literal

REGISTRATION_ARCHIVE = 'agy-1.5.20-registered-candidates.tar.gz'
REGISTRATION_IMAGE_PATH = f'/opt/v3/agy-registration/{REGISTRATION_ARCHIVE}'
REGISTRATION_BYTES = 251553
REGISTRATION_SHA256 = 'c467553af56e8d1866f8191f78b82b5353661e063e4af4afeeb0645f0627c468'
REGISTRATION_KERNELS = (
    '0cb31c82bccbe260862311e25bf4c2bad8d8ef49d920c43de1572285754320c5',
    'c5288c9236739ca124df631665dd6cae6aa1fcf767f07a983a0df91e998619df',
)
KernelPreset = Literal['1.5.9', '1.5.20-v1', '1.5.20-v2']
PRESET_KERNELS = dict(zip(('1.5.9', '1.5.20-v1', '1.5.20-v2'), (None, *REGISTRATION_KERNELS), strict=True))
