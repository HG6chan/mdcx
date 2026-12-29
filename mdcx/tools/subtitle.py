import traceback

import aiofiles.os

from ..base.file import movie_lists
from ..base.subtitle_cat import download_chinese_subtitle, save_subtitle_file
from ..config.extend import get_movie_path_setting
from ..config.manager import manager
from ..core.file import get_file_info_v2
from ..core.scraper import start_new_scrape
from ..models.enums import FileMode
from ..models.log_style import ICON_NOTE, ICON_WARN
from ..signals import signal
from ..utils import split_path
from ..utils.file import build_file_name_index, copy_file_async, find_file_from_index, move_file_async


def _dedupe_existing_paths(paths):
    result = []
    seen = set()
    for path in paths:
        if not path or path in seen:
            continue
        seen.add(path)
        result.append(path)
    return result


async def add_sub_for_all_video() -> None:
    signal.change_buttons_status.emit()
    rescrape_started = False
    try:
        subtitle_folder = manager.config.subtitle_folder
        local_sub_add = bool(
            subtitle_folder and await aiofiles.os.path.exists(subtitle_folder)
        )
        signal.show_log_text(f"{ICON_NOTE} 开始检查无字幕视频并为其添加字幕")
        if not local_sub_add:
            signal.show_log_text(
                f" {ICON_WARN} 字幕文件夹不存在，将跳过本地字幕包并尝试从 SubtitleCat 在线下载简体中文字幕"
            )

        movie_path = get_movie_path_setting().movie_path
        signal.show_log_text(f" 📁 影片目录: {movie_path}\n 🔎 正在检查所有视频，请稍候…")
        if manager.config.subtitle_add_chs:
            signal.show_log_text(" ℹ️ 字幕文件名不以 .chs 结尾时会自动添加")
        else:
            signal.show_log_text(" ℹ️ 字幕文件名以 .chs 结尾时会被自动删除")
        movie_type = manager.config.media_type
        movie_list = await movie_lists([], movie_type, movie_path)  # 获取所有需要刮削的影片列表
        sub_type_list = manager.config.sub_type  # 本地字幕文件后缀
        subtitle_file_index = {}
        if local_sub_add:
            signal.show_log_text(f" 🔎 正在递归扫描字幕文件夹: {subtitle_folder}")
            subtitle_file_index = await build_file_name_index(subtitle_folder)
            signal.show_log_text(f"    字幕文件夹共发现 {len(subtitle_file_index)} 个文件")

        add_count = 0
        no_sub_count = 0
        new_sub_movie_list = []
        for movie in movie_list:
            file_info = await get_file_info_v2(movie, copy_sub=False)
            number = file_info.number
            folder_old_path = file_info.folder_path
            file_name = file_info.file_name
            sub_list = file_info.sub_list
            has_sub = file_info.has_sub
            if not has_sub:
                no_sub_count += 1
                signal.show_log_text(f" ⏭ 无字幕: {movie}")
                cd_part = file_info.cd_part
                add_succ = False
                if local_sub_add:
                    for sub_type in sub_type_list:
                        sub_path = find_file_from_index(
                            subtitle_file_index,
                            (number + cd_part + sub_type, file_name + sub_type),
                        )
                        sub_file_name = file_name + sub_type
                        if manager.config.subtitle_add_chs:
                            sub_file_name = file_name + ".chs" + sub_type
                        sub_new_path = str(folder_old_path / sub_file_name)

                        if sub_path and await aiofiles.os.path.exists(sub_path):
                            await copy_file_async(sub_path, sub_new_path)
                            signal.show_log_text(f" ✅ 字幕已复制: {sub_file_name}\n    来源: {sub_path}")
                            new_sub_movie_list.append(movie)
                            add_succ = True
                            break
                if not add_succ:
                    downloaded = await download_chinese_subtitle(
                        number,
                        file_hint=f"{file_name} {folder_old_path}",
                    )
                    if downloaded:
                        saved_path = await save_subtitle_file(
                            folder_old_path,
                            file_name,
                            downloaded.content,
                            add_chs=manager.config.subtitle_add_chs,
                        )
                        signal.show_log_text(
                            f" ✅ 字幕已在线下载: {saved_path.name}\n"
                            f"    来源: SubtitleCat | {downloaded.title}\n"
                            f"    页面: {downloaded.page_url}"
                        )
                        new_sub_movie_list.append(movie)
                        add_succ = True
                if add_succ:
                    add_count += 1
            elif sub_list:
                for sub_type in sub_list:
                    sub_old_path = str(folder_old_path / (file_name + sub_type))
                    sub_new_path = str(folder_old_path / (file_name + ".chs" + sub_type))
                    if manager.config.subtitle_add_chs:
                        lower_sub_old_path = sub_old_path.lower()
                        has_lang_suffix = any(
                            lang in lower_sub_old_path for lang in (".zh.", ".zh-", ".chi.", ".zho.")
                        )
                        if ".chs" not in sub_old_path and not has_lang_suffix and not await aiofiles.os.path.exists(sub_new_path):
                            await move_file_async(sub_old_path, sub_new_path)
                            signal.show_log_text(
                                f" ✅ 字幕已重命名: {file_name + sub_type} → {file_name + '.chs' + sub_type}"
                            )
                    else:
                        sub_old_path_no_chs = sub_old_path.replace(".chs", "")
                        if ".chs" in sub_old_path and not await aiofiles.os.path.exists(sub_old_path_no_chs):
                            await move_file_async(sub_old_path, sub_old_path_no_chs)
                            signal.show_log_text(
                                f" ✅ 字幕已重命名: {file_name + sub_type} → {split_path(sub_old_path_no_chs)[1]}"
                            )

                    cnword_style = manager.config.cnword_style
                    if cnword_style and cnword_style not in sub_new_path:
                        folder_cnword = manager.config.folder_cnword
                        file_cnword = manager.config.file_cnword
                        folder_name = manager.config.folder_name
                        naming_file = manager.config.naming_file
                        naming_media = manager.config.naming_media
                        if (
                            folder_cnword
                            or file_cnword
                            or "cnword" in folder_name
                            or "cnword" in naming_file
                            or "cnword" in naming_media
                        ):
                            new_sub_movie_list.append(movie)

        signal.show_log_text(f" 🎉 字幕检查完成: 成功添加 {add_count} 个，仍无字幕 {no_sub_count - add_count} 个")
        # 重新刮削新添加字幕的影片
        list3 = _dedupe_existing_paths(new_sub_movie_list)
        if list3 and manager.config.subtitle_add_rescrape:
            signal.show_log_text(f"{ICON_NOTE} 开始对新添加字幕的视频重新刮削，按钮状态将在任务完成后恢复")
            rescrape_started = True
            start_new_scrape(FileMode.Default, movie_list=list3)
    except Exception:
        signal.show_traceback_log(traceback.format_exc())
    finally:
        if not rescrape_started:
            signal.reset_buttons_status.emit()
