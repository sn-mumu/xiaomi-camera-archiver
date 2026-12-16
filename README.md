# xiaomi-camera-archiver

> 部署、日常运维与故障排查见中文操作手册 [USAGE.md](USAGE.md)。

小米摄像头（Armbian OneCloud / armv7l）上运行的**片段归并归档**服务：把事件触发、碎片化的米家摄像头录像，按机位 + 小时合并成整小时文件，删除已归档的碎片，并按空间压力清理最旧的归档。

- 纯标准库（Python 3.8+），无第三方依赖
- `ffmpeg -c copy` 流拷贝拼接：**视频流严禁转码**；音频仅在源编码 MP4 不兼容时按需回退 AAC 转码（64k + fast，见 2.1 节），ARM 32 位 + 1GB 内存跑得动
- 单进程单线程，整轮持全局 `flock`
- 有 `DRY_RUN` 与 `RUN_ONCE`，可先看计划再实跑

---

## 1. 目录与命名规则

视频根（宿主机与容器内保持同一绝对路径）：

```
/media/devmon/sda1-usb-WDC_WD50_00LPVX-/lost+found/share/xiaomi_camera_videos
```

根下一级是机位目录：

| 机位 | 结构 | 文件名正则 | 说明 |
| --- | --- | --- | --- |
| `607ea4c67336`（1080p） | `YYYYMMDDHH/` 子目录 | `^(\d{2})M(\d{2})S_(\d{10})\.mp4$` | 例 `29M06S_1756700946.mp4`；第 3 段是**录制起始 epoch 秒**（不是时长），第 1/2 段是起始分/秒，仅用于一致性校验；单文件约 60 秒、5.5~6MB |
| `E4AAECF565A0`（4K） | 扁平，无子目录 | `^00_(\d{14})_(\d{14})\.mp4$` | 例 `00_20251214095826_20251214103438.mp4`；两段都是本地时间 `YYYYMMDDHHMMSS`；单文件恒 128MiB、6.3~7.9 分钟 |

- 另有空目录 `vidio/mi_4k`，默认跳过 `vidio`。
- 损坏源隔离目录 `<机位>/_quarantine/<YYYYMMDDHH>/` 仅在 `source_probe_failed:<文件名>` 反复失败达 `QUARANTINE_AFTER_ATTEMPTS` 时由程序写入；扫描、归档与清理都会跳过该目录。目标已存在同名文件时不覆盖，改用带时间戳/序号的新文件名（记 `source_quarantine_renamed`）；同组多个同名 basename 时记 `source_quarantine_ambiguous` 并优先匹配本批小时。隔离成功后若源小时目录已空则回收（`hour_dir_removed`）。
- **UTC+8 固定偏移**：1080p 的 epoch 用 `1970-01-01 + epoch秒 + 8h` 直接换算为本地 naive 时间，不依赖容器 tzdata（中国无夏令时）。
- 若 1080p 文件的父目录名是 `YYYYMMDDHH` 但与解析出的小时不一致，记 `WARNING hour_dir_mismatch`，**以解析值为准**。
- 录制是事件触发的，时间轴有大量空档（空小时、空天、连续稀疏日都真实存在）。程序不会为缺口生成占位、也不会等待不存在的片段；空档不产生任何日志噪音。

### 归档命名

```
<机位>/<YYYYMMDD>/<YYYYMMDD>_<HH>.mp4        # HH = 该小时起始小时
<机位>/<YYYYMMDD>/<YYYYMMDD>_<HH>_p2.mp4     # 同名已存在（迟到片段）时依次 _p2、_p3……
```

- 该小时只有 1 个片段：不调用 ffmpeg，直接移动到归档位置。
- 批次成功后（**ffmpeg 合并与单片段直接移动两条路径都适用**），若源 `YYYYMMDDHH` 小时目录已空、
  目录名匹配 `^\d{10}$` 且位于 `<机位>/<YYYYMMDDHH>` 这一层，删除该空目录（非递归）。
- 上传延迟导致同一小时出现第二批时，会生成 `_pN`，属正常现象。

---

## 2. 处理流程（每轮）

```
获取全局 flock（STATE_DIR/archiver.lock，非阻塞；失败只记 lock_busy 等下一轮）
  -> 扫描机位（CAMERA_IDS 白名单或根下一级自动发现，跳过 vidio/隐藏目录）
  -> 按 (机位, YYYYMMDDHH) 分组，组内按开始时间升序
  -> 可合并判定（小时结束+静默期、组内最新 mtime 静默；默认还要求与上一轮 (size,mtime) 快照一致）
  -> 退避/终态过滤：quarantined（达 BATCH_MAX_ATTEMPTS）组不进候选；未到 next_retry_at 的组本轮跳过
     （每轮汇总一条 INFO batch_backoff count=N）；到期重试组最多选 MAX_RETRIES_PER_CYCLE 个
  -> 按小时从早到晚排序，取本轮上限 MAX_BATCHES_PER_CYCLE 批（跳过的批不计入；剩余名额留给新批次）
  -> 每批：空间预检（必要时清理旧归档，含保护集与无收益不删判定）
  -> ffmpeg -f concat -safe 0 -i list.txt -c copy [-c:a aac -b:a 64k -aac_coder fast] [-movflags +faststart] <target>.part.mp4
     （-c:a 回退仅当批次源含 MP4 不兼容音频编码时追加；视频始终 copy，无任何视频滤镜/重编码）
  -> 校验：ffprobe（有视频流、duration>0、>= 源片段时长之和 95%）且体积达标；单片段跳过
     体积下限分级：普通批次 >= 90%（SIZE_TOLERANCE）；
     本批做过音频回退转码时先按音频码率差计算预期缩减量，得到码率感知的 expected_bytes，
     要求输出 >= expected_bytes × AUDIO_TRANSCODE_SIZE_TOLERANCE（默认 80%）；
     若音频/时长元数据非法或物理不自洽（估算音频原始字节 > 片段大小、缩减量 >= 源总大小）
     则整批回退为 source_bytes 基准，绝不产生极小阈值关闭截断检查
  -> os.replace(.part -> 正式名)（单片段则是直接移动，跨设备 EXDEV 先复制到 .part 再改名）
  -> 删除前复核源 (size,mtime)，与扫描快照不一致则跳过（source_changed_skip，下一轮按迟到片段处理）
  -> 逐个 unlink 源文件 -> 清理空小时目录（合并/移动两条成功路径都执行）
  -> 写 state.json（统计+失败记录；每批处理完即保存，中断时 try/finally 也保存）/ 每批开始与结束都刷新心跳 / 日志（DRY_RUN 全部跳过，只写日志）
```

- **快照语义**：默认 `REQUIRE_STABLE_SNAPSHOT=true`，本轮首次见到的组只记基线、不合并；重启后首轮同理。下一次扫描 `(size, mtime)` 完全一致才算稳定，因此"上传倒灌"的那一批不会被提前合并。该两轮稳定性只对生产常驻模式有意义；单轮冒烟可设 `REQUIRE_STABLE_SNAPSHOT=false`，此时仍强制要求"小时结束 + QUIET_PERIOD"与组内最新 mtime 静默。
- **空间不足**：`WARNING space_insufficient` 后跳过本批，且本轮剩余批次全部跳过，下一轮重试；**绝不强行拼接**。若把所有未被保护的候选删光仍不够，则一个都不删（`insufficient_no_benefit`）。
- **锁覆盖整轮**：扫描、清理、拼接、删除都在锁内；`DRY_RUN` 使用进程内锁（不落盘锁文件），互斥语义**仅同进程内**有效。
- **信号与残留**：注册 `SIGTERM/SIGINT`，收到后置停止标志、删除当前 `.part`/`.concat.txt`、保存 state 并退出（`docker stop` 不残留）；每批处理完后即保存 state，轮次因任意异常/中断退出时 `finally` 仍保存（失败计数与 `next_retry_at` 不丢失）；ffmpeg 超时/键盘中断等同样会清理 `.part` 与列表。
- **启动自愈**：启动时扫描归档目录（严格限定 `<机位>/<YYYYMMDD>/` 且文件名匹配本工具归档命名），删除超过 `ORPHAN_PART_MAX_AGE_HOURS` 的孤儿 `*.part.mp4`/`*.concat.txt`；DRY_RUN 不执行。
- **连续失败退避与终态**：同一 `(机位, 小时)` 每次失败 `count` 加 1；达到 `MAX_CONSECUTIVE_FAILURES` 后记 `ERROR batch_stuck`，并按指数退避 `FAILURE_BACKOFF_HOURS × 2^(count - MAX_CONSECUTIVE_FAILURES)`（首次为基准值，封顶 48 小时）写入 `next_retry_at`，到期自动重试；达到 `BATCH_MAX_ATTEMPTS` 后标记 `quarantined=true` 并记 `ERROR batch_quarantined`（含 `key`/`failures`/`last_reason`），此后不再自动重试；成功一次即清零。
- **重试配额**：每轮到期且处于 `failures` 中的重试组最多选 `MAX_RETRIES_PER_CYCLE` 个（默认 2），组内仍按小时排序；剩余 `MAX_BATCHES_PER_CYCLE` 名额留给新批次，防止永久失败组饿死正常队列；`quarantined` 组不进入候选。
- **损坏源隔离**：失败原因为 `source_probe_failed:<文件名>` 且该组达到 `QUARANTINE_AFTER_ATTEMPTS`（默认 3）时，将该片段移到 `<机位>/_quarantine/<YYYYMMDDHH>/<文件名>`（只接受 basename，防路径穿越；含 `:` 等路径分隔语义一律拒绝，扫描时跳过 `_quarantine`），记 `WARNING source_quarantined` 并清除该组 `failures`，下一轮以剩余片段作为新候选正常合并；移动失败（文件不存在/权限等）记 `WARNING source_quarantine_failed` 并回退常规失败处理，不会回收小时目录。目标已存在同名文件时不静默覆盖，改为 `<stem>_<YYYYMMDDHHMMSS>[_序号]<ext>` 并记 `WARNING source_quarantine_renamed`；同组存在多个同名 basename 时记 `WARNING source_quarantine_ambiguous` 并优先匹配 `hour_key == batch.hour`。隔离成功后若源 `YYYYMMDDHH` 小时目录已空则回收（`hour_dir_removed`）。仅 `source_probe_failed` 触发隔离，`ffmpeg_rc:...` 等其他失败即使达到阈值也不会移动源文件。
- **状态清理**：每轮仅清理**本轮实际扫描过**的机位中、小时组已不存在的 `failures` key（记 `INFO failures_pruned count=N`）；`missing_cameras` 中的机位与未包含在 `CAMERA_IDS` 白名单内的机位保留其失败记录，避免临时不可达或子集运行丢失状态。
- 单轮内异常被捕获并记 `ERROR`，常驻模式继续下一轮；`RUN_ONCE` 模式按结果返回退出码（见下）。

### 音频回退转码（视频仍不转码）

- **触发条件**：批次中任一片段的音频编码不在 MP4 安全集合（`aac/mp3/mp2/ac3/eac3/opus/alac/flac`，判断集中在 `merger.incompatible_audio_codecs`），尤其小米 1080p 机位的 `pcm_alaw`（`pcm_*` 一律视为不兼容）。ffprobe 探测不到音频编码时按兼容处理，保持纯 copy。
- **参数**：`-c:a aac -b:a 64k`；ffmpeg 原生 aac 支持时追加 `-aac_coder fast`（ffmpeg 5.1+ 支持；不支持或探测失败自动降级为不带该参数，并记 `audio_fallback_aac_coder_unsupported`，输出仍有效）。**视频流始终 `-c copy`，绝不加任何视频滤镜/重编码参数**。
- **速度预期**：1080p 机位按 30 分钟一批、默认 aac 编码时约 15 分钟/批；64k + fast 后显著缩短（以 `merge_done` 日志的 source/output 时长为准）。AAC 编码是单线程 CPU 工作，想更快只能降质量或换专用编码器（无第三方依赖约束下不采用）。
- **体积阈值分级（码率感知）**：普通批次输出体积下限 `SIZE_TOLERANCE`（默认 0.9）；本批做过音频回退转码时，先按每个片段的源音频码率（ffprobe `audio.bit_rate`）、回退目标码率（自 `AUDIO_FALLBACK_BITRATE=64k` 解析为 64000 bps）与 probe 时长计算预期缩减量 `reduction = sum(max(0, src_audio_bps - target_bps) * duration / 8)`，`expected_bytes = source_bytes - reduction`，要求 `output_bytes >= int(expected_bytes × AUDIO_TRANSCODE_SIZE_TOLERANCE)`（默认 0.8）。这样夜间低码率视频（源音频 pcm_alaw 128kbps 占比较大）转码后比例约 0.72~0.78 也能通过。若任一 clip 缺少/非法音频码率或时长、按 `bitrate × duration / 8` 估算的音频原始字节超过片段总大小、或 `reduction >= source_bytes`（元数据不物理自洽），则整批回退为 `source_bytes × AUDIO_TRANSCODE_SIZE_TOLERANCE` 旧阈值语义；绝不返回 `1.0` 之类极小值导致 `minimum_size=0` 而关闭截断检查。
- **为什么不用 MKV**：改 MKV 需同时改动命名/归档/清理/播放习惯全套语义，而 mp4 是米家生态默认格式；只对音频流回退 AAC 可保持 .mp4 输出与全链路不变。
- **输出兼容性**：输出仍为标准 mp4（视频原样 copy + AAC 音频，ffprobe 的 `audio_codecs` 会变为 `aac`），手机/播放器/相册可直接播放；时间轴与源一致，AAC 编码器自带 priming 处理，个别播放器可能有毫秒级音画偏移（可接受）。

---

## 3. 配置（环境变量，均有默认值）

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `CAMERAS_ROOT` | `/media/devmon/sda1-usb-WDC_WD50_00LPVX-/lost+found/share/xiaomi_camera_videos` | 视频根（容器内同路径） |
| `CAMERA_IDS` | 空 | 机位白名单，逗号分隔；空=自动发现根下一级目录（跳过 `vidio`/隐藏目录） |
| `SCAN_INTERVAL_SECONDS` | `300` | 常驻循环间隔（>=1） |
| `QUIET_PERIOD_MINUTES` | `120` | 静默期（>=0） |
| `SPACE_SAFETY_FACTOR` | `1.2` | 需求空间 = 源总大小 × 系数（>=1.0） |
| `MIN_FREE_SPACE_GB` | `2` | 预检后必须保留的可用空间 GiB（>=0） |
| `CLEANUP_ENABLED` | `true` | 空间不足时是否清理旧归档 |
| `CLEANUP_KEEP_DAYS` | `0` | `0`=关闭保护；`>0` 只删早于该天数的归档 |
| `MAX_BATCHES_PER_CYCLE` | `5` | 每轮最多处理的批次（>=1） |
| `DRY_RUN` | `false` | 只输出计划日志；仅写 `LOG_DIR`，不写 `STATE_DIR`、不建目录、不动视频 |
| `RUN_ONCE` | `false` | 只跑一轮后退出；退出码语义见下 |
| `REQUIRE_STABLE_SNAPSHOT` | `true` | 为 `false` 时跳过"两轮 (size,mtime) 快照一致"要求（仍要求小时结束+QUIET_PERIOD 与组内最新 mtime 静默）；单轮冒烟用，默认两轮稳定性面向生产常驻 |
| `FASTSTART` | `false` | 是否给 ffmpeg 加 `-movflags +faststart`；`true` 时要求 `SPACE_SAFETY_FACTOR >= 2.0`（全量重写使峰值空间约翻倍），否则拒绝启动 |
| `MAX_CONSECUTIVE_FAILURES` | `5` | 同 `(机位,小时)` 连续失败多少次后进入退避（1~1000）；必须 `<= BATCH_MAX_ATTEMPTS` |
| `FAILURE_BACKOFF_HOURS` | `6` | 首次触发 `batch_stuck` 的退避基准时长（小时，0~8760）；此后按 `基准 × 2^(count - MAX_CONSECUTIVE_FAILURES)` 指数退避，封顶 48 小时 |
| `BATCH_MAX_ATTEMPTS` | `6` | 同 `(机位,小时)` 失败达到此次数后标记终态 `quarantined`，不再自动重试（1~1000）；必须 `>= MAX_CONSECUTIVE_FAILURES` 且 `>= QUARANTINE_AFTER_ATTEMPTS` |
| `QUARANTINE_AFTER_ATTEMPTS` | `3` | `source_probe_failed:<文件名>` 达此次数后把坏片段移到 `<机位>/_quarantine/<YYYYMMDDHH>/`（重名改时间戳/序号不覆盖）并清除该组失败记录（1~1000）；必须 `<= BATCH_MAX_ATTEMPTS` |
| `MAX_RETRIES_PER_CYCLE` | `2` | 每轮最多重试多少个到期的失败组（0~1000）；剩余批次名额留给新批次 |
| `ORPHAN_PART_MAX_AGE_HOURS` | `6` | 启动时清理超过该时长的孤儿 `*.part.mp4`/`*.concat.txt`（0=禁用，0~8760） |
| `SIZE_TOLERANCE` | `0.9` | 非音频转码批次的输出体积下限（输出/源，0<值<=1）；低于即 `size_short`，删 `.part` 留源 |
| `AUDIO_TRANSCODE_SIZE_TOLERANCE` | `0.8` | 本批做过音频回退转码时的输出体积下限（0<值<=1）；比较基准为按音频码率差校正后的 `expected_bytes`（缺码率/时长、元数据物理不自洽或缩减量 >= 源大小时回退 `source_bytes`） |
| `CAMERA_DATE_FILTER` | 空 | 只处理匹配日期的批次：`YYYYMMDD` 或 `YYYYMMDDHH`；**非空时强制关闭清理**（记 `cleanup_disabled_by_date_filter`），防止小范围冒烟误删其他日期/机位归档 |
| `LOG_LEVEL` | `INFO` | `DEBUG/INFO/WARNING/ERROR/CRITICAL` |
| `LOG_DIR` | `/app/logs` | 日志目录（映射宿主机 `./logs`） |
| `STATE_DIR` | `/app/state` | 状态目录（锁/state.json/心跳，映射宿主机 `./state`） |
| `FFMPEG_BIN` | `ffmpeg` | ffmpeg 可执行文件 |
| `FFPROBE_BIN` | `ffprobe` | ffprobe 可执行文件 |
| `CONFIG_FILE` | 空 | 可选 JSON 配置文件，覆盖同名变量（键名不区分大小写） |

- 数值/枚举非法时**启动即退出**并打印明确错误（退出码 2）。
- 交叉约束（启动即校验，直接构造 `Config` 同样生效）：`MAX_CONSECUTIVE_FAILURES > BATCH_MAX_ATTEMPTS` 或 `QUARANTINE_AFTER_ATTEMPTS > BATCH_MAX_ATTEMPTS` 均抛 `ConfigError`（退出码 2）。
- 环境变量为空字符串等价于使用默认值。
- `CONFIG_FILE` 中出现未知键时记一条 `WARNING config_file_unknown_keys`（聚合一行），不阻断启动。
- **启动校验（退出码 2）**：`CAMERAS_ROOT` 必须存在、不能是文件系统根 `/`、且至少包含一个机位目录（或 `CAMERA_IDS` 指定目录至少存在一个）。启动日志打印实际扫描的机位列表（`startup_cameras`）；归档候选数（`startup_archive_candidates`）由首轮扫描记录一次（不再在启动时额外做一次全盘扫描）。
- `RUN_ONCE=true` 退出码：`DRY_RUN` 成功返回 0；实跑全部成功返回 0；出现 failed>0、`aborted`（空间不足中止）或 status!=ok 返回 1；配置/启动校验失败返回 2。
- 时区：所有"当前时间"统一使用固定 UTC+8（`naming.now_local()`/`epoch_to_local`），不依赖宿主机/容器时区；启动日志打印一次 `tz_selfcheck`。

---

## 4. armhf 构建与部署

宿主机：Armbian OneCloud（armv7l / armhf，Debian 12，Docker 28.3.3 + compose v2，宿主机已装 ffmpeg 5.1.9）。

```bash
# 1) 本机（Windows）上传到服务器 /opt/xiaomi-camera-archiver
#    排除 logs/ state/ __pycache__/（pscp 用 -r 递归）
pscp -r -pw <密码> xiaomi-camera-archiver root@<服务器IP>:/opt/

# 2) 服务器上准备配置
cd /opt/xiaomi-camera-archiver
cp .env.example .env
vi .env            # 至少确认 CAMERAS_ROOT / DRY_RUN

# 3) 构建 + 启动（armhf 原生构建，无需 buildx）
docker compose build
docker compose up -d
docker compose logs -f --tail=100 xiaomi-archiver
```

### 首轮小范围实跑建议

```bash
# ① 干跑：只扫描 + 计划摘要；仅写 LOG_DIR 日志，不写 STATE_DIR、不建目录/不写输出/不删不移视频
docker compose run --rm -e DRY_RUN=true -e RUN_ONCE=true xiaomi-archiver

# ② 单小时 smoke test：只处理 2025-09-01 12 点那一批
#    REQUIRE_STABLE_SNAPSHOT=false：单轮内跳过"两轮快照一致"（否则本轮只记基线、不会真的合并）
#    CAMERA_DATE_FILTER 非空时清理被强制关闭，只会动这一天/小时的批次
docker compose run --rm -e DRY_RUN=false -e RUN_ONCE=true -e REQUIRE_STABLE_SNAPSHOT=false \
  -e CAMERA_DATE_FILTER=2025090112 xiaomi-archiver

# ③ 当天单日验证（同样关闭两轮稳定性要求）
docker compose run --rm -e RUN_ONCE=true -e REQUIRE_STABLE_SNAPSHOT=false \
  -e CAMERA_DATE_FILTER=20250901 xiaomi-archiver

# ④ 确认无误后恢复常驻
docker compose up -d
```

> `docker compose run --rm` 会在同一份 volume 挂载上执行。单轮能真正合并的前提是同时满足"小时结束+QUIET_PERIOD"与"组内最新 mtime 静默"；默认的 `REQUIRE_STABLE_SNAPSHOT=true` 需要两轮快照一致，**只适合生产常驻**（每 5 分钟一轮自然满足），单轮 smoke 必须显式设 `false`。
> 退出码：0=本轮全部成功；1=本轮有批次失败/空间不足中止/状态异常；2=配置或启动校验失败。

---

## 5. 空间预检与清理策略

每批拼接前、锁内执行：

1. 需求空间 `required = 本批源文件总大小 × SPACE_SAFETY_FACTOR`；
2. 若 `可用 < required + MIN_FREE_SPACE_GB`，进入清理（`CLEANUP_ENABLED=true` 且 `CAMERA_DATE_FILTER` 为空时）；
3. 清理候选**仅限本工具生成的归档**，严格匹配
   `<机位>/<YYYYMMDD>/<YYYYMMDD>_<HH>.mp4` 或 `..._<HH>_pN.mp4`，
   且**目录日期必须与文件名日期一致**（`_p1`、非法小时、层级更深、非 mp4 一律不算）；
4. **保护集**：本批源文件、本批目标文件、**本轮已成功产出的归档**、以及 mtime >= 本轮开始时刻的文件，一律跳过（同一轮后续批次不会删掉前序批次刚生成的归档）；
5. 按**录制时间升序**（解析失败回退 mtime）从最早开始，逐个删除；
6. **无收益保护**：先计算 `possible = 可用 + Σ未被保护候选大小`，若 `possible < 需求` 则一个都不删，返回 `insufficient_no_benefit`（避免白删）；
7. **每删一个重新 statvfs**，日志 `cleanup_deleted 已删除旧归档 path=.. size=.. freed=.. avail_after=..`；
8. 满足即停止；`CLEANUP_KEEP_DAYS>0` 时"录制时间 >= cutoff 或 mtime >= cutoff"任一成立即保护；
9. 绝不删除：本批源文件、任何未合并片段、非本工具命名的文件、机位目录之外的文件、DRY_RUN 下的任何文件；`CAMERA_DATE_FILTER` 非空时完全不清理；
10. 候选耗尽仍不足 -> `WARNING space_insufficient`，跳过本批并跳过本轮剩余批次，下一轮重试。

---

## 6. 日志与排障

- 双输出：stdout + 滚动文件 `LOG_DIR/archiver.log`（`RotatingFileHandler`，10MB × 5）。
- 行格式：`时间 级别 事件键 中文简短描述 key=value...`。**事件键、字段名/字段值、`reason=` 原因码与状态值一律保持英文**（供代码、测试、grep 与性能分析工具解析），仅事件键后的消息正文为中文。示例：

```text
2026-12-16 12:00:01 INFO startup 启动配置 dry_run=false run_once=false interval=300 quiet=120 factor=1.2 min_free_gb=2.0 cleanup=true keep_days=0 max_batches=5 filter= level=INFO
2026-12-16 12:00:01 INFO tz_selfcheck 时区自检 offset=+08:00 now_local=2026-12-16 12:00:01
2026-12-16 12:00:02 INFO batch_plan 批次计划 candidates=3 mergeable=1 waiting=2 limit=5 filter= stable_required=true
2026-12-16 12:00:02 INFO merge_start 开始合并 camera=607ea4c67336 hour=2025121409 clips=30 bytes=.. target=..
2026-12-16 12:00:02 INFO merge_done 合并完成 camera=607ea4c67336 hour=2025121409 clips=30 source_bytes=.. output_bytes=.. source_duration=.. output_duration=.. audio_transcoded=false audio_codecs=aac size_tolerance=0.90 target=..
2026-12-16 12:00:02 INFO source_deleted 已删除源片段 path=.. size=.. batch=20251214_09
2026-12-16 12:00:03 INFO cleanup_deleted 已删除旧归档 path=.. size=.. freed=.. avail_after=..
2026-12-16 12:00:03 WARNING space_insufficient 空间不足，跳过本批 camera=.. hour=.. required=.. avail=.. min_free=.. freed=0 deleted=0 reason=cleanup_disabled
2026-12-16 12:00:03 WARNING batch_abort 空间不足，中止本轮剩余批次 reason=space_insufficient remaining=2
```

- 关键事件键：

| 键 | 含义 |
| --- | --- |
| `scan_summary` | 本轮扫描汇总（机位数/文件数/组数/无法解析数） |
| `unparsable_files` | 每轮每机位最多一条 INFO 汇总（不删不移不猜） |
| `hour_dir_mismatch` | 父目录小时与解析小时不一致（仅此场景 WARN） |
| `batch_plan` | 候选批次数、可合并、等待中、本轮上限 |
| `space_check` / `space_insufficient` | 空间预检结果 / 不足放弃 |
| `cleanup_deleted` / `cleanup_no_benefit` | 清理了一个旧归档 / 删了也不够所以一个都不删 |
| `cleanup_disabled_by_date_filter` | `CAMERA_DATE_FILTER` 非空，本轮强制关闭清理 |
| `merge_start` / `merge_done` / `merge_failed` | 拼接开始 / 成功（`source_bytes`/`output_bytes`/`source_duration`/`output_duration`/`audio_transcoded`/`audio_codecs`/`size_tolerance`）/ 失败原因（含 `duration_short`、`size_short`） |
| `audio_transcode_fallback` | 本批触发音频回退（记录 `codecs` 与实际 `args`、所用 `size_tolerance`） |
| `audio_fallback_aac_coder_unsupported` | 启动后首次回退时发现 ffmpeg 原生 aac 不支持 `-aac_coder fast`，已降级（只提示一次） |
| `source_deleted` | 删除一个已归档源片段 |
| `source_changed_skip` | 删源前复核发现 (size,mtime) 与扫描快照不一致，跳过删除并保留源 |
| `batch_rejected` | 输出目录 realpath 不在 `CAMERAS_ROOT` 之下（`unsafe_output_dir`），拒绝该批次 |
| `batch_backoff` / `batch_stuck` / `batch_quarantined` | 每轮一条 INFO 汇总被退避跳过的组数（`count=N next_retry_at=..`）/ 连续失败达上限触发指数退避 / 失败达 `BATCH_MAX_ATTEMPTS` 标记终态不再自动重试 |
| `source_quarantined` / `source_quarantine_failed` | `source_probe_failed` 达阈值后坏片段移入 `_quarantine`（隔离成功后回收已空小时目录）/ 隔离移动失败，回退常规失败处理 |
| `source_quarantine_renamed` / `source_quarantine_ambiguous` | 隔离目标已存在，以 `<stem>_<时间戳>[_序号]<ext>` 保存避免覆盖 / 同组存在多个同名 basename，已记 warning 并优先匹配本批小时 |
| `failures_pruned` | 本轮清理的失败记录条数（仅限本轮实际扫描过的机位中小时组已消失的 key；`missing_cameras` 与未在白名单内的机位保留） |
| `orphan_temp_removed` | 启动时清理了一个超龄孤儿 `.part`/`.concat.txt` |
| `stability_required=false` | 启动 WARN：已关闭两轮快照一致性（单轮/冒烟模式） |
| `tz_selfcheck` | 启动时打印固定 UTC+8 的当前时间 |
| `lock_busy` | 本轮拿不到锁 |
| `dry_run_summary` / `dry_run_batch` / `dry_run_space` | 干跑计划 |
| `error` | 轮内异常（含 traceback） |
| `cycle_done` | 本轮统计收尾 |

- 心跳：`STATE_DIR/heartbeat` 在每批开始/结束与每轮开始都刷新（DRY_RUN 不写）；容器 `HEALTHCHECK` 用 `python3` 检查其 15 分钟内新鲜度（镜像不装 curl）。
- 常见排查：
  - `lock_busy` 反复出现：有另一实例（或上次进程未退出）持锁，`docker compose ps` / `ps aux | grep main.py`。
  - `space_insufficient` 持续：磁盘确实满，检查 `df -h` 与 `CLEANUP_ENABLED/KEEP_DAYS`。
  - `merge_failed` 反复：源片段损坏或不可读，`ffprobe` 单文件即可定位；失败不会删除源文件。
  - `probe_failed`：ffprobe 不可用（检查镜像内 `ffprobe -version`）。
  - 心跳不更新但容器在跑：`STATE_DIR` 不可写（检查 `./state` 权限）。

---

## 7. 安全风险（务必阅读）

- **数据在 `lost+found` 下**：`CAMERAS_ROOT` 位于 `lost+found/share/...`，若该盘曾被 fsck 恢复，目录语义不稳定；
  挂载参数或文件系统修复可能导致路径变化/内容异常，本工具不会做任何修复。
- **fsck / 挂载风险**：清理是**真实删除**，且只依据文件名判断"本工具生成"。请先用 `DRY_RUN=true`，
  并保证宿主机时间正确（静默期判定依赖时间）。
- **SMB share 指向未挂载盘与本工具无关**：本工具只操作本地挂载路径，不感知 SMB 共享配置；
  若共享指向未挂载的空目录，本工具不会"代为修复"。
- **实跑会删除源视频**：成功拼接并校验通过后即 `unlink` 各源片段；`_pN` 只是防止命名覆盖，不是备份。
  重要数据请自行另备。
- 容器以 root 运行并 1:1 挂载整个磁盘根目录（`/media/devmon/sda1-usb-WDC_WD50_00LPVX-`），
  这是为了保持与宿主机一致的绝对路径；如需更严格隔离，请自行调整 `docker-compose.yml`（会改变路径语义）。
- 不要在服务器上同时跑两个实例（锁是进程级 flock，`--rm` 的临时容器会与常驻容器竞争同一把锁）。

---

## 8. 已知限制

- **积压/倒灌会产生 `_pN`**：1080p 曾积压 4.4 天后 2 分钟内倒灌 60 个文件，4K 也常延迟 4~9 分钟。
  同一小时的片段在不满足静默期/稳定性时不会被合并，后续到达的迟到片段会形成 `_p2`、`_p3`，这是预期行为。
- **`-c copy` 只保证可读**：视频流不重编码，因此对帧率/参数突变的片段，合并结果只保证可播放，不保证播放器时间轴完全平滑；个别播放器可能出现时长跳变。音频仅在源编码 MP4 不兼容（如 `pcm_alaw`）时回退 AAC。
- **仅按小时切分**：跨小时的连续录制会被拆到相邻两个归档，不做跨小时拼接。
- **单片段不校验**：只有一个片段时直接移动，不调用 ffprobe（该片段本身已被米家写完整）；若目标与源不在同一文件系统（EXDEV），会先复制到 `<target>.part.mp4`、大小一致后原子改名，失败删 part 留源。
- **`ffprobe` 时长判定**：以源文件时长之和的 95% 作为下限；体积下限分级（普通批次 90%、音频转码批次按音频码率差校正预期体积后 80%，可配）防"时长够但内容截断"；极端损坏但时长/体积都虚高的文件仍可能通过。
- **`FASTSTART` 默认关闭**：本地归档不需要网络渐进播放；`+faststart` 会让 ffmpeg 再全量重写一次输出，峰值空间约翻倍、耗时明显增加。确需开启时启动校验强制 `SPACE_SAFETY_FACTOR >= 2.0`。
- **忽略 `lost+found` 的风险不变**：本工具不感知 `lost+found` 语义、不做任何文件系统修复；`CAMERAS_ROOT` 仍位于 `lost+found/share/...` 下，风险见第 7 节。
- **Windows 仅用于开发**：`fcntl` 不存在时降级为进程内 `threading.Lock`，`os.statvfs` 不存在时降级 `shutil.disk_usage`；
  真实运行请在 Linux 容器内。
- DRY_RUN **只写 `LOG_DIR` 日志**：不写 `STATE_DIR`（无锁文件、无 state.json、无心跳）、
  不在机位目录内创建任何目录或文件、不写输出、不删不移任何视频。

---

## 9. 本地开发与测试（Windows 可跑）

```bash
cd xiaomi-camera-archiver

# 单元测试（纯 unittest；tests/test_integration_ffmpeg.py 会在本机存在
# ffmpeg/ffprobe 时真实执行：3 段 lavfi 拼接、pcm_alaw 音频回退 AAC、probe 重试与超时清理）
python -m unittest discover -s tests -v

# 语法检查
python -m compileall app

# 本地干跑（需把 CAMERAS_ROOT 指向本地测试目录）
set DRY_RUN=true
set RUN_ONCE=true
set CAMERAS_ROOT=F:\tmp\cameras
set LOG_DIR=F:\tmp\xiaomi-logs
set STATE_DIR=F:\tmp\xiaomi-state
python app\main.py
```

代码布局：`app/` 在容器内被**扁平拷贝**到 `/app`（`python3 -u /app/main.py`），
因此各模块同时兼容包内导入（`import app.naming`）与扁平导入（`import naming`），改动时请保持该兼容。

| 模块 | 职责 |
| --- | --- |
| `app/config.py` | 环境变量 + 可选 JSON 覆盖、范围校验与交叉约束（退避/隔离阈值 <= 终态阈值）、未知键 WARN、FASTSTART/空间系数约束 |
| `app/naming.py` | 两类文件名解析、固定 UTC+8 换算（`now_local`/`epoch_to_local`）、小时键、归档命名与严格相对路径校验 |
| `app/planner.py` | 扫描、按小时分组、静默期与两轮稳定性、日期过滤、批次排序 |
| `app/space.py` | statvfs 预检、严格候选枚举、保护集（本批/本轮产出/mtime）、无收益不删、按录制时间清理 |
| `app/merger.py` | concat 列表转义、ffmpeg -c copy（可选 faststart）、音频不兼容时 64k AAC 回退（fast 自动降级）、时长 95% + 码率感知体积校验（元数据非法/不自洽时回退源大小阈值）、原子改名、EXDEV 复制、异常清理、失败 probe 不缓存、孤儿临时文件清理 |
| `app/store.py` | 全局 flock（Windows 降级）、state.json 容错（含连续失败/quarantined 记录）、心跳 |
| `app/main.py` | 启动校验、信号处理、单轮/常驻编排、稳定开关、指数退避/终态/重试配额、坏源隔离（重名重命名/歧义告警/隔离后回收空小时目录）、按实际扫描机位清理 failures、逐批落盘与中断保存、删源复核、日志与状态统计 |
