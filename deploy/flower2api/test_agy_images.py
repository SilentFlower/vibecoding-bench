"""检查镜像验收绑定正式清单、验证 V2 运行依赖，并核对历史 1.5.9 回退清单兼容。"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agy_artifact import REGISTRATION_IMAGE_PATH, REGISTRATION_SHA256
from agy_auth import (
    CANDIDATE_161_BINARY, CANDIDATE_161_BYTES, CANDIDATE_161_LABEL, CANDIDATE_161_SHA256, CANDIDATE_161_VERSION,
    CANDIDATE_BINARY, CANDIDATE_BYTES, CANDIDATE_LABEL, CANDIDATE_SHA256, CANDIDATE_VERSION,
    LEGACY_BINARY, LEGACY_SOURCE_BYTES, LEGACY_SOURCE_SHA256,
)
from agy_kernel_release import PRESET_KERNELS
import system_update_host as host_mod
import verify_agy_images as verifier


class AgyImageTests(unittest.TestCase):
    """覆盖验收顺序、1.5.20/1.6.1 双资产校验、V2 依赖守卫、回滚预检与历史回退清单兼容。"""

    def setUp(self) -> None:
        """建立独立的同批引用。@return 无。"""
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.manifest = Path(temporary.name) / 'manifest.json'
        asset = {'available': True, 'source_version': CANDIDATE_VERSION,
                 'bytes': CANDIDATE_BYTES, 'sha256': CANDIDATE_SHA256}
        asset_161 = {'available': True, 'source_version': CANDIDATE_161_VERSION,
                     'bytes': CANDIDATE_161_BYTES, 'sha256': CANDIDATE_161_SHA256}
        self.value = {
            'agy_auth': dict(asset),
            'agy_native_candidate': dict(asset),
            'agy_native_161_candidate': dict(asset_161),
            'images': {role: {'reference': 'synthetic-' + role} for role in ('control', 'account')},
        }
        self.manifest.write_text(json.dumps(self.value))

    def test_checks_actual_package_before_both_native_exit_modes(self) -> None:
        """两个角色只用镜像自带目录，仅执行唯一现役 1.6.1 原生正常与异常退出验收。@return 无。"""
        with patch.object(verifier.manage, 'inspect_images') as inspect, patch.object(verifier.manage, 'command') as command, \
                patch.object(verifier, 'native_probe', return_value={'passed': True, 'model_submissions': 0}) as probe:
            result = verifier.verify_images(self.manifest)
        inspect.assert_called_once()
        self.assertEqual(2, command.call_count)
        for call in command.call_args_list:
            self.assertIn('none', call.args)
            self.assertNotIn('-v', call.args)
        self.assertIn('PYTHONPATH=/opt/v3/python:/usr/local/bin', command.call_args_list[1].args)
        self.assertEqual(2, probe.call_count)
        self.assertEqual(probe.call_args_list[0].kwargs, {'image_package': True, 'preset': '1.6.1-v2'})
        self.assertEqual(probe.call_args_list[1].kwargs, {'crash': True, 'image_package': True, 'preset': '1.6.1-v2'})
        self.assertTrue(result['passed'])

    def test_missing_or_legacy_auth_asset_stops_before_any_container(self) -> None:
        """能力声明缺失（含缺 1.6.1）或仍声明已退役 1.5.9 时，发行验收保持零容器启动。@return 无。"""
        cases = [
            {name: value for name, value in self.value.items() if name != 'agy_auth'},
            {name: value for name, value in self.value.items() if name != 'agy_native_161_candidate'},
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
        """账号镜像验收核对 1.5.20 与 1.6.1 双执行体、GIF 解码、同形体规则、登记归档及退役制品已清除。@return 无。"""
        with patch.object(verifier.manage, 'inspect_images'), patch.object(verifier.manage, 'command') as command, \
                patch.object(verifier, 'native_probe', return_value={'passed': True}):
            self.assertTrue(verifier.verify_images(self.manifest)['passed'])
        self.assertEqual(command.call_count, 2)
        control, account = [call.args[-1] for call in command.call_args_list]
        self.assertNotIn(CANDIDATE_BINARY, control)
        self.assertNotIn(CANDIDATE_161_BINARY, control)
        self.assertNotIn(REGISTRATION_IMAGE_PATH, control)
        self.assertIn(CANDIDATE_BINARY, account)
        self.assertIn(CANDIDATE_SHA256, account)
        self.assertIn(CANDIDATE_161_BINARY, account)
        self.assertIn(CANDIDATE_161_SHA256, account)
        self.assertIn(REGISTRATION_IMAGE_PATH, account)
        self.assertIn(REGISTRATION_SHA256, account)
        self.assertIn(verifier.HOMOGLYPH_RULE_PATH, account)
        self.assertIn(verifier.HOMOGLYPH_RULE_SHA256, account)
        self.assertIn('format="GIF"', account)
        self.assertIn('decoded.seek(index)', account)
        self.assertIn('format="PNG"', account)
        self.assertIn('pdf_render.py', account)
        self.assertIn('"-I", "-B"', account)
        self.assertIn('(total_pages, render_count) == (2, 2)', account)
        self.assertIn(LEGACY_BINARY, account)
        self.assertIn('observer-c', account)
        compile(account, '<account-verify>', 'exec')

    def test_inspect_images_accepts_dual_161_and_legacy_manifests_and_rejects_missing_161_label(self) -> None:
        """宿主机镜像校验核对 1.6.1 标签、兼容历史 1.5.20/1.5.9 清单，拒绝缺失 1.6.1 标签的双版本清单。@return 无。"""
        def run_case(auth_asset: dict, label_sha: str, candidate_label: str,
                     *, include_1520: bool = True, include_161: bool = False, label_161: str = '') -> None:
            manifest = {
                'schema': 3, 'layout_version': 2, 'release': 'ci-1-1', 'parent_revision': 'p' * 40, 'gateway_revision': 'g' * 40,
                'credential_ownership_protocol': 1, 'system_update_protocol': 1,
                'agy_auth': auth_asset,
                **({'agy_native_candidate': self.value['agy_native_candidate']} if include_1520 else {}),
                **({'agy_native_161_candidate': self.value['agy_native_161_candidate']} if include_161 else {}),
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
                        CANDIDATE_161_LABEL: label_161,
                    })
                return json.dumps([{'Id': manifest['images'][role]['digest'], 'Config': {'Labels': labels}}])

            with patch.object(verifier.manage, 'command', side_effect=fake_command):
                verifier.manage.inspect_images(verifier.manage._manifest_values(self.manifest))

        legacy_auth = {'available': True, 'source_version': '1.5.9',
                       'bytes': LEGACY_SOURCE_BYTES, 'sha256': LEGACY_SOURCE_SHA256}
        # 阶段 1 过渡双执行体、未来阶段 2 纯 1.6.1 清单、历史 1.5.20 与 1.5.9 回退清单均应通过核验。
        run_case(self.value['agy_auth'], CANDIDATE_SHA256, 'agy_tui', include_161=True, label_161='agy_tui')
        run_case(self.value['agy_native_161_candidate'], CANDIDATE_161_SHA256, '',
                 include_1520=False, include_161=True, label_161='agy_tui')
        run_case(self.value['agy_auth'], CANDIDATE_SHA256, 'agy_tui', include_161=False, label_161='')
        run_case(legacy_auth, LEGACY_SOURCE_SHA256, 'agy,agy_tui', include_161=False, label_161='')
        with self.assertRaisesRegex(ValueError, '1.6.1 候选执行能力'):
            run_case(self.value['agy_auth'], CANDIDATE_SHA256, 'agy_tui', include_161=True, label_161='')
        with self.assertRaisesRegex(ValueError, '1.6.1 候选执行能力'):
            run_case(self.value['agy_native_161_candidate'], CANDIDATE_161_SHA256, '',
                     include_1520=False, include_161=True, label_161='')
        for rejected in ('agy', ''):
            with self.subTest(rejected=rejected):
                with self.assertRaisesRegex(ValueError, '1.5.20 候选执行能力'):
                    run_case(self.value['agy_auth'], CANDIDATE_SHA256, rejected)

    def test_rollback_precheck_blocks_stopped_startup_and_pending_161_accounts(self) -> None:
        """回滚到不含 1.6.1 的旧镜像前，必须拦住已停机账号、首启配置与待切/错误记录中的 1.6.1 绑定。@return 无。"""
        with tempfile.TemporaryDirectory() as root_str:
            root = Path(root_str)
            host = object.__new__(host_mod.HostDeployment)
            host.data = root
            selected = {'selection': {'account': {'reference': 'old-account:v3-ci-1-1'}}}
            old_img = {'Config': {'Labels': {CANDIDATE_LABEL: 'agy_tui'}}}
            new_img = {'Config': {'Labels': {CANDIDATE_LABEL: 'agy_tui', CANDIDATE_161_LABEL: 'agy_tui'}}}

            # 1. 无 1.6.1 账号时允许回滚（不触发 verify_images）。
            with patch.object(host, 'verify_images', side_effect=AssertionError('should not inspect')) as verify:
                host._require_agy_161_target_support(selected)
                verify.assert_not_called()

            # 2. 已停机账号 sender.json 指向 1.6.1，必须拦住旧镜像并放行含 1.6.1 标签的新镜像。
            env1 = root / 'bench/environments' / ('a' * 32)
            (env1 / 'runtime/sender').mkdir(parents=True)
            (env1 / 'runtime/sender/sender.json').write_text(json.dumps({
                'binding': {'account_id': 11},
                'agy': {'source_sha256': CANDIDATE_161_SHA256, 'binary_path': CANDIDATE_161_BINARY,
                        'module_root': f"/run/v3/agy-kernels/{PRESET_KERNELS['1.6.1-v2']}"},
            }))
            # 3. 另有未首启环境（agy-kernel-startup.json）与错误态待切记录指向 1.6.1-v2。
            env2 = root / 'bench/environments' / ('b' * 32)
            (env2 / 'runtime').mkdir(parents=True)
            (env2 / 'runtime/agy-kernel-startup.json').write_text(json.dumps({
                'account_id': 22, 'generation': 1, 'release': 'ci-2-1',
                'module_root': f"/run/v3/agy-kernels/{PRESET_KERNELS['1.6.1-v2']}",
            }))
            sel_dir = root / 'bench/agy-kernel-selections'
            sel_dir.mkdir(parents=True)
            (sel_dir / ('c' * 32 + '.json')).write_text(json.dumps({
                'account_id': 33, 'preset': '1.6.1-v2', 'error': '此前切换超时',
            }))
            self.assertEqual(['#11', '#22', '#33'], host._agy_161_blocked_accounts())
            with patch.object(host, 'verify_images', return_value={'account': old_img}):
                with self.assertRaisesRegex(ValueError, '#11、#22、#33'):
                    host._require_agy_161_target_support(selected)
            with patch.object(host, 'verify_images', return_value={'account': new_img}):
                host._require_agy_161_target_support(selected)

            # 4. 首启文件残留 1.6.1 但 sender.json 已切回 1.5.20 时，不得误拦回滚（遵循 selection() 优先级）。
            (env1 / 'runtime/agy-kernel-startup.json').write_text(json.dumps({
                'account_id': 11, 'generation': 1, 'release': 'ci-2-1',
                'module_root': f"/run/v3/agy-kernels/{PRESET_KERNELS['1.6.1-v2']}",
            }))
            legacy_1520_kernel = '1' * 64
            (env1 / 'runtime/sender/sender.json').write_text(json.dumps({
                'binding': {'account_id': 11},
                'agy': {'source_sha256': CANDIDATE_SHA256, 'binary_path': CANDIDATE_BINARY,
                        'module_root': f"/run/v3/agy-kernels/{legacy_1520_kernel}"},
            }))
            (env2 / 'runtime/agy-kernel-startup.json').unlink()
            (sel_dir / ('c' * 32 + '.json')).unlink()
            self.assertEqual([], host._agy_161_blocked_accounts())
            with patch.object(host, 'verify_images', side_effect=AssertionError('should allow rollback')):
                host._require_agy_161_target_support(selected)

            # 5. 远程 SSH 节点已生效 1.6.1（中央已无待切记录）经排空快照 validate_settled_switch 必须拦截旧镜像。
            remote_envs = [{
                'node_kind': 'ssh', 'environment_id': 'd' * 32, 'gateway_account_id': 44,
                'agy_effective_kernel': {'kernel': PRESET_KERNELS['1.6.1-v2'], 'preset': '1.6.1-v2',
                                         'source_version': '1.6.1', 'backend': 'agy_tui'},
            }]
            self.assertEqual(['#44'], host._agy_161_blocked_accounts(environments=remote_envs))
            with patch.object(host, '_require_remote_agy_target_support'), \
                    patch.object(host, 'verify_images', return_value={'account': old_img}):
                with self.assertRaisesRegex(ValueError, '#44'):
                    host.validate_settled_switch({'before': {'environments': remote_envs}}, selected)

            # 6. 已迁往 SSH 节点的账号：本机残留旧 1.6.1 sender.json 不得误拦已切回 1.5.20 的远端账号；
            #    而 fast/central_only 回滚跳过远端快照时，须补拉完整快照并拦住远端 1.6.1 账号。
            import sqlite3
            db_path = root / 'bench/db.sqlite'
            with sqlite3.connect(db_path) as con:
                con.execute('CREATE TABLE cluster_nodes (id INTEGER PRIMARY KEY, kind TEXT)')
                con.execute('CREATE TABLE agy_node_assignments (account_id INTEGER, node_id INTEGER, phase TEXT)')
                con.execute("INSERT INTO cluster_nodes (id, kind) VALUES (2, 'ssh')")
                con.execute("INSERT INTO agy_node_assignments (account_id, node_id, phase) VALUES (55, 2, 'ready')")
                con.commit()
            env55 = root / 'bench/environments' / ('e' * 32)
            (env55 / 'runtime/sender').mkdir(parents=True)
            (env55 / 'runtime/sender/sender.json').write_text(json.dumps({
                'binding': {'account_id': 55},
                'agy': {'source_sha256': CANDIDATE_161_SHA256, 'binary_path': CANDIDATE_161_BINARY,
                        'module_root': f"/run/v3/agy-kernels/{PRESET_KERNELS['1.6.1-v2']}"},
            }))
            remote_55_1520 = [{
                'node_kind': 'ssh', 'environment_id': 'e' * 32, 'gateway_account_id': 55,
                'agy_effective_kernel': {'kernel': legacy_1520_kernel, 'preset': None,
                                         'source_version': '1.5.20', 'backend': 'agy_tui'},
            }]
            remote_55_161 = [{
                'node_kind': 'ssh', 'environment_id': 'e' * 32, 'gateway_account_id': 55,
                'agy_effective_kernel': {'kernel': PRESET_KERNELS['1.6.1-v2'], 'preset': '1.6.1-v2',
                                         'source_version': '1.6.1', 'backend': 'agy_tui'},
            }]
            # 远端已切回 1.5.20 且快照覆盖该账号 → 忽略本机旧残留，放行回滚。
            self.assertEqual([], host._agy_161_blocked_accounts(environments=remote_55_1520))
            with patch.object(host, 'verify_images', side_effect=AssertionError('should allow rollback')):
                host._require_agy_161_target_support(selected, environments=remote_55_1520, original={'release': 'orig'})
            # fast/central_only 跳过了远端快照（environments=[]）→ 补拉完整快照 capture(orig, False) 并拦住远端 #55。
            with patch.object(host, '_require_remote_agy_target_support'), \
                    patch.object(host, 'verify_images', return_value={'account': old_img}), \
                    patch.object(host, 'capture', return_value={'environments': remote_55_161}) as cap:
                with self.assertRaisesRegex(ValueError, '#55'):
                    host.validate_settled_switch({'original': {'release': 'orig'}, 'before': {'environments': []}}, selected)
                cap.assert_called_once_with({'release': 'orig'}, False)

    def test_rollback_precheck_guards_unified_oauth_control_label_and_unmaterialized_161_preset(self):
        """持有 Unified OAuth 凭据的账号回滚须同时校验账号镜像 1.6.1 与控制镜像 vibebench.agy-unified-oauth 标签；未落盘 1.6.1 初始预设亦受拦截。@return 无。"""
        import sqlite3
        from system_update_host import AGY_UNIFIED_OAUTH_LABEL

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'bench').mkdir(parents=True)
            (root / 'gateway').mkdir(parents=True)
            gw_db = root / 'gateway/gateway.sqlite'
            with sqlite3.connect(gw_db) as con:
                con.execute('CREATE TABLE accounts (id INTEGER PRIMARY KEY, platform TEXT, usage_data TEXT)')
                con.execute(
                    "INSERT INTO accounts (id, platform, usage_data) VALUES (?, 'antigravity', ?)",
                    (61, json.dumps({'platform': 'antigravity', 'oauth_unified': True})),
                )
                con.execute(
                    "INSERT INTO accounts (id, platform, usage_data) VALUES (?, 'antigravity', ?)",
                    (62, json.dumps({'platform': 'antigravity', 'initial_kernel_preset': '1.6.1-v2'})),
                )
                con.commit()

            host = object.__new__(host_mod.HostDeployment)
            host.data = root
            selected = {'selection': {'account': {'reference': 'acc:old'}, 'control': {'reference': 'ctl:old'}}}
            acc_old = {'Config': {'Labels': {CANDIDATE_LABEL: 'agy_tui'}}}
            acc_161 = {'Config': {'Labels': {CANDIDATE_LABEL: 'agy_tui', CANDIDATE_161_LABEL: 'agy_tui'}}}
            ctl_old = {'Config': {'Labels': {'vibebench.agy-node-sync': '1'}}}
            ctl_unified = {'Config': {'Labels': {'vibebench.agy-node-sync': '1', AGY_UNIFIED_OAUTH_LABEL: '1'}}}

            # 1. 目标账号镜像有 1.6.1，但目标控制镜像缺少 vibebench.agy-unified-oauth="1" → 必须拦截 #61！
            with patch.object(host, 'verify_images', return_value={'account': acc_161, 'control': ctl_old}):
                with self.assertRaisesRegex(ValueError, '#61.*Unified OAuth'):
                    host._require_agy_161_target_support(selected)

            # 2. 目标账号与控制镜像同时具备能力 → 放行。
            with patch.object(host, 'verify_images', return_value={'account': acc_161, 'control': ctl_unified}):
                host._require_agy_161_target_support(selected)

            # 3. 清除 #61 的 oauth_unified（模拟 1.5.20 重授清标）后，#62 尚未落盘任何环境目录仍按 initial_kernel_preset='1.6.1-v2' 拦住无 1.6.1 镜像。
            with sqlite3.connect(gw_db) as con:
                con.execute(
                    "UPDATE accounts SET usage_data=? WHERE id=61",
                    (json.dumps({'platform': 'antigravity'}),),
                )
                con.commit()
            self.assertEqual(['#62'], host._agy_161_blocked_accounts())
            with patch.object(host, 'verify_images', return_value={'account': acc_old, 'control': ctl_old}):
                with self.assertRaisesRegex(ValueError, '#62'):
                    host._require_agy_161_target_support(selected)

            # 4. #62 已在本地切回 1.5.20（写入有效 agy-kernel-startup.json）后，不再受历史 initial_kernel_preset 误拦，回滚放行。
            env62 = root / 'bench/environments' / ('6' * 32)
            (env62 / 'runtime').mkdir(parents=True)
            legacy_1520_kernel = '1' * 64
            (env62 / 'runtime/agy-kernel-startup.json').write_text(json.dumps({
                'account_id': 62, 'generation': 0, 'release': 'r1',
                'module_root': f"/run/v3/agy-kernels/{legacy_1520_kernel}",
            }))
            self.assertEqual([], host._agy_161_blocked_accounts())
            with patch.object(host, 'verify_images', side_effect=AssertionError('should allow rollback')):
                host._require_agy_161_target_support(selected)

            # 5. P0-1：尚无 oauth_unified 落库但存在未收口重授/对账操作时，回滚至缺 Unified 标签的旧控制面必须拦截。
            with sqlite3.connect(gw_db) as con:
                con.execute('CREATE TABLE account_credential_states (account_id INTEGER PRIMARY KEY, phase TEXT)')
                con.execute("INSERT INTO account_credential_states (account_id, phase) VALUES (61, 'reauth')")
                con.commit()
            with patch.object(host, 'verify_images', return_value={'account': acc_161, 'control': ctl_old}):
                with self.assertRaisesRegex(ValueError, '#61.*未收口'):
                    host._require_agy_161_target_support(selected)
            with patch.object(host, 'verify_images', return_value={'account': acc_161, 'control': ctl_unified}):
                host._require_agy_161_target_support(selected)
            with sqlite3.connect(gw_db) as con:
                con.execute("UPDATE account_credential_states SET phase='ready' WHERE account_id=61")
                con.commit()

            # 6. P1-3：远程 SSH 账号创建时带 initial_kernel_preset='1.6.1-v2'，现已在远端切回 1.5.20；
            #    fast 回滚时 validate_settled_switch 补拉远端快照并存入 operation，随后 switch() 复用该证据不误拦。
            with sqlite3.connect(root / 'bench/db.sqlite') as con:
                con.execute('CREATE TABLE cluster_nodes (id INTEGER PRIMARY KEY, kind TEXT)')
                con.execute('CREATE TABLE agy_node_assignments (account_id INTEGER, node_id INTEGER, phase TEXT)')
                con.execute("INSERT INTO cluster_nodes (id, kind) VALUES (3, 'ssh')")
                con.execute("INSERT INTO agy_node_assignments (account_id, node_id, phase) VALUES (63, 3, 'ready')")
                con.commit()
            with sqlite3.connect(gw_db) as con:
                con.execute(
                    "INSERT INTO accounts (id, platform, usage_data) VALUES (?, 'antigravity', ?)",
                    (63, json.dumps({'platform': 'antigravity', 'initial_kernel_preset': '1.6.1-v2'})),
                )
                con.commit()
            remote_63_1520 = [{
                'node_kind': 'ssh', 'environment_id': '7' * 32, 'gateway_account_id': 63,
                'agy_effective_kernel': {'kernel': legacy_1520_kernel, 'preset': None,
                                         'source_version': '1.5.20', 'backend': 'agy_tui'},
            }]
            operation = {'original': {'release': 'orig'}, 'before': {'environments': []}}
            with patch.object(host, '_require_remote_agy_target_support'), \
                    patch.object(host, 'verify_images', return_value={'account': acc_old, 'control': ctl_old}), \
                    patch.object(host, 'capture', return_value={'environments': remote_63_1520}) as cap:
                host.validate_settled_switch(operation, selected)
                cap.assert_called_once_with({'release': 'orig'}, False)
            self.assertEqual(remote_63_1520, operation.get('agy_161_verified_environments'))
            # 紧接着进入 switch()：复核 inspect_local=True 分支复用已核实远端快照，不误拦 #63。
            with patch.object(host_mod, 'docker', side_effect=[json.dumps([ctl_old]), json.dumps([acc_old])]), \
                    patch.object(host_mod, 'assert_gateway_platform_support'), \
                    patch.object(host, '_require_remote_agy_target_support'), \
                    patch.object(host, '_stage_selection', side_effect=RuntimeError('reached-stage')):
                with self.assertRaisesRegex(RuntimeError, 'reached-stage'):
                    host.switch(operation, selected)

            # 7. P1-2：网关库中 AGY 账号 usage_data 为非法 JSON 时必须 fail-closed 报错，不得静默放行。
            with sqlite3.connect(gw_db) as con:
                con.execute("UPDATE accounts SET usage_data='{bad-json' WHERE id=61")
                con.commit()
            with self.assertRaisesRegex(ValueError, '凭据状态读取失败'):
                host._require_agy_161_target_support(selected)

            # 8. P1-5：历史 v1-v4 网关库尚无 platform 列时，迁移前升级预检须识别为旧结构放行，不误报缺列失败。
            legacy_root = Path(tmp) / 'legacy'
            (legacy_root / 'bench').mkdir(parents=True)
            (legacy_root / 'gateway').mkdir(parents=True)
            with sqlite3.connect(legacy_root / 'gateway/gateway.sqlite') as con:
                con.execute('CREATE TABLE accounts (id INTEGER PRIMARY KEY, email TEXT, usage_data TEXT)')
                con.execute("INSERT INTO accounts (id, email, usage_data) VALUES (1, 'old@example.test', '{}')")
                con.commit()
            legacy_host = object.__new__(host_mod.HostDeployment)
            legacy_host.data = legacy_root
            self.assertEqual((set(), set(), set()), legacy_host._agy_gateway_usage_flags())
            with patch.object(legacy_host, 'verify_images', side_effect=AssertionError('should allow legacy upgrade')):
                legacy_host._require_agy_161_target_support(selected)

    def test_manage_build_rejects_missing_161_asset_before_registration_or_docker(self):
        """启用 AGY 构建但缺失 V3_AGY_NATIVE_161_ASSET 时，manage.build 必须在打包登记包和 Docker 构建前即刻报错。@return 无。"""
        import agy_artifact
        import manage

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = root / 'manifest.json'
            fake_candidate = {'available': True, 'source_version': '1.5.20', 'bytes': 1, 'sha256': 'a' * 64}
            fake_auth = {'available': True, 'source_version': '1.5.20', 'bytes': 1, 'sha256': 'a' * 64}

            def fake_command(*args, **_kwargs):
                if args[:2] == ('git', 'rev-parse'):
                    return '0' * 40 + '\n'
                if args[:2] == ('git', 'status'):
                    return ''
                raise AssertionError(f'缺失 1.6.1 执行体时不得继续执行构建命令: {args}')

            with patch.object(manage, '_build_arguments', return_value=['docker', 'build']), \
                    patch.object(manage, 'command', side_effect=fake_command), \
                    patch.object(manage, 'stage_asset', return_value={'version': '1', 'sha256': 'b' * 64, 'bytes': 1}), \
                    patch.object(manage, 'stage_native_candidate', return_value=(fake_auth, fake_candidate)), \
                    patch.object(manage, 'stage_native_161_candidate', return_value=None), \
                    patch.object(agy_artifact, 'prepare_registration', side_effect=AssertionError('不应执行登记包构建')):
                with self.assertRaisesRegex(ValueError, 'V3_AGY_NATIVE_161_ASSET'):
                    manage.build('ci-missing-161', manifest, prebuilt=False)
            self.assertFalse(manifest.exists())

