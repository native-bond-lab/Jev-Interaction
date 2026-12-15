---
title: Jev-Interaction
emoji: 🎙️
colorFrom: indigo
colorTo: green
sdk: docker
app_port: 8080
pinned: false
license: apache-2.0
short_description: Full-duplex voice, turn-taking judged by Jev
---

# Jev-Interaction on Hugging Face Spaces

End-to-end interactive instinct, from a cascade you can read.
Source: https://github.com/native-bond-lab/Jev-Interaction

🏆 Build of the Week at [TypeSafe](https://typesafe.ai).

Calls need keys: add these as Space secrets (`push_hf_space.sh` sets the limits below as variables on the first push):

| secret | value |
|---|---|
| `JUDGE_API_KEY` | the judge's key (Jev's by default) |
| `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL` | any OpenAI-compatible endpoint |
| `ASR_PROVIDER`, `TTS_PROVIDER` | `elevenlabs`, `dashscope`, `volcengine`, `openai-compatible`; `sherpa` (recognition) and `edge` (voice) need no key (no default) |
| `ASR_API_KEY`, `TTS_API_KEY`, `TTS_VOICE_ID` | the keys for the speech providers you picked, each named for its node (one provider for both: the same key twice) |
| `TTS_VOICES` | optional, a voice per persona: `companion=<voice id>,vera=<voice id>` |
| `MAX_CONCURRENT_CALLS` | e.g. `4`: every call is billed to the keys above |
| `MAX_CALL_SECONDS` | e.g. `300` |
| `MAX_CALL_MINUTES_PER_DAY` | e.g. `300`: all calls together, per UTC day |
| `MAX_WAITING_CALLS` | e.g. `20`: callers held in line when every line is taken (the page shows their place); beyond it they hear busy |
| `JEV_RECORD_CALLS` | `0`: keep no call logs of your visitors |
