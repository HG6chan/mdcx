import re
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, unquote, urljoin, urlsplit, urlunsplit

import aiofiles
import aiofiles.os
from bs4 import BeautifulSoup

from ..config.manager import manager
from ..signals import signal

SUBTITLE_CAT_BASE_URL = "https://subtitlecat.com/"
SUBTITLE_CAT_HEADERS = {"Referer": SUBTITLE_CAT_BASE_URL}
_SEARCH_CACHE_TTL = 10 * 60
_FAILURE_COOLDOWN = 3 * 60
_MAX_CANDIDATES_TO_TRY = 4
_ZH_CN_LANG_SUFFIX = ".chs"
_SRT_TIME_RE = re.compile(r"\d{1,2}:\d{2}:\d{2}[,.]\d{3}\s*-->\s*\d{1,2}:\d{2}:\d{2}[,.]\d{3}")

_search_cache: dict[tuple[str, str], tuple[float, list["SubtitleCandidate"]]] = {}
_failure_until = 0.0


@dataclass(frozen=True)
class SubtitleCandidate:
    title: str
    page_url: str
    score: int = 0


@dataclass(frozen=True)
class DownloadedSubtitle:
    title: str
    page_url: str
    download_url: str
    content: bytes


def _normalize_code(number: str) -> str:
    return (number or "").strip().upper()


def _matches_number(text: str, number: str) -> bool:
    code = _normalize_code(number)
    if not code:
        return False
    pattern = rf"(?<![A-Z0-9]){re.escape(code)}(?![0-9])"
    return re.search(pattern, (text or "").upper()) is not None


def _variant_from_hint(file_hint: str) -> str:
    hint = (file_hint or "").lower()
    if any(keyword in hint for keyword in ("无码", "無碼", "流出", "uncen", "leak", "破解")):
        return "uncensored"
    if re.search(r"(?:^|[\s._\-])c(?:$|[\s._\-\]])", hint):
        return "censored"
    return ""


def _candidate_score(title: str, row_text: str, variant: str) -> int:
    title_lower = title.lower()
    row_lower = row_text.lower()
    score = 0
    if "translated from chinese" in row_lower:
        score += 4
    if any("\u4e00" <= char <= "\u9fff" for char in title):
        score += 5
    if any(token in title_lower for token in (".chs", ".zh", "-chs", "-zh")):
        score += 6
    if "👍" in row_text:
        score += 1
    is_uncensored_title = any(token in title_lower for token in ("uncen", "流出", "無碼", "无码", "leak", "破解"))
    is_suffixed_c = re.search(r"(?:^|[\s._\-])c(?:$|[\s._\-\]])", title_lower) is not None
    if variant == "uncensored":
        if is_uncensored_title:
            score += 10
        if is_suffixed_c and not is_uncensored_title:
            score -= 10
    elif variant == "censored" and is_suffixed_c and not is_uncensored_title:
        score += 8
    return score


def parse_search_candidates(html_text: str, number: str, file_hint: str = "") -> list[SubtitleCandidate]:
    """解析 SubtitleCat 搜索结果，只保留真正匹配当前番号的候选页。"""
    if not html_text:
        return []
    variant = _variant_from_hint(file_hint)
    soup = BeautifulSoup(html_text, "lxml")
    candidates: dict[str, SubtitleCandidate] = {}
    for link in soup.select('a[href*="subs/"]'):
        href = (link.get("href") or "").strip()
        if not href.endswith(".html"):
            continue
        title = link.get_text(" ", strip=True)
        row_text = link.parent.get_text(" ", strip=True) if link.parent else title
        if not (_matches_number(title, number) or _matches_number(href, number)):
            continue
        page_url = urljoin(SUBTITLE_CAT_BASE_URL, href)
        score = _candidate_score(title, row_text, variant)
        previous = candidates.get(page_url)
        if previous is None or score > previous.score:
            candidates[page_url] = SubtitleCandidate(title=title, page_url=page_url, score=score)
    return sorted(candidates.values(), key=lambda item: (-item.score, item.title))


def extract_zh_cn_subtitle_url(page_html: str, page_url: str) -> str | None:
    """从字幕详情页提取简体中文（zh-CN）SRT 下载地址。"""
    if not page_html:
        return None
    soup = BeautifulSoup(page_html, "lxml")
    href = ""
    node = soup.find(id="download_zh-CN")
    if node is not None:
        href = (node.get("href") or "").strip()
    if not href:
        match = re.search(r'href="([^"]*-zh-CN\.srt)"', page_html)
        if match:
            href = match.group(1).strip()
    if not href:
        return None
    absolute = urljoin(page_url, href)
    parts = urlsplit(absolute)
    # 路径里包含中文标题和空格，先规范化编码，避免 HTTP 客户端拒绝非法 URL。
    return urlunsplit((parts.scheme, parts.netloc, quote(unquote(parts.path), safe="/%:"), parts.query, ""))


def decode_and_validate_srt(data: bytes) -> str | None:
    """按常见编码解码并确认返回内容是有效的 SRT，而不是错误页/HTML。"""
    if not data:
        return None
    text = None
    for encoding in ("utf-8-sig", "utf-16", "gb18030"):
        try:
            text = data.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    if not text:
        return None
    head = text.lstrip()[:200].lower()
    if head.startswith("<!doctype") or head.startswith("<html") or "<html" in head:
        return None
    if not _SRT_TIME_RE.search(text):
        return None
    return text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")


async def _get_text(client, url: str) -> tuple[str | None, str]:
    try:
        return await client.get_text(
            url,
            headers=SUBTITLE_CAT_HEADERS,
            encoding="utf-8",
            retry_count=1,
        )
    except Exception as exc:
        return None, str(exc)


async def _get_content(client, url: str) -> tuple[bytes | None, str]:
    try:
        return await client.get_content(url, headers=SUBTITLE_CAT_HEADERS, retry_count=1)
    except Exception as exc:
        return None, str(exc)


async def download_chinese_subtitle(
    number: str,
    file_hint: str = "",
    client=None,
) -> DownloadedSubtitle | None:
    """从 SubtitleCat 搜索并下载匹配番号的简体中文 SRT。"""
    global _failure_until
    code = _normalize_code(number)
    if not code:
        return None
    now = time.monotonic()
    if now < _failure_until:
        return None
    if client is None:
        async with manager.acquire_computed() as computed:
            return await download_chinese_subtitle(number, file_hint=file_hint, client=computed.async_client)
    variant = _variant_from_hint(file_hint)
    cache_key = (code, variant)
    cached = _search_cache.get(cache_key)
    if cached and now - cached[0] < _SEARCH_CACHE_TTL:
        candidates = cached[1]
    else:
        search_url = urljoin(SUBTITLE_CAT_BASE_URL, f"index.php?search={quote(code, safe='')}")
        search_html, error = await _get_text(client, search_url)
        if not search_html:
            if error:
                _failure_until = time.monotonic() + _FAILURE_COOLDOWN
                signal.show_log_text(f" ⚠️ SubtitleCat 搜索失败: {error}")
            return None
        candidates = parse_search_candidates(search_html, code, file_hint)
        _search_cache[cache_key] = (now, candidates)

    for candidate in candidates[:_MAX_CANDIDATES_TO_TRY]:
        page_html, error = await _get_text(client, candidate.page_url)
        if not page_html:
            if error:
                _failure_until = time.monotonic() + _FAILURE_COOLDOWN
                signal.show_log_text(f" ⚠️ SubtitleCat 字幕详情页请求失败: {error}")
            return None
        download_url = extract_zh_cn_subtitle_url(page_html, candidate.page_url)
        if not download_url:
            continue
        content, error = await _get_content(client, download_url)
        if not content:
            if error:
                _failure_until = time.monotonic() + _FAILURE_COOLDOWN
                signal.show_log_text(f" ⚠️ SubtitleCat 字幕下载失败: {error}")
            return None
        text = decode_and_validate_srt(content)
        if not text:
            continue
        return DownloadedSubtitle(
            title=candidate.title,
            page_url=candidate.page_url,
            download_url=download_url,
            content=text.encode("utf-8"),
        )
    return None


async def save_subtitle_file(folder: Path, file_name: str, content: bytes, *, add_chs: bool = True) -> Path:
    """按 MDCx 的命名约定把字幕保存到视频同目录。"""
    suffix = (_ZH_CN_LANG_SUFFIX if add_chs else "") + ".srt"
    target = folder / (file_name + suffix)
    await aiofiles.os.makedirs(folder, exist_ok=True)
    async with aiofiles.open(target, "wb") as f:
        await f.write(content)
    return target


def clear_subtitle_cat_cache() -> None:
    """测试或手动重试时清空缓存与失败冷却。"""
    global _failure_until
    _search_cache.clear()
    _failure_until = 0.0