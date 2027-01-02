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
CHANGELOG_TEMPLATE_PATH = ROOT / "scripts" / "changelog_template.html"
SITE_DIR = ROOT / "site"
STATE_PATH = ROOT / "sync-state.json"
HEALTH_STATE_PATH = ROOT / "health-state.json"
HEALTH_JOBS_PATH = ROOT / "health-jobs.json"

SCORE_COVERAGE_MAX = 85
PLATFORM_WEIGHTS = {"tx": 2, "wy": 2, "kg": 1, "kw": 1, "mg": 1}
SCORE_WEIGHT_TOTAL = sum(PLATFORM_WEIGHTS.values())
SCORE_SPEED_MAX = 15.0
SCORE_SPEED_FULL_MS = 1000
SCORE_SPEED_ZERO_MS = 10000
HIGH_TIERS = (
    ("flac", "无损"),
    ("flac24bit", "超高解析"),
    ("hires", "高清臻音"),
    ("atmos", "全景环绕"),
    ("atmos_plus", "全景增强"),
    ("master", "超清母带"),
)
HIGH_TRACKS_PER_PLATFORM = 3
STANDARD_SCORE_WEIGHT = 0.3
HIGH_SCORE_WEIGHT = 0.7

_CN_DIGITS = "零一二三四五六七八九十"


def cn_tier_count(count: int) -> str:
    """Chinese numeral for page copy (supports 1-10 tiers)."""
    return _CN_DIGITS[count] if 1 <= count <= 10 else str(count)


CN_TIER_COUNT = cn_tier_count(len(HIGH_TIERS))

MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
MAX_JS_BYTES = 32 * 1024 * 1024
MAX_TOTAL_JS_BYTES = 96 * 1024 * 1024
MAX_CHANGELOG_PAGES = 20

CATEGORIES = ("优质", "一般", "其他")
CATEGORY_RANK = {name: i for i, name in enumerate(CATEGORIES)}
PLATFORMS = (
    ("tx", "QQ音乐", "QQ"),
    ("wy", "网易云音乐", "网易"),
    ("kg", "酷狗音乐", "酷狗"),
    ("kw", "酷我音乐", "酷我"),
    ("mg", "咪咕音乐", "咪咕"),
)


class SyncError(RuntimeError):
    pass


def log(message: str) -> None:
    try:
        print(message, flush=True)
    except UnicodeEncodeError:
        # Some Windows consoles use CP936, which cannot encode every upstream
        # source name. Keep the sync successful and escape only the log line.
        encoding = sys.stdout.encoding or "ascii"
        print(message.encode(encoding, "backslashreplace").decode(encoding), flush=True)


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


def fetch_release_history() -> list[dict]:
    """Fetch every published release (newest first) for the changelog."""
    releases = []
    seen = set()
    for page in range(1, MAX_CHANGELOG_PAGES + 1):
        batch = api_json(
            f"{API_ROOT}/repos/{SOURCE_REPO}/releases?per_page=100&page={page}"
        )
        if not isinstance(batch, list):
            raise SyncError("GitHub releases API returned a non-list response")
        if not batch:
            break
        for release in batch:
            if release.get("draft"):
                continue
            key = release.get("id") or release.get("tag_name")
            if key in seen:
                continue
            seen.add(key)
            releases.append(release)
        if len(batch) < 100:
            break
        if page == MAX_CHANGELOG_PAGES:
            raise SyncError("release history exceeds the supported page limit")
    if not releases:
        raise SyncError("GitHub releases API returned no published releases")
    releases.sort(
        key=lambda r: (
            r.get("published_at") or r.get("created_at") or "",
            r.get("id") or 0,
        ),
        reverse=True,
    )
    log(f"[sync] release history: {len(releases)} published releases")
    return releases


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


def load_health_state():
    if not HEALTH_STATE_PATH.exists():
        return None
    try:
        state = json.loads(HEALTH_STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        log(f"[sync] warning: ignoring unreadable health state: {exc}")
        return None
    if not (
        isinstance(state, dict)
        and state.get("version") in (1, 2)
        and isinstance(state.get("sources"), dict)
    ):
        log("[sync] warning: ignoring unsupported health state")
        return None
    return state


def unchecked_health() -> dict:
    return {
        "current": False,
        "status": "unchecked",
        "passedPlatforms": 0,
        "failedPlatforms": 0,
        "untestedPlatforms": len(PLATFORMS),
        "consecutiveFailures": 0,
        "suspectedDead": False,
        "testedAt": None,
        "testDate": None,
        "initError": None,
        "score": None,
        "scoreParts": None,
        "comprehensiveScore": None,
        "high": None,
        "platforms": {pid: {"status": "unchecked"} for pid, _, _ in PLATFORMS},
    }


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def compute_health_score(passed: int, failed: int, platforms: dict):
    """Return the transparent 0-100 health score and its two components.

    The 85 coverage points are split by platform weight: QQ Music and
    NetEase Cloud Music get two shares each, while Kugou, Kuwo and Migu
    get one share each. Speed is worth up to 15 points.
    """
    if passed == 0:
        if failed == 0:
            return None, None
        return 0, {"coverage": 0, "speed": 0.0, "averageLatencyMs": None}

    earned_weight = sum(
        PLATFORM_WEIGHTS[pid]
        for pid, p in platforms.items()
        if pid in PLATFORM_WEIGHTS and p.get("status") == "pass"
    )
    coverage = round(SCORE_COVERAGE_MAX * earned_weight / SCORE_WEIGHT_TOTAL, 1)
    if float(coverage).is_integer():
        coverage = int(coverage)
    latencies = [
        p["latencyMs"]
        for p in platforms.values()
        if p.get("status") == "pass"
        and _number(p.get("latencyMs"))
        and p["latencyMs"] >= 0
    ]
    average = int(round(sum(latencies) / len(latencies))) if latencies else None
    if average is None:
        speed = 0.0
    elif average <= SCORE_SPEED_FULL_MS:
        speed = SCORE_SPEED_MAX
    elif average >= SCORE_SPEED_ZERO_MS:
        speed = 0.0
    else:
        ratio = (SCORE_SPEED_ZERO_MS - average) / (SCORE_SPEED_ZERO_MS - SCORE_SPEED_FULL_MS)
        speed = round(SCORE_SPEED_MAX * ratio, 1)
    total = min(100, int(coverage + speed + 0.5))
    return total, {
        "coverage": coverage,
        "speed": speed,
        "averageLatencyMs": average,
    }


def _speed_points(average) -> float:
    if average is None:
        return 0.0
    if average <= SCORE_SPEED_FULL_MS:
        return SCORE_SPEED_MAX
    if average >= SCORE_SPEED_ZERO_MS:
        return 0.0
    ratio = (SCORE_SPEED_ZERO_MS - average) / (SCORE_SPEED_ZERO_MS - SCORE_SPEED_FULL_MS)
    return round(SCORE_SPEED_MAX * ratio, 1)


def compute_high_health(raw: dict):
    """Turn one source's raw 6-tier results into the page's display/scoring view.

    Each high-quality tier is scored independently: 85 points are split over
    5 platforms x 3 fixed tracks (platform weights 2/2/1/1/1), and latency of
    successful reads is worth up to 15 points under the same 1s..10s scale.
    Platforms that did not declare the tier are part of the denominator, so a
    source cannot win the tier score by simply not claiming support.
    """
    high = raw.get("high") if isinstance(raw, dict) else None
    if not isinstance(high, dict) or not isinstance(high.get("tiers"), dict):
        return None
    raw_tiers = high["tiers"]
    tiers = {}
    for qid, label in HIGH_TIERS:
        raw_tier = raw_tiers.get(qid) if isinstance(raw_tiers.get(qid), dict) else {}
        raw_platforms = raw_tier.get("byPlatform") if isinstance(raw_tier.get("byPlatform"), dict) else {}
        platforms = {}
        passed_total = failed_total = untested_total = 0
        latency_total = 0
        for pid, full, _ in PLATFORMS:
            p = raw_platforms.get(pid) if isinstance(raw_platforms.get(pid), dict) else {}
            status = p.get("status") if p.get("status") in ("pass", "partial", "fail", "untested") else "untested"
            total = p.get("total")
            total = int(total) if _number(total) and total >= 0 else HIGH_TRACKS_PER_PLATFORM
            total = min(total, HIGH_TRACKS_PER_PLATFORM)
            passed = p.get("passed")
            passed = max(0, min(total, int(passed))) if _number(passed) and passed >= 0 else 0
            failed = p.get("failed")
            failed = max(0, min(total - passed, int(failed))) if _number(failed) and failed >= 0 else 0
            if status == "untested":
                passed = failed = 0
            if status in ("pass", "partial", "fail") and passed + failed == 0 and total:
                failed = total
            latency = p.get("latencySumMs")
            latency = latency if _number(latency) and latency >= 0 else 0
            if passed == 0:
                latency = 0
            passed_total += passed
            failed_total += failed
            untested_total += max(0, total - passed - failed)
            latency_total += latency
            tracks = []
            if isinstance(p.get("tracks"), list):
                for track in p["tracks"][:HIGH_TRACKS_PER_PLATFORM]:
                    if not isinstance(track, dict):
                        continue
                    tracks.append({
                        "name": str(track.get("name") or "")[:120],
                        "status": "pass" if track.get("status") == "pass" else "fail",
                        "latencyMs": int(track["latencyMs"]) if _number(track.get("latencyMs")) and track.get("latencyMs") >= 0 else None,
                        "error": str(track.get("error") or "")[:160] or None,
                    })
            platforms[pid] = {
                "status": status,
                "passed": passed,
                "failed": failed,
                "total": total,
                "averageLatencyMs": int(round(latency / passed)) if passed else None,
                "tracks": tracks,
            }
        weighted_passed = sum(PLATFORM_WEIGHTS[pid] * platforms[pid]["passed"] for pid, _, _ in PLATFORMS)
        denominator = SCORE_WEIGHT_TOTAL * HIGH_TRACKS_PER_PLATFORM
        coverage = round(SCORE_COVERAGE_MAX * weighted_passed / denominator, 1)
        if float(coverage).is_integer():
            coverage = int(coverage)
        average = int(round(latency_total / passed_total)) if passed_total else None
        speed = _speed_points(average)
        score = min(100, int(coverage + speed + 0.5))
        total_tests = len(PLATFORMS) * HIGH_TRACKS_PER_PLATFORM
        if passed_total == total_tests:
            status = "pass"
        elif passed_total == 0 and failed_total == 0:
            status = "untested"
        elif passed_total == 0:
            status = "fail"
        else:
            status = "partial"
        tiers[qid] = {
            "label": label,
            "status": status,
            "score": score,
            "coverage": coverage,
            "speed": speed,
            "successRate": round(passed_total * 100 / total_tests, 1),
            "passedTests": passed_total,
            "failedTests": failed_total,
            "untestedTests": untested_total,
            "totalTests": total_tests,
            "averageLatencyMs": average,
            "platforms": platforms,
        }
    high_score = int(sum(t["score"] for t in tiers.values()) / len(HIGH_TIERS) + 0.5)
    return {"score": high_score, "tiers": tiers}


def health_for_source(source: dict, state) -> dict:
    """Only trust a health record whose bytes still match the current script."""
    if not isinstance(state, dict) or not isinstance(state.get("sources"), dict):
        return unchecked_health()
    raw = state["sources"].get(source["id"])
    if not isinstance(raw, dict) or raw.get("sha256") != source["sha256"]:
        return unchecked_health()

    raw_platforms = raw.get("platforms") if isinstance(raw.get("platforms"), dict) else {}
    platforms = {}
    passed = failed = untested = 0
    for pid, _, _ in PLATFORMS:
        p = raw_platforms.get(pid)
        status = p.get("status") if isinstance(p, dict) else "untested"
        if status == "pass":
            latency = p.get("latencyMs")
            platforms[pid] = {
                "status": "pass",
                "latencyMs": int(latency) if _number(latency) and latency >= 0 else None,
            }
            passed += 1
        elif status == "fail":
            latency = p.get("latencyMs")
            streak = p.get("consecutiveFailures")
            item = {
                "status": "fail",
                "latencyMs": int(latency) if _number(latency) and latency >= 0 else None,
                "consecutiveFailures": int(streak) if _number(streak) and streak >= 1 else 1,
                "error": str(p.get("error") or "未提供错误信息")[:200],
            }
            platforms[pid] = item
            failed += 1
        elif status == "untested":
            platforms[pid] = {"status": "untested"}
            untested += 1
        else:
            # Unknown states from a corrupt artifact are safer as "not tested".
            platforms[pid] = {"status": "untested"}
            untested += 1

    streak = 0
    if passed == 0 and failed > 0:
        raw_streak = raw.get("consecutiveFailures")
        streak = int(raw_streak) if _number(raw_streak) and raw_streak >= 1 else 1

    tested_at = raw.get("checkedAt") if isinstance(raw.get("checkedAt"), str) else None
    test_date = raw.get("testDate") if isinstance(raw.get("testDate"), str) else None
    if not test_date and isinstance(state.get("testDate"), str):
        test_date = state["testDate"]
    init_error = raw.get("initError") if isinstance(raw.get("initError"), str) else None
    score, score_parts = compute_health_score(passed, failed, platforms)
    high = compute_high_health(raw)
    comprehensive = None
    if high is not None and score is not None:
        comprehensive = int(score * STANDARD_SCORE_WEIGHT + high["score"] * HIGH_SCORE_WEIGHT + 0.5)
    return {
        "current": True,
        "status": "pass" if passed else ("fail" if failed else "untested"),
        "passedPlatforms": passed,
        "failedPlatforms": failed,
        "untestedPlatforms": untested,
        "consecutiveFailures": streak,
        "suspectedDead": passed == 0 and streak >= 2,
        "testedAt": tested_at,
        "testDate": test_date,
        "initError": init_error,
        "score": score,
        "scoreParts": score_parts,
        "comprehensiveScore": comprehensive,
        "high": high,
        "platforms": platforms,
    }


def build_health_summary(sources: list) -> dict:
    views = [s["_health"] for s in sources]
    return {
        "withAnyPass": sum(1 for h in views if h["passedPlatforms"] > 0),
        "suspectedDead": sum(1 for h in views if h["suspectedDead"]),
        "unchecked": sum(1 for h in views if not h["current"]),
        "byPlatform": {
            pid: sum(1 for h in views if h["platforms"][pid]["status"] == "pass")
            for pid, _, _ in PLATFORMS
        },
    }


def render_filters(total: int, summary: dict) -> str:
    parts = [
        '<button class="filter is-active" type="button" data-filter="all" aria-pressed="true">'
        f'全部 <span class="fcount">{total}</span></button>'
    ]
    for pid, full, _ in PLATFORMS:
        count = summary["byPlatform"][pid]
        parts.append(
            f'<button class="filter" type="button" data-filter="{pid}" aria-pressed="false" '
            f'title="只看{esc(full)} 128k 实测通过的音源">{esc(full)} '
            f'<span class="fcount">{count}</span></button>'
        )
    parts.append(
        '<button class="filter" type="button" data-filter="usable" aria-pressed="false" '
        'title="只看至少有一个平台实测通过的音源">仅看实测可用 '
        f'<span class="fcount">{summary["withAnyPass"]}</span></button>'
    )
    return "\n      ".join(parts)


def _latency_text(latency_ms) -> str:
    if not _number(latency_ms) or latency_ms < 0:
        return ""
    if latency_ms >= 1000:
        return f"{latency_ms / 1000:.1f}s"
    return f"{int(latency_ms)}ms"


def render_health_block(s: dict) -> str:
    h = s["_health"]
    stats = []
    details = []
    for pid, full, short in PLATFORMS:
        p = h["platforms"].get(pid) or {"status": "unchecked"}
        status = p.get("status")
        if status == "pass":
            latency_text = _latency_text(p.get("latencyMs"))
            suffix = f" ✓ {esc(latency_text)}" if latency_text else " ✓"
            title = (
                f"{full}：通过；检测耗时 {latency_text or '未知'}（从请求链接到读到音频字节）"
            )
            stats.append(
                f'<span class="pstat pass" title="{esc(title)}">'
                f'<b>{esc(short)}</b>{suffix}</span>'
            )
        elif status == "fail":
            streak = p.get("consecutiveFailures", 1)
            dead = streak >= 2
            state_text = "疑似失效" if dead else "本次失败"
            reason = p.get("error") or "未提供错误信息"
            latency_text = _latency_text(p.get("latencyMs"))
            title = f"{full}：{state_text}"
            if dead:
                title += f"（连续 {streak} 次未通过）"
            title += f"；{reason}"
            stats.append(
                f'<span class="pstat {"dead" if dead else "fail"}" title="{esc(title)}">'
                f'<b>{esc(short)}</b> {"!" if dead else "✕"} {esc(state_text)}</span>'
            )
            if not h["initError"]:
                latency_part = f"；耗时 {latency_text}" if latency_text else ""
                details.append(
                    f"<li><b>{esc(full)}</b>：{esc(state_text)}{esc(latency_part)}。"
                    f"{esc(reason)}</li>"
                )
        else:
            status_label = "尚未进行云端实测" if not h["current"] else f"{full}：未测"
            stats.append(
                f'<span class="pstat unchecked" title="{esc(status_label)}">'
                f'<b>{esc(short)}</b> – 未测</span>'
            )

    score_badge = ""
    score_parts_html = ""
    if h.get("score") is not None and h.get("scoreParts"):
        parts = h["scoreParts"]
        average_text = _latency_text(parts.get("averageLatencyMs"))
        detail = (
            f"实测分 {h['score']}/100 = 平台覆盖 {parts['coverage']}/85"
            "（QQ音乐、网易云音乐各权重 2，酷狗、酷我、咪咕各权重 1）"
            f" + 速度 {parts['speed']:g}/15"
        )
        if average_text:
            detail += f"（通过平台平均响应 {average_text}；≤1秒满分，≥10秒0分）"
        detail += "。这是标准 128k 档的实测分。"
        breakdown = [f"覆盖 {parts['coverage']}/85", f"速度 {parts['speed']:g}/15"]
        if average_text:
            breakdown.append(f"均 {average_text}")
        score_badge = (
            f'<span class="hscore" title="{esc(detail)}">实测分 <b>{h["score"]}</b></span>'
        )
        score_parts_html = (
            f'<div class="scoreparts" title="{esc(detail)}">'
            f'{esc(" · ".join(breakdown))}</div>'
        )

    high = h.get("high")
    comprehensive = h.get("comprehensiveScore")
    high_html = ""
    if comprehensive is not None and isinstance(high, dict):
        score_badge += (
            f'<span class="hscore comp" title="综合评分 {comprehensive}/100 = '
            f'标准 128k 实测分 {h["score"]}×30% + 高阶实测分 {high["score"]}×70%">'
            f'综合评分 <b>{comprehensive}</b></span>'
        )
        score_parts_html += (
            f'<div class="scoreparts comp" title="综合 = 标准 128k 实测分 ×30% + 高阶实测分 ×70%">'
            f'标准 30% + 高阶 70%</div>'
        )

    if isinstance(high, dict) and isinstance(high.get("tiers"), dict):
        tier_items = []
        for qid, label in HIGH_TIERS:
            tier = high["tiers"].get(qid)
            if not isinstance(tier, dict):
                continue
            mini = []
            for pid, full, short in PLATFORMS:
                p = (tier.get("platforms") or {}).get(pid) or {}
                state = p.get("status") or "untested"
                passed = p.get("passed", 0)
                total = p.get("total", HIGH_TRACKS_PER_PLATFORM)
                if state == "untested":
                    cls, text = "unchecked", "—"
                    title = f"{full}：未测（源未声明此档，或没有可用测试曲）"
                else:
                    cls = state
                    text = f"{passed}/{total}"
                    avg = p.get("averageLatencyMs")
                    if state in ("pass", "partial") and avg is not None:
                        text += f" · {_latency_text(avg)}"
                    title = (
                        f"{full}：{passed}/{total} 首通过；"
                        f"成功平均耗时 {_latency_text(avg) or '—'}"
                    )
                    failed_tracks = [
                        tr for tr in p.get("tracks", []) if tr.get("status") != "pass"
                    ]
                    if failed_tracks:
                        title += "；失败：" + "；".join(
                            f"{tr.get('name') or '曲目'}（{tr.get('error') or '失败'}）"
                            for tr in failed_tracks
                        )
                mini.append(
                    f'<span class="hp {esc(cls)}" title="{esc(title)}">'
                    f'<b>{esc(short)}</b> {esc(text)}</span>'
                )
            tier_items.append(
                '<li><div class="htier-head">'
                f'<b>{esc(label)}</b> <code class="htier-id">{esc(qid)}</code> '
                f'<span class="htier-score">档位 {tier["score"]} 分</span> '
                f'<span class="htier-meta">通过 {tier["passedTests"]}/{tier["totalTests"]}'
                f'（{tier["successRate"]:g}%）· 覆盖 {tier["coverage"]}/85 · '
                f'速度 {tier["speed"]:g}/15 · 均 {_latency_text(tier.get("averageLatencyMs")) or "—"}</span>'
                '</div>'
                f'<div class="hpstats">{"".join(mini)}</div></li>'
            )
        high_html = (
            '<div class="highbox">'
            f'<div class="highline"><span>高阶实测分 <b>{high["score"]}</b>/100</span>'
            f'<span>{len(HIGH_TIERS)} 档 · 每档 5 平台 × {HIGH_TRACKS_PER_PLATFORM} 首固定曲</span></div>'
            f'<details class="hdetails highgroups"><summary>查看{CN_TIER_COUNT}档高阶实测明细</summary>'
            f'<ul class="htiers">{"".join(tier_items)}</ul>'
            f'<p class="highnote">每档满分 100 分，高阶分是{CN_TIER_COUNT}档平均；综合评分 = 标准实测分 ×30% + 高阶分 ×70%。'
            '未声明或未测的平台计入该档分母，不会因为没有该档而加分。</p>'
            '</details></div>'
        )

    if h["current"]:
        if h["passedPlatforms"] > 0:
            badge_class, badge_text = "pass", f'实测 {h["passedPlatforms"]}/5'
        elif h["suspectedDead"]:
            badge_class, badge_text = "dead", "疑似失效"
        elif h["failedPlatforms"] > 0:
            badge_class, badge_text = "fail", "本次未通过"
        else:
            badge_class, badge_text = "untested", "未测"
        date_text = h.get("testDate") or fmt_beijing(h.get("testedAt"))
        date_title = f'检测时间：{fmt_beijing(h.get("testedAt"))} 北京时间'
        head = (
            f'<div class="health-head">{score_badge}<span class="hbadge {badge_class}">{esc(badge_text)}</span>'
            f'<span class="hdate" title="{esc(date_title)}">{esc(date_text)}</span></div>'
        )
    else:
        head = '<div class="health-head"><span class="hbadge unchecked">未检测</span></div>'

    details_html = ""
    if h["current"]:
        if h["initError"]:
            details_html = (
                '<details class="hdetails"><summary>查看失败原因</summary><ul>'
                f'<li><b>脚本初始化失败</b>：{esc(h["initError"])}</li></ul></details>'
            )
        elif details:
            details_html = (
                '<details class="hdetails"><summary>查看失败原因</summary><ul>'
                + "".join(details)
                + "</ul></details>"
            )
    return (
        f'<div class="health">{head}{score_parts_html}'
        f'<div class="pstats" aria-label="五平台实测结果">{"".join(stats)}</div>'
        f"{details_html}{high_html}</div>"
    )


def render_card(s: dict) -> str:
    version = f'<span class="ver">{esc(s["version"])}</span>' if s["version"] else ""
    desc = esc(s["description"]) if s["description"] else "暂无描述"
    author = f'<div><dt>作者</dt><dd>{esc(s["author"])}</dd></div>' if s["author"] else ""
    search = " ".join([s["name"], s["filename"], s["author"], s["description"], s["version"], s["category"]]).lower()
    health = s["_health"]
    pass_platforms = " ".join(
        pid for pid, _, _ in PLATFORMS if health["platforms"][pid]["status"] == "pass"
    )
    available = "1" if health["current"] and health["passedPlatforms"] > 0 else "0"
    score = "" if health.get("score") is None else str(health["score"])
    comprehensive = (
        "" if health.get("comprehensiveScore") is None else str(health["comprehensiveScore"])
    )
    average_latency = (health.get("scoreParts") or {}).get("averageLatencyMs")
    latency_attr = "" if average_latency is None else str(average_latency)
    return f'''<article class="card" data-id="{esc(s["id"])}" data-sha256="{esc(s["sha256"])}" data-search="{esc(search)}" data-platforms="{pass_platforms}" data-available="{available}" data-score="{score}" data-comp-score="{comprehensive}" data-avg-latency="{latency_attr}">
      <div class="card-head"><h3>{esc(s["name"])}</h3>{version}</div>
      <p class="desc" title="{esc(s["description"])}">{desc}</p>
      {render_health_block(s)}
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


_RELEASE_IMG_TAG_RE = re.compile(r"<img\b[^>]*>", re.IGNORECASE)
_RELEASE_ATTR_RE = re.compile(
    r"""([A-Za-z_:][-A-Za-z0-9_:.]*)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+))"""
)
_RELEASE_MD_IMAGE_LINK_RE = re.compile(
    r"\[!\[([^\]]*)\]\((https?://[^\s)]+)\)\]\((https?://[^\s)]+)\)"
)
_RELEASE_MD_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\((https?://[^\s)]+)\)")
_RELEASE_MD_LINK_RE = re.compile(r"\[([^\[\]]+)\]\((https?://[^\s)]+)\)")
_RELEASE_BARE_URL_RE = re.compile(r"https?://[^\s<>\"']+")


def _release_attr(tag: str, wanted: str) -> str:
    for match in _RELEASE_ATTR_RE.finditer(tag):
        if match.group(1).lower() != wanted:
            continue
        value = match.group(2)
        if value is None:
            value = match.group(3) if match.group(3) is not None else match.group(4)
        return html.unescape(value or "")
    return ""


def _release_inline(text: str) -> str:
    """Render the small, safe inline Markdown subset used in release notes."""
    stash: list[str] = []

    def put(fragment: str) -> str:
        key = f"\ue000{len(stash)}\ue001"
        stash.append(fragment)
        return key

    def anchor(url: str, label: str, css_class: str = "") -> str:
        class_attr = f' class="{css_class}"' if css_class else ""
        return (
            f'<a{class_attr} href="{esc(url)}" target="_blank" rel="noopener">'
            f"{html.escape(label)}</a>"
        )

    def raw_img(match):
        tag = match.group(0)
        src = _release_attr(tag, "src").strip()
        if not re.match(r"^https?://", src, re.IGNORECASE):
            return tag
        alt = _release_attr(tag, "alt").strip() or "查看图片"
        return put(anchor(src, f"🖼 {alt}", "imglink"))

    text = _RELEASE_IMG_TAG_RE.sub(raw_img, text)

    def linked_img(match):
        alt = match.group(1).strip() or "查看图片"
        return put(anchor(match.group(3), f"🖼 {alt}", "imglink"))

    text = _RELEASE_MD_IMAGE_LINK_RE.sub(linked_img, text)

    def md_img(match):
        alt = match.group(1).strip() or "查看图片"
        return put(anchor(match.group(2), f"🖼 {alt}", "imglink"))

    text = _RELEASE_MD_IMAGE_RE.sub(md_img, text)

    def md_link(match):
        return put(anchor(match.group(2), match.group(1)))

    text = _RELEASE_MD_LINK_RE.sub(md_link, text)

    def bare_url(match):
        raw = match.group(0)
        url = raw
        trailing = ""
        while url and url[-1] in ".,;:!?*)]}，。；：！？）】":
            trailing = url[-1] + trailing
            url = url[:-1]
        if not url:
            return raw
        return put(anchor(url, url)) + trailing

    text = _RELEASE_BARE_URL_RE.sub(bare_url, text)
    text = html.escape(text, quote=True)
    text = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", text)
    text = re.sub(r"`([^`\n]+)`", r"<code>\1</code>", text)
    for index, fragment in enumerate(stash):
        text = text.replace(f"\ue000{index}\ue001", fragment)
    return text


def _release_table_separator(line: str) -> bool:
    stripped = line.strip()
    if "|" not in stripped:
        return False
    cells = [cell.strip() for cell in stripped.strip("|").split("|")]
    return len(cells) >= 2 and all(re.fullmatch(r":?-{3,}:?", cell) for cell in cells)


def render_release_body(body: str) -> str:
    """Render release-note text without allowing raw HTML or unsafe URLs."""
    text = (body or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return '<p class="release-empty">（作者没有填写更新说明）</p>'
    lines = text.split("\n")
    out: list[str] = []
    paragraph: list[str] = []

    def flush_paragraph() -> None:
        nonlocal paragraph
        if paragraph:
            out.append(
                "<p>" + "<br>\n".join(_release_inline(line) for line in paragraph) + "</p>"
            )
            paragraph = []

    i = 0
    while i < len(lines):
        stripped = lines[i].strip()
        if not stripped:
            flush_paragraph()
            i += 1
            continue

        if re.fullmatch(r"(?:-{3,}|\*{3,}|_{3,})", stripped):
            flush_paragraph()
            out.append("<hr>")
            i += 1
            continue

        heading = re.match(r"^(#{1,6})\s*(.+)$", stripped)
        if heading:
            flush_paragraph()
            level = min(6, len(heading.group(1)) + 2)
            out.append(f"<h{level}>{_release_inline(heading.group(2).strip())}</h{level}>")
            i += 1
            continue

        if stripped.startswith(">"):
            flush_paragraph()
            quote_lines = []
            while i < len(lines) and lines[i].strip().startswith(">"):
                inner = re.sub(r"^\s*>\s?", "", lines[i]).strip()
                quote_lines.append(_release_inline(inner) if inner else "")
                i += 1
            out.append("<blockquote>" + "<br>\n".join(quote_lines) + "</blockquote>")
            continue

        if (
            i + 1 < len(lines)
            and "|" in stripped
            and _release_table_separator(lines[i + 1])
        ):
            flush_paragraph()
            header_cells = [cell.strip() for cell in stripped.strip("|").split("|")]
            i += 2
            rows = []
            while i < len(lines) and lines[i].strip() and "|" in lines[i]:
                rows.append([cell.strip() for cell in lines[i].strip().strip("|").split("|")])
                i += 1
            column_count = max(
                [len(header_cells)] + [len(row) for row in rows]
            )
            header_cells += [""] * (column_count - len(header_cells))
            table = ['<div class="table-wrap"><table><thead><tr>']
            table.extend(f"<th>{_release_inline(cell)}</th>" for cell in header_cells)
            table.append("</tr></thead><tbody>")
            for row in rows:
                row += [""] * (column_count - len(row))
                table.append("<tr>" + "".join(f"<td>{_release_inline(cell)}</td>" for cell in row) + "</tr>")
            table.append("</tbody></table></div>")
            out.append("".join(table))
            continue

        unordered = re.match(r"^\s*[-*+]\s+", lines[i])
        ordered = re.match(r"^\s*\d+[.、)]\s*", lines[i])
        if unordered or ordered:
            flush_paragraph()
            tag = "ol" if ordered else "ul"
            item_pattern = r"^\s*\d+[.、)]\s*" if ordered else r"^\s*[-*+]\s+"
            items = []
            while i < len(lines):
                item_match = re.match(item_pattern, lines[i])
                if not item_match:
                    break
                item = lines[i][item_match.end():].strip()
                items.append(f"<li>{_release_inline(item)}</li>")
                i += 1
            out.append(f"<{tag}>" + "".join(items) + f"</{tag}>")
            continue

        paragraph.append(stripped)
        i += 1

    flush_paragraph()
    return "\n".join(out)


def build_release_records(releases: list[dict], current_tag: str) -> list[dict]:
    records = []
    for release in releases:
        tag = release.get("tag_name") or ""
        published_at = release.get("published_at") or release.get("created_at")
        html_url = release.get("html_url") or (
            f"https://github.com/{SOURCE_REPO}/releases/tag/{quote(tag, safe='')}"
        )
        body = (release.get("body") or "").replace("\r\n", "\n").replace("\r", "\n").strip()
        records.append(
            {
                "tag": tag,
                "name": release.get("name") or tag,
                "publishedAt": published_at,
                "publishedAtBeijing": fmt_beijing(published_at),
                "htmlUrl": html_url,
                "prerelease": bool(release.get("prerelease")),
                "current": tag == current_tag,
                "body": body,
            }
        )
    return records


def render_changelog_entry(record: dict) -> str:
    badges = []
    if record.get("current"):
        badges.append('<span class="relbadge current">当前同步</span>')
    if record.get("prerelease"):
        badges.append('<span class="relbadge pre">预发布</span>')
    search = " ".join(
        (record.get("tag") or "", record.get("name") or "", record.get("body") or "")
    ).lower()
    date_text = record.get("publishedAtBeijing") or "未知时间"
    return f'''<article class="release" data-search="{esc(search)}">
  <div class="release-head">
    <h2><a href="{esc(record["htmlUrl"])}" target="_blank" rel="noopener">{esc(record["tag"])}</a>{"".join(badges)}</h2>
    <p class="release-meta"><time datetime="{esc(record.get("publishedAt") or "")}">{esc(date_text)} 北京时间</time> · <a href="{esc(record["htmlUrl"])}" target="_blank" rel="noopener">GitHub 原文 ↗</a></p>
  </div>
  <div class="release-body">{render_release_body(record.get("body") or "")}</div>
</article>'''


def write_changelog(records: list[dict], release: dict) -> None:
    template = CHANGELOG_TEMPLATE_PATH.read_text(encoding="utf-8")
    replacements = {
        "{{SOURCE_REPO}}": esc(SOURCE_REPO),
        "{{SOURCE_REPO_URL}}": f"https://github.com/{esc(SOURCE_REPO)}",
        "{{CURRENT_TAG}}": esc(release.get("tag_name") or ""),
        "{{RELEASE_COUNT}}": str(len(records)),
        "{{LATEST_PUBLISHED}}": esc(records[0]["publishedAtBeijing"]) if records else "—",
    }
    page = template
    for key, value in replacements.items():
        page = page.replace(key, value)
    remaining = set(re.findall(r"\{\{[A-Z_]+\}\}", page))
    if remaining != {"{{RELEASES}}"}:
        raise SyncError(f"unexpected changelog template placeholders: {sorted(remaining)}")
    entries = "\n".join(render_changelog_entry(record) for record in records)
    page = page.replace("{{RELEASES}}", entries)
    (SITE_DIR / "changelog.html").write_text(page, encoding="utf-8")

    payload = {
        "sourceRepo": SOURCE_REPO,
        "sourceRepoUrl": f"https://github.com/{SOURCE_REPO}",
        "currentTag": release.get("tag_name"),
        "releaseCount": len(records),
        "releases": records,
    }
    (SITE_DIR / "releases.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )



def write_site(
    release: dict, sources: list, notes: str, health_state=None, changelog=None
) -> dict:
    changelog = changelog or []
    for s in sources:
        s["_health"] = health_for_source(s, health_state)
    health_summary = build_health_summary(sources)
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
    archive_link = (
        f' · <a href="changelog.html">查看全部更新日志（{len(changelog)} 期）</a>'
        if changelog
        else ""
    )
    notes_block = (
        f'<details class="notes"><summary>上游本期更新说明（{esc(tag)}）</summary>'
        f'<pre>{notes_html}</pre>'
        f'<p><a href="{esc(release_url)}" target="_blank" rel="noopener">在 GitHub 查看 Release</a>'
        f'{archive_link}</p></details>'
    )

    if health_state and health_state.get("testedAt"):
        health_tested = fmt_beijing(health_state["testedAt"]) + "（北京时间）"
    else:
        health_tested = "尚无"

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
        "{{FILTERS}}": render_filters(len(sources), health_summary),
        "{{HEALTH_TESTED}}": esc(health_tested),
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
    if changelog:
        write_changelog(changelog, release)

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
            "health": s["_health"],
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
        "health": {
            "testedAt": health_state.get("testedAt") if isinstance(health_state, dict) else None,
            "testDate": health_state.get("testDate") if isinstance(health_state, dict) else None,
            "quality": health_state.get("quality") if isinstance(health_state, dict) else "128k",
            "fixture": health_state.get("fixture") if isinstance(health_state, dict) else None,
            "scoreRule": {
                "coverageMax": SCORE_COVERAGE_MAX,
                "platformWeights": PLATFORM_WEIGHTS,
                "weightTotal": SCORE_WEIGHT_TOTAL,
                "speedMax": SCORE_SPEED_MAX,
                "speedFullMs": SCORE_SPEED_FULL_MS,
                "speedZeroMs": SCORE_SPEED_ZERO_MS,
                "standardWeight": STANDARD_SCORE_WEIGHT,
                "highWeight": HIGH_SCORE_WEIGHT,
                "highTracksPerPlatform": HIGH_TRACKS_PER_PLATFORM,
                "highTiers": [
                    {"id": qid, "label": label} for qid, label in HIGH_TIERS
                ],
            },
            "summary": health_summary,
        },
        "sources": manifest_sources,
    }
    if changelog:
        manifest["changelog"] = {
            "count": len(changelog),
            "url": f"{SITE_URL}/changelog.html",
            "dataUrl": f"{SITE_URL}/releases.json",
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


def write_health_jobs(sources: list) -> None:
    jobs = [
        {
            "id": s["id"],
            "name": s["name"],
            "sha256": s["sha256"],
            "file": f"site/{s['path']}",
        }
        for s in sources
    ]
    HEALTH_JOBS_PATH.write_text(
        json.dumps({"version": 1, "jobs": jobs}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def write_step_summary(manifest: dict) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    health = manifest.get("health") or {}
    summary = health.get("summary") or {}
    if health.get("testedAt"):
        health_line = (
            f"实测：{summary.get('withAnyPass', 0)}/{manifest['sourceCount']} 个音源"
            f"至少 1 个平台通过；{summary.get('suspectedDead', 0)} 个疑似失效"
            f"（128k，{health.get('testDate') or health.get('testedAt')}）"
        )
    else:
        health_line = "实测：尚无结果"
    lines = [
        f"## 音源同步：{manifest['tag']}",
        "",
        f"- 发布时间：{manifest.get('publishedAt')}",
        f"- 音源数量：{manifest['sourceCount']}",
        f"- 索引页：{manifest['siteUrl']}",
        f"- {health_line}",
        "",
        "| 分类 | 名称 | 版本 | 综合分 | 标准实测分 | 固定链接 | QQ | 网易 | 酷狗 | 酷我 | 咪咕 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for s in manifest["sources"]:
        name = s["name"].replace("|", "\\|")
        version = s["version"].replace("|", "\\|")
        h = s.get("health") or {}
        cells = []
        for pid, _, _ in PLATFORMS:
            p = (h.get("platforms") or {}).get(pid) or {}
            state = p.get("status")
            if state == "pass":
                latency = _latency_text(p.get("latencyMs"))
                cells.append("✓" + (f" {latency}" if latency else ""))
            elif state == "fail":
                cells.append("疑似失效" if p.get("consecutiveFailures", 1) >= 2 else "✕")
            else:
                cells.append("—")
        score_text = "—" if h.get("score") is None else str(h["score"])
        comprehensive_text = (
            "—" if h.get("comprehensiveScore") is None else str(h["comprehensiveScore"])
        )
        lines.append(
            f"| {s['category']} | {name} | {version} | {comprehensive_text} | {score_text} | {s['url']} | "
            + " | ".join(cells) + " |"
        )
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
        history = fetch_release_history()
        changelog = build_release_records(history, tag)
        health_state = load_health_state()
        write_health_jobs(sources)
        manifest = write_site(release, sources, notes, health_state, changelog)
        write_state(release, asset, sources, blob)
        write_step_summary(manifest)

        log(f"[sync] {len(sources)} sources -> {SITE_DIR}")
        h = manifest["health"]
        log(
            f"[health] testedAt={h.get('testedAt')} "
            f"pass-any={h['summary']['withAnyPass']} suspected-dead={h['summary']['suspectedDead']}"
        )
        for s in manifest["sources"]:
            log(f"  {s['category']}  {s['id']}  {s['name']}  -> {s['url']}")
        return 0
    except SyncError as exc:
        print(f"[sync] ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
