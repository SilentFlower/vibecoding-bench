"""反重力产品选项及其同批发行归档的固定身份。"""

from typing import Literal

REGISTRATION_ARCHIVE = 'agy-1.5.20-registered-candidates.tar.gz'
REGISTRATION_IMAGE_PATH = f'/opt/v3/agy-registration/{REGISTRATION_ARCHIVE}'
REGISTRATION_BYTES = 298358
REGISTRATION_SHA256 = '77eacc0390d4220cd63d53bc96486cd44fd398bbe45b744c39db661d54704c53'
REGISTRATION_KERNELS = (
    '5b65495f5061e836ac5fae3abcf33664ac386f1cd8a341badad298b3806714a7',
    'ae8b7eb892c285dfa21961abeed7d6df9cd4330d21f9a209c10feec7df159909',
)
KernelPreset = Literal['1.5.9', '1.5.20-v1', '1.5.20-v2']
PRESET_KERNELS = dict(zip(('1.5.9', '1.5.20-v1', '1.5.20-v2'), (None, *REGISTRATION_KERNELS), strict=True))
