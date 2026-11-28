"""このアシスタント自身とユーザーの呼び名。端末ごとにconfig.jsonの"identity"で上書きする。

同じコードで別のキャラ(別端末のクロワ等)を動かすため、プロンプトやログ見出しに
直書きしていた「リリ」「Rilin」「フミくん」はここから取る。プロンプト中では
<NAME>等のトークンで書き、fill()で置き換える(JSON例を含むプロンプトがあり
str.formatの{}とぶつかるため)。
"""
import re

import config

DEFAULTS = {
    "name": "リリン",  # 正式な呼び名
    "short_name": "リリ",  # 普段の呼ばれ方・一人称
    "call_names": ["リリ", "りり", "リリン"],  # 呼びかけ判定に使う
    "misheard_names": ["D", "ディー", "デー", "りり"],  # 音声認識で名前が化けやすい形
    "log_label": "Rilin",  # 会話ログの見出し(### HH:MM Rilin)
    "user_name": "フミ",
    "user_call": "フミくん",
}

USER_LABEL = "User"


def get() -> dict:
    return {**DEFAULTS, **config.load().get("identity", {})}


def fill(text: str, ident: dict = None) -> str:
    ident = ident or get()
    misheard = "".join(f"「{w}」" for w in ident["misheard_names"])
    for token, value in (
        ("<NAME>", ident["name"]),
        ("<SHORT>", ident["short_name"]),
        ("<USER_CALL>", ident["user_call"]),
        ("<USER>", ident["user_name"]),
        ("<MISHEARD1>", ident["misheard_names"][0] if ident["misheard_names"] else ident["short_name"]),
        ("<MISHEARD>", misheard),
    ):
        text = text.replace(token, value)
    return text


def entry_re() -> re.Pattern:
    """会話ログの見出し行。自分の見出しは端末ごとに違うため設定から組み立てる。"""
    return re.compile(rf"^### (\d\d:\d\d) ({USER_LABEL}|{re.escape(get()['log_label'])})$")


def call_name_re() -> re.Pattern:
    return re.compile("|".join(re.escape(n) for n in get()["call_names"]))
