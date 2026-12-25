"""LocalGravity-style auto-updater for Freefall Desktop Shell (Windows & macOS).

Supports:
1. GitHub Releases `latest.json` manifest (with SHA-256 verification and platform-specific assets).
2. Direct GitHub Releases API fallback (`/repos/{owner}/{repo}/releases/latest`).
3. Source-checkout fast-forward update (`git pull --ff-only`) when running from a git clone.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import httpx
from PySide6.QtCore import QObject, Signal

from .platform_utils import subprocess_creation_flags
from .version import GITHUB_REPO, __version__


@dataclass
class UpdateInfo:
    available: bool
    current_version: str = __version__
    latest_version: str = ""
    notes: str = ""
    pub_date: str = ""
    download_url: str = ""
    sha256: str = ""
    release_url: str = ""
    install_mode: str = "release"  # release | git
    error: str = ""


def _parse_semver(ver: str) -> tuple[int, ...]:
    clean = re.sub(r"^[vV]", "", (ver or "").strip()).split("-", 1)[0].split("+", 1)[0]
    nums: list[int] = []
    for part in clean.split("."):
        m = re.match(r"^(\d+)", part)
        nums.append(int(m.group(1)) if m else 0)
    while len(nums) < 3:
        nums.append(0)
    return tuple(nums)


def compare_semver(a: str, b: str) -> int:
    """Return 1 if a > b, -1 if a < b, 0 if equal."""
    pa, pb = _parse_semver(a), _parse_semver(b)
    n = max(len(pa), len(pb))
    pa = pa + (0,) * (n - len(pa))
    pb = pb + (0,) * (n - len(pb))
    return (pa > pb) - (pa < pb)


def platform_key() -> str:
    mach = (platform.machine() or "").lower()
    is_arm = mach in ("arm64", "aarch64")
    if sys.platform == "darwin":
        return "darwin-aarch64" if is_arm else "darwin-x86_64"
    if sys.platform == "win32":
        return "windows-arm64" if is_arm else "windows-x86_64"
    return "linux-aarch64" if is_arm else "linux-x86_64"


def is_git_checkout() -> Path | None:
    """Return the repo root when running from a source git checkout (not a frozen exe/.app)."""
    if getattr(sys, "frozen", False):
        return None
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / ".git").exists():
            return parent
    return None


def _pick_release_asset(assets: list[dict]) -> tuple[str, str]:
    pkey = platform_key()
    wants_win = pkey.startswith("windows-")
    wants_mac = pkey.startswith("darwin-")
    for asset in assets:
        name = str(asset.get("name") or "").lower()
        url = str(asset.get("browser_download_url") or "")
        if not url:
            continue
        if wants_win and name.endswith(".zip") and "win" in name:
            return url, ""
        if wants_mac and name.endswith(".dmg"):
            return url, ""
    for asset in assets:
        name = str(asset.get("name") or "").lower()
        url = str(asset.get("browser_download_url") or "")
        if wants_win and name.endswith(".exe"):
            return url, ""
    return "", ""


def check_for_updates(repo: str = GITHUB_REPO, timeout: float = 8.0) -> UpdateInfo:
    """Check GitHub Releases `latest.json`, Releases API, and (if dev checkout) git upstream."""
    clean_repo = (repo or GITHUB_REPO).strip().strip("/")
    headers = {"Accept": "application/json", "User-Agent": f"Freefall/{__version__}"}

    # 1. LocalGravity-style `latest.json` manifest
    try:
        manifest_url = f"https://github.com/{clean_repo}/releases/latest/download/latest.json"
        with httpx.Client(timeout=timeout, follow_redirects=True, headers=headers) as client:
            resp = client.get(manifest_url)
        if resp.status_code == 200:
            data = resp.json()
            latest_ver = str(data.get("version") or "").lstrip("vV")
            if latest_ver and compare_semver(latest_ver, __version__) > 0:
                plats = data.get("platforms") or {}
                entry = plats.get(platform_key()) or (
                    plats.get("darwin-aarch64") or plats.get("darwin-x86_64")
                    if sys.platform == "darwin"
                    else {}
                )
                return UpdateInfo(
                    available=True,
                    current_version=__version__,
                    latest_version=latest_ver,
                    notes=str(data.get("notes") or "").strip(),
                    pub_date=str(data.get("pub_date") or "").strip(),
                    download_url=str((entry or {}).get("url") or "").strip(),
                    sha256=str((entry or {}).get("sha256") or "").strip().lower(),
                    release_url=f"https://github.com/{clean_repo}/releases/tag/v{latest_ver}",
                    install_mode="release",
                )
            if latest_ver:
                # Manifest reachable & up to date; fall through only to check git checkout
                pass
    except Exception:
        pass

    # 2. Fallback: GitHub Releases REST API
    last_err = ""
    try:
        api_url = f"https://api.github.com/repos/{clean_repo}/releases/latest"
        with httpx.Client(timeout=timeout, follow_redirects=True, headers=headers) as client:
            resp = client.get(api_url)
        if resp.status_code == 200:
            rel = resp.json()
            tag = str(rel.get("tag_name") or "").lstrip("vV")
            if tag and compare_semver(tag, __version__) > 0:
                dl_url, sha = _pick_release_asset(rel.get("assets") or [])
                return UpdateInfo(
                    available=True,
                    current_version=__version__,
                    latest_version=tag,
                    notes=str(rel.get("body") or "").strip(),
                    pub_date=str(rel.get("published_at") or "").strip(),
                    download_url=dl_url,
                    sha256=sha,
                    release_url=str(rel.get("html_url") or "").strip(),
                    install_mode="release",
                )
        elif resp.status_code != 404:
            last_err = f"GitHub API HTTP {resp.status_code}"
    except Exception as exc:
        last_err = str(exc)

    # 3. Source-checkout fallback: check if remote branch has new commits
    repo_root = is_git_checkout()
    if repo_root is not None:
        try:
            flags = subprocess_creation_flags()
            subprocess.run(
                ["git", "-C", str(repo_root), "fetch", "--quiet"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=timeout,
                creationflags=flags,
            )
            ahead = subprocess.run(
                ["git", "-C", str(repo_root), "rev-list", "--count", "HEAD..@{u}"],
                capture_output=True,
                text=True,
                timeout=5,
                creationflags=flags,
            )
            if ahead.returncode == 0 and ahead.stdout.strip().isdigit():
                count = int(ahead.stdout.strip())
                if count > 0:
                    log_r = subprocess.run(
                        ["git", "-C", str(repo_root), "log", "--oneline", f"-n", str(min(count, 8)), "HEAD..@{u}"],
                        capture_output=True,
                        text=True,
                        timeout=5,
                        creationflags=flags,
                    )
                    branch_r = subprocess.run(
                        ["git", "-C", str(repo_root), "rev-parse", "--abbrev-ref", "HEAD"],
                        capture_output=True,
                        text=True,
                        timeout=5,
                        creationflags=flags,
                    )
                    branch = branch_r.stdout.strip() or "current branch"
                    return UpdateInfo(
                        available=True,
                        current_version=__version__,
                        latest_version=f"{count} new commit(s) on {branch}",
                        notes=log_r.stdout.strip(),
                        release_url=f"https://github.com/{clean_repo}/tree/{branch}",
                        install_mode="git",
                    )
        except Exception:
            pass

    return UpdateInfo(
        available=False,
        current_version=__version__,
        latest_version=__version__,
        error=last_err,
    )


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fp:
        for chunk in iter(lambda: fp.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest().lower()


def download_and_install_update(
    info: UpdateInfo,
    on_progress: Callable[[int, int, str], None] | None = None,
) -> tuple[bool, str]:
    """Download & install an update (git pull for source checkouts, zip/dmg swap for packaged apps)."""
    def _emit(done: int, total: int, msg: str) -> None:
        if on_progress is not None:
            on_progress(done, total, msg)

    if info.install_mode == "git":
        repo_root = is_git_checkout()
        if repo_root is None:
            return False, "Not running from a git checkout."
        _emit(0, 100, "Pulling latest commits…")
        r = subprocess.run(
            ["git", "-C", str(repo_root), "pull", "--ff-only"],
            capture_output=True,
            text=True,
            timeout=60,
            creationflags=subprocess_creation_flags(),
        )
        if r.returncode != 0:
            return False, f"git pull failed: {(r.stderr or r.stdout).strip()[:240]}"
        _emit(100, 100, "Updated! Restart Freefall to apply.")
        return True, "Pulled latest changes — restart Freefall to apply."

    if not info.download_url:
        return False, "No downloadable artifact found for this platform."

    tmp_dir = Path(tempfile.gettempdir()) / "FreefallUpdate"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    fname = info.download_url.rstrip("/").rsplit("/", 1)[-1].split("?", 1)[0] or "freefall_update.bin"
    dest = tmp_dir / fname

    _emit(0, 0, f"Downloading {fname}…")
    try:
        with httpx.stream("GET", info.download_url, follow_redirects=True, timeout=180.0) as resp:
            resp.raise_for_status()
            total = int(resp.headers.get("content-length") or 0)
            done = 0
            with dest.open("wb") as fp:
                for chunk in resp.iter_bytes(chunk_size=131072):
                    fp.write(chunk)
                    done += len(chunk)
                    _emit(done, total, f"Downloading… {done // (1024 * 1024)} MB")
    except Exception as exc:
        return False, f"Download failed: {exc}"

    if info.sha256:
        _emit(100, 100, "Verifying SHA-256 checksum…")
        actual = _sha256_file(dest)
        if actual != info.sha256.lower():
            return False, "SHA-256 checksum mismatch — aborting install."

    if sys.platform == "win32" and dest.suffix.lower() == ".zip":
        extract_dir = tmp_dir / "extracted"
        if extract_dir.exists():
            shutil.rmtree(extract_dir, ignore_errors=True)
        extract_dir.mkdir(parents=True, exist_ok=True)
        _emit(100, 100, "Extracting update…")
        with zipfile.ZipFile(dest, "r") as zf:
            zf.extractall(extract_dir)
        exe_candidates = list(extract_dir.rglob("Freefall.exe"))
        if not exe_candidates:
            return False, "Update archive did not contain Freefall.exe."
        new_root = exe_candidates[0].parent
        if not getattr(sys, "frozen", False):
            return True, f"Downloaded & extracted to {new_root}."
        cur_root = Path(sys.executable).resolve().parent
        ps_script = tmp_dir / "apply_update.ps1"
        ps_script.write_text(
            f"""$ErrorActionPreference = 'SilentlyContinue'
$pidToWait = {os.getpid()}
while (Get-Process -Id $pidToWait -ErrorAction SilentlyContinue) {{ Start-Sleep -Milliseconds 300 }}
Copy-Item -Path '{new_root}\\*' -Destination '{cur_root}' -Recurse -Force
Start-Process -FilePath '{cur_root}\\Freefall.exe'
""",
            encoding="utf-8",
        )
        subprocess.Popen(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ps_script)],
            creationflags=subprocess_creation_flags(),
            close_fds=True,
        )
        return True, "Installing update and relaunching Freefall…"

    if sys.platform == "darwin" and dest.suffix.lower() == ".dmg":
        _emit(100, 100, "Mounting DMG and installing…")
        mnt = tmp_dir / "mnt"
        mnt.mkdir(parents=True, exist_ok=True)
        try:
            subprocess.run(["hdiutil", "attach", "-nobrowse", "-quiet", "-mountpoint", str(mnt), str(dest)], check=True)
            app_src = mnt / "Freefall.app"
            if not app_src.is_dir():
                return False, "DMG does not contain Freefall.app."
            app_dst = Path("/Applications/Freefall.app")
            if app_dst.exists():
                shutil.rmtree(app_dst)
            subprocess.run(["ditto", str(app_src), str(app_dst)], check=True)
        except Exception as exc:
            return False, f"DMG install failed: {exc}"
        finally:
            subprocess.run(["hdiutil", "detach", "-quiet", str(mnt)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.Popen(["open", "-n", "/Applications/Freefall.app"], close_fds=True)
        return True, "Installed update to /Applications/Freefall.app and relaunching…"

    return True, f"Downloaded update to {dest}."


class UpdaterWorker(QObject):
    """Non-blocking Qt wrapper for background update checks & installs."""

    check_done = Signal(object)  # UpdateInfo
    progress = Signal(int, int, str)  # done, total, status_text
    install_done = Signal(bool, str)

    def check_async(self, repo: str = GITHUB_REPO) -> None:
        def _run() -> None:
            info = check_for_updates(repo=repo)
            self.check_done.emit(info)

        threading.Thread(target=_run, name="FreefallUpdateCheck", daemon=True).start()

    def install_async(self, info: UpdateInfo) -> None:
        def _run() -> None:
            ok, msg = download_and_install_update(
                info,
                on_progress=lambda d, t, m: self.progress.emit(d, t, m),
            )
            self.install_done.emit(ok, msg)

        threading.Thread(target=_run, name="FreefallUpdateInstall", daemon=True).start()
