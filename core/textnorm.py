# -*- coding: utf-8 -*-
"""统一文本归一：全角 -> 半角 + 去除全部空白。

背景：extractor/validator/person_matcher/time_parser 曾各持一份 _norm 拷贝，
其中 person_matcher 与 time_parser 的全角判断误写为链式比较
    code == 0xFF01 <= code <= 0xFF5E
（Python 语义等价于 (code==0xFF01) and (0xFF01<=code) and (code<=0xFF5E)，
即仅当 code 恰为 0xFF01 时才归一），导致全角字母/数字/标点归一整体失效。
现收敛为单一实现，四处统一引用。
"""
from __future__ import annotations

_STRIP_WS = str.maketrans("", "", " \t\r\n\u3000")


def norm_text(s) -> str:
    """全角 ASCII 字符转半角，并去除所有空白字符。None/空安全。"""
    out = []
    for ch in str(s or ""):
        code = ord(ch)
        if 0xFF01 <= code <= 0xFF5E:
            out.append(chr(code - 0xFEE0))
        else:
            out.append(ch)
    return "".join(out).translate(_STRIP_WS)
