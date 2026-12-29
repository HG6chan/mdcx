import pytest

from mdcx.base.subtitle_cat import (
    clear_subtitle_cat_cache,
    decode_and_validate_srt,
    download_chinese_subtitle,
    extract_zh_cn_subtitle_url,
    parse_search_candidates,
    save_subtitle_file,
)

SEARCH_HTML = """
<html><body><table>
<tr><td><a href="subs/317/stars-250-c.html">stars-250-c</a> (translated from Chinese) 👍</td></tr>
<tr><td><a href="subs/500/STARS-250-%E6%B5%81%E5%87%BA.chs.html">STARS-250-流出.chs</a> (translated from Chinese) 👍</td></tr>
<tr><td><a href="subs/617/STARS-250-Uncen%20%E6%AD%A3%E7%BB%9F%E6%B4%BE.html">STARS-250-Uncen 正统派美少女</a> (translated from Chinese) 👍</td></tr>
<tr><td><a href="subs/900/STAR-2500.html">STAR-2500</a> (translated from Chinese)</td></tr>
</table></body></html>
"""

PAGE_HTML = """
<html><body>
<a id="download_zh-CN" href="/subs/500/STARS-250-流出.chs-zh-CN.srt">Download</a>
</body></html>
"""

SRT_TEXT = "1\n00:00:01,001 --> 00:00:04,003\n子宫口性交 朝比奈七濑\n"


class FakeClient:
    def __init__(self, *, search_html=SEARCH_HTML, pages=None, contents=None):
        self.search_html = search_html
        self.pages = pages or {}
        self.contents = contents or {}
        self.calls = []

    async def get_text(self, url, **kwargs):
        self.calls.append(("text", url))
        if "index.php?search=" in url:
            return self.search_html, ""
        for key, value in self.pages.items():
            if key in url:
                return value, ""
        return None, "not found"

    async def get_content(self, url, **kwargs):
        self.calls.append(("content", url))
        for key, value in self.contents.items():
            if key in url:
                return value, ""
        return None, "not found"


def test_parse_search_candidates_filters_unrelated_and_prefers_uncensored():
    candidates = parse_search_candidates(SEARCH_HTML, "STARS-250", "STARS-250-无码.mp4")

    titles = [c.title for c in candidates]
    assert "STAR-2500" not in titles
    assert titles[0] in {"STARS-250-流出.chs", "STARS-250-Uncen 正统派美少女"}
    assert titles[-1] == "stars-250-c"


def test_extract_zh_cn_url_and_validate_srt():
    url = extract_zh_cn_subtitle_url(PAGE_HTML, "https://subtitlecat.com/subs/500/page.html")

    assert url is not None
    assert url.endswith("-zh-CN.srt")
    assert "%E6%B5%81%E5%87%BA" in url
    assert decode_and_validate_srt(SRT_TEXT.encode("utf-8")) == SRT_TEXT
    assert decode_and_validate_srt(b"<html><body>error</body></html>") is None
    assert decode_and_validate_srt(b"") is None


@pytest.mark.asyncio
async def test_download_chinese_subtitle_tries_next_candidate_when_first_has_no_zh_cn(monkeypatch):
    clear_subtitle_cat_cache()
    monkeypatch.setattr("mdcx.base.subtitle_cat._FAILURE_COOLDOWN", 0)
    client = FakeClient(
        pages={
            "STARS-250-%E6%B5%81%E5%87%BA.chs.html": "<html>no chinese link</html>",
            "STARS-250-Uncen": PAGE_HTML,
        },
        contents={"-zh-CN.srt": SRT_TEXT.encode("utf-8")},
    )

    result = await download_chinese_subtitle("STARS-250", "STARS-250-无码.mp4", client=client)

    assert result is not None
    assert result.title == "STARS-250-Uncen 正统派美少女"
    assert decode_and_validate_srt(result.content) == SRT_TEXT


@pytest.mark.asyncio
async def test_download_chinese_subtitle_caches_search_results(monkeypatch):
    clear_subtitle_cat_cache()
    monkeypatch.setattr("mdcx.base.subtitle_cat._FAILURE_COOLDOWN", 0)
    client = FakeClient(
        pages={"STARS-250-%E6%B5%81%E5%87%BA.chs.html": PAGE_HTML},
        contents={"-zh-CN.srt": SRT_TEXT.encode("utf-8")},
    )

    first = await download_chinese_subtitle("STARS-250", "STARS-250-无码.mp4", client=client)
    second = await download_chinese_subtitle("STARS-250", "STARS-250-无码.mp4", client=client)

    assert first is not None and second is not None
    search_calls = [url for kind, url in client.calls if kind == "text" and "index.php?search=" in url]
    assert len(search_calls) == 1


@pytest.mark.asyncio
async def test_save_subtitle_file_respects_chs_switch(tmp_path):
    srt_bytes = SRT_TEXT.encode("utf-8")
    chs_path = await save_subtitle_file(tmp_path, "STARS-250-无码", srt_bytes, add_chs=True)
    plain_path = await save_subtitle_file(tmp_path, "STARS-250-无码", srt_bytes, add_chs=False)

    assert chs_path.name == "STARS-250-无码.chs.srt"
    assert plain_path.name == "STARS-250-无码.srt"
    assert chs_path.read_bytes() == srt_bytes
    assert plain_path.read_bytes() == srt_bytes


@pytest.mark.asyncio
async def test_get_file_info_v2_downloads_subtitle_when_local_folder_missing(tmp_path, monkeypatch):
    from mdcx.base.subtitle_cat import DownloadedSubtitle
    from mdcx.config.manager import manager
    from mdcx.core.file import get_file_info_v2

    video = tmp_path / "STARS-238.mp4"
    video.write_bytes(b"fake")
    monkeypatch.setattr(manager.config, "subtitle_add", True)
    monkeypatch.setattr(manager.config, "subtitle_folder", str(tmp_path / "missing_sub_folder"))
    monkeypatch.setattr(manager.config, "subtitle_add_chs", True)
    monkeypatch.setattr(
        "mdcx.core.file.download_chinese_subtitle",
        lambda *args, **kwargs: _fake_download(DownloadedSubtitle, args, kwargs),
    )

    file_info = await get_file_info_v2(video)

    assert file_info.has_sub is True
    assert file_info.sub_list == [".chs.srt"]
    assert (tmp_path / "STARS-238.chs.srt").read_text(encoding="utf-8") == SRT_TEXT


@pytest.mark.asyncio
async def test_get_file_info_v2_skips_online_subtitle_when_auto_add_disabled(tmp_path, monkeypatch):
    from mdcx.config.manager import manager
    from mdcx.core.file import get_file_info_v2

    video = tmp_path / "STARS-238.mp4"
    video.write_bytes(b"fake")
    monkeypatch.setattr(manager.config, "subtitle_add", False)
    monkeypatch.setattr(manager.config, "subtitle_folder", str(tmp_path / "missing_sub_folder"))
    calls = []

    async def fake_download(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError("关闭「刮削时自动添加字幕」时不应发起在线下载")

    monkeypatch.setattr("mdcx.core.file.download_chinese_subtitle", fake_download)

    file_info = await get_file_info_v2(video)

    assert file_info.has_sub is False
    assert calls == []
    assert not (tmp_path / "STARS-238.chs.srt").exists()


async def _fake_download(downloaded_cls, args, kwargs):
    return downloaded_cls(
        title="STARS-238.zh",
        page_url="https://subtitlecat.com/subs/490/STARS-238.zh.html",
        download_url="https://www.subtitlecat.com/subs/498/STARS-238.zh-zh-CN.srt",
        content=SRT_TEXT.encode("utf-8"),
    )


@pytest.mark.asyncio
async def test_add_sub_for_all_video_online_fallback(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from mdcx.base.subtitle_cat import DownloadedSubtitle
    from mdcx.config.manager import manager
    from mdcx.tools import subtitle as subtitle_tool

    video = tmp_path / "STARS-238.mp4"
    video.write_bytes(b"fake")
    monkeypatch.setattr(manager.config, "subtitle_folder", "")
    monkeypatch.setattr(manager.config, "subtitle_add_chs", True)
    monkeypatch.setattr(manager.config, "subtitle_add_rescrape", False)
    monkeypatch.setattr(
        subtitle_tool,
        "get_movie_path_setting",
        lambda: SimpleNamespace(movie_path=str(tmp_path)),
    )

    async def fake_movie_lists(*args, **kwargs):
        return [video]

    monkeypatch.setattr(subtitle_tool, "movie_lists", fake_movie_lists)
    monkeypatch.setattr(
        subtitle_tool,
        "download_chinese_subtitle",
        lambda *args, **kwargs: _fake_download(DownloadedSubtitle, args, kwargs),
    )

    await subtitle_tool.add_sub_for_all_video()

    assert (tmp_path / "STARS-238.chs.srt").read_text(encoding="utf-8") == SRT_TEXT


@pytest.mark.asyncio
async def test_get_file_info_v2_recognizes_zh_subtitle(tmp_path):
    from mdcx.core.file import get_file_info_v2

    video = tmp_path / "STARS-238.mp4"
    video.write_bytes(b"fake")
    (tmp_path / "STARS-238.zh.srt").write_text(SRT_TEXT, encoding="utf-8")

    file_info = await get_file_info_v2(video, copy_sub=False)

    assert file_info.has_sub is True
    assert ".zh.srt" in file_info.sub_list