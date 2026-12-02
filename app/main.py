"""Host supervisor dashboard API — metrics + controlled docker image cleanup."""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pymssql
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import Response

from app.loadtest import get_engine as get_loadtest_engine
from app.loadtest import onbox_generator_enabled
from app.loadtest_corp import cleanup_corp_run
from app.loadtest_corp import ensure_corp_fixture
from app.loadtest_corp import list_open_loadtest_runs
from app.loadtest_corp import loadtest_scale_catalog
from app.loadtest_corp import public_fixture_view
from app.loadtest_report import list_reports as list_loadtest_reports
from app.loadtest_report import read_report as read_loadtest_report
from app.loadtest_report import resolve_report_path as resolve_loadtest_report_path
from app.loadtest_report import save_uploaded_session_report
from app.loadtest_sweep_store import save_uploaded_sweep
from app.security import collect_security_metrics

HOST_ROOT = Path(os.environ.get("HOST_ROOT", "/host"))
STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
MINI_PROGRAM_ROOT = Path(os.environ.get("MINI_PROGRAM_ROOT", "/mini_program"))
ENV_FILES = {
    "production": MINI_PROGRAM_ROOT / "environments/production/production.env",
    "test": MINI_PROGRAM_ROOT / "environments/test/test.env",
    "dev": MINI_PROGRAM_ROOT / "environments/dev/dev.env",
}
# Hostname = container DNS name on that env's compose network.
ENV_MSSQL_HOSTS = {
    "production": os.environ.get("DB_SERVER_PRODUCTION", "mini-production-mssql-1"),
    "test": os.environ.get("DB_SERVER_TEST", "mini-test-mssql-1"),
    "dev": os.environ.get("DB_SERVER_DEV", "mini-dev-mssql-1"),
}
SHA40 = re.compile(r"^[0-9a-f]{40}$")
MINI_IMAGE = re.compile(r"^mini-(dev|test|production)-(backend|admin|eap)(?::([0-9a-f]{40}))?$")
_WECHAT_PLACEHOLDER_APPIDS = frozenset({"", "wx_your_appid_here"})
_WECHAT_PLACEHOLDER_SECRETS = frozenset({"", "your_wechat_secret_here"})
_ROLE_SYSTEM = {
    "Admin": "管理后台",
    "Ops": "管理后台",
    "Assistant": "管理后台",
    "Counselor": "小程序/咨询师端",
    "Patient": "小程序/来访端",
}
_BJ = timezone(timedelta(hours=8))
LOGIN_LIMIT = 30
LOGIN_SERIES_BUCKET_MINUTES = 5
LOGIN_SERIES_HOURS = 24
LOGIN_SERIES_ENV_ORDER = ("production", "test", "dev")
# Keep currently used SHA + this many older unused generations per mini repo.
STALE_IMAGE_KEEP_OLDER = 2
GIT_REPO = MINI_PROGRAM_ROOT / "WeChat-Appointment-Mini-Program"
GIT_BIN_CANDIDATES = (
    Path("/usr/bin/git"),
    Path("/host/usr/bin/git"),
    Path("/bin/git"),
)
_COMMIT_SUBJECT_CACHE: dict[str, str | None] = {}
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg", ".heic", ".tif", ".tiff"}
STORAGE_KINDS = (
    ("uploads", "上传文件"),
    ("assessment-data", "量表数据"),
    ("assessment-assets", "量表资源"),
)
# Logical business groups → table names (missing tables skipped per env).
BUSINESS_GROUPS: list[tuple[str, str, tuple[str, ...]]] = [
    ("accounts", "账号", ("AppAccount", "AppRoleBinding")),
    ("orders", "订单/支付", ("AppOrder", "AppRefundExemption")),
    ("consultations", "咨询履约", ("AppConsultation", "AppConsultationFeedback", "AppSchedule", "AppCaseRecord")),
    ("counselors", "咨询师资料", ("AppCounselorProfile", "AppCounselorFavorite", "AppCounselorPatientPricing")),
    ("assessments", "量表/评估", ("AppAssessmentReport", "AppPsychScaleResult", "AppAssessmentShareScan", "AppAssessmentAuditLog")),
    ("messages", "消息通知", ("AppMessage", "AppMessageLog", "AppRemindTask", "AppSmsVerification")),
    ("content", "内容运营", ("AppArticle", "AppBanner", "AppActivity", "AppFeedback")),
    ("sessions", "登录会话", ("AppLoginSession", "AppRoleSwitchLog")),
]

app = FastAPI(title="Mini Program Supervisor", docs_url=None, redoc_url=None)


class _NoCacheStaticMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next) -> Response:
        response = await call_next(request)
        path = request.url.path
        if path in {"/", "/loadtest"} or path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-store, max-age=0, must-revalidate"
            response.headers["Pragma"] = "no-cache"
        return response


app.add_middleware(_NoCacheStaticMiddleware)


def _require_token(x_supervisor_token: str | None = Header(default=None)) -> None:
    expected = (os.environ.get("SUPERVISOR_TOKEN") or "").strip()
    if not expected:
        raise HTTPException(status_code=503, detail="Supervisor token not configured")
    if x_supervisor_token != expected:
        raise HTTPException(status_code=401, detail="Unauthorized")


def _read_proc(path: str) -> str:
    target = HOST_ROOT / path.lstrip("/")
    try:
        return target.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _disk_usage(mount_point: str) -> dict[str, Any]:
    target = HOST_ROOT / mount_point.lstrip("/")
    try:
        stat = os.statvfs(target)
    except OSError as exc:
        return {"mount": mount_point, "error": str(exc)}
    total = stat.f_frsize * stat.f_blocks
    free = stat.f_frsize * stat.f_bavail
    used = total - free
    pct = round(used * 100 / total, 1) if total else 0
    return {
        "mount": mount_point,
        "totalBytes": total,
        "usedBytes": used,
        "freeBytes": free,
        "usedPercent": pct,
    }


def _system_metrics() -> dict[str, Any]:
    meminfo = _read_proc("proc/meminfo")
    mem: dict[str, int] = {}
    for line in meminfo.splitlines():
        if ":" not in line:
            continue
        key, raw = line.split(":", 1)
        parts = raw.strip().split()
        if parts:
            mem[key] = int(parts[0]) * 1024  # kB -> bytes

    load_parts = (_read_proc("proc/loadavg") or "0 0 0").split()
    uptime_sec = 0.0
    try:
        uptime_sec = float(_read_proc("proc/uptime").split()[0])
    except (IndexError, ValueError):
        pass

    return {
        "timestamp": time.time(),
        "disks": [_disk_usage("/"), _disk_usage("/data")],
        "memory": {
            "totalBytes": mem.get("MemTotal", 0),
            "availableBytes": mem.get("MemAvailable", mem.get("MemFree", 0)),
            "usedBytes": mem.get("MemTotal", 0) - mem.get("MemAvailable", mem.get("MemFree", 0)),
            "swapTotalBytes": mem.get("SwapTotal", 0),
            "swapFreeBytes": mem.get("SwapFree", 0),
        },
        "load": {
            "1m": float(load_parts[0]) if load_parts else 0.0,
            "5m": float(load_parts[1]) if len(load_parts) > 1 else 0.0,
            "15m": float(load_parts[2]) if len(load_parts) > 2 else 0.0,
        },
        "uptimeSeconds": uptime_sec,
        "cpuCount": os.cpu_count() or 0,
    }


def _docker_api_request(
    method: str,
    path: str,
    *,
    expect_json: bool = True,
) -> Any:
    """Call Docker Engine API over the mounted unix socket (no docker CLI needed)."""
    import http.client
    import socket

    class UnixHTTPConnection(http.client.HTTPConnection):
        def __init__(self, sock_path: str):
            super().__init__("localhost")
            self.sock_path = sock_path

        def connect(self) -> None:
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.sock.settimeout(120)
            self.sock.connect(self.sock_path)

    sock_path = os.environ.get("DOCKER_SOCK", "/var/run/docker.sock")
    conn = UnixHTTPConnection(sock_path)
    try:
        conn.request(method.upper(), path)
        resp = conn.getresponse()
        body = resp.read().decode("utf-8", errors="replace")
        if resp.status >= 400:
            detail = body[:400]
            try:
                parsed = json.loads(body)
                detail = str(parsed.get("message") or parsed)
            except json.JSONDecodeError:
                pass
            raise RuntimeError(f"docker API {method} {path} -> HTTP {resp.status}: {detail}")
        if not expect_json or not body.strip():
            return {"status": resp.status, "body": body}
        return json.loads(body)
    finally:
        conn.close()


def _docker_api_get(path: str) -> Any:
    return _docker_api_request("GET", path)


def _docker_api_post(path: str) -> Any:
    return _docker_api_request("POST", path, expect_json=True)


def _docker_api_delete(path: str) -> Any:
    return _docker_api_request("DELETE", path, expect_json=True)


# Mini 栈面板允许操作的环境 / 服务（production 明确禁止）
MINI_STACK_CONTROL_ENVS = frozenset({"dev", "test"})
MINI_STACK_CONTROL_SERVICES = frozenset({"backend", "admin", "eap"})
MINI_STACK_CONTROL_ACTIONS = frozenset({"start", "stop", "restart"})
MINI_STACK_PROJECT_BY_ENV = {
    "dev": "mini-dev",
    "test": "mini-test",
}
MINI_STACK_ENV_BY_PROJECT = {v: k for k, v in MINI_STACK_PROJECT_BY_ENV.items()}


def _format_size(num: int | float | None) -> str:
    if not num:
        return "0 B"
    value = float(num)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{value:.1f} TB"


def _parse_env_file(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        values[key.strip()] = val.strip()
    return values


def _extract_sha(image: str) -> str | None:
    if ":" not in image:
        return None
    tag = image.rsplit(":", 1)[-1]
    return tag if SHA40.fullmatch(tag) else None


def _git_bin() -> Path | None:
    for candidate in GIT_BIN_CANDIDATES:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    return None


def _commit_subject(sha: str | None) -> str | None:
    """Resolve git commit subject for a 40-char image tag SHA."""
    if not sha or not SHA40.fullmatch(sha):
        return None
    if sha in _COMMIT_SUBJECT_CACHE:
        return _COMMIT_SUBJECT_CACHE[sha]
    git_bin = _git_bin()
    subject: str | None = None
    if git_bin and GIT_REPO.is_dir():
        try:
            completed = subprocess.run(
                [
                    str(git_bin),
                    "-c",
                    f"safe.directory={GIT_REPO}",
                    "-C",
                    str(GIT_REPO),
                    "log",
                    "-1",
                    "--format=%s",
                    sha,
                ],
                check=False,
                capture_output=True,
                text=True,
                timeout=5,
            )
            if completed.returncode == 0:
                subject = (completed.stdout or "").strip() or None
        except (OSError, subprocess.TimeoutExpired):
            subject = None
    _COMMIT_SUBJECT_CACHE[sha] = subject
    return subject


def _image_ref_matches(container_image: str, *, ref: str, image_id: str) -> bool:
    """True if a container Image field refers to this tagged image / id."""
    if not container_image:
        return False
    if container_image == ref:
        return True
    short = image_id.removeprefix("sha256:")[:12]
    full = image_id if image_id.startswith("sha256:") else f"sha256:{image_id}"
    if container_image == short or container_image == full or container_image == image_id:
        return True
    if container_image.startswith(f"{full[:12]}") or container_image.startswith(short):
        return True
    return False


def _collect_image_usage(
    containers_raw: list[dict[str, Any]],
) -> tuple[set[str], set[str], set[str], set[str]]:
    """Return (in_use_refs, running_refs, in_use_ids, running_ids)."""
    in_use_refs: set[str] = set()
    running_refs: set[str] = set()
    in_use_ids: set[str] = set()
    running_ids: set[str] = set()
    for row in containers_raw or []:
        img = row.get("Image") or ""
        image_id = row.get("ImageID") or row.get("ImageId") or ""
        state = (row.get("State") or "").lower()
        if img:
            in_use_refs.add(img)
        if image_id:
            in_use_ids.add(image_id)
            in_use_ids.add(image_id.removeprefix("sha256:"))
            in_use_ids.add(image_id.removeprefix("sha256:")[:12])
        if state == "running":
            if img:
                running_refs.add(img)
            if image_id:
                running_ids.add(image_id)
                running_ids.add(image_id.removeprefix("sha256:"))
                running_ids.add(image_id.removeprefix("sha256:")[:12])
    return in_use_refs, running_refs, in_use_ids, running_ids


def _is_image_running(
    *,
    ref: str,
    image_id: str,
    running_refs: set[str],
    running_ids: set[str],
) -> bool:
    if ref in running_refs:
        return True
    short = image_id.removeprefix("sha256:")[:12]
    full = image_id if image_id.startswith("sha256:") else f"sha256:{image_id}"
    return bool(
        full in running_ids
        or image_id in running_ids
        or short in running_ids
        or any(_image_ref_matches(img, ref=ref, image_id=image_id) for img in running_refs)
    )


def _is_image_in_use(
    *,
    ref: str,
    repository: str,
    image_id: str,
    in_use_refs: set[str],
    in_use_ids: set[str],
) -> bool:
    if ref in in_use_refs:
        return True
    if any(img == ref or img.startswith(f"{repository}@") for img in in_use_refs):
        return True
    short = image_id.removeprefix("sha256:")[:12]
    full = image_id if image_id.startswith("sha256:") else f"sha256:{image_id}"
    if full in in_use_ids or image_id in in_use_ids or short in in_use_ids:
        return True
    return any(_image_ref_matches(img, ref=ref, image_id=image_id) for img in in_use_refs)


def _list_image_rows() -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """Build container + image rows with safety flags. Raises on docker errors."""
    containers_raw = _docker_api_get("/containers/json?all=1")
    images_raw = _docker_api_get("/images/json")
    in_use_refs, running_refs, in_use_ids, running_ids = _collect_image_usage(containers_raw)

    containers: list[dict[str, Any]] = []
    for row in containers_raw or []:
        names = row.get("Names") or []
        name = (names[0] if names else "").lstrip("/")
        image = row.get("Image", "")
        full_id = str(row.get("Id") or "")
        labels = row.get("Labels") or {}
        project = str(labels.get("com.docker.compose.project") or "").strip() or _project_from_name(name)
        service = str(labels.get("com.docker.compose.service") or "").strip() or _service_from_container_name(
            name, project
        )
        memory_bytes = _docker_container_memory_bytes(full_id)
        containers.append(
            {
                "id": full_id[:12],
                "idFull": full_id,
                "name": name,
                "image": image,
                "sha": _extract_sha(image),
                "state": row.get("State"),
                "status": row.get("Status"),
                "project": project,
                "service": service,
                "memoryBytes": memory_bytes,
            }
        )

    images: list[dict[str, Any]] = []
    for row in images_raw or []:
        tags = row.get("RepoTags") or []
        image_id = row.get("Id") or ""
        created = row.get("Created") or 0
        if not tags or tags == ["<none>:<none>"]:
            tags = [f"<none>@{(image_id or '')[:12]}"]
        for ref in tags:
            repository, _, tag = ref.partition(":")
            sha = tag if SHA40.fullmatch(tag or "") else None
            running = _is_image_running(
                ref=ref,
                image_id=image_id,
                running_refs=running_refs,
                running_ids=running_ids,
            )
            in_use = _is_image_in_use(
                ref=ref,
                repository=repository,
                image_id=image_id,
                in_use_refs=in_use_refs,
                in_use_ids=in_use_ids,
            )
            images.append(
                {
                    "id": image_id.removeprefix("sha256:")[:12],
                    "imageId": image_id,
                    "ref": ref,
                    "repository": repository,
                    "tag": tag,
                    "sha": sha,
                    "commitSubject": _commit_subject(sha),
                    "size": _format_size(row.get("Size")),
                    "sizeBytes": int(row.get("Size") or 0),
                    "created": created,
                    "inUse": in_use,
                    "running": running,
                    "canDelete": not running,
                    "isMiniStack": bool(MINI_IMAGE.match(ref)),
                }
            )
    meta = {
        "inUseRefs": in_use_refs,
        "runningRefs": running_refs,
        "inUseIds": in_use_ids,
        "runningIds": running_ids,
    }
    return containers, images, meta


def _stale_mini_image_candidates(images: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Unused mini SHA images older than current + STALE_IMAGE_KEEP_OLDER generations."""
    by_repo: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for img in images:
        if not img.get("isMiniStack") or not img.get("sha"):
            continue
        by_repo[str(img["repository"])].append(img)

    candidates: list[dict[str, Any]] = []
    for items in by_repo.values():
        items.sort(key=lambda row: int(row.get("created") or 0), reverse=True)
        protected_indices = [
            idx for idx, row in enumerate(items) if row.get("running") or row.get("inUse")
        ]
        if protected_indices:
            keep_until = min(protected_indices) + STALE_IMAGE_KEEP_OLDER
        else:
            # No live reference: still keep the newest few builds.
            keep_until = STALE_IMAGE_KEEP_OLDER
        for idx, row in enumerate(items):
            if row.get("running") or row.get("inUse"):
                continue
            if idx > keep_until:
                candidates.append(row)
    return candidates


def _delete_image_ref(ref: str, *, image_id: str = "") -> dict[str, Any]:
    """Delete one image tag/id; refuses if any running container references it."""
    containers_raw = _docker_api_get("/containers/json?all=1")
    _, running_refs, _, running_ids = _collect_image_usage(containers_raw)
    if _is_image_running(
        ref=ref,
        image_id=image_id,
        running_refs=running_refs,
        running_ids=running_ids,
    ):
        raise HTTPException(status_code=409, detail=f"拒绝删除：镜像仍被运行中容器使用（{ref}）")

    from urllib.parse import quote

    target = quote(ref, safe=":@/")
    try:
        result = _docker_api_delete(f"/images/{target}?force=false")
    except RuntimeError as exc:
        message = str(exc)
        if "conflict" in message.lower() or "must be forced" in message.lower():
            raise HTTPException(
                status_code=409,
                detail=f"删除失败（可能仍被已停止容器引用）：{message}",
            ) from exc
        raise HTTPException(status_code=502, detail=message) from exc
    return {"ref": ref, "deleted": True, "docker": result}


def _docker_metrics() -> dict[str, Any]:
    try:
        containers, images, _meta = _list_image_rows()
    except Exception as exc:  # noqa: BLE001 — surface sock/API errors to UI
        return {
            "error": str(exc),
            "containers": [],
            "images": [],
            "summary": {},
            "miniStacks": [],
            "envVersions": {},
            "staleCandidates": [],
        }

    mini_stacks: dict[str, dict[str, Any]] = {}
    for c in containers:
        project = str(c.get("project") or "other")
        if not project.startswith("mini-"):
            continue
        service = str(c.get("service") or "")
        state = str(c.get("state") or "").lower()
        env_name = MINI_STACK_ENV_BY_PROJECT.get(project)
        controllable = (
            env_name in MINI_STACK_CONTROL_ENVS and service in MINI_STACK_CONTROL_SERVICES
        )
        # production 等：仅展示运行中；dev/test 可管服务：含已停止，便于启动
        if state != "running" and not controllable:
            continue
        mini_stacks.setdefault(
            project,
            {
                "project": project,
                "env": env_name,
                "controllable": env_name in MINI_STACK_CONTROL_ENVS,
                "services": [],
            },
        )
        mini_stacks[project]["services"].append(
            {
                "name": c.get("name"),
                "service": service,
                "image": c.get("image"),
                "sha": c.get("sha"),
                "state": c.get("state"),
                "status": c.get("status"),
                "memoryBytes": c.get("memoryBytes"),
                "controllable": controllable,
                "env": env_name,
            }
        )

    env_versions = {}
    for env_name, env_path in ENV_FILES.items():
        data = _parse_env_file(env_path)
        env_versions[env_name] = {
            "appVersion": data.get("APP_VERSION"),
            "backendImage": data.get("BACKEND_IMAGE"),
            "adminImage": data.get("ADMIN_IMAGE"),
            "eapImage": data.get("EAP_IMAGE"),
            "envFile": str(env_path),
            "envFileExists": env_path.is_file(),
        }

    mini_images = [img for img in images if img.get("isMiniStack")]
    stale_candidates = _stale_mini_image_candidates(images)
    return {
        "containers": containers,
        "images": images,
        "staleCandidates": [
            {
                "ref": img["ref"],
                "repository": img["repository"],
                "sha": img.get("sha"),
                "commitSubject": img.get("commitSubject"),
                "size": img.get("size"),
            }
            for img in stale_candidates
        ],
        "summary": {
            "containerCount": len(containers),
            "runningContainerCount": sum(
                1 for c in containers if (c.get("state") or "").lower() == "running"
            ),
            "imageCount": len(images),
            "miniImageCount": len(mini_images),
            "imagesInUseCount": sum(1 for img in images if img.get("inUse")),
            "imagesRunningCount": sum(1 for img in images if img.get("running")),
            "danglingCandidates": sum(1 for img in images if not img.get("inUse")),
            "staleCandidateCount": len(stale_candidates),
            "deletableCount": sum(1 for img in images if img.get("canDelete")),
        },
        "miniStacks": sorted(mini_stacks.values(), key=lambda x: x["project"]),
        "envVersions": env_versions,
    }


class DeleteImageRequest(BaseModel):
    ref: str = Field(..., min_length=1, description="repository:tag")
    imageId: str = Field(default="", description="sha256:... optional safety check")


class PruneStaleImagesRequest(BaseModel):
    confirm: bool = Field(default=False, description="must be true")


class MiniStackControlRequest(BaseModel):
    env: str = Field(..., description="dev | test")
    service: str = Field(..., description="backend | admin | eap")
    action: str = Field(..., description="start | stop | restart")


class HostServiceControlRequest(BaseModel):
    serviceId: str = Field(..., description="HOST_SERVICES id, e.g. zhongjian-corp-dev")
    action: str = Field(..., description="start | stop | restart")


class LoadTestStartRequest(BaseModel):
    targetIds: list[str] = Field(
        default_factory=list,
        description="corp-site | corp-login | corp-submit | backend | admin | eap | ...",
    )
    workers: int = Field(default=20, ge=1, le=80)
    rps: int = Field(default=25, ge=1, le=120)
    durationSec: int = Field(default=120, ge=5, le=600)
    preset: str | None = Field(default=None, description="light | medium | heavy | corp")


class LoadTestSweepStartRequest(BaseModel):
    targetIds: list[str] = Field(default_factory=list)
    concurrencyLevels: list[int] = Field(default_factory=lambda: [20, 30, 40, 50])
    durationSec: int = Field(default=30, ge=5, le=600)
    rpsFactor: float = Field(default=1.25, ge=0.5, le=3.0)
    backendWorkers: int | None = Field(
        default=None,
        description="Label only: uvicorn workers of test backend for chart series",
        ge=1,
        le=32,
    )
    label: str | None = Field(default=None, max_length=80)


class LoadTestProvisionRequest(BaseModel):
    accounts: int = Field(default=150, ge=1, le=1000)


class LoadTestCleanupRequest(BaseModel):
    runId: str = Field(..., min_length=4, max_length=64)


class LoadTestSessionReportRequest(BaseModel):
    detailMarkdown: str = Field(..., min_length=1, max_length=180_000)
    briefMarkdown: str = Field(..., min_length=1, max_length=180_000)
    verdict: str = Field(default="ok", pattern="^(ok|risk)$")


class LoadTestSweepUploadRequest(BaseModel):
    """本机 session-load --sweep 上传的阶梯结果，复用控制台两张折线。"""

    model_config = {"extra": "allow"}

    id: str | None = Field(default=None, max_length=80)
    status: str | None = Field(default=None, max_length=32)
    source: str | None = Field(default="session-load", max_length=40)
    label: str | None = Field(default=None, max_length=80)
    backendWorkers: int | None = Field(default=None, ge=1, le=32)
    concurrencyLevels: list[int] | None = None
    durationSec: float | int | None = None
    settleSec: float | int | None = None
    steps: list[dict[str, Any]] = Field(default_factory=list)
    createdAt: str | None = None
    error: str | None = None


def _refuse_onbox_generator() -> None:
    if onbox_generator_enabled():
        return
    raise HTTPException(
        status_code=403,
        detail="本机发压已关闭。请在自己的电脑上运行 session-load，本页只观察主机负载。",
    )


def _project_from_name(name: str) -> str:
    if not name:
        return "unknown"
    base = name.split(",")[0].strip("/")
    parts = base.split("-")
    if len(parts) >= 2 and parts[0] == "mini":
        return f"mini-{parts[1]}"
    return base


def _service_from_container_name(name: str, project: str) -> str:
    """Best-effort parse compose service from container name like mini-dev-backend-1."""
    base = (name or "").split(",")[0].strip("/")
    prefix = f"{project}-"
    if project and base.startswith(prefix):
        rest = base[len(prefix) :]
        # strip trailing -N replica suffix
        if "-" in rest and rest.rsplit("-", 1)[-1].isdigit():
            return rest.rsplit("-", 1)[0]
        return rest
    parts = base.split("-")
    if len(parts) >= 3 and parts[0] == "mini":
        # mini-<env>-<service>-N
        mid = parts[2:-1] if parts[-1].isdigit() else parts[2:]
        return "-".join(mid) if mid else ""
    return ""


def _find_mini_stack_container(env: str, service: str) -> dict[str, Any]:
    project = MINI_STACK_PROJECT_BY_ENV[env]
    containers_raw = _docker_api_get("/containers/json?all=1")
    matches: list[dict[str, Any]] = []
    for row in containers_raw or []:
        names = row.get("Names") or []
        name = (names[0] if names else "").lstrip("/")
        labels = row.get("Labels") or {}
        row_project = str(labels.get("com.docker.compose.project") or "").strip() or _project_from_name(
            name
        )
        row_service = str(labels.get("com.docker.compose.service") or "").strip() or _service_from_container_name(
            name, row_project
        )
        if row_project == project and row_service == service:
            matches.append(row)
    if not matches:
        raise HTTPException(
            status_code=404,
            detail=f"未找到容器：{project}/{service}",
        )
    # Prefer running instance, then most recently created.
    matches.sort(
        key=lambda row: (
            1 if str(row.get("State") or "").lower() == "running" else 0,
            int(row.get("Created") or 0),
        ),
        reverse=True,
    )
    return matches[0]


def _control_mini_stack_service(env: str, service: str, action: str) -> dict[str, Any]:
    env = (env or "").strip().lower()
    service = (service or "").strip().lower()
    action = (action or "").strip().lower()
    if env == "production":
        raise HTTPException(status_code=403, detail="禁止操作 production 环境")
    if env not in MINI_STACK_CONTROL_ENVS:
        raise HTTPException(status_code=400, detail="仅允许操作 dev / test")
    if service not in MINI_STACK_CONTROL_SERVICES:
        raise HTTPException(
            status_code=400,
            detail=f"仅允许操作服务：{', '.join(sorted(MINI_STACK_CONTROL_SERVICES))}",
        )
    if action not in MINI_STACK_CONTROL_ACTIONS:
        raise HTTPException(status_code=400, detail="action 须为 start / stop / restart")

    row = _find_mini_stack_container(env, service)
    full_id = str(row.get("Id") or "")
    name = ((row.get("Names") or [""])[0] or "").lstrip("/")
    state_before = str(row.get("State") or "")
    if action == "start":
        path = f"/containers/{full_id}/start"
    elif action == "stop":
        path = f"/containers/{full_id}/stop?t=20"
    else:
        path = f"/containers/{full_id}/restart?t=20"

    try:
        _docker_api_post(path)
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    # Re-read state
    try:
        detail = _docker_api_get(f"/containers/{full_id}/json")
        state_after = str(((detail or {}).get("State") or {}).get("Status") or "")
    except Exception:  # noqa: BLE001
        state_after = ""

    return {
        "ok": True,
        "env": env,
        "project": MINI_STACK_PROJECT_BY_ENV[env],
        "service": service,
        "action": action,
        "container": name or full_id[:12],
        "containerId": full_id[:12],
        "stateBefore": state_before,
        "stateAfter": state_after,
    }


def _truthy(raw: str | None) -> bool:
    return (raw or "").strip().lower() in {"1", "true", "yes", "on"}


def _db_config_for_env(env_name: str) -> dict[str, str]:
    """Prefer credentials from the env's own *.env (mounted read-only)."""
    data = _parse_env_file(ENV_FILES[env_name])
    prefix = env_name.upper()
    return {
        "server": os.environ.get(f"DB_SERVER_{prefix}")
        or ENV_MSSQL_HOSTS.get(env_name)
        or os.environ.get("DB_SERVER", "mssql"),
        "user": data.get("DB_USER") or os.environ.get(f"DB_USER_{prefix}", ""),
        "password": data.get("DB_PASSWORD") or os.environ.get(f"DB_PASSWORD_{prefix}", ""),
        "database": data.get("DB_NAME") or os.environ.get(f"DB_NAME_{prefix}", ""),
    }


def _db_config() -> dict[str, str]:
    """Production DB (table status panel) — env file first, then supervisor.env fallback."""
    cfg = _db_config_for_env("production")
    if not cfg["user"] or not cfg["password"]:
        cfg = {
            "server": os.environ.get("DB_SERVER", cfg["server"]),
            "user": os.environ.get("DB_USER", ""),
            "password": os.environ.get("DB_PASSWORD", ""),
            "database": os.environ.get("DB_NAME", "lxxlBuild_production"),
        }
    return cfg


def _connect_mssql(cfg: dict[str, str]):
    return pymssql.connect(
        server=cfg["server"],
        user=cfg["user"],
        password=cfg["password"],
        database=cfg["database"],
        login_timeout=int(os.environ.get("DB_CONNECT_TIMEOUT", "5")),
        as_dict=True,
    )


def _env_runtime_modes() -> dict[str, Any]:
    """Payment / login mode flags from each environment's env file."""
    environments: list[dict[str, Any]] = []
    for env_name, env_path in ENV_FILES.items():
        data = _parse_env_file(env_path)
        allow_dev_login = _truthy(data.get("ALLOW_DEV_LOGIN"))
        # Backend gate for admin/EAP key-login codes; default true when unset (matches config.py).
        allow_access_key_login = (
            _truthy(data.get("ALLOW_ACCESS_KEY_LOGIN"))
            if "ALLOW_ACCESS_KEY_LOGIN" in data
            else True
        )
        force_sim_pay = _truthy(data.get("WECHAT_PAY_FORCE_SIMULATE"))
        allow_sim_pay = _truthy(data.get("ALLOW_SIMULATED_PAYMENT"))
        sms_mock = _truthy(data.get("SMS_MOCK"))
        appid = (data.get("WECHAT_APPID") or "").strip()
        secret = (data.get("WECHAT_SECRET") or "").strip()
        wechat_configured = (
            appid not in _WECHAT_PLACEHOLDER_APPIDS and secret not in _WECHAT_PLACEHOLDER_SECRETS
        )
        payment_simulated = force_sim_pay or allow_sim_pay

        if allow_dev_login:
            mini_login = {
                "status": "模拟登录可用",
                "statusKey": "mock_allowed",
                "detail": "ALLOW_DEV_LOGIN=true（可用 dev_* mock code）",
            }
            if wechat_configured:
                mini_login["detail"] += "；微信凭证已配置，普通 code 仍走真实微信"
        elif wechat_configured:
            mini_login = {
                "status": "真实微信登录",
                "statusKey": "real",
                "detail": "ALLOW_DEV_LOGIN=false；微信 AppId/Secret 已配置",
            }
        else:
            mini_login = {
                "status": "不可用",
                "statusKey": "unavailable",
                "detail": "未开模拟登录且微信未配置",
            }

        admin_enabled = _truthy(data.get("ADMIN_ACCESS_KEY_LOGIN_ENABLED"))
        eap_enabled = _truthy(data.get("EAP_ACCESS_KEY_LOGIN_ENABLED"))
        admin_key = (data.get("ADMIN_ACCESS_KEY") or "").strip()
        eap_key = (data.get("EAP_ACCESS_KEY") or "").strip()
        admin_code = (data.get("ADMIN_ACCESS_KEY_LOGIN_CODE") or "dev_admin").strip()
        eap_code = (data.get("EAP_ACCESS_KEY_LOGIN_CODE") or "dev_patient").strip()

        def _key_login_block(
            *,
            label: str,
            enabled: bool,
            access_key: str,
            login_code: str,
        ) -> dict[str, Any]:
            effective = enabled and allow_access_key_login and bool(access_key)
            if not enabled:
                status, status_key = "已关闭", "off"
            elif not allow_access_key_login:
                status, status_key = "前端开/后端关", "warn"
            elif not access_key:
                status, status_key = "已开但密钥为空", "warn"
            else:
                status, status_key = "密钥登录开启", "key_on"
            return {
                "label": label,
                "enabled": enabled,
                "effective": effective,
                "status": status,
                "statusKey": status_key,
                "accessKey": access_key or "—",
                "loginCode": login_code or "—",
            }

        admin_login = _key_login_block(
            label="管理后台",
            enabled=admin_enabled,
            access_key=admin_key,
            login_code=admin_code,
        )
        eap_login = _key_login_block(
            label="EAP",
            enabled=eap_enabled,
            access_key=eap_key,
            login_code=eap_code,
        )

        environments.append(
            {
                "env": env_name,
                "envFileExists": env_path.is_file(),
                "paymentMode": "模拟支付" if payment_simulated else "真实支付",
                "paymentModeKey": "simulated" if payment_simulated else "real",
                "paymentFlags": {
                    "WECHAT_PAY_FORCE_SIMULATE": force_sim_pay,
                    "ALLOW_SIMULATED_PAYMENT": allow_sim_pay,
                },
                "miniLogin": mini_login,
                "adminLogin": admin_login,
                "eapLogin": eap_login,
                "accessKeyLogin": {
                    "allowAccessKeyLogin": allow_access_key_login,
                    "admin": {
                        "enabled": admin_enabled,
                        "key": admin_key or "—",
                        "code": admin_code or "—",
                    },
                    "eap": {
                        "enabled": eap_enabled,
                        "key": eap_key or "—",
                        "code": eap_code or "—",
                    },
                },
                # Keep legacy fields for older clients / debugging.
                "loginMode": mini_login["status"],
                "loginModeKey": mini_login["statusKey"],
                "loginFlags": {
                    "ALLOW_DEV_LOGIN": allow_dev_login,
                    "ALLOW_ACCESS_KEY_LOGIN": allow_access_key_login,
                    "wechatConfigured": wechat_configured,
                },
                "smsMock": sms_mock,
                "appVersion": data.get("APP_VERSION"),
            }
        )
    return {"environments": environments}


def _infer_login_channel(session_key: str | None, openid: str | None) -> dict[str, str]:
    if session_key is None or session_key == "":
        return {"key": "web", "label": "Web 官网"}
    if session_key == "mock_session_key" or (openid or "").startswith("mock_openid_"):
        return {"key": "mock", "label": "模拟登录"}
    if (openid or "").startswith("demo-") or (openid or "").startswith("admin_invite_"):
        return {"key": "mock", "label": "模拟/密钥登录"}
    return {"key": "wechat", "label": "微信小程序"}


def _role_system_label(role: str | None) -> str:
    if not role:
        return "未知系统"
    return _ROLE_SYSTEM.get(role, f"角色:{role}")


def _format_beijing(dt: Any) -> str:
    if dt is None:
        return "—"
    if isinstance(dt, str):
        return dt
    if not isinstance(dt, datetime):
        return str(dt)
    if dt.tzinfo is None:
        # App stores naive UTC via SQLAlchemy func.now() / JWT expire math.
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(_BJ).strftime("%Y-%m-%d %H:%M:%S")


def _who_label(row: dict[str, Any]) -> str:
    parts: list[str] = []
    for key in ("RealName", "Nickname"):
        val = (row.get(key) or "").strip() if isinstance(row.get(key), str) else row.get(key)
        if val:
            parts.append(str(val))
            break
    mobile = row.get("Mobile")
    if mobile:
        parts.append(str(mobile))
    account_id = row.get("AccountId")
    parts.append(f"#{account_id}")
    return " · ".join(parts)


def _floor_to_bucket(dt: datetime, minutes: int = LOGIN_SERIES_BUCKET_MINUTES) -> datetime:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    dt = dt.astimezone(timezone.utc).replace(second=0, microsecond=0)
    return dt - timedelta(minutes=dt.minute % minutes)


def _build_bucket_axis(
    *,
    hours: int = LOGIN_SERIES_HOURS,
    minutes: int = LOGIN_SERIES_BUCKET_MINUTES,
    end: datetime | None = None,
) -> list[datetime]:
    end_bucket = _floor_to_bucket(end or datetime.now(timezone.utc), minutes)
    start_bucket = end_bucket - timedelta(hours=hours) + timedelta(minutes=minutes)
    axis: list[datetime] = []
    cursor = start_bucket
    while cursor <= end_bucket:
        axis.append(cursor)
        cursor += timedelta(minutes=minutes)
    return axis


def _fetch_env_login_series(
    env_name: str,
    *,
    hours: int = LOGIN_SERIES_HOURS,
    bucket_minutes: int = LOGIN_SERIES_BUCKET_MINUTES,
) -> dict[str, Any]:
    """Count AppLoginSession rows per N-minute bucket (UTC stored timestamps)."""
    cfg = _db_config_for_env(env_name)
    if not cfg["user"] or not cfg["password"] or not cfg["database"]:
        return {"env": env_name, "error": "缺少数据库凭证", "points": []}

    started = time.time()
    hours = max(1, min(int(hours), 72))
    bucket_minutes = max(1, min(int(bucket_minutes), 60))
    try:
        conn = _connect_mssql(cfg)
    except pymssql.Error as exc:
        return {
            "env": env_name,
            "error": str(exc),
            "latencyMs": int((time.time() - started) * 1000),
            "points": [],
        }

    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT
                    DATEADD(
                        MINUTE,
                        (DATEDIFF(MINUTE, '2000-01-01', s.CreatedAt) / {bucket_minutes}) * {bucket_minutes},
                        '2000-01-01'
                    ) AS BucketUtc,
                    COUNT_BIG(*) AS LoginCount
                FROM dbo.AppLoginSession s
                WHERE s.CreatedAt >= DATEADD(HOUR, -{hours}, GETUTCDATE())
                GROUP BY
                    DATEADD(
                        MINUTE,
                        (DATEDIFF(MINUTE, '2000-01-01', s.CreatedAt) / {bucket_minutes}) * {bucket_minutes},
                        '2000-01-01'
                    )
                ORDER BY BucketUtc
                """
            )
            rows = cur.fetchall() or []
    finally:
        conn.close()

    points: list[dict[str, Any]] = []
    for row in rows:
        bucket = row.get("BucketUtc")
        if not isinstance(bucket, datetime):
            continue
        if bucket.tzinfo is None:
            bucket = bucket.replace(tzinfo=timezone.utc)
        else:
            bucket = bucket.astimezone(timezone.utc)
        points.append(
            {
                "bucketUtc": bucket.isoformat(sep=" "),
                "bucketBeijing": bucket.astimezone(_BJ).strftime("%Y-%m-%d %H:%M"),
                "count": int(row.get("LoginCount") or 0),
            }
        )
    return {
        "env": env_name,
        "latencyMs": int((time.time() - started) * 1000),
        "database": cfg["database"],
        "server": cfg["server"],
        "points": points,
    }


def _login_series_payload(
    *,
    hours: int = LOGIN_SERIES_HOURS,
    bucket_minutes: int = LOGIN_SERIES_BUCKET_MINUTES,
) -> dict[str, Any]:
    axis = _build_bucket_axis(hours=hours, minutes=bucket_minutes)
    axis_keys = [dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M") for dt in axis]
    labels = [dt.astimezone(_BJ).strftime("%m-%d %H:%M") for dt in axis]
    by_env_counts: dict[str, list[int]] = {}
    by_env_meta: dict[str, Any] = {}
    for env_name in LOGIN_SERIES_ENV_ORDER:
        if env_name not in ENV_FILES:
            continue
        result = _fetch_env_login_series(env_name, hours=hours, bucket_minutes=bucket_minutes)
        by_env_meta[env_name] = {
            "error": result.get("error"),
            "latencyMs": result.get("latencyMs"),
            "database": result.get("database"),
            "server": result.get("server"),
        }
        counts = [0] * len(axis)
        index = {key: i for i, key in enumerate(axis_keys)}
        for point in result.get("points") or []:
            raw = str(point.get("bucketUtc") or "")
            key = raw[:16].replace("T", " ")
            if key in index:
                counts[index[key]] = int(point.get("count") or 0)
        by_env_counts[env_name] = counts

    total = [0] * len(axis)
    for counts in by_env_counts.values():
        for i, value in enumerate(counts):
            total[i] += value

    peak_idx = max(range(len(total)), key=lambda i: total[i]) if total else 0
    peak_count = total[peak_idx] if total else 0
    last_count = total[-1] if total else 0
    return {
        "bucketMinutes": bucket_minutes,
        "hours": hours,
        "timezone": "Asia/Shanghai",
        "labels": labels,
        "bucketsBeijing": [dt.astimezone(_BJ).strftime("%Y-%m-%d %H:%M") for dt in axis],
        "byEnv": by_env_counts,
        "byEnvMeta": by_env_meta,
        "total": total,
        "summary": {
            "windowLogins": int(sum(total)),
            "lastBucketLogins": int(last_count),
            "peakBucketLogins": int(peak_count),
            "peakBucketBeijing": labels[peak_idx] if labels else None,
            "bucketCount": len(axis),
        },
    }


def _fetch_env_logins(env_name: str, limit: int) -> dict[str, Any]:
    cfg = _db_config_for_env(env_name)
    if not cfg["user"] or not cfg["password"] or not cfg["database"]:
        return {"env": env_name, "error": "缺少数据库凭证", "events": []}

    started = time.time()
    try:
        conn = _connect_mssql(cfg)
    except pymssql.Error as exc:
        return {
            "env": env_name,
            "error": str(exc),
            "latencyMs": int((time.time() - started) * 1000),
            "events": [],
        }

    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT TOP ({int(limit)})
                    s.Id AS SessionId,
                    s.AccountId,
                    s.SessionKey,
                    s.CreatedAt,
                    a.Nickname,
                    a.RealName,
                    a.Mobile,
                    a.ActiveRole,
                    a.OpenId
                FROM dbo.AppLoginSession s
                LEFT JOIN dbo.AppAccount a ON a.Id = s.AccountId
                ORDER BY s.Id DESC
                """
            )
            rows = cur.fetchall() or []
    finally:
        conn.close()

    events: list[dict[str, Any]] = []
    for row in rows:
        channel = _infer_login_channel(row.get("SessionKey"), row.get("OpenId"))
        role = row.get("ActiveRole")
        events.append(
            {
                "env": env_name,
                "sessionId": row.get("SessionId"),
                "accountId": row.get("AccountId"),
                "who": _who_label(row),
                "nickname": row.get("Nickname"),
                "realName": row.get("RealName"),
                "mobile": row.get("Mobile"),
                "role": role,
                "system": _role_system_label(role),
                "channel": channel["label"],
                "channelKey": channel["key"],
                "createdAtUtc": row.get("CreatedAt").isoformat(sep=" ")
                if isinstance(row.get("CreatedAt"), datetime)
                else row.get("CreatedAt"),
                "createdAtBeijing": _format_beijing(row.get("CreatedAt")),
            }
        )
    return {
        "env": env_name,
        "latencyMs": int((time.time() - started) * 1000),
        "database": cfg["database"],
        "server": cfg["server"],
        "events": events,
    }


def _recent_logins(limit: int = LOGIN_LIMIT) -> dict[str, Any]:
    per_env = max(limit, 10)
    by_env: dict[str, Any] = {}
    merged: list[dict[str, Any]] = []
    for env_name in ENV_FILES:
        result = _fetch_env_logins(env_name, per_env)
        by_env[env_name] = {
            "error": result.get("error"),
            "latencyMs": result.get("latencyMs"),
            "database": result.get("database"),
            "server": result.get("server"),
            "count": len(result.get("events") or []),
        }
        merged.extend(result.get("events") or [])

    def sort_key(item: dict[str, Any]) -> tuple:
        ts = item.get("createdAtUtc") or ""
        return (str(ts), int(item.get("sessionId") or 0))

    merged.sort(key=sort_key, reverse=True)
    series = _login_series_payload(
        hours=LOGIN_SERIES_HOURS,
        bucket_minutes=LOGIN_SERIES_BUCKET_MINUTES,
    )
    return {
        "readOnly": True,
        "limit": limit,
        "timezone": "Asia/Shanghai",
        "byEnv": by_env,
        "events": merged[:limit],
        "series": series,
    }


def _dir_stats(path: Path) -> dict[str, Any]:
    """Walk a directory tree; return file counts / bytes / extension breakdown."""
    if not path.exists():
        return {
            "path": str(path),
            "exists": False,
            "fileCount": 0,
            "imageCount": 0,
            "bytes": 0,
            "byExt": {},
            "error": None,
        }
    if not path.is_dir():
        return {
            "path": str(path),
            "exists": True,
            "fileCount": 0,
            "imageCount": 0,
            "bytes": 0,
            "byExt": {},
            "error": "not a directory",
        }

    file_count = 0
    image_count = 0
    total_bytes = 0
    by_ext: dict[str, dict[str, int]] = {}
    try:
        for entry in path.rglob("*"):
            try:
                if not entry.is_file():
                    continue
                size = entry.stat().st_size
            except OSError:
                continue
            file_count += 1
            total_bytes += size
            ext = (entry.suffix or "(none)").lower()
            bucket = by_ext.setdefault(ext, {"count": 0, "bytes": 0})
            bucket["count"] += 1
            bucket["bytes"] += size
            if ext in IMAGE_EXTS:
                image_count += 1
    except OSError as exc:
        return {
            "path": str(path),
            "exists": True,
            "fileCount": file_count,
            "imageCount": image_count,
            "bytes": total_bytes,
            "byExt": by_ext,
            "error": str(exc),
        }

    return {
        "path": str(path),
        "exists": True,
        "fileCount": file_count,
        "imageCount": image_count,
        "bytes": total_bytes,
        "byExt": by_ext,
        "error": None,
    }


def _shared_root_for_env(env_name: str, data: dict[str, str]) -> Path:
    """Resolve shared data root; prefer env-specific host dirs when present."""
    upload_host = (data.get("UPLOAD_HOST_DIR") or "").strip()
    if upload_host:
        # UPLOAD_HOST_DIR is like /data/mini_program/shared/<env>/uploads
        host_path = Path(upload_host)
        # Inside container: prefer mounted mini_program tree, else /host mirror.
        candidates = [
            MINI_PROGRAM_ROOT / "shared" / env_name,
            HOST_ROOT / host_path.parent.as_posix().lstrip("/"),
            host_path.parent,
        ]
        for cand in candidates:
            if cand.is_dir():
                return cand
    return MINI_PROGRAM_ROOT / "shared" / env_name


def _count_tables(conn, table_names: tuple[str, ...]) -> dict[str, int]:
    counts: dict[str, int] = {}
    if not table_names:
        return counts
    with conn.cursor() as cur:
        placeholders = ",".join(["%s"] * len(table_names))
        cur.execute(
            f"""
            SELECT t.name AS table_name
            FROM sys.tables t
            WHERE t.is_ms_shipped = 0 AND t.name IN ({placeholders})
            """,
            tuple(table_names),
        )
        existing = {row["table_name"] for row in (cur.fetchall() or [])}
        for name in table_names:
            if name not in existing:
                continue
            cur.execute(f"SELECT COUNT_BIG(*) AS c FROM dbo.[{name}]")
            row = cur.fetchone() or {}
            counts[name] = int(row.get("c") or 0)
    return counts


def _business_overview() -> dict[str, Any]:
    """Cross-env business row counts + upload/image storage for charts."""
    started = time.time()
    environments: list[dict[str, Any]] = []
    storage_pie: list[dict[str, Any]] = []
    ext_totals: dict[str, dict[str, int]] = {}
    group_totals: dict[str, int] = {key: 0 for key, _, _ in BUSINESS_GROUPS}

    for env_name, env_path in ENV_FILES.items():
        data = _parse_env_file(env_path)
        shared_root = _shared_root_for_env(env_name, data)
        storage: dict[str, Any] = {}
        upload_bytes = 0
        upload_files = 0
        upload_images = 0
        for kind, label in STORAGE_KINDS:
            stats = _dir_stats(shared_root / kind)
            storage[kind] = {**stats, "label": label}
            if kind == "uploads":
                upload_bytes = int(stats.get("bytes") or 0)
                upload_files = int(stats.get("fileCount") or 0)
                upload_images = int(stats.get("imageCount") or 0)
                for ext, info in (stats.get("byExt") or {}).items():
                    bucket = ext_totals.setdefault(ext, {"count": 0, "bytes": 0})
                    bucket["count"] += int(info.get("count") or 0)
                    bucket["bytes"] += int(info.get("bytes") or 0)
        storage_pie.append(
            {
                "env": env_name,
                "label": f"{env_name} 上传",
                "bytes": upload_bytes,
                "fileCount": upload_files,
                "imageCount": upload_images,
            }
        )

        groups: list[dict[str, Any]] = []
        db_error = None
        cfg = _db_config_for_env(env_name)
        if not cfg["user"] or not cfg["password"] or not cfg["database"]:
            db_error = "缺少数据库凭证"
        else:
            try:
                conn = _connect_mssql(cfg)
            except pymssql.Error as exc:
                db_error = str(exc)
                conn = None
            if conn is not None:
                try:
                    all_tables = tuple(t for _, _, tables in BUSINESS_GROUPS for t in tables)
                    counts = _count_tables(conn, all_tables)
                    for key, label, tables in BUSINESS_GROUPS:
                        table_rows = {t: counts.get(t, 0) for t in tables if t in counts}
                        total = sum(table_rows.values())
                        group_totals[key] = group_totals.get(key, 0) + total
                        groups.append(
                            {
                                "key": key,
                                "label": label,
                                "total": total,
                                "tables": table_rows,
                            }
                        )
                finally:
                    conn.close()

        environments.append(
            {
                "env": env_name,
                "sharedRoot": str(shared_root),
                "storage": storage,
                "uploadBytes": upload_bytes,
                "uploadFileCount": upload_files,
                "uploadImageCount": upload_images,
                "businessGroups": groups,
                "businessTotal": sum(g["total"] for g in groups),
                "dbError": db_error,
            }
        )

    file_type_pie = [
        {
            "ext": ext,
            "count": info["count"],
            "bytes": info["bytes"],
            "isImage": ext in IMAGE_EXTS,
        }
        for ext, info in sorted(ext_totals.items(), key=lambda x: x[1]["bytes"], reverse=True)
    ]
    business_pie = [
        {"key": key, "label": label, "total": group_totals.get(key, 0)}
        for key, label, _ in BUSINESS_GROUPS
        if group_totals.get(key, 0) > 0
    ]

    return {
        "readOnly": True,
        "latencyMs": int((time.time() - started) * 1000),
        "environments": environments,
        "charts": {
            "uploadsByEnv": storage_pie,
            "fileTypes": file_type_pie,
            "businessByGroup": business_pie,
            "businessByEnv": [
                {"env": e["env"], "total": e["businessTotal"]} for e in environments
            ],
        },
        "totals": {
            "uploadBytes": sum(e["uploadBytes"] for e in environments),
            "uploadFiles": sum(e["uploadFileCount"] for e in environments),
            "uploadImages": sum(e["uploadImageCount"] for e in environments),
            "businessRows": sum(e["businessTotal"] for e in environments),
        },
    }


def _database_metrics() -> dict[str, Any]:
    cfg = _db_config()
    if not cfg["user"] or not cfg["password"]:
        return {"error": "Database credentials not configured", "readOnly": True}

    started = time.time()
    try:
        conn = _connect_mssql(cfg)
    except pymssql.Error as exc:
        return {"error": str(exc), "readOnly": True, "latencyMs": int((time.time() - started) * 1000)}

    try:
        with conn.cursor() as cur:
            cur.execute("SELECT @@VERSION AS version, DB_NAME() AS db_name, GETUTCDATE() AS server_time")
            meta = cur.fetchone() or {}

            cur.execute(
                """
                SELECT
                    SUM(CAST(size AS BIGINT)) * 8 / 1024 AS size_mb,
                    SUM(CASE WHEN type = 0 THEN CAST(size AS BIGINT) ELSE 0 END) * 8 / 1024 AS data_mb,
                    SUM(CASE WHEN type = 1 THEN CAST(size AS BIGINT) ELSE 0 END) * 8 / 1024 AS log_mb
                FROM sys.database_files
                """
            )
            db_size = cur.fetchone() or {}

            cur.execute(
                """
                SELECT
                    s.name AS schema_name,
                    t.name AS table_name,
                    SUM(CASE WHEN p.index_id IN (0, 1) THEN p.rows ELSE 0 END) AS row_count,
                    SUM(a.total_pages) * 8 AS total_kb
                FROM sys.tables t
                JOIN sys.schemas s ON s.schema_id = t.schema_id
                JOIN sys.partitions p ON p.object_id = t.object_id
                JOIN sys.allocation_units a ON a.container_id = p.partition_id
                WHERE t.is_ms_shipped = 0
                GROUP BY s.name, t.name
                ORDER BY row_count DESC, t.name ASC
                """
            )
            tables = cur.fetchall() or []
    finally:
        conn.close()

    return {
        "readOnly": True,
        "latencyMs": int((time.time() - started) * 1000),
        "database": cfg["database"],
        "server": cfg["server"],
        "meta": meta,
        "size": db_size,
        "tableCount": len(tables),
        "tables": tables,
    }


_CORP_ENV_KEYS = (
    "CORP_ENV",
    "PORT",
    "BACKEND_ENV",
    "USE_REAL_COUNSELORS",
    "COUNSELORS_FETCH_LIMIT",
    "COUNSELORS_LIST_FETCH_LIMIT",
    "ASSESSMENT_API_BASE_URL",
    "MINI_API_BASE_URL",
    "MINI_PUBLIC_BASE_URL",
    "NEXT_PUBLIC_SITE_ORIGIN",
)

# Host-managed (non-Docker) services shown on the dashboard.
# 与 Mini 栈一致：生产环境仅展示，禁止面板启停
HOST_SERVICE_CONTROL_ACTIONS = frozenset({"start", "stop", "restart"})
HOST_SERVICE_CONTROL_BLOCKED_IDS = frozenset({"zhongjian-corp-prod"})

HOST_SERVICES: list[dict[str, Any]] = [
    {
        "id": "zhongjian-corp-local",
        "label": "定制化EAP · local.corp",
        "kind": "systemd-nextjs",
        "unit": "zhongjian-eap-site@local.service",
        "unitPath": "/etc/systemd/system/zhongjian-eap-site@.service",
        "port": 3110,
        "bind": "127.0.0.1",
        "cwd": "EAP_project_site/zhongjian_site",
        "publicUrl": "https://local.corp.eap.ji-psy.com",
        "processCommPrefix": "next-server",
        "requireSystemdParent": True,
        "envFile": "EAP_project_site/zhongjian_site/config/corp-env/.env.local",
        "envKeys": _CORP_ENV_KEYS,
        "controllable": True,
    },
    {
        "id": "zhongjian-corp-dev",
        "label": "定制化EAP · dev.corp",
        "kind": "systemd-nextjs",
        "unit": "zhongjian-eap-site@dev.service",
        "unitPath": "/etc/systemd/system/zhongjian-eap-site@.service",
        "port": 3111,
        "bind": "127.0.0.1",
        "cwd": "EAP_project_site/zhongjian_site",
        "publicUrl": "https://dev.corp.eap.ji-psy.com",
        "processCommPrefix": "next-server",
        "requireSystemdParent": True,
        "envFile": "EAP_project_site/zhongjian_site/config/corp-env/.env.dev",
        "envKeys": _CORP_ENV_KEYS,
        "controllable": True,
    },
    {
        "id": "zhongjian-corp-test",
        "label": "定制化EAP · test.corp",
        "kind": "systemd-nextjs",
        "unit": "zhongjian-eap-site@test.service",
        "unitPath": "/etc/systemd/system/zhongjian-eap-site@.service",
        "port": 3112,
        "bind": "127.0.0.1",
        "cwd": "EAP_project_site/zhongjian_site",
        "publicUrl": "https://test.corp.eap.ji-psy.com",
        "processCommPrefix": "next-server",
        "requireSystemdParent": True,
        "envFile": "EAP_project_site/zhongjian_site/config/corp-env/.env.test",
        "envKeys": _CORP_ENV_KEYS,
        "controllable": True,
    },
    {
        "id": "zhongjian-corp-prod",
        "label": "定制化EAP · corp.eap",
        "kind": "systemd-nextjs",
        "unit": "zhongjian-eap-site@prod.service",
        "unitPath": "/etc/systemd/system/zhongjian-eap-site@.service",
        "port": 3100,
        "bind": "127.0.0.1",
        "cwd": "EAP_project_site/zhongjian_site",
        "publicUrl": "https://corp.eap.ji-psy.com",
        "processCommPrefix": "next-server",
        "requireSystemdParent": True,
        "envFile": "EAP_project_site/zhongjian_site/config/corp-env/.env.prod",
        "envKeys": _CORP_ENV_KEYS,
        "controllable": False,
    },
]


def _host_service_by_id(service_id: str) -> dict[str, Any]:
    for spec in HOST_SERVICES:
        if spec.get("id") == service_id:
            return spec
    raise HTTPException(status_code=404, detail=f"未知主机服务：{service_id}")


def _host_systemctl(*args: str, timeout: int = 60) -> subprocess.CompletedProcess[str]:
    """
    Run systemctl on the host init via nsenter.

    Requires compose `pid: host` + `privileged: true` so the supervisor can
    enter PID 1 namespaces and talk to host systemd.
    """
    cmd = [
        "nsenter",
        "--target",
        "1",
        "--mount",
        "--uts",
        "--ipc",
        "--net",
        "--pid",
        "--",
        "systemctl",
        "--no-pager",
        *args,
    ]
    try:
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        raise HTTPException(
            status_code=500,
            detail="容器内缺少 nsenter，无法操作主机 systemd",
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise HTTPException(status_code=504, detail="systemctl 超时") from exc


def _host_unit_active_state(unit: str) -> str:
    result = _host_systemctl("is-active", unit, timeout=15)
    state = (result.stdout or "").strip().splitlines()
    return state[0] if state else (result.stderr or "").strip() or "unknown"


def _control_host_service(service_id: str, action: str) -> dict[str, Any]:
    service_id = (service_id or "").strip()
    action = (action or "").strip().lower()
    if action not in HOST_SERVICE_CONTROL_ACTIONS:
        raise HTTPException(status_code=400, detail="action 须为 start / stop / restart")
    if service_id in HOST_SERVICE_CONTROL_BLOCKED_IDS:
        raise HTTPException(status_code=403, detail="禁止操作生产 corp 主机服务")

    spec = _host_service_by_id(service_id)
    if not spec.get("controllable", False):
        raise HTTPException(status_code=403, detail="该主机服务不允许面板操作")
    unit = str(spec.get("unit") or "").strip()
    if not unit:
        raise HTTPException(status_code=400, detail="该服务未配置 systemd unit")

    unit_path = HOST_ROOT / str(spec.get("unitPath") or "").lstrip("/")
    if str(spec.get("unitPath") or "") and not unit_path.is_file():
        raise HTTPException(status_code=404, detail=f"缺少 unit 文件：{spec.get('unitPath')}")

    state_before = _host_unit_active_state(unit)
    result = _host_systemctl(action, unit, timeout=90)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip() or f"systemctl {action} 失败"
        raise HTTPException(status_code=502, detail=detail)

    state_after = _host_unit_active_state(unit)
    return {
        "ok": True,
        "serviceId": service_id,
        "label": spec.get("label"),
        "unit": unit,
        "action": action,
        "stateBefore": state_before,
        "stateAfter": state_after,
    }


def _host_proc_net_tcp_text() -> str:
    """
    Read the host network namespace TCP table.

    `/host/proc/net` follows `self/net` (container netns). Use PID 1's netns instead.
    """
    for rel in ("proc/1/net/tcp", "proc/net/tcp"):
        text = _read_proc(rel)
        if text:
            return text
    return ""


def _tcp_line_listens(line: str, port: int, bind: str = "127.0.0.1") -> bool:
    cols = line.split()
    if len(cols) < 4:
        return False
    local = cols[1]  # e.g. 0100007F:0C1C
    state = cols[3]
    if state != "0A":  # TCP_LISTEN
        return False
    if ":" not in local:
        return False
    addr_hex, port_hex = local.split(":", 1)
    if port_hex.upper() != f"{port:04X}":
        return False
    if bind and bind not in ("0.0.0.0", "*"):
        parts = [int(p) for p in bind.split(".")]
        if len(parts) == 4:
            want_addr = "".join(f"{p:02X}" for p in reversed(parts))
            if addr_hex.upper() not in (want_addr, "00000000"):
                return False
    return True


def _ipv4_port_listening(port: int, bind: str = "127.0.0.1") -> bool:
    """Parse host /proc/*/net/tcp for a listening IPv4 socket."""
    text = _host_proc_net_tcp_text()
    if not text:
        return False
    return any(_tcp_line_listens(line, port, bind) for line in text.splitlines()[1:])


def _status_ppid(status_text: str) -> int | None:
    for line in status_text.splitlines():
        if line.startswith("PPid:"):
            try:
                return int(line.split(":", 1)[1].strip())
            except ValueError:
                return None
    return None


def _status_vm_rss_bytes(status_text: str) -> int:
    for line in status_text.splitlines():
        if line.startswith("VmRSS:"):
            parts = line.split()
            if len(parts) >= 2:
                try:
                    return int(parts[1]) * 1024
                except ValueError:
                    return 0
    return 0


def _read_memory_current(path: Path) -> int | None:
    try:
        raw = path.read_text(encoding="utf-8", errors="replace").strip()
        if not raw:
            return None
        return max(0, int(raw))
    except (OSError, ValueError):
        return None


def _systemd_unit_cgroup_dirs(unit: str) -> list[Path]:
    """Candidate cgroup v2 dirs for a systemd unit (plain or template instance)."""
    unit = (unit or "").strip()
    if not unit:
        return []
    root = HOST_ROOT / "sys/fs/cgroup/system.slice"
    dirs = [root / unit]
    if "@" in unit:
        base = unit.split("@", 1)[0]
        # Directory name uses systemd escaping: '-' → '\x2d' (literal four chars).
        escaped = base.replace("-", r"\x2d")
        dirs.append(root / f"system-{escaped}.slice" / unit)
    return dirs


def _systemd_unit_memory_bytes(unit: str) -> tuple[int | None, str | None]:
    for directory in _systemd_unit_cgroup_dirs(unit):
        value = _read_memory_current(directory / "memory.current")
        if value is not None:
            try:
                rel = directory.relative_to(HOST_ROOT)
                shown = f"/{rel.as_posix()}"
            except ValueError:
                shown = str(directory)
            return value, shown
    return None, None


def _systemd_unit_pids(unit: str) -> list[int]:
    for directory in _systemd_unit_cgroup_dirs(unit):
        procs = directory / "cgroup.procs"
        try:
            text = procs.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        pids: list[int] = []
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                pids.append(int(line))
            except ValueError:
                continue
        if pids:
            return pids
    return []


def _sum_pids_rss_bytes(pids: list[int]) -> tuple[int, int]:
    total = 0
    counted = 0
    for pid in pids:
        try:
            status = (HOST_ROOT / "proc" / str(pid) / "status").read_text(
                encoding="utf-8", errors="replace"
            )
        except OSError:
            continue
        rss = _status_vm_rss_bytes(status)
        if rss > 0:
            total += rss
            counted += 1
    return total, counted


def _docker_container_memory_bytes(container_id: str) -> int | None:
    cid = (container_id or "").strip()
    if not cid:
        return None
    full = cid.removeprefix("sha256:")
    root = HOST_ROOT / "sys/fs/cgroup/system.slice"
    # Prefer full id; also try short prefixes for robustness.
    candidates = [full]
    if len(full) > 12:
        candidates.append(full[:12])
    for item in candidates:
        value = _read_memory_current(root / f"docker-{item}.scope" / "memory.current")
        if value is not None:
            return value
    # Fallback: scan docker-*.scope names that start with the id.
    try:
        entries = list(root.iterdir())
    except OSError:
        return None
    needle = f"docker-{full}"
    for entry in entries:
        name = entry.name
        if name.startswith(needle) and name.endswith(".scope"):
            value = _read_memory_current(entry / "memory.current")
            if value is not None:
                return value
    return None


def _service_memory_payload(
    *,
    unit: str | None = None,
    fallback_pids: list[int] | None = None,
) -> dict[str, Any]:
    """Total memory for a service: prefer systemd cgroup, else sum process RSS."""
    source = None
    rss_bytes: int | None = None
    process_count = 0
    if unit:
        rss_bytes, cgroup_path = _systemd_unit_memory_bytes(unit)
        if rss_bytes is not None:
            source = "cgroup"
            pids = _systemd_unit_pids(unit)
            process_count = len(pids)
            return {
                "rssBytes": rss_bytes,
                "source": source,
                "processCount": process_count,
                "cgroup": cgroup_path,
            }
        fallback_pids = fallback_pids or _systemd_unit_pids(unit)
    if fallback_pids:
        total, counted = _sum_pids_rss_bytes(fallback_pids)
        if counted:
            return {
                "rssBytes": total,
                "source": "proc-rss",
                "processCount": counted,
                "cgroup": None,
            }
    return {
        "rssBytes": None,
        "source": None,
        "processCount": 0,
        "cgroup": None,
    }


def _proc_snapshot(pid: int) -> dict[str, Any] | None:
    entry = HOST_ROOT / "proc" / str(pid)
    try:
        comm = (entry / "comm").read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    cmdline = ""
    try:
        raw = (entry / "cmdline").read_bytes()
        cmdline = raw.replace(b"\x00", b" ").decode("utf-8", errors="replace").strip()
    except OSError:
        pass
    return {
        "pid": pid,
        "comm": comm,
        "cmdline": (cmdline or comm)[:240],
    }


def _find_host_process(
    *,
    comm_prefix: str | None = None,
    require_systemd_parent: bool = False,
    prefer_pids: list[int] | None = None,
) -> dict[str, Any] | None:
    """
    Locate a host process by /proc/*/comm (+ optional PPid==1).

    cwd/environ/fd are often EACCES from the supervisor container; comm/status are readable.
    Prefer pids from the unit cgroup when provided (multi-instance next-server).
    """
    if prefer_pids:
        prefix = (comm_prefix or "").lower()
        for pid in prefer_pids:
            snap = _proc_snapshot(pid)
            if not snap:
                continue
            if prefix and not str(snap.get("comm") or "").lower().startswith(prefix):
                continue
            return snap
        # Fall back to any live pid in the unit cgroup.
        for pid in prefer_pids:
            snap = _proc_snapshot(pid)
            if snap:
                return snap

    if not comm_prefix:
        return None
    proc_root = HOST_ROOT / "proc"
    if not proc_root.is_dir():
        return None
    prefix = comm_prefix.lower()
    try:
        entries = list(proc_root.iterdir())
    except OSError:
        return None
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            comm = (entry / "comm").read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        if not comm.lower().startswith(prefix):
            continue
        if require_systemd_parent:
            try:
                status = (entry / "status").read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if _status_ppid(status) != 1:
                continue
        snap = _proc_snapshot(int(entry.name))
        if snap:
            return snap
    return None


def _host_env_summary(rel_path: str, keys: tuple[str, ...]) -> dict[str, Any]:
    path = MINI_PROGRAM_ROOT / rel_path
    exists = path.is_file()
    values = _parse_env_file(path) if exists else {}
    summary = {k: values[k] for k in keys if k in values and values[k]}
    return {
        "path": str(path),
        "exists": exists,
        "summary": summary,
    }


def _host_services_metrics() -> dict[str, Any]:
    services: list[dict[str, Any]] = []
    for spec in HOST_SERVICES:
        port = int(spec["port"])
        bind = str(spec.get("bind") or "127.0.0.1")
        unit = str(spec.get("unit") or "")
        unit_pids = _systemd_unit_pids(unit) if unit else []
        listening = _ipv4_port_listening(port, bind)
        proc = _find_host_process(
            comm_prefix=str(spec.get("processCommPrefix") or "") or None,
            require_systemd_parent=bool(spec.get("requireSystemdParent")),
            prefer_pids=unit_pids or None,
        )
        unit_path = HOST_ROOT / str(spec.get("unitPath") or "").lstrip("/")
        unit_exists = unit_path.is_file() if str(spec.get("unitPath") or "") else False
        env_info = _host_env_summary(str(spec.get("envFile") or ""), tuple(spec.get("envKeys") or ()))
        memory = _service_memory_payload(
            unit=unit or None,
            fallback_pids=unit_pids or ([proc["pid"]] if proc and proc.get("pid") else None),
        )

        if listening and proc:
            state = "running"
            health = "up"
        elif listening:
            state = "listening"
            health = "up"
        elif proc:
            state = "process-only"
            health = "degraded"
        else:
            state = "stopped"
            health = "down"

        controllable = bool(spec.get("controllable")) and bool(unit) and (
            str(spec.get("id") or "") not in HOST_SERVICE_CONTROL_BLOCKED_IDS
        )
        services.append(
            {
                "id": spec["id"],
                "label": spec["label"],
                "kind": spec.get("kind") or "host",
                "unit": spec.get("unit"),
                "unitExists": unit_exists,
                "port": port,
                "bind": bind,
                "listening": listening,
                "state": state,
                "health": health,
                "publicUrl": spec.get("publicUrl"),
                "cwd": spec.get("cwd"),
                "process": proc,
                "memory": memory,
                "envFile": env_info,
                "controllable": controllable,
            }
        )

    running = sum(1 for s in services if s.get("health") == "up")
    memory_total = sum(
        int(s.get("memory", {}).get("rssBytes") or 0)
        for s in services
        if s.get("memory", {}).get("rssBytes") is not None
    )
    return {
        "timestamp": time.time(),
        "summary": {
            "serviceCount": len(services),
            "healthyCount": running,
            "memoryBytes": memory_total,
        },
        "services": services,
    }


@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/api/metrics/system")
def metrics_system(_: None = Depends(_require_token)) -> dict[str, Any]:
    return _system_metrics()


@app.get("/api/metrics/docker")
def metrics_docker(_: None = Depends(_require_token)) -> dict[str, Any]:
    return _docker_metrics()


@app.post("/api/docker/images/delete")
def delete_docker_image(
    payload: DeleteImageRequest,
    _: None = Depends(_require_token),
) -> dict[str, Any]:
    ref = (payload.ref or "").strip()
    if not ref or ref.startswith("<none>"):
        raise HTTPException(status_code=400, detail="无效的镜像引用")
    return _delete_image_ref(ref, image_id=(payload.imageId or "").strip())


@app.post("/api/docker/images/prune-stale")
def prune_stale_docker_images(
    payload: PruneStaleImagesRequest,
    _: None = Depends(_require_token),
) -> dict[str, Any]:
    if not payload.confirm:
        raise HTTPException(status_code=400, detail="请确认后执行（confirm=true）")
    try:
        _containers, images, _meta = _list_image_rows()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    candidates = _stale_mini_image_candidates(images)
    deleted: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for img in candidates:
        ref = str(img.get("ref") or "")
        image_id = str(img.get("imageId") or "")
        if img.get("running"):
            skipped.append({"ref": ref, "reason": "running"})
            continue
        try:
            deleted.append(_delete_image_ref(ref, image_id=image_id))
        except HTTPException as exc:
            skipped.append({"ref": ref, "reason": exc.detail})
        except Exception as exc:  # noqa: BLE001
            skipped.append({"ref": ref, "reason": str(exc)})

    return {
        "ok": True,
        "keepOlder": STALE_IMAGE_KEEP_OLDER,
        "candidateCount": len(candidates),
        "deletedCount": len(deleted),
        "skippedCount": len(skipped),
        "deleted": deleted,
        "skipped": skipped,
    }


@app.post("/api/docker/mini-stacks/control")
def control_mini_stack_service(
    payload: MiniStackControlRequest,
    _: None = Depends(_require_token),
) -> dict[str, Any]:
    return _control_mini_stack_service(payload.env, payload.service, payload.action)


@app.get("/api/metrics/host-services")
def metrics_host_services(_: None = Depends(_require_token)) -> dict[str, Any]:
    return _host_services_metrics()


@app.post("/api/host-services/control")
def control_host_service(
    payload: HostServiceControlRequest,
    _: None = Depends(_require_token),
) -> dict[str, Any]:
    return _control_host_service(payload.serviceId, payload.action)


@app.get("/api/metrics/database")
def metrics_database(_: None = Depends(_require_token)) -> dict[str, Any]:
    return _database_metrics()


@app.get("/api/metrics/modes")
def metrics_modes(_: None = Depends(_require_token)) -> dict[str, Any]:
    return _env_runtime_modes()


@app.get("/api/metrics/logins")
def metrics_logins(_: None = Depends(_require_token)) -> dict[str, Any]:
    return _recent_logins(LOGIN_LIMIT)


@app.get("/api/metrics/security")
def metrics_security(_: None = Depends(_require_token)) -> dict[str, Any]:
    return collect_security_metrics(docker_api_get=_docker_api_get)


@app.get("/api/metrics/business")
def metrics_business(_: None = Depends(_require_token)) -> dict[str, Any]:
    return _business_overview()


@app.get("/api/metrics/live")
def metrics_live(_: None = Depends(_require_token)) -> dict[str, Any]:
    """Lightweight 1Hz-friendly host metrics for the load-test dashboard."""
    return get_loadtest_engine(str(HOST_ROOT)).live_metrics()


def _loadtest_scales() -> list[dict[str, Any]]:
    try:
        return loadtest_scale_catalog()
    except Exception:
        return []


@app.get("/api/loadtest/meta")
def loadtest_meta(_: None = Depends(_require_token)) -> dict[str, Any]:
    engine = get_loadtest_engine(str(HOST_ROOT))
    status = engine.status()
    return {
        "env": "test",
        "generatorEnabled": onbox_generator_enabled(),
        "targets": engine.targets(),
        "presets": engine.presets(),
        "defaultTargetIds": engine.default_target_ids(),
        "corpSlug": status.get("corpSlug"),
        "scales": _loadtest_scales(),
        "limits": status["limits"],
        "thresholds": status.get("thresholds") or {},
        "status": status,
        "reports": list_loadtest_reports(limit=10),
    }


@app.get("/api/loadtest/status")
def loadtest_status(_: None = Depends(_require_token)) -> dict[str, Any]:
    return get_loadtest_engine(str(HOST_ROOT)).status()


@app.post("/api/loadtest/start")
def loadtest_start(
    payload: LoadTestStartRequest,
    _: None = Depends(_require_token),
) -> dict[str, Any]:
    _refuse_onbox_generator()
    engine = get_loadtest_engine(str(HOST_ROOT))
    try:
        return engine.start(
            target_ids=list(payload.targetIds or []),
            workers=payload.workers,
            rps=payload.rps,
            duration_sec=payload.durationSec,
            preset=payload.preset,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/api/loadtest/stop")
def loadtest_stop(_: None = Depends(_require_token)) -> dict[str, Any]:
    return get_loadtest_engine(str(HOST_ROOT)).stop("手动停止")


@app.get("/api/loadtest/sweep")
def loadtest_sweep_status(_: None = Depends(_require_token)) -> dict[str, Any]:
    return get_loadtest_engine(str(HOST_ROOT)).sweep_status()


@app.post("/api/loadtest/sweep/start")
def loadtest_sweep_start(
    payload: LoadTestSweepStartRequest,
    _: None = Depends(_require_token),
) -> dict[str, Any]:
    _refuse_onbox_generator()
    engine = get_loadtest_engine(str(HOST_ROOT))
    try:
        return engine.start_sweep(
            target_ids=list(payload.targetIds or []),
            concurrency_levels=list(payload.concurrencyLevels or []),
            duration_sec=payload.durationSec,
            rps_factor=payload.rpsFactor,
            backend_workers=payload.backendWorkers,
            label=payload.label,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/api/loadtest/sweep/stop")
def loadtest_sweep_stop(_: None = Depends(_require_token)) -> dict[str, Any]:
    return get_loadtest_engine(str(HOST_ROOT)).stop_sweep("扫档手动停止")


@app.post("/api/loadtest/sweep/upload")
def loadtest_sweep_upload(
    payload: LoadTestSweepUploadRequest,
    _: None = Depends(_require_token),
) -> dict[str, Any]:
    """接收本机 session-load 扫档 JSON，落盘后可在折线历史里加载。"""
    try:
        return save_uploaded_sweep(payload.model_dump(exclude_none=True))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/loadtest/sweep/{sweep_id}")
def loadtest_sweep_detail(
    sweep_id: str,
    _: None = Depends(_require_token),
) -> dict[str, Any]:
    try:
        return get_loadtest_engine(str(HOST_ROOT)).get_sweep(sweep_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/loadtest/provision")
def loadtest_provision(
    payload: LoadTestProvisionRequest,
    _: None = Depends(_require_token),
) -> dict[str, Any]:
    """只在 test 库准备压测企业和人员账号，不发请求。"""
    try:
        fixture = ensure_corp_fixture(force=True, account_count=payload.accounts)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"准备压测账号失败：{exc}") from exc
    return public_fixture_view(fixture)


@app.get("/api/loadtest/runs")
def loadtest_open_runs(_: None = Depends(_require_token)) -> dict[str, Any]:
    """压测企业里尚未清理的 runId。进度行或未软删答卷里出现过的都算。"""
    try:
        items = list_open_loadtest_runs()
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"读取待清理运行失败：{exc}") from exc
    return {"items": items}


@app.post("/api/loadtest/cleanup")
def loadtest_cleanup(
    payload: LoadTestCleanupRequest,
    _: None = Depends(_require_token),
) -> dict[str, Any]:
    run_id = payload.runId.strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{4,64}", run_id):
        raise HTTPException(status_code=400, detail="runId 只能包含字母、数字、下划线和短横线")
    try:
        return cleanup_corp_run(run_id)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"清理失败：{exc}") from exc


@app.post("/api/loadtest/reports/session")
def loadtest_session_report(
    payload: LoadTestSessionReportRequest,
    _: None = Depends(_require_token),
) -> dict[str, Any]:
    """接收电脑上 session-load 传来的耗时报告，和主机曲线放在同一列表。"""
    try:
        return save_uploaded_session_report(
            detail_markdown=payload.detailMarkdown,
            brief_markdown=payload.briefMarkdown,
            verdict=payload.verdict,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/loadtest/reports")
def loadtest_reports(_: None = Depends(_require_token)) -> dict[str, Any]:
    return {"items": list_loadtest_reports(limit=50)}


@app.get("/api/loadtest/reports/{filename}")
def loadtest_report_detail(
    filename: str,
    _: None = Depends(_require_token),
) -> dict[str, Any]:
    try:
        return read_loadtest_report(filename)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/api/loadtest/reports/{filename}/download")
def loadtest_report_download(
    filename: str,
    _: None = Depends(_require_token),
) -> FileResponse:
    try:
        path = resolve_loadtest_report_path(filename)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return FileResponse(
        path,
        media_type="text/markdown; charset=utf-8",
        filename=filename,
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


@app.get("/")
def index() -> FileResponse:
    return FileResponse(
        STATIC_DIR / "index.html",
        headers={
            "Cache-Control": "no-store, max-age=0, must-revalidate",
            "Pragma": "no-cache",
        },
    )


@app.get("/loadtest")
def loadtest_page() -> FileResponse:
    return FileResponse(
        STATIC_DIR / "loadtest.html",
        headers={
            "Cache-Control": "no-store, max-age=0, must-revalidate",
            "Pragma": "no-cache",
        },
    )


if STATIC_DIR.is_dir():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
