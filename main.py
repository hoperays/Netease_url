"""网易云音乐API服务主程序

提供网易云音乐相关API服务，包括：
- 歌曲信息获取
- 音乐搜索
- 歌单和专辑详情
- 音乐下载
- 健康检查
"""

import datetime
import logging
import os
import re
import shutil
import sys
import tempfile
import time
import traceback
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Any, List, Optional, Set, Tuple
from urllib.parse import quote
from flask import Flask, request, render_template, Response

try:
    from music_api import (
        NeteaseAPI, QRLoginManager, APIException,
        url_v1, name_v1, lyric_v1, search_music,
        playlist_detail, album_detail,
        DEFAULT_COOKIE_FILE, load_cookies, format_cookie_string,
        save_cookies, clear_cookies,
    )
    from music_downloader import (
        MusicDownloader, DownloadException,
        FileSizeLimitExceeded, InsufficientDiskSpaceError,
    )
except ImportError as e:
    print(f"导入模块失败: {e}")
    print("请确保所有依赖模块存在且可用")
    sys.exit(1)


ENV_FILE = Path(__file__).resolve().parent / '.env'
VALID_QUALITIES = (
    'standard', 'exhigh', 'lossless', 'hires',
    'sky', 'jyeffect', 'jymaster', 'vivid', 'dolby',
)


def _load_dotenv_file(path: Path = ENV_FILE) -> Dict[str, str]:
    """轻量解析 .env 文件（不污染 os.environ，便于热重载时读取最新 .env）"""
    values: Dict[str, str] = {}
    if not path.is_file():
        return values
    try:
        for raw_line in path.read_text(encoding='utf-8').splitlines():
            line = raw_line.strip()
            if not line or line.startswith('#'):
                continue
            if line.startswith('export '):
                line = line[7:].strip()
            if '=' not in line:
                continue
            key, val = line.split('=', 1)
            key = key.strip()
            val = val.strip()
            if not key:
                continue
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
                val = val[1:-1]
            else:
                # 去除未加引号的行内注释（例如 PORT=8080 # comment）
                if ' #' in val:
                    val = val.split(' #', 1)[0].strip()
            values[key] = val
    except OSError:
        pass
    return values


def _parse_bool(val: Optional[str], default: bool) -> bool:
    if val is None or val == '':
        return default
    lowered = val.strip().lower()
    if lowered in ('1', 'true', 'yes', 'on'):
        return True
    if lowered in ('0', 'false', 'no', 'off'):
        return False
    return default


def _parse_int(val: Optional[str], default: int) -> int:
    if val is None or val == '':
        return default
    try:
        return int(val.strip())
    except ValueError:
        return default


@dataclass
class APIConfig:
    """API配置类（优先读取系统环境变量，其次读取项目根目录 .env）"""
    host: str = '0.0.0.0'
    port: int = 8080
    hot_reload: bool = True
    debug: bool = False
    default_quality: str = 'hires'
    cookie_file: str = DEFAULT_COOKIE_FILE
    backup_cookie: bool = False
    downloads_dir: str = 'data/music'
    remote_max_dir_depth: int = 5
    max_file_size: int = 500 * 1024 * 1024  # 500MB
    request_timeout: int = 30
    log_level: str = 'INFO'
    cors_origins: str = '*'

    @classmethod
    def from_env(cls, env_path: Path = ENV_FILE) -> 'APIConfig':
        dotenv_values = _load_dotenv_file(env_path)

        def get_val(key: str, default: str = '') -> str:
            env_v = os.environ.get(key)
            if env_v is not None and env_v != '':
                return env_v
            return dotenv_values.get(key, default)

        default_quality = get_val('DEFAULT_QUALITY', 'hires').strip().lower()
        if default_quality not in VALID_QUALITIES:
            default_quality = 'hires'

        log_level = get_val('LOG_LEVEL', 'INFO').strip().upper()
        if not hasattr(logging, log_level):
            log_level = 'INFO'

        remote_max_dir_depth = _parse_int(get_val('REMOTE_MAX_DIR_DEPTH', '5'), 5)
        if remote_max_dir_depth < 0:
            remote_max_dir_depth = 5

        max_file_size_mb = _parse_int(get_val('MAX_FILE_SIZE_MB', '500'), 500)
        if max_file_size_mb < 0:
            max_file_size_mb = 500

        return cls(
            host=get_val('HOST', '0.0.0.0').strip() or '0.0.0.0',
            port=_parse_int(get_val('PORT', '8080'), 8080),
            hot_reload=_parse_bool(get_val('HOT_RELOAD', 'true'), True),
            debug=_parse_bool(get_val('DEBUG', 'false'), False),
            default_quality=default_quality,
            cookie_file=get_val('COOKIE_FILE', DEFAULT_COOKIE_FILE).strip() or DEFAULT_COOKIE_FILE,
            backup_cookie=_parse_bool(get_val('BACKUP_COOKIE', 'false'), False),
            downloads_dir=get_val('DOWNLOADS_DIR', 'data/music').strip() or 'data/music',
            remote_max_dir_depth=remote_max_dir_depth,
            max_file_size=max_file_size_mb * 1024 * 1024,
            log_level=log_level,
            cors_origins=get_val('CORS_ORIGINS', '*').strip() or '*',
        )


class APIResponse:
    """API响应工具类"""

    @staticmethod
    def success(data: Any = None, message: str = 'success', status_code: int = 200) -> Tuple[Dict[str, Any], int]:
        """成功响应"""
        response = {
            'status': status_code,
            'success': True,
            'message': message
        }
        if data is not None:
            response['data'] = data
        return response, status_code

    @staticmethod
    def error(message: str, status_code: int = 400, error_code: str = None) -> Tuple[Dict[str, Any], int]:
        """错误响应"""
        response = {
            'status': status_code,
            'success': False,
            'message': message
        }
        if error_code:
            response['error_code'] = error_code
        return response, status_code


class MusicAPIService:
    """音乐API服务类"""

    def __init__(self, config: APIConfig):
        self.config = config
        self.logger = self._setup_logger()
        self.netease_api = NeteaseAPI()
        self.qr_manager = QRLoginManager()
        self.cookie_file = config.cookie_file
        self.downloads_path = Path(config.downloads_dir)
        self.downloader = MusicDownloader(
            download_dir=config.downloads_dir,
            cookie_file=config.cookie_file,
            max_file_size=config.max_file_size,
        )

        self.logger.info(
            f"音乐API服务初始化完成（默认音质: {config.default_quality}, "
            f"热重载: {'开启' if config.hot_reload else '关闭'}）"
        )

    def _setup_logger(self) -> logging.Logger:
        """设置日志记录器（仅输出到控制台）"""
        logger = logging.getLogger('music_api')
        logger.setLevel(getattr(logging, self.config.log_level.upper()))

        if not logger.handlers:
            console_handler = logging.StreamHandler()
            console_formatter = logging.Formatter(
                '%(asctime)s - %(name)s - %(levelname)s - %(message)s'
            )
            console_handler.setFormatter(console_formatter)
            logger.addHandler(console_handler)

        return logger

    def _get_cookies(self) -> Dict[str, str]:
        """直接从 cookie.txt 读取并解析为 dict"""
        try:
            cookies = load_cookies(self.cookie_file)
            if not cookies:
                self.logger.warning("cookie.txt 为空或不存在，部分接口（VIP 音质）将不可用")
            return cookies
        except Exception as e:
            self.logger.error(f"读取 cookie.txt 异常: {e}")
            return {}

    def get_login_status(self) -> Dict[str, Any]:
        """获取当前本地 cookie.txt 的登录状态信息（不暴露敏感值）"""
        cookie_path = Path(self.cookie_file)
        cookies = load_cookies(self.cookie_file)
        important_keys = ('MUSIC_U', '__csrf', 'NMTID')
        present_keys = [k for k in important_keys if k in cookies]
        last_modified = None
        if cookie_path.exists():
            try:
                mtime = cookie_path.stat().st_mtime
                last_modified = datetime.datetime.fromtimestamp(mtime).strftime('%Y-%m-%d %H:%M:%S')
            except OSError:
                pass
        return {
            'logged_in': 'MUSIC_U' in cookies,
            'has_cookie': bool(cookies),
            'cookie_count': len(cookies),
            'important_cookies': present_keys,
            'last_modified': last_modified,
        }

    def _extract_music_id(self, id_or_url: str) -> str:
        """提取音乐ID"""
        try:
            # 处理短链接
            if '163cn.tv' in id_or_url:
                import requests
                response = requests.get(id_or_url, allow_redirects=False, timeout=10)
                id_or_url = response.headers.get('Location', id_or_url)

            # 处理网易云链接
            if 'music.163.com' in id_or_url:
                index = id_or_url.find('id=') + 3
                if index > 2:
                    return id_or_url[index:].split('&')[0]

            # 直接返回ID
            return str(id_or_url).strip()

        except Exception as e:
            self.logger.error(f"提取音乐ID失败: {e}")
            return str(id_or_url).strip()

    def _format_file_size(self, size_bytes: int) -> str:
        """格式化文件大小"""
        if size_bytes == 0:
            return "0B"

        units = ["B", "KB", "MB", "GB", "TB"]
        size = float(size_bytes)
        unit_index = 0

        while size >= 1024.0 and unit_index < len(units) - 1:
            size /= 1024.0
            unit_index += 1

        return f"{size:.2f}{units[unit_index]}"

    def _get_quality_display_name(self, quality: str) -> str:
        """获取音质显示名称"""
        quality_names = {
            'standard': "标准音质",
            'exhigh': "极高音质",
            'lossless': "无损音质",
            'hires': "Hi-Res音质",
            'sky': "沉浸环绕声",
            'jyeffect': "高清环绕声",
            'jymaster': "超清母带",
            'vivid': "臻音全景声",
            'dolby': "杜比全景声"
        }
        return quality_names.get(quality, f"未知音质({quality})")

    def _validate_request_params(self, required_params: Dict[str, Any]) -> Optional[Tuple[Dict[str, Any], int]]:
        """验证请求参数"""
        for param_name, param_value in required_params.items():
            if not param_value:
                return APIResponse.error(f"参数 '{param_name}' 不能为空", 400)
        return None

    def _safe_get_request_data(self) -> Dict[str, Any]:
        """安全获取请求数据"""
        try:
            if request.method == 'GET':
                return dict(request.args)
            else:
                # 优先使用JSON数据，然后是表单数据
                json_data = request.get_json(silent=True) or {}
                form_data = dict(request.form)
                # 合并数据，JSON优先
                return {**form_data, **json_data}
        except Exception as e:
            self.logger.error(f"获取请求数据失败: {e}")
            return {}

    INVALID_DIR_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
    DEFAULT_REMOTE_SEARCH_LIMIT = 100
    MAX_REMOTE_SEARCH_LIMIT = 200
    MAX_REMOTE_SEARCH_SCAN_DIRS = 10000

    def _ensure_downloads_root(self) -> Path:
        """确保远端下载根目录存在并返回规范化绝对路径"""
        self.downloads_path.mkdir(parents=True, exist_ok=True)
        return self.downloads_path.resolve()

    @staticmethod
    def _sanitize_display_path(raw_path: Optional[str], fallback: str) -> str:
        """将配置路径转为对外展示的相对路径（绝对路径或含 .. 仅保留最后一级名称）"""
        cleaned = str(raw_path or '').strip().replace('\\', '/').rstrip('/')
        if not cleaned:
            return fallback
        if (
            Path(cleaned).is_absolute()
            or cleaned.startswith('/')
            or cleaned.startswith('~')
            or ':' in cleaned
            or '..' in cleaned.split('/')
        ):
            name = Path(cleaned).name
            return fallback if name in ('', '.', '..') else name
        while cleaned.startswith('./'):
            cleaned = cleaned[2:]
        return fallback if cleaned in ('', '.') else cleaned

    def _remote_root_display(self) -> str:
        """对外展示的远端根目录相对路径"""
        return self._sanitize_display_path(self.config.downloads_dir, 'music')

    def _cookie_file_display(self) -> str:
        """对外展示的 Cookie 文件相对路径"""
        return self._sanitize_display_path(self.config.cookie_file, 'cookie.txt')

    def _format_remote_display(self, rel_path: str = '') -> str:
        """拼接用于展示的远端相对路径"""
        root_display = self._remote_root_display()
        return f"{root_display}/{rel_path}" if rel_path else root_display

    def validate_folder_name(self, name: Optional[str]) -> str:
        """校验单个目录名称是否合法"""
        cleaned = str(name or '').strip()
        if not cleaned:
            raise ValueError("目录名称不能为空")
        if cleaned in ('.', '..') or cleaned.startswith('.'):
            raise ValueError("目录名称不能为 '.'、'..' 或以点号开头")
        if cleaned.endswith('.'):
            raise ValueError("目录名称不能以点号结尾")
        if self.INVALID_DIR_CHARS_RE.search(cleaned):
            raise ValueError('目录名称不能包含非法字符（/ \\ : * ? " < > |）')
        if len(cleaned) > 100:
            raise ValueError("目录名称过长（最多 100 个字符）")
        return cleaned

    def resolve_remote_dir(self, relative_path: Optional[str] = '') -> Tuple[Path, str]:
        """将相对路径解析到远端下载根目录内，严防路径穿越"""
        root_dir = self._ensure_downloads_root()
        raw = str(relative_path or '').strip().replace('\\', '/')
        if raw in ('', '.', '/'):
            return root_dir, ''

        if raw.startswith('/') or raw.startswith('~') or ':' in raw:
            raise ValueError("目录路径必须为远端根目录内的相对路径")

        raw = raw.rstrip('/')
        segments: List[str] = []
        for seg in raw.split('/'):
            if not seg:
                raise ValueError("目录路径格式无效")
            segments.append(self.validate_folder_name(seg))

        if len(segments) > self.config.remote_max_dir_depth:
            raise ValueError(f"目录嵌套深度不能超过 {self.config.remote_max_dir_depth} 层")

        candidate = root_dir.joinpath(*segments)
        resolved = candidate.resolve()
        if not resolved.is_relative_to(root_dir):
            raise ValueError("非法目录路径，禁止访问远端根目录以外的路径")

        return resolved, '/'.join(segments)

    def _count_dir_children(self, dir_path: Path, root_dir: Path) -> Tuple[int, int]:
        """统计目录下可见子目录与文件数量（忽略隐藏项与越界软链接）"""
        dir_count = 0
        file_count = 0
        try:
            with os.scandir(dir_path) as it:
                for child in it:
                    if child.name.startswith('.'):
                        continue
                    try:
                        if child.is_symlink():
                            if not Path(child.path).resolve().is_relative_to(root_dir):
                                continue
                        if child.is_dir():
                            dir_count += 1
                        elif child.is_file():
                            file_count += 1
                    except OSError:
                        continue
        except OSError:
            pass
        return dir_count, file_count

    def list_remote_dir(self, relative_path: Optional[str] = '') -> Dict[str, Any]:
        """浏览远端指定目录的子目录与文件列表"""
        root_dir = self._ensure_downloads_root()
        target_dir, clean_rel = self.resolve_remote_dir(relative_path)
        if not target_dir.exists() or not target_dir.is_dir():
            raise FileNotFoundError("指定的远端目录不存在")

        directories: List[Dict[str, Any]] = []
        files: List[Dict[str, Any]] = []

        for entry in target_dir.iterdir():
            if entry.name.startswith('.'):
                continue
            try:
                resolved_entry = entry.resolve()
                if not resolved_entry.is_relative_to(root_dir):
                    continue
                if entry.is_dir():
                    child_dir_count, child_file_count = self._count_dir_children(resolved_entry, root_dir)
                    rel = f"{clean_rel}/{entry.name}" if clean_rel else entry.name
                    directories.append({
                        'name': entry.name,
                        'path': rel,
                        'dir_count': child_dir_count,
                        'file_count': child_file_count,
                    })
                elif entry.is_file():
                    size = entry.stat().st_size
                    files.append({
                        'name': entry.name,
                        'size': size,
                        'size_formatted': self._format_file_size(size),
                    })
            except OSError:
                continue

        directories.sort(key=lambda item: item['name'].lower())
        files.sort(key=lambda item: item['name'].lower())

        root_display = self._remote_root_display()
        breadcrumbs: List[Dict[str, str]] = [{'name': root_display, 'path': ''}]
        if clean_rel:
            acc: List[str] = []
            for seg in clean_rel.split('/'):
                acc.append(seg)
                breadcrumbs.append({'name': seg, 'path': '/'.join(acc)})

        parent_path: Optional[str] = None
        current_depth = 0
        if clean_rel:
            parts = clean_rel.split('/')
            current_depth = len(parts)
            parent_path = '/'.join(parts[:-1])

        return {
            'root_display': root_display,
            'current_path': clean_rel,
            'display_path': self._format_remote_display(clean_rel),
            'parent_path': parent_path,
            'breadcrumbs': breadcrumbs,
            'directories': directories,
            'files': files,
            'dir_count': len(directories),
            'file_count': len(files),
            'current_depth': current_depth,
            'max_depth': self.config.remote_max_dir_depth,
            'can_create_dir': current_depth < self.config.remote_max_dir_depth,
        }

    def search_remote_dirs(
        self,
        query: Optional[str],
        limit: Optional[int] = None,
    ) -> Dict[str, Any]:
        """从远端根目录递归查找子目录"""
        cleaned_query = str(query or '').strip()
        if not cleaned_query:
            raise ValueError("请输入查找关键词")
        if len(cleaned_query) > 100:
            raise ValueError("查找关键词过长（最多 100 个字符）")

        normalized_query = cleaned_query.replace('\\', '/').lower()
        tokens = normalized_query.split()
        effective_limit = (
            min(limit, self.MAX_REMOTE_SEARCH_LIMIT)
            if limit and limit > 0
            else self.DEFAULT_REMOTE_SEARCH_LIMIT
        )

        root_dir = self._ensure_downloads_root()
        max_depth = self.config.remote_max_dir_depth

        # BFS 遍历子目录，防越界软链接与循环软链接，严格限制深度与扫描上限
        visited_real_paths: Set[Path] = {root_dir}
        queue: deque = deque([(root_dir, '', 0)])
        matches: List[Tuple[Tuple[int, int, str], Dict[str, Any], Path]] = []
        scanned_dirs = 0
        scan_limit_reached = False

        while queue and not scan_limit_reached:
            cur_dir, cur_rel, cur_depth = queue.popleft()
            if cur_depth >= max_depth:
                continue

            try:
                with os.scandir(cur_dir) as it:
                    for entry in it:
                        if entry.name.startswith('.'):
                            continue
                        try:
                            is_sym = entry.is_symlink()
                            if not entry.is_dir(follow_symlinks=True):
                                continue
                            resolved_entry = Path(entry.path).resolve() if is_sym else (cur_dir / entry.name)
                            if is_sym and not resolved_entry.is_relative_to(root_dir):
                                continue
                        except OSError:
                            continue

                        if resolved_entry in visited_real_paths:
                            continue
                        visited_real_paths.add(resolved_entry)

                        scanned_dirs += 1
                        if scanned_dirs > self.MAX_REMOTE_SEARCH_SCAN_DIRS:
                            scan_limit_reached = True
                            break

                        next_depth = cur_depth + 1
                        next_rel = f"{cur_rel}/{entry.name}" if cur_rel else entry.name
                        name_lower = entry.name.lower()
                        rel_lower = next_rel.lower()

                        if all(tok in rel_lower for tok in tokens):
                            if name_lower == normalized_query:
                                rank = 0
                            elif name_lower.startswith(normalized_query):
                                rank = 1
                            elif normalized_query in name_lower:
                                rank = 2
                            elif all(tok in name_lower for tok in tokens):
                                rank = 3
                            else:
                                rank = 4

                            matches.append((
                                (rank, next_depth, rel_lower),
                                {
                                    'name': entry.name,
                                    'path': next_rel,
                                    'display_path': self._format_remote_display(next_rel),
                                },
                                resolved_entry,
                            ))

                        if next_depth < max_depth:
                            queue.append((resolved_entry, next_rel, next_depth))
            except OSError:
                continue

        matches.sort(key=lambda item: item[0])
        total_matched = len(matches)
        directories: List[Dict[str, Any]] = []
        for _, item_data, resolved_entry in matches[:effective_limit]:
            child_dir_count, child_file_count = self._count_dir_children(resolved_entry, root_dir)
            item_data['dir_count'] = child_dir_count
            item_data['file_count'] = child_file_count
            directories.append(item_data)

        return {
            'root_display': self._remote_root_display(),
            'query': cleaned_query,
            'directories': directories,
            'matched_count': len(directories),
            'total_matched': total_matched,
            'truncated': total_matched > len(directories) or scan_limit_reached,
            'max_depth': max_depth,
        }

    def create_remote_dir(self, parent_path: Optional[str], name: Optional[str]) -> Dict[str, Any]:
        """在指定远端父目录下新建子目录"""
        root_dir = self._ensure_downloads_root()
        parent_dir, clean_parent = self.resolve_remote_dir(parent_path)
        if not parent_dir.exists() or not parent_dir.is_dir():
            raise FileNotFoundError("指定的父目录不存在")

        parent_depth = len(clean_parent.split('/')) if clean_parent else 0
        if parent_depth + 1 > self.config.remote_max_dir_depth:
            raise ValueError(f"目录嵌套深度不能超过 {self.config.remote_max_dir_depth} 层")

        folder_name = self.validate_folder_name(name)
        raw_new_dir = parent_dir / folder_name
        new_dir = raw_new_dir.resolve()
        if not new_dir.is_relative_to(root_dir):
            raise ValueError("非法目录路径，禁止在远端根目录外创建目录")

        if raw_new_dir.is_symlink() or new_dir.exists():
            if new_dir.is_dir():
                raise FileExistsError(f"目录 '{folder_name}' 已存在")
            raise FileExistsError(f"已存在同名文件 '{folder_name}'，无法创建目录")

        new_dir.mkdir(parents=False, exist_ok=False)
        new_rel = f"{clean_parent}/{folder_name}" if clean_parent else folder_name
        return {
            'name': folder_name,
            'path': new_rel,
            'parent_path': clean_parent,
            'display_path': self._format_remote_display(new_rel),
        }


# 创建Flask应用和服务实例
config = APIConfig.from_env()
app = Flask(__name__)
if config.hot_reload or config.debug:
    app.config['TEMPLATES_AUTO_RELOAD'] = True
    app.jinja_env.auto_reload = True
api_service = MusicAPIService(config)


@app.before_request
def before_request():
    """请求前处理"""
    # 记录请求信息
    api_service.logger.info(
        f"{request.method} {request.path} - IP: {request.remote_addr} - "
        f"User-Agent: {request.headers.get('User-Agent', 'Unknown')}"
    )


@app.after_request
def after_request(response: Response) -> Response:
    """请求后处理 - 设置CORS头"""
    response.headers.add('Access-Control-Allow-Origin', config.cors_origins)
    response.headers.add('Access-Control-Allow-Headers', 'Content-Type,Authorization')
    response.headers.add('Access-Control-Allow-Methods', 'GET,POST,OPTIONS')
    response.headers.add('Access-Control-Max-Age', '3600')

    # 记录响应信息
    api_service.logger.info(f"响应状态: {response.status_code}")
    return response


@app.errorhandler(400)
def handle_bad_request(e):
    """处理400错误"""
    return APIResponse.error("请求参数错误", 400)


@app.errorhandler(404)
def handle_not_found(e):
    """处理404错误"""
    return APIResponse.error("请求的资源不存在", 404)


@app.errorhandler(500)
def handle_internal_error(e):
    """处理500错误"""
    api_service.logger.error(f"服务器内部错误: {e}")
    return APIResponse.error("服务器内部错误", 500)


@app.route('/')
def index() -> str:
    """首页路由"""
    return render_template(
        'index.html',
        default_quality=config.default_quality,
        downloads_dir=api_service._remote_root_display(),
    )


@app.route('/health', methods=['GET'])
def health_check():
    """健康检查API"""
    try:
        # 检查 Cookie 状态：直接读 cookie.txt
        cookies = load_cookies(api_service.cookie_file)
        cookie_status = 'valid' if cookies else 'invalid'

        health_info = {
            'service': 'running',
            'timestamp': int(time.time()) if 'time' in sys.modules else None,
            'cookie_status': cookie_status,
            'cookie_count': len(cookies),
            'downloads_dir': api_service._remote_root_display(),
            'version': '2.0.0'
        }

        return APIResponse.success(health_info, "API服务运行正常")

    except Exception as e:
        api_service.logger.error(f"健康检查失败: {e}")
        return APIResponse.error(f"健康检查失败: {str(e)}", 500)


@app.route('/song', methods=['GET', 'POST'])
@app.route('/Song_V1', methods=['GET', 'POST'])  # 向后兼容
def get_song_info():
    """获取歌曲信息API"""
    try:
        # 获取请求参数
        data = api_service._safe_get_request_data()
        song_ids = data.get('ids') or data.get('id')
        url = data.get('url')
        level = data.get('level') or config.default_quality
        info_type = data.get('type', 'url')

        # 参数验证
        if not song_ids and not url:
            return APIResponse.error("必须提供 'ids'、'id' 或 'url' 参数")

        # 提取音乐ID
        music_id = api_service._extract_music_id(song_ids or url)

        # 验证音质参数
        if level not in VALID_QUALITIES:
            return APIResponse.error(f"无效的音质参数，支持: {', '.join(VALID_QUALITIES)}")

        # 验证类型参数
        valid_types = ['url', 'name', 'lyric', 'json']
        if info_type not in valid_types:
            return APIResponse.error(f"无效的类型参数，支持: {', '.join(valid_types)}")

        cookies = api_service._get_cookies()

        # 根据类型获取不同信息
        if info_type == 'url':
            result = url_v1(music_id, level, cookies)
            if result and result.get('data') and len(result['data']) > 0:
                song_data = result['data'][0]
                response_data = {
                    'id': song_data.get('id'),
                    'url': song_data.get('url'),
                    'level': song_data.get('level'),
                    'quality_name': api_service._get_quality_display_name(song_data.get('level', level)),
                    'size': song_data.get('size'),
                    'size_formatted': api_service._format_file_size(song_data.get('size', 0)),
                    'type': song_data.get('type'),
                    'bitrate': song_data.get('br')
                }
                return APIResponse.success(response_data, "获取歌曲URL成功")
            else:
                return APIResponse.error("获取音乐URL失败，可能是版权限制或音质不支持", 404)

        elif info_type == 'name':
            result = name_v1(music_id)
            return APIResponse.success(result, "获取歌曲信息成功")

        elif info_type == 'lyric':
            result = lyric_v1(music_id, cookies)
            return APIResponse.success(result, "获取歌词成功")

        elif info_type == 'json':
            # 获取完整的歌曲信息（用于前端解析）
            song_info = name_v1(music_id)
            url_info = url_v1(music_id, level, cookies)
            lyric_info = lyric_v1(music_id, cookies)

            if not song_info or 'songs' not in song_info or not song_info['songs']:
                return APIResponse.error("未找到歌曲信息", 404)

            song_data = song_info['songs'][0]

            # 构建前端期望的响应格式
            response_data = {
                'id': music_id,
                'name': song_data.get('name', ''),
                'ar_name': ', '.join(artist['name'] for artist in song_data.get('ar', [])),
                'al_name': song_data.get('al', {}).get('name', ''),
                'pic': song_data.get('al', {}).get('picUrl', ''),
                'level': level,
                'lyric': lyric_info.get('lrc', {}).get('lyric', '') if lyric_info else '',
                'tlyric': lyric_info.get('tlyric', {}).get('lyric', '') if lyric_info else ''
            }

            # 添加URL和大小信息
            if url_info and url_info.get('data') and len(url_info['data']) > 0:
                url_data = url_info['data'][0]
                response_data.update({
                    'url': url_data.get('url', ''),
                    'size': api_service._format_file_size(url_data.get('size', 0)),
                    'level': url_data.get('level', level)
                })
            else:
                response_data.update({
                    'url': '',
                    'size': '获取失败'
                })

            return APIResponse.success(response_data, "获取歌曲信息成功")

    except APIException as e:
        api_service.logger.error(f"API调用失败: {e}")
        return APIResponse.error(f"API调用失败: {str(e)}", 500)
    except Exception as e:
        api_service.logger.error(f"获取歌曲信息异常: {e}\n{traceback.format_exc()}")
        return APIResponse.error(f"服务器错误: {str(e)}", 500)


@app.route('/search', methods=['GET', 'POST'])
@app.route('/Search', methods=['GET', 'POST'])  # 向后兼容
def search_music_api():
    """搜索音乐API"""
    try:
        # 获取请求参数
        data = api_service._safe_get_request_data()
        keyword = data.get('keyword') or data.get('keywords') or data.get('q')
        limit = int(data.get('limit', 30))
        offset = int(data.get('offset', 0))
        search_type = data.get('type', '1')  # 1-歌曲, 10-专辑, 100-歌手, 1000-歌单

        # 参数验证
        validation_error = api_service._validate_request_params({'keyword': keyword})
        if validation_error:
            return validation_error

        # 限制搜索数量
        if limit > 100:
            limit = 100

        cookies = api_service._get_cookies()
        result = search_music(keyword, cookies, limit)

        # search_music返回的是歌曲列表，需要包装成前端期望的格式
        if result:
            for song in result:
                # 添加艺术家字符串（如果需要）
                if 'artists' in song:
                    song['artist_string'] = song['artists']

        return APIResponse.success(result, "搜索完成")

    except ValueError as e:
        return APIResponse.error(f"参数格式错误: {str(e)}")
    except Exception as e:
        api_service.logger.error(f"搜索音乐异常: {e}\n{traceback.format_exc()}")
        return APIResponse.error(f"搜索失败: {str(e)}", 500)


@app.route('/playlist', methods=['GET', 'POST'])
@app.route('/Playlist', methods=['GET', 'POST'])  # 向后兼容
def get_playlist():
    """获取歌单详情API"""
    try:
        # 获取请求参数
        data = api_service._safe_get_request_data()
        playlist_id = data.get('id')

        # 参数验证
        validation_error = api_service._validate_request_params({'playlist_id': playlist_id})
        if validation_error:
            return validation_error

        cookies = api_service._get_cookies()
        result = playlist_detail(playlist_id, cookies)

        # 适配前端期望的响应格式
        response_data = {
            'status': 'success',
            'playlist': result
        }

        return APIResponse.success(response_data, "获取歌单详情成功")

    except Exception as e:
        api_service.logger.error(f"获取歌单异常: {e}\n{traceback.format_exc()}")
        return APIResponse.error(f"获取歌单失败: {str(e)}", 500)


@app.route('/album', methods=['GET', 'POST'])
@app.route('/Album', methods=['GET', 'POST'])  # 向后兼容
def get_album():
    """获取专辑详情API"""
    try:
        # 获取请求参数
        data = api_service._safe_get_request_data()
        album_id = data.get('id')

        # 参数验证
        validation_error = api_service._validate_request_params({'album_id': album_id})
        if validation_error:
            return validation_error

        cookies = api_service._get_cookies()
        result = album_detail(album_id, cookies)

        # 适配前端期望的响应格式
        response_data = {
            'status': 200,
            'album': result
        }

        return APIResponse.success(response_data, "获取专辑详情成功")

    except Exception as e:
        api_service.logger.error(f"获取专辑异常: {e}\n{traceback.format_exc()}")
        return APIResponse.error(f"获取专辑失败: {str(e)}", 500)


@app.route('/remote/dirs', methods=['GET', 'POST'])
def remote_dirs_api():
    """浏览或新建远端下载目录（严格限定在 DOWNLOADS_DIR 内）"""
    try:
        if request.method == 'GET':
            rel_path = request.args.get('path', '')
            result = api_service.list_remote_dir(rel_path)
            return APIResponse.success(result, "获取远端目录成功")
        else:
            data = api_service._safe_get_request_data()
            parent_path = data.get('parent_path', '')
            name = data.get('name', '')
            result = api_service.create_remote_dir(parent_path, name)
            api_service.logger.info(f"新建远端目录: {result['display_path']}")
            return APIResponse.success(result, f"目录 '{result['name']}' 创建成功")
    except ValueError as e:
        return APIResponse.error(str(e), 400)
    except FileNotFoundError as e:
        return APIResponse.error(str(e), 404)
    except FileExistsError as e:
        return APIResponse.error(str(e), 409)
    except PermissionError as e:
        api_service.logger.error(f"远端目录权限不足: {e}")
        return APIResponse.error("远端目录权限不足，无法操作", 403)
    except Exception as e:
        api_service.logger.error(f"远端目录操作异常: {e}\n{traceback.format_exc()}")
        return APIResponse.error(f"远端目录操作失败: {str(e)}", 500)


@app.route('/remote/dirs/search', methods=['GET'])
def remote_dirs_search_api():
    """从远端根目录查找下载目录（严格限定在 DOWNLOADS_DIR 内）"""
    try:
        query = request.args.get('q', '')
        limit = _parse_int(request.args.get('limit', ''), api_service.DEFAULT_REMOTE_SEARCH_LIMIT)
        result = api_service.search_remote_dirs(query=query, limit=limit)
        return APIResponse.success(result, "查找远端目录成功")
    except ValueError as e:
        return APIResponse.error(str(e), 400)
    except PermissionError as e:
        api_service.logger.error(f"远端目录权限不足: {e}")
        return APIResponse.error("远端目录权限不足，无法操作", 403)
    except Exception as e:
        api_service.logger.error(f"查找远端目录异常: {e}\n{traceback.format_exc()}")
        return APIResponse.error(f"查找远端目录失败: {str(e)}", 500)


@app.route('/download', methods=['GET', 'POST'])
@app.route('/Download', methods=['GET', 'POST'])  # 向后兼容
def download_music_api():
    """下载音乐API

    支持两种下载方式：
    - local（默认，兼容 format=file）：使用临时目录下载并写入元数据，流式返回浏览器后自动清理
    - remote（兼容 format=json）：直接保存到远端指定目录（位于 DOWNLOADS_DIR 内）并返回 JSON 信息
    """
    temp_dir: Optional[Path] = None
    try:
        # 获取请求参数
        data = api_service._safe_get_request_data()
        music_id = data.get('id')
        quality = data.get('quality') or config.default_quality
        download_mode_raw = str(data.get('download_mode') or '').strip().lower()
        return_format_raw = str(data.get('format') or '').strip().lower()
        remote_dir = data.get('remote_dir', '')
        overwrite_raw = data.get('overwrite')

        # 参数验证
        validation_error = api_service._validate_request_params({'music_id': music_id})
        if validation_error:
            return validation_error

        # 验证音质参数
        if quality not in VALID_QUALITIES:
            return APIResponse.error(f"无效的音质参数，支持: {', '.join(VALID_QUALITIES)}")

        # 解析下载模式（优先 download_mode，向下兼容 format=file|json）
        if download_mode_raw:
            if download_mode_raw not in ('local', 'remote'):
                return APIResponse.error("下载方式只支持 'local' 或 'remote'")
            download_mode = download_mode_raw
        else:
            return_format = return_format_raw or 'file'
            if return_format not in ('file', 'json'):
                return APIResponse.error("返回格式只支持 'file' 或 'json'")
            download_mode = 'remote' if return_format == 'json' else 'local'

        # 远端落盘属于服务端写操作，仅允许 POST，防止 GET 预取或链接误触
        if download_mode == 'remote' and request.method != 'POST':
            return APIResponse.error("远端下载仅支持 POST 请求", 405)

        music_id = api_service._extract_music_id(music_id)

        # local 模式走独立临时目录（发完即删）；remote 模式仅允许写入已存在的远端目录
        clean_rel_dir = ''
        if download_mode == 'local':
            temp_dir = Path(tempfile.mkdtemp(prefix='netease_dl_'))
            target_dir = temp_dir
            overwrite = True
        else:
            try:
                target_dir, clean_rel_dir = api_service.resolve_remote_dir(remote_dir)
            except ValueError as e:
                return APIResponse.error(str(e), 400)
            if not target_dir.exists():
                return APIResponse.error("指定的远端目录不存在，请先创建目录", 404)
            if not target_dir.is_dir():
                return APIResponse.error("指定的远端保存路径不是目录", 400)
            if overwrite_raw is None or overwrite_raw == '':
                # 显式 remote 模式默认不覆盖已存在文件，旧 format=json 保持原覆盖语义
                overwrite = not bool(download_mode_raw)
            elif isinstance(overwrite_raw, bool):
                overwrite = overwrite_raw
            else:
                overwrite = _parse_bool(str(overwrite_raw), False)

        try:
            download_result = api_service.downloader.download_music_file(
                music_id, quality, target_dir=target_dir, overwrite=overwrite
            )
        except FileSizeLimitExceeded as e:
            if temp_dir:
                shutil.rmtree(temp_dir, ignore_errors=True)
            api_service.logger.warning(f"下载中止（超过大小上限）: {e}")
            return APIResponse.error(f"下载失败: {e}", 413)
        except InsufficientDiskSpaceError as e:
            if temp_dir:
                shutil.rmtree(temp_dir, ignore_errors=True)
            api_service.logger.warning(f"下载中止（磁盘空间不足）: {e}")
            return APIResponse.error(f"下载失败: {e}", 507)
        except DownloadException as e:
            if temp_dir:
                shutil.rmtree(temp_dir, ignore_errors=True)
            api_service.logger.error(f"下载异常: {e}")
            msg = str(e)
            status_code = 404 if ('无法获取' in msg or '未找到' in msg or '无可用' in msg) else 500
            return APIResponse.error(f"下载失败: {msg}", status_code)

        if not download_result.success or not download_result.file_path:
            if temp_dir:
                shutil.rmtree(temp_dir, ignore_errors=True)
            return APIResponse.error(f"下载失败: {download_result.error_message}", 500)

        file_path = Path(download_result.file_path)
        filename = file_path.name
        info = download_result.music_info
        file_type = (info.file_type if info and info.file_type else file_path.suffix.lstrip('.')) or 'flac'
        actual_size = file_path.stat().st_size if file_path.exists() else download_result.file_size
        api_service.logger.info(
            f"下载完成（{download_mode}{' / 跳过已存在' if download_result.skipped else ''}）: {filename}"
        )

        # 根据下载模式返回结果
        if download_mode == 'remote':
            root_dir = api_service._ensure_downloads_root()
            try:
                saved_rel = file_path.resolve().relative_to(root_dir).as_posix()
            except ValueError:
                saved_rel = filename
            display_path = api_service._format_remote_display(saved_rel)
            response_data = {
                'music_id': music_id,
                'name': info.name if info else file_path.stem,
                'artist': info.artists if info else '',
                'album': info.album if info else '',
                'quality': quality,
                'quality_name': api_service._get_quality_display_name(quality),
                'file_type': file_type,
                'file_size': actual_size,
                'file_size_formatted': api_service._format_file_size(actual_size),
                'file_path': display_path,
                'filename': filename,
                'duration': info.duration if info else 0,
                'download_mode': 'remote',
                'remote_dir': clean_rel_dir,
                'saved_path': saved_rel,
                'display_path': display_path,
                'skipped': download_result.skipped,
            }
            msg = "文件已存在，已跳过下载" if download_result.skipped else "已保存到远端目录"
            return APIResponse.success(response_data, msg)
        else:
            if not file_path.exists():
                if temp_dir:
                    shutil.rmtree(temp_dir, ignore_errors=True)
                return APIResponse.error("文件不存在", 404)

            try:
                cleanup_dir = temp_dir
                encoded_filename = quote(filename, safe='')

                def _stream_and_cleanup():
                    try:
                        with open(file_path, 'rb') as f:
                            while True:
                                chunk = f.read(65536)
                                if not chunk:
                                    break
                                yield chunk
                    finally:
                        if cleanup_dir:
                            shutil.rmtree(cleanup_dir, ignore_errors=True)

                response = Response(
                    _stream_and_cleanup(),
                    mimetype=f"audio/{file_type}",
                    direct_passthrough=True,
                )
                response.headers['Content-Length'] = str(actual_size)
                response.headers['Content-Disposition'] = (
                    f"attachment; filename=\"music.{file_type}\"; filename*=UTF-8''{encoded_filename}"
                )
                response.headers['X-Download-Message'] = 'Download completed successfully'
                response.headers['X-Download-Filename'] = encoded_filename
                return response
            except Exception as e:
                if temp_dir:
                    shutil.rmtree(temp_dir, ignore_errors=True)
                api_service.logger.error(f"发送文件失败: {e}")
                return APIResponse.error(f"文件发送失败: {str(e)}", 500)

    except Exception as e:
        if temp_dir:
            shutil.rmtree(temp_dir, ignore_errors=True)
        api_service.logger.error(f"下载音乐异常: {e}\n{traceback.format_exc()}")
        return APIResponse.error(f"下载异常: {str(e)}", 500)


@app.route('/qr/status', methods=['GET'])
def qr_login_status():
    """查询当前 Cookie 登录状态"""
    try:
        status_info = api_service.get_login_status()
        return APIResponse.success(status_info, "获取登录状态成功")
    except Exception as e:
        api_service.logger.error(f"获取登录状态异常: {e}\n{traceback.format_exc()}")
        return APIResponse.error(f"获取登录状态失败: {str(e)}", 500)


@app.route('/qr/create', methods=['GET', 'POST'])
def qr_create():
    """生成网易云音乐登录二维码"""
    try:
        unikey = api_service.qr_manager.generate_qr_key()
        if not unikey:
            return APIResponse.error("生成二维码 key 失败，请稍后重试", 500)

        qr_url = api_service.qr_manager.build_qr_url(unikey)
        qr_image = api_service.qr_manager.generate_qr_image_base64(unikey)

        return APIResponse.success(
            {
                'unikey': unikey,
                'qr_url': qr_url,
                'qr_image': qr_image,
            },
            "二维码生成成功"
        )
    except APIException as e:
        api_service.logger.error(f"生成二维码失败: {e}")
        return APIResponse.error(f"生成二维码失败: {str(e)}", 502)
    except Exception as e:
        api_service.logger.error(f"生成二维码异常: {e}\n{traceback.format_exc()}")
        return APIResponse.error(f"生成二维码失败: {str(e)}", 500)


@app.route('/qr/check', methods=['GET', 'POST'])
def qr_check():
    """轮询二维码扫码登录状态，登录成功后自动保存 cookie.txt"""
    try:
        data = api_service._safe_get_request_data()
        unikey = (data.get('unikey') or data.get('key') or '').strip()

        validation_error = api_service._validate_request_params({'unikey': unikey})
        if validation_error:
            return validation_error

        status_info = api_service.qr_manager.check_qr_status(unikey)
        response_data: Dict[str, Any] = {
            'code': status_info['code'],
            'status': status_info['status'],
            'message': status_info['message'],
            'saved': False,
        }
        if status_info.get('nickname'):
            response_data['nickname'] = status_info['nickname']
        if status_info.get('avatar_url'):
            response_data['avatar_url'] = status_info['avatar_url']

        if status_info['status'] == 'success':
            cookies = status_info.get('cookies') or {}
            if 'MUSIC_U' not in cookies:
                return APIResponse.error("登录成功但未获取到有效的 MUSIC_U Cookie", 500)

            cookie_str = format_cookie_string(cookies)
            save_cookies(cookie_str, path=api_service.cookie_file, backup=config.backup_cookie)
            api_service.logger.info("二维码登录成功，已更新 cookie.txt")

            response_data['saved'] = True
            response_data['message'] = '登录成功，Cookie 已保存'
            response_data['login_status'] = api_service.get_login_status()

        return APIResponse.success(response_data, response_data['message'])
    except APIException as e:
        api_service.logger.error(f"检查二维码登录状态失败: {e}")
        return APIResponse.error(f"检查登录状态失败: {str(e)}", 502)
    except Exception as e:
        api_service.logger.error(f"检查二维码登录状态异常: {e}\n{traceback.format_exc()}")
        return APIResponse.error(f"检查登录状态失败: {str(e)}", 500)


@app.route('/qr/logout', methods=['POST'])
def qr_logout():
    """退出登录并清除本地 cookie.txt"""
    try:
        clear_cookies(path=api_service.cookie_file, backup=config.backup_cookie)
        api_service.logger.info("已清除 cookie.txt 完成登出")
        return APIResponse.success(api_service.get_login_status(), "已退出登录")
    except Exception as e:
        api_service.logger.error(f"退出登录异常: {e}\n{traceback.format_exc()}")
        return APIResponse.error(f"退出登录失败: {str(e)}", 500)


@app.route('/api/info', methods=['GET'])
def api_info():
    """API信息接口"""
    try:
        info = {
            'name': '网易云音乐API服务',
            'version': '2.0.0',
            'description': '提供网易云音乐相关API服务',
            'endpoints': {
                '/health': 'GET - 健康检查',
                '/song': 'GET/POST - 获取歌曲信息',
                '/search': 'GET/POST - 搜索音乐',
                '/playlist': 'GET/POST - 获取歌单详情',
                '/album': 'GET/POST - 获取专辑详情',
                '/download': 'GET(仅本地)/POST - 下载音乐（支持本地/远端）',
                '/remote/dirs': 'GET/POST - 浏览或新建远端下载目录',
                '/remote/dirs/search': 'GET - 查找远端下载目录',
                '/qr/status': 'GET - 查询登录状态',
                '/qr/create': 'GET/POST - 生成登录二维码',
                '/qr/check': 'GET/POST - 轮询二维码登录状态',
                '/qr/logout': 'POST - 退出登录（清除Cookie）',
                '/api/info': 'GET - API信息'
            },
            'supported_qualities': list(VALID_QUALITIES),
            'config': {
                'host': config.host,
                'port': config.port,
                'hot_reload': config.hot_reload,
                'default_quality': config.default_quality,
                'cookie_file': api_service._cookie_file_display(),
                'backup_cookie': config.backup_cookie,
                'downloads_dir': api_service._remote_root_display(),
                'remote_max_dir_depth': config.remote_max_dir_depth,
                'max_file_size': f"{config.max_file_size // (1024*1024)}MB" if config.max_file_size > 0 else 'unlimited',
                'request_timeout': f"{config.request_timeout}s"
            }
        }

        return APIResponse.success(info, "API信息获取成功")

    except Exception as e:
        api_service.logger.error(f"获取API信息异常: {e}")
        return APIResponse.error(f"获取API信息失败: {str(e)}", 500)


def start_api_server():
    """启动API服务器"""
    try:
        use_reloader = config.hot_reload or config.debug
        # 开启热重载时仅在子进程打印一次启动横幅，避免刷屏
        if not use_reloader or os.environ.get('WERKZEUG_RUN_MAIN') == 'true':
            print("\n" + "="*60)
            print("🚀 网易云音乐API服务启动中...")
            print("="*60)
            print(f"📡 服务地址: http://{config.host}:{config.port}")
            print(f"🔥 热重载: {'开启（Python + HTML + .env）' if use_reloader else '关闭'}")
            print(f"🎵 默认音质: {config.default_quality}")
            print(f"🍪 Cookie文件: {config.cookie_file}")
            print(f"📁 下载目录: {api_service.downloads_path.absolute()}")
            print(f"📋 日志级别: {config.log_level}")
            print("\n📚 API端点:")
            print(f"  ├─ GET  /health        - 健康检查")
            print(f"  ├─ POST /song          - 获取歌曲信息")
            print(f"  ├─ POST /search        - 搜索音乐")
            print(f"  ├─ POST /playlist      - 获取歌单详情")
            print(f"  ├─ POST /album         - 获取专辑详情")
            print(f"  ├─ POST /download      - 下载音乐（支持本地/远端）")
            print(f"  ├─ GET  /remote/dirs   - 浏览远端目录（POST 新建目录）")
            print(f"  ├─ GET  /remote/dirs/search - 查找远端目录")
            print(f"  ├─ GET  /qr/status     - 查询登录状态")
            print(f"  ├─ POST /qr/create     - 生成登录二维码")
            print(f"  ├─ GET  /qr/check      - 轮询二维码登录状态")
            print(f"  ├─ POST /qr/logout     - 退出登录")
            print(f"  └─ GET  /api/info      - API信息")
            print("\n🎵 支持的音质:")
            print(f"  {', '.join(VALID_QUALITIES)}")
            print("="*60)
            print(f"⏰ 启动时间: {time.strftime('%Y-%m-%d %H:%M:%S')}")
            print("🌟 服务已就绪，等待请求...\n")

        extra_files = [str(ENV_FILE)] if (use_reloader and ENV_FILE.is_file()) else None

        # 启动Flask应用（.env 已由 APIConfig.from_env() 解析，关闭 Flask 内置 load_dotenv 避免冗余提示）
        app.run(
            host=config.host,
            port=config.port,
            debug=config.debug,
            load_dotenv=False,
            use_reloader=use_reloader,
            use_debugger=config.debug,
            extra_files=extra_files,
            threaded=True
        )

    except KeyboardInterrupt:
        print("\n\n👋 服务已停止")
    except Exception as e:
        api_service.logger.error(f"启动服务失败: {e}")
        print(f"❌ 启动失败: {e}")
        sys.exit(1)


if __name__ == '__main__':
    start_api_server()
