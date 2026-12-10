#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成 AltStore / SideStore 软件源（AltSource JSON）。

流程：读取 config/repos.json → 调用 GitHub API 列出各仓库 Releases →
筛选 .ipa 资产 → 下载并解析 IPA（带缓存）→ 输出 source.json + icons/。

仅依赖 Python 标准库。用法::

    python scripts/build_source.py                      # 使用默认路径
    python scripts/build_source.py --config config/repos.json --output source.json
    python scripts/build_source.py --only AsrielXuwu/swift-c001apk --force
    python scripts/build_source.py --dry-run            # 只打印，不写文件
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))

from ipa import IPAError, parse_ipa  # noqa: E402

API_ROOT = "https://api.github.com"
USER_AGENT = "altstore-source-builder/1.0"

ALLOWED_CATEGORIES = {
    "developer",
    "entertainment",
    "games",
    "lifestyle",
    "other",
    "photo-video",
    "social",
    "utilities",
}

GITHUB_URL_PREFIXES = (
    "https://github.com/",
    "https://raw.githubusercontent.com/",
    "https://objects.githubusercontent.com/",
)

REPO_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
TINT_RE = re.compile(r"^#(?:[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")

DEFAULTS: Dict[str, Any] = {
    "includePrerelease": False,
    "includeDraft": False,
    "maxVersions": 5,
    "maxReleases": 10,
    "maxDownloads": 15,
    "appPermissions": "auto",
    "includeSha256": False,
    "useReleaseNotes": True,
    "newsFromReleases": True,
    "downloadViaPrefix": False,
    "maxAssetSizeMB": 1024,
}

RELEASE_NOTES_LIMIT = 600


# --------------------------------------------------------------------------- #
# 基础工具
# --------------------------------------------------------------------------- #
def log(message: str) -> None:
    print(message, flush=True)


def warn(message: str) -> None:
    print(f"[警告] {message}", file=sys.stderr, flush=True)


def apply_prefix(url: Optional[str], prefix: str) -> Optional[str]:
    """给 GitHub 域名下的 URL 加上加速代理前缀（其他域名保持不变）。"""
    if not url or not prefix:
        return url
    if not url.startswith(GITHUB_URL_PREFIXES):
        return url
    return prefix.rstrip("/") + "/" + url


def version_sort_key(version: str) -> List[Tuple[int, int, str]]:
    key: List[Tuple[int, int, str]] = []
    for part in re.split(r"[.\-+_]", version or ""):
        if part.isdigit():
            key.append((1, int(part), ""))
        else:
            key.append((0, 0, part))
    return key


def normalize_tag(tag: str) -> str:
    value = (tag or "").strip()
    if value[:1].lower() == "v":
        value = value[1:]
    return value


def parse_digest(digest: Optional[str]) -> Optional[str]:
    """GitHub 资产 digest 形如 "sha256:abcd…"，取出十六进制部分。"""
    if not digest or not isinstance(digest, str):
        return None
    value = digest.split(":", 1)[-1].strip().lower()
    if len(value) == 64 and all(char in "0123456789abcdef" for char in value):
        return value
    return None


def sanitize_filename(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", name)


def truncate(text: str, limit: int) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


_MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_MD_LINK_RE = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
_BLANK_LINES_RE = re.compile(r"\n{3,}")


def clean_release_notes(text: str) -> str:
    """把 Markdown 发布说明压成适合在 AltStore 里展示的纯文本。"""
    value = _HTML_COMMENT_RE.sub("", text or "")
    value = _MD_IMAGE_RE.sub("", value)
    value = _MD_LINK_RE.sub(r"\1", value)
    value = value.replace("\r\n", "\n")
    value = _BLANK_LINES_RE.sub("\n\n", value)
    return value.strip()


def normalize_date(value: Optional[str]) -> str:
    if not value:
        return ""
    return str(value).replace("+00:00", "Z")


# --------------------------------------------------------------------------- #
# GitHub API
# --------------------------------------------------------------------------- #
class GitHubError(Exception):
    pass


class RepoNotFound(GitHubError):
    pass


class RateLimited(GitHubError):
    pass


class GitHubClient:
    def __init__(self, token: Optional[str] = None, timeout: int = 30, retries: int = 3) -> None:
        self.token = token
        self.timeout = timeout
        self.retries = retries

    def _headers(self) -> Dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": USER_AGENT,
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    def request_json(self, url: str) -> Any:
        last_error: Optional[Exception] = None
        for attempt in range(self.retries):
            try:
                request = urllib.request.Request(url, headers=self._headers())
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    return json.loads(response.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                body = ""
                try:
                    body = exc.read().decode("utf-8", "replace")[:300]
                except Exception:
                    pass
                if exc.code == 404:
                    raise RepoNotFound(f"404 Not Found: {url}") from exc
                if exc.code in (403, 429):
                    if exc.headers.get("X-RateLimit-Remaining") == "0":
                        reset = exc.headers.get("X-RateLimit-Reset", "未知")
                        raise RateLimited(
                            f"GitHub API 限流（reset={reset}）。请设置 GITHUB_TOKEN 提升额度。"
                        ) from exc
                if (exc.code >= 500 or exc.code in (403, 429)) and attempt < self.retries - 1:
                    time.sleep(2 + attempt * 2)
                    last_error = exc
                    continue
                raise GitHubError(f"HTTP {exc.code}: {url} {body}") from exc
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
                last_error = exc
                if attempt < self.retries - 1:
                    time.sleep(2 + attempt * 2)
                    continue
        raise GitHubError(f"请求失败：{url}（{last_error}）")

    def list_releases(self, repo: str, per_page: int) -> List[Dict[str, Any]]:
        url = f"{API_ROOT}/repos/{repo}/releases?per_page={max(1, min(per_page, 100))}"
        data = self.request_json(url)
        if not isinstance(data, list):
            raise GitHubError(f"意外的响应格式：{repo}")
        return data

    def get_repo(self, repo: str) -> Dict[str, Any]:
        data = self.request_json(f"{API_ROOT}/repos/{repo}")
        return data if isinstance(data, dict) else {}


# --------------------------------------------------------------------------- #
# 下载
# --------------------------------------------------------------------------- #
def download_file(url: str, dest: Path, max_bytes: int, timeout: int = 120, retries: int = 3) -> Tuple[int, str]:
    """下载文件到 dest，返回 (字节数, sha256)。

    注意：不要带 Authorization 头。GitHub Release 资产会 302 到带签名的
    对象存储 URL，附带鉴权头会导致 400/403。
    """
    last_error: Optional[Exception] = None
    for attempt in range(retries):
        try:
            request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            digest = hashlib.sha256()
            size = 0
            with urllib.request.urlopen(request, timeout=timeout) as response, open(dest, "wb") as out:
                while True:
                    chunk = response.read(256 * 1024)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > max_bytes:
                        raise GitHubError(f"文件超过大小上限（{max_bytes} 字节）：{url}")
                    digest.update(chunk)
                    out.write(chunk)
            return size, digest.hexdigest()
        except urllib.error.HTTPError as exc:
            if exc.code in (400, 401, 403, 404):
                raise GitHubError(f"下载失败 HTTP {exc.code}：{url}") from exc
            last_error = exc
        except GitHubError:
            raise
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = exc
        if attempt < retries - 1:
            time.sleep(3 + attempt * 3)
    raise GitHubError(f"下载失败：{url}（{last_error}）")


# --------------------------------------------------------------------------- #
# 缓存
# --------------------------------------------------------------------------- #
class AssetCache:
    """按 GitHub asset id 缓存 IPA 解析结果，避免每次定时任务都重新下载。"""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.data: Dict[str, Dict[str, Any]] = {}
        self.dirty = False
        if path.exists():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(raw, dict) and isinstance(raw.get("assets"), dict):
                    self.data = raw["assets"]
            except Exception as exc:
                warn(f"缓存文件损坏，已忽略：{path}（{exc}）")

    def get(self, asset_id: int, updated_at: str, size: int) -> Optional[Dict[str, Any]]:
        entry = self.data.get(str(asset_id))
        if not entry:
            return None
        if entry.get("updatedAt") != updated_at or entry.get("size") != size:
            return None
        return entry

    def put(self, asset_id: int, entry: Dict[str, Any]) -> None:
        self.data[str(asset_id)] = entry
        self.dirty = True

    def prune_repo(self, repo: str, seen_ids: set) -> None:
        for key in [k for k, v in self.data.items() if v.get("repo") == repo]:
            if int(key) not in seen_ids:
                del self.data[key]
                self.dirty = True

    def save(self) -> None:
        if not self.dirty:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "updatedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "assets": self.data,
        }
        self.path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )


# --------------------------------------------------------------------------- #
# 配置
# --------------------------------------------------------------------------- #
@dataclass
class RepoConfig:
    repo: str
    raw: Dict[str, Any]

    def get(self, key: str) -> Any:
        return self.raw.get(key, DEFAULTS.get(key))


def load_config(path: Path) -> Dict[str, Any]:
    if not path.exists():
        raise SystemExit(f"配置文件不存在：{path}")
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise SystemExit(f"配置文件不是合法 JSON：{path}（{exc}）")
    if not isinstance(config, dict):
        raise SystemExit("配置文件顶层必须是对象")

    repos = config.get("repos")
    if not isinstance(repos, list) or not repos:
        raise SystemExit("配置缺少非空的 repos 数组")

    seen = set()
    for index, item in enumerate(repos):
        if not isinstance(item, dict):
            raise SystemExit(f"repos[{index}] 必须是对象")
        repo = item.get("repo")
        if not isinstance(repo, str) or not REPO_RE.match(repo):
            raise SystemExit(f'repos[{index}].repo 必须是 "owner/name" 形式，当前为：{repo!r}')
        if repo.lower() in seen:
            raise SystemExit(f"repos 中存在重复仓库：{repo}")
        seen.add(repo.lower())
        for key in ("assetPattern", "excludePattern", "preferPattern"):
            pattern = item.get(key)
            if pattern is not None:
                try:
                    re.compile(pattern)
                except re.error as exc:
                    raise SystemExit(f"repos[{index}].{key} 正则无效：{exc}")

    source = config.get("source") or {}
    if not isinstance(source, dict):
        raise SystemExit("source 必须是对象")
    tint = source.get("tintColor")
    if tint and not TINT_RE.match(tint):
        raise SystemExit(f"source.tintColor 必须是 #RRGGBB 形式，当前为：{tint!r}")

    return config


# --------------------------------------------------------------------------- #
# 核心构建
# --------------------------------------------------------------------------- #
@dataclass
class Context:
    client: GitHubClient
    cache: AssetCache
    icons_dir: Path
    url_prefix: str = ""
    self_repo: Optional[str] = None
    self_branch: str = "main"
    force: bool = False
    no_download: bool = False
    tmp_dir: Path = field(default_factory=lambda: Path(tempfile.gettempdir()))
    downloads: int = 0


@dataclass
class Candidate:
    release: Dict[str, Any]
    asset: Dict[str, Any]


def collect_candidates(releases: List[Dict[str, Any]], repo_cfg: RepoConfig) -> List[Candidate]:
    """按发布时间从新到旧列出需要处理的 .ipa 资产。"""
    include_prerelease = bool(repo_cfg.get("includePrerelease"))
    include_draft = bool(repo_cfg.get("includeDraft"))
    asset_re = re.compile(repo_cfg.raw.get("assetPattern") or r"\.ipa$")
    exclude_re = re.compile(repo_cfg.raw.get("excludePattern") or r"(?i)(simulator|\.dSYM)")

    candidates: List[Candidate] = []
    for release in releases:
        if release.get("draft") and not include_draft:
            continue
        if release.get("prerelease") and not include_prerelease:
            continue
        for asset in release.get("assets") or []:
            name = asset.get("name") or ""
            if not asset_re.search(name):
                continue
            if exclude_re.search(name):
                continue
            if not asset.get("browser_download_url"):
                continue
            candidates.append(Candidate(release=release, asset=asset))

    candidates.sort(
        key=lambda item: (
            normalize_date(item.release.get("published_at") or item.release.get("created_at")),
            version_sort_key(normalize_tag(str(item.release.get("tag_name") or ""))),
        ),
        reverse=True,
    )
    return candidates


def icon_url_for(bundle_id: str, ctx: "Context") -> Optional[str]:
    """本仓库托管的图标 raw 地址（未知自身仓库时返回 None）。"""
    if not ctx.self_repo:
        return None
    name = f"{sanitize_filename(bundle_id)}.png"
    return apply_prefix(
        f"https://raw.githubusercontent.com/{ctx.self_repo}/{ctx.self_branch}/icons/{name}",
        ctx.url_prefix,
    )


def analyze_candidate(candidate: Candidate, repo_cfg: RepoConfig, ctx: Context) -> Optional[Dict[str, Any]]:
    """返回某个资产的解析结果（meta / sha256 / iconURL），必要时下载 IPA。"""
    asset = candidate.asset
    asset_id = int(asset["id"])
    updated_at = asset.get("updated_at") or ""
    size = int(asset.get("size") or 0)
    api_digest = parse_digest(asset.get("digest"))

    cached = None if ctx.force else ctx.cache.get(asset_id, updated_at, size)
    if cached:
        meta = cached.get("meta") or {}
        bundle_id = meta.get("bundleIdentifier")
        icon_ok = True
        if cached.get("hasIcon") and bundle_id:
            icon_ok = (ctx.icons_dir / f"{sanitize_filename(bundle_id)}.png").exists()
        if bundle_id and icon_ok:
            return {
                "meta": meta,
                "sha256": cached.get("sha256") or api_digest,
                "iconURL": icon_url_for(bundle_id, ctx) if cached.get("hasIcon") else None,
                "fromCache": True,
                "warnings": [],
            }

    if ctx.no_download:
        return None

    max_bytes = int(repo_cfg.get("maxAssetSizeMB")) * 1024 * 1024
    url = asset["browser_download_url"]
    if repo_cfg.get("downloadViaPrefix") and ctx.url_prefix:
        url = apply_prefix(url, ctx.url_prefix) or url

    ctx.downloads += 1
    tmp_path = ctx.tmp_dir / f"asset-{asset_id}.ipa"
    try:
        _real_size, sha256 = download_file(url, tmp_path, max_bytes)
        if api_digest and api_digest != sha256:
            warn(
                f"{repo_cfg.repo} {asset.get('name')}：下载文件的 sha256 与 GitHub 声明不一致"
                f"（API={api_digest[:12]}… 实际={sha256[:12]}…）"
            )
        info = parse_ipa(str(tmp_path), want_icon=True)
    except (GitHubError, IPAError) as exc:
        warn(f"{repo_cfg.repo} {asset.get('name')}：{exc}")
        return None
    finally:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass

    icon_url: Optional[str] = None
    has_icon = False
    if info.icon_data:
        icon_name = f"{sanitize_filename(info.bundle_identifier)}.png"
        icon_path = ctx.icons_dir / icon_name
        ctx.icons_dir.mkdir(parents=True, exist_ok=True)
        if not icon_path.exists() or icon_path.read_bytes() != info.icon_data:
            icon_path.write_bytes(info.icon_data)
        has_icon = True
        icon_url = icon_url_for(info.bundle_identifier, ctx)

    meta = info.to_dict()
    ctx.cache.put(
        asset_id,
        {
            "repo": repo_cfg.repo,
            "updatedAt": updated_at,
            "size": size,
            "sha256": sha256,
            "hasIcon": has_icon,
            "iconURL": icon_url,
            "meta": meta,
        },
    )
    return {
        "meta": meta,
        "sha256": sha256,
        "iconURL": icon_url,
        "fromCache": False,
        "warnings": info.warnings,
    }


def choose_variant(entries: List[Dict[str, Any]], prefer_re: Optional[re.Pattern]) -> Dict[str, Any]:
    """同一版本有多个 IPA（例如不同架构/签名）时挑一个。"""

    def score(entry: Dict[str, Any]) -> Tuple[str, int, int]:
        prefer = 1 if (prefer_re and prefer_re.search(entry["_assetName"])) else 0
        return (entry["date"], prefer, entry["size"])

    return max(entries, key=score)


def build_app(
    bundle_id: str,
    versions: List[Dict[str, Any]],
    repo_cfg: RepoConfig,
    repo_meta: Dict[str, Any],
    ctx: Context,
    source_cfg: Dict[str, Any],
    multi_app: bool,
) -> Dict[str, Any]:
    latest = versions[0]
    owner = repo_cfg.repo.split("/")[0]

    override_name = None if multi_app else repo_cfg.raw.get("name")
    name = override_name or latest["_meta"].get("name") or bundle_id
    developer = (
        repo_cfg.raw.get("developerName")
        or (repo_meta.get("owner") or {}).get("login")
        or owner
    )
    subtitle = repo_cfg.raw.get("subtitle") or f"来自 {repo_cfg.repo}"
    description = (
        repo_cfg.raw.get("description")
        or repo_meta.get("description")
        or f"{name}，由 {repo_cfg.repo} 的 GitHub Releases 自动同步。"
    )

    icon_url = repo_cfg.raw.get("iconURL") or latest.get("_iconURL")
    if not icon_url:
        icon_url = apply_prefix(f"https://github.com/{owner}.png?size=256", ctx.url_prefix)

    tint = repo_cfg.raw.get("tintColor") or source_cfg.get("tintColor") or "#0A84FF"
    if not TINT_RE.match(str(tint)):
        warn(f"{repo_cfg.repo}：tintColor {tint!r} 非法，已回退为 #0A84FF")
        tint = "#0A84FF"

    app: Dict[str, Any] = {
        "name": name,
        "bundleIdentifier": bundle_id,
        "developerName": developer,
        "subtitle": subtitle,
        "localizedDescription": description,
        "iconURL": icon_url,
        "tintColor": tint,
    }

    category = repo_cfg.raw.get("category")
    if category:
        if category in ALLOWED_CATEGORIES:
            app["category"] = category
        else:
            warn(f"{repo_cfg.repo}：category {category!r} 不在 AltStore 允许列表中，已忽略")

    screenshots = repo_cfg.raw.get("screenshots")
    if isinstance(screenshots, list) and screenshots:
        app["screenshots"] = [apply_prefix(str(item), ctx.url_prefix) for item in screenshots]

    # 兼容旧版客户端：顶层字段镜像最新版本
    app["version"] = latest["version"]
    app["versionDate"] = latest["date"]
    app["size"] = latest["size"]
    app["downloadURL"] = latest["downloadURL"]

    app["versions"] = [
        {key: value for key, value in version.items() if not key.startswith("_")}
        for version in versions
    ]

    permissions_mode = repo_cfg.get("appPermissions")
    if isinstance(permissions_mode, dict):
        app["appPermissions"] = permissions_mode
    elif permissions_mode == "auto":
        meta = latest["_meta"]
        # 只有成功解析出代码签名时才声明权限；未签名 IPA 声明空权限可能被判为不一致
        if meta.get("entitlementsSource") == "codesign":
            app["appPermissions"] = {
                "entitlements": meta.get("entitlements") or [],
                "privacy": meta.get("privacy") or {},
            }
    elif permissions_mode not in ("omit", None):
        warn(f"{repo_cfg.repo}：appPermissions 取值 {permissions_mode!r} 无法识别，已忽略")

    return app


def process_repo(
    repo_cfg: RepoConfig, ctx: Context, source_cfg: Dict[str, Any]
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """返回 (apps, news)。"""
    repo = repo_cfg.repo
    log(f"\n=== {repo} ===")

    try:
        releases = ctx.client.list_releases(repo, int(repo_cfg.get("maxReleases")))
    except RepoNotFound:
        warn(f"{repo}：仓库不存在或无访问权限（软件源只能分发公开仓库的资产）")
        return [], []
    except GitHubError as exc:
        warn(f"{repo}：获取 Releases 失败 —— {exc}")
        return [], []

    if not releases:
        warn(f"{repo}：没有任何 Release")
        return [], []

    repo_meta: Dict[str, Any] = {}
    try:
        repo_meta = ctx.client.get_repo(repo)
    except GitHubError:
        pass  # 仅用于补充描述，失败不影响主流程

    candidates = collect_candidates(releases, repo_cfg)
    if not candidates:
        warn(f"{repo}：Release 中没有符合规则的 .ipa 资产")
        return [], []

    seen_ids = {int(item.asset["id"]) for item in candidates}
    max_downloads = int(repo_cfg.get("maxDownloads"))
    forced_bundle = repo_cfg.raw.get("bundleIdentifier")
    prefer_re = re.compile(repo_cfg.raw["preferPattern"]) if repo_cfg.raw.get("preferPattern") else None

    analyzed: List[Dict[str, Any]] = []
    known_versions: set = set()
    digest_results: Dict[str, Dict[str, Any]] = {}
    versions_per_bundle: Dict[str, set] = {}
    max_versions = int(repo_cfg.get("maxVersions"))
    single_app = bool(repo_cfg.raw.get("singleApp", True))
    downloads_before = ctx.downloads

    for candidate in candidates:
        asset = candidate.asset
        release = candidate.release
        tag_version = normalize_tag(str(release.get("tag_name") or ""))

        # 已明确知道 bundleIdentifier 且该版本已收集过 → 不必重复下载同版本的其它资产
        if forced_bundle and tag_version and tag_version in known_versions:
            continue

        digest_key = parse_digest(asset.get("digest"))
        if digest_key and digest_key in digest_results:
            # 内容完全相同的资产（常见于同一 Release 里的重复文件）直接复用解析结果
            result = {**digest_results[digest_key], "fromCache": True, "warnings": []}
        else:
            if ctx.downloads - downloads_before >= max_downloads:
                log(f"  已达到单仓库下载上限（{max_downloads}），剩余资产留待下次运行")
                break
            result = analyze_candidate(candidate, repo_cfg, ctx)
            if result is None:
                continue
            if digest_key:
                digest_results[digest_key] = result

        meta = result["meta"]
        bundle_id = forced_bundle or meta.get("bundleIdentifier")
        if not bundle_id:
            continue

        version = str(meta.get("version") or "0.0")
        build_version = str(meta.get("buildVersion") or version)
        date = normalize_date(release.get("published_at") or release.get("created_at"))

        notes = (release.get("name") or release.get("tag_name") or "").strip()
        if repo_cfg.get("useReleaseNotes") and release.get("body"):
            body = clean_release_notes(str(release["body"]))
            notes = f"{notes}\n\n{body}" if notes and body else (notes or body)

        entry: Dict[str, Any] = {
            "version": version,
            "buildVersion": build_version,
            "date": date,
            "localizedDescription": truncate(notes, RELEASE_NOTES_LIMIT) or f"v{version}",
            "downloadURL": apply_prefix(asset["browser_download_url"], ctx.url_prefix),
            "size": int(asset.get("size") or 0),
            "_meta": meta,
            "_assetName": asset.get("name") or "",
            "_iconURL": result.get("iconURL"),
            "_sha256": result.get("sha256"),
        }

        min_os = repo_cfg.raw.get("minOSVersion") or meta.get("minOSVersion")
        if min_os:
            entry["minOSVersion"] = str(min_os)
        if repo_cfg.get("includeSha256") and result.get("sha256"):
            entry["sha256"] = result["sha256"]

        analyzed.append(entry)
        known_versions.add(version)
        versions_per_bundle.setdefault(bundle_id, set()).add((version, build_version))
        for message in result.get("warnings") or []:
            log(f"  · {asset.get('name')}：{message}")
        log(
            f"  + {asset.get('name')} → {bundle_id} v{version} ({build_version})"
            f"{' [缓存]' if result.get('fromCache') else ' [已下载]'}"
        )

        if single_app and len(versions_per_bundle) == 1:
            only_bundle = next(iter(versions_per_bundle.values()))
            if len(only_bundle) >= max_versions:
                log(f"  已收集满 {max_versions} 个版本，提前结束扫描（singleApp=true）")
                break

    ctx.cache.prune_repo(repo, seen_ids)

    # 按 bundleIdentifier 分组，同一版本号去重（保留最优变体）
    grouped: Dict[str, Dict[Tuple[str, str], List[Dict[str, Any]]]] = {}
    for entry in analyzed:
        bundle_id = forced_bundle or entry["_meta"].get("bundleIdentifier")
        if not bundle_id:
            continue
        grouped.setdefault(bundle_id, {}).setdefault(
            (entry["version"], entry["buildVersion"]), []
        ).append(entry)

    apps: List[Dict[str, Any]] = []
    news: List[Dict[str, Any]] = []
    multi_app = len(grouped) > 1
    if multi_app and repo_cfg.raw.get("name"):
        warn(f"{repo}：该仓库包含多个 App，name 覆盖项已忽略（改用 IPA 内的名称）")

    for bundle_id, version_map in grouped.items():
        versions = [choose_variant(entries, prefer_re) for entries in version_map.values()]
        versions.sort(
            key=lambda item: (item["date"], version_sort_key(item["version"])),
            reverse=True,
        )
        versions = versions[:max_versions]
        if not versions:
            continue

        app = build_app(bundle_id, versions, repo_cfg, repo_meta, ctx, source_cfg, multi_app)
        apps.append(app)

        if repo_cfg.get("newsFromReleases"):
            latest = versions[0]
            first_line = (latest["localizedDescription"] or "").splitlines()
            news.append(
                {
                    "title": f"{app['name']} {latest['version']}",
                    "identifier": f"{bundle_id}-{latest['version']}",
                    "caption": truncate(first_line[0] if first_line else "", 120),
                    "date": latest["date"],
                    "tintColor": app["tintColor"],
                    "imageURL": app["iconURL"],
                    "notify": True,
                    "url": apply_prefix(f"https://github.com/{repo}/releases", ctx.url_prefix),
                    "appID": bundle_id,
                }
            )

    if not apps:
        warn(f"{repo}：没有解析出可用的 App")
    return apps, news


def build_source(config: Dict[str, Any], ctx: Context) -> Dict[str, Any]:
    source_cfg = dict(config.get("source") or {})
    url_prefix = ctx.url_prefix

    source: Dict[str, Any] = {}
    for key in ("name", "identifier", "subtitle", "description"):
        if source_cfg.get(key):
            source[key] = source_cfg[key]
    source.setdefault("name", "未命名软件源")
    source.setdefault("identifier", "com.example.altsource")

    for key in ("iconURL", "headerURL", "website"):
        if source_cfg.get(key):
            source[key] = apply_prefix(str(source_cfg[key]), url_prefix)

    source["tintColor"] = source_cfg.get("tintColor") or "#0A84FF"

    if ctx.self_repo:
        source["sourceURL"] = apply_prefix(
            f"https://raw.githubusercontent.com/{ctx.self_repo}/{ctx.self_branch}/source.json",
            url_prefix,
        )

    if isinstance(source_cfg.get("featuredApps"), list):
        source["featuredApps"] = source_cfg["featuredApps"]

    apps: List[Dict[str, Any]] = []
    news: List[Dict[str, Any]] = []
    for item in config["repos"]:
        if item.get("enabled") is False:
            log(f"跳过已禁用的仓库：{item.get('repo')}")
            continue
        merged = {**DEFAULTS, **(config.get("defaults") or {}), **item}
        repo_cfg = RepoConfig(repo=merged["repo"], raw=merged)
        repo_apps, repo_news = process_repo(repo_cfg, ctx, source_cfg)
        apps.extend(repo_apps)
        news.extend(repo_news)

    source["apps"] = apps

    configured_news = source_cfg.get("news")
    if isinstance(configured_news, list) and configured_news:
        news.extend(configured_news)
    source["news"] = news

    return source


def validate_source(source: Dict[str, Any]) -> List[str]:
    """按 AltStore 官方字段要求做一次自检，返回问题列表（不阻断生成）。"""
    problems: List[str] = []
    if not source.get("name"):
        problems.append("source.name 缺失")

    apps = source.get("apps") or []
    if not apps:
        problems.append("apps 为空")

    seen_bundles: set = set()
    for index, app in enumerate(apps):
        prefix = f"apps[{index}]({app.get('bundleIdentifier')})"
        for key in ("name", "bundleIdentifier", "developerName", "localizedDescription", "iconURL"):
            if not app.get(key):
                problems.append(f"{prefix}：缺少 {key}")

        bundle = app.get("bundleIdentifier")
        if bundle in seen_bundles:
            problems.append(f"{prefix}：bundleIdentifier 重复")
        seen_bundles.add(bundle)

        category = app.get("category")
        if category and category not in ALLOWED_CATEGORIES:
            problems.append(f"{prefix}：category {category!r} 不在允许列表中")

        versions = app.get("versions") or []
        if not versions:
            problems.append(f"{prefix}：versions 为空")
        seen_versions: set = set()
        for vindex, version in enumerate(versions):
            vprefix = f"{prefix}.versions[{vindex}]"
            for key in ("version", "date", "downloadURL", "size"):
                if version.get(key) in (None, ""):
                    problems.append(f"{vprefix}：缺少 {key}")
            version_key = (version.get("version"), version.get("buildVersion"))
            if version_key in seen_versions:
                problems.append(f"{vprefix}：版本 {version_key} 重复")
            seen_versions.add(version_key)

        permissions = app.get("appPermissions")
        if permissions is not None:
            if not isinstance(permissions, dict):
                problems.append(f"{prefix}：appPermissions 必须是对象")
            else:
                if not isinstance(permissions.get("entitlements"), list):
                    problems.append(f"{prefix}：appPermissions.entitlements 必须是数组")
                if not isinstance(permissions.get("privacy"), dict):
                    problems.append(f"{prefix}：appPermissions.privacy 必须是对象")

    for index, item in enumerate(source.get("news") or []):
        for key in ("title", "identifier", "caption", "date"):
            if not item.get(key):
                problems.append(f"news[{index}]：缺少 {key}")

    return problems


# --------------------------------------------------------------------------- #
# 入口
# --------------------------------------------------------------------------- #
def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="生成 AltStore / SideStore 软件源")
    parser.add_argument("--config", default="config/repos.json", help="配置文件路径")
    parser.add_argument("--output", default="source.json", help="输出源文件路径")
    parser.add_argument("--cache", default="cache/assets.json", help="解析缓存路径")
    parser.add_argument("--icons", default="icons", help="图标输出目录")
    parser.add_argument("--only", action="append", default=[], help="只处理指定仓库（可重复）")
    parser.add_argument("--force", action="store_true", help="忽略缓存，重新下载并解析所有 IPA")
    parser.add_argument("--no-download", action="store_true", help="只用缓存，不下载任何文件")
    parser.add_argument("--dry-run", action="store_true", help="不写文件，只打印结果")
    args = parser.parse_args(argv)

    config = load_config(Path(args.config))
    if args.only:
        wanted = {item.lower() for item in args.only}
        config["repos"] = [item for item in config["repos"] if item["repo"].lower() in wanted]
        if not config["repos"]:
            raise SystemExit("--only 指定的仓库不在配置中")

    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if not token:
        log("提示：未设置 GITHUB_TOKEN，GitHub API 匿名额度仅 60 次/小时。")

    source_cfg = config.get("source") or {}
    self_repo = os.environ.get("GITHUB_REPOSITORY") or source_cfg.get("selfRepo")
    self_branch = os.environ.get("GITHUB_REF_NAME") or source_cfg.get("selfBranch") or "main"

    tmp_dir = Path(tempfile.mkdtemp(prefix="altsource-"))
    ctx = Context(
        client=GitHubClient(token=token),
        cache=AssetCache(Path(args.cache)),
        icons_dir=Path(args.icons),
        url_prefix=str(config.get("urlPrefix") or ""),
        self_repo=self_repo,
        self_branch=self_branch,
        force=args.force,
        no_download=args.no_download,
        tmp_dir=tmp_dir,
    )

    started = time.time()
    try:
        source = build_source(config, ctx)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    apps = source.get("apps") or []
    total_versions = sum(len(app.get("versions") or []) for app in apps)
    log("")
    log(f"共 {len(apps)} 个 App / {total_versions} 个版本，本次下载 {ctx.downloads} 个文件，"
        f"用时 {time.time() - started:.1f}s")

    problems = validate_source(source)
    for problem in problems:
        warn(f"源文件自检：{problem}")

    if not apps:
        warn("没有任何 App 被生成，source.json 保持不变。")
        return 1

    if args.dry_run:
        print(json.dumps(source, ensure_ascii=False, indent=2))
        return 0

    output = Path(args.output)
    payload = json.dumps(source, ensure_ascii=False, indent=2) + "\n"
    if output.exists() and output.read_text(encoding="utf-8") == payload:
        log(f"{output} 无变化。")
    else:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(payload, encoding="utf-8")
        log(f"已写入 {output}")

    ctx.cache.save()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
