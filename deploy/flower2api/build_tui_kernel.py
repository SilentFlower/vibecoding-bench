"""把受信源检出中的 V2 会话内核制成可独立核对的内容寻址目录。"""

import argparse
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory

HOST = {"tui_kernel_worker.py", "tui_kernel_mux.py", "tui_kernel_admission.py"}


def build(source, output):
    """构建不可变运行包。@param source 源码根。@param output 目标制品库。@return 清单摘要。"""
    root = source / "images/account"
    modules = [p for p in root.glob("tui_*.py") if p.name not in HOST]
    # 模型 CONNECT 与当前内核一起加载，热更新时不依赖旧宿主的转发接口。
    modules.append(root / "passthrough.py")
    for name in ("tui-mod", "tui-direct-mod"):
        modules.extend(p for p in (root / name).rglob("*") if p.is_file())
    if not {"tui_session.py", "tui_source.py", "tui_direct.py"} <= {p.name for p in modules}:
        raise ValueError("源检出缺少 V2 内核")
    output.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output) as temporary:
        stage = Path(temporary) / "bundle"
        stage.mkdir(mode=0o755)
        files = {}
        for path in sorted(modules):
            if path.is_symlink():
                raise ValueError("制品源包含链接")
            relative = path.relative_to(root)
            target = stage / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            content = path.read_bytes()
            target.write_bytes(content)
            target.chmod(0o444)
            files[relative.as_posix()] = sha256(content).hexdigest()
        encoded = json.dumps({"abi":"flower-v2-source/1","files":files},
                             ensure_ascii=False,sort_keys=True,separators=(",",":")).encode()
        identifier = sha256(encoded).hexdigest()
        (stage / "manifest.json").write_bytes(encoded)
        (stage / "manifest.json").chmod(0o444)
        # 会话复制 Mod 子目录后要写它自己的绑定；保留目录属主写位，制品本身由 root 持有。
        for path in stage.rglob("*"):
            if path.is_dir():
                path.chmod(0o755)
        stage.chmod(0o755)
        if not (output / identifier).exists():
            stage.rename(output / identifier)
        return identifier


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    print(build(args.source.resolve(strict=True), args.output))
