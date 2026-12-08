import numpy as np
import pytest

from jev_interaction.adapters import best_vad
from jev_interaction.adapters.energy_vad import EnergyVAD
from jev_interaction.echo import (
    REFERENCE_FRAME_BYTES,
    CorrelatedEchoFilter,
    PlaybackReference,
    cancel_echo,
    resample_pcm16,
)
from jev_interaction.local import Speaker, _louder


def _speech_like(rate, seconds, segments):
    audio = np.zeros(rate * seconds, dtype=np.float32)
    for start, duration, pitch, formant_a, formant_b, gain in segments:
        offset, count = round(start * rate), round(duration * rate)
        t = np.arange(count) / rate
        envelope = np.sin(np.pi * np.arange(count) / count) ** 0.7
        audio[offset:offset + count] = gain * envelope * (
            np.sin(2 * np.pi * pitch * t)
            + 0.5 * np.sin(4 * np.pi * pitch * t)
            + 0.2 * np.sin(2 * np.pi * formant_a * t)
            + 0.15 * np.sin(2 * np.pi * formant_b * t)
        )
    return audio


def test_the_playback_reference_tracks_rendered_audio_and_fills_speaker_underruns_with_silence():
    reference = PlaybackReference()
    rendered = np.arange(480, dtype=np.int16).tobytes()  # 20 ms at 24 kHz
    speaker = Speaker(reference)
    stream = speaker.stream()

    next(stream)
    speaker.feed(rendered)
    assert stream.send(1440) == rendered + b"\x00" * (4 * 240 * 2)
    frames, generation = reference.take(6)

    assert len(frames) == 6 * REFERENCE_FRAME_BYTES
    assert generation == reference.generation
    assert frames[:REFERENCE_FRAME_BYTES] == resample_pcm16(rendered[:240 * 2], 24000, 16000)
    assert frames[REFERENCE_FRAME_BYTES:2 * REFERENCE_FRAME_BYTES] == resample_pcm16(
        rendered[240 * 2:], 24000, 16000)
    assert frames[2 * REFERENCE_FRAME_BYTES:] == b"\x00" * (4 * REFERENCE_FRAME_BYTES)


def test_a_users_voice_without_speaker_playback_passes_through_the_echo_prefilter_unchanged():
    filter_ = CorrelatedEchoFilter()
    voice = np.round(_speech_like(16000, 1, [(0.1, 0.7, 190, 800, 1500, 0.12)]) * 32767).astype(np.int16)
    for offset in range(0, len(voice), 3200):
        near = voice[offset:offset + 3200].tobytes()
        assert filter_.process(near, b"\x00" * len(near)) == near


def test_the_local_aec_suppresses_a_loud_tts_echo_without_erasing_a_user_who_talks_over_it():
    pytest.importorskip("pywebrtc_audio")
    from jev_interaction.echo import make_echo_processor

    rate, seconds = 16000, 10
    speaker = _speech_like(rate, seconds, [
        (0.0, 0.45, 145, 650, 1200, 0.16), (0.5, 0.4, 165, 750, 1400, 0.16),
        (1.0, 0.5, 155, 600, 1100, 0.16), (1.6, 0.55, 175, 850, 1650, 0.16),
        (2.3, 0.42, 150, 700, 1300, 0.16), (3.0, 0.5, 170, 750, 1500, 0.16),
        (4.0, 0.45, 145, 650, 1200, 0.16), (4.6, 0.4, 165, 750, 1400, 0.16),
        (5.1, 0.5, 155, 600, 1100, 0.16), (5.7, 0.55, 175, 850, 1650, 0.16),
        (6.4, 0.42, 150, 700, 1300, 0.16), (7.0, 0.5, 170, 750, 1500, 0.16),
        (8.0, 0.45, 145, 650, 1200, 0.16), (8.6, 0.4, 165, 750, 1400, 0.16),
    ])
    user = _speech_like(rate, seconds, [
        (4.0, 0.45, 190, 800, 1500, 0.12), (4.6, 0.4, 210, 900, 1700, 0.12),
        (5.1, 0.5, 185, 700, 1250, 0.12), (5.7, 0.55, 220, 950, 1800, 0.12),
        (6.4, 0.42, 195, 780, 1400, 0.12), (7.0, 0.5, 215, 900, 1700, 0.12),
    ])
    echo = np.zeros_like(speaker)
    echo[960:] = 0.68 * speaker[:-960]       # 60 ms device/room delay
    echo[1520:] += 0.18 * speaker[:-1520]    # a weaker reflected path
    processor = make_echo_processor()
    correlated_echo = CorrelatedEchoFilter()
    cleaned = []
    echo_vad, double_talk_vad = best_vad(), EnergyVAD()
    echo_voice_ms, user_voice_ms = [], []
    for offset in range(0, len(echo), 3200):  # 200 ms: the local capture frame sent to the call server
        near = np.round((echo[offset:offset + 3200] + user[offset:offset + 3200]) * 32767).astype(np.int16)
        far = np.round(speaker[offset:offset + 3200] * 32767).astype(np.int16)
        near_pcm, far_pcm = near.tobytes(), far.tobytes()
        prefiltered = correlated_echo.process(near_pcm, far_pcm)
        result = cancel_echo(processor, prefiltered, far_pcm)
        cleaned.append(np.frombuffer(result, dtype=np.int16))
        fed = _louder(result, 3000.0, 8.0)  # the same gain stage used before ASR and VAD
        seconds = offset / rate
        if 0.0 <= seconds < 4.0:
            echo_voice_ms.append(echo_vad.voiced_ms(fed, playing=True))
        if 5.0 <= seconds < 7.5:
            user_voice_ms.append(double_talk_vad.voiced_ms(fed, playing=True))
    cleaned = np.concatenate(cleaned).astype(np.float32) / 32768
    times = np.arange(len(echo)) / rate
    echo_only = (times >= 0.0) & (times < 4.0)
    user_active = (user != 0) & (times >= 5.0) & (times < 7.5)
    rms = lambda signal: float(np.sqrt(np.mean(signal ** 2)))  # noqa: E731

    assert rms(cleaned[echo_only]) < rms(echo[echo_only]) * 0.15
    assert rms(cleaned[user_active]) > rms(user[user_active]) * 0.55
    assert not isinstance(echo_vad, EnergyVAD) or max(echo_voice_ms) < 60
    assert max(user_voice_ms) >= 60
