#!/usr/bin/env bash
# 按精确版本缓存官方 CLI；完成标记只在版本检查通过后写入。
set -euo pipefail
# 显式关闭作业控制，确保后台 setsid 子进程始终具备独立 PGID（PID != 原 PGID 时 setsid 不二次 fork）。
set +m
# root 安装工具使用私有缓存，不能把账号用户的 HOME 缓存写成 root 所有。
export HOME=/root
export NPM_CONFIG_CACHE=/cli/.npm-cache
version="${1:?需要 CLI 版本}"
[[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+([-+][A-Za-z0-9._-]+)?$ ]] || exit 2
[[ ! -L /cli && ! -L /cli/.npm-cache ]] || exit 4
mkdir -p /cli /run/v3
chmod 755 /cli
exec 9>/run/v3/cli-install.lock
lock_timeout="${V3_CLI_LOCK_TIMEOUT:-30}"
[[ "$lock_timeout" =~ ^[0-9]+$ ]] || lock_timeout=30
flock -w "$lock_timeout" 9 || exit 5
prefix="/cli/$version"
[[ ! -L "$prefix" && ! -L "$prefix/.ready" ]] || exit 4
cli_stage_dir=""
cli_previous_dir=""
cli_npm_pid=""
cli_signal_exit=""

# 向 npm 独立进程组发送 SIGTERM，宽限 3 秒后强制 SIGKILL，防止孙进程残留。
# @return 始终返回 0。
_terminate_npm_group() {
  if [[ -n "$cli_npm_pid" ]]; then
    kill -TERM -- "-$cli_npm_pid" 2>/dev/null || true
    for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20 21 22 23 24 25 26 27 28 29 30; do
      kill -0 -- "-$cli_npm_pid" 2>/dev/null || break
      sleep 0.1
    done
    kill -KILL -- "-$cli_npm_pid" 2>/dev/null || true
    wait "$cli_npm_pid" 2>/dev/null || true
    cli_npm_pid=""
  fi
}

# 捕获外层超时或中断信号时立即回收 npm 进程组并进入 EXIT 清理。
# @param $1 信号编号。
# @return 按 128 + 信号编号退出。
_on_signal() {
  local sig="$1"
  cli_signal_exit=$((128 + sig))
  _terminate_npm_group
  exit "$cli_signal_exit"
}

# 保留原失败码和旧就绪版本，避免重装时改写其他账号共享的程序 inode。
# @return 原安装退出码；已验证程序不因可重建缓存回收失败而停用。
_cleanup_install() {
  cli_result=$?
  if [[ -n "$cli_signal_exit" ]]; then
    cli_result="$cli_signal_exit"
  fi
  cli_install_result=$cli_result
  trap - EXIT TERM INT HUP
  _terminate_npm_group
  if [[ -n "$cli_previous_dir" && ! -e "$prefix" ]]; then
    mv -T -- "$cli_previous_dir" "$prefix" || cli_result=1
    cli_previous_dir=""
  fi
  if [[ -n "$cli_stage_dir" ]]; then
    rm -rf -- "$cli_stage_dir" || cli_result=1
  fi
  if [[ -n "$cli_previous_dir" && -f "$prefix/.ready" ]]; then
    rm -rf -- "$cli_previous_dir" || cli_result=1
  fi
  rm -rf -- "$NPM_CONFIG_CACHE/_cacache" "$NPM_CONFIG_CACHE/_logs" || cli_result=1
  if [[ "$cli_install_result" -eq 0 && -f "$prefix/.ready" ]]; then
    exit 0
  fi
  if [[ "$cli_install_result" -ne 0 ]]; then
    exit "$cli_install_result"
  fi
  exit "$cli_result"
}

trap '_on_signal 15' TERM
trap '_on_signal 2' INT
trap '_on_signal 1' HUP
trap _cleanup_install EXIT
# 取得安装锁后旧子进程已退出，SIGKILL 遗留的同版本暂存仅是可重建程序。
for cli_orphan in "/cli/.install-$version."???????? "/cli/.previous-$version."????????; do
  if [[ -d "$cli_orphan" && ! -L "$cli_orphan" ]]; then
    rm -rf -- "$cli_orphan" || true
  fi
done
if [[ -f "$prefix/.ready" && -f "$prefix/.v3-cli-install.json" ]]; then
  # 原回执只含安装身份；一次迁移旧私有目录，最后公开回执以便中断后重试。
  python3 -I - "$prefix" 9>&- <<'PY' || exit 7
import os
from pathlib import Path
from stat import S_ISREG
import sys

root = Path(sys.argv[1])
receipt = root / '.v3-cli-install.json'
with os.fdopen(os.open(receipt, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
    info = os.fstat(stream.fileno())
    if not S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        raise ValueError('CLI 安装回执归属或权限无效')
    if not info.st_mode & 0o004:
        for current, _, files in os.walk(root):
            for path in [Path(current), *(Path(current) / name for name in files)]:
                if path == receipt or path.is_symlink():
                    continue
                mode = path.stat().st_mode
                execute = 0o111 if path.is_dir() or mode & 0o111 else 0
                path.chmod((mode & 0o777 | 0o444 | execute) & ~0o022)
        os.fchmod(stream.fileno(), info.st_mode & 0o777 | 0o044)
PY
fi
if [ ! -f "$prefix/.ready" ]; then
  cli_stage_dir="$(mktemp -d "/cli/.install-$version.XXXXXXXX")"
  # 子进程严格关闭安装锁 fd 9 并置入独立进程组，超时或被杀时绝不残留锁占用或孤儿 node。
  setsid npm install --prefix "$cli_stage_dir" --save-exact --no-audit --no-fund "@anthropic-ai/claude-code@$version" 9>&- </dev/null >/var/log/v3-cli-install.log 2>&1 &
  cli_npm_pid=$!
  cli_npm_status=0
  wait "$cli_npm_pid" || cli_npm_status=$?
  _terminate_npm_group
  if [[ "$cli_npm_status" -ne 0 ]]; then
    exit 6
  fi
  actual="$("$cli_stage_dir/node_modules/.bin/claude" --version 9>&-)" || exit 3
  [[ "$actual" == "$version "* || "$actual" == "$version" ]] || exit 3
  python3 -I - "$cli_stage_dir" "$version" 9>&- <<'PY' || exit 7
import hashlib
import json
import os
from pathlib import Path
import sys

root = Path(sys.argv[1]).resolve()
program = (root / 'node_modules/.bin/claude').resolve(strict=True)
if not program.is_relative_to(root):
    raise ValueError('CLI 安装程序越过暂存目录')
digests = {}
for label, path in [('program_sha256', program), ('lock_sha256', root / 'package-lock.json'),
                    ('package_sha256', root / 'package.json')]:
    with path.open('rb') as source:
        digests[label] = hashlib.file_digest(source, 'sha256').hexdigest()
descriptor = os.open(root / '.v3-cli-install.json', os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
with os.fdopen(descriptor, 'w') as output:
    os.fchmod(output.fileno(), 0o644)
    json.dump({'schema': 1, 'protocol': 2, 'version': sys.argv[2], **digests}, output)
    output.flush()
    os.fsync(output.fileno())
PY
  chmod -R a+rX,go-w "$cli_stage_dir"
  chmod 755 "$cli_stage_dir"
  touch "$cli_stage_dir/.ready"
  if [[ -e "$prefix" ]]; then
    cli_previous_dir="$(mktemp -d "/cli/.previous-$version.XXXXXXXX")"
    rmdir -- "$cli_previous_dir"
    mv -T -- "$prefix" "$cli_previous_dir"
  fi
  mv -T -- "$cli_stage_dir" "$prefix"
  cli_stage_dir=""
fi
