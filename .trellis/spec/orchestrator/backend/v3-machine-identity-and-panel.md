---
applies_to: [services/orchestrator/account_isolation.py, services/orchestrator/account_runtime.py]
triggers: [持久计算机身份, DMI读取, 物理特征面板]
---

# v3 持久计算机身份、DMI 与只读物理特征面板

## Scenario: v3 持久计算机身份与 DMI 常规读取

### 1. Scope / Trigger

- 修改计算机身份生成、`fingerprint_json.computer_profile`、DMI 读取库或跨重建持久性时适用。沿用前一场景的 CPU／内核、三角色权限和 CLI 待对账契约，不接入闭源生成器、不新增生产迁移入口。

### 2. Signatures

```text
fingerprint_json.computer_profile = {
  schema: 1, template_id: string,
  dmi: {manufacturer: string, product: string, version: string,
        family: string, serial: string, uuid: string}
}
generate_computer_profile(system_profile: dict) -> dict
validate_computer_profile(profile: dict, system_profile: dict) -> dict
render_computer_profile(profile: dict, system_profile: dict) -> dict[str, str]
verify_computer_profile(container, profile: dict, system_profile: dict) -> None
account 镜像能力标签：vibebench.computer-profile-version="1"
只读标记：/etc/v3-system-profile/computer-profile-version，内容为 1 加换行
```

### 3. Contracts

- 旧 `system_profile` schema=1 保持不变。计算机对象和 dmi 对象必须精确匹配声明的键；schema 必须为整数 1，不能用 bool。已登记CPU优先选同代合成机型，其余使用不绑定CPU的`portable-computer-v1`；已有机型随原画像迁移，serial和UUID保持。模板ID及显示内容只追加、不重解释，也不声称是原厂DMI快照。
- serial 为独立随机生成的 16 位大写十六进制，uuid 为独立标准小写 UUIDv4；不从 MAC、machine-id、账号或官方设备身份派生。已有合法 hostname、MAC、machine-id、时区／语言、CPU／内核、HOME、凭据及绑定继续保留；CPU 能力、实际限额和 RSS 不随机替换。
- `prepare_system_profile` 在环境锁内、CLI 创建前读取实际 CPU；Docker 读取位于 SQLite 写事务外。`BEGIN IMMEDIATE` 后重读本行指纹、generation 和 container_id，仅缺 key 才生成；不持全局 jobs 锁等待 SQLite。UUID 占用查询与首次提交位于同一事务，未发布碰撞最多尝试 8 次；已保存重复值报错，不能旋转身份。
- 先提交完整权威 JSON，再用逐级 O_NOFOLLOW 的原子写入渲染只读文件。画像和 dmi 目录 root 所有且 0755，文件 0444，计算机标记最后发布；提交后渲染失败、旧 row 重试或并发初始化都从 DB 复用同一对象。新任务、恢复、进程重启、唤醒、重建和镜像更新不重抽；legacy reprofile 也保留合法计算机对象。
- 仅 CLI 加载共享库与只读画像，不新增 capability。将 `/sys/class/dmi/id` 和 `/sys/devices/virtual/dmi/id` 下的 sys_vendor、product_name、product_version、product_family、product_serial、product_uuid 映射到同一 dmi 子目录；精确目录打开、相对目录 fd 与受支持 chdir 后读取也适用，不依赖宿主存在 DMI 目录。
- 内容和元数据共用路径映射：普通／fortified open、fopen，以及 stat/lstat/stat64/lstat64、fstatat/fstatat64、statx、access/faccessat、旧 glibc stat ABI。x86_64 的动态 libc `syscall(SYS_statx, ...)` 同样映射，以覆盖 Node/libuv；其它 syscall 保留原始参数和 errno。不得用 va_arg 读取未传入参数，零参数和六参数透传均须实测。
- `O_TMPFILE` 包含 `O_DIRECTORY` 位，必须按完整 mask 判断，不能把 `O_RDONLY | O_DIRECTORY` 当作写入。写入仍走原接口；白名单外保持原行为，不扩大为整棵 sysfs 仿真。静态程序、直接内联系统调用、CPUID、符号链接别名、完整 SMBIOS／dmidecode 和未列路径仍在覆盖边界外。
- 能力标签不代替实际证据：创建和 CLI 入口校验两目录六字段的内容、存在、可读和不可写。旧实例只能显式空闲重建；坏对象／旧 CLI 只隔离 CLI，健康独立 API 保留。库初始化区分旧画像缺标记和已发布标记损坏，后者拒绝 DMI 读取，不回退宿主值。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| key 缺失且处于受控创建窗口 | 生成并提交一次；旧基础身份和未知顶层字段保留 |
| 显式 null、未知键／版本／模板、格式坏或跨 CPU 代际 | ValueError，原记录保留，不重新随机 |
| 已提交 JSON，但文件发布或后续创建失败 | 停止本代已创建角色，重试复用已提交身份 |
| 新值 UUID 碰撞／已有 UUID 重复 | 首次发布前有界重试／已有身份报错不旋转 |
| 活动 job、CLI 已存在或 generation 改变 | 拒绝应用，等待合法空闲维护 |
| account 镜像缺少计算机能力 | 创建前拒绝，要求同批支持镜像 |
| 两目录内容或权限探针不符 | CLI 待对账，不能仅据标签报告已加载 |
| 已发布标记无效，或 DMI 文件不可读、类型／权限／有界单行格式损坏 | 常规 DMI 读取返回 EIO，不回退预置宿主内容 |

### 5. Scenarios and Examples

- 正常：保存兼容的 CPU 与计算机对象，独立控制端进程恢复、停止唤醒和另一批镜像显式重建后，规范化静态身份 SHA256 相同，实际 DMI 与 DB 一致。
- 基础：旧记录有合法 CPU／内核但缺计算机对象，在空闲重建时只增补后者；旧 CPU、时区和设备配置保持。
- 错误用法：`if not saved.get('computer_profile'): ...` 把损坏的 null 重新随机。正确处理：仅检查 key 是否存在，存在则严格校验：

```python
if 'computer_profile' not in saved:
    saved['computer_profile'] = generate_computer_profile(saved['system_profile'])
validate_computer_profile(saved['computer_profile'], saved['system_profile'])
```

- 错误用法：cat 输出合成文本就报告完成，或 stat 失败后显示缓存页面值。正确处理：分别用 Python、Node 和原生 C 校验内容、exists/stat、access 和相对目录接口，并在预置宿主 DMI 与缺 DMI 两种环境下验证。

### 6. Tests Required

- `test_system_profile.py`覆盖Naples／Cezanne候选、未知CPU通用机型、独立serial／UUID、严格键和格式校验、跨宿主保留原机型；机型与保存画像的内部关联仍核验，型号之外真实CPU原文继续断言。
- `test_account_runtime.py` 覆盖两个独立运行时共享 SQLite 的首次并发、提交后写文件失败及 stale row 重试、损坏记录拒绝、未发布 UUID 碰撞、旧身份／legacy reprofile 保留和健康 API 不受 CLI 门禁影响。
- `verify_system_profile.py --manifest` 与原生探针覆盖两目录六字段、Node/libuv statx、元数据／权限／只读、相对 fd／cwd、零／六参数 syscall 和 errno、静态／CPUID 边界，以及已有宿主值和坏标记不回退。
- `run_local_verification.py` 核对跨任务／恢复／重建、三角色权限、HOME／凭据和 CLI／API 隔离；任务研究中的 `identity_lifecycle_probe.py` 使用独立控制端进程、持久合成 SQLite 和两批真实镜像证明静态摘要、HOME／设备配置保持。真实账号、OAuth、模型和公网遥测不用于本地验收。


## Scenario: v3 只读物理特征面板与观察快照

### 1. Scope / Trigger

修改环境详情、配置与容器观察对照、物理探针或快照缓存时适用。展示已有身份和真实资源口径，采集不创建/唤醒/重建环境、不生成指纹、不调用模型或 OAuth。

### 2. Signatures

```text
GET /api/environments -> 每行增加 physical_features 与关联账号 run_window
POST /api/environments/{environment_id}/physical-features/refresh -> {ok: true}
AccountRuntime.refresh_physical_features(row: dict) -> None
validate_features(payload: object) -> dict
configured_features(row: dict) -> dict
physical_features_summary(row: dict, path: Path, now: float) -> dict
runtime/physical-features.json = {
  schema: 1, environment_id: string, generation: integer,
  container_id: string, observed_at: UTC秒, values: 白名单字段对象
}
```

### 3. Contracts

- 白名单为 runtime_type、hostname、os、kernel、architecture、cpu、cpu_visible、cpu_affinity、cpu_quota、memory_bytes、account_memory_bytes、root_disk、mac、manufacturer、product、version、family、serial、uuid、shell、package_manager、toolchain、timezone、locale、machine_id。不采集完整环境变量、命令、凭据或 machine-id 内容，后者只返回是否存在。
- 配置取已保存 fingerprint/system_profile/computer_profile，不为展示补齐身份；探针只读当前 CLI 本机文件和可执行工具。CPU 分开显示可见数量、亲和性及配额；RAM 来自实际 cgroup 上限，memory_bytes 对比 CLI 分配，account_memory_bytes 仅列账号合计预算。legacy 对比原总预算，未知不补零，0 只表示明确无限制；不把宿主总内存、RSS 或 RAM+swap 当作 CLI RAM。
- 列表只读已有缓存并沿原路径读取角色状态，不执行探针。显式刷新按 owner → profile → environment 非阻塞取锁，锁内重读当前代；由 role_container/既有归属核对定位 CLI，有活动 CLI job 或停止容器即拒绝。UID1000、/tmp 下运行 `timeout --signal=KILL 5 python3 -I -c <固定探针>`，Docker SDK 沿已有有限传输超时，不改共享 client 超时。
- 输出不超过 64 KiB，schema 必须整数 1，顶层及 values 必须精确匹配声明键。数字字段为非 bool、非负且小于 2^53 的整数；machine_id 为 bool；其它值为 null 或最多 512 字符的非空字符串，拒绝码点小于 32 的控制字符。
- 成功才 atomic_json 原子发布 root 私有 0600 快照；采集失败、超时、坏输出均保留旧观察。读取使用 O_NOFOLLOW/O_NONBLOCK，仅普通文件，限制 64 KiB；核对归属、代次类型、容器 ID、有限正 observed_at 且不超 now+60 秒。
- summary 返回 status、message、observed_at、generation、fields；字段为 `{key,label,configured,observed,status}`。快照状态 missing/cached/stale/invalid，逐字段 match/mismatch/observed/unobserved/stale；旧代或容器 ID 不符仍保留合法旧值和时间，明确标旧代。cached 只表示本代的上次观察，不承诺实时；保存值不回填到实测。
- UI 用独立列显示保存配置、容器实测及对照，标采集时间和缺失项；所有来自快照的文字先转义，窄屏可横向查看。停止/占用时禁用刷新，后端仍独立校验。刷新失败保留旧值并明确提示，不能自动修复指纹或放宽容器权限。
- 当地时钟和运行窗口沿账号已固化时区，契约见 [当地运行窗口](database-account-schedule-window.md#scenario-v3-账号当地运行窗口与准备后复查)。物理缓存与 SQLite 时段各自独立，不互相假设采集或环境创建已执行。

### 4. Validation & Error Matrix

| 条件 | 结果 |
| --- | --- |
| v3 未启用或环境不存在/关联账号已删除 | 404，不采集 |
| 锁占用、活动 CLI、停止或归属冲突 | 409，保留旧观察，不启动或重建 |
| 探针超时、非零退出或非法输出 | 409，固定采集失败说明，旧快照保留 |
| Docker/请求传输/系统读取失败 | 503，固定说明，旧快照保留 |
| 缺少缓存、坏格式/链接/越界或跨环境快照 | missing 或 invalid，实测未知，配置仍独立展示 |
| 合法旧代观察 | stale，保留旧时间和值，不标为当前一致 |
| 配置与实测不同 | mismatch，如实显示，不自动重抽/改写身份 |

### 5. Scenarios and Examples

- 正常：点击空闲环境的“刷新实测”，真实 DMI/CPU/内核/时区与配置一致，CLI cgroup RAM 与账号总预算分列；指纹、HOME、凭据及绑定摘要保持。
- 基础：从未采集的环境只显示配置和未采集；停止后打开页面仍显示合法上次观察，不唤醒容器。重建后旧快照标 stale，等空闲显式刷新。
- 错误用法：把 fingerprint 值填入 observed、用 /proc/meminfo 总量当 RAM，或为 GET 调 ensure。正确处理：保存值与真实观察分列，使用 cgroup 限额，列表只读缓存。
- 错误用法：把缓存文本拼成 HTML、遇到采集失败清空旧快照，或采集期间绕过 owner/profile 锁。正确处理：白名单严格校验、转义输出、成功才替换，并在锁内复核归属和代次。

### 6. Tests Required

- test_physical_features.py：无快照、实际 CLI/legacy RAM 口径、相同/差异、旧代、跨环境、坏类型/数值/控制字/额外字段及链接拒绝；配置不冒充实测。
- test_account_runtime.py：只读采集命令与截止/UID、缓存权限、停止/占用不 exec、失败不覆盖、身份和凭据保持。
- run_local_verification.py --manifest <联合清单> --run-windows-only：实际 CLI 采集 DMI/CPU/内核、cgroup、时区和 locale，核对配置、私有快照及采集前后凭据/指纹摘要。
- verify_stack.py --manifest <联合清单> --browser --run-boundaries：页面/API/SQLite 与缓存对照、停止不唤醒、来源与旧值、XSS、1280/390px 明暗主题；保持独立 API/CLI 生命周期回归。

