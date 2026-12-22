# Call protocol

One WebSocket per call at `/ws`. The page (or any client) sends audio and a few JSON messages; the server sends
events. Audio for the agent's lines is fetched over HTTP.

## Client → server

| message | when |
|---|---|
| `{"type": "start", "profile": "companion", "language": "en", "voice"?: "<base64>"}` | first message of the call; `profile` is an id from `/api/profiles`; `language` defaults to the profile's; `voice`, optional: 15 to 30 seconds (at most 35) of the caller's voice said before the call, lines read aloud, PCM16 16 kHz, from which the voiceprint starts. It is used in memory for this call only, never written or logged, and forgotten when the call ends |
| binary frame | 200 ms of 16 kHz mono PCM16 (3200 samples, 6400 bytes), continuously, including while the agent talks |
| `{"type": "playback", "state": "playing" \| "idle", "gen": 1, "complete": true}` | audio started or the queue ran empty. On `idle`, send `complete: false` if audio failed or a queued line was discarded. `gen` and `complete` are optional for older clients. |
| `{"type": "heard", "gen": 7, "text": "..."}` | after `stop`: what was actually played of the reply the last `line` belonged to (its `gen`): the lines that played to the end and the part of the one that was playing, joined by newlines; `""` when none of it played. Without `gen` the text replaces the last reply, and an empty text is ignored |
| `{"type": "sleep"}` | put the session to sleep now (a key, a click): nothing is asked of Jev and no audio goes to the recognizer until the caller's voice, a background task's news or `wake`. Ignored while anyone has the floor |
| `{"type": "wake"}` | wake it |
| `{"type": "typing"}` | the user is writing to it instead of speaking: nothing is said into the quiet for `Config.typing_hold_s` |
| `{"type": "camera", "state": "on" \| "live" \| "off", "buffered"?: true, "revision"?: 0}` | opt-in camera state change; `buffered: true` keeps the 8 s rolling frame buffer on the client so still frames never leave the browser (sending only tiny `live` revision heartbeats); `off` immediately wipes buffered frames, observation history, and pending pulls |
| `{"type": "camera_frame", "jpeg": "<base64>", "rotation"?: 0}` | one sampled JPEG frame (~5 FPS, <= 96 KB, rotation `0 \| 90 \| 180 \| 270`) for server-buffered clients (kept only in RAM for at most 8 s) |
| `{"type": "camera_frames", "pull_id"?: "...", "mode"?: "glimpse" \| "focus" \| "detail" \| "presence", "revision"?: 0, "frames": [{"jpeg": "<base64>", "age_ms": 0, "rotation"?: 0}]}` | batched JPEG frames from a client-buffered browser in response to `camera_pull` (`pull_id`) or a motion-triggered active glimpse (`mode: "glimpse"`, <= 6 frames) |
| `{"type": "action_playback", "id": "...", "kind": "whistle", "state": "playing" \| "interrupted" \| "completed", "duration_ms": 710, "elapsed_ms"?: 710}` | client playback receipt for a standalone character micro-action (`listen` with `action: true`) |

## Server → client

| event | fields | what the client does |
|---|---|---|
| `line` | `gen, id, text, audio` | queue it; play `audio` (an HTTP URL) in order |
| `listen` | `id, text, kind, audio, action?, duration_ms?` | what the agent puts in while the caller has the floor, "mm-hm" or a few words (`kind` `due`: the caller was waiting for it; `fits`: in passing); play it beside the queue, never queue it. When `action` is true, it is a local-PCM character micro-action (e.g. `whistle`) whose playback reports `action_playback` receipts |
| `stop_action` | `id` | immediately stop the active character micro-action (e.g. caller started speaking) and report `action_playback` with `state: "interrupted"` |
| `camera` | `available, live` | tells the client whether the server has a vision observer configured (`available`) and whether a camera stream is currently live |
| `camera_pull` | `id, mode, max_frames` | asks a client-buffered browser to sample frames from its local 8 s rolling buffer (`mode`: `focus` <= 9, `detail` <= 3, `presence` 1) and reply with `camera_frames` matching `pull_id: id` |
| `user` | `text, partial` | the caller's words; `partial` while they are still talking |
| `stop` | `gen` | drop everything, then reply `heard` |
| `finish_line` | `gen` | drop queued lines, let the current one finish |
| `decision` | `what, action?, go?, probs?, why?, ...` | a turn-taking decision Jev just made (`end_of_turn`, `floor`, `quiet`, `not_for_me`), for display and logs; `not_for_me` has `why`: `jev` (Jev heard it said to someone else), `far` (Config.far_db), `voice` (the voiceprint) |
| `persona` | `id, name, gen, accent?` | someone else is on the line from reply `gen` on (the caller asked for them): lines from that reply are theirs, in their voice; show it when the first of them plays |
| `pace` | `pace, probs` | the call's pace changed (normal, patient, narrate, eager) |
| `error` | `what, text, missing?` | `settings`: required keys are empty (`missing` lists them; the socket closes with 4412); `start`: a provider refused; `call`: the call could not be set up or broke, and ends here; `judge`: a decision failed, the call falls back and goes on; `responder`: a reply failed or came back empty twice, nothing is said and the call goes on |
| `queue` | `ahead, wait_s` | every line is taken and this caller is held in line: `ahead` callers before them, at most `wait_s` seconds (null when unknown); sent again when either changes. Audio sent meanwhile is ignored |
| `ready` | | a line is free: the call starts now |
| `busy` | `text` | the line itself is full, or today's minutes are used up; the socket closes |
| `hangup` | `why?` | the agent ended the call (or the time limit did) |
| `task` | `id, kind, about, status, progress, steps, update, question` | something happened to a background task (`status`: `running`, `waiting` on the caller's answer to `question`, `done`, `empty`, `failed`, `stopped`; `steps` are observed Harness actions and `update` is its latest user-facing progress report): for display. What the agent says about it comes as `line` |
| `sleep` | `why` | the session went to sleep (`task`: a background task is unfinished and the line has been quiet for `Config.sleep_after_s`; `quiet`: the same with no task, or nobody answering, under `Config.sleep_when_idle`; `client`; `no words`: a sound woke it and no words followed). Keep sending audio: the caller's voice wakes it |
| `wake` | `why` | it woke: `voice`, `task` (a task has news, a `line` follows), `client`, `speak` |
| `voiceprint` | `state` | after a `voice` sample: `enrolled` (the print starts from it) or `skipped` (no voiceprint model ready; it is learned from the call) |

`gen` numbers each reply; events for an older `gen` refer to lines that were already replaced.

## HTTP

| route | |
|---|---|
| `GET /tts/{id}` | streamed audio for a `line` or `listen` id |
| `GET /api/profiles` | persona cards: id, path, name, title(_zh), tagline(_zh), language, accent, `own` (the file is in your profiles/) |
| `GET /api/personas/{id}`, `POST /api/personas`, `POST /api/personas/{id}/delete` | the persona editor: one persona's editable fields (name, card, `prompt`, `manner`, `turn_taking`, voice for the synthesizer in use); save to the working folder's profiles/ (no `id`: a new one); delete your copy. Writes only from this server's own page on this machine, as the settings |
| `GET /api/health` | `ready`, `missing` settings, providers, `vad`, `voiceprint` (`off` \| `loading` \| `ready` \| `failed`), `sound` (the same, and the rule), `vision` (`off` \| `ready`), `camera_available` |
| `POST /api/call/vision` | optional stateless vision endpoint (`Bearer` auth via `JEV_CALL_VISION_TOKEN`, <= 1.2 MiB): accepts `{frames, question?, focus_context?, presence_only?}` and returns `{status, observation?, needs_detail?}` |
| `GET /api/settings`, `POST /api/settings`, `POST /api/settings/test` | the settings page; writes only from this server's own page on this machine |

Each call is logged to `runs/call-*.jsonl` (one JSON line per event and judgement, including the state Jev read, the
questions and the answers) for `jev-interaction replay`.
