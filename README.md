# acli

`acli` is a secure container wrapper around agentic CLIs (such as GitHub Copilot CLI, Mistral Vibe, Google Antigravity, Anthropic Claude Code, OpenAI Codex CLI, Cline CLI, and Pi CLI). It launches agentic tasks inside an isolated Podman dev environment to prevent agents from breaking out ("escaping from jail"), overwriting critical host files, or reading sensitive environment secrets.

---

## Features

- **Container Isolation**: Executes agent CLIs inside an isolated Podman container dynamically named `acli-<encoded_project_path>-<4_random_hex_bytes>` (built from `agcli-base`).
- **Git & Hook Protection**: Prevents AI agents from tampering with `.git` history or installing malicious git hooks.
- **Gitignore Protection**: Masks gitignored files/directories (build artifacts, caches, `.venv`) inside the container (mounts `/dev/null` over files and empty tmpfs over directories), preventing agents from seeing or tampering with host-side ignored contents.
- **Workspace Protection**: Mounts IDE configurations (`.vscode`, `.idea`) and `.envrc` as read-only.
- **Secret Masking**: Automatically masks `.env*` files as 0-byte empty files inside the container (except `.env.acli`).
- **Read-Only Tool Base**: Keeps global CLI configurations read-only while isolating session state per project.
- **Forced Proxy Networking (`--proxy` / `--tinyproxy`)**: Isolates the container with `--network=none` and bridges traffic exclusively through a host-side Unix socket to your configured HTTP/HTTPS/SOCKS proxy (or an auto-launched `tinyproxy` allowlist instance), preventing any direct network or DNS bypass.

---

## Preinstalled Environment Software

The base dev environment container image (`agcli-base`) comes pre-installed with a comprehensive suite of agentic CLIs, runtimes, container engines, and dev tools:

- **Agentic AI CLIs**:
  - **Google Antigravity CLI** (`agy`)
  - **Mistral Vibe** (`vibe`)
  - **GitHub Copilot CLI** (`copilot`)
  - **Anthropic Claude Code** (`claude`)
  - **OpenAI Codex CLI** (`codex`)
  - **Cline CLI** (`cline`)
  - **Continue CLI** (`cn`)
  - **Pi CLI** (`pi`)
- **Container Engine & Docker Tools**:
  - **udocker** (with custom wrapper enabling rootless/unprivileged Docker container execution inside the container)
  - Preconfigured CLI wrappers (`docker`, `docker-compose`, `podman`, `podman-compose`)
- **Languages & Runtimes**:
  - **Python** (managed via `uv`)
  - **Node.js** (managed via `volta`)
  - **Rust** & Cargo (managed via `rustup`)
- **Build & System Utilities**:
  - `build-essential` (C/C++ compilers, `make`)
  - Cross-compilation toolchains (`mingw-w64`, `binutils-mingw-w64`, `musl-tools`)
  - System CLI tools (`git`, `curl`, `wget`, `unzip`)
  - Text editors (`nano`, `micro`)

---

## Quick Start

### Prerequisites

- [Podman](https://podman.io/)
- [uv](https://docs.astral.sh/uv/) (Python package manager)

### Installation & Execution

1. **Clone the repository:**
   ```bash
   git clone https://github.com/your-repo/acli.git
   cd acli
   ```

2. **Run `acli` on a project directory:**
   ```bash
   # Run in current directory
   uv run acli .

   # Run on a specific project directory with custom options
   uv run acli /path/to/project --memory 8G --git-mode ro
   ```

---

## Options & Configuration

| Option / Flag | Environment Variable | Description | Default Value | Possible Values |
| :--- | :--- | :--- | :--- | :--- |
| `project_dir` | N/A | Path to the target project directory to mount | *(Required)* | Any valid directory path |
| `--git-mode` | `ACLI_GIT_MODE` / `ACLI_GIT_PROTECTION` | Git repository protection mode | `ro` | `ro`, `tmpfs`, `rw` |
| `--git-hooks-mode` | `ACLI_GIT_HOOKS_MODE` | Protection mode for `.git/hooks` | `ro` (or `tmpfs` if `git-mode=rw`) | `ro`, `tmpfs`, `rw` |
| `--gitignore-mode` | `ACLI_GITIGNORE_MODE` | Protection mode for files/directories matched by `.gitignore` | `tmpfs` | `tmpfs`, `mask`, `ro`, `rw` |
| `--workspace-protection` / `--no-workspace-protection` | `ACLI_WORKSPACE_PROTECTION` | Protect IDE run configs (`.vscode`, `.idea`) & `.envrc` as read-only | `true` (`--workspace-protection`) | `true`, `false` |
| `--mask-env` / `--no-mask-env` | `ACLI_MASK_ENV` | Mask `.env*` files as 0-byte empty files | `true` (`--mask-env`) | `true`, `false` |
| `--tools-ro` / `--no-tools-ro` | `ACLI_TOOLS_RO` | Mount tool configuration root directories as read-only | `true` (`--tools-ro`) | `true`, `false` |
| `--persistence` | `ACLI_PERSISTENCE` | Session state and persistence storage scoping | `per-project` | `per-project`, `global` |
| `--tools` | `ACLI_TOOLS` | Comma-separated agent CLI tool profiles to mount | `copilot,vibe,antigravity,claude,codex,cline,pi` | Any combination of `copilot`, `vibe`, `antigravity`, `claude`, `codex`, `cline`, `pi` |
| `--memory` | `ACLI_MEMORY` | Container memory limit | `16G` | E.g., `4G`, `8G`, `16G`, `32G` |
| `--proxy` | `ACLI_PROXY` | Force all container traffic through this proxy (`--network=none` + Unix socket bridge) and block all direct network access | *(disabled)* | `http://`, `https://`, `socks4://`, `socks4a://`, `socks5://`, `socks5h://` URL or `host:port` (optional `user:pass@`) |
| `--tinyproxy` | `ACLI_TINYPROXY` | Auto-launch a containerized Alpine `tinyproxy` sidecar (`agcli-tinyproxy`) and force all container traffic through it with optional domain/source allowlisting (no host `tinyproxy` install required) | *(disabled)* | Bare `--tinyproxy` (unfiltered), or comma-separated presets (`apt`, `github`, `npm`, `pypi`, `cargo`, `go`, `docker`, `uv`, `rubygems`, `maven`, `nuget`, `anthropic`/`claude`, `openai`/`codex`, `mistral`/`vibe`, `google`, `copilot`, `huggingface`) and `domain[:port]` / `*.domain[:port]` / `ip[:port]` entries |
| `--pi-llama-url` | `ACLI_PI_LLAMA_URL` | Mount a read-only in-container `~/.pi/agent/models.json` for `pi.dev` pointing its `ollama` provider (`openai-completions`, model `llama-model`) at this base URL | *(disabled)* | Any `http://` or `https://` base URL (e.g. `http://machine.localhost:80/v1`) |
| `--container-opts` | `ACLI_CONTAINER_OPTS` | Additional raw options forwarded to `podman run` | *(empty)* | Any valid `podman run` options string (e.g. `-v /dev/fuse:/dev/fuse`) |

### Gitignore Modes

The `--gitignore-mode` option controls how files and directories matched by `.gitignore` are handled inside the container:

| Mode | Behavior |
| :--- | :--- |
| `tmpfs` *(default)* | Masks gitignored files/directories inside the container (mounts `/dev/null` over files and empty tmpfs over directories). The agent cannot see host-side ignored contents. |
| `mask` | Copies gitignored files/directories into per-project storage (`~/.acli/projects/<slug>/gitignore_masked/`) using Copy-On-Write (with rsync/cp fallback) and mounts them in place of the originals. The agent can freely modify these copies without affecting your host files. |
| `ro` | Mounts gitignored files/directories as **read-only** inside the container. The agent can see them but cannot modify them. |
| `rw` | No protection — gitignored files are accessible read-write through the normal project directory mount. |

---

## Usage Examples

- **Standard Run (Default Protections):**
  ```bash
  uv run acli ~/projects/my-app
  ```

- **Allowing Git Writes while Sandboxing Hooks:**
  ```bash
  uv run acli . --git-mode rw --git-hooks-mode tmpfs
  ```

- **Running with Gitignore Read-Only Protection:**
  ```bash
  uv run acli . --gitignore-mode ro
  ```

- **Running with No Gitignore Protection (full read-write):**
  ```bash
  uv run acli . --gitignore-mode rw
  ```

- **Running with specific tools & reduced memory:**
  ```bash
  uv run acli . --tools vibe,antigravity,claude,codex,cline,pi --memory 8G
  ```

- **Connecting Pi CLI to a Remote llama.cpp Server:**
  `pi` connects natively to a remote `llama.cpp` instance (`llama-server`) via URL and forwards authentication and endpoints into the container:
  ```bash
  export LLAMA_BASE_URL="http://192.168.1.50:8080"
  export LLAMA_API_KEY="my-secret-key"
  uv run acli . --tools pi

  # Or automatically configure in-container ~/.pi/agent/models.json (without modifying host files)
  uv run acli . --tools pi --pi-llama-url="http://machine.localhost:80/v1"
  ```
  When `--pi-llama-url` (or `ACLI_PI_LLAMA_URL`) is passed, `acli` mounts a temporary read-only `~/.pi/agent/models.json` inside the container with the `ollama` (`openai-completions`) provider set to that `baseUrl` (using `LLAMA_API_KEY` if set, otherwise `"ollama"`). When combined with `--tinyproxy`, its host and port are also automatically allowed in the proxy filter.
  `acli` automatically forwards `LLAMA_BASE_URL`, `LLAMA_SERVER_URL`, `LLAMA_API_KEY`, and `HF_TOKEN` into the container and persists Pi's configuration (`~/.pi` containing `agent/auth.json`, `agent/models.json`, `agent/settings.json`, and sessions) either per-project under `~/.acli/projects/<slug>/pi/config` or globally under `~/.pi`.

- **Forcing All Container Traffic Through a Proxy (No Direct Network Access):**
  ```bash
  # Route all traffic through a local HTTP proxy (works even for host 127.0.0.1 proxies)
  uv run acli . --proxy http://127.0.0.1:8080

  # Route all traffic through an authenticated or SOCKS5 proxy
  uv run acli . --proxy socks5://127.0.0.1:1080
  ```
  When `--proxy` (or `ACLI_PROXY`) is set, the container runs with `--network=none` and `--http-proxy=false` so no direct TCP/UDP/DNS traffic can leave the container. `acli` exposes only a Unix domain socket bridged on the host to the configured proxy and starts an in-container loopback forwarder with `HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY` (plus lowercase variants), `NO_PROXY=localhost,127.0.0.1,::1`, and `NODE_USE_ENV_PROXY=1`.

- **Auto-Launching `tinyproxy` with Source & Domain/Port Allowlists:**
  ```bash
  # Allow only package downloads from apt, github, npm, pypi, cargo plus machine.localhost:80
  uv run acli . --tinyproxy "apt,github,npm,pypi,cargo,machine.localhost:80"

  # Launch tinyproxy without a domain allowlist filter (still enforces --network=none proxy-only access)
  uv run acli . --tinyproxy
  ```
  No host `tinyproxy` installation is required — `acli` automatically builds and caches an `agcli-tinyproxy` Alpine image (`apk add --no-cache tinyproxy`) and runs a hardened read-only sidecar container (`--cap-drop=ALL`, `--user 65534:65534`, `--read-only`). When allowlist options are supplied, `acli` mounts a read-only `tinyproxy.conf` with `FilterDefaultDeny Yes` and `ConnectPort` limited to the required ports, routes all dev-container traffic through it via the `--network=none` Unix socket bridge, and stops/removes the sidecar container on exit.

- **Passing extra Podman runtime options:**
  ```bash
  uv run acli . --container-opts "-v /dev/fuse:/dev/fuse"
  ```
