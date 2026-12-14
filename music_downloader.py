"""网易云音乐下载器（适配 ffmpeg 写入元数据）

提供功能：
- 同步 / 异步下载（本地落盘 / 内存返回）
- 批量并发下载
- 进度查询
- 基于 ffmpeg 的元数据 + 封面写入（MP3/FLAC/M4A/MP4/OGG/Opus）

设计要点：
1. ffmpeg 路径懒加载：每次写入前重新检测，支持服务启动后中途安装
2. 显式 -f 指定输出格式 + 临时文件保留原扩展名在最后，双保险
3. MP4（杜比全景声 EAC3）单独分支，启用 +faststart
4. 扩展名优先使用 API 返回的 type 字段，URL/Content-Type 兜底
"""

from __future__ import annotations

import asyncio
import datetime
import json
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from enum import Enum
from io import BytesIO
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

import aiofiles
import aiohttp
import requests

from music_api import APIConstants, APIException, DEFAULT_COOKIE_FILE, NeteaseAPI, load_cookies


# ============ 类型定义 ============

class AudioFormat(Enum):
    """音频格式枚举"""
    MP3 = "mp3"
    FLAC = "flac"
    M4A = "m4a"
    MP4 = "mp4"
    UNKNOWN = "unknown"


class QualityLevel(Enum):
    """音质等级枚举"""
    STANDARD = "standard"
    EXHIGH = "exhigh"
    LOSSLESS = "lossless"
    HIRES = "hires"
    SKY = "sky"
    JYEFFECT = "jyeffect"
    JYMASTER = "jymaster"
    VIVID = "vivid"
    DOLBY = "dolby"


@dataclass
class MusicInfo:
    """音乐信息数据类"""
    id: int
    name: str
    artists: str
    album: str
    pic_url: str
    duration: int
    track_number: int
    download_url: str
    file_type: str
    file_size: int
    quality: str
    lyric: str = ""
    tlyric: str = ""
    album_artist: str = ""
    track_total: int = 0
    disc_number: int = 0
    disc_total: int = 0
    publish_date: str = ""
    publisher: str = ""
    composer: str = ""
    lyricist: str = ""
    subtitle: str = ""
    genre: str = ""


@dataclass
class DownloadResult:
    """下载结果数据类"""
    success: bool
    file_path: Optional[str] = None
    file_size: int = 0
    error_message: str = ""
    music_info: Optional[MusicInfo] = None
    skipped: bool = False


class DownloadException(Exception):
    """下载异常类"""
    pass


class FileSizeLimitExceeded(DownloadException):
    """文件大小超过配置上限异常"""
    pass


class InsufficientDiskSpaceError(DownloadException):
    """磁盘可用空间不足异常"""
    pass


# ============ 工具映射表 ============

# API 返回的 type -> 文件扩展名
API_TYPE_TO_EXT = {
    "mp3": ".mp3",
    "flac": ".flac",
    "m4a": ".m4a",
    "mp4": ".mp4",
    "ogg": ".ogg",
    "opus": ".opus",
}

# 文件扩展名 -> ffmpeg 输出 muxer 名称
EXT_TO_FFMPEG_FORMAT = {
    ".mp3": "mp3",
    ".flac": "flac",
    ".m4a": "mp4",
    ".mp4": "mp4",
    ".ogg": "ogg",
    ".opus": "opus",
}

# 支持元数据写入的扩展名
METADATA_FORMATS = {".mp3", ".flac", ".m4a", ".mp4", ".ogg", ".opus"}


# ============ 核心实现 ============

class MusicDownloader:
    """网易云音乐下载器

    用法:
        downloader = MusicDownloader(download_dir="data/music")
        result = downloader.download_music_file(music_id, quality="lossless")
    """

    def __init__(
        self,
        download_dir: str = "data/music",
        max_concurrent: int = 3,
        ffmpeg_path: Optional[str] = None,
        cookie_file: str = DEFAULT_COOKIE_FILE,
        max_file_size: int = 500 * 1024 * 1024,
    ):
        """
        Args:
            download_dir: 下载目录（按需懒创建）
            max_concurrent: 最大并发下载数
            ffmpeg_path: ffmpeg 可执行文件路径，为 None 时启动时检测一次
            cookie_file: Cookie 文件路径
            max_file_size: 单文件最大字节数上限（<= 0 表示不限制，默认 500MB）
        """
        self.download_dir = Path(download_dir)
        self.max_concurrent = max_concurrent
        self.cookie_file = cookie_file
        self.max_file_size = int(max_file_size or 0)

        self.api = NeteaseAPI()

        # ffmpeg 路径缓存：启动时检测一次，写入时还会再懒加载一次
        self.ffmpeg_path = ffmpeg_path or shutil.which("ffmpeg")
        if not self.ffmpeg_path:
            print("警告: 未检测到 ffmpeg，写入元数据功能将不可用")

    # ----------- 工具方法 -----------

    @staticmethod
    def _format_bytes_brief(size_bytes: int) -> str:
        """简要格式化字节数为人类可读文本"""
        if size_bytes >= 1024 * 1024 * 1024:
            return f"{size_bytes / (1024 * 1024 * 1024):.2f}GB"
        if size_bytes >= 1024 * 1024:
            return f"{size_bytes / (1024 * 1024):.0f}MB"
        if size_bytes >= 1024:
            return f"{size_bytes / 1024:.0f}KB"
        return f"{size_bytes}B"

    def _check_file_size_limit(self, size_bytes: int) -> None:
        """校验文件字节数是否超过配置上限"""
        if self.max_file_size > 0 and size_bytes > self.max_file_size:
            raise FileSizeLimitExceeded(
                f"文件大小超过上限（最大允许 {self._format_bytes_brief(self.max_file_size)}）"
            )

    def _check_disk_space(self, target_dir: Path, expected_size: int = 0) -> None:
        """校验目标目录所在分区的剩余空间

        - max_file_size > 0 时：要求剩余空间 >= 2 × max_file_size（兼顾 ffmpeg 临时副本与安全水位）
        - max_file_size == 0 时：退化为要求剩余空间 >= 2 × expected_size（已知文件大小时生效）
        """
        if self.max_file_size > 0:
            required_bytes = self.max_file_size * 2
        elif expected_size > 0:
            required_bytes = expected_size * 2
        else:
            return

        try:
            free_bytes = shutil.disk_usage(target_dir).free
        except OSError:
            return

        if free_bytes < required_bytes:
            raise InsufficientDiskSpaceError(
                f"磁盘可用空间不足（当前剩余 {self._format_bytes_brief(free_bytes)}，"
                f"至少需预留 {self._format_bytes_brief(required_bytes)}）"
            )

    @staticmethod
    def _parse_content_length(value: Optional[str]) -> int:
        if not value:
            return 0
        try:
            size = int(str(value).strip())
            return size if size > 0 else 0
        except (TypeError, ValueError):
            return 0

    def _sanitize_filename(self, filename: str) -> str:
        """清理文件名非法字符"""
        filename = re.sub(r'[<>:"/\\|?*]', '_', filename)
        filename = filename.strip(' .')
        if len(filename) > 200:
            filename = filename[:200]
        return filename or "unknown"

    def _determine_file_extension(
        self,
        url: str,
        content_type: str = "",
        api_type: str = "",
    ) -> str:
        """确定文件扩展名

        优先级: API 返回的 type > URL 后缀 > HTTP Content-Type > 默认 mp3
        """
        api_type = (api_type or "").lower()
        if api_type in API_TYPE_TO_EXT:
            return API_TYPE_TO_EXT[api_type]

        url_lower = url.lower()
        if ".flac" in url_lower:
            return ".flac"
        if ".mp3" in url_lower:
            return ".mp3"
        if ".m4a" in url_lower or ".mp4" in url_lower:
            return ".m4a"

        content_type = (content_type or "").lower()
        if "flac" in content_type:
            return ".flac"
        if "mpeg" in content_type or "mp3" in content_type:
            return ".mp3"
        if "mp4" in content_type or "m4a" in content_type:
            return ".m4a"

        return ".mp3"

    def _resolve_ffmpeg(self) -> Optional[str]:
        """懒加载解析 ffmpeg 路径

        每次写入前调用一次：若启动时未检测到，但中途已安装，下一次就能用。
        """
        if self.ffmpeg_path:
            return self.ffmpeg_path
        path = shutil.which("ffmpeg")
        if path:
            self.ffmpeg_path = path  # 回写缓存
        return path

    # ----------- 元数据解析工具 -----------

    @staticmethod
    def _parse_disc_number(cd_value: Any) -> int:
        """解析碟片号（如 '01' / '1' / 'CD2' -> int）"""
        if cd_value is None:
            return 0
        match = re.search(r"(\d+)", str(cd_value))
        if not match:
            return 0
        num = int(match.group(1))
        return num if num > 0 else 0

    @staticmethod
    def _format_publish_date(publish_time_ms: Any) -> str:
        """将网易云毫秒时间戳转为东八区 YYYY-MM-DD 日期字符串"""
        try:
            ts = int(publish_time_ms)
        except (TypeError, ValueError):
            return ""
        if ts <= 0:
            return ""
        try:
            tz_cn = datetime.timezone(datetime.timedelta(hours=8))
            dt = datetime.datetime.fromtimestamp(ts / 1000.0, tz=tz_cn)
            if 1900 <= dt.year <= 2100:
                return dt.strftime("%Y-%m-%d")
        except (OSError, OverflowError, ValueError):
            pass
        return ""

    @staticmethod
    def _normalize_lyric_lines(raw_lyric: str) -> List[str]:
        """规范化歌词文本，将网易云 JSON 元信息行转为标准 LRC 行"""
        if not raw_lyric:
            return []
        normalized: List[str] = []
        for raw_line in raw_lyric.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
            line = raw_line.strip()
            if not line:
                continue
            if line.startswith("{") and line.endswith("}"):
                try:
                    obj = json.loads(line)
                    parts = obj.get("c")
                    if isinstance(parts, list):
                        text = "".join(str(p.get("tx", "")) for p in parts if isinstance(p, dict)).strip()
                        if text:
                            t_ms = int(obj.get("t", 0) or 0)
                            if t_ms < 0:
                                t_ms = 0
                            mins = t_ms // 60000
                            secs = (t_ms % 60000) / 1000.0
                            normalized.append(f"[{mins:02d}:{secs:05.2f}]{text}")
                        continue
                except (json.JSONDecodeError, TypeError, ValueError):
                    pass
            normalized.append(line)
        return normalized

    @classmethod
    def _extract_credits_from_lyric(cls, raw_lyric: str) -> Tuple[str, str]:
        """从歌词头部提取作词/作曲信息，返回 (composer, lyricist)"""
        composer = ""
        lyricist = ""
        ts_prefix = re.compile(r"^(?:\[\d{1,3}:\d{2}(?:[.:]\d{1,3})?\]\s*)+")
        invalid_vals = {"无", "纯音乐", "暂无", "-", "—"}

        for line in cls._normalize_lyric_lines(raw_lyric)[:15]:
            clean = ts_prefix.sub("", line).strip()
            if not clean:
                continue
            if not composer:
                m = re.match(r"^(?:作曲|曲)\s*[:：]\s*(.+)$", clean)
                if m:
                    val = re.sub(r"\s*[/／、,，]\s*", "/", m.group(1).strip())
                    if val and val not in invalid_vals:
                        composer = val
            if not lyricist:
                m = re.match(r"^(?:作词|词)\s*[:：]\s*(.+)$", clean)
                if m:
                    val = re.sub(r"\s*[/／、,，]\s*", "/", m.group(1).strip())
                    if val and val not in invalid_vals:
                        lyricist = val
            if composer and lyricist:
                break
        return composer, lyricist

    @staticmethod
    def _parse_lrc_timestamp_ms(tag: str) -> Optional[int]:
        """将 [mm:ss.xx] 解析为毫秒整数（用于原文与翻译对齐）"""
        m = re.match(r"^\[(\d{1,3}):(\d{2})(?:[.:](\d{1,3}))?\]$", tag)
        if not m:
            return None
        mins = int(m.group(1))
        secs = int(m.group(2))
        frac = m.group(3) or "0"
        if len(frac) == 1:
            ms = int(frac) * 100
        elif len(frac) == 2:
            ms = int(frac) * 10
        else:
            ms = int(frac[:3])
        return mins * 60000 + secs * 1000 + ms

    @classmethod
    def _merge_lyrics(cls, lyric: str, tlyric: str) -> str:
        """清理并合并原文与翻译歌词为标准双语 LRC（同时间戳双行格式）"""
        lrc_lines = cls._normalize_lyric_lines(lyric)
        if not lrc_lines:
            return ""
        tlrc_lines = cls._normalize_lyric_lines(tlyric)
        if not tlrc_lines:
            return "\n".join(lrc_lines)

        tag_pattern = re.compile(r"(\[\d{1,3}:\d{2}(?:[.:]\d{1,3})?\])")
        trans_map: Dict[int, str] = {}
        for line in tlrc_lines:
            tags = tag_pattern.findall(line)
            if not tags:
                continue
            text = tag_pattern.sub("", line).strip()
            if not text:
                continue
            for tag in tags:
                ms = cls._parse_lrc_timestamp_ms(tag)
                if ms is not None and ms not in trans_map:
                    trans_map[ms] = text

        if not trans_map:
            return "\n".join(lrc_lines)

        merged: List[str] = []
        for line in lrc_lines:
            merged.append(line)
            tags = tag_pattern.findall(line)
            if not tags:
                continue
            orig_text = tag_pattern.sub("", line).strip()
            if not orig_text:
                continue
            # 仅对单时间戳行追加同时间戳翻译行，避免破坏多时间标签复用行
            if len(tags) == 1:
                ms = cls._parse_lrc_timestamp_ms(tags[0])
                if ms is not None and ms in trans_map:
                    trans_text = trans_map[ms]
                    if trans_text and trans_text != orig_text:
                        merged.append(f"{tags[0]}{trans_text}")
        return "\n".join(merged)

    @staticmethod
    def _extract_genre_from_wiki(wiki_result: Dict[str, Any]) -> str:
        """从网易云歌曲百科响应中提取曲风/流派信息"""
        if not isinstance(wiki_result, dict):
            return ""
        data = wiki_result.get("data") or {}
        blocks = data.get("blocks") or []
        genres: List[str] = []
        seen = set()

        def _add_genre(text: Any) -> None:
            if not isinstance(text, str):
                return
            val = text.strip()
            if val and val not in seen:
                seen.add(val)
                genres.append(val)

        for block in blocks:
            if not isinstance(block, dict):
                continue
            for creative in block.get("creatives") or []:
                if not isinstance(creative, dict):
                    continue
                ctype = (creative.get("creativeType") or "").strip()
                ui_el = creative.get("uiElement") or {}
                main_title = ((ui_el.get("mainTitle") or {}).get("title") or "").strip()

                if ctype == "songTag" or main_title in ("曲风", "风格", "流派", "Genre"):
                    for res in creative.get("resources") or []:
                        if isinstance(res, dict):
                            res_title = ((res.get("uiElement") or {}).get("mainTitle") or {}).get("title")
                            _add_genre(res_title)
                    for link in ui_el.get("textLinks") or []:
                        if isinstance(link, dict):
                            _add_genre(link.get("text"))
                    for text_item in ui_el.get("descriptions") or []:
                        if isinstance(text_item, dict):
                            _add_genre(text_item.get("description"))

        return "/".join(genres)

    # ----------- 信息获取 -----------

    def get_music_info(self, music_id: int, quality: str = "standard") -> MusicInfo:
        """获取音乐详细信息（同步）"""
        try:
            cookies = load_cookies(self.cookie_file)

            url_result = self.api.get_song_url(music_id, quality, cookies)
            if not url_result.get("data") or not url_result["data"]:
                raise DownloadException(f"无法获取音乐ID {music_id} 的播放链接")

            song_data = url_result["data"][0]
            download_url = song_data.get("url", "")
            if not download_url:
                raise DownloadException(f"音乐ID {music_id} 无可用的下载链接")

            detail_result = self.api.get_song_detail(music_id)
            if not detail_result.get("songs") or not detail_result["songs"]:
                raise DownloadException(f"无法获取音乐ID {music_id} 的详细信息")

            song_detail = detail_result["songs"][0]

            # 歌词获取（失败不阻断下载）
            lyric = ""
            tlyric = ""
            try:
                lyric_result = self.api.get_lyric(music_id, cookies)
                if lyric_result:
                    lyric = lyric_result.get("lrc", {}).get("lyric", "") or ""
                    tlyric = lyric_result.get("tlyric", {}).get("lyric", "") or ""
            except Exception as e:
                print(f"获取歌词失败，跳过歌词写入: {e}")

            artists = "/".join(a["name"] for a in song_detail.get("ar", []) if a.get("name"))
            album_obj = song_detail.get("al") or {}
            album_id = album_obj.get("id") or 0
            pic_url = album_obj.get("picUrl", "") or ""
            track_number = int(song_detail.get("no") or 0)
            disc_number = self._parse_disc_number(song_detail.get("cd"))

            # 歌曲副标题 / 别名 / 译名
            alia_list = [s.strip() for s in (song_detail.get("alia") or []) if isinstance(s, str) and s.strip()]
            tns_list = [s.strip() for s in (song_detail.get("tns") or []) if isinstance(s, str) and s.strip()]
            subtitle = " / ".join(alia_list or tns_list)

            # 专辑详情补充：专辑艺术家、发行日期、发行公司、总曲目数、总碟片数
            album_artist = ""
            track_total = 0
            disc_total = 0
            publish_date = self._format_publish_date(song_detail.get("publishTime"))
            publisher = ""

            if album_id:
                try:
                    album_detail = self.api.get_album_detail(album_id, cookies)
                    if album_detail:
                        album_artist = (album_detail.get("artists") or album_detail.get("artist") or "").strip()
                        publisher = (album_detail.get("company") or "").strip()
                        album_pub_date = self._format_publish_date(album_detail.get("publishTime"))
                        if album_pub_date:
                            publish_date = album_pub_date
                        if not pic_url and album_detail.get("coverImgUrl"):
                            pic_url = album_detail["coverImgUrl"]

                        album_songs = album_detail.get("songs") or []
                        if album_songs:
                            disc_nums = [self._parse_disc_number(s.get("cd")) for s in album_songs]
                            valid_discs = [d for d in disc_nums if d > 0]
                            if valid_discs:
                                disc_total = max(valid_discs)
                            if disc_number > 0 and valid_discs:
                                same_disc = [
                                    s for s, d in zip(album_songs, disc_nums) if d == disc_number
                                ]
                                track_total = len(same_disc)
                            else:
                                track_total = len(album_songs)
                        elif album_detail.get("size"):
                            track_total = int(album_detail["size"])
                except Exception as e:
                    print(f"获取专辑详情失败，使用基础元数据: {e}")

            if disc_number > 0 and disc_total < disc_number:
                disc_total = disc_number
            if track_total > 0 and track_number > track_total:
                track_total = track_number

            composer, lyricist = self._extract_credits_from_lyric(lyric)

            # 歌曲百科补充：曲风/流派（失败或无数据不影响下载）
            genre = ""
            try:
                wiki_result = self.api.get_song_wiki(music_id, cookies)
                genre = self._extract_genre_from_wiki(wiki_result)
            except Exception as e:
                print(f"获取歌曲百科失败，跳过曲风写入: {e}")

            return MusicInfo(
                id=music_id,
                name=song_detail.get("name", "未知歌曲"),
                artists=artists or "未知艺术家",
                album=album_obj.get("name", "未知专辑"),
                pic_url=pic_url,
                duration=song_detail.get("dt", 0) // 1000,
                track_number=track_number,
                download_url=download_url,
                file_type=song_data.get("type", "mp3").lower(),
                file_size=song_data.get("size", 0),
                quality=quality,
                lyric=lyric,
                tlyric=tlyric,
                album_artist=album_artist or artists or "未知艺术家",
                track_total=track_total,
                disc_number=disc_number,
                disc_total=disc_total,
                publish_date=publish_date,
                publisher=publisher,
                composer=composer,
                lyricist=lyricist,
                subtitle=subtitle,
                genre=genre,
            )

        except APIException as e:
            raise DownloadException(f"API调用失败: {e}")
        except Exception as e:
            raise DownloadException(f"获取音乐信息时发生错误: {e}")

    # ----------- 文件路径 -----------

    def build_filename(
        self,
        artists: Union[str, Sequence[str]],
        name: str,
        file_type: str = "",
        download_url: str = "",
    ) -> str:
        """按「歌手名 - 歌曲名.文件类型」规范生成安全文件名，多歌手以 & 分隔"""
        if isinstance(artists, str):
            artist_parts = [part.strip() for part in artists.split("/") if part.strip()]
        else:
            artist_parts = [str(part).strip() for part in (artists or []) if str(part).strip()]
        artist_clean = "&".join(artist_parts) or "未知艺术家"
        song_clean = (name or "").strip() or "未知歌曲"
        safe = self._sanitize_filename(f"{artist_clean} - {song_clean}")
        ext = self._determine_file_extension(download_url, api_type=file_type)
        return f"{safe}{ext}"

    def _build_file_path(
        self,
        music_info: MusicInfo,
        target_dir: Optional[Union[str, Path]] = None,
    ) -> Path:
        """根据 MusicInfo 生成下载文件路径"""
        base_dir = Path(target_dir) if target_dir is not None else self.download_dir
        base_dir.mkdir(parents=True, exist_ok=True)
        filename = self.build_filename(
            artists=music_info.artists,
            name=music_info.name,
            file_type=music_info.file_type,
            download_url=music_info.download_url,
        )
        return base_dir / filename

    # ----------- 下载（同步） -----------

    def download_music_file(
        self,
        music_id: int,
        quality: str = "standard",
        target_dir: Optional[Union[str, Path]] = None,
        overwrite: bool = True,
    ) -> DownloadResult:
        """同步下载音乐到本地（默认实时覆盖并原子落盘，保证与网易云一致）"""
        tmp_path: Optional[Path] = None
        try:
            music_info = self.get_music_info(music_id, quality)
            file_path = self._build_file_path(music_info, target_dir=target_dir)

            if not overwrite and file_path.exists():
                return DownloadResult(
                    success=True,
                    file_path=str(file_path),
                    file_size=file_path.stat().st_size,
                    music_info=music_info,
                    skipped=True,
                )

            # 预检接口声明的文件大小与目标分区剩余空间
            if music_info.file_size:
                self._check_file_size_limit(music_info.file_size)
            self._check_disk_space(file_path.parent, expected_size=music_info.file_size)

            # 先写入临时文件（保留原扩展名，便于 ffmpeg 正确识别格式）
            fd, tmp_name = tempfile.mkstemp(
                prefix=".dl_",
                suffix=file_path.suffix,
                dir=str(file_path.parent),
            )
            os.close(fd)
            tmp_path = Path(tmp_name)

            # 流式下载并实时校验写入字节数上限
            with requests.get(music_info.download_url, stream=True, timeout=30) as response:
                response.raise_for_status()
                content_length = self._parse_content_length(response.headers.get("Content-Length"))
                if content_length:
                    self._check_file_size_limit(content_length)
                    if self.max_file_size <= 0 and content_length > music_info.file_size:
                        self._check_disk_space(file_path.parent, expected_size=content_length)

                downloaded_bytes = 0
                with open(tmp_path, "wb") as f:
                    for chunk in response.iter_content(chunk_size=8192):
                        if chunk:
                            downloaded_bytes += len(chunk)
                            self._check_file_size_limit(downloaded_bytes)
                            f.write(chunk)

            # 写入元数据（失败不影响主流程）
            self._write_metadata_with_ffmpeg(tmp_path, music_info)

            # 原子落盘，避免中断残留半截文件
            os.replace(tmp_path, file_path)
            tmp_path = None

            return DownloadResult(
                success=True,
                file_path=str(file_path),
                file_size=file_path.stat().st_size,
                music_info=music_info,
            )

        except DownloadException:
            raise
        except requests.RequestException as e:
            return DownloadResult(success=False, error_message=f"下载请求失败: {e}")
        except Exception as e:
            return DownloadResult(success=False, error_message=f"下载过程中发生错误: {e}")
        finally:
            if tmp_path and tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

    # ----------- 下载（异步） -----------

    async def download_music_file_async(
        self,
        music_id: int,
        quality: str = "standard",
        target_dir: Optional[Union[str, Path]] = None,
        overwrite: bool = True,
    ) -> DownloadResult:
        """异步下载音乐到本地（默认实时覆盖并原子落盘）"""
        tmp_path: Optional[Path] = None
        try:
            music_info = self.get_music_info(music_id, quality)
            file_path = self._build_file_path(music_info, target_dir=target_dir)

            if not overwrite and file_path.exists():
                return DownloadResult(
                    success=True,
                    file_path=str(file_path),
                    file_size=file_path.stat().st_size,
                    music_info=music_info,
                    skipped=True,
                )

            if music_info.file_size:
                self._check_file_size_limit(music_info.file_size)
            self._check_disk_space(file_path.parent, expected_size=music_info.file_size)

            fd, tmp_name = tempfile.mkstemp(
                prefix=".dl_",
                suffix=file_path.suffix,
                dir=str(file_path.parent),
            )
            os.close(fd)
            tmp_path = Path(tmp_name)

            async with aiohttp.ClientSession() as session:
                async with session.get(music_info.download_url) as resp:
                    resp.raise_for_status()
                    content_length = self._parse_content_length(resp.headers.get("Content-Length"))
                    if content_length:
                        self._check_file_size_limit(content_length)
                        if self.max_file_size <= 0 and content_length > music_info.file_size:
                            self._check_disk_space(file_path.parent, expected_size=content_length)

                    downloaded_bytes = 0
                    async with aiofiles.open(tmp_path, "wb") as f:
                        async for chunk in resp.content.iter_chunked(8192):
                            downloaded_bytes += len(chunk)
                            self._check_file_size_limit(downloaded_bytes)
                            await f.write(chunk)

            self._write_metadata_with_ffmpeg(tmp_path, music_info)

            os.replace(tmp_path, file_path)
            tmp_path = None

            return DownloadResult(
                success=True,
                file_path=str(file_path),
                file_size=file_path.stat().st_size,
                music_info=music_info,
            )

        except DownloadException:
            raise
        except aiohttp.ClientError as e:
            return DownloadResult(success=False, error_message=f"异步下载请求失败: {e}")
        except Exception as e:
            return DownloadResult(success=False, error_message=f"异步下载过程中发生错误: {e}")
        finally:
            if tmp_path and tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

    # ----------- 下载到内存 -----------

    def download_music_to_memory(
        self,
        music_id: int,
        quality: str = "standard",
    ) -> Tuple[bool, BytesIO, MusicInfo]:
        """下载音乐到内存"""
        try:
            music_info = self.get_music_info(music_id, quality)
            if music_info.file_size:
                self._check_file_size_limit(music_info.file_size)

            buf = BytesIO()
            with requests.get(music_info.download_url, stream=True, timeout=30) as resp:
                resp.raise_for_status()
                content_length = self._parse_content_length(resp.headers.get("Content-Length"))
                if content_length:
                    self._check_file_size_limit(content_length)

                downloaded_bytes = 0
                for chunk in resp.iter_content(chunk_size=8192):
                    if chunk:
                        downloaded_bytes += len(chunk)
                        self._check_file_size_limit(downloaded_bytes)
                        buf.write(chunk)
            buf.seek(0)
            return True, buf, music_info

        except DownloadException:
            raise
        except requests.RequestException as e:
            raise DownloadException(f"下载到内存失败: {e}")
        except Exception as e:
            raise DownloadException(f"内存下载过程中发生错误: {e}")

    # ----------- 批量下载 -----------

    async def download_batch_async(
        self,
        music_ids: List[int],
        quality: str = "standard",
    ) -> List[DownloadResult]:
        """批量并发下载"""
        semaphore = asyncio.Semaphore(self.max_concurrent)

        async def _one(music_id: int) -> DownloadResult:
            async with semaphore:
                return await self.download_music_file_async(music_id, quality)

        tasks = [_one(mid) for mid in music_ids]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        processed: List[DownloadResult] = []
        for i, r in enumerate(results):
            if isinstance(r, Exception):
                processed.append(DownloadResult(
                    success=False,
                    error_message=f"下载音乐ID {music_ids[i]} 时发生异常: {r}",
                ))
            else:
                processed.append(r)
        return processed

    # ----------- 进度查询 -----------

    def get_download_progress(
        self,
        music_id: int,
        quality: str = "standard",
    ) -> Dict[str, Any]:
        """查询下载进度"""
        try:
            music_info = self.get_music_info(music_id, quality)
            file_path = self._build_file_path(music_info)

            if file_path.exists():
                current_size = file_path.stat().st_size
                progress = (
                    current_size / music_info.file_size * 100
                    if music_info.file_size > 0
                    else 0
                )
                return {
                    "music_id": music_id,
                    "filename": file_path.name,
                    "total_size": music_info.file_size,
                    "current_size": current_size,
                    "progress": min(progress, 100),
                    "completed": current_size >= music_info.file_size,
                }

            return {
                "music_id": music_id,
                "filename": file_path.name,
                "total_size": music_info.file_size,
                "current_size": 0,
                "progress": 0,
                "completed": False,
            }

        except Exception as e:
            return {
                "music_id": music_id,
                "error": str(e),
                "progress": 0,
                "completed": False,
            }

    # ============ ffmpeg 元数据写入（核心） ============

    def _write_metadata_with_ffmpeg(
        self,
        file_path: Path,
        music_info: MusicInfo,
    ) -> bool:
        """使用 ffmpeg 写入音频元数据

        处理: title/artist/album/track + 封面（如果是 mp3/flac/m4a/mp4）

        Returns:
            是否写入成功（失败不影响主流程）
        """
        ffmpeg_path = self._resolve_ffmpeg()
        if not ffmpeg_path:
            print("跳过元数据写入: ffmpeg 不可用")
            return False

        file_ext = file_path.suffix.lower()
        if file_ext not in METADATA_FORMATS:
            print(f"跳过元数据写入: 不支持的格式 {file_ext}")
            return False

        if not file_path.exists():
            print(f"跳过元数据写入: 文件不存在 {file_path}")
            return False

        # 临时输出文件：保留原扩展名在最后，便于 ffmpeg 识别 muxer
        # 例: 艾辰 - 错位时空.tagging.flac
        tmp_output = file_path.with_name(
            file_path.stem + ".tagging" + file_path.suffix
        )
        # 临时封面文件
        cover_tmp: Optional[str] = None
        cover_is_webp = False

        try:
            # 下载封面到与音频同级的临时目录（不依赖 downloads/ 是否存在）
            if music_info.pic_url:
                try:
                    file_path.parent.mkdir(parents=True, exist_ok=True)
                    pic_headers = {
                        "User-Agent": APIConstants.USER_AGENT,
                        "Referer": APIConstants.REFERER,
                    }
                    pic_resp = requests.get(music_info.pic_url, headers=pic_headers, timeout=15)
                    pic_resp.raise_for_status()
                    pic_bytes = pic_resp.content
                    if not pic_bytes:
                        raise ValueError("封面内容为空")

                    if pic_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
                        cover_suffix = ".png"
                    elif pic_bytes[:4] == b"RIFF" and pic_bytes[8:12] == b"WEBP":
                        cover_suffix = ".webp"
                        cover_is_webp = True
                    else:
                        cover_suffix = ".jpg"

                    fd, cover_tmp = tempfile.mkstemp(
                        prefix=".cover_",
                        suffix=cover_suffix,
                        dir=str(file_path.parent),
                    )
                    os.close(fd)
                    with open(cover_tmp, "wb") as cf:
                        cf.write(pic_bytes)
                except Exception as e:
                    print(f"封面下载失败，跳过封面写入: {e}")
                    cover_tmp = None
                    cover_is_webp = False

            # 构造 ffmpeg 命令
            # 顺序: global opts -> -i input1 -> -i input2 -> metadata -> mapping -> -f format -> output
            output_format = EXT_TO_FFMPEG_FORMAT.get(file_ext, "")
            cmd: List[str] = [
                ffmpeg_path, "-y", "-loglevel", "error",
                "-i", str(file_path),
            ]
            if cover_tmp:
                cmd += ["-i", cover_tmp]

            # 按目标音频容器格式构造准确的元数据参数
            cmd += self._build_metadata_args(file_ext, music_info)

            # 各格式的 mapping / 编码选项
            cmd += self._build_format_args(
                file_ext,
                has_cover=bool(cover_tmp),
                convert_cover_to_jpeg=cover_is_webp,
            )

            # -f 必须放在所有 -i 之后（作为 output option）才生效
            if output_format:
                cmd += ["-f", output_format]
            cmd.append(str(tmp_output))

            # 执行
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=120,
                encoding="utf-8",
                errors="ignore",
            )

            if result.returncode == 0 and tmp_output.exists():
                # 原子替换原文件
                shutil.move(str(tmp_output), str(file_path))
                return True

            print(
                f"ffmpeg 写入元数据失败: "
                f"{(result.stderr or result.stdout or '').strip()}"
            )
            return False

        except subprocess.TimeoutExpired:
            print("ffmpeg 执行超时")
            return False
        except FileNotFoundError:
            print(f"ffmpeg 可执行文件未找到: {ffmpeg_path}")
            return False
        except Exception as e:
            print(f"ffmpeg 写入元数据异常: {e}")
            return False
        finally:
            # 清理封面临时文件
            if cover_tmp and os.path.exists(cover_tmp):
                try:
                    os.unlink(cover_tmp)
                except OSError:
                    pass
            # 清理可能残留的临时输出
            if tmp_output.exists():
                try:
                    tmp_output.unlink()
                except OSError:
                    pass

    def _build_metadata_args(self, file_ext: str, music_info: MusicInfo) -> List[str]:
        """根据容器格式构造准确的 ffmpeg -metadata 参数"""
        meta: Dict[str, str] = {
            "title": music_info.name,
            "artist": music_info.artists,
            "album": music_info.album,
            "album_artist": music_info.album_artist or music_info.artists,
        }

        if music_info.publish_date:
            meta["date"] = music_info.publish_date
        if music_info.genre:
            meta["genre"] = music_info.genre
        if music_info.composer:
            meta["composer"] = music_info.composer

        merged_lyrics = self._merge_lyrics(music_info.lyric, music_info.tlyric)
        if merged_lyrics:
            meta["lyrics"] = merged_lyrics

        if file_ext in (".flac", ".ogg", ".opus"):
            # Vorbis Comment：track/tracktotal 与 disc/disctotal 分开存储
            if music_info.track_number > 0:
                meta["track"] = str(music_info.track_number)
            if music_info.track_total > 0:
                meta["tracktotal"] = str(music_info.track_total)
            if music_info.disc_number > 0:
                meta["disc"] = str(music_info.disc_number)
            if music_info.disc_total > 0:
                meta["disctotal"] = str(music_info.disc_total)
            if music_info.publisher:
                meta["publisher"] = music_info.publisher
            if music_info.lyricist:
                meta["lyricist"] = music_info.lyricist
            if music_info.subtitle:
                meta["subtitle"] = music_info.subtitle
        elif file_ext == ".mp3":
            # ID3v2.3：TRCK/TPOS 使用 n/total，TEXT/TIT3 对应作词与副标题
            if music_info.track_number > 0:
                meta["track"] = (
                    f"{music_info.track_number}/{music_info.track_total}"
                    if music_info.track_total > 0
                    else str(music_info.track_number)
                )
            if music_info.disc_number > 0:
                meta["disc"] = (
                    f"{music_info.disc_number}/{music_info.disc_total}"
                    if music_info.disc_total > 0
                    else str(music_info.disc_number)
                )
            if music_info.publisher:
                meta["publisher"] = music_info.publisher
            if music_info.lyricist:
                meta["TEXT"] = music_info.lyricist
            if music_info.subtitle:
                meta["TIT3"] = music_info.subtitle
        else:
            # MP4 / M4A：trkn/disk 使用 n/total
            if music_info.track_number > 0:
                meta["track"] = (
                    f"{music_info.track_number}/{music_info.track_total}"
                    if music_info.track_total > 0
                    else str(music_info.track_number)
                )
            if music_info.disc_number > 0:
                meta["disc"] = (
                    f"{music_info.disc_number}/{music_info.disc_total}"
                    if music_info.disc_total > 0
                    else str(music_info.disc_number)
                )

        args: List[str] = []
        for k, v in meta.items():
            if v:
                args += ["-metadata", f"{k}={v}"]

        # 不注入默认 comment，保留网易云源文件自带的 comment（若源无注释则自然留空）
        return args

    def _build_format_args(
        self,
        file_ext: str,
        has_cover: bool,
        convert_cover_to_jpeg: bool = False,
    ) -> List[str]:
        """根据文件格式构造 mapping / 编码参数"""
        video_codec_args = ["-c:v", "mjpeg", "-q:v", "2"] if convert_cover_to_jpeg else ["-c:v", "copy"]

        if file_ext == ".mp3":
            # MP3: 封面通过 ID3v2 APIC 帧写入
            if has_cover:
                return [
                    "-map", "0:a", "-map", "1:v",
                    "-c:a", "copy", *video_codec_args,
                    "-id3v2_version", "3",
                    "-metadata:s:v", "title=Album cover",
                    "-metadata:s:v", "comment=Cover (front)",
                ]
            return ["-map", "0:a", "-c:a", "copy", "-id3v2_version", "3"]

        if file_ext == ".flac":
            # FLAC: 只映射音频流 + 新封面流，避免与源文件自带封面流冲突，并标记为正面封面
            if has_cover:
                return [
                    "-map", "0:a", "-map", "1:v",
                    "-c:a", "copy", *video_codec_args,
                    "-disposition:v:0", "attached_pic",
                    "-metadata:s:v", "title=Album cover",
                    "-metadata:s:v", "comment=Cover (front)",
                ]
            return ["-map", "0:a", "-c:a", "copy"]

        if file_ext == ".m4a":
            # M4A: AAC 音频 + mp4 容器
            if has_cover:
                return [
                    "-map", "0:a", "-map", "1:v",
                    "-c:a", "copy", *video_codec_args,
                    "-disposition:v:0", "attached_pic",
                    "-metadata:s:v", "title=Album cover",
                    "-metadata:s:v", "comment=Cover (front)",
                    "-movflags", "+faststart",
                ]
            return ["-map", "0:a", "-c:a", "copy", "-movflags", "+faststart"]

        if file_ext == ".mp4":
            # MP4 (杜比全景声 EAC3 / 其它 mp4 容器音频)
            if has_cover:
                return [
                    "-map", "0:a", "-map", "1:v",
                    "-c:a", "copy", *video_codec_args,
                    "-disposition:v:0", "attached_pic",
                    "-metadata:s:v", "title=Album cover",
                    "-metadata:s:v", "comment=Cover (front)",
                    "-movflags", "+faststart",
                ]
            return ["-map", "0:a", "-c:a", "copy", "-movflags", "+faststart"]

        if file_ext in (".ogg", ".opus"):
            if has_cover:
                return [
                    "-map", "0:a", "-map", "1:v",
                    "-c:a", "copy", *video_codec_args,
                ]
            return ["-map", "0:a", "-c:a", "copy"]

        # 默认
        if has_cover:
            return ["-map", "0:a", "-map", "1:v", "-c:a", "copy", *video_codec_args]
        return ["-map", "0:a", "-c:a", "copy"]


# ============ CLI 入口 ============

if __name__ == "__main__":
    import sys
    from dataclasses import asdict

    downloader = MusicDownloader()

    # 无参数：打印模块信息
    if len(sys.argv) < 2:
        print("网易云音乐下载器")
        print(f"ffmpeg 路径: {downloader.ffmpeg_path or '未找到'}")
        print("支持的音质: standard / exhigh / lossless / hires / sky / jyeffect / jymaster / vivid / dolby")
        print("支持的功能: 同步/异步/批量下载、内存下载、进度查询、ffmpeg 元数据写入")
        print()
        print("用法:")
        print("  python music_downloader.py <music_id> [quality]            # 仅打印信息")
        print("  python music_downloader.py <music_id> [quality] --download # 打印并下载")
        print()
        print("示例:")
        print("  python music_downloader.py 123456")
        print("  python music_downloader.py 123456 lossless")
        print("  python music_downloader.py 123456 hires --download")
        sys.exit(0)

    # 解析参数
    try:
        music_id = int(sys.argv[1])
    except ValueError:
        print(f"错误: music_id 必须是整数，收到: {sys.argv[1]!r}")
        sys.exit(1)

    quality = sys.argv[2] if len(sys.argv) > 2 and not sys.argv[2].startswith("--") else "hires"
    do_download = "--download" in sys.argv

    # 打印音乐信息
    try:
        info = downloader.get_music_info(music_id, quality)
    except DownloadException as e:
        print(f"获取音乐信息失败: {e}")
        sys.exit(1)

    print()
    print("=" * 70)
    print(f"音乐信息  (ID={info.id}, quality={info.quality})")
    print("=" * 70)

    info_dict = asdict(info)
    for key, value in info_dict.items():
        # 歌词太长，只显示行数
        if key in ("lyric", "tlyric"):
            lines = [ln for ln in (value or "").splitlines() if ln.strip()]
            preview = " | ".join(lines[:2])[:80] if lines else "(空)"
            print(f"  {key:<14}: {len(lines)} 行  预览: {preview}{'...' if len(lines) > 2 else ''}")
            continue
        # URL 类字段：完整展示（如果终端窄可换行）
        if key in ("download_url", "pic_url"):
            print(f"  {key:<14}: {value}")
            continue
        print(f"  {key:<14}: {value}")

    print("=" * 70)

    # 可选：触发下载
    if do_download:
        print()
        print("开始下载...")
        result = downloader.download_music_file(music_id, quality)
        if result.success:
            print(f"下载完成: {result.file_path}  ({result.file_size} 字节)")
        else:
            print(f"下载失败: {result.error_message}")
            sys.exit(1)
