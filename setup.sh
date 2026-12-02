#!/usr/bin/env bash
# Bootstrap supervisor.env, build container (via proxy/mirrors), enable nginx + TLS.
set -Eeuo pipefail

BASE="/data/mini_program/supervisor"
ENV_FILE="${BASE}/supervisor.env"
PROD_ENV="/data/mini_program/environments/production/production.env"
LOG_DIR="/data/mini_program/logs/supervisor/nginx"
PROXY_URL="${HTTP_PROXY:-${http_proxy:-http://127.0.0.1:7892}}"
PROXYCHAINS_BIN="${PROXYCHAINS_BIN:-/data/tools/clash/proxychains/bin/proxychains4}"
[[ -x "${PROXYCHAINS_BIN}" ]] || PROXYCHAINS_BIN="$(command -v proxychains4 || true)"

mkdir -p "${LOG_DIR}" 2>/dev/null || sudo mkdir -p "${LOG_DIR}"
sudo mkdir -p /var/www/certbot

if [[ ! -f "${ENV_FILE}" ]]; then
  cp "${BASE}/supervisor.env.example" "${ENV_FILE}"
  TOKEN="$(openssl rand -hex 24)"
  sed -i "s/^SUPERVISOR_TOKEN=.*/SUPERVISOR_TOKEN=${TOKEN}/" "${ENV_FILE}"
  echo "已生成 ${ENV_FILE}，SUPERVISOR_TOKEN=${TOKEN}"
fi

if [[ -f "${PROD_ENV}" ]]; then
  for key in DB_USER DB_PASSWORD DB_NAME DB_CONNECT_TIMEOUT; do
    val="$(awk -F= -v k="${key}" '$1 == k {print substr($0, index($0, "=")+1); exit}' "${PROD_ENV}")"
    if [[ -n "${val}" ]]; then
      if grep -q "^${key}=" "${ENV_FILE}"; then
        # Escape & for sed replacement
        escaped="$(printf '%s' "${val}" | sed 's/[&|]/\\&/g')"
        sed -i "s|^${key}=.*|${key}=${escaped}|" "${ENV_FILE}"
      else
        echo "${key}=${val}" >> "${ENV_FILE}"
      fi
    fi
  done
fi

chmod 600 "${ENV_FILE}"
chmod +x "${BASE}/supervisor-compose.sh"

echo "预拉取 python 基础镜像（走代理 ${PROXY_URL}）..."
if ! docker image inspect python:3.12-slim-bookworm >/dev/null 2>&1; then
  if HTTP_PROXY="${PROXY_URL}" HTTPS_PROXY="${PROXY_URL}" NO_PROXY="localhost,127.0.0.1,mssql" \
      docker pull python:3.12-slim-bookworm; then
    :
  elif [[ -n "${PROXYCHAINS_BIN}" ]]; then
    echo "docker pull 失败，尝试 proxychains4 curl 探测后重试..."
    "${PROXYCHAINS_BIN}" -q curl -sI --max-time 20 https://docker.1ms.run/ >/dev/null || true
    HTTP_PROXY="${PROXY_URL}" HTTPS_PROXY="${PROXY_URL}" docker pull python:3.12-slim-bookworm
  else
    docker pull python:3.12-slim-bookworm
  fi
fi

echo "构建并启动 supervisor 容器（pip 使用腾讯云镜像）..."
export HTTP_PROXY="${PROXY_URL}" HTTPS_PROXY="${PROXY_URL}" NO_PROXY="localhost,127.0.0.1,mssql,mirrors.cloud.tencent.com"
"${BASE}/supervisor-compose.sh" build
unset HTTP_PROXY HTTPS_PROXY NO_PROXY
"${BASE}/supervisor-compose.sh" up -d --force-recreate

echo "启用 nginx 站点（bootstrap HTTP）..."
sudo ln -sf "${BASE}/nginx/tech-bootstrap.conf" /etc/nginx/sites-available/mini-supervisor-tech
sudo ln -sf /etc/nginx/sites-available/mini-supervisor-tech /etc/nginx/sites-enabled/mini-supervisor-tech
sudo nginx -t
sudo systemctl reload nginx

if [[ ! -f /etc/letsencrypt/live/tech.ji-psy.com/fullchain.pem ]]; then
  echo "申请 tech.ji-psy.com 证书（HTTP-01）..."
  if [[ -n "${PROXYCHAINS_BIN}" ]]; then
    sudo "${PROXYCHAINS_BIN}" -q certbot certonly --webroot -w /var/www/certbot -d tech.ji-psy.com \
      --non-interactive --agree-tos -m admin@ji-psy.com || \
    sudo certbot certonly --webroot -w /var/www/certbot -d tech.ji-psy.com \
      --non-interactive --agree-tos -m admin@ji-psy.com || true
  else
    sudo certbot certonly --webroot -w /var/www/certbot -d tech.ji-psy.com \
      --non-interactive --agree-tos -m admin@ji-psy.com || true
  fi
fi

if [[ -f /etc/letsencrypt/live/tech.ji-psy.com/fullchain.pem ]] \
  || sudo test -f /etc/letsencrypt/live/tech.ji-psy.com/fullchain.pem; then
  echo "切换到 HTTPS 配置..."
  sudo ln -sf "${BASE}/nginx/tech.conf" /etc/nginx/sites-available/mini-supervisor-tech
else
  echo "警告: 尚未取得 TLS 证书，继续仅 HTTP 提供 tech.ji-psy.com"
fi

sudo nginx -t
sudo systemctl reload nginx

TOKEN="$(awk -F= '$1 == "SUPERVISOR_TOKEN" {print $2; exit}' "${ENV_FILE}")"
echo
echo "Supervisor 已启动："
echo "  本地: http://127.0.0.1:25000/"
echo "  公网: https://tech.ji-psy.com/ （页面右上角填 SUPERVISOR_TOKEN）"
echo "  令牌: ${TOKEN}"
