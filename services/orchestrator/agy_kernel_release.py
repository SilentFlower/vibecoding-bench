"""反重力产品选项及其同批发行归档的固定身份。"""

from typing import Literal

REGISTRATION_ARCHIVE = 'agy-1.5.20-registered-candidates.tar.gz'
REGISTRATION_IMAGE_PATH = f'/opt/v3/agy-registration/{REGISTRATION_ARCHIVE}'
REGISTRATION_BYTES = 283865
REGISTRATION_SHA256 = '170c61f3c9dbe2193c7be99db3835826b992f9c1f96ac9de758e4a22f08fdd48'
REGISTRATION_KERNELS = (
    '5b65495f5061e836ac5fae3abcf33664ac386f1cd8a341badad298b3806714a7',
    '50a97f05c7b60c8e1c5d12a8148f66d7e8d7341978b6411074077486667dbee5',
)
KernelPreset = Literal['1.5.9', '1.5.20-v1', '1.5.20-v2']
PRESET_KERNELS = dict(zip(('1.5.9', '1.5.20-v1', '1.5.20-v2'), (None, *REGISTRATION_KERNELS), strict=True))
