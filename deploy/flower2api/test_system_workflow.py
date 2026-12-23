"""校验实际工作流的事件、权限与发布步骤边界。"""
import unittest
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from source_layout import source_path

import yaml
from install_system_updater import SOURCE_FILES


ROOT = Path(__file__).resolve().parents[2]


class WorkflowTests(unittest.TestCase):
    """对真实 YAML 验证构建零发布和手动发行前置条件。"""

    def workflow(self, filename: str) -> dict:
        """读取 YAML，保留 on 与布尔字面值。

        :param filename: 精确工作流文件名。
        :return: 解析后的结构。
        """
        return yaml.load((ROOT / '.github/workflows' / filename).read_text(), Loader=yaml.BaseLoader)

    def background_join(self, steps: list, name: str) -> int:
        """定位后台检查的收口步骤并核对失败语义。

        :param steps: 作业步骤。
        :param name: 后台检查名。
        :return: 收口步骤序号。
        """
        index = next(i for i, step in enumerate(steps)
            if f'test "$(cat "$RUNNER_TEMP/{name}.status" 2>/dev/null)" = 0' in step.get('run', ''))
        start = next(i for i, step in enumerate(steps) if f'> "$RUNNER_TEMP/{name}.log" 2>&1 < /dev/null &' in step.get('run', ''))
        # 退出码先写临时文件再改名，收口只会读到完整状态；日志无论成败都原样输出。
        self.assertIn(f'mv "$RUNNER_TEMP/{name}.status.tmp" "$RUNNER_TEMP/{name}.status"', steps[start]['run'])
        # 后台检查自身总耗时与退出码写入日志，收口时原样输出，供新旧发布逐段对照。
        self.assertIn(f'"event":"flower2api-background-check","check":"{name}"', steps[start]['run'])
        self.assertLess(steps[start]['run'].index('flower2api-background-check'), steps[start]['run'].index('.status.tmp"\n'))
        self.assertIn(f'cat "$RUNNER_TEMP/{name}.log"', steps[index]['run'])
        for step in (steps[start], steps[index]):
            self.assertNotIn('continue-on-error', step)
            self.assertNotIn('if', step)
        self.assertLess(start, index)
        return index

    def test_build_has_no_publish_permissions_secrets_or_commands(self) -> None:
        """自动或手动构建均无发布步骤及写权限。@return None。"""
        value = self.workflow('v3-build.yml')
        self.assertEqual(set(value['on']), {'push', 'pull_request', 'workflow_dispatch'})
        for event in ('push', 'pull_request'):
            self.assertEqual(value['on'][event]['branches'], ['v3', 'flower2api'])
        self.assertEqual(value['permissions'], {'contents': 'read'})
        for job in value['jobs'].values():
            self.assertNotIn('permissions', job)
            for step in job['steps']:
                text = str(step)
                for forbidden in ('secrets.', 'docker/login-action', 'docker push', 'gh release',
                        'publish_system_release.py', 'manage.py publish', 'git push'):
                    self.assertNotIn(forbidden, text)
        checkout = value['jobs']['build']['steps'][0]
        self.assertEqual(checkout['with']['persist-credentials'], 'false')

    def test_release_requires_explicit_input_and_same_batch_verification(self) -> None:
        """正式发布仅有手动入口，签名预检与兼容演练先于推送。@return None。"""
        value = self.workflow('v3-release.yml')
        self.assertEqual(set(value['on']), {'workflow_dispatch'})
        publish = value['on']['workflow_dispatch']['inputs']['publish']
        self.assertEqual(publish['type'], 'boolean')
        self.assertEqual(publish['default'], 'false')
        job = value['jobs']['release']
        for required in ('workflow_dispatch', 'inputs.publish', 'refs/heads/v3', 'refs/heads/flower2api',
                'SilentFlower/vibecoding-bench'):
            self.assertIn(required, job['if'])
        self.assertEqual(job['concurrency'], {'group': 'v3-signed-system-release', 'cancel-in-progress': 'false'})
        runs = [step.get('run', '') for step in job['steps']]
        preflight = next(i for i, run in enumerate(runs) if '--check-signing' in run)
        build = next(i for i, run in enumerate(runs) if 'manage.py build' in run)
        verify = next(i for i, run in enumerate(runs) if 'verify_database_compatibility.py' in run)
        publish = next(i for i, run in enumerate(runs) if 'manage.py publish' in run)
        self.assertLess(preflight, build)
        self.assertLess(build, verify)
        self.assertLess(verify, publish)
        self.assertNotIn('if [', runs[verify])
        self.assertIn('--workers 4', runs[verify])
        self.assertIn('--preserve-env=V3_SYSTEM_RELEASE_PRIVATE_KEY,GITHUB_ACTIONS,GH_TOKEN', runs[verify])
        self.assertEqual(job['steps'][verify]['env']['GH_TOKEN'], '${{ github.token }}')
        build_runs = [step.get('run', '') for step in self.workflow('v3-build.yml')['jobs']['build']['steps']]
        self.assertIn(runs[build], build_runs)
        # 合同单测在后台与缓存准备和构建同时进行，登录 GHCR 前收口；命令与日常构建一致。
        validation = next(i for i, run in enumerate(runs) if 'verify_release_tests.py --python' in run)
        for script in ('verify_database_definitions.py', 'verify_release_tests.py --python'):
            line = next(line.strip() for line in runs[validation].splitlines() if script in line)
            self.assertTrue(any(line.removesuffix(' || status=$?').removesuffix(' &&') in run for run in build_runs))
        cache = next(i for i, step in enumerate(job['steps']) if step.get('uses') == './.github/actions/flower2api-build-cache')
        login = next(i for i, step in enumerate(job['steps']) if step.get('uses', '').startswith('docker/login-action@'))
        joined = self.background_join(job['steps'], 'release-tests')
        self.assertLess(validation, cache)
        self.assertLess(build, joined)
        self.assertLess(joined, login)
        self.assertLess(login, verify)

    def test_kernel_job_publishes_without_separate_signing_setup(self) -> None:
        """内核作业直接打包，独立于平台签名和镜像发布。@return 无。"""
        caller = self.workflow('v3-release.yml')['jobs']['kernel']
        self.assertNotIn('secrets', caller)
        called = self.workflow('tui-kernel-release.yml')
        self.assertNotIn('secrets', called['on']['workflow_call'])
        job = called['jobs']['release']
        self.assertNotIn('environment', job)
        publish = next(step['run'] for step in job['steps'] if 'gh release create' in step.get('run', ''))
        self.assertIn('--target "$GITHUB_SHA"', publish)
        self.assertTrue(any('tui_kernel_release.py prepare' in step.get('run', '') for step in job['steps']))

    def test_agy_processed_input_and_image_verification_precede_delivery(self) -> None:
        """真实工作流先准备自有处理产物，再核对实际镜像后交付。@return 无。"""
        for filename in ('v3-build.yml', 'v3-release.yml'):
            steps = self.workflow(filename)['jobs']['build' if filename == 'v3-build.yml' else 'release']['steps']
            prepare = next(i for i, step in enumerate(steps) if step.get('uses') == './.github/actions/flower2api-agy-artifact')
            build = next(i for i, step in enumerate(steps) if 'manage.py build' in step.get('run', ''))
            verify = next(i for i, step in enumerate(steps) if 'verify_agy_images.py' in step.get('run', ''))
            delivery = next(i for i, step in enumerate(steps) if (
                step.get('uses') == 'actions/upload-artifact@v4' if filename == 'v3-build.yml'
                else 'manage.py publish' in step.get('run', '')))
            self.assertIn('--agy-candidate-version 1.6.1', steps[build]['run'])
            self.assertNotIn('--agy-candidate-version 1.5.20', steps[build]['run'])
            action = yaml.load((ROOT / '.github/actions/flower2api-agy-artifact/action.yml').read_text(),
                               Loader=yaml.BaseLoader)
            self.assertTrue(any('agy_artifact.py prepare-candidate --version 1.6.1' in step.get('run', '')
                                for step in action['runs']['steps']))
            self.assertFalse(any('--version all' in step.get('run', '') or '1.5.20' in step.get('run', '')
                                 for step in action['runs']['steps']))
            self.assertLess(prepare, build)
            self.assertLess(build, verify)
            self.assertLess(verify, delivery)
            # 宿主负责私有状态改属，容器身份继续由探针固定为1001。
            command = next(line.strip() for line in steps[verify]['run'].splitlines()
                if 'verify_agy_images.py' in line)
            if filename == 'v3-release.yml':
                # AGY 验收在后台与旧库演练并行，收口在推送之前；后台步骤不携带签名与令牌环境。
                self.assertTrue(command.endswith(' || status=$?'))
                command = command.removesuffix(' || status=$?')
                database = next(i for i, step in enumerate(steps) if 'verify_database_compatibility.py' in step.get('run', ''))
                joined = self.background_join(steps, 'agy-images')
                self.assertLess(verify, database)
                self.assertLess(database, joined)
                self.assertLess(joined, delivery)
                self.assertNotIn('env', steps[verify])
            self.assertEqual(command, 'sudo "$RUNNER_TEMP/v3-update-venv/bin/python" '
                'deploy/flower2api/verify_agy_images.py --manifest releases/v3-local.json')
            self.assertNotIn('continue-on-error', steps[verify])
            if filename == 'v3-release.yml':
                self.assertNotIn('if', steps[prepare])
                self.assertNotIn('if', steps[verify])
            else:
                self.assertEqual(steps[prepare]['if'], "github.event_name == 'workflow_dispatch'")
                self.assertEqual(steps[prepare]['if'], steps[verify]['if'])

    def test_automatic_checks_and_manual_build_have_separate_steps(self) -> None:
        """日常事件执行代码检查，镜像和清单步骤只由手动构建执行。@return 无。"""
        steps = self.workflow('v3-build.yml')['jobs']['build']['steps']
        validation = next(i for i, step in enumerate(steps) if 'verify_release_tests.py' in step.get('run', ''))
        for step in steps[:validation + 1]:
            self.assertNotIn('if', step)
        for step in steps[validation + 1:]:
            self.assertIn("github.event_name == 'workflow_dispatch'", step['if'])
        commands = '\n'.join(step.get('run', '') for step in steps)
        self.assertNotIn('verify_database_compatibility.py', commands)
        self.assertEqual(sum('manage.py build' in step.get('run', '') for step in steps), 1)
        artifact, = [step for step in steps if step.get('uses') == 'actions/upload-artifact@v4']
        self.assertEqual(artifact['with']['path'], 'releases/v3-local.json')

    def test_release_runs_one_complete_build_without_candidate_exchange(self) -> None:
        """正式发布按单一路径构建、验收和演练，诊断附件只保存清单。@return 无。"""
        value = self.workflow('v3-release.yml')
        self.assertEqual(set(value['on']['workflow_dispatch']['inputs']), {'publish', 'kernel_source_sha'})
        release = value['jobs']['release']
        self.assertEqual(release['permissions'], {'contents': 'write', 'packages': 'write'})
        steps = release['steps']
        self.assertEqual(sum('manage.py build' in step.get('run', '') for step in steps), 1)
        for step in steps:
            if step.get('id') != 'flower2api-cache' and step['name'] != '记录缓存准备回退':
                self.assertNotIn('if', step)
            self.assertNotIn('--reuse', step.get('run', ''))
            self.assertNotIn('actions/download-artifact', step.get('uses', ''))
            self.assertNotIn('candidate', step['name'])
        diagnostic = next(step for step in steps if step.get('uses') == 'actions/upload-artifact@v4')
        self.assertNotIn('v3-images.tar.gz', diagnostic['with']['path'])
        for filename in ('v3-build.yml', 'v3-release.yml'):
            for step in self.workflow(filename)['jobs']['build' if filename == 'v3-build.yml' else 'release']['steps']:
                if 'run' in step:
                    checked = subprocess.run(['bash', '-n'], input=step['run'], capture_output=True, text=True)
                    self.assertEqual(checked.returncode, 0, checked.stderr)

    def test_legacy_main_publish_is_manual(self) -> None:
        """历史入口保留明确退役说明，写权限和镜像发布步骤归零。@return None。"""
        value = self.workflow('docker-publish.yml')
        self.assertEqual(set(value['on']), {'workflow_dispatch'})
        self.assertIn('workflow_dispatch', value['jobs']['publish']['if'])
        self.assertIn('refs/heads/main', value['jobs']['publish']['if'])
        self.assertEqual(value['permissions'], {'contents': 'read'})
        self.assertIn('LEGACY_IMAGES_RETIRED', str(value))
        for forbidden in ('packages', 'docker/build-push-action', 'docker/login-action', 'matrix', 'docker push'):
            self.assertNotIn(forbidden, str(value))

    def test_package_cleanup_requires_exact_preview_and_trusted_manual_branch(self) -> None:
        """清理默认预览，仅受信手动分支可应用带运行和摘要的计划。@return None。"""
        value = self.workflow('ghcr-legacy-cleanup.yml')
        self.assertEqual(set(value['on']), {'workflow_dispatch'})
        self.assertEqual(value['on']['workflow_dispatch']['inputs']['apply']['default'], 'false')
        self.assertEqual(value['permissions'], {'contents': 'read'})
        job = value['jobs']['cleanup']
        for expected in ('workflow_dispatch', 'SilentFlower/vibecoding-bench', 'refs/heads/flower2api'):
            self.assertIn(expected, job['if'])
        self.assertEqual(job['permissions'], {'contents': 'read', 'actions': 'read', 'packages': 'write'})
        commands = '\n'.join(step.get('run', '') for step in job['steps'])
        for expected in ('--plan-run', '--plan-sha256', 'legacy_packages.py', 'legacy-package-preview'):
            self.assertIn(expected, commands)
        self.assertFalse(any('${{' in step.get('run', '') for step in job['steps']))
        self.assertEqual(value['concurrency']['cancel-in-progress'], 'false')

    def test_frozen_updater_can_import_build_helpers(self) -> None:
        """固定源码包在仓库外独立导入，避免依赖只在开发树中可用。@return None。"""
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for name in SOURCE_FILES:
                target = root / name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source_path(ROOT, name), target)
            result = subprocess.run([sys.executable, '-I', '-c',
                'import sys; sys.path.insert(0, sys.argv[1]); import manage, system_updater, system_release',
                str(root / 'deploy/v3')], cwd=root, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_git_preserves_frozen_resource_bytes_and_patch_context(self) -> None:
        """工程库入库时保留原始换行与验证补丁上下文。@return None。"""
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            shutil.copyfile(ROOT / '.gitattributes', root / '.gitattributes')
            subprocess.run(['git', '-c', 'init.defaultBranch=main', 'init', '-q'],
                cwd=root, check=True, capture_output=True)
            resource = 'resources/project-library/projects/fixture/seed/library/CRLF.csv'
            patch = 'resources/project-library/projects/fixture/verification/fixture.patch'
            content = b'field,value\r\none,two\r\n'
            (root / resource).parent.mkdir(parents=True)
            (root / resource).write_bytes(content)
            (root / patch).parent.mkdir(parents=True)
            # 空白上下文是补丁格式的一部分，必须沿用工程库的精确字节约定。
            (root / patch).write_bytes(b' context\n \n+added\n')
            subprocess.run(['git', '-c', 'core.autocrlf=input', 'add', '-f', '--',
                '.gitattributes', resource, patch], cwd=root, check=True, capture_output=True)
            stored = subprocess.run(['git', 'show', ':' + resource], cwd=root,
                check=True, capture_output=True)
            self.assertEqual(stored.stdout, content)
            checked = subprocess.run(['git', 'diff', '--cached', '--check', '--', patch],
                cwd=root, capture_output=True, text=True)
            self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)


if __name__ == '__main__':
    unittest.main()
