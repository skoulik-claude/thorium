#!/usr/bin/env python3
"""Download an artifact of a workflow run, check its SHA-256 and unpack it.

Used instead of actions/download-artifact, which can stop partway through a
large artifact and still report success: its own check of the digest runs only
if it gets to the end. Here anything but a complete, matching file is
downloaded again, and fails the step after the last attempt.

Reads GH_TOKEN (needs actions: read) and GITHUB_REPOSITORY from the environment.
"""

import argparse
import hashlib
import http.client
import json
import os
from pathlib import Path
import sys
import time
import urllib.parse
import urllib.request
import zipfile

API = os.environ.get("GITHUB_API_URL", "https://api.github.com")
ATTEMPTS = 3
RETRY_DELAY = 15  # seconds
TIMEOUT = 60  # seconds without any data


def log(message: str) -> None:
    print(f"[fetch] {message}", flush=True)


def open_url(url: str) -> http.client.HTTPResponse:
    request = urllib.request.Request(url)
    # Not sent on to where GitHub redirects a download: that URL is signed, and
    # its storage refuses a request that carries another authorization.
    request.add_unredirected_header("Authorization",
                                    f"Bearer {os.environ['GH_TOKEN']}")
    return urllib.request.urlopen(request, timeout=TIMEOUT)


def find_artifact(run_id: str, name: str) -> dict:
    query = urllib.parse.urlencode({"name": name, "per_page": 100})
    with open_url(f"{API}/repos/{os.environ['GITHUB_REPOSITORY']}/actions/runs/"
                  f"{run_id}/artifacts?{query}") as response:
        artifacts = json.load(response)["artifacts"]
    kept = [artifact for artifact in artifacts if not artifact["expired"]]
    if not kept:
        sys.exit(f"run {run_id} has no artifact {name}, or it has expired")
    newest = max(kept, key=lambda artifact: artifact["created_at"])
    if not newest.get("digest"):
        sys.exit(f"GitHub gives no digest for {name} of run {run_id}")
    return newest


def download(artifact: dict, path: Path) -> None:
    """Download the artifact's zip; raise OSError unless its digest matches."""
    started = time.monotonic()
    digest = hashlib.sha256()
    size = 0
    with open_url(artifact["archive_download_url"]) as response, \
            path.open("wb") as file:
        while block := response.read(1 << 20):
            digest.update(block)
            file.write(block)
            size += len(block)
    log(f"{size:,} of {artifact['size_in_bytes']:,} bytes in "
        f"{time.monotonic() - started:.0f} s")
    actual = f"sha256:{digest.hexdigest()}"
    if actual != artifact["digest"]:
        raise OSError(f"the digest is {actual}, not {artifact['digest']}")


def fetch(run_id: str, name: str, output: Path) -> None:
    output.mkdir(parents=True, exist_ok=True)
    archive = output / f"{name}.zip"
    for attempt in range(1, ATTEMPTS + 1):
        log(f"{name} of run {run_id}, attempt {attempt} of {ATTEMPTS}")
        try:
            download(find_artifact(run_id, name), archive)
            break
        except (OSError, http.client.HTTPException) as error:
            print(f"::warning::Downloading {name} failed: {error}", flush=True)
            if attempt == ATTEMPTS:
                sys.exit(f"{name} could not be downloaded")
            time.sleep(RETRY_DELAY)
    log("digest matches; unpacking")
    # Checks each file's CRC as it writes it.
    with zipfile.ZipFile(archive) as contents:
        contents.extractall(output)
    archive.unlink()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("name", help="the artifact's name")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--output", type=Path, required=True,
                        help="directory to unpack into")
    args = parser.parse_args()
    fetch(args.run_id, args.name, args.output)


if __name__ == "__main__":
    main()
