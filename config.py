# -*- coding: utf-8 -*-
"""配置读取：.env -> os.environ（缺失时用默认值）。

对应 V2.1 §3 config.py / 防坑 C16/C17/C18。
规则：
- 无 API key 且未强制 MOCK_MODE=false -> 自动进入 MOCK 模式（本地确定性规则抽取），保证开箱可跑。
- .env 用 python-dotenv 读取；若未安装则用内置兜底解析，避免启动失败。
"""
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent


def _load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    try:
        from dotenv import load_dotenv

        load_dotenv(path, override=False)
    except Exception:
        # 兜底：极简 key=value 解析（不覆盖已存在的环境变量）
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            key, val = key.strip(), val.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = val


_load_dotenv(BASE_DIR / ".env")


def _get(key: str, default: str = "") -> str:
    return os.environ.get(key, default).strip()


API_KEY = _get("DEEPSEEK_API_KEY")
LLM_BASE_URL = _get("LLM_BASE_URL", "https://api.deepseek.com").rstrip("/")
LLM_MODEL = _get("LLM_MODEL", "deepseek-chat")

mock_env = _get("MOCK_MODE").lower()
if mock_env in ("1", "true", "yes", "on"):
    MOCK_MODE = True
elif mock_env in ("0", "false", "no", "off"):
    MOCK_MODE = False
else:
    # 未显式声明：有 key 走真实模型，无 key 走 MOCK（开箱可跑）
    MOCK_MODE = not bool(API_KEY)

HOST = _get("HOST", "127.0.0.1")
try:
    PORT = int(_get("PORT", "8765"))
except ValueError:
    PORT = 8765

DB_PATH = Path(_get("DB_PATH")) if _get("DB_PATH") else BASE_DIR / "data" / "tracker.db"

# 输入/日志防护（防坑 C11/C12）
MAX_TEXT_LEN = 20000            # 超过则前端/后端提示截断处理
AUDIT_DETAIL_MAX = 4000         # audit_log.detail 截断上限（防单表膨胀）
PROMPT_VER = "meeting_extract_v2.3"

# --- LLM 调用 ---
# 超时此前硬编码 120s。实测慢速通道（第三方代理）单次最简请求就要 48-65s，
# 完整抽取 prompt 更久，120s 会被击穿并把「通道慢」误报成系统故障。
# 这里改成可配置；慢速通道在 .env 调大即可，代码不用动。
try:
    LLM_TIMEOUT = int(_get("LLM_TIMEOUT", "180"))
except ValueError:
    LLM_TIMEOUT = 180

# 连接超时与读取超时分离。单值 timeout 在「网关 TCP 可连但永不响应」时，
# 连接阶段也要白等一整个 read 周期（实测 180s 起）。connect 短、read 长。
try:
    LLM_CONNECT_TIMEOUT = int(_get("LLM_CONNECT_TIMEOUT", "10"))
except ValueError:
    LLM_CONNECT_TIMEOUT = 10

# 显式指定输出上限。不指定时服务端默认上限可能截断长会议的抽取 JSON，
# 表现为 json 解析失败（finish_reason=length），排查极易被误导到格式问题上。
# 2026-09-17 实测（2930 字中文纪要）：4096 -> 2/2 失败（empty_output /
# finish_reason=length）；8192 -> 1/2；16384 -> 2/2 且抽取 8 条任务质量良好。
# 原默认 4096 偏低，是本轮「抽取异常」的第二个独立根因，故抬到 16384。
try:
    LLM_MAX_TOKENS = int(_get("LLM_MAX_TOKENS", "16384"))
except ValueError:
    LLM_MAX_TOKENS = 16384

# 长会议抽取「输出不被截断」的实测安全下限（2026-09-17 见上）。
# 仅用于设置页/健康检查给出风险告警，**不是硬闸门** ——
# 不同模型输出上限不同，这里只表达「低于此值大概率被截断」。
LLM_MAX_TOKENS_SAFE = 16384

# 设置页可填范围。下限保证再小也够返回结构化 JSON 骨架；
# 上限对齐当前主流模型的输出天花板，再大只是徒增被网关拒绝的概率。
# 这两个值是**校验边界**，不是推荐值 —— 推荐值是上面的 LLM_MAX_TOKENS_SAFE。
_LLM_MAX_TOKENS_MIN = 256
_LLM_MAX_TOKENS_MAX = 128000

# 失败重试次数（不含首次）。4xx 属客户端错误，一律不重试。
try:
    LLM_MAX_RETRIES = int(_get("LLM_MAX_RETRIES", "1"))
except ValueError:
    LLM_MAX_RETRIES = 1

# 重试退避基数（秒），按 基数x第几次 递增，避免连续冲击不稳定的上游。
try:
    LLM_RETRY_BACKOFF = float(_get("LLM_RETRY_BACKOFF", "1.5"))
except ValueError:
    LLM_RETRY_BACKOFF = 1.5

# LLM 失败后是否降级到内置确定性规则引擎（core/llm_client.mock_extract）。
# true（默认）：保证链路始终可用，产出显式标注 mode=local_fallback 并提示人工复核；
# false：严格模式，失败即失败（需要 100% 真实模型的场景）。
_fb = _get("LLM_FALLBACK", "true").lower()
LLM_FALLBACK = _fb not in ("0", "false", "no", "off")

# --- V9：LLM 熔断器 ---
# 2026-09-16 实测：上游代理 /v1/models 0.13s 返回 200，而 /chat/completions
# 连 max_tokens=3 的最小请求都连续 3 次 25s 超时、流式同样挂死 —— 通道是「死了」
# 而不是「抖动」。通道本身不可修，但「每次抽取都干等满 read timeout 才降级」
# 是本项目可修的：用户白等 3 分钟、连续导入 10 场会议白等 30 分钟、
# 上游恢复了也无从知晓。
#
# 熔断策略：连续 N 次「上游不可用」后打开熔断，冷却期内抽取**不再发起 HTTP
# 请求**，直接走本地降级（即时返回）；冷却结束进入半开，先用极小探针探测，
# 通过才放行真实请求，失败则冷却翻倍（上限 COOLDOWN_MAX）。
# 4xx / 解析失败 / 空输出 属确定性失败，**不计入**熔断 —— 否则 key 失效会让
# 整条通道被熔断，用户改完配置还得等冷却。
_bk = _get("LLM_BREAKER", "true").lower()
LLM_BREAKER = _bk not in ("0", "false", "no", "off")

try:
    LLM_BREAKER_THRESHOLD = int(_get("LLM_BREAKER_THRESHOLD", "2"))
except ValueError:
    LLM_BREAKER_THRESHOLD = 2

try:
    LLM_BREAKER_COOLDOWN = float(_get("LLM_BREAKER_COOLDOWN", "60"))
except ValueError:
    LLM_BREAKER_COOLDOWN = 60.0

try:
    LLM_BREAKER_COOLDOWN_MAX = float(_get("LLM_BREAKER_COOLDOWN_MAX", "600"))
except ValueError:
    LLM_BREAKER_COOLDOWN_MAX = 600.0

# 半开探针的读取超时：探针只是判断「上游活没活」，用不着等完整生成周期。
# 15s 偏长：上游挂死时冷却到期后的那次抽取要空等满 15s 才降级（实测 15.12s）。
# 探针是 max_tokens=1 的极小请求，网关正常时 0.2s 即返回（实测 0.19s），
# 故收到 8s —— 既覆盖正常抖动，又把挂死场景的等待砍掉近一半。
try:
    LLM_BREAKER_PROBE_TIMEOUT = int(_get("LLM_BREAKER_PROBE_TIMEOUT", "8"))
except ValueError:
    LLM_BREAKER_PROBE_TIMEOUT = 8


# --- V3：ASR 转写 ---
ASR_MODEL = _get("ASR_MODEL", "small")          # faster-whisper/openai-whisper 模型尺寸
ASR_API_URL = _get("ASR_API_URL")               # 商用 ASR（OpenAI 兼容 /transcriptions），留空则用本地引擎
ASR_API_KEY = _get("ASR_API_KEY")

# --- V3：提醒 ---
PUBLIC_BASE = _get("PUBLIC_BASE", "http://127.0.0.1:8765")

# P0 显性化：回执/按钮链接若指向回环地址，群成员与外部收件人必然打不开。
# 修复路径：在 .env 配 PUBLIC_BASE=http://<局域网IP或域名>:8765 后重启。
def _is_loopback_base(base: str) -> bool:
    base = (base or "").lower()
    return any(h in base for h in ("//127.0.0.1", "//localhost", "//[::1]"))

PUBLIC_BASE_IS_LOCAL = _is_loopback_base(PUBLIC_BASE)

LOG_DIR = BASE_DIR / "logs"
BACKUP_DIR = BASE_DIR / "data" / "backups"

# --- V4.1：设置页「模型 / API」运行时覆盖 ---
# 存储在 DB settings 表（app 启动/首请求时加载，PUT /api/settings 时热更新）。
# llm_client / asr 均在调用时读取本模块属性，改属性即对后续请求生效。
_runtime = {"llm_mode": ""}          # ''=auto（默认）| 'real' | 'mock'
_ENV_DEFAULT_API_KEY = API_KEY
_ENV_DEFAULT_BASE_URL = LLM_BASE_URL
_ENV_DEFAULT_MODEL = LLM_MODEL
_ENV_DEFAULT_ASR_URL = ASR_API_URL
_ENV_DEFAULT_ASR_KEY = ASR_API_KEY
_ENV_DEFAULT_ASR_MODEL = ASR_MODEL


def _recompute_mock() -> None:
    global MOCK_MODE
    mode = _runtime.get("llm_mode") or "auto"
    if mode == "mock":
        MOCK_MODE = True
    elif mode == "real":
        MOCK_MODE = False
    else:
        # auto：有 key 走真实模型，无 key 走 MOCK（与 .env 初始规则一致）
        MOCK_MODE = not bool(API_KEY)


def llm_mode() -> str:
    """当前模式选择：auto（默认）/ real / mock。"""
    return _runtime.get("llm_mode") or "auto"


def apply_llm_settings(api_key=None, base_url=None, model=None, mode=None) -> None:
    """None=不变；空串=恢复部署时 .env 默认（key 空串=回退 env key）。

    掩码（含 •）由调用方（app.put_settings）挡下，不会传到这里。
    """
    global API_KEY, LLM_BASE_URL, LLM_MODEL, MOCK_MODE
    if api_key is not None:
        API_KEY = api_key or _ENV_DEFAULT_API_KEY
    if base_url is not None:
        LLM_BASE_URL = (base_url or _ENV_DEFAULT_BASE_URL).rstrip("/")
    if model is not None:
        LLM_MODEL = model or _ENV_DEFAULT_MODEL
    if mode in ("auto", "real", "mock", ""):
        _runtime["llm_mode"] = mode
    _recompute_mock()


def apply_llm_resilience(timeout=None, fallback=None,
                         max_tokens=None) -> None:
    """运行时覆盖 LLM 韧性参数（None = 不变）。

    用途：网关变慢时可临时调大 timeout 而不必改代码重启；恢复后调回。
    fallback=False 即严格模式（失败不降级，用于需要 100% 真实模型的场景）。
    max_tokens：输出上限。长会议抽取的输出 JSON 随纪要长度增长，上限过低
    会被服务端**截断成非 JSON**（finish_reason=length），表现为「解析失败」
    极易被误判成格式问题，故允许在线调整而不必改文件重启。
    """
    global LLM_TIMEOUT, LLM_FALLBACK, LLM_MAX_TOKENS
    if timeout is not None:
        try:
            v = int(timeout)
        except (TypeError, ValueError):
            v = None
        if v is not None:
            LLM_TIMEOUT = max(5, min(1800, v))
    if max_tokens is not None:
        try:
            mt = int(max_tokens)
        except (TypeError, ValueError):
            mt = None
        if mt is not None:
            LLM_MAX_TOKENS = max(_LLM_MAX_TOKENS_MIN,
                                 min(_LLM_MAX_TOKENS_MAX, mt))
    if fallback is not None:
        LLM_FALLBACK = bool(fallback)


def apply_asr_settings(api_url=None, api_key=None, model=None) -> None:
    """None=不变；空串=恢复部署时 .env 默认。"""
    global ASR_API_URL, ASR_API_KEY, ASR_MODEL
    if api_url is not None:
        ASR_API_URL = api_url or _ENV_DEFAULT_ASR_URL
    if api_key is not None:
        ASR_API_KEY = api_key or _ENV_DEFAULT_ASR_KEY
    if model is not None:
        ASR_MODEL = model or _ENV_DEFAULT_ASR_MODEL


# 时间默认：解析失败/缺省时用于 remind 的"现在"取真实当前时间，测试可注入
