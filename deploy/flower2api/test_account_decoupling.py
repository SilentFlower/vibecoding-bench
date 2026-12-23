"""验证 account 镜像内容哈希解耦、Dockerfile 1:1 覆盖及独立宿主交付清单完整性。"""
from __future__ import annotations

import fnmatch
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from install_system_updater import SOURCE_FILES
from source_layout import source_path
from system_release import ACCOUNT_COMPONENT_PATHS, component_content


REPO = Path(__file__).resolve().parents[2]


def _parse_account_stage_copies(dockerfile: Path) -> list[str]:
    """解析真实 Dockerfile 的 account 阶段中全部本地 COPY 源路径（排除 --from 与构建期临时产物）。"""
    raw = dockerfile.read_text(encoding='utf-8')
    stages = list(re.finditer(r'^FROM[^\n]*$', raw, re.MULTILINE | re.IGNORECASE))
    account_idx = next(
        i for i, m in enumerate(stages)
        if re.search(r'\sAS\s+account\s*$', m.group(), re.IGNORECASE)
    )
    start = stages[account_idx].end()
    end = stages[account_idx + 1].start() if account_idx + 1 < len(stages) else len(raw)
    body = raw[start:end]
    # 合并反斜杠续行
    body = re.sub(r'\\\n', ' ', body)
    sources: list[str] = []
    for line in body.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith('#'):
            continue
        if not stripped.upper().startswith('COPY '):
            continue
        tokens = shlex.split(stripped)[1:]
        if any(tok.startswith('--from=') for tok in tokens):
            continue
        args = [tok for tok in tokens if not tok.startswith('--')]
        # 最后一个参数是镜像内目标路径
        for src in args[:-1]:
            # 跳过 CI 临时注入的运行时与内核制品目录（已由 native_identity / build_tui_kernel / agy_asset 单独哈希）
            if src.startswith(('agy-native-candidate', 'runtime-build/', 'native-runtime/')):
                continue
            sources.append(src)
    return sources


class AccountDecouplingTests(unittest.TestCase):
    """验证控制面/前端变更不触发账号重建、真实账号输入变动必触发、及宿主交付可独立导入。"""

    def test_control_gateway_web_and_dockerfile_control_edits_keep_account_hash_identical(self) -> None:
        """修改网关业务代码、前端、控制编排、非 Pillow 依赖与控制 Dockerfile 阶段时，account 摘要严格不变。"""
        with tempfile.TemporaryDirectory() as tmp:
            snap = Path(tmp) / 'repo'
            # 复制最小真实骨架（从真实仓库复制 Dockerfile 及关键文件，快速可复现）
            for rel in (
                'images/v3/Dockerfile',
                'images/v3/account-python-requirements.txt',
                'images/v3/agy-tui-requirements.txt',
                'services/gateway/Cargo.toml',
                'services/gateway/Cargo.lock',
                'services/gateway/src/main.rs',
                'services/gateway/vendor/stub.rs',
                'services/gateway/craftls/stub.rs',
                'services/sender/Cargo.toml',
                'services/sender/Cargo.lock',
                'services/sender/crates/sender-protocol/src/lib.rs',
                'services/sender/crates/account-sender/src/lib.rs',
                'apps/web/src/main.ts',
                'apps/web/package-lock.json',
                'apps/legacy-web/index.html',
                'images/account/init.py',
                'images/account/test_dummy_account.py',
                'images/account/projects_cli.py',
                'images/sidecar/start.sh',
                'images/worker/entrypoint.sh',
                'images/worker/task_followups.py',
                'images/v3/criu/package.py',
                'images/v3/tls-observer/build.py',
                'deploy/flower2api/build_tui_kernel.py',
                'deploy/flower2api/package_tui_kernel.py',
                'services/orchestrator/main.py',
                'services/orchestrator/requirements.txt',
                'services/orchestrator/system_update_contract.py',
                'services/orchestrator/runtime_names.py',
                'services/orchestrator/runtime_files.py',
                'services/orchestrator/runtime_diagnostics.py',
                'services/orchestrator/tui_workspace_launch.py',
                'services/orchestrator/tui_process.py',
                'services/orchestrator/tui_capacity.py',
                'services/orchestrator/tui_kernel_update.py',
                'services/orchestrator/tui_kernel_delivery.py',
                'services/orchestrator/tui_kernel_json.py',
                'services/orchestrator/tui_direct_version.py',
                'services/orchestrator/tui_kernel_catalog.py',
                'services/orchestrator/cli_quota.py',
                'services/orchestrator/process_metrics.py',
                'services/orchestrator/agy_runtime/control_only.py',
                'services/orchestrator/agy_runtime/resources/system-prompt-homoglyph-v1.json',
            ):
                dst = snap / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                src = REPO / rel
                if src.is_file():
                    shutil.copy2(src, dst)
                else:
                    dst.write_text('synthetic:' + rel, encoding='utf-8')

            account_base = component_content(snap, 'account')
            control_base = component_content(snap, 'control')

            # 1. 修改纯控制面/网关/前端/测试脚本 -> account 严格不变，control 必变
            (snap / 'services/gateway/src/main.rs').write_text('fn main() { /* control change */ }\n')
            (snap / 'services/gateway/Cargo.toml').write_text('[package]\nname = "changed"\n')
            (snap / 'apps/web/src/main.ts').write_text('export const ui = 2;\n')
            (snap / 'services/orchestrator/main.py').write_text('# control change\n')
            (snap / 'services/orchestrator/requirements.txt').write_text('fastapi==0.999.0\n')
            (snap / 'services/orchestrator/system_update_contract.py').write_text('# control contract\n')
            (snap / 'services/orchestrator/agy_runtime/control_only.py').write_text('# control only\n')
            (snap / 'images/account/test_dummy_account.py').write_text('# test only\n')
            # 修改 Dockerfile 中 control 阶段内容（不碰 account 相关阶段）
            df_text = (snap / 'images/v3/Dockerfile').read_text(encoding='utf-8')
            df_text = df_text.replace('COPY webui /webui', 'COPY webui /webui\n# control-only comment')
            (snap / 'images/v3/Dockerfile').write_text(df_text, encoding='utf-8')

            self.assertEqual(component_content(snap, 'account'), account_base)
            self.assertNotEqual(component_content(snap, 'control'), control_base)

            # 2. 修改每一类真实账号输入 -> account 必变
            for rel in (
                'services/sender/crates/account-sender/src/lib.rs',
                'services/sender/crates/sender-protocol/src/lib.rs',
                'images/v3/account-python-requirements.txt',
                'images/v3/agy-tui-requirements.txt',
                'services/orchestrator/tui_process.py',
                'services/orchestrator/tui_capacity.py',
                'services/orchestrator/tui_direct_version.py',
                'services/orchestrator/tui_kernel_json.py',
                'services/orchestrator/agy_runtime/resources/system-prompt-homoglyph-v1.json',
            ):
                with self.subTest(account_input=rel):
                    before = component_content(snap, 'account')
                    (snap / rel).write_text('mutated:' + rel, encoding='utf-8')
                    self.assertNotEqual(component_content(snap, 'account'), before)

            # 3. 修改 Dockerfile 中 account 阶段内容 -> account 必变
            before = component_content(snap, 'account')
            df_text = (snap / 'images/v3/Dockerfile').read_text(encoding='utf-8')
            df_text = df_text.replace('WORKDIR /home/node', 'WORKDIR /home/node\n# account change')
            (snap / 'images/v3/Dockerfile').write_text(df_text, encoding='utf-8')
            self.assertNotEqual(component_content(snap, 'account'), before)

    def test_dockerfile_account_stage_copies_are_100_percent_covered_by_account_content_hash(self) -> None:
        """守卫测试：Dockerfile account 阶段中每一条本地 COPY 源都必须被 ACCOUNT_COMPONENT_PATHS 覆盖。"""
        dockerfile = REPO / 'images/v3/Dockerfile'
        copies = _parse_account_stage_copies(dockerfile)
        self.assertTrue(copies, '未能解析到 Dockerfile account 阶段的 COPY 指令')
        covered_roots = [Path(p) for p in ACCOUNT_COMPONENT_PATHS]
        for src in copies:
            if any(ch in src for ch in '*?['):
                # 展开通配符（如 images/account/tui_*.py）
                parent_logical = str(Path(src).parent)
                pattern = Path(src).name
                parent_real = source_path(REPO, parent_logical)
                matched = [
                    str(Path(parent_logical) / child.name)
                    for child in sorted(parent_real.iterdir())
                    if fnmatch.fnmatch(child.name, pattern)
                ]
                self.assertTrue(matched, f'通配符未匹配任何真实文件: {src}')
            else:
                matched = [src]
            for item in matched:
                item_path = Path(item)
                is_covered = any(
                    item_path == root or item_path.is_relative_to(root)
                    for root in covered_roots
                )
                self.assertTrue(
                    is_covered,
                    f'Dockerfile account 阶段 COPY 源 {item} 未计入 system_release.ACCOUNT_COMPONENT_PATHS',
                )

    def test_isolated_source_files_bundle_imports_cleanly_under_python_I(self) -> None:
        """验证仅复制 install_system_updater.SOURCE_FILES 至独立目录后，python -I 能完整导入宿主更新器全部模块。"""
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp) / 'source'
            for logical in SOURCE_FILES:
                src = source_path(REPO, logical)
                self.assertTrue(src.is_file(), f'SOURCE_FILES 缺失源文件: {logical}')
                dst = bundle / logical
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
            probe = (
                'import sys; '
                f'sys.path.insert(0, {str(bundle / "deploy/v3")!r}); '
                f'sys.path.insert(0, {str(bundle / "orchestrator")!r}); '
                'import tui_kernel_json, tui_kernel_delivery, tui_kernel_update, '
                'system_update_contract, system_update_host, system_updater, upgrade_system_updater; '
                'assert tui_kernel_json.strict_json(b"{}") == {}; '
                'print("ISOLATED_OK")'
            )
            result = subprocess.run(
                [sys.executable, '-I', '-c', probe],
                cwd=tmp,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('ISOLATED_OK', result.stdout)


if __name__ == '__main__':
    unittest.main()
