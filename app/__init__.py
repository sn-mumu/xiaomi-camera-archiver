"""xiaomi-camera-archiver：小米摄像头片段归档服务。

模块划分：
* config   —— 环境变量/JSON 配置加载与校验
* naming   —— 文件名解析、小时键、归档命名与严格归档路径校验
* planner  —— 扫描、按小时分组、静默期与两轮稳定性判定、批次排序
* space    —— 空间预检与归档清理
* merger   —— concat 列表、ffmpeg -c copy、ffprobe 校验、原子改名
* store    —— 全局锁、state.json、心跳
* main     —— 常驻循环编排

日志约定：运行日志统一采用“事件键 + 中文简短描述 + key=value 字段”格式，
内部原因码/状态值保持英文兼容（便于日志检索与工具解析）。
"""

from __future__ import annotations

__version__ = "1.0.0"
