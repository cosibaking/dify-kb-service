#!/usr/bin/env python3
"""dify-kb-service 跨平台部署/运维脚本（Linux / macOS / Windows 通用）。

设计约束：
- 只用 Python 3.9+ 标准库，**不要求先装项目依赖**（在干净机器上也能跑预检与初始化）。
- 只做"能被机器判定"的自动化：环境预检、密钥生成与写入、.env 初始化、venv/依赖、
  构建/启停、探针等待、冒烟测试、权限字段初始化与存量回填、Dify/Ollama 连通性核查。
- 涉及账号、模型凭据、生产域名的操作一律只打印指引，不代替人点击（避免误伤现网）。

用法（三选一，参数完全一致）：
    ./scripts/kb.sh <command> [options]          # Linux / macOS / Git Bash
    scripts\\kb.ps1 <command> [options]           # Windows PowerShell
    python scripts/kb.py <command> [options]      # 任意平台

`--help` 与 `kb.py help` 会列出全部子命令。
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import NoReturn

ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = ROOT / ".env"
ENV_EXAMPLE = ROOT / ".env.example"
COMPOSE_FILE = ROOT / "docker-compose.yml"
MIN_PYTHON = (3, 9)
# 一套够用的默认模型：对话 + 向量 + 重排（与文档中 Dify 侧推荐保持一致）
RECOMMENDED_MODELS = ("qwen3:4b", "bge-m3", "bge-reranker-v2-m3")

_USE_COLOR = sys.stdout.isatty() and os.environ.get("NO_COLOR") is None
_RESULTS: list[tuple[str, str]] = []


# ===== 输出 =====


def _c(code: str, text: str) -> str:
    return f"\033[{code}m{text}\033[0m" if _USE_COLOR else text


def info(msg: str) -> None:
    print(f"  {msg}")


def step(msg: str) -> None:
    print(_c("1;36", f"\n==> {msg}"))


def good(msg: str) -> None:
    print(_c("32", f"  [ OK ] {msg}"))


def bad(msg: str) -> None:
    print(_c("31", f"  [FAIL] {msg}"))


def warn(msg: str) -> None:
    print(_c("33", f"  [WARN] {msg}"))


def die(msg: str, code: int = 1) -> NoReturn:
    bad(msg)
    sys.exit(code)


def record(level: str, name: str, detail: str = "") -> None:
    _RESULTS.append((level, f"{name}: {detail}" if detail else name))
    text = name + (f" — {detail}" if detail else "")
    {"ok": good, "warn": warn, "fail": bad}.get(level, info)(text)


def _configure_stdio() -> None:
    """Windows 控制台可能不是 UTF-8：允许降级输出，避免脚本自己先崩。"""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        with contextlib.suppress(ValueError, OSError):
            reconfigure(errors="replace")


# ===== .env 读写 =====


def parse_env(path: Path) -> dict[str, str]:
    """极简 dotenv 解析：忽略注释/空行，支持 export 前缀与成对引号。"""
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        raw = line.strip()
        if not raw or raw.startswith("#") or "=" not in raw:
            continue
        if raw.startswith("export "):
            raw = raw[len("export ") :].strip()
        key, _, val = raw.partition("=")
        key = key.strip()
        val = val.split(" #", 1)[0].strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        if key:
            values[key] = val
    return values


def set_env_values(path: Path, updates: dict[str, str]) -> None:
    """就地更新 .env 的若干键：保留原有注释、顺序与未涉及的键。"""
    if not updates:
        return
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines() if path.exists() else []
    remaining = dict(updates)
    out: list[str] = []
    for line in lines:
        stripped = line.strip()
        hit = ""
        if stripped and not stripped.startswith("#") and "=" in stripped:
            hit = stripped.partition("=")[0].strip()
            if hit.startswith("export "):
                hit = hit[len("export ") :].strip()
        if hit in remaining:
            out.append(f"{hit}={remaining.pop(hit)}")
        else:
            out.append(line)
    if remaining:
        if out and out[-1] != "":
            out.append("")
        out.append("# —— 由 scripts/kb.py 追加 ——")
        out.extend(f"{k}={v}" for k, v in remaining.items())
    path.write_text("\n".join(out) + "\n", encoding="utf-8", newline="\n")


def load_env(args: argparse.Namespace) -> dict[str, str]:
    return parse_env(Path(args.env_file))


def gateway_url(args: argparse.Namespace, env: dict[str, str]) -> str:
    """网关基址：--base-url > KB_BASE_URL > .env 的 PORT 拼出的回环地址。"""
    base = args.base_url or os.environ.get("KB_BASE_URL")
    if not base:
        port = env.get("PORT") or "8000"
        base = f"http://127.0.0.1:{port}"
    return base.rstrip("/")


def client_key(args: argparse.Namespace, env: dict[str, str]) -> str:
    """冒烟/权限命令使用的网关凭据：--key > KB_API_KEY > .env 里 GATEWAY_API_KEYS 的第一个。"""
    key = args.key or os.environ.get("KB_API_KEY") or ""
    if key:
        return key.strip()
    raw = env.get("GATEWAY_API_KEYS", "")
    for item in raw.split(","):
        if item.strip():
            return item.strip()
    return ""


def auth_headers(args: argparse.Namespace, env: dict[str, str]) -> dict[str, str]:
    key = client_key(args, env)
    headers = {"Accept": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    return headers


def mask(value: str) -> str:
    if not value:
        return "（空）"
    return f"已配置（{len(value)} 字符）"


# ===== 进程与网络 =====


def run(
    cmd: list[str],
    *,
    capture: bool = False,
    cwd: Path | None = None,
    check: bool = False,
) -> subprocess.CompletedProcess[str]:
    printable = " ".join(str(c) for c in cmd)
    if not capture:
        info(f"$ {printable}")
    return subprocess.run(
        [str(c) for c in cmd],
        capture_output=capture,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=str(cwd or ROOT),
        check=check,
    )


def which(tool: str) -> str:
    return shutil.which(tool) or ""


def compose_command() -> list[str]:
    """优先 Docker Compose v2（docker compose），回退 v1（docker-compose）。"""
    if which("docker") and run(["docker", "compose", "version"], capture=True).returncode == 0:
        return ["docker", "compose"]
    if which("docker-compose"):
        return ["docker-compose"]
    return []


def _maybe_json(text: str):
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return text


def http_call(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    json_body=None,
    timeout: float = 10.0,
) -> tuple[int, object]:
    """返回 (HTTP 状态码, 响应体)。连接失败时状态码为 0，响应体为错误说明字符串。"""
    data = None
    hdrs = dict(headers or {})
    if json_body is not None:
        data = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json; charset=utf-8")
    request = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            return resp.status, _maybe_json(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        return exc.code, _maybe_json(exc.read().decode("utf-8", "replace"))
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return 0, f"连接失败：{getattr(exc, 'reason', exc)}"


def port_open(host: str, port: int, timeout: float = 0.6) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def detail_of(payload) -> str:
    if isinstance(payload, dict):
        return str(payload.get("detail") or payload.get("message") or json.dumps(payload, ensure_ascii=False))
    return str(payload)


def split_host_port(url: str) -> tuple[str, int]:
    parsed = urllib.parse.urlsplit(url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    return host, port


def in_container() -> bool:
    """粗判当前进程是否运行在容器里（Linux/容器内最常见的是 /.dockerenv）。"""
    if Path("/.dockerenv").exists():
        return True
    try:
        cgroup = Path("/proc/1/cgroup").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return "docker" in cgroup or "kubepods" in cgroup or "containerd" in cgroup


# ===== 子命令：预检 =====


def cmd_check(args: argparse.Namespace) -> int:
    env = load_env(args)
    step("环境预检")

    if sys.version_info < MIN_PYTHON:
        record("fail", "Python 版本", f"{sys.version.split()[0]} < {'.'.join(map(str, MIN_PYTHON))}")
    else:
        record("ok", "Python 版本", sys.version.split()[0])

    for tool, why in (("docker", "容器部署"), ("git", "拉取 Dify 源码")):
        path = which(tool)
        record("ok" if path else "warn", f"{tool} 可用", path or f"未找到（{why}会需要它）")

    compose = compose_command()
    if compose:
        probe = run([*compose, "version"], capture=True)
        first = (probe.stdout or probe.stderr or "").strip().splitlines()
        record("ok", "Docker Compose", first[0] if first else "可用")
    else:
        record("fail", "Docker Compose", "既无 `docker compose` 也无 `docker-compose`")

    if which("docker"):
        daemon = run(["docker", "info", "--format", "{{.ServerVersion}}"], capture=True)
        if daemon.returncode == 0:
            record("ok", "Docker daemon", f"server {daemon.stdout.strip()}")
        else:
            record("warn", "Docker daemon", "未运行或当前用户无权限（需要 docker 部署时先启动它）")

    if not ENV_FILE.exists() and not Path(args.env_file).exists():
        record("warn", ".env", f"缺失（{args.env_file}）；运行 `kb.py init` 生成")
    else:
        record("ok", ".env", str(args.env_file))
        required = {"DIFY_BASE_URL": env.get("DIFY_BASE_URL"), "DIFY_DATASET_API_KEY": env.get("DIFY_DATASET_API_KEY")}
        for key, value in required.items():
            record("ok" if value else "fail", key, mask(value or ""))
        auth_on = (env.get("AUTH_ENABLED") or "true").strip().lower() != "false"
        creds = (env.get("GATEWAY_API_KEYS") or "").strip() or (env.get("JWT_SECRET") or "").strip()
        if auth_on:
            record(
                "ok" if creds else "fail",
                "网关凭据",
                mask(creds) if creds else "AUTH_ENABLED=true 但无任何凭据 → 启动会被拒绝",
            )
        else:
            record("warn", "网关鉴权", "AUTH_ENABLED=false，仅限本地开发")

        for name in ("PERMISSION_FIELD_LEVEL", "PERMISSION_FIELD_SCOPE", "PERMISSION_FIELD_USERS"):
            if not env.get(name):
                record("warn", name, "未设置（将用进程内置默认值）")
        fields = {
            env.get("PERMISSION_FIELD_LEVEL"),
            env.get("PERMISSION_FIELD_SCOPE"),
            env.get("PERMISSION_FIELD_USERS"),
        }
        if len(fields) != 3:
            record("fail", "权限字段名互不相同", "三字段存在重复或为空")
        else:
            record("ok", "权限字段名互不相同", ",".join(sorted(str(f) for f in fields)))

    for name in ("MAX_UPLOAD_BYTES", "MAX_TEXT_UPLOAD_BYTES", "PORT", "RATE_LIMIT_PER_MINUTE"):
        raw = env.get(name, "")
        if raw and not raw.isdigit():
            record("fail", name, f"必须是整数，当前 {raw!r}")

    base = gateway_url(args, env)
    status, payload = http_call(f"{base}/health", timeout=args.timeout)
    if status == 200:
        version = payload.get("version") if isinstance(payload, dict) else "?"
        record("ok", "网关 /health", f"{base} → v{version}")
        status, ready = http_call(f"{base}/ready", timeout=args.timeout)
        if status == 200:
            record("ok", "网关 /ready", "Dify 连通")
        else:
            record("warn", "网关 /ready", f"HTTP {status} — {detail_of(ready)}")
        key = client_key(args, env)
        status, _ = http_call(f"{base}/api/v1/datasets", headers=auth_headers(args, env), timeout=args.timeout)
        if status == 401 or status == 200:
            record("ok", "鉴权行为", f"无/有凭据探测返回 {status}（401 表示鉴权已生效）" if not key else "带凭据可访问")
        elif status == 0:
            record("warn", "鉴权行为", f"网关不可达：{base}")
        else:
            record("warn", "鉴权行为", f"意外状态码 {status}")
    else:
        record("warn", "网关", f"{base} 未响应（{detail_of(payload)}）；未启动属正常，用 `kb.py up` 或 `kb.py dev`")

    dify_base = env.get("DIFY_BASE_URL", "")
    if dify_base:
        host, port = split_host_port(dify_base)
        hint = ""
        if "host.docker.internal" in host and not in_container():
            hint = "（宿主机上跑 check 时该域名通常解析不到；它是给跑在容器里的网关用的，本地直连请填 http://localhost/v1）"
        if not port_open(host, port, timeout=args.timeout):
            record("warn", "Dify 端口", f"{dify_base} → {host}:{port} 不可达{hint}")
        else:
            status, payload = http_call(
                f"{dify_base.rstrip('/')}/datasets?page=1&limit=1",
                headers={"Authorization": f"Bearer {env.get('DIFY_DATASET_API_KEY', '')}"},
                timeout=args.timeout,
            )
            if status == 200:
                record("ok", "Dify 知识库 API", f"{dify_base} 可用（dataset key 有效）")
            elif status in (401, 403):
                record("fail", "Dify 知识库 API", f"HTTP {status} — DIFY_DATASET_API_KEY 被拒")
            else:
                record("warn", "Dify 知识库 API", f"HTTP {status} — {detail_of(payload)}")

    ollama = args.ollama_url or os.environ.get("OLLAMA_HOST") or "http://127.0.0.1:11434"
    ollama = ollama if "://" in ollama else f"http://{ollama}"
    status, payload = http_call(f"{ollama.rstrip('/')}/api/tags", timeout=args.timeout)
    if status == 200 and isinstance(payload, dict):
        models = [str(m.get("name")) for m in payload.get("models", [])]
        record("ok", "Ollama", f"{ollama} → {len(models)} 个模型：{', '.join(models[:6]) or '（无）'}")
    else:
        record("warn", "Ollama", f"{ollama} 不可达（未装或地址不同；用 `kb.py ollama` 查看指引）")

    if args.json:
        print(json.dumps([{"level": lv, "msg": msg} for lv, msg in _RESULTS], ensure_ascii=False, indent=2))
    fails = [msg for lv, msg in _RESULTS if lv == "fail"]
    print()
    if fails:
        die(f"预检未通过（{len(fails)} 项失败）：{'；'.join(fails)}")
    print(_c("32", "预检通过（警告项不阻塞启动，但请按上文处理）"))
    return 0


# ===== 子命令：凭据与 .env =====


def gen_secret(length_bits: int = 256) -> str:
    return secrets.token_urlsafe(max(32, length_bits // 8))


def cmd_key(args: argparse.Namespace) -> int:
    step("生成随机凭据")
    keys = [gen_secret() for _ in range(args.count)]
    for k in keys:
        print(k)
    if args.write_env:
        if not ENV_FILE.exists():
            die(".env 不存在，请先 `kb.py init`")
        set_env_values(ENV_FILE, {args.write_env: ",".join(keys) if args.write_env == "GATEWAY_API_KEYS" else keys[0]})
        good(f"已写入 {ENV_FILE.name} 的 {args.write_env}")
        info("轮换旧凭据时把旧值追加在后面（逗号分隔），确认切换完成后再移除。")
    return 0


def cmd_init(args: argparse.Namespace) -> int:
    step("初始化 .env")
    target = Path(args.env_file)
    if target.exists() and not args.force:
        warn(f"{target.name} 已存在，跳过创建（--force 可覆盖重来，仅做键补齐）")
    else:
        if not ENV_EXAMPLE.exists():
            die(f"缺少模板 {ENV_EXAMPLE.name}")
        if target.exists() and args.force:
            backup = target.with_suffix(".env.bak")
            shutil.copyfile(target, backup)
            info(f"已备份原文件到 {backup.name}")
        target.write_text(ENV_EXAMPLE.read_text(encoding="utf-8"), encoding="utf-8", newline="\n")
        good(f"已从 {ENV_EXAMPLE.name} 创建 {target.name}")

    env = parse_env(target)
    updates: dict[str, str] = {}
    if args.dify_url:
        updates["DIFY_BASE_URL"] = args.dify_url
    if args.dataset:
        updates["DEFAULT_DATASET_ID"] = args.dataset
    if args.workflow_app_id:
        updates["DEFAULT_WORKFLOW_APP_ID"] = args.workflow_app_id
    updates["AUTH_ENABLED"] = "true" if args.auth_enabled else "false"
    updates["AUTH_MODE"] = args.auth_mode
    if args.permission_enabled is not None:
        updates["PERMISSION_ENABLED"] = "true" if args.permission_enabled else "false"

    env_now = {**env, **updates}
    if env_now.get("AUTH_ENABLED") == "true":
        if env_now.get("AUTH_MODE") == "jwt":
            if not env_now.get("JWT_SECRET") and not env_now.get("JWT_PUBLIC_KEY"):
                updates["JWT_SECRET"] = gen_secret()
                info("已生成 JWT_SECRET（HS256，≥32 字节）")
        elif not env_now.get("GATEWAY_API_KEYS", "").strip():
            updates["GATEWAY_API_KEYS"] = gen_secret()
            info("已生成 GATEWAY_API_KEYS（32 字节随机串，等价 256 bit）")
    set_env_values(target, updates)
    good(f"{target.name} 就绪")

    print()
    step("还需要人工填的值")
    env_now = {**env, **updates}
    for key, hint in (
        ("DIFY_DATASET_API_KEY", "Dify 控制台 → 知识库 → API 访问（前缀 dataset-）"),
        ("DIFY_APP_API_KEY", "使用工作流检索时必填：Dify 应用 → 访问 API（前缀 app-）"),
        ("DEFAULT_DATASET_ID", "可选；调用方不传 dataset_id 时使用"),
    ):
        mark = "已配置" if env_now.get(key) else "待填写"
        info(f"{key:<24} [{mark}]  {hint}")
    if env_now.get("AUTH_ENABLED") == "true" and env_now.get("AUTH_MODE") == "api_key":
        info("调用方需要拿到 GATEWAY_API_KEYS 里的一个值（这不是 Dify 的 Key，别下发给前端）")
    info("下一步：`kb.py check` 复核，再 `kb.py up` 或 `kb.py dev` 启动")
    return 0


# ===== 子命令：本地运行 =====


def venv_python(venv_dir: Path) -> Path:
    return venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def cmd_venv(args: argparse.Namespace) -> int:
    step("准备本地虚拟环境")
    venv_dir = Path(args.venv)
    if not venv_dir.exists():
        run([sys.executable, "-m", "venv", str(venv_dir)])
        good(f"已创建 {venv_dir}")
    else:
        info(f"{venv_dir} 已存在，跳过创建")
    py = venv_python(venv_dir)
    if not py.exists():
        die(f"虚拟环境解释器缺失：{py}")
    req = "requirements-dev.txt" if args.dev else "requirements.txt"
    run([str(py), "-m", "pip", "install", "--upgrade", "pip"])
    run([str(py), "-m", "pip", "install", "-r", str(ROOT / req)])
    good(f"依赖安装完成（{req}）")
    if os.name == "nt":
        info(f"激活：{venv_dir}\\Scripts\\Activate.ps1")
    else:
        info(f"激活：source {venv_dir}/bin/activate")
    return 0


def cmd_dev(args: argparse.Namespace) -> int:
    step("本地启动（uvicorn）")
    py = venv_python(Path(args.venv)) if Path(args.venv).exists() else Path(sys.executable)
    cmd = [str(py), "-m", "uvicorn", "app.main:app", "--host", args.host, "--port", str(args.port)]
    if args.reload:
        cmd.append("--reload")
    if not _module_importable(py, "uvicorn"):
        die("未安装依赖，请先 `kb.py venv --dev`")
    return run(cmd).returncode


def _module_importable(py: Path, module: str) -> bool:
    return run([str(py), "-c", f"import {module}"], capture=True).returncode == 0


def cmd_test(args: argparse.Namespace) -> int:
    step("本地质量闸门（与 CI 一致）")
    py = venv_python(Path(args.venv)) if Path(args.venv).exists() else Path(sys.executable)
    gates = [
        ("ruff check .", "Ruff lint"),
        ("ruff format --check .", "Ruff format"),
        ("mypy", "Mypy"),
        ("pytest -q", "Pytest"),
    ]
    failed = []
    for command, label in gates:
        rc = run([str(py), "-m", *command.split()]).returncode
        (good if rc == 0 else bad)(f"{label} → {'通过' if rc == 0 else '失败'}")
        if rc != 0:
            failed.append(label)
    return 1 if failed else 0


# ===== 子命令：容器 =====


def compose_run(args: argparse.Namespace, sub: list[str]) -> int:
    compose = compose_command()
    if not compose:
        die("未找到 Docker Compose（v2 的 `docker compose` 或 v1 的 `docker-compose`）")
    cmd = [*compose, "--project-directory", str(ROOT), "-f", str(COMPOSE_FILE)]
    # --env-file 属于 compose 的全局参数，必须排在子命令之前；不传时 compose 只会读项目目录的 .env，
    # 那样 --env-file .env.dev 就只作用于脚本自身、对容器无效了。
    env_file = Path(args.env_file)
    if env_file != ENV_FILE:
        cmd += ["--env-file", str(env_file.resolve())]
    cmd += sub
    rc = run(cmd).returncode
    if rc != 0:
        bad(f"命令失败（exit={rc}）：{' '.join(sub)}")
    return rc


def cmd_build(args: argparse.Namespace) -> int:
    step("构建镜像")
    extra: list[str] = []
    if args.no_cache:
        extra.append("--no-cache")
    if args.pypi_official:
        extra += ["--build-arg", "PIP_INDEX_URL=https://pypi.org/simple"]
    return compose_run(args, ["build", *extra])


def cmd_up(args: argparse.Namespace) -> int:
    step("启动容器")
    sub = ["up", "-d", "--remove-orphans"]
    if args.build:
        # compose 的 up --build 不支持 --no-cache / --build-arg，需要这两个参数时先单独构建一次。
        if args.no_cache or args.pypi_official:
            rc = cmd_build(args)
            if rc:
                return rc
        else:
            sub.append("--build")
    rc = compose_run(args, sub)
    if rc == 0 and args.wait:
        rc = cmd_wait(args)
    return rc


def cmd_down(args: argparse.Namespace) -> int:
    return compose_run(args, ["down"] + (["--volumes"] if args.volumes else []))


def cmd_logs(args: argparse.Namespace) -> int:
    sub = ["logs", "--tail", str(args.tail)]
    if args.follow:
        sub.append("-f")
    return compose_run(args, sub)


def cmd_ps(args: argparse.Namespace) -> int:
    return compose_run(args, ["ps", "--all"])


def cmd_restart(args: argparse.Namespace) -> int:
    step("重启容器")
    rc = compose_run(args, ["restart"])
    return rc if rc != 0 else cmd_wait(args)


def cmd_wait(args: argparse.Namespace) -> int:
    step("等待就绪")
    env = load_env(args)
    base = gateway_url(args, env)
    deadline = time.monotonic() + args.timeout
    last = ""
    while time.monotonic() < deadline:
        status, payload = http_call(f"{base}/health", timeout=3.0)
        if status == 200:
            version = payload.get("version") if isinstance(payload, dict) else "?"
            good(f"/health 200（v{version}）")
            status, ready = http_call(f"{base}/ready", timeout=5.0)
            if status == 200:
                good("/ready 200 — 上游 Dify 可用")
                return 0
            warn(f"/ready HTTP {status} — {detail_of(ready)}（进程健康，可继续排查 Dify 连通性）")
            return 3
        last = detail_of(payload)
        time.sleep(args.interval)
    die(f"等待 /health 超时（{args.timeout}s，最后一次：{last}）")


# ===== 子命令：冒烟与权限 =====


def cmd_smoke(args: argparse.Namespace) -> int:
    step("端到端冒烟")
    env = load_env(args)
    base = gateway_url(args, env)
    headers = auth_headers(args, env)
    if not headers.get("Authorization"):
        warn("未找到网关凭据（--key / KB_API_KEY / .env 的 GATEWAY_API_KEYS），鉴权相关检查会失败")
    failures = 0

    status, payload = http_call(f"{base}/health", timeout=args.timeout)
    ok = status == 200
    (good if ok else bad)(f"GET /health → {status} {payload if ok else detail_of(payload)}")
    failures += 0 if ok else 1

    status, payload = http_call(f"{base}/ready", timeout=args.timeout)
    ok = status == 200
    (good if ok else bad)(f"GET /ready → {status} {'' if ok else detail_of(payload)}")
    failures += 0 if ok else 1

    if (env.get("AUTH_ENABLED") or "true").strip().lower() != "false":
        status, _ = http_call(f"{base}/api/v1/datasets")
        ok = status == 401
        (good if ok else bad)(f"无凭据访问业务接口 → {status}（期望 401）")
        failures += 0 if ok else 1

    status, payload = http_call(f"{base}/api/v1/datasets?page=1&limit=1", headers=headers, timeout=args.timeout)
    ok = status == 200
    (good if ok else bad)(f"GET /api/v1/datasets → {status} {'' if ok else detail_of(payload)}")
    if ok and isinstance(payload, dict):
        info(f"知识库总数 total={payload.get('total')}")
    failures += 0 if ok else 1

    if args.write:
        failures += _smoke_write_roundtrip(args, env, base, headers)
    elif args.query:
        failures += _smoke_query(args, env, base, headers, args.query)

    print()
    if failures:
        die(f"冒烟未通过：{failures} 项失败")
    print(_c("32", "冒烟通过"))
    return 0


def _perm_body(args: argparse.Namespace) -> dict:
    body = {}
    if args.level is not None:
        body["level"] = args.level
    if args.scope:
        body["scope"] = args.scope
    if args.users:
        body["users"] = [u.strip() for u in args.users.split(",") if u.strip()]
    return body


def _smoke_write_roundtrip(args: argparse.Namespace, env: dict[str, str], base: str, headers: dict[str, str]) -> int:
    """写入 → 轮询索引 → 检索 → 删档。注意：会真实产生一次 embedding 调用。"""
    tag = f"kb-smoke-{int(time.time())}"
    text = f"{tag}\n本文由 scripts/kb.py smoke --write 自动生成，用于验证上传、索引与召回链路。\n口令：{tag}\n"
    body = {"name": f"{tag}.txt", "text": text, "dataset_id": args.dataset or env.get("DEFAULT_DATASET_ID", "")}
    if args.level is not None:
        body["permissions"] = {k: v for k, v in _perm_body(args).items() if v is not None}
    status, payload = http_call(
        f"{base}/api/v1/documents/upload-text", method="POST", headers=headers, json_body=body, timeout=60
    )
    if status != 200 or not isinstance(payload, dict):
        bad(f"POST /documents/upload-text → {status} {detail_of(payload)}")
        return 1
    document_id, batch = payload.get("document_id"), payload.get("batch")
    good(f"上传成功 document_id={document_id} batch={batch} tagging={payload.get('permissions_tagged')}")
    dataset_id = payload.get("dataset_id") or body["dataset_id"]

    deadline = time.monotonic() + args.index_timeout
    status_name = "unknown"
    while time.monotonic() < deadline:
        status, payload = http_call(
            f"{base}/api/v1/documents/{batch}/status?dataset_id={urllib.parse.quote(str(dataset_id))}",
            headers=headers,
            timeout=args.timeout,
        )
        if status == 200 and isinstance(payload, dict):
            data = payload.get("data")
            items = data if isinstance(data, list) else [payload]
            st = next((str(i.get("indexing_status")) for i in items if isinstance(i, dict)), "")
            status_name = st or status_name
            if st in ("completed", "error", "paused"):
                break
        time.sleep(args.interval)
    info(f"索引状态：{status_name}")
    failures = 0 if status_name == "completed" else 1

    failures += _smoke_query(args, env, base, headers, tag, dataset_id)

    if not args.keep:
        status, payload = http_call(
            f"{base}/api/v1/documents/{document_id}?dataset_id={urllib.parse.quote(str(dataset_id))}",
            method="DELETE",
            headers=headers,
            timeout=args.timeout,
        )
        (good if status in (200, 204) else bad)(
            f"DELETE /documents/{document_id} → {status} {'' if status in (200, 204) else detail_of(payload)}"
        )
        failures += 0 if status in (200, 204) else 1
    else:
        warn(f"--keep：未删除测试文档 {document_id}，请自行清理")
    return failures


def _smoke_query(
    args, env: dict[str, str], base: str, headers: dict[str, str], query: str, dataset_id: str = ""
) -> int:
    body = {
        "query": query,
        "dataset_id": dataset_id or args.dataset or env.get("DEFAULT_DATASET_ID", ""),
        "top_k": args.top_k,
        "use_workflow": args.workflow,
    }
    if env.get("AUTH_MODE", "api_key").lower() == "api_key" and args.user:
        scopes = [s.strip() for s in (args.scopes or "").split(",") if s.strip()]
        headers = {
            **headers,
            env.get("HEADER_END_USER_ID", "X-End-User-Id"): args.user,
            env.get("HEADER_END_USER_LEVEL", "X-End-User-Level"): str(args.user_level),
            env.get("HEADER_END_USER_SCOPES", "X-End-User-Scopes"): ",".join(scopes),
        }
    status, payload = http_call(
        f"{base}/api/v1/query", method="POST", headers=headers, json_body=body, timeout=max(60.0, args.timeout)
    )
    if status != 200 or not isinstance(payload, dict):
        bad(f"POST /api/v1/query → {status} {detail_of(payload)}")
        return 1
    records = payload.get("records") or []
    good(f"检索成功：命中 {len(records)} 条（total={payload.get('total')}）")
    for rec in records[:3]:
        if isinstance(rec, dict):
            content = str(
                rec.get("content") or rec.get("segment", {}).get("content")
                if isinstance(rec.get("segment"), dict)
                else ""
            )
            name = (
                rec.get("document_name") or (rec.get("metadata") or {}).get("_source_url")
                if isinstance(rec.get("metadata"), dict)
                else ""
            )
            info(f"- [{name}] {content[:60].replace(chr(10), ' ')}")
    return 0


def cmd_perm_init(args: argparse.Namespace) -> int:
    step("初始化权限元数据字段")
    env = load_env(args)
    base = gateway_url(args, env)
    headers = auth_headers(args, env)
    datasets = [d.strip() for d in ",".join(args.dataset).split(",") if d.strip()] or [
        env.get("DEFAULT_DATASET_ID", "")
    ]
    if not datasets[0]:
        die("未指定知识库：--dataset <id> 或在 .env 配 DEFAULT_DATASET_ID")
    rc = 0
    for ds in datasets:
        status, payload = http_call(
            f"{base}/api/v1/datasets/{urllib.parse.quote(ds)}/permissions/init",
            method="POST",
            headers=headers,
            json_body={},
            timeout=60,
        )
        if status == 200 and isinstance(payload, dict):
            created = [f["name"] for f in payload.get("fields", []) if isinstance(f, dict) and f.get("created")]
            good(f"{ds} → 新建 {created or '（字段已存在，幂等跳过）'}")
        else:
            bad(f"{ds} → HTTP {status} {detail_of(payload)}")
            rc = 1
    return rc


def cmd_perm_backfill(args: argparse.Namespace) -> int:
    step("存量文档权限回填")
    body = _perm_body(args)
    if not body:
        die("至少要给一个标签：--level / --scope / --users")
    env = load_env(args)
    base = gateway_url(args, env)
    headers = auth_headers(args, env)
    dataset = args.dataset or env.get("DEFAULT_DATASET_ID", "")
    if not dataset:
        die("--dataset <id> 必填（或配 DEFAULT_DATASET_ID）")
    quoted = urllib.parse.quote(dataset)
    page, tagged, skipped, failed = 1, 0, 0, 0
    while True:
        status, payload = http_call(
            f"{base}/api/v1/documents?dataset_id={quoted}&page={page}&limit=100", headers=headers, timeout=args.timeout
        )
        if status != 200 or not isinstance(payload, dict):
            die(f"列文档失败：HTTP {status} {detail_of(payload)}")
        docs = payload.get("data") or []
        for doc in docs:
            doc_id = str(doc.get("id"))
            if not args.overwrite:
                st, cur = http_call(
                    f"{base}/api/v1/documents/{doc_id}/permissions?dataset_id={quoted}",
                    headers=headers,
                    timeout=args.timeout,
                )
                if st == 200 and isinstance(cur, dict) and cur.get("permissions"):
                    skipped += 1
                    continue
            if args.dry_run:
                info(f"[dry-run] 将打标签 {doc.get('name')} ({doc_id}) → {body}")
                tagged += 1
                continue
            st, resp = http_call(
                f"{base}/api/v1/documents/{doc_id}/permissions?dataset_id={quoted}",
                method="PUT",
                headers=headers,
                json_body=body,
                timeout=60,
            )
            if st == 200:
                tagged += 1
            else:
                failed += 1
                bad(f"{doc.get('name')} ({doc_id}) → HTTP {st} {detail_of(resp)}")
        if len(docs) < 100:
            break
        page += 1
    print()
    good(f"完成：打标 {tagged}，跳过已有 {skipped}，失败 {failed}")
    return 1 if failed else 0


# ===== 子命令：外部依赖 =====


def cmd_ollama(args: argparse.Namespace) -> int:
    host = (args.host or os.environ.get("OLLAMA_HOST") or "http://127.0.0.1:11434").rstrip("/")
    host = host if "://" in host else f"http://{host}"
    step(f"Ollama 依赖（{host}）")

    status, payload = http_call(f"{host}/api/tags", timeout=args.timeout)
    if status == 200 and isinstance(payload, dict):
        models = {str(m.get("name")) for m in payload.get("models", [])}
        good(f"服务在线，已装 {len(models)} 个模型：{', '.join(sorted(models)) or '（空）'}")
    else:
        warn(f"服务不可达：{detail_of(payload)}")
        print()
        info("安装与启动：")
        if os.name == "nt":
            info("  winget install Ollama.Ollama        # 或 https://ollama.com/download/windows")
            info("  ollama serve                       # 桌面版启动后自动常驻")
        elif sys.platform == "darwin":
            info("  brew install ollama && brew services start ollama")
        else:
            info("  curl -fsSL https://ollama.com/install.sh | sh")
            info("  sudo systemctl enable --now ollama")
        print()
        info("给 Docker 里的 Dify 访问宿主 Ollama，必须监听所有网卡：")
        info("  OLLAMA_HOST=0.0.0.0 ollama serve      # systemd 场景改 Environment")
        info("  并在 .env 里设 ALLOW_ORIGIN='*'（或 host.docker.internal），否则 Ollama 会拒绝跨源请求")
        print()
        info("在 Dify 中验证：")
        if not port_open(*split_host_port(host)):
            info("  端口探测失败 —— 先确认服务已启动")
        else:
            info("  端口已开放")
        return 1

    wanted = [m.strip() for m in (args.pull or "").split(",") if m.strip()] or list(args.recommended)
    missing = [m for m in wanted if m.split(":")[0] not in {n.split(":")[0] for n in models} and m not in models]
    if not missing:
        good("推荐模型齐备（对话 / embedding / rerank）")
        return 0
    info(f"缺少（推荐清单，可用 --recommended 换成你实际用的模型）：{', '.join(missing)}")
    if not args.pull and not args.auto_pull:
        warn("未自动拉取。加 --auto-pull 即可代拉（体积大、耗时取决于带宽）")
        for model in missing:
            info(f"  ollama pull {model}")
        return 0
    for model in missing:
        step(f"拉取 {model}")
        if not _ollama_pull(host, model, args.timeout):
            bad(f"{model} 拉取失败")
            return 1
        good(f"{model} 就绪")
    return 0


def _ollama_pull(host: str, model: str, timeout: float) -> bool:
    request = urllib.request.Request(
        f"{host}/api/pull",
        data=json.dumps({"name": model}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            done = False
            for line in resp:
                try:
                    chunk = json.loads(line.decode("utf-8", "replace"))
                except ValueError:
                    continue
                status = str(chunk.get("status", ""))
                if status:
                    print(f"\r  {status[:100]}", end="", flush=True)
                if chunk.get("done") is True:
                    done = True
            print()
            return done
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        print()
        warn(f"拉取异常：{exc}")
        return False


def cmd_dify(args: argparse.Namespace) -> int:
    step("Dify 上游")
    url = (args.url or "http://localhost").rstrip("/")
    console = http_call(f"{url}/console/api/setup", timeout=args.timeout)
    api = http_call(f"{url}/health", timeout=args.timeout) if "/v1" in url else (0, "跳过")
    if isinstance(console[1], dict) and console[0] == 200:
        good(f"控制台在线：{url}（setup={console[1].get('status')}）")
    elif console[0] == 200:
        good(f"控制台在线：{url}")
    else:
        record("warn", "Dify 控制台", f"{url} 不可达（{detail_of(console[1])}）")
    if api[0]:
        record("ok" if api[0] == 200 else "warn", "Dify /health", f"HTTP {api[0]}")
    print()
    info("网关侧应配置的地址（注意容器内 localhost 不是宿主机）：")
    info("  宿主机直连：        DIFY_BASE_URL=http://<dify-host>/v1")
    info("  网关跑在容器里：    DIFY_BASE_URL=http://host.docker.internal/v1  （compose 已配 host-gateway）")
    info("  源码开发模式 api： DIFY_BASE_URL=http://localhost:5001/v1")
    if not args.deploy:
        return 0
    target = Path(args.dir or "dify")
    if target.exists() and any(target.iterdir()):
        die(f"{target} 已存在且非空，拒绝覆盖（--dir 换个位置）")
    if not args.yes:
        die("这是会 clone + 启动整套 Dify 的操作，加 --yes 明确确认后再执行")
    step("部署 Dify")
    if not which("git"):
        die("缺少 git")
    rc = run(["git", "clone", "--depth", "1", "https://github.com/langgenius/dify.git", str(target)]).returncode
    if rc:
        return rc
    docker_dir = target / "docker"
    envf = docker_dir / ".env"
    if not envf.exists():
        shutil.copyfile(docker_dir / ".env.example", envf)
        good("已创建 docker/.env（请按需修改密钥与向量库）")
    compose = compose_command()
    if not compose:
        die("未找到 Docker Compose")
    return run([*compose, "up", "-d"], cwd=docker_dir).returncode


# ===== 一键部署 =====


# deploy 复用其它子命令的实现。为了避免在 CLI 上重复暴露二十个开关，
# 这里集中给出"deploy 不单独暴露、但被复用函数需要读取"的属性默认值。
_SHARED_DEFAULTS: dict[str, object] = {
    "ollama_url": "",
    "json": False,
    "wait": True,
    "no_cache": False,
    "pypi_official": False,
    "volumes": False,
    "follow": False,
    "tail": 200,
    "host": "0.0.0.0",
    "reload": False,
    "write": False,
    "query": "",
    "top_k": 5,
    "workflow": False,
    "user": "smoke-user",
    "user_level": 3,
    "scopes": "",
    "keep": False,
    "index_timeout": 180.0,
    "interval": 2.0,
    "overwrite": False,
    "dry_run": False,
    "level": None,
    "scope": "",
    "users": "",
}


def _with_defaults(args: argparse.Namespace, **overrides: object) -> argparse.Namespace:
    """补齐 deploy 未暴露的参数，端口跟随 .env 的 PORT。"""
    values = dict(_SHARED_DEFAULTS)
    values.update(vars(args))
    values.update(overrides)
    if "port" not in values:
        port = parse_env(Path(args.env_file)).get("PORT") or "8000"
        values["port"] = int(port) if port.isdigit() else 8000
    return argparse.Namespace(**values)


def cmd_deploy(args: argparse.Namespace) -> int:
    args = _with_defaults(args)
    step("一键部署")
    if not Path(args.env_file).exists():
        rc = cmd_init(args)
        if rc:
            return rc
    if not args.skip_check:
        rc = cmd_check(args)
        if rc:
            return rc
    if args.target == "local":
        rc = cmd_venv(args)
        if rc:
            return rc
        return cmd_dev(args)
    rc = cmd_up(args)
    if rc:
        return rc
    if not args.no_smoke:
        return cmd_smoke(args)
    return 0


# ===== 参数解析 =====


def add_env_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--env-file", default=str(ENV_FILE), help="配置文件路径（默认同目录 .env）")
    parser.add_argument("--base-url", default="", help="网关基址，默认取 .env 的 PORT 拼 http://127.0.0.1:<port>")
    parser.add_argument("--key", default="", help="调用网关用的凭据，默认取 .env 的 GATEWAY_API_KEYS 第一个")
    parser.add_argument("--timeout", type=float, default=15.0, help="单次 HTTP 超时（秒）")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="kb",
        description="dify-kb-service 跨平台部署与运维脚本（Linux / macOS / Windows）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="示例：\n"
        "  kb.py check                     # 预检环境\n"
        "  kb.py init --dify-url http://localhost/v1\n"
        "  kb.py up && kb.py smoke\n"
        "  kb.py ollama --auto-pull\n"
        "  kb.py deploy                    # 预检 + 构建 + 启动 + 等待 + 冒烟\n",
    )
    sub = parser.add_subparsers(dest="command", metavar="<command>")

    p = sub.add_parser("check", help="环境预检：Python/Docker/.env/鉴权/Dify/Ollama/网关")
    add_env_arg(p)
    p.add_argument("--ollama-url", default="", help="覆盖 Ollama 地址")
    p.add_argument("--json", action="store_true", help="额外输出机器可读结果")
    p.set_defaults(func=cmd_check)

    p = sub.add_parser("key", help="生成随机凭据（API Key / JWT 密钥）")
    p.add_argument("--count", type=int, default=1, help="生成个数")
    p.add_argument(
        "--write-env", default="", metavar="变量名", help="写入 .env 的键名，如 GATEWAY_API_KEYS / JWT_SECRET"
    )
    p.set_defaults(func=cmd_key)

    p = sub.add_parser("init", help="由 .env.example 生成 .env，并自动填好凭据类字段")
    p.add_argument("--env-file", default=str(ENV_FILE))
    p.add_argument("--force", action="store_true", help="覆盖式重建（先备份 .env.bak）")
    p.add_argument("--dify-url", default="", help="DIFY_BASE_URL，如 http://localhost/v1")
    p.add_argument("--dataset", default="", help="DEFAULT_DATASET_ID")
    p.add_argument("--workflow-app-id", default="", help="DEFAULT_WORKFLOW_APP_ID")
    p.add_argument("--auth-enabled", dest="auth_enabled", action=argparse.BooleanOptionalAction, default=True)
    p.add_argument("--auth-mode", choices=("api_key", "jwt"), default="api_key")
    p.add_argument(
        "--permission-enabled", dest="permission_enabled", action=argparse.BooleanOptionalAction, default=None
    )
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("venv", help="创建虚拟环境并安装依赖")
    p.add_argument("--venv", default=str(ROOT / ".venv"))
    p.add_argument("--dev", action="store_true", help="装 requirements-dev.txt（含 ruff/mypy/pytest）")
    p.set_defaults(func=cmd_venv)

    p = sub.add_parser("dev", help="本地 uvicorn 启动（前台）")
    p.add_argument("--venv", default=str(ROOT / ".venv"))
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=int(parse_env(ENV_FILE).get("PORT") or 8000))
    p.add_argument("--reload", action="store_true")
    p.set_defaults(func=cmd_dev)

    p = sub.add_parser("test", help="跑与 CI 一致的质量闸门（ruff + format + mypy + pytest）")
    p.add_argument("--venv", default=str(ROOT / ".venv"))
    p.set_defaults(func=cmd_test)

    for name, func, help_text in (
        ("build", cmd_build, "构建镜像"),
        ("up", cmd_up, "docker compose 启动"),
        ("down", cmd_down, "docker compose 停止"),
        ("restart", cmd_restart, "重启并等待就绪"),
        ("logs", cmd_logs, "查看日志"),
        ("ps", cmd_ps, "容器状态"),
        ("wait", cmd_wait, "等待 /health 与 /ready"),
    ):
        p = sub.add_parser(name, help=help_text)
        add_env_arg(p)
        p.add_argument("--venv", default=str(ROOT / ".venv"), help=argparse.SUPPRESS)
        p.add_argument(
            "--build",
            dest="build",
            action=argparse.BooleanOptionalAction,
            default=(name == "up"),
            help="启动前构建镜像（up 默认开启，--no-build 跳过）",
        )
        p.add_argument(
            "--wait", dest="wait", action=argparse.BooleanOptionalAction, default=True, help="启动后等待就绪"
        )
        p.add_argument("--no-cache", action="store_true", help="构建时不使用缓存")
        p.add_argument("--pypi-official", action="store_true", help="构建走官方 PyPI 源（国内网络可留空用镜像源）")
        p.add_argument("--volumes", action="store_true", help="down 时一并删除卷")
        p.add_argument("-f", "--follow", action="store_true", help="持续输出日志")
        p.add_argument("--tail", type=int, default=200, help="日志行数")
        p.add_argument("--interval", type=float, default=2.0, help="等待轮询间隔（秒）")
        p.set_defaults(func=func)

    p = sub.add_parser("smoke", help="端到端冒烟：探针 + 鉴权 + 读接口（--write 加测写链路）")
    add_env_arg(p)
    p.add_argument("--dataset", default="", help="冒烟用知识库 ID，默认取 .env")
    p.add_argument("--query", default="", help="额外做一次检索并打印命中摘要")
    p.add_argument("--top-k", type=int, default=5)
    p.add_argument("--workflow", action="store_true", help="走工作流检索（use_workflow=true）")
    p.add_argument("--user", default="smoke-user", help="api_key 模式下透传的终端用户 ID")
    p.add_argument("--user-level", type=int, default=3)
    p.add_argument("--scopes", default="", help="逗号分隔，如 dept:rd,internal")
    p.add_argument("--write", action="store_true", help="完整写链路：上传→索引→检索→删档（会产生 embedding 费用/耗时）")
    p.add_argument("--level", type=int, default=None, help="写链路/回填的文档密级 1-5")
    p.add_argument("--scope", default="", help="写链路/回填的范围标签")
    p.add_argument("--users", default="", help="逗号分隔白名单用户")
    p.add_argument("--keep", action="store_true", help="写链路结束后保留测试文档")
    p.add_argument("--index-timeout", type=float, default=180.0, help="等待索引完成的上限（秒）")
    p.add_argument("--interval", type=float, default=3.0)
    p.set_defaults(func=cmd_smoke)

    p = sub.add_parser("perm-init", help="为知识库初始化 3 个权限元数据字段（幂等）")
    add_env_arg(p)
    p.add_argument("--dataset", action="append", default=[], help="知识库 ID，可重复；默认取 DEFAULT_DATASET_ID")
    p.set_defaults(func=cmd_perm_init)

    p = sub.add_parser("perm-backfill", help="存量文档批量补打权限标签（分页 + 默认跳过已打标）")
    add_env_arg(p)
    p.add_argument("--dataset", default="", help="知识库 ID")
    p.add_argument("--level", type=int, default=None)
    p.add_argument("--scope", default="")
    p.add_argument("--users", default="")
    p.add_argument("--overwrite", action="store_true", help="已打标的文档也重写")
    p.add_argument("--dry-run", action="store_true", help="只列出将要打的标签")
    p.set_defaults(func=cmd_perm_backfill)

    p = sub.add_parser("ollama", help="检查/拉取 Ollama 模型，并给出 Dify 接入指引")
    p.add_argument("--host", default="", help="Ollama 地址，默认 http://127.0.0.1:11434")
    p.add_argument("--timeout", type=float, default=15.0)
    p.add_argument("--pull", default="", help="指定要拉取的模型（逗号分隔）")
    p.add_argument("--auto-pull", action="store_true", help="缺失推荐模型时自动拉取")
    p.add_argument("--recommended", nargs="+", default=list(RECOMMENDED_MODELS), help="要核对的模型清单")
    p.set_defaults(func=cmd_ollama)

    p = sub.add_parser("dify", help="检查 Dify 上游；--deploy 可 clone + 起整套 Dify")
    p.add_argument("--url", default="", help="Dify 控制台地址，默认 http://localhost")
    p.add_argument("--timeout", type=float, default=8.0)
    p.add_argument("--deploy", action="store_true", help="clone 并 docker compose up -d")
    p.add_argument("--dir", default="", help="Dify 仓库落地目录")
    p.add_argument("--yes", action="store_true", help="确认执行部署")
    p.set_defaults(func=cmd_dify)

    p = sub.add_parser("deploy", help="一键：init → check → up → wait → smoke")
    p.add_argument("--env-file", default=str(ENV_FILE))
    p.add_argument("--target", choices=("docker", "local"), default="docker")
    p.add_argument("--base-url", default="")
    p.add_argument("--key", default="")
    p.add_argument("--timeout", type=float, default=15.0)
    p.add_argument("--interval", type=float, default=2.0)
    p.add_argument("--skip-check", action="store_true")
    p.add_argument("--no-smoke", action="store_true")
    p.add_argument("--write", action="store_true", help="冒烟阶段额外验证写链路（上传→索引→检索→删档）")
    p.add_argument("--wait", dest="wait", action=argparse.BooleanOptionalAction, default=True, help="启动后等待就绪")
    p.add_argument("--venv", default=str(ROOT / ".venv"))
    p.add_argument(
        "--dev", dest="dev", action=argparse.BooleanOptionalAction, default=True, help="本地模式安装开发依赖"
    )
    p.add_argument("--force", action="store_true")
    p.add_argument("--auth-enabled", dest="auth_enabled", action=argparse.BooleanOptionalAction, default=True)
    p.add_argument("--auth-mode", choices=("api_key", "jwt"), default="api_key")
    p.add_argument(
        "--permission-enabled", dest="permission_enabled", action=argparse.BooleanOptionalAction, default=None
    )
    p.add_argument("--dify-url", default="")
    p.add_argument("--dataset", default="")
    p.add_argument("--workflow-app-id", default="")
    p.add_argument(
        "--build",
        dest="build",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="启动前构建镜像（默认开启，--no-build 跳过）",
    )
    p.add_argument("--no-cache", action="store_true", help="构建时不使用缓存")
    p.add_argument("--pypi-official", action="store_true", help="构建走官方 PyPI 源")
    p.set_defaults(func=cmd_deploy)
    return parser


def main(argv: list[str] | None = None) -> int:
    _configure_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "command", None):
        parser.print_help()
        return 1
    if os.environ.get("KB_DEBUG"):
        print(f"[debug] cwd={os.getcwd()} root={ROOT} argv={argv}", file=sys.stderr)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
