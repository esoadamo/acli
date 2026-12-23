#!/usr/bin/env python3
"""Containerized tinyproxy launcher and allowlist configuration for acli."""

import ipaddress
import os
import re
import secrets
import shutil
import socket
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

TINYPROXY_IMAGE = "agcli-tinyproxy"
TINYPROXY_BASE_IMAGE = "alpine"
CONTAINER_TINYPROXY_CONF = "/etc/tinyproxy/tinyproxy.conf"
CONTAINER_TINYPROXY_FILTER = "/etc/tinyproxy/filter"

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

        scheme = None
        target = entry
        if "://" in target:
            scheme_part, rest = target.split("://", 1)
            scheme = scheme_part.lower()
            if scheme not in ("http", "https"):
                raise ValueError(
                    f"Unsupported scheme in tinyproxy rule {entry!r} (only http/https supported)"
                )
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


def _pick_free_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def build_tinyproxy_conf(
    port: int,
    connect_ports: tuple[int, ...],
    filter_path: str | Path | None = None,
    log_path: str | Path | None = None,
) -> str:
    lines = [
        f"Port {port}",
        "Listen 127.0.0.1",
        "Timeout 600",
        "MaxClients 100",
        "Allow 127.0.0.1",
        "LogLevel Error",
    ]
    if log_path is not None:
        lines.append(f'LogFile "{log_path}"')
    for cport in connect_ports or (443,):
        lines.append(f"ConnectPort {cport}")
    if filter_path is not None:
        lines.append(f'Filter "{filter_path}"')
        lines.append("FilterDefaultDeny Yes")
    return "\n".join(lines) + "\n"


def ensure_tinyproxy_image(
    image: str = TINYPROXY_IMAGE,
    rebuild: bool = False,
    base_image: str = TINYPROXY_BASE_IMAGE,
) -> None:
    res = subprocess.run(
        ["podman", "images", "--filter", f"reference={image}"],
        capture_output=True,
        text=True,
    )
    lines = [line for line in res.stdout.strip().splitlines() if line.strip()]
    if len(lines) > 1 and not rebuild:
        return

    build_container = f"{image}-build-{secrets.token_hex(4)}"
    subprocess.run(
        ["podman", "rmi", "-f", image],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        build_res = subprocess.run(
            [
                "podman",
                "run",
                "--name",
                build_container,
                base_image,
                "sh",
                "-c",
                "apk add --no-cache tinyproxy && mkdir -p /etc/tinyproxy && chmod 755 /etc/tinyproxy",
            ]
        )
        if build_res.returncode != 0:
            raise RuntimeError(
                f"Failed to build {image} container image from {base_image} (exit code {build_res.returncode})"
            )
        subprocess.run(["podman", "commit", build_container, image], check=True)
    finally:
        subprocess.run(
            ["podman", "rm", "-f", build_container],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )


class TinyproxyServer:
    """Runs tinyproxy inside an isolated Alpine Podman container."""

    def __init__(
        self,
        config: TinyproxyConfig,
        image: str = TINYPROXY_IMAGE,
        rebuild: bool = False,
        startup_timeout: float = 10.0,
    ):
        self.config = config
        self.image = image
        self.rebuild = rebuild
        self.startup_timeout = startup_timeout
        self.temp_dir: Path | None = None
        self.config_path: Path | None = None
        self.filter_path: Path | None = None
        self.log_path: Path | None = None
        self.container_name: str | None = None
        self.port: int | None = None
        self._proc: subprocess.Popen | None = None
        self._log_file = None

    def _build_podman_cmd(self) -> list[str]:
        assert self.container_name is not None
        assert self.config_path is not None
        cmd = [
            "podman",
            "run",
            "--rm",
            "--name",
            self.container_name,
            "--network=host",
            "--user",
            "65534:65534",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--read-only",
            "-v",
            f"{self.config_path}:{CONTAINER_TINYPROXY_CONF}:ro",
        ]
        if self.filter_path is not None:
            cmd.extend(["-v", f"{self.filter_path}:{CONTAINER_TINYPROXY_FILTER}:ro"])
        cmd.extend([self.image, "tinyproxy", "-d", "-c", CONTAINER_TINYPROXY_CONF])
        return cmd

    def start(self):
        ensure_tinyproxy_image(image=self.image, rebuild=self.rebuild)

        temp_dir = Path(tempfile.mkdtemp(prefix="acli-tinyproxy-"))
        os.chmod(temp_dir, 0o700)
        self.temp_dir = temp_dir
        self.log_path = temp_dir / "tinyproxy.log"
        self.config_path = temp_dir / "tinyproxy.conf"
        self.container_name = f"acli-tinyproxy-{secrets.token_hex(4)}"

        try:
            self.port = _pick_free_local_port()
            if self.config.filter_patterns:
                self.filter_path = temp_dir / "filter"
                self.filter_path.write_text(
                    "\n".join(self.config.filter_patterns) + "\n",
                    encoding="utf-8",
                )
                os.chmod(self.filter_path, 0o644)
                container_filter_path: str | None = CONTAINER_TINYPROXY_FILTER
            else:
                self.filter_path = None
                container_filter_path = None

            conf_text = build_tinyproxy_conf(
                port=self.port,
                connect_ports=self.config.connect_ports,
                filter_path=container_filter_path,
            )
            self.config_path.write_text(conf_text, encoding="utf-8")
            os.chmod(self.config_path, 0o644)

            cmd = self._build_podman_cmd()
            self._log_file = open(self.log_path, "w", encoding="utf-8")
            self._proc = subprocess.Popen(
                cmd,
                stdout=self._log_file,
                stderr=subprocess.STDOUT,
            )

            deadline = time.monotonic() + self.startup_timeout
            while time.monotonic() < deadline:
                ret = self._proc.poll()
                if ret is not None:
                    self._log_file.flush()
                    log_text = ""
                    if self.log_path.is_file():
                        try:
                            log_text = self.log_path.read_text(encoding="utf-8", errors="ignore").strip()
                        except Exception:
                            pass
                    raise RuntimeError(
                        f"tinyproxy container exited prematurely with code {ret}"
                        + (f": {log_text}" if log_text else "")
                    )
                try:
                    with socket.create_connection(("127.0.0.1", self.port), timeout=0.2):
                        return
                except OSError:
                    time.sleep(0.05)

            raise RuntimeError(
                f"Timed out waiting for tinyproxy container to listen on 127.0.0.1:{self.port}"
            )
        except Exception:
            self.stop()
            raise

    def stop(self):
        container_name = self.container_name
        self.container_name = None
        proc = self._proc
        self._proc = None

        if container_name is not None and proc is not None and proc.poll() is None:
            try:
                subprocess.run(
                    ["podman", "rm", "-f", container_name],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except Exception:
                pass

        if proc is not None:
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
            else:
                try:
                    proc.wait(timeout=1.0)
                except Exception:
                    pass

        if self._log_file is not None:
            try:
                self._log_file.close()
            except Exception:
                pass
            self._log_file = None

        if self.temp_dir is not None:
            shutil.rmtree(self.temp_dir, ignore_errors=True)
            self.temp_dir = None

    def __enter__(self) -> "TinyproxyServer":
        self.start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.stop()
