# -*- coding: utf-8 -*-
"""生成 ASR 验证用的中文会议语音样本（Windows SAPI 离线合成）。

为什么需要：验证「录音上传 -> 转写 -> 任务抽取」整条链路时，需要一段
内容确定、可复现的会议语音。用系统自带中文语音（Microsoft Huihui）
离线合成，不依赖外网。

用法（工程根目录）：
    .venv\\Scripts\\python.exe -X utf8 scripts/make_test_audio.py
产出：tests/samples/verify_meeting.wav（约 25 秒，16bit 单声道）
"""
from __future__ import annotations

import os
import wave

OUT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                   "tests", "samples", "verify_meeting.wav")

TEXT = (
    "新品发布会筹备会议现在开始。"
    "第一件事，张伟负责主视觉设计稿，九月十八日前给出初稿。"
    "第二件事，林悦跟进场地报价对比，本周五下班前反馈。"
    "第三件事，郑凯对接直播服务商，九月二十日前完成合同签订。"
)


def main() -> int:
    try:
        import pyttsx3
    except ImportError:
        print("[跳过] 未安装 pyttsx3，无法合成测试语音。")
        print("       安装：.venv\\Scripts\\python.exe -m pip install pyttsx3 pywin32")
        print("       已有样本也可继续用：tests/samples/asr_test.wav")
        return 1

    engine = pyttsx3.init("sapi5")
    picked = None
    for v in engine.getProperty("voices"):
        if "Chinese" in v.name or "Huihui" in v.name:
            engine.setProperty("voice", v.id)
            picked = v.name
            break
    if not picked:
        print("[警告] 系统无中文语音，转写结果可能不可用。")
    else:
        print(f"[OK] 使用语音：{picked}")

    engine.setProperty("rate", 150)
    engine.save_to_file(TEXT, OUT)
    engine.runAndWait()

    if os.path.exists(OUT) and os.path.getsize(OUT) > 1000:
        with wave.open(OUT) as w:
            print(f"[OK] 已生成 {OUT}\n"
                  f"     {os.path.getsize(OUT):,} bytes | {w.getnchannels()}ch "
                  f"{w.getframerate()}Hz {w.getnframes() / w.getframerate():.1f}s")
        print(f"     内容：{TEXT}")
        return 0
    print("[失败] 未生成有效音频文件。")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
