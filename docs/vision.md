# Call Vision & Idle Character Actions

Optional opt-in camera vision for full-duplex voice calls. Voice-only calls remain untouched when `VISION_MODEL` is not configured or while the caller's camera is off.

## Data Flow

1. **Opt-in browser camera & client-side rolling buffer (`server/web/camera.js`)**:
   - Shown only when the server reports `camera_available: true`. Declining or closing the camera never affects microphone audio.
   - Buffers ~5 FPS (<= 640 px, <= 96 KB JPEG, <= 8 s / 42 frames) locally in browser RAM with an 80x45 grayscale change pre-filter.
   - **Zero still-frame uploads**: while the scene is still, only lightweight `{"type": "camera", "state": "live", "revision": N}` heartbeats (~50 bytes) travel over `/ws`, keeping the 200 ms PCM audio stream free of video bandwidth contention.
   - Uploads batched `camera_frames` only when local motion settles (<= 6 frames for an active glimpse) or when the server sends an on-demand `camera_pull` (`focus` <= 9 frames, `detail` <= 3 frames, `presence` 1 frame).
2. **Server-side RAM frame buffer fallback (`vision/buffer.py`)**:
   - Non-browser clients can still stream individual `camera_frame` JPEGs directly; `FrameBuffer` applies the same ~5 FPS / 8 s / 42-frame RAM cap, 80x45 grayscale pre-filter, `revision` tracking, and immediate wipe on camera off, >1.5 s stall, or hangup.
3. **Stateless vision observer (`adapters/vision.py`)**:
   - Validates frame count (1..9), strictly decreasing `age_ms` within `[0, 8500)`, rotation (`0/90/180/270`), byte/pixel limits, and mutual exclusion of `question` vs `focus_context`.
   - Applies exposure-compensated 160x90 local frame-difference filtering (plus optional MediaPipe Pose Lite upper-body landmarks when `VISION_POSE_MODEL` is set) before querying the VLM on routine glimpses.
   - Supports CPU-only `presence_only` checks (`present` / `unknown`) without calling the VLM.
   - Calls any OpenAI-compatible multimodal endpoint (`VISION_BASE_URL` / `VISION_API_KEY` / `VISION_MODEL`, falling back to `LLM_BASE_URL` / `LLM_API_KEY`) with reasoning disabled where supported and structured JSON output (`{observation, significant, needs_detail}`).
4. **60 s text timeline & Jev decisions (`vision/timeline.py`, `vision/attention.py`, `decisions/vision.py`)**:
   - Retains at most 60 s and 12 text-only observations per camera epoch (never stores images, wiped on camera off/stall/hangup).
   - **Spoken turns (`decisions/turn.py`)**: Jev classifies `vision` (`inspect` / `relate` / `talk`) and optional `evidence` (`enough` / `focus` / `skip`). Fresh observations (<4 s, same epoch, unchanged scene `revision`) are reused without a new VLM call; otherwise up to 9 frames are pulled/sampled for a focused look (with an English/Chinese `explicit_look` short-phrase fallback and graceful `unclear` fallback on timeout/error).
   - **Proactive glimpses (`decisions/vision.py`, `session.py`)**: Motion-triggered glimpses (<= 6 frames, 8 s cooldown) are judged by Jev (`attention` + `visual-strategy`, plus optional `focus` when `needs_detail` is true) into `ignore`, `hold`, `blend`, or `speak`, or a single bounded 3-frame closer look (20 s cooldown, no third pass). Proactive speech waits for a natural gap and consults `visual-floor` so it never interrupts the caller.
   - **Camera-opened greeting & quiet presence (`decisions/quiet.py`)**: Opening the camera offers a warm acknowledgment (`camera-invitation`). Quiet check-ins run a single-frame `presence_only` check so a visible caller is never mistaken for an unanswered hang-up.
5. **Ephemeral responder context**: When the camera is live, `prompts/vision/camera.md` is appended to the outbound system prompt and the single-turn JSON camera record is injected into the outbound user message only — never persisted into `Ledger.turns` or call history.

## Offline Replay (`jev-interaction replay`)

Every proactive visual judgement is recorded in `runs/call-*.jsonl` under `purpose="vision"` (text-only state, questions, and probabilities — zero image bytes). After a recorded video call, you can re-evaluate prompt wording or judge stability offline:

```bash
jev-interaction replay runs/call-*.jsonl --purpose vision
jev-interaction replay runs/call-*.jsonl --purpose turn --edit candidate_questions.py
```

## Idle Character Actions (`vision/actions.py`)

Opt-in via `Config(vision_idle_actions=True)` or `vision_idle_actions: true` in a profile YAML (disabled by default so support, tutor, interviewer, and coding-agent profiles stay neutral). During natural video-call lulls (>= `check_min_quiet_s`, normal pace, no active speech, safe-hold, quiet mode, or fresh visual event), Jev may select `idle=whistle` or `idle=space`:
- `whistle` synthesizes a 710 ms breathy whistle locally as PCM16 WAV and plays it over the `listen` channel (`/tts/{id}`) with zero external TTS requests.
- Client playback receipts (`action_playback`: `playing` / `interrupted` / `completed`) are matched by internal receipt ID. Speaking over an active action immediately emits `stop_action` and marks `user_started_during: true`.
- Finished actions remain visible to Jev (`action-turn`) and the responder (`after-whistle` / `action-live`) for at most 15 s and are consumed once used.

## Environment Settings

- `VISION_MODEL`: Enables call vision when set (e.g. `grok-4.3`).
- `VISION_BASE_URL` / `VISION_API_KEY`: Vision endpoint and key (fall back to `LLM_BASE_URL` / `LLM_API_KEY`).
- `VISION_TIMEOUT_S`: VLM request timeout in seconds (default `3.2`).
- `VISION_POSE_MODEL`: Optional path to a MediaPipe Pose Lite `.task` model for CPU pose presence/motion checks.
- `JEV_VISION`: Optional adapter override (`openai-compatible` by default; `off` disables vision).
- `JEV_CALL_VISION_TOKEN`: Enables the stateless Bearer-authenticated `POST /api/call/vision` route when non-empty.

## Acceptance Checklist

Before deploying or marking a release ready, verify these 6 live-call scenarios (all 6 are covered by automated fake-driven tests in `tests/test_vision_session.py`, `tests/test_vision_replay.py`, and `tests/camera.test.cjs`):

1. **Camera-off / declined call**: Start a call without enabling camera (or decline browser camera permission). Confirm microphone audio and turn-taking work identically to voice-only mode.
2. **Static hold-up query**: Enable camera, hold up an object, and ask `"What am I holding?"`. Confirm `camera_pull` (`focus`), accurate reply, and zero persistence of the JSON camera record in `Ledger.turns`.
3. **Reuse vs scene change**: Ask a follow-up within 4 s without moving (reuses the cached observation with 0 VLM calls); then swap the object and ask again (bumped `revision` invalidates reuse and pulls fresh frames).
4. **Detail refocus**: Show an object with small text silently (`needs_detail: true`). Confirm at most one bounded 3-frame `detail` pull occurs (20 s cooldown, never a third pass).
5. **Spontaneous wave & visual floor**: Wave silently during a pause. Confirm lighting shifts / blinking are ignored, while a clear wave speaks only in a >= 2 s natural gap without interrupting speech.
6. **Camera off / hangup wipe**: Turn off camera or hang up. Confirm video tracks release immediately and asking about the previous object cannot access stale frames or timeline entries.

## Privacy & Offline Sample Builder

- Camera frames live only in RAM for <= 8 s and are cleared on camera off, >1.5 s stall (3 s heartbeat stall in client-buffered mode), or hangup.
- Images are never written to `Ledger.turns`, call logs, or disk; vision logs record only mode, frame count, status, and token usage.
- Enabling a camera during a call never grants training consent. For separate, explicitly consented test clips, `tools/call_vision_sample.py` builds 8-frame 160x90 grayscale + `int16` delta `.npz` windows offline without calling any model:

```bash
python tools/call_vision_sample.py --training-consent --label body --output /path/to/clip.npz frame-{1..8}.jpg
```
