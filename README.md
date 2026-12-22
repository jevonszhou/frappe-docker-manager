# Frappe Docker Manager

**Frappe Docker Manager** is a lightweight, no-rebuild Docker Compose toolkit for deploying and managing **Frappe / ERPNext (`version-16`)** and custom apps on a single server using persistent Docker volumes (`apps`, `env`, `sites`) and a reusable `.env` configuration.

---

## Repository Contents

| File | Purpose |
| :--- | :--- |
| [manage-runtime.sh](manage-runtime.sh) | All-in-one CLI tool (`setup`, `install`, `install-batch`, `uninstall`, `upgrade`, `backup`, `restore`, `status`) |
| [compose.runtime.yaml](compose.runtime.yaml) | Docker Compose override that persists `apps/` and `env/` in named volumes across all Frappe services |
| [apps.json](apps.json) | Default app list (`erpnext`, `hrms`, `crm`, `insights`, `frappe_translation`) for batch installation |
| [.gitignore](.gitignore) | Excludes `.env`, cloned `frappe_docker/`, and `backups/` from Git |

---

## Prerequisites

On your Linux Docker host:
- **Docker** & **Docker Compose** plugin (`docker compose version`)
- **Git** (`git --version`)
- **Python 3** (`python3 --version`, required only for `install-batch`)

---

## Quick Start

1. **Clone this repository on your server:**
   ```bash
   git clone https://github.com/jevonszhou/frappe-docker-manager.git
   cd frappe-docker-manager
   chmod +x manage-runtime.sh
   ```

2. **Run initial setup:**
   ```bash
   ./manage-runtime.sh setup
   ```
   You will be prompted to enter (or accept defaults for):
   - **Site HTTP port** (default: `8000`)
   - **Site name** (default: `frappe.local`)
   - **Database user name** (default: `root`)
   - **Database password** (default: `frappe@db`)
   - **Site admin user name** (default: `Administrator`)
   - **Site admin password** (default: `frappe@admin`)
   - **ERPNext base image tag** (default: `version-16`)

   These settings are saved to `.env` in the repository root and automatically reused by all future commands. If `.env` already exists when you run `setup`, you can choose to reuse it or reconfigure it.

3. **Install apps:**
   ```bash
   ./manage-runtime.sh install-batch
   ```

4. **Access your site:**
   Open `http://<server-ip>:<port>` (e.g. `http://192.168.1.7:8000`) and log in with `Administrator` and your configured admin password.

---

## Command Reference

### 1. `setup` — Initialize Environment & Create Site
```bash
./manage-runtime.sh setup
```
- Validates `docker`, `git`, and `docker compose`.
- Interactively creates or reuses `.env`.
- Clones/updates `frappe/frappe_docker` into `./frappe_docker`.
- Starts MariaDB, Redis, Nginx, backend, websocket, scheduler, and queue workers using `compose.runtime.yaml`.
- Creates the configured site with `erpnext` installed.

### 2. `install` — Install a Single App from GitHub
```bash
./manage-runtime.sh install <app-name|repo-url> [branch]
```
- **Short form** (defaults to `https://github.com/frappe/<app-name>` and branch `version-16`):
  ```bash
  ./manage-runtime.sh install hrms version-16
  ./manage-runtime.sh install crm version-16
  ./manage-runtime.sh install insights version-3
  ```
- **Full URL form** (for third-party or custom repositories):
  ```bash
  ./manage-runtime.sh install https://github.com/jevonszhou/frappe_translation main
  ```
- Pulls the app (`bench get-app`), installs it on the site (`bench install-app`), builds frontend assets (`bench build`), runs migrations (`bench migrate`), clears cache, and restarts app containers.

### 3. `install-batch` — Batch Install from `apps.json`
```bash
./manage-runtime.sh install-batch [path/to/apps.json]
```
Iterates through every `{ "url": ..., "branch": ... }` entry in `apps.json` (or a custom JSON file), pulls/installs each app, builds assets, migrates, and restarts containers once at the end.

### 4. `uninstall` — Uninstall an App from the Site
```bash
./manage-runtime.sh uninstall <app_name>
```
Runs `bench --site <site> uninstall-app <app_name> --yes`, clears cache, restarts app containers, and lists remaining installed apps.

### 5. `upgrade` — Upgrade One or All Apps
```bash
./manage-runtime.sh upgrade              # Upgrade all apps in apps/
./manage-runtime.sh upgrade erpnext      # Upgrade a specific app
```
Pulls the latest commits (`git pull --ff-only`), updates Python/Node dependencies (`bench setup requirements`), rebuilds assets (`bench build`), runs `bench migrate`, clears cache, and restarts containers.

### 6. `backup` — Back Up Site & Database
```bash
./manage-runtime.sh backup               # Full backup (database + public/private files + config)
./manage-runtime.sh backup --db-only     # Database + config only
```
Creates a timestamped folder `./backups/YYYYMMDD_HHMMSS/` on the host containing the exported backup files.

### 7. `restore` — Restore from Backup
```bash
./manage-runtime.sh restore                                  # Restore from the most recent folder in ./backups/
./manage-runtime.sh restore ./backups/20261222_201500        # Restore from a specific backup folder
./manage-runtime.sh restore ./backups/.../db-database.sql.gz # Restore database only from a .sql.gz file
```
Copies the backup files into the `backend` container, runs `bench restore`, executes `bench migrate`, clears cache, and restarts containers.

### 8. `status` — Check Containers & Installed Apps
```bash
./manage-runtime.sh status
```
Displays `docker compose ps` and `bench --site <site> list-apps`.

---

## Notes
- **Reusable `.env`**: Keep `.env` safe—it holds your database and admin passwords and is excluded from Git by `.gitignore`.
- **Single-server HTTP**: `FRAPPE_SITE_NAME_HEADER` in `.env` is mapped to your `SITE_NAME` so accessing the server by IP (`http://192.168.1.7:8000`) routes directly to your site.
