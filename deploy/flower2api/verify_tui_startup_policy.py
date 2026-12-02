"""在断网账号镜像中验证真实官方 CLI 的组织策略启动与失败恢复。"""

from argparse import ArgumentParser
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import verify_tui_cold_history as fixture
from verify_tui_installed_direct_stock import install_stock_policy


def main():
    """运行固定版本启动策略场景并输出模型实际收件证据。@return 无。"""
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--gateway', type=Path, required=True)
    parser.add_argument('--sender', type=Path, default=Path('/usr/local/bin/account-sender'))
    parser.add_argument('--version', choices=('2.1.293', '2.1.321'), default='2.1.293')
    parser.add_argument('--output', type=Path)
    parser.add_argument('--policy-delay', type=float, default=0,
                        help='隔离提供方的组织策略响应延迟秒数')
    args = parser.parse_args()
    fixture.install_source()
    with TemporaryDirectory(prefix='startup-policy-') as folder:
        proof = fixture.verify(args.gateway, args.sender, Path(folder),
            stock_managed_policy=install_stock_policy,
            startup_policy={'version': args.version, 'received': [], 'delay_seconds':args.policy_delay})
    rendered = json.dumps(proof, ensure_ascii=False, indent=2)
    print(rendered, flush=True)
    if args.output:
        args.output.write_text(rendered)


if __name__ == '__main__':
    main()
