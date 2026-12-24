# 同一源码批次构建两个最终镜像，gateway 与 sender 共享 Rust 发送实现。
FROM node:22-bookworm-slim AS node-runtime

FROM node-runtime AS frontend
WORKDIR /source/cc2api/web
COPY cc2api/web/package.json cc2api/web/package-lock.json ./
RUN npm ci
COPY cc2api/web/ ./
# 原生任务模块与共享控件在构建时读取同一份页面源码。
COPY webui/ /source/cc2api/legacy-web/
RUN npm run build
WORKDIR /terminal
RUN npm pack xterm@5.3.0 && npm pack xterm-addon-fit@0.8.0 \
    && mkdir xterm fit \
    && tar -xzf xterm-5.3.0.tgz -C xterm --strip-components=1 \
    && tar -xzf xterm-addon-fit-0.8.0.tgz -C fit --strip-components=1

FROM rust:1.96.0-slim-bookworm AS backend
ENV CARGO_BUILD_JOBS=2 CARGO_HTTP_MULTIPLEXING=false CARGO_HTTP_TIMEOUT=60
WORKDIR /source/services/gateway
RUN apt-get update && apt-get install -y --no-install-recommends pkg-config libssl-dev \
    && rm -rf /var/lib/apt/lists/*
COPY cc2api/Cargo.toml cc2api/Cargo.lock ./
COPY cc2api/craftls ./craftls
COPY cc2api/vendor ./vendor
COPY sender /source/services/sender
COPY cc2api/src ./src
COPY --from=frontend /source/cc2api/web/dist /source/apps/web/dist
# 依赖及增量产物按项目锁定缓存；交付文件复制到普通镜像层，保持来源与缓存分离。
RUN --mount=type=cache,id=vibebench-v3-cargo-registry,target=/usr/local/cargo/registry,sharing=locked \
    --mount=type=cache,id=vibebench-v3-cargo-git,target=/usr/local/cargo/git,sharing=locked \
    --mount=type=cache,id=vibebench-v3-cargo-target,target=/source/services/gateway/target,sharing=locked \
    cargo build --locked --release --bins \
    && mkdir -p /out && cp target/release/claude-code-gateway target/release/v3-ingress /out/

FROM rust:1.96.0-slim-bookworm AS account-sender-build
ENV CARGO_BUILD_JOBS=2 CARGO_HTTP_MULTIPLEXING=false CARGO_HTTP_TIMEOUT=60
WORKDIR /source/services/sender
RUN apt-get update && apt-get install -y --no-install-recommends pkg-config libssl-dev \
    && rm -rf /var/lib/apt/lists/*
COPY sender/Cargo.toml sender/Cargo.lock ./
COPY sender/crates ./crates
COPY cc2api/craftls /source/services/gateway/craftls
COPY cc2api/vendor /source/services/gateway/vendor
COPY native-runtime/runtime-release.json /tmp/ccrb-release.json
# 独立发送器构建阶段零依赖前端与网关业务源码，彻底隔离控制面变更对账号镜像的缓存与产物影响。
RUN --mount=type=cache,id=vibebench-v3-cargo-registry,target=/usr/local/cargo/registry,sharing=locked \
    --mount=type=cache,id=vibebench-v3-cargo-git,target=/usr/local/cargo/git,sharing=locked \
    --mount=type=cache,id=vibebench-v3-sender-cargo-target,target=/source/services/sender/target,sharing=locked \
    V3_NATIVE_RUNTIME_RELEASE_JSON="$(cat /tmp/ccrb-release.json)" cargo build --locked --release --bin account-sender \
    && mkdir -p /out && cp target/release/account-sender /out/

FROM debian:bookworm-slim AS tls-observer-build
ARG V3_TLS_OBSERVER_DEVELOPMENT=0
RUN apt-get update && apt-get install -y --no-install-recommends clang gcc libc6-dev linux-libc-dev python3 \
    && rm -rf /var/lib/apt/lists/*
COPY images/v3/tls-observer/ /opt/ccrb-tls-observer/
RUN python3 -c "import hashlib,json,os;from pathlib import Path;p=Path('/opt/ccrb-tls-observer');m=json.loads((p/'manifest.json').read_text());assert m['protocol_version']==1;assert m['development'] is False or os.environ['V3_TLS_OBSERVER_DEVELOPMENT']=='1';assert all(hashlib.sha256((p/n).read_bytes()).hexdigest()==s for n,s in m['files'].items())" \
    && python3 /opt/ccrb-tls-observer/build.py \
    && cc -O2 -Wall -Wextra -Werror -Wl,-z,relro,-z,now /opt/ccrb-tls-observer/launch.c -o /opt/ccrb-tls-observer/launch \
    && chmod -R go-w /opt/ccrb-tls-observer

FROM debian:bookworm-slim AS tui-guard-build
RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev libseccomp-dev \
    && rm -rf /var/lib/apt/lists/*
COPY images/account/tui_guard.c images/account/tui_connect.c /src/
RUN cc -O2 -Wall -Wextra -Werror -Wl,-z,relro,-z,now /src/tui_guard.c -lseccomp -o /tui-guard \
    && cc -O2 -Wall -Wextra -Werror -Wl,-z,relro,-z,now -fPIC -shared /src/tui_connect.c -o /tui-connect.so

FROM python:3.12-slim-bookworm AS criu-build
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc make patch pkg-config protobuf-compiler protobuf-c-compiler libprotobuf-dev libprotobuf-c-dev \
    libnl-3-dev libcap-dev libnet1-dev uuid-dev libseccomp2 ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY images/v3/criu/ /source/criu/
RUN python3 /source/criu/package.py --source /source/criu --out /opt/ccrb-criu \
    && chmod -R go-w /opt/ccrb-criu

FROM scratch AS compiled-artifacts
COPY --from=backend /out/ /out/
COPY --from=account-sender-build /out/account-sender /out/account-sender
COPY --from=frontend /source/cc2api/web/dist/ /web/dist/
COPY --from=frontend /terminal/xterm/ /terminal/xterm/
COPY --from=frontend /terminal/fit/ /terminal/fit/

FROM scratch AS agy-registration
COPY runtime-build/agy-registration/ /opt/v3/agy-registration/

FROM python:3.12-slim-bookworm AS control
RUN apt-get update && apt-get install -y --no-install-recommends tini ca-certificates openssl openssh-client sshpass \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY --from=node-runtime /usr/local/bin/node /usr/local/bin/node
COPY --from=node-runtime /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm
COPY images/pi-agent/package.json images/pi-agent/package-lock.json /opt/pi-agent/
RUN cd /opt/pi-agent && npm ci --ignore-scripts --no-audit --no-fund
COPY images/pi-agent/host.mjs images/pi-agent/context-policy.mjs images/pi-agent/observation-view.mjs /opt/pi-agent/
COPY orchestrator/requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
RUN python -c "from zoneinfo import ZoneInfo; [ZoneInfo(name) for name in ('UTC','Asia/Tokyo','Asia/Singapore','Asia/Seoul','Australia/Sydney','Europe/London','Europe/Berlin','Europe/Paris','America/Los_Angeles','America/New_York','America/Chicago')]"
COPY orchestrator/*.py ./
COPY --chmod=0444 native-runtime/runtime-release.json /opt/v3/runtime-release.json
COPY images/account/tui-direct-mod ./tui-direct-mod/
COPY orchestrator/agy_runtime/ ./agy_runtime/
COPY orchestrator/native_tls_seccomp.json ./
COPY orchestrator/database-migration-registry.json ./
# 控制切换期间直接读取编排模块的字节码，源码和缓存随同一镜像交付。
RUN python -m compileall -q --invalidation-mode checked-hash /app
COPY topics.md /repo/topics.md
COPY --link project_library /repo/project_library
COPY research/github-projects /repo/research/github-projects
ENV PROJECTS_PI_HOST=/opt/pi-agent/host.mjs PROJECTS_RESEARCH_DIR=/repo/research/github-projects
COPY images/worker/entrypoint.sh /opt/v3/worker.sh
COPY images/account/projects_cli.py /opt/v3/projects-cli.py
COPY images/worker/task_followups.py /app/task_followups.py
COPY webui /webui
COPY --from=compiled-artifacts /terminal/xterm/lib/xterm.js /webui/vendor/xterm.js
COPY --from=compiled-artifacts /terminal/xterm/css/xterm.css /webui/vendor/xterm.css
COPY --from=compiled-artifacts /terminal/xterm/LICENSE /webui/vendor/xterm-LICENSE
COPY --from=compiled-artifacts /terminal/fit/lib/xterm-addon-fit.js /webui/vendor/xterm-addon-fit.js
COPY --from=compiled-artifacts /terminal/fit/LICENSE /webui/vendor/xterm-addon-fit-LICENSE
RUN python -c "from pathlib import Path; p=Path('/webui/index.html'); s=p.read_text(); s=s.replace('https://cdn.jsdelivr.net/npm/xterm@5.3.0/css/xterm.css','vendor/xterm.css').replace('https://cdn.jsdelivr.net/npm/xterm@5.3.0/lib/xterm.js','vendor/xterm.js').replace('https://cdn.jsdelivr.net/npm/xterm-addon-fit@0.8.0/lib/xterm-addon-fit.js','vendor/xterm-addon-fit.js'); p.write_text(s)"
COPY --from=compiled-artifacts /out/claude-code-gateway /app/claude-code-gateway
COPY --from=compiled-artifacts /out/v3-ingress /app/v3-ingress
COPY --from=compiled-artifacts /web/dist /app/web/dist
COPY images/v3/control-entrypoint.sh /usr/local/bin/v3-control
RUN chmod 755 /usr/local/bin/v3-control
COPY runtime-build/platform-version.json /app/platform-version.json
ARG V3_RELEASE
ARG V3_PARENT_REV
ARG V3_GATEWAY_REV
# 当前生成按维护信号持久取消，已保存工具组沿原账号及修订继续续接。
LABEL vibebench.product="v3" vibebench.role="control" vibebench.release=$V3_RELEASE \
    vibebench.agy-runtime-protocol="1" \
    vibebench.account-platforms="1" \
    vibebench.system-update-protocol="1" \
    vibebench.fast-system-update="1" \
    vibebench.node-image-prefetch="1" \
    vibebench.node-image-prefetch-records="1" \
    vibebench.migration-transfer-cleanup="1" \
    vibebench.local-account-rollout="1" \
    vibebench.remote-node-rolling="1" \
    vibebench.control-bluegreen="1" \
    vibebench.online-ddl="1" \
    vibebench.tui-install-handoff="1" \
    vibebench.tui-kernel-rollout="1" \
    vibebench.agy-node-sync="1" \
    vibebench.agy-unified-oauth="1" \
    vibebench.project-library-prepare="1" \
    vibebench.credential-ownership-protocol="1" \
    vibebench.isolation-version="2" \
    vibebench.parent-revision=$V3_PARENT_REV vibebench.gateway-revision=$V3_GATEWAY_REV \
    org.opencontainers.image.source="https://github.com/SilentFlower/vibecoding-bench" \
    org.opencontainers.image.revision=$V3_PARENT_REV
ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/v3-control"]

FROM python:3.12-slim-bookworm AS account
ARG HEV_VERSION=2.15.0
ARG V3_AGY_NATIVE_161_SHA256=""
ARG V3_AGY_NATIVE_161_BACKENDS=""
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential pkg-config git curl wget unzip \
    ca-certificates locales tmux jq ripgrep tini util-linux iproute2 iptables iputils-ping \
    proxychains4 unbound dnsutils procps libprotobuf-c1 libnet1 libnl-3-200 libuuid1 \
    && sed -i -E 's/^# (en_US|en_GB|ja_JP|ko_KR|de_DE|fr_FR)\.UTF-8 UTF-8/\1.UTF-8 UTF-8/' /etc/locale.gen \
    && locale-gen && rm -rf /var/lib/apt/lists/*
COPY --from=node-runtime /usr/local/bin/node /usr/local/bin/node
COPY --from=node-runtime /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
    && groupadd --gid 1000 node && useradd --uid 1000 --gid node --create-home --shell /bin/bash node
RUN groupadd --gid 1001 agy && useradd --uid 1001 --gid agy --create-home --shell /bin/bash agy
COPY agy-native-candidate/ /usr/local/bin/
RUN case "$V3_AGY_NATIVE_161_SHA256:$V3_AGY_NATIVE_161_BACKENDS" in \
      :) test -f /usr/local/bin/agy-native-candidate-unavailable \
        && test ! -e /usr/local/bin/agy-1.5.20 \
        && test ! -e /usr/local/bin/agy-1.6.1 ;; \
      93a2c733b736b700109b4efe9455e553fd97727d69f3dd3974cda0229b899a57:agy_tui) \
        test ! -e /usr/local/bin/agy-1.5.20 \
        && test "$(stat -c %s /usr/local/bin/agy-1.6.1)" = 369959912 \
        && echo "$V3_AGY_NATIVE_161_SHA256  /usr/local/bin/agy-1.6.1" | sha256sum -c - \
        && chmod 755 /usr/local/bin/agy-1.6.1 ;; \
      *) exit 1 ;; \
    esac
RUN python3 -m venv /opt/mitm && /opt/mitm/bin/pip install --no-cache-dir mitmproxy==11.1.3
ENV PATH="/opt/mitm/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
RUN case "$(uname -m)" in x86_64) arch=x86_64;; aarch64) arch=arm64;; *) exit 1;; esac \
    && wget -q --timeout=30 --tries=3 -O /usr/local/bin/hev-socks5-tunnel "https://github.com/heiher/hev-socks5-tunnel/releases/download/${HEV_VERSION}/hev-socks5-tunnel-linux-${arch}" \
    && chmod 755 /usr/local/bin/hev-socks5-tunnel
COPY images/sidecar /sidecar
COPY images/account/init.py /usr/local/bin/v3-account-init
COPY images/account/network-context.py /usr/local/bin/v3-network-context
COPY orchestrator/runtime_files.py orchestrator/runtime_diagnostics.py orchestrator/tui_workspace_launch.py /usr/local/bin/
COPY orchestrator/runtime_files.py orchestrator/tui_workspace_launch.py orchestrator/tui_process.py orchestrator/tui_capacity.py /opt/flower/tui/
COPY images/account/tui_*.py /opt/flower/tui/
COPY images/account/tui-mod /opt/flower/tui/tui-mod
COPY images/account/tui-direct-mod /opt/flower/tui/tui-direct-mod
COPY runtime-build/tui-release-kernel/ /opt/flower/tui-release-kernel/
COPY runtime-build/tui-release-kernel.zip /opt/flower/tui-release-kernel.zip
COPY orchestrator/tui_kernel_update.py orchestrator/tui_kernel_delivery.py /opt/flower/tui/
COPY orchestrator/tui_kernel_json.py /opt/flower/tui/
COPY orchestrator/tui_direct_version.py orchestrator/tui_kernel_catalog.py /opt/flower/tui/
COPY --from=tui-guard-build /tui-guard /opt/flower/tui/tui-guard
COPY --from=tui-guard-build /tui-connect.so /opt/flower/tui/tui-connect.so
RUN install -d -m 0755 /etc/claude-code /opt/flower/managed-plugins /run/flower/tui-direct
COPY images/account/cli-version.sh /usr/local/bin/v3-cli-version
COPY images/account/passthrough.py /usr/local/bin/v3-passthrough
COPY images/account/passthrough.py /opt/flower/tui/passthrough.py
COPY images/account/network-guard.py /usr/local/bin/v3-network-guard
COPY images/account/cli-control.py /usr/local/bin/v3-cli-control
COPY images/account/node-input.py /usr/local/bin/v3-node-input
COPY images/worker/task_followups.py /usr/local/bin/task_followups.py
COPY images/account/project_plan.py /usr/local/bin/v3-project-plan
COPY images/account/projects_cli.py /usr/local/bin/v3-projects-cli
RUN ln -s task_followups.py /usr/local/bin/v3-task-followups
COPY images/account/system-profile.c /opt/v3/system-profile.c
RUN cc -shared -fPIC -O2 -Wall -Wextra -Werror -Wl,-z,relro,-z,now \
    /opt/v3/system-profile.c -ldl -pthread -o /usr/local/lib/v3-system-profile.so \
    && mkdir -p /etc/v3-system-profile && touch /etc/ld.so.preload \
    && chmod 444 /etc/ld.so.preload && chmod 755 /usr/local/lib/v3-system-profile.so
COPY orchestrator/cli_quota.py /usr/local/bin/v3-cli-quota
COPY orchestrator/process_metrics.py /usr/local/bin/process_metrics.py
COPY orchestrator/process_metrics.py /usr/local/bin/v3-process-metrics
COPY --from=compiled-artifacts /out/account-sender /usr/local/bin/account-sender
COPY --from=agy-registration /opt/v3/agy-registration/ /opt/v3/agy-registration/
COPY images/v3/account-python-requirements.txt /tmp/agy-requirements.txt
COPY images/v3/agy-tui-requirements.txt /tmp/agy-tui-requirements.txt
# V2 系统提示词同形体规则由已登记内核直接按此只读绝对路径核验摘要读取，必须原位保留；
# 禁止对尚不存在的父目录使用 COPY --chmod=0444，避免 BuildKit 同步剥离 /opt/v3/python 目录遍历位。
COPY orchestrator/agy_runtime/resources/system-prompt-homoglyph-v1.json /opt/v3/python/agy_runtime/resources/system-prompt-homoglyph-v1.json
# 独立以纯预编译 wheel 安装固定版本 Pillow，防止 account 阶段已有 build-essential 时静默退回源码编译。
RUN requirement="$(grep '^Pillow==' /tmp/agy-requirements.txt)" \
    && test -n "$requirement" \
    && python3 -m pip install --no-cache-dir --no-deps --only-binary=:all: --target /opt/v3/python "$requirement" \
    && if [ -n "$V3_AGY_NATIVE_161_BACKENDS" ]; then \
      python3 -m pip install --no-cache-dir --no-deps --only-binary=:all: --require-hashes \
        --target /opt/v3/python -r /tmp/agy-tui-requirements.txt; \
    fi \
    && chmod -R a+rX,go-w /opt/v3/python \
    && chmod 0444 /opt/v3/python/agy_runtime/resources/system-prompt-homoglyph-v1.json \
    && rm /tmp/agy-requirements.txt /tmp/agy-tui-requirements.txt
COPY --from=tls-observer-build /opt/ccrb-tls-observer/ /opt/ccrb-tls-observer/
COPY --from=criu-build /opt/ccrb-criu/ /opt/ccrb-criu/
# iproute2已有libbpf运行依赖；在镜像内验证真实动态库，避免重复刷新整层系统依赖。
RUN python3 -c "import ctypes,hashlib,json,subprocess;from pathlib import Path;ctypes.CDLL('libbpf.so.1');p=Path('/opt/ccrb-criu');m=json.loads((p/'profile.json').read_text());assert all(hashlib.sha256((p/n).read_bytes()).hexdigest()==s for n,s in m['files'].items());assert subprocess.check_output([str(p/'criu'),'--version'],text=True).strip()=='Version: 4.2'"
COPY native-runtime/ccrb-runtime /usr/local/bin/ccrb-runtime
COPY --chmod=0444 native-runtime/runtime-release.json /opt/v3/runtime-release.json
RUN python3 -c "import hashlib,json;from pathlib import Path;r=json.loads(Path('/opt/v3/runtime-release.json').read_text());b=Path('/usr/local/bin/ccrb-runtime');assert b.stat().st_size==r['bytes'] and hashlib.sha256(b.read_bytes()).hexdigest()==r['sha256'];p=Path('/opt/ccrb-criu/profile.json');m=json.loads(p.read_text());m.update({k:r[k] for k in ('image_sha256','image_bytes')});p.write_text(json.dumps(m,sort_keys=True)+'\n')" \
    && chmod 755 /usr/local/bin/ccrb-runtime
RUN chmod 700 /usr/local/bin/v3-account-init /usr/local/bin/v3-network-context \
    /usr/local/bin/v3-cli-version /usr/local/bin/v3-passthrough /usr/local/bin/process_metrics.py \
    /usr/local/bin/v3-process-metrics /usr/local/bin/v3-network-guard /sidecar \
    && chmod 755 /usr/local/bin/v3-cli-quota /usr/local/bin/v3-cli-control /usr/local/bin/v3-node-input /usr/local/bin/process_metrics.py \
    && mkdir -p /workspaces /run/v3 /etc/mitm /var/lib/dbus
WORKDIR /home/node
ARG V3_RELEASE
ARG V3_PARENT_REV
ARG V3_GATEWAY_REV
LABEL vibebench.product="v3" vibebench.role="account" vibebench.release=$V3_RELEASE \
    vibebench.agy-runtime-protocol="1" vibebench.agy-runtime-source-sha256=$V3_AGY_NATIVE_161_SHA256 \
    vibebench.agy-tool-continuation-protocol="1" \
    vibebench.agy-progress-prompt-protocol="1" \
    vibebench.agy-subagent-prompt-protocol="1" \
    vibebench.agy-auto-compact-protocol="1" \
    vibebench.agy-credential-relay-protocol="1" \
    vibebench.agy-pdf-render-protocol="1" \
    vibebench.agy-hot-switch-protocol="1" \
    vibebench.sender-body-zstd-protocol="1" \
    vibebench.agy-runtime-161-candidates=$V3_AGY_NATIVE_161_BACKENDS \
    vibebench.agy-generation-seconds="240" \
    vibebench.agy-tui-stream-seconds="1800" \
    vibebench.account-platforms="1" vibebench.agy-auth-source-sha256=$V3_AGY_NATIVE_161_SHA256 \
    vibebench.tui-sender-protocol="1" \
    vibebench.tui-session-host="1" \
    vibebench.tui-kernel-abi="flower-v2-source/1" \
    vibebench.tui-managed-oauth="1" \
    vibebench.tui-managed-policy="1" \
    vibebench.tui-direct-protocol="1" \
    vibebench.tui-direct-default="1" \
    vibebench.tui-install-handoff="1" \
    vibebench.system-update-protocol="1" vibebench.account-runtime-protocol="1" \
    vibebench.fast-system-update="1" \
    vibebench.credential-ownership-protocol="1" \
    vibebench.isolation-version="2" \
    vibebench.cli-install-version="2" \
    vibebench.cli-scratchpad-protocol="1" \
    vibebench.native-runtime="293-raw-1" \
    vibebench.native-runtime-versions="2.1.293" \
    vibebench.native-platform-managed="1" \
    vibebench.native-tls-observer="1" \
    vibebench.native-criu="1" \
    vibebench.system-profile-version="1" \
    vibebench.computer-profile-version="1" \
    vibebench.parent-revision=$V3_PARENT_REV vibebench.gateway-revision=$V3_GATEWAY_REV \
    org.opencontainers.image.source="https://github.com/SilentFlower/vibecoding-bench" \
    org.opencontainers.image.revision=$V3_PARENT_REV
ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/v3-account-init"]

# 显式测试目标覆盖二进制，正式 control/account 目标完全不依赖此阶段。
FROM backend AS verification-backend
RUN --mount=type=cache,id=vibebench-v3-cargo-registry,target=/usr/local/cargo/registry,sharing=locked \
    --mount=type=cache,id=vibebench-v3-cargo-git,target=/usr/local/cargo/git,sharing=locked \
    --mount=type=cache,id=vibebench-v3-cargo-target,target=/source/services/gateway/target,sharing=locked \
    cargo build --locked --release --bins --features v3-verification \
    && cp target/release/claude-code-gateway target/release/v3-ingress /out/

FROM account-sender-build AS verification-sender-build
RUN --mount=type=cache,id=vibebench-v3-cargo-registry,target=/usr/local/cargo/registry,sharing=locked \
    --mount=type=cache,id=vibebench-v3-cargo-git,target=/usr/local/cargo/git,sharing=locked \
    --mount=type=cache,id=vibebench-v3-sender-cargo-target,target=/source/services/sender/target,sharing=locked \
    V3_NATIVE_RUNTIME_RELEASE_JSON="$(cat /tmp/ccrb-release.json)" cargo build --locked --release --bin account-sender --features account-sender/v3-verification \
    && cp target/release/account-sender /out/

FROM control AS verification-control
COPY --from=verification-backend /out/claude-code-gateway /app/claude-code-gateway
COPY --from=verification-backend /out/v3-ingress /app/v3-ingress
LABEL vibebench.verification="extra-ca"

FROM account AS verification-account
COPY --from=verification-sender-build /out/account-sender /usr/local/bin/account-sender
LABEL vibebench.verification="extra-ca"
