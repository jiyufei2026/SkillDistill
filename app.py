#!/usr/bin/env python3
"""
PDF2Skills Web Application
Web interface for converting PDF books to Skills
"""

import os
import sys
import posixpath
import json
import uuid
import zipfile
import re
from collections import deque
from pathlib import Path
from datetime import datetime
from flask import Flask, request, jsonify, send_file, render_template_string, g
from werkzeug.utils import secure_filename
from werkzeug.middleware.proxy_fix import ProxyFix
import threading
import time

# Load environment variables from .env file
try:
    from dotenv import load_dotenv
    # Load .env from the same directory as app.py
    app_dir = Path(__file__).parent
    env_file = app_dir / '.env'
    load_dotenv(env_file)
except ImportError:
    pass  # .env file is optional

# Add src directory to path
sys.path.insert(0, str(Path(__file__).parent / 'src'))

# PDF processing
import pdfplumber
from PyPDF2 import PdfReader

# LLM integration
from coze_coding_dev_sdk import LLMClient
from coze_coding_utils.runtime_ctx.context import Context
from langchain_core.messages import SystemMessage, HumanMessage


def _use_local_llm() -> bool:
    """Check if we should use local LLM instead of Coze."""
    return os.getenv("USE_LOCAL_LLM", "false").lower() == "true"


def _get_llm_client(ctx):
    """Get LLM client - either Coze or local (DeepSeek etc.)."""
    if _use_local_llm():
        from llm.local_llm import LocalLLMClient
        return LocalLLMClient(ctx=ctx)
    return LLMClient(ctx=ctx)

# PDF to Skills pipeline
from pdf_to_skills import PDF2SkillsPipeline

# Supabase integration
from storage.database.supabase_client import get_supabase_client

# S3 Object Storage
from storage.s3_storage import (
    upload_job_outputs,
    upload_original_file,
    generate_download_url,
    delete_job_files,
    read_metadata_from_s3,
    storage_object_exists,
)

# 存储端口（阶段 4 切片 3）：统一后端接口、key/前缀校验与打码
from storage.port import (
    InvalidStorageKey,
    get_storage,
    job_prefixes,
    local_storage_root,
    mask_key as _mask_storage_key_port,
)

# SMS integration
import random
from datetime import datetime, timedelta

# 发送验证码频控（单进程内存限流器，见 src/rate_limit.py）
from rate_limit import (
    MESSAGES as RATE_LIMIT_MESSAGES,
    check_send_code as check_send_code_rate_limit,
    reset_rate_limits,
)

# 任务状态机（并发安全 + 终态冻结，见 src/job_store.py）
from job_store import JobStore

# Enable dev mode for testing (default false: dev-only behaviors must be opted in)
DEV_MODE = os.getenv('DEV_MODE', 'false').lower() == 'true'


def _normalize_phone(phone: str) -> str:
    """归一化为 11 位大陆手机号（去掉空格、连字符与 +86 国家码）。"""
    digits = re.sub(r'\D', '', phone or '')
    if digits.startswith('86') and len(digits) > 11:
        digits = digits[2:]
    return digits


def _is_valid_mobile(phone: str) -> bool:
    """是否为合法的 11 位大陆手机号。"""
    return bool(re.fullmatch(r'1\d{10}', phone or ''))


_PHONE_INPUT_RE = re.compile(r'(?:\+86)?1\d{10}')


def _parse_login_phone(raw) -> str | None:
    """把登录请求里的手机号归一化为 `+86` 形式；非法返回 None。

    只接受 11 位大陆手机号，允许带 `+86` 前缀，且整串不得有其它字符。
    调用方拿到 None 一律返回 400，不进入发码、建号与频控流程。
    """
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not _PHONE_INPUT_RE.fullmatch(text):
        return None
    phone = _normalize_phone(text)
    return f'+86{phone}' if _is_valid_mobile(phone) else None


# 管理员手机号：逗号分隔的完整手机号，精确匹配；未配置时没有任何管理员
ADMIN_PHONES = {
    _normalize_phone(p)
    for p in os.getenv('ADMIN_PHONES', '').split(',')
    if p.strip()
}

# Aliyun SMS configuration
ALIYUN_ACCESS_KEY_ID = os.getenv('ALIYUN_ACCESS_KEY_ID')
ALIYUN_ACCESS_KEY_SECRET = os.getenv('ALIYUN_ACCESS_KEY_SECRET')
ALIYUN_SMS_SIGN_NAME = os.getenv('ALIYUN_SMS_SIGN_NAME')
ALIYUN_SMS_TEMPLATE_CODE = os.getenv('ALIYUN_SMS_TEMPLATE_CODE')

# Verification code settings
VERIFICATION_CODE_EXPIRY = int(os.getenv('VERIFICATION_CODE_EXPIRY', '300'))  # 5 minutes default
VERIFICATION_CODE_LENGTH = int(os.getenv('VERIFICATION_CODE_LENGTH', '6'))    # 6 digits default

# Store verification codes in memory (for production, consider using Redis or database)
verification_codes = {}  # {phone: {'code': '123456', 'expiry': datetime, 'attempts': 0}}

# Store active tokens in memory (maps token -> user_info)
active_tokens = {}

# 撤销名单条数上限：FIFO 淘汰最旧 token，避免匿名 logout 请求无限放大内存
# （与 src/job_store.py 的墓碑上限同一做法）
MAX_REVOKED_TOKENS = 8192

# 已登出的 token（含 DEV 模式的无状态 dev_token），鉴权时一律拒绝
revoked_tokens = set()
_revoked_tokens_order = deque()
_revoked_tokens_lock = threading.Lock()

app = Flask(__name__)
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

# Safe logging function to prevent BrokenPipeError in background processes
def safe_log(msg: str):
    """Safe logging that won't crash on BrokenPipeError."""
    try:
        app.logger.info(msg)
    except (BrokenPipeError, OSError):
        pass
    except Exception:
        pass


def _revoke_token(token: str) -> None:
    """把 token 写入撤销名单，并按 FIFO 上限淘汰最旧条目。

    只允许由 logout 在确认 token 能解析出用户后调用；上限保证匿名伪造
    token 无法撑大内存（参考 src/job_store.py 的墓碑上限）。
    """
    with _revoked_tokens_lock:
        if token in revoked_tokens:
            return
        revoked_tokens.add(token)
        _revoked_tokens_order.append(token)
        while len(_revoked_tokens_order) > MAX_REVOKED_TOKENS:
            revoked_tokens.discard(_revoked_tokens_order.popleft())

# Secret key: read from env, or generate and persist to file
import secrets
_secret_file = Path("data") / ".secret_key"
_secret_file.parent.mkdir(exist_ok=True)
if os.getenv('SECRET_KEY'):
    app.secret_key = os.getenv('SECRET_KEY')
elif _secret_file.exists():
    app.secret_key = _secret_file.read_text().strip()
else:
    # Generate a new random key and save it
    new_key = secrets.token_hex(32)
    _secret_file.write_text(new_key)
    app.secret_key = new_key
    safe_log(f"[Security] Generated new secret key and saved to {_secret_file}")

# Configure logging to reduce noise
import logging
from logging.handlers import RotatingFileHandler

# Set Werkzeug (Flask's WSGI server) log level to WARNING to reduce log noise
logging.getLogger('werkzeug').setLevel(logging.WARNING)

# Configure Flask logging
LOGS_DIR = '/tmp/pdf2skills_logs'
if not os.path.exists(LOGS_DIR):
    os.makedirs(LOGS_DIR, exist_ok=True)

file_handler = RotatingFileHandler(
    os.path.join(LOGS_DIR, 'app.log'),
    maxBytes=10*1024*1024,  # 10MB
    backupCount=5,
    encoding='utf-8'
)
file_handler.setLevel(logging.INFO)
file_handler.setFormatter(logging.Formatter(
    '%(asctime)s %(levelname)s: %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S'
))

# Suppress duplicate log handlers
if not app.logger.handlers:
    app.logger.addHandler(file_handler)
    app.logger.setLevel(logging.INFO)

# Also suppress the root logger to avoid duplicate logs
logging.getLogger().setLevel(logging.WARNING)

# Configuration
UPLOAD_FOLDER = Path('/tmp/pdf2skills_uploads')
OUTPUT_FOLDER = Path('/tmp/pdf2skills_outputs')
ALLOWED_EXTENSIONS = {'pdf'}
MAX_FILE_SIZE = 100 * 1024 * 1024  # 100MB

# Ensure folders exist
UPLOAD_FOLDER.mkdir(exist_ok=True)
OUTPUT_FOLDER.mkdir(exist_ok=True)

app.config['UPLOAD_FOLDER'] = str(UPLOAD_FOLDER)
app.config['OUTPUT_FOLDER'] = str(OUTPUT_FOLDER)
app.config['MAX_CONTENT_LENGTH'] = MAX_FILE_SIZE

# Store job statuses (thread-safe; terminal states are frozen)
job_store = JobStore()

# 协作式取消/删除时等待工作线程退出的上限（秒）；非法配置回退 5 秒
try:
    JOB_CANCEL_TIMEOUT = float(os.getenv('JOB_CANCEL_TIMEOUT_SECONDS', '5'))
except (TypeError, ValueError):
    JOB_CANCEL_TIMEOUT = 5.0
if JOB_CANCEL_TIMEOUT <= 0:
    JOB_CANCEL_TIMEOUT = 5.0

# /api/status 对外只返回通用错误摘要；traceback 仅写入服务端日志
PUBLIC_ERROR_MESSAGE = "Processing failed. Please try again or contact support."

# 0 技能判失败：reason 供程序判断，说明文案面向用户，均不含堆栈/内部路径。
# - no_text_layer：文本层几乎为空（扫描版最常见的形态）。
# - garbled_text：有文本层但乱码指标超阈值，清洗后没有可读内容。
# - unstructured_text：有足量文本，但章节结构不可识别。
# - no_skills：切出了章节但生成阶段没有产出技能。
# - no_content：兜底。老结果或解析异常时 extract 阶段给不出归因，只按章节数分类。
EMPTY_SKILLS_REASON_NO_CONTENT = "no_content"
EMPTY_SKILLS_REASON_NO_TEXT = "no_text_layer"
EMPTY_SKILLS_REASON_GARBLED = "garbled_text"
EMPTY_SKILLS_REASON_UNSTRUCTURED = "unstructured_text"
EMPTY_SKILLS_REASON_NO_SKILLS = "no_skills"
EMPTY_SKILLS_MESSAGES = {
    EMPTY_SKILLS_REASON_NO_CONTENT: (
        "未能从文档中提取到可用的文本或章节（可能是扫描版、无文本层，"
        "或章节结构无法识别），未生成任何技能。"
    ),
    EMPTY_SKILLS_REASON_NO_TEXT: (
        "文档几乎没有可提取的文本（疑似扫描版或没有文本层），未生成任何技能。"
        "请上传带文字层的 PDF，或先对扫描件做 OCR。"
    ),
    EMPTY_SKILLS_REASON_GARBLED: (
        "文档的文本层编码异常（字体缺少 Unicode 映射），提取到的内容以乱码为主，"
        "未生成任何技能。建议换一份带完整文字层的 PDF，或先做 OCR。"
    ),
    EMPTY_SKILLS_REASON_UNSTRUCTURED: (
        "文档可以提取到文本，但未能识别出章节结构（例如文本层只剩目录或零散标题），"
        "未生成任何技能。"
    ),
    EMPTY_SKILLS_REASON_NO_SKILLS: (
        "文档可以提取到文本，但生成阶段没有产出任何技能，请确认文档内容后重试。"
    ),
}

# 通用异常失败（没有更具体归因）：内存状态与 user_skills 行共用同一个 reason，
# 避免「/api/status 不给原因、DB 行却另说一套」。
FAILURE_REASON_PROCESSING_ERROR = "processing_error"


# ============================================================================
# 配额（审计 R7 / 阶段 5）：上传预占 -> 成功计次 -> 失败/停止/删除归还
#
# 方案取舍：选「预占式」而不是「完成后原子扣减」。
# - 预占式在上传入口就用条件更新扣掉 1 次，并发上传当场被拦住，不会超发；
#   若改成完成后扣减，20 个并发上传仍会全部进入处理，只有 5 个能扣到，
#   等于白送 15 次，仍然超发。
# - 失败/停止/删除归还预占，「成功才计费、失败不计费」的用户可见规则不变。
# - 放行判断只认存储层条件更新的影响行数，active_tokens 缓存余额不参与判断。
# ============================================================================

_QUOTA_LOCK = threading.Lock()
# 单进程前提（.coze 以 `python3 app.py` 单实例运行）：多实例下台账各自独立，读回基线
# 无法区分本任务写入与其它实例的增量，幂等与回滚假设不成立。分段锁只串行同一用户。
_QUOTA_COMMIT_LOCKS = [threading.Lock() for _ in range(64)]
# job_id -> user_id：已预占、尚未结算（成功计次或归还）的任务；pop 即结算一次
_quota_reservations = {}
# 已计次 job_id（幂等键，按插入序裁剪）：重复结算 / 写了但报错后的重放不重复累加
_quota_committed = {}
_QUOTA_COMMITTED_LIMIT = 1000
# Supabase 侧条件更新（CAS）冲突时的重读次数
_QUOTA_CAS_RETRIES = 5
# 成功计次写库失败时的最大尝试次数与指数退避基数（秒）；耗尽则回填台账等重启归还
_QUOTA_COMMIT_ATTEMPTS = 3
_QUOTA_COMMIT_BACKOFF_SECONDS = 0.1
# 预占台账：内存表是工作集，落盘文件才是重启后的唯一线索。
# 少了它，进程重启会让所有在途任务「扣了不还」，而且没有任何恢复入口。
# 路径跟随 LOCAL_DATA_DIR（本地存储 / 本地 DB 的同一约定），未设置时退回 data/；
# data/ 已在 .gitignore 中（台账带明文 user_id，不能进仓库）。
# 导入期 resolve 定成绝对路径：否则每次调用按当时 cwd 解析，一旦运行期 chdir 或
# LOCAL_DATA_DIR 配成相对值，启动恢复读 A、请求期写 B，"扣了不还" 会重新出现。
_QUOTA_LEDGER_FILE = (
    Path(os.getenv("LOCAL_DATA_DIR") or "data") / "quota_reservations.json"
).resolve()


class QuotaContentionError(RuntimeError):
    """条件更新争抢过密、重试耗尽。

    此时余额未必为 0，不能当成「配额用完」拒绝，否则会把「稍后重试」误报成 403。
    """


def _read_quota_ledger_file():
    """读台账原始 JSON；文件缺失或损坏按空表处理（不猜状态，宁可不重复归还）。"""
    try:
        if not _QUOTA_LEDGER_FILE.exists():
            return {}
        with open(_QUOTA_LEDGER_FILE, 'r', encoding='utf-8') as f:
            data = json.load(f)
    except Exception as e:
        safe_log(f"[Quota] Failed to read reservation ledger: {e}")
        return {}
    return data if isinstance(data, dict) else {}


def _load_quota_ledger():
    """读预占台账；兼容旧版平铺格式 {job_id: user_id}。"""
    raw = _read_quota_ledger_file()
    entries = raw.get('reservations', raw)
    if not isinstance(entries, dict):
        return {}
    return {
        str(job_id): user_id
        for job_id, user_id in entries.items()
        if isinstance(user_id, str) and user_id
    }


def _load_quota_committed():
    """读已计次 job_id（幂等键），保留落盘插入顺序并按上限裁剪。

    旧格式无此字段按空列表；重复项以最后一次出现为准，裁剪规则与新写入一致
    （超限时丢弃最旧条目）。
    """
    entries = _read_quota_ledger_file().get('committed')
    if not isinstance(entries, list):
        return []
    ordered = {}
    for job_id in entries:
        if isinstance(job_id, str) and job_id:
            ordered.pop(job_id, None)
            ordered[job_id] = None
    if len(ordered) > _QUOTA_COMMITTED_LIMIT:
        ordered = dict(list(ordered.items())[-_QUOTA_COMMITTED_LIMIT:])
    return list(ordered)


def _write_quota_ledger(entries):
    """整表落盘：tmp + fsync + os.replace，重启不会读到半截 JSON。

    与 `_write_ownership_metadata` 同一手法；失败只记日志——台账写不进去不该
    让上传或结算失败，最坏结果是重启后这笔预占无法自动归还。
    """
    tmp_file = _QUOTA_LEDGER_FILE.with_name(_QUOTA_LEDGER_FILE.name + '.tmp')
    try:
        _QUOTA_LEDGER_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(tmp_file, 'w', encoding='utf-8') as f:
            json.dump(entries, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_file, _QUOTA_LEDGER_FILE)
        return True
    except Exception as e:
        safe_log(f"[Quota] Failed to persist reservation ledger: {e}")
        try:
            if tmp_file.exists():
                tmp_file.unlink()
        except OSError:
            pass
        return False


def _persist_reservations_locked():
    """把当前内存表整表写回台账；调用方必须已持有 `_QUOTA_LOCK`。"""
    return _write_quota_ledger({
        'reservations': dict(_quota_reservations),
        'committed': list(_quota_committed),
    })


def _mark_quota_committed(job_id):
    """把 job_id 记入已计次集合并立刻落盘；重复调用幂等。"""
    with _QUOTA_LOCK:
        if job_id in _quota_committed:
            return
        _quota_committed[job_id] = None
        while len(_quota_committed) > _QUOTA_COMMITTED_LIMIT:
            _quota_committed.pop(next(iter(_quota_committed)))
        _persist_reservations_locked()


def _write_affected(result) -> int:
    """取写操作的影响行数：Supabase 在 count 头里给，本地适配器在 count 字段里给。"""
    count = getattr(result, 'count', None)
    if isinstance(count, int):
        return count
    return len(getattr(result, 'data', None) or [])


def _cas_field_delta(client, user_id, column, delta, guard=None):
    """Supabase 侧的条件更新：读当前值 -> 以「旧值相等」为条件写回新值。

    PostgREST 不支持 `SET col = col + n`，所以用带旧值的条件更新（CAS）代替：
    影响行数为 0 说明被并发写入抢先，重读后重试。
    返回写入后的值；余额不足/用户不存在/写失败返回 None；
    重试耗尽但余额未必为 0 时抛 `QuotaContentionError`。
    """
    for _ in range(_QUOTA_CAS_RETRIES):
        try:
            rows = client.table('users').select(column).eq('id', user_id).execute().data
        except Exception as e:
            safe_log(f"[Quota] Failed to read {column}: {e}")
            return None
        if not rows:
            return None
        current = rows[0].get(column) or 0
        if guard is not None and not guard(current):
            return None
        target = current + delta
        try:
            result = (
                client.table('users')
                .update({column: target}, count='exact')
                .eq('id', user_id)
                .eq(column, current)
                .execute()
            )
        except Exception as e:
            safe_log(f"[Quota] Failed to update {column}: {e}")
            return None
        if _write_affected(result) == 1:
            return target

    # 重试耗尽：多读一次区分「余额真的用完」与「争抢激烈」，后者不能回 403
    try:
        rows = client.table('users').select(column).eq('id', user_id).execute().data
        current = (rows[0].get(column) or 0) if rows else None
    except Exception:
        current = None
    if current is not None and guard is not None and not guard(current):
        return None
    safe_log(f"[Quota] CAS on {column} exhausted retries for user {_mask_uid(user_id)}")
    raise QuotaContentionError(f"conditional update on {column} exhausted retries")


def _consume_quota(client, user_id):
    """原子预占 1 个配额，返回预占后的余额；余额不足返回 None。

    Supabase 分支争抢过密时抛 `QuotaContentionError`（余额未必为 0）。
    """
    atomic = getattr(client, 'consume_task_quota', None)
    if callable(atomic):
        return atomic(user_id)
    return _cas_field_delta(client, user_id, 'remaining_tasks', -1, guard=lambda v: v > 0)


def _release_quota(client, user_id):
    """原子归还 1 个预占配额，返回归还后的余额。"""
    atomic = getattr(client, 'release_task_quota', None)
    if callable(atomic):
        return atomic(user_id)
    return _cas_field_delta(client, user_id, 'remaining_tasks', 1)


def _record_task_used_raw(client, user_id):
    """原子累加 total_tasks_used，返回累加后的值（不含 job_id 幂等包装）。"""
    atomic = getattr(client, 'record_task_used', None)
    if callable(atomic):
        return atomic(user_id)
    return _cas_field_delta(client, user_id, 'total_tasks_used', 1)


def _record_task_used(client, user_id):
    """原子累加 total_tasks_used，返回累加后的值。"""
    return _record_task_used_raw(client, user_id)


def _read_total_tasks_used(client, user_id):
    """读用户当前已计次数；失败返回 None（调用方按不确定处理）。"""
    try:
        rows = client.table('users').select('total_tasks_used').eq('id', user_id).execute().data
    except Exception:
        return None
    if not rows:
        return None
    value = rows[0].get('total_tasks_used')
    return value if isinstance(value, int) else None


class _IdempotentCommitClient:
    """计次代理：写库成功立即记 job_id；重放命中幂等键不再累加。

    写库异常/返回 None 时用写前基线读回，区分「没写进去」与「写了但响应丢失」。
    """
    def __init__(self, inner, job_id):
        self._inner = inner
        self._job_id = job_id

    def record_task_used(self, user_id):
        with _QUOTA_LOCK:
            if self._job_id in _quota_committed:
                return 1  # 已计次：幂等重放返回非 None 表示成功，不再写库
        baseline = _read_total_tasks_used(self._inner, user_id)
        if baseline is None:
            baseline = _read_total_tasks_used(self._inner, user_id)
        if baseline is None:
            # 基线不可用就不写库：无法区分「没写」与「写了但响应丢失」，不冒险重试
            safe_log(f"[Quota] Job {self._job_id}: baseline unavailable, skip write")
            return None
        try:
            value = _record_task_used_raw(self._inner, user_id)
        except Exception:
            current = _read_total_tasks_used(self._inner, user_id)
            if current is None or current <= baseline:
                raise
            _mark_quota_committed(self._job_id)
            return current
        if value is not None:
            _mark_quota_committed(self._job_id)
            return value
        current = _read_total_tasks_used(self._inner, user_id)
        if current is not None and current > baseline:
            _mark_quota_committed(self._job_id)
            return current
        return None


def _reserve_quota(job_id, user_info):
    """上传时预占配额，返回 (是否放行, 响应里的剩余次数)。

    管理员不预占，剩余次数固定返回 -1（表示无限）。余额不足时不允许上传，
    判断依据是存储层条件更新的结果，而不是 token 里的那份余额。
    预占成功即落台账（`data/quota_reservations.json`），进程重启后可归还。
    争抢过密（CAS 重试耗尽但余额未必为 0）抛 `QuotaContentionError`。
    """
    if is_admin(user_info):
        return True, -1
    try:
        client = get_supabase_client(use_service_role=True)
        remaining = _consume_quota(client, user_info['id'])
    except QuotaContentionError:
        raise
    except Exception as e:
        safe_log(f"[Quota] Job {job_id}: reservation failed: {e}")
        return False, 0
    if remaining is None:
        return False, 0
    with _QUOTA_LOCK:
        _quota_reservations[job_id] = user_info['id']
        _persist_reservations_locked()
    return True, remaining


def _commit_quota(job_id):
    """任务成功：把预占转成已使用（total_tasks_used +1），此后不再归还。

    预占已被归还（停止/删除抢先）时返回 False，表示这次不再计费。
    已计次按 job_id 幂等直接返回 True；写库成功后立即落台账，未计次时有限次
    退避重试，耗尽后回填预占等重启恢复归还。
    """
    with _QUOTA_LOCK:
        if job_id in _quota_committed:
            return True
        user_id = _quota_reservations.pop(job_id, None)
        if user_id is None:
            return False
        _persist_reservations_locked()

    last_error = None
    for attempt in range(_QUOTA_COMMIT_ATTEMPTS):
        try:
            commit_lock = _QUOTA_COMMIT_LOCKS[hash(user_id) % len(_QUOTA_COMMIT_LOCKS)]
            with commit_lock:
                client = get_supabase_client(use_service_role=True)
                proxy = _IdempotentCommitClient(client, job_id)
                if _record_task_used(proxy, user_id) is not None:
                    _mark_quota_committed(job_id)
                    return True
            last_error = "record_task_used returned no row"
        except Exception as e:
            last_error = e
        if attempt + 1 < _QUOTA_COMMIT_ATTEMPTS:
            time.sleep(_QUOTA_COMMIT_BACKOFF_SECONDS * (2 ** attempt))

    with _QUOTA_LOCK:
        committed = job_id in _quota_committed
    if committed:
        safe_log(
            f"[Quota] Job {job_id}: usage already recorded despite error, "
            f"reservation not restored: {last_error}"
        )
        return True

    safe_log(
        f"[Quota] Job {job_id}: failed to record usage after "
        f"{_QUOTA_COMMIT_ATTEMPTS} attempt(s), restoring reservation to ledger: {last_error}"
    )
    with _QUOTA_LOCK:
        _quota_reservations[job_id] = user_id
        _persist_reservations_locked()
    return False


def _refund_quota(job_id):
    """失败/停止/删除：归还预占。幂等——同一任务只会归还一次。

    先出表再写库；写库失败时把条目塞回并重新落盘，否则这条预占会彻底丢失
    （只能等下次启动从台账补还）。
    """
    with _QUOTA_LOCK:
        if job_id in _quota_committed:
            return False  # 已计次不允许再归还，避免「既计次又归还」
        user_id = _quota_reservations.pop(job_id, None)
        if user_id is None:
            return False
        _persist_reservations_locked()
    try:
        client = get_supabase_client(use_service_role=True)
        if _release_quota(client, user_id) is None:
            raise RuntimeError(f"release_task_quota returned no row for {_mask_uid(user_id)}")
    except Exception as e:
        safe_log(f"[Quota] Job {job_id}: failed to refund reservation, re-queued: {e}")
        with _QUOTA_LOCK:
            _quota_reservations[job_id] = user_id
            _persist_reservations_locked()
        return False
    return True


def restore_quota_reservations():
    """启动恢复：归还上一进程遗留的预占，返回归还成功的条数。

    台账里的残留只可能属于在途任务——成功任务在终态已删除条目，失败/停止/删除
    也已归还，因此残留项可无条件归还。已计次 job_id 不归还，归还后出表落盘。
    """
    entries = _load_quota_ledger()
    committed = _load_quota_committed()
    committed_set = set(committed)
    with _QUOTA_LOCK:
        _quota_committed.clear()
        _quota_committed.update((job_id, None) for job_id in committed)
    if not entries:
        with _QUOTA_LOCK:
            _quota_reservations.clear()
            _persist_reservations_locked()
        return 0

    safe_log(f"[Quota] Found {len(entries)} leftover reservation(s) from previous run")
    refunded = 0
    leftovers = {}
    for job_id, user_id in entries.items():
        if job_id in committed_set:
            safe_log(f"[Quota] Skip refund for already-committed job={job_id}")
            continue
        try:
            client = get_supabase_client(use_service_role=True)
            if _release_quota(client, user_id) is None:
                raise RuntimeError("release returned no row")
            refunded += 1
            safe_log(f"[Quota] Refunded leftover reservation: job={job_id}")
        except Exception as e:
            # 归还失败的条目保留在台账，下次启动继续尝试，不能静默丢弃
            leftovers[job_id] = user_id
            safe_log(f"[Quota] Failed to refund leftover reservation {job_id}: {e}")

    with _QUOTA_LOCK:
        _quota_reservations.clear()
        _quota_reservations.update(leftovers)
        _persist_reservations_locked()
    safe_log(f"[Quota] Leftover reservations refunded: {refunded}/{len(entries)}")
    return refunded


def _rollback_user_skill(client, job_id, user_id, db_saved):
    """补偿已写入的 user_skills 行与配额预占；两件事分别 try，互不阻断。"""
    if client is not None and db_saved:
        try:
            client.table('user_skills').delete().eq('job_id', job_id).execute()
        except Exception as e:
            safe_log(f"[Rollback] Job {job_id}: failed to delete user_skills row: {e}")
    try:
        _refund_quota(job_id)
    except Exception as e:
        safe_log(f"[Rollback] Job {job_id}: failed to release quota: {e}")


def _rollback_after_cancel(client, job_id, user_id, db_saved, job):
    """取消/停止后的收尾补偿。

    stopped 行归 stopped 所有：删行会让任务凭空消失，留迟到的 completed 又会指向
    已清理的产物；因此统一改写成「stopped + 字段清零」。其余按原补偿：删行 + 归还。
    """
    if (job or {}).get('status') == 'stopped':
        # 先归还、后发布终态（同 #29 口径）；归还幂等，重复调用不会多还
        _refund_quota(job_id)
        _persist_stopped_skill(job_id, job)
        return
    _rollback_user_skill(client, job_id, user_id, db_saved)


# ============================================================================
# 归属持久化（阶段 4 切片 1，见 docs/storage-consistency.md §4）
# 归属优先级固定为：DB user_skills.user_id > metadata.json.user_id > 无归属（legacy）
# ============================================================================

_KEY_SEGMENT_RE = re.compile(r'[A-Za-z0-9._+@-]{1,128}')


def _is_safe_key_segment(value) -> bool:
    """存储 key 段校验：只允许 `[A-Za-z0-9._+@-]{1,128}`，且不得是 `.` / `..`。

    user_id 会被拼进对象存储 key 与本地目录名：分隔符、`..`、内部空白、超长
    都会造成段数错位（归属解析落到他人目录）或路径逃逸，因此按白名单收紧。
    """
    if not isinstance(value, str):
        return False
    if not _KEY_SEGMENT_RE.fullmatch(value):
        return False
    if value in ('.', '..'):
        return False
    return True


def _owner_from_db_row(row):
    """从 user_skills 行解析归属；字段缺失或不合规返回 None（按 legacy 处理）。"""
    if not isinstance(row, dict):
        return None
    owner = row.get('user_id')
    return owner if _is_safe_key_segment(owner) else None


def _owner_from_metadata(metadata):
    """从 metadata.json 解析归属；字段缺失或不合规返回 None（按 legacy 处理）。"""
    if not isinstance(metadata, dict):
        return None
    owner = metadata.get('user_id')
    return owner if _is_safe_key_segment(owner) else None


def _mask_uid(value):
    """日志脱敏：user_id 形如 `user_+8613800138000_ab12cd34`，只保留首尾各 4 个字符。"""
    text = str(value) if value else ''
    if not text:
        return '-'
    if len(text) <= 8:
        return '****'
    return f"{text[:4]}****{text[-4:]}"


def _mask_storage_key(key):
    """存储 key 脱敏：保留 `skills|uploads/{user}/{job}/file` 布局，只把 user 段打码。

    与 `storage.port.mask_key` 同一实现，避免两处打码规则漂移。
    """
    return _mask_storage_key_port(key)


# ============================================================================
# 对象删除与失败清单（阶段 4 切片 3，见 docs/storage-consistency.md §5.2/§5.3）
# 顺序固定：先删对象 → 写失败清单 → 再删 DB 行 → 最后 job_store.delete。
# 对象删不干净时保留 DB 行，避免「DB 删了、对象还在」的孤儿无从追溯。
# ============================================================================

_STORAGE_FAILURES_FILE = 'storage_gc_failures.jsonl'


def _storage_failures_path():
    """失败清单路径：跟随 LOCAL_DATA_DIR（默认 data/，已在 .gitignore 中）。"""
    return Path(os.getenv('LOCAL_DATA_DIR') or 'data') / _STORAGE_FAILURES_FILE


def _mask_error_text(text, owner_id):
    """把任意文本里出现的完整 owner 替换为打码形态。

    `mask_key` 只按 `split('/')[1]` 定位 user 段，只有错误串恰好以
    `skills|uploads` 开头时才成立；`OSError` 自带的绝对路径（本地权限/IO 失败）
    与 `s3://bucket/...` 形态都会让 user 段落到别的下标而漏掉。
    调用点都拿得到 owner，直接做子串替换，不需要正则。
    """
    masked = str(text or '')
    owner = str(owner_id) if owner_id else ''
    if owner and owner in masked:
        masked = masked.replace(owner, _mask_uid(owner))
    return masked


def _record_storage_failure(op, target, job_id, error, backend='', owner_id=None):
    """向失败清单追加一行 JSON；返回脱敏后的错误文本，供日志复用。

    写不进去只记日志，不影响接口返回。`error` 里可能带完整绝对路径或
    `s3://bucket/...`（含 user_id），入库前必须按 owner 做替换。
    """
    error_text = _mask_error_text(error, owner_id)[:300]
    entry = {
        'ts': datetime.now().isoformat(timespec='seconds'),
        'backend': backend or '-',
        'op': op,
        'target': _mask_storage_key(target),
        'job_id': job_id,
        'error': error_text,
    }
    try:
        path = _storage_failures_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, 'a', encoding='utf-8') as f:
            f.write(json.dumps(entry, ensure_ascii=False) + '\n')
    except Exception as e:
        safe_log(f"[Storage] failure_list_unwritable job={job_id} error={type(e).__name__}")
    return error_text


def _delete_job_objects(job_id, owner_id, keys):
    """删除任务的全部对象：key 并集 + skills/uploads 前缀；返回 (deleted, failed)。

    - 前缀仅在 owner 与 job 都通过 key 段校验时删除；否则记 `prefix_unresolved`
      并退化为只按键删除，不猜 owner（§5.2）；
    - 单条失败不中断，聚合写入失败清单；重试已实现，走离线入口
      `scripts/storage_gc.py --retry-failures`（见 docs/storage-consistency.md §5.4），
      删除链路内不自动重试。
    """
    storage = get_storage()
    deleted = 0
    failed = 0
    targets = [key for key in dict.fromkeys(keys or []) if key]

    if targets:
        try:
            report = storage.delete(targets)
        except Exception as e:
            failed += len(targets)
            _record_storage_failure(
                'delete', f'keys={len(targets)}', job_id, e, storage.backend, owner_id
            )
            safe_log(
                f"[Storage][delete] backend={storage.backend} job={job_id} "
                f"op=delete failed={type(e).__name__}"
            )
        else:
            deleted += report.deleted
            for target, error in report.failed:
                failed += 1
                error_text = _record_storage_failure(
                    'delete', target, job_id, error, storage.backend, owner_id
                )
                safe_log(
                    f"[Storage][delete] backend={storage.backend} op=delete "
                    f"key={_mask_storage_key(target)} job={job_id} failed={error_text}"
                )

    try:
        prefixes = job_prefixes(owner_id, job_id)
    except InvalidStorageKey:
        prefixes = ()
        safe_log(
            f"[Storage][delete] job={job_id} prefix_unresolved owner={_mask_uid(owner_id)}"
        )

    for prefix in prefixes:
        try:
            report = storage.delete_prefix(prefix)
        except Exception as e:
            failed += 1
            _record_storage_failure('prefix', prefix, job_id, e, storage.backend, owner_id)
            safe_log(
                f"[Storage][delete] backend={storage.backend} op=prefix "
                f"prefix={_mask_storage_key(prefix)} job={job_id} failed={type(e).__name__}"
            )
            continue
        deleted += report.deleted
        for target, error in report.failed:
            failed += 1
            error_text = _record_storage_failure(
                'prefix', target or prefix, job_id, error, storage.backend, owner_id
            )
            safe_log(
                f"[Storage][delete] backend={storage.backend} op=prefix "
                f"prefix={_mask_storage_key(target or prefix)} job={job_id} failed={error_text}"
            )

    safe_log(f"[Storage][delete] job={job_id} deleted={deleted} failed={failed}")
    return deleted, failed



def _fetch_skill_row(job_id, breaker=None):
    """按 job_id 读取 user_skills 行的归属字段与状态；DB 不可用或无行时返回 None。

    `status` 是恢复口径的一部分：stopped 行不能被任何恢复路径改写成 completed。
    查询失败会置 `breaker['error']`，调用方据此 fail-closed，不按 completed 落地。

    `breaker` 是本次恢复过程共享的熔断标记：首次查询失败即置位，后续目录
    直接跳过查询，避免一次 DB 故障把启动耗时放大成 N 倍。
    """
    if breaker is not None and breaker.get('disabled'):
        return None
    try:
        client = get_supabase_client(use_service_role=True)
        response = client.table('user_skills').select(
            'user_id, pdf_name, status'
        ).eq('job_id', job_id).order('id', desc=True).execute()
        rows = response.data or []
        # 不依赖 job_id 唯一约束（线上未验证）：多行时 stopped 优先，否则取最新
        stopped = [row for row in rows if row.get('status') == 'stopped']
        return (stopped or rows or [None])[0]
    except Exception as e:
        if breaker is not None:
            breaker['disabled'] = True
            breaker['error'] = True
            safe_log(f"[Ownership] db_lookup_disabled job={job_id}: {e}")
        else:
            safe_log(f"[Ownership] db_lookup_failed job={job_id}: {e}")
    return None


_DB_DOWN_UNTIL, _DB_DOWN_COOLDOWN = [0.0], 5.0  # DB 探测失败后的冷却窗口（秒）


def _restore_db_row(job_id, db_rows, breaker):
    """磁盘恢复取 DB 行：优先复用 DB 恢复阶段的 {job_id: row} 映射，未命中才查库。"""
    if db_rows is not None:
        return db_rows.get(job_id)
    return _fetch_skill_row(job_id, breaker)


# 区分「未查询」与「查询后确认无行」，避免恢复时重复打 DB
_DB_ROW_UNRESOLVED = object()


def _resolve_restore_owner(job_id, metadata, db_row=_DB_ROW_UNRESOLVED):
    """恢复路径统一解析归属：DB 行 > metadata > None（legacy，不猜测、不回填）。"""
    row = _fetch_skill_row(job_id) if db_row is _DB_ROW_UNRESOLVED else db_row
    return _owner_from_db_row(row) or _owner_from_metadata(metadata)


def _restore_filename(job_id, metadata, db_row=None):
    """恢复任务的文件名：DB pdf_name > metadata.source 去临时前缀 > unknown.pdf。"""
    pdf_name = (db_row or {}).get('pdf_name')
    if pdf_name:
        return pdf_name
    source = (metadata or {}).get('source') or ''
    name = Path(source).name if source else ''
    # 上传时的热文件名为 {job_id}_{original}，恢复后不应把临时路径带进展示名
    prefix = f"{job_id}_"
    if name.startswith(prefix):
        name = name[len(prefix):]
    return name or 'unknown.pdf'


def _write_ownership_metadata(output_dir, job_id, user_id):
    """把归属写进热目录 metadata.json（供恢复使用）。

    刻意在打包之后调用：ZIP 内的 metadata 保持原样，user_id 内含手机号形态的
    用户标识不会随可转发的 ZIP 外带；热目录与对象存储中的 metadata 才写归属。
    失败只记日志，任务继续（DB 仍是权威）。
    """
    if not _is_safe_key_segment(user_id):
        safe_log(f"[Ownership] metadata_patch_skipped job={job_id} reason=unsafe_user_id")
        return False
    metadata_file = Path(output_dir) / 'metadata.json'
    tmp_file = metadata_file.with_name(metadata_file.name + '.tmp')
    try:
        with open(metadata_file, 'r', encoding='utf-8') as f:
            metadata = json.load(f)
        if not isinstance(metadata, dict):
            raise ValueError("metadata is not a JSON object")
        metadata['job_id'] = job_id
        metadata['user_id'] = user_id
        # 先写临时文件再原子替换：进程中途退出不会留下被上传的截断 metadata
        with open(tmp_file, 'w', encoding='utf-8') as f:
            json.dump(metadata, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_file, metadata_file)
        return True
    except Exception as e:
        safe_log(f"[Ownership] metadata_patch_failed job={job_id}: {e}")
        try:
            if tmp_file.exists():
                tmp_file.unlink()
        except OSError:
            pass
        return False


def restore_jobs_from_disk(db_rows=None):
    """
    Restore job statuses from output directory on startup.
    This prevents job status loss when server restarts.

    Args:
        db_rows: 启动时 DB 恢复阶段取到的 {job_id: {'user_id', 'pdf_name'}} 瘦映射。
            命中即不再查库；为 None（独立调用，如测试）时按需查库，且首次失败后
            本次恢复熔断，不把 DB 故障放大成 N 次超时。
    """
    safe_log("\n" + "="*70)
    safe_log(" Restoring job statuses from disk...")
    safe_log("="*70)

    restored_count = 0
    db_breaker = {}

    try:
        # Scan output directory for completed jobs
        for job_dir in OUTPUT_FOLDER.iterdir():
            if not job_dir.is_dir():
                continue

            job_id = job_dir.name

            # Check if metadata.json exists (indicates completed job)
            metadata_file = job_dir / 'metadata.json'
            if metadata_file.exists():
                try:
                    with open(metadata_file, 'r', encoding='utf-8') as f:
                        metadata = json.load(f)

                    if job_store.contains(job_id):
                        continue

                    # 归属与文件名一并定：DB 行缺失时回退 metadata，两者都没有即 legacy
                    db_row = _restore_db_row(job_id, db_rows, db_breaker)
                    owner_id = _resolve_restore_owner(job_id, metadata, db_row)
                    fields = {
                        'status': 'completed',
                        'filename': _restore_filename(job_id, metadata, db_row),
                        'uploaded_at': metadata.get('generated_at', ''),
                        'progress': 100,
                        'current_step': '处理完成',
                        'output_file': str(job_dir / 'skills_output.zip'),
                        'download_url': f'/download/{job_id}',
                        'total_skills': metadata.get('total_skills', 0),
                        'user_id': owner_id,
                    }
                    if not owner_id:
                        # 仅内存标记，不入库；无归属任务不对任何用户列出
                        fields['owner_state'] = 'unknown'

                    if (db_row or {}).get('status') == 'stopped':
                        # 停止落在收尾窗口：不得复活成可下载的 completed（口径同 /api/status）
                        fields.update(status='stopped', progress=0,
                                      current_step='已手动停止', total_skills=0)
                        fields.pop('output_file', None)
                        fields.pop('download_url', None)

                    # create 返回 False 表示任务已存在或已被删除（墓碑），不得复活
                    if not job_store.create(job_id, fields):
                        safe_log(f"  ✗ Skip restore for deleted/existing job: {job_id}")
                        continue

                    if not owner_id:
                        safe_log(f"[Restore] owner=unknown job={job_id} source=disk")

                    restored_count += 1
                    safe_log(f"  ✓ Restored job: {job_id} ({metadata.get('total_skills', 0)} skills)")

                except Exception as e:
                    safe_log(f"  ✗ Failed to restore job {job_id}: {e}")

    except Exception as e:
        safe_log(f"  ✗ Error restoring jobs: {e}")

    safe_log(f"\n  Restored {restored_count} completed job(s)")
    safe_log("="*70 + "\n")

def restore_jobs_from_database():
    """
    Restore job statuses from Supabase database + S3.
    This complements restore_jobs_from_disk() and works even when
    /tmp has been cleaned up, as long as S3 keys exist in the database.

    Returns:
        {job_id: {'user_id', 'pdf_name'}} 瘦映射：只带磁盘恢复需要的两个字段，
        避免把 select('*') 的整行（含 skills_data）长期挂在模块级变量上；
        DB 阶段失败返回 None，调用方据此跳过磁盘恢复（fail-closed）。
    """
    safe_log("\n" + "="*70)
    safe_log(" Restoring job statuses from database...")
    safe_log("="*70)

    restored_count = 0
    db_rows = {}

    try:
        client = get_supabase_client(use_service_role=True)
        # 同时取 completed/stopped：磁盘恢复要按 status 决定终态（stopped 不得复活）
        records = []
        for status in ('completed', 'stopped'):
            found = client.table('user_skills').select('*').eq('status', status).execute()
            records.extend(found.data or [])

        for record in records:
            job_id = record.get('job_id')
            if not job_id:
                continue

            # 瘦映射多带一个 status：磁盘恢复据此判定 stopped（见 _restore_db_row）
            db_rows[job_id] = {
                'user_id': record.get('user_id'),
                'pdf_name': record.get('pdf_name'),
                'status': record.get('status'),
            }

            # DB 阶段只对 completed 建 job；stopped 只进映射，交给磁盘恢复按 stopped 落
            if job_store.contains(job_id) or record.get('status') != 'completed':
                continue

            # DB 行是归属权威；user_id 为空串或缺失一律按 legacy 处理，不猜测不回填
            owner_id = _resolve_restore_owner(job_id, None, record)
            fields = {
                'status': 'completed',
                'filename': _restore_filename(job_id, None, record),
                'uploaded_at': record.get('created_at', ''),
                'progress': 100,
                'current_step': '处理完成',
                'output_file': str(OUTPUT_FOLDER / job_id / 'skills_output.zip'),
                'download_url': f'/download/{job_id}',
                'total_skills': record.get('skills_count', 0),
                'user_id': owner_id,
                'zip_storage_key': record.get('zip_storage_key'),
                'metadata_storage_key': record.get('metadata_storage_key'),
            }
            if not owner_id:
                fields['owner_state'] = 'unknown'

            if not job_store.create(job_id, fields):
                safe_log(f"  ✗ Skip DB restore for deleted/existing job: {job_id}")
                continue

            if not owner_id:
                safe_log(f"[Restore] owner=unknown job={job_id} source=db")

            restored_count += 1
            safe_log(f"  ✓ Restored job from DB: {job_id} ({record.get('skills_count', 0)} skills)")

    except Exception as e:
        safe_log(f"  ✗ Error restoring jobs from database: {e}")
        return None

    safe_log(f"\n  Restored {restored_count} job(s) from database")
    safe_log("="*70 + "\n")
    return db_rows

def _restore_on_startup(db_rows):
    """启动期恢复编排：DB 阶段失败（返回 None）时跳过磁盘恢复。

    DB 不可用就判定不了 stopped，磁盘恢复只能按 completed 落库，会把上一进程里
    已停止的任务复活成可下载的任务，因此必须 fail-closed。返回是否执行了磁盘恢复。
    """
    if db_rows is None:
        # DB 阶段失败：判定不了 stopped，跳过磁盘恢复（不能按 completed 复活）
        safe_log("[Restore] DB unavailable at startup: skip disk restore")
        return False
    restore_jobs_from_disk(db_rows)
    return True


# Restore jobs on startup: DB 记录更全（含归属与对象 key），先 DB 后磁盘；
# 磁盘恢复复用 DB 阶段的行映射，只补 DB 里没有的 job（create 对已存在 id 返回 False）。
_db_rows_on_startup = restore_jobs_from_database()
try:
    _restore_on_startup(_db_rows_on_startup)
finally:
    # 用完即释放，不让启动期映射常驻内存
    del _db_rows_on_startup

# 预占归还必须晚于任务恢复：台账残留只可能属于上一进程的在途任务（成功任务在终态
# 已删除条目），所以可无条件归还，否则每次重启都会让在途任务各白掉 1 次配额。
restore_quota_reservations()

def allowed_file(filename):
    """Check if file has allowed extension"""
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS

def extract_text_from_pdf(pdf_path):
    """
    Extract text from PDF using pdfplumber
    Returns structured content with chapters
    """
    structured_content = []
    current_chapter = None
    
    try:
        with pdfplumber.open(pdf_path) as pdf:
            total_pages = len(pdf.pages)
            
            for page_num, page in enumerate(pdf.pages, 1):
                text = page.extract_text()
                if text:
                    # Try to detect chapter headings (simple heuristic)
                    lines = text.split('\n')
                    for line in lines:
                        line = line.strip()
                        if line and (
                            re.match(r'^(Chapter|第|CHAPTER).*\d+', line) or
                            re.match(r'^\d+\.\s+', line) or
                            (len(line) < 100 and line[0].isupper() and line[-1].isdigit())
                        ):
                            # This might be a chapter heading
                            if current_chapter:
                                structured_content.append(current_chapter)
                            current_chapter = {
                                'title': line,
                                'content': [],
                                'page': page_num
                            }
                        elif current_chapter:
                            current_chapter['content'].append(line)
                        else:
                            # Content before first chapter
                            if not structured_content:
                                structured_content.append({
                                    'title': 'Introduction',
                                    'content': [],
                                    'page': 1
                                })
                            structured_content[0]['content'].append(line)
            
            # Add the last chapter if exists
            if current_chapter:
                structured_content.append(current_chapter)
                    
    except Exception as e:
        safe_log(f"Error extracting text from PDF: {e}")
        return [], 0
    
    return structured_content, 30

def _empty_skills_failure(results):
    """0 技能失败的原因分类：返回 (reason, user_message)。

    优先采用 extract 阶段给出的可解释归因（扫描件 / 乱码 / 章节结构不可识别）；
    reason 不在白名单（老结果、解析异常）时，退回只按章节数分类的保守口径，
    避免把未知原因猜错。
    """
    extract_stage = (results.get('stages') or {}).get('extract') or {}
    reason = extract_stage.get('reason')
    if reason in EMPTY_SKILLS_MESSAGES:
        return reason, EMPTY_SKILLS_MESSAGES[reason]
    chapters = extract_stage.get('chapters') or 0
    fallback = (
        EMPTY_SKILLS_REASON_NO_CONTENT if chapters <= 0 else EMPTY_SKILLS_REASON_NO_SKILLS
    )
    return fallback, EMPTY_SKILLS_MESSAGES[fallback]


def _persist_failed_skill(job_id, reason, message):
    """把 failed 终态写进 user_skills，重启后仍可见、仍不可下载。

    此前 failed 只存在于内存：进程一没，`/api/user/skills` 就再也列不出来；若磁盘
    上还残留 metadata.json，恢复路径甚至会把它当成 completed 复活（最坏情况产物
    可下载、配额却没扣）。这里落一行 status='failed'，与 completed/stopped 同表。

    - 不新增列：Supabase 侧没有迁移脚本，`local_db.py` 的 create_all 也不会给已存在
      的表加列，因此 failure_reason / failure_message 落在 skills_data JSON 里；
    - 只有能解析出安全 owner 时才落库；legacy（无 user_id）不猜归属；
    - 存储 key 刻意保留：异常可能发生在上传之后，key 是后续 /delete 清理孤儿的唯一
      线索；下载门只认 status='completed'，failed 行签不出地址；
    - 写库失败不阻断失败收尾（内存状态仍是权威），只记日志。
    """
    job = job_store.get(job_id) or {}
    user_id = job.get('user_id')
    if not _is_safe_key_segment(user_id):
        safe_log(f"[Fail] skip persist failed job={job_id} reason=unsafe_owner")
        return False
    pdf_name = (
        job.get('original_filename')
        or os.path.basename(job.get('filename') or '')
        or 'unknown.pdf'
    )
    fields = {
        'status': 'failed',
        'skills_count': 0,
        'skills_data': {
            'failure_reason': reason,
            'failure_message': message,
        },
    }
    try:
        client = get_supabase_client(use_service_role=True)
        existing = client.table('user_skills').select('job_id').eq('job_id', job_id).execute()
        if existing.data:
            # 极端竞态下工作线程可能已写入 completed 行：状态改回 failed，
            # 让 DB 与内存一致；产物随之不可下载。
            client.table('user_skills').update(fields).eq('job_id', job_id).execute()
        else:
            record = dict(fields)
            record.update({
                'user_id': user_id,
                'job_id': job_id,
                'pdf_name': pdf_name,
            })
            client.table('user_skills').insert(record).execute()
        safe_log(
            f"[Fail] Persisted failed job={job_id} reason={reason} "
            f"owner={_mask_uid(user_id)}"
        )
        return True
    except Exception as e:
        safe_log(f"[Fail] Failed to persist failed job={job_id}: {type(e).__name__}")
        return False


def _fail_job_on_empty_skills(job_id, results, output_dir):
    """0 技能：归还预占后置 failed，不打包、不上传，落一行 failed 供列表可见。

    归还必须早于终态发布：`/api/status` 一旦可见 failed，余额就得已经回到用户
    账上，否则「任务已失败、配额还没还」的毫秒级窗口会被立刻读到（CI 偶发
    remaining_tasks=9）。先归还再发布没有反向风险——归还幂等，停止/删除抢先
    时它们归还的是同一笔预占，pop 只会成功一次。

    停止/删除已抢先时终态已冻结，set_status 返回 False：状态与配额都已由那条
    路径处理，这里直接退出，不新造一套互斥逻辑，也不落库（否则会复活已被删除
    任务的行）。
    """
    reason, message = _empty_skills_failure(results)
    _refund_quota(job_id)

    if not job_store.set_status(
        job_id,
        'failed',
        current_step='未生成任何技能',
        failure_message=message,
        failure_reason=reason,
    ):
        safe_log(f"[Process] Job {job_id}: empty result but job already terminal, skip")
        return False

    # 终态已发布才落库：failed 行要和内存里的 reason / message 一致。
    _persist_failed_skill(job_id, reason, message)

    # 此时还没 save_results / 打包 / 上传，目录里最多是空壳，直接清掉，
    # 避免残留目录被 /api/status 的孤儿恢复路径当成可恢复任务。
    import shutil
    try:
        if Path(output_dir).exists():
            shutil.rmtree(output_dir)
    except Exception as cleanup_error:
        safe_log(f"[Cleanup] Job {job_id}: failed to remove empty output dir: {cleanup_error}")

    safe_log(f"[Process] Job {job_id} failed: reason={reason}, skills=0")
    return True


def process_pdf(job_id, pdf_path, language, user_id):
    """
    Process PDF and generate Skills using Standard Pipeline

    Pipeline stages:
    1. Extract text from PDF
    2. Analyze semantic density
    3. Fuse knowledge (group similar chapters)
    4. Generate standard Skills (YAML frontmatter + Markdown)
    5. Create standard file structure (skill-name/SKILL.md)
    
    Args:
        job_id: Unique job identifier
        pdf_path: Path to PDF file
        language: Output language
        user_id: User ID (from Supabase Auth), also the job ownership marker
    """

    # Define progress callback function
    def update_progress(progress, step):
        """Update job progress through the job store."""
        # Cancelled/stopped/deleted: signal the pipeline to stop
        if job_store.is_cancelled(job_id) or not job_store.update(
            job_id, progress=progress, current_step=step
        ):
            safe_log(f"[Process] Job {job_id} stop requested at {progress}%")
            return False  # Signal to stop

        safe_log(f"[Process] Job {job_id}: {step} (progress: {progress}%)")
        return True  # Continue processing

    try:
        output_dir = OUTPUT_FOLDER / job_id

        # Create output directory (fail if already exists to prevent overwrite)
        if output_dir.exists():
            safe_log(f"[Process] Output directory {output_dir} already exists, cleaning up...")
            import shutil
            shutil.rmtree(output_dir)
            output_dir.mkdir(exist_ok=True)
        else:
            output_dir.mkdir(exist_ok=True)

        # Initialize pipeline with progress callback
        if not job_store.set_status(
            job_id, 'processing', current_step='正在初始化处理流程...', progress=5
        ):
            safe_log(f"[Process] Job {job_id} no longer active, aborting")
            return
        safe_log(f"[Process] Job {job_id}: Starting pipeline (progress: 5%)")

        # Check if should stop before starting
        if job_store.is_cancelled(job_id):
            job_store.set_status(job_id, 'stopped', current_step='已手动停止')
            safe_log(f"[Process] Job {job_id} stopped before starting")
            return

        # Create pipeline instance with progress callback
        # Use original filename (without extension) as book title
        job = job_store.get(job_id) or {}
        original_filename = job.get('original_filename') or job.get('filename', 'unknown')
        book_title = Path(original_filename).stem
        pipeline = PDF2SkillsPipeline(
            pdf_path,
            output_dir,
            language,
            progress_callback=update_progress,
            book_title=book_title
        )

        # Update progress
        if not update_progress(10, "正在解析 PDF 文本..."):
            return
        safe_log(f"[Process] Job {job_id}: Extracting PDF (progress: 10%)")

        # Run the pipeline (this will do all the work and update progress via callback)
        results = pipeline.run()

        # Check if should stop after pipeline run
        if job_store.is_cancelled(job_id):
            job_store.set_status(job_id, 'stopped', current_step='已手动停止')
            safe_log(f"[Process] Job {job_id} stopped after pipeline run")
            return

        # 判定点：流水线已出结果，落库/打包/上传之前。0 技能一律判失败，
        # 不产出空 zip、不上传对象存储、不写 user_skills，失败走统一退费。
        total_skills = len(results.get('skills') or [])
        safe_log(f"[Process] Pipeline returned {total_skills} skills")
        if total_skills == 0:
            _fail_job_on_empty_skills(job_id, results, output_dir)
            return

        # Update progress
        if not job_store.update(
            job_id, current_step='正在保存生成的技能包...', progress=90
        ):
            safe_log(f"[Process] Job {job_id} no longer active, skipping save")
            return
        safe_log(f"[Process] Job {job_id}: Saving skills (progress: 90%)")

        pipeline.save_results(results)

        # Create ZIP file
        if not job_store.update(
            job_id, current_step='正在打包下载文件...', progress=95
        ):
            safe_log(f"[Process] Job {job_id} no longer active, skipping zip")
            return
        safe_log(f"[Process] Job {job_id}: Creating ZIP (progress: 95%)")

        zip_path = output_dir / 'skills_output.zip'
        create_zip(output_dir, zip_path, exclude=['skills_output.zip'])

        # 归属必须晚于打包、早于上传：ZIP 内不带 user_id，热目录与对象存储的
        # metadata.json 都带上，供重启后的三条恢复路径解析归属（切片 1）。
        _write_ownership_metadata(output_dir, job_id, user_id)

        # 持久化阶段继续保持 processing：completed 放到所有收尾动作之后，
        # 避免“状态已完成但线程还在写 S3 / DB”的删除竞态（评审 B1）。
        if not job_store.update(
            job_id, current_step='正在上传到云端存储...', progress=98
        ):
            safe_log(f"[Process] Job {job_id} no longer active, skipping upload")
            return

        # Upload outputs to S3 for persistent storage
        s3_keys = {}
        try:
            s3_keys = upload_job_outputs(user_id, job_id, output_dir)
            safe_log(f"[S3] Job {job_id}: uploaded {len(s3_keys)} files to S3")
        except Exception as s3_error:
            safe_log(f"[S3] Job {job_id}: upload failed (non-fatal): {s3_error}")
            # S3 upload failure is non-fatal, local files still exist

        # 上传耗时可能超过删除等待窗口；完成后必须再次确认任务仍未被删除
        if job_store.is_cancelled(job_id):
            safe_log(f"[Process] Job {job_id} cancelled during upload, discarding outputs")
            if s3_keys:
                delete_job_files(list(s3_keys.values()))
            return

        # Save skill to user account in database
        client = None
        db_saved = False

        def rollback_persistence():
            """删除/停止与收尾竞争时，补偿已写入的 DB 行、配额与对象。"""
            _rollback_after_cancel(
                client, job_id, user_id, db_saved, job_store.get(job_id) or {}
            )
            if s3_keys:
                try:
                    delete_job_files(list(s3_keys.values()))
                except Exception as cleanup_error:
                    safe_log(f"[Cleanup] Job {job_id}: failed to delete S3 outputs: {cleanup_error}")
            # 原始上传对象不在 s3_keys 里，且可能只上传了一半：按 skills/uploads
            # 两个前缀清理，避免停止/失败任务的对象长期残留（补 S5）。
            try:
                for prefix in job_prefixes(user_id, job_id):
                    get_storage().delete_prefix(prefix)
            except Exception as cleanup_error:
                safe_log(
                    f"[Cleanup] Job {job_id}: failed to delete storage prefixes: "
                    f"{type(cleanup_error).__name__}"
                )

        try:
            client = get_supabase_client(use_service_role=True)

            # Read metadata file
            metadata_file = output_dir / 'metadata.json'
            skills_data = None
            if metadata_file.exists():
                with open(metadata_file, 'r', encoding='utf-8') as f:
                    skills_data = json.load(f)
            
            # Create user skill record with S3 keys
            job = job_store.get(job_id) or {}
            skill_record = {
                'user_id': user_id,
                'job_id': job_id,
                'pdf_name': job.get('original_filename') or job.get('filename', 'unknown'),
                'skills_count': total_skills,
                'skills_data': skills_data,
                'status': 'completed',
                'zip_storage_key': s3_keys.get('zip_key'),
                'metadata_storage_key': s3_keys.get('metadata_key'),
                'original_file_storage_key': job.get('original_s3_key'),
            }
            
            client.table('user_skills').insert(skill_record).execute()
            db_saved = True
            safe_log(f"[Database] Skill saved to user account: {user_id}")

            # insert 可能发生在删除清理之后；再校验一次并回滚
            if job_store.is_cancelled(job_id):
                safe_log(f"[Process] Job {job_id} deleted during save, rolling back")
                rollback_persistence()
                return

        except Exception as db_error:
            safe_log(f"[Database] Error saving skill to user account: {db_error}")
            # Don't fail the job if database save fails

        # 最终校验后才进入终态；删除/停止已抢先时补偿本次持久化写入
        if job_store.is_cancelled(job_id):
            safe_log(f"[Process] Job {job_id} stopped/deleted before completion")
            rollback_persistence()
            return

        if not job_store.set_status(
            job_id,
            'completed',
            progress=100,
            current_step='处理完成',
            output_file=str(zip_path),
            download_url=f'/download/{job_id}',
            total_skills=total_skills,
        ):
            safe_log(f"[Process] Job {job_id} was stopped/deleted before completion")
            rollback_persistence()
            return

        # 终态已确定才把预占转成已使用：失败/停止/删除都已在上面归还，
        # 不会出现「扣了钱又没有结果」的窗口（审计 R7）。
        if _commit_quota(job_id):
            safe_log(f"[Database] User tasks updated: {user_id}")
        else:
            # 可能已抢先归还或重试耗尽已回填台账；不在此额外归还，避免重复归还
            safe_log(
                f"[Quota] WARNING Job {job_id}: quota commit not completed "
                "(already refunded or restored to ledger for restart refund)"
            )

        safe_log(f"[Process] Job {job_id} completed: {total_skills} skills generated")

    except Exception as e:
        import traceback
        import shutil
        # 完整 traceback 只进服务端日志，对外仅保留通用错误摘要
        error_detail = f"{str(e)}\n\nTraceback:\n{traceback.format_exc()}"
        # 失败不计费：归还上传时预占的配额。归还必须早于终态发布，理由同
        # `_fail_job_on_empty_skills`：failed 一旦可见，余额就该已经还回去了。
        _refund_quota(job_id)
        failed_published = job_store.set_status(
            job_id,
            'failed',
            error=PUBLIC_ERROR_MESSAGE,
            current_step='处理出错',
            failure_reason=FAILURE_REASON_PROCESSING_ERROR,
        )
        # 终态发布成功才落库：停止/删除抢先时终态已冻结，落库会把那一行复活。
        if failed_published:
            _persist_failed_skill(
                job_id, FAILURE_REASON_PROCESSING_ERROR, PUBLIC_ERROR_MESSAGE
            )
        safe_log(f"Error in process_pdf: {error_detail}")

        # Clean up partial output files to save disk space
        try:
            output_dir = OUTPUT_FOLDER / job_id
            if output_dir.exists():
                # Don't delete the whole directory - just clean up partial outputs
                # Keep the directory structure for debugging, but remove large files
                for item in output_dir.iterdir():
                    if item.is_file() and item.name != 'metadata.json':
                        item.unlink()
                        safe_log(f"[Cleanup] Removed partial file: {item.name}")
                # Also clean up chapters directory if it exists
                chapters_dir = output_dir / "chapters"
                if chapters_dir.exists():
                    shutil.rmtree(chapters_dir)
                    safe_log(f"[Cleanup] Removed partial chapters directory")
        except Exception as cleanup_error:
            safe_log(f"[Cleanup] Warning: failed to clean up temp files: {cleanup_error}")

def create_zip(source_dir, zip_path, exclude=None):
    """Create a ZIP file from directory"""
    if exclude is None:
        exclude = []

    exclude_set = set(exclude)
    files_to_zip = []

    for root, dirs, files in os.walk(source_dir):
        # Filter out excluded files
        files = [f for f in files if f not in exclude_set]

        for file in files:
            file_path = Path(root) / file
            files_to_zip.append(file_path)

    with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as zipf:
        for file_path in files_to_zip:
            arcname = file_path.relative_to(source_dir)
            zipf.write(file_path, arcname)

@app.route('/')
def index():
    """Serve the main HTML page"""
    html_path = Path(__file__).parent / 'templates' / 'index.html'
    return send_file(html_path)

@app.route('/api/upload', methods=['POST'])
def upload_pdf():
    """Handle PDF upload with user authentication"""
    try:
        # Check if user is authenticated
        token = request.headers.get('Authorization', '').replace('Bearer ', '')
        if not token:
            return jsonify({'error': 'Authentication required'}), 401
        
        # Get user info
        user_info = get_user_from_token(token)
        if not user_info:
            return jsonify({'error': 'Invalid token'}), 401
        
        user_id = user_info['id']

        # Check if file is in request
        if 'file' not in request.files:
            return jsonify({'error': 'No file provided'}), 400

        file = request.files['file']

        if file.filename == '':
            return jsonify({'error': 'No file selected'}), 400

        # EPUB 当前无法解析：在落盘/建 job/建线程之前直接拒绝，避免产出空包
        ext = file.filename.rsplit('.', 1)[-1].lower() if '.' in file.filename else ''
        if ext == 'epub':
            return jsonify({
                'error': 'EPUB files are not supported yet. Only PDF files are allowed.'
            }), 400

        if not allowed_file(file.filename):
            return jsonify({'error': 'Only PDF files are allowed'}), 400

        # Generate unique job ID
        job_id = str(uuid.uuid4())

        # 预占配额：这里才是放行判断，由存储层条件更新原子完成。
        # token 里带的余额可能来自 active_tokens 缓存，不参与判断，否则并发会超发。
        try:
            reserved, shown_remaining = _reserve_quota(job_id, user_info)
        except QuotaContentionError:
            # 争抢过密，余额未必为 0：回 503 让客户端重试，不能谎报「配额用完」
            safe_log(f"[Quota] Job {job_id}: reservation contention, ask client to retry")
            return jsonify({'error': 'Quota is busy. Please retry in a moment.'}), 503
        if not reserved:
            return jsonify({
                'error': 'You have used all your free tasks. Please contact support for more.',
                'remaining_tasks': 0
            }), 403

        try:
            # Save file
            filename = secure_filename(file.filename)
            file_path = UPLOAD_FOLDER / f"{job_id}_{filename}"
            file.save(str(file_path))

            # Upload original file to S3 in background (non-blocking)
            original_s3_key = None
            try:
                original_s3_key = upload_original_file(user_id, job_id, file_path)
                if original_s3_key:
                    safe_log(f"[Upload] Original file backed up to S3: {original_s3_key}")
            except Exception as s3_err:
                safe_log(f"[Upload] S3 backup of original file failed (non-fatal): {s3_err}")

            # Get language preference
            language = request.form.get('language', 'en')

            # Create job entry with user info
            if not job_store.create(job_id, {
                'status': 'queued',
                'filename': filename,
                'original_filename': file.filename,
                'uploaded_at': datetime.now().isoformat(),
                'progress': 0,
                'current_step': 'Waiting to start...',
                'language': language,
                'should_stop': False,  # Flag to stop processing
                'user_id': user_id,  # Store user ID (ownership marker)
                'original_s3_key': original_s3_key  # S3 key for original file
            }):
                safe_log(f"[Upload] Failed to create job entry: {job_id}")
                _refund_quota(job_id)
                # 建任务失败：已上传的原件与热文件都要清掉，否则对象与 /tmp 双孤儿（补 S3）
                try:
                    if original_s3_key:
                        delete_job_files([original_s3_key])
                    _skills_prefix, uploads_prefix = job_prefixes(user_id, job_id)
                    get_storage().delete_prefix(uploads_prefix)
                except Exception as cleanup_error:
                    safe_log(
                        f"[Upload] Cleanup after create failure failed: "
                        f"{type(cleanup_error).__name__}"
                    )
                try:
                    file_path.unlink(missing_ok=True)
                except OSError:
                    pass
                return jsonify({'error': 'Failed to create job'}), 500

            # Start processing in background thread
            thread = threading.Thread(target=process_pdf, args=(job_id, file_path, language, user_id))
            thread.daemon = True
            thread.start()
            job_store.register_thread(job_id, thread)
        except Exception:
            # 任务没建起来：预占的配额必须归还，否则用户白掉 1 次
            _refund_quota(job_id)
            raise

        return jsonify({
            'job_id': job_id,
            'status': 'queued',
            'message': 'File uploaded successfully. Processing started.',
            'remaining_tasks': shown_remaining  # 预占后的余额，失败/停止会归还
        })

    except Exception as e:
        return jsonify({'error': str(e)}), 500

@app.route('/api/status/<job_id>')
def get_status(job_id):
    """Get job status. Robust to server restarts."""
    denied = _authorize_job_status(job_id)
    if denied:
        return denied

    job = job_store.get(job_id)
    if job is None:
        safe_log(f"[Status] Job not found: {job_id}")
        safe_log(f"[Status] Current jobs: {list(job_store.list_jobs().keys())}")

        # Check if this is an orphaned job (output directory exists but job not in memory)
        output_dir = OUTPUT_FOLDER / job_id
        if output_dir.exists():
            # Check if job completed successfully (has metadata.json)
            metadata_file = output_dir / 'metadata.json'
            if metadata_file.exists():
                safe_log(f"[Status] Found orphaned completed job, restoring status")
                try:
                    with open(metadata_file, 'r', encoding='utf-8') as f:
                        metadata = json.load(f)

                    # 必须读一次 DB 行：磁盘残留看起来是「完成」，DB 行才是权威
                    # （停止发生在 metadata 已写、ZIP 未收尾时两者会矛盾）。
                    if time.monotonic() < _DB_DOWN_UNTIL[0]:
                        return jsonify({'error': 'Storage unavailable'}), 503
                    db_probe = {}
                    db_row = _fetch_skill_row(job_id, db_probe)
                    if db_probe.get('error'):
                        # fail-closed：DB 不可用判定不了 stopped，不能按 completed 落地
                        #（一旦 create 进内存，同一进程内不再纠正）
                        _DB_DOWN_UNTIL[0] = time.monotonic() + _DB_DOWN_COOLDOWN
                        safe_log(f"[Status] db_unavailable fail_closed job={job_id}")
                        return jsonify({'error': 'Storage unavailable'}), 503
                    owner_id = _owner_from_db_row(db_row) or _owner_from_metadata(metadata)
                    stopped_row = (db_row or {}).get('status') == 'stopped'
                    fields = {
                        'filename': _restore_filename(job_id, metadata, db_row),
                        'uploaded_at': metadata.get('generated_at', ''),
                        'user_id': owner_id,
                    }
                    if stopped_row:
                        fields.update({
                            'status': 'stopped',
                            'progress': 0,
                            'current_step': '已手动停止',
                            'total_skills': 0,
                        })
                    else:
                        fields.update({
                            'status': 'completed',
                            'progress': 100,
                            'current_step': '处理完成',
                            'output_file': str(output_dir / 'skills_output.zip'),
                            'download_url': f'/download/{job_id}',
                            'total_skills': metadata.get('total_skills', 0),
                        })
                    if not owner_id:
                        fields['owner_state'] = 'unknown'

                    # Restore job to memory（create 返回 False 说明已删除或已恢复）
                    if not job_store.create(job_id, fields):
                        job = job_store.get(job_id)
                        if job is None:
                            safe_log(f"[Status] Refusing to restore deleted job: {job_id}")
                            return jsonify({'error': 'Job not found'}), 404
                        safe_log(f"[Status] Job already restored: {job_id}")
                    else:
                        job = job_store.get(job_id)
                        if job is None:
                            return jsonify({'error': 'Job not found'}), 404
                        if not owner_id:
                            safe_log(f"[Restore] owner=unknown job={job_id} source=status")

                    safe_log(f"[Status] ✓ Restored job: {job_id}")

                    # Return the restored status（stopped 不给下载链接）
                    response = {
                        'job_id': job_id,
                        'status': job['status'],
                        'progress': job['progress'],
                        'current_step': job['current_step'],
                        'filename': job['filename'],
                        'total_skills': job.get('total_skills', 0),
                    }
                    if job['status'] == 'completed':
                        response['download_url'] = job['download_url']
                    return jsonify(response)
                except Exception as e:
                    safe_log(f"[Status] Failed to restore job {job_id}: {e}")
            else:
                # Output directory exists but no metadata - job was interrupted
                safe_log(f"[Status] Found orphaned incomplete job")
                return jsonify({
                    'job_id': job_id,
                    'status': 'failed',
                    'progress': 0,
                    'current_step': 'Processing interrupted (server restarted)',
                    'filename': 'unknown',
                    'error': 'Processing was interrupted when server restarted'
                })

        return jsonify({'error': 'Job not found'}), 404

    response = {
        'job_id': job_id,
        'status': job['status'],
        'progress': job['progress'],
        'current_step': job['current_step'],
        'filename': job['filename'],
        'original_filename': job.get('original_filename', job['filename'])
    }

    if job['status'] == 'completed':
        response['download_url'] = job['download_url']

    if job['status'] == 'failed':
        # 对外只给用户可读摘要，不泄露 traceback / 内部路径。
        # 只有本模块显式给出的 failure_message 才透传；job['error'] 可能是内部
        # 细节（测试也按这个约定注入），一律归一成通用摘要。
        response['error'] = job.get('failure_message') or PUBLIC_ERROR_MESSAGE
        if job.get('failure_reason'):
            response['reason'] = job['failure_reason']

    return jsonify(response)


def _persist_stopped_skill(job_id, job):
    """把 stopped 终态写进 user_skills，刷新/重启后仍可见。

    此前 stopped 只存在于内存：进程一没，`/api/user/skills` 就再也列不出来，
    用户会以为任务凭空消失。这里落一行 status='stopped'，与 completed 行同表。

    - 只有能解析出安全 owner 时才落库；legacy（无 user_id）不猜归属；
    - 不计次：停炉在调用方已归还预占，这里不碰任何配额字段；
    - 已存在的行改写成 stopped 并清零 skills_count / skills_data / 存储 key；
    - 失败不阻断停止接口（内存状态仍是权威），只记日志。
    """
    user_id = (job or {}).get('user_id')
    if not _is_safe_key_segment(user_id):
        safe_log(f"[Stop] skip persist stopped job={job_id} reason=unsafe_owner")
        return False
    pdf_name = (
        (job or {}).get('original_filename')
        or os.path.basename((job or {}).get('filename') or '')
        or 'unknown.pdf'
    )
    try:
        client = get_supabase_client(use_service_role=True)
        existing = client.table('user_skills').select('job_id').eq('job_id', job_id).execute()
        if existing.data:
            # 极端竞态下工作线程可能已写入 completed 行：状态改回 stopped，
            # 同时清零产物字段（key 指向的对象会被 rollback 清掉，必须一起摘掉）
            client.table('user_skills').update({
                'status': 'stopped',
                'skills_count': 0,
                'skills_data': None,
                'zip_storage_key': None,
                'metadata_storage_key': None,
                'original_file_storage_key': None,
            }).eq('job_id', job_id).execute()
        else:
            client.table('user_skills').insert({
                'user_id': user_id,
                'job_id': job_id,
                'pdf_name': pdf_name,
                'skills_count': 0,
                'skills_data': None,
                'status': 'stopped',
            }).execute()
        safe_log(f"[Stop] Persisted stopped job={job_id} owner={_mask_uid(user_id)}")
        return True
    except Exception as e:
        safe_log(f"[Stop] Failed to persist stopped job={job_id}: {type(e).__name__}")
        return False


@app.route('/api/stop/<job_id>', methods=['POST'])
def stop_job(job_id):
    """
    Stop a processing job.
    This function is robust to server restarts.
    """
    denied = _authorize_job_control(job_id)
    if denied:
        return denied

    safe_log(f"[Stop] Attempting to stop job: {job_id}")

    job = job_store.get(job_id)

    if job is None:
        safe_log(f"[Stop] ✗ Job {job_id} not found")
        # Check if output directory exists (might be an orphaned job from server restart)
        output_dir = OUTPUT_FOLDER / job_id
        if output_dir.exists():
            safe_log(f"[Stop] Found orphaned job directory, marking as stopped")
            # Create a minimal job entry to allow deletion
            if not job_store.create(job_id, {
                'status': 'stopped',
                'progress': 0,
                'current_step': 'Stopped (server restarted)',
                'filename': 'unknown',
                'should_stop': True
            }):
                safe_log(f"[Stop] Refusing to recreate deleted job: {job_id}")
                return jsonify({'error': 'Job not found'}), 404
            return jsonify({'success': True, 'job_id': job_id, 'message': 'Job marked as stopped (server restart detected)'})

        return jsonify({'error': 'Job not found'}), 404

    if job['status'] not in ['queued', 'processing']:
        safe_log(f"[Stop] Job {job_id} cannot be stopped (status: {job['status']})")
        return jsonify({'error': 'Job cannot be stopped (status: {})'.format(job['status'])}), 400

    # 协作式取消：原子置取消标记 + stopped（终态冻结，线程之后无法改回 completed）
    if not job_store.request_stop(job_id):
        current = job_store.get(job_id)
        status = current['status'] if current else 'unknown'
        safe_log(f"[Stop] Job {job_id} cannot be stopped (status: {status})")
        return jsonify({'error': 'Job cannot be stopped (status: {})'.format(status)}), 400

    # 停止不计费：归还上传时预占的配额（幂等，工作线程的收尾补偿不会重复归还）。
    # 结算必须早于 wait_for_exit：request_stop 成功即终态冻结，工作线程此后再也
    # 无法计次，此刻归还就是安全的；排在等待之后就留下「stopped 已可见、余额还
    # 没还」的窗口（最长 JOB_CANCEL_TIMEOUT）。
    _refund_quota(job_id)

    # 通知工作线程并等待其退出；超时也不阻塞接口返回
    worker_exited = job_store.wait_for_exit(job_id, JOB_CANCEL_TIMEOUT)
    if not worker_exited:
        safe_log(f"[Stop] Job {job_id} worker still running after {JOB_CANCEL_TIMEOUT}s")

    # 停炉落库：刷新/重启后 /api/user/skills 仍能看到这条任务（此前直接消失）。
    # 超时也照落：收尾阶段的 rollback 会按 stopped 再写一次同一终态，不依赖线程退出。
    _persist_stopped_skill(job_id, job_store.get(job_id) or job)

    safe_log(f"[Stop] ✓ Job {job_id} stopped by user")

    return jsonify({'success': True, 'job_id': job_id})

@app.route('/api/delete/<job_id>', methods=['DELETE'])
def delete_job(job_id):
    """
    Delete a job and its files.
    This function is robust to server restarts - it will clean up files
    even if the job is not in the job store.
    """
    denied = _authorize_job_control(job_id)
    if denied:
        return denied

    job = job_store.get(job_id)
    job_found = job is not None

    safe_log(f"[Delete] Attempting to delete job: {job_id}")
    safe_log(f"[Delete] Job in store: {job_found}")

    # 先立删除墓碑：阻止 /api/status 按残留 metadata 复活任务，
    # 也让超时后仍在收尾的线程看到“已被删除”。
    # 仅对真实任务/有残留目录的 id 立墓碑，避免无效 id 放大墓碑集合
    # （鉴权失败的请求已在上方返回，不会走到这里）。
    output_dir = OUTPUT_FOLDER / job_id
    if job_found or output_dir.exists():
        job_store.mark_deleted(job_id)

    if job_found:
        # 协作式取消：置标记 -> 通知线程 -> 带超时等待退出 -> 再清文件与记录
        if job['status'] in ['queued', 'processing']:
            job_store.request_stop(job_id)
            safe_log(f"[Delete] Stopping running job {job_id}")
        else:
            job_store.request_cancel(job_id)

        if not job_store.wait_for_exit(job_id, JOB_CANCEL_TIMEOUT):
            safe_log(f"[Delete] Job {job_id} thread did not exit in {JOB_CANCEL_TIMEOUT}s")

    # 删除未完成任务时归还预占的配额；已完成任务在成功终态处已计次，不归还
    _refund_quota(job_id)

    # Always try to delete files, even if job not found
    # This handles the case where server restarted and job was lost from memory

    # Delete output directory
    files_deleted = False

    if output_dir.exists():
        try:
            import shutil
            shutil.rmtree(output_dir)
            safe_log(f"[Delete] ✓ Deleted output directory: {output_dir}")
            files_deleted = True
        except Exception as e:
            safe_log(f"[Delete] ✗ Failed to delete output directory: {e}")

    # Delete uploaded file (if it exists)
    # Note: uploaded file format is {job_id}_{filename}
    if job and job.get('filename'):
        uploaded_file = UPLOAD_FOLDER / f"{job_id}_{job['filename']}"
        if uploaded_file.exists():
            try:
                uploaded_file.unlink()
                safe_log(f"[Delete] ✓ Deleted uploaded file: {uploaded_file}")
                files_deleted = True
            except Exception as e:
                safe_log(f"[Delete] ✗ Failed to delete uploaded file: {e}")

    # 对象删除（阶段 4 切片 3）：先取 DB 行拿 key，再删对象，最后删 DB 行。
    # 旧顺序先删行再删对象：对象删除失败时 key 已随行消失，孤儿无从追溯（S13/S14）。
    s3_keys_to_delete = []
    if job and job.get('original_s3_key'):
        s3_keys_to_delete.append(job['original_s3_key'])

    client = None
    row = None
    db_reachable = False
    try:
        client = get_supabase_client(use_service_role=True)
        skill_response = client.table('user_skills').select(
            'zip_storage_key, metadata_storage_key, original_file_storage_key, user_id'
        ).eq('job_id', job_id).execute()
        db_reachable = True
        if skill_response.data:
            row = skill_response.data[0]
            for key_field in ['zip_storage_key', 'metadata_storage_key', 'original_file_storage_key']:
                key = row.get(key_field)
                if key and key not in s3_keys_to_delete:
                    s3_keys_to_delete.append(key)
    except Exception as e:
        # DB 查询失败不再阻断前缀删除：owner 还能从快照/内存记录解析（修 S14）
        safe_log(f"[Delete] Database lookup failed (non-fatal): {type(e).__name__}")

    owner_id = (job or {}).get('user_id')
    if not owner_id and row is not None:
        owner_id = _owner_from_db_row(row)
    if not owner_id and row is None:
        owner_id = _resolve_job_owner(job_id)

    objects_deleted, object_failures = _delete_job_objects(
        job_id, owner_id, s3_keys_to_delete
    )
    if objects_deleted:
        files_deleted = True

    # 对象全部删净才删 DB 行：有失败时保留记录，避免「DB 删了、对象还在」，
    # 失败清单已写入 storage_gc_failures.jsonl；重试走离线入口
    # `scripts/storage_gc.py --retry-failures`（见 docs/storage-consistency.md §5.4）。
    row_status_failed = False
    if db_reachable and row is not None:
        if object_failures:
            # 保留的行不能停在 completed：/download 只按 user_skills.status 放行，
            # 完成态会让已删除任务继续签发下载地址（评审复现：200 + URL）。
            # 落到既有终态 stopped —— 下载门对它是 410 且不访问存储，两条恢复链
            # 也不会把它复活成 completed；存储 key 故意保留，剩余对象仍需按行里的
            # key 重试清理，失败清单是排查来源。
            try:
                client.table('user_skills').update({
                    'status': 'stopped',
                    'skills_count': 0,
                    'skills_data': None,
                }).eq('job_id', job_id).execute()
                safe_log(f"[Delete] user_skills row marked stopped job={job_id}")
            except Exception as e:
                # 行没改成终态：/download 仍会按 completed 放行，这里不能报删除成功，
                # 否则「返回删除成功」与「还能下载」同时成立（评审 P2-2）。
                row_status_failed = True
                safe_log(
                    f"[Delete] Failed to mark row stopped: "
                    f"job={job_id} error={type(e).__name__}"
                )
            safe_log(
                f"[Delete] Keep user_skills row for retry: job={job_id} "
                f"failures={object_failures}"
            )
        else:
            try:
                client.table('user_skills').delete().eq('job_id', job_id).execute()
                safe_log(f"[Delete] Deleted database record for job {job_id}")
            except Exception as e:
                safe_log(f"[Delete] Failed to delete database record (non-fatal): {type(e).__name__}")

    # 文件清理完成后再移除 store 记录：避免“记录已删、文件还在”的复活窗口。
    # 无条件删除，覆盖 /api/status 在 delete 取快照后并发恢复记录的窄窗口。
    job_store.delete(job_id)
    safe_log(f"[Delete] Job {job_id} removed from store")

    if row_status_failed:
        # 内存记录与本地文件已清，但 DB 行仍可下载、对象也还在：整体删除不能算成功。
        safe_log(
            f"[Delete] ✗ Deletion incomplete job={job_id} "
            f"reason=row_not_terminal failures={object_failures}"
        )
        return jsonify({
            'error': 'Deletion incomplete: storage objects remain and the task record '
                     'could not be marked non-downloadable',
            'job_id': job_id,
            'objects_remaining': object_failures,
        }), 500

    if object_failures:
        # 行已落到不可下载终态，但对象没删净：明确告知，不谎报「全部清理完成」。
        safe_log(
            f"[Delete] ⚠ Job {job_id} deleted with {object_failures} storage object(s) remaining"
        )
        return jsonify({
            'job_id': job_id,
            'message': 'Job deleted, but some storage objects could not be removed',
            'objects_remaining': object_failures,
        })

    if not job_found and not files_deleted:
        # If job was not found and no files were deleted, return error
        safe_log(f"[Delete] ✗ Job {job_id} not found and no files to delete")
        return jsonify({'error': 'Job not found'}), 404

    safe_log(f"[Delete] ✓ Job {job_id} deletion completed")
    return jsonify({
        'job_id': job_id,
        'message': 'Job deleted successfully'
    })

# ============================================================================
# 结果类路由归属校验（审计项 R8）
# ============================================================================

def _request_user():
    """解析请求头中的 Bearer token，返回 (user_info, error_response)。

    同一请求内复用解析结果（挂在 `g` 上）：下载链需要二次判断管理员，
    重复解析 token 会多一次查库（DEV 模式还会重复打一行日志）。
    """
    cached = getattr(g, '_request_user_result', None)
    if cached is not None:
        return cached

    token = request.headers.get('Authorization', '').replace('Bearer ', '')
    if not token:
        result = (None, (jsonify({'error': 'Authentication required'}), 401))
    else:
        user_info = get_user_from_token(token)
        if not user_info:
            result = (None, (jsonify({'error': 'Invalid token'}), 401))
        else:
            result = (user_info, None)

    g._request_user_result = result
    return result

def _resolve_job_owner(job_id):
    """任务归属：优先内存 job store，缺失时回退 user_skills 表按 job_id 查 user_id。

    DB 返回值同样过 `_owner_from_db_row`（key 段白名单），与恢复路径统一口径：
    含 `/`/`..` 的 user_id 不能被当成 owner 去拼 key。
    """
    job = job_store.get(job_id)
    if job and job.get('user_id'):
        return job['user_id']
    try:
        client = get_supabase_client(use_service_role=True)
        response = client.table('user_skills').select('user_id').eq('job_id', job_id).execute()
        if response.data:
            return _owner_from_db_row(response.data[0])
    except Exception as e:
        safe_log(f"[Auth] Resolve owner failed for job {job_id}: {type(e).__name__}")
    return None

def _job_exists(job_id):
    """任务是否有任何可观测痕迹：内存记录、DB 行、热输出目录产物。

    只用于区分「任务不存在（404）」与「任务存在但归属不明（403）」，
    不做归属推断；三条来源都没有时一律按不存在处理。job_id 不合规时直接判否，
    避免 `..` 之类的段把目录探测带出输出根目录。
    """
    if not _is_safe_key_segment(job_id):
        return False
    if job_store.contains(job_id):
        return True
    if _fetch_skill_row(job_id):
        return True
    output_dir = OUTPUT_FOLDER / job_id
    return (output_dir / 'metadata.json').exists() or (output_dir / 'skills_output.zip').exists()

def _authorize_job_result(job_id):
    """结果类路由鉴权：401 未登录/无效 token；404 任务不存在；403 非本人且非管理员。

    未知 job_id 与越权 job_id 必须可区分（API.md 4.1/4.2）：无 DB 行、无 metadata、
    无产物文件时返回 404；存在但归属不明（legacy）或属于他人时仍返回 403。
    """
    user_info, error = _request_user()
    if error:
        return error
    if is_admin(user_info):
        return None
    owner_id = _resolve_job_owner(job_id)
    if not owner_id:
        if not _job_exists(job_id):
            safe_log(f"[Auth] Unknown job {job_id} for user {_mask_uid(user_info['id'])}")
            return jsonify({'error': 'Job not found'}), 404
        safe_log(
            f"[Auth] Denied job {job_id} for user {_mask_uid(user_info['id'])} (owner unknown)"
        )
        return jsonify({'error': 'You do not have access to this job'}), 403
    if owner_id != user_info['id']:
        safe_log(f"[Auth] Denied job {job_id} for user {_mask_uid(user_info['id'])}")
        return jsonify({'error': 'You do not have access to this job'}), 403
    return None

def _authorize_job_control(job_id):
    """任务控制路由（stop / delete）鉴权。

    401：未登录或 token 无效；404：任务不存在、或既不属于当前用户也不是管理员。
    两种情况统一返回 404，避免通过响应差异探测他人任务是否存在。
    """
    user_info, error = _request_user()
    if error:
        return error
    if is_admin(user_info):
        return None
    owner_id = _resolve_job_owner(job_id)
    if not owner_id or owner_id != user_info['id']:
        safe_log(f"[Auth] Denied control on job {job_id} for user {_mask_uid(user_info['id'])}")
        return jsonify({'error': 'Job not found'}), 404
    return None

def _resolve_status_owner(job_id):
    """状态路由的归属解析：内存 → user_skills 行 → 磁盘 metadata。

    比 `_resolve_job_owner` 多一级 metadata 回退：服务重启后只剩产物目录的任务
    （无内存记录、无 DB 行）也认得出主人，否则本人查自己的孤儿任务会被挡成 404。
    返回 (owner_id, db_error)；db_error=True 表示 DB 查询失败、归属无法判定，
    调用方必须与「无归属」区分开，不能一起归成 404。
    """
    job = job_store.get(job_id)
    if job and job.get('user_id'):
        return job['user_id'], False
    if not _is_safe_key_segment(job_id):
        return None, False
    probe = {}
    db_row = _fetch_skill_row(job_id, probe)
    if probe.get('error'):
        return None, True
    owner_id = _owner_from_db_row(db_row)
    if owner_id:
        return owner_id, False
    metadata_file = OUTPUT_FOLDER / job_id / 'metadata.json'
    if not metadata_file.exists():
        return None, False
    try:
        with open(metadata_file, 'r', encoding='utf-8') as f:
            return _owner_from_metadata(json.load(f)), False
    except Exception as e:
        safe_log(f"[Auth] Read metadata owner failed job={job_id}: {type(e).__name__}")
        return None, False

def _authorize_job_status(job_id):
    """状态路由鉴权：401 未登录/无效 token；404 非本人（含归属不明）；503 DB 不可用。

    「他人任务」与「不存在」必须同一响应（404 Job not found），否则可用状态接口
    探测他人 job_id 是否存在；管理员沿用结果类路由的既有放行口径。
    DB 故障时归属不可判定，按 fail-closed 回 503，不能伪装成 404。
    """
    user_info, error = _request_user()
    if error:
        return error
    if is_admin(user_info):
        return None
    owner_id, db_error = _resolve_status_owner(job_id)
    if db_error:
        safe_log(f"[Auth] Status owner unresolved (db down) job={job_id}")
        return jsonify({'error': 'Storage unavailable'}), 503
    if owner_id != user_info['id']:
        safe_log(
            f"[Auth] Denied status on job {job_id} for user {_mask_uid(user_info['id'])}"
        )
        return jsonify({'error': 'Job not found'}), 404
    return None

# 存储 key 约定：<skills|uploads>/<user_id>/<job_id>/<file>
_STORAGE_PATH_PREFIXES = ('skills', 'uploads')

def _path_owner(filename):
    """从存储路径解析归属用户；路径不规范时返回 None（由调用方默认拒绝）。

    Flask 已对 URL 做百分号解码（%2e%2e 会变成 ..），因此这里必须先归一化再取段，
    否则「自己的 user 段 + .. + 他人目录」可绕过归属校验。
    """
    if not filename or '\\' in filename or filename.startswith('/'):
        return None
    # 空段（// 或结尾 /）与 . / .. 段一律视为不可解析
    parts = filename.split('/')
    if any(part in ('', '.', '..') for part in parts):
        return None
    # 归一化结果必须与原路径一致，否则说明路径可以跳出所在目录
    if posixpath.normpath(filename) != filename:
        return None
    if len(parts) >= 3 and parts[0] in _STORAGE_PATH_PREFIXES:
        return parts[1]
    return None

def _authorize_local_path(filename):
    """本地下载鉴权：按路径中的 user 段判定归属，无法解析时默认拒绝。"""
    user_info, error = _request_user()
    if error:
        return error
    if is_admin(user_info):
        return None
    owner_id = _path_owner(filename)
    if not owner_id or owner_id != user_info['id']:
        safe_log(
            f"[Auth] Denied local download {_mask_storage_key(filename)} "
            f"for user {_mask_uid(user_info['id'])}"
        )
        return jsonify({'error': 'You do not have access to this file'}), 403
    return None

# ============================================================================
# 下载链（阶段 4 切片 2/4，见 docs/storage-consistency.md §3）
# 解析顺序固定：DB 查询 → 状态门 → DB key → 推导 key → 热文件 → 404
# 每次命中记一条 `[Download] hit=db|s3|local|none`，用于定位「404 缺哪一层」
# hit=db 额外带 verified=0：表示仅凭记录签发，对象存在性未经验证
# 状态门以 user_skills.status 为权威（阶段 4 切片 4）：只有 completed 才允许
# 访问存储；stopped 是终态，返回 410；DB 查不到状态直接 503，不回退内存/热文件
# ============================================================================

def _download_filename(name):
    """下载文件名：`<书名去后缀>_skills.zip`，无可用名字时退回 skills_output.zip。"""
    stem = Path(name).stem if name else ''
    return f"{stem}_skills.zip" if stem else 'skills_output.zip'


def _download_effective_status(row, job):
    """下载终态：stopped 优先，其次 DB status，最后才是内存 job status。

    DB 行存在时它才是终态权威（内存可能是重启前或停止竞态里的旧值）；stopped
    只要出现在任一侧就判 stopped，避免 `_persist_stopped_skill` 写库失败时把
    已停止任务的产物放出去。
    """
    db_status = (row or {}).get('status')
    job_status = (job or {}).get('status')
    if 'stopped' in (db_status, job_status):
        return 'stopped'
    return db_status or job_status or 'unknown'


def _derived_zip_key(owner_id, job_id):
    """按 key 布局推导产物 key；任一段不合规返回 None（不猜测归属）。"""
    if not _is_safe_key_segment(owner_id) or not _is_safe_key_segment(job_id):
        return None
    return f"skills/{owner_id}/{job_id}/output.zip"


def _try_storage_download(key):
    """探测对象并生成下载地址，返回 (state, url)。

    state:
      'exists'     - 对象确认存在，可直接下发；
      'unverified' - exists 探测不可用（None），地址可用但未经确认，
                     仅当热文件也不存在时才作为最后候选；
      'missing'    - 确认不存在、key 为空或签名失败。
    """
    if not key:
        return 'missing', None
    exists = storage_object_exists(key)
    if exists is False:
        return 'missing', None
    url = generate_download_url(key, expire_time=3600)
    if not url:
        return 'missing', None
    return ('exists' if exists else 'unverified'), url


@app.route('/download/<job_id>')
def download_result(job_id):
    """下载产物：DB 查询 → 状态门 → DB key → 推导 key → 热文件 → 404（顺序固定，异常不冒泡）。

    状态门以 user_skills.status 为权威：只有 completed 才访问存储；
    stopped 返回 410；DB 不可用返回 503，不降级到内存状态或热文件。
    """
    denied = _authorize_job_result(job_id)
    if denied:
        return denied

    # 鉴权通过后再校验 job_id 形态：既保住 401 优先级，也拦住管理员路径上的
    # 非法段（如 `..`）把热文件探测带出输出根目录。
    if not _is_safe_key_segment(job_id):
        safe_log(f"[Download] reject_invalid_job_id job={_mask_uid(job_id)}")
        return jsonify({'error': 'Job not found'}), 404

    job = job_store.get(job_id)

    # ① DB 记录：status 与 zip_storage_key 都以数据库为权威
    reasons = []
    pending_url = None       # exists 未知时保留的候选地址
    pending_key = None
    pending_filename = 'skills_output.zip'

    row = None
    try:
        client = get_supabase_client(use_service_role=True)
        response = client.table('user_skills').select(
            'zip_storage_key, pdf_name, user_id, status'
        ).eq('job_id', job_id).order('id', desc=True).execute()
        rows = response.data or []
        # 不依赖 job_id 唯一约束（线上未验证）：多行时 stopped 优先，否则取最新
        stopped_rows = [item for item in rows if item.get('status') == 'stopped']
        row = (stopped_rows or rows or [None])[0]
    except Exception as e:
        # 状态不可判定时不允许任何降级：内存 completed 或热文件存在都可能属于
        # 已被停止/未落库的任务，放行等于把半成品或终态产物发出去
        safe_log(f"[Download] db_unavailable job={job_id} error={type(e).__name__}")
        return jsonify({'error': 'Storage state unavailable'}), 503

    # ② 状态门先于任何存储访问：只有 completed 才允许走 DB key / 推导 key / 热文件
    status = _download_effective_status(row, job)
    if status == 'stopped':
        safe_log(f"[Download] status=stopped job={job_id}")
        return jsonify({'error': 'Job was stopped'}), 410
    if status != 'completed':
        safe_log(f"[Download] not_completed job={job_id} status={status}")
        return jsonify({'error': 'Processing not completed'}), 400

    # 与鉴权同口径的归属（job_store 优先，缺失才查 DB）：非管理员后续 key 推导只用它
    authed_owner = _resolve_job_owner(job_id)
    # 管理员用于运维导出：不做归属错位纠正，按 DB 记录原样取
    admin_viewer = is_admin(_request_user()[0])

    db_key = (row or {}).get('zip_storage_key')

    if row and db_key and not admin_viewer and authed_owner:
        # key 自身前缀也必须属于已鉴权 owner：只信 DB 行的 user_id 不够，
        # 行归属正确但 key 指向他人前缀时，S3 预签名会把别人产物直接发出去
        # （本地模式还有 /api/local-download 第二跳鉴权，S3 没有）。
        key_owner = _path_owner(db_key)
        if key_owner != authed_owner:
            safe_log(
                f"[Download] owner_mismatch job={job_id} reason=key_prefix "
                f"authed={_mask_uid(authed_owner)} key_owner={_mask_uid(key_owner)}"
            )
            db_key = None
            row = {k: v for k, v in row.items() if k != 'zip_storage_key'}

    if row and not admin_viewer and authed_owner and row.get('user_id') != authed_owner:
        # DB 行归属与已鉴权归属不一致：同样丢弃该行的 key，退回已鉴权 owner 推导
        safe_log(
            f"[Download] owner_mismatch job={job_id} reason=row_owner "
            f"authed={_mask_uid(authed_owner)} db={_mask_uid(row.get('user_id'))}"
        )
        db_key = None
        row = {k: v for k, v in row.items() if k != 'zip_storage_key'}

    if row is None:
        reasons.append('db_miss')
    elif not db_key:
        reasons.append('db_key_empty')
    else:
        state, url = _try_storage_download(db_key)
        if state == 'exists':
            safe_log(
                f"[Download] hit=s3 job={job_id} from=db key={_mask_storage_key(db_key)}"
            )
            return jsonify({
                'download_url': url,
                'filename': _download_filename(row.get('pdf_name')),
            })
        if state == 'unverified':
            pending_url, pending_key = url, db_key
            pending_filename = _download_filename(row.get('pdf_name'))
            reasons.append('db_exists_unknown')
        else:
            reasons.append('db_key_missing')

    # ③ 推导 key：DB 行缺失/不可用时按布局推导，仍需对象确认存在
    if admin_viewer:
        owner_id = (row or {}).get('user_id') or authed_owner
    else:
        owner_id = authed_owner or (row or {}).get('user_id')
    derived_key = _derived_zip_key(owner_id, job_id)
    if not owner_id:
        reasons.append('derived_no_owner')
    elif not derived_key:
        reasons.append('derived_invalid_key')
    elif db_key and derived_key == db_key:
        reasons.append('derived_same_key')
    else:
        derived_filename = _download_filename(
            (row or {}).get('pdf_name') or (job or {}).get('filename')
        )
        state, url = _try_storage_download(derived_key)
        if state == 'exists':
            safe_log(
                f"[Download] hit=s3 job={job_id} from=derived "
                f"key={_mask_storage_key(derived_key)}"
            )
            return jsonify({'download_url': url, 'filename': derived_filename})
        if state == 'unverified':
            if pending_url is None:
                pending_url, pending_key = url, derived_key
                pending_filename = derived_filename
            reasons.append('derived_exists_unknown')
        else:
            reasons.append('derived_missing')

    # ④ 热文件：/tmp 输出目录（容器重启后可能已被清理）
    if job is not None:
        output_file = (
            Path(job['output_file']) if job.get('output_file')
            else OUTPUT_FOLDER / job_id / 'skills_output.zip'
        )
        filename = _download_filename(job.get('filename'))
    else:
        output_file = OUTPUT_FOLDER / job_id / 'skills_output.zip'
        filename = 'skills_output.zip'
        metadata_file = OUTPUT_FOLDER / job_id / 'metadata.json'
        if metadata_file.exists():
            try:
                with open(metadata_file, 'r', encoding='utf-8') as f:
                    filename = _download_filename(json.load(f).get('source'))
            except Exception:
                pass

    if output_file.exists():
        safe_log(f"[Download] hit=local job={job_id} path={output_file}")
        return send_file(
            output_file,
            as_attachment=True,
            download_name=filename,
            mimetype='application/zip'
        )

    # ⑤ 未验证地址兜底：探测能力缺失（S3 后端）时不能把「未知」判成「丢失」
    if pending_url:
        safe_log(
            f"[Download] hit=db job={job_id} key={_mask_storage_key(pending_key)} "
            f"exists=unknown verified=0"
        )
        return jsonify({'download_url': pending_url, 'filename': pending_filename})

    # ⑥ 全部未命中
    safe_log(
        f"[Download] hit=none job={job_id} owner={_mask_uid(owner_id)} "
        f"tried=db,s3,local reasons={','.join(reasons)}"
    )
    return jsonify({'error': 'Output file not found'}), 404

@app.route('/api/local-download/<path:filename>')
def local_download(filename):
    """General local file download route (for local storage mode)."""
    denied = _authorize_local_path(filename)
    if denied:
        return denied

    # 与 storage.port 的本地存储根目录同一实现，支持 LOCAL_DATA_DIR 自定义
    local_root = local_storage_root(create=False).resolve()
    file_path = (local_root / filename).resolve()

    # Security check: ensure the resolved path is still inside local_root
    try:
        file_path.relative_to(local_root)
    except ValueError:
        safe_log(f"[Security] Path traversal attempt blocked: {filename}")
        return jsonify({'error': 'Invalid file path'}), 403

    if not file_path.exists():
        return jsonify({'error': f'File not found: {filename}'}), 404

    return send_file(
        str(file_path),
        as_attachment=True,
        download_name=Path(filename).name,
        mimetype='application/zip' if filename.endswith('.zip') else None
    )


@app.route('/api/jobs')
def list_jobs():
    """List the current user's jobs (debug view, whitelisted fields only)."""
    token = request.headers.get('Authorization', '').replace('Bearer ', '')
    if not token:
        return jsonify({'error': 'Authentication required'}), 401

    user_info = get_user_from_token(token)
    if not user_info:
        return jsonify({'error': 'Invalid token'}), 401

    user_id = user_info['id']
    # 显式白名单：只暴露调试所需字段，token/手机号等敏感信息永不出接口
    allowed_fields = (
        'status', 'filename', 'progress', 'current_step',
        'uploaded_at', 'total_skills', 'download_url',
    )

    serializable_jobs = []
    for job_id, job in job_store.list_jobs().items():
        # 只返回属于当前用户的任务；legacy（无归属/空归属）任务不对任何用户列出
        owner_id = job.get('user_id')
        if not owner_id or owner_id != user_id:
            continue
        clean_job = {k: job[k] for k in allowed_fields if k in job}
        clean_job['job_id'] = job_id
        serializable_jobs.append(clean_job)
    return jsonify(serializable_jobs)

@app.route('/api/metadata/<job_id>')
def get_metadata(job_id):
    """Get metadata for a completed job"""
    denied = _authorize_job_result(job_id)
    if denied:
        return denied

    job = job_store.get(job_id)
    if job is None:
        return jsonify({'error': 'Job not found'}), 404

    if job['status'] != 'completed':
        return jsonify({'error': 'Processing not completed'}), 400

    output_dir = OUTPUT_FOLDER / job_id
    metadata_file = output_dir / 'metadata.json'

    if not metadata_file.exists():
        return jsonify({'error': 'Metadata not found'}), 404

    with open(metadata_file, 'r', encoding='utf-8') as f:
        metadata = json.load(f)

    return jsonify(metadata)

@app.route('/api/skill/<job_id>/<skill_file>')
def get_skill_file(job_id, skill_file):
    """Get content of a specific skill file"""
    denied = _authorize_job_result(job_id)
    if denied:
        return denied

    output_dir = OUTPUT_FOLDER / job_id
    skills_dir = output_dir
    skill_path = skills_dir / skill_file

    # Security check - ensure skill_file doesn't escape the skills directory
    try:
        skill_path.resolve().relative_to(skills_dir.resolve())
    except ValueError:
        return jsonify({'error': 'Invalid skill file path'}), 400

    # If file not found directly, try searching in chapters/ directory
    if not skill_path.exists():
        chapters_dir = skills_dir / 'chapters'
        if chapters_dir.exists():
            # Find chapter file that contains the skill_file name (ignoring number prefix)
            for chapter_file in chapters_dir.glob('*.md'):
                if skill_file.lower() in chapter_file.stem.lower():
                    skill_path = chapter_file
                    break

    # If skill_file is a directory, try to read SKILL.md from it
    if skill_path.exists() and skill_path.is_dir():
        skill_path = skill_path / 'SKILL.md'

    if not skill_path.exists():
        return jsonify({'error': 'Skill file not found'}), 404

    with open(skill_path, 'r', encoding='utf-8') as f:
        content = f.read()

    return content, 200, {'Content-Type': 'text/plain; charset=utf-8'}


# ============================================================================
# User Authentication APIs
# ============================================================================

def is_admin(user_info):
    """Check if user is an admin with unlimited tasks"""
    if not user_info:
        return False
    phone = _normalize_phone(user_info.get('phone', ''))
    if not phone:
        return False
    # 显式配置的完整手机号精确匹配；未配置 ADMIN_PHONES 时无人是管理员
    return phone in ADMIN_PHONES

def get_user_from_token(token):
    """从 token 解析用户信息。

    user_id 会被拼进对象存储 key 与本地目录，因此产出前统一收紧：不含 `/`、
    `\\`、`..` 与空段，否则按无效 token 处理（调用方一律 401），避免 key 段
    错位造成归属解析落到他人目录。
    """
    user_info = _lookup_user_from_token(token)
    if not user_info:
        return None
    if not _is_safe_key_segment(user_info.get('id')):
        app.logger.warning("[Auth] Rejected token: unsafe user id")
        return None
    return user_info


def _lookup_user_from_token(token):
    """Get user information from token"""
    try:
        # 已登出的 token 必须先拦掉：DEV token 是无状态自验证串，
        # 不查撤销名单时 logout 无法真正失效。
        if token and token in revoked_tokens:
            app.logger.warning("[Auth] Rejected token: already logged out")
            return None

        # Check if it's a dev mode token
        if token and token.startswith('dev_token_'):
            # DEV 模式以外的环境一律拒绝伪造/遗留的 dev token
            if not DEV_MODE:
                app.logger.warning("[Auth] Rejected dev token: DEV_MODE is disabled")
                return None

            # Extract user info from dev token
            user_id = token[len('dev_token_'):]
            dev_phone = _normalize_phone(user_id.replace('dev_user_', '').replace('_', ''))
            # 后缀必须能还原出合法的 11 位手机号，空后缀/乱码一律拒绝
            if not _is_valid_mobile(dev_phone):
                app.logger.warning("[Auth] Rejected dev token: invalid phone suffix")
                return None

            app.logger.info(f"[Dev Mode] Using dev token for user: {_mask_uid(user_id)}")
            
            # Try to get real user info from database
            try:
                svc_client = get_supabase_client(use_service_role=True)
                users_response = svc_client.table('users').select('*').eq('id', user_id).execute()
                if users_response.data:
                    return users_response.data[0]
            except Exception:
                pass
            
            # Fallback to mock info
            return {
                'id': user_id,
                'phone': '+86' + dev_phone,
                'remaining_tasks': 10,
                'total_tasks_used': 0
            }
        
        # Check if it's a custom token from active_tokens cache
        if token and token in active_tokens:
            cached_info = active_tokens[token]
            app.logger.info(f"[Auth] Using cached token for user: {cached_info['id']}")
            
            # Try to get fresh user info from database
            try:
                svc_client = get_supabase_client(use_service_role=True)
                users_response = svc_client.table('users').select('*').eq('id', cached_info['id']).execute()
                if users_response.data:
                    return users_response.data[0]
            except Exception:
                pass
            
            # Return cached info as fallback
            return cached_info

        # Check if it's a Supabase Auth JWT token (starts with eyJ)
        if token and token.startswith('eyJ'):
            try:
                client = get_supabase_client(token)
                user_response = client.auth.get_user()
                if not user_response or not user_response.user:
                    return None
                
                user_id = user_response.user.id
                
                # Try to get user info from our users table
                try:
                    svc_client = get_supabase_client(use_service_role=True)
                    users_response = svc_client.table('users').select('*').eq('id', user_id).execute()
                    if not users_response.data:
                        return {
                            'id': user_id,
                            'phone': user_response.user.phone or '',
                            'remaining_tasks': 10,
                            'total_tasks_used': 0
                        }
                    return users_response.data[0]
                except Exception as db_error:
                    return {
                        'id': user_id,
                        'phone': user_response.user.phone or '',
                        'remaining_tasks': 10,
                        'total_tasks_used': 0
                    }
            except Exception:
                return None

        # Unknown token format
        app.logger.warning(f"[Auth] Unrecognized token format: {token[:20]}...")
        return None

    except Exception as e:
        app.logger.error(f"Error getting user from token: {e}")
        return None


def send_aliyun_sms(phone_number, code):
    """
    Send verification code via Aliyun SMS
    
    Args:
        phone_number: Phone number with country code (e.g., +8613800138000)
        code: Verification code
    
    Returns:
        dict: Success status and message
    """
    try:
        from alibabacloud_dysmsapi20170525.client import Client as DysmsClient
        from alibabacloud_tea_openapi import models as open_api_models
        from alibabacloud_dysmsapi20170525 import models as dysms_models
        
        # Check if Aliyun credentials are configured
        if not ALIYUN_ACCESS_KEY_ID or not ALIYUN_ACCESS_KEY_SECRET:
            app.logger.error("Aliyun credentials not configured")
            return {
                'success': False,
                'error': 'Aliyun credentials not configured'
            }
        
        if not ALIYUN_SMS_SIGN_NAME or not ALIYUN_SMS_TEMPLATE_CODE:
            app.logger.error("Aliyun SMS sign name or template code not configured")
            return {
                'success': False,
                'error': 'Aliyun SMS sign name or template code not configured'
            }
        
        # Create Aliyun client
        config = open_api_models.Config(
            access_key_id=ALIYUN_ACCESS_KEY_ID,
            access_key_secret=ALIYUN_ACCESS_KEY_SECRET
        )
        config.endpoint = f'dysmsapi.aliyuncs.com'
        client = DysmsClient(config)
        
        # Prepare request
        send_sms_request = dysms_models.SendSmsRequest(
            sign_name=ALIYUN_SMS_SIGN_NAME,
            template_code=ALIYUN_SMS_TEMPLATE_CODE,
            phone_numbers=phone_number,
            template_param=json.dumps({'code': code})
        )
        
        # Send SMS (without RuntimeOptions)
        response = client.send_sms(send_sms_request)
        
        app.logger.info(f"Aliyun SMS sent to {phone_number}, RequestId: {response.body.request_id}, Code: {response.body.code}, Message: {response.body.message}")
        
        if response.body.code == 'OK':
            return {
                'success': True,
                'request_id': response.body.request_id
            }
        else:
            app.logger.error(f"Aliyun SMS failed: {response.body.code} - {response.body.message}")
            return {
                'success': False,
                'error': f"{response.body.code}: {response.body.message}"
            }
    
    except Exception as e:
        app.logger.error(f"Error sending Aliyun SMS: {e}")
        import traceback
        app.logger.error(f"Traceback: {traceback.format_exc()}")
        return {
            'success': False,
            'error': str(e)
        }


@app.route('/api/auth/send-code', methods=['POST'])
def send_verification_code():
    """
    Send verification code to phone number (using Aliyun SMS or dev mode)
    
    Request body:
    {
        "phone": "13800138000"  // Phone number (11 digits, auto-add +86)
    }
    
    Response:
    {
        "success": true,
        "message": "Verification code sent",
        "dev_code": "123456"  // Only in dev mode
    }
    """
    try:
        data = request.get_json(silent=True)
        phone = data.get('phone') if isinstance(data, dict) else None

        if not phone:
            return jsonify({'error': 'Phone number is required'}), 400

        # 严格校验：仅 11 位大陆手机号，可带 +86 前缀；非法号码不进入发码流程
        phone = _parse_login_phone(phone)
        if phone is None:
            return jsonify({'error': 'Please enter a valid 11-digit mobile number'}), 400
        
        # 频控：同号冷却 / 单号窗口上限 / 单 IP 窗口上限
        # 必须在任何短信发送动作之前完成，被拒绝的请求不计入计数
        rejection = check_send_code_rate_limit(phone, request.remote_addr or 'unknown')
        if rejection is not None:
            reason, retry_after = rejection
            response = jsonify({
                'error': RATE_LIMIT_MESSAGES[reason],
                'retry_after': retry_after
            })
            response.headers['Retry-After'] = str(retry_after)
            return response, 429
        
        # Dev mode: Return a fixed verification code for testing
        if DEV_MODE:
            dev_code = "123456"  # Fixed verification code for testing
            app.logger.info(f"[DEV MODE] Verification code for {phone}: {dev_code}")
            return jsonify({
                'success': True,
                'message': 'Verification code sent (Dev Mode)',
                'dev_code': dev_code,  # Include code in response for testing
                'dev_mode': True
            })
        
        # Production mode: Send SMS via Aliyun
        # Generate random verification code
        code = ''.join([str(random.randint(0, 9)) for _ in range(VERIFICATION_CODE_LENGTH)])
        expiry_time = datetime.now() + timedelta(seconds=VERIFICATION_CODE_EXPIRY)
        
        # Store verification code
        verification_codes[phone] = {
            'code': code,
            'expiry': expiry_time,
            'attempts': 0,
            'created_at': datetime.now()
        }
        
        # Send SMS via Aliyun
        if not ALIYUN_ACCESS_KEY_ID or not ALIYUN_ACCESS_KEY_SECRET:
            app.logger.error("Aliyun credentials not configured")
            return jsonify({'error': 'Aliyun SMS service not configured. Please contact administrator.'}), 500
        
        if not ALIYUN_SMS_SIGN_NAME or not ALIYUN_SMS_TEMPLATE_CODE:
            app.logger.error("Aliyun SMS sign name or template code not configured")
            return jsonify({'error': 'Aliyun SMS sign name or template code not configured. Please contact administrator.'}), 500
        
        # Send SMS via Aliyun
        result = send_aliyun_sms(phone, code)
        
        if result['success']:
            return jsonify({
                'success': True,
                'message': 'Verification code sent via Aliyun SMS',
                'expires_in': VERIFICATION_CODE_EXPIRY,
                'dev_mode': False
            })
        else:
            return jsonify({'error': result.get('error', 'SMS sending failed')}), 500
    
    except Exception as e:
        app.logger.error(f"Error sending verification code: {e}")
        import traceback
        app.logger.error(f"Traceback: {traceback.format_exc()}")
        # 固定文案，不回显内部异常文本
        return jsonify({'error': 'Failed to send verification code. Please try again later.'}), 500


@app.route('/api/auth/verify-code', methods=['POST'])
def verify_code_and_login():
    """
    Verify code and login/register user
    
    Request body:
    {
        "phone": "13800138000",  // Phone number (11 digits, auto-add +86)
        "token": "123456"  // Verification code from SMS
    }
    
    Response:
    {
        "success": true,
        "token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9...",
        "user": {
            "id": "user-uuid",
            "phone": "+8613800138000",
            "remaining_tasks": 10
        }
    }
    """
    try:
        data = request.get_json(silent=True)
        phone = data.get('phone') if isinstance(data, dict) else None
        token = data.get('token') if isinstance(data, dict) else None
        
        if not phone or not token:
            return jsonify({'error': '手机号和验证码是必填项'}), 400
        
        # 与 send-code 相同的严格校验；非法号码直接 400，不查库、不建用户
        phone = _parse_login_phone(phone)
        if phone is None:
            return jsonify({'error': '请输入正确的11位手机号'}), 400
        
        app.logger.info(f"[Auth] Verifying code for phone: {phone}, token: {token[:3]}***")
        
        # Dev mode: Accept fixed verification code
        if DEV_MODE:
            if token == "123456":
                app.logger.info(f"[DEV MODE] Verification successful for {phone}")
                # In dev mode, we'll create a mock user session
                mock_user_id = f"dev_user_{phone.replace('+', '_')}"
                mock_token = f"dev_token_{mock_user_id}"
                
                # Use service_role to bypass RLS for backend DB operations
                try:
                    client = get_supabase_client(use_service_role=True)
                    users_response = client.table('users').select('*').eq('id', mock_user_id).execute()
                    
                    if not users_response.data:
                        # Create new user
                        new_user = {
                            'id': mock_user_id,
                            'phone': phone,
                            'remaining_tasks': 10,
                            'total_tasks_used': 0,
                            'is_active': True
                        }
                        create_response = client.table('users').insert(new_user).execute()
                        user_info = create_response.data[0]
                        safe_log(f"[DEV MODE] New user created in DB: {_mask_uid(mock_user_id)}")
                    else:
                        user_info = users_response.data[0]
                        safe_log(f"[DEV MODE] Existing user logged in: {_mask_uid(mock_user_id)}")
                except Exception as db_error:
                    # If database error, use mock user info
                    safe_log(f"[DEV MODE] Database error, using mock user info: {db_error}")
                    user_info = {
                        'id': mock_user_id,
                        'phone': phone,
                        'remaining_tasks': 10,
                        'total_tasks_used': 0
                    }
                
                # Cache dev token
                active_tokens[mock_token] = user_info
                
                # Admin accounts get unlimited task indicator
                remaining = -1 if is_admin(user_info) else user_info['remaining_tasks']
                
                return jsonify({
                    'success': True,
                    'token': mock_token,
                    'user': {
                        'id': user_info['id'],
                        'phone': user_info['phone'],
                        'remaining_tasks': remaining,
                        'total_tasks_used': user_info['total_tasks_used']
                    },
                    'dev_mode': True
                })
            else:
                return jsonify({
                    'error': '验证码无效（开发模式下验证码为 123456）',
                    'code': 'INVALID_TOKEN'
                }), 401
        
        # Production mode: Verify OTP from our verification_codes storage
        if phone not in verification_codes:
            app.logger.warning(f"[Auth] No verification code found for {phone}")
            return jsonify({
                'error': '未找到该手机号的验证请求，请先发送验证码',
                'code': 'NOT_FOUND'
            }), 404
        
        code_data = verification_codes[phone]
        
        # Check if code has expired
        if datetime.now() > code_data['expiry']:
            app.logger.warning(f"[Auth] Verification code expired for {phone}")
            # Remove expired code
            del verification_codes[phone]
            return jsonify({
                'error': '验证码已过期，请重新获取验证码',
                'code': 'EXPIRED'
            }), 401
        
        # Check if too many attempts
        if code_data['attempts'] >= 3:
            app.logger.warning(f"[Auth] Too many attempts for {phone}")
            del verification_codes[phone]
            return jsonify({
                'error': '验证码尝试次数过多，请重新获取验证码',
                'code': 'TOO_MANY_ATTEMPTS'
            }), 401
        
        # Verify code
        if token != code_data['code']:
            code_data['attempts'] += 1
            app.logger.warning(f"[Auth] Invalid code for {phone}, attempt {code_data['attempts']}/3")
            return jsonify({
                'error': f'验证码无效，还剩 {3 - code_data["attempts"]} 次尝试机会',
                'code': 'INVALID_CODE',
                'attempts_left': 3 - code_data['attempts']
            }), 401
        
        # Code is valid, remove it from storage
        del verification_codes[phone]
        
        app.logger.info(f"[Auth] Verification successful for {phone}")
        
        # Generate user ID and token
        user_id = f"user_{phone.replace('+', '_')}_{uuid.uuid4().hex[:8]}"
        access_token = f"token_{user_id}_{uuid.uuid4().hex}"
        
        # Check if user exists in our users table
        try:
            client = get_supabase_client(use_service_role=True)
            users_response = client.table('users').select('*').eq('phone', phone).execute()
            
            if not users_response.data:
                # Create new user
                new_user = {
                    'id': user_id,
                    'phone': phone,
                    'remaining_tasks': 10,
                    'total_tasks_used': 0,
                    'is_active': True
                }
                create_response = client.table('users').insert(new_user).execute()
                user_info = create_response.data[0]
                safe_log(f"[Auth] New user created: {user_id}")
            else:
                user_info = users_response.data[0]
                user_id = user_info['id']  # Use existing user ID
                safe_log(f"[Auth] Existing user logged in: {user_id}")
        except Exception as db_error:
            # If database table doesn't exist, create a mock user info
            app.logger.warning(f"[Auth] Database table 'users' not found, using mock user info: {db_error}")
            user_info = {
                'id': user_id,
                'phone': phone,
                'remaining_tasks': 10,
                'total_tasks_used': 0
            }
        
        # Store token in active_tokens cache
        active_tokens[access_token] = user_info
        
        # Admin accounts get unlimited task indicator
        remaining = -1 if is_admin(user_info) else user_info['remaining_tasks']
        
        # Return user info and token
        return jsonify({
            'success': True,
            'token': access_token,
            'user': {
                'id': user_info['id'],
                'phone': user_info['phone'],
                'remaining_tasks': remaining,
                'total_tasks_used': user_info['total_tasks_used']
            },
            'dev_mode': False
        })
        
    except Exception as e:
        import traceback
        error_details = traceback.format_exc()
        app.logger.error(f"[Auth] Error verifying code: {e}\n{error_details}")
        # 固定文案，不回显内部异常文本
        return jsonify({
            'error': '验证失败，请稍后重试',
            'code': 'SERVER_ERROR'
        }), 500


@app.route('/api/auth/logout', methods=['POST'])
def logout():
    """
    Logout user
    
    Request headers:
    Authorization: Bearer <token>
    
    Response:
    {
        "success": true,
        "message": "Logged out successfully"
    }
    """
    try:
        token = request.headers.get('Authorization', '').replace('Bearer ', '')
        
        if not token:
            return jsonify({'error': 'No token provided'}), 400
        
        # 只撤销能解析出用户的 token：伪造 / 已失效 token 仍然幂等返回成功，
        # 但不写名单，避免不登录就能撑大撤销名单
        if get_user_from_token(token):
            _revoke_token(token)
        active_tokens.pop(token, None)
        
        # Revoke session with Supabase Auth (for JWT tokens)
        if token.startswith('eyJ'):
            try:
                client = get_supabase_client(token)
                client.auth.sign_out()
            except Exception:
                pass
        
        return jsonify({
            'success': True,
            'message': 'Logged out successfully'
        })
    
    except Exception as e:
        app.logger.error(f"Error logging out: {e}")
        return jsonify({'error': 'Logout failed. Please try again later.'}), 500


@app.route('/api/user/status', methods=['GET'])
def get_user_status():
    """
    Get user status (remaining tasks, etc.)
    
    Request headers:
    Authorization: Bearer <token>
    
    Response:
    {
        "success": true,
        "user": {
            "id": "user-uuid",
            "phone": "+8613800138000",
            "remaining_tasks": 10,
            "total_tasks_used": 0
        }
    }
    """
    try:
        token = request.headers.get('Authorization', '').replace('Bearer ', '')
        
        if not token:
            return jsonify({'error': 'No token provided'}), 400
        
        user_info = get_user_from_token(token)
        
        if not user_info:
            return jsonify({'error': 'Invalid token'}), 401
        
        # Admin accounts get unlimited task indicator
        remaining = -1 if is_admin(user_info) else user_info['remaining_tasks']
        
        return jsonify({
            'success': True,
            'user': {
                'id': user_info['id'],
                'phone': user_info['phone'],
                'remaining_tasks': remaining,
                'total_tasks_used': user_info['total_tasks_used']
            }
        })
    
    except Exception as e:
        app.logger.error(f"Error getting user status: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/user/skills', methods=['GET'])
def get_user_skills():
    """
    Get user's skill list
    
    Request headers:
    Authorization: Bearer <token>
    
    Response:
    {
        "success": true,
        "skills": [
            {
                "id": 1,
                "job_id": "xxx",
                "pdf_name": "test.pdf",
                "skills_count": 10,
                "status": "completed",
                "created_at": "2024-01-01T00:00:00Z"
            }
        ]
    }
    """
    try:
        token = request.headers.get('Authorization', '').replace('Bearer ', '')
        
        if not token:
            return jsonify({'error': 'No token provided'}), 400
        
        user_info = get_user_from_token(token)
        
        if not user_info:
            return jsonify({'error': 'Invalid token'}), 401
        
        user_id = user_info['id']
        
        # Get completed skills from database
        client = get_supabase_client(use_service_role=True)
        # 显式列：storage key 只供服务端 enrich 使用，不对前端回传（响应另有白名单）。
        skills_response = client.table('user_skills').select(
            'id, job_id, pdf_name, skills_count, skills_data, status, '
            'metadata_storage_key, created_at'
        ).eq('user_id', user_id).order('created_at', desc=True).execute()
        
        # Enrich skills data: if skills_data is null but S3 metadata key exists, try to load from S3
        skills_list = skills_response.data or []
        for skill in skills_list:
            # 只有 completed 行才回填：删除/停止留下的终态行刻意清空过 skills_data，
            # 不能靠保留的 metadata key 把内容复活（评审 P2-1）。
            if (skill.get('status') == 'completed'
                    and not skill.get('skills_data')
                    and skill.get('metadata_storage_key')):
                try:
                    s3_metadata = read_metadata_from_s3(skill['metadata_storage_key'])
                    if s3_metadata:
                        skill['skills_data'] = s3_metadata
                        # Update database record for future queries
                        client.table('user_skills').update({
                            'skills_data': s3_metadata
                        }).eq('job_id', skill['job_id']).execute()
                        safe_log(f"[Skills] Restored skills_data from S3 for job {skill['job_id']}")
                except Exception as e:
                    safe_log(f"[Skills] Failed to restore skills_data from S3: {e}")
        
        # Fix pdf_name for old records where secure_filename stripped Chinese characters
        for skill in skills_list:
            raw_name = (skill.get('pdf_name') or '').strip()
            # If pdf_name is just a file extension (e.g. "pdf", "epub"), try to recover from skills_data
            if raw_name.lower() in ('pdf', 'epub', '') and skill.get('skills_data'):
                try:
                    sd = skill['skills_data'] if isinstance(skill['skills_data'], dict) else json.loads(skill['skills_data'])
                    # Only recover pdf_name from skills_data if it's still the broken "pdf" value
                    if skill['pdf_name'] in ('pdf', 'epub', 'PDF', 'EPUB', ''):
                        first_skill = (sd.get('skills') or [{}])[0]
                        if first_skill.get('name'):
                            skill['pdf_name'] = first_skill['name']
                except (json.JSONDecodeError, IndexError, KeyError):
                    pass

        # Also include in-flight and terminated jobs from memory that are not yet
        # in database. stopped / failed 都是终态：内存里可能还没落库（落库失败/
        # legacy 任务），但这些任务不能立刻从列表里消失。
        completed_job_ids = {s['job_id'] for s in skills_list}
        for job_id, job_data in job_store.list_jobs().items():
            if (job_data.get('user_id') == user_id and 
                job_id not in completed_job_ids and
                job_data.get('status') in ('processing', 'pending', 'queued', 'stopped', 'failed')):
                skills_list.append({
                    'job_id': job_id,
                    'pdf_name': job_data.get('original_filename', os.path.basename(job_data.get('filename', ''))),
                    'skills_count': 0,
                    'status': job_data.get('status', 'processing'),
                    'progress': job_data.get('progress', 0),
                    'current_step': job_data.get('current_step', ''),
                    'created_at': job_data.get('created_at', ''),
                })
        
        # 对外字段白名单：三个 storage key（zip / metadata / original_file）不外泄，
        # 也避免 select('*') 把以后新增的内部列被动带出去。
        public_fields = (
            'id', 'job_id', 'pdf_name', 'skills_count', 'skills_data',
            'status', 'progress', 'current_step', 'created_at',
        )
        skills_list = [
            {key: row[key] for key in public_fields if key in row}
            for row in skills_list
        ]

        return jsonify({
            'success': True,
            'skills': skills_list
        })
    
    except Exception as e:
        app.logger.error(f"Error getting user skills: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/featured-skills', methods=['GET'])
def get_featured_skills():
    """
    Get featured skills for homepage preview.
    Returns up to 6 skills from completed jobs.
    If user is authenticated, return their skills first;
    otherwise, return any available completed skills.
    """
    try:
        limit = int(request.args.get('limit', 6))
        featured = []
        
        # Try to get user-specific skills first
        user_id = None
        auth_header = request.headers.get('Authorization', '')
        token = auth_header.replace('Bearer ', '') if auth_header.startswith('Bearer ') else ''
        if token:
            user_info = get_user_from_token(token)
            if user_info:
                user_id = user_info.get('id')
        
        # Query completed skills from database
        supabase = get_supabase_client(use_service_role=True)
        
        if user_id:
            # User's own skills first
            result = supabase.table('user_skills').select(
                'job_id, pdf_name, skills_count, skills_data, created_at'
            ).eq('user_id', user_id).eq('status', 'completed').order('created_at', desc=True).limit(limit).execute()
        else:
            # Any available completed skills for anonymous users
            result = supabase.table('user_skills').select(
                'job_id, pdf_name, skills_count, skills_data, created_at'
            ).eq('status', 'completed').order('created_at', desc=True).limit(limit).execute()
        
        for row in result.data:
            skills_data = row.get('skills_data', {})
            if not skills_data:
                # Try to read from S3
                if row.get('metadata_storage_key'):
                    skills_data = read_metadata_from_s3(row['metadata_storage_key']) or {}
            
            skills_list = skills_data.get('skills', [])
            source_name = row.get('pdf_name', '')
            
            for skill in skills_list:
                if len(featured) >= limit:
                    break
                featured.append({
                    'skill_id': skill.get('skill_id', ''),
                    'name': skill.get('name', ''),
                    'description': skill.get('description', ''),
                    'source': source_name,
                })
        
        return jsonify({
            'success': True,
            'skills': featured
        })
    
    except Exception as e:
        safe_log(f"Error getting featured skills: {e}")
        return jsonify({'success': True, 'skills': []})


if __name__ == '__main__':
    # 启动自检信息必须可见：Flask 默认 logger 继承 root 的 WARNING 级别会吞掉 INFO
    app.logger.setLevel(logging.INFO)
    safe_log("=" * 60)
    safe_log("PDF2Skills Web Application")
    safe_log("=" * 60)
    safe_log(f"Upload folder: {UPLOAD_FOLDER}")
    safe_log(f"Output folder: {OUTPUT_FOLDER}")
    safe_log(f"DEV_MODE: {'ON' if DEV_MODE else 'OFF'}")
    safe_log(
        f"ADMIN_PHONES: {'configured' if ADMIN_PHONES else 'not configured (no admin account)'}"
    )
    safe_log("Starting server on http://localhost:5000")
    safe_log("=" * 60)

    app.run(host='0.0.0.0', port=5000, debug=False)
