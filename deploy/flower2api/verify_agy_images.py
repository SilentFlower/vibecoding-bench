"""在候选导出与正式发布前验收镜像自身的AGY模块、固定1.5.20映像、V2运行依赖和物理退出。"""
import argparse
import json
from pathlib import Path

import manage
from agy_artifact import REGISTRATION_BYTES, REGISTRATION_IMAGE_PATH, REGISTRATION_SHA256
from agy_auth import (
    CANDIDATE_161_BINARY, CANDIDATE_BINARY, CANDIDATE_VERSION, LEGACY_BINARY,
    native_161_candidate_asset_identity, native_candidate_asset_identity, require_auth_asset,
)
from verify_agy_runtime import native_probe

HOMOGLYPH_RULE_PATH = '/opt/v3/python/agy_runtime/resources/system-prompt-homoglyph-v1.json'
HOMOGLYPH_RULE_SHA256 = '5f54c46b6971a51d6199d208afecaa262e792a8a28524c4db48a9bb859106a5f'


def verify_images(manifest: Path) -> dict:
    """验证当前同批镜像。@param manifest 本地联合清单。@return 零模型镜像验收证据。"""
    value = json.loads(manifest.read_text())
    auth = require_auth_asset(value.get('agy_auth'))
    if auth['source_version'] != CANDIDATE_VERSION:
        raise ValueError('AGY 发行镜像须使用统一 1.5.20 授权执行体')
    candidate = native_candidate_asset_identity(value.get('agy_native_candidate'), builtin=value.get('agy_auth'))
    if candidate is None:
        raise ValueError('AGY 发行镜像需要 1.5.20 请求内核配套')
    candidate_161 = native_161_candidate_asset_identity(
        value.get('agy_native_161_candidate'), builtin=value.get('agy_auth'))
    if candidate_161 is None:
        raise ValueError('AGY 发行镜像需要 1.6.1 请求内核配套')
    manage.inspect_images(manage._manifest_values(manifest))
    for role in ('control', 'account'):
        path = '/app:/usr/local/bin' if role == 'control' else '/opt/v3/python:/usr/local/bin'
        probe = 'import agy_auth,agy_environment,agy_runtime.capture,agy_runtime.models'
        if role == 'account':
            probe = (
                'import io\nfrom hashlib import file_digest\nfrom pathlib import Path\n'
                'from PIL import Image\n'
                'frames = [Image.new("RGB", (4, 4), (10, 20, 30)), Image.new("RGB", (4, 4), (40, 50, 60))]\n'
                'buf = io.BytesIO()\n'
                'frames[0].save(buf, format="GIF", save_all=True, append_images=frames[1:], duration=100, disposal=2)\n'
                'buf.seek(0)\n'
                'with Image.open(buf) as decoded:\n'
                '    assert getattr(decoded, "n_frames", 1) == 2\n'
                '    for index, expected_rgb in enumerate(((10, 20, 30), (40, 50, 60))):\n'
                '        decoded.seek(index)\n'
                '        rgba = decoded.convert("RGBA")\n'
                '        assert rgba.getpixel((0, 0))[:3] == expected_rgb\n'
                '        png_buf = io.BytesIO()\n'
                '        rgba.save(png_buf, format="PNG")\n'
                '        assert png_buf.getvalue().startswith(b"\\x89PNG\\r\\n\\x1a\\n")\n'
                'from pyte import ByteStream, Screen\nscreen = Screen(4, 2)\nByteStream(screen).feed(b"ok")\n'
                'assert screen.display[0].startswith("ok")\n'
                f'rule = Path({HOMOGLYPH_RULE_PATH!r})\n'
                'assert not rule.is_symlink() and rule.is_file()\n'
                'with rule.open("rb") as stream:\n'
                f'    assert file_digest(stream, "sha256").hexdigest() == {HOMOGLYPH_RULE_SHA256!r}\n'
                f'path = Path({CANDIDATE_BINARY!r})\nassert path.stat().st_size == {candidate["bytes"]}\n'
                'with path.open("rb") as stream:\n'
                f'    assert file_digest(stream, "sha256").hexdigest() == {candidate["sha256"]!r}\n'
                f'path = Path({CANDIDATE_161_BINARY!r})\nassert path.stat().st_size == {candidate_161["bytes"]}\n'
                'with path.open("rb") as stream:\n'
                f'    assert file_digest(stream, "sha256").hexdigest() == {candidate_161["sha256"]!r}\n'
                f'path = Path({REGISTRATION_IMAGE_PATH!r})\n'
                f'assert not path.is_symlink() and path.stat().st_size == {REGISTRATION_BYTES}\n'
                'with path.open("rb") as stream:\n'
                f'    assert file_digest(stream, "sha256").hexdigest() == {REGISTRATION_SHA256!r}\n'
                f'assert not Path({LEGACY_BINARY!r}).exists()\n'
                'assert not Path("/opt/v3/python/agy_runtime/resources/observer-c").exists()\n'
                'assert not Path("/opt/v3/python/agy_runtime/resources/relocation_reclaim.so").exists()'
            )
        manage.command('docker', 'run', '--rm', '--network', 'none', '--read-only', '--cap-drop', 'ALL',
            '--security-opt', 'no-new-privileges:true', '--entrypoint', 'python3',
            '-e', 'PYTHONPATH=' + path, value['images'][role]['reference'], '-c', probe)
    account = value['images']['account']['reference']
    normal = native_probe(account, image_package=True, preset='1.5.20-v2')
    crash = native_probe(account, crash=True, image_package=True, preset='1.5.20-v2')
    normal_161 = native_probe(account, image_package=True, preset='1.6.1-v2')
    crash_161 = native_probe(account, crash=True, image_package=True, preset='1.6.1-v2')
    return {
        'passed': True, 'normal': normal, 'crash': crash,
        'normal_161': normal_161, 'crash_161': crash_161, 'real_model_requests': 0,
    }


def main() -> None:
    """读取当前镜像清单并输出验收结果。@return 无；任一检查失败保持非零状态。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--manifest', type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(verify_images(args.manifest), ensure_ascii=False))


if __name__ == '__main__':
    main()
