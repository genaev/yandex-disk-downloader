#!/usr/bin/env python3
import argparse
import os
import random
import shutil
import subprocess
import sys
import time

import requests
from requests.exceptions import ConnectionError, Timeout


def log(msg: str) -> None:
    print(msg, flush=True)


class YandexDiskDownloader:
    """
    Downloads public Yandex.Disk resources.

    Large files: curl -C - with many local resume attempts on Connection reset.
    Refresh download href only occasionally (CDN links expire), with long backoff
    on HTTP 429 so we do not hammer the public API.
    """

    API_BASE = "https://cloud-api.yandex.net/v1/disk/public"

    def __init__(
        self,
        link,
        download_location,
        path=None,
        timeout_s=60,
        request_pause_s=1.0,
        max_retries=12,
        max_resume_attempts=40,
        use_curl=True,
    ):
        self.link = link
        self.download_location = download_location
        self.path = path
        self.timeout_s = timeout_s
        self.request_pause_s = float(request_pause_s)
        self.max_retries = int(max_retries)
        self.max_resume_attempts = int(max_resume_attempts)
        self.use_curl = bool(use_curl) and shutil.which("curl") is not None
        self.session = requests.Session()
        self._last_request_ts = 0.0

    @staticmethod
    def _ensure_dir(path):
        os.makedirs(path, exist_ok=True)

    def _throttle(self):
        if self.request_pause_s <= 0:
            return
        now = time.monotonic()
        wait = self.request_pause_s - (now - self._last_request_ts)
        if wait > 0:
            time.sleep(wait)
        self._last_request_ts = time.monotonic()

    def _request_json(self, url, params):
        last_err = None
        for attempt in range(1, self.max_retries + 1):
            self._throttle()
            try:
                resp = self.session.get(url, params=params, timeout=self.timeout_s)
            except (ConnectionError, Timeout) as e:
                sleep_s = min(120.0, (2 ** (attempt - 1)) + random.uniform(0.0, 1.0))
                log(f"API network error: {e}. Retry {attempt}/{self.max_retries} after {sleep_s:.1f}s...")
                time.sleep(sleep_s)
                last_err = e
                continue

            try:
                data = resp.json()
            except Exception:
                data = None

            if resp.status_code == 429:
                retry_after = resp.headers.get("Retry-After")
                if retry_after and retry_after.isdigit():
                    sleep_s = max(float(retry_after), 30.0)
                else:
                    # Public API rate-limit: wait much longer than before.
                    sleep_s = min(300.0, 30.0 * attempt + random.uniform(0.0, 5.0))
                log(
                    f"Yandex API 429 (too many requests). "
                    f"Retry {attempt}/{self.max_retries} after {sleep_s:.1f}s..."
                )
                time.sleep(sleep_s)
                last_err = RuntimeError("Yandex API error 429: Слишком много запросов.")
                continue

            if resp.status_code >= 400:
                if isinstance(data, dict):
                    message = data.get("message") or data.get("description") or str(data)
                else:
                    message = resp.text[:500] if resp.text else f"HTTP {resp.status_code}"
                raise RuntimeError(f"Yandex API error {resp.status_code}: {message}")

            if data is None:
                resp.raise_for_status()
                raise RuntimeError(f"Yandex API returned non-JSON response for {url}")
            return data

        raise last_err or RuntimeError("Yandex API error 429: Слишком много запросов.")

    def _get_resource(self, public_key, path=None, limit=200, offset=0):
        url = f"{self.API_BASE}/resources"
        params = {"public_key": public_key, "limit": limit, "offset": offset}
        if path:
            params["path"] = path
        return self._request_json(url, params=params)

    def _get_download_href(self, public_key, path=None):
        url = f"{self.API_BASE}/resources/download"
        params = {"public_key": public_key}
        if path:
            params["path"] = path
        data = self._request_json(url, params=params)
        href = data.get("href")
        if not href:
            raise RuntimeError(f"Yandex API: no download href in response: {data}")
        return href

    @staticmethod
    def _file_ok(path: str, expected_size: int | None) -> bool:
        if not os.path.exists(path) or not os.path.isfile(path):
            return False
        if expected_size is None:
            return os.path.getsize(path) > 0
        try:
            return os.path.getsize(path) == int(expected_size)
        except Exception:
            return False

    def _download_with_curl(self, href, tmp_path):
        """
        One curl resume attempt. Exit 56 = connection reset by peer (common on
        Yandex CDN for multi-GB files). Caller should resume same .part later.
        """
        before = os.path.getsize(tmp_path) if os.path.exists(tmp_path) else 0
        cmd = [
            "curl",
            "-fL",
            "--retry", "0",          # we handle retries ourselves
            "-C", "-",
            "--connect-timeout", "30",
            "--keepalive-time", "30",
            "-o", tmp_path,
            href,
        ]
        log(f"  curl resume from {before} bytes -> {tmp_path}")
        proc = subprocess.run(cmd, capture_output=True, text=True)
        after = os.path.getsize(tmp_path) if os.path.exists(tmp_path) else 0
        if proc.returncode == 0:
            return after

        err = (proc.stderr or proc.stdout or "").strip()
        # Keep only the last short part of progress spam.
        err_tail = err[-300:].replace("\r", "\n")
        raise RuntimeError(
            f"curl code={proc.returncode} got={after} (+{after - before}): {err_tail}"
        )

    def _download_with_requests(self, href, tmp_path):
        existing = os.path.getsize(tmp_path) if os.path.exists(tmp_path) else 0
        headers = {}
        mode = "wb"
        if existing > 0:
            headers["Range"] = f"bytes={existing}-"
            mode = "ab"
            log(f"  Resuming from byte {existing}")

        self._throttle()
        with self.session.get(
            href,
            stream=True,
            timeout=(30, None),
            headers=headers,
        ) as r:
            if existing > 0 and r.status_code == 200:
                mode = "wb"
                log("  Server ignored Range; restarting from 0")
            elif existing > 0 and r.status_code not in (200, 206):
                r.raise_for_status()
            elif existing == 0:
                r.raise_for_status()

            with open(tmp_path, mode) as f:
                for chunk in r.iter_content(chunk_size=1024 * 1024):
                    if chunk:
                        f.write(chunk)

    def _download_file(self, public_key, item_path, save_path, expected_size=None, item=None):
        if self._file_ok(save_path, expected_size):
            log(f"Skipping (already downloaded): {save_path}")
            return

        self._ensure_dir(os.path.dirname(save_path) or ".")
        tmp_path = save_path + ".part"

        log(f"Downloading: {save_path}")
        if expected_size:
            log(f"  expected size: {int(expected_size)} bytes")
        if os.path.exists(tmp_path):
            log(f"  found partial: {os.path.getsize(tmp_path)} bytes")

        href = None
        if isinstance(item, dict):
            href = item.get("file") or item.get("download")

        resume_attempt = 0
        link_refresh = 0
        last_err = None

        while resume_attempt < self.max_resume_attempts:
            resume_attempt += 1
            try:
                # Refresh CDN link only when we do not have one yet, or every few
                # failed resumes / when link likely expired. Avoid API spam -> 429.
                need_fresh = href is None or (resume_attempt > 1 and (resume_attempt - 1) % 4 == 0)
                if need_fresh:
                    link_refresh += 1
                    if resume_attempt > 1:
                        wait = min(180.0, 15.0 * link_refresh + random.uniform(0, 3))
                        log(
                            f"  Refreshing download link #{link_refresh} "
                            f"(resume attempt {resume_attempt}) after {wait:.1f}s..."
                        )
                        time.sleep(wait)
                    href = self._get_download_href(public_key, path=item_path)

                if self.use_curl:
                    self._download_with_curl(href, tmp_path)
                else:
                    self._download_with_requests(href, tmp_path)

                got = os.path.getsize(tmp_path) if os.path.exists(tmp_path) else 0
                if expected_size is not None and got != int(expected_size):
                    # Incomplete after "success" is rare; treat as need more data.
                    raise RuntimeError(
                        f"size mismatch after transfer: got {got}, expected {expected_size}"
                    )

                os.replace(tmp_path, save_path)
                log(f"  OK: {save_path}")
                return

            except Exception as e:
                last_err = e
                got = os.path.getsize(tmp_path) if os.path.exists(tmp_path) else 0
                # Connection reset / incomplete: wait and resume SAME .part, prefer same href.
                sleep_s = min(120.0, 5.0 * resume_attempt + random.uniform(0.0, 2.0))
                log(f"  Interrupted ({e})")
                log(
                    f"  partial={got} bytes; local resume "
                    f"{resume_attempt}/{self.max_resume_attempts} after {sleep_s:.1f}s "
                    f"(same .part, avoid new API call if possible)"
                )
                time.sleep(sleep_s)
                # Force href refresh on next loop if this looks like expired link.
                err_s = str(e).lower()
                if any(x in err_s for x in ("403", "401", "404", "410", "expired", "forbidden")):
                    href = None

        raise RuntimeError(
            f"Failed to download {save_path} after {self.max_resume_attempts} resume attempts: {last_err}"
        )

    def _download_dir_recursive(self, public_key, yandex_path, local_dir):
        self._ensure_dir(local_dir)

        offset = 0
        limit = 200
        while True:
            meta = self._get_resource(public_key, path=yandex_path, limit=limit, offset=offset)
            embedded = meta.get("_embedded") or {}
            items = embedded.get("items") or []

            for item in items:
                item_type = item.get("type")
                item_name = item.get("name") or "unknown"
                item_path = item.get("path")
                if not item_path:
                    continue

                if item_type == "dir":
                    self._download_dir_recursive(
                        public_key=public_key,
                        yandex_path=item_path,
                        local_dir=os.path.join(local_dir, item_name),
                    )
                elif item_type == "file":
                    save_path = os.path.join(local_dir, item_name)
                    self._download_file(
                        public_key=public_key,
                        item_path=item_path,
                        save_path=save_path,
                        expected_size=item.get("size"),
                        item=item,
                    )
                    # Small pause between files to reduce API/CDN pressure.
                    time.sleep(self.request_pause_s)

            offset += len(items)
            total = embedded.get("total")
            if total is None or offset >= total or not items:
                break

    def download(self):
        log(f"Starting download")
        log(f"  link={self.link}")
        log(f"  dest={self.download_location}")
        log(f"  backend={'curl' if self.use_curl else 'requests'}")
        log(f"  api_pause={self.request_pause_s}s resume_attempts={self.max_resume_attempts}")

        public_key = self.link
        root_meta = self._get_resource(public_key, path=self.path)
        root_type = root_meta.get("type")
        root_name = root_meta.get("name") or "download"
        root_path = root_meta.get("path")

        self._ensure_dir(self.download_location)

        if root_type == "file":
            save_path = os.path.join(self.download_location, root_name)
            self._download_file(
                public_key=public_key,
                item_path=root_path or self.path,
                save_path=save_path,
                expected_size=root_meta.get("size"),
                item=root_meta,
            )
            log("Download complete.")
            return

        if root_type == "dir":
            base_dir = os.path.join(self.download_location, root_name) if self.path else self.download_location
            self._download_dir_recursive(public_key, root_path or self.path, base_dir)
            log("Download complete.")
            return

        raise RuntimeError(f"Unsupported resource type: {root_type}")


if __name__ == "__main__":
    # Line-buffered stdout even under screen/no-TTY.
    try:
        sys.stdout.reconfigure(line_buffering=True)
        sys.stderr.reconfigure(line_buffering=True)
    except Exception:
        pass

    parser = argparse.ArgumentParser(description="Yandex Disk Downloader")
    parser.add_argument("-l", "--link", type=str, required=True, help="Link for Yandex Disk URL")
    parser.add_argument("-d", "--download_location", type=str, required=True, help="Download location in PC")
    parser.add_argument("--path", type=str, default=None, help="Optional path inside shared resource")
    parser.add_argument("--pause", type=float, default=1.0, help="Pause between API requests (default: 1.0)")
    parser.add_argument("--max-retries", type=int, default=12, help="Max API retries (default: 12)")
    parser.add_argument(
        "--max-resume",
        type=int,
        default=40,
        help="Max local curl resume attempts per file (default: 40)",
    )
    parser.add_argument("--no-curl", action="store_true", help="Force requests backend instead of curl")
    args = parser.parse_args()

    downloader = YandexDiskDownloader(
        args.link,
        args.download_location,
        path=args.path,
        request_pause_s=args.pause,
        max_retries=args.max_retries,
        max_resume_attempts=args.max_resume,
        use_curl=not args.no_curl,
    )
    downloader.download()
