"""检查镜像验收绑定正式清单、验证 V2 运行依赖，并核对历史 1.5.9 回退清单兼容。"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agy_artifact import REGISTRATION_IMAGE_PATH, REGISTRATION_SHA256
from agy_auth import (
    CANDIDATE_BINARY, CANDIDATE_BYTES, CANDIDATE_LABEL, CANDIDATE_SHA256, CANDIDATE_VERSION,
    LEGACY_BINARY, LEGACY_SOURCE_BYTES, LEGACY_SOURCE_SHA256,
)
import verify_agy_images as verifier


class AgyImageTests(unittest.TestCase):
    """覆盖验收顺序、1.5.20 统一资产校验、V2 依赖守卫与历史回退清单兼容。"""

    def setUp(self) -> None:
        """建立独立的同批引用。@return 无。"""
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.manifest = Path(temporary.name) / 'manifest.json'
        asset = {'available': True, 'source_version': CANDIDATE_VERSION,
                 'bytes': CANDIDATE_BYTES, 'sha256': CANDIDATE_SHA256}
        self.value = {'agy_auth': dict(asset), 'agy_native_candidate': dict(asset),
            'images': {role: {'reference': 'synthetic-' + role} for role in ('control', 'account')}}
        self.manifest.write_text(json.dumps(self.value))

    def test_checks_actual_package_before_both_native_exit_modes(self) -> None:
        """两个角色只用镜像自带目录，原生正常与异常退出均执行。@return 无。"""
        with patch.object(verifier.manage, 'inspect_images') as inspect, patch.object(verifier.manage, 'command') as command, \
                patch.object(verifier, 'native_probe', return_value={'passed': True, 'model_submissions': 0}) as probe:
            result = verifier.verify_images(self.manifest)
        inspect.assert_called_once()
        self.assertEqual(2, command.call_count)
        for call in command.call_args_list:
            self.assertIn('none', call.args)
            self.assertNotIn('-v', call.args)
        self.assertIn('PYTHONPATH=/opt/v3/python:/usr/local/bin', command.call_args_list[1].args)
        self.assertEqual(probe.call_args_list[0].kwargs, {'image_package': True})
        self.assertEqual(probe.call_args_list[1].kwargs, {'crash': True, 'image_package': True})
        self.assertTrue(result['passed'])

    def test_missing_or_legacy_auth_asset_stops_before_any_container(self) -> None:
        """能力声明缺失或仍声明已退役 1.5.9 时，发行验收保持零容器启动。@return 无。"""
        cases = [
            {name: value for name, value in self.value.items() if name != 'agy_auth'},
            {name: value for name, value in self.value.items() if name != 'agy_native_candidate'},
            {**self.value, 'agy_auth': {'available': True, 'source_version': '1.5.9',
                'bytes': LEGACY_SOURCE_BYTES, 'sha256': LEGACY_SOURCE_SHA256}},
        ]
        for index, payload in enumerate(cases):
            with self.subTest(case=index), patch.object(verifier.manage, 'command') as command, \
                    patch.object(verifier, 'native_probe') as probe:
                self.manifest.write_text(json.dumps(payload))
                with self.assertRaisesRegex(ValueError, 'AGY'):
                    verifier.verify_images(self.manifest)
                command.assert_not_called()
                probe.assert_not_called()

    def test_candidate_image_checks_executable_pillow_homoglyph_and_no_legacy_v1(self) -> None:
        """账号镜像验收核对 1.5.20 执行体、GIF 解码、同形体规则、登记归档及退役制品已清除。@return 无。"""
        with patch.object(verifier.manage, 'inspect_images'), patch.object(verifier.manage, 'command') as command, \
                patch.object(verifier, 'native_probe', return_value={'passed': True}):
            self.assertTrue(verifier.verify_images(self.manifest)['passed'])
        self.assertEqual(command.call_count, 2)
        control, account = [call.args[-1] for call in command.call_args_list]
        self.assertNotIn(CANDIDATE_BINARY, control)
        self.assertNotIn(REGISTRATION_IMAGE_PATH, control)
        self.assertIn(CANDIDATE_BINARY, account)
        self.assertIn(CANDIDATE_SHA256, account)
        self.assertIn(REGISTRATION_IMAGE_PATH, account)
        self.assertIn(REGISTRATION_SHA256, account)
        self.assertIn(verifier.HOMOGLYPH_RULE_PATH, account)
        self.assertIn(verifier.HOMOGLYPH_RULE_SHA256, account)
        self.assertIn('format="GIF"', account)
        self.assertIn('decoded.seek(index)', account)
        self.assertIn('format="PNG"', account)
        self.assertIn(LEGACY_BINARY, account)
        self.assertIn('observer-c', account)
        compile(account, '<account-verify>', 'exec')

    def test_inspect_images_accepts_new_1520_and_legacy_159_manifests_and_rejects_v1_only(self) -> None:
        """宿主机镜像校验同时接受新版 1.5.20/agy_tui 与历史 1.5.9/agy,agy_tui 清单，但拒绝仅声明 V1。@return 无。"""
        def run_case(auth_asset: dict, label_sha: str, candidate_label: str) -> None:
            manifest = {
                'schema': 3, 'layout_version': 2, 'release': 'ci-1-1', 'parent_revision': 'p' * 40, 'gateway_revision': 'g' * 40,
                'credential_ownership_protocol': 1, 'system_update_protocol': 1,
                'agy_auth': auth_asset, 'agy_native_candidate': self.value['agy_native_candidate'],
                'images': {
                    'control': {'reference': 'ghcr.io/silentflower/flower2api-control:v3-ci-1-1', 'digest': 'sha256:' + '1' * 64},
                    'account': {'reference': 'ghcr.io/silentflower/flower2api-account:v3-ci-1-1', 'digest': 'sha256:' + '2' * 64},
                },
            }
            self.manifest.write_text(json.dumps(manifest))

            def fake_command(*args, **kwargs):
                ref = args[-1]
                role = 'control' if 'control' in ref else 'account'
                labels = {
                    'vibebench.product': 'v3', 'vibebench.role': role, 'vibebench.release': 'ci-1-1',
                    'vibebench.parent-revision': 'p' * 40, 'vibebench.gateway-revision': 'g' * 40,
                    'vibebench.isolation-version': '2', 'vibebench.credential-ownership-protocol': '1',
                    'vibebench.system-update-protocol': '1', 'vibebench.agy-runtime-protocol': '1',
                }
                if role == 'account':
                    labels.update({
                        'vibebench.agy-auth-source-sha256': label_sha,
                        'vibebench.agy-runtime-source-sha256': label_sha,
                        CANDIDATE_LABEL: candidate_label,
                    })
                return json.dumps([{'Id': manifest['images'][role]['digest'], 'Config': {'Labels': labels}}])

            with patch.object(verifier.manage, 'command', side_effect=fake_command):
                verifier.manage.inspect_images(verifier.manage._manifest_values(self.manifest))

        legacy_auth = {'available': True, 'source_version': '1.5.9',
                       'bytes': LEGACY_SOURCE_BYTES, 'sha256': LEGACY_SOURCE_SHA256}
        # 新版 1.5.20 镜像（仅 agy_tui）及历史 1.5.9 回退镜像（agy,agy_tui）均应通过核验。
        run_case(self.value['agy_auth'], CANDIDATE_SHA256, 'agy_tui')
        run_case(legacy_auth, LEGACY_SOURCE_SHA256, 'agy,agy_tui')
        for rejected in ('agy', ''):
            with self.subTest(rejected=rejected):
                with self.assertRaisesRegex(ValueError, '1.5.20 候选执行能力'):
                    run_case(self.value['agy_auth'], CANDIDATE_SHA256, rejected)
