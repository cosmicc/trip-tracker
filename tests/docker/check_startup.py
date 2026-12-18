"""Exercise the built images on two disposable Docker networks without exposing any ports.

Run with Python and pass the app and nginx image tags. Only the synthetic client and nginx
share the front network. The real app and a temporary PostgreSQL server use the backend.
"""

import argparse
import json
import os
import secrets
import subprocess
from contextlib import ExitStack
from pathlib import Path


def docker(*args: str, stdin: str | None = None, env: dict | None = None) -> str:
    """Capture successful output and fail on any Docker error."""
    return subprocess.run(
        ["docker", *args],
        input=stdin,
        stdout=subprocess.PIPE,
        text=True,
        env=env,
        check=True,
        timeout=180,
    ).stdout.strip()


def check_startup(app: str, nginx: str) -> None:
    """Start the proxy first and verify outage, recovery and ingestion using both images."""
    prefix = "tt-check-" + secrets.token_hex(6)
    client = Path(__file__).with_name("probe.py").read_text()
    with ExitStack() as cleanup:
        front, back = prefix + "-front", prefix + "-back"
        for name in (front, back):
            network_id = docker("network", "create", "--internal", name)
            cleanup.callback(docker, "network", "rm", network_id)
        subnet = json.loads(docker("network", "inspect", front))[0]["IPAM"]["Config"][0]["Subnet"]
        credentials = {
            "OWNTRACKS_USERNAME": "device",
            "OWNTRACKS_PASSWORD": secrets.token_hex(16),
            "OWNTRACKS_ENCRYPTION_KEY": secrets.token_hex(16),
        }

        def start(network: str, alias: str, image: str, config: dict[str, str]) -> str:
            """Register cleanup against the exact container ID returned by Docker."""
            flags = [arg for name in config for arg in ("--env", name)]
            container = docker(
                "create",
                "--network",
                network,
                "--network-alias",
                alias,
                *flags,
                image,
                env=os.environ | config,
            )
            cleanup.callback(docker, "rm", "--force", "--volumes", container)
            if alias == "ttnginx":
                docker("network", "connect", "--alias", alias, back, container)
            docker("start", container)
            return container

        def probe(network: str, phase: str) -> None:
            """Send only generated test data from a client with no host mounts."""
            flags = [arg for name in credentials for arg in ("--env", name)]
            result = docker(
                "run",
                "-i",
                "--rm",
                "--network",
                network,
                "--entrypoint",
                "python",
                *flags,
                app,
                "-",
                phase,
                stdin=client,
                env=os.environ | credentials,
            )
            print(result, flush=True)

        policy = {"WEB_TRUSTED_PROXY_CIDRS": subnet}
        proxy = start(front, "ttnginx", nginx, policy)
        started = docker("inspect", "--format", "{{.State.StartedAt}}", proxy)
        probe(front, "offline")
        db_password = secrets.token_hex(16)
        database = start(
            back,
            "postgres",
            "postgres:16-alpine",
            {
                "POSTGRES_PASSWORD": db_password,
                "POSTGRES_DB": "trip_tracker",
            },
        )
        application = start(
            back,
            "ttapp",
            app,
            {
                **credentials,
                **policy,
                "APP_ENV": "production",
                "SECRET_KEY": secrets.token_hex(32),
                "WEB_LOGIN_USERNAME": "tester",
                "WEB_LOGIN_PASSWORD": secrets.token_hex(16),
                "WEB_API_KEY": secrets.token_hex(24),
                "AUTOMATIC_BACKUPS_ENABLED": "false",
                "AUTOMATIC_TRIP_PROCESSING_ENABLED": "false",
                "GAS_SNAPSHOT_ENABLED": "false",
                "DATABASE_URL": f"postgresql+psycopg://postgres:{db_password}@postgres/trip_tracker",
            },
        )
        probe(front, "online")
        probe(back, "untrusted")
        expiry_probe = Path(__file__).with_name("expiry_probe.py").read_text()
        print(docker("exec", "-i", application, "python", "-", stdin=expiry_probe))
        assert docker("inspect", "--format", "{{.State.StartedAt}}", proxy) == started
        count = docker(
            "exec",
            database,
            "psql",
            "-U",
            "postgres",
            "-d",
            "trip_tracker",
            "-Atc",
            "SELECT count(*) FROM owntracks_locations",
        )
        assert count == "4", f"unexpected persisted upload count: {count}"
        print("Four distinct uploads committed exactly once. nginx did not restart.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("app_image")
    parser.add_argument("nginx_image")
    images = parser.parse_args()
    check_startup(images.app_image, images.nginx_image)
