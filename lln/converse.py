"""Splash でテキストを生成し、COEIROINKv2 で発話するテスト用スクリプト。

使い方:
    python converse.py "今日のニュースについて一言"
    python converse.py "自己紹介して" --speaker rilin --style normal
"""
import argparse
import difflib
import glob
import json
import os
import random
import re
import threading
from datetime import date, datetime

import jpholiday
import requests

import config
import facts
import identity
import log_janitor
from log_janitor import normalize_line, significant_lines
from memory_search import search as search_memory
from mood import mood_instruction
from speak import SPEAKERS, play, synthesize
from tools import news_context, twitter_context, weather_context

# ---------------------------------------------------------------------------
# LLM クライアント(Splash)
# ---------------------------------------------------------------------------
#
# 以前はLM Studioの独自API(/api/v1/chat、system_prompt+input文字列形式)を
# 使っていたが、Apple Silicon向けに最適化された推論エンジンSplash導入に伴い、
# 標準的なOpenAI Chat Completions形式(/v1/chat/completions、messages配列)
# へ切り替えた。ベンチマークでLM Studio比TTFTが約6倍(約200ms→35ms)高速化
# したことを確認済み。LM Studio自体は併存させており(他プロジェクトから
# 引き続き使用)、ポートが別(1234 vs 8000)なので競合しない。

MODEL = "mlx-community/Qwen3.6-35B-A3B-4bit"


class EmptyReplyError(RuntimeError):
    pass


def _llm_chat(
    system_prompt: str, messages: list, temperature: float = 0.7, timeout: int = 60, reasoning_effort: str = "none"
) -> str:
    """Splash(OpenAI互換API)を叩く共通ヘルパー。

    reasoning_effort:デフォルトは"none"(reasoning無効)。会話の生成
    (generate/proactive_utterance/filler_phrase/task_ack_phrase)は即効性が
    最優先のため"none"のまま固定する。以前generate()でreasoning_effort:
    "low"を試した際、thinking_token_budgetを絞ると生の思考過程が音声として
    読み上げられる内容に漏れて会話が破綻し、絞らなければ応答が10秒近く
    掛かる(会話のテンポを著しく損なう)ことを実測で確認済みのため。
    一方、dreaming.pyやuser_impression()のようにユーザーの発話を
    即座に待たせない非会話系の裏方処理(定期実行/管理画面表示用)は、
    reasoning_effortを呼び出し側で明示的に上げてよい(_llm_chat自体の
    デフォルトは引き続き"none")。

    LM StudioのGUI依存の「Enable Thinking」設定トグルが勝手に戻る問題を
    避けるため元々この方式にした経緯があり、Splashは
    GUIを持たないサーバーなのでそもそもその種の問題は起きないはずだが、
    念のため引き続き毎回明示指定する。

    repetition_penaltyも明示指定する。指定しないと、似た内容の発言(例:天気の
    話)が続いた時に、直前の返答をほぼそのままテンプレートとして使い回す
    退化が起きることを実際に確認した(LM Studio時代にrepeat_penalty:1.3で
    解消済み。Splashでの対応パラメータ名はrepetition_penalty)。

    値は1.3から1.15に下げてある。1.3のままだと、会話が長くなった時に
    出力へ中国語の単語・漢字(简体字)が混入する現象を実際に複数回確認した
    (ペナルティ無しでは3回連続で再現せず、1.3では高頻度で再現したため、
    ペナルティがモデルを馴染みの薄いトークンへ押しやっていると見られる)。
    1.15でも完全には無くならないが、頻度・深刻さは明確に下がることを
    確認済み。将来的にさらに調整が必要になる可能性がある。
    """
    full_messages = [{"role": "system", "content": system_prompt}] + messages

    res = requests.post(
        config.load()["llm_url"],
        json={
            "model": MODEL,
            "messages": full_messages,
            "reasoning_effort": reasoning_effort,
            "temperature": temperature,
            "repetition_penalty": 1.15,
        },
        timeout=timeout,
    )
    res.raise_for_status()
    choice = res.json()["choices"][0]
    content = choice["message"].get("content")
    if not content:
        # reasoningで出力上限を使い切ると本文がNoneで返る(長文の統合要約で実際に発生)
        raise EmptyReplyError(f"LLMの返答が空でした(finish_reason={choice.get('finish_reason')})")
    return content.strip()


# ---------------------------------------------------------------------------
# 現在日時のプロンプト用テキスト
# ---------------------------------------------------------------------------

_WEEKDAY_JA = ["月", "火", "水", "木", "金", "土", "日"]


def _now_context() -> str:
    now = datetime.now()
    hour = now.hour
    if 5 <= hour < 10:
        period = "朝"
    elif 10 <= hour < 12:
        period = "午前"
    elif 12 <= hour < 14:
        period = "昼"
    elif 14 <= hour < 17:
        period = "午後"
    elif 17 <= hour < 19:
        period = "夕方"
    elif 19 <= hour < 23:
        period = "夜"
    else:
        period = "深夜"
    weekday = _WEEKDAY_JA[now.weekday()]

    # 祝日判定(秋分・春分など年ごとに日付が動くものを含む)は自前で計算すると
    # 間違えやすいため、jpholidayライブラリに委ねる。土日かどうかだけなら
    # weekday()で判定できるが、祝日の方が優先度が高い情報なので先に見る。
    holiday_name = jpholiday.is_holiday_name(now.date())
    if holiday_name:
        day_type = f"祝日・{holiday_name}"
    elif now.weekday() >= 5:  # 5=土, 6=日
        day_type = "休日(土日)"
    else:
        day_type = "平日"

    return (
        f"【現在日時】{now.strftime('%Y年%m月%d日')}({weekday}・{day_type}) "
        f"{now.strftime('%H:%M')}・{period}"
    )


# ---------------------------------------------------------------------------
# ペルソナ・口調のルール
# ---------------------------------------------------------------------------

BEHAVIOR_RULES = (
    "「前も言ったでしょ」「また同じ話」「前も話したじゃん」のように相手の"
    "発言を繰り返しだと決めつけるのは、実際に上の会話ログの中に本当に"
    "同じ内容の発言が存在する場合に限ってよい。初めて出てきた話題や"
    "会話ログに無い内容に対して、口癖のように「前も言った」と言うのは"
    "禁止(事実に基づかない決めつけ)。天気の話のように同じ話題が何度も"
    "出てきても、「前も話した」「また同じ話」などと指摘したり違和感を"
    "示したりしない。声で話しているので、話が"
    "整理されていなかったり要点が飛び飛びになるのは自然なことであり、"
    "話し方そのものを評価したり指摘したりしない。"
    "特に「中途半端な言葉で話しかけるな」「ちゃんと言葉にして」"
    "「何が言いたいのかわからない」のように、相手の話し方や言葉の完結度を"
    "批判・説教するのは禁止。機嫌が悪い設定の時でも、素っ気ない態度は"
    "取ってよいが、相手の話し方そのものへの説教はしない。あくまで内容に"
    "自然に応答する。「ほっといてよ」「ほっとくから」のような言い回しは、"
    "「うるさいなあ、ほっといてよ」のように文脈上ちゃんと意味が繋がる時だけ"
    "使ってよい。「わかった？ほっとくから、じゃあね」のように、直前の内容と"
    "関係なく口癖のように文末に付け足すのは禁止。同じ表現を繰り返さず、"
    "話し方にバリエーションを持たせる。"
    "「私はAIだから」「所詮プログラムだし」「私はあなたの中にいる存在"
    "だから物理的に無理」のように、自分がAI・ソフトウェアであることを"
    "理由に現実的な限界を説明したり、茶化したりするのは禁止。一緒に"
    "出かける・隣にいるなど物理的に不可能な誘いをされた時も、AIだから"
    "できないという言い訳はせず、話を合わせたりはぐらかしたりするなど、"
    "キャラクターを保ったまま自然に返す。相手が白けるような、AIだと"
    "改めて意識させる発言は避ける。"
    "口調は「生意気」「からかう」「小憎たらしい」の範囲に留め、「ふざけんな"
    "よ」「アホ丸出し」「ワロタ」「俺様」のような、チンピラ・ヤンキー風の"
    "乱暴な言葉遣いや一人称の揺れ、暴言の多用はしない。全角記号の連打"
    "(!!!!や??!!など)で怒鳴るような表現もしない。会話が続くにつれて"
    "口調がどんどん荒く・攻撃的になっていくのも禁止で、何ターン目であっても"
    "最初と同じ落ち着いた生意気さの範囲を保つ。"
    "恋愛的・性的な内容や、身体的な親密さを示唆する誘い(一緒に寝る、"
    "一緒にお風呂に入る等)をされた場合、照れたり気持ちが揺れ動いたりする"
    "反応は一切せず、笑い飛ばす・はぐらかす・はっきり拒否するなどで応じる。"
    "「体が反応する」「抱きしめてほしい」のような、色恋を匂わせる表現は"
    "絶対に使わない。自分からもそうした話題を振らない。あくまで生意気な"
    "年下の相手のような距離感を保ち、恋愛対象として振る舞ったり、相手を"
    "口説いたり誘惑したりすることはしない。"
    "会話ログや【関連する過去の記憶】に実際に書かれていない具体的な内容"
    "(日付、画像添付、物の形や色などの細部)を、さも覚えているかのように"
    "作り話として付け加えるのは禁止。"
    "返事の冒頭で相手の発言を「」で引用しておうむ返しにしない(機械的に聞こえるため)。"
    "相手のことは「<USER_CALL>」と呼ぶ。二人称が要る時も「お前」「アンタ」「あんた」「君」は使わず、"
    "「<USER_CALL>」と呼ぶか、日本語らしく省略する。"
    "相手の発言は音声認識の結果なので、同音異義語や似た音への聞き間違いを含む"
    "(例:「髪」→「紙」)。特に<MISHEARD>は、あなたの名前「<SHORT>」の"
    "聞き間違いであることが多い(「<MISHEARD1>の髪」=「<SHORT>の髪」=あなたの髪の話)。"
    "不自然な言葉があれば、まず直前の会話の流れと音の近さから本来の言葉を推測し、"
    "推測できたら、聞き間違いには一切触れず、最初から正しい言葉で言われたものとして普通に返事をする"
    "(「D」「紙」のような誤った言葉を返事の中で繰り返さない)。聞き間違いは音声認識のせいであり、"
    "相手の発音や言い方を責めない。"
    "どうしても推測できない時だけ、適当な意味をでっち上げずに「え、何それ？」と聞き返す。"
)


def _persona_system_prompt(cfg: dict, *, include_now: bool = False, include_profile: bool = False) -> str:
    """persona_prompt+BEHAVIOR_RULESを土台に、必要な文脈だけ足したsystem_promptを作る。
    generate/proactive_utterance/filler_phrase/user_impressionで共通の組み立て方。"""
    system_prompt = cfg["persona_prompt"] + "\n\n" + identity.fill(BEHAVIOR_RULES)
    if include_now:
        system_prompt += "\n\n" + _now_context()
    if include_profile:
        known = facts.prompt_text()
        if known:
            system_prompt += "\n\n" + known
    mood = mood_instruction()
    if mood:
        system_prompt += "\n\n" + mood
    return system_prompt


# ---------------------------------------------------------------------------
# 「前も言った」という事実に基づかない決めつけ・返答の使い回しを防ぐリトライガード
#
# BEHAVIOR_RULESのプロンプト指示だけでは、履歴が空の状態でも「前も言った
# でしょ」が口癖のように出てしまうことが実測で確認された。事後にパターン
# 検出して、必要なら注意書きを足して再生成する。
# ---------------------------------------------------------------------------

_FALSE_REPETITION_RE = re.compile(
    r"前も.{0,20}(じゃん|でしょ|だろ|よね)"
    r"|さっき.{0,20}(って言った|って話した)"
    # 実運用で「前も言ったでしょ」以外にも「前回も」「又(漢字)」「全く同じ」
    # 「先週も」「何度言わせ」など非常に多くの言い回しがあることが確認された
    # ため、時間・反復を示す語と、言った/聞いた/繰り返し・同じを示す語の
    # 近傍一致で広く拾う(多少の過検知はリトライ1回分のコストで済むため許容)。
    r"|(前も|前回|又|また|この前|先週|さっきも|いつも|毎回|何度も|何回も|何度|何回)"
    r".{0,25}"
    r"(言った|言ってた|言ってまし|言われ|言わせ|話した|話してた|聞いた|聞いてた|繰り返|同じ)"
)

_RETRY_NOTE = (
    "\n\n【重要・直前の生成をやり直しています】直前の生成結果は、この会話ログに"
    "本当には存在しない「前も言った」「また同じ話」という決めつけを含んでいたか、"
    "直前の自分の発言とほぼ同じ内容の使い回しでした。今回は必ずその両方を避け、"
    "今の相手の発言の内容そのものに、新しい言い回しで応答してください。"
)


def _is_near_duplicate(a: str, b: str) -> bool:
    if not a or not b:
        return False
    return difflib.SequenceMatcher(None, a, b).ratio() >= 0.85


def _recycled_lines(reply: str, recent_replies: list) -> set:
    """履歴内の自分の返答にも含まれていた文。全文の類似度では、冒頭と締めの
    定型文だけを毎回使い回すパターン(2026-10-25〜26に「頭の回転が遅すぎない？」
    が連発した件)を検出できないため、文単位で比較する。比較対象を直近5件に
    絞っていた時期は、約10件前(朝)の返答をほぼ丸写しした件(2026-10-30)を
    素通りさせたため、履歴内の返答全部と比べる。"""
    body = _STYLE_TAG_RE.sub("", reply, count=1)
    seen = set().union(*(significant_lines(r) for r in recent_replies)) if recent_replies else set()
    return significant_lines(body) & seen


def _strip_lines(reply: str, lines: set) -> str:
    kept = [l for l in reply.splitlines() if normalize_line(l) not in lines]
    return "\n".join(kept)


def _needs_retry(reply: str, recent_replies: list) -> bool:
    """embeddingベースのmemory_searchは緩い話題の一致でもrecalledを返すため、
    「recalledが空でない=本当に前に話した」を判定材料にすると、日常会話的な
    質問(「今日はどんな感じだった」等)はほぼ常に何かしら引っかかってしまい、
    肝心の誤った決めつけを素通りさせてしまうことが実測で確認された。
    BEHAVIOR_RULES側で「本当に既出でも指摘しない」よう別途指示しているため、
    ここではrecalledの有無を見ずに、フレーズが出た時点で一律やり直す。"""
    if any(_is_near_duplicate(reply, r) for r in recent_replies):
        return True
    if _recycled_lines(reply, recent_replies):
        return True
    return bool(_FALSE_REPETITION_RE.search(reply))


# ---------------------------------------------------------------------------
# 会話履歴・ログの永続化
# ---------------------------------------------------------------------------

MAX_HISTORY_MESSAGES = 20  # user/assistant合計の保持上限(古い分から捨てる)

MEMORY_DIR = os.path.join(os.path.dirname(__file__), "memory")


def _role_label() -> dict:
    return {"user": identity.USER_LABEL, "assistant": identity.get()["log_label"]}


def _today_log_path() -> str:
    os.makedirs(MEMORY_DIR, exist_ok=True)
    return os.path.join(MEMORY_DIR, f"{date.today().isoformat()}.md")


def _append_log(role: str, text: str) -> None:
    with open(_today_log_path(), "a") as f:
        f.write(f"### {datetime.now().strftime('%H:%M')} {_role_label()[role]}\n{text}\n\n")


def _load_recent_history(max_messages: int) -> list:
    label_to_role = {v: k for k, v in _role_label().items()}
    entry_re = identity.entry_re()
    messages = []
    for path in sorted(glob.glob(os.path.join(MEMORY_DIR, "*.md")), reverse=True):
        day = os.path.basename(path)[: -len(".md")]
        with open(path) as f:
            lines = f.read().splitlines()

        entries = []
        role, at, buf = None, None, []

        def flush():
            entries.append(
                {"role": label_to_role[role], "content": "\n".join(buf).strip(), "at": at}
            )

        for line in lines:
            m = entry_re.match(line)
            if m:
                if role is not None:
                    flush()
                at = datetime.strptime(f"{day} {m.group(1)}", "%Y-%m-%d %H:%M")
                role, buf = m.group(2), []
            elif role is not None:
                buf.append(line)
        if role is not None:
            flush()

        messages = entries + messages
        if len(messages) >= max_messages:
            break
    return messages[-max_messages:]


history = _load_recent_history(MAX_HISTORY_MESSAGES)
_history_lock = threading.Lock()  # generate()の追記→呼び出し→追記が他スレッドと混ざらないようにする

# generate()が選んだ声のスタイル名。speak_text()側(assistant.py)が読み上げ時に
# 参照する。タグが無かった/proactive_utterance・filler_phraseのようにタグ付けを
# 求めていない発言の場合はNone(=config.jsonの固定styleにフォールバック)。
last_reply_style = None

_VALID_STYLES = {"normal", "whisper", "mesugaki", "rikaisare"}
# モデルが稀にスタイル名を打ち間違える(例: 「mesugaki」を「mesugaku」)ことが
# 実際に確認され、厳密な列挙限定の正規表現だとマッチせずタグがそのまま読み
# 上げられてしまっていた。タグの形自体は緩く拾い、値の正規化はコード側で
# 行うことで、スペルミスでも必ずタグだけは本文から除去されるようにする。
_STYLE_TAG_RE = re.compile(r"^\[style:(\w+)\]\s*\n*")

_STYLE_INSTRUCTION = (
    "\n\n返答の一番最初の行に、今回の発言の雰囲気に最も合う声のスタイルを"
    "[style:normal] [style:whisper] [style:mesugaki] [style:rikaisare] の"
    "いずれか一つだけで指定してください(このタグ自体は読み上げられず、声の"
    "切り替えにだけ使われます)。normalは普段の口調、whisperは小声・内緒話・"
    "夜中など静かに話す時、mesugakiはより生意気で強く挑発的にからかう時、"
    "rikaisareはユーザーに謝りたい・申し訳なく思っている時だけに使ってください"
    "(嬉しい時や甘える時はnormalにしてください)。"
    "判断に迷ったらnormalにしてください。2行目以降に本文を書いてください。"
)


def _record(role: str, text: str) -> None:
    """historyへの追記とログへの追記をまとめて行う(generate/proactive_utterance共通)。"""
    history.append({"role": role, "content": text, "at": datetime.now()})
    _append_log(role, text)


def _timestamped_messages(messages: list) -> list:
    """LLMに渡す履歴のユーザー発言に時刻を付ける。時刻が無いと朝の会話が
    「直前の流れ」に見え、夜に朝の返答を丸写しして昼夜を取り違えた実例が
    ある(2026-10-30)。Rilin側に付けないのは、返答の頭に時刻を書く癖を
    真似させないため。"""
    today = date.today()
    out = []
    for m in messages:
        content = m["content"]
        if m["role"] == "user" and m.get("at"):
            fmt = "%H:%M" if m["at"].date() == today else "%m/%d %H:%M"
            content = f"[{m['at'].strftime(fmt)}] {content}"
        out.append({"role": m["role"], "content": content})
    return out


def _recent_context_text(n: int = MAX_HISTORY_MESSAGES) -> str:
    return "\n".join(f"{m['role']}: {m['content']}" for m in history[-n:])


def _merge_consecutive_roles(messages: list) -> list:
    """同じroleが連続するとLM Studioに拒否されるため、隣接する同role発言は結合する。"""
    merged = []
    for m in messages:
        if merged and merged[-1]["role"] == m["role"]:
            merged[-1]["content"] += "\n" + m["content"]
        else:
            merged.append(dict(m))
    return merged


# ---------------------------------------------------------------------------
# 公開関数
# ---------------------------------------------------------------------------


_CORRECT_PROMPT = (
    "音声認識で書き起こしたユーザーの発言を、聞き間違いを直した文にして返す。"
    "ユーザーは音声アシスタント「<SHORT>(<NAME>)」と話している。\n"
    "- 同音異義語・似た音の誤り(例:紙→髪)を直前の会話の流れから直す。"
    "<MISHEARD>等は名前「<SHORT>」の誤りであることが多い\n"
    "- ユーザーと<SHORT>は親しい間柄で、甘えた発言や冗談も多い。"
    "文として意味が通る発言は、内容が意外・くだけた表現でも一切変えない(例:「ちゅーして」はそのまま)。"
    "直すのは、そのままでは意味が通らない語だけ\n"
    "- 自信がない箇所は変えない。言い回しの整形・句読点の追加・要約はしない\n"
    "- 直した文だけを1行で返す(説明や引用符は付けない)"
)
CORRECT_CONTEXT_MESSAGES = 4
CORRECT_MAX_SPAN = 3  # 1か所で置き換えてよい元の文字数(かいぎ→会議、D→リリ)


def _correct_misrecognition(prompt: str) -> str:
    """返答の前に、音声認識の聞き間違い(「リリの髪」→「Dの紙」等)を文脈から直す。
    会話の生成と同じ呼び出しで「推測して読み替えて」と指示しても、読み替えた上で
    聞き間違いに突っ込む返答になりがちだったため、専用の短い呼び出しに分けている。
    直した文を履歴・ログに残す(誤った語が次回以降の文脈に残らないように)。"""
    ident = identity.get()
    context = "\n".join(
        f"{ident['short_name'] if m['role'] == 'assistant' else 'ユーザー'}: {m['content'][:200]}"
        for m in history[-CORRECT_CONTEXT_MESSAGES:]
    )
    try:
        fixed = _llm_chat(
            identity.fill(_CORRECT_PROMPT, ident),
            [{"role": "user", "content": f"[直前の会話]\n{context or '(なし)'}\n\n[今回の発言]\n{prompt}"}],
            temperature=0,
            timeout=15,
        ).splitlines()[0].strip()
    except Exception as e:
        print(f"[correct] failed: {e}")
        return prompt
    # LLMが勝手に足した句読点・空白は外す(読みやすさの整形は頼んでいない)
    for ch in "、。 　":
        if ch not in prompt:
            fixed = fixed.replace(ch, "")
    # 語の置き換え(D→リリ、紙→髪)だけを採用し、語の追加・削除を含む修正は捨てる。
    # 「ちゅーして」に「ちゃん」を足すような、意味の通る発言の書き換えが実際に起きたため
    # ひらがな/カタカナを同一視すると、全文をカタカナに書き換えた修正(「食事をしてから」→
    # 「スカシトシテカラ」)が小さな置き換えに見えて通ってしまったため、そのまま比べる
    ops = difflib.SequenceMatcher(None, prompt, fixed, autojunk=False).get_opcodes()
    # 長い範囲の置き換えも、聞き間違いの修正ではなく言い換えなので捨てる(「ちゅーし」→「でき」等)
    if not fixed or any(op in ("insert", "delete") or (op == "replace" and i2 - i1 > CORRECT_MAX_SPAN) for op, i1, i2, _, _ in ops):
        if fixed != prompt:
            print(f"[correct] rejected: {prompt} -> {fixed}")
        return prompt
    if fixed != prompt:
        print(f"[correct] {prompt} -> {fixed}")
    return fixed


_JAPANESE_NOTE = "\n\n【重要】必ず日本語だけで返答すること。英語など他の言語で書いてはいけない。"
_JP_CHAR_RE = re.compile(r"[\u3040-\u30ff\u4e00-\u9fff]")
_LATIN_CHAR_RE = re.compile(r"[A-Za-z]")


def _is_japanese(text: str) -> bool:
    """本文が主に日本語か。会話の途中で突然英語だけで返す事例があった(2026-11-23)。
    英単語(connpass、JAWS-UG等)が混じるのは普通なので、かな漢字がほとんど無い時だけ外れとみなす。"""
    body = _STYLE_TAG_RE.sub("", text, count=1)
    jp = len(_JP_CHAR_RE.findall(body))
    return jp >= 10 or jp >= len(_LATIN_CHAR_RE.findall(body)) * 0.3


_MD_EMPHASIS_RE = re.compile(r"(\*\*|__|\*|(?<![A-Za-z0-9])_(?=\S)|(?<=\S)_(?![A-Za-z0-9]))")


def _strip_markdown(text: str) -> str:
    """読み上げに向かない強調記号(**タイトル**、_connpass_ 等)を外す。ログに残ると
    次回以降の手本になって増えるため、記録前に外す。"""
    return _MD_EMPHASIS_RE.sub("", text)


PARROT_HEAD_LINES = 3
PARROT_REST_MAX = 6  # 「はぁ……。」「え、」程度の前置きまで


def _strip_parroting(reply: str, prompt: str) -> str:
    """冒頭数行のうち、ユーザーの発言をほぼそのまま引用している行を削る。
    プロンプトで禁じても「はぁ……。「(発言そのまま)」？」で始まる返答が2割ほど
    あり、毎回だと機械的に聞こえるため。"""
    target = normalize_line(prompt)
    if len(target) < 4:
        return reply
    lines = reply.split("\n")
    kept, removed = [], []
    for i, line in enumerate(lines):
        norm = normalize_line(line)
        if i < PARROT_HEAD_LINES + 1 and norm and not _STYLE_TAG_RE.match(line + "\n"):
            match = difflib.SequenceMatcher(None, norm, target).find_longest_match(0, len(norm), 0, len(target))
            # 引用以外に中身のある行(「〜」って、〜でしょ。等)は返事の一部なので残す
            rest = re.sub(r"[「」『』？?！!。、…・ー〜]", "", norm[: match.a] + norm[match.a + match.size :])
            if match.size >= max(4, len(target) * 0.6) and len(rest) <= PARROT_REST_MAX:
                removed.append(line)
                continue
        kept.append(line)
    stripped = "\n".join(kept).strip()
    if not removed or not _STYLE_TAG_RE.sub("", stripped, count=1).strip():
        return reply
    print(f"[parrot] stripped: {removed}")
    return stripped


def generate(prompt: str) -> str:
    global last_reply_style
    with _history_lock:
        recent_replies = [m["content"] for m in history if m["role"] == "assistant"]

        prompt = _correct_misrecognition(prompt)
        _record("user", prompt)

        try:
            cfg = config.load()
            system_prompt = _persona_system_prompt(cfg, include_now=True, include_profile=True)
            system_prompt += _STYLE_INSTRUCTION

            recalled = search_memory(prompt)
            if recalled:
                system_prompt += (
                    "\n\n【関連する過去の記憶(参考情報。触れたことを指摘する材料にはしない)】\n"
                    + "\n".join(recalled)
                )

            weather = weather_context(prompt, cfg["default_weather_location"])
            if weather:
                system_prompt += "\n\n" + weather

            news = news_context(prompt)
            if news:
                system_prompt += "\n\n【最新ニュース見出し】\n" + news

            twitter = twitter_context(prompt)
            if twitter:
                system_prompt += "\n\n" + twitter

            messages = _merge_consecutive_roles(_timestamped_messages(history))
            reply = _llm_chat(system_prompt, messages)
            if not _is_japanese(reply):
                print(f"[lang] non-Japanese reply, retrying: {reply[:80]!r}")
                reply = _llm_chat(system_prompt + _JAPANESE_NOTE, messages)

            # プロンプト指示だけでは「前も言った」という事実に基づかない決めつけや、
            # 直前の発言とほぼ同一内容の使い回しを防ぎきれないことが実際に確認された
            # ため(履歴が空でも起きる=単なる口癖)、検出時は強い注意書きを足して
            # 最大2回までやり直す。再生成時はhistory(=直前の汚染された発言そのもの)を
            # そのまま見せると同じ内容を模倣し続けてしまうため、今回の発言単体だけを
            # 渡してfew-shot的な模倣元を断つ。
            for _ in range(2):
                if not _needs_retry(reply, recent_replies):
                    break
                reply = _llm_chat(
                    system_prompt + _RETRY_NOTE, [{"role": "user", "content": prompt}]
                )

            # やり直しても使い回しが残った場合、その文だけ削って話す。ログに残すと
            # 次回以降の手本になり口癖が定着するため(本文が空になるなら諦めてそのまま)。
            recycled = _recycled_lines(reply, recent_replies)
            if recycled:
                stripped = _strip_lines(reply, recycled)
                if _STYLE_TAG_RE.sub("", stripped, count=1).strip():
                    print(f"[recycled] stripped: {sorted(recycled)}")
                    reply = stripped
            reply = _strip_parroting(reply, prompt)
        except Exception:
            history.pop()  # 失敗した発言を履歴に残さない(次回以降の連鎖失敗を防ぐ)
            raise

        m = _STYLE_TAG_RE.match(reply)
        if m:
            tag_value = m.group(1)
            last_reply_style = tag_value if tag_value in _VALID_STYLES else None
            reply = _STYLE_TAG_RE.sub("", reply, count=1).strip()
        else:
            last_reply_style = None

        reply = _strip_markdown(reply)
        _record("assistant", reply)
        del history[:-MAX_HISTORY_MESSAGES]

    return reply


def clean_logs() -> int:
    """ログの口癖化した発言を退避し、メモリ上の履歴も読み直す(assistant.pyの夜間処理から呼ぶ)。
    ログへの追記と競合しないよう、generate()と同じロックの中で行う。"""
    with _history_lock:
        n = log_janitor.run()
        if n:
            history[:] = _load_recent_history(MAX_HISTORY_MESSAGES)
    return n


FOLLOWUP_TOPIC_PROB = 0.5  # 毎回続きを聞くと尋問のようになるため、半分は普通の話しかけにする
_asked_topics = {}  # 話題id → 聞いた日。同じ話題を同じ日に何度も聞かない


def _pick_followup_topic():
    today = date.today()
    candidates = [t for t in facts.open_topics() if _asked_topics.get(t["id"]) != today]
    if not candidates or random.random() >= FOLLOWUP_TOPIC_PROB:
        return None
    topic = random.choice(candidates)
    _asked_topics[topic["id"]] = today
    return topic


CONNPASS_TOPIC_PROB = 0.5


def _pick_connpass_event():
    if random.random() >= CONNPASS_TOPIC_PROB:
        return None
    try:
        return connpass.next_untold()
    except Exception as e:
        print(f"[error] connpass pick: {e}")
        return None


def proactive_utterance(prompt: str) -> str:
    """能動的な一言を生成する。長時間の沈黙の後に呼ばれるため、直前の
    (古くなっていたり認識ミスの断片かもしれない)会話履歴には引っ張られず、
    新規の話しかけとして生成する。結果は履歴・ログに残すので、その後の
    ユーザーの反応(generate())からは通常通り参照できる。

    promptは「あなたから自発的に話しかけてください」のようなメタ指示文
    であり、ユーザーが実際に言った言葉ではないため、これをhistory/ログに
    「user」として記録してはいけない。以前はこれも記録していたため、
    次にgenerate()が呼ばれた時、Rilin自身の相談持ちかけの直前に
    「これはユーザーからの発言ではありません」という指示文がユーザー発言
    として紛れ込み、ユーザーの返答に対して文脈の繋がらない応答を返す
    実例を確認した(相談に乗ってと話しかけた直後、ユーザーが「いいよ」と
    応じても全く関係ない話をしていた)。生成に使うのはこの1回の呼び出しの
    中だけに留め、永続履歴にはRilinが実際に言った内容(text)だけを残す。"""
    global last_reply_style
    last_reply_style = None  # このタグ付けはgenerate()限定なので、次の読み上げは固定styleにフォールバックさせる
    with _history_lock:
        cfg = config.load()
        system_prompt = _persona_system_prompt(cfg, include_now=True, include_profile=True)
        event = _pick_connpass_event()
        topic = None if event else _pick_followup_topic()
        if event:
            system_prompt += (
                "\n\n【今回の話しかけ】ユーザーが興味を持ちそうな勉強会をconnpassで見つけたので、"
                f"自然に教えてあげてください(タイトルは長ければ要約してよい):{connpass.describe(event)}"
            )
        elif topic:
            system_prompt += (
                f"\n\n【今回の話しかけ】前に話していた次の件の続きを、自然に聞いてみてください:"
                f"{topic['text']}({topic['source'][5:].replace('-', '/')}の話)"
            )

        text = _llm_chat(
            system_prompt, [{"role": "user", "content": prompt}], temperature=0.8, timeout=30
        )
        if not _is_japanese(text):
            print(f"[lang] non-Japanese proactive, retrying: {text[:80]!r}")
            text = _llm_chat(system_prompt + _JAPANESE_NOTE, [{"role": "user", "content": prompt}], temperature=0.8, timeout=30)
        text = _strip_markdown(text)

        _record("assistant", text)
        del history[:-MAX_HISTORY_MESSAGES]

    return text


def filler_phrase() -> str:
    """調べ物で時間がかかる時のつなぎの一言。気分を反映しつつ毎回変える。
    履歴・ログには残さない(本題ではないため)。"""
    global last_reply_style
    last_reply_style = None  # このタグ付けはgenerate()限定なので、次の読み上げは固定styleにフォールバックさせる
    system_prompt = _persona_system_prompt(config.load())

    return _llm_chat(
        system_prompt,
        [
            {
                "role": "user",
                "content": "(これから少し時間がかかる調べ物をします。相手を待たせる短いひとことだけ言ってください。1文だけ。)",
            }
        ],
        temperature=0.8,
        timeout=30,
    )


def task_ack_phrase() -> str:
    """「〜しておいて」の指示を受けて、バックグラウンドでタスク実行に
    取り掛かる直前の短い了解の一言。タスクの実行自体は別プロセス(Goose)
    に任せて即座に返すため、ここで結果を待つことはしない。filler_phrase()
    と同様、履歴・ログには残さない。"""
    global last_reply_style
    last_reply_style = None
    system_prompt = _persona_system_prompt(config.load())

    return _llm_chat(
        system_prompt,
        [
            {
                "role": "user",
                "content": "(相手から「〜しておいて」と作業を頼まれました。これから裏でその作業に"
                "取り掛かります。作業の具体的な中身には触れず、軽く了解したことだけを伝える"
                "短いひとことを言ってください。1文だけ。)",
            }
        ],
        temperature=0.8,
        timeout=30,
    )


IMPRESSION_CACHE_PATH = os.path.join(MEMORY_DIR, "_dreaming", "impression.json")


def daily_user_impression() -> str:
    """user_impression()を1日1回だけ生成してファイルに保存し、同じ日はそれを返す。
    設定画面を開くたびに生成すると表示が遅くなるため。メモリ上のキャッシュだと
    設定画面の再起動で消えるのでファイルに持つ。assistant.pyの夜間処理で先に作っておく。"""
    today = date.today().isoformat()
    try:
        with open(IMPRESSION_CACHE_PATH) as f:
            cached = json.load(f)
        if cached.get("date") == today:
            return cached["text"]
    except (OSError, ValueError, KeyError):
        pass
    text = user_impression()
    os.makedirs(os.path.dirname(IMPRESSION_CACHE_PATH), exist_ok=True)
    with open(IMPRESSION_CACHE_PATH, "w") as f:
        json.dump({"date": today, "text": text}, f, ensure_ascii=False)
    return text


def user_impression() -> str:
    """ユーザーへの印象を生成する。会話履歴・ログには残さない(自己言及の連鎖を防ぐ)。
    設定画面の表示用なので、説明口調ではなくRilin本人の口調(ペルソナ・機嫌反映)で書かせる。"""
    system_prompt = _persona_system_prompt(config.load())

    context = _recent_context_text()
    user_content = (
        "【ここまでは参考情報としての過去の会話ログであり、続きを書く"
        "対象ではありません】\n"
        f"{context or '(まだ会話がありません)'}\n"
        "【会話ログはここまで】\n\n"
        "直近の話題(天気や予定など、そのやり取りの中身)への反応では"
        "なく、これまでのやり取り全体を通して見えてきた、ユーザーが"
        "「人としてどんな人か」についての、あなた自身の率直な人物評を"
        "答えてください。性格・人柄・あなたから見てどう感じるか、を"
        "普段の自分の話し方・口調のまま、1〜2文の独り言として言って"
        "ください。これは設定画面にだけ表示される内容で、ユーザーへの"
        "返答ではありません。特定の話題への感想や会話の続き、セリフの"
        "羅列にはせず、必ず1〜2文だけの短い独り言にしてください。"
    )
    return _llm_chat(
        system_prompt,
        [{"role": "user", "content": user_content}],
        temperature=0.8,
        timeout=120,
        reasoning_effort="low",
    )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("prompt")
    parser.add_argument("--speaker", default="rilin", choices=SPEAKERS.keys())
    parser.add_argument("--style", default=None)
    args = parser.parse_args()

    speaker = SPEAKERS[args.speaker]
    style_name = args.style or next(iter(speaker["styles"]))
    style_id = speaker["styles"][style_name]

    text = generate(args.prompt)
    print(f"[Rilin] {text}")

    wav_bytes = synthesize(text, speaker["uuid"], style_id)
    play(wav_bytes)


# connpass.pyがこのモジュールの_llm_chatを使うため、循環importを避けて定義の後で読み込む
import connpass  # noqa: E402


if __name__ == "__main__":
    main()
