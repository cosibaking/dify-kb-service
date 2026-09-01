"""结构化日志、request-id 贯穿与 /metrics 指标单元测试。

本文件回答"接入日志采集 / Prometheus 之后，网关到底往外吐什么"，分三层：
1. 纯函数（`sanitize_request_id` / `brief` / `JsonFormatter` / 状态归类）——
   决定一条日志能否被安全地写成**单行**（换行没压平 = 日志注入 + 采集端解析错位）；
2. 日志装配（`setup_logging` 选格式、关掉 uvicorn.access、按级别累加错误计数）；
3. 端到端（中间件产生/透传 request-id、访问日志字段、`/metrics` 受凭据保护
   且内容与真实计数一致）。

`LOG_FORMAT` 取值本身的校验属于 test_config.py，这里只验"给定格式后日志长什么样"。
"""

import json
import logging
import sys
from datetime import UTC, datetime

import httpx
import pytest
from fastapi.testclient import TestClient

from app.deps import COMPENSATOR_STATE_KEY
from app.main import app
from app.observability import (
    JsonFormatter,
    RequestIdFilter,
    _status_class,
    brief,
    metrics,
    request_id_var,
    sanitize_request_id,
    setup_logging,
)


@pytest.fixture(autouse=True)
def _clean_metrics():
    """指标是进程级单例，逐个用例清零，避免相互串味。"""
    metrics.reset()
    yield
    metrics.reset()


# ===== request-id 校验 =====


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("abc-123", "abc-123"),
        ("  abc-123  ", "abc-123"),
        ("A_b.c-1", "A_b.c-1"),
        (None, None),
        ("", None),
        ("   ", None),
        # 换行会被 strip 去掉，但含内部换行的值必须整体拒绝（日志注入）
        ("evil\ninjected", None),
        ("evil\r\ninjected", None),
        ("带中文", None),
        ("a" * 65, None),
    ],
)
def test_sanitize_request_id_whitelist(raw, expected):
    """request-id 白名单：只允许 `[A-Za-z0-9._-]`，其余一律判为"不可信"并返回 None。

    返回 None 不等于拒绝请求——中间件会**另生成**一个 ID，只是不采用调用方传的值。
    这样既保住链路可追溯，又不让调用方把换行、中文或超长内容写进日志字段和响应头。
    """
    assert sanitize_request_id(raw) == expected


# ===== 日志格式化 =====


def _record(level=logging.INFO, msg="上传完成", name="app.routes.documents", **extra):
    """手工造 LogRecord，绕开 logging 配置直接验格式化器的输入输出契约。"""
    record = logging.LogRecord(name, level, __file__, 1, msg, None, None)
    for key, value in extra.items():
        setattr(record, key, value)
    return record


def test_json_formatter_outputs_single_line_json():
    """json 模式：一条日志一个 JSON 对象，固定字段 + 业务 extra 全部保留。

    `request_id` 缺省是 `"-"` 而不是省略——采集端按字段查询时不希望遇到"键不存在"。
    """
    payload = json.loads(JsonFormatter().format(_record(evt="access", status=200, duration_ms=1.5)))
    assert payload["level"] == "INFO"
    assert payload["logger"] == "app.routes.documents"
    assert payload["message"] == "上传完成"
    assert payload["evt"] == "access"
    assert payload["status"] == 200
    assert payload["request_id"] == "-"
    assert payload["ts"].endswith("Z")
    assert "\n" not in json.dumps(payload)


def test_json_formatter_reads_request_id_from_contextvar():
    """request-id 通过 contextvar 传递：业务代码打日志时不需要层层透传参数。"""
    token = request_id_var.set("trace-xyz")
    try:
        record = _record()
        RequestIdFilter().filter(record)
        payload = json.loads(JsonFormatter().format(record))
    finally:
        request_id_var.reset(token)
    assert payload["request_id"] == "trace-xyz"


def test_json_formatter_keeps_exception_but_stays_single_line():
    """异常堆栈必须压平进一个字段：多行 traceback 会把采集器的行解析整段带偏。"""
    try:
        raise ValueError("炸了")
    except ValueError:
        record = _record(level=logging.ERROR, msg="失败", exc_info=sys.exc_info())
    rendered = JsonFormatter().format(record)
    assert len(rendered.splitlines()) == 1
    payload = json.loads(rendered)
    assert "ValueError: 炸了" in payload["exc"]


def test_json_formatter_survives_unserializable_field():
    """业务字段塞了 datetime 之类的对象时降级成字符串，绝不让日志器把请求带崩。"""
    payload = json.loads(JsonFormatter().format(_record(started_at=datetime(2026, 8, 31, tzinfo=UTC))))
    assert "2026-08-31" in payload["started_at"]


def test_brief_collapses_newlines_and_truncates():
    """`brief` 是所有"把外部内容写进日志"的唯一入口：先压平空白再截断。

    顺序很重要——反过来截断结果里仍可能残留换行。上游返回体、文件名、
    用户查询都属于此类不可信文本。
    """
    assert brief("a\n b\r\nc") == "a b c"
    assert brief(None) == ""
    assert len(brief("x" * 100, 10)) == 10
    # 换行被压平后才截断，避免把多行内容写进单行日志
    assert "\n" not in brief("x" * 5 + "\n" + "y" * 5)


@pytest.mark.parametrize(
    ("status", "expected"),
    [(100, "1xx"), (200, "2xx"), (301, "3xx"), (404, "4xx"), (500, "5xx"), (503, "5xx")],
)
def test_status_class_buckets(status, expected):
    """指标按状态**类别**打标签，不按具体状态码——否则路径扫描能撑爆时间序列基数。"""
    assert _status_class(status) == expected


# ===== setup_logging =====


@pytest.fixture
def restore_logging():
    """setup_logging 改的是全局根日志配置，用完必须复原，否则污染其他用例。"""
    root = logging.getLogger()
    saved = {
        name: (list(lgr.handlers), lgr.level, lgr.disabled, lgr.propagate)
        for name in ("", "uvicorn", "uvicorn.error", "uvicorn.access")
        for lgr in [logging.getLogger(name) if name else root]
    }
    yield
    for name, (handlers, level, disabled, propagate) in saved.items():
        lgr = logging.getLogger(name) if name else root
        lgr.handlers[:] = handlers
        lgr.setLevel(level)
        lgr.disabled = disabled
        lgr.propagate = propagate


def test_setup_logging_json_installs_json_formatter(restore_logging):
    """LOG_FORMAT=json 时根 handler 换成 JsonFormatter，供采集器直接解析。"""
    setup_logging("info", "json")
    formatter = logging.getLogger().handlers[0].formatter
    assert isinstance(formatter, JsonFormatter)


def test_setup_logging_text_keeps_human_format(restore_logging):
    """LOG_FORMAT=text（默认）保留人读格式，但仍带 request_id 且关掉 uvicorn.access。

    两种格式走的是同一套中间件与过滤器，切换格式不会丢链路字段。
    """
    setup_logging("info", "text")
    formatter = logging.getLogger().handlers[0].formatter
    assert not isinstance(formatter, JsonFormatter)
    assert formatter is not None  # setup_logging 一定会装好 formatter
    text_fmt = formatter._fmt  # noqa: SLF001
    assert isinstance(text_fmt, str)
    assert "request_id" in text_fmt
    # 两种格式都不该留 uvicorn.access：访问日志只由中间件产出一份
    assert logging.getLogger("uvicorn.access").disabled is True


def test_setup_logging_takes_over_uvicorn(restore_logging):
    """访问日志由中间件统一产出：uvicorn.access 必须关掉，避免一个请求两行。"""
    setup_logging("warning", "json")
    assert logging.getLogger("uvicorn.access").disabled is True
    assert logging.getLogger("uvicorn.error").propagate is True
    assert logging.getLogger().level == logging.WARNING


def test_error_log_counter_counts_error_and_above(restore_logging):
    """`metrics.error_logs` 由 `ErrorLogCounter`（logging.Filter）累加，业务代码零侵入。

    只统计 ERROR 及以上：INFO/WARNING 计入会让一次正常的 4xx 拒绝就触发告警。
    计数器挂在 `metrics` 单例上、不进 Prometheus 文本，属于"日志侧"的粗粒度信号。
    """
    setup_logging("info", "json")
    before = metrics.error_logs
    logger = logging.getLogger("app.counter_probe")
    logger.info("不该计入")
    logger.warning("不该计入")
    logger.error("计入")
    logger.critical("计入")
    assert metrics.error_logs - before == 2


# ===== 中间件：request-id 与访问日志 =====


def test_response_carries_generated_request_id():
    """没有任何入站 ID 时网关自己生成一个并回写响应头——调用方总能拿到可追溯的 ID。"""
    with TestClient(app) as client:
        rid = client.get("/").headers.get("x-request-id")
    assert rid
    assert sanitize_request_id(rid) == rid


def test_valid_inbound_request_id_is_echoed():
    """合法入站 ID 原样透传（对齐调用方自己的链路），非法 ID 换成新生成的。"""
    with TestClient(app) as client:
        first = client.get("/", headers={"X-Request-ID": "upstream-trace-1"})
        second = client.get("/", headers={"X-Request-ID": "bad id\ninject"})
    assert first.headers["x-request-id"] == "upstream-trace-1"
    # 非法入站 ID 不原样回写，避免响应头注入
    assert second.headers["x-request-id"] != "bad id\ninject"
    assert sanitize_request_id(second.headers["x-request-id"]) == second.headers["x-request-id"]


def test_access_log_shares_request_id_with_response(make_fake_client, fake_client_cls, caplog):
    """一次请求的响应头与日志必须能用同一个 ID 关联，否则排障无从下手。"""
    caplog.set_level(logging.INFO)
    client = make_fake_client(fake_client_cls(list_documents={"documents": [], "total": 0}))
    with caplog.at_level(logging.INFO, logger="kb.access"):
        rid = client.get("/api/v1/documents?dataset_id=ds-1").headers["x-request-id"]
    records = [r for r in caplog.records if getattr(r, "evt", None) == "access"]
    assert len(records) == 1
    assert records[0].request_id == rid
    assert records[0].route == "/api/v1/documents"
    assert records[0].status == 200
    assert records[0].duration_ms >= 0


def test_probes_and_metrics_are_not_access_logged(make_fake_client, fake_client_cls, caplog):
    """探活与抓取端点被高频轮询，写访问日志会淹没真实业务流量。"""
    caplog.set_level(logging.INFO)
    client = make_fake_client(fake_client_cls())
    client.get("/health")
    client.get("/metrics")
    assert [r for r in caplog.records if getattr(r, "evt", None) == "access"] == []
    # 不写日志不等于不计数：抓取端点自身仍需被指标看见
    assert ("/metrics", "2xx") in _request_pairs()


def _request_pairs():
    """把指标里的 (route, status 类别) 组合取出来，便于整体比较而不是逐条断言。"""
    return {(item["route"], item["status"]) for item in metrics.snapshot()["requests"]}


def test_server_side_failure_is_logged_as_warning(make_fake_client, fake_client_cls, caplog):
    """5xx 访问日志升为 WARNING：一行日志就能看出这条请求失败了，同时仍保持单条。

    同一请求里异常处理器打的 `upstream_unreachable` 必须共享 request_id，
    排障时才能从访问日志跳到失败原因。
    """
    client = make_fake_client(fake_client_cls(delete_document=httpx.RequestError("connection refused")))
    with caplog.at_level(logging.WARNING):
        response = client.delete("/api/v1/documents/doc-1?dataset_id=ds-1")
    assert response.status_code == 503
    access = [r for r in caplog.records if getattr(r, "evt", None) == "access"]
    assert len(access) == 1
    assert access[0].levelno == logging.WARNING
    assert access[0].status == 503
    # 请求处理链路内部（异常处理器）打的日志必须带上同一个 request_id
    failure = [r for r in caplog.records if getattr(r, "evt", None) == "upstream_unreachable"]
    assert len(failure) == 1
    assert failure[0].request_id == response.headers["x-request-id"]
    # ERROR 级日志计数由 handler 级过滤器累加，可直接用于告警
    assert metrics.error_logs == 1


def test_unknown_paths_collapse_to_single_metric_bucket(make_fake_client, fake_client_cls):
    """扫描器乱试路径不得撑爆指标基数：未匹配路由统一折叠为 unmatched。"""
    client = make_fake_client(fake_client_cls())
    for path in ["/nope/1", "/nope/2", "/api/v1/nothing/here"]:
        assert client.get(path).status_code == 404
    assert _request_pairs() == {("unmatched", "4xx")}


# ===== /metrics =====


def test_metrics_requires_gateway_credentials():
    """/metrics 暴露路由、延迟与队列水位，必须走同一套网关凭据，不能匿名抓取。

    这里故意用裸 `TestClient(app)`（不触发 lifespan）：鉴权在依赖层判定，
    与上游是否连通无关，未启动状态也不该放行。
    """
    anonymous = TestClient(app)
    assert anonymous.get("/metrics").status_code == 401
    assert anonymous.get("/metrics", headers={"Authorization": "Bearer nope"}).status_code == 401


def test_metrics_exposes_prometheus_text(auth_headers):
    """Prometheus 文本格式契约：HELP/TYPE 行齐备，计数与真实请求数一致。

    调用示例：抓取端只要认这三类指标名——
    `kb_http_requests_total{route,status}`、`kb_http_request_duration_seconds_*`、`kb_uptime_seconds`。
    """
    with TestClient(app) as client:
        client.get("/")
        client.get("/")
        client.get("/health")
        response = client.get("/metrics", headers=auth_headers())
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain; version=0.0.4")
    body = response.text
    assert 'kb_http_requests_total{route="/",status="2xx"} 2' in body
    assert "# TYPE kb_http_requests_total counter" in body
    assert "# TYPE kb_http_request_duration_seconds histogram" in body
    assert "kb_uptime_seconds " in body
    counts = {
        line.split(" ")[0].split('le="')[1].rstrip('"}'): int(line.split(" ")[-1])
        for line in body.splitlines()
        if line.startswith("kb_http_request_duration_seconds_bucket")
    }
    # 累积直方图：le 越大计数不减，+Inf 恒等于总请求数
    ordered = [counts[key] for key in ["0.05", "0.1", "0.25", "0.5", "1.0", "+Inf"]]
    assert ordered == sorted(ordered)
    assert counts["+Inf"] == 3


def test_metrics_counts_status_classes_separately(make_fake_client, fake_client_cls):
    """同一路由的成功与失败分别计数：只有 2xx/4xx 分开了，才能算出真实的拒绝率。"""
    client = make_fake_client(fake_client_cls(list_documents={"documents": [], "total": 0}))
    client.get("/api/v1/documents?dataset_id=ds-1")
    client.get("/api/v1/documents")  # 缺 dataset_id -> 4xx
    body = client.get("/metrics").text
    assert 'kb_http_requests_total{route="/api/v1/documents",status="2xx"} 1' in body
    assert 'kb_http_requests_total{route="/api/v1/documents",status="4xx"} 1' in body


def test_metrics_exposes_tagging_watermark(make_fake_client, fake_client_cls, queue_only_compensator):
    """补偿队列水位必须能从指标里读出来：abandoned/dropped 非零即代表有人工补标欠账。

    运维告警建议：`kb_tagging_dropped_total` 增长 = 队列已满被丢弃，
    `kb_tagging_breaker_open 1` = 打标连续失败被熔断，两者都需要人工介入。
    """
    client = make_fake_client(fake_client_cls())
    compensator = queue_only_compensator(client.fake, maxsize=1)
    compensator.submitted = 4
    compensator.succeeded = 2
    compensator.abandoned = 1
    compensator.dropped = 1
    # /metrics 读的是进程级单例（app.state），这里把测试实例挂上去
    setattr(app.state, COMPENSATOR_STATE_KEY, compensator)
    body = client.get("/metrics").text
    assert "kb_tagging_queue_enabled 1" in body
    assert "kb_tagging_submitted_total 4" in body
    assert "kb_tagging_succeeded_total 2" in body
    assert "kb_tagging_abandoned_total 1" in body
    assert "kb_tagging_dropped_total 1" in body
    assert "kb_tagging_pending 0" in body
    assert "kb_tagging_breaker_open 0" in body
    assert "kb_tagging_consecutive_failures 0" in body


def test_metrics_degrades_when_compensator_absent(make_fake_client, fake_client_cls):
    """lifespan 未跑（补偿队列缺失）时指标必须显式暴露 0，而不是静默少一行。

    抓取端按 `queue_enabled == 0` 就能区分"没有欠账"和"根本没在补偿"。
    """
    client = make_fake_client(fake_client_cls())
    setattr(app.state, COMPENSATOR_STATE_KEY, None)
    body = client.get("/metrics").text
    assert "kb_tagging_queue_enabled 0" in body
    assert "kb_tagging_submitted_total" not in body
