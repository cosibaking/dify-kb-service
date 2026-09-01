"""权限打标不得拖住请求路径单元测试（审计项 P1#11）。

本文件回答"打标失败时上传到底返回什么"，覆盖三层防护：
1. 请求路径内的同步重试受**总时长预算**约束（`METADATA_RETRY_BUDGET_SECONDS`），
   且只对上游锁冲突重试；
2. 连续失败达到阈值后熔断，冷却期内上传不再同步等待 Dify；
3. 失败的打标动作转**有界**后台补偿队列，超限放弃并明确告知需人工补标。

调用示例：`permissions_queued=true` 表示"文档已建、标签交给后台"，调用方**不该**重试上传；
只有 `permissions_queued=false` 才需要立刻调 PUT /documents/{id}/permissions 补救。
熔断器与补偿队列的用例可直接当作自建补偿组件时的行为基线。
"""

import asyncio
import json
import time
from types import SimpleNamespace

import httpx
import pytest

from app.config import get_settings
from app.dify_client import DifyClient, MetadataFieldsMissing, UpstreamTaggingFailed
from app.tagging import TaggingCircuitBreaker, TaggingCompensator

# 上游锁冲突的原文特征（只在测试里出现，不得外泄给调用方）
LOCK_CONFLICT_BODY = {"message": "Metadata operation is running on redis"}


def _run(coro):
    """在没有 pytest-asyncio 的情况下同步驱动协程。"""
    return asyncio.run(coro)


def _cfg(**overrides):
    """补偿器只依赖这几个配置项，用命名空间避免测试与 Settings 全量字段耦合。"""
    base = {
        "tagging_queue_size": 10,
        "tagging_max_attempts": 5,
        "tagging_breaker_threshold": 3,
        "tagging_breaker_cooldown": 30.0,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


class StubClient:
    """只实现补偿器会调到的两个方法，并记录调用参数。"""

    def __init__(self, *, fail_with=None):
        self.calls = []
        self._fail_with = fail_with

    async def ensure_permission_fields(self, dataset_id, **kwargs):
        self.calls.append(("ensure", dataset_id))

    async def update_document_metadata(self, dataset_id, document_id, values, **kwargs):
        self.calls.append(("update", dataset_id, document_id, values, kwargs))
        if isinstance(self._fail_with, BaseException):
            raise self._fail_with
        if callable(self._fail_with):
            self._fail_with()


# ===== 熔断器 =====


def test_breaker_opens_after_threshold_failures():
    """连续失败达到阈值即熔断，且打开时清零计数。

    清零是必要的：否则冷却期结束恢复后，只要再来一次失败就会被"历史累计"立刻再次打开。
    """
    breaker = TaggingCircuitBreaker(failure_threshold=3, cooldown_seconds=30)
    assert breaker.allow() is True
    for _ in range(2):
        breaker.record_failure()
    assert breaker.allow() is True
    assert breaker.consecutive_failures == 2
    breaker.record_failure()
    assert breaker.open is True
    assert breaker.allow() is False
    # 计数在打开时清零，避免冷却结束后立刻被历史失败再次判定
    assert breaker.consecutive_failures == 0


def test_breaker_success_resets_consecutive_failures():
    """一次成功即清零：只有"连续"失败才说明上游真的有问题，零星失败不该触发熔断。"""
    breaker = TaggingCircuitBreaker(failure_threshold=3, cooldown_seconds=30)
    breaker.record_failure()
    breaker.record_failure()
    breaker.record_success()
    assert breaker.consecutive_failures == 0
    breaker.record_failure()
    assert breaker.allow() is True


def test_breaker_closes_after_cooldown():
    """冷却到期后自动半开放行，不需要人工重置。"""
    breaker = TaggingCircuitBreaker(failure_threshold=1, cooldown_seconds=60)
    breaker.record_failure()
    assert breaker.allow() is False
    # 直接把冷却时刻拨到过去，避免依赖 sleep 精度（Windows 计时器粒度会误判）
    breaker._open_until = time.monotonic() - 1  # noqa: SLF001
    assert breaker.allow() is True


def test_breaker_failure_during_cooldown_does_not_extend():
    """冷却期内的失败不得续期：否则每次探测失败都把恢复时刻往后推，可能永不恢复。"""
    breaker = TaggingCircuitBreaker(failure_threshold=1, cooldown_seconds=0.05)
    breaker.record_failure()
    first_open_until = breaker._open_until  # noqa: SLF001
    breaker.record_failure()
    assert breaker._open_until == first_open_until  # noqa: SLF001


def test_breaker_threshold_one_opens_immediately():
    """阈值为 1 表示"一次失败就熔断"，是最保守的配置下限。"""
    breaker = TaggingCircuitBreaker(failure_threshold=1, cooldown_seconds=5)
    breaker.record_failure()
    assert breaker.open is True


# ===== 补偿队列：入队边界 =====


def test_submit_without_start_reports_not_queued():
    """没 start() 就没有队列：submit 老实返回 False，调用方据此改走"人工补标"文案。

    这是 lifespan 未启动（如误用裸 TestClient）时的真实形态。
    """
    compensator = TaggingCompensator(StubClient(), _cfg())
    assert compensator.submit("ds-1", "doc-1", {"perm_level": 2}) is False
    assert compensator.submitted == 0
    assert compensator.pending == 0


def test_submit_when_queue_full_drops_and_counts():
    """队列有界：满了就丢弃并计数，绝不无界堆积把网关内存拖垮。

    丢弃必须留下 `dropped` 计数——`/metrics` 里的 kb_tagging_dropped_total 非零即需人工介入。
    """
    compensator = TaggingCompensator(StubClient(), _cfg(tagging_queue_size=1))
    # 只建队列不起 worker：便于确定性断言"是否成功入队"
    compensator._queue = asyncio.Queue(maxsize=1)  # noqa: SLF001
    assert compensator.submit("ds-1", "doc-1", {"perm_level": 2}) is True
    assert compensator.submit("ds-1", "doc-2", {"perm_level": 2}) is False
    assert compensator.submitted == 1
    assert compensator.dropped == 1
    assert compensator.pending == 1


# ===== 补偿队列：重放语义 =====


def test_compensation_applies_fields_then_metadata_without_sync_retry():
    """补偿重放的固定顺序：先 ensure_permission_fields 再写元数据。

    关键是 `retry_budget_seconds=0`——后台已经在重试了，再叠加请求路径式的同步重试
    等于同一条失败链路上重试两次，白白占用上游。
    """
    client = StubClient()
    compensator = TaggingCompensator(client, _cfg())

    job = {"dataset_id": "ds-1", "document_id": "doc-1", "values": {"perm_level": 2}, "attempts": 0}
    _run(compensator._process(job))  # noqa: SLF001
    assert client.calls[0] == ("ensure", "ds-1")
    assert client.calls[1] == ("update", "ds-1", "doc-1", {"perm_level": 2}, {"retry_budget_seconds": 0})
    assert compensator.succeeded == 1
    assert compensator.abandoned == 0


def test_compensation_requeues_with_backoff_below_limit():
    """未达上限：重新入队并把 attempts 加一，同时把失败反馈给熔断器。"""
    client = StubClient(fail_with=UpstreamTaggingFailed())
    compensator = TaggingCompensator(client, _cfg(tagging_max_attempts=3))
    compensator._queue = asyncio.Queue(maxsize=5)  # noqa: SLF001
    job = {"dataset_id": "ds-1", "document_id": "doc-1", "values": {"perm_level": 2}, "attempts": 0}
    _run(compensator._process(job))  # noqa: SLF001
    requeued = compensator._queue.get_nowait()  # noqa: SLF001
    assert requeued["attempts"] == 1
    assert compensator.abandoned == 0
    # 后台失败同样计入熔断，让请求路径尽快停止同步等待
    assert compensator.breaker.consecutive_failures == 1


def test_compensation_abandons_after_max_attempts():
    """达到上限就放弃并计入 abandoned，不再无限重投——这批文档需要人工补标。"""
    client = StubClient(fail_with=UpstreamTaggingFailed())
    compensator = TaggingCompensator(client, _cfg(tagging_max_attempts=2))
    compensator._queue = asyncio.Queue(maxsize=5)  # noqa: SLF001
    job = {"dataset_id": "ds-1", "document_id": "doc-1", "values": {"perm_level": 2}, "attempts": 1}
    _run(compensator._process(job))  # noqa: SLF001
    assert compensator.abandoned == 1
    assert compensator._queue.empty()  # noqa: SLF001


def test_worker_survives_task_exception_and_keeps_draining():
    """单条任务异常不得带走 worker：否则补偿能力会静默消失。"""
    client = StubClient(fail_with=UpstreamTaggingFailed())
    compensator = TaggingCompensator(client, _cfg(tagging_max_attempts=1))

    async def _scenario():
        compensator.start()
        queue = compensator._queue  # noqa: SLF001
        assert queue is not None
        # 结构坏掉的任务：_process 取 dataset_id 时抛 KeyError，会越过任务内的异常兜底
        queue.put_nowait({"document_id": "broken", "values": {}, "attempts": 0})
        compensator.submit("ds-1", "doc-1", {"perm_level": 2})
        await asyncio.wait_for(queue.join(), timeout=5)
        await compensator.stop()

    _run(_scenario())
    # 坏任务之后正常任务仍被处理，说明 worker 没被异常带走
    documents = [call[2] for call in client.calls if call[0] == "update"]
    assert documents == ["doc-1"]
    assert compensator.abandoned == 1
    assert compensator.pending == 0


def test_stop_clears_queue_without_hanging():
    """停机走 cancel：worker 平时阻塞在 `queue.get()` 上，不 cancel 就退不出来。

    队列随引用一起丢弃——补偿是"尽力而为"，不承诺跨重启续跑（见 app/tagging.py 模块注释）。
    """
    compensator = TaggingCompensator(StubClient(), _cfg())

    async def _scenario():
        compensator.start()
        await compensator.stop()
        assert compensator._queue is None  # noqa: SLF001
        assert compensator._task is None  # noqa: SLF001

    _run(_scenario())


# ===== 真实客户端：重试预算与就绪缓存 =====


def _client_with(handler, settings=None):
    """返回 (DifyClient, 调用计数)。传输层由 MockTransport 接管。"""
    client = DifyClient(settings or get_settings())
    calls = {"get": 0, "post": 0}

    def _inner(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            calls["get"] += 1
        else:
            calls["post"] += 1
        return handler(request)

    client._client = httpx.AsyncClient(transport=httpx.MockTransport(_inner))  # noqa: SLF001
    return client, calls


def _metadata_ok_handler(status=200, body=None):
    """GET 恒返回"三个权限字段齐备"的元数据表，只有写请求的响应可定制。

    这样每个用例只需关心一次 POST 的结果，不必重复拼装 GET 响应。
    """

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "doc_metadata": [
                        {"id": "m-1", "name": "perm_level", "type": "number"},
                        {"id": "m-2", "name": "perm_scope", "type": "string"},
                        {"id": "m-3", "name": "perm_users", "type": "string"},
                    ]
                },
            )
        return httpx.Response(status, json=body if body is not None else {"result": "success"})

    return _handler


def test_zero_retry_budget_causes_single_request_no_wait(settings_from_env):
    """预算为 0：只发一次请求且不 sleep。后台补偿重放走的就是这条路径（retry_budget_seconds=0）。"""
    settings = settings_from_env(METADATA_RETRY_BUDGET_SECONDS="0")
    client, calls = _client_with(_metadata_ok_handler(500, LOCK_CONFLICT_BODY), settings)
    started = time.monotonic()
    with pytest.raises(UpstreamTaggingFailed):
        _run(client.update_document_metadata("ds-1", "doc-1", {"perm_level": 2}))
    assert calls["post"] == 1
    assert time.monotonic() - started < 0.2


def test_retry_budget_limits_lock_conflict_retries(settings_from_env):
    """锁冲突只在预算内重试：最坏耗时由预算决定，而不是固定次数。

    上游并发改元数据时会返回"operation is running on redis"，重试有意义；
    但等待必须设上限，否则一次上传能在请求路径里挂几十秒。
    """
    settings = settings_from_env(METADATA_RETRY_BUDGET_SECONDS="0.6")
    client, calls = _client_with(_metadata_ok_handler(500, LOCK_CONFLICT_BODY), settings)
    started = time.monotonic()
    with pytest.raises(UpstreamTaggingFailed):
        _run(client.update_document_metadata("ds-1", "doc-1", {"perm_level": 2}))
    elapsed = time.monotonic() - started
    assert calls["post"] == 2
    assert 0.4 <= elapsed < 1.2


def test_non_lock_conflict_failure_not_retried(settings_from_env):
    """预算再宽也不重试非锁冲突：上游 500 "boom" 属于未知失败，重投只会掩盖问题。"""
    settings = settings_from_env(METADATA_RETRY_BUDGET_SECONDS="5")
    client, calls = _client_with(_metadata_ok_handler(500, {"message": "boom"}), settings)
    with pytest.raises(UpstreamTaggingFailed):
        _run(client.update_document_metadata("ds-1", "doc-1", {"perm_level": 2}))
    assert calls["post"] == 1


def test_metadata_write_success_no_error():
    """正常写元数据只发一次 POST：确认没有隐藏的前置重试。"""
    client, calls = _client_with(_metadata_ok_handler())
    _run(client.update_document_metadata("ds-1", "doc-1", {"perm_level": 2}))
    assert calls["post"] == 1


def test_ensure_permission_fields_cached_per_dataset():
    """就绪判定缓存：命中后不再回源，否则每篇上传都要多打元数据接口。"""
    client, calls = _client_with(_metadata_ok_handler())
    _run(client.ensure_permission_fields("ds-1"))
    first = dict(calls)
    _run(client.ensure_permission_fields("ds-1"))
    _run(client.ensure_permission_fields("ds-1"))
    assert dict(calls) == first
    _run(client.ensure_permission_fields("ds-1", force=True))
    assert calls["get"] > first["get"]


def test_ensure_permission_fields_creates_missing_fields():
    """只补建缺失字段，已有字段原样返回：重复初始化知识库不会重建出第二个同名字段。

    返回项按 perm_* 顺序给出 `created` 标记，调用方据此判断"这次真的动了上游"。
    """
    created = []

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"doc_metadata": [{"id": "m-1", "name": "perm_level", "type": "number"}]})
        payload = json.loads(request.content.decode())
        created.append(payload["name"])
        return httpx.Response(200, json={"id": "m-new", "name": payload["name"], "type": payload["type"]})

    client, _ = _client_with(_handler)
    result = _run(client.ensure_permission_fields("ds-1"))
    assert sorted(created) == ["perm_scope", "perm_users"]
    assert [item["created"] for item in result] == [False, True, True]


def test_missing_fields_invalidates_ready_cache(settings_from_env):
    """字段被判定缺失时作废缓存，下次上传前重新校验补建，而不是永久踩坑。"""
    settings = settings_from_env(METADATA_RETRY_BUDGET_SECONDS="0")
    client, _ = _client_with(_metadata_ok_handler(), settings)
    _run(client.ensure_permission_fields("ds-1"))
    assert "ds-1" in client._permission_fields_ready  # noqa: SLF001
    with pytest.raises(MetadataFieldsMissing):
        _run(client.update_document_metadata("ds-1", "doc-1", {"perm_typo": "x"}))
    assert "ds-1" not in client._permission_fields_ready  # noqa: SLF001


def test_compensator_defaults_breaker_from_settings(settings_from_env):
    """未显式传熔断器时，参数取自配置：调阈值只改环境变量，不改代码。"""
    settings = settings_from_env(TAGGING_BREAKER_FAILURE_THRESHOLD="7", TAGGING_BREAKER_COOLDOWN_SECONDS="11")
    compensator = TaggingCompensator(StubClient(), settings)
    assert compensator.breaker._threshold == 7  # noqa: SLF001
    assert compensator.breaker._cooldown == 11.0  # noqa: SLF001


# ===== 上传接口：部分成功的补偿语义 =====

UPLOAD_DOC = {"document": {"id": "doc-1", "name": "a.txt"}, "batch": "b-1"}


def _upload(client):
    """上传文件并带权限：这是"文档已建成、标签可能写失败"的唯一触发入口。"""
    return client.post(
        "/api/v1/documents/upload",
        files={"file": ("a.txt", b"hello", "text/plain")},
        data={"dataset_id": "ds-1", "permissions": '{"level":2}'},
    )


def _upload_text(client):
    """文本上传与文件上传共用同一套打标与补偿逻辑，用例会分别覆盖两条。"""
    return client.post(
        "/api/v1/documents/upload-text",
        data={"name": "n.txt", "text": "hello", "dataset_id": "ds-1", "permissions": '{"level":2}'},
    )


def test_upload_queued_when_compensation_available(make_fake_client, fake_client_cls, queue_only_compensator):
    """打标失败 + 队列可用 = 200 部分成功，并把这次打标动作转交后台重放。

    调用示例：响应里 `permissions_tagged=false` 且 `permissions_queued=true`，
    说明文档已在库中、标签由网关补写，调用方**不要**重试上传（会建出重复文档）。
    """
    client = make_fake_client(
        fake_client_cls(
            create_document_by_file=UPLOAD_DOC,
            update_document_metadata=UpstreamTaggingFailed(),
        )
    )
    compensator = queue_only_compensator(client.fake)
    resp = _upload(client)
    assert resp.status_code == 200
    body = resp.json()
    assert body["permissions_tagged"] is False
    assert body["permissions_queued"] is True
    assert "补偿队列" in body["permissions_error"]
    job = compensator._queue.get_nowait()  # noqa: SLF001
    assert job["document_id"] == "doc-1"
    assert job["dataset_id"] == "ds-1"
    assert job["values"]["perm_level"] == 2
    assert job["attempts"] == 0


def test_upload_reports_manual_retry_when_queue_unavailable(make_fake_client, fake_client_cls):
    """队列没启动（未跑 lifespan 或已满）时必须改口让人工补标，不能谎称已排队。"""
    client = make_fake_client(
        fake_client_cls(
            create_document_by_file=UPLOAD_DOC,
            update_document_metadata=UpstreamTaggingFailed(),
        )
    )
    resp = _upload(client)
    assert resp.status_code == 200
    body = resp.json()
    assert body["permissions_queued"] is False
    assert body["permissions_tagged"] is False
    assert "请立即重试" in body["permissions_error"]


def test_upload_text_queues_too(make_fake_client, fake_client_cls, queue_only_compensator):
    """文本上传走同一套补偿：两条上传入口的部分成功语义必须完全一致，否则调用方要写两遍判断。"""
    client = make_fake_client(
        fake_client_cls(
            create_document_by_text={"document": {"id": "doc-9", "name": "n"}, "batch": "b-9"},
            update_document_metadata=UpstreamTaggingFailed(),
        )
    )
    compensator = queue_only_compensator(client.fake)
    resp = _upload_text(client)
    assert resp.status_code == 200
    assert resp.json()["permissions_queued"] is True
    assert compensator._queue.qsize() == 1  # noqa: SLF001


def test_upload_success_leaves_queue_empty(make_fake_client, fake_client_cls, queue_only_compensator):
    """打标成功时队列必须为空：避免"同步写成功 + 后台再写一遍"的重复补偿。"""
    client = make_fake_client(
        fake_client_cls(
            create_document_by_file=UPLOAD_DOC,
            update_document_metadata={"result": "success"},
        )
    )
    compensator = queue_only_compensator(client.fake)
    body = _upload(client).json()
    assert body["permissions_tagged"] is True
    assert body["permissions_queued"] is False
    assert compensator._queue.empty()  # noqa: SLF001


def test_open_breaker_skips_sync_attempt_and_queues(make_fake_client, fake_client_cls, queue_only_compensator):
    """熔断期间上传不再同步打 Dify：既省请求路径时间，也给上游喘息。"""
    client = make_fake_client(
        fake_client_cls(
            create_document_by_file=UPLOAD_DOC,
            update_document_metadata={"result": "success"},
        )
    )
    compensator = queue_only_compensator(client.fake)
    compensator.breaker._open_until = time.monotonic() + 60  # noqa: SLF001
    resp = _upload(client)
    assert resp.status_code == 200
    body = resp.json()
    assert body["permissions_tagged"] is False
    assert body["permissions_queued"] is True
    # 连 ensure_permission_fields 都不该调
    assert client.fake.calls_of("ensure_permission_fields") == []
    assert client.fake.calls_of("update_document_metadata") == []
    assert compensator._queue.qsize() == 1  # noqa: SLF001


def test_repeated_tagging_failures_open_breaker(
    make_fake_client,
    fake_client_cls,
    queue_only_compensator,
    settings_from_env,
):
    """端到端验证熔断"生效"：连续失败达到阈值后，后续上传不再产生同步写入尝试。

    与 test_open_breaker_skips_sync_attempt_and_queues 的分工：那边手工拨开熔断状态验单个请求，
    这里验的是"失败累积"这条链路真的把熔断打开，即配置项 TAGGING_BREAKER_FAILURE_THRESHOLD 起作用。
    """
    settings_from_env(TAGGING_BREAKER_FAILURE_THRESHOLD="2", TAGGING_BREAKER_COOLDOWN_SECONDS="60")
    client = make_fake_client(
        fake_client_cls(
            create_document_by_file=UPLOAD_DOC,
            update_document_metadata=UpstreamTaggingFailed(),
        )
    )
    compensator = queue_only_compensator(client.fake)
    for _ in range(2):
        assert _upload(client).status_code == 200
    assert compensator.breaker.open is True
    attempts_before = len(client.fake.calls_of("update_document_metadata"))
    _upload(client)
    # 第三次不再产生同步写入尝试
    assert len(client.fake.calls_of("update_document_metadata")) == attempts_before


def test_explicit_permission_put_does_not_queue(make_fake_client, fake_client_cls, queue_only_compensator):
    """显式写请求失败就老实回 5xx：调用方正在等结果，不该被"已排队"糊弄。"""
    client = make_fake_client(fake_client_cls(update_document_metadata=UpstreamTaggingFailed()))
    compensator = queue_only_compensator(client.fake)
    resp = client.put(
        "/api/v1/documents/doc-1/permissions",
        params={"dataset_id": "ds-1"},
        json={"level": 3},
    )
    assert resp.status_code == 502
    assert compensator._queue.empty()  # noqa: SLF001


def test_permissions_init_forces_refresh(make_fake_client, fake_client_cls):
    """显式初始化必须绕过就绪缓存回源校验，否则缓存会掩盖字段缺失。"""
    client = make_fake_client(fake_client_cls(ensure_permission_fields=[{"name": "perm_level", "created": False}]))
    resp = client.post("/api/v1/datasets/ds-1/permissions/init")
    assert resp.status_code == 200
    assert client.fake.calls_of("ensure_permission_fields")[0]["force"] is True
