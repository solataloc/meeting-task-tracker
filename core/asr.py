# -*- coding: utf-8 -*-
# V17D-PLAIN-WORDING: 面向用户的文案改为通俗书面语（2026-09-28）
"""ASR 转写引擎（可插拔）。

设计原则（对应 V3 §5）：
1. 引擎探测顺序：本地离线优先（faster-whisper > openai-whisper > funasr > whisper CLI），
   其次商用 HTTP 接口（需显式配置 ASR_API_URL）。
2. 无可用引擎 -> 抛出 AsrError(reason='asr_no_engine') 并附安装指引，
   **严禁假装转写成功**（静默失败即事故）。
3. 转写在后台线程执行，进度可轮询，不占用 Web 请求线程。
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
import threading
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path

import config

# 模型下载走国内镜像（仅影响首次模型下载；已显式设置的用户环境不被覆盖）
os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")

MAX_AUDIO_BYTES = 500 * 1024 * 1024      # 500MB
ALLOWED_EXT = {".mp3", ".wav", ".m4a", ".flac", ".ogg", ".mp4", ".webm"}
AUDIO_DIR = Path(config.BASE_DIR) / "data" / "audio"
KEEP_DAYS = 30

INSTALL_GUIDE = (
    "未检测到可用的本地转写引擎。任选其一安装后重启服务即可（音频全程在本机处理）："
    " pip install faster-whisper  或  pip install openai-whisper  或  pip install funasr"
)


class AsrError(Exception):
    def __init__(self, reason: str, guide: str = ""):
        super().__init__(reason)
        self.reason = reason
        self.guide = guide


# ---------------------------------------------------------------------------
# 引擎探测
# ---------------------------------------------------------------------------
def _has_module(name: str) -> bool:
    try:
        __import__(name)
        return True
    except Exception:
        return False


def detect_engines() -> list[dict]:
    """返回可用引擎列表（按优先级）。"""
    found = []
    if _has_module("faster_whisper"):
        found.append({"engine": "faster-whisper", "offline": True})
    if _has_module("whisper"):
        found.append({"engine": "openai-whisper", "offline": True})
    if _has_module("funasr"):
        found.append({"engine": "funasr", "offline": True})
    if shutil.which("whisper"):
        found.append({"engine": "whisper-cli", "offline": True})
    if getattr(config, "ASR_API_URL", ""):
        found.append({"engine": "asr-http", "offline": False})
    return found


def default_engine() -> str:
    engines = detect_engines()
    return engines[0]["engine"] if engines else ""


# ---------------------------------------------------------------------------
# 任务管理
# ---------------------------------------------------------------------------
_JOBS: dict[str, dict] = {}
_LOCK = threading.Lock()

# 模型单例缓存：同一引擎同一尺寸只加载一次（冷加载可达数十秒，逐任务重载是纯浪费）
_MODEL_CACHE: dict = {}
_MODEL_LOCK = threading.Lock()
_RUN_LOCK = threading.Lock()      # 同一时刻只跑一路本地转写，防 CPU/内存打爆


def _get_faster_whisper_model():
    from faster_whisper import WhisperModel
    key = f"fw:{config.ASR_MODEL}"
    with _MODEL_LOCK:
        if key not in _MODEL_CACHE:
            _MODEL_CACHE[key] = WhisperModel(config.ASR_MODEL,
                                             device="cpu", compute_type="int8")
        return _MODEL_CACHE[key]


def _get_openai_whisper_model():
    import whisper
    key = f"ow:{config.ASR_MODEL}"
    with _MODEL_LOCK:
        if key not in _MODEL_CACHE:
            _MODEL_CACHE[key] = whisper.load_model(config.ASR_MODEL)
        return _MODEL_CACHE[key]


# 模型文件损坏特征 -> 给出可执行的清理指引，而不是让用户面对裸报错
def _model_corrupt_guide() -> str:
    cache = Path.home() / ".cache" / "huggingface" / "hub"
    return ("本地模型文件损坏（下载中断或磁盘异常）。修复办法：删掉下面这个目录再重试，会自动重新下载："
            f"{cache} 下 models--Systran--faster-whisper-* 文件夹；"
            "或执行 python -c \"from huggingface_hub import scan_cache_dir; print(scan_cache_dir())\" 查看占用。")


def _raise_if_model_corrupt(e: Exception) -> None:
    low = str(e).lower()
    if "incomplete" in low or "corrupt" in low or "truncated" in low:
        raise AsrError("asr_model_corrupted", _model_corrupt_guide()) from e


def ensure_dirs() -> Path:
    AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    return AUDIO_DIR


def cleanup_old_audio() -> int:
    """按保留天数清理历史音频，返回删除数量。"""
    if not AUDIO_DIR.exists():
        return 0
    cutoff = time.time() - KEEP_DAYS * 86400
    removed = 0
    for p in AUDIO_DIR.iterdir():
        if p.is_file() and p.stat().st_mtime < cutoff:
            try:
                p.unlink()
                removed += 1
            except OSError as e:
                # 此前静默 pass：删不掉的文件会一直堆着，磁盘涨满却查无记录。
                logging.warning("音频清理失败（%s）：%s", p.name, e)
    return removed


def validate_file(filename: str, size: int) -> None:
    ext = Path(filename or "").suffix.lower()
    if ext not in ALLOWED_EXT:
        raise AsrError("asr_unsupported_format",
                       f"仅支持 {''.join(sorted(ALLOWED_EXT))}，当前为 {ext or '未知'}。")
    if size and size > MAX_AUDIO_BYTES:
        raise AsrError("asr_file_too_large", "单文件上限 500MB，请先压缩或分片。")


_MAGIC_SIGNATURES = [
    (b"ID3", 0),                    # MP3 带 ID3 头
    (b"RIFF", 0),                   # WAV
    (b"fLaC", 0),                   # FLAC
    (b"OggS", 0),                   # OGG
    (b"ftyp", 4),                   # MP4/M4A 容器
    (b"\x1a\x45\xdf\xa3", 0),   # WebM/MKV
]


def _verify_magic(file_bytes: bytes) -> None:
    """魔数校验：拦截改后缀的非音频文件（如 .txt 改 .mp3），
    避免错误在转写引擎深处才暴露成难懂的 asr_failed。"""
    head = file_bytes[:16]
    for sig, off in _MAGIC_SIGNATURES:
        chunk = head[off:off + len(sig)]
        if len(chunk) >= len(sig) and chunk == sig:
            return
    if len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0:
        return                                          # 裸 MP3 帧
    raise AsrError("asr_invalid_audio",
                   "文件内容与其扩展名不符（可能仅修改了后缀名），请上传原始音频文件。")


def create_job(file_bytes: bytes, filename: str) -> dict:
    """落盘音频并登记转写任务（后台线程执行）。"""
    validate_file(filename, len(file_bytes))
    _verify_magic(file_bytes[:64])
    ensure_dirs()
    job_id = uuid.uuid4().hex[:12]
    safe = "".join(c for c in Path(filename).name if c not in '\\/:*?"<>|')[:80]
    path = AUDIO_DIR / f"{job_id}_{safe}"
    path.write_bytes(file_bytes)

    job = {
        "job_id": job_id, "state": "running", "progress": 5,
        "message": "已接收文件，准备转写", "engine": default_engine(),
        "text": "", "error": "", "guide": "", "file": str(path),
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    with _LOCK:
        _JOBS[job_id] = job

    if not job["engine"]:
        job.update(state="error", progress=100, error="asr_no_engine", guide=INSTALL_GUIDE)
        return job

    threading.Thread(target=_run_job, args=(job_id,), daemon=True).start()
    return job


def get_job(job_id: str) -> dict | None:
    with _LOCK:
        return _JOBS.get(job_id)


def _set(job_id: str, **kw) -> None:
    with _LOCK:
        job = _JOBS.get(job_id)
        if job:
            job.update(kw)


# ---------------------------------------------------------------------------
# 文本后处理：繁体 -> 简体
# ---------------------------------------------------------------------------
# whisper 系列引擎对中文默认倾向输出繁体（实测 faster-whisper small 对普通话
# 音频 100% 输出繁体）。若不归一，转写文本里的「張偉」匹配不上通讯录里的
# 「张伟」，抽取出来的任务负责人会全部落空——属于功能性缺陷，不是显示问题。
# 归一放在引擎统一出口，一处覆盖全部引擎。
_ZH_PROMPT = "以下是普通话会议内容，请用简体中文转写。"

_OPENCC = None
_OPENCC_TRIED = False

# whisper 会输出竖排/变体标点（如 U+FE50 小逗号），统一成标准中文标点
_PUNCT_FIX = {
    chr(0xFE50): "，", chr(0xFE51): "、", chr(0xFE52): "。",
    chr(0xFE54): "；", chr(0xFE55): "：", chr(0xFE56): "？",
    chr(0xFE57): "！", chr(0xFF64): "、",
}


def _opencc_converter():
    """惰性加载 opencc；不可用时返回 None（走兜底表）。"""
    global _OPENCC, _OPENCC_TRIED
    if not _OPENCC_TRIED:
        _OPENCC_TRIED = True
        try:
            from opencc import OpenCC
            _OPENCC = OpenCC("t2s")
        except Exception:                                  # noqa: BLE001
            _OPENCC = None
    return _OPENCC


def to_simplified(text: str) -> str:
    """繁体转简体 + 变体标点归一。空值安全。"""
    if not text:
        return text
    out = text
    for bad, good in _PUNCT_FIX.items():
        if bad in out:
            out = out.replace(bad, good)
    cc = _opencc_converter()
    if cc is not None:
        return cc.convert(out)
    # 兜底：内置高频字表（覆盖会议/商务场景，见 core/t2s_fallback.py）
    try:
        from core.t2s_fallback import T2S_FALLBACK
    except Exception:                                      # noqa: BLE001
        return out
    return "".join(T2S_FALLBACK.get(ch, ch) for ch in out)


# ---------------------------------------------------------------------------
# 模型可用性校验（轻量：只查文件，不加载模型）
# ---------------------------------------------------------------------------
_REQUIRED_MODEL_FILES = ("model.bin", "config.json", "tokenizer.json", "vocabulary.txt")


def _hf_snapshot_dir(model_name: str):
    """定位 faster-whisper 模型的 HF 缓存 snapshot 目录，找不到返回 None。"""
    hub_env = os.environ.get("HF_HOME", "").strip()
    base = (Path(hub_env) / "hub") if hub_env else (Path.home() / ".cache" / "huggingface" / "hub")
    snaps = base / ("models--Systran--faster-whisper-" + str(model_name)) / "snapshots"
    if not snaps.is_dir():
        return None
    dirs = [d for d in snaps.iterdir() if d.is_dir()]
    return dirs[0] if dirs else None


def model_status() -> dict:
    """校验本地转写模型的真实可用性（不加载模型，毫秒级）。

    为什么需要：detect_engines 只判断模块能否 import。Windows 上 HF 缓存
    创建软链接失败会留下 0 字节的 model.bin，import 依然成功，健康检查报
    「引擎可用」，用户直到上传音频才看到报错——典型静默失败。
    只对 faster-whisper 做校验（其缓存布局可预测）；其余引擎无轻量手段，
    按可用处理，真出错时由转写任务给出带指引的错误。
    """
    engine = default_engine()
    if not engine:
        return {"engine": "", "ready": False, "reason": "asr_no_engine",
                "guide": INSTALL_GUIDE}
    if engine != "faster-whisper":
        return {"engine": engine, "ready": True, "reason": "", "guide": ""}
    snap = _hf_snapshot_dir(config.ASR_MODEL)
    if snap is None:
        return {"engine": engine, "ready": False, "reason": "asr_model_not_downloaded",
                "guide": f"转写模型 {config.ASR_MODEL} 尚未下载。首次转写会自动下载"
                         "（约 460MB，需联网）；也可预先执行 "
                         "python -c \"from faster_whisper import WhisperModel; "
                         f"WhisperModel('{config.ASR_MODEL}')\"" }
    bad = [n for n in _REQUIRED_MODEL_FILES
           if not (snap / n).exists() or (snap / n).stat().st_size == 0]
    if bad:
        return {"engine": engine, "ready": False, "reason": "asr_model_corrupted",
                "guide": _model_corrupt_guide() + " 缺失或为空：" + "、".join(bad)}
    return {"engine": engine, "ready": True, "reason": "", "guide": ""}


# ---------------------------------------------------------------------------
# 各引擎实现
# ---------------------------------------------------------------------------
def _run_job(job_id: str) -> None:
    job = get_job(job_id)
    if not job:
        return
    engine = job["engine"]
    try:
        if engine == "faster-whisper":
            text = _run_faster_whisper(job_id, job["file"])
        elif engine == "openai-whisper":
            text = _run_openai_whisper(job_id, job["file"])
        elif engine == "funasr":
            text = _run_funasr(job_id, job["file"])
        elif engine == "whisper-cli":
            text = _run_whisper_cli(job_id, job["file"])
        elif engine == "asr-http":
            text = _run_http(job_id, job["file"])
        else:
            raise AsrError("asr_no_engine", INSTALL_GUIDE)
    except AsrError as e:
        _set(job_id, state="error", progress=100, error=e.reason, guide=e.guide)
        return
    except Exception as e:                       # noqa: BLE001 - 归类后留痕，绝不静默
        _set(job_id, state="error", progress=100, error=f"asr_failed:{e}",
             guide="转写引擎执行异常，详情见服务日志。")
        return
    # 统一出口做简繁归一：whisper 默认输出繁体，会让负责人匹配全线失效
    _set(job_id, state="done", progress=100, message="转写完成",
         text=to_simplified(text or ""))


def _run_faster_whisper(job_id: str, path: str) -> str:
    _set(job_id, progress=15, message="正在加载模型（首次需下载，之后走缓存秒开）")
    try:
        model = _get_faster_whisper_model()
    except Exception as e:                              # noqa: BLE001
        _raise_if_model_corrupt(e)
        raise
    _set(job_id, progress=35, message="正在转写")
    try:
        with _RUN_LOCK:
            segments, _info = model.transcribe(path, language="zh", vad_filter=True,
                                               initial_prompt=_ZH_PROMPT)
            out = []
            for i, seg in enumerate(segments):
                out.append(seg.text.strip())
                if i % 10 == 0:
                    _set(job_id, progress=min(95, 35 + i // 2),
                         message=f"正在转写第 {i + 1} 段")
    except Exception as e:                              # noqa: BLE001
        _raise_if_model_corrupt(e)
        raise
    return "\n".join(x for x in out if x)


def _run_openai_whisper(job_id: str, path: str) -> str:
    _set(job_id, progress=15, message="正在加载模型（首次需下载，之后走缓存秒开）")
    model = _get_openai_whisper_model()
    _set(job_id, progress=40, message="正在转写")
    result = model.transcribe(path, language="zh",
                              initial_prompt=_ZH_PROMPT)
    return (result.get("text") or "").strip()


def _run_funasr(job_id: str, path: str) -> str:
    from funasr import AutoModel
    _set(job_id, progress=20, message="正在加载 Paraformer 模型")
    model = AutoModel(model="paraformer-zh", vad_model="fsmn-vad", punc_model="ct-punc")
    _set(job_id, progress=45, message="正在转写")
    res = model.generate(input=path, batch_size_s=300)
    if isinstance(res, list):
        return "\n".join(str(r.get("text", "")) for r in res if isinstance(r, dict))
    return str(res)


def _run_whisper_cli(job_id: str, path: str) -> str:
    _set(job_id, progress=30, message="正在调用 whisper 命令行")
    out_dir = Path(path).parent / ("cli_" + Path(path).stem)
    proc = subprocess.run(
        ["whisper", path, "--model", config.ASR_MODEL, "--language", "zh",
         "--initial_prompt", _ZH_PROMPT,
         "--output_format", "txt", "--output_dir", str(out_dir)],
        capture_output=True, timeout=3600)
    if proc.returncode != 0:
        raise AsrError("asr_cli_failed", proc.stderr.decode("utf-8", "ignore")[:300])
    txt_files = list(out_dir.glob("*.txt")) if out_dir.exists() else []
    if not txt_files:
        raise AsrError("asr_cli_no_output", "命令行未产出文本文件。")
    return txt_files[0].read_text(encoding="utf-8").strip()


def _run_http(job_id: str, path: str) -> str:
    """商用 ASR（OpenAI 兼容 /transcriptions 或自建网关）。需显式配置 ASR_API_URL。"""
    import requests
    _set(job_id, progress=30, message="正在上传到 ASR 接口")
    headers = {}
    if config.ASR_API_KEY:
        headers["Authorization"] = f"Bearer {config.ASR_API_KEY}"
    with open(path, "rb") as f:
        files = {"file": (Path(path).name, f)}
        data = {"model": config.ASR_MODEL}
        resp = requests.post(config.ASR_API_URL, headers=headers, files=files,
                             data=data, timeout=1800)
    if resp.status_code != 200:
        raise AsrError(f"asr_http_{resp.status_code}", resp.text[:300])
    try:
        return (resp.json().get("text") or "").strip()
    except ValueError:
        return resp.text.strip()
