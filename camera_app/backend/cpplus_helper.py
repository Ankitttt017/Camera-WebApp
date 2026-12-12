import base64
from concurrent.futures import ThreadPoolExecutor
import contextvars
import copy
import csv
import hashlib
import io
import json
import contextlib
import mimetypes
from collections.abc import MutableMapping
import os
import re

# Force OpenCV to use TCP for RTSP instead of UDP to prevent packet loss / firewall drops
os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = "rtsp_transport;tcp"
# Restrict math/AI libraries to prevent maxing out multiple CPU cores (100% max per task)
os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("MKL_NUM_THREADS", "1")
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("VECLIB_MAXIMUM_THREADS", "1")
os.environ.setdefault("NUMEXPR_NUM_THREADS", "1")

import secrets
import shutil
import socket
import sqlite3
import pyodbc
import os
import re
from pathlib import Path
from dotenv import load_dotenv

import sys
_cur_dir = str(Path(__file__).resolve().parent)
_root_dir = str(Path(__file__).resolve().parent.parent)
for _p in (_cur_dir, _root_dir):
    if _p not in sys.path:
        sys.path.insert(0, _p)

try:
    from .db import get_db_connection, PrefixCursor
except (ImportError, ValueError):
    from db import get_db_connection, PrefixCursor

def get_table_name(base_name):
    env = os.environ.get("ENVIRONMENT", "development")
    prefix = os.environ.get("DB_TABLE_PREFIX_DEV", "dev_") if env == "development" else ""
    return prefix + base_name

import subprocess
import threading
import time
import zipfile
import asyncio
import ssl
from datetime import datetime, timedelta, time as datetime_time
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import quote
from xml.sax.saxutils import escape as xml_escape

import cv2
try:
    cv2.setNumThreads(1)
except Exception:
    pass
import numpy as np
import requests
import uvicorn
import urllib3
import websockets
from fastapi import FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from dotenv import load_dotenv
from pydantic import BaseModel


urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

from contextlib import asynccontextmanager

@asynccontextmanager
async def _lifespan(app):
    settings = load_helper_settings()

    def _start_background():
        try:
            refresh_default_camera_key()
            ensure_shared_camera_worker(settings.ip, settings.rtsp_port, settings.username, settings.password, settings.channel, settings.rtsp_path)
            if load_camera_modes() or CAMERA_MODES_PATH.exists():
                # every camera set to Auto gets its own PLC monitor; Manual cameras get none
                restart_event_monitors()
            elif settings.plc_enabled:
                # no camera list / no mode file yet: the old single camera from helper_settings.json
                with camera_context('default'):
                    plc_monitor_state['enabled'] = True
                    ensure_auto_plc_monitor_running()
        except Exception as exc:
            with camera_context('default'):
                plc_monitor_state['last_error'] = f'Background startup failed: {exc}'

    threading.Thread(target=_start_background, daemon=True).start()
    yield
    # Backend stopping (deploy, pm2 restart): finish open recordings properly so each file keeps
    # its index and is renamed/indexed, instead of being killed half-written.
    import asyncio

    def _stop_one(key: str):
        with camera_context(key):
            stop_recording_internal()

    def _stop_all():
        # all at once: pm2 gives the process only a short time to exit
        threads = [threading.Thread(target=_stop_one, args=(session.key,), daemon=True)
                   for session in all_camera_sessions() if session.recording_state.get('running')]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=RECORDING_FINALIZE_SECONDS + 5)

    await asyncio.to_thread(_stop_all)

app = FastAPI(title='CP Plus Camera Helper', lifespan=_lifespan)
try:
    from .admin_auth import AdminAuthMiddleware, router as admin_router
except (ImportError, ValueError):
    import sys
    from pathlib import Path
    _backend_dir = str(Path(__file__).resolve().parent)
    if _backend_dir not in sys.path:
        sys.path.insert(0, _backend_dir)
    from admin_auth import AdminAuthMiddleware, router as admin_router
# added before CORS so CORS wraps it: a 401 still carries CORS headers the page can read
app.add_middleware(AdminAuthMiddleware)
app.include_router(admin_router)
app.add_middleware(
    CORSMiddleware,
    allow_origins=['*'],
    allow_credentials=True,
    allow_methods=['*'],
    allow_headers=['*'],
)

try:
    from .hierarchy_api import get_table_name as hierarchy_table_name, router as hierarchy_router, CHANGE_HOOKS as hierarchy_change_hooks
except (ImportError, ValueError):
    import sys
    from pathlib import Path
    _backend_dir = str(Path(__file__).resolve().parent)
    if _backend_dir not in sys.path:
        sys.path.insert(0, _backend_dir)
    from hierarchy_api import get_table_name as hierarchy_table_name, router as hierarchy_router, CHANGE_HOOKS as hierarchy_change_hooks
try:
    from .stream_pool import stream_pool
except (ImportError, ValueError):
    from stream_pool import stream_pool
app.include_router(hierarchy_router)


class CameraContextMiddleware:
    """?camera_id=N on any request makes recording/PLC calls act on that camera only."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get('type') in ('http', 'websocket'):
            query = scope.get('query_string', b'').decode('latin-1')
            for part in query.split('&'):
                name, _, value = part.partition('=')
                if name == 'camera_id' and value.isdigit():
                    token = _CAMERA_KEY.set(camera_key_for(value))
                    try:
                        return await self.app(scope, receive, send)
                    finally:
                        _CAMERA_KEY.reset(token)
        return await self.app(scope, receive, send)


app.add_middleware(CameraContextMiddleware)

try:
    from .speech_gate import SAMPLE_RATE as SPEECH_GATE_SAMPLE_RATE, SpeechGate, load_vad_session
    from .hinglish import devanagari_to_hinglish
    from .shop_vocabulary import correct_shop_terms, parse_terms as parse_shop_terms
    from .plc_slmp import slmp_read_m_bit
except (ImportError, ValueError):
    from speech_gate import SAMPLE_RATE as SPEECH_GATE_SAMPLE_RATE, SpeechGate, load_vad_session
    from hinglish import devanagari_to_hinglish
    from shop_vocabulary import correct_shop_terms, parse_terms as parse_shop_terms
    from plc_slmp import slmp_read_m_bit

_SPEECH_GATE_SESSION: list = []


def speech_gate_session():
    """Silero VAD session shared by all live-audio listeners (loaded once; None if unavailable)."""
    if not _SPEECH_GATE_SESSION:
        _SPEECH_GATE_SESSION.append(load_vad_session())
    return _SPEECH_GATE_SESSION[0]

VIDEO_FILE_EXTENSIONS = {'.mp4', '.webm', '.mov', '.m4v', '.avi', '.mkv', '.dav'}
DEFAULT_CAMERA_IP = '192.168.119.205'
DEFAULT_CAMERA_USER = 'admin'
DEFAULT_CAMERA_PASSWORD = 'Admin@123'
IS_WINDOWS = os.name == 'nt'
LINUX_STORAGE_ROOT = '/home/automation/apps/Camera-WebApp/camera_app/recordings'
WINDOWS_STORAGE_ROOT = r'C:\CPPLUS_RECORDINGS'
DEFAULT_STORAGE_ROOT = WINDOWS_STORAGE_ROOT if IS_WINDOWS else LINUX_STORAGE_ROOT
LEGACY_STORAGE_ROOT = r'D:\CPPLUS_RECORDINGS'
APP_BASE_DIR = Path(__file__).resolve().parents[1]
load_dotenv(APP_BASE_DIR / '.env')
FALLBACK_STORAGE_ROOT = APP_BASE_DIR / 'recordings'
# Settings saved in the app live in helper_settings.local.json (gitignored), so a deploy's
# `git reset --hard` never resets them. The tracked helper_settings.json only gives the defaults
# used until the first save.
HELPER_SETTINGS_DEFAULTS_PATH = APP_BASE_DIR / 'helper_settings.json'
HELPER_SETTINGS_PATH = Path(os.getenv('HELPER_SETTINGS_PATH', APP_BASE_DIR / 'helper_settings.local.json'))
MAX_GATE_RECORD_SECONDS = 300
# A breakdown's video stops after this long (0 = until the machine runs again); the breakdown's
# timing still runs until the PLC gate closes. An overnight stop once produced a 14 h, 27 GB file.
BREAKDOWN_VIDEO_MAX_SECONDS = int(float(os.getenv('BREAKDOWN_VIDEO_MAX_MINUTES', '60')) * 60)
RECORDING_MAX_WIDTH = int(os.getenv('RECORDING_MAX_WIDTH', '1280'))
RECORDING_TARGET_FPS = float(os.getenv('RECORDING_TARGET_FPS', os.getenv('RECORDING_FPS', '20')))
RECORDING_CRF = int(os.getenv('RECORDING_CRF', '24'))
RECORDING_VIDEO_CODEC = os.getenv('RECORDING_VIDEO_CODEC', 'copy').strip()
RECORDING_PRESET = os.getenv('RECORDING_PRESET', 'ultrafast').strip()
RECORDING_BITRATE = os.getenv('RECORDING_BITRATE', '2000k').strip()
# Recording/transcription audio: light clean-up only. The saved file is what Whisper reads later, so
# nothing here may cut speech. A level gate (agate) chopped words (SI-SDR -16 dB in benchmarks)
# without reducing the factory noise, which is as loud as the voice.
DEFAULT_SPEECH_AUDIO_FILTER = (
    'highpass=f=100:poles=2,'
    'lowpass=f=3800:poles=2,'
    'afftdn=nr=12:nf=-40:tn=1,'
    'alimiter=limit=0.95'
)


def resolve_speech_audio_filter(env_var_name: str) -> str:
    val = os.getenv(env_var_name, '').strip()
    if not val:
        return DEFAULT_SPEECH_AUDIO_FILTER
    obsolete_markers = [
        'speechnorm',
        'agate=threshold=0.025',
        'agate=threshold=0.085',
        'agate=threshold=0.06',
        'volume=0.30',
        'volume=0.35',
        'volume=0.6',
        'bandreject=f=413',
        'equalizer=f=1200',
        'equalizer=f=1600',
        'agate=',  # any level gate cuts the operator's words; fall back to the default
    ]
    if any(marker in val for marker in obsolete_markers):
        return DEFAULT_SPEECH_AUDIO_FILTER
    return val


RECORDING_AUDIO_FILTER = resolve_speech_audio_filter('RECORDING_AUDIO_FILTER')
RECORDING_FINALIZE_SECONDS = float(os.getenv('RECORDING_FINALIZE_SECONDS', '30'))
LIVE_PREVIEW_MAX_WIDTH = int(os.getenv('LIVE_PREVIEW_MAX_WIDTH', '1280'))
LIVE_PREVIEW_TARGET_FPS = float(os.getenv('LIVE_PREVIEW_TARGET_FPS', '12'))
LIVE_PREVIEW_JPEG_QUALITY = int(os.getenv('LIVE_PREVIEW_JPEG_QUALITY', '82'))
LIVE_PREVIEW_STALE_SECONDS = float(os.getenv('LIVE_PREVIEW_STALE_SECONDS', '3'))
# Self-healing for camera streams: without these, a silent RTSP connection blocks ffmpeg forever
# and the live view stays on "Camera reconnecting" until the backend is restarted.
RTSP_SOCKET_TIMEOUT_SECONDS = float(os.getenv('RTSP_SOCKET_TIMEOUT_SECONDS', '10'))
RECORDING_RTSP_TIMEOUT_SECONDS = float(os.getenv('RECORDING_RTSP_TIMEOUT_SECONDS', '20'))
LIVE_PREVIEW_STALL_SECONDS = float(os.getenv('LIVE_PREVIEW_STALL_SECONDS', '10'))
SHARED_WORKER_RESTART_SECONDS = float(os.getenv('SHARED_WORKER_RESTART_SECONDS', '30'))
LIVE_PREVIEW_RTSP_PATH = os.getenv('LIVE_PREVIEW_RTSP_PATH', '/video/live?channel=1&subtype=0').strip()
LIVE_VIDEO_MAX_WIDTH = int(os.getenv('LIVE_VIDEO_MAX_WIDTH', str(LIVE_PREVIEW_MAX_WIDTH)))
LIVE_VIDEO_TARGET_FPS = float(os.getenv('LIVE_VIDEO_TARGET_FPS', str(LIVE_PREVIEW_TARGET_FPS)))
LIVE_VIDEO_BITRATE = os.getenv('LIVE_VIDEO_BITRATE', '1800k').strip()
LIVE_VIDEO_MAXRATE = os.getenv('LIVE_VIDEO_MAXRATE', '2200k').strip()
LIVE_VIDEO_BUFSIZE = os.getenv('LIVE_VIDEO_BUFSIZE', '1000k').strip()
LIVE_RTSP_TRANSPORT = os.getenv('LIVE_RTSP_TRANSPORT', 'tcp').strip().lower() or 'tcp'
DEFAULT_LIVE_AUDIO_FILTER = os.getenv(
    'DEFAULT_LIVE_AUDIO_FILTER',
    'volume=2.2,highpass=f=120:poles=2,lowpass=f=4200:poles=2,alimiter=limit=0.95',
).strip()
LIVE_AUDIO_FILTER = os.getenv('LIVE_AUDIO_FILTER', DEFAULT_LIVE_AUDIO_FILTER).strip() or DEFAULT_LIVE_AUDIO_FILTER
# Live audio "speech only" mode: a Silero VAD gate (backend/speech_gate.py) passes the operator's
# voice and attenuates machine noise between words. Level-based gates cannot do this because the
# die-casting noise is as loud as the voice. LIVE_AUDIO_FILTER is used only when the gate is off.
LIVE_AUDIO_SPEECH_GATE = os.getenv('LIVE_AUDIO_SPEECH_GATE', '1').strip().lower() not in {'0', 'false', 'no', 'off'}
# Tuned on real running-machine audio: 250-3600 Hz keeps the voice and drops the 100-300 Hz hum;
# afftdn needs its noise floor (nf) near the real factory level (~-28 dBFS) or it does nothing;
# nf=-20 is ffmpeg's upper limit. Result: ~4 dB less noise *while* the operator speaks (voice
# unchanged) and ~-70 dB (near silence) between words.
LIVE_AUDIO_PREFILTER = os.getenv('LIVE_AUDIO_PREFILTER', 'highpass=f=250:poles=2,lowpass=f=3600:poles=2,afftdn=nr=40:nf=-20:tn=1').strip()
LIVE_AUDIO_GATE_FLOOR_DB = float(os.getenv('LIVE_AUDIO_GATE_FLOOR_DB', '-40'))
LIVE_AUDIO_IDLE_KILL_SECONDS = float(os.getenv('LIVE_AUDIO_IDLE_KILL_SECONDS', '15'))
LIVE_AUDIO_OUTPUT_FILTER = os.getenv('LIVE_AUDIO_OUTPUT_FILTER', 'volume=2.0,alimiter=limit=0.95').strip()
USE_FFMPEG_RECORDING = True
RECORDING_START_RETRY_SECONDS = 1.0
RECORDING_START_STALE_SECONDS = 4.0
RTSP_RECORD_OPEN_TIMEOUT_MS = 5000
GATE_CLOSE_START_COOLDOWN_SECONDS = 2.0
PLC_FAILOVER_PORTS = [5000, 5001, 1026, 1027, 5002, 5003]
TRANSCRIPTION_ENABLED = os.getenv('TRANSCRIPTION_ENABLED', '1').strip().lower() not in {'0', 'false', 'no', 'off'}
TRANSCRIPTION_MODEL = os.getenv('TRANSCRIPTION_MODEL', 'base')
TRANSCRIPTION_LANGUAGE = os.getenv('TRANSCRIPTION_LANGUAGE', 'hi').strip() or 'hi'
TRANSCRIPTION_REASON_MAX_CHARS = int(os.getenv('TRANSCRIPTION_REASON_MAX_CHARS', '240'))
TRANSCRIPTION_AUDIO_SECONDS = int(os.getenv('TRANSCRIPTION_AUDIO_SECONDS', '0'))
TRANSCRIPTION_TMP_DIR = APP_BASE_DIR / 'transcription_tmp'
TRANSCRIPTION_MODEL_CACHE = Path(os.getenv('TRANSCRIPTION_MODEL_CACHE', APP_BASE_DIR / 'model_cache'))
TRANSCRIPTION_VAD_FILTER = os.getenv('TRANSCRIPTION_VAD_FILTER', '1').strip().lower() not in {'0', 'false', 'no', 'off'}
TRANSCRIPTION_VAD_THRESHOLD = float(os.getenv('TRANSCRIPTION_VAD_THRESHOLD', '0.50'))
TRANSCRIPTION_AUDIO_FILTER = resolve_speech_audio_filter('TRANSCRIPTION_AUDIO_FILTER')
TRANSCRIPTION_BEAM_SIZE = int(os.getenv('TRANSCRIPTION_BEAM_SIZE', '1'))
TRANSCRIPTION_CPU_THREADS = int(os.getenv('TRANSCRIPTION_CPU_THREADS', '1'))
TRANSCRIPTION_NO_SPEECH_THRESHOLD = float(os.getenv('TRANSCRIPTION_NO_SPEECH_THRESHOLD', '0.60'))
TRANSCRIPTION_MAX_SEGMENT_NO_SPEECH_PROB = float(os.getenv('TRANSCRIPTION_MAX_SEGMENT_NO_SPEECH_PROB', '0.50'))
TRANSCRIPTION_MIN_AVG_LOGPROB = float(os.getenv('TRANSCRIPTION_MIN_AVG_LOGPROB', '-0.80'))
TRANSCRIPTION_MIN_REASON_CHARS = int(os.getenv('TRANSCRIPTION_MIN_REASON_CHARS', '6'))
TRANSCRIPTION_MIN_REASON_WORDS = int(os.getenv('TRANSCRIPTION_MIN_REASON_WORDS', '2'))
TRANSCRIPTION_AUTO_REASON_ENABLED = os.getenv('TRANSCRIPTION_AUTO_REASON_ENABLED', '0').strip().lower() not in {'0', 'false', 'no', 'off'}
# No prompt / hotwords by default: on machine noise Whisper copies the prompt's vocabulary into the
# transcript (e.g. "ब्रेकडाउन स्टूल लीकेज प्रॉब्लम..." repeated for 30 minutes), so a domain word list
# makes the report look plausible but wrong. Set these only after testing on real recordings.
TRANSCRIPTION_INITIAL_PROMPT = os.getenv('TRANSCRIPTION_INITIAL_PROMPT', '').strip()
TRANSCRIPTION_HOTWORDS = os.getenv('TRANSCRIPTION_HOTWORDS', '').strip()
# 'roman' = Hinglish (e.g. "Machine band hai"), 'devanagari' = Hindi script as Whisper wrote it
TRANSCRIPTION_OUTPUT_SCRIPT = os.getenv('TRANSCRIPTION_OUTPUT_SCRIPT', 'roman').strip().lower()
# Shop terms snapped to their spelling after decoding ("Gay polis" -> "Die polish"). Unlike a prompt
# this cannot invent words on noise. Extra plant terms: comma-separated; '0' turns correction off.
TRANSCRIPTION_VOCABULARY = os.getenv('TRANSCRIPTION_VOCABULARY', '').strip()
SHOP_TERMS = None if TRANSCRIPTION_VOCABULARY == '0' else parse_shop_terms(TRANSCRIPTION_VOCABULARY)
os.environ.setdefault('HF_HOME', str(TRANSCRIPTION_MODEL_CACHE / 'hf_home'))
os.environ.setdefault('HF_HUB_CACHE', str(TRANSCRIPTION_MODEL_CACHE / 'hf_hub'))
KNOWN_FFMPEG_PATHS = [
    Path.home() / 'AppData' / 'Local' / 'Microsoft' / 'WinGet' / 'Packages' / 'Gyan.FFmpeg_Microsoft.Winget.Source_8wekyb3d8bbwe' / 'ffmpeg-8.1.2-full_build' / 'bin' / 'ffmpeg.exe',
]


def ffmpeg_executable() -> str | None:
    configured_path = os.getenv('FFMPEG_PATH')
    if configured_path and Path(configured_path).exists():
        return configured_path
    ffmpeg_path = shutil.which('ffmpeg')
    if ffmpeg_path:
        return ffmpeg_path
    for path in KNOWN_FFMPEG_PATHS:
        if path.exists():
            return str(path)
    return None


_RTSP_TIMEOUT_FLAG: dict[str, str] = {}


def rtsp_timeout_args(ffmpeg_path: str, seconds: float = RTSP_SOCKET_TIMEOUT_SECONDS) -> list[str]:
    """Input options that make ffmpeg exit when the camera stops sending data.

    FFmpeg 5+ uses -timeout (microseconds) for RTSP socket I/O; FFmpeg 4.x calls it -stimeout
    (there -timeout means "listen", which would break the connection).
    """
    if seconds <= 0:
        return []
    flag = _RTSP_TIMEOUT_FLAG.get(ffmpeg_path)
    if flag is None:
        flag = '-timeout'
        try:
            version = subprocess.run(
                [ffmpeg_path, '-hide_banner', '-version'],
                capture_output=True, text=True, timeout=10,
            ).stdout
            match = re.search(r'ffmpeg version n?(\d+)\.', version)
            if match and int(match.group(1)) < 5:
                flag = '-stimeout'
        except Exception:
            pass
        _RTSP_TIMEOUT_FLAG[ffmpeg_path] = flag
    return [flag, str(int(seconds * 1_000_000))]


def ffprobe_executable() -> str | None:
    configured_path = os.getenv('FFPROBE_PATH')
    if configured_path and Path(configured_path).exists():
        return configured_path
    ffprobe_path = shutil.which('ffprobe')
    if ffprobe_path:
        return ffprobe_path
    ffmpeg_path = ffmpeg_executable()
    if ffmpeg_path:
        sibling = Path(ffmpeg_path).with_name('ffprobe.exe')
        if sibling.exists():
            return str(sibling)
    return None


class CameraRequest(BaseModel):
    ip: str
    http_port: int = 80
    rtsp_port: int = 554
    username: str
    password: str
    channel: int = 1
    rtsp_path: str | None = None
    start_at: str | None = None
    end_at: str | None = None


class DownloadRequest(CameraRequest):
    file_path: str


class RecordingRequest(CameraRequest):
    storage_root: str = DEFAULT_STORAGE_ROOT
    max_record_seconds: int = MAX_GATE_RECORD_SECONDS
    # seconds of video kept from the start of a stop; 0 = same as max_record_seconds (old behaviour)
    video_max_seconds: int = 0
    event_type: str = 'minor_stoppage'
    capture_video: bool = True
    capture_breakdown_video: bool = True


class PlcMonitorRequest(RecordingRequest):
    plc_host: str = '192.168.117.201'
    plc_port: int = 1026
    plc_device: str = 'M'
    gate_open_addresses: list[int | str] = ['810']
    gate_close_addresses: list[int | str] = ['810']
    gate_open_when: bool = True
    gate_close_when: bool = False
    poll_seconds: float = 1.0
    max_record_seconds: int = MAX_GATE_RECORD_SECONDS


class HelperSettings(BaseModel):
    ip: str = DEFAULT_CAMERA_IP
    http_port: int = 80
    rtsp_port: int = 554
    username: str = DEFAULT_CAMERA_USER
    password: str = DEFAULT_CAMERA_PASSWORD
    channel: int = 1
    rtsp_path: str | None = None
    storage_root: str = DEFAULT_STORAGE_ROOT
    public_helper_url: str | None = None
    capture_video: bool = True
    capture_breakdown_video: bool = True
    plc_enabled: bool = True
    plc_host: str = '192.168.117.201'
    plc_port: int = 1026
    plc_device: str = 'M'
    plc_address: str = '810'
    max_record_seconds: int = MAX_GATE_RECORD_SECONDS
    # seconds of video kept from the start of a stop; 0 = same as max_record_seconds
    video_max_seconds: int = 0


class RecordingIndexRequest(BaseModel):
    storage_root: str = DEFAULT_STORAGE_ROOT
    start_at: str | None = None
    end_at: str | None = None
    event_type: str | None = None
    shift: str | None = None
    duration_filter: str | None = None
    machine: str | None = None
    public_helper_url: str | None = None
    page: int = 1
    page_size: int = 50


class ReasonRequest(BaseModel):
    storage_root: str = DEFAULT_STORAGE_ROOT
    category: str
    reason: str


class RecordingReasonRequest(BaseModel):
    storage_root: str = DEFAULT_STORAGE_ROOT
    file_path: str | None = None
    event_started_at: str | None = None
    event_type: str
    reason: str
    note: str | None = None
    submitted_by: str | None = 'Admin'
    status: str | None = None
    manual_transcript: str | None = None


DEFAULT_REASON_OPTIONS = {
    'minor_stoppage': [
        'Material loading delay',
        'Operator checking machine',
        'Quality inspection',
        'Mould cleaning',
        'Minor adjustment',
        'Safety door opened',
    ],
    'breakdown': [
        'Mechanical breakdown',
        'Electrical fault',
        'Hydraulic issue',
        'Machine alarm',
        'Utility issue',
        'Maintenance intervention',
    ],
}


_RECORDING_STATE_TEMPLATE = {
    'running': False,
    'path': None,
    'started_at': None,
    'ended_at': None,
    'duration_seconds': None,
    'error': None,
    'frames': 0,
    'url': None,
    'metadata_path': None,
    'event_type': None,
    'event_started_at': None,
    'event_ended_at': None,
    'event_duration_seconds': None,
    'auto_stopped': False,
    'transcript': None,
    'transcript_status': None,
    'transcript_error': None,
    'transcribed_at': None,
}
_PLC_STATE_TEMPLATE = {
    # off until a camera is set to Auto (or the old single-camera setup starts it)
    'enabled': False,
    'capture_video': True,
    'capture_breakdown_video': True,
    'running': False,
    'plc_host': None,
    'plc_port': None,
    'plc_device': None,
    'gate_open_addresses': [],
    'gate_close_addresses': [],
    'gate_open_when': None,
    'gate_close_when': None,
    'max_record_seconds': MAX_GATE_RECORD_SECONDS,
    'video_max_seconds': MAX_GATE_RECORD_SECONDS,
    'gate_open': False,
    'gate_close': False,
    'machine_state': None,
    'machine_state_started_at': None,
    'machine_state_duration_seconds': 0,
    'current_event_type': None,
    'current_event_started_at': None,
    'current_event_duration_seconds': None,
    'last_gate_opened_at': None,
    'last_gate_closed_at': None,
    'last_action': None,
    'last_read_at': None,
    'last_successful_read_at': None,
    'consecutive_read_failures': 0,
    'last_error': None,
    'open_values': {},
    'close_values': {},
}


# ---- One recorder and one PLC monitor per camera ---------------------------------------------
# Every camera (key "cam:<hierarchy id>") has its own recording state, FFmpeg process and PLC
# monitor, so a breakdown on one machine never shows on, or blocks, another camera.
# Request handlers pick the camera from the ?camera_id= query parameter (CameraContextMiddleware);
# worker threads inherit it. Code that has no camera (old single-camera calls) uses "default",
# which is the camera configured in helper_settings.json.

_CAMERA_KEY: contextvars.ContextVar[str] = contextvars.ContextVar('camera_key', default='default')
_DEFAULT_CAMERA_KEY = {'key': 'default'}


class CameraSession:
    def __init__(self, key: str):
        self.key = key
        self.recording_state: dict = copy.deepcopy(_RECORDING_STATE_TEMPLATE)
        self.recording_stop_event = threading.Event()
        self.recording_thread: threading.Thread | None = None
        self.recording_process: subprocess.Popen | None = None
        self.plc_monitor_state: dict = copy.deepcopy(_PLC_STATE_TEMPLATE)
        self.plc_monitor_stop_event = threading.Event()
        self.plc_monitor_thread: threading.Thread | None = None
        # one start at a time per camera (status polls, Settings save and camera edits can overlap)
        self.start_lock = threading.RLock()


_CAMERA_SESSIONS: dict[str, CameraSession] = {}
_CAMERA_SESSIONS_LOCK = threading.Lock()


def resolve_camera_key(key: str | None = None) -> str:
    key = key or _CAMERA_KEY.get()
    return _DEFAULT_CAMERA_KEY['key'] if key == 'default' else key


def camera_session(key: str | None = None) -> CameraSession:
    resolved = resolve_camera_key(key)
    with _CAMERA_SESSIONS_LOCK:
        session = _CAMERA_SESSIONS.get(resolved)
        if session is None:
            session = _CAMERA_SESSIONS[resolved] = CameraSession(resolved)
        return session


def all_camera_sessions() -> list[CameraSession]:
    with _CAMERA_SESSIONS_LOCK:
        return list(_CAMERA_SESSIONS.values())


def camera_key_for(camera_id: int | str) -> str:
    return f'cam:{int(camera_id)}'


def camera_id_from_key(key: str | None = None) -> int | None:
    resolved = resolve_camera_key(key)
    return int(resolved[4:]) if resolved.startswith('cam:') and resolved[4:].isdigit() else None


@contextlib.contextmanager
def camera_context(key: str):
    token = _CAMERA_KEY.set(key)
    try:
        yield camera_session(key)
    finally:
        _CAMERA_KEY.reset(token)


def context_thread(target, *args, **kwargs) -> threading.Thread:
    """A thread that keeps the caller's camera (threads do not inherit context variables)."""
    ctx = contextvars.copy_context()
    return threading.Thread(target=ctx.run, args=(target, *args), **kwargs)


class _CameraStateProxy(MutableMapping):
    """Module-level recording_state / plc_monitor_state that point at the current camera's dict."""

    def __init__(self, attr: str):
        self._attr = attr

    def _data(self) -> dict:
        return getattr(camera_session(), self._attr)

    def __getitem__(self, key):
        return self._data()[key]

    def __setitem__(self, key, value):
        self._data()[key] = value

    def __delitem__(self, key):
        del self._data()[key]

    def __iter__(self):
        return iter(list(self._data()))

    def __len__(self):
        return len(self._data())

    def get(self, key, default=None):
        return self._data().get(key, default)

    def update(self, *args, **kwargs):
        self._data().update(*args, **kwargs)

    def snapshot(self) -> dict:
        return dict(self._data())


class _CameraEventProxy:
    """recording_stop_event / plc_monitor_stop_event of the current camera."""

    def __init__(self, attr: str):
        self._attr = attr

    def __getattr__(self, name):
        return getattr(getattr(camera_session(), self._attr), name)


recording_state = _CameraStateProxy('recording_state')
plc_monitor_state = _CameraStateProxy('plc_monitor_state')
recording_stop_event = _CameraEventProxy('recording_stop_event')
plc_monitor_stop_event = _CameraEventProxy('plc_monitor_stop_event')

shared_camera_lock = threading.Lock()
shared_camera_stop_event = threading.Event()
shared_camera_thread: threading.Thread | None = None
shared_camera_state = {
    'key': None,
    'worker_id': 0,
    'running': False,
    'url': None,
    'raw_url': None,
    'frame': None,
    'frame_jpeg': None,
    'frame_at': None,
    'width': None,
    'height': None,
    'fps': RECORDING_TARGET_FPS,
    'last_error': None,
}


def camera_base_url(ip: str, port: int) -> str:
    if int(port) == 443:
        return f'https://{ip}:443'
    port_text = '' if port == 80 else f':{port}'
    return f'http://{ip}{port_text}'


def camera_base_url_candidates(ip: str, port: int) -> list[str]:
    primary = camera_base_url(ip, port)
    candidates = [primary]
    if int(port) == 80:
        candidates.append(f'https://{ip}:443')
    elif int(port) == 443:
        candidates.append(f'http://{ip}')
    return candidates


def compact_json(data: dict) -> str:
    return json.dumps(data, separators=(',', ':'))


def cpapi_post(http: requests.Session, base_url: str, body: dict, endpoint: str = '/cpapi2') -> dict:
    payload = compact_json(body)
    response = http.post(
        f'{base_url}{endpoint}',
        data=payload,
        headers={
            'Content-Type': 'application/json',
            'ETag': hashlib.sha256(payload.encode()).hexdigest(),
        },
        timeout=20,
        verify=False,
    )
    response.raise_for_status()
    return response.json()


def cp_hash(name: str, value: str) -> str:
    data = value.encode()
    if name.endswith('512'):
        return hashlib.sha512(data).hexdigest().lower()
    if name.endswith('256'):
        return hashlib.sha256(data).hexdigest().lower()
    return hashlib.md5(data).hexdigest().lower()


def build_login_params(username: str, password: str, challenge: dict) -> tuple[str, dict]:
    params = challenge.get('params', {})
    realm = params.get('realm', '')
    random_value = params.get('random', '')
    encryption = params.get('encryption', 'Default')
    authority_types = params.get('authorityType') or []
    selected_authority = next(
        (item for suffix in ('512', '256') for item in authority_types if item.endswith(suffix)),
        None,
    )

    if selected_authority:
        qop = (params.get('qop') or ['auth'])[0]
        cnonce = secrets.token_hex(16)
        nc = '00000001'
        first = cp_hash(selected_authority, f'{username}:{realm}:{password}')
        digest_input = ':'.join([random_value, nc, cnonce, qop])
        method_digest = cp_hash(selected_authority, 'user.signin():/')
        hashed_password = cp_hash(selected_authority, f'{first}:{digest_input}:{method_digest}')
        return hashed_password, {
            'authorityType': selected_authority,
            'cnonce': cnonce,
            'nc': nc,
            'request-uri': '/',
            'qop': qop,
            'opaque': params.get('opaque', ''),
        }

    first = hashlib.md5(f'{username}:{realm}:{password}'.encode()).hexdigest()
    hashed_password = hashlib.md5(f'{username}:{random_value}:{first}'.encode()).hexdigest()
    return hashed_password, {
        'realm': realm,
        'random': random_value,
        'passwordType': 'Default',
        'authorityType': encryption,
    }


def login(base_url: str, username: str, password: str) -> tuple[requests.Session, int | str]:
    http = requests.Session()
    challenge = cpapi_post(
        http,
        base_url,
        {
            'method': 'user.signin',
            'params': {'userName': username, 'password': '', 'clientType': 'Web5.0'},
            'id': 1,
        },
        endpoint='/cpapi2_Login',
    )
    session_id = challenge.get('session')
    if not session_id:
        raise RuntimeError(f'Login challenge failed: {challenge}')

    hashed_password, extra_params = build_login_params(username, password, challenge)
    login_result = cpapi_post(
        http,
        base_url,
        {
            'method': 'user.signin',
            'params': {
                'userName': username,
                'password': hashed_password,
                'clientType': 'Web5.0',
                **extra_params,
            },
            'id': 2,
            'session': session_id,
        },
        endpoint='/cpapi2_Login',
    )
    if not login_result.get('result'):
        error = login_result.get('error', {})
        message = error.get('message') or 'Login rejected by camera'
        code = error.get('code')
        params = login_result.get('params') or {}
        lock_seconds = params.get('remainLockSecond')
        remain_times = params.get('remainLoginTimes')
        details = [message]
        if code is not None:
            details.append(f'code={code}')
        if lock_seconds is not None:
            details.append(f'remainLockSecond={lock_seconds}')
        if remain_times is not None:
            details.append(f'remainLoginTimes={remain_times}')
        details.append(f'raw={login_result}')
        error = '; '.join(details)
        raise RuntimeError(f'Login failed: {error}')
    return http, login_result.get('session', session_id)


def login_camera(ip: str, port: int, username: str, password: str) -> tuple[requests.Session, int | str, str]:
    errors: list[str] = []
    for base_url in camera_base_url_candidates(ip, port):
        try:
            http, session_id = login(base_url, username, password)
            return http, session_id, base_url
        except Exception as exc:
            errors.append(f'{base_url}: {exc}')
    raise RuntimeError('; '.join(errors))


def rpc(http: requests.Session, base_url: str, session_id: int | str, method: str, params=None, object_id=None, request_id: int = 10):
    body = {'method': method, 'params': params, 'id': request_id, 'session': session_id}
    if object_id is not None:
        body['object'] = object_id
    result = cpapi_post(http, base_url, body)
    if not result.get('result'):
        error = result.get('error', {}).get('message', result)
        raise RuntimeError(f'{method} failed: {error}')
    return result.get('params', result)


def normalize_rtsp_path(path: str | None, channel_no: int) -> str | None:
    if not path:
        return None
    normalized = path.strip()
    if not normalized:
        return None
    normalized = normalized.replace('<IP Address>', '{ip}')
    normalized = normalized.replace('<Username>', '{username}')
    normalized = normalized.replace('<Password>', '{password}')
    normalized = normalized.replace('{channel}', str(channel_no))
    normalized = normalized.replace('<channel>', str(channel_no))
    return normalized


def rtsp_urls(ip: str, port: int, username: str, password: str, channel_no: int, rtsp_path: str | None = None) -> list[str]:
    safe_user = quote(username, safe='')
    safe_password = quote(password, safe='')
    host = f'{ip}:{port}'
    credential_pairs = [(safe_user, safe_password)]
    if (safe_user, safe_password) != (username, password):
        credential_pairs.append((username, password))
    custom_path = normalize_rtsp_path(rtsp_path, channel_no)
    paths = [
        f'/video/live?channel={channel_no}&subtype=0',
        f'/video/live?channel={channel_no}&subtype=1',
        f'/video/live?channel={channel_no}&subtype=0&proto=Private3',
        f'/video/live?channel={channel_no}&subtype=1&proto=Private3',
        f'/live/realmonitor.xav?channel={channel_no}&subtype=0',
        f'/live/realmonitor.xav?channel={channel_no}&subtype=1',
        f'/cam/realmonitor?channel={channel_no}&subtype=0',
        f'/cam/realmonitor?channel={channel_no}&subtype=1',
        f'/Streaming/Channels/{channel_no}01',
        f'/streaming/channels/{channel_no}01',
        '/h264',
        '/ch0_0.h264',
    ]
    if custom_path:
        if custom_path.startswith('rtsp://') or custom_path.startswith('rtsps://'):
            return [
                custom_path.format(
                    username=safe_user,
                    password=safe_password,
                    ip=ip,
                    port=port,
                    channel=channel_no,
                )
            ]
        if not custom_path.startswith('/'):
            custom_path = f'/{custom_path}'
        paths = [custom_path, *[path for path in paths if path != custom_path]]
    schemes = ['rtsps', 'rtsp'] if int(port) == 443 else ['rtsp']
    return [f'{scheme}://{user}:{secret}@{host}{path}' for scheme in schemes for user, secret in credential_pairs for path in paths]


def live_preview_rtsp_path(rtsp_path: str | None, channel_no: int) -> str | None:
    target_path = LIVE_PREVIEW_RTSP_PATH or rtsp_path or f'/video/live?channel={channel_no}&subtype=0'
    normalized = normalize_rtsp_path(target_path, channel_no)
    if normalized:
        if 'subtype=1' in normalized:
            normalized = normalized.replace('subtype=1', 'subtype=0')
        return normalized
    return f'/video/live?channel={channel_no}&subtype=0'


def open_rtsp_capture(url: str, timeout_ms: int = 5000):
    capture = cv2.VideoCapture()
    capture.set(cv2.CAP_PROP_BUFFERSIZE, 1)
    capture.set(cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, timeout_ms)
    capture.set(cv2.CAP_PROP_READ_TIMEOUT_MSEC, min(timeout_ms, 2000))
    capture.open(url, cv2.CAP_FFMPEG)
    return capture


def prepare_live_preview_frame(frame):
    if frame is None:
        return None
    height, width = frame.shape[:2]
    if width <= LIVE_PREVIEW_MAX_WIDTH:
        return frame
    output_height = max(int(height * (LIVE_PREVIEW_MAX_WIDTH / width)), 1)
    return cv2.resize(frame, (LIVE_PREVIEW_MAX_WIDTH, output_height), interpolation=cv2.INTER_AREA)


def placeholder_jpeg(text: str = 'Camera reconnecting'):
    frame = np.zeros((720, 1280, 3), dtype=np.uint8)
    frame[:] = (10, 7, 4)
    cv2.putText(frame, text, (420, 350), cv2.FONT_HERSHEY_SIMPLEX, 1.0, (210, 220, 235), 2, cv2.LINE_AA)
    ok, encoded = cv2.imencode('.jpg', frame, [int(cv2.IMWRITE_JPEG_QUALITY), 82])
    return encoded.tobytes() if ok else b''


def shared_camera_key(ip: str, rtsp_port: int, username: str, password: str, channel: int, rtsp_path: str | None = None) -> tuple:
    return (ip, int(rtsp_port), username, password, int(channel), normalize_rtsp_path(rtsp_path, channel))


def shared_camera_worker(
    worker_id: int,
    ip: str,
    rtsp_port: int,
    username: str,
    password: str,
    channel: int,
    rtsp_path: str | None = None,
):
    key = shared_camera_key(ip, rtsp_port, username, password, channel, rtsp_path)
    process = None

    def is_current_worker() -> bool:
        with shared_camera_lock:
            return shared_camera_state.get('worker_id') == worker_id

    def stop_process():
        nonlocal process
        if process and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
        process = None

    try:
        with shared_camera_lock:
            if shared_camera_state.get('worker_id') != worker_id:
                return
            shared_camera_state.update({'key': key, 'running': True, 'last_error': None})
        consecutive_failures = 0
        while not shared_camera_stop_event.is_set():
            if not is_current_worker():
                break
            if not tcp_reachable(ip, rtsp_port, timeout=1.5):
                with shared_camera_lock:
                    if shared_camera_state.get('worker_id') == worker_id:
                        shared_camera_state['last_error'] = (
                            f'Camera RTSP port {ip}:{rtsp_port} is not reachable from the helper PC. '
                            'Check camera IP, VLAN/subnet route, firewall, and RTSP service.'
                        )
                time.sleep(2.0)
                continue

            ffmpeg_path = ffmpeg_executable()
            urls = rtsp_urls(ip, rtsp_port, username, password, channel, live_preview_rtsp_path(rtsp_path, channel))
            if not ffmpeg_path:
                with shared_camera_lock:
                    if shared_camera_state.get('worker_id') == worker_id:
                        shared_camera_state['last_error'] = 'FFmpeg is required for low-latency live preview.'
                time.sleep(2.0)
                continue

            opened_any = False
            for url in urls:
                if not is_current_worker() or shared_camera_stop_event.is_set():
                    break
                command = [
                    ffmpeg_path,
                    '-nostdin',
                    '-hide_banner',
                    '-loglevel',
                    'error',
                    '-threads',
                    '1',
                    '-rtsp_transport',
                    LIVE_RTSP_TRANSPORT,
                    '-fflags',
                    '+genpts+nobuffer+discardcorrupt',
                    '-flags',
                    'low_delay',
                    '-probesize',
                    '1024',
                    '-analyzeduration',
                    '100000',
                    '-max_delay',
                    '500000',
                    '-use_wallclock_as_timestamps',
                    '1',
                    *rtsp_timeout_args(ffmpeg_path),
                    '-i',
                    url,
                    '-an',
                    '-threads',
                    '1',
                    '-vf',
                    f'scale=min({LIVE_PREVIEW_MAX_WIDTH}\\,iw):-2,fps={LIVE_PREVIEW_TARGET_FPS:g}',
                    '-q:v',
                    str(max(2, min(8, int(round((100 - LIVE_PREVIEW_JPEG_QUALITY) / 6))))),
                    '-f',
                    'image2pipe',
                    '-vcodec',
                    'mjpeg',
                    'pipe:1',
                ]
                with shared_camera_lock:
                    if shared_camera_state.get('worker_id') == worker_id:
                        shared_camera_state.update(
                            {
                                'url': hide_secret(url, password),
                                'raw_url': url,
                                'fps': LIVE_PREVIEW_TARGET_FPS,
                                'last_error': None,
                            }
                        )
                process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
                opened_any = True
                buffer = bytearray()
                last_frame_at = time.monotonic()
                progress = {'frame_at': last_frame_at, 'frames': 0}

                # os.read() below blocks while ffmpeg is alive, so the stall checks in the read loop
                # never run if the camera goes silent. Kill ffmpeg from outside; the read then
                # returns EOF and the outer loop reconnects.
                def stall_watchdog(proc=process, state=progress):
                    while proc.poll() is None:
                        if time.monotonic() - state['frame_at'] > LIVE_PREVIEW_STALL_SECONDS:
                            try:
                                proc.kill()
                            except Exception:
                                pass
                            return
                        time.sleep(1.0)

                threading.Thread(target=stall_watchdog, daemon=True, name=f'live-preview-watchdog-{worker_id}').start()
                curr_w = None
                curr_h = None
                try:
                    while process.stdout and process.poll() is None and not shared_camera_stop_event.is_set() and is_current_worker():
                        chunk = os.read(process.stdout.fileno(), 65536)
                        if not chunk:
                            if time.monotonic() - last_frame_at > 8.0:
                                break
                            time.sleep(0.02)
                            continue
                        buffer.extend(chunk)
                        while True:
                            start = buffer.find(b'\xff\xd8')
                            end = buffer.find(b'\xff\xd9', start + 2) if start >= 0 else -1
                            if start < 0:
                                if len(buffer) > 1024 * 1024:
                                    del buffer[:-2]
                                break
                            if end < 0:
                                if start:
                                    del buffer[:start]
                                break
                            jpg = bytes(buffer[start:end + 2])
                            del buffer[:end + 2]
                            last_frame_at = time.monotonic()
                            progress['frame_at'] = last_frame_at
                            progress['frames'] += 1

                            # Cache width/height once without continuous full-frame cv2.imdecode
                            if curr_w is None or curr_h is None:
                                img = cv2.imdecode(np.frombuffer(jpg, dtype=np.uint8), cv2.IMREAD_COLOR)
                                if img is not None:
                                    curr_h, curr_w = img.shape[:2]

                            with shared_camera_lock:
                                if shared_camera_state.get('worker_id') == worker_id:
                                    shared_camera_state.update(
                                        {
                                            'frame_jpeg': jpg,
                                            'frame_at': last_frame_at,
                                            'width': curr_w or shared_camera_state.get('width'),
                                            'height': curr_h or shared_camera_state.get('height'),
                                            'last_error': None,
                                        }
                                    )
                        if time.monotonic() - last_frame_at > 8.0:
                            break
                finally:
                    stop_process()
                if not shared_camera_stop_event.is_set() and is_current_worker():
                    with shared_camera_lock:
                        if shared_camera_state.get('worker_id') == worker_id:
                            shared_camera_state['last_error'] = 'Live preview reconnecting.'
                if opened_any:
                    # Back off when ffmpeg exits without a single frame (wrong password, camera
                    # busy/locked). Retrying every few hundred ms makes the camera lock the account.
                    if progress['frames'] > 0:
                        consecutive_failures = 0
                        retry_delay = 0.25
                    else:
                        consecutive_failures += 1
                        retry_delay = min(60.0, 2.0 ** min(consecutive_failures, 6))
                    shared_camera_stop_event.wait(retry_delay)
                    break
    finally:
        stop_process()
        with shared_camera_lock:
            if shared_camera_state.get('worker_id') == worker_id:
                shared_camera_state['running'] = False


def ensure_shared_camera_worker(ip: str, rtsp_port: int, username: str, password: str, channel: int, rtsp_path: str | None = None):
    global shared_camera_thread
    key = shared_camera_key(ip, rtsp_port, username, password, channel, rtsp_path)
    with shared_camera_lock:
        current_key = shared_camera_state.get('key')
        running = bool(shared_camera_state.get('running'))
        last_progress_at = shared_camera_state.get('frame_at') or shared_camera_state.get('started_at')
    # A worker thread can be alive but stuck; only reuse it while it is still delivering frames.
    stalled = bool(last_progress_at) and time.monotonic() - float(last_progress_at) > SHARED_WORKER_RESTART_SECONDS
    if running and current_key == key and shared_camera_thread and shared_camera_thread.is_alive() and not stalled:
        return
    if running and shared_camera_thread and shared_camera_thread.is_alive():
        shared_camera_stop_event.set()
        shared_camera_thread.join(timeout=3)
    shared_camera_stop_event.clear()
    with shared_camera_lock:
        worker_id = int(shared_camera_state.get('worker_id') or 0) + 1
        shared_camera_state.update(
            {
                'key': key,
                'worker_id': worker_id,
                'running': False,
                'url': None,
                'raw_url': None,
                'frame': None,
                'frame_jpeg': None,
                'frame_at': None,
                'started_at': time.monotonic(),
                'width': None,
                'height': None,
                'fps': RECORDING_TARGET_FPS,
                'last_error': 'Camera stream starting.',
            }
        )
    shared_camera_thread = threading.Thread(
        target=shared_camera_worker,
        args=(worker_id, ip, rtsp_port, username, password, channel, rtsp_path),
        daemon=True,
    )
    shared_camera_thread.start()


def latest_shared_frame(max_age_seconds: float = 2.0, include_frame_at: bool = False):
    with shared_camera_lock:
        frame = shared_camera_state.get('frame')
        frame_jpeg = shared_camera_state.get('frame_jpeg')
        frame_at = shared_camera_state.get('frame_at')
        url = shared_camera_state.get('url')
        fps = shared_camera_state.get('fps') or RECORDING_TARGET_FPS
    if frame_at is None or time.monotonic() - float(frame_at) > max_age_seconds:
        return (None, url, fps, frame_at) if include_frame_at else (None, url, fps)
    if frame is None and frame_jpeg:
        frame = cv2.imdecode(np.frombuffer(frame_jpeg, dtype=np.uint8), cv2.IMREAD_COLOR)
        with shared_camera_lock:
            shared_camera_state['frame'] = frame
    if frame is None:
        return (None, None, fps, frame_at) if include_frame_at else (None, None, fps)
    copied = frame.copy()
    return (copied, url, fps, float(frame_at)) if include_frame_at else (copied, url, fps)


def latest_shared_jpeg(max_age_seconds: float = 2.0, include_frame_at: bool = False):
    with shared_camera_lock:
        frame_jpeg = shared_camera_state.get('frame_jpeg')
        frame_at = shared_camera_state.get('frame_at')
        url = shared_camera_state.get('url')
        fps = shared_camera_state.get('fps') or LIVE_PREVIEW_TARGET_FPS
    if not frame_jpeg or frame_at is None:
        return (None, None, fps, frame_at) if include_frame_at else (None, None, fps)
    if time.monotonic() - float(frame_at) > max_age_seconds:
        return (None, url, fps, frame_at) if include_frame_at else (None, url, fps)
    return (bytes(frame_jpeg), url, fps, float(frame_at)) if include_frame_at else (bytes(frame_jpeg), url, fps)


def latest_shared_rtsp_url(max_age_seconds: float = 10.0) -> str | None:
    with shared_camera_lock:
        raw_url = shared_camera_state.get('raw_url')
        frame_at = shared_camera_state.get('frame_at')
    if not raw_url or not frame_at:
        return None
    if time.monotonic() - float(frame_at) > max_age_seconds:
        return None
    return raw_url


def primary_rtsp_url(ip: str, rtsp_port: int, username: str, password: str, channel: int, rtsp_path: str | None = None) -> str:
    return rtsp_urls(ip, rtsp_port, username, password, channel, rtsp_path)[0]


def media_file_has_audio(path: Path) -> bool:
    ffprobe_path = ffprobe_executable()
    if not ffprobe_path or not path.exists():
        return False
    result = subprocess.run(
        [
            ffprobe_path,
            '-v',
            'error',
            '-select_streams',
            'a:0',
            '-show_entries',
            'stream=codec_type',
            '-of',
            'csv=p=0',
            str(path),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        timeout=30,
    )
    return result.returncode == 0 and 'audio' in result.stdout.lower()


def snapshot_urls(ip: str, port: int, channel_no: int) -> list[str]:
    urls: list[str] = []
    for base in camera_base_url_candidates(ip, port):
        urls.extend([
            f'{base}/cgi-bin/snapshot.cgi?channel={channel_no}',
            f'{base}/cgi-bin/snapshot.cgi?channel={channel_no - 1}',
            f'{base}/snapshot.jpg',
            f'{base}/ISAPI/Streaming/channels/{channel_no}01/picture',
        ])
    return urls


def plc_candidate_ports(primary_port: int | str | None) -> list[int]:
    ports = []
    try:
        ports.append(int(primary_port or PLC_FAILOVER_PORTS[0]))
    except (TypeError, ValueError):
        pass
    for port in PLC_FAILOVER_PORTS:
        if int(port) not in ports:
            ports.append(int(port))
    return ports


def read_plc_addresses(request: PlcMonitorRequest, addresses: list[int | str], port: int | None = None) -> tuple[dict[str, bool], list[str]]:
    values = {}
    errors = []
    read_port = int(port if port is not None else request.plc_port)
    for address in addresses:
        address_text = str(address).strip().upper()
        key = address_text if address_text.startswith(request.plc_device.upper()) else f'{request.plc_device.upper()}{address_text}'
        try:
            values[key] = slmp_read_m_bit(request.plc_host, read_port, request.plc_device, address)
        except Exception as exc:
            try:
                values[key] = slmp_read_m_bit(request.plc_host, read_port, request.plc_device, address)
            except Exception as retry_exc:
                errors.append(f'{request.plc_host}:{read_port} {retry_exc}')
    return values, errors


def read_plc_failover(request: PlcMonitorRequest) -> tuple[dict[str, bool], dict[str, bool], list[str], int | None]:
    all_errors = []
    open_addresses = [str(address).strip().upper() for address in request.gate_open_addresses]
    close_addresses = [str(address).strip().upper() for address in request.gate_close_addresses]
    same_addresses = open_addresses == close_addresses
    for port in plc_candidate_ports(request.plc_port):
        open_values, open_errors = read_plc_addresses(request, request.gate_open_addresses, port)
        if same_addresses:
            close_values, close_errors = dict(open_values), []
        else:
            close_values, close_errors = read_plc_addresses(request, request.gate_close_addresses, port)
        errors = [*open_errors, *close_errors]
        if (open_values or close_values) and not errors:
            return open_values, close_values, [], port
        if open_values or close_values:
            return open_values, close_values, errors, port
        all_errors.extend(errors)
    return {}, {}, all_errors[-6:], None


def tcp_reachable(host: str, port: int, timeout: float = 1.5) -> bool:
    port_int = int(port)
    if port_int in {5000, 5001, 5002, 5003, 5004}:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.settimeout(timeout)
                test_frame = b'\x50\x00\x00\xff\xff\x03\x00\x0c\x00\x10\x00\x01\x04\x01\x00\x4a\x00\x00\x9c\x01\x00'
                s.sendto(test_frame, (host, port_int))
                resp, _ = s.recvfrom(64)
                if len(resp) >= 11:
                    return True
        except OSError:
            pass
    try:
        with socket.create_connection((host, port_int), timeout=timeout):
            return True
    except OSError:
        pass
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(timeout)
            test_frame = b'\x50\x00\x00\xff\xff\x03\x00\x0c\x00\x10\x00\x01\x04\x01\x00\x4a\x00\x00\x9c\x01\x00'
            s.sendto(test_frame, (host, port_int))
            resp, _ = s.recvfrom(64)
            return len(resp) >= 11
    except OSError:
        return False


def signal_state_label(value: bool) -> str:
    return 'ON' if bool(value) else 'OFF'


def reset_stale_recording_start(max_age_seconds: float = RECORDING_START_STALE_SECONDS) -> bool:
    if not recording_state.get('running') or recording_state.get('path'):
        return False
    started_at = recording_state.get('started_at')
    if not started_at:
        return False
    try:
        age_seconds = (datetime.now() - datetime.fromisoformat(str(started_at))).total_seconds()
    except ValueError:
        return False
    if age_seconds < max_age_seconds:
        return False
    recording_stop_event.set()
    recording_state.update(
        {
            'running': False,
            'ended_at': datetime.now().isoformat(timespec='seconds'),
            'duration_seconds': round(age_seconds, 2),
            'error': 'Recording start timed out before stream opened.',
        }
    )
    return True


def current_recording_age_seconds() -> float | None:
    started_at = recording_state.get('started_at')
    if not started_at:
        return None
    try:
        return (datetime.now() - datetime.fromisoformat(str(started_at))).total_seconds()
    except ValueError:
        return None


def seconds_since_iso(value: object) -> float | None:
    if not value:
        return None
    try:
        return max((datetime.now() - datetime.fromisoformat(str(value))).total_seconds(), 0)
    except ValueError:
        return None


def hide_secret(text: str, password: str) -> str:
    if not password:
        return text
    quoted_password = quote(password, safe='')
    return text.replace(password, '***').replace(quoted_password, '***')



def normalize_storage_root(root_text: str | Path | None) -> str:
    text = str(root_text or '').strip()
    if not text:
        return DEFAULT_STORAGE_ROOT
    if not IS_WINDOWS and (text.startswith(('C:', 'c:', 'D:', 'd:', 'E:', 'e:')) or '\\' in text):
        return LINUX_STORAGE_ROOT
    if IS_WINDOWS and text.startswith('/home/'):
        return WINDOWS_STORAGE_ROOT
    return text


def recording_folder(root_text: str | Path) -> Path:
    root = Path(normalize_storage_root(root_text)).expanduser()
    try:
        root.mkdir(parents=True, exist_ok=True)
        test_path = root / '.write_test'
        test_path.write_text('ok', encoding='utf-8')
        test_path.unlink(missing_ok=True)
    except OSError:
        root = FALLBACK_STORAGE_ROOT
        root.mkdir(parents=True, exist_ok=True)
    return root


def normalized_helper_settings(settings: HelperSettings) -> HelperSettings:
    data = settings.model_dump()
    data['ip'] = str(data.get('ip') or DEFAULT_CAMERA_IP).strip() or DEFAULT_CAMERA_IP
    data['username'] = str(data.get('username') or DEFAULT_CAMERA_USER)
    data['password'] = str(data.get('password') or DEFAULT_CAMERA_PASSWORD)
    data['rtsp_path'] = normalize_rtsp_path(data.get('rtsp_path'), max(int(data.get('channel') or 1), 1))
    data['plc_device'] = str(data.get('plc_device') or 'M').strip().upper() or 'M'
    data['plc_address'] = str(data.get('plc_address') or '810').strip().upper() or '810'
    data['storage_root'] = normalize_storage_root(data.get('storage_root') or DEFAULT_STORAGE_ROOT)
    data['plc_enabled'] = bool(data.get('plc_enabled', True))
    data['http_port'] = max(int(data.get('http_port') or 80), 1)
    data['rtsp_port'] = max(int(data.get('rtsp_port') or 554), 1)
    data['channel'] = max(int(data.get('channel') or 1), 1)
    data['plc_port'] = max(int(data.get('plc_port') or 1026), 1)
    data['max_record_seconds'] = max(int(data.get('max_record_seconds') or MAX_GATE_RECORD_SECONDS), 1)
    data['video_max_seconds'] = max(int(data.get('video_max_seconds') or data['max_record_seconds']), 1)
    return HelperSettings(**data)


def load_helper_settings() -> HelperSettings:
    try:
        for path in (HELPER_SETTINGS_PATH, HELPER_SETTINGS_DEFAULTS_PATH):
            if path.exists():
                return normalized_helper_settings(HelperSettings(**json.loads(path.read_text(encoding='utf-8'))))
    except Exception as exc:
        plc_monitor_state['last_error'] = f'Settings load failed: {exc}'
    return normalized_helper_settings(HelperSettings())


def save_helper_settings(settings: HelperSettings) -> HelperSettings:
    normalized = normalized_helper_settings(settings)
    HELPER_SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(HELPER_SETTINGS_PATH, normalized.model_dump())
    return normalized


def settings_to_plc_request(settings: HelperSettings) -> PlcMonitorRequest:
    # For UBE 850 T-2 (sensor X4A):
    # Safety gate limit switch is Normally Closed (fail-safe NC contact):
    # - Gate CLOSED: interlock switch closed -> X4A = True (1 / ON / 24V)
    # - Gate OPEN: interlock switch broken/open -> X4A = False (0 / OFF / 0V)
    is_x_device = str(settings.plc_device).strip().upper() == 'X'
    gate_open_val = False if is_x_device else True
    gate_close_val = True if is_x_device else False

    return PlcMonitorRequest(
        ip=settings.ip,
        http_port=settings.http_port,
        rtsp_port=settings.rtsp_port,
        username=settings.username,
        password=settings.password,
        channel=settings.channel,
        rtsp_path=settings.rtsp_path,
        storage_root=settings.storage_root,
        capture_video=settings.capture_video,
        capture_breakdown_video=settings.capture_breakdown_video,
        plc_host=settings.plc_host,
        plc_port=settings.plc_port,
        plc_device=settings.plc_device,
        gate_open_addresses=[settings.plc_address],
        gate_close_addresses=[settings.plc_address],
        gate_open_when=gate_open_val,
        gate_close_when=gate_close_val,
        poll_seconds=1.0,
        max_record_seconds=settings.max_record_seconds,
        video_max_seconds=settings.video_max_seconds,
    )


def safe_camera_folder(ip: str, channel: int) -> str:
    camera_part = ''.join(char if char.isalnum() else '-' for char in ip).strip('-')
    return f'{camera_part}_ch{channel:02d}'


def build_recording_paths(root_text: str, ip: str, channel: int, started_at: datetime) -> tuple[Path, Path, Path]:
    root = recording_folder(root_text)
    folder = root / started_at.strftime('%Y') / started_at.strftime('%m') / started_at.strftime('%d') / safe_camera_folder(ip, channel)
    folder.mkdir(parents=True, exist_ok=True)
    stem = f'cpplus_ch{channel:02d}_{started_at:%Y%m%d_%H%M%S}'
    temp_path = folder / f'{stem}_recording.mp4'
    final_path = folder / f'{stem}.mp4'
    return folder, temp_path, final_path


def compressed_recording_geometry(width: int, height: int) -> tuple[int, int]:
    if width <= 0 or height <= 0:
        return width, height
    if width <= RECORDING_MAX_WIDTH:
        return width - (width % 2), height - (height % 2)
    scale = RECORDING_MAX_WIDTH / float(width)
    target_width = RECORDING_MAX_WIDTH
    target_height = int(round(height * scale))
    target_width -= target_width % 2
    target_height -= target_height % 2
    return max(target_width, 2), max(target_height, 2)


def prepare_recording_frame(frame, output_width: int, output_height: int):
    if frame is None:
        return None
    height, width = frame.shape[:2]
    if width == output_width and height == output_height:
        return frame
    return cv2.resize(frame, (output_width, output_height), interpolation=cv2.INTER_AREA)


def metadata_path_for(video_path: Path) -> Path:
    return video_path.with_suffix('.json')


def atomic_write_json(path: Path, payload: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile('w', encoding='utf-8', delete=False, dir=path.parent, suffix='.tmp') as tmp:
        json.dump(payload, tmp, indent=2)
        tmp.write('\n')
        temp_name = tmp.name
    Path(temp_name).replace(path)


def index_db_path(storage_root: str | Path) -> Path:
    root = recording_folder(str(storage_root))
    return root / 'recording_index.db'


def init_recording_index(storage_root: str | Path) -> Path:
    db_path = index_db_path(storage_root)
    with get_db_connection() as connection:
        cursor = PrefixCursor(connection.cursor())
        cursor.execute(
            """
            IF NOT EXISTS (SELECT * FROM sysobjects WHERE name='recordings' and xtype='U')
              CREATE TABLE recordings (
                id INT PRIMARY KEY IDENTITY(1,1),
                file_path NVARCHAR(450) NOT NULL UNIQUE,
                file_name NVARCHAR(MAX) NOT NULL,
                metadata_path NVARCHAR(MAX),
                storage_root NVARCHAR(MAX) NOT NULL,
                camera_ip NVARCHAR(255),
                channel INT,
                started_at NVARCHAR(255),
                ended_at NVARCHAR(MAX),
                duration_seconds FLOAT,
                frames INT,
                file_size BIGINT,
                status NVARCHAR(MAX),
                error NVARCHAR(MAX),
                source_url NVARCHAR(MAX),
                recording_engine NVARCHAR(MAX),
                audio NVARCHAR(MAX),
                event_type NVARCHAR(255),
                event_started_at NVARCHAR(255),
                event_ended_at NVARCHAR(MAX),
                event_duration_seconds FLOAT,
                reason_category NVARCHAR(255),
                reason NVARCHAR(255),
                reason_note NVARCHAR(MAX),
                reason_submitted_by NVARCHAR(MAX),
                reason_submitted_at NVARCHAR(MAX),
                transcript NVARCHAR(MAX),
                transcript_status NVARCHAR(MAX),
                transcript_error NVARCHAR(MAX),
                transcribed_at NVARCHAR(MAX),
                created_at NVARCHAR(MAX) NOT NULL,
                updated_at NVARCHAR(MAX) NOT NULL,
                manual_transcript NVARCHAR(MAX)
            )
            """
        )
        existing_columns = {row[0] for row in cursor.execute("SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_NAME = 'recordings'").fetchall()}
        for column_name, column_type in {
            'event_type': 'NVARCHAR(MAX)',
            'event_started_at': 'NVARCHAR(MAX)',
            'event_ended_at': 'NVARCHAR(MAX)',
            'event_duration_seconds': 'FLOAT',
            'reason_category': 'NVARCHAR(MAX)',
            'reason': 'NVARCHAR(MAX)',
            'reason_note': 'NVARCHAR(MAX)',
            'reason_submitted_by': 'NVARCHAR(MAX)',
            'reason_submitted_at': 'NVARCHAR(MAX)',
            'transcript': 'NVARCHAR(MAX)',
            'transcript_status': 'NVARCHAR(MAX)',
            'transcript_error': 'NVARCHAR(MAX)',
            'transcribed_at': 'NVARCHAR(MAX)',
        }.items():
            if column_name not in existing_columns:
                try:
                    cursor.execute(f"ALTER TABLE recordings ADD COLUMN {column_name} {column_type}")
                except sqlite3.OperationalError as exc:
                    if 'duplicate column name' not in str(exc).lower():
                        raise
        cursor.execute(
            """
            IF NOT EXISTS (SELECT * FROM sysobjects WHERE name='reason_options' and xtype='U')
              CREATE TABLE reason_options (
                id INT PRIMARY KEY IDENTITY(1,1),
                category NVARCHAR(255) NOT NULL,
                reason NVARCHAR(255) NOT NULL,
                active INT NOT NULL DEFAULT 1,
                created_at NVARCHAR(MAX) NOT NULL,
                updated_at NVARCHAR(MAX) NOT NULL,
                manual_transcript NVARCHAR(MAX),
                UNIQUE(category, reason)
            )
            """
        )
        now_text = datetime.now().isoformat(timespec='seconds')
        for category, reasons in DEFAULT_REASON_OPTIONS.items():
            for reason in reasons:
                cursor.execute(
                    """
                    IF NOT EXISTS (SELECT 1 FROM reason_options WHERE category = ? AND reason = ?) INSERT INTO reason_options (category, reason, active, created_at, updated_at)
                    VALUES (?, ?, 1, ?, ?)
                    """,
                    (category, reason, category, reason, now_text, now_text),
                )
        cursor.execute("IF NOT EXISTS (SELECT name FROM sys.indexes WHERE name = 'idx_recordings_started_at') CREATE INDEX idx_recordings_started_at ON recordings(started_at)")
        cursor.execute("IF NOT EXISTS (SELECT name FROM sys.indexes WHERE name = 'idx_recordings_camera') CREATE INDEX idx_recordings_camera ON recordings(camera_ip, channel)")
        cursor.execute("IF NOT EXISTS (SELECT name FROM sys.indexes WHERE name = 'idx_recordings_event_type') CREATE INDEX idx_recordings_event_type ON recordings(event_type)")
        cursor.execute("IF NOT EXISTS (SELECT name FROM sys.indexes WHERE name = 'idx_recordings_reason') CREATE INDEX idx_recordings_reason ON recordings(reason_category, reason)")
        cursor.execute(
            """
            UPDATE recordings
            SET event_duration_seconds = duration_seconds
            WHERE event_duration_seconds IS NULL
              AND duration_seconds IS NOT NULL
              AND (event_type IN ('minor_stoppage', 'breakdown') OR event_type IS NULL)
            """
        )
        cursor.execute(
            """
            UPDATE recordings
            SET status = 'completed',
                ended_at = COALESCE(ended_at, started_at),
                duration_seconds = COALESCE(duration_seconds, 0)
            WHERE status = 'running' OR ended_at IS NULL
            """
        )
    return db_path


def index_event_only_record(
    storage_root: str | Path,
    ip: str,
    channel: int,
    event_type: str,
    event_started_at: datetime,
    event_ended_at: datetime,
) -> dict:
    storage_root = recording_folder(storage_root)
    now_text = datetime.now().isoformat(timespec='seconds')
    duration_seconds = round(max((event_ended_at - event_started_at).total_seconds(), 0), 2)
    file_path = f'event://{safe_camera_folder(ip, channel)}/{event_started_at:%Y%m%d_%H%M%S}'
    record = {
        'file_path': file_path,
        'file_name': f'{event_type}_{event_started_at:%Y%m%d_%H%M%S}',
        'metadata_path': None,
        'storage_root': str(storage_root),
        'camera_ip': ip,
        'channel': channel,
        'started_at': event_started_at.isoformat(timespec='seconds'),
        'ended_at': event_ended_at.isoformat(timespec='seconds'),
        'duration_seconds': None,
        'frames': 0,
        'file_size': 0,
        'status': 'completed',
        'error': None,
        'source_url': None,
        'recording_engine': 'event',
        'audio': 'disabled; timing only',
        'event_type': event_type,
        'event_started_at': event_started_at.isoformat(timespec='seconds'),
        'event_ended_at': event_ended_at.isoformat(timespec='seconds'),
        'event_duration_seconds': duration_seconds,
        'reason_category': None,
        'reason': None,
        'reason_note': None,
        'reason_submitted_by': None,
        'reason_submitted_at': None,
        'transcript': None,
        'transcript_status': None,
        'transcript_error': None,
        'transcribed_at': None,
        'created_at': now_text,
        'updated_at': now_text,
    }
    db_path = init_recording_index(storage_root)
    with get_db_connection() as connection:
        cursor = PrefixCursor(connection.cursor())
        cursor = cursor.execute("SELECT 1 FROM recordings WHERE file_path = :file_path", {'file_path': file_path})
        exists = cursor.fetchone()
        if exists:
            cursor.execute(
                """
                UPDATE recordings SET
                    file_name = :file_name,
                    ended_at = :ended_at,
                    status = :status,
                    event_type = :event_type,
                    event_ended_at = :event_ended_at,
                    event_duration_seconds = :event_duration_seconds,
                    reason_category = COALESCE(reason_category, :reason_category),
                    reason = COALESCE(reason, :reason),
                    reason_note = COALESCE(reason_note, :reason_note),
                    reason_submitted_by = COALESCE(reason_submitted_by, :reason_submitted_by),
                    reason_submitted_at = COALESCE(reason_submitted_at, :reason_submitted_at),
                    transcript = COALESCE(:transcript, transcript),
                    transcript_status = COALESCE(:transcript_status, transcript_status),
                    transcript_error = :transcript_error,
                    transcribed_at = COALESCE(:transcribed_at, transcribed_at),
                    updated_at = :updated_at
                WHERE file_path = :file_path
                """,
                record,
            )
        else:
            cursor.execute(
                """
                INSERT INTO recordings (
                    file_path, file_name, metadata_path, storage_root, camera_ip, channel,
                    started_at, ended_at, duration_seconds, frames, file_size, status,
                    error, source_url, recording_engine, audio, event_type, event_started_at,
                    event_ended_at, event_duration_seconds, reason_category, reason, reason_note,
                    reason_submitted_by, reason_submitted_at, transcript, transcript_status,
                    transcript_error, transcribed_at, created_at, updated_at
                )
                VALUES (
                    :file_path, :file_name, :metadata_path, :storage_root, :camera_ip, :channel,
                    :started_at, :ended_at, :duration_seconds, :frames, :file_size, :status,
                    :error, :source_url, :recording_engine, :audio, :event_type, :event_started_at,
                    :event_ended_at, :event_duration_seconds, :reason_category, :reason, :reason_note,
                    :reason_submitted_by, :reason_submitted_at, :transcript, :transcript_status,
                    :transcript_error, :transcribed_at, :created_at, :updated_at
                )
                """,
                record,
            )
    return record


def load_sidecar_metadata(video_path: Path) -> dict:
    metadata_path = metadata_path_for(video_path)
    if not metadata_path.exists():
        return {}
    try:
        return json.loads(metadata_path.read_text(encoding='utf-8'))
    except Exception:
        return {}


AUTO_REASON_SUBMITTER = 'Voice Transcript'
REASON_FIELDS = ('reason_category', 'reason', 'reason_note', 'reason_submitted_by', 'reason_submitted_at')


def drop_auto_reason(metadata: dict) -> dict:
    """With auto-reason off, a reason that Whisper wrote earlier must not come back from a sidecar."""
    if not TRANSCRIPTION_AUTO_REASON_ENABLED and metadata.get('reason_submitted_by') == AUTO_REASON_SUBMITTER:
        return {**metadata, **{field: None for field in REASON_FIELDS}}
    return metadata


def index_recording_file(storage_root: str, file_path: str, record: dict) -> None:
    """Inserts or updates a recording index record in the database."""
    record = drop_auto_reason(record or {})
    db_path = init_recording_index(storage_root)
    with get_db_connection() as connection:
        cursor = PrefixCursor(connection.cursor())
        record_dict = {
            'file_name': None,
            'metadata_path': None,
            'camera_ip': None,
            'channel': None,
            'started_at': None,
            'ended_at': None,
            'duration_seconds': None,
            'frames': None,
            'file_size': None,
            'status': None,
            'event_type': None,
            'event_started_at': None,
            'event_ended_at': None,
            'event_duration_seconds': None,
            'reason_category': None,
            'reason': None,
            'reason_note': None,
            'reason_submitted_by': None,
            'reason_submitted_at': None,
            'transcript': None,
            'transcript_status': None,
            'transcript_error': None,
            'transcribed_at': None,
            'error': None,
            'source_url': None,
            'recording_engine': None,
            'audio': None,
            'created_at': datetime.now().isoformat(timespec='seconds'),
            'updated_at': datetime.now().isoformat(timespec='seconds'),
        }
        record_dict.update(record)
        record_dict['file_path'] = str(file_path)
        record_dict['storage_root'] = storage_root
        if not record_dict.get('metadata_path'):
            record_dict['metadata_path'] = str(metadata_path_for(Path(file_path)))
        if not record_dict.get('file_size'):
            # the recording worker's metadata has no file_size; without it the Excel "Video Link"
            # and "Storage used" saw every event as "No video"
            try:
                record_dict['file_size'] = Path(file_path).stat().st_size
            except OSError:
                pass

        # Check if exists
        cursor = cursor.execute("SELECT 1 FROM recordings WHERE file_path = :file_path", {'file_path': str(file_path)})
        exists = cursor.fetchone()

        if exists:
            # UPDATE
            cursor = cursor.execute(
                """
                UPDATE recordings SET
                    file_name = :file_name,
                    ended_at = :ended_at,
                    event_type = :event_type,
                    event_ended_at = :event_ended_at,
                    event_duration_seconds = :event_duration_seconds,
                    reason_category = COALESCE(:reason_category, reason_category),
                    reason = COALESCE(:reason, reason),
                    reason_note = COALESCE(:reason_note, reason_note),
                    reason_submitted_by = COALESCE(:reason_submitted_by, reason_submitted_by),
                    reason_submitted_at = COALESCE(:reason_submitted_at, reason_submitted_at),
                    status = COALESCE(:status, status),
                    transcript = COALESCE(:transcript, transcript),
                    transcript_status = COALESCE(:transcript_status, transcript_status),
                    transcript_error = COALESCE(:transcript_error, transcript_error),
                    transcribed_at = COALESCE(:transcribed_at, transcribed_at),
                    updated_at = :updated_at,
                    metadata_path = :metadata_path,
                    storage_root = :storage_root,
                    camera_ip = :camera_ip,
                    channel = :channel,
                    started_at = :started_at,
                    duration_seconds = :duration_seconds,
                    frames = :frames,
                    file_size = :file_size,
                    error = :error,
                    source_url = :source_url,
                    recording_engine = :recording_engine,
                    audio = :audio
                WHERE file_path = :file_path
                """,
                record_dict,
            )
        else:
            # INSERT
            cursor = cursor.execute(
                """
                INSERT INTO recordings (
                    file_path, file_name, metadata_path, storage_root, camera_ip, channel,
                    started_at, ended_at, duration_seconds, frames, file_size, status,
                    error, source_url, recording_engine, audio, event_type, event_started_at,
                    event_ended_at, event_duration_seconds, reason_category, reason, reason_note,
                    reason_submitted_by, reason_submitted_at, transcript, transcript_status,
                    transcript_error, transcribed_at, created_at, updated_at
                ) VALUES (
                    :file_path, :file_name, :metadata_path, :storage_root, :camera_ip, :channel,
                    :started_at, :ended_at, :duration_seconds, :frames, :file_size, :status,
                    :error, :source_url, :recording_engine, :audio, :event_type, :event_started_at,
                    :event_ended_at, :event_duration_seconds, :reason_category, :reason, :reason_note,
                    :reason_submitted_by, :reason_submitted_at, :transcript, :transcript_status,
                    :transcript_error, :transcribed_at, :created_at, :updated_at
                )
                """,
                record_dict,
            )

        print(f"[SQL Server] Indexed: {file_path}")
def normalize_reason_category(category: str | None) -> str:
    value = str(category or '').strip().lower()
    if value in {'breakdown', 'minor_stoppage'}:
        return value
    return 'minor_stoppage'


def list_reason_options(storage_root: str | Path) -> dict:
    db_path = init_recording_index(storage_root)
    result = {category: [] for category in DEFAULT_REASON_OPTIONS}
    with get_db_connection() as connection:
        cursor = PrefixCursor(connection.cursor())
        rows = cursor.execute(
            """
            SELECT id, category, reason, active
            FROM reason_options
            WHERE active = 1
            ORDER BY category, reason
            """
        ).fetchall()
    for row in rows:
        category = normalize_reason_category(row['category'])
        result.setdefault(category, []).append(dict(row))
    return result


def add_reason_option(request: ReasonRequest) -> dict:
    category = normalize_reason_category(request.category)
    reason = str(request.reason or '').strip()
    if not reason:
        raise ValueError('Reason required.')
    now_text = datetime.now().isoformat(timespec='seconds')
    db_path = init_recording_index(request.storage_root)
    with get_db_connection() as connection:
        cursor = PrefixCursor(connection.cursor())
        
        # Check if exists
        cursor = cursor.execute(
            "SELECT 1 FROM reason_options WHERE category = ? AND reason = ?",
            (category, reason)
        )
        exists = cursor.fetchone()
        
        if exists:
            cursor.execute(
                "UPDATE reason_options SET active = 1, updated_at = ? WHERE category = ? AND reason = ?",
                (now_text, category, reason)
            )
        else:
            cursor.execute(
                "INSERT INTO reason_options (category, reason, active, created_at, updated_at) VALUES (?, ?, 1, ?, ?)",
                (category, reason, now_text, now_text)
            )
            
    return {'category': category, 'reason': reason}


def apply_reason_to_metadata(file_path_text: str | None, reason_data: dict) -> None:
    if not file_path_text or str(file_path_text).startswith('event://'):
        return
    video_path = Path(str(file_path_text))
    sidecar_path = metadata_path_for(video_path)
    metadata = load_sidecar_metadata(video_path)
    metadata.update(reason_data)
    if video_path.exists() or sidecar_path.exists():
        atomic_write_json(sidecar_path, metadata)


def compact_transcript_reason(transcript: str) -> str:
    text = ' '.join(str(transcript or '').split())
    if len(text) <= TRANSCRIPTION_REASON_MAX_CHARS:
        return text
    return f'{text[: max(TRANSCRIPTION_REASON_MAX_CHARS - 3, 1)].rstrip()}...'


def meaningful_transcript_text(transcript: str | None) -> bool:
    text = ' '.join(str(transcript or '').split())
    if not text:
        return False
    signal_chars = sum(1 for char in text if char.isalnum())
    words = [word for word in text.replace('|', ' ').split() if any(char.isalnum() for char in word)]
    if signal_chars < TRANSCRIPTION_MIN_REASON_CHARS:
        return False
    if len(words) < TRANSCRIPTION_MIN_REASON_WORDS and signal_chars < TRANSCRIPTION_MIN_REASON_CHARS * 2:
        return False

    # Anti-hallucination & loop detection:
    # 1. Reject repetitive single characters (e.g. 'ब..................' or 'रररररर')
    if re.search(r'([^\w\s]|[\w])\1{4,}', text):
        return False

    # 2. Reject repeated phrase/substring loops (e.g. 'sario-sario-sario' or repeating syllables)
    if re.search(r'(.{3,})\1{2,}', text):
        return False

    # 3. Reject consecutive identical words (3+ times)
    for i in range(len(words) - 2):
        if words[i].lower() == words[i+1].lower() == words[i+2].lower():
            return False

    # 4. Reject low vocabulary diversity (hallucination repeating syllables)
    if len(words) >= 6:
        unique_ratio = len(set(w.lower() for w in words)) / len(words)
        if unique_ratio < 0.40:
            return False

    return True


def write_transcription_metadata(
    storage_root: str | Path,
    video_path: Path,
    transcript: str | None,
    status: str,
    error: str | None = None,
    segments: list | None = None,
) -> dict:
    now_text = datetime.now().isoformat(timespec='seconds')
    metadata = load_sidecar_metadata(video_path)
    if status != 'processing':
        # timed captions for the player; kept in the sidecar JSON only (no DB column needed)
        metadata['transcript_segments'] = segments or []
    transcript_text = ' '.join(str(transcript or '').split()) or None
    metadata.update(
        {
            'transcript': transcript_text,
            'transcript_status': status,
            'transcript_error': str(error or '').strip() or None,
            'transcribed_at': now_text if status in {'completed', 'failed', 'skipped', 'unclear'} else None,
        }
    )

    if (
        TRANSCRIPTION_AUTO_REASON_ENABLED
        and transcript_text
        and meaningful_transcript_text(transcript_text)
        and not str(metadata.get('reason') or '').strip()
    ):
        event_type = normalize_reason_category(metadata.get('event_type'))
        metadata.update(
            {
                'reason_category': event_type,
                'reason': compact_transcript_reason(transcript_text),
                'reason_note': transcript_text if len(transcript_text) > TRANSCRIPTION_REASON_MAX_CHARS else None,
                'reason_submitted_by': AUTO_REASON_SUBMITTER,
                'reason_submitted_at': now_text,
            }
        )
    metadata = drop_auto_reason(metadata)

    atomic_write_json(metadata_path_for(video_path), metadata)
    try:
        record = index_recording_file(storage_root, video_path, metadata)
    except Exception as db_err:
        print(f"[Warning] Indexing metadata to SQL Server deferred/failed: {db_err}")
        record = metadata

    with threading.Lock():
        if str(recording_state.get('path') or '') == str(video_path):
            recording_state.update(
                {
                    'transcript': metadata.get('transcript'),
                    'transcript_status': metadata.get('transcript_status'),
                    'transcript_error': metadata.get('transcript_error'),
                    'transcribed_at': metadata.get('transcribed_at'),
                    'reason_category': metadata.get('reason_category'),
                    'reason': metadata.get('reason'),
                    'reason_note': metadata.get('reason_note'),
                    'reason_submitted_by': metadata.get('reason_submitted_by'),
                    'reason_submitted_at': metadata.get('reason_submitted_at'),
                }
            )

    return record


def extract_transcription_audio(video_path: Path) -> Path:
    ffmpeg_path = ffmpeg_executable()
    if not ffmpeg_path:
        raise RuntimeError('FFmpeg not available for audio extraction.')
    TRANSCRIPTION_TMP_DIR.mkdir(parents=True, exist_ok=True)
    audio_path = TRANSCRIPTION_TMP_DIR / f'{video_path.stem}_{int(time.time())}.wav'
    command = [
        ffmpeg_path,
        '-y',
        '-i',
        str(video_path),
        '-vn',
        '-ac',
        '1',
        '-ar',
        '16000',
    ]
    # If the video already has audio_filter applied during recording, do NOT double-filter it!
    meta = load_sidecar_metadata(video_path)
    has_audio_filter = bool(meta.get('compression', {}).get('audio_filter'))
    if not has_audio_filter and TRANSCRIPTION_AUDIO_FILTER:
        command.extend(['-af', TRANSCRIPTION_AUDIO_FILTER])
    if TRANSCRIPTION_AUDIO_SECONDS > 0:
        command.extend(['-t', str(TRANSCRIPTION_AUDIO_SECONDS)])
    command.append(str(audio_path))
    # reading the audio out of a long recording takes a while (an hour of video ≈ 2 GB)
    length = float(meta.get('duration_seconds') or 0)
    result = subprocess.run(command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=180 + length / 10)
    if not audio_path.exists() or audio_path.stat().st_size == 0:
        message = result.stderr.decode(errors='ignore').strip() or 'Audio extraction failed.'
        raise RuntimeError(message[-800:])
    return audio_path


def transcribe_with_command(audio_path: Path) -> str | None:
    command_template = os.getenv('TRANSCRIPTION_COMMAND', '').strip()
    if not command_template:
        return None
    command_text = command_template.format(audio_path=str(audio_path))
    result = subprocess.run(
        command_text,
        shell=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=int(os.getenv('TRANSCRIPTION_COMMAND_TIMEOUT', '300')),
    )
    if result.returncode != 0:
        raise RuntimeError((result.stderr or result.stdout or 'Transcription command failed.').strip()[-800:])
    return result.stdout.strip()


def faster_whisper_available() -> bool:
    if os.getenv('TRANSCRIPTION_USE_FASTER_WHISPER', '1').strip().lower() in {'0', 'false', 'no', 'off'}:
        return False
    try:
        from faster_whisper import WhisperModel  # noqa: F401
    except Exception:
        return False
    return True


_WHISPER_MODEL_CACHE: dict = {}

def get_shared_whisper_model():
    from faster_whisper import WhisperModel
    model_size = TRANSCRIPTION_MODEL or 'small'
    device = os.getenv('TRANSCRIPTION_DEVICE', 'cpu')
    compute_type = os.getenv('TRANSCRIPTION_COMPUTE_TYPE', 'int8')
    cpu_threads = max(1, TRANSCRIPTION_CPU_THREADS)
    download_root = str(TRANSCRIPTION_MODEL_CACHE / 'hf_hub') if (TRANSCRIPTION_MODEL_CACHE / 'hf_hub').exists() else None
    cache_key = (model_size, device, compute_type, download_root, cpu_threads)
    if cache_key not in _WHISPER_MODEL_CACHE:
        _WHISPER_MODEL_CACHE[cache_key] = WhisperModel(
            model_size,
            device=device,
            compute_type=compute_type,
            cpu_threads=cpu_threads,
            download_root=download_root,
        )
    return _WHISPER_MODEL_CACHE[cache_key]


FACTORY_HINDI_CORRECTIONS = [
    (r'(?<!\S)(प्रुब्लम|प्रुबुलाग|प्रबलेम|प्रब्लम|प्रोब्लम|प्रुब)(?!\S)', 'प्रॉब्लम'),
    (r'(?<!\S)(बासेन|वासेन|माशिन|माशीन|मजीं|मकिन|मेसीन|मशीने|मसीण)(?!\S)', 'मशीन'),
    (r'(?<!\S)(ब्रेक्ट|ब्रेक्टीण|ब्रेकडौन|ब्रेक\s*डाऊन|ब्रेक\s*डाउण|ब्रेक\s*डाउन)(?!\S)', 'ब्रेकडाउन'),
    (r'(?<!\S)(तूब\s*आब|दूब\s*आब|बंदुक\s*बाहे|दूगवा|दुपा|तुपा|दूपा|दुखा)\s*(आई\s*है|गई\s*है)(?!\S)', 'रुक गई है'),
    (r'(?<!\S)(तूब\s*आब|दूब\s*आब|बंदुक\s*बाहे|दूगवा|दुपा|तुपा|दूपा|दुखा)(\s*(है|हें|हो|था))?(?!\S)', 'रुका है'),
    (r'(?<!\S)(बाले|पाले)(?!\S)', 'पहले'),
    (r'(?<!\S)(सल्टिग|शुल्टिग|सुल्टिग|शूल्टिग)(?!\S)', 'स्टॉपेज'),
    (r'(?<!\S)(स्टोपिज|स्टोपिस|स्टोपेज)(?!\S)', 'स्टॉपेज'),
    (r'(?<!\S)(शलवाले|सलवाले)(?!\S)', 'समस्या'),
    (r'(?<!\S)(ओपरेटर|ऑप्रेटर|अपरटर|अप्रो|गप्रो|आप\s*परुबुले)(?!\S)', 'ऑपरेटर'),
    (r'(?<!\S)(मेनटेनेंस|मेंटनेन्स|मेन्टेनेन्स)(?!\S)', 'मेंटेनेंस'),
    (r'(?<!\S)(रिजेकसन|रिजेकट|रिजेक्षन)(?!\S)', 'रिजेक्ट'),
    (r'(?<!\S)(शुरु|सुरु)(?!\S)', 'शुरू'),
    (r'(?<!\S)(चालु)(?!\S)', 'चालू'),
    (r'(?<!\S)(लाइन|लाईन)(?!\S)', 'लाइन'),
    (r'(?<!\S)(गेट|गेठ)(?!\S)', 'गेट'),
    (r'(?<!\S)(टूल\s*चेन्ज|तुल\s*चेंज)(?!\S)', 'टूल चेंज'),
    (r'(?<!\S)(हैंड\s*ओवर|हेंडओवर)(?!\S)', 'हैंडओवर'),
    (r'(?<!\S)(अठो|आठो|अथो)(?!\S)', 'ऑटो'),
    (r'(?<!\S)(सल|शल)\s+(वाले)(?!\S)', r'सेल \2'),
    (r'(?<!\S)(हाइड्रोलिक|हाईड्रोलिक|हाईड्रॉलिक|हाइड्रो)(?!\S)', 'हाइड्रोलिक'),
    (r'(?<!\S)(प्रेशर|प्रेसर|प्रेस्सर)(?!\S)', 'प्रेशर'),
    (r'(?<!\S)(टेंपरेचर|टेम्परेचर|तापमान)(?!\S)', 'टेम्परेचर'),
    (r'(?<!\S)(प्लंजर|प्लन्जर|प्लंज़र)(?!\S)', 'प्लंजर'),
    (r'(?<!\S)(इजेक्टर|इजैक्टर|इजेकटर)(?!\S)', 'इजेक्टर'),
    (r'(?<!\S)(लीकेज|लिकेज|लीकिज)(?!\S)', 'लीकेज'),
    (r'(?<!\S)(मोल्ड|मोलड)(?!\S)', 'मोल्ड'),
    (r'(?<!\S)(डाई|डाइ|दाई)(?!\S)', 'डाई'),
]


def clean_factory_hindi_text(text: str) -> str:
    cleaned = ' '.join(str(text or '').split())
    if not cleaned:
        return ''
    cleaned = re.sub(r'[,.\-_/\\;:!?।]+', ' ', cleaned)
    cleaned = re.sub(r'\b(la|lila|dara|kanya|blindness|of the day|of the ending|from a technician of the village)\b', '', cleaned, flags=re.IGNORECASE)
    cleaned = ' '.join(cleaned.split())
    for pattern, replacement in FACTORY_HINDI_CORRECTIONS:
        cleaned = re.sub(pattern, replacement, cleaned, flags=re.IGNORECASE)
    cleaned = ' '.join(cleaned.split())
    words = cleaned.split()
    deduped = []
    for w in words:
        if not deduped or deduped[-1] != w:
            deduped.append(w)
    words = deduped
    for n in (4, 3, 2):
        i = 0
        new_words = []
        while i < len(words):
            if i + 2 * n <= len(words) and words[i:i+n] == words[i+n:i+2*n]:
                new_words.extend(words[i:i+n])
                i += 2 * n
            else:
                new_words.append(words[i])
                i += 1
        words = new_words
    cleaned = ' '.join(words).strip()
    cleaned = re.sub(r'^(रहा\s*है|रह\s*गया|हो\s*रहा\s*है)\s+', '', cleaned)
    return cleaned.strip()


def transcribe_with_faster_whisper(
    audio_path: Path,
    segments_out: list | None = None,
    heard_out: dict | None = None,
) -> str | None:
    """Transcript text; when segments_out is given it is filled with timed captions
    ({'start', 'end', 'text'} in seconds from the start of the video).
    heard_out['speech_heard'] is set True when Whisper judged some audio to be a person
    speaking, even if none of it was clear enough to keep (low confidence, wrong script,
    too short): that tells an unclear voice apart from a recording with no voice at all."""
    if heard_out is not None:
        heard_out['speech_heard'] = False
    if not faster_whisper_available():
        return None
    model = get_shared_whisper_model()
    vad_params = dict(
        threshold=TRANSCRIPTION_VAD_THRESHOLD,
        min_speech_duration_ms=250,
        min_silence_duration_ms=600,
        speech_pad_ms=300,
    ) if TRANSCRIPTION_VAD_FILTER else None

    segments, _ = model.transcribe(
        str(audio_path),
        language=TRANSCRIPTION_LANGUAGE,
        initial_prompt=TRANSCRIPTION_INITIAL_PROMPT or None,
        hotwords=TRANSCRIPTION_HOTWORDS or None,
        vad_filter=TRANSCRIPTION_VAD_FILTER,
        vad_parameters=vad_params,
        beam_size=TRANSCRIPTION_BEAM_SIZE,
        repetition_penalty=1.2,
        no_repeat_ngram_size=3,
        no_speech_threshold=TRANSCRIPTION_NO_SPEECH_THRESHOLD,
        condition_on_previous_text=False,
        compression_ratio_threshold=2.2,
        hallucination_silence_threshold=2.0,
    )
    accepted_segments = []
    for segment in segments:
        text = str(segment.text or '').strip()
        if not text:
            continue
        no_speech_prob = float(getattr(segment, 'no_speech_prob', 0.0) or 0.0)
        avg_logprob = float(getattr(segment, 'avg_logprob', 0.0) or 0.0)
        if no_speech_prob > TRANSCRIPTION_MAX_SEGMENT_NO_SPEECH_PROB:
            continue
        if heard_out is not None:
            heard_out['speech_heard'] = True
        if avg_logprob < TRANSCRIPTION_MIN_AVG_LOGPROB:
            continue
        if foreign_script(text):
            # on loud noise Whisper sometimes writes another language ("Ísprey, það er...")
            continue
        accepted_segments.append(text)
        if segments_out is not None:
            shown = transcript_for_display(clean_factory_hindi_text(text) or text)
            if shown and shown.strip():
                segments_out.append({'start': round(float(segment.start), 2), 'end': round(float(segment.end), 2), 'text': shown.strip()})
    raw_transcript = ' '.join(accepted_segments).strip()
    transcript = clean_factory_hindi_text(raw_transcript)
    if transcript and meaningful_transcript_text(transcript):
        return transcript_for_display(transcript)
    return transcript_for_display(raw_transcript) if meaningful_transcript_text(raw_transcript) else None


def voice_note_label(row: dict) -> str:
    """Voice Note text for reports, matching the Event Report column: the operator's edit, else
    the automatic transcript; 'Not transcribed' when a voice was heard but was not clear;
    'No speech detected' otherwise."""
    text = str(row.get('manual_transcript') or row.get('transcript') or '').strip()
    if text:
        return text
    if row.get('transcript_status') == 'unclear':
        return 'Not transcribed'
    return 'No speech detected'


def foreign_script(text: str) -> bool:
    """True when a segment has letters that are neither Latin nor Devanagari (Icelandic, Gujarati,
    Urdu...): operators speak Hindi/English, so that text is a mis-hearing of noise."""
    return any(ch.isalpha() and not (ch.isascii() or 'ऀ' <= ch <= 'ॿ') for ch in text)


def corrected_transcript(text: str | None) -> str | None:
    """Shop-vocabulary fixes applied when a transcript is shown, so voice notes saved before a
    vocabulary update read correctly too. The stored text is never changed."""
    if not text or TRANSCRIPTION_OUTPUT_SCRIPT != 'roman':
        return text
    text = devanagari_to_hinglish(text) or text   # notes saved before Hinglish output
    return correct_shop_terms(text, SHOP_TERMS) if SHOP_TERMS else text


def transcript_for_display(text: str) -> str:
    # Whisper hears factory Hindi best with language='hi'; only the script changes here.
    if TRANSCRIPTION_OUTPUT_SCRIPT == 'roman':
        roman = devanagari_to_hinglish(text) or text
        return correct_shop_terms(roman, SHOP_TERMS) if SHOP_TERMS else roman
    return text


_TRANSCRIPTION_WORKER_LOCK = threading.Lock()

def transcribe_recording_worker(storage_root: str | Path, video_path_text: str) -> None:
    video_path = Path(video_path_text)
    audio_path: Path | None = None
    if not TRANSCRIPTION_ENABLED:
        write_transcription_metadata(storage_root, video_path, None, 'skipped', 'Transcription disabled.')
        return
    with _TRANSCRIPTION_WORKER_LOCK:
        try:
            write_transcription_metadata(storage_root, video_path, None, 'processing')
            audio_path = extract_transcription_audio(video_path)
            segments: list = []
            heard: dict = {}
            transcript = transcribe_with_command(audio_path)
            provider_name = 'custom command' if transcript is not None else None
            if transcript is None:
                provider_name = 'faster-whisper' if faster_whisper_available() else None
                transcript = transcribe_with_faster_whisper(audio_path, segments, heard)
            if not transcript and heard.get('speech_heard'):
                # a voice was there but not clear enough to write down: "Not transcribed"
                write_transcription_metadata(
                    storage_root,
                    video_path,
                    None,
                    'unclear',
                    'Operator voice heard but not clear enough to transcribe.',
                )
                return
            if not transcript:
                message = (
                    'No operator speech detected in recording audio.'
                    if provider_name
                    else 'No local transcription provider configured. Set TRANSCRIPTION_COMMAND or install faster-whisper.'
                )
                write_transcription_metadata(
                    storage_root,
                    video_path,
                    None,
                    'skipped',
                    message,
                )
                return
            write_transcription_metadata(storage_root, video_path, transcript, 'completed', segments=segments)
        except Exception as exc:
            try:
                write_transcription_metadata(storage_root, video_path, None, 'failed', str(exc))
            except Exception as inner_err:
                print(f"[Warning] Failed to write transcription failure state: {inner_err}")
        finally:
            if audio_path and audio_path.exists():
                try:
                    audio_path.unlink()
                except Exception:
                    pass


def schedule_recording_transcription(storage_root: str | Path, video_path: Path) -> None:
    def run():
        transcribe_recording_worker(str(storage_root), str(video_path))
        # then prepare the clean-audio playback copy so "Play" opens instantly (one job at a time)
        try:
            clean_audio_copy(Path(video_path))
        except Exception as exc:
            print(f'[clean audio] {video_path}: {exc}')

    context_thread(run, daemon=True, name='post-recording').start()


def update_recording_reason(request: RecordingReasonRequest) -> dict:
    category = normalize_reason_category(request.event_type)
    reason = str(request.reason or '').strip()
    if not reason:
        raise ValueError('Reason required.')
    now_text = datetime.now().isoformat(timespec='seconds')
    reason_data = {
        'reason_category': category,
        'reason': reason,
        'reason_note': str(request.note or '').strip() or None,
        'reason_submitted_by': str(request.submitted_by or 'Admin').strip() or 'Admin',
        'reason_submitted_at': now_text,
    }
    if request.status is not None:
        reason_data['status'] = request.status
    if request.manual_transcript is not None:
        # kept apart from Whisper's text: the pair (heard, corrected) is what a voice model learns from
        reason_data['manual_transcript'] = request.manual_transcript
    add_reason_option(ReasonRequest(storage_root=request.storage_root, category=category, reason=reason))

    target_path = str(request.file_path or '').strip()
    with threading.Lock():
        if target_path and recording_state.get('path') and target_path == str(recording_state.get('path')):
            recording_state.update(reason_data)
        elif not target_path and recording_state.get('running'):
            recording_state.update(reason_data)
            target_path = str(recording_state.get('path') or '')

    db_path = init_recording_index(request.storage_root)
    updated = 0
    with get_db_connection() as connection:
        cursor = PrefixCursor(connection.cursor())
        if target_path:
            cursor = cursor.execute(
                """
                UPDATE recordings
                SET reason_category = :reason_category,
                    reason = :reason,
                    reason_note = :reason_note,
                    reason_submitted_by = :reason_submitted_by,
                    reason_submitted_at = :reason_submitted_at,
                    status = COALESCE(:status, status),
                    manual_transcript = COALESCE(:manual_transcript, manual_transcript),
                    updated_at = :updated_at
                WHERE file_path = :file_path
                """,
                {**{'status': None, 'manual_transcript': None}, **reason_data, 'updated_at': now_text, 'file_path': target_path},
            )
            updated = cursor.rowcount
        if not updated and request.event_started_at:
            cursor = cursor.execute(
                """
                UPDATE recordings
                SET reason_category = :reason_category,
                    reason = :reason,
                    reason_note = :reason_note,
                    reason_submitted_by = :reason_submitted_by,
                    reason_submitted_at = :reason_submitted_at,
                    status = COALESCE(:status, status),
                    manual_transcript = COALESCE(:manual_transcript, manual_transcript),
                    updated_at = :updated_at
                WHERE event_started_at = :event_started_at
                  AND event_type = :event_type
                """,
                {**{'status': None, 'manual_transcript': None}, **reason_data, 'updated_at': now_text, 'event_started_at': request.event_started_at, 'event_type': category},
            )
            updated = cursor.rowcount
            if updated and not target_path:
                row = cursor.execute(
                    "SELECT TOP 1 file_path FROM recordings WHERE event_started_at = ? AND event_type = ? ORDER BY updated_at DESC",
                    (request.event_started_at, category),
                ).fetchone()
                target_path = row[0] if row else ''
    apply_reason_to_metadata(target_path, reason_data)
    return {'ok': True, 'updated': updated, 'file_path': target_path or None, **reason_data}


def scan_recording_index(request: RecordingIndexRequest) -> dict:
    """Refresh: add recordings that are on disk but missing from the index.

    Rows already in the index are left alone: index_recording_file overwrites every column, so
    re-indexing them from a sidecar could undo a reason or end time saved since. Only files with the
    recording worker's sidecar (.json with started_at) are added; anything else is not an event."""
    root = recording_folder(request.storage_root)
    db_path = init_recording_index(root)
    with get_db_connection() as connection:
        cursor = PrefixCursor(connection.cursor())
        known = {str(row[0]) for row in cursor.execute("SELECT file_path FROM recordings").fetchall()}
    indexed = 0
    for video_path in root.rglob('*'):
        if not video_path.is_file() or video_path.suffix.lower() not in {'.mp4', '.webm', '.mov', '.m4v', '.avi', '.mkv', '.dav'}:
            continue
        if video_path.stem.endswith(('_recording', '.clean')) or str(video_path) in known:
            continue
        metadata = load_sidecar_metadata(video_path)
        if not metadata.get('started_at'):
            continue
        try:
            index_recording_file(str(root), video_path, {'file_name': video_path.name, 'status': 'completed', **metadata})
            indexed += 1
        except Exception as exc:
            print(f'[Warning] Refresh could not index {video_path}: {exc}')
    pruned = prune_missing_recordings(root)
    result = list_recording_index(request)
    return {'db_path': str(db_path), 'indexed': indexed, 'pruned': pruned, **result}


_LAST_PRUNE_TIMESTAMP: float = 0.0


def prune_missing_recordings(storage_root: str | Path, force: bool = False) -> int:
    global _LAST_PRUNE_TIMESTAMP
    now = time.monotonic()
    if not force and (now - _LAST_PRUNE_TIMESTAMP) < 300.0:
        return 0
    _LAST_PRUNE_TIMESTAMP = now
    db_path = init_recording_index(storage_root)
    missing_paths = []
    with get_db_connection() as connection:
        cursor = PrefixCursor(connection.cursor())
        rows = cursor.execute("SELECT file_path FROM recordings").fetchall()
        for row in rows:
            file_path = row[0]
            if file_path and str(file_path).startswith('event://'):
                continue
            if file_path and not Path(file_path).exists():
                missing_paths.append(file_path)
        if missing_paths:
            cursor.executemany("DELETE FROM recordings WHERE file_path = ?", [(path,) for path in missing_paths])
    return len(missing_paths)


def parse_iso_datetime(value: object) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


def active_recording_index_rows(storage_root: str | Path) -> list[dict]:
    """The recording running right now on each camera (not in the index until it finishes)."""
    rows = []
    for session in all_camera_sessions():
        if not session.recording_state.get('running'):
            continue
        with camera_context(session.key):
            row = active_recording_index_row(storage_root)
        if row:
            rows.append(row)
    return rows


def active_recording_index_row(storage_root: str | Path) -> dict | None:
    if not recording_state.get('running'):
        return None
    file_path_text = recording_state.get('path')
    if not file_path_text:
        return None
    file_path = Path(str(file_path_text))
    try:
        root = recording_folder(storage_root).resolve()
        resolved = file_path.resolve()
        if root != resolved and root not in resolved.parents:
            return None
        file_size = resolved.stat().st_size if resolved.exists() else 0
    except Exception:
        file_size = 0

    now_text = datetime.now().isoformat(timespec='seconds')
    started_at = str(recording_state.get('started_at') or now_text)
    event_started_at = str(recording_state.get('event_started_at') or started_at)
    duration_seconds = seconds_since_iso(started_at)
    event_duration_seconds = seconds_since_iso(event_started_at)
    return {
        'id': 'active',
        'file_path': str(file_path),
        'file_name': file_path.name,
        'metadata_path': recording_state.get('metadata_path'),
        'storage_root': normalize_storage_root(storage_root),
        'camera_ip': recording_state.get('camera_ip') or DEFAULT_CAMERA_IP,
        'channel': recording_state.get('channel') or 1,
        'started_at': started_at,
        'ended_at': None,
        'duration_seconds': round(duration_seconds, 2) if duration_seconds is not None else None,
        'frames': int(recording_state.get('frames') or 0),
        'file_size': file_size,
        'status': 'running',
        'error': recording_state.get('error'),
        'source_url': recording_state.get('url'),
        'recording_engine': recording_state.get('recording_engine'),
        'audio': recording_state.get('audio'),
        'event_type': recording_state.get('event_type') or 'minor_stoppage',
        'event_started_at': event_started_at,
        'event_ended_at': None,
        'event_duration_seconds': round(event_duration_seconds, 2) if event_duration_seconds is not None else None,
        'reason_category': recording_state.get('reason_category'),
        'reason': recording_state.get('reason'),
        'reason_note': recording_state.get('reason_note'),
        'reason_submitted_by': recording_state.get('reason_submitted_by'),
        'reason_submitted_at': recording_state.get('reason_submitted_at'),
        'transcript': recording_state.get('transcript'),
        'transcript_status': recording_state.get('transcript_status'),
        'transcript_error': recording_state.get('transcript_error'),
        'transcribed_at': recording_state.get('transcribed_at'),
        'created_at': started_at,
        'updated_at': now_text,
    }


def report_cameras(request: RecordingIndexRequest) -> list[str]:
    """Camera IPs the report is limited to: '' / 'all' = every camera; 'a,b' = several (a plant)."""
    text = str(request.machine or '').strip()
    if not text or text == 'all':
        return []
    return [part.strip() for part in text.split(',') if part.strip()]


def row_matches_index_request(row: dict, request: RecordingIndexRequest) -> bool:
    row_start = parse_iso_datetime(row.get('event_started_at') or row.get('started_at'))
    start_filter = parse_iso_datetime(request.start_at)
    end_filter = parse_iso_datetime(request.end_at)
    if start_filter and row_start and row_start < start_filter:
        return False
    if end_filter and row_start and row_start > end_filter:
        return False
    if not request.event_type or request.event_type == 'all':
        if row.get('event_type') in {'self_capture', 'manual'}:
            return False
    if request.event_type and request.event_type != 'all':
        row_type = row.get('event_type') or 'minor_stoppage'
        if request.event_type == 'minor_stoppage':
            if row_type != 'minor_stoppage':
                return False
        elif request.event_type == 'self_capture':
            if row_type not in {'self_capture', 'manual'}:
                return False
        elif row_type != request.event_type:
            return False
    if request.shift and request.shift != 'all' and row_start:
        row_time = row_start.time()
        if request.shift == 'A' and not (datetime_time(6, 0, 0) <= row_time <= datetime_time(13, 59, 59)):
            return False
        if request.shift == 'B' and not (datetime_time(14, 0, 0) <= row_time <= datetime_time(21, 59, 59)):
            return False
        if request.shift == 'C' and not (row_time >= datetime_time(22, 0, 0) or row_time <= datetime_time(5, 59, 59)):
            return False
    if request.duration_filter in {'under_5', 'over_5'}:
        duration = float(row.get('event_duration_seconds') or row.get('duration_seconds') or 0)
        if request.duration_filter == 'under_5' and duration > 300:
            return False
        if request.duration_filter == 'over_5' and duration <= 300:
            return False
    machines = report_cameras(request)
    if machines and row.get('camera_ip') not in machines:
        return False
    return True


def update_recording_event_metadata(
    storage_root: str,
    video_path_text: str | None,
    event_type: str,
    event_started_at: datetime | None,
    event_ended_at: datetime | None,
) -> None:
    if not video_path_text:
        return
    video_path = Path(video_path_text)
    if not video_path.exists():
        return
    metadata = load_sidecar_metadata(video_path)
    started_text = event_started_at.isoformat(timespec='seconds') if event_started_at else metadata.get('event_started_at') or metadata.get('started_at')
    ended_text = event_ended_at.isoformat(timespec='seconds') if event_ended_at else metadata.get('event_ended_at') or metadata.get('ended_at')
    duration = None
    if event_started_at and event_ended_at:
        duration = round((event_ended_at - event_started_at).total_seconds(), 2)
    metadata.update(
        {
            'event_type': event_type,
            'event_started_at': started_text,
            'event_ended_at': ended_text,
            'event_duration_seconds': duration or metadata.get('event_duration_seconds') or metadata.get('duration_seconds'),
        }
    )
    atomic_write_json(metadata_path_for(video_path), metadata)
    index_recording_file(storage_root, video_path, metadata)


def recording_index_where(request: RecordingIndexRequest) -> tuple[str, dict[str, str | int]]:
    where = " WHERE 1=1"
    params: dict[str, str | int] = {}
    if request.start_at:
        # an event belongs to the production day (06:00-05:59) in which it started, even if it runs past 06:00
        where += " AND COALESCE(event_started_at, started_at) >= :start_at"
        params['start_at'] = request.start_at
    if request.end_at:
        where += " AND COALESCE(event_started_at, started_at) <= :end_at"
        params['end_at'] = request.end_at
    if request.event_type and request.event_type != 'all':
        if request.event_type == 'minor_stoppage':
            where += " AND (event_type = :event_type OR event_type IS NULL)"
        elif request.event_type == 'self_capture':
            where += " AND event_type IN ('self_capture', 'manual')"
        else:
            where += " AND event_type = :event_type"
        if request.event_type != 'self_capture':
            params['event_type'] = request.event_type
    else:
        # the stoppage report: manual recordings are shown only when asked for (category "Manual recordings")
        where += " AND (event_type IS NULL OR event_type NOT IN ('self_capture', 'manual'))"
    shift = (request.shift or '').upper()
    event_time_expr = "SUBSTRING(COALESCE(event_started_at, started_at), 12, 8)"
    if shift == 'A':
        where += f" AND {event_time_expr} >= :shift_start AND {event_time_expr} < :shift_end"
        params['shift_start'] = '06:00:00'
        params['shift_end'] = '14:00:00'
    elif shift == 'B':
        where += f" AND {event_time_expr} >= :shift_start AND {event_time_expr} < :shift_end"
        params['shift_start'] = '14:00:00'
        params['shift_end'] = '22:00:00'
    elif shift == 'C':
        where += f" AND ({event_time_expr} >= :shift_start OR {event_time_expr} < :shift_end)"
        params['shift_start'] = '22:00:00'
        params['shift_end'] = '06:00:00'
    if request.duration_filter == 'under_5':
        where += " AND COALESCE(event_duration_seconds, duration_seconds, 0) <= 300"
    elif request.duration_filter == 'over_5':
        where += " AND COALESCE(event_duration_seconds, duration_seconds, 0) > 300"
    machines = report_cameras(request)
    if machines:
        # one camera, or every camera of a plant (comma-separated camera IPs)
        names = [f'machine{i}' for i in range(len(machines))]
        where += f" AND camera_ip IN ({', '.join(':' + n for n in names)})"
        params.update(dict(zip(names, machines)))
    return where, params


def list_recording_index(request: RecordingIndexRequest) -> dict:
    page = max(int(request.page or 1), 1)
    if page == 1:
        init_recording_index(request.storage_root)
        prune_missing_recordings(request.storage_root)
    where, params = recording_index_where(request)
    page_size = min(max(int(request.page_size or 50), 1), 2000)
    offset = (page - 1) * page_size
    page_params = {**params, 'limit': page_size, 'offset': offset}

    query = f"SELECT * FROM recordings{where} ORDER BY started_at DESC, updated_at DESC LIMIT :limit OFFSET :offset"
    with get_db_connection() as connection:
        cursor = PrefixCursor(connection.cursor())
        total = int(cursor.execute(f"SELECT COUNT(*) FROM recordings{where}", params).fetchone()[0])
        cursor.execute(query, page_params)
        columns = [column[0] for column in cursor.description]
        records = [dict(zip(columns, row)) for row in cursor.fetchall()]
    for active_row in active_recording_index_rows(request.storage_root):
        if not row_matches_index_request(active_row, request):
            continue
        duplicate = any(str(record.get('file_path')) == str(active_row.get('file_path')) for record in records)
        if not duplicate and page == 1:
            records = [active_row, *records]
        if not duplicate:
            total += 1
    records = records[:page_size]
    for record in records:
        if not record.get('manual_transcript'):   # never rewrite what a person typed
            record['transcript'] = corrected_transcript(record.get('transcript'))
    return {'total': total, 'page': page, 'page_size': page_size, 'records': records}


def recording_stats(request: RecordingIndexRequest) -> dict:
    db_path = init_recording_index(request.storage_root)
    prune_missing_recordings(request.storage_root)
    where, params = recording_index_where(request)

    def scalar(connection: sqlite3.Connection, query: str, query_params: dict[str, str | int] | None = None):
        value = cursor.execute(query, query_params or {}).fetchone()[0]
        return value or 0

    with get_db_connection() as connection:
        cursor = PrefixCursor(connection.cursor())
        today_total = scalar(connection, f"SELECT COUNT(*) FROM recordings{where}", params)
        today_minor = scalar(connection, f"SELECT COUNT(*) FROM recordings{where} AND (event_type = 'minor_stoppage' OR event_type IS NULL)", params)
        today_breakdown = scalar(connection, f"SELECT COUNT(*) FROM recordings{where} AND event_type = 'breakdown'", params)
        today_self_capture = scalar(connection, f"SELECT COUNT(*) FROM recordings{where} AND event_type IN ('self_capture', 'manual')", params)
        today_recorded = scalar(connection, f"SELECT SUM(COALESCE(event_duration_seconds, duration_seconds, 0)) FROM recordings{where}", params)
        today_breakdown_duration = scalar(connection, f"SELECT SUM(COALESCE(event_duration_seconds, duration_seconds, 0)) FROM recordings{where} AND event_type = 'breakdown'", params)
        today_storage = scalar(connection, f"SELECT SUM(COALESCE(file_size, 0)) FROM recordings{where}", params)
        total_storage = scalar(connection, "SELECT SUM(COALESCE(file_size, 0)) FROM recordings")
        video_count = scalar(connection, "SELECT COUNT(*) FROM recordings")
        avg_file_size = scalar(connection, "SELECT AVG(COALESCE(file_size, 0)) FROM recordings")
        avg_breakdown = scalar(connection, f"SELECT AVG(COALESCE(event_duration_seconds, duration_seconds, 0)) FROM recordings{where} AND event_type = 'breakdown'", params)
        longest_breakdown = scalar(connection, f"SELECT MAX(COALESCE(event_duration_seconds, duration_seconds, 0)) FROM recordings{where} AND event_type = 'breakdown'", params)
        latest_row = cursor.execute(
            f"SELECT TOP 1 * FROM recordings{where} ORDER BY started_at DESC, updated_at DESC",
            params,
        ).fetchone()
        machines = [row[0] for row in cursor.execute("SELECT DISTINCT camera_ip FROM recordings WHERE camera_ip IS NOT NULL ORDER BY camera_ip").fetchall()]
        trend_rows = cursor.execute(
            """
            SELECT SUBSTRING(started_at, 1, 10) AS day, COUNT(*) AS video_count, SUM(COALESCE(file_size, 0)) AS storage_used
            FROM recordings
            GROUP BY SUBSTRING(started_at, 1, 10)
            ORDER BY SUBSTRING(started_at, 1, 10) DESC
            LIMIT 14
            """
        ).fetchall()
        top_rows = cursor.execute(
            """
            SELECT file_name, file_path, file_size, started_at, event_type
            FROM recordings
            ORDER BY COALESCE(file_size, 0) DESC
            LIMIT 5
            """
        ).fetchall()

    for active_row in active_recording_index_rows(request.storage_root):
        if not row_matches_index_request(active_row, request):
            continue
        active_start = parse_iso_datetime(active_row.get('event_started_at') or active_row.get('started_at'))
        active_end = parse_iso_datetime(active_row.get('event_ended_at') or active_row.get('ended_at')) or datetime.now()
        if active_start and active_end:
            today_total += 1
            if active_row.get('event_type') == 'breakdown':
                today_breakdown += 1
                today_breakdown_duration += float(active_row.get('event_duration_seconds') or active_row.get('duration_seconds') or 0)
            elif active_row.get('event_type') in {'self_capture', 'manual'}:
                today_self_capture += 1
            else:
                today_minor += 1
            today_recorded += float(active_row.get('event_duration_seconds') or active_row.get('duration_seconds') or 0)
            today_storage += int(active_row.get('file_size') or 0)
        total_storage += int(active_row.get('file_size') or 0)
        video_count += 1
        latest_row = active_row

    week_storage = total_storage
    month_storage = total_storage
    return {
        'today': {
            'total_events': int(today_total),
            'minor_stoppage_count': int(today_minor),
            'breakdown_count': int(today_breakdown),
            'self_capture_count': int(today_self_capture),
            'recorded_duration_seconds': float(today_recorded),
            'breakdown_duration_seconds': float(today_breakdown_duration),
            'storage_used': int(today_storage),
        },
        'storage': {
            'today': int(today_storage),
            'week': int(week_storage),
            'month': int(month_storage),
            'total': int(total_storage),
            'video_count': int(video_count),
            'average_file_size': float(avg_file_size),
        },
        'breakdown': {
            'average_duration_seconds': float(avg_breakdown),
            'longest_duration_seconds': float(longest_breakdown),
        },
        'latest_event': dict(latest_row) if latest_row else None,
        'trend': [dict(row) for row in trend_rows],
        'top_heavy_videos': [dict(row) for row in top_rows],
        'machines': machines,
    }


REPORT_COLUMNS = [
    'S.No',
    'Production Date',
    'Shift',
    'Start Date & Time',
    'End Time',
    'Video Duration',
    'Event Duration',
    'File Size',
    'Event Type',
    'Downtime Type (L1)',
    'Category (L2)',
    'Sub-Reason (L3)',
    'Responsibility (Department)',
    'Person (HOD)',
    'Target Date',
    'Action / Remark',
    'Voice Note',
    'Status',
    'Actions',
    'Video Link',
]


def production_slot(value: object) -> tuple[str, str]:
    """('16/11/2026', 'C'): the plant day runs 06:00 to 05:59 next morning; shifts A 06-14, B 14-22, C 22-06."""
    started = parse_report_datetime(value)
    if not started:
        return '', ''
    shift = 'A' if 6 <= started.hour < 14 else 'B' if 14 <= started.hour < 22 else 'C'
    return (started - timedelta(hours=6)).strftime('%d/%m/%Y'), shift


def recording_export_records(request: RecordingIndexRequest) -> list[dict]:
    export_request = request.model_copy(update={'page': 1, 'page_size': 2000})
    rows = []
    total = 0
    page = 1
    while True:
        page_result = list_recording_index(export_request.model_copy(update={'page': page, 'page_size': 2000}))
        total = int(page_result.get('total') or 0)
        records = page_result.get('records', [])
        if not records:
            break
        rows.extend(records)
        if len(rows) >= total:
            break
        page += 1
    return sorted(rows, key=lambda row: str(row.get('started_at') or ''))


def recording_export_rows(request: RecordingIndexRequest, records: list[dict] | None = None) -> list[list[object]]:
    rows = records if records is not None else recording_export_records(request)
    report_rows = []
    for index, row in enumerate(rows, start=1):
        event_duration = row.get('event_duration_seconds') or row.get('duration_seconds') or ''
        
        # Parse reason into L1, L2, L3
        reason_str = row.get('reason') or ''
        reason_parts = reason_str.split(' - ')
        l1 = reason_parts[0] if len(reason_parts) > 0 else 'Pending reason'
        l2 = reason_parts[1] if len(reason_parts) > 1 else ''
        l3 = reason_parts[2] if len(reason_parts) > 2 else ''
        
        # Parse note into dictionary
        note_str = row.get('reason_note') or ''
        note_dict = {}
        for part in note_str.split(' | '):
            if ': ' in part:
                k, v = part.split(': ', 1)
                note_dict[k.strip()] = v.strip()
                
        production_date, shift = production_slot(row.get('event_started_at') or row.get('started_at'))
        report_rows.append([
            index,
            production_date,
            shift,
            format_report_datetime(row.get('started_at')),
            format_report_end(row.get('started_at'), row.get('event_ended_at') or row.get('ended_at')),
            format_report_duration(row.get('duration_seconds')),
            format_report_duration(event_duration),
            format_report_size(row.get('file_size')),
            event_type_label(row.get('event_type') or 'minor_stoppage'),
            l1,
            l2,
            l3,
            note_dict.get('Responsibility', ''),
            note_dict.get('Person', ''),
            note_dict.get('Target Date', ''),
            note_dict.get('Action', ''),
            # same text as the Event Report: the operator's edit, else the automatic transcript
            voice_note_label(row),
            report_status_label(row),
            report_action_label(row),
            'View Video' if report_video_url(row, request) else 'No video',
        ])
    return report_rows


def report_date_range_label(request: RecordingIndexRequest) -> str:
    if not request.start_at and not request.end_at:
        return 'All dates'
    start_text = format_report_datetime(request.start_at).split(',')[0] if request.start_at else 'Start'
    end_text = format_report_datetime(request.end_at).split(',')[0] if request.end_at else 'Now'
    return f'{start_text} to {end_text}'


def report_category_label(request: RecordingIndexRequest) -> str:
    if not request.event_type or request.event_type == 'all':
        return 'All Categories'
    return event_type_label(request.event_type)


def recording_export_summary_rows(request: RecordingIndexRequest) -> list[list[object]]:
    stats = recording_stats(request)
    total_events = int(stats.get('today', {}).get('total_events') or 0)
    total_duration = float(stats.get('today', {}).get('recorded_duration_seconds') or 0)
    avg_duration = total_duration / total_events if total_events else 0
    limit = int(load_helper_settings().max_record_seconds or MAX_GATE_RECORD_SECONDS)
    limit_text = f'{limit // 60} min' if limit % 60 == 0 else f'{limit} s'
    return [
        ['Machine Stoppage Report'],
        ['Date Range', report_date_range_label(request), 'Category', report_category_label(request)],
        [
            'Total Events',
            total_events,
            f'Minor Stoppage (< {limit_text})',
            int(stats.get('today', {}).get('minor_stoppage_count') or 0),
            f'Breakdown (> {limit_text})',
            int(stats.get('today', {}).get('breakdown_count') or 0),
            'Storage Used',
            format_report_size(stats.get('today', {}).get('storage_used')),
            'Avg Duration',
            format_report_duration(avg_duration),
        ],
        [],
    ]


def recording_export_csv(request: RecordingIndexRequest) -> str:
    records = recording_export_records(request)
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(REPORT_COLUMNS)
    writer.writerows(recording_export_rows(request, records=records))
    return output.getvalue()


def recording_export_xlsx(request: RecordingIndexRequest) -> bytes:
    records = recording_export_records(request)
    export_rows = recording_export_rows(request, records=records)
    header_row = 1
    rows = [REPORT_COLUMNS, *export_rows]
    hyperlinks = recording_export_hyperlinks(request, start_row=header_row + 1, records=records)
    row_styles = {}
    category_col_index = REPORT_COLUMNS.index('Event Type') if 'Event Type' in REPORT_COLUMNS else (REPORT_COLUMNS.index('Category') if 'Category' in REPORT_COLUMNS else -1)
    for offset, row in enumerate(export_rows, start=header_row + 1):
        if category_col_index >= 0 and len(row) > category_col_index and row[category_col_index] == 'Breakdown':
            row_styles[offset] = 4
    sheet_xml = build_xlsx_sheet(rows, hyperlinks, header_row=header_row, row_styles=row_styles)
    sheet_rels_xml = build_xlsx_sheet_rels(hyperlinks)
    workbook_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="Machine Stoppage" sheetId="1" r:id="rId1"/></sheets></workbook>"""
    workbook_rels_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/><Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/></Relationships>"""
    root_rels_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>"""
    content_types_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/><Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/></Types>"""
    styles_xml = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><fonts count="4"><font><sz val="11"/><name val="Calibri"/></font><font><b/><sz val="11"/><color rgb="FFFFFFFF"/><name val="Calibri"/></font><font><u/><sz val="11"/><color rgb="FF0563C1"/><name val="Calibri"/></font><font><b/><sz val="13"/><color rgb="FF102A43"/><name val="Calibri"/></font></fonts><fills count="6"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill><fill><patternFill patternType="solid"><fgColor rgb="FF1F2A44"/><bgColor indexed="64"/></patternFill></fill><fill><patternFill patternType="solid"><fgColor rgb="FFFFE4E6"/><bgColor indexed="64"/></patternFill></fill><fill><patternFill patternType="solid"><fgColor rgb="FFEFF6FF"/><bgColor indexed="64"/></patternFill></fill><fill><patternFill patternType="solid"><fgColor rgb="FFF8FAFC"/><bgColor indexed="64"/></patternFill></fill></fills><borders count="2"><border><left/><right/><top/><bottom/><diagonal/></border><border><left style="thin"><color rgb="FFD9E2F3"/></left><right style="thin"><color rgb="FFD9E2F3"/></right><top style="thin"><color rgb="FFD9E2F3"/></top><bottom style="thin"><color rgb="FFD9E2F3"/></bottom><diagonal/></border></borders><cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs><cellXfs count="7"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/><xf numFmtId="0" fontId="1" fillId="2" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment horizontal="center" vertical="center" wrapText="1"/></xf><xf numFmtId="0" fontId="0" fillId="0" borderId="1" xfId="0" applyBorder="1" applyAlignment="1"><alignment vertical="center" wrapText="1"/></xf><xf numFmtId="0" fontId="2" fillId="0" borderId="1" xfId="0" applyFont="1" applyBorder="1" applyAlignment="1"><alignment vertical="center" wrapText="1"/></xf><xf numFmtId="0" fontId="0" fillId="3" borderId="1" xfId="0" applyFill="1" applyBorder="1" applyAlignment="1"><alignment vertical="center" wrapText="1"/></xf><xf numFmtId="0" fontId="3" fillId="4" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment vertical="center" wrapText="1"/></xf><xf numFmtId="0" fontId="0" fillId="5" borderId="1" xfId="0" applyFill="1" applyBorder="1" applyAlignment="1"><alignment vertical="center" wrapText="1"/></xf></cellXfs></styleSheet>"""

    output = io.BytesIO()
    with zipfile.ZipFile(output, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('[Content_Types].xml', content_types_xml)
        archive.writestr('_rels/.rels', root_rels_xml)
        archive.writestr('xl/workbook.xml', workbook_xml)
        archive.writestr('xl/_rels/workbook.xml.rels', workbook_rels_xml)
        archive.writestr('xl/styles.xml', styles_xml)
        archive.writestr('xl/worksheets/sheet1.xml', sheet_xml)
        if hyperlinks:
            archive.writestr('xl/worksheets/_rels/sheet1.xml.rels', sheet_rels_xml)
    return output.getvalue()


def export_metadata_for_row(row: dict) -> dict:
    metadata_path = row.get('metadata_path')
    if not metadata_path:
        return {}
    path = Path(str(metadata_path))
    if not path.exists() or not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except Exception:
        return {}


def event_type_label(value: str) -> str:
    if value == 'breakdown':
        return 'Breakdown'
    if value == 'minor_stoppage':
        return 'Minor Stoppage'
    if value in {'self_capture', 'manual'}:
        return 'Self Capture'
    return value


def parse_report_datetime(value: object) -> datetime | None:
    if not value:
        return None
    text = str(value)
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def format_report_datetime(value: object) -> str:
    parsed = parse_report_datetime(value)
    if not parsed:
        return str(value or '')
    return parsed.strftime('%d/%m/%Y, %H:%M:%S')


def format_report_time(value: object) -> str:
    parsed = parse_report_datetime(value)
    if not parsed:
        return str(value or '')
    return parsed.strftime('%H:%M:%S')


def format_report_end(start: object, end: object) -> str:
    """End time alone, or date and time when the event ended on a later day (a breakdown can run overnight)."""
    started, ended = parse_report_datetime(start), parse_report_datetime(end)
    if ended and started and ended.date() != started.date():
        return format_report_datetime(end)
    return format_report_time(end)


def format_report_duration(value: object) -> str:
    if value in (None, ''):
        return '-'
    try:
        total_seconds = max(0, int(round(float(value))))
    except (TypeError, ValueError):
        return str(value)
    minutes, seconds = divmod(total_seconds, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f'{hours:02d}:{minutes:02d}:{seconds:02d}'
    return f'{minutes:02d}:{seconds:02d}'


def format_report_size(value: object) -> str:
    if value in (None, '', 0):
        return '-'
    try:
        size = float(value)
    except (TypeError, ValueError):
        return str(value)
    units = ['B', 'KB', 'MB', 'GB', 'TB']
    unit_index = 0
    while size >= 1024 and unit_index < len(units) - 1:
        size /= 1024
        unit_index += 1
    if unit_index == 0:
        return f'{int(round(size))} B'
    return f'{size:.1f} {units[unit_index]}'


def report_status_label(row: dict) -> str:
    if row.get('error'):
        return 'Error'
    status = str(row.get('status') or '').replace('_', ' ').strip()
    if not status:
        return 'Saved'
    return status.title()


def report_video_available(row: dict) -> bool:
    file_path = str(row.get('file_path') or '')
    if not file_path or file_path.startswith('event://') or row.get('recording_engine') == 'event':
        return False
    file_size = int(float(row.get('file_size') or 0))
    if not file_size:
        # older rows were indexed without file_size: check the file itself
        try:
            file_size = Path(file_path).stat().st_size
        except OSError:
            return False
    return file_size > 1024


def report_action_label(row: dict) -> str:
    return 'Download available' if report_video_available(row) else 'No video'


def normalized_public_helper_url(value: str | None) -> str:
    text = str(value or '').strip().rstrip('/')
    if not text or text.lower() in {'null', 'none', 'undefined'}:
        return ''
    if not text.startswith(('http://', 'https://')):
        text = f'http://{text}'
    return text


def report_video_url(row: dict, request: RecordingIndexRequest) -> str:
    base_url = normalized_public_helper_url(request.public_helper_url) or 'http://127.0.0.1:8010'
    if not report_video_available(row):
        return ''
    storage_root = quote(str(row.get('storage_root') or request.storage_root), safe='')
    file_path = quote(str(row.get('file_path') or ''), safe='')
    # clean=true: same noise-reduced playback copy as the Event Report's Play button
    return f'{base_url}/recording-file?storage_root={storage_root}&file_path={file_path}&clean=true'


def recording_export_hyperlinks(request: RecordingIndexRequest, start_row: int = 2, records: list[dict] | None = None) -> dict[str, str]:
    links: dict[str, str] = {}
    row_index = start_row
    link_col_idx = REPORT_COLUMNS.index('Video Link') if 'Video Link' in REPORT_COLUMNS else -1
    if link_col_idx == -1:
        return links
    link_column = xlsx_column_name(link_col_idx + 1)
    record_list = records if records is not None else recording_export_records(request)
    for row in record_list:
        url = report_video_url(row, request)
        if url:
            links[f'{link_column}{row_index}'] = url
        row_index += 1
    return links


def build_xlsx_sheet(
    rows: list[list[object]],
    hyperlinks: dict[str, str] | None = None,
    header_row: int = 1,
    row_styles: dict[int, int] | None = None,
) -> str:
    hyperlinks = hyperlinks or {}
    row_styles = row_styles or {}
    max_row = max(len(rows), 1)
    max_col = max((len(row) for row in rows), default=1)
    header_cells = [str(value) for value in rows[header_row - 1]] if len(rows) >= header_row else []
    wide = {'Voice Note': 55, 'Action / Remark': 30, 'Sub-Reason (L3)': 24, 'Category (L2)': 22}
    extra_cols = ''.join(
        f'<col min="{index}" max="{index}" width="{wide.get(header_cells[index - 1] if index <= len(header_cells) else "", 18)}" customWidth="1"/>'
        for index in range(11, max_col + 1)
    )
    last_cell = f'{xlsx_column_name(max_col)}{max_row}'
    xml_rows = []
    for row_index, row in enumerate(rows, start=1):
        cells = []
        for col_index, value in enumerate(row, start=1):
            cell_ref = f'{xlsx_column_name(col_index)}{row_index}'
            style_id = 1 if row_index == header_row else row_styles.get(row_index, 3 if cell_ref in hyperlinks else 2)
            style = f' s="{style_id}"'
            cells.append(f'<c r="{cell_ref}" t="inlineStr"{style}><is><t>{xlsx_cell_text(value)}</t></is></c>')
        xml_rows.append(f'<row r="{row_index}">{"".join(cells)}</row>')
    header_last_cell = f'{xlsx_column_name(max_col)}{header_row}'
    auto_filter = f'<autoFilter ref="A{header_row}:{header_last_cell}"/>' if rows else ''
    hyperlink_xml = ''
    if hyperlinks:
        refs = []
        for index, cell_ref in enumerate(hyperlinks, start=1):
            refs.append(f'<hyperlink ref="{cell_ref}" r:id="rId{index}"/>')
        hyperlink_xml = f'<hyperlinks>{"".join(refs)}</hyperlinks>'
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f'<dimension ref="A1:{last_cell}"/>'
        f'<sheetViews><sheetView workbookViewId="0"><pane ySplit="{header_row}" topLeftCell="A{header_row + 1}" activePane="bottomLeft" state="frozen"/></sheetView></sheetViews>'
        '<cols>'
        '<col min="1" max="1" width="8" customWidth="1"/>'
        '<col min="2" max="2" width="23" customWidth="1"/>'
        '<col min="3" max="3" width="14" customWidth="1"/>'
        '<col min="4" max="5" width="16" customWidth="1"/>'
        '<col min="6" max="6" width="14" customWidth="1"/>'
        '<col min="7" max="7" width="20" customWidth="1"/>'
        '<col min="8" max="8" width="14" customWidth="1"/>'
        '<col min="9" max="9" width="22" customWidth="1"/>'
        '<col min="10" max="10" width="18" customWidth="1"/>'
        f'{extra_cols}'
        '</cols>'
        f'<sheetData>{"".join(xml_rows)}</sheetData>'
        f'{auto_filter}'
        f'{hyperlink_xml}'
        '</worksheet>'
    )


def build_xlsx_sheet_rels(hyperlinks: dict[str, str]) -> str:
    relationships = []
    for index, url in enumerate(hyperlinks.values(), start=1):
        relationships.append(
            f'<Relationship Id="rId{index}" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink" '
            f'Target="{xlsx_cell_text(url)}" TargetMode="External"/>'
        )
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        f'{"".join(relationships)}'
        '</Relationships>'
    )


def xlsx_column_name(index: int) -> str:
    name = ''
    while index:
        index, remainder = divmod(index - 1, 26)
        name = chr(65 + remainder) + name
    return name or 'A'


def xlsx_cell_text(value: object) -> str:
    if value is None:
        return ''
    return xml_escape(str(value), {'"': '&quot;'})


def mjpeg_frames(ip: str, rtsp_port: int, username: str, password: str, channel: int, rtsp_path: str | None = None):
    last_placeholder_at = 0.0
    last_sent_frame_at = 0.0
    frame_delay = 1.0 / max(LIVE_PREVIEW_TARGET_FPS, 1.0)
    next_frame_at = 0.0
    ensure_shared_camera_worker(ip, rtsp_port, username, password, channel, rtsp_path)
    last_ensure_at = time.monotonic()
    while True:
        now = time.monotonic()
        if now < next_frame_at:
            time.sleep(min(next_frame_at - now, frame_delay / 2))
            continue
        frame_jpeg, _, _, source_frame_at = latest_shared_jpeg(max_age_seconds=LIVE_PREVIEW_STALE_SECONDS, include_frame_at=True)
        if frame_jpeg is None:
            # Long-lived viewer: keep checking that the shared worker is alive and progressing.
            if now - last_ensure_at >= 10.0:
                last_ensure_at = now
                ensure_shared_camera_worker(ip, rtsp_port, username, password, channel, rtsp_path)
            if now - last_placeholder_at >= 1.0:
                last_placeholder_at = now
                placeholder = placeholder_jpeg()
                if placeholder:
                    next_frame_at = time.monotonic() + frame_delay
                    yield (
                        b'--frame\r\n'
                        b'Content-Type: image/jpeg\r\n\r\n'
                        + placeholder
                        + b'\r\n'
                    )
            time.sleep(frame_delay)
            continue
        if source_frame_at and float(source_frame_at) <= last_sent_frame_at:
            time.sleep(min(frame_delay / 3, 0.02))
            continue
        last_sent_frame_at = float(source_frame_at or now)
        next_frame_at = time.monotonic() + frame_delay
        yield (
            b'--frame\r\n'
            b'Content-Type: image/jpeg\r\n\r\n'
            + frame_jpeg
            + b'\r\n'
        )
        time.sleep(frame_delay)


def record_camera_ffmpeg_worker(request: RecordingRequest) -> bool:
    _cs = camera_session()
    ffmpeg_path = ffmpeg_executable()
    if not ffmpeg_path:
        return False

    started_at = datetime.now()
    _, output_path, final_path = build_recording_paths(request.storage_root, request.ip, request.channel, started_at)
    if resolve_camera_key() == _DEFAULT_CAMERA_KEY['key']:
        # the plant-wide preview belongs to the default camera; other cameras must not move it
        ensure_shared_camera_worker(request.ip, request.rtsp_port, request.username, request.password, request.channel, request.rtsp_path)
    working_url = primary_rtsp_url(request.ip, request.rtsp_port, request.username, request.password, request.channel, request.rtsp_path)
    ffmpeg_success = False
    recording_state.update(
        {
            'running': True,
            'path': str(output_path),
            'started_at': started_at.isoformat(timespec='seconds'),
            'ended_at': None,
            'duration_seconds': None,
            'error': None,
            'frames': 0,
            'url': hide_secret(working_url, request.password),
            'metadata_path': None,
            'audio': 'enabled',
            'recording_engine': 'ffmpeg',
            'event_type': request.event_type,
            'event_started_at': recording_state.get('event_started_at') or started_at.isoformat(timespec='seconds'),
            'event_ended_at': None,
            'event_duration_seconds': None,
            'transcript': None,
            'transcript_status': None,
            'transcript_error': None,
            'transcribed_at': None,
            'auto_stopped': False,
        }
    )

    command = [
        ffmpeg_path,
        '-y',
        '-fflags',
        '+genpts',
        '-use_wallclock_as_timestamps',
        '1',
        '-rtsp_transport',
        'tcp',
        *rtsp_timeout_args(ffmpeg_path, RECORDING_RTSP_TIMEOUT_SECONDS),
        '-i',
        working_url,
        '-map',
        '0:v:0',
        '-map',
        '0:a?',
    ]
    codec = RECORDING_VIDEO_CODEC
    if codec == 'h264_mf' and not IS_WINDOWS:
        codec = 'copy'

    if codec == 'copy':
        command.extend(['-c:v', 'copy'])
    elif codec == 'h264_mf':
        command.extend([
            '-c:v',
            'h264_mf',
            '-b:v',
            RECORDING_BITRATE,
            '-vf',
            f'scale=min({RECORDING_MAX_WIDTH}\\,iw):-2,fps={RECORDING_TARGET_FPS:g}',
            '-fps_mode',
            'cfr',
            '-r',
            f'{RECORDING_TARGET_FPS:g}',
            '-video_track_timescale',
            '90000',
        ])
    else:
        command.extend([
            '-c:v',
            'libx264',
            '-preset',
            RECORDING_PRESET,
            '-crf',
            str(RECORDING_CRF),
            '-threads',
            str(int(os.getenv('RECORDING_FFMPEG_THREADS', '2'))),
            '-vf',
            f'scale=min({RECORDING_MAX_WIDTH}\\,iw):-2,fps={RECORDING_TARGET_FPS:g}',
            '-fps_mode',
            'cfr',
            '-r',
            f'{RECORDING_TARGET_FPS:g}',
            '-video_track_timescale',
            '90000',
        ])
    command.extend([
        '-c:a',
        'aac',
        '-af',
        RECORDING_AUDIO_FILTER,
        '-ar',
        '44100',
        '-b:a',
        '96k',
        '-max_muxing_queue_size',
        '1024',
        # No +faststart: it rewrites the whole file when recording stops (many seconds for a
        # one-hour breakdown), and a stop during that rewrite left a file without its index
        # ("moov atom not found"). Without it the index is written in well under a second;
        # browsers still play/seek it via range requests, and playback uses the faststart clean copy.
        str(output_path),
    ])

    try:
        _cs.recording_process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        while not recording_stop_event.is_set() and _cs.recording_process.poll() is None:
            time.sleep(0.25)
        if _cs.recording_process.poll() is None and not (output_path.exists() and output_path.stat().st_size > 0):
            # stopped while still connecting: nothing to finish, so do not wait for FFmpeg
            try:
                _cs.recording_process.kill()
                _cs.recording_process.wait(timeout=5)
            except Exception:
                pass
            recording_state['error'] = 'Stopped before the camera sent any video.'
        if _cs.recording_process.poll() is None:
            try:
                _cs.recording_process.communicate(input=b'q', timeout=RECORDING_FINALIZE_SECONDS)
            except Exception:
                try:
                    _cs.recording_process.terminate()
                    _cs.recording_process.wait(timeout=5)
                except Exception:
                    try:
                        _cs.recording_process.kill()
                    except Exception:
                        pass
        stderr = b''
        if _cs.recording_process and not recording_state.get('error') and _cs.recording_process.returncode not in (0, None, 255) and (not output_path.exists() or output_path.stat().st_size == 0):
            recording_state['error'] = stderr.decode(errors='ignore') or f'FFmpeg exited with {_cs.recording_process.returncode}'
    except Exception as exc:
        if not (output_path.exists() and output_path.stat().st_size > 50000):
            recording_state['error'] = str(exc)
    finally:
        ended_at = datetime.now()
        duration_seconds = max((ended_at - started_at).total_seconds(), 0)
        event_type = recording_state.get('event_type') or request.event_type
        auto_stopped_breakdown = bool(recording_state.get('auto_stopped')) and event_type == 'breakdown'
        metadata = {
            'camera_ip': request.ip,
            'channel': request.channel,
            'started_at': started_at.isoformat(timespec='seconds'),
            'ended_at': ended_at.isoformat(timespec='seconds'),
            'duration_seconds': round(duration_seconds, 2),
            'status': 'failed' if recording_state.get('error') else 'completed',
            'error': recording_state.get('error'),
            'source_url': recording_state.get('url'),
            'recording_engine': 'ffmpeg',
            'audio': 'enabled',
            'compression': {
                'max_width': RECORDING_MAX_WIDTH,
                'target_fps': RECORDING_TARGET_FPS,
                'video_codec': RECORDING_VIDEO_CODEC,
                'crf': RECORDING_CRF,
                'profile': 'storage-balanced',
                'audio_filter': RECORDING_AUDIO_FILTER,
            },
            'auto_stopped': bool(recording_state.get('auto_stopped')),
            'event_type': event_type,
            'event_started_at': recording_state.get('event_started_at') or started_at.isoformat(timespec='seconds'),
            'event_ended_at': recording_state.get('event_ended_at') or (None if auto_stopped_breakdown else ended_at.isoformat(timespec='seconds')),
            'event_duration_seconds': recording_state.get('event_duration_seconds') or (None if auto_stopped_breakdown else round(duration_seconds, 2)),
            'reason_category': recording_state.get('reason_category'),
            'reason': recording_state.get('reason'),
            'reason_note': recording_state.get('reason_note'),
            'reason_submitted_by': recording_state.get('reason_submitted_by'),
            'reason_submitted_at': recording_state.get('reason_submitted_at'),
            'transcript': recording_state.get('transcript'),
            'transcript_status': recording_state.get('transcript_status'),
            'transcript_error': recording_state.get('transcript_error'),
            'transcribed_at': recording_state.get('transcribed_at'),
        }
        has_valid_video = output_path.exists() and output_path.stat().st_size > 0
        if has_valid_video and recording_state.get('error') and 'Cannot send input' in str(recording_state.get('error')):
            recording_state['error'] = None

        if has_valid_video and not recording_state.get('error'):
            end_suffix = ended_at.strftime('%H%M%S')
            target_path = final_path.with_name(f'{final_path.stem}_to_{end_suffix}{final_path.suffix}')
            if target_path.exists():
                target_path = final_path.with_name(f'{final_path.stem}_to_{end_suffix}_{int(time.time())}{final_path.suffix}')
            output_path.replace(target_path)
            has_audio = media_file_has_audio(target_path)
            metadata['audio'] = 'enabled' if has_audio else 'disabled; no audio stream in camera output'
            metadata['file_name'] = target_path.name
            metadata['relative_path_hint'] = str(target_path)
            sidecar_path = metadata_path_for(target_path)
            atomic_write_json(sidecar_path, metadata)
            index_recording_file(request.storage_root, target_path, metadata)
            recording_state['path'] = str(target_path)
            recording_state['metadata_path'] = str(sidecar_path)
            recording_state['audio'] = metadata['audio']
            if has_audio:
                schedule_recording_transcription(request.storage_root, target_path)
            else:
                write_transcription_metadata(
                    request.storage_root,
                    target_path,
                    None,
                    'skipped',
                    'No audio stream found in recording.',
                )
            ffmpeg_success = True
        recording_state['ended_at'] = ended_at.isoformat(timespec='seconds')
        recording_state['duration_seconds'] = round(duration_seconds, 2)
        recording_state['running'] = False
        _cs.recording_process = None
    return ffmpeg_success or recording_stop_event.is_set()


def camera_rtsp_reachable(ip: str, port: int, timeout: float = 3.0) -> bool:
    try:
        with socket.create_connection((ip, int(port or 554)), timeout=timeout):
            return True
    except OSError:
        return False


def record_camera_worker(request: RecordingRequest):
    if not camera_rtsp_reachable(request.ip, request.rtsp_port):
        now_text = datetime.now().isoformat(timespec='seconds')
        recording_state.update({
            'running': False,
            'path': None,
            'ended_at': now_text,
            'error': f'Camera {request.ip}:{request.rtsp_port} is not reachable (no answer on the network).',
        })
        return
    if USE_FFMPEG_RECORDING and record_camera_ffmpeg_worker(request):
        return
    recording_state.update(
        {
            'running': True,
            'path': None,
            'metadata_path': None,
            'error': None,
            'frames': 0,
            'audio': 'disabled; ffmpeg failed, using video-only fallback',
            'recording_engine': 'opencv',
            'event_type': recording_state.get('event_type') or request.event_type,
            'event_started_at': recording_state.get('event_started_at') or datetime.now().isoformat(timespec='seconds'),
            'event_ended_at': None,
            'event_duration_seconds': None,
        }
    )
    capture = None
    writer = None
    output_path = None
    final_path = None
    started_at = datetime.now()
    fps = 15.0
    width = None
    height = None
    output_width = None
    output_height = None
    source_fps = 15.0
    codec_used = None
    try:
        working_url = None
        first_frame = None
        use_shared = resolve_camera_key() == _DEFAULT_CAMERA_KEY['key']
        if use_shared:
            ensure_shared_camera_worker(request.ip, request.rtsp_port, request.username, request.password, request.channel, request.rtsp_path)
            wait_until = time.monotonic() + 5.0
            while time.monotonic() < wait_until:
                first_frame, working_url, source_fps = latest_shared_frame(max_age_seconds=2.0)
                if first_frame is not None:
                    break
                time.sleep(0.05)

        if first_frame is None:
            for url in rtsp_urls(request.ip, request.rtsp_port, request.username, request.password, request.channel, request.rtsp_path):
                capture = cv2.VideoCapture()
                capture.set(cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, RTSP_RECORD_OPEN_TIMEOUT_MS)
                capture.set(cv2.CAP_PROP_READ_TIMEOUT_MSEC, RTSP_RECORD_OPEN_TIMEOUT_MS)
                capture.open(url, cv2.CAP_FFMPEG)
                if not capture.isOpened():
                    capture.release()
                    capture = None
                    continue
                ok, frame = capture.read()
                if ok and frame is not None:
                    working_url = url
                    first_frame = frame
                    break
                capture.release()
                capture = None

        if capture is None or first_frame is None or working_url is None:
            if first_frame is None or working_url is None:
                raise RuntimeError('Camera RTSP stream open nahi hua.')

        height, width = first_frame.shape[:2]
        if capture is not None:
            source_fps = capture.get(cv2.CAP_PROP_FPS)
        if source_fps <= 0 or source_fps > 60:
            source_fps = 15.0
        fps = min(float(source_fps), RECORDING_TARGET_FPS)
        output_width, output_height = compressed_recording_geometry(width, height)

        _, output_path, final_path = build_recording_paths(request.storage_root, request.ip, request.channel, started_at)
        codec_used = None
        for codec_name in ('mp4v', 'avc1', 'H264', 'X264'):
            writer = cv2.VideoWriter(str(output_path), cv2.VideoWriter_fourcc(*codec_name), fps, (output_width, output_height))
            if writer.isOpened():
                codec_used = codec_name
                break
            writer.release()
            writer = None
        if writer is None or not writer.isOpened():
            raise RuntimeError(f'Video writer open nahi hua: {output_path}')

        recording_state.update(
            {
                'running': True,
                'path': str(output_path),
                'started_at': started_at.isoformat(timespec='seconds'),
                'ended_at': None,
                'duration_seconds': None,
                'error': None,
                'frames': 0,
                'url': hide_secret(working_url, request.password),
                'metadata_path': None,
                'audio': 'disabled; install ffmpeg for audio',
                'recording_engine': 'opencv',
                'recording_quality': f'compressed {output_width}x{output_height} @ {fps:.1f}fps',
                'event_type': request.event_type,
                'event_started_at': recording_state.get('event_started_at') or started_at.isoformat(timespec='seconds'),
                'event_ended_at': None,
                'transcript': None,
                'transcript_status': None,
                'transcript_error': None,
                'transcribed_at': None,
                'event_duration_seconds': None,
                'auto_stopped': False,
            }
        )

        first_output_frame = prepare_recording_frame(first_frame, output_width, output_height)
        writer.write(first_output_frame)
        recording_state['frames'] = 1
        last_output_frame = first_output_frame
        frame_interval = 1.0 / max(float(fps), 1.0)
        next_write_at = time.monotonic() + frame_interval

        def write_due_frames(frame, now_monotonic: float):
            nonlocal next_write_at
            if frame is None or now_monotonic < next_write_at:
                return 0
            frames_written = 0
            max_burst_frames = max(int(float(fps) * 3), 1)
            while next_write_at <= now_monotonic and frames_written < max_burst_frames:
                writer.write(frame)
                frames_written += 1
                next_write_at += frame_interval
            recording_state['frames'] = int(recording_state.get('frames') or 0) + frames_written
            return frames_written

        while not recording_stop_event.is_set():
            if capture is None:
                frame, _, _ = latest_shared_frame(max_age_seconds=2.0)
                ok = frame is not None
            else:
                ok, frame = capture.read()
            now_monotonic = time.monotonic()
            if not ok or frame is None:
                write_due_frames(last_output_frame, now_monotonic)
                time.sleep(0.1)
                continue
            output_frame = prepare_recording_frame(frame, output_width, output_height)
            last_output_frame = output_frame
            write_due_frames(output_frame, now_monotonic)
    except Exception as exc:
        recording_state['error'] = str(exc)
    finally:
        if writer is not None:
            writer.release()
        if capture is not None:
            capture.release()
        ended_at = datetime.now()
        duration_seconds = max((ended_at - started_at).total_seconds(), 0)
        frames = int(recording_state.get('frames') or 0)
        event_type = recording_state.get('event_type') or request.event_type
        auto_stopped_breakdown = bool(recording_state.get('auto_stopped')) and event_type == 'breakdown'
        metadata = {
            'camera_ip': request.ip,
            'channel': request.channel,
            'started_at': started_at.isoformat(timespec='seconds'),
            'ended_at': ended_at.isoformat(timespec='seconds'),
            'duration_seconds': round(duration_seconds, 2),
            'frames': frames,
            'fps': round(float(fps), 2),
            'width': output_width,
            'height': output_height,
            'source_width': width,
            'source_height': height,
            'source_fps': round(float(source_fps), 2),
            'codec': codec_used,
            'compression': {
                'max_width': RECORDING_MAX_WIDTH,
                'target_fps': RECORDING_TARGET_FPS,
                'profile': 'storage-balanced',
            },
            'status': 'failed' if recording_state.get('error') else 'completed',
            'error': recording_state.get('error'),
            'source_url': recording_state.get('url'),
            'recording_engine': 'opencv',
            'audio': 'disabled; install ffmpeg for audio',
            'auto_stopped': bool(recording_state.get('auto_stopped')),
            'event_type': event_type,
            'event_started_at': recording_state.get('event_started_at') or started_at.isoformat(timespec='seconds'),
            'event_ended_at': recording_state.get('event_ended_at') or (None if auto_stopped_breakdown else ended_at.isoformat(timespec='seconds')),
            'event_duration_seconds': recording_state.get('event_duration_seconds') or (None if auto_stopped_breakdown else round(duration_seconds, 2)),
            'reason_category': recording_state.get('reason_category'),
            'reason': recording_state.get('reason'),
            'reason_note': recording_state.get('reason_note'),
            'reason_submitted_by': recording_state.get('reason_submitted_by'),
            'reason_submitted_at': recording_state.get('reason_submitted_at'),
            'transcript': recording_state.get('transcript'),
            'transcript_status': recording_state.get('transcript_status'),
            'transcript_error': recording_state.get('transcript_error'),
            'transcribed_at': recording_state.get('transcribed_at'),
        }
        if output_path and output_path.exists():
            target_path = final_path or output_path
            if final_path:
                end_suffix = ended_at.strftime('%H%M%S')
                target_path = final_path.with_name(f'{final_path.stem}_to_{end_suffix}{final_path.suffix}')
                if target_path.exists():
                    target_path = final_path.with_name(f'{final_path.stem}_to_{end_suffix}_{int(time.time())}{final_path.suffix}')
                output_path.replace(target_path)
            metadata['file_name'] = target_path.name
            metadata['relative_path_hint'] = str(target_path)
            sidecar_path = metadata_path_for(target_path)
            atomic_write_json(sidecar_path, metadata)
            index_recording_file(request.storage_root, target_path, metadata)
            recording_state['path'] = str(target_path)
            recording_state['metadata_path'] = str(sidecar_path)
            if metadata.get('audio') == 'enabled':
                schedule_recording_transcription(request.storage_root, target_path)
        recording_state['ended_at'] = ended_at.isoformat(timespec='seconds')
        recording_state['duration_seconds'] = round(duration_seconds, 2)
        recording_state['running'] = False



@app.post('/verify')
def verify(request: CameraRequest):
    ensure_shared_camera_worker(request.ip, request.rtsp_port, request.username, request.password, request.channel, request.rtsp_path)
    time.sleep(8.0)
    frame, url, _ = latest_shared_frame(max_age_seconds=10.0)
    if frame is not None:
        return {'ok': True, 'method': 'rtsp', 'url': hide_secret(url or '', request.password)}
    if tcp_reachable(request.ip, request.rtsp_port):
        raise HTTPException(
            status_code=400,
            detail='RTSP port reachable but no video frame received. Check camera password, RTSP enabled setting, channel, and stream path.',
        )
    raise HTTPException(status_code=400, detail='Camera RTSP port is not reachable.')


@app.post('/camera-diagnostics')
def camera_diagnostics(request: CameraRequest):
    http_candidates = camera_base_url_candidates(request.ip, request.http_port)
    rtsp_candidates = rtsp_urls(
        request.ip,
        request.rtsp_port,
        request.username,
        request.password,
        request.channel,
        request.rtsp_path,
    )
    http_reachable = tcp_reachable(request.ip, request.http_port, timeout=2.0)
    rtsp_reachable = tcp_reachable(request.ip, request.rtsp_port, timeout=2.0)
    frame, url, _ = latest_shared_frame(max_age_seconds=5.0)
    with shared_camera_lock:
        worker_key = shared_camera_state.get('key')
        worker_running = shared_camera_state.get('running')
        worker_error = shared_camera_state.get('last_error')

    if not rtsp_reachable:
        likely_cause = (
            f'RTSP {request.ip}:{request.rtsp_port} is not reachable from this helper PC. '
            'This is normally network route/VLAN/firewall/camera RTSP service, not React UI.'
        )
    elif frame is None:
        likely_cause = (
            'RTSP TCP is reachable but no frame is available. Check camera credentials, RTSP enabled setting, '
            'channel number, and stream path.'
        )
    else:
        likely_cause = 'Camera stream is producing frames.'

    return {
        'ip': request.ip,
        'configured': {
            'http_port': request.http_port,
            'rtsp_port': request.rtsp_port,
            'channel': request.channel,
            'rtsp_path': normalize_rtsp_path(request.rtsp_path, request.channel),
        },
        'tcp': {
            'http_reachable': http_reachable,
            'rtsp_reachable': rtsp_reachable,
        },
        'http_base_candidates': http_candidates,
        'rtsp_url_candidates': [hide_secret(item, request.password) for item in rtsp_candidates[:8]],
        'shared_worker': {
            'running': worker_running,
            'same_camera': worker_key == shared_camera_key(
                request.ip,
                request.rtsp_port,
                request.username,
                request.password,
                request.channel,
                request.rtsp_path,
            ),
            'has_recent_frame': frame is not None,
            'url': hide_secret(url or '', request.password),
            'last_error': worker_error,
        },
        'likely_cause': likely_cause,
    }


@app.post('/recordings')
def recordings(request: CameraRequest):
    if not request.start_at or not request.end_at:
        raise HTTPException(status_code=400, detail='start_at and end_at are required')
    try:
        http, session_id, base_url = login_camera(request.ip, request.http_port, request.username, request.password)
        instance = rpc(http, base_url, session_id, 'mediaFileFind.factory.create', None, request_id=3)
        object_id = instance.get('result') or instance.get('object') or instance
        condition = {
            'Channel': request.channel - 1,
            'StartTime': request.start_at,
            'EndTime': request.end_at,
            'Types': ['dav'],
        }

        records = []
        try:
            rpc(http, base_url, session_id, 'mediaFileFind.findFile', condition, object_id=object_id, request_id=4)
            while True:
                page = rpc(
                    http,
                    base_url,
                    session_id,
                    'mediaFileFind.findNextFile',
                    {'count': 100},
                    object_id=object_id,
                    request_id=5,
                )
                infos = page.get('infos') or []
                records.extend(infos)
                if page.get('found', len(infos)) < 100:
                    break
        finally:
            try:
                rpc(http, base_url, session_id, 'mediaFileFind.close', None, object_id=object_id, request_id=6)
                rpc(http, base_url, session_id, 'mediaFileFind.destroy', None, object_id=object_id, request_id=7)
            except Exception:
                pass
        records.sort(key=lambda item: item.get('StartTime', ''), reverse=True)
        return {'records': records}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post('/stream-urls')
def stream_urls(request: CameraRequest):
    try:
        http, session_id, base_url = login_camera(request.ip, request.http_port, request.username, request.password)
        result = rpc(
            http,
            base_url,
            session_id,
            'StreamUrlService.getUrls',
            {
                'protocol': 'RTMP',
                'type': 'live',
                'streamopt': {'channel': request.channel - 1, 'subtype': 0},
            },
            request_id=8,
        )
        return {'stream_urls': result}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post('/live-frame')
def live_frame(request: CameraRequest):
    ensure_shared_camera_worker(request.ip, request.rtsp_port, request.username, request.password, request.channel, request.rtsp_path)
    frame, url, _ = latest_shared_frame(max_age_seconds=2.0)
    if frame is not None:
        ok, encoded = cv2.imencode('.jpg', frame)
        if ok:
            return {'url': url, 'frame': base64.b64encode(encoded.tobytes()).decode()}

    errors = []
    http = requests.Session()
    for url in snapshot_urls(request.ip, request.http_port, request.channel):
        try:
            response = http.get(url, auth=(request.username, request.password), timeout=10, verify=False)
            if response.ok and response.content:
                content_type = response.headers.get('content-type', '')
                if 'image' in content_type or response.content.startswith(b'\xff\xd8'):
                    return {
                        'url': hide_secret(url, request.password),
                        'frame': base64.b64encode(response.content).decode(),
                    }
            errors.append(f'snapshot failed {response.status_code}: {hide_secret(url, request.password)}')
        except requests.RequestException as exc:
            errors.append(f'snapshot error {hide_secret(str(exc), request.password)}')

    for url in rtsp_urls(request.ip, request.rtsp_port, request.username, request.password, request.channel, request.rtsp_path):
        capture = cv2.VideoCapture(url, cv2.CAP_FFMPEG)
        try:
            if not capture.isOpened():
                errors.append(f'open failed: {hide_secret(url, request.password)}')
                continue
            ok, frame = capture.read()
            if ok and frame is not None:
                ok, encoded = cv2.imencode('.jpg', frame)
                if ok:
                    return {'url': url, 'frame': base64.b64encode(encoded.tobytes()).decode()}
            errors.append(f'frame failed: {hide_secret(url, request.password)}')
        finally:
            capture.release()
    raise HTTPException(status_code=400, detail='; '.join(errors[-3:]))


@app.get('/live.jpg')
def live_jpeg(
    ip: str,
    rtsp_port: int = 554,
    username: str = 'admin',
    password: str = '',
    channel: int = 1,
    rtsp_path: str | None = None,
):
    ensure_shared_camera_worker(ip, rtsp_port, username, password, channel, rtsp_path)
    frame_jpeg, _, _, frame_at = latest_shared_jpeg(max_age_seconds=8.0, include_frame_at=True)
    if frame_jpeg is None:
        content = placeholder_jpeg('Camera reconnecting')
        headers = {
            'Cache-Control': 'no-store, no-cache, must-revalidate, max-age=0',
            'Pragma': 'no-cache',
            'X-Live-Frame-Age': '',
        }
        return Response(content=content, media_type='image/jpeg', headers=headers, status_code=200)

    age = max(time.monotonic() - float(frame_at), 0.0) if frame_at else 0.0
    return Response(
        content=frame_jpeg,
        media_type='image/jpeg',
        headers={
            'Cache-Control': 'no-store, no-cache, must-revalidate, max-age=0',
            'Pragma': 'no-cache',
            'X-Live-Frame-Age': f'{age:.3f}',
        },
    )


@app.get('/mjpeg')
def mjpeg_stream(
    ip: str,
    rtsp_port: int = 554,
    username: str = 'admin',
    password: str = '',
    channel: int = 1,
    rtsp_path: str | None = None,
):
    return StreamingResponse(
        mjpeg_frames(ip, rtsp_port, username, password, channel, rtsp_path),
        media_type='multipart/x-mixed-replace; boundary=frame',
        headers={
            'Cache-Control': 'no-store, no-cache, must-revalidate, max-age=0',
            'Pragma': 'no-cache',
            'X-Accel-Buffering': 'no',
        },
    )


def live_video_response(
    ip: str,
    rtsp_port: int,
    username: str,
    password: str,
    channel: int,
    rtsp_path: str | None = None,
):
    ffmpeg_path = ffmpeg_executable()
    if not ffmpeg_path:
        raise HTTPException(status_code=503, detail='FFmpeg is required for smooth live video.')

    ensure_shared_camera_worker(ip, rtsp_port, username, password, channel, rtsp_path)
    working_url = primary_rtsp_url(ip, rtsp_port, username, password, channel, rtsp_path)
    keyframe_seconds = 2
    gop_size = max(int(LIVE_VIDEO_TARGET_FPS * keyframe_seconds), 1)
    command = [
        ffmpeg_path,
        '-nostdin',
        '-hide_banner',
        '-loglevel',
        'error',
        '-fflags',
        '+genpts+nobuffer',
        '-flags',
        'low_delay',
        '-use_wallclock_as_timestamps',
        '1',
        '-rtsp_transport',
        LIVE_RTSP_TRANSPORT,
        *rtsp_timeout_args(ffmpeg_path),
        '-i',
        working_url,
        '-map',
        '0:v:0',
        '-map',
        '0:a?',
        '-c:v',
        'libx264',
        '-preset',
        'ultrafast',
        '-tune',
        'zerolatency',
        '-threads',
        str(int(os.getenv('RECORDING_FFMPEG_THREADS', '2'))),
        '-pix_fmt',
        'yuv420p',
        '-vf',
        f'scale=min({LIVE_VIDEO_MAX_WIDTH}\\,iw):-2,fps={LIVE_VIDEO_TARGET_FPS:g}',
        '-b:v',
        LIVE_VIDEO_BITRATE,
        '-maxrate',
        LIVE_VIDEO_MAXRATE,
        '-bufsize',
        LIVE_VIDEO_BUFSIZE,
        '-g',
        str(gop_size),
        '-keyint_min',
        str(gop_size),
        '-sc_threshold',
        '0',
        '-c:a',
        'aac',
        '-af',
        LIVE_AUDIO_FILTER,
        '-ac',
        '1',
        '-ar',
        '44100',
        '-b:a',
        '64k',
        '-movflags',
        'frag_keyframe+empty_moov+default_base_moof',
        '-f',
        'mp4',
        'pipe:1',
    ]

    def stream_video():
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        try:
            if not process.stdout:
                return
            while True:
                chunk = process.stdout.read(16384)
                if not chunk:
                    break
                yield chunk
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()

    return StreamingResponse(
        stream_video(),
        media_type='video/mp4',
        headers={
            'Cache-Control': 'no-store, no-cache, must-revalidate, max-age=0',
            'Pragma': 'no-cache',
            'X-Accel-Buffering': 'no',
        },
    )


@app.get('/live.mp4')
def live_video_stream(
    ip: str,
    rtsp_port: int = 554,
    username: str = 'admin',
    password: str = '',
    channel: int = 1,
    rtsp_path: str | None = None,
):
    return live_video_response(ip, rtsp_port, username, password, channel, rtsp_path)


def live_audio_response(
    ip: str,
    rtsp_port: int,
    username: str,
    password: str,
    channel: int,
    rtsp_path: str | None = None,
):
    ffmpeg_path = ffmpeg_executable()
    if not ffmpeg_path:
        raise HTTPException(status_code=503, detail='FFmpeg is required for live audio.')

    ensure_shared_camera_worker(ip, rtsp_port, username, password, channel, rtsp_path)
    working_url = primary_rtsp_url(ip, rtsp_port, username, password, channel, rtsp_path)
    command = [
        ffmpeg_path,
        '-nostdin',
        '-hide_banner',
        '-loglevel',
        'error',
        '-rtsp_transport',
        'tcp',
        '-probesize',
        '65536',
        '-analyzeduration',
        '200000',
        '-fflags',
        '+genpts+nobuffer',
        '-flags',
        'low_delay',
        '-use_wallclock_as_timestamps',
        '1',
        *rtsp_timeout_args(ffmpeg_path),
        '-i',
        working_url,
        '-vn',
        '-af',
        LIVE_AUDIO_FILTER,
        '-ac',
        '1',
        '-ar',
        '22050',
        '-f',
        'mp3',
        '-codec:a',
        'libmp3lame',
        '-b:a',
        '64k',
        'pipe:1',
    ]

    def stop(*processes):
        # Called from the generator's finally while the request is being cancelled: never block
        # (or await) here. Kill now, reap in a background thread.
        for process in processes:
            if process and process.poll() is None:
                try:
                    process.kill()
                except Exception:
                    pass
        threading.Thread(target=lambda: [p.wait() for p in processes if p], daemon=True).start()

    def kill_when_unread(state: dict, *processes):
        # When the browser leaves, Starlette may leave the generator parked at `yield` without
        # closing it, so its finally (and stop()) runs only whenever it is garbage-collected.
        # Without this guard every "Audio ON" could leak ffmpeg + one camera RTSP session.
        def watch():
            while any(p.poll() is None for p in processes):
                if time.monotonic() - state['pulled_at'] > LIVE_AUDIO_IDLE_KILL_SECONDS:
                    stop(*processes)
                    return
                time.sleep(1.0)
        threading.Thread(target=watch, daemon=True, name='live-audio-consumer-watchdog').start()

    async def stream_audio():
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        state = {'pulled_at': time.monotonic()}
        kill_when_unread(state, process)
        try:
            while True:
                chunk = await asyncio.to_thread(process.stdout.read, 4096)
                if not chunk:
                    break
                yield chunk
                state['pulled_at'] = time.monotonic()
        finally:
            stop(process)

    async def stream_audio_speech_only(session):
        # camera -> ffmpeg (decode + light denoise, 16 kHz PCM) -> SpeechGate -> ffmpeg (MP3) -> browser
        decode_command = command[:command.index('-vn') + 1] + [
            '-af', LIVE_AUDIO_PREFILTER, '-ac', '1', '-ar', str(SPEECH_GATE_SAMPLE_RATE), '-f', 's16le', 'pipe:1',
        ]
        encode_command = [
            ffmpeg_path, '-nostdin', '-hide_banner', '-loglevel', 'error',
            '-f', 's16le', '-ar', str(SPEECH_GATE_SAMPLE_RATE), '-ac', '1', '-i', 'pipe:0',
            *(['-af', LIVE_AUDIO_OUTPUT_FILTER] if LIVE_AUDIO_OUTPUT_FILTER else []),
            '-ar', '22050', '-f', 'mp3', '-codec:a', 'libmp3lame', '-b:a', '64k', '-flush_packets', '1', 'pipe:1',
        ]
        decoder = subprocess.Popen(decode_command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        encoder = subprocess.Popen(encode_command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        gate = SpeechGate(session, floor_db=LIVE_AUDIO_GATE_FLOOR_DB)

        def pump():
            leftover = b''
            try:
                while True:
                    raw = decoder.stdout.read(4096)
                    if not raw:
                        break
                    raw = leftover + raw
                    usable = len(raw) - (len(raw) % 2)
                    leftover = raw[usable:]
                    samples = np.frombuffer(raw[:usable], dtype=np.int16).astype(np.float32) / 32768.0
                    gated = gate.process(samples)
                    if len(gated):
                        encoder.stdin.write((np.clip(gated, -1.0, 1.0) * 32767).astype(np.int16).tobytes())
                        encoder.stdin.flush()
            except (BrokenPipeError, OSError, ValueError):
                pass
            finally:
                try:
                    encoder.stdin.close()
                except Exception:
                    pass

        threading.Thread(target=pump, daemon=True, name='live-audio-speech-gate').start()
        state = {'pulled_at': time.monotonic()}
        kill_when_unread(state, decoder, encoder)
        try:
            while True:
                chunk = await asyncio.to_thread(encoder.stdout.read, 4096)
                if not chunk:
                    break
                yield chunk
                state['pulled_at'] = time.monotonic()
        finally:
            stop(decoder, encoder)

    vad_session = speech_gate_session() if LIVE_AUDIO_SPEECH_GATE else None
    return StreamingResponse(
        stream_audio_speech_only(vad_session) if vad_session is not None else stream_audio(),
        media_type='audio/mpeg',
        headers={
            'Cache-Control': 'no-store, no-cache, must-revalidate',
            'Pragma': 'no-cache',
            'X-Accel-Buffering': 'no',
            'Accept-Ranges': 'none',
        },
    )


@app.get('/api/hierarchy/cameras/{camera_id}/audio.mp3')
def camera_hierarchy_audio_stream(camera_id: int):
    """Streams live MP3 audio from the microphone of a specific camera in the hierarchy."""
    env = os.environ.get('ENVIRONMENT', 'development')
    prefix = os.environ.get('DB_TABLE_PREFIX_DEV', 'dev_') if env == 'development' else ''
    t_cameras = f"{prefix}cam_cameras"
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            f"SELECT camera_ip, rtsp_port, username, password, channel, rtsp_path FROM {t_cameras} WHERE id = ?",
            (camera_id,),
        )
        row = cursor.fetchone()
        if not row:
            raise HTTPException(status_code=404, detail='Camera not found')
        ip, rtsp_port, username, password, channel, rtsp_path = row
    return live_audio_response(ip, rtsp_port, username, password or '', channel, rtsp_path)


@app.get('/audio.mp3')
def audio_stream(
    ip: str,
    rtsp_port: int = 554,
    username: str = 'admin',
    password: str = '',
    channel: int = 1,
    rtsp_path: str | None = None,
):
    return live_audio_response(ip, rtsp_port, username, password, channel, rtsp_path)


@app.get('/audio.wav')
def legacy_audio_stream(
    ip: str,
    rtsp_port: int = 554,
    username: str = 'admin',
    password: str = '',
    channel: int = 1,
    rtsp_path: str | None = None,
):
    return live_audio_response(ip, rtsp_port, username, password, channel, rtsp_path)


@app.get('/recording/status')
def recording_status():
    status = dict(recording_state)
    status['compression_settings'] = {
        'max_width': RECORDING_MAX_WIDTH,
        'target_fps': RECORDING_TARGET_FPS,
        'crf': RECORDING_CRF,
        'video_codec': RECORDING_VIDEO_CODEC,
        'profile': 'storage-balanced',
        'audio_filter': RECORDING_AUDIO_FILTER,
    }
    status['live_settings'] = {
        'preview_max_width': LIVE_PREVIEW_MAX_WIDTH,
        'preview_target_fps': LIVE_PREVIEW_TARGET_FPS,
        'preview_jpeg_quality': LIVE_PREVIEW_JPEG_QUALITY,
        'video_max_width': LIVE_VIDEO_MAX_WIDTH,
        'video_target_fps': LIVE_VIDEO_TARGET_FPS,
        'video_bitrate': LIVE_VIDEO_BITRATE,
        'rtsp_transport': LIVE_RTSP_TRANSPORT,
        'audio_filter': LIVE_AUDIO_FILTER,
    }
    status['ffmpeg_available'] = bool(ffmpeg_executable())
    status['file_size'] = 0
    if status.get('running') and status.get('path'):
        try:
            status['file_size'] = Path(str(status['path'])).stat().st_size
        except OSError:
            pass
    camera_id = camera_id_from_key()
    if camera_id is not None and _CAMERA_KEY.get() != 'default':
        # this camera's own live stream, not the plant-wide preview
        status['camera_id'] = camera_id
        status['shared_camera'] = camera_live_status(camera_id)
        return status
    with shared_camera_lock:
        frame_at = shared_camera_state.get('frame_at')
        has_frame = bool(
            (shared_camera_state.get('frame_jpeg') is not None or shared_camera_state.get('frame') is not None)
            and frame_at
            and (time.monotonic() - float(frame_at) < 6.0)
        )
        status['shared_camera'] = {
            'running': shared_camera_state.get('running'),
            'has_frame': has_frame,
            'frame_age_seconds': round(time.monotonic() - float(frame_at), 2) if frame_at else None,
            'width': shared_camera_state.get('width'),
            'height': shared_camera_state.get('height'),
            'fps': shared_camera_state.get('fps'),
            'last_error': shared_camera_state.get('last_error'),
        }
    return status


def start_recording_internal(request: RecordingRequest):
    with camera_session().start_lock:
        return _start_recording_locked(request)


def _start_recording_locked(request: RecordingRequest):
    _cs = camera_session()
    if request.event_type == 'manual':
        request.event_type = 'self_capture'
    if request.event_type not in {'minor_stoppage', 'breakdown', 'self_capture'}:
        raise HTTPException(
            status_code=400,
            detail='Only manual and Gate Trigger recordings are allowed.',
        )
    if (
        recording_state.get('running')
        or (_cs.recording_thread and _cs.recording_thread.is_alive())
        or (_cs.recording_process and _cs.recording_process.poll() is None)
    ):
        return recording_state

    recording_stop_event.clear()
    recording_state.update(
        {
            'running': True,
            'path': None,
            'started_at': datetime.now().isoformat(timespec='seconds'),
            'ended_at': None,
            'duration_seconds': None,
            'error': None,
            'frames': 0,
            'url': None,
            'metadata_path': None,
            'event_type': request.event_type,
            'event_started_at': datetime.now().isoformat(timespec='seconds'),
            'event_ended_at': None,
            'event_duration_seconds': None,
            'reason_category': None,
            'reason': None,
            'reason_note': None,
            'reason_submitted_by': None,
            'reason_submitted_at': None,
            'transcript': None,
            'transcript_status': None,
            'transcript_error': None,
            'transcribed_at': None,
            'auto_stopped': False,
            'camera_ip': request.ip,
            'channel': request.channel,
        }
    )
    _cs.recording_thread = context_thread(record_camera_worker, request, daemon=True, name=f'recording-{_cs.key}')
    _cs.recording_thread.start()
    return recording_state


@app.post('/recording/start')
def start_recording(request: RecordingRequest):
    camera_id = camera_id_from_key()
    if camera_id is not None and _CAMERA_KEY.get() != 'default':
        # ?camera_id=: the camera's own address and login come from the camera list
        request = camera_recording_request(camera_id, request.event_type).model_copy(
            update={'max_record_seconds': request.max_record_seconds}
        )
    return dict(start_recording_internal(request))


def stop_recording_internal():
    _cs = camera_session()
    recording_stop_event.set()
    if _cs.recording_thread and _cs.recording_thread.is_alive():
        # the worker sends 'q' and waits for FFmpeg to finish the file; killing it earlier corrupts it
        _cs.recording_thread.join(timeout=RECORDING_FINALIZE_SECONDS + 5)
    if _cs.recording_process and _cs.recording_process.poll() is None:
        try:
            _cs.recording_process.terminate()
            _cs.recording_process.wait(timeout=3)
        except Exception:
            try:
                _cs.recording_process.kill()
            except Exception:
                pass
    recording_state['running'] = False
    return recording_state


@app.post('/recording/stop')
def stop_recording():
    return dict(stop_recording_internal())


def video_limit_seconds(request: RecordingRequest) -> int:
    """Seconds of video kept from the start of a stop (0 or missing = the minor stoppage limit)."""
    limit = int(request.video_max_seconds or 0) or int(request.max_record_seconds or MAX_GATE_RECORD_SECONDS)
    return max(limit, 1)


def plc_monitor_worker(request: PlcMonitorRequest):
    worker_started_at = datetime.now()
    if not plc_monitor_state.get('enabled', False):
        plc_monitor_state.update(
            {
                'running': False,
                'machine_state': None,
                'machine_state_started_at': None,
                'machine_state_duration_seconds': 0,
                'last_action': f'Gate trigger is off; PLC monitor not started at {datetime.now().isoformat(timespec="seconds")}.',
            }
        )
        return
    plc_monitor_state.update(
        {
            'running': True,
            'camera_ip': request.ip,
            'http_port': request.http_port,
            'rtsp_port': request.rtsp_port,
            'channel': request.channel,
            'storage_root': request.storage_root,
            'capture_video': bool(request.capture_video),
            'capture_breakdown_video': bool(request.capture_breakdown_video),
            'plc_host': request.plc_host,
            'plc_port': request.plc_port,
            'plc_device': request.plc_device,
            'gate_open_addresses': list(request.gate_open_addresses),
            'gate_close_addresses': list(request.gate_close_addresses),
            'gate_open_when': bool(request.gate_open_when),
            'gate_close_when': bool(request.gate_close_when),
            'max_record_seconds': max(int(request.max_record_seconds or MAX_GATE_RECORD_SECONDS), 1),
            'video_max_seconds': video_limit_seconds(request),
            'gate_open': False,
            'gate_close': False,
            'machine_state': 'running',
            'machine_state_started_at': worker_started_at.isoformat(timespec='seconds'),
            'machine_state_duration_seconds': 0,
            'current_event_type': None,
            'current_event_started_at': None,
            'current_event_duration_seconds': None,
            'last_gate_opened_at': None,
            'last_gate_closed_at': None,
            'last_action': None,
            'last_read_at': None,
            'last_error': None,
            'open_values': {},
            'close_values': {},
        }
    )
    previous_open = None
    previous_close = False
    gate_cycle_maxed_out = False
    gate_event_started_at: datetime | None = None
    machine_state_started_at: datetime = worker_started_at
    breakdown_marked = False
    last_start_attempt_at = 0.0
    last_closed_monotonic = 0.0
    poll_seconds = max(float(request.poll_seconds), 0.2)
    my_stop_event = camera_session().plc_monitor_stop_event  # this monitor's own; a newer monitor gets a new one

    while not my_stop_event.is_set():
        if not plc_monitor_state.get('enabled', False):
            plc_monitor_state['last_action'] = f'Gate trigger disabled at {datetime.now().isoformat(timespec="seconds")}.'
            break
        errors = []
        try:
            open_values, close_values, errors, active_plc_port = read_plc_failover(request)
            if active_plc_port is not None:
                request.plc_port = active_plc_port
                plc_monitor_state['plc_port'] = active_plc_port

            plc_read_failed = bool(errors) and not open_values and not close_values
            previous_open_values = dict(plc_monitor_state.get('open_values') or {})
            previous_close_values = dict(plc_monitor_state.get('close_values') or {})
            active_gate_event = bool(gate_event_started_at) or (
                recording_state.get('running')
                and recording_state.get('event_type') in {'minor_stoppage', 'breakdown'}
            )
            if plc_read_failed:
                failure_count = int(plc_monitor_state.get('consecutive_read_failures') or 0) + 1
                open_values = previous_open_values
                close_values = previous_close_values
                gate_open = bool(previous_open) or active_gate_event
                gate_close = False
            else:
                failure_count = 0
                gate_open = any(value == bool(request.gate_open_when) for value in open_values.values())
                gate_close = any(value == bool(request.gate_close_when) for value in close_values.values())
            now = datetime.now()
            max_record_seconds = max(int(request.max_record_seconds or MAX_GATE_RECORD_SECONDS), 1)
            video_limit = video_limit_seconds(request)
            if gate_open and (previous_open is False or previous_open is None) and gate_event_started_at is None:
                if recording_state.get('running') and recording_state.get('event_type') in {'self_capture', 'manual'}:
                    # a manual recording was running: save it as a manual clip, then record the stoppage separately
                    stop_recording_internal()
                    plc_monitor_state['last_action'] = f'Manual recording saved because the machine stopped at {now.isoformat(timespec="seconds")}.'
                gate_event_started_at = now
                machine_state_started_at = now
                breakdown_marked = False
                recording_state['event_type'] = 'minor_stoppage'
                recording_state['event_started_at'] = gate_event_started_at.isoformat(timespec='seconds')
                plc_monitor_state['last_gate_opened_at'] = gate_event_started_at.isoformat(timespec='seconds')
            event_elapsed_seconds = (
                round((now - gate_event_started_at).total_seconds(), 2)
                if gate_open and gate_event_started_at
                else None
            )
            if gate_open and event_elapsed_seconds is not None and event_elapsed_seconds >= max_record_seconds:
                breakdown_marked = True
                recording_state['event_type'] = 'breakdown'
                recording_state['event_started_at'] = gate_event_started_at.isoformat(timespec='seconds')
            current_event_type = None
            current_event_started_at = None
            current_event_duration_seconds = None
            machine_state = plc_monitor_state.get('machine_state') or 'running'
            machine_state_started_text = machine_state_started_at.isoformat(timespec='seconds')
            if gate_open:
                current_event_type = 'breakdown' if recording_state.get('event_type') == 'breakdown' or breakdown_marked else 'minor_stoppage'
                current_event_started_at = (
                    gate_event_started_at.isoformat(timespec='seconds')
                    if gate_event_started_at
                    else recording_state.get('event_started_at')
                )
                current_event_duration_seconds = event_elapsed_seconds if event_elapsed_seconds is not None else seconds_since_iso(current_event_started_at)
                machine_state = current_event_type
                machine_state_started_text = current_event_started_at
            elif gate_close:
                machine_state = 'running'
                machine_state_started_text = machine_state_started_at.isoformat(timespec='seconds')
            plc_monitor_state.update(
                {
                    'gate_open': gate_open,
                    'gate_close': gate_close,
                    'machine_state': machine_state,
                    'machine_state_started_at': machine_state_started_text,
                    'machine_state_duration_seconds': round(seconds_since_iso(machine_state_started_text) or 0, 2),
                    'current_event_type': current_event_type,
                    'current_event_started_at': current_event_started_at,
                    'current_event_duration_seconds': current_event_duration_seconds,
                    'last_read_at': datetime.now().isoformat(timespec='seconds'),
                    'last_successful_read_at': (
                        datetime.now().isoformat(timespec='seconds')
                        if not plc_read_failed
                        else plc_monitor_state.get('last_successful_read_at')
                    ),
                    'consecutive_read_failures': failure_count,
                    'last_error': (
                        '; '.join(errors[-3:])
                        if plc_read_failed and failure_count >= 3
                        else None
                    ),
                    'open_values': open_values,
                    'close_values': close_values,
                    'plc_port': active_plc_port or plc_monitor_state.get('plc_port') or request.plc_port,
                }
            )

            should_try_start = (
                gate_open
                and request.capture_video
                and not gate_cycle_maxed_out
                and not recording_state.get('running')
                and not recording_state.get('auto_stopped')
                and time.monotonic() - last_closed_monotonic >= GATE_CLOSE_START_COOLDOWN_SECONDS
            )
            start_retry_due = time.monotonic() - last_start_attempt_at >= RECORDING_START_RETRY_SECONDS
            if should_try_start and (not previous_open or start_retry_due):
                last_start_attempt_at = time.monotonic()
                if gate_event_started_at is None:
                    gate_event_started_at = datetime.now()
                    breakdown_marked = False
                request.event_type = 'minor_stoppage'
                start_recording_internal(request)
                recording_state['event_type'] = 'minor_stoppage'
                recording_state['event_started_at'] = gate_event_started_at.isoformat(timespec='seconds')
                plc_monitor_state['current_event_type'] = 'minor_stoppage'
                plc_monitor_state['current_event_started_at'] = gate_event_started_at.isoformat(timespec='seconds')
                plc_monitor_state['last_action'] = (
                    f'Auto recording started on {request.plc_device.upper()} signal '
                    f'{signal_state_label(request.gate_open_when)} at {datetime.now().isoformat(timespec="seconds")}'
                )
            elif gate_open and not request.capture_video and (previous_open is False or previous_open is None):
                plc_monitor_state['last_action'] = (
                    f'Timing-only event started on {request.plc_device.upper()} signal '
                    f'{signal_state_label(request.gate_open_when)} at {datetime.now().isoformat(timespec="seconds")}'
                )

            recording_age = current_recording_age_seconds()

            if (
                gate_open
                and breakdown_marked
                and recording_state.get('running')
                and 'Breakdown recording continues' not in str(plc_monitor_state.get('last_action') or '')
            ):
                plc_monitor_state['last_action'] = (
                    f'Breakdown recording continues after minor stoppage limit {max_record_seconds}s at '
                    f'{datetime.now().isoformat(timespec="seconds")}.'
                )

            if gate_close and not previous_close:
                closed_at = datetime.now()
                event_duration_seconds = (
                    round((closed_at - gate_event_started_at).total_seconds(), 2)
                    if gate_event_started_at
                    else None
                )
                close_event_type = (
                    'breakdown'
                    if breakdown_marked or (event_duration_seconds is not None and event_duration_seconds >= max_record_seconds)
                    else 'minor_stoppage'
                )
                if recording_state.get('running'):
                    recording_state['event_type'] = close_event_type
                    recording_state['event_ended_at'] = closed_at.isoformat(timespec='seconds')
                    if event_duration_seconds is not None:
                        recording_state['event_duration_seconds'] = event_duration_seconds
                    stop_recording_internal()
                    label = 'Breakdown' if close_event_type == 'breakdown' else 'Minor stoppage'
                    if recording_state.get('metadata_path') and not recording_state.get('error'):
                        plc_monitor_state['last_action'] = (
                            f'{label} saved on {request.plc_device.upper()} signal '
                            f'{signal_state_label(request.gate_close_when)} at {closed_at.isoformat(timespec="seconds")}'
                        )
                    elif gate_event_started_at:
                        index_event_only_record(
                            request.storage_root,
                            request.ip,
                            request.channel,
                            close_event_type,
                            gate_event_started_at,
                            closed_at,
                        )
                        plc_monitor_state['last_action'] = (
                            f'{label} timing saved after video failure on {request.plc_device.upper()} signal '
                            f'{signal_state_label(request.gate_close_when)} at {closed_at.isoformat(timespec="seconds")}'
                        )
                elif gate_event_started_at and (not request.capture_video or not recording_state.get('metadata_path')):
                    index_event_only_record(
                        request.storage_root,
                        request.ip,
                        request.channel,
                        close_event_type,
                        gate_event_started_at,
                        closed_at,
                    )
                    recording_state['event_type'] = close_event_type
                    recording_state['event_started_at'] = gate_event_started_at.isoformat(timespec='seconds')
                    recording_state['event_ended_at'] = closed_at.isoformat(timespec='seconds')
                    recording_state['event_duration_seconds'] = event_duration_seconds
                    label = 'Breakdown' if close_event_type == 'breakdown' else 'Minor stoppage'
                    reason = 'without video' if not request.capture_video else 'after video failure'
                    plc_monitor_state['last_action'] = (
                        f'{label} timing saved {reason} on {request.plc_device.upper()} signal '
                        f'{signal_state_label(request.gate_close_when)} at {closed_at.isoformat(timespec="seconds")}'
                    )
                elif breakdown_marked or recording_state.get('auto_stopped'):
                    update_recording_event_metadata(
                        request.storage_root,
                        recording_state.get('path'),
                        close_event_type,
                        gate_event_started_at,
                        closed_at,
                    )
                    recording_state['event_type'] = close_event_type
                    recording_state['event_started_at'] = gate_event_started_at.isoformat(timespec='seconds') if gate_event_started_at else None
                    recording_state['event_ended_at'] = closed_at.isoformat(timespec='seconds')
                    recording_state['event_duration_seconds'] = event_duration_seconds
                    label = 'Breakdown' if close_event_type == 'breakdown' else 'Minor stoppage'
                    plc_monitor_state['last_action'] = (
                        f'{label} closed on {request.plc_device.upper()} signal '
                        f'{signal_state_label(request.gate_close_when)} at {closed_at.isoformat(timespec="seconds")}'
                    )
                gate_event_started_at = None
                breakdown_marked = False
                gate_cycle_maxed_out = False
                recording_state['auto_stopped'] = False
                last_closed_monotonic = time.monotonic()
                machine_state_started_at = closed_at
                plc_monitor_state['machine_state'] = 'running'
                plc_monitor_state['machine_state_started_at'] = machine_state_started_at.isoformat(timespec='seconds')
                plc_monitor_state['machine_state_duration_seconds'] = 0
                plc_monitor_state['current_event_type'] = None
                plc_monitor_state['current_event_started_at'] = None
                plc_monitor_state['current_event_duration_seconds'] = None
                plc_monitor_state['last_gate_closed_at'] = closed_at.isoformat(timespec='seconds')

            if (
                gate_open
                and not request.capture_breakdown_video
                and recording_state.get('running')
                and recording_age is not None
                and recording_age >= video_limit
            ):
                # keep only the start of the stop on video; the stop itself is timed until the machine runs again
                if gate_event_started_at:
                    recording_state['event_started_at'] = gate_event_started_at.isoformat(timespec='seconds')
                recording_state['event_ended_at'] = None
                recording_state['event_duration_seconds'] = None
                gate_cycle_maxed_out = True
                recording_state['auto_stopped'] = True
                stop_recording_internal()
                plc_monitor_state['last_action'] = (
                    f'Video stopped at the {video_limit}s video length at {datetime.now().isoformat(timespec="seconds")}; '
                    'the stop is timed until the machine runs again.'
                )

            if (
                gate_open
                and BREAKDOWN_VIDEO_MAX_SECONDS > 0
                and recording_state.get('running')
                and recording_state.get('event_type') == 'breakdown'
                and recording_age is not None
                and recording_age >= BREAKDOWN_VIDEO_MAX_SECONDS
            ):
                # same path as capture_breakdown_video=False: video saved now, end time added at gate close
                recording_state['auto_stopped'] = True
                stop_recording_internal()
                plc_monitor_state['last_action'] = (
                    f'Breakdown video stopped at the {BREAKDOWN_VIDEO_MAX_SECONDS // 60} min limit; '
                    'breakdown timing continues until the machine runs again.'
                )

            if reset_stale_recording_start():
                plc_monitor_state['last_error'] = recording_state.get('error')

            previous_open = gate_open
            previous_close = gate_close
        except Exception as exc:
            plc_monitor_state.update(
                {
                    'last_read_at': datetime.now().isoformat(timespec='seconds'),
                    'last_error': str(exc),
                }
            )
        time.sleep(poll_seconds)

    plc_monitor_state['running'] = False


@app.get('/plc-monitor/status')
def plc_monitor_status():
    if plc_monitor_state.get('enabled', False):
        ensure_auto_plc_monitor_running()
    state = dict(plc_monitor_state)
    camera_id = camera_id_from_key()
    if camera_id is not None:
        state['camera_id'] = camera_id
        state['mode'] = load_camera_modes().get(str(camera_id), 'live')
    state['machine_state_duration_seconds'] = round(seconds_since_iso(state.get('machine_state_started_at')) or 0, 2)
    current_event_started_at = state.get('current_event_started_at')
    state['current_event_duration_seconds'] = (
        round(seconds_since_iso(current_event_started_at) or 0, 2)
        if current_event_started_at
        else None
    )
    return state


@app.get('/settings')
def get_settings():
    return load_helper_settings().model_dump()


def apply_helper_settings(settings: HelperSettings) -> HelperSettings:
    """Save the plant-wide recording rules and apply them to every camera that records on its PLC."""
    saved = save_helper_settings(settings)
    if load_camera_modes() or CAMERA_MODES_PATH.exists():
        # cameras have their own Manual/Auto mode: apply the new rules to the Auto ones only
        restart_event_monitors()
        return saved
    # no per-camera modes yet (camera list unavailable on first start): the old single-camera setup
    with camera_context('default'):
        if saved.plc_enabled:
            start_plc_monitor_internal(settings_to_plc_request(saved))
        else:
            plc_monitor_state['enabled'] = False
            plc_monitor_stop_event.set()
            ensure_shared_camera_worker(saved.ip, saved.rtsp_port, saved.username, saved.password, saved.channel, saved.rtsp_path)
    return saved


@app.post('/settings')
def update_settings(settings: HelperSettings):
    return apply_helper_settings(settings).model_dump()


# --- Per-camera mode: "live" (manual only: live view + Record button) or "event" (also records on
# the machine's PLC gate). Each camera keeps its mode in camera_modes.json (not in git, so a deploy
# keeps it). Every camera in "event" mode has its own PLC monitor; any camera can be recorded by hand.

CAMERA_MODES_PATH = Path(os.getenv('CAMERA_MODES_PATH', HELPER_SETTINGS_PATH.with_name('camera_modes.json')))
_CAMERA_MODES_LOCK = threading.Lock()


class CameraRecordingModeRequest(BaseModel):
    mode: str  # 'live' (manual only) | 'event' (record on the PLC gate)


def hierarchy_camera_with_machine(camera_id: int) -> dict:
    t_cameras, t_machines = hierarchy_table_name('cameras'), hierarchy_table_name('machines')
    with get_db_connection() as connection:
        cursor = connection.cursor()
        cursor.execute(
            f"""SELECT c.camera_ip, c.http_port, c.rtsp_port, c.username, c.password, c.channel, c.rtsp_path,
                       m.id, m.name, m.plc_host, m.plc_port, m.plc_device, m.plc_address, c.name
                FROM {t_cameras} c JOIN {t_machines} m ON c.machine_id = m.id WHERE c.id = ?""",
            (camera_id,),
        )
        row = cursor.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail='Camera not found')
    keys = ['camera_ip', 'http_port', 'rtsp_port', 'username', 'password', 'channel', 'rtsp_path',
            'machine_id', 'machine_name', 'plc_host', 'plc_port', 'plc_device', 'plc_address', 'camera_name']
    return dict(zip(keys, row))


def hierarchy_camera_ids() -> list[int]:
    with get_db_connection() as connection:
        cursor = connection.cursor()
        cursor.execute(f"SELECT id FROM {hierarchy_table_name('cameras')} ORDER BY id")
        return [int(row[0]) for row in cursor.fetchall()]


def camera_id_for_address(ip: str, channel: int) -> int | None:
    """Camera id for an address, None if no camera has it. Raises if the database cannot be read."""
    with get_db_connection() as connection:
        cursor = connection.cursor()
        cursor.execute(
            f"SELECT TOP 1 id FROM {hierarchy_table_name('cameras')} WHERE camera_ip = ? AND channel = ? ORDER BY id",
            (ip, int(channel or 1)),
        )
        row = cursor.fetchone()
    return int(row[0]) if row else None


def load_camera_modes() -> dict[str, str]:
    """{camera_id: 'event' | 'live'}. First run: the camera helper_settings.json pointed at keeps Auto."""
    with _CAMERA_MODES_LOCK:
        if CAMERA_MODES_PATH.exists():
            try:
                data = json.loads(CAMERA_MODES_PATH.read_text(encoding='utf-8'))
                return {str(k): ('event' if v == 'event' else 'live') for k, v in dict(data).items()}
            except Exception:
                return {}
    settings = load_helper_settings()
    modes: dict[str, str] = {}
    try:
        legacy_id = camera_id_for_address(settings.ip, settings.channel) if settings.plc_enabled else None
    except Exception:
        return modes  # camera list unreadable now: decide on a later call, write nothing
    if legacy_id is not None:
        modes[str(legacy_id)] = 'event'
    # written even when empty, so this first-run lookup happens once (not on every status poll)
    save_camera_modes(modes)
    return modes


def save_camera_modes(modes: dict[str, str]) -> None:
    with _CAMERA_MODES_LOCK:
        CAMERA_MODES_PATH.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(CAMERA_MODES_PATH, {str(k): v for k, v in modes.items()})


def event_camera_ids() -> list[int]:
    return sorted(int(k) for k, v in load_camera_modes().items() if v == 'event' and str(k).isdigit())


def camera_plc_request(camera_id: int, camera: dict | None = None) -> PlcMonitorRequest:
    """PLC monitor settings for one camera: camera + machine PLC from the hierarchy, rules from settings."""
    camera = camera or hierarchy_camera_with_machine(camera_id)
    settings = load_helper_settings()
    device = str(camera['plc_device'] or 'X').strip().upper() or 'X'
    address = str(camera['plc_address'] or '4A').strip().upper() or '4A'
    is_x_device = device == 'X'
    return PlcMonitorRequest(
        ip=camera['camera_ip'],
        http_port=int(camera['http_port'] or 80),
        rtsp_port=int(camera['rtsp_port'] or 554),
        username=camera['username'] or settings.username,
        password=camera['password'] or settings.password,
        channel=int(camera['channel'] or 1),
        rtsp_path=camera['rtsp_path'] or None,
        storage_root=settings.storage_root,
        capture_video=settings.capture_video,
        capture_breakdown_video=settings.capture_breakdown_video,
        plc_host=str(camera['plc_host'] or '').strip(),
        plc_port=int(camera['plc_port'] or 5000),
        plc_device=device,
        gate_open_addresses=[address],
        gate_close_addresses=[address],
        gate_open_when=not is_x_device,
        gate_close_when=is_x_device,
        poll_seconds=1.0,
        max_record_seconds=settings.max_record_seconds,
        video_max_seconds=settings.video_max_seconds,
    )


def camera_recording_request(camera_id: int, event_type: str = 'self_capture') -> RecordingRequest:
    camera = hierarchy_camera_with_machine(camera_id)
    settings = load_helper_settings()
    return RecordingRequest(
        ip=camera['camera_ip'],
        http_port=int(camera['http_port'] or 80),
        rtsp_port=int(camera['rtsp_port'] or 554),
        username=camera['username'] or settings.username,
        password=camera['password'] or settings.password,
        channel=int(camera['channel'] or 1),
        rtsp_path=camera['rtsp_path'] or None,
        storage_root=settings.storage_root,
        event_type=event_type,
        max_record_seconds=settings.max_record_seconds,
        capture_video=True,
        capture_breakdown_video=settings.capture_breakdown_video,
    )


def start_camera_monitor(camera_id: int) -> dict:
    with camera_context(camera_key_for(camera_id)):
        camera = hierarchy_camera_with_machine(camera_id)
        if not str(camera['plc_host'] or '').strip():
            raise HTTPException(
                status_code=400,
                detail=f"Machine '{camera['machine_name']}' has no PLC IP. Add the PLC details to the machine first.",
            )
        plc_monitor_state['enabled'] = True
        return dict(start_plc_monitor_internal(camera_plc_request(camera_id, camera), persist=False))


def stop_camera_monitor(camera_id: int) -> dict:
    with camera_context(camera_key_for(camera_id)):
        return dict(stop_plc_monitor())


def restart_event_monitors() -> None:
    for camera_id in event_camera_ids():
        try:
            start_camera_monitor(camera_id)
        except Exception as exc:
            # e.g. the machine's PLC IP was removed: do not keep reading the old PLC
            try:
                stop_camera_monitor(camera_id)
            except Exception:
                pass
            detail = getattr(exc, 'detail', None) or str(exc)
            camera_session(camera_key_for(camera_id)).plc_monitor_state['last_error'] = f'PLC monitor not started: {detail}'


def on_hierarchy_change(kind: str, item_id: int) -> None:
    """Camera list edited: forget removed cameras and restart monitors whose camera/PLC changed."""
    modes = load_camera_modes()
    if kind.endswith('_deleted'):
        try:
            existing = {str(camera_id) for camera_id in hierarchy_camera_ids()}
        except Exception:
            return
        removed = [key for key in modes if key not in existing]
        for session in all_camera_sessions():
            camera_id = camera_id_from_key(session.key)
            if camera_id is not None and str(camera_id) not in existing:
                with camera_context(session.key):
                    stop_plc_monitor()
                    if recording_state.get('running'):
                        stop_recording_internal()
        for key in removed:
            modes.pop(key, None)
        if removed:
            save_camera_modes(modes)
    refresh_default_camera_key()
    restart_event_monitors()


hierarchy_change_hooks.append(lambda kind, item_id: context_thread(on_hierarchy_change, kind, item_id, daemon=True).start())


def refresh_default_camera_key() -> None:
    """Old single-camera calls (no camera_id) act on the hierarchy camera that helper_settings points at."""
    settings = load_helper_settings()
    try:
        legacy_id = camera_id_for_address(settings.ip, settings.channel)
    except Exception:
        return  # database unreadable: keep the current mapping
    _DEFAULT_CAMERA_KEY['key'] = camera_key_for(legacy_id) if legacy_id is not None else 'default'


def camera_live_status(camera_id: int) -> dict:
    jpeg, frame_at, status = stream_pool.peek_frame(camera_id)
    age = round(time.monotonic() - frame_at, 2) if frame_at else None
    return {'running': status not in ('idle', 'offline'), 'has_frame': bool(jpeg) and age is not None and age < 6.0,
            'frame_age_seconds': age, 'status': status}


def camera_status(camera_id: int, modes: dict[str, str] | None = None) -> dict:
    modes = load_camera_modes() if modes is None else modes
    session = camera_session(camera_key_for(camera_id))
    rec, plc = session.recording_state, session.plc_monitor_state
    return {
        'camera_id': camera_id,
        'mode': modes.get(str(camera_id), 'live'),
        'monitor_enabled': bool(plc.get('enabled')),
        'monitor_running': bool(plc.get('running')),
        'machine_state': plc.get('machine_state'),
        'current_event_type': plc.get('current_event_type'),
        'current_event_started_at': plc.get('current_event_started_at'),
        'last_read_at': plc.get('last_read_at'),
        'last_error': plc.get('last_error'),
        'plc_host': plc.get('plc_host'),
        'plc_port': plc.get('plc_port'),
        'recording_running': bool(rec.get('running')),
        'recording_event_type': rec.get('event_type') if rec.get('running') else None,
        'recording_started_at': rec.get('started_at') if rec.get('running') else None,
        'recording_error': rec.get('error'),
        'live': camera_live_status(camera_id),
    }


@app.get('/api/cameras/status')
def all_cameras_status():
    """Mode, PLC monitor and recording state of every camera, for the Live page and Settings."""
    modes = load_camera_modes()
    try:
        ids = hierarchy_camera_ids()
    except Exception as exc:
        raise HTTPException(status_code=503, detail=f'Camera list unavailable: {exc}')
    return {'cameras': [camera_status(camera_id, modes) for camera_id in ids]}


def recording_target_status() -> dict:
    """Kept for older pages: the first camera in Auto mode, plus every camera's mode."""
    modes = load_camera_modes()
    events = sorted(int(k) for k, v in modes.items() if v == 'event' and str(k).isdigit())
    result = {'event_camera_ids': events, 'modes': modes, 'event_recording': bool(events)}
    if events:
        try:
            camera = hierarchy_camera_with_machine(events[0])
            status = camera_status(events[0], modes)
            result.update({
                'camera_ip': camera['camera_ip'], 'rtsp_port': camera['rtsp_port'], 'channel': camera['channel'],
                'plc_host': camera['plc_host'], 'plc_port': camera['plc_port'], 'plc_device': camera['plc_device'],
                'plc_address': camera['plc_address'], 'monitor_running': status['monitor_running'],
                'machine_state': status['machine_state'], 'recording_running': status['recording_running'],
            })
        except HTTPException:
            pass
    return result


@app.get('/api/hierarchy/recording-target')
def get_recording_target():
    return recording_target_status()


@app.post('/api/hierarchy/cameras/{camera_id}/recording-mode')
def set_camera_recording_mode(camera_id: int, request: CameraRecordingModeRequest):
    mode = request.mode.strip().lower()
    if mode not in {'live', 'event'}:
        raise HTTPException(status_code=400, detail="mode must be 'live' or 'event'")
    session = camera_session(camera_key_for(camera_id))
    if session.plc_monitor_state.get('current_event_type') or (
        session.recording_state.get('running') and session.recording_state.get('event_type') in {'minor_stoppage', 'breakdown'}
    ):
        raise HTTPException(
            status_code=409,
            detail='This machine is stopped and being recorded right now. Change the mode after it runs again.',
        )
    camera = hierarchy_camera_with_machine(camera_id)
    if mode == 'event' and not str(camera['plc_host'] or '').strip():
        raise HTTPException(
            status_code=400,
            detail=f"Machine '{camera['machine_name']}' has no PLC IP. Add the PLC details to the machine first.",
        )
    modes = load_camera_modes()
    modes[str(camera_id)] = mode
    save_camera_modes(modes)
    if mode == 'event':
        start_camera_monitor(camera_id)
    else:
        stop_camera_monitor(camera_id)
    return recording_target_status()


@app.post('/api/cameras/{camera_id}/record/start')
def start_camera_manual_recording(camera_id: int):
    """Record button on the Live page: records this camera only, whatever the other cameras do."""
    with camera_context(camera_key_for(camera_id)):
        if recording_state.get('running'):
            kind = recording_state.get('event_type')
            detail = (
                'This camera is already recording a machine stoppage (PLC gate). It stops when the machine runs again.'
                if kind in {'minor_stoppage', 'breakdown'}
                else 'This camera is already recording.'
            )
            raise HTTPException(status_code=409, detail=detail)
        return dict(start_recording_internal(camera_recording_request(camera_id, 'self_capture')))


@app.post('/api/cameras/{camera_id}/record/stop')
def stop_camera_manual_recording(camera_id: int):
    with camera_context(camera_key_for(camera_id)):
        if recording_state.get('running') and recording_state.get('event_type') in {'minor_stoppage', 'breakdown'}:
            raise HTTPException(
                status_code=409,
                detail='This recording is controlled by the machine gate and stops when the machine runs again.',
            )
        return dict(stop_recording_internal())


def start_plc_monitor_internal(request: PlcMonitorRequest, persist: bool = True):
    with camera_session().start_lock:
        return _start_plc_monitor_locked(request, persist)


def _start_plc_monitor_locked(request: PlcMonitorRequest, persist: bool = True):
    _cs = camera_session()
    if str(request.plc_device).strip().upper() == 'X':
        request.gate_open_when = False
        request.gate_close_when = True
    # persist=False: a per-camera monitor must not overwrite the plant-wide settings file
    if persist and resolve_camera_key() == _DEFAULT_CAMERA_KEY['key']:
      save_helper_settings(
        HelperSettings(
            ip=request.ip,
            http_port=request.http_port,
            rtsp_port=request.rtsp_port,
            username=request.username,
            password=request.password,
            channel=request.channel,
            rtsp_path=request.rtsp_path,
            storage_root=request.storage_root,
            capture_video=request.capture_video,
            capture_breakdown_video=request.capture_breakdown_video,
            plc_host=request.plc_host,
            plc_port=request.plc_port,
            plc_device=request.plc_device,
            plc_address=str((request.gate_open_addresses or request.gate_close_addresses or ['4A'])[0]),
            max_record_seconds=request.max_record_seconds,
            video_max_seconds=request.video_max_seconds,
        )
    )
    plc_monitor_state['enabled'] = True
    if plc_monitor_state.get('running') and _cs.plc_monitor_thread and _cs.plc_monitor_thread.is_alive():
        same_request = (
            plc_monitor_state.get('camera_ip') == request.ip
            and int(plc_monitor_state.get('http_port') or 80) == int(request.http_port)
            and int(plc_monitor_state.get('rtsp_port') or 554) == int(request.rtsp_port)
            and int(plc_monitor_state.get('channel') or 1) == int(request.channel)
            and normalize_storage_root(plc_monitor_state.get('storage_root') or DEFAULT_STORAGE_ROOT) == normalize_storage_root(request.storage_root)
            and bool(plc_monitor_state.get('capture_video', True)) == bool(request.capture_video)
            and bool(plc_monitor_state.get('capture_breakdown_video', True)) == bool(request.capture_breakdown_video)
            and plc_monitor_state.get('plc_host') == request.plc_host
            and int(plc_monitor_state.get('plc_port') or 0) in plc_candidate_ports(request.plc_port)
            and str(plc_monitor_state.get('plc_device') or '').upper() == request.plc_device.upper()
            and list(plc_monitor_state.get('gate_open_addresses') or []) == list(request.gate_open_addresses)
            and list(plc_monitor_state.get('gate_close_addresses') or []) == list(request.gate_close_addresses)
            and bool(plc_monitor_state.get('gate_open_when')) == bool(request.gate_open_when)
            and bool(plc_monitor_state.get('gate_close_when')) == bool(request.gate_close_when)
            and int(plc_monitor_state.get('max_record_seconds') or MAX_GATE_RECORD_SECONDS) == max(int(request.max_record_seconds or MAX_GATE_RECORD_SECONDS), 1)
            and int(plc_monitor_state.get('video_max_seconds') or 0) == video_limit_seconds(request)
        )
        if same_request:
            return plc_monitor_state
        _cs.plc_monitor_stop_event.set()
        _cs.plc_monitor_thread.join(timeout=3)

    _cs.plc_monitor_stop_event = threading.Event()
    _cs.plc_monitor_thread = context_thread(plc_monitor_worker, request, daemon=True, name=f'plc-monitor-{_cs.key}')
    _cs.plc_monitor_thread.start()
    return plc_monitor_state


@app.post('/plc-monitor/start')
def start_plc_monitor(request: PlcMonitorRequest):
    camera_id = camera_id_from_key()
    if camera_id is not None and _CAMERA_KEY.get() != 'default':
        return start_camera_monitor(camera_id)
    return dict(start_plc_monitor_internal(request))


@app.post('/plc-test')
def plc_test(request: PlcMonitorRequest):
    tested_ports = []
    selected_port = None
    reachable = False
    result = {
        'reachable': False,
        'ok': False,
        'host': request.plc_host,
        'port': request.plc_port,
        'device': request.plc_device,
        'open_addresses': list(request.gate_open_addresses),
        'close_addresses': list(request.gate_close_addresses),
        'open_values': {},
        'close_values': {},
        'errors': [],
        'message': '',
    }
    ports = plc_candidate_ports(request.plc_port)
    pool = ThreadPoolExecutor(max_workers=max(len(ports), 1))
    try:
        futures = [pool.submit(tcp_reachable, request.plc_host, port, 1.5) for port in ports]
        for port, future in zip(ports, futures):
            tested_ports.append(port)
            if future.result():
                reachable = True
                selected_port = port
                break
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    result['reachable'] = reachable
    result['tested_ports'] = tested_ports
    if not reachable or selected_port is None:
        result['message'] = f'PLC TCP port not reachable on {request.plc_host}: {", ".join(str(port) for port in tested_ports)}'
        return result
    result['port'] = selected_port
    open_values, open_errors = read_plc_addresses(request, request.gate_open_addresses, selected_port)
    close_values, close_errors = read_plc_addresses(request, request.gate_close_addresses, selected_port)
    errors = [*open_errors, *close_errors]
    result.update(
        {
            'open_values': open_values,
            'close_values': close_values,
            'errors': errors,
            'ok': not errors and (bool(open_values) or bool(close_values)),
            'message': 'PLC read OK' if not errors else '; '.join(errors),
        }
    )
    return result


@app.post('/plc-monitor/stop')
def stop_plc_monitor():
    plc_monitor_state['enabled'] = False
    plc_monitor_stop_event.set()
    if camera_session().plc_monitor_thread and camera_session().plc_monitor_thread.is_alive():
        camera_session().plc_monitor_thread.join(timeout=3)
    if recording_state.get('running') and recording_state.get('event_type') in {'minor_stoppage', 'breakdown'}:
        stop_recording_internal()
    plc_monitor_state.update(
        {
            'enabled': False,
            'running': False,
            'gate_open': False,
            'gate_close': False,
            'machine_state': None,
            'machine_state_started_at': None,
            'machine_state_duration_seconds': 0,
            'current_event_type': None,
            'current_event_started_at': None,
            'current_event_duration_seconds': None,
            'last_action': f'Gate trigger disabled at {datetime.now().isoformat(timespec="seconds")}.',
            'last_error': None,
            'open_values': {},
            'close_values': {},
        }
    )
    return dict(plc_monitor_state)


@app.get('/reasons')
def reasons(storage_root: str = DEFAULT_STORAGE_ROOT):
    try:
        return list_reason_options(storage_root)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post('/reasons')
def create_reason(request: ReasonRequest):
    try:
        return add_reason_option(request)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post('/recording-reason')
def save_recording_reason(request: RecordingReasonRequest):
    try:
        return update_recording_reason(request)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


def default_plc_monitor_request() -> PlcMonitorRequest:
    camera_id = camera_id_from_key()
    if camera_id is not None and str(camera_id) in load_camera_modes():
        return camera_plc_request(camera_id)
    return settings_to_plc_request(load_helper_settings())


def ensure_auto_plc_monitor_running():
    if not plc_monitor_state.get('enabled', False):
        return
    if plc_monitor_state.get('running') and camera_session().plc_monitor_thread and camera_session().plc_monitor_thread.is_alive():
        return
    try:
        start_plc_monitor_internal(default_plc_monitor_request(), persist=False)
    except Exception as exc:
        plc_monitor_state['last_error'] = f'PLC monitor auto-start failed: {exc}'



@app.post('/recording-index/scan')
def recording_index_scan(request: RecordingIndexRequest):
    try:
        return scan_recording_index(request)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post('/recording-index/list')
def recording_index_list(request: RecordingIndexRequest):
    try:
        return {'db_path': str(index_db_path(request.storage_root)), **list_recording_index(request)}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post('/recording-index/stats')
def recording_index_stats(request: RecordingIndexRequest):
    try:
        return {'db_path': str(index_db_path(request.storage_root)), **recording_stats(request)}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get('/recording-index/export.csv')
def recording_index_export(
    storage_root: str = DEFAULT_STORAGE_ROOT,
    start_at: str | None = None,
    end_at: str | None = None,
    event_type: str | None = None,
    shift: str | None = None,
    duration_filter: str | None = None,
    machine: str | None = None,
    public_helper_url: str | None = None,
):
    try:
        request = RecordingIndexRequest(
            storage_root=storage_root,
            start_at=start_at,
            end_at=end_at,
            event_type=event_type if event_type and event_type != 'all' else None,
            shift=shift if shift and shift != 'all' else None,
            duration_filter=duration_filter,
            machine=machine,
            public_helper_url=public_helper_url,
            page=1,
            page_size=999999,
        )
        content = recording_export_csv(request).encode('utf-8-sig')
        filename = f'machine_stoppage_report_{datetime.now():%Y%m%d_%H%M%S}.csv'
        return StreamingResponse(
            iter([content]),
            media_type='text/csv; charset=utf-8',
            headers={'Content-Disposition': f'attachment; filename="{filename}"'},
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get('/recording-index/export.xlsx')
def recording_index_export_excel(
    storage_root: str = DEFAULT_STORAGE_ROOT,
    start_at: str | None = None,
    end_at: str | None = None,
    event_type: str | None = None,
    shift: str | None = None,
    duration_filter: str | None = None,
    machine: str | None = None,
    public_helper_url: str | None = None,
):
    try:
        request = RecordingIndexRequest(
            storage_root=storage_root,
            start_at=start_at,
            end_at=end_at,
            event_type=event_type if event_type and event_type != 'all' else None,
            shift=shift if shift and shift != 'all' else None,
            duration_filter=duration_filter,
            machine=machine,
            public_helper_url=public_helper_url,
            page=1,
            page_size=999999,
        )
        content = recording_export_xlsx(request)
        filename = f'machine_stoppage_report_{datetime.now():%Y%m%d_%H%M%S}.xlsx'
        return StreamingResponse(
            iter([content]),
            media_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            headers={'Content-Disposition': f'attachment; filename="{filename}"'},
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


CLEAN_CACHE_DIR = Path(os.getenv('CLEAN_AUDIO_CACHE_DIR', APP_BASE_DIR / 'clean_cache'))
CLEAN_CACHE_HOURS = float(os.getenv('CLEAN_AUDIO_CACHE_HOURS', '24'))
CLEAN_CACHE_MAX_BYTES = int(float(os.getenv('CLEAN_AUDIO_CACHE_MAX_GB', '10')) * 1024 ** 3)
# Larger recordings are played as recorded: a copy would take minutes to build and fill the cache.
CLEAN_COPY_MAX_SOURCE_BYTES = int(float(os.getenv('CLEAN_AUDIO_MAX_SOURCE_GB', '5')) * 1024 ** 3)
_CLEAN_COPY_LOCKS: dict[str, threading.Lock] = {}
_CLEAN_COPY_LOCKS_GUARD = threading.Lock()


def _clean_copy_path(video_path: Path) -> Path:
    stat = video_path.stat()
    # bump the version when the cleaning chain changes so old cached copies are not served
    key = hashlib.sha1(f'v2|{LIVE_AUDIO_PREFILTER}|{LIVE_AUDIO_GATE_FLOOR_DB}|{video_path.resolve()}|{stat.st_size}|{int(stat.st_mtime)}'.encode()).hexdigest()[:16]
    return CLEAN_CACHE_DIR / f'{video_path.stem}.{key}.clean.mp4'


def _prune_clean_cache():
    """Keep the playback cache bounded: drop copies older than CLEAN_CACHE_HOURS, then the oldest
    ones until the folder is under CLEAN_AUDIO_CACHE_MAX_GB (copies are rebuilt on demand)."""
    cutoff = time.time() - CLEAN_CACHE_HOURS * 3600
    files = []
    for path in CLEAN_CACHE_DIR.glob('*.mp4'):
        try:
            stat = path.stat()
            if stat.st_mtime < cutoff:
                path.unlink()
            else:
                files.append((stat.st_mtime, stat.st_size, path))
        except OSError:
            pass
    total = sum(size for _, size, _ in files)
    for _, size, path in sorted(files):
        if total <= CLEAN_CACHE_MAX_BYTES:
            break
        try:
            path.unlink()
            total -= size
        except OSError:
            pass


def clean_audio_copy(video_path: Path) -> Path:
    """Copy of a recording for playback/download with the operator's voice kept and machine noise
    between words muted (same chain as live audio). Video is stream-copied; the original file,
    which Whisper and the evidence trail use, is never modified. Cached for CLEAN_CACHE_HOURS."""
    if video_path.stat().st_size > CLEAN_COPY_MAX_SOURCE_BYTES:
        raise RuntimeError('recording too large for a clean-audio copy; serving the original')
    target = _clean_copy_path(video_path)
    if target.exists() and target.stat().st_size > 0:
        return target
    with _CLEAN_COPY_LOCKS_GUARD:
        lock = _CLEAN_COPY_LOCKS.setdefault(str(target), threading.Lock())
    with lock:
        if target.exists() and target.stat().st_size > 0:
            return target
        session = speech_gate_session()
        ffmpeg_path = ffmpeg_executable()
        if session is None or not ffmpeg_path:
            raise RuntimeError('Speech gate or FFmpeg not available')
        CLEAN_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        _prune_clean_cache()
        tmp = target.with_suffix('.tmp.mp4')
        decoder = subprocess.Popen(
            [ffmpeg_path, '-nostdin', '-v', 'error', '-i', str(video_path), '-vn', '-af', LIVE_AUDIO_PREFILTER,
             '-ac', '1', '-ar', str(SPEECH_GATE_SAMPLE_RATE), '-f', 's16le', 'pipe:1'],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
        encoder = subprocess.Popen(
            [ffmpeg_path, '-nostdin', '-y', '-v', 'error', '-i', str(video_path),
             '-f', 's16le', '-ar', str(SPEECH_GATE_SAMPLE_RATE), '-ac', '1', '-i', 'pipe:0',
             '-map', '0:v:0', '-map', '1:a:0', '-c:v', 'copy',
             *(['-af', LIVE_AUDIO_OUTPUT_FILTER] if LIVE_AUDIO_OUTPUT_FILTER else []),
             '-c:a', 'aac', '-b:a', '96k', '-ar', '44100', '-movflags', '+faststart', str(tmp)],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        gate = SpeechGate(session, floor_db=LIVE_AUDIO_GATE_FLOOR_DB)
        # Output sample i is input sample i (the lookahead only delays *when* samples come out),
        # so nothing is trimmed at the start; the tail is flushed with zeros below. Lip-sync stays
        # within ~25 ms (afftdn latency), well under what anyone can notice.
        lag = gate.lookahead_frames * 512
        written = total_in = 0
        leftover = b''

        def emit(samples: np.ndarray):
            nonlocal written
            out = gate.process(samples)
            room = total_in - written
            out = out[:max(room, 0)]
            if len(out):
                encoder.stdin.write((np.clip(out, -1.0, 1.0) * 32767).astype(np.int16).tobytes())
                written += len(out)

        try:
            while True:
                raw = decoder.stdout.read(65536)
                if not raw:
                    break
                raw = leftover + raw
                usable = len(raw) - (len(raw) % 2)
                leftover = raw[usable:]
                samples = np.frombuffer(raw[:usable], dtype=np.int16).astype(np.float32) / 32768.0
                total_in += len(samples)
                emit(samples)
            emit(np.zeros(lag + 1024, dtype=np.float32))   # flush the lookahead so the tail is not lost
            encoder.stdin.close()
            encoder.wait(timeout=600)
            decoder.wait(timeout=30)
        except Exception:
            for p in (decoder, encoder):
                if p.poll() is None:
                    p.kill()
            tmp.unlink(missing_ok=True)
            raise
        if encoder.returncode != 0 or total_in == 0 or not tmp.exists() or tmp.stat().st_size == 0:
            tmp.unlink(missing_ok=True)
            raise RuntimeError('Clean audio copy failed (no audio track?)')
        tmp.replace(target)
        return target


@app.get('/recording-file')
def recording_file(storage_root: str, file_path: str, download: bool = False, clean: bool = False):
    root = recording_folder(storage_root).resolve()
    requested = Path(file_path).resolve()
    if not requested.exists() or not requested.is_file():
        raise HTTPException(status_code=404, detail='Recording not found')
    if root != requested and root not in requested.parents:
        raise HTTPException(status_code=403, detail='Recording path outside storage root')
    if requested.suffix.lower() not in VIDEO_FILE_EXTENSIONS:
        raise HTTPException(status_code=400, detail='Unsupported recording file')

    served = requested
    if clean:
        try:
            served = clean_audio_copy(requested)
        except Exception as exc:
            print(f'[clean audio] serving original for {requested}: {exc}')

    media_type = mimetypes.guess_type(requested.name)[0] or 'application/octet-stream'
    disposition = 'attachment' if download else 'inline'
    return FileResponse(
        served,
        media_type=media_type,
        filename=requested.name,
        content_disposition_type=disposition,
    )


@app.get('/recording-transcript')
def recording_transcript(storage_root: str, file_path: str):
    """What the operator said, with timings, for captions beside the video player."""
    root = recording_folder(storage_root).resolve()
    requested = Path(file_path).resolve()
    if root != requested and root not in requested.parents:
        raise HTTPException(status_code=403, detail='Recording path outside storage root')
    if requested.suffix.lower() not in VIDEO_FILE_EXTENSIONS:
        raise HTTPException(status_code=400, detail='Unsupported recording file')
    metadata = load_sidecar_metadata(requested) if requested.exists() else {}
    segments = [
        {'start': float(seg.get('start') or 0), 'end': float(seg.get('end') or 0), 'text': corrected_transcript(str(seg.get('text') or ''))}
        for seg in (metadata.get('transcript_segments') or [])
        if isinstance(seg, dict) and str(seg.get('text') or '').strip()
    ]
    return {
        'transcript': corrected_transcript(metadata.get('transcript')),
        'transcript_status': metadata.get('transcript_status'),
        'started_at': metadata.get('started_at'),
        'segments': segments,
    }


@app.post('/download')
def download(request: DownloadRequest):
    try:
        http, _, base_url = login_camera(request.ip, request.http_port, request.username, request.password)
        response = http.get(f'{base_url}/cpapi_Loadfile{request.file_path}', timeout=120, verify=False)
        response.raise_for_status()
        return {'content': base64.b64encode(response.content).decode()}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


def _camera_proxy_base() -> str:
    settings = load_helper_settings()
    return camera_base_url(settings.ip, settings.http_port)


def _strip_frame_blocking_headers(headers: dict) -> dict:
    blocked = {
        'content-encoding',
        'content-length',
        'transfer-encoding',
        'connection',
        'x-frame-options',
        'content-security-policy',
    }
    return {key: value for key, value in headers.items() if key.lower() not in blocked}


CAMERA_AUTOLOGIN_SCRIPT = r"""
<script>
(function () {
  var user = "admin";
  var password = "Admin@123";
  var key = "rico_camera_autologin_attempted";

  function visible(element) {
    if (!element) return false;
    var rect = element.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0;
  }

  function clickLogin() {
    if (sessionStorage.getItem(key)) return;
    var inputs = Array.prototype.slice.call(document.querySelectorAll("input"));
    var passwordInput = inputs.find(function (input) {
      return input.type === "password" && visible(input);
    });
    if (!passwordInput) return;

    var userInput = inputs.find(function (input) {
      var type = (input.type || "text").toLowerCase();
      return type !== "password" && visible(input);
    });
    if (userInput) {
      userInput.focus();
      userInput.value = user;
      userInput.dispatchEvent(new Event("input", { bubbles: true }));
      userInput.dispatchEvent(new Event("change", { bubbles: true }));
    }
    passwordInput.focus();
    passwordInput.value = password;
    passwordInput.dispatchEvent(new Event("input", { bubbles: true }));
    passwordInput.dispatchEvent(new Event("change", { bubbles: true }));

    var buttons = Array.prototype.slice.call(document.querySelectorAll("button,input[type=button],input[type=submit]"));
    var loginButton = buttons.find(function (button) {
      return /login/i.test((button.innerText || button.value || "").trim()) && visible(button);
    });
    if (loginButton) {
      sessionStorage.setItem(key, String(Date.now()));
      loginButton.click();
    }
  }

  var timer = window.setInterval(clickLogin, 1000);
  window.setTimeout(function () { window.clearInterval(timer); }, 15000);
})();
</script>
"""


def _inject_camera_autologin(content: bytes, content_type: str | None) -> bytes:
    if not content_type or 'text/html' not in content_type.lower():
        return content
    try:
        html = content.decode('utf-8')
    except UnicodeDecodeError:
        return content
    if 'rico_camera_autologin_attempted' in html:
        return content
    marker = '</body>'
    if marker in html:
        html = html.replace(marker, f'{CAMERA_AUTOLOGIN_SCRIPT}{marker}', 1)
    else:
        html = f'{html}{CAMERA_AUTOLOGIN_SCRIPT}'
    return html.encode('utf-8')


def _proxy_camera_http(path: str, request: Request) -> Response:
    base_url = _camera_proxy_base()
    target_url = f'{base_url}/{path.lstrip("/")}'
    if request.url.query:
        target_url = f'{target_url}?{request.url.query}'
    try:
        body = request._body if hasattr(request, '_body') else None
    except Exception:
        body = None
    try:
        headers = {
            key: value
            for key, value in request.headers.items()
            if key.lower()
            not in {
                'host',
                'content-length',
                'connection',
                'accept-encoding',
                'origin',
                'referer',
            }
        }
        headers['Origin'] = base_url
        headers['Referer'] = f'{base_url}/'
        upstream = requests.request(
            request.method,
            target_url,
            headers=headers,
            data=body,
            timeout=30,
            verify=False,
            allow_redirects=False,
        )
    except requests.RequestException as exc:
        raise HTTPException(status_code=502, detail=f'Camera proxy failed: {exc}')
    content_type = upstream.headers.get('content-type')
    content = (
        _inject_camera_autologin(upstream.content, content_type)
        if 200 <= upstream.status_code < 300
        else upstream.content
    )
    return Response(
        content=content,
        status_code=upstream.status_code,
        headers=_strip_frame_blocking_headers(dict(upstream.headers)),
        media_type=content_type,
    )


@app.api_route('/camera-web', methods=['GET', 'POST'])
@app.api_route('/camera-web/{path:path}', methods=['GET', 'POST'])
async def camera_web_proxy(request: Request, path: str = ''):
    body = await request.body()
    request._body = body
    return _proxy_camera_http(path or '/', request)


@app.websocket('/rtspoverwebsocket')
async def camera_rtsp_websocket(websocket: WebSocket):
    await websocket.accept()
    settings = load_helper_settings()
    scheme = 'wss' if int(settings.http_port) == 443 else 'ws'
    target = f'{scheme}://{settings.ip}:{settings.http_port}/rtspoverwebsocket'
    ssl_context = None
    if scheme == 'wss':
        ssl_context = ssl._create_unverified_context()
    try:
        async with websockets.connect(target, ssl=ssl_context, open_timeout=10) as upstream:
            async def client_to_camera():
                while True:
                    message = await websocket.receive()
                    if message.get('type') == 'websocket.disconnect':
                        break
                    if message.get('bytes') is not None:
                        await upstream.send(message['bytes'])
                    elif message.get('text') is not None:
                        await upstream.send(message['text'])

            async def camera_to_client():
                async for message in upstream:
                    if isinstance(message, bytes):
                        await websocket.send_bytes(message)
                    else:
                        await websocket.send_text(message)

            done, pending = await asyncio.wait(
                {asyncio.create_task(client_to_camera()), asyncio.create_task(camera_to_client())},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
    except WebSocketDisconnect:
        return
    except Exception:
        try:
            await websocket.close()
        except Exception:
            pass


@app.api_route('/cpapi2_Login', methods=['GET', 'POST'])
@app.api_route('/cpapi2', methods=['GET', 'POST'])
@app.api_route('/cpapi3', methods=['GET', 'POST'])
@app.api_route('/cpapi_outsidecmd', methods=['GET', 'POST'])
@app.api_route('/cpapi2_Notify_Method', methods=['GET', 'POST'])
@app.api_route('/cpapi/{path:path}', methods=['GET', 'POST'])
@app.api_route('/web_caps/{path:path}', methods=['GET', 'POST'])
@app.api_route('/style/{path:path}', methods=['GET', 'POST'])
@app.api_route('/custom_lang/{path:path}', methods=['GET', 'POST'])
@app.api_route('/default_lang/{path:path}', methods=['GET', 'POST'])
@app.api_route('/static/{path:path}', methods=['GET', 'POST'])
@app.api_route('/register.json', methods=['GET', 'POST'])
@app.api_route('/qrcode.js', methods=['GET'])
@app.api_route('/less.min.js', methods=['GET'])
@app.api_route('/favicon.ico', methods=['GET'])
@app.api_route('/{asset_path:path}', methods=['GET', 'POST'])
async def camera_asset_proxy(request: Request, asset_path: str = ''):
    camera_api_paths = {
        'cpapi2_Login',
        'cpapi2',
        'cpapi3',
        'cpapi_outsidecmd',
        'cpapi2_Notify_Method',
        'qrcode.js',
        'less.min.js',
        'favicon.ico',
        'register.json',
    }
    if asset_path and not (
        asset_path in camera_api_paths
        or
        asset_path.endswith((
            '.js',
            '.css',
            '.less',
            '.txt',
            '.json',
            '.png',
            '.jpg',
            '.jpeg',
            '.gif',
            '.svg',
            '.ico',
            '.wasm',
            '.worker.js',
        ))
        or asset_path.startswith((
            'static/',
            'style/',
            'locales/',
            'custom_lang/',
            'default_lang/',
            'web_caps/',
            'cpapi/',
        ))
    ):
        raise HTTPException(status_code=404, detail='Not found')
    body = await request.body()
    request._body = body
    return _proxy_camera_http(request.url.path, request)


if __name__ == '__main__':
    host = os.getenv('HELPER_HOST', '0.0.0.0')
    uvicorn.run(app, host=host, port=8010, reload=False, log_config=None)
