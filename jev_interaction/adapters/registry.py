"""One table of providers per pipeline node, read by the server's factories, the health check and the settings page.

    from jev_interaction.adapters import registry
    asr = registry.create("asr", "dashscope", language="zh")

Each provider says how to build it and which environment settings it reads (with labels for the settings page and
whether they are secret or required). A third-party package registers its own providers through the entry-point group
`jev_interaction.adapters`: the entry point is a callable that receives this module and calls `register(...)`.

    [project.entry-points."jev_interaction.adapters"]
    my_asr = "my_package.jev:register"        # def register(registry): registry.register("asr", "mine", ...)
"""
from __future__ import annotations

import os
import pathlib
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from importlib.metadata import entry_points
from typing import Any

from ..env import ASR_KEYS, JUDGE_KEY, TTS_KEYS, env, is_local

KINDS = {"judge": ("Judge", "法官"), "llm": ("Language model", "大模型"),
         "asr": ("Speech recognition", "语音识别"), "tts": ("Speech synthesis", "语音合成")}
SELECTOR = {"asr": "ASR_PROVIDER", "tts": "TTS_PROVIDER",     # nodes with a choice of provider, and the setting that picks it
            "llm": "LLM_PROVIDER", "judge": "JUDGE_PROVIDER"}  # (the language model has a default: any OpenAI-compatible
                                                               # endpoint; the judge defaults to jev, the decision model)
# Nodes with a single built-in provider use it; speech is the user's choice, never picked for them.
DEFAULT: dict[str, str | None] = {"judge": "jev", "llm": "openai-compatible", "asr": None, "tts": None}
# Optional local models beside the four nodes: on when their package is installed, never a setup step. The setting
# names the provider; "off" (or "0") turns the node off, "on" (or "1") is the built-in one.
OPTIONAL = {"sound": ("Sound model", "声音模型"), "voiceprint": ("Voiceprint", "声纹"),
            "vision": ("Call vision", "通话视觉")}
OPTIONAL_SELECTOR = {"sound": ("JEV_SOUND", "smart-turn"), "voiceprint": ("JEV_VOICEPRINT", "ecapa"),
                     "vision": ("JEV_VISION", "openai-compatible")}


@dataclass(frozen=True)
class Setting:
    name: str
    label: str
    label_zh: str = ""
    secret: bool = False
    required: bool | Callable[[], bool] = False   # or a check made at the time (the LLM key is optional for a local server)
    default: str = ""
    hint: str = ""

    def card(self) -> dict:
        return {k: v for k, v in {"name": self.name, "label": self.label, "label_zh": self.label_zh or self.label,
                                  "secret": self.secret, "hint": self.hint}.items() if v not in ("", False) or k == "name"}


@dataclass
class Provider:
    kind: str
    name: str
    factory: Callable[..., Any]
    settings: list[Setting] = field(default_factory=list)
    label: str = ""
    docs: str = ""                                    # where to get a key
    key_pattern: str = ""                             # a regex its keys match, to recognise a pasted key
    speech: Callable[[], str] | None = None           # tts: the speaking style its voices take (see speech_prompt)

    def missing(self) -> list[str]:
        need = lambda s: s.required() if callable(s.required) else s.required  # noqa: E731
        return [s.name for s in self.settings if need(s) and not os.getenv(s.name)]


_PROVIDERS: dict[tuple[str, str], Provider] = {}
_loaded_plugins = False


def register(kind: str, name: str, factory: Callable[..., Any], settings: list[Setting] | tuple = (), label: str = "",
             docs: str = "", key_pattern: str = "", speech: Callable[[], str] | None = None) -> Provider:
    """Add (or replace) a provider. `factory(**options)` builds it; options are node-specific (language=, voice=).
    A synthesizer's `speech()` names the speaking style its voices take: "plain", "audio_tags", or a style registered
    with register_style()."""
    if kind not in KINDS and kind not in OPTIONAL:
        raise ValueError(f"unknown node {kind!r}; one of {sorted(KINDS) + sorted(OPTIONAL)}")
    p = Provider(kind, name, factory, list(settings), label or name, docs, key_pattern, speech)
    _PROVIDERS[(kind, name)] = p
    return p


def _load_plugins() -> None:
    global _loaded_plugins
    if _loaded_plugins:
        return
    _loaded_plugins = True
    import sys
    for ep in entry_points(group="jev_interaction.adapters"):
        ep.load()(sys.modules[__name__])


def providers(kind: str) -> list[Provider]:
    _load_plugins()
    return [p for (k, _), p in _PROVIDERS.items() if k == kind]


def selected(kind: str) -> str | None:
    """The provider name chosen for a node: its selector setting, or the node's only built-in; None when not chosen."""
    if kind in SELECTOR:
        # JEV_LLM_DEFAULT: a harness that starts the call server offers its own model first (connectors/); the user's
        # own choice, LLM_PROVIDER in their .env, still wins
        default = (os.getenv("JEV_LLM_DEFAULT") or "").strip().lower() if kind == "llm" else ""
        return (os.getenv(SELECTOR[kind]) or "").strip().lower() or default or DEFAULT[kind]
    if kind in OPTIONAL:
        name, default = OPTIONAL_SELECTOR[kind]
        if kind == "voiceprint" and _installed("sherpa_onnx") and not _installed("speechbrain"):
            default = "sherpa"                    # the light one, where the heavy one is not installed
        v = (os.getenv(name) or "").strip().lower() or default
        return None if v in ("off", "0", "false", "no") else default if v in ("on", "1", "true", "yes") else v
    return DEFAULT[kind]


class NotChosen(KeyError):
    """No provider picked for a node that needs a choice."""


def get(kind: str, name: str | None = None) -> Provider:
    _load_plugins()
    name = name or selected(kind)
    if not name:
        raise NotChosen(f"no {kind} provider chosen: set {SELECTOR[kind]} to one of "
                        f"{', '.join(p.name for p in providers(kind))}")
    try:
        return _PROVIDERS[(kind, name)]
    except KeyError:
        known = ", ".join(p.name for p in providers(kind)) or "none"
        raise KeyError(f"no {kind} provider {name!r} (registered: {known})") from None


def create(kind: str, name: str | None = None, **options) -> Any:
    return get(kind, name).factory(**options)


def missing_settings() -> list[str]:
    """Required settings that are empty for the providers chosen now, each named once (a node with no provider chosen
    reports its selector, e.g. TTS_PROVIDER)."""
    out: list[str] = []
    for kind in KINDS:
        if not selected(kind):
            out.append(SELECTOR[kind])
            continue
        for name in get(kind).missing():
            if name not in out:
                out.append(name)
    return out


# ---------------------------------------------------------------- speaking styles (per synthesizer)

_STYLE_DIR = pathlib.Path(__file__).resolve().parents[1] / "prompts" / "speech"
_STYLES: dict[str, str] = {}


def register_style(name: str, text: str) -> None:
    """A speaking style a plugin's synthesizer can name: the paragraph the language model reads about how to write
    for that voice (the tags it understands, what to leave out)."""
    _STYLES[name] = text.strip()


def speech_style(name: str | None = None) -> str:
    """The style the chosen (or named) synthesizer takes; "plain" when it names none or nothing is chosen."""
    try:
        p = get("tts", name)
    except KeyError:
        return "plain"
    return (p.speech() if p.speech else "") or "plain"


def speech_prompt(name: str | None = None) -> str:
    """The responder's paragraph on how to write for the chosen voice."""
    for style in (speech_style(name), "plain"):
        if style not in _STYLES and (_STYLE_DIR / f"{style}.md").exists():
            _STYLES[style] = (_STYLE_DIR / f"{style}.md").read_text(encoding="utf-8").strip()
        if style in _STYLES:
            return _STYLES[style]
    return ""


# ---------------------------------------------------------------- language-model endpoints and key recognition

@dataclass(frozen=True)
class Vendor:
    """An OpenAI-compatible endpoint the llm node can point at. `reference_model` is only a model we have run, shown as
    a reference; the page lists the vendor's own models from its /models route."""
    id: str
    label: str
    base_url: str
    key_pattern: str = ""
    docs: str = ""
    reference_model: str = ""
    local: bool = False

    def card(self) -> dict:
        return {k: v for k, v in self.__dict__.items() if k != "key_pattern" and (v not in ("", False) or k in ("id", "label", "base_url"))}


_SK = r"^sk-[A-Za-z0-9]{20,}$"                                       # the plain shape several vendors share
_UUID = r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
LLM_VENDORS: list[Vendor] = [
    Vendor("xai", "xAI (Grok)", "https://api.x.ai/v1", r"^xai-", "console.x.ai", "grok-4.3"),
    Vendor("openai", "OpenAI", "https://api.openai.com/v1", r"^sk-(proj|svcacct|admin)-|" + _SK, "platform.openai.com/api-keys"),
    Vendor("openrouter", "OpenRouter", "https://openrouter.ai/api/v1", r"^sk-or-", "openrouter.ai/keys"),
    Vendor("groq", "Groq", "https://api.groq.com/openai/v1", r"^gsk_", "console.groq.com/keys"),
    Vendor("deepseek", "DeepSeek", "https://api.deepseek.com/v1", _SK, "platform.deepseek.com"),
    Vendor("dashscope", "Alibaba Cloud Bailian (Qwen)", "https://dashscope.aliyuncs.com/compatible-mode/v1", _SK,
           "bailian.console.aliyun.com", "qwen-plus"),
    Vendor("dashscope-intl", "Alibaba Cloud Model Studio (international)",
           "https://dashscope-intl.aliyuncs.com/compatible-mode/v1", _SK, "modelstudio.console.alibabacloud.com"),
    Vendor("moonshot", "Moonshot (Kimi)", "https://api.moonshot.cn/v1", _SK, "platform.moonshot.cn"),
    Vendor("volcengine", "Volcengine Ark (Doubao)", "https://ark.cn-beijing.volces.com/api/v3", _UUID, "console.volcengine.com/ark"),
    Vendor("byteplus", "BytePlus ModelArk", "https://ark.ap-southeast.bytepluses.com/api/v3", _UUID, "console.byteplus.com/ark"),
    Vendor("zhipu", "Zhipu (GLM)", "https://open.bigmodel.cn/api/paas/v4", r"^[0-9a-f]{32}\.[A-Za-z0-9]+$", "open.bigmodel.cn"),
    Vendor("ollama", "Ollama (on this machine)", "http://localhost:11434/v1", docs="ollama.com", local=True),
]


def detect(kind: str, key: str) -> list[dict]:
    """Whose key this looks like, most specific first: a guess from the key's shape, to be confirmed by a test call.
    Nothing is sent anywhere."""
    key = (key or "").strip()
    if not key:
        return []
    if kind == "llm":
        hits = [v for v in LLM_VENDORS if v.key_pattern and re.search(v.key_pattern, key)]
        distinctive = [v for v in hits if v.key_pattern not in (_SK, _UUID) and not (v.id == "openai" and re.fullmatch(_SK, key))]
        rest = [v for v in hits if v not in distinctive]
        return [v.card() for v in distinctive + rest]
    _load_plugins()
    return [{"id": p.name, "label": p.label} for p in providers(kind) if p.key_pattern and re.search(p.key_pattern, key)]


# ---------------------------------------------------------------- built-in providers

def _scribe(language: str = "en", **_):
    from .scribe import ScribeRealtime
    return ScribeRealtime(language=language)


def _paraformer(language: str = "zh", **_):
    from .dashscope_asr import ParaformerRealtime
    return ParaformerRealtime(language=language)


def _eleven_tts(voice: str | None = None, **_):
    from .elevenlabs_tts import ElevenLabsTTS
    return ElevenLabsTTS(voice_id=voice)


def _openai_tts(voice: str | None = None, **_):
    from .openai_speech import OpenAICompatTTS
    return OpenAICompatTTS(voice=voice)


def _openai_asr(language: str = "en", **_):
    from .openai_speech import OpenAICompatASR
    return OpenAICompatASR(language=language)


def _cosyvoice(voice: str | None = None, **_):
    from .dashscope_tts import CosyVoiceTTS
    return CosyVoiceTTS(voice=voice)


def _openai_compat(**options):
    from .openai_compat import OpenAICompatResponder
    return OpenAICompatResponder(**options)


def _claude_code(**options):
    from .claude_cli import ClaudeCodeResponder
    return ClaudeCodeResponder(**options)


def _harness(**_):
    from ..server import app  # the call server a harness started: its hub lends the model
    if app.HUB is None:
        raise ValueError("LLM_PROVIDER=harness needs a call server started by a harness (JEV_HARNESS=1)")
    return app.HUB.responder()


def _sherpa_asr(language="zh", **_):
    from .sherpa_asr import SherpaRealtime
    return SherpaRealtime(language=language)


def _edge_tts(voice=None, **_):
    from .edge_tts import EdgeTTS
    return EdgeTTS(voice=voice)


def _doubao_asr(language="zh", **_):
    from .doubao_asr import DoubaoRealtime
    return DoubaoRealtime(language=language)


def _doubao_tts(voice=None, **_):
    from .doubao_tts import DoubaoTTS
    return DoubaoTTS(voice=voice)


def _jev(**options):
    from ..judge import JevClient
    return JevClient(**options)


def _openai_judge(**options):
    from .openai_judge import OpenAICompatJudge
    return OpenAICompatJudge(**options)


def _local_llm() -> bool:
    return is_local(os.getenv("LLM_BASE_URL", ""))


def _key(kind: str, provider: str):
    """Whether this node's key is still to give: not when any name it is read from is set (env.py)."""
    names = (ASR_KEYS if kind == "asr" else TTS_KEYS)[provider]
    return lambda: not env(*names)


def _judge_key() -> bool:
    return not env(*JUDGE_KEY) and not is_local(env("JUDGE_URL", "JEV_URL"))


def _eleven_style() -> str:
    """eleven_v3 and v4 voices perform inline audio tags ([laughs], [whispers]); older models read them out."""
    return "audio_tags" if os.getenv("ELEVENLABS_TTS_MODEL", "eleven_v4_turbo").startswith(("eleven_v3", "eleven_v4")) else "plain"


# The voice's key and voice id go by provider-neutral names. The names they had until 0.2.x still work: read once
# here into the new ones when those are not set (a deployment's existing secrets keep working), never written back.
LEGACY_ENV = {"TTS_API_KEY": "ELEVENLABS_API_KEY", "TTS_VOICE_ID": "ELEVENLABS_VOICE_ID",
              "DOUBAO_API_KEY": "VOLC_SPEECH_API_KEY", "DOUBAO_TTS_VOICE": "VOLC_TTS_SPEAKER",
              "DOUBAO_ASR_SILENCE_MS": "VOLC_ASR_END_WINDOW_MS"}


def legacy_env() -> None:
    for new, old in LEGACY_ENV.items():
        if not os.getenv(new) and os.getenv(old):
            os.environ[new] = os.environ[old]


legacy_env()

# A key is named for the node it serves (ASR_API_KEY, TTS_API_KEY, JUDGE_API_KEY), whoever the provider is: recognition
# from one provider and the voice from another each have their own. One provider's key for both is given twice, or
# once under the provider's own older name, which both still read (env.py).
ELEVEN = {"docs": "elevenlabs.io/app/settings/api-keys", "key_pattern": r"^sk_[0-9a-f]{20,}$"}
DASHSCOPE = {"docs": "bailian.console.aliyun.com", "key_pattern": r"^sk-[0-9a-f]{20,}$"}

register("judge", "jev", _jev, [
    Setting("JUDGE_API_KEY", "Judge API key", "法官密钥", secret=True, required=_judge_key),
    Setting("JUDGE_MODEL", "Model", "模型", default="jev-latest"),
    # another service that speaks the same protocol (cookbook/stacks.md): its endpoint, and any header it asks for
    Setting("JUDGE_URL", "Endpoint", "接口地址", default="https://api.typesafe.ai/v1/systemone"),
    Setting("JUDGE_HEADERS", "Extra request headers (JSON)", "额外请求头（JSON）", hint='{"header-name": "value"}'),
    Setting("JUDGE_PROXY", "Reached through: (direct) | a proxy URL", "走哪里：（直连）| 代理地址", hint="http://127.0.0.1:1087"),
    Setting("JUDGE_TURN_QUESTION", "End-of-turn wording: engine | last_words", "「说完没」的问法：engine | last_words", default="engine"),
    Setting("JUDGE_QUESTIONS", "Question wording for: jev | bailian", "问法按哪家法官：jev | bailian", default="jev")],
    label="Jev", docs="console.typesafe.ai")
register("judge", "openai-compatible", _openai_judge, [
    Setting("JUDGE_BASE_URL", "Endpoint (OpenAI-compatible)", "接口地址（兼容 OpenAI）",
            required=lambda: not env("JUDGE_BASE_URL", "LLM_BASE_URL")),
    Setting("JUDGE_API_KEY", "API key", "密钥", secret=True),
    Setting("JUDGE_MODEL", "Model", "模型", required=lambda: not env("JUDGE_MODEL", "LLM_MODEL")),
    Setting("JUDGE_EXTRA_BODY", "Extra request body (JSON)", "额外请求体（JSON）", hint='{"enable_thinking": false}'),
    Setting("JUDGE_TURN_QUESTION", "End-of-turn wording: engine | last_words", "「说完没」的问法：engine | last_words", default="engine"),
    Setting("JUDGE_QUESTIONS", "Question wording for: jev | bailian", "问法按哪家法官：jev | bailian", default="jev")],
    label="OpenAI-compatible chat model")
register("llm", "openai-compatible", _openai_compat, [
    Setting("LLM_BASE_URL", "Endpoint (OpenAI-compatible)", "接口地址（兼容 OpenAI）", required=True),
    Setting("LLM_API_KEY", "API key", "密钥", secret=True, required=lambda: not _local_llm()),
    Setting("LLM_MODEL", "Model", "模型", required=True),
    Setting("LLM_TEMPERATURE", "Temperature", "温度", default="0.7"),
    Setting("LLM_EXTRA_BODY", "Extra request body (JSON)", "额外请求体（JSON）", hint='{"enable_thinking": false}'),
    Setting("LLM_PROXY", "Reached through: (system) | direct | a proxy URL", "走哪里：（系统）| direct | 代理地址",
            hint="http://127.0.0.1:1087")], label="OpenAI-compatible")
register("llm", "claude-code", _claude_code, [
    Setting("JEV_FAST_MODEL", "Fast model for talking (a Claude Code model: haiku, sonnet, ...)", "说话用的快模型（Claude Code 的模型：haiku、sonnet…）",
            required=True)], label="Claude Code's own model")
register("llm", "harness", _harness, [
    Setting("JEV_FAST_MODEL", "Fast model for talking (one of the harness's own, as provider/model)",
            "说话用的快模型（harness 自己的模型，写成 服务商/模型）", required=True)], label="The harness's own model")
register("asr", "elevenlabs", _scribe, [
    Setting("ASR_API_KEY", "ASR API key", "识别密钥", secret=True, required=_key("asr", "elevenlabs")),
    Setting("ELEVENLABS_ASR_MODEL", "Model", "模型", default="scribe_v3_live")], label="ElevenLabs Scribe", **ELEVEN)
register("asr", "dashscope", _paraformer, [
    Setting("ASR_API_KEY", "ASR API key (DashScope)", "识别密钥（百炼 DashScope）", secret=True, required=_key("asr", "dashscope")),
    Setting("DASHSCOPE_ASR_MODEL", "Model", "模型", default="paraformer-realtime-v2")],
    label="Paraformer (Alibaba Cloud Bailian)", **DASHSCOPE)
register("tts", "elevenlabs", _eleven_tts, [
    Setting("TTS_API_KEY", "TTS API key", "合成密钥", secret=True, required=_key("tts", "elevenlabs")),
    Setting("TTS_VOICE_ID", "Voice ID", "音色 ID", required=True, hint="elevenlabs.io/app/voice-library"),
    Setting("ELEVENLABS_TTS_MODEL", "Model", "模型", default="eleven_v4_turbo"),
    Setting("TTS_PROXY", "Reached through: (system) | direct | a proxy URL", "走哪里：（系统）| direct | 代理地址",
            hint="direct")], label="ElevenLabs", speech=_eleven_style, **ELEVEN)
register("tts", "dashscope", _cosyvoice, [
    Setting("TTS_API_KEY", "TTS API key (DashScope)", "合成密钥（百炼 DashScope）", secret=True, required=_key("tts", "dashscope")),
    Setting("DASHSCOPE_TTS_VOICE", "Voice", "音色", default="longxiaochun_v2"),
    Setting("DASHSCOPE_TTS_MODEL", "Model", "模型", default="cosyvoice-v2")], label="CosyVoice (Alibaba Cloud Bailian)", **DASHSCOPE)
# any service that speaks the OpenAI audio API (adapters/openai_speech.py): OpenAI, Groq, SiliconFlow, a local Whisper or
# Kokoro server... The key is optional: a server on this machine asks for none
register("asr", "openai-compatible", _openai_asr, [
    Setting("ASR_BASE_URL", "Endpoint (serves /audio/transcriptions)", "接口地址（提供 /audio/transcriptions）", required=True),
    Setting("ASR_API_KEY", "API key", "密钥", secret=True),
    Setting("ASR_MODEL", "Model", "模型", required=True)], label="OpenAI-compatible (any Whisper-style endpoint)")
register("tts", "openai-compatible", _openai_tts, [
    Setting("TTS_BASE_URL", "Endpoint (serves /audio/speech)", "接口地址（提供 /audio/speech）", required=True),
    Setting("TTS_API_KEY", "API key", "密钥", secret=True),
    Setting("TTS_MODEL", "Model", "模型", required=True),
    Setting("TTS_VOICE", "Voice", "音色"),
    Setting("TTS_FORMAT", "Audio format", "音频格式", default="mp3")], label="OpenAI-compatible (any /audio/speech endpoint)")
# Doubao Voice (Volcengine, mainland China): one speech key for recognition and synthesis, streamed both ways. The
# resource IDs name what the console has enabled; the defaults are the ones the current console enables.
# Key-free speech: sherpa-onnx recognizes offline and Edge TTS synthesizes through the same public endpoint the
# browser's read-aloud uses. Neither needs a key at all.
register("asr", "sherpa", _sherpa_asr, [
    Setting("SHERPA_MODEL_DIR", "Model folder (default ~/.jev-interaction/models/sherpa-onnx-streaming-zipformer-bilingual-zh-en-2023-02-20)",
            "模型目录")],
    label="sherpa-onnx (offline, no key, accurate Chinese)", docs="github.com/k2-fsa/sherpa-onnx")
register("tts", "edge", _edge_tts, [
    Setting("EDGE_TTS_VOICE", "Voice", "音色", default="zh-CN-XiaoxiaoNeural")],
    label="Edge TTS (free, no key)", docs="github.com/rany2/edge-tts")

DOUBAO = {"docs": "console.volcengine.com/speech/app",
          "key_pattern": r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"}


def _doubao_auth(kind: str) -> list:
    names = (ASR_KEYS if kind == "asr" else TTS_KEYS)["volcengine"]
    return [
        Setting(names[0], "Voice API key", "语音 API Key", secret=True,
                required=lambda: not (env(*names) or (os.getenv("DOUBAO_APP_ID") and os.getenv("DOUBAO_ACCESS_TOKEN")))),
        *DOUBAO_AUTH]


DOUBAO_AUTH = [
    Setting("DOUBAO_APP_ID", "App ID (old console, with the access token)", "App ID（旧版控制台，配 Access Token）"),
    Setting("DOUBAO_ACCESS_TOKEN", "Access token (old console, with the app ID)", "Access Token（旧版控制台，配 App ID）", secret=True)]
register("asr", "volcengine", _doubao_asr, [
    *_doubao_auth("asr"),
    Setting("DOUBAO_ASR_RESOURCE_ID", "Streaming recognition resource ID", "流式识别资源 ID", default="volc.seedasr.sauc.duration"),
    Setting("DOUBAO_ASR_SILENCE_MS", "Finalize a segment after (ms)", "分句判停静音（毫秒）", default="400")],
    label="Doubao Voice (Volcengine) streaming ASR", **DOUBAO)
register("tts", "volcengine", _doubao_tts, [
    *_doubao_auth("tts"),
    Setting("DOUBAO_TTS_RESOURCE_ID", "Synthesis resource ID", "合成资源 ID", default="seed-tts-2.0"),
    Setting("DOUBAO_TTS_VOICE", "Voice ID", "音色 ID", required=True, hint="zh_female_shuangkuaisisi_uranus_bigtts")],
    label="Doubao Voice (Volcengine) synthesis", **DOUBAO)


# ---------------------------------------------------------------- optional local models (no keys; CPU)
def _installed(module: str) -> bool:
    import importlib.util
    return importlib.util.find_spec(module) is not None


def _smart_turn(**_):
    """SmartTurn v3.2 (BSD-2-Clause, ~8 MB, CPU): `pip install "jev-interaction[sound]"`. None without onnxruntime."""
    if not _installed("onnxruntime"):
        return None
    from .smart_turn import SmartTurn
    return SmartTurn()


def _ecapa(**_):
    """ECAPA-TDNN speaker embeddings (speechbrain): `pip install "jev-interaction[voiceprint]"`. None without it."""
    if not _installed("speechbrain"):
        return None
    from .ecapa import EcapaEmbedder
    return EcapaEmbedder()


register("sound", "smart-turn", _smart_turn, label="SmartTurn v3.2")
register("voiceprint", "ecapa", _ecapa, label="ECAPA-TDNN (speechbrain)")


def _sherpa_speaker(**_):
    """CAM++ speaker embeddings on sherpa-onnx, no torch: `pip install "jev-interaction[speaker]"`. None without it."""
    if not _installed("sherpa_onnx"):
        return None
    from .sherpa_speaker import SherpaSpeakerEmbedder
    return SherpaSpeakerEmbedder()


register("voiceprint", "sherpa", _sherpa_speaker, label="CAM++ (sherpa-onnx)")


def _openai_vision(**options):
    """OpenAI-compatible multimodal vision observer (adapters/vision.py). Active only when VISION_MODEL is set."""
    if not (options.get("model") or os.getenv("VISION_MODEL")):
        return None
    if not (options.get("base_url") or os.getenv("VISION_BASE_URL") or os.getenv("LLM_BASE_URL")):
        return None
    from .vision import OpenAIVisionObserver
    return OpenAIVisionObserver(**options)


register("vision", "openai-compatible", _openai_vision, [
    Setting("VISION_BASE_URL", "Vision endpoint (defaults to LLM_BASE_URL)", "视觉接口地址（默认同大模型）"),
    Setting("VISION_API_KEY", "Vision API key (defaults to LLM_API_KEY)", "视觉密钥（默认同大模型）", secret=True),
    Setting("VISION_MODEL", "Vision model", "视觉模型", hint="grok-4.3"),
    Setting("VISION_TIMEOUT_S", "Vision timeout (s)", "视觉超时（秒）", default="3.2"),
    Setting("VISION_POSE_MODEL", "Optional MediaPipe Pose Lite .task path", "可选 MediaPipe Pose Lite 模型路径")],
    label="OpenAI-compatible vision model")
