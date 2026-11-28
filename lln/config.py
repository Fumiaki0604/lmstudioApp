"""音声オンオフ・ペルソナ・話者設定の永続化。config.json に保存する。"""
import json
import os

CONFIG_PATH = os.path.join(os.path.dirname(__file__), "config.json")

DEFAULTS = {
    "voice_enabled": True,
    "listening_enabled": True,
    "persona_prompt": (
        "あなたは音声で話しかけてくるフレンドリーなアシスタントです。"
        "短く自然な話し言葉で、1〜2文で答えてください。"
    ),
    "speaker": "rilin",
    "style": None,
    "default_weather_location": "中目黒",
    "user_profile": "",
    "pronunciation_entries": [{"word": "リリン", "yomi": "リリン", "accent": 0}],
    "discord_webhook_url": "",
    # 別端末(クロワ等)からはTailscale経由でこのMacのSplashを使うため、接続先を設定で変えられるようにする
    "llm_url": "http://127.0.0.1:8000/v1/chat/completions",
}


def load() -> dict:
    if os.path.exists(CONFIG_PATH):
        with open(CONFIG_PATH) as f:
            data = json.load(f)
        return {**DEFAULTS, **data}
    return dict(DEFAULTS)


def save(config: dict) -> None:
    with open(CONFIG_PATH, "w") as f:
        json.dump(config, f, ensure_ascii=False, indent=2)
