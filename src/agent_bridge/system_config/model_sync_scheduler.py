"""LiteLLM 模型目录定时同步调度器。"""

from __future__ import annotations

import logging
from typing import Any

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.interval import IntervalTrigger

from agent_bridge.dsh.config import DEFAULT_MODEL_SYNC_INTERVAL_MINUTES

logger = logging.getLogger(__name__)

MODEL_SYNC_JOB_ID = "model_catalog_sync"


class ModelSyncScheduler:
    """按配置的间隔触发 LiteLLM 模型目录同步。

    仅在 ``model_sync_enabled=true`` 且能解析出 Base URL 时注册 job；配置变更后
    由 :meth:`refresh` 重建 job，关闭时移除。
    """

    def __init__(self, configs: Any) -> None:
        self._configs = configs
        self._scheduler: BackgroundScheduler | None = None

    def start(self) -> None:
        self._ensure_scheduler()
        self._refresh_jobs()
        if not self._scheduler.running:
            self._scheduler.start()
        logger.info("模型目录同步调度器已启动")

    def stop(self) -> None:
        scheduler = self._scheduler
        self._scheduler = None
        if scheduler is not None and scheduler.running:
            scheduler.shutdown(wait=False)
        logger.info("模型目录同步调度器已停止")

    def refresh(self) -> None:
        """配置变更后重建 job；调度器尚未启动时不做任何操作。"""
        if self._scheduler is None or not self._scheduler.running:
            return
        self._refresh_jobs()

    def get_status(self) -> dict[str, Any]:
        running = bool(self._scheduler is not None and self._scheduler.running)
        config = self._read_config()
        enabled = bool(config.get("model_sync_enabled")) if config else False
        interval = self._interval_minutes(config) if config else DEFAULT_MODEL_SYNC_INTERVAL_MINUTES
        base_url = str(config.get("base_url") or "") if config else ""
        jobs: list[dict[str, Any]] = []
        if running and self._scheduler is not None:
            for job in self._scheduler.get_jobs():
                jobs.append({
                    "id": job.id,
                    "name": job.name,
                    "next_run_at": str(job.next_run_time.isoformat()) if job.next_run_time else None,
                })
        return {
            "running": running,
            "enabled": enabled,
            "interval_minutes": interval,
            "base_url_configured": bool(base_url),
            "jobs": jobs,
        }

    def _ensure_scheduler(self) -> None:
        if self._scheduler is None:
            self._scheduler = BackgroundScheduler(
                job_defaults={"coalesce": True, "max_instances": 1}
            )

    def _read_config(self) -> dict[str, Any] | None:
        try:
            return dict(self._configs.runtime_config_for_runtime())
        except Exception:
            logger.warning("模型目录同步调度器读取配置失败，跳过 job 注册", exc_info=True)
            return None

    @staticmethod
    def _interval_minutes(config: dict[str, Any]) -> int:
        try:
            value = int(config.get("model_sync_interval_minutes") or 0)
        except (TypeError, ValueError):
            value = 0
        return value if value > 0 else DEFAULT_MODEL_SYNC_INTERVAL_MINUTES

    def _refresh_jobs(self) -> None:
        if not self._scheduler:
            return
        self._scheduler.remove_all_jobs()
        config = self._read_config()
        if config is None or not config.get("model_sync_enabled"):
            return
        if not str(config.get("base_url") or "").strip():
            logger.warning("模型目录同步已启用但尚未配置 Base URL，暂不注册定时任务")
            return
        interval = self._interval_minutes(config)
        try:
            trigger = IntervalTrigger(minutes=interval)
            self._scheduler.add_job(
                self._run_model_sync,
                trigger=trigger,
                id=MODEL_SYNC_JOB_ID,
                name="模型目录同步",
                max_instances=1,
                coalesce=True,
                replace_existing=True,
            )
        except (ValueError, TypeError) as exc:
            logger.warning("模型目录同步定时任务注册失败 interval=%s error=%s", interval, exc)
            return
        logger.info("模型目录同步定时任务已注册 interval_minutes=%s", interval)

    def _run_model_sync(self) -> None:
        try:
            result = self._configs.run_model_sync()
            logger.info(
                "模型目录定时同步结束 status=%s added=%s removed=%s",
                result.get("status"),
                result.get("added"),
                result.get("removed"),
            )
        except Exception:
            logger.error("模型目录定时同步失败", exc_info=True)
