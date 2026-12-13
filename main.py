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
import shutil
import sys
import tempfile
import time
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Any, Optional, Tuple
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
    from music_downloader import MusicDownloader, DownloadException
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
    downloads_dir: str = 'downloads'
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

        return cls(
            host=get_val('HOST', '0.0.0.0').strip() or '0.0.0.0',
            port=_parse_int(get_val('PORT', '8080'), 8080),
            hot_reload=_parse_bool(get_val('HOT_RELOAD', 'true'), True),
            debug=_parse_bool(get_val('DEBUG', 'false'), False),
            default_quality=default_quality,
            cookie_file=get_val('COOKIE_FILE', DEFAULT_COOKIE_FILE).strip() or DEFAULT_COOKIE_FILE,
            backup_cookie=_parse_bool(get_val('BACKUP_COOKIE', 'false'), False),
            downloads_dir=get_val('DOWNLOADS_DIR', 'downloads').strip() or 'downloads',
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
    return render_template('index.html', default_quality=config.default_quality)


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
            'downloads_dir': str(api_service.downloads_path.absolute()),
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


@app.route('/download', methods=['GET', 'POST'])
@app.route('/Download', methods=['GET', 'POST'])  # 向后兼容
def download_music_api():
    """下载音乐API（实时从网易云拉取最新音频与元数据；文件下载使用临时目录，发送后自动清理）"""
    temp_dir: Optional[Path] = None
    try:
        # 获取请求参数
        data = api_service._safe_get_request_data()
        music_id = data.get('id')
        quality = data.get('quality') or config.default_quality
        return_format = data.get('format', 'file')  # file 或 json
        
        # 参数验证
        validation_error = api_service._validate_request_params({'music_id': music_id})
        if validation_error:
            return validation_error
        
        # 验证音质参数
        if quality not in VALID_QUALITIES:
            return APIResponse.error(f"无效的音质参数，支持: {', '.join(VALID_QUALITIES)}")
        
        # 验证返回格式
        if return_format not in ['file', 'json']:
            return APIResponse.error("返回格式只支持 'file' 或 'json'")
        
        music_id = api_service._extract_music_id(music_id)

        # file 模式走独立临时目录（发完即删，不留服务端缓存）；json 模式实时落盘到 downloads_path
        if return_format == 'file':
            temp_dir = Path(tempfile.mkdtemp(prefix='netease_dl_'))
            target_dir = temp_dir
        else:
            target_dir = api_service.downloads_path

        try:
            download_result = api_service.downloader.download_music_file(
                music_id, quality, target_dir=target_dir, overwrite=True
            )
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
        api_service.logger.info(f"下载完成: {filename}")

        # 根据返回格式返回结果
        if return_format == 'json':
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
                'file_path': str(file_path.absolute()),
                'filename': filename,
                'duration': info.duration if info else 0,
            }
            return APIResponse.success(response_data, "下载完成")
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
                '/download': 'GET/POST - 下载音乐',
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
                'cookie_file': config.cookie_file,
                'backup_cookie': config.backup_cookie,
                'downloads_dir': str(api_service.downloads_path.absolute()),
                'max_file_size': f"{config.max_file_size // (1024*1024)}MB",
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
            print(f"  ├─ POST /download      - 下载音乐")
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

