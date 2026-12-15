import asyncio
import json
import pathlib
import time

import pytest

from jev_interaction import ArgmaxPolicy, Profile, SamplePolicy, ThresholdPolicy
from jev_interaction.adapters.base import Segment
from jev_interaction.judge import questions as Q


def test_policies():
    p = {"a": 0.2, "b": 0.7, "c": 0.1}
    assert ArgmaxPolicy().choose(p) == "b"
    assert SamplePolicy(rng=lambda: 0.1).choose(p) == "a"
    assert SamplePolicy(rng=lambda: 0.95).choose(p) == "c"
    assert SamplePolicy(rng=lambda: 0.95).choose(p, allowed=["a", "b"]) == "b"        # renormalised over what is allowed
    assert ThresholdPolicy({"b": 0.8}, fallback="a").choose(p) == "a"
    assert ThresholdPolicy({"b": 0.6}).choose(p) == "b"
    assert SamplePolicy(rng=lambda: 0.3).draw(0.4) and not SamplePolicy(rng=lambda: 0.5).draw(0.4)


def test_profile_reaches_the_judge_header():
    p = Profile("Elias Brandt", task="An archivist who keeps a caller company.", manner="Listens in complete silence.")
    assert p.short == "Elias"
    assert "On the call: Listens in complete silence." in p.judge_header()


def test_questions_offer_choices_by_pace():
    c = Q.floor_criteria("Mara", finish=True, overrule=False, aside=False, jump=True)
    assert set(c) == {"carry_on", "yield", "finish_first", "jump_in"}
    assert set(Q.listen("Mara")["criteria"]) == {"due", "fits", "quiet", "answer_due"}


from jev_interaction.testing import FakeASR, FakeJudge, FakeLLM, FakeVAD, scripted_session  # noqa: E402,F401


def make(answers, policies=None):
    return scripted_session(answers, policies)


TURN = {"done": {"finished": 0.9, "continuing": 0.1},
        "pace_patient": {"yes": 0.4, "no": 0.6},               # the pace: one yes/no fact per pace; the rest unanswered
        "listen": {"due": 0, "fits": 0, "quiet": 1.0, "answer_due": 0}}


async def test_a_finished_turn_is_answered_and_the_pace_timing_is_blended():
    s, events, judge = make(TURN, {"end_of_turn": SamplePolicy(rng=lambda: 0.1)})
    await s.on_segment(Segment("How was your day?"))
    await asyncio.sleep(0.05)
    assert "Chatty listener." in judge.asked[0][1]["call"]              # the persona's manner is in every state
    s.silence_ms = 400
    await s.tick()
    assert any(e["type"] == "line" and e["text"] == "Hey." for e in events)
    assert s.ledger.turns[0].text == "How was your day?" and "event: they spoke" in s.ledger.turns[0].data_line
    assert s.params().max_wait_ms == int(0.6 * 1200 + 0.4 * 2500)


async def test_talking_over_the_agent_never_pauses_the_line_and_the_floor_question_decides():
    s, events, _ = make({"floor": {"carry_on": 0.1, "yield": 0.8, "finish_first": 0.1, "jump_in": 0.0}})
    s.speaking = True
    s.ledger.agent("So the thing about my morning is")
    s.vad.voice = True
    for _ in range(3):
        await s.on_audio(b"\x00" * 6400)
    assert not any(e["type"] in ("hold", "stop") for e in events)        # a voice over the line: no clock touches it
    await s.on_segment(Segment("Wait, can I ask something?"))
    await asyncio.sleep(0.05)
    assert any(e["type"] == "stop" for e in events)
    assert s.ledger.last_agent().cut


async def test_words_not_yet_closed_are_put_to_jev_once_the_voice_has_been_over_the_line_a_while():
    s, events, judge = make({"floor": {"carry_on": 0.9, "yield": 0.1, "finish_first": 0.0, "jump_in": 0.0}})
    s.speaking = True
    s.ledger.agent("So the thing about my morning is")
    s.vad.voice = True
    await s.on_audio(b"\x00" * 6400)
    await s.on_segment(Segment("wait", final=False))                     # 200 ms over the line: too soon to ask
    await asyncio.sleep(0.05)
    assert not judge.asked
    await s.on_audio(b"\x00" * 6400)                                    # 400 ms, and there are words: Jev is asked
    await asyncio.sleep(0.05)
    assert len(judge.asked) == 1 and 'the user is saying: "wait"' in judge.asked[0][1]
    assert not any(e["type"] in ("stop", "decision") for e in events) and s.utt is not None   # "carry on": nothing happens
    await s.on_segment(Segment("wait can I", final=False))               # more words, but not yet as much voice again
    await asyncio.sleep(0.05)
    assert len(judge.asked) == 1
    judge.answers = {"floor": {"carry_on": 0.1, "yield": 0.8, "finish_first": 0.1, "jump_in": 0.0}}
    for _ in range(2):
        await s.on_audio(b"\x00" * 6400)
    await asyncio.sleep(0.05)
    assert len(judge.asked) == 2 and any(e["type"] == "stop" for e in events)   # the user needs the floor: the line stops
    assert s.utt is not None and not s.utt.segments                      # before the recognizer has closed a word
    stop = [e for e in events if e["type"] == "decision"][-1]
    assert stop["action"] == "yield" and stop["early"]


async def test_a_clear_short_asr_interrupt_still_stops_the_agents_reply_immediately():
    s, events, _ = make({"floor": {"carry_on": 0.02, "yield": 0.96, "finish_first": 0.02}})
    s.speaking = True
    s.ledger.agent("The answer is that the change should preserve the existing behavior.")
    s.vad.voice = True

    await s.on_audio(b"\x00" * 6400)
    await s.on_segment(Segment("停", final=False))
    await s.on_audio(b"\x00" * 6400)
    await asyncio.sleep(0.05)

    decision = next(e for e in events if e.get("type") == "decision" and e.get("what") == "floor")
    assert decision["action"] == "yield" and decision["early"]
    assert any(e["type"] == "stop" for e in events)


async def test_a_sound_over_the_line_with_no_words_asks_nothing():
    s, events, judge = make({"floor": {"carry_on": 0.1, "yield": 0.9}})
    s.speaking = True
    s.ledger.agent("So the thing about my morning is")
    s.vad.voice = True
    for _ in range(5):
        await s.on_audio(b"\x00" * 6400)                                # a laugh, a second long
    assert not judge.asked and not events


QUIET_FACTS = {"turn": {"theirs": 0.1, "ours": 0.9}, "busy": {"busy": 0.0, "not_busy": 1.0},
               "bye": {"goodbye": 0.0, "going": 1.0}, "gone": {"unanswered": 0.0, "not_yet": 1.0}}


def quiet_facts(**changed) -> dict:
    """A fake judge's answers to the quiet facts, asked in both option orders (decisions/quiet.py)."""
    facts = {**QUIET_FACTS, **changed}
    return {**facts, **{k + "__r": v for k, v in facts.items()}}


async def test_a_quiet_line_may_be_picked_up_and_hang_up_is_never_first():
    s, events, _ = make(quiet_facts(bye={"goodbye": 0.95, "going": 0.05}))
    s.ledger.agent("Bye then.")
    await s.ask_quiet(30.0)                                              # the call has ended, but nothing was said into
    done = [e for e in events if e.get("what") == "quiet"]               # the quiet yet: she checks first
    assert done[-1]["action"] == "check" and not s.hanging_up and s.spoke_into_quiet == 1
    s.speaking = False
    await s.ask_quiet(30.0)
    assert [e for e in events if e.get("what") == "quiet"][-1]["action"] == "hang_up" and s.hanging_up


async def test_what_is_done_in_a_quiet_follows_whose_move_it_is_and_how_long_it_has_been():
    async def after(quiet_s, pace="normal", **facts):
        s, events, _ = make(quiet_facts(**facts))
        s.pace = pace
        s.ledger.agent("So that was my week.")
        await s.ask_quiet(quiet_s)
        return next(e["action"] for e in events if e.get("what") == "quiet")
    theirs = {"turn": {"theirs": 0.9, "ours": 0.1}}
    assert await after(4.0) == "wait" and await after(8.0) == "go_on"            # her own move: after the pace's lead_after_s
    assert await after(4.0, "narrate") == "go_on" and await after(8.0, "patient") == "wait"
    assert await after(8.0, **theirs) == "wait" and await after(12.0, **theirs) == "check"    # theirs: let it be, then check
    assert await after(12.0, busy={"busy": 0.9, "not_busy": 0.1}) == "check"     # "one moment": theirs as well
    s, events, _ = make({})                                                      # a judge that answers nothing: nothing said
    await s.ask_quiet(30.0)
    assert not any(e["type"] == "line" for e in events)


def test_a_profile_brings_its_own_policies(tmp_path):
    f = tmp_path / "support.yaml"
    f.write_text("name: Sam\ntask: support\npolicies:\n  floor: {type: threshold, default: 0.7, fallback: carry_on}\n  quiet: argmax\n")
    p = Profile.load(f)
    assert isinstance(p.policies["floor"], ThresholdPolicy) and p.policies["floor"].default == 0.7
    assert isinstance(p.policies["quiet"], ArgmaxPolicy)


def loud(db: float) -> bytes:
    """A 200 ms PCM16 frame at roughly this loudness in dB (a square wave at that RMS)."""
    import numpy as np
    a = int(32767 * 10 ** (db / 20))
    return (np.array([a, -a] * 1600, dtype=np.int16)).tobytes()


async def test_a_pause_asks_only_what_is_read_and_the_draw_does_not_wait():
    s, events, judge = make(TURN, {"end_of_turn": SamplePolicy(rng=lambda: 0.1)})
    await s.on_segment(Segment("So what do you think?"))
    await asyncio.sleep(0.05)
    asked = judge.asked[0][0]
    assert "done" in asked and "pace_patient" in asked and "wait" not in asked and "kind" not in asked   # nothing reads those
    assert "pace" not in asked and "pace_normal" not in asked  # the pace a call starts in is none of the others being so
    s.silence_ms = 200                                         # one frame of quiet: the answer is drawn on at once
    await s.tick()
    assert any(e.get("what") == "end_of_turn" and e["go"] for e in events)


async def test_the_last_words_wording_asks_about_the_users_words_both_ways_round_and_averages():
    answers = {**TURN, "done": {"finished": 0.9, "continuing": 0.1}, "done_again": {"finished": 0.5, "continuing": 0.5}}
    s, events, judge = make(answers, {"end_of_turn": SamplePolicy(rng=lambda: 0.1)})
    s.cfg.turn_question = "last_words"
    await s.on_segment(Segment("So what do you think?"))
    await asyncio.sleep(0.05)
    asked, state = judge.asked[0]
    assert {"done", "done_again", "pace_patient"} <= asked             # the other questions ride along and read the text under `call`
    from jev_interaction.judge import questions as Q
    both = Q.last_words()
    assert list(both["done"]["criteria"]) == ["finished", "continuing"] and list(both["done_again"]["criteria"]) == ["continuing", "finished"]
    assert state["user_latest_words"] == "So what do you think?" and "Phone call between the user and" in state["call"]
    assert abs(s.judged["finished"] - 0.7) < 1e-9              # the two orders, averaged


async def test_not_said_to_me_is_offered_only_after_the_first_answer_and_drops_the_words():
    answers = {**TURN, "addressed": {"agent": 0.2, "someone_else": 0.8}}
    s, events, judge = make(answers, {"end_of_turn": SamplePolicy(rng=lambda: 0.1)})
    s.cfg.not_for_me = True
    await s.on_segment(Segment("Turn off the lights."))         # the call's first words: always the caller's
    await asyncio.sleep(0.05)
    assert s.utt is not None and not any(e.get("what") == "not_for_me" for e in events)
    s.user_turns = 1                                           # after one answer the choice is offered
    s.utt = None
    await s.on_segment(Segment("Honey, did you feed the cat?"))
    await asyncio.sleep(0.05)
    assert any(e.get("what") == "not_for_me" and e["why"] == "jev" for e in events)
    assert s.utt is None and not s.ledger.turns


async def test_a_voice_far_under_the_caller_is_not_answered():
    s, events, _ = make(TURN, {"end_of_turn": SamplePolicy(rng=lambda: 0.1)})
    s.cfg.far_db = 10
    s.caller_levels = [-14.0]                                  # the caller's answered words
    s.vad.voice = True
    for _ in range(5):
        await s.on_audio(loud(-30))                           # 16 dB under the caller: the room, not the caller
    s.vad.voice = False
    await s.on_segment(Segment("We should water the plants later."))
    await asyncio.sleep(0.05)
    assert any(e.get("what") == "not_for_me" and e["why"] == "far" for e in events)
    assert not any(e["type"] == "line" for e in events)


async def test_a_long_listening_sound_is_dropped():
    s, events, _ = make(TURN)
    s.cfg.listen_max_words = 3
    s.llm.out = ["Oh yeah? What do you have in mind?"]
    s._open_utterance()
    s.utt.segments.append((0.0, "so I was thinking,"))
    await s.listen_in()
    assert not any(e["type"] == "listen" for e in events) and not s.utt.asides      # not voiced, not in the record


def test_presets_carry_recommended_and_tested_settings():
    from jev_interaction.presets import config
    prod = config("recommended")
    assert config("production") == prod                                  # its earlier name
    assert prod.quiet_marks_s[-1] == 240.0 and prod.overlap_ask_ms == 400 and not prod.not_for_me
    tested = config("tested", language="zh")
    assert tested.overlap_ask_ms == 1000 and tested.not_for_me and tested.far_db == 10.0 and tested.language == "zh"
    with pytest.raises(KeyError):
        config("nope")


def test_every_example_profile_loads_with_a_card():
    import pathlib
    for f in sorted((pathlib.Path(__file__).resolve().parents[1] / "jev_interaction" / "profiles").glob("*.yaml")):
        p = Profile.load(f)
        d = p.extra.get("display") or {}
        assert p.name and p.manner and d.get("title") and d.get("title_zh") and d.get("language") in ("en", "zh"), f.name


def test_dashscope_messages_and_closed_sentences():
    from jev_interaction.adapters.dashscope_asr import closed_sentence, finish_task, run_task
    from jev_interaction.adapters.dashscope_tts import tts_continue, tts_run_task
    rt = run_task("t1", "paraformer-realtime-v2", 16000, ["zh", "en"], 400)
    assert rt["header"]["action"] == "run-task" and rt["payload"]["parameters"]["sample_rate"] == 16000
    assert finish_task("t1")["header"]["task_id"] == "t1"
    partial = {"header": {"event": "result-generated"}, "payload": {"output": {"sentence": {"text": "你好", "end_time": None}}}}
    done = {"header": {"event": "result-generated"}, "payload": {"output": {"sentence": {"text": "你好呀。", "sentence_end": True}}}}
    assert closed_sentence(partial) is None and closed_sentence(done) == "你好呀。"
    assert tts_run_task("t2", "cosyvoice-v2", "longcheng_v2", 24000)["payload"]["parameters"]["voice"] == "longcheng_v2"
    assert tts_continue("t2", "嗨")["payload"]["input"]["text"] == "嗨"


def test_reasoning_is_switched_off_where_the_provider_has_a_switch():
    from jev_interaction.adapters.openai_compat import no_reasoning
    assert no_reasoning("https://api.x.ai/v1") == {"reasoning_effort": "none"}
    assert no_reasoning("https://ark.ap-southeast.bytepluses.com/api/v3") == {"thinking": {"type": "disabled"}}
    assert no_reasoning("https://dashscope.aliyuncs.com/compatible-mode/v1") == {"enable_thinking": False}
    assert no_reasoning("https://api.openai.com/v1") == {} and no_reasoning("http://localhost:11434/v1") == {}


async def test_a_failing_judge_leaves_the_line_playing():
    class BrokenJudge:
        async def ask(self, questions, state):
            raise RuntimeError("judge down")
    s, events, _ = make({})
    s.judge = BrokenJudge()
    s.speaking = True
    s.ledger.agent("So the thing about my morning is")
    s.vad.voice = True
    for _ in range(3):
        await s.on_audio(b"\x00" * 6400)
    await s.on_segment(Segment("Wait, what?"))
    await asyncio.sleep(0.05)
    assert not any(e["type"] == "stop" for e in events)
    assert any(e["type"] == "error" and e["what"] == "judge" for e in events)


def test_settings_are_written_only_from_this_servers_own_page(monkeypatch):
    from jev_interaction.server import settings as S
    monkeypatch.delenv("SETTINGS_WRITABLE", raising=False)
    assert S.is_writable("127.0.0.1", "localhost:8080", "http://localhost:8080")
    assert S.is_writable("::1", "[::1]:8080", "")
    assert not S.is_writable("192.168.1.9", "localhost:8080", "")                    # another machine
    assert not S.is_writable("127.0.0.1", "localhost:8080", "https://evil.example")    # another site in this browser
    assert not S.is_writable("127.0.0.1", "evil.example:8080", "http://evil.example")  # DNS rebinding


def test_settings_write_keeps_other_lines_and_rejects_unknown_names(tmp_path, monkeypatch):
    from jev_interaction.server import settings as S
    env = tmp_path / ".env"
    env.write_text("# keys\nJEV_API_KEY=old\nOTHER=1\n")
    monkeypatch.setattr(S, "ENV_FILE", env)
    S.write({"JEV_API_KEY": "new", "LLM_MODEL": "grok-4.3"})          # given under its old name, kept under the new one
    text = env.read_text()
    assert "# keys" in text and "JUDGE_API_KEY=new" in text and "OTHER=1" in text and "LLM_MODEL=grok-4.3" in text
    with pytest.raises(KeyError):
        S.write({"PATH": "/tmp"})


def test_the_voice_key_is_tts_api_key_and_the_old_names_still_work(monkeypatch):
    from jev_interaction.adapters import registry as R
    from jev_interaction.adapters.elevenlabs_tts import ElevenLabsTTS
    for k in ("TTS_API_KEY", "TTS_VOICE_ID"):
        monkeypatch.setenv(k, "x")                                     # so that teardown removes what legacy_env sets
        monkeypatch.delenv(k)
    monkeypatch.setenv("ELEVENLABS_API_KEY", "sk_old")                  # a deployment's secrets from 0.2.x
    monkeypatch.setenv("ELEVENLABS_VOICE_ID", "v_old")
    tts = ElevenLabsTTS()
    assert (tts.key, tts.voice) == ("sk_old", "v_old")
    R.legacy_env()
    monkeypatch.setenv("TTS_PROVIDER", "elevenlabs")
    assert "TTS_API_KEY" not in R.missing_settings() and "TTS_VOICE_ID" not in R.missing_settings()
    monkeypatch.setenv("TTS_API_KEY", "sk_new")                         # the new name wins
    assert ElevenLabsTTS().key == "sk_new"
    names = {s.name for p in R._PROVIDERS.values() for s in p.settings}
    assert "TTS_API_KEY" in names and not any(n.startswith("ELEVENLABS_API") or n == "ELEVENLABS_VOICE_ID" for n in names)


def test_provider_registry_drives_factories_health_and_settings(monkeypatch):
    from jev_interaction.adapters import registry as R
    for k in ("JEV_API_KEY", "JUDGE_API_KEY", "JUDGE_URL", "JEV_URL", "ASR_API_KEY", "LLM_API_KEY", "LLM_BASE_URL", "TTS_API_KEY", "TTS_VOICE_ID", "ELEVENLABS_API_KEY", "ELEVENLABS_VOICE_ID", "DASHSCOPE_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    for k in ("ASR_PROVIDER", "TTS_PROVIDER", "LLM_MODEL"):
        monkeypatch.delenv(k, raising=False)
    assert R.missing_settings() == ["JUDGE_API_KEY", "LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL", "ASR_PROVIDER", "TTS_PROVIDER"]
    monkeypatch.setenv("ASR_PROVIDER", "dashscope")                    # speech is never chosen for the user
    monkeypatch.setenv("TTS_PROVIDER", "elevenlabs")
    monkeypatch.setenv("LLM_MODEL", "llama3")
    assert R.missing_settings() == ["JUDGE_API_KEY", "LLM_BASE_URL", "LLM_API_KEY", "ASR_API_KEY", "TTS_API_KEY",
                                    "TTS_VOICE_ID"]
    monkeypatch.setenv("DASHSCOPE_API_KEY", "sk-dash")                 # a provider's own older name still answers its node
    assert "ASR_API_KEY" not in R.missing_settings() and "TTS_API_KEY" in R.missing_settings()
    monkeypatch.setenv("JEV_API_KEY", "k")                             # ... and so does the judge's
    assert "JUDGE_API_KEY" not in R.missing_settings()
    monkeypatch.delenv("JEV_API_KEY")
    monkeypatch.setenv("JUDGE_URL", "http://192.168.1.20:8000/v1/systemone")   # a judge on your own network asks for none
    assert "JUDGE_API_KEY" not in R.missing_settings()
    monkeypatch.setenv("LLM_BASE_URL", "http://localhost:11434/v1")      # a local model needs no key
    assert "LLM_API_KEY" not in R.missing_settings()
    R.register("asr", "toy", lambda language="en", **_: ("toy-asr", language), [R.Setting("TOY_KEY", "Toy key", secret=True, required=True)])
    monkeypatch.setenv("ASR_PROVIDER", "toy")
    assert R.create("asr", language="zh") == ("toy-asr", "zh") and "TOY_KEY" in R.missing_settings()
    from jev_interaction.server import settings as S
    asr = next(s for s in S.steps() if s["id"] == "asr")
    toy = next(p for p in asr["providers"] if p["name"] == "toy")
    assert asr["selected"] == "toy" and toy["missing"] == ["TOY_KEY"] and not asr["ready"]
    R._PROVIDERS.pop(("asr", "toy"))


def test_each_speech_node_reads_its_own_key(monkeypatch):
    from jev_interaction.adapters.elevenlabs_tts import ElevenLabsTTS
    from jev_interaction.adapters.openai_speech import OpenAICompatTTS
    from jev_interaction.adapters.scribe import ScribeRealtime
    for k in ("ASR_API_KEY", "TTS_API_KEY", "ELEVENLABS_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("TTS_VOICE_ID", "v")
    monkeypatch.setenv("TTS_API_KEY", "sk_voice")                       # one ElevenLabs key given as before: both read it
    assert ScribeRealtime().key == "sk_voice" and ElevenLabsTTS().key == "sk_voice"
    monkeypatch.setenv("ASR_API_KEY", "sk_ears")                        # ElevenLabs hears, another service speaks:
    monkeypatch.setenv("TTS_BASE_URL", "http://localhost:8880/v1")      # neither is sent the other's key
    monkeypatch.setenv("TTS_MODEL", "kokoro")
    assert ScribeRealtime().key == "sk_ears" and OpenAICompatTTS().key == "sk_voice"


def test_a_local_address_is_one_on_this_machine_or_network():
    from jev_interaction.env import env, is_local
    for url in ("http://localhost:11434/v1", "http://127.0.0.1:8000", "http://[::1]:8000/v1", "http://192.168.1.20:8000/v1",
                "http://10.0.0.3/v1", "http://host.docker.internal:11434/v1", "http://ollama:11434/v1", "http://gpu-box.local/v1"):
        assert is_local(url), url
    for url in ("", "https://api.x.ai/v1", "https://dashscope.aliyuncs.com/compatible-mode/v1", "https://8.8.8.8/v1"):
        assert not is_local(url), url
    assert env("NOT_SET_ANYWHERE", default="d") == "d"


def test_no_speech_provider_is_chosen_for_the_user(monkeypatch):
    from jev_interaction.adapters import registry as R
    monkeypatch.delenv("TTS_PROVIDER", raising=False)
    assert R.selected("tts") is None and R.speech_style() == "plain"
    with pytest.raises(R.NotChosen):
        R.create("tts")


def test_the_language_model_is_told_how_to_write_for_the_voice(monkeypatch):
    from jev_interaction.adapters import registry as R
    monkeypatch.setenv("TTS_PROVIDER", "elevenlabs")
    monkeypatch.setenv("ELEVENLABS_TTS_MODEL", "eleven_v4_turbo")
    assert R.speech_style() == "audio_tags" and "[laughs]" in R.speech_prompt()
    s, _, _ = make({})
    assert "[laughs]" in s.system                                          # the session picks it up from the registry
    monkeypatch.setenv("ELEVENLABS_TTS_MODEL", "eleven_multilingual_v2")   # an older model reads tags aloud
    assert R.speech_style() == "plain"
    monkeypatch.setenv("TTS_PROVIDER", "dashscope")
    assert R.speech_style() == "plain" and "no stage directions" in R.speech_prompt()
    R.register_style("whisper_only", "Whisper everything.")
    R.register("tts", "toy", lambda **_: None, speech=lambda: "whisper_only")
    assert R.speech_prompt("toy") == "Whisper everything."
    R._PROVIDERS.pop(("tts", "toy"))


def test_a_pasted_key_is_recognised_by_its_shape():
    from jev_interaction.adapters import registry as R
    ids = lambda kind, key: [c["id"] for c in R.detect(kind, key)]  # noqa: E731
    assert ids("llm", "xai-" + "a" * 40) == ["xai"]
    assert ids("llm", "sk-proj-" + "a" * 40) == ["openai"]
    assert ids("llm", "sk-or-v1-" + "a" * 40) == ["openrouter"]
    assert ids("llm", "gsk_" + "a" * 40) == ["groq"]
    plain = ids("llm", "sk-" + "0123456789abcdef" * 2)                  # several vendors share this shape: all offered
    assert {"openai", "deepseek", "dashscope", "moonshot"} <= set(plain)
    assert ids("llm", "01234567-89ab-cdef-0123-456789abcdef")[:2] == ["volcengine", "byteplus"]
    assert ids("tts", "sk_" + "0123456789abcdef" * 3) == ["elevenlabs"]
    assert ids("asr", "sk-" + "0123456789abcdef" * 2) == ["dashscope"]
    assert R.detect("llm", "") == []


def test_reference_setups_match_env_example_and_are_not_the_default():
    from jev_interaction.server import settings as S
    text = (pathlib.Path(__file__).resolve().parents[1] / ".env.example").read_text(encoding="utf-8")
    active = S.parse_env(pathlib.Path(__file__).resolve().parents[1] / ".env.example")
    for name, values in S.TEMPLATES.items():
        for k, v in values.items():
            assert active.get(k) == v or f"# {k}={v}" in text, (name, k, v)
    for k in ("LLM_BASE_URL", "LLM_MODEL", "ASR_PROVIDER", "TTS_PROVIDER"):
        assert active[k] == ""                                             # vendors are the user's choice


def test_profiles_by_id_and_user_override(tmp_path, monkeypatch):
    from jev_interaction.server import paths
    monkeypatch.setenv("JEV_HOME", str(tmp_path))
    found = paths.profiles()
    assert {"companion", "support", "vera", "puppy_zh"} <= set(found)
    (tmp_path / "profiles").mkdir()
    mine = tmp_path / "profiles" / "support.yaml"
    mine.write_text("name: Mine\n", encoding="utf-8")
    assert paths.profiles()["support"] == mine
    assert paths.env_file() == tmp_path / ".env"
    assert Profile.load("support").name and Profile.load(mine).name == "Mine"


def test_voice_overrides(monkeypatch):
    from jev_interaction.server import app as server
    monkeypatch.setenv("TTS_VOICES", "companion=abc, vera = xyz ,bad,=nope")
    assert server.voice_overrides() == {"companion": "abc", "vera": "xyz"}


def test_key_fields_are_not_password_fields():
    """Browser password managers save the first key typed into a password field and fill it into every other one."""
    web = pathlib.Path(__file__).resolve().parents[1] / "jev_interaction" / "server" / "web"
    for f in web.glob("*.*"):
        text = f.read_text(encoding="utf-8")
        assert "type: 'password'" not in text and 'type="password"' not in text and "? 'text' : 'password'" not in text, f.name


async def test_the_agents_own_words_back_through_the_microphone_are_not_the_users():
    s, events, _ = make({"floor": {"carry_on": 0.0, "yield": 1.0, "finish_first": 0.0, "jump_in": 0.0}})
    s.speaking = True
    s.ledger.agent("So the thing about my morning is the swell came in early.")
    s.lines["a"] = "So the thing about my morning is the swell came in early."
    await s.on_segment(Segment("the thing about my morning"))            # a speaker next to the microphone
    await asyncio.sleep(0.05)
    assert s.utt is None and not any(e["type"] in ("stop", "user") for e in events)
    await s.on_segment(Segment("Wait, can I ask something?"))            # the user's own words still take the floor
    await asyncio.sleep(0.05)
    assert any(e["type"] == "stop" for e in events)


async def test_the_echo_that_comes_back_just_after_the_line_or_misheard_is_still_the_agents():
    s, events, _ = make({})
    line = "[softly] 嗯，我刚泡了杯红豆沙，要不要我陪你坐会儿？"
    s.ledger.agent(line)
    s.lines["a"] = line
    s.speaking = True
    await s.on_client({"type": "playback", "state": "idle"})            # the line has just stopped playing
    await s.on_segment(Segment("我刚泡了杯红豆沙要不要我陪你做会儿"))          # misheard, and a moment late
    await asyncio.sleep(0.05)
    assert s.utt is None and not any(e["type"] == "user" for e in events)
    await s.on_segment(Segment("好的"))                                   # a short word of the user's is theirs
    assert s.utt is not None
    s.utt = None
    s.played_until -= 5                                                  # long after: the same words are the user's
    await s.on_segment(Segment("我刚泡了杯红豆沙"))
    assert s.utt is not None


async def test_a_growing_asr_snapshot_replaces_the_half_sentence_before_the_agent_answers():
    s, events, _ = make({"done": {"finished": 0.9, "continuing": 0.1}})
    s.llm.out = ("我会先核对当前任务状态，再给你准确结果。",)

    await s.on_segment(Segment("这个 back case 翻好"))
    await asyncio.sleep(0.05)  # let the first turn judgment settle before the recognizer revises its snapshot
    await s.on_segment(Segment("这个 back case 翻好了吗？", revises=True))
    assert s.utt is not None
    assert s.utt.text == "这个 back case 翻好了吗？"
    assert len(s.utt.segments) == 1

    s.silence_ms = 200
    await s.tick()

    assert any(e["type"] == "line" and e["text"] == "我会先核对当前任务状态，再给你准确结果。" for e in events)
    user_turn = next(turn for turn in s.ledger.turns if turn.role == "user")
    assert user_turn.text == "这个 back case 翻好了吗？"


async def test_the_users_repeated_words_are_kept_when_the_microphone_detects_their_voice():
    s, events, _ = make({})
    line = "我刚泡了杯红豆沙，要不要我陪你坐会儿？"
    s.ledger.agent(line)
    s.lines["a"] = line
    s.speaking = True
    s.vad.voice = True
    await s.on_audio(b"\x00" * 6400)

    await s.on_segment(Segment(line))

    assert s.utt is not None and s.utt.text == line
    assert any(e["type"] == "user" and line in e["text"] for e in events)


async def test_a_short_tts_echo_fragment_does_not_trigger_jev_but_real_sustained_voice_still_interrupts():
    from jev_interaction.config import barge_stop_after_ms

    s, events, judge = make({"floor": {"carry_on": 0.0, "yield": 1.0, "finish_first": 0.0, "jump_in": 0.0}})
    s.speaking = True
    s.ledger.agent("刚问了编程助手，我马上告诉你。")
    s.lines["a"] = "刚问了编程助手，我马上告诉你。"
    s.vad.voice = True

    await s.on_audio(b"\x00" * 6400)
    await s.on_segment(Segment("刚", final=False))
    await asyncio.sleep(0.05)

    assert not judge.asked
    assert not any(event["type"] == "stop" for event in events)

    for _ in range(barge_stop_after_ms() // s.cfg.frame_ms + 1):
        await s.on_audio(b"\x00" * 6400)
    await asyncio.sleep(0.05)

    assert any(event["type"] == "stop" for event in events)  # sustained speech still uses the unchanged hard stop


async def test_a_final_user_word_matching_the_start_of_the_agents_line_is_kept():
    s, events, _ = make({})
    s.speaking = True
    s.ledger.agent("刚问了编程助手，我马上告诉你。")
    s.lines["a"] = "刚问了编程助手，我马上告诉你。"
    s.voice_since_result = s.cfg.voice_min_ms

    await s.on_segment(Segment("刚"))

    assert s.utt is not None and s.utt.text == "刚"
    assert any(event["type"] == "user" and event.get("text") == "刚" for event in events)


async def test_user_speech_before_the_first_reply_audio_cancels_it_and_waits_for_their_turn():
    from jev_interaction.utterance import Utterance

    s, events, judge = make({"done": {"finished": 0.1, "continuing": 0.9}})
    started = asyncio.Event()

    class WaitingResponder:
        async def lines(self, messages, max_tokens=160):
            started.set()
            await asyncio.Future()
            yield "This pending reply must not be played."

    s.llm = WaitingResponder()
    s.utt = Utterance(1, time.monotonic(), [(0.0, "Please answer this.")])
    response = s._spawn(s.respond("spoke"))
    await asyncio.wait_for(started.wait(), timeout=1.0)

    await s.on_segment(Segment("Wait, I'm still thinking."))
    await asyncio.sleep(0.05)

    assert response.cancelled()
    assert s.utt is not None and s.utt.text == "Wait, I'm still thinking."
    assert s.user_pending and not s.generating and not s.speaking
    assert "done" in {name for asked, _ in judge.asked for name in asked}
    assert not any(e["type"] == "line" and e["text"] == "This pending reply must not be played."
                   for e in events)
    assert any(e["type"] == "stop" for e in events)


async def test_vad_noise_before_asr_words_does_not_cancel_a_pending_reply():
    from jev_interaction.utterance import Utterance

    s, events, _ = make({})
    started = asyncio.Event()

    class WaitingResponder:
        async def lines(self, messages, max_tokens=160):
            started.set()
            await asyncio.Future()
            yield "This pending reply must not be played."

    s.llm = WaitingResponder()
    s.utt = Utterance(1, time.monotonic(), [(0.0, "Please answer this.")])
    response = s._spawn(s.respond("spoke"))
    await asyncio.wait_for(started.wait(), timeout=1.0)

    s.vad.voice = True
    await s.on_audio(b"\x00" * 6400)
    await asyncio.sleep(0.05)

    assert not response.cancelled()
    assert s.generating and not s.speaking

    await s.on_segment(Segment("Wait, I'm still thinking.", final=False))
    await asyncio.sleep(0.05)

    assert response.cancelled()
    assert s.utt is not None and s.utt.heard == "Wait, I'm still thinking."
    assert not s.generating and not s.speaking
    assert not any(e["type"] == "line" and e["text"] == "This pending reply must not be played."
                   for e in events)
    assert any(e["type"] == "stop" for e in events)


async def test_user_voice_before_playback_is_not_hidden_by_the_playback_vad_threshold():
    from jev_interaction.utterance import Utterance

    line_sent = asyncio.Event()

    async def notify(event):
        if event["type"] == "line":
            line_sent.set()

    s, _, _ = scripted_session(send=notify)
    started = asyncio.Event()

    class PlaybackAwareVAD:
        def __init__(self):
            self.playing = []

        def voiced_ms(self, pcm, playing):
            self.playing.append(playing)
            return 80 if not playing else 0

    class StreamingResponder:
        async def lines(self, messages, max_tokens=160):
            started.set()
            yield "The reply is queued but not audible yet."
            await asyncio.Future()

    vad = PlaybackAwareVAD()
    s.vad = vad
    s.llm = StreamingResponder()
    s.utt = Utterance(1, time.monotonic(), [(0.0, "Please answer this.")])
    response = s._spawn(s.respond("spoke"))
    await asyncio.wait_for(started.wait(), timeout=1.0)
    await asyncio.wait_for(line_sent.wait(), timeout=1.0)
    assert s.speaking and not s.response_state["played"]

    await s.on_audio(b"\x00" * 6400)
    assert not response.cancelled()
    await s.on_segment(Segment("I'm not finished yet.", final=False))
    await asyncio.sleep(0.05)

    assert vad.playing == [False]
    assert response.cancelled()
    assert s.utt is not None and s.utt.heard == "I'm not finished yet."
    assert not s.generating and not s.speaking


async def test_a_sentence_of_voice_that_woke_it_with_no_recognized_words_is_asked_again():
    s, events, _ = make({})
    s.speak_language = "zh"
    s.asleep = True
    await s.wake("voice")

    s.vad.voice = True
    await s.on_audio(b"\x00" * 6400)
    s.vad.voice = False
    for _ in range(8):
        await s.on_audio(b"\x00" * 6400)

    assert s.utt is None and not s.asleep and s.woke == "voice"
    deadline = time.monotonic() + 1.0
    while s.beat["asr_frames_sent"] < 9 and time.monotonic() < deadline:
        await asyncio.sleep(0.01)
    assert s.beat["asr_frames_sent"] >= 9

    s.voice_since_final = s.ASR_VOICE_MS + 1         # they did speak: a sound alone goes quiet again (test_tasks.py)
    s.woke_at = time.monotonic() - s.ASR_WAKE_GRACE_S - 0.1
    await s.tick()

    assert not s.asleep
    assert any(e["type"] == "line" and e["text"] == "刚才没听清，你再说一遍？" for e in events)


async def test_a_voice_wake_resets_stale_asr_watchdog_counters_before_replaying_audio():
    s, _, _ = make({})

    class RestartableASR:
        error = None

        def __init__(self):
            self.restarts = 0

        async def restart(self):
            self.restarts += 1

        async def close(self):
            pass

    asr = RestartableASR()
    s.asr = asr
    s.asleep = True
    stale = time.monotonic() - 90
    s.asr_at = s.asr_stream_at = s.asr_final_at = stale
    s.voice_since_result = s.voice_since_final = 2500

    await s.wake("voice")
    s.voice_at = time.monotonic()
    s._asr_watch(time.monotonic())
    await asyncio.sleep(0.05)

    assert asr.restarts == 0
    assert s.asr_at > stale and s.asr_stream_at > stale
    assert s.voice_since_result == 0 and s.voice_since_final == 0


async def test_sparse_voice_after_a_long_asr_pause_does_not_keep_reopening_the_recognizer():
    s, _, _ = make({})

    class RestartableASR:
        error = None

        def __init__(self):
            self.restarts = 0

        async def restart(self):
            self.restarts += 1

        async def close(self):
            pass

    asr = RestartableASR()
    s.asr = asr
    now = time.monotonic()
    s.asr_at = s.asr_final_at = s.asr_stream_at = now - 90
    s.voice_at = now - 1
    s.voice_since_result = 0
    s.voice_since_final = 200                         # one brief VAD blip is not a stuck recognizer

    s._asr_watch(now)
    await asyncio.sleep(0.05)
    assert asr.restarts == 0

    s.voice_since_final = s.ASR_VOICE_MS + 1
    s._asr_watch(now)
    await asyncio.sleep(0.05)
    assert asr.restarts == 1
    assert s.asr_stream_at >= now and s.asr_at >= now
    assert s.voice_since_result == 0 and s.voice_since_final == 0

    s._asr_watch(now + 1)
    await asyncio.sleep(0.05)
    assert asr.restarts == 1


async def test_an_empty_model_reply_says_it_failed_instead_of_falling_back_to_a_vague_hmm():
    s, events, _ = make({})
    s.speak_language = "zh"
    s.llm.out = ()
    class CaptureRecorder:
        def __init__(self):
            self.events = []

        def write(self, event, **data):
            self.events.append({"event": event, **data})

        def close(self):
            pass
    s.rec = CaptureRecorder()

    await s.respond("spoke")

    assert [e["text"] for e in events if e["type"] == "line"] == ["抱歉，刚才没答出来。我在听，你再说一次？"]
    assert [e["attempt"] for e in s.rec.events if e.get("event") == "no_reply"] == [1, 2]


async def test_an_empty_uncertain_turn_reply_still_tells_the_user_the_responder_failed():
    s, events, _ = make({})
    s.speak_language = "zh"
    s.llm.out = ()

    await s.respond("trailed")

    assert [e["text"] for e in events if e["type"] == "line"] == [
        "抱歉，刚才没答出来。我在听，你再说一次？"
    ]


async def test_an_empty_task_report_does_not_mark_the_task_update_as_heard():
    from jev_interaction import tasks as T

    s, events, _ = make({})
    s.speak_language = "zh"
    s.llm.out = ()
    task = T.Task(1, "agent", "confirm a change", 0.0, status=T.WAITING, news=True)
    s.tasks.append(task)

    await s.respond("task_back")

    assert [e["text"] for e in events if e["type"] == "line"] == [
        "任务消息还在，但我刚才没能说清。你问我，我再试一次。"
    ]
    assert task.news


async def test_user_voice_after_reply_playback_does_not_use_the_preplay_cancel_path():
    from jev_interaction.utterance import Utterance

    line_sent = asyncio.Event()
    vad_states = []

    async def notify(event):
        if event["type"] == "line":
            line_sent.set()

    s, _, _ = scripted_session(send=notify)
    started = asyncio.Event()

    class StreamingResponder:
        async def lines(self, messages, max_tokens=160):
            started.set()
            yield "The reply has started."
            await asyncio.Future()

    class PlaybackAwareVAD:
        def voiced_ms(self, pcm, playing):
            vad_states.append(playing)
            return 80

    s.vad = PlaybackAwareVAD()
    s.llm = StreamingResponder()
    s.utt = Utterance(1, time.monotonic(), [(0.0, "Please answer this.")])
    response = s._spawn(s.respond("spoke"))
    await asyncio.wait_for(started.wait(), timeout=1.0)
    await asyncio.wait_for(line_sent.wait(), timeout=1.0)
    await s.on_client({"type": "playback", "state": "playing"})

    s.vad.voice = True
    await s.on_audio(b"\x00" * 6400)
    await s.on_segment(Segment("I'm adding one more thought."))

    assert not response.cancelled()
    assert s.response_state is not None and s.response_state["played"]
    assert s.utt is not None and s.utt.text == "I'm adding one more thought."
    assert vad_states == [True]


async def test_a_late_playback_start_from_an_old_reply_does_not_extend_the_called_reply_guard():
    s, _, _ = make({})
    s.gen = 2
    s.called_response = {
        "gen": 2,
        "started_at": None,
        "preplay_until": time.monotonic() + s.CALLED_PREPLAY_S,
    }

    await s.on_client({"type": "playback", "state": "playing", "gen": 1})

    assert s.called_response["started_at"] is None
    assert not s.speaking


async def test_a_detector_that_measures_voice_is_asked_how_much_and_told_when_the_line_plays():
    s, events, _ = make({})

    class Measured:
        asked = []

        def voiced_ms(self, pcm, playing=False):
            self.asked.append(playing)
            return 80                                                    # 80 ms of voice in every 200 ms frame

    s.vad = Measured()
    s.speaking = True
    for _ in range(4):
        await s.on_audio(b"\x00" * 6400)
    assert s.vad.asked == [True] * 4
    assert s.utt.speech_ms == 320 and s.utt.over_ms == 320               # the voice in the frames, not the frames


def test_the_energy_detector_raises_its_bar_while_the_line_plays():
    import numpy as np

    from jev_interaction.adapters import EnergyVAD
    tone = (np.sin(np.arange(3200) * 0.2) * 0.03 * 32767).astype(np.int16).tobytes()   # a faint sound: an echo off a speaker
    assert EnergyVAD().voiced_ms(tone) == 200 and EnergyVAD().voiced_ms(tone, playing=True) == 0


async def test_a_sound_before_the_line_does_not_count_as_voice_over_it():
    s, events, _ = make({})
    s.vad.voice = True
    for _ in range(3):
        await s.on_audio(b"\x00" * 6400)                                # a cough while nobody is speaking
    s.speaking = True                                                    # the agent's line starts
    await s.on_audio(b"\x00" * 6400)
    assert s.utt.over_ms == 200                                          # 200 ms over the line, not 800


async def test_a_wordless_sound_is_over_after_a_quiet_stretch():
    s, _, _ = make({})
    s.vad.voice = True
    await s.on_audio(b"\x00" * 6400)
    s.vad.voice = False
    for _ in range(8):
        await s.on_audio(b"\x00" * 6400)
    assert s.utt is None


async def test_words_over_a_line_that_goes_on_are_in_the_record_at_once():
    s, events, _ = make({"floor": {"carry_on": 0.9, "yield": 0.1, "finish_first": 0.0, "jump_in": 0.0}})
    s.speaking = True
    s.ledger.agent("So there I was, forty seconds of dead air")
    s.vad.voice = True
    for _ in range(2):
        await s.on_audio(b"\x00" * 6400)
    await s.on_segment(Segment("no way"))
    await asyncio.sleep(0.05)
    assert not any(e["type"] in ("hold", "unhold", "stop") for e in events)
    assert s.utt is None and s.ledger.turns[-1].over                     # in the record at once; the story goes on
    assert s.ledger.messages()[-1] == {"role": "user", "content": "(over you: no way)"}
    assert "who went on): no way" in s.ledger.recent_text("Mara", 8, 300)
    s.ledger.user("so what happened", "[event]")
    assert s.ledger.messages()[-1]["content"] == "(over you: no way)\n[event]\nso what happened"
    s.ledger.turns.pop()
    await s.on_audio(b"\x00" * 6400)                                    # a laugh a little later: a new sound, from nothing
    assert s.utt is not None and s.utt.over_ms == 200


async def test_a_caller_waits_in_line_until_a_call_ends_and_is_told_where_they_stand(monkeypatch):
    from jev_interaction.server import app as server

    class Sock:
        def __init__(self):
            self.sent, self.inbox = [], asyncio.Queue()

        async def send_text(self, text):
            self.sent.append(json.loads(text))

        async def receive(self):
            return await self.inbox.get()

    monkeypatch.setattr(server, "MAX_CALLS", 1)
    monkeypatch.setattr(server, "MAX_CALL_S", 300.0)
    monkeypatch.setattr(server, "ACTIVE", {"calls": 1})
    monkeypatch.setattr(server, "STARTS", [time.monotonic() - 240])          # the call in progress has a minute left
    first, second, gone = object(), object(), object()
    monkeypatch.setattr(server, "WAITING", [first, second, gone])
    a, b, c = Sock(), Sock(), Sock()
    waits = [asyncio.create_task(server.wait_in_line(s, tk)) for s, tk in ((a, first), (b, second), (c, gone))]
    await asyncio.sleep(0.05)
    assert a.sent == [{"type": "queue", "ahead": 0, "wait_s": a.sent[0]["wait_s"]}] and 55 <= a.sent[0]["wait_s"] <= 60
    assert b.sent == [{"type": "queue", "ahead": 1, "wait_s": None}]         # further back than the calls in progress: no promise
    await c.inbox.put({"type": "websocket.disconnect"})                      # the third hangs up while waiting
    assert await waits[2] is False
    await a.inbox.put({"type": "websocket.receive", "bytes": b"\0" * 6400})  # audio sent while in line is ignored
    await asyncio.sleep(0.05)
    assert not waits[0].done()
    server.ACTIVE["calls"] = 0                                               # the call ends: the first in line gets it
    assert await asyncio.wait_for(waits[0], 3) is True and a.sent[-1] == {"type": "ready"}
    server.WAITING.remove(first)
    server.WAITING.remove(gone)
    server.ACTIVE["calls"] = 1
    await asyncio.sleep(1.2)
    assert not waits[1].done() and b.sent[-1]["ahead"] == 0                  # the second moved up and was told
    waits[1].cancel()
    await asyncio.gather(waits[1], return_exceptions=True)


async def test_a_test_session_stops_its_asr_queue_waiter_before_loop_shutdown():
    from jev_interaction.testing import close_scripted_sessions

    s, _, _ = make({})
    await s.on_audio(b"\x00" * 6400)
    feeder = s._asr_task
    assert feeder is not None
    await asyncio.sleep(0)
    await asyncio.wait_for(close_scripted_sessions(), timeout=4)
    await asyncio.wait_for(feeder, timeout=1)
    assert feeder.done()


def test_a_line_of_tags_alone_has_no_voice():
    from jev_interaction import speaking
    assert not speaking.has_voice("[laughs]") and not speaking.has_voice("[quiet breath] …") and not speaking.has_voice("")
    assert speaking.has_voice("[laughs] ha") and speaking.has_voice("Mm.") and speaking.has_voice("[soft] 嗯")


@pytest.mark.asyncio
async def test_a_listening_sound_is_measured_in_characters_where_words_have_no_spaces():
    s, events, _ = scripted_session()
    s._open_utterance()
    s.utt.segments.append((0.0, "我小时候住在海边，"))
    s.llm.out = ["那时候大概十一二岁吧，我也记不清了。"]      # one "word" to str.split, a whole sentence to the ear
    await s.listen_in()
    assert not any(e["type"] == "listen" for e in events)
    s.llm.out = ["嗯？"]
    s.listen_last = 0
    await s.listen_in()
    await s.listen_in()                                # right behind the first: not voiced, they would run together
    assert [e["text"] for e in events if e["type"] == "listen"] == ["嗯？"]


@pytest.mark.asyncio
async def test_heard_keeps_the_lines_that_played_and_names_its_reply():
    s, _, _ = scripted_session()
    s.llm.out = ["I was eight.", "My dad took me to the pier.", "A wave took my shorts."]
    await s.respond("commit")
    story, gen = s.ledger.last_agent(), s.gen
    await s._stop_line()
    s.llm.out = ["Eight."]
    await s.respond("commit")                         # the next reply is already in the record when `heard` arrives
    await s.on_client({"type": "heard", "gen": gen, "text": "I was eight.\nMy dad took"})
    assert (story.text, story.cut) == ("I was eight.\nMy dad took", True)
    assert s.ledger.last_agent().text == "Eight." and not s.ledger.last_agent().cut
    await s.on_client({"type": "heard", "gen": s.gen, "text": ""})      # none of it was played
    assert (s.ledger.last_agent().text, s.ledger.last_agent().cut) == ("", True)


@pytest.mark.asyncio
async def test_sure_the_line_should_stop_but_split_on_how_it_stops():
    async def floor(probs):
        s, events, _ = scripted_session({"floor": probs})
        s.pace = "eager"                                # offers overrule; the line stops at p(yield) >= 0.6
        s.speaking = True
        s.ledger.agent("And another thing about that wave")
        await s.on_segment(Segment("Let me finish!"))
        await asyncio.sleep(0.05)
        return [e["action"] for e in events if e["type"] == "decision" and e["what"] == "floor"]
    assert await floor({"carry_on": 0.09, "yield": 0.43, "overrule": 0.48}) == ["overrule"]     # was: carried on
    assert await floor({"carry_on": 0.07, "yield": 0.49, "overrule": 0.44}) == ["yield"]
    assert await floor({"carry_on": 0.55, "yield": 0.25, "overrule": 0.20}) == ["carry_on"]     # going on is likelier
    assert await floor({"carry_on": 0.30, "finish_first": 0.25, "yield": 0.25, "overrule": 0.20}) == ["carry_on"]


@pytest.mark.asyncio
async def test_a_reply_that_fails_or_says_nothing_is_asked_for_once_more():
    class Flaky:
        def __init__(self, outs):
            self.outs, self.calls = list(outs), 0

        async def lines(self, messages, max_tokens=160):
            self.calls += 1
            out = self.outs.pop(0)
            if isinstance(out, Exception):
                raise out
            for x in out:
                yield x

    s, events, _ = scripted_session()
    s.llm = Flaky([RuntimeError("503"), ["Still here."]])
    await s.respond("commit")
    assert s.llm.calls == 2 and [e["text"] for e in events if e["type"] == "line"] == ["Still here."]
    s.llm = Flaky([["[sighs]"], []])                       # nothing a voice can say, then nothing at all
    await s.respond("commit")
    assert s.llm.calls == 2 and not s.generating and not s.speaking
    assert [e["what"] for e in events if e["type"] == "error"] == ["responder"]
    s.llm = Flaky([["Hi."]])
    await s.respond("commit")
    assert s.llm.calls == 1                                 # a reply that came is not asked for again


@pytest.mark.asyncio
async def test_jev_picks_the_moment_and_the_responder_the_words_of_what_is_put_in():
    import time

    from jev_interaction.decisions.listen import LISTEN
    from jev_interaction.utterance import Utterance
    s, events, _ = scripted_session(policies={"listen": ThresholdPolicy(default=0.5)}, listen_gap_jitter=0)
    said = lambda: [(e["kind"], e["text"]) for e in events if e["type"] == "listen"]  # noqa: E731
    due = {"listen": {"probabilities": {"due": 0.9, "quiet": 0.1}}}
    fits = {"listen": {"probabilities": {"fits": 0.9, "quiet": 0.1}}}
    s.utt = Utterance(1, time.monotonic(), [(0.0, "two cartons of milk,")])
    s.llm.out = ["Two cartons of milk."]
    await LISTEN.apply(s, due, {})
    await asyncio.sleep(0.05)
    assert said() == [("due", "Two cartons of milk.")]
    asked = s.llm.seen[-1][-1]["content"]                  # the event says which moment it is; none of their words quoted
    assert asked.endswith("two cartons of milk,") and "waiting to hear from you" in asked and '"two cartons' not in asked
    assert f'and {s.p.short} put in: "Two cartons of milk."' in LISTEN.state(s, {})    # Jev reads what was put in
    assert s.ledger.open is s.utt                          # one record: the turn in progress is part of the call

    s.listen_last = time.monotonic() - 1.5                 # asked again about the same words as the quiet grows: it came
    await LISTEN.apply(s, due, {})                         # up once, however sure Jev is the second time
    await asyncio.sleep(0.05)
    assert len(said()) == 1

    s.utt.segments.append((0.0, "a dozen eggs,"))          # the next piece, well inside the gap optional sounds keep
    s.listen_last = time.monotonic() - 1.5
    s.llm.out = ["A dozen eggs."]
    assert LISTEN.ready(s, {})
    await LISTEN.apply(s, due, {})
    await asyncio.sleep(0.05)
    assert said()[-1] == ("due", "A dozen eggs.")
    assert s.llm.seen[-1][-1]["content"].endswith("a dozen eggs,")   # the words since, not the list so far

    s.utt.segments.append((0.0, "and, um,"))
    s.listen_last = time.monotonic() - 1.5
    s.llm.out = ["Mm."]
    await LISTEN.apply(s, fits, {})                        # a sound that could be left out still waits its three seconds
    await asyncio.sleep(0.05)
    assert len(said()) == 2
    s.listen_last = time.monotonic() - 3.5
    await LISTEN.apply(s, fits, {})
    await asyncio.sleep(0.05)
    assert said()[-1] == ("fits", "Mm.")                   # and a bare "mm" is in the record like anything else put in
    s.utt.segments.append((0.0, "that's all."))
    s.listen_last = time.monotonic() - 3.5
    s.llm.out = [""]
    await LISTEN.apply(s, fits, {})                        # the responder may write nothing: then nothing is put in
    await asyncio.sleep(0.05)
    assert len(said()) == 3
    s.llm.out = ["Got it."]
    await s.respond("spoke")                               # the turn's record has what was put in, where it came
    name = s.p.short
    assert s.ledger.turns[-2].text == (f"two cartons of milk, [{name}: Two cartons of milk.] a dozen eggs, "
                                       f"[{name}: A dozen eggs.] and, um, [{name}: Mm.] that's all.")
    said_by = [(m["role"], m["content"].split("\n")[-1]) for m in s.llm.seen[-1][-7:]]   # the agent's words are its own turns
    assert said_by == [("user", "two cartons of milk,"), ("assistant", "Two cartons of milk."), ("user", "a dozen eggs,"),
                       ("assistant", "A dozen eggs."), ("user", "and, um,"), ("assistant", "Mm."), ("user", "that's all.")]


@pytest.mark.asyncio
async def test_a_silence_after_unfinished_words_stays_the_users_until_jev_is_sure_or_it_has_gone_on_long():
    import time

    from jev_interaction.decisions.turn import TURN as TURN_DECISION
    from jev_interaction.utterance import Utterance
    s, _, judge = scripted_session({"done": {"finished": 0.2, "continuing": 0.8}},
                                   policies={"end_of_turn": ThresholdPolicy(default=0.5)})
    s.utt = Utterance(1, time.monotonic(), [(0.0, "and it pushed my cup off too.")])
    s.judged = {"finished": 0.2, "drawn": True}
    asked = len(s.llm.seen)
    s.cfg.turn_reask_ms = (1000, 1500, 2000)
    s.silence_ms = s.cfg.pace("normal").max_wait_ms + 800          # one short grace remains: the turn is not taken yet
    assert not await TURN_DECISION.on_tick(s, time.monotonic())
    assert len(s.llm.seen) == asked and s.utt is not None
    s.silence_ms = s.cfg.turn_reask_ms[-1]                         # one last turn question before the hard ceiling
    await TURN_DECISION.on_tick(s, time.monotonic())               # question with it
    await asyncio.sleep(0.05)
    assert "listen" in judge.asked[-1][0] and "quiet for 2.0 s" in judge.asked[-1][1]["call"]
    s.silence_ms = s.cfg.pace("normal").max_wait_ms + s.cfg.turn_last_ms
    assert await TURN_DECISION.on_tick(s, time.monotonic())        # a long silence: she speaks, and her line is told why
    assert "silent for" in s.llm.seen[-1][-1]["content"] and s.utt is None


@pytest.mark.asyncio
async def test_a_low_confidence_pause_uses_the_three_second_turn_grace(monkeypatch):
    from jev_interaction.decisions.turn import TURN as TURN_DECISION
    from jev_interaction.utterance import Utterance

    monkeypatch.setenv("JEV_TURN_CAP_MS", "10000")
    s, events, _ = scripted_session()
    s.utt = Utterance(1, time.monotonic(), [(0.0, "I think it still needs another check.")])
    s.judged = {"finished": 0.2, "go": False, "drawn": True}
    assert s.cfg.turn_last_ms == 3000
    cap = s.params().max_wait_ms + s.cfg.turn_last_ms

    s.silence_ms = cap - 1
    assert not await TURN_DECISION.on_tick(s, time.monotonic())
    s.silence_ms = cap
    assert await TURN_DECISION.on_tick(s, time.monotonic())

    assert s.utt is None
    assert any(e["type"] == "line" for e in events)


@pytest.mark.asyncio
async def test_someone_else_is_put_on_the_line_when_the_user_asks_for_them():
    lyra = Profile(name="Lyra Vex", task="a companion", prompt="You are Lyra.", manner="Chatty listener.")
    vera = Profile(name="Vera", task="a speaking coach", prompt="You are Vera.", manner="Few words.",
                   policies={"quiet": ArgmaxPolicy()}, extra={"display": {"accent": "#e5e7eb"}})
    answers = {**TURN, "who": {"stay": 0.1, "vera": 0.9}}
    s, events, judge = scripted_session(answers, profile=lyra, policies={"end_of_turn": ThresholdPolicy(default=0.5)})
    s.cast = {"lyra": lyra, "vera": vera}
    await s.respond("pickup")
    s.speaking = False                                               # her greeting has played
    s.llm.out = ["Sure, one second."]
    s._open_utterance()
    s.utt.segments.append((0.0, "Can you put Vera on? I have a talk tomorrow."))
    from jev_interaction.decisions.turn import TURN as TURN_DECISION
    await TURN_DECISION.ask(s, utt_id=s.utt.id)
    assert "who" in judge.asked[-1][0] and s.judged["who"] == "vera"
    s.silence_ms = 200
    assert await TURN_DECISION.on_tick(s, 0.0)                       # the turn is taken: a word from Lyra, then Vera is on
    assert s.p is vera and "You are Vera." in s.system and isinstance(s.policies["quiet"], ArgmaxPolicy)
    kinds = [(e["type"], e.get("id") or e.get("name")) for e in events if e["type"] in ("line", "persona")]
    assert [k for k, _ in kinds][-3:] == ["line", "persona", "line"]   # her goodbye in her voice, then the other's first line
    persona = next(e for e in events if e["type"] == "persona")
    assert persona["id"] == "vera" and persona["gen"] == s.gen and persona["accent"] == "#e5e7eb"
    leaving, arriving = s.llm.seen[-2], s.llm.seen[-1]
    assert "You are Lyra." in leaving[0]["content"] and "putting Vera on" in leaving[-1]["content"]
    assert "You are Vera." in arriving[0]["content"] and "was talking with Lyra and asked for you" in arriving[-1]["content"]
    assert not any(m["role"] == "assistant" for m in arriving)       # nothing Lyra said is Vera's own turn
    assert "(Lyra: Sure, one second.)" in arriving[-1]["content"] and "Can you put Vera on?" in arriving[-1]["content"]
    assert "Lyra: Sure, one second." in s.ledger.recent_text("Vera", 8, 300)   # and Jev reads who said what
    assert set(s.others()) == {"lyra"}                               # she can be asked back

    s2, _, judge2 = scripted_session({**TURN, "who": {"stay": 0.9, "vera": 0.1}}, profile=lyra)
    assert not s2.others()                                           # no cast: the question is not asked at all
    s2._open_utterance()
    s2.utt.segments.append((0.0, "Vera told me the same thing yesterday."))
    await TURN_DECISION.ask(s2, utt_id=s2.utt.id)
    assert "who" not in judge2.asked[-1][0] and s2.judged["who"] is None


def test_a_player_that_asks_for_byte_ranges_gets_them_and_the_others_get_the_stream():
    from fastapi.testclient import TestClient

    from jev_interaction.server import app as server
    from jev_interaction.testing import FakeSynthesizer

    class Counting(FakeSynthesizer):
        calls = 0

        async def audio(self, text):
            Counting.calls += 1
            yield text.encode("utf-8")[:4]
            yield text.encode("utf-8")[4:]

    server.LINES["abc"] = ("0123456789", Counting())
    c = TestClient(server.app)
    plain = c.get("/tts/abc")
    assert plain.status_code == 200 and plain.content == b"0123456789" and "content-range" not in plain.headers
    assert c.get("/tts/abc", headers={"Range": "bytes=0-"}).status_code == 200          # "all of it": still the stream
    probe = c.get("/tts/abc", headers={"Range": "bytes=0-1"})                           # Safari's first question
    assert probe.status_code == 206 and probe.content == b"01" and probe.headers["content-range"] == "bytes 0-1/10"
    assert probe.headers["accept-ranges"] == "bytes" and probe.headers["content-type"] == "audio/mpeg"
    rest = c.get("/tts/abc", headers={"Range": "bytes=2-"})
    assert rest.status_code == 206 and rest.content == b"23456789" and rest.headers["content-range"] == "bytes 2-9/10"
    assert c.get("/tts/abc", headers={"Range": "bytes=-3"}).content == b"789"
    assert c.get("/tts/abc", headers={"Range": "bytes=50-60"}).status_code == 416
    assert Counting.calls == 3                                                          # the ranges share one synthesis
    assert c.get("/tts/nope").status_code == 404


def test_health_is_the_whole_report():
    from fastapi.testclient import TestClient

    from jev_interaction.server import app as server
    h = TestClient(server.app).get("/api/health").json()
    assert isinstance(h, dict) and {"ready", "missing", "providers", "vad", "voiceprint"} <= set(h)


# ---------------------------------------------------------------- the Bailian question set (Config.judge_provider)
def both_ways(answers: dict) -> dict:
    """A fake judge's answers for questions asked in both option orders (judge/bailian.py): the same either way."""
    return {**answers, **{k + "__r": v for k, v in answers.items()}}


def test_bailian_merges_the_two_orders_and_turns_small_answers_into_the_engines_choices():
    from jev_interaction.judge import bailian as B
    asked = B.both("q", {"type": "choice", "instructions": "?", "criteria": {"a": "A", "b": "B"}})
    assert list(asked["q"]["criteria"]) == ["a", "b"] and list(asked["q__r"]["criteria"]) == ["b", "a"]
    merged = B.merge({"q": {"probabilities": {"a": 0.9, "b": 0.1}}, "q__r": {"probabilities": {"a": 0.5, "b": 0.5}}})
    assert set(merged) == {"q"} and abs(merged["q"]["probabilities"]["a"] - 0.7) < 1e-9 and merged["q"]["choice"] == "a"
    p = lambda **kw: {k: {"probabilities": v} for k, v in kw.items()}                       # noqa: E731
    quiet = B.quiet_probs(p(turn={"theirs": 1.0}, busy={"busy": 0.0}, bye={"goodbye": 0.0}, gone={"unanswered": 0.0},
                            long={"long": 1.0}))
    assert max(quiet, key=quiet.get) == "check"                 # their move, a long quiet: check on them
    quiet = B.quiet_probs(p(turn={"theirs": 0.0}, busy={"busy": 0.0}, bye={"goodbye": 0.0}, gone={"unanswered": 0.0},
                            long={"long": 0.0}))
    assert max(quiet, key=quiet.get) == "go_on"                 # the agent's move: pick the thread up
    listen = B.listen_probs(p(rule={"task": 0.9}, hit={"hit": 0.9}, ask={"asks": 0.0}, listen={"fits": 0.5, "quiet": 0.5}))
    assert listen["due"] > 0.8
    listen = B.listen_probs(p(rule={"task": 0.02}, hit={"hit": 0.95}, ask={"asks": 0.0}, listen={"fits": 0.5, "quiet": 0.5}))
    assert listen["due"] < 0.05                                 # "yes, it came up" alone, with no task set, is not due


async def test_bailian_takes_the_turn_at_its_own_line_not_by_a_draw():
    from jev_interaction import Config
    assert Config(judge_provider="bailian").policies["end_of_turn"].default == 0.725 == Config(judge_provider="bailian").finished_line()
    assert Config().policies["end_of_turn"].default == 0.5
    for p, taken in ((0.55, False), (0.8, True)):              # 0.55: this judge on a sentence cut off mid-thought
        done = {"finished": p, "continuing": 1 - p}
        s, events, judge = scripted_session(both_ways({**TURN, "done": done, "done_again": done,
                                                       "rule": {"task": 0.0, "no_task": 1.0}}), judge_provider="bailian")
        await s.on_segment(Segment("My order number is"))
        await asyncio.sleep(0.05)
        assert s.judged["finished"] == p and s.judged["go"] is taken     # the number as it comes, against 0.725
        s.silence_ms = 200
        await s.tick()
        assert any(e.get("what") == "end_of_turn" and e["go"] for e in events) is taken


async def test_bailian_floor_points_at_the_words_said_over_the_line():
    s, events, judge = make(both_ways({"floor": {"carry_on": 0.2, "yield": 0.1, "finish_first": 0.7}}))
    s.cfg.judge_provider = "bailian"
    s.speaking = True
    s.ledger.agent("So the thing about my morning is")
    await s.on_segment(Segment("Who were you with?"))
    await asyncio.sleep(0.05)
    asked, state = judge.asked[0]
    assert asked == {"floor", "floor__r"} and state["user_words_over_it"] == "Who were you with?"
    assert state["agent_line"] == "So the thing about my morning is" and "Phone call" in state["call"]
    assert any(e.get("what") == "floor" and e["action"] == "finish_first" for e in events)


async def test_a_quiet_is_asked_as_small_facts_about_fields_of_their_own_whatever_the_judge():
    small = {"turn": {"theirs": 0.2, "ours": 0.8}, "busy": {"busy": 0.0, "not_busy": 1.0},
             "bye": {"goodbye": 0.95, "going": 0.05}, "gone": {"unanswered": 0.1, "not_yet": 0.9}}
    s, events, judge = make(both_ways(small))
    s.ledger.user("Okay, bye then")
    s.ledger.agent("Bye, take care.")
    s.spoke_into_quiet = 1
    await s.ask_quiet(30.0)
    asked, state = judge.asked[0]
    assert asked == {"turn", "busy", "bye", "gone", "turn__r", "busy__r", "bye__r", "gone__r"}    # how long: the engine's clock
    assert state["user_last_words"] == "Okay, bye then" and state["agent_last_line"] == "Bye, take care."
    assert any(e.get("what") == "quiet" and e["action"] == "hang_up" for e in events)


async def test_bailian_turn_uses_the_last_words_wording_and_asks_what_was_set_up_earlier():
    s, events, judge = make(both_ways({**TURN, "done_again": TURN["done"], "rule": {"task": 0.0, "no_task": 1.0}}))
    s.cfg.judge_provider = "bailian"                           # turn_question left at "engine": the provider decides
    s.ledger.user("Let me tell you about today")
    s.ledger.agent("Okay.")
    await s.on_segment(Segment("I had an interview"))
    await asyncio.sleep(0.05)
    asked, state = judge.asked[0]
    assert {"done", "done_again", "listen", "rule", "hit", "ask", "rule__r"} <= asked
    assert state["user_latest_words"] == "I had an interview" and state["user_earlier_lines"] == ["Let me tell you about today"]


def test_a_persona_takes_turns_its_own_way_on_top_of_the_pace():
    from jev_interaction import Profile
    from jev_interaction.config import DEFAULT_PACES
    from jev_interaction.profile import TurnTaking
    normal = next(p for p in DEFAULT_PACES if p.name == "normal")
    dom = TurnTaking(yield_shift=0.15, cut_in="always", lead_scale=0.6).apply(normal)
    sub = TurnTaking(yield_shift=-0.15, cut_in="never", lead_scale=1.6).apply(normal)
    assert dom.yield_p > normal.yield_p > sub.yield_p and dom.cut_in and not sub.cut_in
    assert dom.lead_after_s < normal.lead_after_s < sub.lead_after_s and dom.leads == normal.leads
    assert TurnTaking().apply(normal) == normal and TurnTaking(yield_shift=5).apply(normal).yield_p == 0.9
    with pytest.raises(ValueError):
        TurnTaking(cut_in="sometimes")
    s, _, _ = scripted_session(profile=Profile("Rex", turn_taking=TurnTaking(cut_in="always", lead_scale=0.5)))
    assert s.params().cut_in and s.params().lead_after_s == normal.lead_after_s * 0.5     # the session reads it
    for name in ("companion", "support", "vera", "lyra", "puppy_zh"):
        assert isinstance(Profile.load(name).turn_taking, TurnTaking)
    assert Profile.load("vera").turn_taking.cut_in == "always" and Profile.load("support").turn_taking.cut_in == "never"


def test_bailian_asks_each_pace_against_the_plain_one_and_cuts_in_at_its_own_line():
    from jev_interaction import Config
    from jev_interaction.config import DEFAULT_PACES
    from jev_interaction.judge import bailian as B
    paces = {p.name: p.description for p in DEFAULT_PACES}
    q = B.pace_facts(paces, "normal")
    assert set(q) == {f"pace_{n}{r}" for n in ("patient", "narrate", "eager") for r in ("", "__r")}
    narrate = q["pace_narrate"]["criteria"]
    assert "not a question" not in narrate["yes"] and narrate["no"].startswith(paces["normal"])
    assert "a question that a sentence or two answers" in narrate["no"]          # the "not" clause goes with the other option
    assert list(q["pace_eager__r"]["criteria"]) == ["no", "yes"]
    assert Q.pace_probs(B.merge({"pace_eager": {"probabilities": {"yes": 0.9, "no": 0.1}}}), list(paces), "normal")["eager"] > 0.5
    assert Config(judge_provider="bailian").policies["cut_in"].default == 0.2 and Config().policies["cut_in"].default == 0.5


async def test_a_recognizer_restarted_in_place_gets_a_reader_for_its_fresh_stream():
    s, _, _ = make({})

    class RestartableASR:
        error = None
        finished = False

        def __init__(self):
            self.restarts, self.streams = 0, 0

        async def restart(self):
            self.restarts += 1

        async def segments(self):
            self.streams += 1
            if self.streams == 1:
                return                            # the first stream ends its results: the vendor closed it
            await asyncio.Event().wait()
            yield

        async def close(self):
            pass

    asr = RestartableASR()
    s.asr = asr
    s._asr_segments_task = s._spawn(s._segments_loop(asr))
    await asyncio.sleep(0.05)
    assert s._asr_segments_task.done() and s.asr_needs_restart

    s._asr_watch(time.monotonic())
    await asyncio.sleep(0.05)

    assert asr.restarts == 1 and asr.streams == 2
    assert not s._asr_segments_task.done()
    s._asr_segments_task.cancel()


def test_the_first_sentence_of_a_reply_goes_out_before_the_rest_is_written():
    from jev_interaction.adapters.base import first_sentence
    assert first_sentence("还行啊，该推的都在往前推。") is None                 # nothing after it yet: it may not be the end
    assert first_sentence("还行啊，该推的都在往前推。测试") == 13
    assert first_sentence("Sure. I will") == 6 and first_sentence("It is 3.5 percent") is None
    assert first_sentence("真的？！那") == 4 and first_sentence("好。那") is None  # too short to stand alone
    assert first_sentence("/task agent fix it. now") is None                     # an action line is left whole
    assert first_sentence("Fine\nNext one. And") is None                        # the newline split takes it


def test_what_their_words_over_the_line_are_becomes_the_one_thing_this_pace_does():
    from jev_interaction.decisions.floor import Floor
    telling = {"carry_on": "", "yield": "", "aside": "", "jump_in": ""}              # a pace that tells (narrate)
    talking = {"carry_on": "", "yield": "", "finish_first": "", "jump_in": ""}       # an ordinary pace
    pressing = {"carry_on": "", "yield": "", "overrule": "", "jump_in": ""}          # a pace that holds the floor
    act = Floor.fact_action
    assert act({"reaction": 0.58, "question": 0.35}, telling, 0.6) == "carry_on"
    assert act({"stop": 0.9}, telling, 0.6) == "yield" and act({"stop": 0.5, "reaction": 0.4}, talking, 0.6) == "finish_first"
    assert act({"question": 0.73}, telling, 0.6) == "aside" and act({"question": 0.73}, talking, 0.6) == "finish_first"
    assert act({"backtalk": 0.8}, pressing, 0.6) == "overrule" and act({"backtalk": 0.8}, telling, 0.6) == "aside"
    assert act({"question": 0.7}, pressing, 0.6) == "yield"                          # never left hanging


async def test_asked_as_a_fact_a_call_for_attention_over_a_story_is_answered_and_a_reaction_is_not():
    s, events, judge = scripted_session({"floor": {"reaction": 0.2, "question": 0.75, "stop": 0.05}}, floor_facts=True)
    s.pace = "narrate"
    s.speaking, s.vad.voice = True, True
    await s.on_audio(b"\x00" * 6400)
    await s.on_segment(Segment("喂喂喂，你好。"))
    for _ in range(20):
        await asyncio.sleep(0)
    state = [st for names, st in judge.asked if "floor" in names][-1]
    assert isinstance(state, dict) and state["user_words_over_it"] == "喂喂喂，你好。"   # the words, in their own field
    assert any(e.get("what") == "floor" and e.get("action") == "aside" for e in events)


def test_what_is_only_a_sound_and_what_has_words():
    from jev_interaction.judge.questions import only_a_sound
    assert all(only_a_sound(t) for t in ("Mm-hmm.", "嗯。", "Um...", "Haha.", "呃……"))
    assert not any(only_a_sound(t) for t in ("OK。", "嗯，好的。", "Stop.", "", "..."))


async def test_only_a_sound_is_taken_up_when_it_is_their_reply_and_waited_out_when_they_are_starting():
    for sound, go in (({"reply": 0.9, "starting": 0.1}, True), ({"reply": 0.1, "starting": 0.9}, False)):
        s, events, judge = scripted_session({"done": {"finished": 0.65, "continuing": 0.35}, "sound": sound})
        s.vad.voice = True
        await s.on_audio(b"\x00" * 6400)
        await s.on_segment(Segment("嗯。"))
        for _ in range(20):
            await asyncio.sleep(0)
        assert any("sound" in names for names, _ in judge.asked)
        assert s.judged["go"] is go and s.judged["finished"] == (1.0 if go else 0.0)


async def test_the_recognizer_repeating_the_words_being_answered_does_not_cancel_the_reply():
    from jev_interaction.utterance import Utterance

    s, events, _ = make({})
    started, go = asyncio.Event(), asyncio.Event()

    class WaitingResponder:
        async def lines(self, messages, max_tokens=160):
            started.set()
            await go.wait()
            yield "Here I am."

    s.llm = WaitingResponder()
    s.utt = Utterance(1, time.monotonic(), [(0.0, "哎，人呢？")])
    response = s._spawn(s.respond("spoke"))
    await asyncio.wait_for(started.wait(), timeout=1.0)
    await s.on_segment(Segment("哎，人呢？"))                             # the same sentence, closed once more
    await s.on_segment(Segment("人呢", final=False))                      # ... and a piece of it, as words so far
    await asyncio.sleep(0.05)
    assert not response.cancelled() and not any(e["type"] == "stop" for e in events)
    go.set()
    await asyncio.wait_for(response, timeout=1.0)
    assert any(e["type"] == "line" and e["text"] == "Here I am." for e in events)


async def test_words_while_a_reply_is_being_written_go_to_jev_and_only_a_stop_or_their_own_matter_drops_it():
    from jev_interaction.utterance import Utterance

    for fact, dropped in (({"reaction": 0.95, "stop": 0.02}, False), ({"stop": 0.96, "reaction": 0.02}, True)):
        s, events, judge = scripted_session({"floor": fact}, floor_facts=True)
        started = asyncio.Event()

        class WaitingResponder:
            def __init__(self, began):
                self.began = began

            async def lines(self, messages, max_tokens=160):
                self.began.set()
                await asyncio.Future()
                yield "never"

        s.llm = WaitingResponder(started)
        s.utt = Utterance(1, time.monotonic(), [(0.0, "Tell me about the build.")])
        response = s._spawn(s.respond("spoke"))
        await asyncio.wait_for(started.wait(), timeout=1.0)
        await s.on_segment(Segment("嗯。" if not dropped else "等一下，先别说。"))
        await asyncio.sleep(0.05)
        assert any("floor" in names for names, _ in judge.asked)
        assert any(e["type"] == "stop" for e in events) is dropped
        response.cancel()


def test_a_listening_sound_follows_where_the_user_is_in_what_they_say():
    from jev_interaction.judge import questions as Q

    def a(point, asks=0.0):
        return {"listen_point": {"probabilities": point}, "listen_asks": {"probabilities": {"asks": asks, "tells": 1 - asks}}}
    assert Q.listen_sound_p(a({"point": 0.8, "flowing": 0.2}), paused=False) == 0.8
    assert Q.listen_sound_p(a({"searching": 0.9, "flowing": 0.1}), paused=False) == 0.0   # voice still going: no sound
    assert Q.listen_sound_p(a({"searching": 0.9, "flowing": 0.1}), paused=True) == 0.9
    assert Q.listen_sound_p(a({"point": 0.9}, asks=0.9), paused=True) < 0.1                # a question waits for an answer


def test_the_users_clock_is_told_at_pickup_when_asked_for():
    from datetime import datetime, timezone

    from jev_interaction import speaking
    noon = datetime(2026, 11, 10, 17, 5, tzinfo=timezone.utc)
    assert speaking.user_clock("America/Chicago", noon) == "2026-11-10 Tue 11:05 AM"
    assert speaking.user_clock("Asia/Shanghai", noon) == "2026-11-11 Wed 1:05 AM"
    assert speaking.user_clock("", noon) == "" and speaking.user_clock("Not/AZone", noon) == ""
    assert "time: X on the user's clock" in speaking.data_line("normal", "e", "en", clock="X")
    s, _, _ = make({})
    assert "time:" not in s.data_line("pickup")
    s.cfg.user_clock = "local"
    assert "on the user's clock" in s.data_line("pickup") and "time:" not in s.data_line("spoke")


async def test_after_the_safe_word_nothing_is_said_until_they_speak_again():
    from jev_interaction.decisions.quiet import QUIET
    from jev_interaction.utterance import Utterance

    s, events, _ = make({})
    s.utt = Utterance(1, time.monotonic(), [])
    await s.on_segment(Segment("red", final=False))                   # heard in the words so far
    await asyncio.sleep(0.05)
    assert s.safe_hold and any(e["type"] == "stop" for e in events)
    stops = sum(e["type"] == "stop" for e in events)
    await s.on_segment(Segment("red"))                                # the same one, closed: not a second
    await s.on_segment(Segment("please just"))                        # the rest of what they were saying: not a turn
    assert sum(e["type"] == "stop" for e in events) == stops and s.utt is None
    assert QUIET.allowed(s, {"quiet_s": 60.0}) == ["wait"]
    s.safe_at -= 10
    await s.on_segment(Segment("Okay, I am fine now."))
    assert not s.safe_hold


async def test_words_over_the_end_of_a_line_are_answered_when_it_ends():
    s, events, _ = make({})
    over = s.ledger.said_over("Yes, at nine.")
    s.last_over = (over, time.monotonic())
    s._answer_tail_words()
    await asyncio.sleep(0.05)
    assert over not in s.ledger.turns
    assert any(t.role == "user" and "Yes, at nine." in t.text and not t.over for t in s.ledger.turns)
    late = s.ledger.said_over("Mm.")
    s.last_over = (late, time.monotonic() - 10)                       # long before the line ended: only talk over it
    s._answer_tail_words()
    assert late in s.ledger.turns


def test_a_line_that_took_the_floor_back_is_not_taken_back_again():
    from jev_interaction.decisions.floor import FLOOR

    s, _, _ = make({})
    s.pace = "eager"
    ctx = {}
    FLOOR.questions(s, ctx)
    offered = str(FLOOR.questions(s, {}))
    s.moved_gen = s.gen
    held = str(FLOOR.questions(s, {}))
    assert "overrule" in offered and "overrule" not in held and "jump_in" not in held



async def test_an_openai_compatible_judge_that_fails_raises_and_a_choice_left_out_is_the_rest():
    import pytest

    from jev_interaction.adapters import openai_judge as J
    from jev_interaction.judge.client import JudgeError
    asked = {"done": {"choices": ["finished", "continuing"]}}
    assert J._parse('{"done": {"finished": 0.3}}', asked)["done"]["probabilities"] == {"finished": 0.3, "continuing": 0.7}
    assert J._parse("sorry", asked) is None
    judge = J.OpenAICompatJudge(base_url="http://127.0.0.1:9", model="m", timeout=0.2)
    with pytest.raises(JudgeError):               # nothing usable is no answer, never an even split read as one
        await judge.ask({"done": {"instructions": "", "criteria": {"finished": "", "continuing": ""}}}, "state")
    await judge.aclose()
    assert J._clip("a" * 7000 + "LAST").endswith("LAST")
