#!/usr/bin/env bash
set -euo pipefail

# Frappe Docker Manager
# No-rebuild runtime management script for Frappe / ERPNext Docker deployments.
# Uses persistent Docker volumes for apps/, env/, and sites/ via compose.runtime.yaml
# and stores configuration in a reusable .env file.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
FRAPPE_DOCKER_DIR="${SCRIPT_DIR}/frappe_docker"
ENV_FILE="${SCRIPT_DIR}/.env"
APPS_JSON="${SCRIPT_DIR}/apps.json"

COMPOSE_FILES=(
  -f compose.yaml
  -f overrides/compose.mariadb.yaml
  -f overrides/compose.redis.yaml
  -f overrides/compose.noproxy.yaml
  -f "${SCRIPT_DIR}/compose.runtime.yaml"
)

usage() {
  cat <<EOF
Frappe Docker Manager
Usage: $0 <command> [arguments]

Commands:
  setup                           1. Prompt/reuse .env, start stack, and create site
  install <app|url> [branch]      2a. Pull & install one app (e.g. 'install hrms version-16' -> https://github.com/frappe/hrms)
  install-batch [apps.json]       2b. Pull & install all apps listed in apps.json (or custom JSON file)
  uninstall <app_name>            3. Uninstall an app from the site
  upgrade [app_name]              4. Upgrade dedicated app (or all apps) via git pull + bench build + migrate
  backup [--db-only]              5. Backup site & database (or --db-only) to ./backups/<timestamp>/
  restore [backup_dir|sql.gz]     6. Restore from backup directory or .sql.gz file (defaults to latest)
  status                          Show running containers and installed apps

Examples:
  $0 setup
  $0 install hrms version-16
  $0 install https://github.com/jevonszhou/frappe_translation main
  $0 install-batch
  $0 uninstall hrms
  $0 upgrade
  $0 upgrade erpnext
  $0 backup
  $0 restore
EOF
}

load_env() {
  if [ ! -f "${ENV_FILE}" ]; then
    echo "Error: ${ENV_FILE} not found. Please run '$0 setup' first."
    exit 1
  fi
  set -a
  # shellcheck disable=SC1090
  source "${ENV_FILE}"
  set +a
}

prompt_val() {
  local prompt_text="$1"
  local default_val="$2"
  local secret="${3:-false}"
  local input=""

  if [ "${secret}" = "true" ]; then
    read -r -s -p "${prompt_text} [${default_val}]: " input
    echo ""
  else
    read -r -p "${prompt_text} [${default_val}]: " input
  fi
  printf '%s' "${input:-$default_val}"
}

configure_env_interactive() {
  local cur_port="${HTTP_PUBLISH_PORT:-8000}"
  local cur_site="${SITE_NAME:-frappe.local}"
  local cur_db_user="${DB_USER:-root}"
  local cur_db_pass="${DB_PASSWORD:-frappe@db}"
  local cur_admin_user="${ADMIN_USER:-Administrator}"
  local cur_admin_pass="${ADMIN_PASSWORD:-frappe@admin}"
  local cur_tag="${ERPNEXT_IMAGE_TAG:-version-16}"

  if [ -f "${ENV_FILE}" ]; then
    set -a
    # shellcheck disable=SC1090
    source "${ENV_FILE}"
    set +a
    cur_port="${HTTP_PUBLISH_PORT:-$cur_port}"
    cur_site="${SITE_NAME:-$cur_site}"
    cur_db_user="${DB_USER:-$cur_db_user}"
    cur_db_pass="${DB_PASSWORD:-$cur_db_pass}"
    cur_admin_user="${ADMIN_USER:-$cur_admin_user}"
    cur_admin_pass="${ADMIN_PASSWORD:-$cur_admin_pass}"
    cur_tag="${ERPNEXT_IMAGE_TAG:-$cur_tag}"

    read -r -p "Existing .env found. Reuse it? [Y/n]: " reuse
    if [[ ! "${reuse:-Y}" =~ ^[Nn]$ ]]; then
      echo "--> Reusing ${ENV_FILE}"
      return 0
    fi
  fi

  echo "=== Configure Deployment (.env) ==="
  local site_port site_name db_user db_pass admin_user admin_pass image_tag
  site_port="$(prompt_val "Site HTTP port" "${cur_port}")"
  site_name="$(prompt_val "Site name" "${cur_site}")"
  db_user="$(prompt_val "Database user name" "${cur_db_user}")"
  db_pass="$(prompt_val "Database password" "${cur_db_pass}" true)"
  admin_user="$(prompt_val "Site admin user name" "${cur_admin_user}")"
  admin_pass="$(prompt_val "Site admin password" "${cur_admin_pass}" true)"
  image_tag="$(prompt_val "ERPNext base image tag" "${cur_tag}")"

  cat > "${ENV_FILE}" <<EOF
# Site & Admin configuration
SITE_NAME=${site_name}
ADMIN_USER=${admin_user}
ADMIN_PASSWORD=${admin_pass}

# Database configuration
DB_USER=${db_user}
DB_PASSWORD=${db_pass}

# Docker image & compose runtime settings
ERPNEXT_IMAGE_TAG=${image_tag}
CUSTOM_IMAGE=frappe/erpnext
CUSTOM_TAG=${image_tag}
PULL_POLICY=missing
RESTART_POLICY=unless-stopped

# Gunicorn & Nginx settings
GUNICORN_THREADS=4
GUNICORN_WORKERS=2
GUNICORN_TIMEOUT=120
BACKEND=backend:8000
FORWARDED_ALLOW_IPS=127.0.0.1,::1
HTTP_PUBLISH_PORT=${site_port}
NGINX_LISTEN_PORT=8080
TRUST_UPSTREAM_FORWARDED_PROTO=off
FRAPPE_SITE_NAME_HEADER=${site_name}
EOF

  echo "--> Saved configuration to ${ENV_FILE}"
  load_env
}

dc() {
  docker compose "${COMPOSE_FILES[@]}" --env-file "${ENV_FILE}" "$@"
}

restart_app_containers() {
  echo "--> Restarting app containers to pick up code/asset changes..."
  dc restart backend frontend websocket queue-short queue-long scheduler
}

sync_app_assets() {
  local app_name="${1:-}"
  if [ -n "${app_name}" ]; then
    dc exec -T backend bash -c "if [ -d 'apps/${app_name}/${app_name}/public' ]; then mkdir -p 'sites/assets/${app_name}' && cp -rL 'apps/${app_name}/${app_name}/public/.' 'sites/assets/${app_name}/'; fi"
  else
    dc exec -T backend bash -c 'for d in apps/*/; do app="$(basename "$d")"; if [ -d "apps/$app/$app/public" ]; then mkdir -p "sites/assets/$app" && cp -rL "apps/$app/$app/public/." "sites/assets/$app/"; fi; done'
  fi
}

resolve_repo_url() {
  local target="$1"
  if [[ "${target}" == *"://"* ]] || [[ "${target}" == git@* ]]; then
    printf '%s' "${target}"
  else
    printf 'https://github.com/frappe/%s' "${target}"
  fi
}

install_single_app() {
  local target="$1"
  local branch="${2:-version-16}"
  local repo_url
  repo_url="$(resolve_repo_url "${target}")"
  local app_name
  app_name="$(basename "${repo_url%.git}")"

  echo "=== Installing ${app_name} (${repo_url} @ ${branch}) ==="
  if dc exec -T backend test -d "apps/${app_name}"; then
    echo "--> apps/${app_name} already exists, skipping get-app."
  else
    dc exec -T backend bench get-app --branch "${branch}" "${app_name}" "${repo_url}"
  fi

  if dc exec -T backend bench --site "${SITE_NAME}" list-apps | grep -qx "${app_name}"; then
    echo "--> ${app_name} is already installed on ${SITE_NAME}."
  else
    dc exec -T backend bench --site "${SITE_NAME}" install-app "${app_name}"
  fi

  dc exec -T backend bench build --app "${app_name}" || dc exec -T backend bench build
  sync_app_assets "${app_name}"
  dc exec -T backend bench --site "${SITE_NAME}" migrate
  dc exec -T backend bench --site "${SITE_NAME}" clear-cache
}

cmd="${1:-}"
if [ -z "${cmd}" ] || [ "${cmd}" = "-h" ] || [ "${cmd}" = "--help" ]; then
  usage
  exit 0
fi
shift

case "${cmd}" in
  setup)
    echo "=== [1/4] Checking prerequisites ==="
    command -v docker >/dev/null 2>&1 || { echo "Error: docker is not installed."; exit 1; }
    command -v git >/dev/null 2>&1 || { echo "Error: git is not installed."; exit 1; }
    docker compose version >/dev/null 2>&1 || { echo "Error: docker compose plugin is not installed."; exit 1; }

    configure_env_interactive

    echo "=== [2/4] Cloning/updating frappe_docker ==="
    if [ -d "${FRAPPE_DOCKER_DIR}/.git" ]; then
      git -C "${FRAPPE_DOCKER_DIR}" fetch --depth 1 origin main
      git -C "${FRAPPE_DOCKER_DIR}" reset --hard origin/main
    else
      git clone --depth 1 https://github.com/frappe/frappe_docker.git "${FRAPPE_DOCKER_DIR}"
    fi

    cd "${FRAPPE_DOCKER_DIR}"

    echo "=== [3/4] Starting stack with official image ${CUSTOM_IMAGE}:${CUSTOM_TAG} on port ${HTTP_PUBLISH_PORT} ==="
    dc up -d

    echo "Waiting for backend container..."
    for i in $(seq 1 30); do
      if dc exec -T backend true 2>/dev/null; then break; fi
      sleep 5
    done

    echo "=== [4/4] Creating site ${SITE_NAME} ==="
    if dc exec -T backend test -d "sites/${SITE_NAME}"; then
      echo "Site ${SITE_NAME} already exists."
    else
      dc exec -T backend bench new-site "${SITE_NAME}" \
        --mariadb-user-host-login-scope='%' \
        --mariadb-root-username="${DB_USER}" \
        --mariadb-root-password="${DB_PASSWORD}" \
        --admin-password="${ADMIN_PASSWORD}" \
        --install-app erpnext
    fi
    echo "=== Setup complete: http://192.168.1.7:${HTTP_PUBLISH_PORT} (User: ${ADMIN_USER}) ==="
    ;;

  install)
    [ "$#" -ge 1 ] || { echo "Error: specify <app-name|repo-url> [branch]."; exit 1; }
    load_env
    cd "${FRAPPE_DOCKER_DIR}"
    install_single_app "$1" "${2:-version-16}"
    restart_app_containers
    ;;

  install-batch)
    json_file="${1:-${APPS_JSON}}"
    [ -f "${json_file}" ] || { echo "Error: ${json_file} not found."; exit 1; }
    command -v python3 >/dev/null 2>&1 || { echo "Error: python3 is required."; exit 1; }
    load_env
    cd "${FRAPPE_DOCKER_DIR}"

    while IFS='|' read -r url branch; do
      [ -z "${url}" ] && continue
      install_single_app "${url}" "${branch}"
    done < <(python3 -c "import json,sys; [print(f\"{a['url']}|{a.get('branch','version-16')}\") for a in json.load(open(sys.argv[1]))]" "${json_file}")

    restart_app_containers
    ;;

  uninstall)
    [ "$#" -ge 1 ] || { echo "Error: specify <app_name>."; exit 1; }
    load_env
    app_name="$1"
    cd "${FRAPPE_DOCKER_DIR}"

    echo "=== Uninstalling ${app_name} from site ${SITE_NAME} ==="
    dc exec -T backend bench --site "${SITE_NAME}" uninstall-app "${app_name}" --yes
    dc exec -T backend bench --site "${SITE_NAME}" clear-cache
    restart_app_containers
    echo "=== Uninstall complete. Remaining apps on ${SITE_NAME}: ==="
    dc exec -T backend bench --site "${SITE_NAME}" list-apps
    ;;

  upgrade)
    load_env
    cd "${FRAPPE_DOCKER_DIR}"
    target_app="${1:-}"

    if [ -n "${target_app}" ]; then
      echo "=== Upgrading app: ${target_app} ==="
      dc exec -T backend bash -c "cd apps/${target_app} && git pull --ff-only"
      dc exec -T backend bench setup requirements --python --node
      dc exec -T backend bench build --app "${target_app}"
      sync_app_assets "${target_app}"
    else
      echo "=== Upgrading all apps ==="
      dc exec -T backend bash -c 'for d in apps/*/; do echo "--> Pulling $d"; git -C "$d" pull --ff-only || true; done'
      dc exec -T backend bench setup requirements --python --node
      dc exec -T backend bench build
      sync_app_assets
    fi

    dc exec -T backend bench --site "${SITE_NAME}" migrate
    dc exec -T backend bench --site "${SITE_NAME}" clear-cache
    restart_app_containers
    echo "=== Upgrade complete ==="
    ;;

  backup)
    load_env
    cd "${FRAPPE_DOCKER_DIR}"
    timestamp="$(date +%Y%m%d_%H%M%S)"
    out_dir="${SCRIPT_DIR}/backups/${timestamp}"
    mkdir -p "${out_dir}"

    if [ "${1:-}" = "--db-only" ]; then
      echo "=== Backing up database only for ${SITE_NAME} ==="
      dc exec -T backend bench --site "${SITE_NAME}" backup
      files=$(dc exec -T backend bash -c "ls -t sites/${SITE_NAME}/private/backups/*.sql.gz sites/${SITE_NAME}/private/backups/*site_config_backup.json 2>/dev/null | head -n 2" | tr -d '\r')
    else
      echo "=== Backing up site files and database for ${SITE_NAME} ==="
      dc exec -T backend bench --site "${SITE_NAME}" backup --with-files
      files=$(dc exec -T backend bash -c "ls -t sites/${SITE_NAME}/private/backups/* 2>/dev/null | head -n 4" | tr -d '\r')
    fi

    while IFS= read -r rpath; do
      [ -z "${rpath}" ] && continue
      dc cp "backend:/home/frappe/frappe-bench/${rpath}" "${out_dir}/$(basename "${rpath}")"
    done <<< "${files}"

    echo "=== Backup saved to ${out_dir} ==="
    ls -lh "${out_dir}"
    ;;

  restore)
    load_env
    cd "${FRAPPE_DOCKER_DIR}"
    target="${1:-$(ls -dt "${SCRIPT_DIR}/backups/"* 2>/dev/null | head -n 1 || true)}"
    [ -n "${target}" ] || { echo "Error: No backup found."; exit 1; }

    dc exec -T backend bash -c "rm -rf /tmp/frappe_restore && mkdir -p /tmp/frappe_restore"

    if [ -f "${target}" ]; then
      db_file="${target}"
      pub_file=""
      priv_file=""
    elif [ -d "${target}" ]; then
      db_file="$(find "${target}" -maxdepth 1 -name '*-database.sql.gz' | head -n 1)"
      pub_file="$(find "${target}" -maxdepth 1 -name '*-files.tar' | head -n 1 || true)"
      priv_file="$(find "${target}" -maxdepth 1 -name '*-private-files.tar' | head -n 1 || true)"
    else
      echo "Error: ${target} is not a valid file or directory."
      exit 1
    fi

    [ -n "${db_file}" ] || { echo "Error: Database .sql.gz file not found."; exit 1; }
    dc cp "${db_file}" "backend:/tmp/frappe_restore/$(basename "${db_file}")"
    args=(bench --site "${SITE_NAME}" restore "/tmp/frappe_restore/$(basename "${db_file}")" --mariadb-root-username "${DB_USER}" --mariadb-root-password "${DB_PASSWORD}")

    if [ -n "${pub_file}" ]; then
      dc cp "${pub_file}" "backend:/tmp/frappe_restore/$(basename "${pub_file}")"
      args+=(--with-public-files "/tmp/frappe_restore/$(basename "${pub_file}")")
    fi
    if [ -n "${priv_file}" ]; then
      dc cp "${priv_file}" "backend:/tmp/frappe_restore/$(basename "${priv_file}")"
      args+=(--with-private-files "/tmp/frappe_restore/$(basename "${priv_file}")")
    fi

    dc exec -T backend "${args[@]}"
    dc exec -T backend bench --site "${SITE_NAME}" migrate
    dc exec -T backend bench --site "${SITE_NAME}" clear-cache
    dc exec -T backend rm -rf /tmp/frappe_restore
    restart_app_containers
    echo "=== Restore complete ==="
    ;;

  status)
    load_env
    cd "${FRAPPE_DOCKER_DIR}"
    dc ps
    echo ""
    dc exec -T backend bench --site "${SITE_NAME}" list-apps
    ;;

  *)
    usage
    exit 1
    ;;
esac
