"""检查镜像验收绑定正式清单并显式使用镜像包。"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agy_artifact import REGISTRATION_IMAGE_PATH, REGISTRATION_SHA256
from agy_auth import CANDIDATE_BINARY, CANDIDATE_BYTES, CANDIDATE_SHA256, SOURCE_BYTES, SOURCE_SHA256
import verify_agy_images as verifier


class AgyImageTests(unittest.TestCase):
    """覆盖验收顺序和处理产物缺失的发布前拒绝。"""

    def setUp(self) -> None:
        """建立独立的同批引用。@return 无。"""
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.manifest = Path(temporary.name) / 'manifest.json'
        self.value = {'agy_auth': {'available': True, 'source_version': '1.5.9', 'bytes': SOURCE_BYTES, 'sha256': SOURCE_SHA256},
            'agy_native_candidate': {'available': True, 'source_version': '1.5.20', 'bytes': CANDIDATE_BYTES,
                'sha256': CANDIDATE_SHA256},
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

    def test_missing_asset_stops_before_any_container(self) -> None:
        """能力声明缺失时，实际容器验收也保持零启动。@return 无。"""
        for key in ('agy_auth', 'agy_native_candidate'):
            with self.subTest(key=key), patch.object(verifier.manage, 'command') as command, \
                    patch.object(verifier, 'native_probe') as probe:
                self.manifest.write_text(json.dumps({name: value for name, value in self.value.items() if name != key}))
                with self.assertRaisesRegex(ValueError, 'AGY'):
                    verifier.verify_images(self.manifest)
                command.assert_not_called()
                probe.assert_not_called()

    def test_candidate_image_checks_executable_and_registration_bundle(self) -> None:
        """账号镜像验收核对执行体和可提取的登记归档。@return 无。"""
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
        compile(account, '<account-verify>', 'exec')

    def test_inspect_images_accepts_dual_and_v2_only_candidate_labels_and_rejects_v1_only(self) -> None:
        """宿主机镜像校验同时兼容旧双后端标签与未来单 V2 标签，但拒绝仅声明 V1。@return 无。"""
        from agy_auth import CANDIDATE_LABEL

        manifest = {
            'schema': 3, 'layout_version': 2, 'release': 'ci-1-1', 'parent_revision': 'p' * 40, 'gateway_revision': 'g' * 40,
            'credential_ownership_protocol': 1, 'system_update_protocol': 1,
            'agy_auth': self.value['agy_auth'], 'agy_native_candidate': self.value['agy_native_candidate'],
            'images': {
                'control': {'reference': 'ghcr.io/silentflower/flower2api-control:v3-ci-1-1', 'digest': 'sha256:' + '1' * 64},
                'account': {'reference': 'ghcr.io/silentflower/flower2api-account:v3-ci-1-1', 'digest': 'sha256:' + '2' * 64},
            },
        }
        self.manifest.write_text(json.dumps(manifest))

        def inspect_output(candidate_label: str):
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
                        'vibebench.agy-auth-source-sha256': SOURCE_SHA256,
                        'vibebench.agy-runtime-source-sha256': SOURCE_SHA256,
                        CANDIDATE_LABEL: candidate_label,
                    })
                return json.dumps([{'Id': manifest['images'][role]['digest'], 'Config': {'Labels': labels}}])
            return fake_command

        for accepted in ('agy,agy_tui', 'agy_tui'):
            with self.subTest(label=accepted), patch.object(verifier.manage, 'command', side_effect=inspect_output(accepted)):
                verifier.manage.inspect_images(verifier.manage._manifest_values(self.manifest))
        for rejected in ('agy', ''):
            with self.subTest(rejected=rejected), patch.object(verifier.manage, 'command', side_effect=inspect_output(rejected)):
                with self.assertRaisesRegex(ValueError, '1.5.20 候选执行能力'):
                    verifier.manage.inspect_images(verifier.manage._manifest_values(self.manifest))
