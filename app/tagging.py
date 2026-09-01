"""权限打标的请求路径外补偿：熔断器 + 后台重试队列（审计项 P1#11）。

上传时"文档已入库、权限标签写失败"是一个可自救的中间态：既不能当成 5xx
整体失败（文档确实建成了，重试整条上传会产生重复文档），也不能只回一句
"请手动重试"把风险全推给调用方。网关内部做两件事兜住：

1. **熔断**：Dify 打标接口连续失败达到阈值后打开，冷却期内上传不再在请求
   路径里同步等待重试，直接入队 —— 避免上游故障时每个上传都陪绑几秒。
2. **补偿队列**：把失败的打标动作放进**有界**队列，由单 worker 退避重放，
   超过最大次数才放弃并打 error 日志（此时响应里明确告知需人工补标）。

队列是进程内状态，重启即清空，因此补偿是"尽力而为"，不替代调用方对
`permissions_tagged=false` 的处理义务。
"""

import asyncio
import contextlib
import logging
import time
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

# 后台重放的指数退避上限（秒）：单 worker 串行，避免单个坏任务长时间占住队列
_MAX_BACKOFF_SECONDS = 4.0


class TaggingCircuitBreaker:
    """打标熔断：连续失败 N 次打开 M 秒，期间请求路径不再同步尝试打标。"""

    def __init__(self, failure_threshold: int, cooldown_seconds: float):
        self._threshold = max(1, failure_threshold)
        self._cooldown = max(0.0, cooldown_seconds)
        self._consecutive_failures = 0
        self._open_until = 0.0

    @property
    def consecutive_failures(self) -> int:
        return self._consecutive_failures

    @property
    def open(self) -> bool:
        """当前是否处于熔断（拒绝同步尝试）状态。"""
        return time.monotonic() < self._open_until

    def allow(self) -> bool:
        """是否允许在请求路径内同步尝试打标。"""
        return not self.open

    def record_success(self) -> None:
        self._consecutive_failures = 0
        self._open_until = 0.0

    def record_failure(self) -> None:
        self._consecutive_failures += 1
        if self._consecutive_failures < self._threshold or self.open:
            return
        self._consecutive_failures = 0
        self._open_until = time.monotonic() + self._cooldown
        logger.error(
            "权限打标连续失败达到 %d 次，熔断 %.0f 秒：期间上传不同步等待 Dify，直接转后台补偿",
            self._threshold,
            self._cooldown,
        )


class TaggingCompensator:
    """有界后台队列：重放失败的文档权限打标动作。"""

    def __init__(self, client, settings, breaker: Optional[TaggingCircuitBreaker] = None):
        self._client = client
        self._settings = settings
        self.breaker = breaker or TaggingCircuitBreaker(
            settings.tagging_breaker_threshold, settings.tagging_breaker_cooldown
        )
        self._queue: Optional[asyncio.Queue] = None
        self._task: Optional[asyncio.Task] = None
        # 观测计数（批次 2-D 接入 /metrics 时直接取用）
        self.submitted = 0
        self.succeeded = 0
        self.abandoned = 0
        self.dropped = 0

    @property
    def pending(self) -> int:
        return self._queue.qsize() if self._queue is not None else 0

    def start(self) -> None:
        """在已运行的事件循环里启动 worker（由 lifespan 调用）。"""
        if self._task is not None:
            return
        self._queue = asyncio.Queue(maxsize=self._settings.tagging_queue_size)
        self._task = asyncio.create_task(self._run(), name="tagging-compensator")
        logger.info(
            "权限打标补偿队列已启动：容量 %d，单文档最多 %d 次尝试",
            self._settings.tagging_queue_size,
            self._settings.tagging_max_attempts,
        )

    async def stop(self) -> None:
        """停止 worker（由 lifespan 关闭段调用）：未完成的补偿随进程丢弃。"""
        if self._task is None:
            return
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._task
        discarded = self.pending
        self._task = None
        self._queue = None
        logger.info("权限打标补偿队列已停止，丢弃未处理任务 %d 个", discarded)

    def submit(self, dataset_id: str, document_id: str, values: Dict[str, Any]) -> bool:
        """把一次打标动作放进补偿队列。

        返回 False 表示未能入队（队列未启动或已满），调用方需明确提示人工补标。
        """
        if self._queue is None:
            logger.error("补偿队列未启动，文档 %s 的权限标签需人工补写", document_id)
            return False
        try:
            self._queue.put_nowait(
                {
                    "dataset_id": dataset_id,
                    "document_id": document_id,
                    "values": values,
                    "attempts": 0,
                }
            )
        except asyncio.QueueFull:
            self.dropped += 1
            logger.error(
                "权限打标补偿队列已满（容量 %d），文档 %s 需人工补标",
                self._settings.tagging_queue_size,
                document_id,
            )
            return False
        self.submitted += 1
        logger.warning("文档 %s（知识库 %s）权限标签已加入后台补偿队列", document_id, dataset_id)
        return True

    async def _run(self) -> None:
        queue = self._queue
        assert queue is not None
        while True:
            job = await queue.get()
            try:
                await self._process(job)
            except asyncio.CancelledError:
                raise
            except Exception:  # 单条任务异常绝不能带走 worker
                logger.exception("权限打标补偿任务执行异常 document=%s", job.get("document_id"))
            finally:
                queue.task_done()

    async def _process(self, job: Dict[str, Any]) -> None:
        dataset_id = job["dataset_id"]
        document_id = job["document_id"]
        attempts = job["attempts"] + 1
        try:
            await self._apply(job)
        except Exception as exc:
            self.breaker.record_failure()
            if attempts >= self._settings.tagging_max_attempts:
                self.abandoned += 1
                logger.error(
                    "文档 %s（知识库 %s）权限标签补偿已失败 %d 次，放弃自动补偿：%s；"
                    "需人工调用 PUT /api/v1/documents/%s/permissions?dataset_id=%s",
                    document_id,
                    dataset_id,
                    attempts,
                    exc.__class__.__name__,
                    document_id,
                    dataset_id,
                )
                return
            delay = min(0.5 * (2 ** (attempts - 1)), _MAX_BACKOFF_SECONDS)
            logger.warning(
                "文档 %s 权限标签补偿第 %d/%d 次失败（%s），%.1f 秒后重试",
                document_id,
                attempts,
                self._settings.tagging_max_attempts,
                exc.__class__.__name__,
                delay,
            )
            job["attempts"] = attempts
            await asyncio.sleep(delay)
            await self._requeue(job)
            return
        self.succeeded += 1
        self.breaker.record_success()
        logger.info("文档 %s（知识库 %s）权限标签补偿成功（第 %d 次尝试）", document_id, dataset_id, attempts)

    async def _apply(self, job: Dict[str, Any]) -> None:
        """重放一次打标：先确保字段存在，再写值（后台不做同步重试，失败即退避重投）。"""
        await self._client.ensure_permission_fields(job["dataset_id"])
        await self._client.update_document_metadata(
            job["dataset_id"], job["document_id"], job["values"], retry_budget_seconds=0
        )

    async def _requeue(self, job: Dict[str, Any]) -> None:
        """退避后重新入队；队列恰好在等待期间被占满时按放弃处理并告警。"""
        if self._queue is None:  # 停机竞态
            self.abandoned += 1
            logger.error("补偿队列已关闭，文档 %s 权限标签需人工补写", job["document_id"])
            return
        try:
            self._queue.put_nowait(job)
        except asyncio.QueueFull:
            self.dropped += 1
            logger.error("补偿队列已满，文档 %s 权限标签需人工补写", job["document_id"])
