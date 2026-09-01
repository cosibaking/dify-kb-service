"""可观测性基础设施：结构化日志、request-id 贯穿、进程内指标。

审计项对应：
- **无结构化日志**：`LOG_FORMAT=json` 时输出单行 JSON，便于容器平台采集与检索；
- **日志无法串联一次请求**：`REQUEST_ID_VAR`（contextvar）保存本次请求 ID，
  由 `RequestContextMiddleware` 在入口写入，日志格式化器自动附加，
  业务代码无需在每条日志里手传 request_id；
- **无指标**：`metrics` 单例记录请求量/耗时/打标补偿水位，由 `/metrics` 以
  Prometheus 文本格式暴露。

刻意不引入 prometheus_client / structlog 等依赖：网关只需最小可用的观测面，
多一个运行时依赖就多一份镜像供应链与版本漂移风险。
"""

import contextvars
import json
import logging
import re
import sys
import time
import uuid
from typing import Any, Dict, Iterable, List, Optional, Tuple

REQUEST_ID_HEADER = "X-Request-ID"
# 入站 ID 白名单字符 + 长度上限：防止调用方用超长/含换行的值污染日志（日志注入）
# 用 fullmatch 而非带 $ 的 match：`$` 在含尾部换行时也会匹配成功
_REQUEST_ID_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")

request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="-")

# 探针与抓取端点高频、无业务价值，不写访问日志，避免淹没真实请求
ACCESS_LOG_SKIP_PATHS = frozenset({"/health", "/ready", "/metrics", "/favicon.ico"})

# LogRecord 的标准属性；结构化日志只额外输出不在此集合内的字段（即 extra=... 传入的业务字段）
_RESERVED_RECORD_KEYS = frozenset(
    {
        "args",
        "asctime",
        "created",
        "exc_info",
        "exc_text",
        "filename",
        "funcName",
        "levelname",
        "levelno",
        "lineno",
        "message",
        "module",
        "msecs",
        "msg",
        "name",
        "pathname",
        "process",
        "processName",
        "relativeCreated",
        "stack_info",
        "taskName",
        "thread",
        "threadName",
    }
)


def new_request_id() -> str:
    return uuid.uuid4().hex


def brief(text: Optional[str], limit: int = 500) -> str:
    """把任意响应体/异常文本压成单行并截断后再写日志。

    text 模式下换行会把一条日志拆成多行、破坏采集；上游 HTML 错误页又可能有几十 KB。
    """
    return " ".join((text or "").split())[:limit]


def sanitize_request_id(raw: Optional[str]) -> Optional[str]:
    """校验入站 request-id；不合法一律丢弃并重新生成。"""
    if not raw:
        return None
    value = raw.strip()
    return value if _REQUEST_ID_RE.fullmatch(value) else None


class RequestIdFilter(logging.Filter):
    """给每条日志补上 request_id，使格式化字符串/JSON 字段都能取到。"""

    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = request_id_var.get()
        return True


class JsonFormatter(logging.Formatter):
    """单行 JSON 日志：`message` 为人类可读文案，其余字段供检索与聚合。"""

    def format(self, record: logging.LogRecord) -> str:
        payload: Dict[str, Any] = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created)) + f".{int(record.msecs):03d}Z",
            "level": record.levelname,
            "logger": record.name,
            "request_id": getattr(record, "request_id", "-"),
            "message": record.getMessage(),
        }
        for key, value in record.__dict__.items():
            if key in _RESERVED_RECORD_KEYS or key.startswith("_"):
                continue
            payload[key] = value
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        if record.stack_info:
            payload["stack"] = self.formatStack(record.stack_info)
        # default=str 兜底：日志字段里出现 datetime/枚举等类型时绝不因序列化失败而丢日志
        return json.dumps(payload, ensure_ascii=False, default=str)


def setup_logging(log_level: str, log_format: str) -> logging.Logger:
    """配置根日志，并接管 uvicorn 的日志，保证全局只有一种格式。

    由 `app.main` 导入时调用（uvicorn 已先完成自身日志配置，此处覆盖）。
    """
    level = getattr(logging, str(log_level).upper(), logging.INFO)
    handler = logging.StreamHandler(sys.stdout)
    handler.addFilter(RequestIdFilter())
    handler.addFilter(ErrorLogCounter())
    if log_format == "json":
        handler.setFormatter(JsonFormatter())
    else:
        handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s rid=%(request_id)s: %(message)s"))
    root = logging.getLogger()
    # force=True：清掉 basicConfig/uvicorn 已装的 handler，避免同一条日志输出两遍
    logging.basicConfig(level=level, handlers=[handler], force=True)
    root.setLevel(level)

    _reconfigure_uvicorn_loggers(level)
    return root


def _reconfigure_uvicorn_loggers(level: int) -> None:
    """让 uvicorn 的日志走同一 handler/格式。

    访问日志由 `RequestContextMiddleware` 统一产出（含 request_id 与耗时），
    因此不论 text/json 都关掉 uvicorn.access，避免一个请求两行。
    """
    for name in ("uvicorn", "uvicorn.error"):
        uvicorn_logger = logging.getLogger(name)
        uvicorn_logger.handlers.clear()
        uvicorn_logger.propagate = True
        uvicorn_logger.setLevel(level)
    access = logging.getLogger("uvicorn.access")
    access.handlers.clear()
    access.disabled = True


# ===== 指标注册表 =====


class Metrics:
    """进程内计数器/直方图，单事件循环内累加，无需加锁。"""

    # 覆盖"快查询"到"大文件上传+embedding"的量级；桶数固定，内存与基数可控
    BUCKETS: Tuple[float, ...] = (0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0)

    def __init__(self) -> None:
        self.started_at = time.time()
        self._requests: Dict[Tuple[str, str], int] = {}
        self._duration_count = 0
        self._duration_sum = 0.0
        self._buckets = [0] * len(self.BUCKETS)
        # 网关自身异常（含未捕获）单独记，便于和 4xx（多为调用方问题）区分
        self.error_logs = 0

    def observe_request(self, route: str, status: int, duration_seconds: float) -> None:
        self._requests[(route, _status_class(status))] = self._requests.get((route, _status_class(status)), 0) + 1
        self._duration_count += 1
        self._duration_sum += duration_seconds
        # 只记落进的精确桶；累积（le 越大含越多）在渲染时求前缀和，避免两处都做累加
        for index, boundary in enumerate(self.BUCKETS):
            if duration_seconds <= boundary:
                self._buckets[index] += 1
                break

    def inc_error_logs(self) -> None:
        self.error_logs += 1

    def reset(self) -> None:
        """测试用：回到干净状态，避免用例间计数串味。"""
        self.started_at = time.time()
        self._requests.clear()
        self._duration_count = 0
        self._duration_sum = 0.0
        self._buckets = [0] * len(self.BUCKETS)
        self.error_logs = 0

    def snapshot(self) -> Dict[str, Any]:
        """供 /metrics 与（未来的）诊断接口使用的原始视图。"""
        return {
            "uptime_seconds": round(time.time() - self.started_at, 3),
            "requests": [
                {"route": route, "status": status, "count": count}
                for (route, status), count in sorted(self._requests.items())
            ],
            "duration_count": self._duration_count,
            "duration_sum": round(self._duration_sum, 6),
            "buckets": {str(b): c for b, c in zip(self.BUCKETS, self._buckets)},
        }

    def render_prometheus(self, gauges: Iterable[Tuple[str, str, str, float]]) -> str:
        """输出 Prometheus 文本格式（0.0.4）。

        gauges：由调用方（main）注入的进程级状态指标，形如
        (指标名, 帮助文本, 类型, 取值)，用于暴露补偿队列水位等实时量。
        """
        lines: List[str] = [
            "# HELP kb_uptime_seconds 网关进程启动至今的秒数",
            "# TYPE kb_uptime_seconds gauge",
            f"kb_uptime_seconds {time.time() - self.started_at:.3f}",
            "# HELP kb_http_requests_total HTTP 请求数（按路由模板与状态类别）",
            "# TYPE kb_http_requests_total counter",
        ]
        if not self._requests:
            lines.append('kb_http_requests_total{route="none",status="none"} 0')
        for (route, status), count in sorted(self._requests.items()):
            lines.append(f'kb_http_requests_total{{route="{route}",status="{status}"}} {count}')
        lines.extend(
            [
                "# HELP kb_http_request_duration_seconds 请求处理耗时分布",
                "# TYPE kb_http_request_duration_seconds histogram",
            ]
        )
        cumulative = 0
        for boundary, delta in zip(self.BUCKETS, self._buckets):
            cumulative += delta
            lines.append(f'kb_http_request_duration_seconds_bucket{{le="{boundary}"}} {cumulative}')
        lines.append(f'kb_http_request_duration_seconds_bucket{{le="+Inf"}} {self._duration_count}')
        lines.append(f"kb_http_request_duration_seconds_sum {self._duration_sum:.6f}")
        lines.append(f"kb_http_request_duration_seconds_count {self._duration_count}")
        for name, help_text, typ, value in gauges:
            lines.append(f"# HELP {name} {help_text}")
            lines.append(f"# TYPE {name} {typ}")
            lines.append(f"{name} {value}")
        return "\n".join(lines) + "\n"


def _status_class(status: int) -> str:
    if status >= 500:
        return "5xx"
    if status >= 400:
        return "4xx"
    if status >= 300:
        return "3xx"
    if status >= 200:
        return "2xx"
    return "1xx"


metrics = Metrics()


class ErrorLogCounter(logging.Filter):
    """统计 ERROR 及以上级别日志条数，作为告警用的粗粒度信号。"""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno >= logging.ERROR:
            metrics.inc_error_logs()
        return True


# ===== request-id / 访问日志中间件（纯 ASGI）=====


class RequestContextMiddleware:
    """为每个请求分配/透传 request-id，并产出访问日志与 HTTP 指标。

    用纯 ASGI 而非 `BaseHTTPMiddleware`：后者会在 `call_next` 之后再回到本层，
    上下文与流式响应都更容易出岔子，且多一次队列中转。
    """

    def __init__(self, app: Any, *, routes: Optional[List[Any]] = None) -> None:
        self.app = app
        self._routes = routes or []
        self._patterns: List[Tuple[Any, str]] = []
        self.logger = logging.getLogger("kb.access")

    def _route_template(self, path: str) -> str:
        """把请求路径归一为路由模板（如 /api/v1/documents/{document_id}）。

        未匹配的路径统一折叠为 "unmatched"：指标基数只取决于路由表大小，
        不会因为扫描器乱试路径而爆炸。
        """
        if not self._patterns:
            self._patterns = [
                (route.path_regex, route.path_format)
                for route in self._routes
                if getattr(route, "path_regex", None) is not None and getattr(route, "path_format", None)
            ]
        for regex, template in self._patterns:
            if regex.match(path):
                return template
        return "unmatched"

    async def __call__(self, scope: Dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        inbound = _header_value(scope, REQUEST_ID_HEADER.lower())
        rid = sanitize_request_id(inbound) or new_request_id()
        token = request_id_var.set(rid)
        scope.setdefault("state", {})["request_id"] = rid
        started = time.perf_counter()
        captured: Dict[str, int] = {}

        async def send_wrapped(message: Dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                captured["status"] = int(message["status"])
                headers = list(message.get("headers") or [])
                headers.append((REQUEST_ID_HEADER.lower().encode("latin-1"), rid.encode("latin-1")))
                message = {**message, "headers": headers}
            await send(message)

        try:
            await self.app(scope, receive, send_wrapped)
        finally:
            duration = time.perf_counter() - started
            # 未捕获异常由外层 ServerErrorMiddleware 转成 500，且直接用原始 send，
            # 因此这一路径拿不到响应头，状态按 500 记
            status = captured.get("status", 500)
            path = scope.get("path", "")
            route = self._route_template(path)
            metrics.observe_request(route, status, duration)
            if path not in ACCESS_LOG_SKIP_PATHS:
                self.logger.log(
                    logging.WARNING if status >= 500 else logging.INFO,
                    "%s %s -> %s in %.1fms",
                    scope.get("method", "-"),
                    path,
                    status,
                    duration * 1000,
                    extra={
                        "evt": "access",
                        "method": scope.get("method", "-"),
                        "path": path,
                        "route": route,
                        "status": status,
                        "duration_ms": round(duration * 1000, 1),
                        "client": _client_host(scope),
                    },
                )
            request_id_var.reset(token)


def _header_value(scope: Dict[str, Any], name: str) -> Optional[str]:
    for key, value in scope.get("headers") or []:
        if key.decode("latin-1").lower() == name:
            return value.decode("latin-1")
    return None


def _client_host(scope: Dict[str, Any]) -> str:
    client = scope.get("client")
    return client[0] if client else "-"
