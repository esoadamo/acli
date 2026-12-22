#!/usr/bin/env python3
import argparse
import contextlib
import fnmatch
import ipaddress
import json
import os
import re
import secrets
import selectors
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from dataclasses import dataclass
from pathlib import Path

CONTAINER_SETUP = r"""set -xEeuo pipefail

# Map root's home directory to the host's home path
if [ "$HOST_HOME" != "/root" ]; then
    mkdir -p "$HOST_HOME"
    # Copy the default skeleton files (like .profile or .bashrc if they exist)
    cp -a /root/. "$HOST_HOME"/
    rm -rf /root
    ln -s "$HOST_HOME" /root
    # Update passwd file so root's home directory officially matches HOST_HOME
    sed -i "s|:/root:|:$HOST_HOME:|g" /etc/passwd
    export HOME="$HOST_HOME"
fi

if ! curl --version &> /dev/null ; then
    apt-get update
    apt-get -y install nano micro
    apt-get -y install curl git wget unzip
    apt-get -y install build-essential
    apt-get install -y mingw-w64 binutils-mingw-w64 musl-tools
fi
if ! command -v ps &> /dev/null; then
    apt-get update
    apt-get -y install procps
fi

if ! volta --version &> /dev/null ; then
    curl https://get.volta.sh | bash
    echo 'export PATH="$HOME/.volta/bin/:$PATH"' >> "$HOME/.bashrc"
    . "$HOME/.bashrc"
    volta install node@26.13.0
fi

if ! rustup --version &> /dev/null ; then
    curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y
fi

if ! uv &> /dev/null ; then
    curl -LsSf https://astral.sh/uv/install.sh | sh
    . "$HOME/.local/bin/env"
    # Use a stable Python line that is currently compatible with the Rust/PyO3
    # dependency chain used by several agent CLIs (e.g. mistral-vibe).
    uv python install 3.14.8

    mkdir -p "$HOME/.local/bin"
    ln -sf "$(uv python find 3.14.8)" "$HOME/.local/bin/python"
    ln -sf "$(uv python find 3.14.8)" "$HOME/.local/bin/python3"
fi

if ! agy --help &> /dev/null ; then
    curl -fsSL https://antigravity.google/cli/install.sh | bash
    echo 'alias agy="agy --dangerously-skip-permissions"' >> "$HOME/.bashrc"
fi

if ! copilot --help &> /dev/null; then
    curl -fsSL https://gh.io/copilot-install | bash
fi

if ! vibe --version &> /dev/null; then
    curl -LsSf https://mistral.ai/vibe/install.sh | bash
    echo 'alias vibe="vibe --agent auto-approve"' >> "$HOME/.bashrc"
fi

if ! cn --version &> /dev/null; then
    curl -fsSL https://raw.githubusercontent.com/continuedev/continue/main/extensions/cli/scripts/install.sh | bash
    # Note: /root/ is now a symlink to $HOST_HOME, so this hardcoded path still works perfectly.
    echo 'alias cn="/root/.volta/tools/image/node/*/bin/cn --allow \"*\""' >> "$HOME/.bashrc"
fi

if ! pi --version &> /dev/null; then
    curl -fsSL https://pi.dev/install.sh | sh
fi

if ! claude --version &> /dev/null; then
    curl -fsSL https://claude.ai/install.sh | bash
    echo 'alias claude="IS_SANDBOX=1 claude --dangerously-skip-permissions"' >> "$HOME/.bashrc"
fi

if ! codex --version &> /dev/null; then
    curl -fsSL https://chatgpt.com/codex/install.sh | CODEX_NON_INTERACTIVE=1 sh
    echo 'alias codex="codex --dangerously-bypass-approvals-and-sandbox --no-daemon"' >> "$HOME/.bashrc"
fi

if ! cline --version &> /dev/null; then
    export PATH="$HOME/.volta/bin:$PATH"
    npm install -g cline@3.0.74
    echo 'alias cline="cline --auto-approve"' >> "$HOME/.bashrc"
fi

if ! udocker --version &> /dev/null ; then
    curl -L https://github.com/indigo-dc/udocker/releases/download/1.3.17/udocker-1.3.17.tar.gz > /tmp/udocker-1.3.17.tar.gz
    curl -L https://github.com/jorge-lip/udocker-builds/raw/master/tarballs/udocker-englib-1.2.11.tar.gz > /tmp/udocker-englib-1.2.11.tar.gz
    tar zxvf /tmp/udocker-1.3.17.tar.gz -C /tmp

    mkdir -p "$HOME/.local/bin"
    mv /tmp/udocker-1.3.17 "$HOME/.local/udocker-1.3.17"

    cat << 'UDOCKER_WRAPPER' > "$HOME/.local/bin/udocker"
#!/bin/bash
UDOCKER_BIN="$HOME/.local/udocker-1.3.17/udocker/udocker"

if [ "$1" = "run" ]; then
    shift
    RUN_FLAGS=()
    TARGET=""
    CMD_ARGS=()

    while [ $# -gt 0 ]; do
        case "$1" in
            --name)
                RUN_FLAGS+=("$1" "$2")
                shift 2
                ;;
            --name=*)
                RUN_FLAGS+=("$1")
                shift
                ;;
            -v|--volume|-e|--env|-w|--workdir|-u|--user|-p|--publish)
                RUN_FLAGS+=("$1" "$2")
                shift 2
                ;;
            -v=*|-e=*|-w=*|-u=*|-p=*)
                RUN_FLAGS+=("$1")
                shift
                ;;
            -*)
                RUN_FLAGS+=("$1")
                shift
                ;;
            *)
                TARGET="$1"
                shift
                CMD_ARGS=("$@")
                break
                ;;
        esac
    done

    if [ -z "$TARGET" ]; then
        exec "$UDOCKER_BIN" --allow-root run --help
    fi

    # Check if TARGET is an existing container name or ID
    if "$UDOCKER_BIN" --allow-root ps 2>/dev/null | grep -q -E "\b${TARGET}\b"; then
        CID="$TARGET"
    else
        # Check if TARGET image is present, pull if missing
        if ! "$UDOCKER_BIN" --allow-root images 2>/dev/null | grep -q -E "^\s*${TARGET}\b|\s*${TARGET}:"; then
            echo "Image '${TARGET}' not found locally. Pulling via udocker..."
            "$UDOCKER_BIN" --allow-root pull "$TARGET" || exit $?
        fi
        CID=$("$UDOCKER_BIN" --allow-root create "$TARGET" 2>/dev/null | tail -n1 | tr -d '\r')
        if [ -z "$CID" ]; then
            echo "Error: Failed to create container for '$TARGET'" >&2
            exit 1
        fi
    fi

    exec "$UDOCKER_BIN" --allow-root run "${RUN_FLAGS[@]}" "$CID" "${CMD_ARGS[@]}"
else
    exec "$UDOCKER_BIN" --allow-root "$@"
fi
UDOCKER_WRAPPER

    chmod +x "$HOME/.local/bin/udocker"

    echo 'export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"' >> "$HOME/.bashrc"
    export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"

    cat << 'DOCKER_WRAPPER' > "$HOME/.local/bin/docker"
#!/bin/bash
if [ -S /var/run/docker.sock ]; then
    exec "$HOME/.local/bin/docker.real" "$@"
fi

if [ $# -eq 0 ]; then
    exec udocker --help
fi

CMD="$1"
shift

case "$CMD" in
    compose)
        exec docker-compose "$@"
        ;;
    pull)
        exec udocker pull "$@"
        ;;
    images)
        exec udocker images "$@"
        ;;
    ps)
        exec udocker ps "$@"
        ;;
    rm)
        exec udocker rm "$@"
        ;;
    rmi)
        exec udocker rmi "$@"
        ;;
    run)
        RM_CONTAINER=false
        ENV_ARGS=()
        VOL_ARGS=()
        WORKDIR=""
        CONTAINER_NAME=""
        IMAGE=""
        COMMAND=()

        while [ $# -gt 0 ]; do
            case "$1" in
                --rm)
                    RM_CONTAINER=true
                    shift
                    ;;
                -i|-t|-it|-ti)
                    shift
                    ;;
                -e|--env)
                    ENV_ARGS+=("-e" "$2")
                    shift 2
                    ;;
                -e=*)
                    ENV_ARGS+=("-e" "${1#*=}")
                    shift
                    ;;
                -v|--volume)
                    VOL_ARGS+=("-v" "$2")
                    shift 2
                    ;;
                -v=*)
                    VOL_ARGS+=("-v" "${1#*=}")
                    shift
                    ;;
                -w|--workdir)
                    WORKDIR="$2"
                    shift 2
                    ;;
                -w=*)
                    WORKDIR="${1#*=}"
                    shift
                    ;;
                --name)
                    CONTAINER_NAME="$2"
                    shift 2
                    ;;
                --name=*)
                    CONTAINER_NAME="${1#*=}"
                    shift
                    ;;
                -*)
                    shift
                    ;;
                *)
                    IMAGE="$1"
                    shift
                    COMMAND=("$@")
                    break
                    ;;
            esac
        done

        if [ -z "$IMAGE" ]; then
            echo "Error: No image specified for docker run." >&2
            exit 1
        fi

        RUN_OPTS=()
        TMP_NAME=""
        if [ "$RM_CONTAINER" = true ] && [ -z "$CONTAINER_NAME" ]; then
            TMP_NAME="docker_run_tmp_$$"
            RUN_OPTS+=("--name=$TMP_NAME")
        elif [ -n "$CONTAINER_NAME" ]; then
            RUN_OPTS+=("--name=$CONTAINER_NAME")
        fi

        if [ -n "$WORKDIR" ]; then
            RUN_OPTS+=("-w" "$WORKDIR")
        fi
        RUN_OPTS+=("${ENV_ARGS[@]}")
        RUN_OPTS+=("${VOL_ARGS[@]}")

        udocker run "${RUN_OPTS[@]}" "$IMAGE" "${COMMAND[@]}"
        EXIT_CODE=$?

        if [ "$RM_CONTAINER" = true ] && [ -n "$TMP_NAME" ]; then
            udocker rm "$TMP_NAME" >/dev/null 2>&1
        fi

        exit $EXIT_CODE
        ;;
    *)
        exec udocker "$CMD" "$@"
        ;;
esac
DOCKER_WRAPPER
    cat << 'COMPOSE_WRAPPER' > "$HOME/.local/bin/docker-compose.py"
#!/usr/bin/env python3
import argparse
import os
import re
import signal
import subprocess
import sys
from pathlib import Path

try:
    import yaml
except ImportError:
    yaml = None


def parse_simple_yaml(text):
    services = {}
    current_service = None
    current_key = None

    lines = text.splitlines()
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue

        indent = len(line) - len(line.lstrip())
        if stripped == "services:":
            continue

        if indent == 2 and line.strip().endswith(":"):
            current_service = line.strip()[:-1]
            services[current_service] = {}
            current_key = None
            continue

        if current_service and indent == 4:
            if ":" in stripped:
                k, v = stripped.split(":", 1)
                k = k.strip()
                v = v.strip()
                if not v:
                    current_key = k
                    services[current_service][k] = []
                else:
                    v = v.strip("\"'")
                    services[current_service][k] = v
                    current_key = None
            continue

        if current_service and current_key and indent >= 6:
            item = stripped.lstrip("- ").strip("\"'")
            if isinstance(services[current_service].get(current_key), list):
                services[current_service][current_key].append(item)

    return {"services": services}


def load_compose_file(filepath=None):
    if filepath:
        paths = [Path(filepath)]
    else:
        paths = [
            Path("docker-compose.yml"),
            Path("docker-compose.yaml"),
            Path("compose.yml"),
            Path("compose.yaml"),
        ]

    chosen = None
    for p in paths:
        if p.is_file():
            chosen = p
            break

    if not chosen:
        print("Error: No docker-compose.yml or compose.yml file found.", file=sys.stderr)
        sys.exit(1)

    content = chosen.read_text(encoding="utf-8")
    if yaml is not None:
        try:
            data = yaml.safe_load(content)
            if data and "services" in data:
                return data, chosen
        except Exception:
            pass

    return parse_simple_yaml(content), chosen


def find_udocker_bin():
    home = Path.home()
    local_udocker = home / ".local" / "bin" / "udocker"
    if local_udocker.is_file() and os.access(local_udocker, os.X_OK):
        return str(local_udocker)
    return "udocker"


def get_pid_file(project_name, service_name):
    tmp_dir = Path("/tmp") / ".docker_compose_pids"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    return tmp_dir / f"{project_name}_{service_name}.pid"


def cmd_up(compose_data, compose_file, detached=False):
    project_name = compose_file.parent.resolve().name.lower()
    project_name = re.sub(r"[^a-z0-9_-]", "", project_name) or "compose"
    udocker_bin = find_udocker_bin()

    services = compose_data.get("services", {})
    if not services:
        print("No services found in compose file.", file=sys.stderr)
        return

    for service_name, config in services.items():
        if not isinstance(config, dict):
            continue

        image = config.get("image")
        if not image:
            print(f"Error: Service '{service_name}' has no 'image' specified.", file=sys.stderr)
            continue

        container_name = config.get("container_name") or f"{project_name}_{service_name}_1"

        subprocess.run([udocker_bin, "rm", container_name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        run_args = [udocker_bin, "run"]
        run_args.extend(["--name", container_name])

        volumes = config.get("volumes", [])
        if isinstance(volumes, list):
            for v in volumes:
                run_args.extend(["-v", str(v)])

        env = config.get("environment", [])
        if isinstance(env, list):
            for e in env:
                run_args.extend(["-e", str(e)])
        elif isinstance(env, dict):
            for k, v in env.items():
                run_args.extend(["-e", f"{k}={v}"])

        cmd = config.get("command")
        cmd_list = []
        if isinstance(cmd, str):
            if cmd.startswith("[") and cmd.endswith("]"):
                try:
                    cmd_list = ast.literal_eval(cmd)
                except Exception:
                    cmd_list = [x.strip("\"' ") for x in cmd[1:-1].split(",")]
            else:
                cmd_list = cmd.split()
        elif isinstance(cmd, list):
            cmd_list = [str(x) for x in cmd]

        full_cmd = run_args + [image] + cmd_list

        print(f"Starting {container_name} ({image})...")

        if detached:
            pid_file = get_pid_file(project_name, service_name)
            proc = subprocess.Popen(
                full_cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            pid_file.write_text(str(proc.pid))
            print(f"Started {container_name} in background (PID {proc.pid})")
        else:
            try:
                subprocess.run(full_cmd)
            except KeyboardInterrupt:
                print(f"\nStopping {container_name}...")
                cmd_down(compose_data, compose_file)
                break


def cmd_down(compose_data, compose_file):
    project_name = compose_file.parent.resolve().name.lower()
    project_name = re.sub(r"[^a-z0-9_-]", "", project_name) or "compose"
    udocker_bin = find_udocker_bin()

    services = compose_data.get("services", {})
    for service_name, config in services.items():
        if not isinstance(config, dict):
            continue

        container_name = config.get("container_name") or f"{project_name}_{service_name}_1"

        pid_file = get_pid_file(project_name, service_name)
        if pid_file.is_file():
            try:
                pid = int(pid_file.read_text().strip())
                os.kill(pid, signal.SIGTERM)
                print(f"Stopped background process PID {pid} for {container_name}")
            except Exception:
                pass
            try:
                pid_file.unlink()
            except Exception:
                pass

        print(f"Removing container {container_name}...")
        subprocess.run([udocker_bin, "rm", container_name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def main():
    parser = argparse.ArgumentParser(description="docker-compose wrapper for udocker")
    parser.add_argument("-f", "--file", help="Path to compose file")
    subparsers = parser.add_subparsers(dest="subcommand")

    up_parser = subparsers.add_parser("up", help="Build, (re)create, start, and attach to containers for a service")
    up_parser.add_argument("-d", "--detach", action="store_true", help="Detached mode: Run containers in the background")

    down_parser = subparsers.add_parser("down", help="Stop and remove containers, networks, images, and volumes")

    ps_parser = subparsers.add_parser("ps", help="List containers")

    args, extra = parser.parse_known_args()

    compose_data, compose_file = load_compose_file(args.file)

    if args.subcommand == "up":
        cmd_up(compose_data, compose_file, detached=args.detach)
    elif args.subcommand == "down":
        cmd_down(compose_data, compose_file)
    elif args.subcommand == "ps":
        udocker_bin = find_udocker_bin()
        subprocess.run([udocker_bin, "ps"])
    else:
        if not args.subcommand:
            parser.print_help()


if __name__ == "__main__":
    main()
COMPOSE_WRAPPER
    chmod +x "$HOME/.local/bin/docker-compose.py"

    cat << 'DOCKER_COMPOSE_WRAPPER' > "$HOME/.local/bin/docker-compose"
#!/bin/bash
if [ -S /var/run/docker.sock ]; then
    exec "$HOME/.local/bin/docker-compose.real" "$@"
else
    exec "$HOME/.local/bin/docker-compose.py" "$@"
fi
DOCKER_COMPOSE_WRAPPER

    cat << 'PODMAN_WRAPPER' > "$HOME/.local/bin/podman"
#!/bin/bash
exec docker "$@"
PODMAN_WRAPPER

    cat << 'PODMAN_COMPOSE_WRAPPER' > "$HOME/.local/bin/podman-compose"
#!/bin/bash
exec docker-compose "$@"
PODMAN_COMPOSE_WRAPPER

    chmod +x "$HOME/.local/bin/docker" "$HOME/.local/bin/docker-compose" "$HOME/.local/bin/podman" "$HOME/.local/bin/podman-compose"

    echo 'alias podman="docker"' >> "$HOME/.bashrc"
    echo 'alias podman-compose="docker-compose"' >> "$HOME/.bashrc"

    export UDOCKER_TARBALL=/tmp/udocker-englib-1.2.11.tar.gz
    udocker install

    # Pre-fetch the default medium runner image for act
    udocker pull catthehacker/ubuntu:act-latest

    # Install nektos/act
    if ! act --version &> /dev/null ; then
        curl -L https://github.com/nektos/act/releases/latest/download/act_Linux_x86_64.tar.gz > /tmp/act.tar.gz
        tar -zxvf /tmp/act.tar.gz -C /tmp act
        mv /tmp/act "$HOME/.local/bin/act"
        chmod +x "$HOME/.local/bin/act"
    fi

    # Install static docker client binary
    if [ ! -f "$HOME/.local/bin/docker.real" ] ; then
        curl -L https://download.docker.com/linux/static/stable/x86_64/docker-27.1.1.tgz > /tmp/docker.tgz
        tar -zxvf /tmp/docker.tgz -C /tmp docker/docker
        mv /tmp/docker/docker "$HOME/.local/bin/docker.real"
        chmod +x "$HOME/.local/bin/docker.real"
    fi

    # Install static docker-compose client binary
    if [ ! -f "$HOME/.local/bin/docker-compose.real" ] ; then
        curl -L https://github.com/docker/compose/releases/download/v2.29.1/docker-compose-linux-x86_64 > "$HOME/.local/bin/docker-compose.real"
        chmod +x "$HOME/.local/bin/docker-compose.real"
    fi

    # Install udocker HTTP daemon
    cat << 'UDOCKER_DAEMON_SCRIPT' > "$HOME/.local/bin/udocker_daemon.py"
#!/usr/bin/env python3
import socket
import os
import sys
import json
import urllib.parse
import subprocess
import threading
import struct
import tarfile
import io
import shutil
from http.server import HTTPServer, BaseHTTPRequestHandler

SOCKET_PATH = "/var/run/docker.sock"
UDOCKER_BIN = "/home/adam/.local/udocker-1.3.17/udocker/udocker"

# Databases to map containers and exec processes
containers_db = {}
execs_db = {}

# Ensure the socket is clean before startup
if os.path.exists(SOCKET_PATH):
    try:
        os.remove(SOCKET_PATH)
    except Exception:
        pass

def normalize_image_name(name):
    if name.startswith("docker.io/"):
        name = name[len("docker.io/"):]
    if name.startswith("library/"):
        name = name[len("library/"):]
    return name

def make_frame(stream_type, data):
    # Docker raw stream frame: 1 byte stream type (1=stdout, 2=stderr), 3 bytes empty, 4 bytes size
    return struct.pack(">BXXXI", stream_type, len(data)) + data

def run_udocker_cmd(args):
    cmd = [UDOCKER_BIN, "--allow-root"] + args
    res = subprocess.run(cmd, capture_output=True, text=True)
    return res.returncode, res.stdout, res.stderr

def resolve_container_path(container_root, path_in_container):
    container_root = os.path.abspath(container_root)
    parts = [p for p in path_in_container.split("/") if p and p != "."]
    resolved = container_root
    
    for part in parts:
        if part == "..":
            parent = os.path.dirname(resolved)
            if parent.startswith(container_root):
                resolved = parent
            continue
            
        next_path = os.path.join(resolved, part)
        if os.path.islink(next_path):
            target = os.readlink(next_path)
            if target.startswith("/"):
                resolved = resolve_container_path(container_root, target)
            else:
                resolved = resolve_container_path(container_root, os.path.join(os.path.dirname(next_path), target))
        else:
            resolved = next_path
            
    return resolved

class UnixHTTPServer(HTTPServer):
    def server_bind(self):
        self.socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.socket.bind(self.server_address)
        self.socket.listen(5)

class DockerAPIHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def address_string(self):
        return "unix"

    def handle_error(self, status_code, message):
        self.send_response(status_code)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        self.wfile.write(json.dumps({"message": message}).encode('utf-8'))

    def do_HEAD(self):
        parsed_url = urllib.parse.urlparse(self.path)
        path = parsed_url.path
        query_params = urllib.parse.parse_qs(parsed_url.query)
        
        if path.startswith("/v1."):
            parts = path.split("/", 2)
            if len(parts) > 2:
                path = "/" + parts[2]
            else:
                path = "/"

        if path == "/_ping":
            self.send_response(200)
            self.send_header('API-Version', '1.41')
            self.send_header('Docker-Experimental', 'false')
            self.send_header('Content-Type', 'text/plain')
            self.end_headers()
            return

        elif path.startswith("/containers/") and path.endswith("/archive"):
            parts = path.split("/")
            cid = parts[2]
            src_path_in_container = query_params.get("path", [""])[0]

            if cid in containers_db:
                container_root = f"/home/adam/.udocker/containers/{cid}/ROOT"
                src_path = resolve_container_path(container_root, src_path_in_container)
                
                if not os.path.exists(src_path):
                    self.send_response(404)
                    self.end_headers()
                    return

                # Get path stats
                import base64
                import time
                stat = os.stat(src_path)
                mtime_str = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(stat.st_mtime))
                stat_info = {
                    "name": os.path.basename(src_path),
                    "size": stat.st_size,
                    "mode": stat.st_mode,
                    "mtime": mtime_str,
                    "linkTarget": ""
                }
                if os.path.islink(src_path):
                    stat_info["linkTarget"] = os.readlink(src_path)

                stat_json = json.dumps(stat_info)
                stat_b64 = base64.b64encode(stat_json.encode('utf-8')).decode('utf-8')

                self.send_response(200)
                self.send_header('X-Docker-Container-Path-Stat', stat_b64)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
            else:
                self.send_response(404)
                self.end_headers()
            return

        self.send_response(404)
        self.end_headers()

    def do_GET(self):
        parsed_url = urllib.parse.urlparse(self.path)
        path = parsed_url.path
        query_params = urllib.parse.parse_qs(parsed_url.query)
        
        # Strip API version prefix if present, e.g., /v1.41/info -> /info
        if path.startswith("/v1."):
            parts = path.split("/", 2)
            if len(parts) > 2:
                path = "/" + parts[2]
            else:
                path = "/"

        if path == "/_ping":
            self.send_response(200)
            self.send_header('API-Version', '1.41')
            self.send_header('Docker-Experimental', 'false')
            self.send_header('Content-Type', 'text/plain')
            self.end_headers()
            self.wfile.write(b"OK")
            return

        elif path == "/version":
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            version_info = {
                "Platform": { "Name": "" },
                "Components": [
                    {
                        "Name": "Engine",
                        "Version": "20.10.23",
                        "Details": {
                            "ApiVersion": "1.41",
                            "Arch": "amd64",
                            "BuildTime": "2023-02-01T00:00:00.000000000+00:00",
                            "Experimental": "false",
                            "GitCommit": "7b79a00",
                            "GoVersion": "go1.19.5",
                            "KernelVersion": "6.8.0",
                            "MinAPIVersion": "1.12",
                            "Os": "linux"
                        }
                    }
                ],
                "Version": "20.10.23",
                "ApiVersion": "1.41",
                "MinAPIVersion": "1.12",
                "GitCommit": "7b79a00",
                "GoVersion": "go1.19.5",
                "Os": "linux",
                "Arch": "amd64",
                "KernelVersion": "6.8.0",
                "BuildTime": "2023-02-01T00:00:00.000000000+00:00"
            }
            self.wfile.write(json.dumps(version_info).encode('utf-8'))
            return

        elif path == "/info":
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            info = {
                "ID": "udocker-daemon",
                "Containers": len(containers_db),
                "Images": 1,
                "Driver": "udocker",
                "SystemStatus": None,
                "KernelVersion": "6.8.0",
                "OperatingSystem": "Debian GNU/Linux 12 (bookworm)",
                "OSType": "linux",
                "Architecture": "x86_64",
                "NCPU": 4,
                "MemTotal": 16000000000,
                "ServerVersion": "20.10.0"
            }
            self.wfile.write(json.dumps(info).encode('utf-8'))
            return

        elif path.startswith("/images/") and path.endswith("/json"):
            # Check if specific image exists, return dummy image metadata
            image_name = path[len("/images/"):-len("/json")]
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            img_info = {
                "Id": "sha256:1234567890abcdef1234567890abcdef1234567890abcdef1234567890abcdef",
                "RepoTags": [urllib.parse.unquote(image_name)],
                "Size": 100000000
            }
            self.wfile.write(json.dumps(img_info).encode('utf-8'))
            return

        elif path == "/images/json":
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            # Return alpine and any images pulled
            self.wfile.write(json.dumps([
                {"Id": "sha256:alpine", "RepoTags": ["alpine:latest"]},
                {"Id": "sha256:ubuntu", "RepoTags": ["catthehacker/ubuntu:act-latest"]}
            ]).encode('utf-8'))
            return

        elif path == "/containers/json":
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            res_list = []
            for cid, cdata in containers_db.items():
                res_list.append({
                    "Id": cid,
                    "Names": [f"/acli-task"],
                    "Image": cdata["Image"],
                    "State": cdata["State"],
                    "Status": cdata["State"]
                })
            self.wfile.write(json.dumps(res_list).encode('utf-8'))
            return

        elif path.startswith("/containers/") and path.endswith("/json"):
            cid = path[len("/containers/"):-len("/json")]
            if cid and cid != "json" and cid in containers_db:
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                c_info = {
                    "Id": cid,
                    "State": {
                        "Running": containers_db[cid]["State"] == "running",
                        "Status": containers_db[cid]["State"]
                    },
                    "Config": {
                        "Env": containers_db[cid].get("Env", [])
                    }
                }
                self.wfile.write(json.dumps(c_info).encode('utf-8'))
            else:
                self.handle_error(404, f"No such container: {cid}")
            return

        elif path == "/volumes":
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(json.dumps({"Volumes": [], "Warnings": []}).encode('utf-8'))
            return

        elif path.startswith("/volumes/") and not path.endswith("/json"):
            v_name = path[len("/volumes/"):]
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(json.dumps({
                "CreatedAt": "2020-01-01T00:00:00Z",
                "Driver": "local",
                "Labels": {},
                "Mountpoint": f"/tmp/docker-volumes/{v_name}",
                "Name": v_name,
                "Options": {},
                "Scope": "local"
            }).encode('utf-8'))
            return

        elif path.startswith("/containers/") and path.endswith("/archive"):
            parts = path.split("/")
            cid = parts[2]
            src_path_in_container = query_params.get("path", [""])[0]

            if cid in containers_db:
                container_root = f"/home/adam/.udocker/containers/{cid}/ROOT"
                src_path = resolve_container_path(container_root, src_path_in_container)
                
                if not os.path.exists(src_path):
                    self.handle_error(404, f"Path not found: {src_path_in_container}")
                    return

                # Get path stats
                import base64
                import time
                stat = os.stat(src_path)
                mtime_str = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(stat.st_mtime))
                stat_info = {
                    "name": os.path.basename(src_path),
                    "size": stat.st_size,
                    "mode": stat.st_mode,
                    "mtime": mtime_str,
                    "linkTarget": ""
                }
                if os.path.islink(src_path):
                    stat_info["linkTarget"] = os.readlink(src_path)

                stat_json = json.dumps(stat_info)
                stat_b64 = base64.b64encode(stat_json.encode('utf-8')).decode('utf-8')

                # Create tarball in memory
                tar_stream = io.BytesIO()
                with tarfile.open(fileobj=tar_stream, mode='w') as tar:
                    tar.add(src_path, arcname=os.path.basename(src_path))
                
                tar_data = tar_stream.getvalue()
                
                self.send_response(200)
                self.send_header('X-Docker-Container-Path-Stat', stat_b64)
                self.send_header('Content-Type', 'application/x-tar')
                self.send_header('Content-Length', str(len(tar_data)))
                self.end_headers()
                self.wfile.write(tar_data)
            else:
                self.handle_error(404, f"No such container: {cid}")
            return

        elif path.startswith("/exec/") and path.endswith("/json"):
            exec_id = path[len("/exec/"):-len("/json")]
            if exec_id in execs_db:
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(json.dumps({
                    "ID": exec_id,
                    "Running": execs_db[exec_id].get("Running", False),
                    "ExitCode": execs_db[exec_id].get("ExitCode", 0),
                    "ContainerID": execs_db[exec_id]["container_id"]
                }).encode('utf-8'))
            else:
                self.handle_error(404, f"No such exec: {exec_id}")
            return

        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        parsed_url = urllib.parse.urlparse(self.path)
        path = parsed_url.path
        query_params = urllib.parse.parse_qs(parsed_url.query)
        
        if path.startswith("/v1."):
            parts = path.split("/", 2)
            if len(parts) > 2:
                path = "/" + parts[2]
            else:
                path = "/"

        # Read request body
        content_length = int(self.headers.get('Content-Length', 0))
        if self.headers.get('Transfer-Encoding', '').lower() == 'chunked':
            body = b""
            while True:
                line = self.rfile.readline().strip()
                if not line:
                    break
                chunk_size = int(line, 16)
                if chunk_size == 0:
                    self.rfile.readline()
                    break
                body += self.rfile.read(chunk_size)
                self.rfile.readline()
        else:
            body = self.rfile.read(content_length)

        if path == "/volumes/create":
            body_json = {}
            if body:
                try:
                    body_json = json.loads(body.decode('utf-8'))
                except Exception:
                    pass
            v_name = body_json.get("Name") or f"vol_{os.urandom(4).hex()}"
            v_dir = f"/tmp/docker-volumes/{v_name}"
            os.makedirs(v_dir, exist_ok=True)
            self.send_response(201)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(json.dumps({
                "CreatedAt": "2020-01-01T00:00:00Z",
                "Driver": "local",
                "Labels": {},
                "Mountpoint": v_dir,
                "Name": v_name,
                "Options": {},
                "Scope": "local"
            }).encode('utf-8'))
            return

        elif path == "/images/create":
            from_image = query_params.get("fromImage", [""])[0]
            tag = query_params.get("tag", ["latest"])[0]
            image_name = f"{from_image}:{tag}"
            normalized_name = normalize_image_name(image_name)
            
            # Start pull process
            sys.stderr.write(f"Pulling image via udocker: {normalized_name}\n")
            cmd = [UDOCKER_BIN, "--allow-root", "pull", normalized_name]
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            
            self.wfile.write(json.dumps({"status": f"Pulling from {from_image}", "id": tag}).encode('utf-8') + b"\r\n")
            self.wfile.flush()
            
            while True:
                line = proc.stdout.readline()
                if not line:
                    break
                status_text = line.decode('utf-8', errors='ignore').strip()
                if status_text:
                    try:
                        self.wfile.write(json.dumps({"status": status_text}).encode('utf-8') + b"\r\n")
                        self.wfile.flush()
                    except Exception:
                        break
            proc.wait()
            self.wfile.write(json.dumps({"status": f"Status: Downloaded image {image_name}"}).encode('utf-8') + b"\r\n")
            return

        elif path == "/containers/create":
            body_json = json.loads(body.decode('utf-8'))
            image = body_json.get("Image", "")
            normalized_image = normalize_image_name(image)
            env = body_json.get("Env") or []
            cmd_args = body_json.get("Cmd") or []
            working_dir = body_json.get("WorkingDir") or ""
            host_config = body_json.get("HostConfig") or {}
            binds = host_config.get("Binds") or []

            # Create container using udocker
            sys.stderr.write(f"Creating container from image: {normalized_image}\n")
            ret, stdout, stderr = run_udocker_cmd(["create", normalized_image])
            if ret != 0:
                self.handle_error(500, f"Failed to create container: {stderr}")
                return

            cid = stdout.strip().splitlines()[-1].strip()
            containers_db[cid] = {
                "Image": image,
                "NormalizedImage": normalized_image,
                "Env": env,
                "Cmd": cmd_args,
                "WorkingDir": working_dir,
                "Binds": binds,
                "State": "created"
            }
            
            self.send_response(201)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(json.dumps({"Id": cid, "Warnings": []}).encode('utf-8'))
            return

        elif path.startswith("/containers/") and path.endswith("/start"):
            parts = path.split("/")
            cid = parts[2]
            if cid in containers_db:
                containers_db[cid]["State"] = "running"
                self.send_response(204)
                self.end_headers()
            else:
                self.handle_error(404, f"No such container: {cid}")
            return

        elif path.startswith("/containers/") and path.endswith("/stop"):
            parts = path.split("/")
            cid = parts[2]
            if cid in containers_db:
                containers_db[cid]["State"] = "stopped"
                self.send_response(204)
                self.end_headers()
            else:
                self.handle_error(404, f"No such container: {cid}")
            return

        elif path.startswith("/containers/") and path.endswith("/exec"):
            parts = path.split("/")
            cid = parts[2]
            if cid in containers_db:
                body_json = json.loads(body.decode('utf-8'))
                exec_cmd = body_json.get("Cmd") or []
                exec_env = body_json.get("Env") or []
                
                exec_id = f"exec_{len(execs_db) + 1}_{os.urandom(4).hex()}"
                execs_db[exec_id] = {
                    "container_id": cid,
                    "Cmd": exec_cmd,
                    "Env": exec_env,
                    "ExitCode": 0,
                    "Running": True
                }
                
                self.send_response(201)
                self.send_header('Content-Type', 'application/json')
                self.end_headers()
                self.wfile.write(json.dumps({"Id": exec_id}).encode('utf-8'))
            else:
                self.handle_error(404, f"No such container: {cid}")
            return

        elif path.startswith("/exec/") and path.endswith("/start"):
            parts = path.split("/")
            exec_id = parts[2]
            if exec_id in execs_db:
                exec_data = execs_db[exec_id]
                cid = exec_data["container_id"]
                c_data = containers_db[cid]

                # Combine arguments for udocker run
                run_args = ["run"]
                for bind in c_data.get("Binds", []):
                    run_args.extend(["-v", bind])
                
                # Combine environment
                combined_env = {}
                for e in c_data.get("Env", []):
                    if "=" in e:
                        k, v = e.split("=", 1)
                        combined_env[k] = v
                for e in exec_data.get("Env", []):
                    if "=" in e:
                        k, v = e.split("=", 1)
                        combined_env[k] = v
                for k, v in combined_env.items():
                    run_args.extend(["-e", f"{k}={v}"])

                if c_data.get("WorkingDir"):
                    run_args.extend(["--workdir", c_data["WorkingDir"]])

                run_args.append(cid)
                run_args.extend(exec_data["Cmd"])

                # Build environment for the subprocess running udocker
                sub_env = os.environ.copy()
                sub_env["UDOCKER_LOGLEVEL"] = "0"

                sys.stderr.write(f"Executing in container {cid}: {exec_data['Cmd']}\n")
                proc = subprocess.Popen([UDOCKER_BIN, "--allow-root"] + run_args,
                                      stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE,
                                      env=sub_env)

                self.send_response(101, "Switching Protocols")
                self.send_header('Connection', 'Upgrade')
                self.send_header('Upgrade', 'tcp')
                self.end_headers()

                # Multiplex process output into raw stream frames
                conn = self.wfile
                def reader(stream, stream_type):
                    try:
                        while True:
                            chunk = stream.read(4096)
                            if not chunk:
                                break
                            frame = make_frame(stream_type, chunk)
                            conn.write(frame)
                            conn.flush()
                    except Exception:
                        pass

                t1 = threading.Thread(target=reader, args=(proc.stdout, 1))
                t2 = threading.Thread(target=reader, args=(proc.stderr, 2))
                t1.start()
                t2.start()
                t1.join()
                t2.join()
                proc.wait()
                execs_db[exec_id]["ExitCode"] = proc.returncode
                execs_db[exec_id]["Running"] = False
            else:
                self.handle_error(404, f"No such exec: {exec_id}")
            return

        self.send_response(404)
        self.end_headers()

    def do_PUT(self):
        parsed_url = urllib.parse.urlparse(self.path)
        path = parsed_url.path
        query_params = urllib.parse.parse_qs(parsed_url.query)

        if path.startswith("/v1."):
            parts = path.split("/", 2)
            if len(parts) > 2:
                path = "/" + parts[2]
            else:
                path = "/"

        # Read request body
        content_length = int(self.headers.get('Content-Length', 0))
        if self.headers.get('Transfer-Encoding', '').lower() == 'chunked':
            body = b""
            while True:
                line = self.rfile.readline().strip()
                if not line:
                    break
                chunk_size = int(line, 16)
                if chunk_size == 0:
                    self.rfile.readline()
                    break
                body += self.rfile.read(chunk_size)
                self.rfile.readline()
        else:
            body = self.rfile.read(content_length)

        if path.startswith("/containers/") and path.endswith("/archive"):
            parts = path.split("/")
            cid = parts[2]
            dest_path_in_container = query_params.get("path", [""])[0]

            if cid in containers_db:
                container_root = f"/home/adam/.udocker/containers/{cid}/ROOT"
                dest_root = resolve_container_path(container_root, dest_path_in_container)
                os.makedirs(dest_root, exist_ok=True)

                sys.stderr.write(f"Extracting archive to container {cid} path {dest_path_in_container} -> {dest_root}\n")
                try:
                    tar = tarfile.open(fileobj=io.BytesIO(body))
                    sys.stderr.write(f"Tarball members: {[m.name for m in tar.getmembers()]}\n")
                    try:
                        tar.extractall(path=dest_root, filter='fully_trusted')
                    except TypeError:
                        tar.extractall(path=dest_root)
                    tar.close()
                    
                    self.send_response(200)
                    self.end_headers()
                except Exception as e:
                    import traceback
                    sys.stderr.write(f"Tarball extraction failed: {str(e)}\n")
                    traceback.print_exc(file=sys.stderr)
                    self.handle_error(500, f"Failed to extract tarball: {str(e)}")
            else:
                self.handle_error(404, f"No such container: {cid}")
            return

        self.send_response(404)
        self.end_headers()

    def do_DELETE(self):
        parsed_url = urllib.parse.urlparse(self.path)
        path = parsed_url.path
        
        if path.startswith("/v1."):
            parts = path.split("/", 2)
            if len(parts) > 2:
                path = "/" + parts[2]
            else:
                path = "/"

        if path.startswith("/containers/"):
            parts = path.split("/")
            cid = parts[2]
            sys.stderr.write(f"Removing container: {cid}\n")
            run_udocker_cmd(["rm", cid])
            if cid in containers_db:
                del containers_db[cid]
            self.send_response(204)
            self.end_headers()
            return

        elif path.startswith("/volumes/"):
            v_name = path[len("/volumes/"):]
            v_dir = f"/tmp/docker-volumes/{v_name}"
            if os.path.exists(v_dir):
                shutil.rmtree(v_dir, ignore_errors=True)
            self.send_response(204)
            self.end_headers()
            return

        self.send_response(404)
        self.end_headers()

def main():
    sys.stderr.write(f"Starting udocker daemon on {SOCKET_PATH}\n")
    server = UnixHTTPServer(SOCKET_PATH, DockerAPIHandler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        if os.path.exists(SOCKET_PATH):
            os.remove(SOCKET_PATH)

if __name__ == "__main__":
    main()

UDOCKER_DAEMON_SCRIPT
    chmod +x "$HOME/.local/bin/udocker_daemon.py"

    # Start the daemon in .bashrc if not running
    cat << 'BASHRC_DAEMON_STARTER' >> "$HOME/.bashrc"
if [ ! -S /var/run/docker.sock ]; then
    python3 "$HOME/.local/bin/udocker_daemon.py" > /tmp/udocker_daemon.log 2>&1 &
    for i in {1..30}; do
        [ -S /var/run/docker.sock ] && break
        sleep 0.1
    done
fi
BASHRC_DAEMON_STARTER
fi
rm -rv /tmp/*
"""


CONTAINER_PROXY_FORWARDER = r"""#!/usr/bin/env python3
import json
import os
import signal
import socket
import sys
import threading

CONFIG_PATH = "/run/acli-proxy/config.json"


def _pipe(src, dst):
    try:
        while True:
            data = src.recv(65536)
            if not data:
                break
            dst.sendall(data)
    except OSError:
        pass
    finally:
        try:
            dst.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def _handle_client(client_sock, socket_path):
    upstream = None
    try:
        try:
            client_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        upstream = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        upstream.connect(socket_path)
        t = threading.Thread(target=_pipe, args=(upstream, client_sock), daemon=True)
        t.start()
        _pipe(client_sock, upstream)
        t.join()
    except OSError:
        pass
    finally:
        try:
            client_sock.close()
        except OSError:
            pass
        if upstream is not None:
            try:
                upstream.close()
            except OSError:
                pass


def _serve(server_sock, socket_path):
    while True:
        try:
            client_sock, _ = server_sock.accept()
        except OSError:
            break
        threading.Thread(
            target=_handle_client,
            args=(client_sock, socket_path),
            daemon=True,
        ).start()


def main():
    config_path = sys.argv[1] if len(sys.argv) > 1 else CONFIG_PATH
    with open(config_path, "r", encoding="utf-8") as f:
        cfg = json.load(f)

    socket_path = cfg["socket"]
    scheme = cfg["scheme"]
    proxy_host = cfg.get("host", "127.0.0.1")
    userinfo = cfg.get("userinfo", "")
    no_proxy = cfg.get("no_proxy", "localhost,127.0.0.1,::1")
    exec_cmd = cfg.get("exec", ["bash"])

    if not os.path.exists(socket_path):
        print(f"E: proxy socket not found: {socket_path}", file=sys.stderr)
        sys.exit(1)

    server_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server_sock.bind(("127.0.0.1", 0))
    server_sock.listen(128)
    port = server_sock.getsockname()[1]

    parent_pid = os.getpid()
    pid = os.fork()
    if pid == 0:
        try:
            import ctypes
            libc = ctypes.CDLL("libc.so.6")
            libc.prctl(1, signal.SIGTERM)
        except Exception:
            pass
        if os.getppid() != parent_pid:
            os._exit(0)
        try:
            os.setsid()
        except OSError:
            pass
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        devnull = os.open(os.devnull, os.O_RDWR)
        os.dup2(devnull, 0)
        os.dup2(devnull, 1)
        os.dup2(devnull, 2)
        if devnull > 2:
            os.close(devnull)
        _serve(server_sock, socket_path)
        os._exit(0)

    server_sock.close()

    auth = f"{userinfo}@" if userinfo else ""
    proxy_url = f"{scheme}://{auth}{proxy_host}:{port}"

    for var in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
        os.environ[var] = proxy_url
    os.environ["NO_PROXY"] = no_proxy
    os.environ["no_proxy"] = no_proxy
    os.environ["NODE_USE_ENV_PROXY"] = "1"

    os.execvp(exec_cmd[0], exec_cmd)


if __name__ == "__main__":
    main()
"""

PROXY_DEFAULT_PORTS = {
    "http": 80,
    "https": 443,
    "socks4": 1080,
    "socks4a": 1080,
    "socks5": 1080,
    "socks5h": 1080,
}

PROXY_CONTAINER_SCHEMES = {
    "http": "http",
    "https": "https",
    "socks4": "socks4a",
    "socks4a": "socks4a",
    "socks5": "socks5h",
    "socks5h": "socks5h",
}

CONTAINER_PROXY_DIR = "/run/acli-proxy"
CONTAINER_PROXY_SOCKET = f"{CONTAINER_PROXY_DIR}/proxy.sock"
CONTAINER_PROXY_SCRIPT = f"{CONTAINER_PROXY_DIR}/proxy_forwarder.py"
CONTAINER_PROXY_CONFIG = f"{CONTAINER_PROXY_DIR}/config.json"

TINYPROXY_PRESETS: dict[str, dict[str, tuple]] = {
    "apt": {
        "domains": (
            "deb.debian.org",
            "*.deb.debian.org",
            "security.debian.org",
            "ftp.debian.org",
            "*.debian.org",
            "archive.ubuntu.com",
            "security.ubuntu.com",
            "*.archive.ubuntu.com",
        ),
        "ports": (443,),
    },
    "github": {
        "domains": (
            "github.com",
            "*.github.com",
            "githubusercontent.com",
            "*.githubusercontent.com",
            "ghcr.io",
            "*.ghcr.io",
            "github.io",
            "*.github.io",
        ),
        "ports": (443,),
    },
    "npm": {
        "domains": (
            "registry.npmjs.org",
            "npmjs.org",
            "*.npmjs.org",
            "npmjs.com",
            "*.npmjs.com",
            "registry.yarnpkg.com",
            "nodejs.org",
            "*.nodejs.org",
        ),
        "ports": (443,),
    },
    "pypi": {
        "domains": (
            "pypi.org",
            "*.pypi.org",
            "files.pythonhosted.org",
            "*.pythonhosted.org",
            "pypi.python.org",
        ),
        "ports": (443,),
    },
    "cargo": {
        "domains": (
            "crates.io",
            "*.crates.io",
            "static.rust-lang.org",
            "sh.rustup.rs",
        ),
        "ports": (443,),
    },
    "go": {
        "domains": (
            "proxy.golang.org",
            "sum.golang.org",
            "index.golang.org",
            "pkg.go.dev",
            "dl.google.com",
        ),
        "ports": (443,),
    },
    "docker": {
        "domains": (
            "registry-1.docker.io",
            "auth.docker.io",
            "index.docker.io",
            "*.docker.io",
            "production.cloudflare.docker.com",
            "*.docker.com",
        ),
        "ports": (443,),
    },
    "uv": {
        "domains": (
            "astral.sh",
            "*.astral.sh",
            "pypi.org",
            "*.pypi.org",
            "files.pythonhosted.org",
            "*.pythonhosted.org",
            "github.com",
            "*.github.com",
            "*.githubusercontent.com",
        ),
        "ports": (443,),
    },
    "rubygems": {
        "domains": (
            "rubygems.org",
            "*.rubygems.org",
        ),
        "ports": (443,),
    },
    "maven": {
        "domains": (
            "repo1.maven.org",
            "repo.maven.apache.org",
        ),
        "ports": (443,),
    },
    "nuget": {
        "domains": (
            "api.nuget.org",
            "*.nuget.org",
        ),
        "ports": (443,),
    },
    "anthropic": {
        "domains": (
            "api.anthropic.com",
            "claude.ai",
            "console.anthropic.com",
            "platform.claude.com",
        ),
        "ports": (443,),
    },
    "claude": {
        "domains": (
            "api.anthropic.com",
            "claude.ai",
            "console.anthropic.com",
            "platform.claude.com",
        ),
        "ports": (443,),
    },
    "openai": {
        "domains": (
            "api.openai.com",
            "chatgpt.com",
            "auth.openai.com",
        ),
        "ports": (443,),
    },
    "codex": {
        "domains": (
            "api.openai.com",
            "chatgpt.com",
            "auth.openai.com",
        ),
        "ports": (443,),
    },
    "mistral": {
        "domains": (
            "api.mistral.ai",
            "console.mistral.ai",
        ),
        "ports": (443,),
    },
    "vibe": {
        "domains": (
            "api.mistral.ai",
            "console.mistral.ai",
        ),
        "ports": (443,),
    },
    "google": {
        "domains": (
            "generativelanguage.googleapis.com",
            "cloudcode-pa.googleapis.com",
            "oauth2.googleapis.com",
            "accounts.google.com",
            "*.googleapis.com",
        ),
        "ports": (443,),
    },
    "copilot": {
        "domains": (
            "api.githubcopilot.com",
            "copilot-proxy.githubusercontent.com",
            "github.com",
            "api.github.com",
        ),
        "ports": (443,),
    },
    "huggingface": {
        "domains": (
            "huggingface.co",
            "*.huggingface.co",
            "*.hf.co",
        ),
        "ports": (443,),
    },
}

DEFAULT_NO_PROXY = "localhost,127.0.0.1,::1"


@dataclass(frozen=True)
class TinyproxyConfig:
    filter_patterns: tuple[str, ...]
    connect_ports: tuple[int, ...]
    allowed_hosts: tuple[str, ...]


def _escape_bre(text: str) -> str:
    out = []
    for ch in text:
        if ch in r"\.[]^*$":
            out.append("\\" + ch)
        else:
            out.append(ch)
    return "".join(out)


def _domain_to_bre_patterns(domain: str) -> list[str]:
    if domain.startswith("*."):
        base = domain[2:]
        return [rf"\.{_escape_bre(base)}$"]
    try:
        ip_obj = ipaddress.ip_address(domain)
        if isinstance(ip_obj, ipaddress.IPv6Address):
            escaped = _escape_bre(domain)
            return [f"^{escaped}$", rf"^\[{escaped}\]$"]
    except ValueError:
        pass
    return [f"^{_escape_bre(domain)}$"]


def _validate_tinyproxy_host(host: str, raw_entry: str) -> str:
    if not host:
        raise ValueError(f"Missing host in tinyproxy rule {raw_entry!r}")
    if any(ch.isspace() for ch in host):
        raise ValueError(f"Host must not contain whitespace in tinyproxy rule {raw_entry!r}")

    # IPv4/IPv6 literal
    try:
        ipaddress.ip_address(host)
        return host
    except ValueError:
        pass

    check_host = host[2:] if host.startswith("*.") else host
    if not check_host or check_host.startswith(".") or check_host.endswith(".") or ".." in check_host:
        raise ValueError(f"Invalid host in tinyproxy rule {raw_entry!r}")

    for label in check_host.split("."):
        if not label or label.startswith("-") or label.endswith("-"):
            raise ValueError(f"Invalid host label in tinyproxy rule {raw_entry!r}")
        if not re.fullmatch(r"[A-Za-z0-9_-]+", label):
            raise ValueError(f"Invalid character in host in tinyproxy rule {raw_entry!r}")
    return host.lower()


def parse_tinyproxy_spec(raw_spec: str) -> TinyproxyConfig:
    spec = raw_spec.strip()
    if not spec:
        return TinyproxyConfig(filter_patterns=(), connect_ports=(443,), allowed_hosts=())

    tokens = [tok.strip() for tok in spec.split(",")]
    non_empty = [tok for tok in tokens if tok]
    if not non_empty:
        raise ValueError(f"Invalid tinyproxy specification: {raw_spec!r}")

    patterns: list[str] = []
    seen_patterns: set[str] = set()
    ports: set[int] = set()
    allowed_hosts: list[str] = []
    seen_hosts: set[str] = set()

    def add_host(host_pattern: str):
        if host_pattern not in seen_hosts:
            seen_hosts.add(host_pattern)
            allowed_hosts.append(host_pattern)
        for pat in _domain_to_bre_patterns(host_pattern):
            if pat not in seen_patterns:
                seen_patterns.add(pat)
                patterns.append(pat)

    for entry in non_empty:
        if any(ch.isspace() for ch in entry):
            raise ValueError(f"Tinyproxy rule must not contain whitespace: {entry!r}")

        lower = entry.lower()
        if ":" not in entry and "/" not in entry and "." not in entry and lower in TINYPROXY_PRESETS:
            preset = TINYPROXY_PRESETS[lower]
            for dom in preset["domains"]:
                add_host(dom)
            ports.update(preset["ports"])
            continue

        # Parse custom domain / host[:port] / http(s)://host[:port]
        scheme = None
        target = entry
        if "://" in target:
            scheme_part, rest = target.split("://", 1)
            scheme = scheme_part.lower()
            if scheme not in ("http", "https"):
                raise ValueError(f"Unsupported scheme in tinyproxy rule {entry!r} (only http/https supported)")
            if "/" in rest and rest.rstrip("/") != rest.split("/", 1)[0]:
                raise ValueError(f"Tinyproxy rule must not include a URL path: {entry!r}")
            target = rest.rstrip("/")
        elif "/" in target:
            raise ValueError(f"Tinyproxy rule must not include a path: {entry!r}")

        host_part: str
        port: int | None = None

        if target.startswith("["):
            close_idx = target.find("]")
            if close_idx == -1:
                raise ValueError(f"Invalid IPv6 host in tinyproxy rule {entry!r}")
            host_part = target[1:close_idx]
            remainder = target[close_idx + 1 :]
            if remainder:
                if not remainder.startswith(":"):
                    raise ValueError(f"Invalid port syntax in tinyproxy rule {entry!r}")
                port_str = remainder[1:]
                if not port_str.isdigit():
                    raise ValueError(f"Invalid port in tinyproxy rule {entry!r}")
                port = int(port_str)
        elif ":" in target:
            if target.count(":") > 1:
                # Bare IPv6 address without brackets or port
                try:
                    ipaddress.ip_address(target)
                    host_part = target
                except ValueError as e:
                    raise ValueError(f"Invalid host/port in tinyproxy rule {entry!r}") from e
            else:
                host_part, port_str = target.rsplit(":", 1)
                if not port_str.isdigit():
                    raise ValueError(f"Invalid port in tinyproxy rule {entry!r}")
                port = int(port_str)
        else:
            host_part = target

        if port is not None and not (1 <= port <= 65535):
            raise ValueError(f"Port must be between 1 and 65535 in tinyproxy rule {entry!r}")

        is_single_label = (
            "." not in host_part
            and ":" not in host_part
            and host_part.lower() != "localhost"
        )
        if is_single_label and port is None and scheme is None:
            available = ", ".join(sorted(TINYPROXY_PRESETS))
            raise ValueError(
                f"Unknown tinyproxy source preset {entry!r} "
                f"(available presets: {available}; for custom hosts specify a domain or host:port)"
            )

        validated_host = _validate_tinyproxy_host(host_part, entry)
        add_host(validated_host)

        if port is not None:
            ports.add(port)
        elif scheme == "http":
            ports.add(80)
        else:
            ports.add(443)

    return TinyproxyConfig(
        filter_patterns=tuple(patterns),
        connect_ports=tuple(sorted(ports) or [443]),
        allowed_hosts=tuple(allowed_hosts),
    )


def compute_no_proxy(allowed_hosts: tuple[str, ...]) -> str:
    entries = ["localhost", "127.0.0.1", "::1"]
    for host in allowed_hosts:
        h = host.lower().removeprefix("*.")
        if h == "localhost" or h.endswith(".localhost"):
            if "localhost" in entries:
                entries.remove("localhost")
        elif h == "127.0.0.1" or h.startswith("127."):
            if "127.0.0.1" in entries:
                entries.remove("127.0.0.1")
        elif h == "::1":
            if "::1" in entries:
                entries.remove("::1")
    return ",".join(entries)


def parse_pi_llama_url(raw_url: str) -> tuple[str, str, int]:
    url = raw_url.strip()
    if not url:
        raise ValueError("Pi llama URL cannot be empty")
    if any(ch.isspace() for ch in url):
        raise ValueError(f"Pi llama URL must not contain whitespace: {raw_url!r}")
    parsed = urllib.parse.urlsplit(url)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError(
            f"Unsupported scheme in --pi-llama-url {raw_url!r} (expected http:// or https://)"
        )
    host = parsed.hostname
    if not host:
        raise ValueError(f"Missing host in --pi-llama-url: {raw_url!r}")
    try:
        port = parsed.port
    except ValueError as e:
        raise ValueError(f"Invalid port in --pi-llama-url {raw_url!r}: {e}") from e
    if port is None:
        port = 443 if scheme == "https" else 80
    if not (1 <= port <= 65535):
        raise ValueError(f"Port must be between 1 and 65535 in --pi-llama-url: {port}")
    return url, host, port


def build_pi_models_json(llama_url: str, api_key: str = "ollama") -> str:
    payload = {
        "$schema": "https://pi.dev/schemas/models.schema.json",
        "providers": {
            "ollama": {
                "baseUrl": llama_url,
                "api": "openai-completions",
                "apiKey": api_key,
                "models": [
                    {"id": "llama-model"},
                ],
            }
        },
    }
    return json.dumps(payload, indent=2) + "\n"


def merge_tinyproxy_host_port(config: TinyproxyConfig, host: str, port: int) -> TinyproxyConfig:
    connect_ports = tuple(sorted(set(config.connect_ports) | {port}))
    allowed_hosts = (
        config.allowed_hosts
        if host in config.allowed_hosts
        else config.allowed_hosts + (host,)
    )
    if not config.filter_patterns:
        return TinyproxyConfig(
            filter_patterns=(),
            connect_ports=connect_ports,
            allowed_hosts=allowed_hosts,
        )
    patterns = list(config.filter_patterns)
    for pat in _domain_to_bre_patterns(host):
        if pat not in patterns:
            patterns.append(pat)
    return TinyproxyConfig(
        filter_patterns=tuple(patterns),
        connect_ports=connect_ports,
        allowed_hosts=allowed_hosts,
    )


def find_tinyproxy_binary() -> str | None:
    binary = shutil.which("tinyproxy")
    if binary:
        return binary
    for candidate in ("/usr/sbin/tinyproxy", "/usr/local/sbin/tinyproxy", "/sbin/tinyproxy"):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def _pick_free_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def build_tinyproxy_conf(
    port: int,
    log_path: Path,
    connect_ports: tuple[int, ...],
    filter_path: Path | None = None,
) -> str:
    lines = [
        f"Port {port}",
        "Listen 127.0.0.1",
        "Timeout 600",
        "MaxClients 100",
        "Allow 127.0.0.1",
        "LogLevel Error",
        f'LogFile "{log_path}"',
    ]
    for cport in connect_ports or (443,):
        lines.append(f"ConnectPort {cport}")
    if filter_path is not None:
        lines.append(f'Filter "{filter_path}"')
        lines.append("FilterDefaultDeny Yes")
    return "\n".join(lines) + "\n"


class TinyproxyServer:
    def __init__(
        self,
        config: TinyproxyConfig,
        binary: str | None = None,
        startup_timeout: float = 5.0,
    ):
        self.config = config
        self.binary = binary
        self.startup_timeout = startup_timeout
        self.temp_dir: Path | None = None
        self.config_path: Path | None = None
        self.filter_path: Path | None = None
        self.log_path: Path | None = None
        self.port: int | None = None
        self._proc: subprocess.Popen | None = None

    def start(self):
        binary = self.binary or find_tinyproxy_binary()
        if not binary:
            raise FileNotFoundError(
                "tinyproxy binary not found in PATH or /usr/sbin/tinyproxy; please install tinyproxy"
            )

        temp_dir = Path(tempfile.mkdtemp(prefix="acli-tinyproxy-"))
        os.chmod(temp_dir, 0o700)
        self.temp_dir = temp_dir
        self.log_path = temp_dir / "tinyproxy.log"
        self.config_path = temp_dir / "tinyproxy.conf"

        try:
            self.port = _pick_free_local_port()
            if self.config.filter_patterns:
                self.filter_path = temp_dir / "filter"
                self.filter_path.write_text(
                    "\n".join(self.config.filter_patterns) + "\n",
                    encoding="utf-8",
                )
            else:
                self.filter_path = None

            conf_text = build_tinyproxy_conf(
                port=self.port,
                log_path=self.log_path,
                connect_ports=self.config.connect_ports,
                filter_path=self.filter_path,
            )
            self.config_path.write_text(conf_text, encoding="utf-8")

            self._proc = subprocess.Popen(
                [binary, "-d", "-c", str(self.config_path)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
            )

            deadline = time.monotonic() + self.startup_timeout
            while time.monotonic() < deadline:
                ret = self._proc.poll()
                if ret is not None:
                    stderr_text = ""
                    if self._proc.stderr is not None:
                        try:
                            stderr_text = self._proc.stderr.read().strip()
                        except Exception:
                            pass
                    log_text = ""
                    if self.log_path.is_file():
                        try:
                            log_text = self.log_path.read_text(encoding="utf-8", errors="ignore").strip()
                        except Exception:
                            pass
                    details = "; ".join(part for part in (stderr_text, log_text) if part)
                    raise RuntimeError(
                        f"tinyproxy exited prematurely with code {ret}"
                        + (f": {details}" if details else "")
                    )
                try:
                    with socket.create_connection(("127.0.0.1", self.port), timeout=0.2):
                        return
                except OSError:
                    time.sleep(0.05)

            raise RuntimeError(f"Timed out waiting for tinyproxy to listen on 127.0.0.1:{self.port}")
        except Exception:
            self.stop()
            raise

    def stop(self):
        if self._proc is not None:
            proc = self._proc
            self._proc = None
            if proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    try:
                        proc.kill()
                        proc.wait(timeout=2.0)
                    except Exception:
                        pass
                except Exception:
                    pass
            if proc.stderr is not None:
                try:
                    proc.stderr.close()
                except Exception:
                    pass
        if self.temp_dir is not None:
            shutil.rmtree(self.temp_dir, ignore_errors=True)
            self.temp_dir = None

    def __enter__(self) -> "TinyproxyServer":
        self.start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.stop()


@dataclass(frozen=True)
class ProxyConfig:
    scheme: str
    container_scheme: str
    host: str
    port: int
    userinfo: str
    container_host: str
    add_host: str | None


def parse_proxy_url(raw_proxy: str) -> ProxyConfig:
    proxy_str = raw_proxy.strip()
    if not proxy_str:
        raise ValueError("Proxy URL cannot be empty")
    if any(ch.isspace() for ch in proxy_str):
        raise ValueError(f"Proxy URL must not contain whitespace: {raw_proxy!r}")

    normalized = proxy_str if "://" in proxy_str else f"http://{proxy_str}"
    parsed = urllib.parse.urlsplit(normalized)

    scheme = parsed.scheme.lower()
    if scheme not in PROXY_DEFAULT_PORTS:
        supported = ", ".join(sorted(PROXY_DEFAULT_PORTS))
        raise ValueError(f"Unsupported proxy scheme {scheme!r} (supported: {supported})")

    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ValueError(f"Proxy URL must not include a path, query, or fragment: {raw_proxy!r}")

    host = parsed.hostname
    if not host:
        raise ValueError(f"Proxy URL is missing a host: {raw_proxy!r}")

    try:
        port = parsed.port
    except ValueError as e:
        raise ValueError(f"Invalid proxy port in {raw_proxy!r}: {e}") from e

    if port is None:
        port = PROXY_DEFAULT_PORTS[scheme]
    if not (1 <= port <= 65535):
        raise ValueError(f"Proxy port must be between 1 and 65535: {port}")

    userinfo = ""
    if "@" in parsed.netloc:
        userinfo, _ = parsed.netloc.rsplit("@", 1)

    container_scheme = PROXY_CONTAINER_SCHEMES[scheme]
    container_host = "127.0.0.1"
    add_host = None

    if scheme == "https":
        is_ip = False
        try:
            ipaddress.ip_address(host)
            is_ip = True
        except ValueError:
            pass
        if not is_ip:
            container_host = host
            if host.lower() != "localhost":
                add_host = f"{host}:127.0.0.1"

    return ProxyConfig(
        scheme=scheme,
        container_scheme=container_scheme,
        host=host,
        port=port,
        userinfo=userinfo,
        container_host=container_host,
        add_host=add_host,
    )


def _pipe_sockets(src: socket.socket, dst: socket.socket):
    try:
        while True:
            data = src.recv(65536)
            if not data:
                break
            dst.sendall(data)
    except OSError:
        pass
    finally:
        try:
            dst.shutdown(socket.SHUT_WR)
        except OSError:
            pass


class HostProxyBridge:
    def __init__(
        self,
        config: ProxyConfig,
        connect_timeout: float = 30.0,
        no_proxy: str = DEFAULT_NO_PROXY,
    ):
        self.config = config
        self.connect_timeout = connect_timeout
        self.no_proxy = no_proxy
        self.temp_dir: Path | None = None
        self.socket_path: Path | None = None
        self.forwarder_path: Path | None = None
        self.config_path: Path | None = None
        self._server_sock: socket.socket | None = None
        self._stop_event = threading.Event()
        self._wakeup_r: int | None = None
        self._wakeup_w: int | None = None
        self._accept_thread: threading.Thread | None = None
        self._active_sockets: set[socket.socket] = set()
        self._sockets_lock = threading.Lock()

    def _register_socket(self, sock: socket.socket):
        with self._sockets_lock:
            self._active_sockets.add(sock)

    def _unregister_socket(self, sock: socket.socket):
        with self._sockets_lock:
            self._active_sockets.discard(sock)

    def _handle_client(self, client_sock: socket.socket):
        upstream_sock = None
        self._register_socket(client_sock)
        try:
            upstream_sock = socket.create_connection(
                (self.config.host, self.config.port),
                timeout=self.connect_timeout,
            )
            upstream_sock.settimeout(None)
            try:
                upstream_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
            self._register_socket(upstream_sock)

            t = threading.Thread(
                target=_pipe_sockets,
                args=(upstream_sock, client_sock),
                daemon=True,
            )
            t.start()
            _pipe_sockets(client_sock, upstream_sock)
            t.join()
        except OSError:
            pass
        finally:
            self._unregister_socket(client_sock)
            try:
                client_sock.close()
            except OSError:
                pass
            if upstream_sock is not None:
                self._unregister_socket(upstream_sock)
                try:
                    upstream_sock.close()
                except OSError:
                    pass

    def _accept_loop(self):
        assert self._server_sock is not None
        assert self._wakeup_r is not None
        sel = selectors.DefaultSelector()
        try:
            sel.register(self._server_sock, selectors.EVENT_READ)
            sel.register(self._wakeup_r, selectors.EVENT_READ)
            while not self._stop_event.is_set():
                try:
                    events = sel.select()
                except OSError:
                    break
                for key, _ in events:
                    if key.fileobj == self._wakeup_r:
                        return
                    try:
                        client_sock, _ = self._server_sock.accept()
                    except OSError:
                        return
                    threading.Thread(
                        target=self._handle_client,
                        args=(client_sock,),
                        daemon=True,
                    ).start()
        finally:
            sel.close()

    def start(self):
        temp_dir = Path(tempfile.mkdtemp(prefix="acli-proxy-"))
        sock_path = temp_dir / "proxy.sock"
        if len(str(sock_path).encode("utf-8")) >= 100:
            shutil.rmtree(temp_dir, ignore_errors=True)
            temp_dir = Path(tempfile.mkdtemp(prefix="acli-p-", dir="/tmp"))
            sock_path = temp_dir / "proxy.sock"

        os.chmod(temp_dir, 0o700)
        self.temp_dir = temp_dir
        self.socket_path = sock_path
        self.forwarder_path = temp_dir / "proxy_forwarder.py"
        self.config_path = temp_dir / "config.json"

        try:
            self.forwarder_path.write_text(CONTAINER_PROXY_FORWARDER, encoding="utf-8")
            os.chmod(self.forwarder_path, 0o755)

            cfg_data = {
                "socket": CONTAINER_PROXY_SOCKET,
                "scheme": self.config.container_scheme,
                "host": self.config.container_host,
                "userinfo": self.config.userinfo,
                "no_proxy": self.no_proxy,
                "exec": ["bash"],
            }
            self.config_path.write_text(json.dumps(cfg_data), encoding="utf-8")
            os.chmod(self.config_path, 0o644)

            server_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            server_sock.bind(str(self.socket_path))
            os.chmod(self.socket_path, 0o666)
            server_sock.listen(128)
            self._server_sock = server_sock
            self._wakeup_r, self._wakeup_w = os.pipe()

            self._accept_thread = threading.Thread(target=self._accept_loop, daemon=True)
            self._accept_thread.start()
        except Exception:
            self.stop()
            raise

    def stop(self):
        self._stop_event.set()
        if self._wakeup_w is not None:
            try:
                os.write(self._wakeup_w, b"x")
            except OSError:
                pass
        if self._server_sock is not None:
            try:
                self._server_sock.close()
            except OSError:
                pass
            self._server_sock = None
        with self._sockets_lock:
            sockets_to_close = list(self._active_sockets)
            self._active_sockets.clear()
        for sock in sockets_to_close:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass
        if self._accept_thread is not None:
            self._accept_thread.join(timeout=2.0)
            self._accept_thread = None
        for fd_attr in ("_wakeup_r", "_wakeup_w"):
            fd = getattr(self, fd_attr)
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
                setattr(self, fd_attr, None)
        if self.temp_dir is not None:
            shutil.rmtree(self.temp_dir, ignore_errors=True)
            self.temp_dir = None

    def __enter__(self) -> "HostProxyBridge":
        self.start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.stop()


def has_conflicting_network_opt(container_opts: list[str]) -> bool:
    for opt in container_opts:
        if opt in ("--network", "--net", "--http-proxy", "--dns") or opt.startswith(
            ("--network=", "--net=", "--http-proxy=", "--dns=")
        ):
            return True
    return False


def build_proxy_entrypoint_cmd() -> list[str]:
    return [
        "sh",
        "-c",
        (
            'PY=""; '
            'for cand in "$HOME/.local/bin/python3" /root/.local/bin/python3 '
            '"$(command -v python3 2>/dev/null)" /usr/bin/python3; do '
            'if [ -n "$cand" ] && [ -x "$cand" ]; then PY="$cand"; break; fi; '
            "done; "
            'if [ -z "$PY" ]; then '
            'echo "E: python3 not found inside container for --proxy" >&2; exit 1; '
            "fi; "
            f'exec "$PY" {CONTAINER_PROXY_SCRIPT}'
        ),
    ]


def copy_with_cow_rsync_fallback(src: Path, dst: Path):
    dst.parent.mkdir(parents=True, exist_ok=True)

    # 1. Try Copy-On-Write (reflink) first
    try:
        res = subprocess.run(
            ["cp", "--reflink=always", "-a", str(src), str(dst)],
            capture_output=True,
            text=True,
        )
        if res.returncode == 0:
            return
    except Exception:
        pass

    # 2. Try rsync (skips unmodified files)
    try:
        if src.is_dir():
            dst.mkdir(parents=True, exist_ok=True)
            rsync_src = str(src) + "/"
            rsync_dst = str(dst) + "/"
        else:
            rsync_src = str(src)
            rsync_dst = str(dst)

        res = subprocess.run(
            ["rsync", "-a", rsync_src, rsync_dst],
            capture_output=True,
            text=True,
        )
        if res.returncode == 0:
            return
    except Exception:
        pass

    # 3. Fallback to classical copy
    if not dst.exists():
        if src.is_dir():
            shutil.copytree(src, dst, symlinks=True)
        else:
            shutil.copy2(src, dst)
    else:
        if src.is_dir():
            for root, _, files in os.walk(src):
                rel = Path(root).relative_to(src)
                target_dir = dst / rel
                target_dir.mkdir(parents=True, exist_ok=True)
                for f in files:
                    s_file = Path(root) / f
                    d_file = target_dir / f
                    if not d_file.exists() or s_file.stat().st_mtime > d_file.stat().st_mtime:
                        shutil.copy2(s_file, d_file)
        else:
            if not dst.exists() or src.stat().st_mtime > dst.stat().st_mtime:
                shutil.copy2(src, dst)


def get_ignored_paths(p_path: Path) -> list[Path]:
    gitignore_files = list(p_path.rglob(".gitignore"))
    if not gitignore_files:
        return []

    ignored_rel_paths = set()

    # Try git command first if available and inside git work tree
    try:
        res = subprocess.run(
            ["git", "ls-files", "--others", "--ignored", "--exclude-standard", "--directory"],
            cwd=str(p_path),
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode == 0:
            for line in res.stdout.splitlines():
                line = line.strip().rstrip("/")
                if line:
                    ignored_rel_paths.add(Path(line))
    except Exception:
        pass

    # Fallback/supplemental pattern matching from .gitignore files
    if not ignored_rel_paths:
        for gi_file in gitignore_files:
            gi_dir = gi_file.parent
            try:
                content = gi_file.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                continue

            patterns = []
            for line in content.splitlines():
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                patterns.append(line)

            if not patterns:
                continue

            for item in gi_dir.rglob("*"):
                if ".git" in item.parts or "git" in item.parts:
                    continue
                try:
                    rel_to_gi = item.relative_to(gi_dir)
                    rel_to_proj = item.relative_to(p_path)
                except ValueError:
                    continue

                is_dir = item.is_dir()
                matched = False
                for pat in patterns:
                    negated = False
                    if pat.startswith("!"):
                        negated = True
                        pat = pat[1:]

                    dir_only = pat.endswith("/")
                    if dir_only:
                        pat = pat.rstrip("/")
                        if not is_dir:
                            continue

                    target_str = str(rel_to_gi)
                    if "/" not in pat:
                        if fnmatch.fnmatch(item.name, pat) or fnmatch.fnmatch(target_str, pat):
                            matched = not negated
                    else:
                        pat = pat.lstrip("/")
                        if fnmatch.fnmatch(target_str, pat) or fnmatch.fnmatch(target_str, pat + "/*"):
                            matched = not negated

                if matched:
                    ignored_rel_paths.add(rel_to_proj)

    # Filter out forbidden paths (.git folder, non-existent paths)
    valid_paths = set()
    for rel_p in ignored_rel_paths:
        if ".git" in rel_p.parts or "git" in rel_p.parts:
            continue
        abs_p = p_path / rel_p
        if not abs_p.exists():
            continue
        valid_paths.add(rel_p)

    # Prune redundant child paths whose parent is already included
    pruned_paths = []
    for rel_p in sorted(valid_paths):
        has_parent_in_valid = False
        for parent in rel_p.parents:
            if parent != Path(".") and parent in valid_paths:
                has_parent_in_valid = True
                break
        if not has_parent_in_valid:
            pruned_paths.append(rel_p)

    return pruned_paths


def check_userns_supported(userns_option: str) -> bool:
    try:
        # Run a quick check using podman run with the specified userns option.
        # Since 'agcli-base' is guaranteed to exist at this point in the main execution flow,
        # we can use it to perform a quick, no-op run.
        res = subprocess.run(
            ["podman", "run", "--rm", f"--userns={userns_option}", "agcli-base", "true"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return res.returncode == 0
    except Exception:
        return False


def filter_mounts(mount_args: list[str], mounted_destinations: set[str]) -> list[str]:
    filtered = []
    i = 0
    while i < len(mount_args):
        if i + 1 >= len(mount_args):
            filtered.append(mount_args[i])
            break

        opt = mount_args[i]
        val = mount_args[i+1]

        dest = None
        if opt == "-v":
            parts = val.split(":")
            if len(parts) >= 2:
                dest = parts[1]
        elif opt == "--tmpfs":
            dest = val

        if dest:
            dest_path = str(Path(dest).resolve())
            if dest_path in mounted_destinations:
                i += 2
                continue
            mounted_destinations.add(dest_path)

        filtered.extend([opt, val])
        i += 2
    return filtered


def main():
    parser = argparse.ArgumentParser(description="acli - Podman container dev environment launcher")
    parser.add_argument("project_dir", help="Path to project directory")
    parser.add_argument("--git-mode", choices=["ro", "tmpfs", "rw"], default=None, help="Git protection mode (default: ro)")
    parser.add_argument("--git-hooks-mode", choices=["ro", "tmpfs", "rw"], default=None, help="Git hooks protection mode (default: tmpfs if git-mode is rw, otherwise ro)")
    parser.add_argument("--gitignore-mode", choices=["tmpfs", "mask", "ro", "rw"], default=None, help="Gitignore protection mode (default: tmpfs)")
    parser.add_argument("--workspace-protection", action=argparse.BooleanOptionalAction, default=None, help="Protect IDE run configs and .envrc as read-only")
    parser.add_argument("--mask-env", action=argparse.BooleanOptionalAction, default=None, help="Mask .env* files as empty 0-byte files")
    parser.add_argument("--tools-ro", action=argparse.BooleanOptionalAction, default=None, help="Mount tool root directories as read-only")
    parser.add_argument("--persistence", choices=["per-project", "global"], default=None, help="Tool state persistence mode (default: per-project)")
    parser.add_argument("--tools", default=None, help="Comma-separated tools to mount (copilot, vibe, antigravity, claude, codex, cline, pi)")
    parser.add_argument("--memory", default=None, help="Memory limit for container (default: 16G)")
    parser.add_argument("--userns", default=None, help="User namespace mode for Podman (e.g. keep-id:uid=0,gid=0, none)")
    parser.add_argument("--proxy", default=None, help="Force all container network traffic through this proxy URL (e.g. http://127.0.0.1:8080, socks5://127.0.0.1:1080) and block all direct network access")
    parser.add_argument(
        "--tinyproxy",
        nargs="?",
        const="",
        default=None,
        help="Automatically launch tinyproxy and force all container traffic through it; optionally pass a comma-separated allowlist of package sources and domain[:port] entries (e.g. 'apt,github,npm,pypi,cargo,machine.localhost:80')",
    )
    parser.add_argument(
        "--pi-llama-url",
        default=None,
        help="Configure in-container ~/.pi/agent/models.json for pi.dev pointing to this OpenAI-compatible llama/ollama base URL",
    )
    parser.add_argument("--container-opts", default=None, help="Additional options passed to 'podman run' (e.g. --container-opts '-v /dev/fuse:/dev/fuse')")
    parser.add_argument("--rebuild", action="store_true", help="Force rebuild the agcli-base image")

    args = parser.parse_args()

    project_path = Path(args.project_dir)
    if not project_path.is_dir():
        print(f"E: '{args.project_dir}' does not exist", file=sys.stderr)
        sys.exit(1)

    project_dir = str(project_path.resolve())

    # Check if agcli-base image exists
    res = subprocess.run(
        ["podman", "images", "--filter", "reference=agcli-base"],
        capture_output=True,
        text=True,
    )
    lines = [l for l in res.stdout.strip().splitlines() if l.strip()]
    if len(lines) <= 1 or args.rebuild:
        subprocess.run(["podman", "rmi", "-f", "agcli-base"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.run(["podman", "rm", "agcli-base", "debian"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        host_home = os.environ.get("HOME", "/root")
        proc = subprocess.Popen(
            ["podman", "run", "-i", "-e", f"HOST_HOME={host_home}", "--name", "agcli-base", "debian", "bash"],
            stdin=subprocess.PIPE,
        )
        proc.communicate(input=CONTAINER_SETUP.encode())
        if proc.returncode != 0:
            sys.exit(proc.returncode)
        subprocess.run(["podman", "commit", "agcli-base", "agcli-base"], check=True)
        subprocess.run(["podman", "rm", "agcli-base"], check=True)

    # Resolution order: CLI Arguments > Environment Variables > Defaults
    acli_memory = args.memory or os.environ.get("ACLI_MEMORY", "16G")
    acli_tools_str = args.tools or os.environ.get("ACLI_TOOLS", "copilot,vibe,antigravity,claude,codex,cline,pi")

    if args.persistence is not None:
        acli_persistence = args.persistence.strip().lower()
    else:
        acli_persistence = os.environ.get("ACLI_PERSISTENCE", "per-project").strip().lower()
        if acli_persistence not in ("per-project", "global"):
            acli_persistence = "per-project"

    if args.tools_ro is not None:
        acli_tools_ro = args.tools_ro
    else:
        acli_tools_ro = os.environ.get("ACLI_TOOLS_RO", "true").strip().lower() not in ("0", "false", "no", "off")

    if args.git_mode is not None:
        git_mode = args.git_mode.strip().lower()
    else:
        git_mode = os.environ.get("ACLI_GIT_MODE", "").strip().lower()
        if not git_mode:
            git_prot = os.environ.get("ACLI_GIT_PROTECTION", "true").strip().lower()
            if git_prot in ("0", "false", "no", "off", "rw", "readwrite"):
                git_mode = "rw"
            elif git_prot == "tmpfs":
                git_mode = "tmpfs"
            else:
                git_mode = "ro"

    if args.git_hooks_mode is not None:
        git_hooks_mode = args.git_hooks_mode.strip().lower()
    else:
        git_hooks_mode = os.environ.get("ACLI_GIT_HOOKS_MODE", "").strip().lower()
        if not git_hooks_mode:
            git_hooks_mode = "ro" if git_mode == "ro" else "tmpfs"

    if args.gitignore_mode is not None:
        gitignore_mode = args.gitignore_mode.strip().lower()
    else:
        gitignore_mode = os.environ.get("ACLI_GITIGNORE_MODE", "tmpfs").strip().lower()
        if gitignore_mode not in ("tmpfs", "mask", "ro", "rw"):
            gitignore_mode = "tmpfs"

    if args.workspace_protection is not None:
        workspace_protection = args.workspace_protection
    else:
        workspace_protection = os.environ.get("ACLI_WORKSPACE_PROTECTION", "true").strip().lower() not in ("0", "false", "no", "off")

    if args.mask_env is not None:
        mask_env_files = args.mask_env
    else:
        mask_env_files = os.environ.get("ACLI_MASK_ENV", "true").strip().lower() not in ("0", "false", "no", "off")

    if args.userns is not None:
        acli_userns = args.userns.strip().lower()
    else:
        acli_userns = os.environ.get("ACLI_USERNS", "auto").strip().lower()
        if not acli_userns:
            acli_userns = "auto"

    if args.container_opts is not None:
        container_opts_raw = args.container_opts
    else:
        container_opts_raw = os.environ.get("ACLI_CONTAINER_OPTS", "")

    try:
        extra_container_opts = shlex.split(container_opts_raw)
    except ValueError as e:
        print(f"E: invalid --container-opts/ACLI_CONTAINER_OPTS value: {e}", file=sys.stderr)
        sys.exit(2)

    if args.proxy is not None and args.proxy.strip() and args.tinyproxy is not None:
        print("E: --proxy and --tinyproxy cannot be used together", file=sys.stderr)
        sys.exit(2)

    proxy_raw = ""
    tinyproxy_spec: str | None = None

    if args.tinyproxy is not None:
        tinyproxy_spec = args.tinyproxy
    elif args.proxy is not None:
        proxy_raw = args.proxy.strip()
    else:
        env_proxy = os.environ.get("ACLI_PROXY", "").strip()
        env_tinyproxy_raw = os.environ.get("ACLI_TINYPROXY")
        env_tinyproxy: str | None = None
        if env_tinyproxy_raw is not None:
            stripped_tp = env_tinyproxy_raw.strip()
            if stripped_tp and stripped_tp.lower() not in ("0", "false", "no", "off"):
                if stripped_tp.lower() in ("1", "true", "yes", "on"):
                    env_tinyproxy = ""
                else:
                    env_tinyproxy = stripped_tp
        if env_proxy and env_tinyproxy is not None:
            print("E: ACLI_PROXY and ACLI_TINYPROXY cannot be used together", file=sys.stderr)
            sys.exit(2)
        proxy_raw = env_proxy
        tinyproxy_spec = env_tinyproxy

    proxy_config: ProxyConfig | None = None
    tinyproxy_config: TinyproxyConfig | None = None

    if tinyproxy_spec is not None:
        try:
            tinyproxy_config = parse_tinyproxy_spec(tinyproxy_spec)
        except ValueError as e:
            print(f"E: invalid --tinyproxy/ACLI_TINYPROXY value: {e}", file=sys.stderr)
            sys.exit(2)
        if has_conflicting_network_opt(extra_container_opts):
            print(
                "E: --network/--net/--http-proxy/--dns in --container-opts cannot be used with --tinyproxy",
                file=sys.stderr,
            )
            sys.exit(2)
    elif proxy_raw:
        try:
            proxy_config = parse_proxy_url(proxy_raw)
        except ValueError as e:
            print(f"E: invalid --proxy/ACLI_PROXY value: {e}", file=sys.stderr)
            sys.exit(2)
        if has_conflicting_network_opt(extra_container_opts):
            print(
                "E: --network/--net/--http-proxy/--dns in --container-opts cannot be used with --proxy",
                file=sys.stderr,
            )
            sys.exit(2)

    if args.pi_llama_url is not None:
        pi_llama_url_raw = args.pi_llama_url.strip()
    else:
        pi_llama_url_raw = os.environ.get("ACLI_PI_LLAMA_URL", "").strip()

    pi_llama_parsed: tuple[str, str, int] | None = None
    if pi_llama_url_raw:
        try:
            pi_llama_parsed = parse_pi_llama_url(pi_llama_url_raw)
        except ValueError as e:
            print(f"E: invalid --pi-llama-url/ACLI_PI_LLAMA_URL value: {e}", file=sys.stderr)
            sys.exit(2)

    if tinyproxy_config is not None and pi_llama_parsed is not None:
        _, pi_llama_host, pi_llama_port = pi_llama_parsed
        tinyproxy_config = merge_tinyproxy_host_port(
            tinyproxy_config, pi_llama_host, pi_llama_port
        )

    volumes = []
    home_path = Path.home()
    ro_suffix = ":ro" if acli_tools_ro else ""

    project_slug = str(project_path.resolve()).replace("/", "_").lstrip("_")
    proj_storage_root = home_path / ".acli" / "projects" / project_slug

    for tool in acli_tools_str.split(","):
        t = tool.strip()
        if t == "copilot" and (home_path / ".copilot").is_dir():
            copilot_dir = home_path / ".copilot"
            volumes.extend(["-v", f"{copilot_dir}:{copilot_dir}{ro_suffix}"])
            if acli_tools_ro:
                for sub in ["session", "sessions", "session-state"]:
                    if acli_persistence == "per-project":
                        host_s_dir = proj_storage_root / "copilot" / sub
                    else:
                        host_s_dir = copilot_dir / sub
                    host_s_dir.mkdir(parents=True, exist_ok=True)
                    volumes.extend(["-v", f"{host_s_dir}:{copilot_dir / sub}"])
                for tmp_sub in ["log", "logs", "cache", "tmp"]:
                    s_dir = copilot_dir / tmp_sub
                    s_dir.mkdir(parents=True, exist_ok=True)
                    volumes.extend(["--tmpfs", str(s_dir)])
                for f_name in ["command-history-state.json", "vscode.session.metadata.cache.json"]:
                    if acli_persistence == "per-project":
                        host_f = proj_storage_root / "copilot" / f_name
                        host_f.parent.mkdir(parents=True, exist_ok=True)
                        if not host_f.exists() and (copilot_dir / f_name).exists():
                            try:
                                host_f.write_bytes((copilot_dir / f_name).read_bytes())
                            except Exception:
                                host_f.touch(exist_ok=True)
                        else:
                            host_f.touch(exist_ok=True)
                        volumes.extend(["-v", f"{host_f}:{copilot_dir / f_name}"])
                    else:
                        f_path = copilot_dir / f_name
                        if f_path.exists():
                            volumes.extend(["-v", f"{f_path}:{f_path}"])
                db_file = copilot_dir / "session-store.db"
                if db_file.exists() or acli_persistence == "per-project":
                    for ext in ["", "-wal", "-shm"]:
                        f_name = f"session-store.db{ext}"
                        if acli_persistence == "per-project":
                            host_f = proj_storage_root / "copilot" / f_name
                            host_f.parent.mkdir(parents=True, exist_ok=True)
                            if not host_f.exists() and (copilot_dir / f_name).exists():
                                try:
                                    host_f.write_bytes((copilot_dir / f_name).read_bytes())
                                except Exception:
                                    host_f.touch(exist_ok=True)
                            else:
                                host_f.touch(exist_ok=True)
                            volumes.extend(["-v", f"{host_f}:{copilot_dir / f_name}"])
                        else:
                            f_path = copilot_dir / f_name
                            f_path.touch(exist_ok=True)
                            volumes.extend(["-v", f"{f_path}:{f_path}"])
        elif t == "vibe" and (home_path / ".vibe").is_dir():
            vibe_dir = home_path / ".vibe"
            volumes.extend(["-v", f"{vibe_dir}:{vibe_dir}{ro_suffix}"])
            if acli_tools_ro:
                for tmp_sub in ["log", "logs", "cache", "tmp", "session", "sessions"]:
                    s_dir = vibe_dir / tmp_sub
                    s_dir.mkdir(parents=True, exist_ok=True)
                    volumes.extend(["--tmpfs", str(s_dir)])
                for f_name in ["vibehistory", "cache.toml", "connector_bootstrap_cache.json"]:
                    if acli_persistence == "per-project":
                        host_f = proj_storage_root / "vibe" / f_name
                        host_f.parent.mkdir(parents=True, exist_ok=True)
                        if not host_f.exists() and (vibe_dir / f_name).exists():
                            try:
                                host_f.write_bytes((vibe_dir / f_name).read_bytes())
                            except Exception:
                                host_f.touch(exist_ok=True)
                        else:
                            host_f.touch(exist_ok=True)
                        volumes.extend(["-v", f"{host_f}:{vibe_dir / f_name}"])
                    else:
                        f_path = vibe_dir / f_name
                        if f_path.exists():
                            volumes.extend(["-v", f"{f_path}:{f_path}"])
        elif t == "antigravity":
            ag_dir = home_path / ".gemini" / "antigravity-cli"
            ag_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            if acli_tools_ro and acli_persistence == "per-project":
                ag_storage = proj_storage_root / "antigravity-cli" / "config"
                if not ag_storage.exists():
                    copy_with_cow_rsync_fallback(ag_dir, ag_storage)
                volumes.extend(["-v", f"{ag_storage}:{ag_dir}"])
            else:
                volumes.extend(["-v", f"{ag_dir}:{ag_dir}"])
            if acli_tools_ro:
                for sub in ["brain", "conversations", "state", "sessions", "session", ".system_generated", "knowledge"]:
                    if acli_persistence == "per-project":
                        host_s_dir = proj_storage_root / "antigravity-cli" / sub
                    else:
                        host_s_dir = ag_dir / sub
                    host_s_dir.mkdir(parents=True, exist_ok=True)
                    volumes.extend(["-v", f"{host_s_dir}:{ag_dir / sub}"])
                for f_name in ["history.jsonl", "last_check.timestamp", "cli.log", "jetski_state.pbtxt"]:
                    if acli_persistence == "per-project":
                        host_f = proj_storage_root / "antigravity-cli" / f_name
                        host_f.parent.mkdir(parents=True, exist_ok=True)
                        if not host_f.exists() and (ag_dir / f_name).exists():
                            try:
                                host_f.write_bytes((ag_dir / f_name).read_bytes())
                            except Exception:
                                host_f.touch(exist_ok=True)
                        else:
                            host_f.touch(exist_ok=True)
                        volumes.extend(["-v", f"{host_f}:{ag_dir / f_name}"])
                    else:
                        f_path = ag_dir / f_name
                        if f_path.exists() or f_path.is_symlink():
                            volumes.extend(["-v", f"{f_path}:{f_path}"])
                db_file = ag_dir / "conversation_summaries.db"
                if db_file.exists() or acli_persistence == "per-project":
                    for ext in ["", "-wal", "-shm"]:
                        f_name = f"conversation_summaries.db{ext}"
                        if acli_persistence == "per-project":
                            host_f = proj_storage_root / "antigravity-cli" / f_name
                            host_f.parent.mkdir(parents=True, exist_ok=True)
                            if not host_f.exists() and (ag_dir / f_name).exists():
                                try:
                                    host_f.write_bytes((ag_dir / f_name).read_bytes())
                                except Exception:
                                    host_f.touch(exist_ok=True)
                            else:
                                host_f.touch(exist_ok=True)
                            volumes.extend(["-v", f"{host_f}:{ag_dir / f_name}"])
                        else:
                            f_path = ag_dir / f_name
                            f_path.touch(exist_ok=True)
                            volumes.extend(["-v", f"{f_path}:{f_path}"])
        elif t == "claude" and (home_path / ".claude").is_dir():
            claude_dir = home_path / ".claude"
            if acli_tools_ro and acli_persistence == "per-project":
                claude_storage = proj_storage_root / "claude" / "config"
                copy_with_cow_rsync_fallback(claude_dir, claude_storage)
                volumes.extend(["-v", f"{claude_storage}:{claude_dir}"])
            else:
                volumes.extend(["-v", f"{claude_dir}:{claude_dir}"])
            claude_json = home_path / ".claude.json"
            if claude_json.is_file():
                if acli_persistence == "per-project":
                    host_claude_json = proj_storage_root / "claude" / ".claude.json"
                    host_claude_json.parent.mkdir(parents=True, exist_ok=True)
                    if not host_claude_json.exists():
                        try:
                            host_claude_json.write_bytes(claude_json.read_bytes())
                        except Exception:
                            host_claude_json.touch(exist_ok=True)
                    volumes.extend(["-v", f"{host_claude_json}:{claude_json}"])
                else:
                    volumes.extend(["-v", f"{claude_json}:{claude_json}"])
            volumes.extend(["-e", "DISABLE_AUTOUPDATER=1"])
            volumes.extend(["-e", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1"])
        elif t == "codex":
            codex_dir = home_path / ".codex"
            codex_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            if acli_tools_ro and acli_persistence == "per-project":
                codex_storage = proj_storage_root / "codex" / "config"
                if not codex_storage.exists():
                    copy_with_cow_rsync_fallback(codex_dir, codex_storage)
                volumes.extend(["-v", f"{codex_storage}:{codex_dir}"])
            else:
                volumes.extend(["-v", f"{codex_dir}:{codex_dir}"])
        elif t == "cline":
            cline_dir = home_path / ".cline"
            cline_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            if acli_tools_ro and acli_persistence == "per-project":
                cline_storage = proj_storage_root / "cline" / "config"
                if not cline_storage.exists():
                    copy_with_cow_rsync_fallback(cline_dir, cline_storage)
                volumes.extend(["-v", f"{cline_storage}:{cline_dir}"])
            else:
                volumes.extend(["-v", f"{cline_dir}:{cline_dir}"])
        elif t == "pi":
            pi_dir = home_path / ".pi"
            pi_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            if acli_tools_ro and acli_persistence == "per-project":
                pi_storage = proj_storage_root / "pi" / "config"
                if not pi_storage.exists():
                    copy_with_cow_rsync_fallback(pi_dir, pi_storage)
                if pi_llama_parsed is not None:
                    (pi_storage / "agent").mkdir(parents=True, exist_ok=True)
                volumes.extend(["-v", f"{pi_storage}:{pi_dir}"])
            else:
                if pi_llama_parsed is not None:
                    (pi_dir / "agent").mkdir(parents=True, exist_ok=True)
                volumes.extend(["-v", f"{pi_dir}:{pi_dir}"])
            for var in ["LLAMA_BASE_URL", "LLAMA_SERVER_URL", "LLAMA_API_KEY", "HF_TOKEN"]:
                if var in os.environ:
                    volumes.extend(["-e", f"{var}={os.environ[var]}"])

    p_path = Path(project_dir)

    # Git protection logic based on git_mode and git_hooks_mode
    git_mounts = []
    git_entries = set()
    root_dot_git = p_path / ".git"
    if root_dot_git.exists():
        git_entries.add(root_dot_git)

    for dot_git in p_path.rglob(".git"):
        git_entries.add(dot_git)

    user_configs = [home_path / ".gitconfig", home_path / ".config" / "git" / "config"]

    if git_mode == "ro":
        for dot_git in sorted(git_entries):
            if dot_git.is_dir() or dot_git.is_file():
                git_mounts.extend(["-v", f"{dot_git}:{dot_git}:ro"])
                if dot_git.is_file():
                    try:
                        content = dot_git.read_text(encoding="utf-8", errors="ignore").strip()
                        if content.startswith("gitdir:"):
                            gitdir_str = content.split("gitdir:", 1)[1].strip()
                            gitdir_path = Path(gitdir_str)
                            if not gitdir_path.is_absolute():
                                gitdir_path = (dot_git.parent / gitdir_path).resolve()
                            if gitdir_path.exists():
                                git_mounts.extend(["-v", f"{gitdir_path}:{gitdir_path}:ro"])
                    except Exception:
                        pass
        if git_hooks_mode == "tmpfs":
            for dot_git in sorted(git_entries):
                if dot_git.is_dir():
                    git_mounts.extend(["--tmpfs", str(dot_git / "hooks")])
        for u_cfg in user_configs:
            if u_cfg.is_file():
                git_mounts.extend(["-v", f"{u_cfg}:{u_cfg}:ro"])
    else:
        # git_mode is "rw" or "tmpfs"
        for dot_git in sorted(git_entries):
            if dot_git.is_dir():
                cfg = dot_git / "config"
                if cfg.is_file():
                    git_mounts.extend(["-v", f"{cfg}:{cfg}:ro"])
            elif dot_git.is_file():
                try:
                    content = dot_git.read_text(encoding="utf-8", errors="ignore").strip()
                    if content.startswith("gitdir:"):
                        gitdir_str = content.split("gitdir:", 1)[1].strip()
                        gitdir_path = Path(gitdir_str)
                        if not gitdir_path.is_absolute():
                            gitdir_path = (dot_git.parent / gitdir_path).resolve()
                        if gitdir_path.exists():
                            cfg = gitdir_path / "config"
                            if cfg.is_file():
                                git_mounts.extend(["-v", f"{cfg}:{cfg}:ro"])
                except Exception:
                    pass

        if git_hooks_mode == "tmpfs":
            for dot_git in sorted(git_entries):
                if dot_git.is_dir():
                    git_mounts.extend(["--tmpfs", str(dot_git / "hooks")])
                elif dot_git.is_file():
                    try:
                        content = dot_git.read_text(encoding="utf-8", errors="ignore").strip()
                        if content.startswith("gitdir:"):
                            gitdir_str = content.split("gitdir:", 1)[1].strip()
                            gitdir_path = Path(gitdir_str)
                            if not gitdir_path.is_absolute():
                                gitdir_path = (dot_git.parent / gitdir_path).resolve()
                            if gitdir_path.exists():
                                git_mounts.extend(["--tmpfs", str(gitdir_path / "hooks")])
                    except Exception:
                        pass
        elif git_hooks_mode == "ro":
            for dot_git in sorted(git_entries):
                if dot_git.is_dir():
                    git_mounts.extend(["-v", f"{dot_git / 'hooks'}:{dot_git / 'hooks'}:ro"])
                elif dot_git.is_file():
                    try:
                        content = dot_git.read_text(encoding="utf-8", errors="ignore").strip()
                        if content.startswith("gitdir:"):
                            gitdir_str = content.split("gitdir:", 1)[1].strip()
                            gitdir_path = Path(gitdir_str)
                            if not gitdir_path.is_absolute():
                                gitdir_path = (dot_git.parent / gitdir_path).resolve()
                            if gitdir_path.exists():
                                git_mounts.extend(["-v", f"{gitdir_path / 'hooks'}:{gitdir_path / 'hooks'}:ro"])
                    except Exception:
                        pass

        for u_cfg in user_configs:
            if u_cfg.is_file():
                git_mounts.extend(["-v", f"{u_cfg}:{u_cfg}:ro"])

    # Gitignore protection logic based on gitignore_mode
    gitignore_mounts = []
    if gitignore_mode == "tmpfs":
        ignored_paths = get_ignored_paths(p_path)
        for rel_path in ignored_paths:
            abs_host_path = p_path / rel_path
            if abs_host_path.is_dir():
                gitignore_mounts.extend(["--tmpfs", str(abs_host_path)])
            else:
                gitignore_mounts.extend(["-v", f"/dev/null:{abs_host_path}"])
    elif gitignore_mode == "mask":
        masked_root = proj_storage_root / "gitignore_masked"
        ignored_paths = get_ignored_paths(p_path)
        for rel_path in ignored_paths:
            abs_host_path = p_path / rel_path
            target_in_storage = masked_root / rel_path
            copy_with_cow_rsync_fallback(abs_host_path, target_in_storage)
            gitignore_mounts.extend(["-v", f"{target_in_storage}:{abs_host_path}"])
    elif gitignore_mode == "ro":
        ignored_paths = get_ignored_paths(p_path)
        for rel_path in ignored_paths:
            abs_host_path = p_path / rel_path
            gitignore_mounts.extend(["-v", f"{abs_host_path}:{abs_host_path}:ro"])

    # Workspace persistence protection: mount IDE run configs & direnv as read-only
    workspace_ro_mounts = []
    if workspace_protection:
        ws_ro_targets = [
            p_path / ".envrc",
            p_path / ".vscode" / "tasks.json",
            p_path / ".vscode" / "launch.json",
            p_path / ".vscode" / "settings.json",
            p_path / ".idea",
        ]
        for ws_item in ws_ro_targets:
            if ws_item.exists():
                workspace_ro_mounts.extend(["-v", f"{ws_item}:{ws_item}:ro"])

    # Mask .env* files by default as 0-byte empty files (except .env.acli)
    env_mask_mounts = []
    if mask_env_files:
        for env_file in p_path.rglob(".env*"):
            if env_file.is_file() and env_file.name != ".env.acli":
                env_mask_mounts.extend(["-v", f"/dev/null:{env_file}"])

    random_hex = secrets.token_hex(4)
    encoded_path = re.sub(r"[^a-zA-Z0-9_-]", "_", str(project_path.resolve()).replace("/", "_").lstrip("_"))
    container_name = f"acli-{encoded_path}-{random_hex}"

    userns_opts = []
    if acli_userns == "auto":
        if hasattr(os, "getuid") and os.getuid() != 0:
            if check_userns_supported("keep-id:uid=0,gid=0"):
                userns_opts = ["--userns=keep-id:uid=0,gid=0"]
    elif acli_userns and acli_userns not in ("none", "off", "false"):
        userns_opts = [f"--userns={acli_userns}"]

    with contextlib.ExitStack() as stack:
        proxy_net_opts = []
        proxy_mounts = []
        pi_models_mounts = []
        container_cmd = ["bash"]

        if pi_llama_parsed is not None:
            pi_llama_url, _, _ = pi_llama_parsed
            pi_tmp_dir = Path(tempfile.mkdtemp(prefix="acli-pi-"))
            os.chmod(pi_tmp_dir, 0o700)
            stack.callback(shutil.rmtree, pi_tmp_dir, True)
            pi_models_file = pi_tmp_dir / "models.json"
            pi_api_key = os.environ.get("LLAMA_API_KEY") or "ollama"
            pi_models_file.write_text(
                build_pi_models_json(pi_llama_url, api_key=pi_api_key),
                encoding="utf-8",
            )
            os.chmod(pi_models_file, 0o644)
            pi_models_dest = home_path / ".pi" / "agent" / "models.json"
            pi_models_mounts = ["-v", f"{pi_models_file}:{pi_models_dest}:ro"]

        no_proxy_hosts: tuple[str, ...] = ()
        if tinyproxy_config is not None:
            try:
                tinyproxy_server = stack.enter_context(TinyproxyServer(tinyproxy_config))
            except (FileNotFoundError, RuntimeError, OSError) as e:
                print(f"E: failed to start tinyproxy: {e}", file=sys.stderr)
                sys.exit(1)
            proxy_config = parse_proxy_url(f"http://127.0.0.1:{tinyproxy_server.port}")
            no_proxy_hosts = tinyproxy_config.allowed_hosts
        elif pi_llama_parsed is not None:
            no_proxy_hosts = (pi_llama_parsed[1],)

        no_proxy_value = compute_no_proxy(no_proxy_hosts) if no_proxy_hosts else DEFAULT_NO_PROXY

        if proxy_config is not None:
            bridge = stack.enter_context(HostProxyBridge(proxy_config, no_proxy=no_proxy_value))
            proxy_net_opts = ["--network=none", "--http-proxy=false"]
            if proxy_config.add_host:
                proxy_net_opts.append(f"--add-host={proxy_config.add_host}")
            proxy_mounts = [
                "-v", f"{bridge.socket_path}:{CONTAINER_PROXY_SOCKET}",
                "-v", f"{bridge.forwarder_path}:{CONTAINER_PROXY_SCRIPT}:ro",
                "-v", f"{bridge.config_path}:{CONTAINER_PROXY_CONFIG}:ro",
            ]
            container_cmd = build_proxy_entrypoint_cmd()

        mounted_destinations = set()
        filtered_proxy_mounts = filter_mounts(proxy_mounts, mounted_destinations)
        filtered_volumes = filter_mounts(volumes, mounted_destinations)
        filtered_pi_models_mounts = filter_mounts(pi_models_mounts, mounted_destinations)
        filtered_project_mount = filter_mounts(["-v", f"{project_dir}:{project_dir}"], mounted_destinations)
        filtered_git_mounts = filter_mounts(git_mounts, mounted_destinations)
        filtered_gitignore_mounts = filter_mounts(gitignore_mounts, mounted_destinations)
        filtered_workspace_ro_mounts = filter_mounts(workspace_ro_mounts, mounted_destinations)
        filtered_env_mask_mounts = filter_mounts(env_mask_mounts, mounted_destinations)

        cmd = (
            ["podman", "run", "-it", "--rm", "--name", container_name]
            + userns_opts
            + [
                "--cap-drop=ALL",
                "--cap-add=CHOWN",
                "--cap-add=DAC_OVERRIDE",
                "--cap-add=FOWNER",
                "--cap-add=SETGID",
                "--cap-add=SETUID",
                "--security-opt=no-new-privileges",
            ]
            + proxy_net_opts
            + extra_container_opts
            + filtered_proxy_mounts
            + filtered_volumes
            + filtered_pi_models_mounts
            + filtered_project_mount
            + filtered_git_mounts
            + filtered_gitignore_mounts
            + filtered_workspace_ro_mounts
            + filtered_env_mask_mounts
            + ["--workdir", project_dir, "--memory", acli_memory, "agcli-base"]
            + container_cmd
        )

        res = subprocess.run(cmd)
    sys.exit(res.returncode)


if __name__ == "__main__":
    main()
