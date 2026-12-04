"""反重力产品选项及其同批发行归档的固定身份。"""

from typing import Literal

REGISTRATION_ARCHIVE = 'agy-1.5.20-registered-candidates.tar.gz'
REGISTRATION_IMAGE_PATH = f'/opt/v3/agy-registration/{REGISTRATION_ARCHIVE}'
REGISTRATION_BYTES = 276021
REGISTRATION_SHA256 = '8d2447098194fcc118036018c7323824441b94ecaf3f65732e5a98b8a3fd5425'
REGISTRATION_KERNELS = (
    'b0d7be90aac8de8e8e50f878d446e99b409afa5c4020a9551fd0c9b6599d5e74',
    '40280828a1f0a8f143ccc04fb4140adff2b61948606fc159a71657b9e2e77f3f',
)
KernelPreset = Literal['1.5.9', '1.5.20-v1', '1.5.20-v2']
PRESET_KERNELS = dict(zip(('1.5.9', '1.5.20-v1', '1.5.20-v2'), (None, *REGISTRATION_KERNELS), strict=True))
