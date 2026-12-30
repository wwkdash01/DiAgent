"""任务模式：以配置文件驱动的一次性/定时/周期任务执行。

- 输入：任务描述、可用的 skills、MCP 配置、可选的 subagents
- 输出：执行 log 文件（含 tool 调用过程）、结果文件（最终答案）
- 触发：立即一次 / 定时(cron) / 周期(interval)
"""

from ..entry_capabilities import check_manual_entry

check_manual_entry("task")

from .config_schema import (
    TaskConfig,
    TaskOutputConfig,
    TaskTriggerConfig,
    load_task_config,
    load_unified_config,
)

__all__ = [
    "TaskConfig",
    "TaskOutputConfig",
    "TaskTriggerConfig",
    "load_task_config",
    "load_unified_config",
    "TaskRunner",
    "run_task",
    "run_once",
    "run_scheduled",
    "run_interval",
]


def __getattr__(name):
    if name in ("TaskRunner", "run_task"):
        from . import runner
        return getattr(runner, name)
    if name in ("run_once", "run_scheduled", "run_interval"):
        from . import triggers
        return getattr(triggers, name)
    raise AttributeError(name)
