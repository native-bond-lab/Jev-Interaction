"""An OpenAI-compatible chat model as the judge, for deployments where the systemone decision model is unreachable.

The engine asks its judge a batch of multiple-choice questions about one state (`judge/client.py`:

    {name: {type, instructions, criteria}}  ->  {name: {choice, probabilities}}

). A chat model answers in text, so this adapter asks it for a JSON object of per-choice probabilities and turns that
into the shape the engine already reads. Nothing else in the pipeline changes: the same questions, the same
thresholds, the same decision code.

    JUDGE_PROVIDER=openai-compatible
    JUDGE_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1   # or any compatible endpoint
    JUDGE_API_KEY=sk-...                                               # empty for a local server
    JUDGE_MODEL=qwen-flash

Why this is usable as a judge rather than a chat toy:

- Every choice is a key the model has to put a probability on, so one reply answers the whole batch — the engine's
  questions all arrive together for one moment of the call.
- `reasoningEffort`/thinking is switched off where the provider has the switch (`no_reasoning`): a judge must answer in
  well under a second, and a reasoning model that thinks first is useless here.
- The reply is parsed defensively. A judgement call never raises into the conversation: an unusable reply becomes an
  even split between the choices, which the engine's own thresholds already treat as "no opinion".
"""
from __future__ import annotations

import asyncio
import json
import os
import re

import httpx

from .openai_compat import no_reasoning

SYSTEM = """You are a turn-taking judge on a live phone call. You answer questions about ONE moment of the call.

Rules:
- Answer ONLY with a JSON object. No prose, no code fences.
- Include every question name given, as a key.
- Its value maps EVERY choice key of that question to a probability between 0 and 1.
- The probabilities for one question must sum to 1.
- Judge strictly from the state and the question. Do not invent facts.

About "has the user finished speaking": read their LAST sentence literally.
- A sentence that ends mid-phrase, mid-word, or without its object/predicate is NOT finished, however plausible the
  rest would be. `帮我看看今天的天` stops before its object: not finished. `我想问一下这个插件是` stops before its
  object: not finished.
- Only a sentence that reads as a complete thought is finished: `我想问一下这个插件是什么时候安装的。`
- Do not complete the sentence in your head and then call it finished. Judge what is written, not what it meant to be.
- Chinese has no word spacing: a trailing 是/的/和/在/把/给/让 with nothing after it is a cut-off sentence."""


def _clip(text, n=6000):
    text = str(text if text is not None else "")
    return text if len(text) <= n else text[:n] + "…"


class OpenAICompatJudge:
    def __init__(self, base_url: str | None = None, api_key: str | None = None, model: str | None = None,
                 timeout: float = 5.0):
        self.base_url = (base_url or os.getenv("JUDGE_BASE_URL", "") or os.getenv("LLM_BASE_URL", "")).rstrip("/")
        self.key = api_key if api_key is not None else (os.getenv("JUDGE_API_KEY") or os.getenv("LLM_API_KEY", ""))
        self.model = model or os.getenv("JUDGE_MODEL", "") or os.getenv("LLM_MODEL", "")
        if not self.base_url or not self.model:
            raise ValueError("set JUDGE_BASE_URL and JUDGE_MODEL (an OpenAI-compatible endpoint and one of its models)")
        self.timeout = timeout
        self.extra = {**no_reasoning(self.base_url), **json.loads(os.getenv("JUDGE_EXTRA_BODY", "") or "{}")}
        # trust_env=False: a system proxy on this machine made a direct provider call fail silently before
        self._http = httpx.AsyncClient(timeout=timeout, trust_env=False)

    # ------------------------------------------------------------------ the engine's one call
    async def ask(self, questions: dict, state) -> dict:
        asked = {}
        for name, q in (questions or {}).items():
            asked[name] = {"instructions": q.get("instructions", ""), "choices": list((q.get("criteria") or {}).keys())}
        if not asked:
            return {}
        state_text = state if isinstance(state, str) else json.dumps(state, ensure_ascii=False)
        prompt = (f"STATE:\n{_clip(state_text)}\n\nQUESTIONS:\n{json.dumps(asked, ensure_ascii=False, indent=1)}\n\n"
                  f"Reply with one JSON object: for each question name, every choice key mapped to a probability, "
                  f"summing to 1 per question.")
        text = await self._complete(prompt)
        return _parse(text, asked) or _uniform(asked)

    async def _complete(self, prompt: str) -> str:
        body = {
            "model": self.model,
            "messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": prompt}],
            "temperature": 0,
            "max_tokens": 400,
            **self.extra,
        }
        for attempt in (0, 1):
            try:
                r = await self._http.post(
                    f"{self.base_url}/chat/completions",
                    headers={"Authorization": f"Bearer {self.key}"} if self.key else {},
                    json=body)
                if r.status_code == 400 and self.extra and attempt == 0:
                    # this model has no such switch: drop it and ask once more (the responder adapter does the same)
                    self.extra = {}
                    continue
                if r.status_code != 200:
                    return ""
                choices = (r.json().get("choices") or [])
                return ((choices[0].get("message") or {}).get("content") or "") if choices else ""
            except (httpx.HTTPError, ValueError, KeyError):
                if attempt:
                    return ""
                await asyncio.sleep(0.05)
        return ""

    async def aclose(self):
        await self._http.aclose()


def _uniform(asked: dict) -> dict:
    """No opinion, in the shape the engine reads: every choice equally likely, so its thresholds decide."""
    out = {}
    for name, q in asked.items():
        keys = q["choices"] or []
        p = 1.0 / len(keys) if keys else 0.0
        out[name] = {"choice": keys[0] if keys else "", "probabilities": {k: p for k in keys}}
    return out


_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.S)


def _parse(text: str, asked: dict) -> dict | None:
    """The judge's JSON out of whatever surrounded it; None when nothing usable came back."""
    if not text:
        return None
    candidates = [m.group(1) for m in _FENCE.finditer(text)] + [text]
    for raw in candidates:
        start, end = raw.find("{"), raw.rfind("}")
        if start < 0 or end <= start:
            continue
        try:
            data = json.loads(raw[start:end + 1])
        except ValueError:
            continue
        if not isinstance(data, dict):
            continue
        out = {}
        for name, q in asked.items():
            keys = q["choices"]
            given = data.get(name)
            probs = {}
            if isinstance(given, dict):
                for k in keys:
                    v = given.get(k)
                    if isinstance(v, (int, float)) and not isinstance(v, bool):
                        probs[k] = max(0.0, min(1.0, float(v)))
            elif keys and isinstance(given, str) and given in keys:
                rest = max(1, len(keys) - 1)
                probs = {k: (0.9 if k == given else 0.1 / rest) for k in keys}
            if not probs:
                continue
            total = sum(probs.values())
            if total <= 0:
                continue
            probs = {k: v / total for k, v in probs.items()}     # the engine reads a distribution, never raw counts
            out[name] = {"choice": max(probs, key=probs.get), "probabilities": probs}
        if out:
            return out
    return None
