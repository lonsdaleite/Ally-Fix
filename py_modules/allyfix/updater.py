"""Self-update from GitHub Releases (the plugin is distributed outside the Decky Store)."""

from __future__ import annotations

import asyncio
import io
import json
import os
import re
import shutil
import ssl
import subprocess
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from typing import Any

import decky

from .sysfs import clean_env

REPO = "lonsdaleite/Ally-Fix"
# The release page redirects to the latest tag and is not subject to the API's anonymous
# limit (60 requests an hour per IP, shared by everything on the network); the API is the
# fallback. The asset name is fixed by .github/workflows/release.yml.
LATEST_PAGE = f"https://github.com/{REPO}/releases/latest"
API_LATEST = f"https://api.github.com/repos/{REPO}/releases/latest"
UA = "Ally-Fix-updater"
TIMEOUT_S = 15
_REDIRECTS = (301, 302, 303, 307, 308)
_TAG_RE = re.compile(r"^v?\d+(?:\.\d+)*$")


def _version_tuple(v: str) -> tuple[int, ...]:
    return tuple(int(x) for x in re.findall(r"\d+", v)[:3]) or (0,)


CA_BUNDLES = ("/etc/ssl/certs/ca-certificates.crt", "/etc/pki/tls/certs/ca-bundle.crt", "/etc/ssl/cert.pem")


def _ssl_context() -> ssl.SSLContext:
    # Decky's bundled Python may not find the host CA store; point it there explicitly.
    for path in CA_BUNDLES:
        if os.path.exists(path):
            return ssl.create_default_context(cafile=path)
    return ssl.create_default_context()


def _fetch(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/vnd.github+json"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S, context=_ssl_context()) as resp:
            return resp.read()
    except Exception as exc:  # noqa: BLE001
        decky.logger.warning("[updater] urllib fetch failed (%s), falling back to curl", exc)
    curl = shutil.which("curl", path=clean_env()["PATH"])
    if not curl:
        raise RuntimeError(f"fetch failed and curl not available")
    proc = subprocess.run([curl, "-fsSL", "-A", UA, url], capture_output=True,
                          env=clean_env(), timeout=TIMEOUT_S * 4, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"curl failed ({proc.returncode}): {proc.stderr.decode(errors='replace').strip()[:200]}")
    return proc.stdout


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # noqa: ANN002, ANN003
        return None  # surface the 3xx as an HTTPError carrying Location


def _head(url: str) -> tuple[int, str]:
    """Status and Location of a HEAD request, redirects not followed."""
    req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": UA})
    opener = urllib.request.build_opener(_NoRedirect, urllib.request.HTTPSHandler(context=_ssl_context()))
    try:
        with opener.open(req, timeout=TIMEOUT_S) as resp:
            return resp.status, resp.headers.get("Location", "")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers.get("Location", "") if exc.headers else ""
    except Exception as exc:  # noqa: BLE001
        decky.logger.warning("[updater] urllib HEAD failed (%s), falling back to curl", exc)
    curl = shutil.which("curl", path=clean_env()["PATH"])
    if not curl:
        raise RuntimeError("HEAD failed and curl not available")
    proc = subprocess.run([curl, "-sS", "-I", "-o", "/dev/null", "-A", UA, "-w", "%{http_code} %{redirect_url}", url],
                          capture_output=True, env=clean_env(), timeout=TIMEOUT_S * 2, check=False)
    code, _, location = proc.stdout.decode(errors="replace").strip().partition(" ")
    if proc.returncode != 0 or not code.isdigit():
        raise RuntimeError(f"curl failed ({proc.returncode}): {proc.stderr.decode(errors='replace').strip()[:200]}")
    return int(code), location


def _latest_from_page() -> dict[str, Any]:
    code, location = _head(LATEST_PAGE)
    if code not in _REDIRECTS or "/releases/tag/" not in location:
        raise RuntimeError(f"{LATEST_PAGE}: HTTP {code}, no release tag in the redirect")
    tag = urllib.parse.unquote(location.rsplit("/releases/tag/", 1)[1]).strip("/")
    if not _TAG_RE.match(tag):
        raise RuntimeError(f"unexpected release tag {tag!r}")
    zip_url = f"https://github.com/{REPO}/releases/download/{tag}/Ally-Fix-{tag}.zip"
    zip_code, _ = _head(zip_url)
    return {
        "tag": tag,
        "url": f"https://github.com/{REPO}/releases/tag/{tag}",
        # Missing while the release workflow is still uploading it: no update offered yet.
        "zip": zip_url if zip_code == 200 or zip_code in _REDIRECTS else "",
    }


def _latest_from_api() -> dict[str, Any]:
    rel = json.loads(_fetch(API_LATEST))
    assets = [a for a in rel.get("assets", []) if a.get("name", "").endswith(".zip")]
    return {
        "tag": rel.get("tag_name", ""),
        "url": rel.get("html_url", ""),
        "zip": assets[0]["browser_download_url"] if assets else "",
    }


def _latest_sync() -> dict[str, Any]:
    try:
        return _latest_from_page()
    except Exception as exc:  # noqa: BLE001
        decky.logger.warning("[updater] release page check failed (%s), trying the API", exc)
    return _latest_from_api()


async def check(current: str) -> dict[str, Any]:
    try:
        latest = await asyncio.get_running_loop().run_in_executor(None, _latest_sync)
    except Exception as exc:  # noqa: BLE001
        decky.logger.warning("[updater] check failed: %s", exc)
        return {"ok": False, "error": f"update check failed: {exc}", "current": current}
    newer = _version_tuple(latest["tag"]) > _version_tuple(current)
    return {"ok": True, "error": "", "current": current, "latest": latest["tag"],
            "url": latest["url"], "zip": latest["zip"], "update_available": newer and bool(latest["zip"])}


def _install_sync(zip_url: str, plugin_dir: str) -> None:
    data = _fetch(zip_url)
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        names = zf.namelist()
        roots = {n.split("/", 1)[0] for n in names if "/" in n}
        if len(roots) != 1:
            raise RuntimeError("unexpected zip layout")
        root = roots.pop()
        if not any(n == f"{root}/plugin.json" for n in names):
            raise RuntimeError("plugin.json not found in the archive")
        staging = tempfile.mkdtemp(prefix="ally-fix-update-", dir=os.path.dirname(plugin_dir))
        try:
            zf.extractall(staging)
            new_dir = os.path.join(staging, root)
            backup = plugin_dir + ".old"
            shutil.rmtree(backup, ignore_errors=True)
            os.rename(plugin_dir, backup)
            try:
                os.rename(new_dir, plugin_dir)
            except OSError:
                os.rename(backup, plugin_dir)
                raise
            shutil.rmtree(backup, ignore_errors=True)
        finally:
            shutil.rmtree(staging, ignore_errors=True)


async def install(zip_url: str) -> dict[str, Any]:
    plugin_dir = decky.DECKY_PLUGIN_DIR
    try:
        await asyncio.get_running_loop().run_in_executor(None, _install_sync, zip_url, plugin_dir)
    except Exception as exc:  # noqa: BLE001
        decky.logger.exception("[updater] install failed")
        return {"ok": False, "error": f"update failed: {exc}"}
    decky.logger.info("[updater] new version unpacked into %s; restarting plugin_loader", plugin_dir)
    # Restart Decky from outside our own process tree so the restart survives our exit.
    subprocess.Popen(["systemd-run", "--quiet", "--on-active=2", "systemctl", "restart", "plugin_loader"],
                     env=clean_env(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return {"ok": True, "error": ""}
