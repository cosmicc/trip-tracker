"""Synthetic phone and browser requests for check_startup.py, run inside the app image."""

import base64
import json
import os
import sys
import time

import httpx
from nacl.secret import SecretBox

PATHS = ("/api/owntracks", "/api/owntracks/", "/api/pub", "/api/pub/")
HEADERS = {"CF-Connecting-IP": "203.0.113.7", "X-Forwarded-Proto": "https"}


def check(client: httpx.Client, phase: str) -> None:
    """Check authentication, trust and retry behavior across the startup transition."""
    if phase == "offline":
        # Wait for the nginx entrypoint without relying on the absent upstream.
        deadline = time.monotonic() + 15
        while True:
            try:
                assert client.get("/api/health").status_code == 404
                break
            except httpx.ConnectError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.25)
        for path in PATHS:
            retry = client.post(path, json={})
            assert retry.status_code == 503, (path, retry.status_code)
            assert retry.headers["Retry-After"] == "30"
            assert retry.headers["Cache-Control"] == "no-store"
            assert retry.json()["detail"]
        print("All four upload paths returned retryable JSON before app DNS registration.")
        return

    if phase == "untrusted":
        assert client.get("/login", headers=HEADERS).status_code == 403
        for path in PATHS:
            assert client.post(path, json={}).status_code == 401
        print("Backend browser request denied. Uploads still require device authentication.")
        return

    deadline = time.monotonic() + 90
    while True:
        response = client.get("/login", headers=HEADERS)
        if response.status_code == 200 and 'name="password"' in response.text:
            break
        if time.monotonic() >= deadline:
            raise AssertionError(f"Login failed after service registration: {response.status_code}")
        time.sleep(1)

    assert client.get("/login").status_code == 403
    assert client.get("/api/health").status_code == 404
    auth = (os.environ["OWNTRACKS_USERNAME"], os.environ["OWNTRACKS_PASSWORD"])
    box = SecretBox(os.environ["OWNTRACKS_ENCRYPTION_KEY"].encode())
    now = int(time.time())
    for index, path in enumerate(PATHS):
        sample = {"_type": "location", "lat": 1, "lon": 2, "tst": now - index, "tid": "TT"}
        encrypted = box.encrypt(json.dumps(sample).encode())
        message = {"_type": "encrypted", "data": base64.b64encode(encrypted).decode()}
        assert client.post(path, json=message).status_code == 401
        assert client.post(path, json=sample, auth=auth).status_code == 400
        for _ in range(2):
            accepted = client.post(path, json=message, auth=auth)
            assert accepted.status_code == 200 and accepted.json() == [], path
    print("Login recovered. All four aliases accepted authenticated encrypted retries.")


if __name__ == "__main__":
    with httpx.Client(base_url="http://ttnginx", trust_env=False, timeout=10) as session:
        check(session, sys.argv[1])
