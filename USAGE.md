# xiaomi-camera-archiver 中文操作手册

> 面向部署、日常运维与故障排查；实现原理、测试与完整日志键表见 [README.md](README.md)。

## 1. 简介与工作原理

本服务把小米摄像头事件触发的碎片录像，按**机位 + 录制起始小时**合并为整小时归档，校验通过后删除源片段；磁盘空间不足时可按策略清理最旧的旧归档。单进程单线程，纯 Python 标准库 + 镜像内 `ffmpeg/ffprobe`。视频根（宿主机与容器内路径一致）：`/media/devmon/sda1-usb-WDC_WD50_00LPVX-/lost+found/share/xiaomi_camera_videos`。

| 机位 | 源结构 | 文件名规则（示例） |
| --- | --- | --- |
| `607ea4c67336`（1080p） | `YYYYMMDDHH/` 小时子目录 | `^(\d{2})M(\d{2})S_(\d{10})\.mp4$`，如 `29M06S_1756700946.mp4`；第 3 段是录制起始 epoch 秒（固定 UTC+8 换算），前两段仅用于一致性校验 |
| `E4AAECF565A0`（4K） | 扁平目录，无子目录 | `^00_(\d{14})_(\d{14})\.mp4$`，如 `00_20251214095826_20251214103438.mp4`；两段均为本地时间 `YYYYMMDDHHMMSS` |

- 扫描：`CAMERA_IDS` 为空时自动发现根下一级机位目录（跳过 `vidio` 与隐藏目录）；无法解析的文件不删不移，仅计入 `unparsable_files`。
- 分组与归档：按 `(机位, 录制起始小时)` 分组，组内按开始时间升序；输出到 `<机位>/<YYYYMMDD>/<YYYYMMDD>_<HH>.mp4`。同名已存在（迟到/补传片段）时依次命名为 `_p2`、`_p3`……（不会生成 `_p1`）。
- 空小时/空天属正常：录制由事件触发，时间轴大量空档不生成占位、不等待不存在的片段，也不产生日志噪音。
- 静默与稳定性：默认要求"小时结束后再静默 `QUIET_PERIOD_MINUTES`（120 分钟）"且"组内最新片段 mtime 已静默"；默认还要求 `(size, mtime)` 与上一轮扫描完全一致（`REQUIRE_STABLE_SNAPSHOT=true`），首次见到的组或重启后首轮只记基线。
- 合并方式：多片段使用 `ffmpeg -f concat -safe 0 -i list.txt -c copy`，**视频流永不转码**；单片段不调用 ffmpeg，直接移动。
- 音频回退：批次中存在 MP4 不兼容音频编码（尤其 1080p 的 `pcm_alaw`；`pcm_*` 一律视为不兼容）时，仅对音频回退 `-c:a aac -b:a 64k`（ffmpeg 原生 aac 支持时追加 `-aac_coder fast`），视频仍 `-c copy`；输出仍是 MP4。转码批次的体积校验先按每个片段的源音频码率与回退目标码率（64kbps）之差计算预期缩减量，再套用 `AUDIO_TRANSCODE_SIZE_TOLERANCE`（默认 0.8）；若音频码率/时长非法或元数据物理不自洽（估算音频字节 > 片段大小、缩减量 >= 源总大小），整批回退为源总大小基准。
- 所有"当前时间"统一使用固定 UTC+8（不依赖容器/宿主机时区），启动日志有 `tz_selfcheck` 自检。

## 2. 环境要求

- **服务器**：Armbian OneCloud（armv7l/armhf，Debian 12，Docker 28 + compose v2）为参考环境；兼容其它装有 Docker 的 Linux 平台（镜像在目标机本机构建）。Windows 仅用于开发，不建议作为运行环境。
- **Docker 与 docker compose v2**：`docker compose` 插件可用；`docker-compose.yml` 中服务名/容器名均为 `xiaomi-archiver`，镜像 tag 为 `xiaomi-camera-archiver:armhf`。构建时拉取 `debian:bookworm-slim` 并执行 `apt-get install`（python3/ffmpeg/tzdata/ca-certificates），运行时不联网。
- **ffmpeg / ffprobe**：由 `Dockerfile` 在镜像内安装（`debian:bookworm-slim` + `python3` + `ffmpeg`），宿主机不必单独安装；宿主机已有 `ffprobe` 时手动校验更方便。
- **挂载**：`docker-compose.yml` 将整块目标盘 1:1 挂载到容器同路径 `/media/devmon/sda1-usb-WDC_WD50_00LPVX-`，保证 `CAMERAS_ROOT` 绝对路径在内外一致；同时挂载 `./state:/app/state`、`./logs:/app/logs`，并限制 `mem_limit: 512m`、`restart: unless-stopped`。若改动挂载路径，需同步修改 `.env` 的 `CAMERAS_ROOT`；输出目录必须在 `CAMERAS_ROOT` 的 realpath 之下，否则批次会被 `batch_rejected reason=unsafe_output_dir` 拒绝。

## 3. 快速开始（服务器部署）

### 3.1 上传工程到 `/opt/xiaomi-camera-archiver`

在 Windows 工程父目录（包含 `xiaomi-camera-archiver` 的目录，即 `<项目目录>` 的上一级）执行（系统自带 `tar/scp/ssh`；将 `SERVER_IP` 换为服务器地址，密码按提示交互输入，不写入命令）：

```powershell
tar -czf xiaomi-camera-archiver.tar.gz --exclude "xiaomi-camera-archiver/logs" --exclude "xiaomi-camera-archiver/state" --exclude "xiaomi-camera-archiver/app/__pycache__" xiaomi-camera-archiver
scp .\xiaomi-camera-archiver.tar.gz root@SERVER_IP:/tmp/
ssh root@SERVER_IP "mkdir -p /opt && tar -xzf /tmp/xiaomi-camera-archiver.tar.gz -C /opt"
```

- Linux/macOS/WSL 可用等价 `tar ... && scp ... && ssh ...`；首次部署也可 `scp -r xiaomi-camera-archiver root@SERVER_IP:/opt/`；若 `/opt/xiaomi-camera-archiver` 已存在请用 tar 方式（包内不含 `.env`、`state/`、`logs/`，不覆盖现有配置与状态）。PuTTY 可用 `pscp -r -pw "<密码>" .\xiaomi-camera-archiver root@SERVER_IP:/opt/`（仅首次且目标目录不存在时，避免目录嵌套）。

### 3.2 准备 `.env`

```bash
ssh root@SERVER_IP
cd /opt/xiaomi-camera-archiver && cp .env.example .env && vi .env
```

至少确认：`CAMERAS_ROOT` 为默认视频根且目录存在；`CAMERA_IDS=` 留空自动发现两个机位（只跑某机位时填 `607ea4c67336` 或 `E4AAECF565A0`）；`DRY_RUN=false`、`RUN_ONCE=false`、`CAMERA_DATE_FILTER=`（空）、`REQUIRE_STABLE_SNAPSHOT=true`。空间策略默认 `CLEANUP_ENABLED=true`、`CLEANUP_KEEP_DAYS=0`（见第 6 节）。所有变量空值等价默认值；非法值启动失败（退出码 2）。

### 3.3 构建镜像

```bash
cd /opt/xiaomi-camera-archiver && docker compose build
```

armhf 本机原生构建，无需 buildx；镜像 tag `xiaomi-camera-archiver:armhf`。

### 3.4 安全验证三步（先验证再常驻）

**① 全量 dry-run**：只扫描并输出计划摘要，仅写 `logs/archiver.log`，不写 `state/`、不建目录、不移动/删除任何视频。

```bash
cd /opt/xiaomi-camera-archiver && docker compose run --rm -e DRY_RUN=true -e RUN_ONCE=true xiaomi-archiver; echo "exit=$?"
grep -E 'dry_run_summary|dry_run_batch|dry_run_space' logs/archiver.log | tail -n 40
```

> dry-run 成功退出码为 0。`dry_run_summary` 的 `mergeable=0` 可能正常（单轮首次快照只记基线）；看 `time_eligible` 与 `dry_run_batch ... stable=false` 评估预期行为。

**② 单小时实跑**（`docker compose run --rm` 临时容器，不改 `.env`；先确保常驻**未运行**，已启动先 `docker compose stop xiaomi-archiver`，否则争抢 `flock` 只记 `lock_busy` 并以退出码 1 结束；把 `2025090112` 换成实际 `YYYYMMDDHH`，该小时须已满足"小时结束 + 静默期"且组内最新 mtime 静默）：

```bash
cd /opt/xiaomi-camera-archiver
docker compose stop xiaomi-archiver   # 常驻尚未启动时可跳过
docker compose run --rm -e DRY_RUN=false -e RUN_ONCE=true -e REQUIRE_STABLE_SNAPSHOT=false -e CAMERA_DATE_FILTER=2025090112 xiaomi-archiver; echo "exit=$?"
```

- `REQUIRE_STABLE_SNAPSHOT=false`：单轮跳过"两轮 `(size, mtime)` 快照一致"（单轮本无法满足），但仍强制"小时结束 + `QUIET_PERIOD_MINUTES`"且组内最新 mtime 静默。
- `CAMERA_DATE_FILTER=YYYYMMDDHH`：只处理匹配该日期/小时前缀的批次（也支持 `YYYYMMDD` 整天）；**非空时自动强制关闭清理**（日志 `cleanup_disabled_by_date_filter`），不会为腾空间删除其他日期/机位归档。退出码：`0` 成功；`1` 批次失败/空间不足中止/状态异常（如 `lock_busy`）；`2` 配置或启动校验失败。

**③ 检查输出、校验可播放与源删除**（1080p 示例；4K 换成 `E4AAECF565A0`，源片段为扁平目录）：

```bash
ls -lh "/media/devmon/sda1-usb-WDC_WD50_00LPVX-/lost+found/share/xiaomi_camera_videos/607ea4c67336/20250901/"   # a) 预期 20250901_12.mp4，迟到补传为 _p2 等
ffprobe -v error -show_entries format=duration,size:stream=codec_type,codec_name -of default=noprint_wrappers=1 "/media/devmon/sda1-usb-WDC_WD50_00LPVX-/lost+found/share/xiaomi_camera_videos/607ea4c67336/20250901/20250901_12.mp4"   # b) 宿主机无 ffprobe 改用 docker compose run --rm --entrypoint ffprobe xiaomi-archiver ...
grep -E 'merge_done|source_deleted|hour_dir_removed|cleanup_disabled_by_date_filter|merge_failed' logs/archiver.log | tail -n 30   # c) 合并指标/源已删/空目录回收/清理被禁用
ls -la "/media/devmon/sda1-usb-WDC_WD50_00LPVX-/lost+found/share/xiaomi_camera_videos/607ea4c67336/2025090112/" 2>/dev/null || echo "小时目录已删空"   # d) 源小时目录应已空并被删
```

`merge_done` 应显示 `source_duration` / `output_duration`（输出 >= 源时长之和 × 95%）、`source_bytes` / `output_bytes`（普通 >= 90%；音频回退转码先按音频码率差校正预期体积，再 >= 80%）、`audio_transcoded`、`audio_codecs`、`size_tolerance`。出现 `merge_failed` 时源保留，按第 8 节排查。

### 3.5 常驻启动与确认

```bash
cd /opt/xiaomi-camera-archiver && docker compose up -d
docker ps --filter name=xiaomi-archiver --format 'table {{.Names}}\t{{.Status}}\t{{.Image}}'
docker logs -f --tail=100 xiaomi-archiver          # Ctrl+C 仅退出日志跟踪，不停止容器
```

- 确认 `.env` 中 `DRY_RUN=false`、`RUN_ONCE=false`、`CAMERA_DATE_FILTER=`（空），否则常驻会持续干跑或只跑一轮；启动日志应出现 `startup`、`startup_guards`、`startup_paths`、`tz_selfcheck offset=+08:00 ...`、`startup_cameras`；归档候选数 `startup_archive_candidates` 在首轮扫描时记录一次（不再启动时额外做一次全盘扫描）。
- 健康检查有 90 秒 `start-period`，之后 `docker ps` STATUS 才变为 `(healthy)`；默认 `REQUIRE_STABLE_SNAPSHOT=true` 下重启后首轮只记基线，第二轮（默认 5 分钟后）才可能实际合并。

## 4. 配置说明

`.env` 位于 `/opt/xiaomi-camera-archiver/.env`（由 `.env.example` 复制）。全部配置在**容器启动时读取一次**：以上所有变量（含 `CONFIG_FILE` 覆盖项）修改后均需 `docker compose up -d`（或 `--force-recreate`）**重建容器**才生效，`docker compose restart` 不会重读 `.env`；仅 `state/`、`logs/` 下运行期文件无需重启即可查看。可选的 `CONFIG_FILE` 指向的 JSON 会覆盖同名环境变量（键名不区分大小写，未知键仅记 `WARNING config_file_unknown_keys`，文件必须存在且为 JSON 对象）。空字符串等价默认值；数值/枚举非法时启动失败（退出码 2）；交叉约束：`MAX_CONSECUTIVE_FAILURES` 与 `QUARANTINE_AFTER_ATTEMPTS` 均不得大于 `BATCH_MAX_ATTEMPTS`，否则启动失败（退出码 2）。完整参数说明参见 README 第 3 节。

| 变量 | 默认值 | 作用与调整建议 |
| --- | --- | --- |
| `CAMERAS_ROOT` | `/media/devmon/sda1-usb-WDC_WD50_00LPVX-/lost+found/share/xiaomi_camera_videos` | 视频根，容器内同路径；必须存在、不能为 `/` 且至少含一个机位（或白名单机位至少存在一个），否则启动失败（退出码 2） |
| `CAMERA_IDS` | 空 | 机位白名单（逗号分隔）；空=自动发现根下一级目录（跳过 `vidio`/隐藏目录）。只跑某机位时填 `607ea4c67336` 或 `E4AAECF565A0` |
| `LOG_DIR` | `/app/logs` | 容器内日志目录，映射宿主机 `./logs`；一般无需修改（若改需同步 `docker-compose.yml` 挂载） |
| `STATE_DIR` | `/app/state` | 容器内状态目录（锁/state.json/心跳），映射宿主机 `./state`；一般无需修改（同上） |
| `SCAN_INTERVAL_SECONDS` | `300` | 常驻循环间隔秒（1~86400）；调大省 CPU/IO 但响应更慢，调小更及时 |
| `QUIET_PERIOD_MINUTES` | `120` | 静默期分钟（0~43200）：小时结束 + 静默期，且组内最新 mtime 已静默才合并；调小归档更快，但迟到补传更易产生 `_p2` |
| `MAX_BATCHES_PER_CYCLE` | `5` | 每轮最多处理批次数（1~1000），按小时从早到晚；积压多可调大，ARM 慢机建议保持较小 |
| `REQUIRE_STABLE_SNAPSHOT` | `true` | 是否要求两轮 `(size, mtime)` 快照一致；生产常驻保持 `true`；仅单轮冒烟时用 `-e` 设 `false` |
| `SIZE_TOLERANCE` | `0.9` | 非音频转码批次输出/源体积下限（0<值<=1）；低于即 `size_short` 删 `.part` 留源 |
| `AUDIO_TRANSCODE_SIZE_TOLERANCE` | `0.8` | 音频回退转码批次的体积下限（0<值<=1）；预期体积先按 (源音频码率 - 64kbps) × 时长 / 8 扣减后再乘该值；缺音频码率/时长、元数据物理不自洽或缩减量 >= 源大小时回退源大小 × 阈值 |
| `SPACE_SAFETY_FACTOR` | `1.2` | 需求空间 = 源总大小 × 系数（1.0~10.0）；`FASTSTART=true` 时必须 >=2.0，否则拒绝启动 |
| `MIN_FREE_SPACE_GB` | `2` | 预检后必须保留的可用空间 GiB（>=0，<=100000）；磁盘宽裕可调高，紧张勿低于安全余量 |
| `CLEANUP_ENABLED` | `true` | 空间不足时是否允许清理本工具生成的旧归档；`false` 则不足直接跳过批次 |
| `CLEANUP_KEEP_DAYS` | `0` | `0`=关闭天数保护（按录制时间从最旧开始删）；`>0`（<=3650）只删录制时间与 mtime 均早于该天数的归档 |
| `FASTSTART` | `false` | 是否加 `-movflags +faststart`；本地归档无需开启，开启会全量重写一遍、峰值空间约翻倍且必须 `SPACE_SAFETY_FACTOR>=2.0` |
| `DRY_RUN` | `false` | `true` 只输出计划日志（仅写 `LOG_DIR`，不写 `STATE_DIR`、不建目录、不动视频）；验证时用 `-e` 临时覆盖，勿长期留 `true` |
| `RUN_ONCE` | `false` | `true` 只跑一轮后退出（配合 `DRY_RUN`/`CAMERA_DATE_FILTER` 验证）；常驻保持 `false` |
| `CAMERA_DATE_FILTER` | 空 | 只处理匹配日期前缀的批次：`YYYYMMDD` 或 `YYYYMMDDHH`；非空时**强制关闭清理**（`cleanup_disabled_by_date_filter`）；不按机位过滤，仅用于小范围验证 |
| `MAX_CONSECUTIVE_FAILURES` | `5` | 同 `(机位,小时)` 连续失败达此次数后进入指数退避（1~1000，必须 <= `BATCH_MAX_ATTEMPTS`）；调大则重试更久才退避 |
| `FAILURE_BACKOFF_HOURS` | `6` | 首次 `batch_stuck` 退避基准时长（小时，0~8760）；此后按 `基准 × 2^(count - MAX_CONSECUTIVE_FAILURES)` 指数退避，封顶 48 小时；到期自动重试 |
| `BATCH_MAX_ATTEMPTS` | `6` | 同 `(机位,小时)` 失败达到此次数后标记终态 `quarantined`（记 `ERROR batch_quarantined`），不再自动重试（1~1000，必须 >= `MAX_CONSECUTIVE_FAILURES` 且 >= `QUARANTINE_AFTER_ATTEMPTS`） |
| `QUARANTINE_AFTER_ATTEMPTS` | `3` | 失败原因为 `source_probe_failed:<文件名>` 且达此次数时，将坏片段移到 `<机位>/_quarantine/<YYYYMMDDHH>/` 并清除该组失败记录（1~1000，必须 <= `BATCH_MAX_ATTEMPTS`）；目标已存在时带时间戳/序号保存不覆盖 |
| `MAX_RETRIES_PER_CYCLE` | `2` | 每轮最多重试多少个到期失败组（0~1000）；剩余 `MAX_BATCHES_PER_CYCLE` 名额留给新批次，防止永久失败组饿死正常队列 |
| `ORPHAN_PART_MAX_AGE_HOURS` | `6` | 启动时清理超过该时长的孤儿 `*.part.mp4`/`*.concat.txt`（0=禁用，0~8760）；严格限定在本工具归档命名的 `<机位>/<YYYYMMDD>/` 目录 |
| `LOG_LEVEL` | `INFO` | `DEBUG/INFO/WARNING/ERROR/CRITICAL`；排障时可临时设 `DEBUG`（额外输出如 `ffmpeg_cmd`、`hour_dir_mismatch_file`） |
| `FFMPEG_BIN` | `ffmpeg` | ffmpeg 可执行文件（镜像内已安装）；一般无需修改 |
| `FFPROBE_BIN` | `ffprobe` | ffprobe 可执行文件；一般无需修改 |
| `CONFIG_FILE` | 空（`.env.example` 中注释） | 可选 JSON 配置文件路径，覆盖以上同名变量（键名不区分大小写，`CONFIG_FILE` 自身不参与覆盖）；文件必须存在且为 JSON 对象 |

## 5. 日常运维命令

以下命令均在 `/opt/xiaomi-camera-archiver` 执行。宿主机文件位置：`logs/archiver.log`（容器内 `/app/logs/archiver.log`，`RotatingFileHandler` 10MB × 5，另有 `.1`~`.5`；容器 stdout 由 Docker `json-file` 10MB × 3 限制）；`state/state.json`（统计、失败退避与 `quarantined` 终态）、`state/heartbeat`（心跳，epoch 秒）、`state/archiver.lock`（flock 锁文件，DRY_RUN 不创建），容器内 `/app/state/`。

```bash
cd /opt/xiaomi-camera-archiver
# 实时日志（常驻容器 stdout / 共享文件日志，后者也含 docker compose run 验证日志）
docker compose logs -f --tail=100 xiaomi-archiver
tail -f logs/archiver.log
# 归档进度（state.json：last_run_at / stats / failures）
python3 -m json.tool state/state.json
docker compose exec xiaomi-archiver python3 -m json.tool /app/state/state.json   # 宿主机无 python3 时用（需容器运行中）
# 磁盘空间与视频目录占用
df -h /media/devmon/sda1-usb-WDC_WD50_00LPVX-
du -sh /media/devmon/sda1-usb-WDC_WD50_00LPVX-/lost+found/share/xiaomi_camera_videos/*
# 暂停/恢复/重启/停止（stop 发 SIGTERM 并清理当前 .part/.concat.txt；restart 不重读 .env）
docker compose stop xiaomi-archiver
docker compose start xiaomi-archiver
docker compose restart xiaomi-archiver
docker compose down
# 仅改 .env 后生效（重建容器）；更新代码后重建镜像并重启
docker compose up -d --force-recreate xiaomi-archiver
docker compose up -d --build xiaomi-archiver
docker compose ps && docker compose logs --tail=50 xiaomi-archiver
# dry-run 复查（只读扫描；只写日志，不写 state；不修改 .env）
docker compose run --rm -e DRY_RUN=true -e RUN_ONCE=true xiaomi-archiver
```

`state/state.json` 关键字段：`last_run_at` 为最近一轮完成时间（UTC+8）；`stats` 含累计 `cycles`、`batches_merged`、`batches_failed`、`batches_backoff`（因退避跳过的组次）、`sources_deleted`、`bytes_archived`（已归档源字节）、`bytes_freed`（清理旧归档释放字节）、`last_status`（`ok` 或 `space_insufficient`）；`failures["<机位>|<YYYYMMDDHH>"]` 记录 `count`、`last_reason`、`updated_at`、`next_retry_at`（epoch 秒，进入退避后存在）、`quarantined`（达到 `BATCH_MAX_ATTEMPTS` 后为 `true`，不再自动重试）。每批处理完即落盘，中断时也会保存。`state.json` 损坏时记 `state_corrupt` 并按默认值重建，不参与归档正确性判断。

## 6. 磁盘空间预检与清理

每批拼接前、全局锁内执行（`app/space.py`，详见 README 第 5 节）：

1. **判定公式**：`required = int(本批源文件总大小 × SPACE_SAFETY_FACTOR)`（默认 1.2）；`need = required + MIN_FREE_SPACE_GB × 1024³`（默认 2 GiB）。可用空间对输出目录 `<CAMERAS_ROOT>/<机位>` 用 `statvfs` 的 `f_bavail × f_frsize` 计算；`可用 >= need` 直接通过，否则进入清理。
2. **何时清理**：仅当预检不足，且 `CLEANUP_ENABLED=true` 且 `CAMERA_DATE_FILTER` 为空；否则记 `WARNING space_insufficient 空间不足，跳过本批 ... reason=cleanup_disabled`（日期过滤场景轮开始还记 `cleanup_disabled_by_date_filter 日期过滤已强制关闭清理`）。
3. **清理候选**：只枚举本工具生成的归档，严格匹配 `<机位>/<YYYYMMDD>/<YYYYMMDD>_<HH>.mp4` 或 `_pN.mp4`（`N>=2`、小时 00..23、目录日期与文件名日期一致、三层相对路径）；`_p1`、非法小时、更深层级、非 `.mp4` 以及一切源片段/非本工具命名文件都不算候选。机位范围与 `CAMERA_IDS` 一致（空=自动发现，跳过 `vidio`/隐藏目录）。
4. **保护边界**：本批源文件、本批目标文件、本轮已成功产出的归档、以及 `mtime >= 本轮开始时刻` 的文件一律跳过（后续批次不会删掉前序批次刚生成的归档）；`CLEANUP_KEEP_DAYS > 0` 时，录制时间（从归档名解析的日期小时）或 mtime 任一不早于 `now(UTC+8) - CLEANUP_KEEP_DAYS` 即受保护。绝不删本批源、未合并片段、机位目录以外的文件。
5. **清理顺序与逐个删除**：候选按录制时间升序（最旧优先，解析失败回退 mtime）；删前先算 `possible = 当前可用 + 所有未被保护候选大小之和`，若 `possible < need` 记 `INFO cleanup_no_benefit 清理无收益，未删除任何文件 possible=.. need=.. candidates=..` 并**一个都不删**，最终 `WARNING space_insufficient 空间不足，跳过本批 ... reason=insufficient_no_benefit`；否则逐个删除，每删一个重新 `statvfs` 并记 `INFO cleanup_deleted 已删除旧归档 path=.. size=.. freed=.. avail_after=..`，达到 `need` 立即停止；候选耗尽仍不足则 `WARNING space_insufficient 空间不足，跳过本批 ... reason=insufficient`。
6. **空间不足时行为**：本批不拼接、不写 `.part`、不删源；记 `WARNING space_insufficient 空间不足，跳过本批 ...` 与 `WARNING batch_abort 空间不足，中止本轮剩余批次 reason=space_insufficient remaining=N`，**跳过本轮剩余批次**，下一轮重新预检重试；`RUN_ONCE` 下退出码为 1；`statvfs` 失败时记 `WARNING space_check 空间预检失败 ok=false reason=statvfs_error ...`，检查挂载与权限。
7. **`CLEANUP_KEEP_DAYS` 语义**：`0`（默认）=关闭天数保护，任何严格匹配的本工具归档都可能是候选（仍按最旧优先）；`>0`=只删录制时间和 mtime 都早于该天数的归档。它不是"自动保留最近 N 天并删除更早全部"的定时清理——**只有空间不足预检失败时才会主动删除归档**。

## 7. 合并与删除的安全机制

- **两轮稳定性 + 静默期**：`REQUIRE_STABLE_SNAPSHOT=true` 时，组内片段 `(path, size, mtime)` 签名需与上一轮扫描完全一致；首次出现/有变化的组只更新快照，下一轮一致后才可合并（重启后首轮同理）。同时必须满足 `now >= 小时结束 + QUIET_PERIOD_MINUTES` 且 `now - 组内最新 mtime(UTC+8) >= QUIET_PERIOD_MINUTES`；即使 `REQUIRE_STABLE_SNAPSHOT=false`，这两条时间静默条件仍强制生效。
- **批次顺序与上限**：按 `(小时, 机位)` 从早到晚排序；退避中的组跳过（每轮一条 `INFO batch_backoff count=N` 汇总）、`quarantined` 组不进候选；到期重试组最多选 `MAX_RETRIES_PER_CYCLE`（默认 2）个，剩余 `MAX_BATCHES_PER_CYCLE` 名额留给新批次，防止永久失败组霸占批次预算。
- **临时文件与原子替换**：多片段合并先写 `<目标>.part.mp4`，列表为 `<目标>.concat.txt`（同目录）；校验全部通过才 `os.replace(.part → 正式名)`。单片段不调 ffmpeg，直接 `os.replace`；跨文件系统 `EXDEV` 时先 `copy2` 到 `<目标>.part.mp4`，大小一致后改名，失败删 `.part` 留源。
- **校验指标**（`app/merger.py`）：源总时长 = 各源片段 `ffprobe` 时长之和（任一源探测失败/时长为 0 → `merge_failed reason=source_probe_failed:<文件名>`）；输出必须有视频流、`duration > 0` 且 `output_duration >= 源总时长 × 95%`（`DURATION_TOLERANCE=0.95`，不可配），否则 `duration_short`；输出体积：普通批次 `>= 源总大小 × SIZE_TOLERANCE`（默认 0.9）；音频回退转码批次按码率感知计算 `reduction = sum(max(0, 源音频码率 - 64000) × 时长 / 8)`、`expected = source_bytes - reduction`，要求 `output_bytes >= int(expected × AUDIO_TRANSCODE_SIZE_TOLERANCE)`（默认 0.8）；若任一 clip 缺音频码率/时长、字段非有限/非法、估算音频原始字节 `bitrate × duration / 8 > clip.size` 或 `reduction >= source_bytes`，则整批回退 `expected = source_bytes`（绝不返回极小值导致 `minimum_size=0` 关闭检查），否则 `size_short`；其他失败：`probe_output_failed`、`no_video_stream`、`zero_duration`、`ffmpeg_rc:<rc>:<stderr 尾部压缩摘要>`、`os_error:...`、`exception`（如 ffmpeg 超时 3600 秒）；输出目录 realpath 不在 `CAMERAS_ROOT` 之下则 `batch_rejected reason=unsafe_output_dir`。
- **成功后删源**：仅多片段合并/EXDEV 复制路径逐片段删源；删除前重新 `os.stat`，若 `size` 或 `mtime` 与扫描快照不一致则记 `WARNING source_changed_skip` 并**保留该源**（下一轮按迟到片段重新处理）；每删一个记 `source_deleted path=.. size=.. batch=<YYYYMMDD>_<HH>`。随后（合并/移动两条成功路径均执行）若 `<机位>/<YYYYMMDDHH>` 为空且目录名匹配 10 位数字，非递归 `rmdir` 并记 `hour_dir_removed`。
- **失败保源重试**：任何失败/异常都会删除 `.part` 与 `.concat.txt`，不删任何源；源片段保持原样，后续轮次自动重试。
- **连续失败退避/终态/隔离**：同一 `(机位,小时)` 每失败一次，`state.json` 中 `failures["<机位>|<YYYYMMDDHH>"].count` 加 1；达到 `MAX_CONSECUTIVE_FAILURES`（默认 5）时记 `ERROR batch_stuck ... next_retry_at=<时间>`，退避时长按 `FAILURE_BACKOFF_HOURS × 2^(count - MAX_CONSECUTIVE_FAILURES)` 指数增长（首次为基准 6 小时，封顶 48 小时）；退避期内每轮汇总记一条 `INFO batch_backoff count=N next_retry_at=..`（不计入每轮批次上限，不调用 ffmpeg）；到期自动重试，成功一次即清零并移除该条记录。失败达 `BATCH_MAX_ATTEMPTS`（默认 6）后标记 `quarantined=true` 并记 `ERROR batch_quarantined`，之后不再自动重试。若失败原因为 `source_probe_failed:<文件名>` 且 count 达 `QUARANTINE_AFTER_ATTEMPTS`（默认 3），把坏片段移到 `<机位>/_quarantine/<YYYYMMDDHH>/<文件名>`（只接受 basename，含 `:` 等路径分隔语义一律拒绝，防路径穿越；扫描跳过 `_quarantine`），记 `WARNING source_quarantined` 并清除该组 failures，下一轮以剩余片段作为新候选正常合并；目标已存在同名文件时不覆盖，改为 `<stem>_<YYYYMMDDHHMMSS>[_序号]<ext>` 并记 `WARNING source_quarantine_renamed`；同组多个同名 basename 时记 `WARNING source_quarantine_ambiguous` 并优先匹配本批小时；隔离成功后若源小时目录已空则回收（`hour_dir_removed`）；移动失败记 `WARNING source_quarantine_failed` 并回退常规失败处理（不回收目录）。仅 `source_probe_failed` 触发隔离，`ffmpeg_rc:...` 等其他失败即使达到阈值也不会移动源文件。每轮仅清理本轮实际扫描机位中小时组已消失的 failures key（`INFO failures_pruned`）；`missing_cameras` 机位与不在 `CAMERA_IDS` 白名单内的机位保留其 failures。
- **锁与单实例**：整轮持有 `STATE_DIR/archiver.lock` 的非阻塞独占 `flock`（覆盖扫描、清理、拼接、删源）；拿不到锁记 `INFO lock_busy 未获取到全局锁，本轮跳过 path=.. mode=flock` 并跳过本轮。`docker compose run --rm` 实跑临时容器与常驻容器共享 `./state`，**切勿同时运行两个实跑实例**。`DRY_RUN=true` 使用进程内锁（`use_file_lock=False`），不创建/不碰 `archiver.lock`，也不写 `STATE_DIR`。
- **SIGTERM/SIGINT 清理与状态保存**：收到信号置停止标志、记 `WARNING shutdown_requested 收到退出信号 signal=<n>`、删除当前活动 `.part.mp4` 与 `.concat.txt` 后退出（`SystemExit(0)`），`docker stop` 正常不残留。每批处理完后即保存 state；轮次因信号/异常（`SystemExit`/`KeyboardInterrupt` 等）中断时 `finally` 仍保存 state（failures 的 `count`/`next_retry_at` 不丢失）并释放锁。若被 `SIGKILL`/断电截断，下次非 DRY_RUN 启动时清理超过 `ORPHAN_PART_MAX_AGE_HOURS`（默认 6 小时；0=禁用）的孤儿 `*.part.mp4`/`*.concat.txt`（严格限定 `<机位>/<YYYYMMDD>/` 且目录日期与文件名日期一致，记 `orphan_temp_removed`）。
- **音频回退转码**：批次中任一片段音频编码不在 MP4 安全集合 `aac/mp3/mp2/ac3/eac3/opus/alac/flac`（`pcm_*` 一律不兼容，如 `pcm_alaw`）时，日志 `audio_transcode_fallback 触发音频回退转码 codecs=... args=... size_tolerance=...`，音频改用 `-c:a aac -b:a 64k`（支持时加 `-aac_coder fast`；不支持/探测失败降级并记 `audio_fallback_aac_coder_unsupported`），视频始终 `-c copy`。探测不到音频编码时按兼容处理，保持纯 copy；转码批次的体积校验按源音频码率与 64kbps 目标码率差校正预期体积，避免低码率视频常态输出被误判 `size_short`。
- **退出码**（`RUN_ONCE=true` 时）：

| 退出码 | 含义 |
| --- | --- |
| `0` | DRY_RUN 扫描成功（status=`dry_run`）；或实跑 `status=ok`、`failed=0` 且未 `aborted` |
| `1` | 运行失败：有批次失败（`failed>0`）、空间不足中止（`aborted`）、`status!=ok`（如 `lock_busy`）、DRY_RUN 未得到 `dry_run` 状态、或单轮内未捕获异常 |
| `2` | 配置错误/启动校验失败（`ConfigError`、`CAMERAS_ROOT` 缺失/为 `/`/无可用机位、`FASTSTART` 与空间系数冲突等）；错误打印到 stderr，日志 `startup_failed 启动校验失败` |

常驻模式（`RUN_ONCE=false`）下轮内异常只记 `ERROR error 循环轮次异常 mode=loop` 并继续下一轮；收到 SIGTERM/SIGINT 正常退出码为 0；配置/启动校验失败仍为 2（`restart: unless-stopped` 会反复重启，需看日志定位）。

## 8. 故障排查

### 8.1 源片段损坏导致 `batch_stuck` / 退避 / 自动隔离（如 `moov atom not found`）
- 现象：日志出现 `WARNING probe_failed ffprobe 探测失败 path=... stderr=...moov atom not found...` 和/或 `WARNING merge_failed 合并失败 ... reason=source_probe_failed:<文件名>`（或 `ffmpeg_rc:...`）；同一 `(机位,小时)` 连续失败达 `MAX_CONSECUTIVE_FAILURES`（默认 5）后出现 `ERROR batch_stuck 批次连续失败，进入退避 camera=.. hour=.. failures=.. reason=.. next_retry_at=..`；退避期内每轮汇总一条 `INFO batch_backoff 退避跳过 count=N next_retry_at=..`。
- 自动隔离：若失败原因为 `source_probe_failed:<文件名>` 且该组失败达到 `QUARANTINE_AFTER_ATTEMPTS`（默认 3），程序会把坏片段移到 `<CAMERAS_ROOT>/<机位>/_quarantine/<YYYYMMDDHH>/<文件名>`，记 `WARNING source_quarantined 已隔离坏源片段 camera=.. hour=.. file=.. path=..` 并清除该组 failures，下一轮以剩余片段作为新候选正常合并（扫描会跳过 `_quarantine`）；目标已存在同名文件时改为带时间戳/序号的名字并记 `source_quarantine_renamed` 不覆盖；同组多个同名 basename 时记 `source_quarantine_ambiguous` 并优先匹配本批小时；隔离成功后若源小时目录已空则回收（`hour_dir_removed`）；移动失败时记 `WARNING source_quarantine_failed 隔离坏源失败 ...` 并回退常规失败处理。仅 `source_probe_failed` 执行隔离，`ffmpeg_rc:...` 等其他失败不隔离也不移源。失败次数达 `BATCH_MAX_ATTEMPTS`（默认 6）后标记 `quarantined=true` 并记 `ERROR batch_quarantined`，之后不再自动重试。
- 定位：`grep -E 'probe_failed|merge_failed|batch_stuck|batch_backoff|source_quarantined|batch_quarantined' logs/archiver.log | tail -n 50`；再对可疑源片段执行 `ffprobe -v error -show_entries format=duration,size "/media/devmon/sda1-usb-WDC_WD50_00LPVX-/lost+found/share/xiaomi_camera_videos/<机位>/.../<文件名>.mp4"`。
- 处理：坏片段隔离前不会被删除；隔离后的文件保留在 `<机位>/_quarantine/<YYYYMMDDHH>/` 下供人工核查/删除（不会参与扫描或归档）。若被标记 `quarantined`（非探测失败类永久失败），先修复根因，再停容器并编辑 `state/state.json` 删除 `failures` 中对应的 `"<机位>|<YYYYMMDDHH>"` 条目后启动；隔离移动失败时可人工移出坏文件。
- 其他合并失败：`size_short`/`duration_short` 多为源截断或参数异常；`probe_output_failed`/`no_video_stream` 检查磁盘与 ffprobe；`ffmpeg_rc` 看日志 stderr 尾部摘要；`batch_rejected reason=unsafe_output_dir` 检查挂载/符号链接/`CAMERAS_ROOT`。

### 8.2 `space_insufficient` / `insufficient_no_benefit`
日志：`WARNING space_insufficient 空间不足，跳过本批 camera=.. hour=.. required=.. avail=.. min_free=.. freed=.. deleted=.. reason=..`，随后 `WARNING batch_abort 空间不足，中止本轮剩余批次 reason=space_insufficient remaining=N`；本批不拼接、不删源，本轮剩余批次跳过，下一轮再试。按 `reason` 处理（同时用 `df -h /media/devmon/sda1-usb-WDC_WD50_00LPVX-` 核对，确认 `MIN_FREE_SPACE_GB`/`SPACE_SAFETY_FACTOR` 未过高、`CLEANUP_KEEP_DAYS` 未过大）：
- `cleanup_disabled`：`CLEANUP_ENABLED=false` 或 `CAMERA_DATE_FILTER` 非空；确认是否验证模式，生产需允许清理时保持 `CLEANUP_ENABLED=true` 且清空 `CAMERA_DATE_FILTER`。
- `insufficient_no_benefit`：之前有 `INFO cleanup_no_benefit 清理无收益，未删除任何文件 possible=.. need=.. candidates=..`；删光所有未被保护候选仍不够，因此一个都没删。需扩容或手动释放磁盘，并检查 `CLEANUP_KEEP_DAYS` 是否保护了大部分归档、或有非本工具文件占盘。
- `insufficient`：已按序删除一些候选（见 `cleanup_deleted`）仍不足，同样需扩容或释放空间。
- `statvfs_error`：目录/挂载异常或权限问题，检查 `df -h` 与挂载。

### 8.3 `lock_busy`
- 现象：`INFO lock_busy 未获取到全局锁，本轮跳过 path=/app/state/archiver.lock mode=flock`，本轮直接跳过；`RUN_ONCE` 下返回 1。
- 原因：另一实跑实例（常驻容器与 `docker compose run` 临时容器、或旧进程未退出）持有 `./state/archiver.lock`。
- 排查：`docker compose ps -a`、`docker ps -a | grep -i xiaomi`、`ps aux | grep '[m]ain.py'`；停掉多余实跑容器或等待当前轮结束（`docker compose stop` 优雅退出并释放锁）。不要手工删锁文件，`flock` 随进程退出自动释放；确认无进程持锁仍报错则检查 `state/` 权限/可写性。

### 8.4 镜像构建/拉取失败（不改 daemon.json、不重启 Docker）
先看失败阶段：`docker compose build --progress=plain`（区分拉取 `FROM debian:bookworm-slim` 还是 `apt-get` 失败）；`docker images | grep -E 'debian|xiaomi-camera-archiver'` 看本地镜像。

兜底顺序：① 本地已有 `debian:bookworm-slim` 和构建缓存时重试 `docker compose build`（不要加 `--pull`）；② 已有 `xiaomi-camera-archiver:armhf` 且未改代码/Dockerfile 时直接 `docker compose up -d`，不重新构建；③ 完全离线或 apt 不可达时，在可联网的同架构（armhf/armv7l）机器上构建同 tag 镜像后导出/导入：

```bash
docker save xiaomi-camera-archiver:armhf | gzip > xiaomi-camera-archiver-armhf.tar.gz   # 可联网机器构建后导出
gunzip -c xiaomi-camera-archiver-armhf.tar.gz | docker load                             # 传到服务器后导入
docker compose up -d
```

也可在构建前设置 `HTTP_PROXY`/`HTTPS_PROXY` 等环境变量（或切换到可访问的镜像源/代理）供 Docker build 使用（无需改 Dockerfile，也不重启 Docker 守护进程）。

**不要为此修改 `/etc/docker/daemon.json` 或执行 `systemctl restart docker`**：重启 Docker 守护进程会中断正在运行的归档容器及其挂载（可能中断当前批次并影响其他服务）。守护进程级改动应另行安排维护窗口并评估风险。

### 8.5 容器健康检查与心跳
`Dockerfile` 定义 `HEALTHCHECK --interval=60s --timeout=10s --start-period=90s --retries=3`：用 `python3` 检查 `/app/state/heartbeat` 存在且 mtime 在 900 秒（15 分钟）内；镜像不装 `curl`。心跳在每轮开始、每批开始与结束刷新；`DRY_RUN` 不写心跳，健康检查只针对常驻实跑。

```bash
docker ps --filter name=xiaomi-archiver --format 'table {{.Names}}\t{{.Status}}'
docker inspect --format '{{.State.Health.Status}}' xiaomi-archiver
stat -c '%y' state/heartbeat
docker compose exec xiaomi-archiver python3 -c "import os,time;p='/app/state/heartbeat';print('heartbeat_age=',int(time.time()-os.path.getmtime(p)))"   # 容器内查看心跳年龄（秒）
```

- 启动后前 90 秒显示 `health: starting` 属正常，之后应变为 `healthy`。
- 长时间 `unhealthy`：先看 `docker compose logs --tail=100 xiaomi-archiver` 是否停在 `merge_start`（1080p 音频转码慢批次可能跑超 15 分钟，或磁盘/进程卡住）。Docker 不会仅因 `unhealthy` 自动重启容器；不要盲目反复重启（合并被中断会删 `.part` 并保留源、下一轮重试）。
- 容器在跑但心跳不更新：检查 `state/` 写权限或磁盘写满（`state_corrupt`、`state_save_failed` 可能出现在日志）；同时查看是否有 `lock_busy`、`error`。

## 9. 常见问题 FAQ

**Q1：为什么同一小时出现了 `..._p2.mp4`、`..._p3.mp4`？**
录制是事件触发且上传可能延迟/积压倒灌。第一次满足静默期与稳定性后合并为 `<YYYYMMDD>_<HH>.mp4`；之后又到达同一小时的新片段，为避免覆盖依次命名为 `_p2`、`_p3`……（最多到 `_p999`）。这是预期行为，不是重复归档；`_pN` 是有效归档（扫描时按归档名忽略，清理时同样按严格规则处理）。

**Q2：为什么某小时一直没合并？**
依次检查：① 是否超过 `QUIET_PERIOD_MINUTES`（小时结束 + 静默期，且组内最新 mtime 也已静默）；② 默认 `REQUIRE_STABLE_SNAPSHOT=true`，快照变化或重启后首轮只记基线，需等下一轮（`waiting`）；③ 是否处于 `batch_backoff` 退避期（看 `batch_stuck` 的 `next_retry_at`）或被标记为 `quarantined`（`batch_quarantined`，不再自动重试）；④ 是否被每轮 `MAX_BATCHES_PER_CYCLE=5` 上限或 `MAX_RETRIES_PER_CYCLE` 重试配额排队（按小时从早到晚）；⑤ `.env` 是否 `DRY_RUN=true`、`CAMERA_DATE_FILTER` 非空、或 `CAMERA_IDS` 未包含该机位；⑥ 文件名不匹配正则（看 `unparsable_files`）；⑦ 是否 `space_insufficient`。空小时/空天不会产生任务和告警，属正常。

**Q3：可以手动删除源片段吗？**
系统只在合并校验通过并复核 `(size, mtime)` 未变后才自动 `unlink` 源片段；这是**真实删除**，归档文件是随后唯一副本，`_pN` 不是备份。请不要手动删除尚待合并的源片段；重要数据请另行备份。唯一常见例外是确认损坏的源片段（如 `moov atom not found`）：默认连续失败达 `QUARANTINE_AFTER_ATTEMPTS` 后会自动移入 `<机位>/_quarantine/<YYYYMMDDHH>/` 并让剩余片段继续合并，无需手动干预；隔离目录内文件不会被扫描，可人工核查后清理。

**Q4：如何只处理某个机位或某一天/某小时？**
- 机位：`CAMERA_IDS=607ea4c67336`（或 `E4AAECF565A0`，多个用逗号）；临时验证可在 `docker compose run --rm` 后加 `-e CAMERA_IDS=...`。
- 日期/小时：`CAMERA_DATE_FILTER=YYYYMMDD`（整天）或 `YYYYMMDDHH`（某个小时）；它按小时键前缀过滤，不按机位过滤；非空时自动关闭清理（`cleanup_disabled_by_date_filter`）。
- 组合单轮验证：先 `docker compose stop xiaomi-archiver`，再 `docker compose run --rm -e RUN_ONCE=true -e REQUIRE_STABLE_SNAPSHOT=false -e CAMERA_IDS=607ea4c67336 -e CAMERA_DATE_FILTER=20250901 xiaomi-archiver`，最后 `docker compose up -d`。必须满足静默期，且不要与常驻实例同时实跑。

**Q5：如何查看某批次的 ffprobe 信息？**
日志 `merge_done` 已记录 `source_duration`、`output_duration`、`source_bytes`、`output_bytes`、`audio_transcoded`、`audio_codecs`、`size_tolerance`；也可直接对文件执行：

```bash
ffprobe -v error -show_entries format=duration,size:stream=codec_type,codec_name \
  -of default=noprint_wrappers=1 "/media/devmon/sda1-usb-WDC_WD50_00LPVX-/lost+found/share/xiaomi_camera_videos/607ea4c67336/20250901/20250901_12.mp4"
```

宿主机无 `ffprobe` 时用 `docker compose run --rm --entrypoint ffprobe xiaomi-archiver ...`（或常驻运行中的 `docker compose exec xiaomi-archiver ffprobe ...`）；单个源片段同样适用。

**Q6：`CAMERAS_ROOT` 在 `lost+found` 下有什么风险？如何迁移？**
`/media/devmon/sda1-usb-WDC_WD50_00LPVX-/lost+found/share/xiaomi_camera_videos` 位于 `lost+found` 恢复目录，fsck/挂载参数变化/文件系统修复可能导致路径或内容异常；本工具不做任何文件系统修复，也不感知 SMB 共享是否指向未挂载盘；清理是真实删除且仅凭文件名判断"本工具生成"，务必先 `DRY_RUN=true` 并确保宿主机时间正确（静默期依赖时间）。迁移建议：维护窗口 `docker compose stop xiaomi-archiver`，将 `share/xiaomi_camera_videos` 整体迁移到该盘正常目录（如 `/media/devmon/sda1-usb-WDC_WD50_00LPVX-/xiaomi_camera_videos`），同步修改 `.env` 的 `CAMERAS_ROOT` 与 `docker-compose.yml` 的挂载路径（保持容器内外同路径），备份重要数据后 `docker compose up -d`。迁移前务必停止容器，避免移动过程中被扫描/合并。

**Q7：输出视频兼容性如何（4K Opus-in-MP4、1080p AAC、faststart）？**
- 4K 机位（`E4AAECF565A0`）：源音频 `opus` 在 MP4 安全集合内，直接 `-c copy` 封装为 Opus-in-MP4（不转码、不改为 AAC）；支持 ffmpeg 的播放器/手机相册通常可播，个别老旧播放器/剪辑软件对 Opus-in-MP4 支持有限。
- 1080p 机位（`607ea4c67336`）：源音频 `pcm_alaw` 不兼容 MP4，自动回退 `-c:a aac -b:a 64k`（支持时加 `-aac_coder fast`），输出为视频原样 copy + AAC 音频，兼容性更好；转码批次体积校验先按源音频码率与 64kbps 的差校正预期体积，再套用 80% 阈值（元数据非法/不自洽时回退源大小基准）。
- `FASTSTART=false`（默认）：mp4 的 `moov` 位于文件尾，本地播放/SMB 拷贝不受影响；通过 HTTP 渐进播放/浏览器拖动可能需先读文件尾。开启 `FASTSTART=true` 会多一次全量重写（峰值空间约翻倍、耗时增加）并强制 `SPACE_SAFETY_FACTOR>=2.0`。另外 `-c copy` 对帧率/参数突变片段只保证可读、不保证时间轴完全平滑；程序仅按小时切分，不做跨小时拼接。

## 10. 目录结构速查与关键日志键

```text
/opt/xiaomi-camera-archiver/         # 宿主机部署目录（容器内仅扁平拷贝 /app/*.py）
├── .env                             # 由 .env.example 复制；改后需 docker compose up -d 重建
├── docker-compose.yml               # 目标盘 1:1 挂载 + ./state + ./logs；mem_limit 512m
├── Dockerfile                       # debian:bookworm-slim + python3 + ffmpeg；HEALTHCHECK
├── app/                             # 源码（config/naming/planner/space/merger/store/main）
├── tests/
├── logs/archiver.log                # 文件日志 10MB×5（另有 .1~.5 滚动备份）
└── state/                           # state.json（统计/失败退避）、heartbeat（心跳）、archiver.lock（flock，DRY_RUN 不建）

/media/devmon/sda1-usb-WDC_WD50_00LPVX-/lost+found/share/xiaomi_camera_videos/
├── 607ea4c67336/                    # 1080p：<YYYYMMDDHH>/<MM>M<SS>S_<epoch10>.mp4 源片段；<YYYYMMDD>/<YYYYMMDD>_<HH>[_pN].mp4 归档；_quarantine/<YYYYMMDDHH>/ 损坏源隔离区
├── E4AAECF565A0/                    # 4K：00_<start14>_<end14>.mp4 源片段（扁平）；<YYYYMMDD>/<YYYYMMDD>_<HH>[_pN].mp4 归档
└── vidio/                           # 默认跳过
```

> 日志行格式：`时间 级别 事件键 中文简短描述 key=value...`。事件键、字段名/字段值、`reason=` 原因码与状态值保持英文不变（下表按事件键检索），事件键后的消息正文为中文。示例：

```text
2026-12-16 12:00:01 INFO startup 启动配置 dry_run=false run_once=false interval=300 quiet=120 factor=1.2 min_free_gb=2.0 cleanup=true keep_days=0 max_batches=5 filter= level=INFO
2026-12-16 12:00:01 INFO tz_selfcheck 时区自检 offset=+08:00 now_local=2026-12-16 12:00:01
2026-12-16 12:00:02 INFO scan_summary 扫描汇总 cameras=2 files=120 groups=24 unparsable=0 hint_mismatch=0 hour_dir_mismatch=0 missing_cameras=0
2026-12-16 12:00:02 INFO merge_done 合并完成 camera=607ea4c67336 hour=2025121409 clips=30 source_bytes=.. output_bytes=.. source_duration=.. output_duration=.. audio_transcoded=false audio_codecs=aac size_tolerance=0.90 target=..
2026-12-16 12:00:03 WARNING batch_abort 空间不足，中止本轮剩余批次 reason=space_insufficient remaining=2
```

| 日志键 | 级别 | 说明 |
| --- | --- | --- |
| `startup` / `startup_guards` / `startup_paths` | INFO | 启动配置、守卫参数（稳定开关/阈值/退避）、路径摘要；`startup_failed` 表示校验失败（退出码 2） |
| `tz_selfcheck` / `startup_cameras` / `startup_archive_candidates` | INFO | 固定 UTC+8 自检 / 实际扫描机位列表 / 首轮扫描时记录的候选批次数（不额外全盘扫描） |
| `scan_summary` | INFO | 本轮扫描：机位数/文件数/组数/`unparsable`/`hint_mismatch`/`hour_dir_mismatch`/`missing_cameras` |
| `batch_plan` | INFO | 候选 `candidates`、可合并 `mergeable`、等待 `waiting`、每轮上限 `limit`、`filter`、`stable_required` |
| `dry_run_summary` / `dry_run_batch` / `dry_run_space` | INFO | 干跑汇总（含 `time_eligible`）/ 采样批次（`stable=`）/ 空间预检预估 |
| `space_check` | INFO | 每批预检：`required`/`avail_before`/`avail_after`/`min_free`/`ok`/`cleanup`/`freed` |
| `space_insufficient` / `batch_abort` | WARN | 空间不足（`reason` 区分）放弃本批；随后中止本轮剩余批次 |
| `cleanup_deleted` / `cleanup_no_benefit` / `cleanup_disabled_by_date_filter` | INFO/WARN | 删除旧归档明细 / 删光候选也不够故一个不删（`possible`/`need`/`candidates`）/ `CAMERA_DATE_FILTER` 非空强制关闭清理 |
| `merge_start` / `merge_done` / `merge_failed` | INFO/WARN | 合并开始 / 成功（时长/字节/`audio_transcoded`/`audio_codecs`/`size_tolerance`）/ 失败原因 |
| `audio_transcode_fallback` / `audio_fallback_aac_coder_unsupported` | WARN | 触发音频回退（`codecs`/`args`/`size_tolerance`）/ ffmpeg 不支持 `-aac_coder fast` 降级 |
| `source_deleted` / `source_changed_skip` / `source_delete_failed` | INFO/WARN | 删除已归档源片段 / 删源前快照变化跳过删除 / 删源失败 |
| `hour_dir_removed` / `orphan_temp_removed` | INFO | 删除已空小时目录 / 启动时清理超龄孤儿 `.part`/`.concat.txt` |
| `batch_backoff` / `batch_stuck` / `batch_quarantined` / `failures_pruned` | INFO/ERROR | 每轮一条 INFO 汇总退避跳过组数（`count`/`next_retry_at`）/ 连续失败达上限进入指数退避 / 达 `BATCH_MAX_ATTEMPTS` 标记终态不再重试 / 仅清理实际扫描机位中小时组已消失的失败记录（未扫描/缺失机位保留） |
| `source_quarantined` / `source_quarantine_failed` / `source_quarantine_renamed` / `source_quarantine_ambiguous` / `probe_failed` | WARN | `source_probe_failed` 达阈值后坏片段移入 `_quarantine`（成功后回收已空小时目录）/ 隔离移动失败回退常规处理 / 目标重名以时间戳序号保存不覆盖 / 同组多个同名 basename 优先匹配本批小时 / `ffprobe` 探测失败（坏文件如 `moov atom not found` 在此） |
| `lock_busy` / `cycle_done` / `run_once_done` | INFO | 未拿到全局 `flock` 本轮跳过 / 本轮统计收尾 / 单轮模式结果与 `exit_code` |
| `shutdown_requested` / `error` | WARN/ERROR | 收到 SIGTERM/SIGINT 并清理退出 / 轮内异常（含 traceback），常驻模式继续下一轮 |

> 完整日志键表、参数范围与实现细节见 [README.md](README.md) 第 3、6 节；本手册对应示例路径均使用项目默认值。