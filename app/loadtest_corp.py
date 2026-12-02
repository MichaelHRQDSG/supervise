"""Prepare / cleanup dedicated test-corp fixtures for real hot-path load tests."""

from __future__ import annotations

import json
import os
import re
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import bcrypt
import pymssql

# Fixed dedicated enterprise — never reuse the real 广厦心安 slug.
LOADTEST_ENTERPRISE_ID = "a11ce57c0ad7e5710000000000000001"
LOADTEST_SLUG = "loadtestcorppressuresuite01"
LOADTEST_SITE_NAME = "压测专用站"
LOADTEST_COMPANY_NAME = "Supervisor LoadTest"
LOADTEST_USERNAME_PREFIX = "ltuser"
LOADTEST_PASSWORD = os.environ.get("LOADTEST_CORP_PASSWORD", "LoadTest#2026!")
# 每人一行进度。同时会话和账号数共用这个上限。
MAX_CORP_ACCOUNTS = 1000
LOADTEST_ACCOUNT_COUNT = max(1, min(int(os.environ.get("LOADTEST_CORP_ACCOUNTS", "20")), MAX_CORP_ACCOUNTS))
LOADTEST_ASSESSMENT_ID = os.environ.get("LOADTEST_CORP_ASSESSMENT_ID", "swls").strip() or "swls"
CONSENT_VERSION = os.environ.get("LOADTEST_CONSENT_VERSION", "2026-01").strip() or "2026-01"
PUBLIC_ORIGIN = "https://test.corp.eap.ji-psy.com"

_lock = threading.RLock()
_cached: dict[str, Any] | None = None


def _assessment_data_dir() -> Path:
    for candidate in (
        os.environ.get("LOADTEST_ASSESSMENT_DATA_DIR", "").strip(),
        "/data/loadtest-assessment-data",
        "/mini_program/shared/test/assessment-data",
        "/host/data/mini_program/shared/test/assessment-data",
    ):
        if not candidate:
            continue
        path = Path(candidate)
        if path.is_dir():
            return path
    return Path("/data/loadtest-assessment-data")


def _enterprises_path() -> Path:
    return _assessment_data_dir() / "enterprises.json"


def _db_config() -> dict[str, str]:
    mini = Path(os.environ.get("MINI_PROGRAM_ROOT", "/mini_program"))
    env_path = mini / "environments/test/test.env"
    data: dict[str, str] = {}
    try:
        for line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
            raw = line.strip()
            if not raw or raw.startswith("#") or "=" not in raw:
                continue
            key, value = raw.split("=", 1)
            data[key.strip()] = value.strip().strip('"').strip("'")
    except OSError:
        pass
    return {
        "server": os.environ.get("DB_SERVER_TEST")
        or os.environ.get("LOADTEST_DB_SERVER")
        or "mini-test-mssql-1",
        "user": os.environ.get("DB_USER_TEST") or data.get("DB_USER", "mini_test_app"),
        "password": os.environ.get("DB_PASSWORD_TEST") or data.get("DB_PASSWORD", ""),
        "database": os.environ.get("DB_NAME_TEST") or data.get("DB_NAME", "lxxlBuild_test"),
    }


def _connect():
    cfg = _db_config()
    if not cfg["password"]:
        raise RuntimeError("test 库密码未配置，无法准备压测账号")
    return pymssql.connect(
        server=cfg["server"],
        user=cfg["user"],
        password=cfg["password"],
        database=cfg["database"],
        login_timeout=int(os.environ.get("DB_CONNECT_TIMEOUT", "5")),
        as_dict=True,
    )


def _hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp-{uuid.uuid4().hex}")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def _read_enterprises() -> list[dict[str, Any]]:
    path = _enterprises_path()
    if not path.exists():
        return []
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, list):
        return raw
    if isinstance(raw, dict) and isinstance(raw.get("enterprises"), list):
        return list(raw["enterprises"])
    return []


def _resolve_assessment(assessment_id: str) -> tuple[str, int, dict[str, str]]:
    data_dir = _assessment_data_dir()
    index_path = data_dir / "index.json"
    index = json.loads(index_path.read_text(encoding="utf-8"))
    meta = (index.get("assessments") or {}).get(assessment_id) or {}
    version = int(meta.get("publishedVersion") or 0)
    if version < 1:
        raise RuntimeError(f"量表 {assessment_id} 未发布，无法用于压测交卷")
    definition = json.loads(
        (data_dir / "published" / assessment_id / f"v{version}.json").read_text(encoding="utf-8")
    )
    answers: dict[str, str] = {}
    for question in definition.get("questions") or []:
        qid = str(question.get("id") or "")
        options = question.get("options") or []
        if not qid or not options:
            continue
        # Prefer middle option when available to avoid all-extreme scoring edge cases.
        pick = options[len(options) // 2]
        oid = str(pick.get("id") or "")
        if oid:
            answers[qid] = oid
    if not answers:
        raise RuntimeError(f"量表 {assessment_id} 无可用选项，无法构造答卷")
    return assessment_id, version, answers


def loadtest_scale_catalog() -> list[dict[str, Any]]:
    """当前压测企业会按这个顺序作答的已发布量表。只返回名称和可作答题数。"""
    data_dir = _assessment_data_dir()
    index: dict[str, Any] = {}
    index_path = data_dir / "index.json"
    if index_path.is_file():
        try:
            loaded = json.loads(index_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            loaded = {}
        if isinstance(loaded, dict):
            index = loaded
    listed = index.get("assessments") if isinstance(index.get("assessments"), dict) else {}
    catalog: list[dict[str, Any]] = []
    for assessment_id in configured_assessment_ids():
        meta = listed.get(assessment_id) if isinstance(listed.get(assessment_id), dict) else {}
        title = str(meta.get("title") or assessment_id)
        version = int(meta.get("publishedVersion") or 0)
        question_count = 0
        definition_path = data_dir / "published" / assessment_id / f"v{version}.json"
        if version >= 1 and definition_path.is_file():
            try:
                definition = json.loads(definition_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                definition = {}
            if isinstance(definition, dict):
                title = str(definition.get("title") or title)
                for question in definition.get("questions") or []:
                    if not isinstance(question, dict):
                        continue
                    options = question.get("options") or []
                    if not str(question.get("id") or "") or not options:
                        continue
                    pick = options[len(options) // 2]
                    if isinstance(pick, dict) and str(pick.get("id") or ""):
                        question_count += 1
        catalog.append(
            {
                "id": assessment_id,
                "title": title,
                "questionCount": question_count,
                "published": version >= 1 and question_count > 0,
            }
        )
    return catalog


def configured_assessment_ids() -> list[str]:
    """套卷优先。未配置多张量表时，退回单张 LOADTEST_CORP_ASSESSMENT_ID。"""
    raw = os.environ.get("LOADTEST_CORP_ASSESSMENT_IDS", "").strip()
    if raw:
        ids = []
        for part in raw.split(","):
            item = part.strip()
            if item and item not in ids:
                ids.append(item)
        if ids:
            return ids
    single = os.environ.get("LOADTEST_CORP_ASSESSMENT_ID", LOADTEST_ASSESSMENT_ID).strip() or "swls"
    return [single]


def clamp_account_count(count: int) -> int:
    return max(1, min(int(count), MAX_CORP_ACCOUNTS))


def _ensure_enterprise_json(assessment_ids: list[str]) -> dict[str, Any]:
    path = _enterprises_path()
    items = _read_enterprises()
    now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    url = f"{PUBLIC_ORIGIN}/{LOADTEST_SLUG}/onboarding"
    ids = [str(item).strip() for item in assessment_ids if str(item).strip()]
    existing = next((item for item in items if item.get("id") == LOADTEST_ENTERPRISE_ID), None)
    payload = {
        "id": LOADTEST_ENTERPRISE_ID,
        "url": url,
        "slug": LOADTEST_SLUG,
        "assessmentIds": ids,
        "assessmentTitles": {},
        "siteName": LOADTEST_SITE_NAME,
        "companyName": LOADTEST_COMPANY_NAME,
        "logoUrl": "/static/uploads/eap-default-logo.png",
        "slogan": "仅用于 supervisor 压测，请勿人工填写",
        "employeeInfoFields": [],
        "hideConsultation": True,
        "hideLibrary": True,
        "updatedAt": now,
    }
    if existing:
        existing.update(payload)
        if not existing.get("createdAt"):
            existing["createdAt"] = now
        result = existing
    else:
        payload["createdAt"] = now
        items.append(payload)
        result = payload
    # Drop accidental duplicate slug pointing elsewhere.
    items = [
        item
        for item in items
        if not (
            str(item.get("slug") or "") == LOADTEST_SLUG
            and str(item.get("id") or "") != LOADTEST_ENTERPRISE_ID
        )
    ]
    # Ensure our enterprise present after filter.
    if not any(item.get("id") == LOADTEST_ENTERPRISE_ID for item in items):
        items.append(result)
    _atomic_write_json(path, items)
    return dict(result)


def _ensure_personnel(count: int) -> list[dict[str, Any]]:
    accounts: list[dict[str, Any]] = []
    password_hash = _hash_password(LOADTEST_PASSWORD)
    conn = _connect()
    try:
        cur = conn.cursor()
        for index in range(1, count + 1):
            username = f"{LOADTEST_USERNAME_PREFIX}{index:03d}"
            cur.execute(
                """
                SELECT TOP 1 Id, Username, Role
                FROM EnterpriseSitePersonnel
                WHERE EnterpriseId=%s AND Username=%s
                """,
                (LOADTEST_ENTERPRISE_ID, username),
            )
            row = cur.fetchone()
            if row:
                cur.execute(
                    """
                    UPDATE EnterpriseSitePersonnel
                    SET EnterpriseSlug=%s,
                        PasswordHash=%s,
                        PasswordExport=%s,
                        Role='employee',
                        UpdatedAt=SYSUTCDATETIME()
                    WHERE Id=%s
                    """,
                    (LOADTEST_SLUG, password_hash, LOADTEST_PASSWORD, int(row["Id"])),
                )
                accounts.append(
                    {
                        "id": int(row["Id"]),
                        "username": username,
                        "password": LOADTEST_PASSWORD,
                    }
                )
                continue
            cur.execute(
                """
                INSERT INTO EnterpriseSitePersonnel
                    (EnterpriseId, EnterpriseSlug, Role, Username, PasswordHash, PasswordExport,
                     Phone, EmpNo, RealName, CreatedAt)
                VALUES
                    (%s, %s, 'employee', %s, %s, %s, '', %s, N'压测账号', SYSUTCDATETIME())
                """,
                (
                    LOADTEST_ENTERPRISE_ID,
                    LOADTEST_SLUG,
                    username,
                    password_hash,
                    LOADTEST_PASSWORD,
                    f"{index:05d}",
                ),
            )
            cur.execute(
                """
                SELECT TOP 1 Id
                FROM EnterpriseSitePersonnel
                WHERE EnterpriseId=%s AND Username=%s
                ORDER BY Id DESC
                """,
                (LOADTEST_ENTERPRISE_ID, username),
            )
            inserted = cur.fetchone()
            if not inserted:
                raise RuntimeError(f"创建压测账号失败：{username}")
            accounts.append(
                {
                    "id": int(inserted["Id"]),
                    "username": username,
                    "password": LOADTEST_PASSWORD,
                }
            )
        conn.commit()
    finally:
        conn.close()
    return accounts


def ensure_corp_fixture(
    *,
    force: bool = False,
    account_count: int | None = None,
    assessment_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Ensure dedicated enterprise + personnel exist; cache in-process.

    account_count 只决定建多少个互不共用的人员账号，不会在这台机器上发请求。
    """
    global _cached
    count = clamp_account_count(LOADTEST_ACCOUNT_COUNT if account_count is None else account_count)
    ids = [str(item).strip() for item in (assessment_ids or configured_assessment_ids()) if str(item).strip()]
    if not ids:
        raise RuntimeError("未配置压测量表")
    with _lock:
        if _cached is not None and not force:
            cached_ids = list(_cached.get("assessmentIds") or [])
            cached_count = len(_cached.get("accounts") or [])
            if cached_ids == ids and cached_count == count:
                return dict(_cached)
        resolved = [_resolve_assessment(item) for item in ids]
        _ensure_enterprise_json([item[0] for item in resolved])
        accounts = _ensure_personnel(count)
        first_id, first_version, first_answers = resolved[0]
        fixture = {
            "enterpriseId": LOADTEST_ENTERPRISE_ID,
            "slug": LOADTEST_SLUG,
            "siteName": LOADTEST_SITE_NAME,
            "origin": PUBLIC_ORIGIN,
            "assessmentId": first_id,
            "assessmentVersion": first_version,
            "answers": first_answers,
            "assessmentIds": [item[0] for item in resolved],
            "assessments": [
                {"id": item_id, "version": version, "answers": answers}
                for item_id, version, answers in resolved
            ],
            "consentVersion": CONSENT_VERSION,
            "accounts": accounts,
            "password": LOADTEST_PASSWORD,
        }
        _cached = fixture
        return dict(fixture)


def public_fixture_view(fixture: dict[str, Any]) -> dict[str, Any]:
    """账号准备结果。不带回密码。"""
    accounts = list(fixture.get("accounts") or [])
    usernames = [str(item.get("username") or "") for item in accounts if item.get("username")]
    slug = str(fixture.get("slug") or LOADTEST_SLUG)
    return {
        "slug": slug,
        "enterpriseId": fixture.get("enterpriseId"),
        "origin": PUBLIC_ORIGIN,
        "onboardingPath": f"/{slug}/onboarding",
        "accountCount": len(usernames),
        "usernameFrom": usernames[0] if usernames else "",
        "usernameTo": usernames[-1] if usernames else "",
        "assessmentIds": list(fixture.get("assessmentIds") or []),
        "maxAccounts": MAX_CORP_ACCOUNTS,
    }


def build_submit_body(fixture: dict[str, Any], *, run_id: str, visitor_key: str) -> dict[str, Any]:
    return {
        "visitorKey": visitor_key,
        "employeeInfo": {
            "_loadtest": True,
            "_loadtestRunId": run_id,
            "name": "压测用户",
            "empNo": "LT0001",
        },
        "reports": [
            {
                "clientSubmissionId": str(uuid.uuid4()),
                "assessmentId": fixture["assessmentId"],
                "assessmentVersion": int(fixture["assessmentVersion"]),
                "answers": dict(fixture["answers"]),
            }
        ],
    }


def build_progress_body(fixture: dict[str, Any], *, run_id: str) -> dict[str, Any]:
    scale_id = str(fixture["assessmentId"])
    return {
        "step": "scale",
        "activeScaleId": scale_id,
        "answersByScale": {scale_id: dict(fixture["answers"])},
        "basicInfo": {"_loadtest": True, "_loadtestRunId": run_id, "name": "压测用户"},
        "completedScaleIds": [],
        "resultsByScale": {},
        "status": "in_progress",
    }


_RUN_ID_RE = re.compile(r'"_loadtestRunId"\s*:\s*"([A-Za-z0-9_-]{4,64})"')


def _note_open_run(found: dict[str, dict[str, Any]], run_id: str, *, progress: int, reports: int, when: Any) -> None:
    item = found.get(run_id)
    if item is None:
        item = {"runId": run_id, "progressRows": 0, "reports": 0, "latestAt": "", "_ts": 0.0}
        found[run_id] = item
    item["progressRows"] += progress
    item["reports"] += reports
    stamp = when.timestamp() if hasattr(when, "timestamp") else 0.0
    if stamp >= float(item["_ts"]):
        item["_ts"] = stamp
        item["latestAt"] = when.isoformat(sep=" ", timespec="seconds") if hasattr(when, "isoformat") else ""


def list_open_loadtest_runs(limit: int = 30) -> list[dict[str, Any]]:
    """返回仍有进度或未软删答卷的压测 runId，最近更新的排在前面。"""
    found: dict[str, dict[str, Any]] = {}
    conn = _connect()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT BasicInfoJson, UpdatedAt
            FROM EnterpriseOnboardingProgress
            WHERE EnterpriseId=%s OR EnterpriseSlug=%s
            """,
            (LOADTEST_ENTERPRISE_ID, LOADTEST_SLUG),
        )
        for row in cur.fetchall() or []:
            match = _RUN_ID_RE.search(str(row.get("BasicInfoJson") or ""))
            if not match:
                continue
            _note_open_run(found, match.group(1), progress=1, reports=0, when=row.get("UpdatedAt"))
        cur.execute(
            """
            SELECT DemographicAnswers, CompletedAt, CreatedAt
            FROM AppAssessmentReport
            WHERE DeletedAt IS NULL
              AND DemographicAnswers LIKE %s
            """,
            ("%_loadtestRunId%",),
        )
        for row in cur.fetchall() or []:
            match = _RUN_ID_RE.search(str(row.get("DemographicAnswers") or ""))
            if not match:
                continue
            _note_open_run(
                found,
                match.group(1),
                progress=0,
                reports=1,
                when=row.get("CompletedAt") or row.get("CreatedAt"),
            )
    finally:
        conn.close()
    items = sorted(found.values(), key=lambda item: float(item["_ts"]), reverse=True)[: max(1, limit)]
    for item in items:
        item.pop("_ts", None)
    return items


def cleanup_corp_run(run_id: str) -> dict[str, int]:
    """Remove loadtest-tagged reports / progress for this run. Keep personnel accounts."""
    if not run_id:
        return {"reportsDeleted": 0, "progressDeleted": 0, "accountsTouched": 0}
    marker = f'"_loadtestRunId": "{run_id}"'
    marker_alt = f'"_loadtestRunId":"{run_id}"'
    conn = _connect()
    reports_deleted = 0
    progress_deleted = 0
    accounts_touched = 0
    try:
        cur = conn.cursor()
        # Soft-delete assessment reports created by this run.
        cur.execute(
            """
            UPDATE AppAssessmentReport
            SET DeletedAt = SYSUTCDATETIME()
            WHERE DeletedAt IS NULL
              AND (
                    DemographicAnswers LIKE %s
                 OR DemographicAnswers LIKE %s
              )
            """,
            (f"%{marker}%", f"%{marker_alt}%"),
        )
        reports_deleted = int(cur.rowcount or 0)

        cur.execute(
            """
            DELETE FROM EnterpriseOnboardingProgress
            WHERE EnterpriseId=%s
               OR EnterpriseSlug=%s
            """,
            (LOADTEST_ENTERPRISE_ID, LOADTEST_SLUG),
        )
        progress_deleted = int(cur.rowcount or 0)

        # Optional: remove orphan visitor accounts created only for this slug if they have
        # no remaining live reports.
        cur.execute(
            """
            SELECT a.Id
            FROM AppAccount a
            WHERE a.PatientSource = 'ENTERPRISE_EAP'
              AND a.PatientSourceDetail = %s
              AND NOT EXISTS (
                    SELECT 1 FROM AppAssessmentReport r
                    WHERE r.AccountId = a.Id AND r.DeletedAt IS NULL
              )
            """,
            (LOADTEST_SLUG[:200],),
        )
        orphan_ids = [int(row["Id"]) for row in (cur.fetchall() or [])]
        for account_id in orphan_ids:
            cur.execute(
                "DELETE FROM AppAssessmentReport WHERE AccountId=%s",
                (account_id,),
            )
            cur.execute("DELETE FROM AppAccount WHERE Id=%s", (account_id,))
            accounts_touched += 1
        conn.commit()
    finally:
        conn.close()
    return {
        "reportsDeleted": reports_deleted,
        "progressDeleted": progress_deleted,
        "accountsTouched": accounts_touched,
    }


def invalidate_cache() -> None:
    global _cached
    with _lock:
        _cached = None
