#!/usr/bin/env python3
"""Build a GitHub Pages site from the latest guoyue2010/lxmusic- release.

Only the Python standard library is used so that the workflow needs no
dependency installation.  Script bytes are copied verbatim; only the URL
layout is ours.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import io
import json
import os
import re
import sys
import unicodedata
import urllib.error
import urllib.request
import zipfile
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

ROOT = Path(__file__).resolve().parent.parent
API_ROOT = "https://api.github.com"
SOURCE_REPO = os.environ.get("SOURCE_REPO", "guoyue2010/lxmusic-")
SITE_URL = os.environ.get("SITE_URL", "https://verdure-oss.github.io/lxmusic-sources").rstrip("/")
TEMPLATE_PATH = ROOT / "scripts" / "page_template.html"
SITE_DIR = ROOT / "site"
STATE_PATH = ROOT / "sync-state.json"

MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
MAX_JS_BYTES = 32 * 1024 * 1024
MAX_TOTAL_JS_BYTES = 96 * 1024 * 1024

CATEGORIES = ("优质", "一般", "其他")
CATEGORY_RANK = {name: i for i, name in enumerate(CATEGORIES)}


class SyncError(RuntimeError):
    pass


def log(message: str) -> None:
    print(message, flush=True)


# --------------------------------------------------------------------------
# GitHub API / download
# --------------------------------------------------------------------------

def api_json(url: str):
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "lxmusic-sources-sync",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read(500).decode("utf-8", "replace")
        raise SyncError(f"GitHub API {exc.code} for {url}: {detail}") from exc


def pick_zip_asset(release: dict):
    assets = [a for a in release.get("assets", []) if a.get("name", "").lower().endswith(".zip")]
    if not assets:
        return None
    expected = f"{release.get('tag_name', '')}.zip".lower()
    for asset in assets:
        if asset.get("name", "").lower() == expected:
            return asset
    return max(assets, key=lambda a: a.get("size", 0))


def choose_release(tag: str | None):
    if tag:
        release = api_json(f"{API_ROOT}/repos/{SOURCE_REPO}/releases/tags/{quote(tag)}")
        asset = pick_zip_asset(release)
        if not asset:
            raise SyncError(f"release {tag} has no .zip asset")
        return release, asset

    releases = api_json(f"{API_ROOT}/repos/{SOURCE_REPO}/releases?per_page=30")
    usable = []
    for release in releases:
        if release.get("draft"):
            continue
        asset = pick_zip_asset(release)
        if asset:
            usable.append((release, asset))
    if not usable:
        raise SyncError("no published release with a .zip asset was found")
    stable = [pair for pair in usable if not pair[0].get("prerelease")]
    chosen = stable[0] if stable else usable[0]
    # GitHub returns releases newest first.  Keep this explicit so a future
    # change to ordering in the API does not silently pick an old release.
    chosen = max(
        (stable or usable),
        key=lambda pair: (pair[0].get("published_at") or "", pair[0].get("created_at") or ""),
    )
    return chosen


def download_archive(asset: dict) -> bytes:
    url = asset.get("browser_download_url") or asset.get("url")
    if not url:
        raise SyncError("release asset has no download URL")
    req = urllib.request.Request(url, headers={"User-Agent": "lxmusic-sources-sync"})
    try:
        with urllib.request.urlopen(req, timeout=180) as resp:
            length = resp.headers.get("Content-Length")
            if length and int(length) > MAX_ARCHIVE_BYTES:
                raise SyncError(f"archive too large: {length} bytes")
            data = resp.read(MAX_ARCHIVE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        raise SyncError(f"download failed ({exc.code}): {url}") from exc
    if len(data) > MAX_ARCHIVE_BYTES:
        raise SyncError("archive too large")
    if not data.startswith(b"PK"):
        raise SyncError("downloaded asset is not a zip archive")
    log(f"[sync] downloaded {asset.get('name')} ({len(data)} bytes)")
    return data


# --------------------------------------------------------------------------
# Zip extraction
# --------------------------------------------------------------------------

def decode_zip_name(info: zipfile.ZipInfo) -> str:
    """Decode the filename.

    The upstream zip is produced on Windows without the UTF-8 flag, so
    zipfile decodes the raw GBK bytes as cp437.  Re-encode and decode as GBK
    to recover the real name.
    """
    name = info.filename
    if info.flag_bits & 0x800:
        return name
    try:
        return name.encode("cp437").decode("gbk")
    except (UnicodeEncodeError, UnicodeDecodeError):
        try:
            return name.encode("cp437").decode("gb18030")
        except (UnicodeEncodeError, UnicodeDecodeError):
            return name


def parse_header_meta(raw: bytes) -> dict:
    text = raw[:16384].decode("utf-8-sig", "replace")
    match = re.match(r"\s*/\*", text)
    if not match:
        return {}
    end = text.find("*/", match.end())
    block = text[match.end(): end if end >= 0 else len(text)]
    fields = {}
    for line in block.splitlines():
        m = re.match(r"\s*\*?\s*@([A-Za-z][A-Za-z0-9_-]*)\s+(.*?)\s*$", line)
        if not m:
            continue
        key, value = m.group(1).lower(), re.sub(r"\s+", " ", m.group(2)).strip()
        if value and key not in fields:
            fields[key] = value
    return fields


def clean_name(name: str) -> str:
    # Some scripts write `@name aya `https://t.me/...`` — drop the trailing
    # URL so the card title stays readable.
    name = re.sub(r"\s*`[^`]*`\s*$", "", name).strip()
    return name or "未命名音源"


def read_release_zip(blob: bytes):
    try:
        zf = zipfile.ZipFile(io.BytesIO(blob))
    except zipfile.BadZipFile as exc:
        raise SyncError("bad zip archive") from exc

    raw_sources = []
    notes_parts = []
    total_js = 0
    with zf:
        bad = zf.testzip()
        if bad:
            raise SyncError(f"corrupt entry in zip: {bad}")
        for info in zf.infolist():
            if info.is_dir():
                continue
            decoded = decode_zip_name(info)
            parts = [p for p in decoded.replace("\\", "/").split("/") if p not in ("", ".")]
            if not parts or ".." in parts:
                continue
            if parts[0] == "__MACOSX" or any(p.startswith("._") for p in parts):
                continue
            leaf = parts[-1]
            lower = leaf.lower()
            if lower.endswith(".txt"):
                notes_parts.append(zf.read(info).decode("utf-8-sig", "replace").strip())
                continue
            if not lower.endswith(".js"):
                continue
            if info.file_size > MAX_JS_BYTES:
                raise SyncError(f"source file too large: {decoded}")
            total_js += info.file_size
            if total_js > MAX_TOTAL_JS_BYTES:
                raise SyncError("zip contains too much JS data")
            data = zf.read(info)
            meta = parse_header_meta(data)
            stem = leaf[:-3]
            category = next((c for c in ("优质", "一般") if c in parts[:-1]), "其他")
            raw_sources.append({
                "name": clean_name(meta.get("name", "")).strip() or stem,
                "version": meta.get("version", "").strip(),
                "author": meta.get("author", "").strip(),
                "description": meta.get("description", "").strip(),
                "homepage": meta.get("homepage", "").strip(),
                "category": category,
                "filename": leaf,
                "_stem": stem,
                "size": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
                "_data": data,
            })

    if not raw_sources:
        raise SyncError("no .js source files found in the release zip")
    return raw_sources, "\n\n".join(p for p in notes_parts if p)


# --------------------------------------------------------------------------
# Stable ids
# --------------------------------------------------------------------------

_DOTTED_VERSION = re.compile(r"(?i)v?\d+(?:\.\d+)+")
_SHORT_VERSION = re.compile(r"(?i)(?<![a-z0-9])v\d+(?!\d)")


def strip_versions(text: str) -> str:
    return _SHORT_VERSION.sub("", _DOTTED_VERSION.sub("", text))


def norm_key(text: str) -> str:
    text = unicodedata.normalize("NFKC", text or "")
    return "".join(ch for ch in strip_versions(text).lower() if ch.isalnum())


def assign_ids(sources: list) -> None:
    """Give every source a stable, version-free id derived from its @name."""
    for s in sources:
        s["_name_key"] = norm_key(s["name"]) or norm_key(s["_stem"])
        s["_stem_key"] = norm_key(s["_stem"])

    name_counts = Counter(s["_name_key"] for s in sources)
    stem_counts = Counter((s["_name_key"], s["_stem_key"]) for s in sources)

    for s in sources:
        if name_counts[s["_name_key"]] == 1:
            seed = s["_name_key"]
        elif stem_counts[(s["_name_key"], s["_stem_key"])] == 1:
            # Two sources share @name; filename usually differs.
            seed = f"{s['_name_key']}|{s['_stem_key']}"
        else:
            # Last resort: keep both accessible, even if this URL would
            # change when the version in the filename changes.
            seed = f"{s['_name_key']}|{s['_stem_key']}|{s['filename'].lower()}"
        s["_seed"] = seed

    used = set()
    for s in sorted(sources, key=lambda x: (CATEGORY_RANK.get(x["category"], 9), x["filename"])):
        length = 10
        while True:
            sid = hashlib.sha1(s["_seed"].encode("utf-8")).hexdigest()[:length]
            if sid not in used:
                break
            length += 2
        used.add(sid)
        s["id"] = sid
        s["path"] = f"s/{sid}.js"
        s["url"] = f"{SITE_URL}/{s['path']}"

    sources.sort(key=lambda x: (CATEGORY_RANK.get(x["category"], 9), x["_seed"]))


# --------------------------------------------------------------------------
# Site generation
# --------------------------------------------------------------------------

def esc(value) -> str:
    return html.escape(str(value), quote=True)


def fmt_beijing(iso: str | None) -> str:
    if not iso:
        return "未知时间"
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        dt = dt.astimezone(timezone(timedelta(hours=8)))
        return dt.strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return iso[:16].replace("T", " ")


def render_card(s: dict) -> str:
    version = f'<span class="ver">{esc(s["version"])}</span>' if s["version"] else ""
    desc = esc(s["description"]) if s["description"] else "暂无描述"
    author = f'<div><dt>作者</dt><dd>{esc(s["author"])}</dd></div>' if s["author"] else ""
    search = " ".join([s["name"], s["filename"], s["author"], s["description"], s["version"], s["category"]]).lower()
    return f'''<article class="card" data-search="{esc(search)}">
      <div class="card-head"><h3>{esc(s["name"])}</h3>{version}</div>
      <p class="desc" title="{esc(s["description"])}">{desc}</p>
      <dl class="meta">
        {author}
        <div><dt>文件</dt><dd class="filename" title="{esc(s["filename"])}">{esc(s["filename"])}</dd></div>
      </dl>
      <div class="actions">
        <button class="copy" type="button" data-url="{esc(s["url"])}">复制固定链接</button>
        <a class="open" href="{esc(s["path"])}" target="_blank" rel="noopener">查看 js</a>
      </div>
      <p class="url"><code>{esc(s["url"])}</code></p>
    </article>'''


def write_site(release: dict, sources: list, notes: str) -> dict:
    template = TEMPLATE_PATH.read_text(encoding="utf-8")
    tag = release["tag_name"]
    published = fmt_beijing(release.get("published_at"))
    release_url = release.get("html_url") or f"https://github.com/{SOURCE_REPO}/releases/tag/{tag}"
    counts = Counter(s["category"] for s in sources)

    groups = []
    for category in CATEGORIES:
        items = [s for s in sources if s["category"] == category]
        if not items:
            continue
        cards = "\n".join(render_card(s) for s in items)
        groups.append(
            f'<section class="group">\n'
            f'  <div class="group-head"><h2>{esc(category)}</h2><span class="count">{len(items)}</span></div>\n'
            f'  <div class="cards">\n{cards}\n  </div>\n'
            f'</section>'
        )

    notes_html = esc(notes.strip()) if notes and notes.strip() else "（上游没有填写更新说明）"
    notes_block = (
        f'<details class="notes"><summary>上游本期更新说明（{esc(tag)}）</summary>'
        f'<pre>{notes_html}</pre>'
        f'<p><a href="{esc(release_url)}" target="_blank" rel="noopener">在 GitHub 查看 Release</a></p></details>'
    )

    page = template
    replacements = {
        "{{SOURCE_REPO}}": esc(SOURCE_REPO),
        "{{SOURCE_REPO_URL}}": f"https://github.com/{esc(SOURCE_REPO)}",
        "{{TAG}}": esc(tag),
        "{{PUBLISHED}}": esc(published),
        "{{SOURCE_COUNT}}": str(len(sources)),
        "{{YOUZHI_COUNT}}": str(counts.get("优质", 0)),
        "{{NOTES_BLOCK}}": notes_block,
        "{{GROUPS}}": "\n".join(groups),
    }
    for key, value in replacements.items():
        page = page.replace(key, value)
    if "{{" in page:
        leftovers = re.findall(r"\{\{[A-Z_]+\}\}", page)
        raise SyncError(f"unreplaced template placeholder(s): {sorted(set(leftovers))}")

    if SITE_DIR.exists():
        for child in SITE_DIR.iterdir():
            if child.is_dir():
                for nested in sorted(child.rglob("*"), reverse=True):
                    if nested.is_file():
                        nested.unlink()
                for nested in sorted(child.rglob("*"), reverse=True):
                    if nested.is_dir():
                        nested.rmdir()
                child.rmdir()
            else:
                child.unlink()
    (SITE_DIR / "s").mkdir(parents=True, exist_ok=True)
    (SITE_DIR / ".nojekyll").write_text("", encoding="utf-8")
    (SITE_DIR / "index.html").write_text(page, encoding="utf-8")

    manifest_sources = []
    for s in sources:
        manifest_sources.append({
            "id": s["id"],
            "name": s["name"],
            "version": s["version"],
            "author": s["author"],
            "description": s["description"],
            "category": s["category"],
            "filename": s["filename"],
            "size": s["size"],
            "sha256": s["sha256"],
            "url": s["url"],
            "path": s["path"],
        })
    manifest = {
        "sourceRepo": SOURCE_REPO,
        "sourceRepoUrl": f"https://github.com/{SOURCE_REPO}",
        "tag": tag,
        "releaseName": release.get("name") or tag,
        "publishedAt": release.get("published_at"),
        "releaseUrl": release_url,
        "releaseNotes": notes.strip(),
        "siteUrl": f"{SITE_URL}/",
        "sourceCount": len(sources),
        "sources": manifest_sources,
    }
    (SITE_DIR / "sources.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    for s in sources:
        (SITE_DIR / s["path"]).write_bytes(s["_data"])
    return manifest


def write_state(release: dict, asset: dict, sources: list, blob: bytes) -> None:
    fingerprint = hashlib.sha256(
        "\n".join(f"{s['id']} {s['sha256']} {s['category']}" for s in sorted(sources, key=lambda x: x["id"])).encode("utf-8")
    ).hexdigest()
    state = {
        "sourceRepo": SOURCE_REPO,
        "tag": release["tag_name"],
        "publishedAt": release.get("published_at"),
        "releaseUrl": release.get("html_url"),
        "asset": {"name": asset.get("name"), "size": asset.get("size"), "sha256": hashlib.sha256(blob).hexdigest()},
        "sourceCount": len(sources),
        "fingerprint": fingerprint,
    }
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def write_step_summary(manifest: dict) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    lines = [
        f"## 音源同步：{manifest['tag']}",
        "",
        f"- 发布时间：{manifest.get('publishedAt')}",
        f"- 音源数量：{manifest['sourceCount']}",
        f"- 索引页：{manifest['siteUrl']}",
        "",
        "| 分类 | 名称 | 版本 | 固定链接 |",
        "| --- | --- | --- | --- |",
    ]
    for s in manifest["sources"]:
        name = s["name"].replace("|", "\\|")
        version = s["version"].replace("|", "\\|")
        lines.append(f"| {s['category']} | {name} | {version} | {s['url']} |")
    with open(path, "a", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", help="specific release tag to sync (for testing)")
    args = parser.parse_args()

    try:
        release, asset = choose_release(args.tag)
        tag = release["tag_name"]
        log(f"[sync] release: {tag} ({release.get('published_at')})")
        blob = download_archive(asset)
        sources, zip_notes = read_release_zip(blob)
        assign_ids(sources)
        notes = (release.get("body") or "").strip() or zip_notes
        manifest = write_site(release, sources, notes)
        write_state(release, asset, sources, blob)
        write_step_summary(manifest)

        log(f"[sync] {len(sources)} sources -> {SITE_DIR}")
        for s in manifest["sources"]:
            log(f"  {s['category']}  {s['id']}  {s['name']}  -> {s['url']}")
        return 0
    except SyncError as exc:
        print(f"[sync] ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
