"""The enrolled execution host and pinned image used by the hardened runner."""

from __future__ import annotations

import ipaddress
import os
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlsplit

from docker.tls import TLSConfig

from lumen_sandbox_runner.transport import DeadlineDockerClient

HARDENED_UID = 1000
HARDENED_USER = f"{HARDENED_UID}:{HARDENED_UID}"
HARDENED_LABEL = "com.lumen.sandbox.hardened-host"
DEDICATED_LABEL = "lumen.sandbox.execution.host=true"
HARDENED_IDLE_COMMAND = [
    "python3",
    "-I",
    "-S",
    "-c",
    """
import os
import signal

def reap(*_):
    while True:
        try:
            child, _ = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return
        if child == 0:
            return

signal.signal(signal.SIGCHLD, reap)
while True:
    signal.pause()
""",
]
HARDENED_WORKSPACE_CHECK = f"""
import os
import stat
import sys

workspace = os.stat('/workspace', follow_symlinks=False)
sys.exit(0 if (
    os.geteuid() == os.getegid() == {HARDENED_UID}
    and workspace.st_uid == 0
    and stat.S_ISDIR(workspace.st_mode)
    and stat.S_IMODE(workspace.st_mode) == 0o755
) else 1)
"""
HARDENED_INPUTS_CHECK = f"""
import os
import sys

sys.exit(0 if (
    os.geteuid() == os.getegid() == {HARDENED_UID}
    and os.statvfs('/workspace/inputs').f_flag & os.ST_RDONLY
) else 1)
"""
_DIGEST_ID = re.compile(r"sha256:[0-9a-f]{64}")
_CURATED_ENV = frozenset(
    {
        "HOME",
        "PATH",
        "LANG",
        "GPG_KEY",
        "PYTHON_VERSION",
        "PYTHON_SHA256",
        "PYTHONUNBUFFERED",
        "PYTHONDONTWRITEBYTECODE",
        "PIP_NO_CACHE_DIR",
        "PIP_DISABLE_PIP_VERSION_CHECK",
        "MPLBACKEND",
        "MPLCONFIGDIR",
        "TMPDIR",
        "LUMEN_DUCKDB_DISABLE_EXTERNAL_ACCESS",
    }
)


class HardenedProfileError(ValueError):
    """A required deployment capability could not be verified."""


def curated_environment(entries: object) -> bool:
    return isinstance(entries, list) and all(
        isinstance(entry, str) and entry.partition("=")[0] in _CURATED_ENV and "=" in entry
        for entry in entries
    )


def _remote_endpoint(endpoint: str) -> bool:
    try:
        target = urlsplit(endpoint)
        host = target.hostname
        if (
            target.scheme != "tcp"
            or not host
            or not target.port
            or target.username is not None
            or target.password is not None
            or target.path
            or target.query
            or target.fragment
            or host.rstrip(".") == "localhost"
            or host.endswith(".localhost")
        ):
            return False
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            return "." in host
        candidate = getattr(address, "ipv4_mapped", None) or address
        return not (candidate.is_loopback or candidate.is_unspecified or candidate.is_multicast)
    except ValueError:
        return False


@dataclass(frozen=True, slots=True)
class HardenedProfile:
    endpoint: str
    daemon_id: str
    image: str
    ca: str
    cert: str
    key: str

    @classmethod
    def configured(cls) -> HardenedProfile:
        endpoint = os.getenv("SANDBOX_DOCKER_HOST", "").strip()
        daemon_id = os.getenv("SANDBOX_EXECUTION_DAEMON_ID", "").strip()
        image = os.getenv("SANDBOX_IMAGE", "").strip()
        name, _, digest = image.partition("@")
        if not _remote_endpoint(endpoint) or not daemon_id:
            raise HardenedProfileError("hardened sandbox requires an enrolled remote daemon")
        if not name or _DIGEST_ID.fullmatch(digest) is None:
            raise HardenedProfileError("hardened sandbox requires a digest-pinned image")
        ca, cert, key = (
            os.getenv(f"SANDBOX_DOCKER_{name}", "").strip() for name in ("CA", "CERT", "KEY")
        )
        if len({ca, cert, key}) != 3 or not all(Path(path).is_file() for path in (ca, cert, key)):
            raise HardenedProfileError("hardened sandbox requires dedicated Docker TLS files")
        return cls(endpoint, daemon_id, image, ca, cert, key)

    def docker_client(self) -> DeadlineDockerClient:
        try:
            client = DeadlineDockerClient(
                base_url=self.endpoint,
                tls=TLSConfig(client_cert=(self.cert, self.key), ca_cert=self.ca, verify=True),
                # Avoid contacting the daemon before disabling ambient HTTP proxies.
                version="1.43",
                timeout=5,
            )
            client.api.trust_env = False
            return client
        except Exception as exc:
            raise HardenedProfileError("hardened sandbox Docker TLS is unavailable") from exc

    def require_host(self, client: Any) -> dict[str, Any]:
        try:
            info = client.info()
            if (
                info.get("ID") != self.daemon_id
                or info.get("OSType") != "linux"
                or DEDICATED_LABEL not in (info.get("Labels") or [])
            ):
                raise ValueError("unexpected daemon identity")
            return info
        except Exception as exc:
            raise HardenedProfileError("hardened sandbox host identity unavailable") from exc

    def require_daemon(self, client: Any) -> None:
        info = self.require_host(client)
        try:
            runtime = (info.get("Runtimes") or {}).get("runsc") or {}
            if PurePosixPath(runtime.get("path") or "").name != "runsc" or any(
                info.get(key) is not True
                for key in ("MemoryLimit", "SwapLimit", "PidsLimit", "CpuCfsQuota")
            ):
                raise ValueError("unexpected engine capabilities")
        except Exception as exc:
            raise HardenedProfileError("hardened sandbox daemon capabilities unavailable") from exc

    def require_image(self, client: Any) -> str:
        try:
            image = client.images.get(self.image)
            attrs = image.attrs
            config = attrs["Config"]
            digest_suffix = "@" + self.image.partition("@")[2]
            if (
                not _DIGEST_ID.fullmatch(image.id)
                or attrs.get("Os") != "linux"
                or not any(ref.endswith(digest_suffix) for ref in attrs.get("RepoDigests") or [])
                or config.get("Volumes")
                or config.get("Entrypoint")
                or config.get("Healthcheck")
                or not curated_environment(config.get("Env") or [])
            ):
                raise ValueError("unexpected image metadata")
            return str(image.id)
        except Exception as exc:
            raise HardenedProfileError("hardened sandbox image unavailable or unverified") from exc
