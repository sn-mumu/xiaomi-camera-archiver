# Changelog

本文档记录 xiaomi-camera-archiver 的版本变更。版本按日期倒序排列；镜像标签为 `armhf.<版本号>`。

> 版本说明：本文档按日期/版本倒序记录发布历史，最新版本为 `26.12.3`（对应镜像标签 `armhf.26.12.3`），其下为历史条目（如 `26.12.16.2`）。代码包内 `app/__init__.py` 的 `__version__` 仍为 `1.0.0`；项目基线为仓库首个提交（Initial commit, 2026-12-15），未虚构其他版本记录。

## [26.12.3] - 2026-12-16（镜像 tag `armhf.26.12.3`）

> 版本说明：代码包内 `app/__init__.py` 的 `__version__` 仍为 `1.0.0`；本条目版本 `26.12.3` 对应本次发布的镜像标签 `armhf.26.12.3`。

### Added

- **中文注释与文档字符串**：为 `app/` 下 `config.py`、`naming.py`、`planner.py`、`space.py`、`store.py`、`merger.py`、`main.py` 补充模块级日志约定说明与类/关键函数/核心逻辑的中文 docstring/注释，覆盖 Config 字段与交叉约束及加载优先级、命名解析与归档规则、扫描与可合并判定、空间预检/保护集/清理策略、全局锁/状态存储/心跳、ffprobe/ffmpeg 合并校验与临时文件管理、启动校验/单轮与常驻流程及坏源隔离等；仅添加或改进注释与文档字符串，未修改任何逻辑、常量、接口、正则、异常前缀、状态键、顺序或行为。

### Changed

- **日志消息中文化**：运行日志统一为“事件键 + 中文简短描述 + key=value 字段”格式；事件键、字段名/字段值、`reason=` 原因码、内部原因码与状态值（如 `source_probe_failed:<文件名>`、`size_short:...`、`ffmpeg_rc:...`、`unsafe_filename:...`、`space_insufficient`、`unsafe_output_dir`、`archive_name_exhausted`、`statvfs_error`、`bad_json`、`not_object` 等）保持英文兼容；参数数量/顺序、日志级别、调用次数与触发条件不变；英文分节注释同步改为中文。
- **测试同步**：拆分 `tests/test_main.py` 中受影响的 `batch_backoff`/`source_quarantined` 相邻子串断言，并新增 `merge_done` 中文正文断言；`tests/test_config.py` 新增 `config_file_unknown_keys` 中文正文断言。
- **文档同步**：更新 `README.md`、`USAGE.md` 的日志行格式说明、示例日志与日志键表说明（补一句事件键/字段/原因码保持英文、消息正文为中文）；事件键不变，既有 grep 命令与日志键表保留。`.env.example` 无实际日志示例未改动；`Dockerfile`/`docker-compose.yml` 未改动。

### Verification

- `python -m compileall -q app tests`：通过（退出码 0）。
- `python -m unittest discover -s tests`：共 **137 项全部通过、无跳过**（含真实 ffmpeg/ffprobe 集成测试，约 2.7 秒）。

### 升级与部署注意

- 日志事件键与字段格式未变，既有 grep 命令、日志分析脚本与监控规则继续有效；仅事件键后的消息正文为中文。
- 发布镜像标签：`armhf.26.12.3`。

## [26.12.16.2] - 2026-12-16（镜像 tag `armhf.26.12.16.2`）

### 背景与日志分析结论

基于生产 `archiver.log`（约 23,531 行、43.8 小时运行记录）分析与修复：

- **431 次 `size_short` 假失败**：1080p 源片段音频为 `pcm_alaw`（128 kbps），MP4 不兼容时回退 AAC 64 kbps；原有固定 `0.8 × source_bytes` 体积阈值未考虑音频码率下降，导致正常转码批次被误判截断。
- **47 个小时组长期卡住**：失败批次无限重试且无终态，霸占每轮批次配额。
- **3 个 `moov atom not found` 损坏源文件**：单个坏片段拖垮整小时组，缺少自动隔离与人工处置路径。
- **失败重试挤占正常队列**：到期重试组与新批次混排，永久失败组消耗 `MAX_BATCHES_PER_CYCLE` 名额。
- **SIGTERM 中断丢失状态**：失败计数与 `next_retry_at` 可能未落盘。
- **日志与启动可观测性**：`batch_backoff` 逐组刷日志产生噪音；`ffmpeg_rc` 错误摘要截断头部丢关键信息；启动时额外全盘扫描与首轮扫描重复。

### Added

- **音频回退转码的码率感知体积阈值**
  - `ProbeResult` 新增 `audio_bitrate`，由 `ffprobe` 解析源音频码率；新增 `parse_bitrate_bps` 与 `AUDIO_FALLBACK_TARGET_BPS = 64000`。
  - `_expected_transcoded_bytes` 按每片段计算 `reduction = sum(max(0, src_audio_bps - target_bps) * duration / 8)`，`expected_bytes = source_bytes - reduction`，默认容差仍为 `AUDIO_TRANSCODE_SIZE_TOLERANCE=0.8`。
  - 物理一致性校验：音频码率/时长缺失、非有限或非法，或 `estimated_audio_bytes = bitrate * duration / 8 > clip.size`，或 `reduction >= source_bytes` 时，整批回退 `float(source_bytes)` 阈值语义；绝不返回 `1.0` 导致 `minimum_size=0` 关闭截断检查。
- **配置项与交叉校验**
  - 新增 `BATCH_MAX_ATTEMPTS=6`（失败终态阈值）、`QUARANTINE_AFTER_ATTEMPTS=3`（坏源隔离阈值）、`MAX_RETRIES_PER_CYCLE=2`（每轮重试配额）。
  - `Config.__post_init__` 交叉校验：`MAX_CONSECUTIVE_FAILURES > BATCH_MAX_ATTEMPTS` 或 `QUARANTINE_AFTER_ATTEMPTS > BATCH_MAX_ATTEMPTS` 抛 `ConfigError`（环境变量、JSON 覆盖与直接构造均生效）。
  - 新增失败记录字段 `quarantined`；`ScanOutcome` 新增 `scanned_cameras` 记录本轮实际扫描机位。
- **失败终态、指数退避与重试配额**
  - 同 `(机位, 小时)` 失败达到 `MAX_CONSECUTIVE_FAILURES` 后进入指数退避：基准 `FAILURE_BACKOFF_HOURS`（默认 6 小时），按 `基准 × 2^(count - 阈值)` 增长，封顶 48 小时，到期自动重试。
  - 失败达 `BATCH_MAX_ATTEMPTS` 后标记终态 `quarantined=true` 并记 `ERROR batch_quarantined`，不再自动重试；成功一次即清零。
  - 到期重试组每轮最多选 `MAX_RETRIES_PER_CYCLE` 个，不挤占 `MAX_BATCHES_PER_CYCLE` 新批次配额。
- **损坏源片段自动隔离**
  - 失败原因为 `source_probe_failed:<filename>` 且 count 达 `QUARANTINE_AFTER_ATTEMPTS` 时，将坏片段移入 `<camera>/_quarantine/<YYYYMMDDHH>/`，记 `source_quarantined` 并清除该组 failures，下一轮以剩余片段正常合并。
  - 日志键：`source_quarantined`、`source_quarantine_failed`（移动失败回退常规失败处理）、`source_quarantine_renamed`（目标重名唯一化）、`source_quarantine_ambiguous`（同名 basename 歧义告警）。
  - 安全校验：仅接受 basename，拒绝路径分隔符、`..`、冒号（跨平台，不依赖 `splitdrive`）等，防路径穿越；`planner` 扫描、`space` 清理忽略 `_quarantine` 目录。
  - 目标文件已存在时不静默覆盖，在扩展名前加入时间戳/序号生成唯一文件名并记录日志；同组多个同名 basename 时记 warning 并优先匹配 `hour_key == batch.hour`。
  - 隔离成功后回收已空的 `<camera>/<YYYYMMDDHH>` 小时目录（复用 `_cleanup_empty_hour_dirs`），失败回退分支不受影响。
- **状态持久化**
  - 每批处理完成通过 `_save_progress` 立即落盘 `state.json`；轮次因信号/异常中断时由 `try/finally` 兜底保存，避免 `count`/`next_retry_at` 丢失。

### Changed

- **失败记录清理范围**：`failures_pruned` 仅清理本轮实际扫描机位（`scanned_cameras`、`outcome.groups`、`outcome.file_counts` 并集）中小时组已消失的记录；`missing_cameras` 机位与不在 `CAMERA_IDS` 白名单内的机位保留其 failures。
- **日志与启动优化**：
  - `batch_backoff` 改为每轮汇总一条 `INFO batch_backoff count=N next_retry_at=..`，不再逐组刷日志。
  - `ffmpeg_rc:<rc>:...` 的 stderr 摘要改为压缩空白并保留尾部 200 字符，避免关键错误被头部截断。
  - 去掉启动时重复的全量扫描，归档候选数改为首轮扫描后记录一次 `startup_archive_candidates`；每轮 `planner.scan` 只调用一次。
- **代码审查后的补强修复**：
  - `_quarantine_bad_source` 增加 `":" in name` 拒绝，保证 `"C:evil.mp4"` 在 POSIX 平台也抛 `ValueError("unsafe_filename:...")` 而非 `FileNotFoundError`。
  - 修复 `failures_pruned` 误删未扫描机位状态的问题，新增 CAMERA_IDS 子集与 `missing_cameras` 回归测试。
  - 修复转码阈值在虚高音频码率（如 999000000）等异常元数据下归零的问题；`parse_bitrate_bps` 对 `nan/inf` 返回 `None` 并捕获 `OverflowError`。
  - 修复隔离成功后源小时目录残留空壳的问题；补齐隔离重名保护与歧义告警。
  - 配置交叉校验同步补充测试，并调整既有 `batch_max_attempts`/`quarantine_after_attempts` 冲突用例。
- **测试与文档**：
  - 集成测试中 `_expected_transcoded_bytes` 同义反复断言改为测试内通过 ffprobe 独立读取音频码率/时长手算 `expected_bytes`。
  - 新增/更新测试：`ffmpeg_rc` 达隔离阈值不移动源文件、连续两轮 `run_round` 的启动日志仅一次且每轮扫描一次、CAMERA_IDS 子集与 `missing_cameras` 保留 failures、隔离重名/歧义/空目录回收、配置交叉校验、`parse_bitrate_bps` 非有限与溢出、虚高码率回退等。
  - 更新 `app/main.py` 顶部模块 docstring 以反映指数退避/终态隔离新语义；同步更新 `README.md`、`USAGE.md`、`.env.example`。

### Verification

- `python -m compileall -q app tests`：通过（退出码 0）。
- `python -m unittest discover -s tests`：共 **137 项全部通过、无跳过**（含本机真实 ffmpeg/ffprobe 集成测试）。

### 升级与部署注意

- 新增环境变量均有默认值（`BATCH_MAX_ATTEMPTS=6`、`QUARANTINE_AFTER_ATTEMPTS=3`、`MAX_RETRIES_PER_CYCLE=2`）；如自定义 `MAX_CONSECUTIVE_FAILURES`/`QUARANTINE_AFTER_ATTEMPTS`，需确保不大于 `BATCH_MAX_ATTEMPTS`，否则启动失败（退出码 2）。
- 旧 `state.json` 无需迁移：既有失败组按累计 `count` 继续退避/重试，达到阈值后自动进入终态或隔离。
- 隔离文件保留在 `<机位>/_quarantine/<YYYYMMDDHH>/` 供人工核查/清理，不参与扫描、归档与空间清理。
- 发布镜像标签：`armhf.26.12.16.2`。
