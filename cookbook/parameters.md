# Parameters: the timing of a call

Every timing value is a field of `Config`. Start from a preset, then override what your product needs:

```python
from jev_interaction import preset
cfg = preset("recommended", language="en", overlap_ask_ms=600)
```

| preset | what it is |
|---|---|
| `recommended` (default) | the timing the voice-call engine in our product runs on at scale |
| `tested` | `recommended` plus the knobs measured on the benchmarks ([docs/benchmarks.md](../docs/benchmarks.md#all-knobs-together)) |
| `default` | the library defaults |

`JEV_PRESET` sets it for the server; `production`, the earlier name of `recommended`, still works.

Timing is only half of the behaviour. The other half is the persona's manner and policies, which Jev reads at every
moment: see [role policies](role-policies.md). Change the profile first when the problem is one persona; change these
when it is every call.

## Paces

Each turn Jev is also asked which pace the call is in: one yes/no fact for each pace but the starting one (is this going
on right now, or has the user just asked for it?), worded from the pace's own description. A pace says who holds the
floor, and its timing is **blended** by Jev's probabilities: a call that is 60 % normal and 40 % patient waits in between.

| pace | when | `max_wait_ms` | `yield_p` | `leads` | `cut_in` | `lead_after_s` |
|---|---|---|---|---|---|---|
| `normal` | even back-and-forth | 1200 | 0.5 | | | 6 |
| `patient` | the user needs room: upset, venting, thinking aloud | 2500 | 0.35 | | | 15 |
| `narrate` | the agent carries the call: a story, an explanation | 1200 | 0.5 | yes | | 2.5 |
| `eager` | the agent presses: a quarrel, a game, heated teasing | 1500 | 0.6 | yes | yes | 2.5 |

- `max_wait_ms`: after this much quiet the agent answers anyway.
- `yield_p`: how sure Jev must be that the user is taking the floor before the agent's line stops. Lower = yields sooner.
- `leads`: the agent may talk on over the user's sounds; the floor question offers "take the floor back" and "short aside".
- `cut_in`: the agent may cut in over the user's words.
- `lead_after_s`: quiet after a line of the agent's that asked the user nothing: it picks its own thread up once this
  much has passed (at the next quiet mark). Blended like the timing above.

Your own paces replace these. The description is the fact Jev is asked about, so write it as something that is either
going on in the call or not:

```python
from jev_interaction import Config, Pace
cfg = Config(paces=[
    Pace("normal", "even back-and-forth: questions and answers"),
    Pace("dictation", "the user is reading out something long; the agent only confirms", max_wait_ms=3000, yield_p=0.3),
])
```

`start_pace` is where a call begins; `opening_turns` (2) keeps it through the first turns unless the user asks for
something else.

## The fields

### When the user pauses

| field | recommended | what it does |
|---|---|---|
| `turn_reask_ms` | (1000, 2000, 4000) | words Jev did not judge finished: the turn question is asked again at these marks of quiet, with the listen question beside it |
| `judge_provider` | "jev" | whose wording of the questions. `"bailian"` (`JUDGE_QUESTIONS=bailian`) sends Alibaba Cloud Bailian's decision model its own set: the `last_words` turn question, and both talking, quiet and "something is due" put as small questions about fields of their own, each asked in both option orders ([stacks](stacks.md#the-judge-on-the-mainland)). Jev keeps the engine's questions |
| `finished_min` | jev 0.5, bailian 0.725 | "have they finished": the turn is taken at or over this p(finished), by `judge_provider` (the line of the default `end_of_turn` policy; a policy of your own replaces it). Bailian's numbers sit nearer the middle, so its line is higher ([stacks](stacks.md#the-judge-on-the-mainland)) |
| `sparring_min` | jev 0.5, bailian 0.2 | cutting in, in a pace that does: Jev's p(sparring) at or over this, by `judge_provider` (the line of the default `cut_in` policy). Bailian ranks the moments right with lower numbers ([stacks](stacks.md#the-judge-on-the-mainland)) |
| `turn_question` | "engine" | how "have they finished" is worded. `"last_words"` asks about the user's own words, sent in a field of their own, with the options in both orders; for judges that read the engine's wording poorly ([stacks](stacks.md#recommended-mainland-china)) |
| `turn_last_ms` | 4000 | this far past the pace's longest wait the agent speaks anyway, and its line is told the user went silent (`trailed`) rather than finished |
| `pause_mark_ms` | 600 | the user's voice stops this long inside their turn and comes back: kept in the call's record as a pause of theirs (`Turn.pauses`). Nothing is decided on it; it is there for reading a user's rhythm and for tuning |
| `echo_tail_s` | 2.0 | the agent's own words heard this long after its line stopped playing are its echo, not the user (four characters or more; a short word is the user's) |
| `echo_same` | 0.8 | "its echo" when this share of what was recognized runs in order through one of its recent lines (a recognizer mishears an echo a little). The call on the computer's own speakers, where nothing cancels the echo, sets 0.7 and `echo_tail_s` 3 |
| `sound_close_ms` | 1500 | a sound with no words (a cough, a breath) is over after this much quiet |

### When both talk at once

| field | recommended | what it does |
|---|---|---|
| `overlap_ask_ms` | 400 | the user talks over the agent this long: the floor question is asked on the words so far, closed or not, and again each time as much voice has passed. The line plays on until Jev says the user needs the floor |
| `voice_min_ms` | 60 | a frame with this much voice in it counts as the user making sound |

No clock pauses the agent's line: an "mm-hm" over it does not freeze it. (0.1 paused the audio after 400 ms of voice;
that field was `hold_after_ms`, still accepted as the old name of `overlap_ask_ms`.)

### While the user talks on

What the agent puts in while the user has the floor is one decision: Jev picks the moment, the language model writes
the words from the call's record.

| field | recommended | what it does |
|---|---|---|
| `listen_gap_jitter` | 0.3 | after each sound the gap to the next moves by up to this share, so they do not come on a beat |
| `listen_due_min` | 0.5 | something the user is waiting for (an item said back, a count they asked for) is put in when Jev is this sure, never left to a draw |
| `listen_gap_s` | 3.0 | at least this long between two sounds that could as well be left out |
| `listen_min_gap_s` | 1.0 | nothing put in closer than this to the last, whatever it is |
| `listen_finished_max` | 0.65 | no listening sound once Jev is this sure the user has finished |
| `listen_max_words` | 8 | anything longer is dropped: it would be a turn. Characters where words have no spaces (Chinese, Japanese, Korean) |

### When the line is quiet

| field | recommended | what it does |
|---|---|---|
| `quiet_marks_s` | (1.5, 4, 10, 25, 60, 120, 240) | when a quiet is looked at: Jev is asked the facts (whose move it is, whether they are busy, whether goodbyes were said, whether the agent has called out with no answer) and the engine acts on them and on how long it has been |
| `quiet_jitter` | 0.3 | the marks move by up to this share, so silences do not feel timed. This is the only chance in it: the same facts after the same quiet give the same action |
| `check_min_quiet_s` | 10 | "are you still there?" only after this much quiet |
| `hangup_min_quiet_s` | 25 | a hang-up only after this much quiet, and never as the first thing said into it |

The move is the agent's own (its last line asked nothing): it goes on after the pace's `lead_after_s`. The move is the
user's: it lets the quiet be, and checks on them after `check_min_quiet_s`. The call has ended: it hangs up once that
is open. The `quiet` policy is a threshold by default; `sample` draws among the same actions if you want that back.

### Background tasks and sleep

Used when the session has executors (`Session(executors=...)`, `jev_interaction/tasks.py`). These are starting values:
none of them has been tuned on recorded calls yet.

| field | default | what it does |
|---|---|---|
| `task_report_after_s` | 1.0 | a task's news is said into a quiet once it has lasted this long; while anyone is talking it rides with the next line instead |
| `task_result_chars` | 1200 | what came back from a task is kept on the record up to this length; an executor should hand back what is worth saying, not a file |
| `sleep_after_s` | 60 | a task is unfinished and it has been this long since the user and the agent last exchanged anything (a line the agent says into the quiet on its own does not start the count again): the session sleeps. Nothing is asked of Jev and no audio goes to the recognizer until the user's voice, the task's news or the client wakes it. `None`: never |
| `sleep_when_idle` | False | for a companion that stays on all day, not a phone call: it sleeps after `sleep_after_s` with no task either, checks on the user at most once in a quiet, and goes to sleep where a call would be hung up |
| `wake_voice_ms` | 400 | asleep, this much voice in a row wakes it. A sound with no words after it puts it back to sleep, with nothing asked |
| `sleep_preroll_ms` | 1200 | asleep, the last of the audio is kept this far back and heard on waking, so the words that woke it are not lost |
| `beside_stop_ms` | 0 | beside its owner, with their kept voiceprint: this much of their voice over its line stops the line at once, before any words are made out or Jev is asked; a voice that is clearly someone else's does not. 0: off (a laugh would stop a story) |
| `sound_reply_min` | 0.5 | the user's utterance is only a sound ("mm-hmm", "嗯", "um..."): Jev is asked what it is (their reply / the start of something / nothing meant for the agent), and at this much `reply` the agent takes it up; less, and it goes on listening |
| `elsewhere_min` | 0.7 | who the words are for, asked beside the turn and floor questions when `not_for_me` is on and always when beside the user all day (`sleep_when_idle`): Jev this sure they are said to someone else, and they are not answered and not kept. The state carries what the voiceprint made of the voice |
| `listen_facts` | False | a listening sound that could be left out: ask Jev where the user is in what they are saying (a point a listener reacts to / stopped partway and looking for how to go on / in full flow) and whether they ask or tell; a call server run for a harness turns it on |
| `listen_sound_min` | 0.5 | with `listen_facts`: a sound is made when the facts are this sure it belongs (a point, or a thought left hanging while they are quiet, and nothing asked) |
| `user_clock` | "" | the moment on the user's clock, told to the responder at pickup and every half hour: `local` (this machine's clock), an IANA zone, empty = not told; a call server run for a harness uses `local` (`JEV_USER_CLOCK`) |
| `floor_facts` | False | both talking at once: ask Jev what the user's words are (reaction / stop / question / backtalk) and let the pace turn the likeliest into the one thing done; a call server started for a harness turns it on (`JEV_FLOOR=actions` for the older question) |
| `settle_grace_s` | 5.0 | beside the user all day (`sleep_when_idle`): after the few words it says on stepping back from a conversation, this long for them to go on with it before it is quiet |
| `typing_hold_s` | 30.0 | they typed to the harness this recently: nothing is said into the quiet of its own accord |
| `remark_gap_s` | 120.0 | beside the user all day: at least this long between two things it says of its own accord about their session; doubled for each one they let pass, none after two left unanswered until they speak |

While a task is unfinished the call is not hung up.

### Without echo cancellation

A page in a browser cancels the echo of the agent's voice; the call on the computer's own speakers (`local.py`) does not.

| field | default | what it does |
|---|---|---|

### The judge

| field | recommended | what it does |
|---|---|---|
| `judge_timeout_s` | 3.0 | an answer slower than this is dropped; the decision takes its fallback |
| `judge_turns` / `judge_turn_chars` | 8 / 300 | how much of the call Jev reads at each moment |
| `safe_words` | ("red",) | stop everything, no judgement involved |

### The sound of the voice

On when the session has a sound model (`pip install "jev-interaction[sound]"`: SmartTurn v3.2, BSD-2-Clause, about 8 MB on
CPU; the server and the Docker image pick it up by themselves, `JEV_SOUND=off` turns it off, `JEV_SOUND_RULE` sets the
rule). At each frame of a pause after the user's words it reads the last 8 s of audio and says how likely the turn is
over. The words and the sound miss on different pauses: on eot-bench v1.0 each cut people off on about 85 of 850
mid-turn pauses and only 11 of those were the same, so requiring both removes most cut-offs.

| field | recommended | what it does |
|---|---|---|
| `sound_rule` | "and" | "and": the turn is taken only when the words and the sound both say finished; "or": either; "off": the words alone |
| `sound_min` | zh 0.8, en 0.4, other 0.5 | the sound's line, by language |
| `words_min` | 0.8 | the words' line (Jev's p(finished)) while the sound has a say |
| `sound_wait_ms` | 2000 | words judged finished that the sound keeps calling unfinished are answered after this much quiet |

On eot-bench v1.0 at 2% cut-offs, "and" waited 1248 ms (en) / 1050 ms (zh), against 1552 / 1119 for the words alone and
1546 / 1265 for "or". Every reading and every turn it held back is in the call log (`judge` purpose `sound`, and
`end_of_turn` with `go: held`), for tuning the lines on your own calls.

### The caller's voiceprint

On when the session has an embedder (`pip install "jev-interaction[voiceprint]"`; the server and the Docker image pick
it up by themselves, `JEV_VOICEPRINT=0` turns it off). The print is learned from the words the agent answers, so it needs
no enrollment step; a clear stranger is not answered and does not stop the agent's line; a doubtful voice is treated as
if there were no print.

| field | recommended | what it does |
|---|---|---|
| `voice_same` | 0.45 | similarity to the caller's print at or above this: the caller |
| `voice_other` | 0.25 | at or below this: someone else (also a voice in between that is `far_db` quieter, 10 dB when unset) |
| `voice_verdict_ms` | 1500 | a voice shorter than this is never called someone else |
| `voice_enroll_ms` | 2000 | an answered utterance at least this long teaches the print |

The print needs two answered utterances before it can call anyone a stranger, so a thin print never shuts the caller
out. Every verdict is in the call log (`voice`, with the similarity), for tuning the two thresholds on your own calls.

### Call vision

Active only when a `VisionObserver` is attached (`VISION_MODEL` set, `pip install "jev-interaction[vision]"`) and the
caller enables their camera ([docs/vision.md](../docs/vision.md)). Voice-only calls leave all of these unused.

| field | default | what it does |
|---|---|---|
| `vision_cooldown_s` | 8.0 | minimum gap between active motion-triggered glimpses |
| `vision_refocus_cooldown_s` | 20.0 | minimum gap between autonomous `needs_detail` 3-frame closer looks |
| `vision_fresh_s` | 8.0 | how long a proactive observation remains eligible as current evidence |
| `vision_reuse_s` | 4.0 | maximum age of the latest observation reusable for an `inspect` turn without re-sampling |
| `vision_history_s` / `vision_history_max` | 60.0 / 12 | rolling text-only observation window and item cap within one camera epoch |
| `vision_timeout_s` | 4.0 | maximum wait on the vision observer before falling back to voice-only (`unclear`) |
| `vision_idle_actions` | False | opt-in local-PCM idle micro-actions (e.g. a soft whistle) during quiet video-call lulls (for playful/companion profiles) |

### Tested knobs (off by default)

| field | tested at | effect | trade-off |
|---|---|---|---|
| `not_for_me` | True | a "not said to me" choice in the turn and floor questions; side remarks and background voices are let pass | never offered before the first answer |
| `far_db` | 10 | a voice this many dB under the caller's answered words is someone else's | a quiet caller can be dropped; pair it with the voiceprint |

## Symptom → what to change

| what you hear | try first | then |
|---|---|---|
| the agent jumps in while the user is still thinking | the sound model (`[sound]` extra, `sound_rule="and"`) | the manner: "lets a thinking pause run"; `patient` pace `max_wait_ms`, or an `end_of_turn` threshold |
| the user waits too long for an answer | `normal` pace `max_wait_ms` down | `turn_reask_ms` earlier |
| an "mm-hm" stops the agent mid-sentence | the manner: "goes on through mm-hms" | `overlap_ask_ms` up (1000 was tested), `yield_p` up |
| the agent talks over a real interruption | `overlap_ask_ms` down | `yield_p` down, a `floor` threshold lower |
| too many listening sounds | the manner: "listens mostly in silence" | `listen_gap_s` up, or a `listen` threshold |
| a listening sound comes out as a whole sentence | `listen_max_words` down (3 was tested) | |
| answers a voice in the background | the voiceprint (`[voiceprint]` extra) | `not_for_me=True`, `far_db=10` |
| "are you there?" too soon, or hangs up too soon | `check_min_quiet_s`, `hangup_min_quiet_s` up | the `quiet` policy to a threshold |

Every decision is logged with the state Jev read and the probabilities it gave, so before changing a number, look at
the moment: `jev-interaction replay runs/*.jsonl --purpose floor` re-asks the recorded questions.
