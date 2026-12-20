"""使用合成AT和断网容器验证固定 AGY 1.5.20 V2 就绪、共享映像、写前校验及物理进程收口。"""
import argparse
import json
import os
import shutil
import sys
import tempfile
import time
import uuid
from pathlib import Path

from agy_artifact import (
    CANDIDATE_BINARY, CANDIDATE_BYTES, CANDIDATE_SHA256, REGISTRATION_BYTES, REGISTRATION_IMAGE_PATH, REGISTRATION_KERNELS,
    REGISTRATION_SHA256, _copy_tui_source,
)
from source_layout import source_path

sys.path.insert(0, str(source_path(Path(__file__).resolve().parents[2], 'orchestrator')))
from agy_auth import ACTIVE_TUI_SOURCES, CANDIDATE_VERSION, TUI_BACKEND
from agy_kernel_release import PRESET_KERNELS, PRESET_VERSIONS

# 覆盖 V2 监督器冷解码 1.5.20 封存映像并拉起原生进程的时间预算。
PREPARE_SECONDS = 120
# 覆盖监督器正常停机及 SIGKILL 后物理子进程收口的观察窗口。
SHUTDOWN_SECONDS = 90
V2_KERNEL = REGISTRATION_KERNELS[0]
REQUIRED_V2_CAPABILITIES = (
    'tui_tool_handoff',
    'tui_tool_history_recovery',
    'tui_text_timeout_recovery',
    'tui_history_fork',
    'tui_shadow_session',
    'tui_credential_relay',
    'tui_client_cwd_hint',
    'tui_client_extensions',
)
_PROCESS_SCAN = r"""import json, os
from pathlib import Path
result = {'supervisor': [], 'native': []}
for path in Path('/proc').iterdir():
    if not path.name.isdigit():
        continue
    try:
        args = (path / 'cmdline').read_bytes().split(b'\x00')
        exe = os.readlink(path / 'exe')
        state = (path / 'stat').read_text().split(') ', 1)[1][0]
        if state == 'Z':
            continue
        if b'agy_runtime.tui_supervisor' in args:
            result['supervisor'].append(int(path.name))
        elif exe.startswith('/memfd:agy-native-runtime'):
            result['native'].append(int(path.name))
    except OSError:
        continue
print(json.dumps(result))
"""


def _proxy_and_launch_snippet(module_root_expr: str) -> str:
    """生成容器内静默本机占位代理并拉起 V2 监督器的共享片段。@param module_root_expr 模块根路径表达式。@return Python 片段。"""
    return f"""
import json
import os
import socket
import subprocess
import threading
import time
from pathlib import Path

sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
sock.bind(('127.0.0.1', 0))
sock.listen(16)
port = sock.getsockname()[1]
held = []


def _accept_loop():
    while True:
        try:
            conn, _ = sock.accept()
            held.append(conn)
        except OSError:
            break


threading.Thread(target=_accept_loop, daemon=True).start()
config_path = Path('/state/supervisor.json')
config = json.loads(config_path.read_text())
config['proxy_url'] = f'http://127.0.0.1:{{port}}'
config_path.write_text(json.dumps(config))
config_path.chmod(0o600)
environment = dict(os.environ, PYTHONPATH={module_root_expr} + ':/opt/v3/python:/usr/local/bin',
                   PYTHONDONTWRITEBYTECODE='1')
subprocess.Popen(['python3', '-B', '-P', '-m', 'agy_runtime.tui_supervisor', '--config', str(config_path)],
                 env=environment)
time.sleep(600)
"""


def _image_wrapper(kernel: str = V2_KERNEL) -> str:
    """以镜像中的已核验双 V2 登记归档运行监督器，完整提取 kernel.json 与 agy_runtime。
    @param kernel 目标登记内核摘要。@return 容器入口。
    """
    return f"""
import hashlib
import tarfile
from pathlib import Path

archive = Path({REGISTRATION_IMAGE_PATH!r})
if (archive.is_symlink() or archive.stat().st_size != {REGISTRATION_BYTES}
        or hashlib.sha256(archive.read_bytes()).hexdigest() != {REGISTRATION_SHA256!r}):
    raise ValueError('AGY 请求内核归档身份失配')
kernel = {kernel!r}
prefix = kernel + '/'
with tarfile.open(archive, 'r:gz') as packed:
    entries = [item for item in packed if item.name == kernel or item.name.startswith(prefix)]
    if not entries or any(not (item.isdir() or item.isfile()) for item in entries):
        raise ValueError('AGY 请求内核配套缺失')
    packed.extractall('/state', members=entries, filter='data')
""" + _proxy_and_launch_snippet("'/state/' + kernel")


def _source_wrapper(kernel_folder: str, kernel: str = V2_KERNEL) -> str:
    """以宿主机暂存的同批 V2 源码目录运行监督器。@param kernel_folder 暂存子目录名。@param kernel 目标摘要。@return 容器入口。"""
    return _proxy_and_launch_snippet(repr(f'/state/staged/{kernel_folder}/{kernel}'))


def _failure_evidence(container, phase: str, generation: int) -> dict:
    """收集固定合成探针的白名单证据。@param container 本次容器。@param phase 等待阶段。@param generation 合成代次。@return 有界脱敏摘要。"""
    result = {'event': 'agy-probe-failure', 'phase': phase, 'credential_generation': generation,
        'capture_failed': []}
    try:
        container.reload()
        state = container.attrs.get('State', {})
        result['state'] = {key: state.get(key) if type(state.get(key)) is kind else None
            for key, kind in [('Running', bool), ('OOMKilled', bool), ('ExitCode', int)]}
    except Exception:
        result['capture_failed'].append('state')
    try:
        counts, codes = {}, {}
        # 只保留协议分类；异常正文、凭据、身份和完整原生日志均不进入公开摘要。
        for line in container.logs(tail=32)[-32768:].splitlines():
            try:
                value = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            if not isinstance(value, dict):
                continue
            kind = value.get('type')
            kind = kind if kind in ('supervisor_ready', 'job_finalized', 'status',
                'error', 'rejected', 'worker_error', 'shutdown_complete') else 'other'
            counts[kind] = counts.get(kind, 0) + 1
            if kind in ('error', 'rejected', 'worker_error'):
                code = value.get('code')
                code = code if code in ('worker_start_failed', 'request_deadline_exceeded',
                    'worker_capacity_deadline', 'supervisor_execution_failed', 'invalid_submission',
                    'invalid_supervisor_input', 'supervisor_closed', 'agy_tui_input_unsupported',
                    'agy_tui_operation_unsupported', 'agy_tui_execution_failed') else 'other'
                codes[code] = codes.get(code, 0) + 1
        result.update(event_counts=counts, error_codes=codes)
    except Exception:
        result['capture_failed'].append('events')
    code = r'''import json,os
from pathlib import Path
result={'processes':{},'memory_events':{},'stages':{}}
for path in list(Path('/proc').iterdir()):
    if not path.name.isdigit():continue
    try:
        with (path/'cmdline').open('rb') as stream:args=stream.read(4096).split(b'\x00')
        try:exe=os.readlink(path/'exe')
        except OSError:exe=''
        role=('tui_supervisor' if b'agy_runtime.tui_supervisor' in args
            else 'native' if exe.startswith('/memfd:agy-native-runtime') else 'other')
        result['processes'][role]=result['processes'].get(role,0)+1
    except OSError:continue
for name in ('memory.events','memory/memory.failcnt'):
    try:
        text=(Path('/sys/fs/cgroup')/name).read_text()
        if name.endswith('failcnt'):result['memory_events']['failcnt']=int(text)
        else:
            for line in text.splitlines():
                key,value=line.split()
                if key in ('oom','oom_kill','max'):result['memory_events'][key]=int(value)
    except (OSError,ValueError):continue
result['stages']['stopped_json']=int(Path('/state/root/stopped.json').is_file())
print(json.dumps(result))
'''
    try:
        probe = container.exec_run(['python3', '-c', code], user='1001:1001')
        if probe.exit_code != 0 or len(probe.output) > 8192:
            raise ValueError('诊断子进程失败')
        # 容器返回值也再次投影，避免诊断源码后续扩展时意外公开私有字段。
        value = json.loads(probe.output)
        result['runtime'] = {section: {key: number for key, number in value[section].items()
            if key in keys and type(number) is int and 0 <= number < 2**63}
            for section, keys in [('processes', ('tui_supervisor', 'native', 'other')),
                ('memory_events', ('oom', 'oom_kill', 'max', 'failcnt')),
                ('stages', ('stopped_json',))]}
    except Exception:
        result['capture_failed'].append('runtime')
    return result


def native_probe(image: str, *, crash: bool = False, image_package: bool = False,
                 preset: str = '1.5.20-v2') -> dict:
    """验证指定 V2 请求内核零模型启动、写前拒绝、真实原生子进程拉起与物理收口。

    @param image 已有测试镜像。
    @param crash 是否对监督器注入 SIGKILL 故障。
    @param image_package 是否使用镜像内置 V2 登记归档。
    @param preset 目标产品预设（1.5.20-v2 或 1.6.1-v2）。
    @return 分项验收证据。
    """
    import docker
    if preset not in PRESET_KERNELS:
        raise ValueError(f'AGY V2 探针预设无效：{preset}')
    target_kernel = PRESET_KERNELS[preset]
    version = PRESET_VERSIONS[preset]
    expected_sha256, _, expected_binary, _ = ACTIVE_TUI_SOURCES[version]
    root = Path(__file__).resolve().parents[2]
    temporary = Path(tempfile.mkdtemp(prefix='agy-v2-offline-'))
    client = None
    container = connection = None
    phase, generation = 'launch', 0
    try:
        client = docker.from_env(timeout=15)
        temporary.chmod(0o700)
        os.chown(temporary, 1001, 1001)
        if not image_package:
            from agy_kernel import KERNEL_FOLDER, stage

            staged = temporary / 'staged'
            staged.mkdir(mode=0o755)
            source = root / 'agy-candidates/tui-1.5.20/services/orchestrator/agy_runtime'
            if version == CANDIDATE_VERSION:
                identifier = stage(source, staged)
            else:
                with tempfile.TemporaryDirectory(prefix='agy-probe-src-') as src_tmp:
                    prepared = Path(src_tmp) / 'agy_runtime'
                    _copy_tui_source(source, prepared, {'backend': TUI_BACKEND, 'source_version': version})
                    identifier = stage(prepared, staged)
            if identifier != target_kernel:
                raise ValueError('源码暂存的 V2 内核摘要与发行常量不一致')
            for item in [staged, *staged.rglob('*')]:
                os.chown(item, 1001, 1001)
            wrapper = _source_wrapper(KERNEL_FOLDER, target_kernel)
        else:
            wrapper = _image_wrapper(target_kernel)
        config = {
            'account_id': 17, 'environment_id': 'synthetic-env', 'environment_generation': 2,
            'max_workers': 1, 'memory_mib': 768,
            'binary_path': expected_binary, 'source_sha256': expected_sha256,
            'adapter_revision': target_kernel,
            'work_root': '/state/root', 'session_root': '/state/sessions',
            'proxy_url': '', 'capture_enabled': False, 'capture_root': '/state/capture',
        }
        path = temporary / 'supervisor.json'
        path.write_text(json.dumps(config))
        path.chmod(0o600)
        os.chown(path, 1001, 1001)
        mounts = {str(temporary): {'bind': '/state', 'mode': 'rw'}}
        # PID1 保留在容器内，监督器正常退出或被 SIGKILL 后仍能独立观察原生子进程的终止。
        container = client.containers.run(
            image, ['-c', wrapper], entrypoint=['python3'], detach=True, stdin_open=True,
            user='1001:1001', network_mode='none', read_only=True, cap_drop=['ALL'],
            security_opt=['no-new-privileges:true'], mem_limit='768m', pids_limit=256,
            tmpfs={'/tmp': 'rw,nosuid,nodev,noexec,size=128m'},
            environment={'PYTHONPATH': '/opt/v3/python:/usr/local/bin'},
            volumes=mounts, labels={'vibebench.test-task': 'agy-account-runtime'},
        )
        connection = container.attach_socket(params={'stdin': True, 'stream': True})
        connection._sock.settimeout(3)

        def send(value):
            connection._sock.sendall((json.dumps(value) + '\n').encode())

        def events():
            result = []
            for line in container.logs().splitlines():
                try:
                    result.append(json.loads(line))
                except ValueError:
                    continue
            return result

        def wait(kind, request=None, timeout=50, *, allow_rejected=False):
            nonlocal phase
            phase = kind
            until = time.monotonic() + timeout
            while time.monotonic() < until:
                for event in events():
                    if event.get('type') == kind and (request is None or event.get('request_id') == request):
                        return event
                    if not allow_rejected and event.get('type') in ('error', 'rejected', 'worker_error'):
                        raise ValueError('固定 AGY V2 断网准备失败')
                time.sleep(.1)
            raise ValueError('固定 AGY V2 断网探针超时')

        ready = wait('supervisor_ready')
        if (ready.get('backend') != 'agy_tui' or ready.get('protocol_version') != 2
                or ready.get('source_sha256') != expected_sha256 or ready.get('adapter_revision') != target_kernel
                or ready.get('agy_subagent_prompt_protocol') != 1
                or any(ready.get(cap) is not True for cap in REQUIRED_V2_CAPABILITIES)):
            raise ValueError('AGY V2 监督器就绪身份或能力声明失配')

        status_request = str(uuid.uuid4())
        send({'schema_version': 1, 'type': 'status', 'request_id': status_request})
        status = wait('status', status_request)['status']
        if (status.get('state') != 'ready' or status.get('active') != 0 or status.get('workers') != 0
                or status.get('retirable') is not True or status.get('max_workers') != 1
                or status.get('source_sha256') != expected_sha256 or status.get('adapter_revision') != target_kernel):
            raise ValueError('AGY V2 监督器初始状态不符合冻结配置')

        invalid_request = str(uuid.uuid4())
        generation = 1
        send({
            'schema_version': 1, 'type': 'submit', 'request_id': invalid_request,
            'account_id': 17, 'environment_id': 'synthetic-env', 'environment_generation': 2, 'api_token_id': 4,
            'credential_snapshot': {'account_id': 17, 'credential_generation': generation,
                'access_token': 'synthetic-offline-1', 'expires_at': 4070908800000, 'email': 'synthetic@example.test'},
            'model': 'gemini-synthetic', 'native_model': 'MODEL_PLACEHOLDER_M36',
            'body': {}, 'deadline_unix_ms': int((time.time() + PREPARE_SECONDS) * 1000),
        })
        rejected = wait('rejected', invalid_request, allow_rejected=True)
        if rejected.get('code') != 'agy_tui_input_unsupported' or rejected.get('before_send') is not True:
            raise ValueError('AGY V2 写前拒绝校验不符')

        phase = 'spawn_native'
        spawn_started = time.monotonic()
        spawn_request = str(uuid.uuid4())
        send({
            'schema_version': 1, 'type': 'submit', 'request_id': spawn_request,
            'account_id': 17, 'environment_id': 'synthetic-env', 'environment_generation': 2, 'api_token_id': 4,
            'credential_snapshot': {'account_id': 17, 'credential_generation': generation,
                'access_token': 'synthetic-offline-1', 'expires_at': 4070908800000, 'email': 'synthetic@example.test'},
            'model': 'gemini-synthetic', 'native_model': 'MODEL_PLACEHOLDER_M36',
            'body': {'contents': [{'role': 'user', 'parts': [{'text': 'synthetic offline probe'}]}]},
            'deadline_unix_ms': int((time.time() + PREPARE_SECONDS) * 1000),
        })
        supervisor_pid = None
        native_pids = []
        until = time.monotonic() + PREPARE_SECONDS
        while time.monotonic() < until:
            probe_result = container.exec_run(['python3', '-c', _PROCESS_SCAN], user='1001:1001')
            if probe_result.exit_code == 0:
                observed = json.loads(probe_result.output)
                if observed.get('supervisor'):
                    supervisor_pid = observed['supervisor'][0]
                if observed.get('native'):
                    native_pids = observed['native']
                if supervisor_pid is not None and native_pids:
                    break
            time.sleep(.2)
        if supervisor_pid is None or not native_pids:
            raise ValueError('AGY V2 未观测到真实监督器与原生子进程启动')
        spawn_seconds = round(time.monotonic() - spawn_started, 3)

        phase = 'shutdown'
        shutdown_started = time.monotonic()
        processes = [supervisor_pid, *native_pids]
        if crash:
            result = container.exec_run(['kill', '-KILL', str(supervisor_pid)], user='1001:1001')
            if result.exit_code:
                raise ValueError('监督器故障注入失败')
        else:
            send({'schema_version': 1, 'type': 'shutdown'})

        wait_exit = """import json, os, time
from pathlib import Path
pids = PIDS
until = time.monotonic() + SHUTDOWN_SECONDS
def running(pid):
    try:
        return Path('/proc/' + str(pid) + '/stat').read_text().split(') ', 1)[1][0] != 'Z'
    except FileNotFoundError:
        return False
def any_agy_alive():
    for path in Path('/proc').iterdir():
        if not path.name.isdigit():
            continue
        try:
            args = (path / 'cmdline').read_bytes().split(b'\\x00')
            exe = os.readlink(path / 'exe')
            state = (path / 'stat').read_text().split(') ', 1)[1][0]
            if state == 'Z':
                continue
            if b'agy_runtime.tui_supervisor' in args or exe.startswith('/memfd:agy-native-runtime'):
                return True
        except OSError:
            continue
    return False
while time.monotonic() < until and (any(running(pid) for pid in pids) or any_agy_alive()):
    time.sleep(.1)
print(json.dumps({'terminated': not any(running(pid) for pid in pids) and not any_agy_alive()}))
""".replace('PIDS', repr(processes)).replace('SHUTDOWN_SECONDS', str(SHUTDOWN_SECONDS))
        result = container.exec_run(['python3', '-c', wait_exit], user='1001:1001')
        terminated = result.exit_code == 0 and json.loads(result.output)['terminated']
        if not terminated:
            raise ValueError('AGY V2 物理进程收口未完成')
        stopped_path = temporary / 'root/stopped.json'
        if not crash:
            if not stopped_path.is_file():
                raise ValueError('AGY V2 正常停机缺少 stopped.json 落盘证明')
            stopped = json.loads(stopped_path.read_text())
            if any(stopped.get(key) != config[key] for key in ('account_id', 'environment_id', 'environment_generation')):
                raise ValueError('AGY V2 stopped.json 绑定身份不符')
        all_events = events()
        count = sum(
            event.get('event', {}).get('type') in ('model_start', 'gemini_response', 'prompt_write')
            for event in all_events
        )
        if count:
            raise ValueError('零模型准备出现模型入口')
        return {
            'passed': True, 'evidence': 'v2_offline', 'package_source': 'image' if image_package else 'source_mount',
            'network': 'none', 'model_submissions': count,
            'backend': 'agy_tui', 'protocol_version': 2,
            'preset': preset, 'source_version': version,
            'source_sha256': expected_sha256, 'adapter_revision': target_kernel,
            'native_children_observed': len(native_pids),
            'spawn_seconds': spawn_seconds, 'prepare_deadline_seconds': PREPARE_SECONDS,
            'shutdown_seconds': round(time.monotonic() - shutdown_started, 3),
            'shutdown_deadline_seconds': SHUTDOWN_SECONDS,
            'stopped_receipt': stopped_path.is_file(),
            'crash': crash, 'terminated': terminated,
        }
    except Exception:
        if container:
            try:
                print(json.dumps(_failure_evidence(container, phase, generation)), file=sys.stderr, flush=True)
            except Exception:
                # 诊断本身失败时仍保留首个验证异常及后续容器清理。
                pass
        raise
    finally:
        original_error = sys.exception()
        cleanup_failed = []
        # 独立尝试各项清理，保持首错，同时避免一次关闭异常跳过后续资源收口。
        for name, cleanup in [('connection', lambda: connection.close() if connection else None),
                ('container', lambda: container.remove(force=True) if container else None),
                ('state', lambda: shutil.rmtree(temporary)),
                ('client', lambda: client.close() if client else None)]:
            try:
                cleanup()
            except Exception:
                cleanup_failed.append(name)
        if cleanup_failed:
            try:
                print(json.dumps({'event': 'agy-probe-cleanup-failure', 'steps': cleanup_failed}), file=sys.stderr, flush=True)
            except Exception:
                pass
            if original_error is None:
                raise ValueError('AGY探针清理失败')


def main() -> None:
    """执行明确测试镜像的断网固定 V2 内核验证。@return 无。"""
    parser = argparse.ArgumentParser()
    parser.add_argument('--native-image', required=True)
    parser.add_argument('--crash', action='store_true')
    parser.add_argument('--image-package', action='store_true')
    parser.add_argument('--preset', choices=tuple(PRESET_KERNELS), default='1.5.20-v2')
    args = parser.parse_args()
    print(json.dumps(native_probe(args.native_image, crash=args.crash, image_package=args.image_package,
                                  preset=args.preset), ensure_ascii=False))


if __name__ == '__main__':
    main()
