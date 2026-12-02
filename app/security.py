"""Host network-security inventory for the supervisor dashboard (read-only)."""

from __future__ import annotations

import base64
import hashlib
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

HOST_ROOT = Path(os.environ.get("HOST_ROOT", "/host"))
MINI_PROGRAM_ROOT = Path(os.environ.get("MINI_PROGRAM_ROOT", "/mini_program"))
_BJ = timezone(timedelta(hours=8))

SSH_LOGIN_LIMIT = 40
SSH_FAIL_LIMIT = 40

# Expected /etc/cron.d entries on this host (basename).
_KNOWN_CRON_D = frozenset(
    {
        ".placeholder",
        "certbot",
        "e2scrub_all",
        "sgagenttask",  # Tencent SG agent
        "yunjing",  # Tencent Yunjing
    }
)

# Expected unit basenames under /etc/systemd/system (non-directory).
_KNOWN_SYSTEMD_UNITS = frozenset(
    {
        "dbus-org.freedesktop.ModemManager1.service",
        "dbus-org.freedesktop.resolve1.service",
        "dbus-org.freedesktop.thermald.service",
        "iscsi.service",
        "mini-test-admin.service",
        "mini-test-backend.service",
        "mini-test-eap.service",
        "multipath-tools.service",
        "rc-local.service",
        "snap.lxd.activate.service",
        "snap.lxd.daemon.service",
        "snap.lxd.user-daemon.service",
        "sshd.service",
        "sudo.service",
        "syslog.service",
        "systemd-timesyncd.service",
        "tat_agent.service",
        "vmtoolsd.service",
        "zhongjian-eap-site.service",
        "zhongjian-eap-site@.service",
    }
)

# Expected host listening TCP ports (IPv4) used by this stack / OS.
_KNOWN_LISTEN_PORTS = frozenset(
    {
        22,  # ssh
        80,
        443,
        53,  # systemd-resolved / dns
        3100,  # zhongjian corp Next
        25000,  # supervisor
        8080,
        3000,
        3306,
        1433,
        6379,
        7890,
        7891,
        7892,  # clash
        9090,
        111,  # rpcbind
        25,
        587,
    }
)

_PRIVATE_KEY_MARKERS = (
    b"-----BEGIN OPENSSH PRIVATE KEY-----",
    b"-----BEGIN RSA PRIVATE KEY-----",
    b"-----BEGIN EC PRIVATE KEY-----",
    b"-----BEGIN DSA PRIVATE KEY-----",
    b"-----BEGIN PRIVATE KEY-----",
)

_SUSPICIOUS_NAME_RE = re.compile(
    r"(?i)(?:(?:^|[^a-z0-9])(?:webshell|c99|r57|b374k|backdoor|revshell|meterpreter)"
    r"(?:[^a-z0-9]|$)|(?:^|[^a-z0-9])(?:wso|shell|cmd|eval)(?:\.php)?(?:[^a-z0-9]|$))"
)
_SUSPICIOUS_CONTENT_RE = re.compile(
    r"(?i)(eval\s*\(\s*base64_decode|assert\s*\(\s*\$_(GET|POST|REQUEST)|"
    r"system\s*\(\s*\$_(GET|POST|REQUEST)|passthru\s*\(\s*\$_|"
    r"preg_replace\s*\(.*/e|"
    r"curl\s+[^\n|]*\|\s*(?:ba)?sh|wget\s+[^\n|]*\|\s*(?:ba)?sh|"
    r"bash\s+-i\s+>&\s*/dev/tcp|/dev/tcp/\d|/dev/udp/\d|"
    r"python(?:3)?\s+-c\s+['\"]import\s+socket)"
)

_SKIP_DIR_NAMES = frozenset(
    {
        ".git",
        "node_modules",
        ".pnpm-store",
        "__pycache__",
        ".venv",
        "venv",
        "dist",
        ".next",
        "coverage",
        ".cache",
    }
)

_SSH_ACCEPTED_RE = re.compile(
    r"^(?P<ts>\w{3}\s+\d+\s+\d+:\d+:\d+)\s+\S+\s+sshd\[\d+\]:\s+"
    r"Accepted\s+(?P<method>\S+)\s+for\s+(?P<user>\S+)\s+from\s+(?P<ip>\S+)"
    r"(?:\s+port\s+(?P<port>\d+))?"
)
_SSH_FAILED_RE = re.compile(
    r"^(?P<ts>\w{3}\s+\d+\s+\d+:\d+:\d+)\s+\S+\s+sshd\[\d+\]:\s+"
    r"Failed\s+(?P<method>\S+)\s+for\s+(?:invalid user\s+)?(?P<user>\S+)\s+from\s+(?P<ip>\S+)"
    r"(?:\s+port\s+(?P<port>\d+))?"
)
_SSH_INVALID_RE = re.compile(
    r"^(?P<ts>\w{3}\s+\d+\s+\d+:\d+:\d+)\s+\S+\s+sshd\[\d+\]:\s+"
    r"Invalid user\s+(?P<user>\S+)\s+from\s+(?P<ip>\S+)(?:\s+port\s+(?P<port>\d+))?"
)
_SSH_PAM_FAIL_RE = re.compile(
    r"^(?P<ts>\w{3}\s+\d+\s+\d+:\d+:\d+)\s+\S+\s+sshd\[\d+\]:\s+"
    r"pam_unix\(sshd:auth\):\s+authentication failure;.*\brhost=(?P<ip>\S+)"
    r"(?:\s+user=(?P<user>\S+))?"
)


def _host(path: str | Path) -> Path:
    rel = str(path).lstrip("/")
    return HOST_ROOT / rel


def _read_text(path: Path, *, max_bytes: int | None = None) -> str:
    try:
        if max_bytes is not None:
            with path.open("rb") as fh:
                data = fh.read(max_bytes)
            return data.decode("utf-8", errors="replace")
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _stat_info(path: Path) -> dict[str, Any]:
    try:
        st = path.stat()
    except OSError as exc:
        return {"error": str(exc)}
    mode = st.st_mode & 0o777
    return {
        "mode": oct(mode),
        "modeInt": mode,
        "uid": st.st_uid,
        "gid": st.st_gid,
        "size": st.st_size,
        "mtime": st.st_mtime,
        "mtimeBeijing": datetime.fromtimestamp(st.st_mtime, _BJ).strftime("%Y-%m-%d %H:%M:%S"),
        "worldWritable": bool(mode & 0o002),
        "groupWritable": bool(mode & 0o020),
        "readableByOthers": bool(mode & 0o004),
    }


def _ssh_key_fingerprint(key_b64: str) -> str | None:
    try:
        raw = base64.b64decode(key_b64.encode("ascii"), validate=False)
    except Exception:  # noqa: BLE001
        return None
    digest = hashlib.sha256(raw).digest()
    return "SHA256:" + base64.b64encode(digest).decode("ascii").rstrip("=")


def _parse_authorized_keys(text: str) -> list[dict[str, Any]]:
    keys: list[dict[str, Any]] = []
    for line_no, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        # optional options prefix: command="...",no-port-forwarding ssh-rsa AAAA... comment
        idx = 0
        options = ""
        while idx < len(parts) and not parts[idx].startswith(("ssh-", "ecdsa-", "sk-")):
            # option tokens before key type
            if "=" in parts[idx] or parts[idx] in {
                "no-port-forwarding",
                "no-agent-forwarding",
                "no-X11-forwarding",
                "no-pty",
                "restrict",
                "cert-authority",
            }:
                options = (options + " " + parts[idx]).strip()
                idx += 1
                continue
            break
        if idx >= len(parts):
            keys.append(
                {
                    "line": line_no,
                    "error": "无法解析",
                    "rawPreview": line[:80],
                }
            )
            continue
        key_type = parts[idx]
        key_body = parts[idx + 1] if idx + 1 < len(parts) else ""
        comment = " ".join(parts[idx + 2 :]) if idx + 2 < len(parts) else ""
        fp = _ssh_key_fingerprint(key_body) if key_body else None
        keys.append(
            {
                "line": line_no,
                "type": key_type,
                "comment": comment or "—",
                "fingerprint": fp or "—",
                "options": options or None,
                "keyLengthChars": len(key_body),
            }
        )
    return keys


def _looks_like_private_key(path: Path) -> bool:
    try:
        with path.open("rb") as fh:
            head = fh.read(80)
    except OSError:
        return False
    return any(marker in head for marker in _PRIVATE_KEY_MARKERS)


def _iter_login_homes() -> list[dict[str, Any]]:
    passwd = _read_text(_host("etc/passwd"))
    homes: list[dict[str, Any]] = []
    for line in passwd.splitlines():
        parts = line.split(":")
        if len(parts) < 7:
            continue
        user, _pw, uid_s, _gid, _gecos, home, shell = parts[:7]
        try:
            uid = int(uid_s)
        except ValueError:
            continue
        if user != "root" and uid < 1000:
            continue
        if shell.rsplit("/", 1)[-1] in {"nologin", "false"}:
            continue
        homes.append({"user": user, "uid": uid, "home": home, "shell": shell})
    return homes


def _ssh_keys_inventory() -> dict[str, Any]:
    users: list[dict[str, Any]] = []
    findings: list[dict[str, Any]] = []
    total_auth_keys = 0
    total_private = 0

    for account in _iter_login_homes():
        home = account["home"]
        ssh_dir = _host(f"{home.lstrip('/')}/.ssh")
        entry: dict[str, Any] = {
            "user": account["user"],
            "home": home,
            "sshDir": str(Path(home) / ".ssh"),
            "sshDirExists": False,
            "sshDirStat": None,
            "authorizedKeys": [],
            "authorizedKeysPath": str(Path(home) / ".ssh" / "authorized_keys"),
            "authorizedKeysStat": None,
            "privateKeys": [],
            "publicKeys": [],
            "otherFiles": [],
            "error": None,
        }
        try:
            if not ssh_dir.exists():
                users.append(entry)
                continue
        except OSError as exc:
            entry["error"] = str(exc)
            findings.append(
                {
                    "severity": "medium",
                    "category": "ssh_keys",
                    "title": f"无法访问 {account['user']} 的 .ssh",
                    "detail": str(exc),
                    "path": str(Path(home) / ".ssh"),
                }
            )
            users.append(entry)
            continue

        entry["sshDirExists"] = True
        dir_stat = _stat_info(ssh_dir)
        entry["sshDirStat"] = dir_stat
        if not dir_stat.get("error"):
            mode = int(dir_stat.get("modeInt") or 0)
            if mode & 0o077:
                findings.append(
                    {
                        "severity": "high",
                        "category": "ssh_keys",
                        "title": f"{account['user']} 的 .ssh 目录权限过宽",
                        "detail": f"当前 {dir_stat.get('mode')}，建议 700",
                        "path": entry["sshDir"],
                    }
                )

        try:
            children = sorted(ssh_dir.iterdir(), key=lambda p: p.name)
        except OSError as exc:
            entry["error"] = str(exc)
            users.append(entry)
            continue

        for child in children:
            name = child.name
            rel = str(Path(home) / ".ssh" / name)
            if not child.is_file():
                entry["otherFiles"].append({"name": name, "path": rel, "kind": "dir_or_other"})
                continue
            st = _stat_info(child)
            if name == "authorized_keys" or name.startswith("authorized_keys"):
                text = _read_text(child)
                parsed = _parse_authorized_keys(text)
                total_auth_keys += len(parsed)
                entry["authorizedKeys"] = parsed
                entry["authorizedKeysStat"] = st
                entry["authorizedKeysPath"] = rel
                mode = int(st.get("modeInt") or 0)
                if mode & 0o177:
                    findings.append(
                        {
                            "severity": "high",
                            "category": "ssh_keys",
                            "title": f"{account['user']} authorized_keys 权限过宽",
                            "detail": f"当前 {st.get('mode')}，建议 600",
                            "path": rel,
                        }
                    )
                continue

            if name.endswith(".pub") or name == "known_hosts":
                pub_meta = {
                    "name": name,
                    "path": rel,
                    "stat": st,
                }
                if name.endswith(".pub"):
                    parts = _read_text(child, max_bytes=8192).strip().split()
                    if len(parts) >= 2:
                        pub_meta["type"] = parts[0]
                        pub_meta["fingerprint"] = _ssh_key_fingerprint(parts[1]) or "—"
                        pub_meta["comment"] = " ".join(parts[2:]) or "—"
                entry["publicKeys"].append(pub_meta)
                continue

            if _looks_like_private_key(child) or name in {
                "id_rsa",
                "id_ecdsa",
                "id_ed25519",
                "id_dsa",
            }:
                total_private += 1
                mode = int(st.get("modeInt") or 0)
                severity = None
                if mode & 0o077:
                    severity = "critical"
                elif mode & 0o020 or mode & 0o004:
                    severity = "high"
                priv = {
                    "name": name,
                    "path": rel,
                    "stat": st,
                    "hasPublicSibling": (ssh_dir / f"{name}.pub").is_file(),
                    "permissionOk": not bool(mode & 0o077),
                }
                entry["privateKeys"].append(priv)
                if severity:
                    findings.append(
                        {
                            "severity": severity,
                            "category": "ssh_keys",
                            "title": f"私钥权限不安全：{account['user']}:{name}",
                            "detail": f"当前 {st.get('mode')}，私钥不得对组/其他人可读",
                            "path": rel,
                        }
                    )
                continue

            entry["otherFiles"].append({"name": name, "path": rel, "stat": st, "kind": "file"})

        users.append(entry)

    # sshd_config summary
    sshd_path = _host("etc/ssh/sshd_config")
    sshd_text = _read_text(sshd_path)
    conf: dict[str, str] = {}
    for line in sshd_text.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        key = s.split()[0]
        if key in {
            "Port",
            "PermitRootLogin",
            "PasswordAuthentication",
            "PubkeyAuthentication",
            "ChallengeResponseAuthentication",
            "KbdInteractiveAuthentication",
            "PermitEmptyPasswords",
            "X11Forwarding",
            "AllowUsers",
            "AllowGroups",
            "AuthorizedKeysFile",
            "AuthenticationMethods",
        }:
            conf[key] = s[len(key) :].strip()

    if conf.get("PermitRootLogin", "").lower() in {"yes", "without-password", "prohibit-password"}:
        # without-password / prohibit-password still allow root key login
        if conf.get("PermitRootLogin", "").lower() == "yes":
            findings.append(
                {
                    "severity": "high",
                    "category": "sshd",
                    "title": "sshd 允许 root 密码/登录",
                    "detail": f"PermitRootLogin {conf.get('PermitRootLogin')}",
                    "path": "/etc/ssh/sshd_config",
                }
            )
    if conf.get("PasswordAuthentication", "").lower() == "yes":
        findings.append(
            {
                "severity": "medium",
                "category": "sshd",
                "title": "sshd 启用密码登录",
                "detail": "PasswordAuthentication yes（暴力破解面更大）",
                "path": "/etc/ssh/sshd_config",
            }
        )

    return {
        "users": users,
        "sshd": {
            "path": "/etc/ssh/sshd_config",
            "exists": sshd_path.is_file(),
            "settings": conf,
        },
        "summary": {
            "accountCount": len(users),
            "accountsWithSshDir": sum(1 for u in users if u.get("sshDirExists")),
            "authorizedKeyCount": total_auth_keys,
            "privateKeyCount": total_private,
            "findingCount": len(findings),
        },
        "findings": findings,
    }


def _guess_auth_year(month: str) -> int:
    """auth.log timestamps omit year; infer relative to now in Beijing."""
    now = datetime.now(_BJ)
    try:
        candidate = datetime.strptime(f"{month} {now.year}", "%b %d %H:%M:%S %Y").replace(
            tzinfo=_BJ
        )
    except ValueError:
        return now.year
    # If parsed date is > 2 days in the future, it belongs to previous year.
    if candidate - now > timedelta(days=2):
        return now.year - 1
    return now.year


def _parse_auth_ts(ts: str) -> str:
    year = _guess_auth_year(ts)
    try:
        dt = datetime.strptime(f"{ts} {year}", "%b %d %H:%M:%S %Y").replace(tzinfo=_BJ)
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return ts


def _tail_lines(path: Path, max_bytes: int = 2_000_000) -> list[str]:
    try:
        size = path.stat().st_size
    except OSError:
        return []
    try:
        with path.open("rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
                fh.readline()
            data = fh.read()
    except OSError:
        return []
    return data.decode("utf-8", errors="replace").splitlines()


def _ssh_login_records() -> dict[str, Any]:
    auth_path = _host("var/log/auth.log")
    rotated = [
        _host("var/log/auth.log.1"),
    ]
    lines: list[str] = []
    sources: list[str] = []
    for path in [auth_path, *rotated]:
        if not path.is_file():
            continue
        chunk = _tail_lines(path)
        if chunk:
            lines.extend(chunk)
            sources.append("/" + str(path.relative_to(HOST_ROOT)))

    accepted: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    fail_by_ip: dict[str, int] = {}
    accept_by_user: dict[str, int] = {}

    for line in lines:
        if "sshd[" not in line:
            continue
        m = _SSH_ACCEPTED_RE.search(line)
        if m:
            item = {
                "timeBeijing": _parse_auth_ts(m.group("ts")),
                "user": m.group("user"),
                "ip": m.group("ip"),
                "port": m.group("port"),
                "method": m.group("method"),
                "result": "accepted",
            }
            accepted.append(item)
            accept_by_user[item["user"]] = accept_by_user.get(item["user"], 0) + 1
            continue
        m = _SSH_FAILED_RE.search(line)
        if m:
            item = {
                "timeBeijing": _parse_auth_ts(m.group("ts")),
                "user": m.group("user"),
                "ip": m.group("ip"),
                "port": m.group("port"),
                "method": m.group("method"),
                "result": "failed",
            }
            failed.append(item)
            fail_by_ip[item["ip"]] = fail_by_ip.get(item["ip"], 0) + 1
            continue
        m = _SSH_INVALID_RE.search(line)
        if m:
            item = {
                "timeBeijing": _parse_auth_ts(m.group("ts")),
                "user": m.group("user"),
                "ip": m.group("ip"),
                "port": m.group("port"),
                "method": "invalid-user",
                "result": "failed",
            }
            failed.append(item)
            fail_by_ip[item["ip"]] = fail_by_ip.get(item["ip"], 0) + 1

    accepted.sort(key=lambda x: x.get("timeBeijing") or "", reverse=True)
    failed.sort(key=lambda x: x.get("timeBeijing") or "", reverse=True)

    top_fail_ips = sorted(fail_by_ip.items(), key=lambda x: x[1], reverse=True)[:15]
    findings: list[dict[str, Any]] = []
    for ip, count in top_fail_ips[:5]:
        if count >= 20:
            findings.append(
                {
                    "severity": "high" if count >= 50 else "medium",
                    "category": "ssh_login",
                    "title": f"SSH 暴力尝试：{ip}",
                    "detail": f"近期失败/无效用户尝试 {count} 次",
                    "path": "/var/log/auth.log",
                }
            )

    return {
        "sources": sources,
        "accepted": accepted[:SSH_LOGIN_LIMIT],
        "failed": failed[:SSH_FAIL_LIMIT],
        "summary": {
            "acceptedCount": len(accepted),
            "failedCount": len(failed),
            "uniqueFailIps": len(fail_by_ip),
            "topFailIps": [{"ip": ip, "count": c} for ip, c in top_fail_ips],
            "acceptedByUser": [
                {"user": u, "count": c}
                for u, c in sorted(accept_by_user.items(), key=lambda x: x[1], reverse=True)
            ],
        },
        "findings": findings,
    }


def _host_proc_net_tcp_text() -> str:
    for rel in ("proc/1/net/tcp", "proc/net/tcp"):
        text = _read_text(_host(rel))
        if text:
            return text
    return ""


def _listening_ports() -> list[dict[str, Any]]:
    text = _host_proc_net_tcp_text()
    ports: dict[int, dict[str, Any]] = {}
    for line in text.splitlines()[1:]:
        cols = line.split()
        if len(cols) < 4 or cols[3] != "0A":
            continue
        local = cols[1]
        if ":" not in local:
            continue
        addr_hex, port_hex = local.split(":", 1)
        try:
            port = int(port_hex, 16)
        except ValueError:
            continue
        # little-endian IPv4
        try:
            raw = bytes.fromhex(addr_hex)
            ip = ".".join(str(b) for b in raw[::-1])
        except ValueError:
            ip = addr_hex
        bucket = ports.setdefault(port, {"port": port, "binds": set(), "known": port in _KNOWN_LISTEN_PORTS})
        bucket["binds"].add(ip)
    result = []
    for port, info in sorted(ports.items()):
        result.append(
            {
                "port": port,
                "binds": sorted(info["binds"]),
                "known": info["known"],
            }
        )
    return result


def _scan_cron(findings: list[dict[str, Any]]) -> dict[str, Any]:
    cron_d = _host("etc/cron.d")
    entries: list[dict[str, Any]] = []
    if cron_d.is_dir():
        try:
            for child in sorted(cron_d.iterdir()):
                if not child.is_file():
                    continue
                name = child.name
                text = _read_text(child, max_bytes=32_000)
                known = name in _KNOWN_CRON_D
                entries.append(
                    {
                        "name": name,
                        "path": f"/etc/cron.d/{name}",
                        "known": known,
                        "preview": "\n".join(
                            ln for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("#")
                        )[:400],
                        "stat": _stat_info(child),
                    }
                )
                if not known:
                    findings.append(
                        {
                            "severity": "medium",
                            "category": "cron",
                            "title": f"未知 cron.d 任务：{name}",
                            "detail": "不在本机白名单，请人工确认是否为预期运维/厂商任务",
                            "path": f"/etc/cron.d/{name}",
                        }
                    )
                if _SUSPICIOUS_CONTENT_RE.search(text):
                    findings.append(
                        {
                            "severity": "critical",
                            "category": "cron",
                            "title": f"cron 内容含可疑下载/反弹特征：{name}",
                            "detail": "匹配到 curl|sh / wget|sh / /dev/tcp 等模式",
                            "path": f"/etc/cron.d/{name}",
                        }
                    )
        except OSError as exc:
            findings.append(
                {
                    "severity": "low",
                    "category": "cron",
                    "title": "无法枚举 /etc/cron.d",
                    "detail": str(exc),
                    "path": "/etc/cron.d",
                }
            )

    crontab = _host("etc/crontab")
    crontab_text = _read_text(crontab, max_bytes=32_000) if crontab.is_file() else ""
    if crontab_text and _SUSPICIOUS_CONTENT_RE.search(crontab_text):
        findings.append(
            {
                "severity": "critical",
                "category": "cron",
                "title": "/etc/crontab 含可疑命令",
                "detail": "匹配到下载管道或反弹 shell 特征",
                "path": "/etc/crontab",
            }
        )

    user_crons: list[dict[str, Any]] = []
    spool = _host("var/spool/cron/crontabs")
    if spool.is_dir():
        try:
            for child in sorted(spool.iterdir()):
                if not child.is_file():
                    continue
                text = _read_text(child, max_bytes=32_000)
                user_crons.append(
                    {
                        "user": child.name,
                        "path": f"/var/spool/cron/crontabs/{child.name}",
                        "preview": "\n".join(
                            ln for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("#")
                        )[:400],
                    }
                )
                if _SUSPICIOUS_CONTENT_RE.search(text):
                    findings.append(
                        {
                            "severity": "critical",
                            "category": "cron",
                            "title": f"用户 crontab 可疑：{child.name}",
                            "detail": "匹配到下载管道或反弹 shell 特征",
                            "path": f"/var/spool/cron/crontabs/{child.name}",
                        }
                    )
        except OSError:
            pass

    return {"cronD": entries, "userCrontabs": user_crons, "crontabExists": bool(crontab_text)}


def _scan_systemd(findings: list[dict[str, Any]]) -> dict[str, Any]:
    unit_dir = _host("etc/systemd/system")
    units: list[dict[str, Any]] = []
    if not unit_dir.is_dir():
        return {"units": [], "unexpected": []}
    try:
        children = list(unit_dir.iterdir())
    except OSError as exc:
        findings.append(
            {
                "severity": "low",
                "category": "systemd",
                "title": "无法枚举 systemd unit",
                "detail": str(exc),
                "path": "/etc/systemd/system",
            }
        )
        return {"units": [], "unexpected": []}

    unexpected: list[str] = []
    for child in sorted(children, key=lambda p: p.name):
        name = child.name
        if name.endswith(".wants") or name.endswith(".d") or child.is_dir():
            continue
        if not name.endswith(".service"):
            continue
        known = name in _KNOWN_SYSTEMD_UNITS
        text = _read_text(child, max_bytes=64_000)
        exec_start = ""
        for line in text.splitlines():
            if line.strip().startswith("ExecStart="):
                exec_start = line.strip()[len("ExecStart=") :]
                break
        units.append(
            {
                "name": name,
                "known": known,
                "execStart": exec_start[:240],
                "path": f"/etc/systemd/system/{name}",
            }
        )
        if not known:
            unexpected.append(name)
            findings.append(
                {
                    "severity": "medium",
                    "category": "systemd",
                    "title": f"未知 systemd 服务：{name}",
                    "detail": exec_start[:200] or "无 ExecStart",
                    "path": f"/etc/systemd/system/{name}",
                }
            )
        if text and _SUSPICIOUS_CONTENT_RE.search(text):
            findings.append(
                {
                    "severity": "critical",
                    "category": "systemd",
                    "title": f"systemd unit 含可疑命令：{name}",
                    "detail": "匹配到下载管道或反弹 shell 特征",
                    "path": f"/etc/systemd/system/{name}",
                }
            )
    return {"units": units, "unexpected": unexpected}


def _scan_ld_preload(findings: list[dict[str, Any]]) -> dict[str, Any]:
    path = _host("etc/ld.so.preload")
    exists = path.is_file()
    text = _read_text(path).strip() if exists else ""
    if text:
        findings.append(
            {
                "severity": "critical",
                "category": "injection",
                "title": "检测到 /etc/ld.so.preload",
                "detail": text[:300],
                "path": "/etc/ld.so.preload",
            }
        )
    return {"exists": exists, "content": text or None, "suspicious": bool(text)}


def _scan_shell_rc(findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    checked: list[dict[str, Any]] = []
    targets = [
        "/etc/profile",
        "/etc/bash.bashrc",
        "/root/.bashrc",
        "/root/.profile",
        "/home/ubuntu/.bashrc",
        "/home/ubuntu/.profile",
        "/home/dev/.bashrc",
        "/home/dev/.profile",
    ]
    for rel in targets:
        path = _host(rel.lstrip("/"))
        item = {"path": rel, "exists": False, "suspicious": False}
        try:
            if not path.is_file():
                checked.append(item)
                continue
        except OSError as exc:
            item["error"] = str(exc)
            checked.append(item)
            continue
        text = _read_text(path, max_bytes=64_000)
        item["exists"] = True
        if _SUSPICIOUS_CONTENT_RE.search(text):
            item["suspicious"] = True
            findings.append(
                {
                    "severity": "critical",
                    "category": "injection",
                    "title": f"shell 启动脚本含可疑命令：{rel}",
                    "detail": "匹配到 curl|sh / 反弹 shell 等模式",
                    "path": rel,
                }
            )
        checked.append(item)
    return checked


def _scan_uploads_and_scripts(findings: list[dict[str, Any]]) -> dict[str, Any]:
    """Heuristic scan for webshell-like files under shared uploads / site scripts."""
    # Content-scan service data dirs; /tmp only checked for webshell-like names.
    content_roots = [
        MINI_PROGRAM_ROOT / "shared",
        MINI_PROGRAM_ROOT / "EAP_project_site" / "zhongjian_site" / "public",
    ]
    name_only_roots = [
        HOST_ROOT / "tmp" if (HOST_ROOT / "tmp").is_dir() else None,
        MINI_PROGRAM_ROOT / "EAP_project_site" / "zhongjian_site" / "scripts",
    ]
    suspicious_files: list[dict[str, Any]] = []
    scanned_files = 0
    max_files = 2500

    def _display_path(path: Path) -> str:
        rel = str(path)
        if str(MINI_PROGRAM_ROOT) in rel:
            return rel.replace(str(MINI_PROGRAM_ROOT), "/data/mini_program", 1)
        if str(HOST_ROOT) in rel:
            return "/" + rel[len(str(HOST_ROOT)) :].lstrip("/")
        return rel

    def _walk(root: Path, *, content_scan: bool) -> None:
        nonlocal scanned_files
        try:
            iterator = root.rglob("*")
        except OSError:
            return
        for path in iterator:
            if scanned_files >= max_files:
                return
            try:
                if not path.is_file():
                    continue
            except OSError:
                continue
            if any(part in _SKIP_DIR_NAMES for part in path.parts):
                continue
            scanned_files += 1
            name = path.name
            display = _display_path(path)
            name_hit = bool(_SUSPICIOUS_NAME_RE.search(name))
            content_hit = False
            preview = ""
            suffix = path.suffix.lower()

            if content_scan and (
                suffix in {".php", ".jsp", ".asp", ".aspx", ".phtml", ".sh", ".py"} or name_hit
            ):
                try:
                    if path.stat().st_size <= 256_000:
                        text = _read_text(path, max_bytes=64_000)
                        if suffix in {".php", ".phtml", ".jsp", ".asp", ".aspx"} and "/shared/" in display:
                            content_hit = True
                            preview = text[:120].replace("\n", " ") or "shared 目录出现可执行脚本"
                        elif _SUSPICIOUS_CONTENT_RE.search(text):
                            content_hit = True
                            preview = text[:120].replace("\n", " ")
                except OSError:
                    pass
            elif name_hit:
                pass
            else:
                continue

            if not (name_hit or content_hit):
                continue

            severity = "critical" if content_hit or suffix in {".php", ".phtml"} else "medium"
            item = {
                "path": display,
                "name": name,
                "reason": "文件名可疑" if name_hit and not content_hit else "内容/类型可疑",
                "preview": preview,
            }
            suspicious_files.append(item)
            findings.append(
                {
                    "severity": severity,
                    "category": "malware_heuristic",
                    "title": f"可疑脚本/注入文件：{name}",
                    "detail": item["reason"] + (f"；{preview}" if preview else ""),
                    "path": display,
                }
            )

    for root in content_roots:
        if root is not None and root.exists():
            _walk(root, content_scan=True)
    for root in name_only_roots:
        if root is not None and root.exists():
            _walk(root, content_scan=False)

    return {
        "scannedFiles": scanned_files,
        "suspiciousFiles": suspicious_files[:50],
        "truncated": len(suspicious_files) > 50,
    }


def _scan_docker_security(
    docker_api_get: Callable[[str], Any] | None,
    findings: list[dict[str, Any]],
) -> dict[str, Any]:
    if docker_api_get is None:
        return {"error": "docker api unavailable", "containers": []}
    try:
        containers_raw = docker_api_get("/containers/json?all=1")
    except Exception as exc:  # noqa: BLE001
        return {"error": str(exc), "containers": []}

    rows: list[dict[str, Any]] = []
    for row in containers_raw or []:
        cid = (row.get("Id") or "")[:12]
        names = row.get("Names") or []
        name = (names[0] if names else "").lstrip("/")
        try:
            detail = docker_api_get(f"/containers/{row.get('Id')}/json")
        except Exception as exc:  # noqa: BLE001
            rows.append({"id": cid, "name": name, "error": str(exc)})
            continue
        host_config = detail.get("HostConfig") or {}
        privileged = bool(host_config.get("Privileged"))
        pid_mode = host_config.get("PidMode") or ""
        network_mode = host_config.get("NetworkMode") or ""
        binds = host_config.get("Binds") or []
        cap_add = host_config.get("CapAdd") or []
        risky_binds = []
        for bind in binds:
            src = str(bind).split(":", 1)[0]
            if src in {"/", "/etc", "/root", "/home", "/var/run/docker.sock", "/proc", "/sys"}:
                risky_binds.append(bind)
            elif src.startswith("/home") or src == "/var/run/docker.sock":
                risky_binds.append(bind)
        state = (detail.get("State") or {}).get("Status") or row.get("State")
        item = {
            "id": cid,
            "name": name,
            "state": state,
            "privileged": privileged,
            "pidMode": pid_mode,
            "networkMode": network_mode,
            "capAdd": cap_add,
            "riskyBinds": risky_binds,
            "bindCount": len(binds),
        }
        rows.append(item)
        if privileged:
            findings.append(
                {
                    "severity": "high",
                    "category": "docker",
                    "title": f"特权容器：{name or cid}",
                    "detail": "HostConfig.Privileged=true",
                    "path": f"docker://{name or cid}",
                }
            )
        if pid_mode == "host" or network_mode == "host":
            findings.append(
                {
                    "severity": "medium",
                    "category": "docker",
                    "title": f"容器使用 host 命名空间：{name or cid}",
                    "detail": f"PidMode={pid_mode or '—'} NetworkMode={network_mode or '—'}",
                    "path": f"docker://{name or cid}",
                }
            )
        # docker.sock mount outside supervisor is notable
        if any("docker.sock" in str(b) for b in risky_binds) and "supervisor" not in (name or ""):
            findings.append(
                {
                    "severity": "high",
                    "category": "docker",
                    "title": f"容器挂载 docker.sock：{name or cid}",
                    "detail": ", ".join(str(b) for b in risky_binds if "docker.sock" in str(b)),
                    "path": f"docker://{name or cid}",
                }
            )
    return {"containers": rows, "count": len(rows)}


def _scan_nginx(findings: list[dict[str, Any]]) -> dict[str, Any]:
    enabled = _host("etc/nginx/sites-enabled")
    sites: list[dict[str, Any]] = []
    if not enabled.is_dir():
        return {"sites": []}
    try:
        children = list(enabled.iterdir())
    except OSError:
        return {"sites": []}
    for child in sorted(children, key=lambda p: p.name):
        try:
            target = child.resolve() if child.is_symlink() else child
        except OSError:
            target = child
        text = _read_text(target, max_bytes=64_000)
        suspicious = bool(
            re.search(r"(?i)(lua_code|access_by_lua|eval\s+|perl_set|ssi\s+on)", text)
        )
        sites.append(
            {
                "name": child.name,
                "path": f"/etc/nginx/sites-enabled/{child.name}",
                "suspicious": suspicious,
            }
        )
        if suspicious:
            findings.append(
                {
                    "severity": "medium",
                    "category": "nginx",
                    "title": f"nginx 站点含高危指令：{child.name}",
                    "detail": "检测到 lua/eval/ssi 等可注入面相关配置",
                    "path": f"/etc/nginx/sites-enabled/{child.name}",
                }
            )
    return {"sites": sites}


def collect_security_metrics(docker_api_get: Callable[[str], Any] | None = None) -> dict[str, Any]:
    started = time.time()
    findings: list[dict[str, Any]] = []

    ssh_logins = _ssh_login_records()
    findings.extend(ssh_logins.get("findings") or [])

    ssh_keys = _ssh_keys_inventory()
    findings.extend(ssh_keys.get("findings") or [])

    cron = _scan_cron(findings)
    systemd = _scan_systemd(findings)
    ld_preload = _scan_ld_preload(findings)
    shell_rc = _scan_shell_rc(findings)
    malware = _scan_uploads_and_scripts(findings)
    docker = _scan_docker_security(docker_api_get, findings)
    nginx = _scan_nginx(findings)

    ports = _listening_ports()
    unknown_ports = [p for p in ports if not p.get("known")]
    for p in unknown_ports:
        findings.append(
            {
                "severity": "low",
                "category": "network",
                "title": f"未知监听端口：{p['port']}",
                "detail": "binds=" + ",".join(p.get("binds") or []),
                "path": "/proc/1/net/tcp",
            }
        )

    severity_rank = {"critical": 0, "high": 1, "medium": 2, "low": 3}
    findings.sort(key=lambda f: (severity_rank.get(f.get("severity") or "low", 9), f.get("title") or ""))

    counts = {"critical": 0, "high": 0, "medium": 0, "low": 0}
    for f in findings:
        key = f.get("severity") or "low"
        if key in counts:
            counts[key] += 1

    return {
        "readOnly": True,
        "timestamp": time.time(),
        "latencyMs": int((time.time() - started) * 1000),
        "summary": {
            "findingCounts": counts,
            "findingTotal": len(findings),
            "sshAcceptedRecent": len(ssh_logins.get("accepted") or []),
            "sshFailedRecent": len(ssh_logins.get("failed") or []),
            "sshFailIps": (ssh_logins.get("summary") or {}).get("uniqueFailIps", 0),
            "authorizedKeyCount": (ssh_keys.get("summary") or {}).get("authorizedKeyCount", 0),
            "privateKeyCount": (ssh_keys.get("summary") or {}).get("privateKeyCount", 0),
            "unknownListenPorts": len(unknown_ports),
            "dockerRiskContainers": sum(
                1
                for c in (docker.get("containers") or [])
                if c.get("privileged") or c.get("riskyBinds") or c.get("pidMode") == "host"
            ),
        },
        "findings": findings[:80],
        "sshLogins": {
            "sources": ssh_logins.get("sources"),
            "summary": ssh_logins.get("summary"),
            "accepted": ssh_logins.get("accepted"),
            "failed": ssh_logins.get("failed"),
        },
        "sshKeys": {
            "summary": ssh_keys.get("summary"),
            "sshd": ssh_keys.get("sshd"),
            "users": ssh_keys.get("users"),
        },
        "cron": cron,
        "systemd": systemd,
        "ldPreload": ld_preload,
        "shellRc": shell_rc,
        "malwareScan": malware,
        "docker": docker,
        "nginx": nginx,
        "listeningPorts": ports,
    }
