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
    """覆盖验收顺序、纯 1.6.1 资产校验、V2 依赖守卫、回滚预检、纯 1.6.1 回装同步重建与历史回退清单兼容。"""

    def setUp(self) -> None:
        """建立独立的同批引用。@return 无。"""
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.manifest = Path(temporary.name) / 'manifest.json'
        self.asset_1520 = {'available': True, 'source_version': CANDIDATE_VERSION,
                           'bytes': CANDIDATE_BYTES, 'sha256': CANDIDATE_SHA256}
        self.asset_161 = {'available': True, 'source_version': CANDIDATE_161_VERSION,
                          'bytes': CANDIDATE_161_BYTES, 'sha256': CANDIDATE_161_SHA256}
        self.value = {
            'agy_auth': dict(self.asset_161),
            'agy_native_161_candidate': dict(self.asset_161),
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
        """能力声明缺失（含缺 1.6.1）、仍声明已退役 1.5.20/1.5.9 或携带 agy_native_candidate 时，发行验收保持零容器启动。@return 无。"""
        cases = [
            {name: value for name, value in self.value.items() if name != 'agy_auth'},
            {name: value for name, value in self.value.items() if name != 'agy_native_161_candidate'},
            {**self.value, 'agy_auth': dict(self.asset_1520)},
            {**self.value, 'agy_native_candidate': dict(self.asset_1520)},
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
        """账号镜像验收核对纯 1.6.1 执行体、GIF/PDF 解码、同形体规则、登记归档，并强制断言 /usr/local/bin/agy-1.5.20 与 1.5.9 缺失。@return 无。"""
        with patch.object(verifier.manage, 'inspect_images'), patch.object(verifier.manage, 'command') as command, \
                patch.object(verifier, 'native_probe', return_value={'passed': True}):
            self.assertTrue(verifier.verify_images(self.manifest)['passed'])
        self.assertEqual(command.call_count, 2)
        control, account = [call.args[-1] for call in command.call_args_list]
        self.assertNotIn(CANDIDATE_BINARY, control)
        self.assertNotIn(CANDIDATE_161_BINARY, control)
        self.assertNotIn(REGISTRATION_IMAGE_PATH, control)
        self.assertIn(f'assert not Path({CANDIDATE_BINARY!r}).exists()', account)
        self.assertNotIn(CANDIDATE_SHA256, account)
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
        """宿主机镜像校验核对纯 1.6.1 标签、兼容历史 1.5.20/1.5.9 清单，拒绝缺失 1.6.1 标签的清单。@return 无。"""
        def run_case(auth_asset: dict, label_sha: str, candidate_label: str,
                     *, include_1520: bool = True, include_161: bool = False, label_161: str = '') -> None:
            manifest = {
                'schema': 3, 'layout_version': 2, 'release': 'ci-1-1', 'parent_revision': 'p' * 40, 'gateway_revision': 'g' * 40,
                'credential_ownership_protocol': 1, 'system_update_protocol': 1,
                'agy_auth': auth_asset,
                **({'agy_native_candidate': dict(self.asset_1520)} if include_1520 else {}),
                **({'agy_native_161_candidate': dict(self.asset_161)} if include_161 else {}),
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
                        CANDIDATE_161_LABEL: label_161,
                    })
                    if candidate_label:
                        labels[CANDIDATE_LABEL] = candidate_label
                return json.dumps([{'Id': manifest['images'][role]['digest'], 'Config': {'Labels': labels}}])

            with patch.object(verifier.manage, 'command', side_effect=fake_command):
                verifier.manage.inspect_images(verifier.manage._manifest_values(self.manifest))

        legacy_auth = {'available': True, 'source_version': '1.5.9',
                       'bytes': LEGACY_SOURCE_BYTES, 'sha256': LEGACY_SOURCE_SHA256}
        # 阶段 2 纯 1.6.1 清单、阶段 1 过渡双执行体、历史 1.5.20 与 1.5.9 回退清单均应通过只读核验。
        run_case(self.asset_161, CANDIDATE_161_SHA256, '',
                 include_1520=False, include_161=True, label_161='agy_tui')
        run_case(self.asset_1520, CANDIDATE_SHA256, 'agy_tui', include_161=True, label_161='agy_tui')
        run_case(self.asset_1520, CANDIDATE_SHA256, 'agy_tui', include_161=False, label_161='')
        run_case(legacy_auth, LEGACY_SOURCE_SHA256, 'agy,agy_tui', include_161=False, label_161='')
        with self.assertRaisesRegex(ValueError, '1.6.1 候选执行能力'):
            run_case(self.asset_1520, CANDIDATE_SHA256, 'agy_tui', include_161=True, label_161='')
        with self.assertRaisesRegex(ValueError, '1.6.1 候选执行能力'):
            run_case(self.asset_161, CANDIDATE_161_SHA256, '',
                     include_1520=False, include_161=True, label_161='')
        for rejected in ('agy', ''):
            with self.subTest(rejected=rejected):
                with self.assertRaisesRegex(ValueError, '1.5.20 候选执行能力'):
                    run_case(self.asset_1520, CANDIDATE_SHA256, rejected)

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
        """显式要求 1.6.1 但缺失 V3_AGY_NATIVE_161_ASSET 或传入已退役 1.5.20 时，manage.build 必须在打包登记包和 Docker 构建前报错。@return 无。"""
        import os
        import agy_artifact
        import manage

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = root / 'manifest.json'

            def fake_command(*args, **_kwargs):
                if args[:2] == ('git', 'rev-parse'):
                    return '0' * 40 + '\n'
                if args[:2] == ('git', 'status'):
                    return ''
                raise AssertionError(f'校验未通过时不得继续执行构建命令: {args}')

            with patch.dict(os.environ, {}, clear=True), \
                    patch.object(manage, '_build_arguments', return_value=['docker', 'build']), \
                    patch.object(manage, 'command', side_effect=fake_command), \
                    patch.object(manage, 'stage_asset', return_value={'version': '1', 'sha256': 'b' * 64, 'bytes': 1}), \
                    patch.object(agy_artifact, 'prepare_registration', side_effect=AssertionError('不应执行登记包构建')):
                with self.assertRaisesRegex(ValueError, 'V3_AGY_NATIVE_161_ASSET'):
                    manage.build('ci-missing-161', manifest, prebuilt=False, agy_candidate_version='1.6.1')
                with self.assertRaisesRegex(ValueError, '候选版本无效'):
                    manage.build('ci-retired-1520', manifest, prebuilt=False, agy_candidate_version='1.5.20')
            self.assertFalse(manifest.exists())

    def test_manage_build_emits_pure_161_manifest_and_build_args_without_1520(self):
        """manage.build 仅传递 1.6.1 构建参数并生成无 agy_native_candidate 的纯 1.6.1 清单。@return 无。"""
        import hashlib
        import agy_artifact
        import build_tui_kernel
        import manage
        import package_tui_kernel
        from native_release_record import IMAGE_LABEL
        from tui_kernel_catalog import ABI as TUI_KERNEL_ABI
        from tui_kernel_update import KERNEL_LABEL
        from types import SimpleNamespace

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = root / 'manifest.json'
            docker_calls = []
            runtime_identity = {'sha256': 'b' * 64, 'bytes': 1}
            paired_kernel = {}

            def fake_build_kernel(_snapshot, out_dir):
                digest = '9' * 64
                (out_dir / digest).mkdir(parents=True, exist_ok=True)
                return digest

            def fake_package_kernel(_snapshot, target):
                target.write_bytes(b'synthetic-kernel-zip')
                digest = '9' * 64
                paired_kernel.update({
                    'abi': TUI_KERNEL_ABI,
                    'manifest_sha256': digest,
                    'size': target.stat().st_size,
                    'sha256': hashlib.sha256(target.read_bytes()).hexdigest(),
                })
                return digest

            def fake_command(*args, **_kwargs):
                if args[:2] == ('git', 'rev-parse'):
                    return '0' * 40 + '\n'
                if args[:2] == ('git', 'status'):
                    return ''
                if args[:2] == ('docker', 'build'):
                    docker_calls.append(args)
                    return ''
                if args[:3] == ('docker', 'image', 'inspect'):
                    role = 'control' if 'control' in args[3] else 'account'
                    labels = {'vibebench.cli-scratchpad-storage': '1'} if role == 'control' else {
                        'vibebench.cli-scratchpad-protocol': '1',
                        'vibebench.tui-kernel-abi': TUI_KERNEL_ABI,
                        KERNEL_LABEL: json.dumps(paired_kernel, separators=(',', ':')),
                        IMAGE_LABEL: json.dumps(runtime_identity, separators=(',', ':')),
                    }
                    return json.dumps([{'Id': 'sha256:' + ('1' if role == 'control' else '2') * 64,
                                        'Size': 1234, 'Os': 'linux', 'Architecture': 'amd64',
                                        'Config': {'Labels': labels}}])
                raise AssertionError(f'unexpected command: {args}')

            with patch.object(manage, '_build_arguments', return_value=['docker', 'build']), \
                    patch.object(manage, 'command', side_effect=fake_command), \
                    patch.object(manage, '_image_config_digest', return_value='sha256:' + '3' * 64), \
                    patch.object(manage, 'stage_asset', return_value={'version': '1', **runtime_identity}), \
                    patch.object(manage, 'stage_native_candidate',
                                 return_value=(dict(self.asset_161), dict(self.asset_161))) as stage_fn, \
                    patch.object(manage, 'restore_upstream_checkout_bytes'), \
                    patch.object(manage, '_build_source_digests', return_value=('4' * 64, '5' * 64)), \
                    patch.object(manage, 'deduplicate_immutable_tree'), \
                    patch.object(manage.subprocess, 'run', return_value=SimpleNamespace(returncode=1)), \
                    patch.object(agy_artifact, 'prepare_registration') as prep_reg, \
                    patch.object(build_tui_kernel, 'build', side_effect=fake_build_kernel), \
                    patch.object(package_tui_kernel, 'package_kernel', side_effect=fake_package_kernel):
                manage.build('ci-pure-161', manifest, prebuilt=False, agy_candidate_version='1.6.1')
            stage_fn.assert_called_once()
            prep_reg.assert_called_once()
            self.assertEqual(2, len(docker_calls))
            for call_args in docker_calls:
                joined = ' '.join(call_args)
                self.assertNotIn('V3_AGY_NATIVE_CANDIDATE_', joined)
                self.assertIn(f'V3_AGY_NATIVE_161_SHA256={CANDIDATE_161_SHA256}', joined)
                self.assertIn('V3_AGY_NATIVE_161_BACKENDS=agy_tui', joined)
            emitted = json.loads(manifest.read_text())
            self.assertEqual(self.asset_161, emitted['agy_auth'])
            self.assertEqual(self.asset_161, emitted['agy_native_161_candidate'])
            self.assertNotIn('agy_native_candidate', emitted)

    def test_dockerfile_and_dockerignore_physically_exclude_1520_and_bind_tui_deps_to_161(self):
        """静态守卫：Dockerfile 与 dockerignore 物理剔除 agy-1.5.20、旧构建参数与 1520 标签，且依赖门控绑定 1.6.1。@return 无。"""
        root = Path(__file__).resolve().parents[2]
        dockerfile = (root / 'images/v3/Dockerfile').read_text(encoding='utf-8')
        dockerignore = (root / 'images/v3/Dockerfile.dockerignore').read_text(encoding='utf-8')
        self.assertNotIn('V3_AGY_NATIVE_CANDIDATE_', dockerfile)
        self.assertNotIn('vibebench.agy-runtime-1520-candidates', dockerfile)
        self.assertIn('test ! -e /usr/local/bin/agy-1.5.20', dockerfile)
        self.assertIn('if [ -n "$V3_AGY_NATIVE_161_BACKENDS" ]; then', dockerfile)
        self.assertIn('vibebench.agy-runtime-source-sha256=$V3_AGY_NATIVE_161_SHA256', dockerfile)
        self.assertIn('vibebench.agy-auth-source-sha256=$V3_AGY_NATIVE_161_SHA256', dockerfile)
        self.assertNotIn('!agy-native-candidate/agy-1.5.20', dockerignore)
        self.assertIn('!agy-native-candidate/agy-1.6.1', dockerignore)

    def test_pure_161_downgrade_to_dual_binary_target_disables_local_rollout_while_upgrades_stay_rolling(self):
        """P1-1 回归：纯 1.6.1 切回历史双执行体目标时禁止本机后台滚动改为同步重建；正向升至纯 1.6.1 与后续升级保持滚动快切。@return 无。"""
        host = object.__new__(host_mod.HostDeployment)
        ctl = {'Id': 'sha256:ctl', 'Config': {'Labels': {
            'vibebench.local-account-rollout': '1',
            'vibebench.tui-kernel-rollout': '1',
        }}}
        acc_dual = {'Id': 'sha256:acc-dual', 'Config': {'Labels': {
            CANDIDATE_LABEL: 'agy_tui',
            CANDIDATE_161_LABEL: 'agy_tui',
        }}}
        acc_pure_161_a = {'Id': 'sha256:acc-161-a', 'Config': {'Labels': {
            CANDIDATE_161_LABEL: 'agy_tui',
        }}}
        acc_pure_161_b = {'Id': 'sha256:acc-161-b', 'Config': {'Labels': {
            CANDIDATE_161_LABEL: 'agy_tui',
        }}}
        sel_a = {'selection': {'control': {'reference': 'ctl:a'}, 'account': {'reference': 'acc:a'}}}
        sel_b = {'selection': {'control': {'reference': 'ctl:b'}, 'account': {'reference': 'acc:b'}}}

        # 1. 阶段 1（双执行体）→ 阶段 2（纯 1.6.1）：允许本机后台滚动。
        with patch.object(host, 'verify_images', side_effect=[{'control': ctl, 'account': acc_dual},
                                                              {'control': ctl, 'account': acc_pure_161_a}]):
            self.assertTrue(host.supports_local_rollout(sel_a, sel_b))
        # 2. 阶段 2（纯 1.6.1）→ 后续纯 1.6.1：允许本机后台滚动。
        with patch.object(host, 'verify_images', side_effect=[{'control': ctl, 'account': acc_pure_161_a},
                                                              {'control': ctl, 'account': acc_pure_161_b}]):
            self.assertTrue(host.supports_local_rollout(sel_a, sel_b))
        # 3. 阶段 2（纯 1.6.1）→ 历史双执行体（如 v1.68.0）：关闭本机后台滚动，强制同步重建后再开放准入。
        with patch.object(host, 'verify_images', side_effect=[{'control': ctl, 'account': acc_pure_161_a},
                                                              {'control': ctl, 'account': acc_dual}]):
            self.assertFalse(host.supports_local_rollout(sel_a, sel_b))

        # 4. 沿真实 SystemUpdater._execute 与 HostDeployment.supports_local_rollout 执行历史 install 与 rollback：
        #    两条入口均调用同步 update_environments 而非 stage_local_rollout，确保旧控制端接管前完成本机账号重建。
        from collections import deque
        from contextlib import nullcontext
        import threading
        import system_updater as updater_mod
        from unittest.mock import MagicMock

        for action in ('install', 'rollback'):
            with self.subTest(action=action):
                updater = object.__new__(updater_mod.SystemUpdater)
                updater.root = self.manifest.parent
                updater.lock = threading.RLock()
                updater.policy = {'schema_version': 1, 'deployment': 'test'}
                updater.state = {'revision': 'rev-1', 'history': [], 'current': sel_a,
                                 'active_operation': 'op-1', 'account_rollout_operation': None}
                updater._events = deque()
                updater._event_lock = threading.Lock()
                updater._event_cond = threading.Condition(updater._event_lock)
                updater._event_seq = 0
                updater._sse_subscribers = 0
                backend = MagicMock()
                events = []
                backend.fast_transition.return_value = True

                def real_supports_rollout(orig, target):
                    with patch.object(host, 'verify_images', side_effect=[
                        {'control': ctl, 'account': acc_pure_161_a},
                        {'control': ctl, 'account': acc_dual},
                    ]):
                        return host.supports_local_rollout(orig, target)

                running_agy = {
                    'environment_id': 'a' * 32, 'platform': 'antigravity', 'gateway_account_id': 7,
                    'generation': 3, 'node_kind': 'local',
                    'roles': {role: {'state': 'running', 'image_id': acc_pure_161_a['Id']}
                              for role in ('network', 'cli', 'sender')},
                }
                backend.supports_local_rollout.side_effect = real_supports_rollout
                backend.capture.return_value = {'environments': [running_agy], 'nodes': []}
                backend.drained.return_value = {'ready': True, 'blockers': []}
                backend.plan_tui_kernel.return_value = None
                backend.prepare.side_effect = lambda *_a, **_kw: events.append('prepare')
                backend.verify_prepared.side_effect = lambda *_a, **_kw: events.append('verify_prepared')
                backend.switch.side_effect = lambda *_a, **_kw: events.append('switch')
                backend.update_environments.side_effect = lambda *_a, **_kw: events.append('update_environments')
                backend.health.side_effect = lambda *_a, **_kw: events.append('health')
                backend.release.side_effect = lambda *_a, **_kw: events.append('release')
                backend.prefetch_nodes = None
                backend.resume_nodes = None
                backend.prepare_nodes = None
                backend.validate_settled_switch = None
                updater.backend = backend
                updater._stop_active_prefetch = lambda: None
                updater.cleanup_idle_images = lambda *_a, **_kw: None
                updater._cancelled = lambda _op: False
                updater._phase = lambda op, phase, **_kw: op.__setitem__('phase', phase)
                updater._record = lambda _op: None
                updater._acquire_update_storage = lambda: None
                updater._pending_tui_kernel = lambda _sel: None
                updater._retention_change = nullcontext
                updater._start_post_install_cleanup = lambda: None
                updater._start_rollout = lambda: None
                updater._finish = lambda *_a, **_kw: None
                target_sel = {'release': {'release': 'system-ci-old', 'schema_version': 1},
                              'selection': {'control': {'reference': 'ctl:b'}, 'account': {'reference': 'acc:b'}}}
                # 严格遵循真实合同：仅 install 允许携带 prepared_operation_id，rollback 不携带。
                request_payload = {'drain_timeout_seconds': 60}
                if action == 'install':
                    request_payload['prepared_operation_id'] = 'prep-1'
                operation = {
                    'operation_id': 'op-1', 'action': action, 'phase': 'preparing',
                    'target_release': 'system-ci-old',
                    'original': {'release': {'release': 'system-ci-new'}, **sel_a},
                    'target': target_sel['release'], 'selected': target_sel,
                    'request': request_payload,
                }
                updater._execute(operation)
                self.assertEqual(operation['phase'], 'succeeded')
                self.assertFalse(operation['rolling_accounts'])
                self.assertEqual(events, [
                    'verify_prepared' if action == 'install' else 'prepare',
                    'switch', 'update_environments', 'health', 'release',
                ])
                backend.stage_local_rollout.assert_not_called()

