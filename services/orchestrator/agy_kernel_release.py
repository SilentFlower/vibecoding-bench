"""反重力产品选项及其同批发行归档的固定身份。"""

from typing import Literal

REGISTRATION_ARCHIVE = 'agy-1.5.20-registered-candidates.tar.gz'
REGISTRATION_IMAGE_PATH = f'/opt/v3/agy-registration/{REGISTRATION_ARCHIVE}'
REGISTRATION_BYTES = 277797
REGISTRATION_SHA256 = '817c087e6956463635aee97f69528ec4470ac7c516bae783cc20bf52e6be6578'
REGISTRATION_KERNELS = (
    'a932bf085c05a72d0ec956ed6ada63f68d12d39c3e0777cf0e64616071cff70f',
    '6f9be2c5d4f690b76fdf1de22d7710addfd219ed77f97be9dc52137b60dd6ff6',
)
KernelPreset = Literal['1.5.9', '1.5.20-v1', '1.5.20-v2']
PRESET_KERNELS = dict(zip(('1.5.9', '1.5.20-v1', '1.5.20-v2'), (None, *REGISTRATION_KERNELS), strict=True))
