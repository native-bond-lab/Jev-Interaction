"""Background tasks and sleep (jev_interaction/tasks.py, Session.sleep)."""
import asyncio
import time

import pytest

from jev_interaction import FunctionExecutor
from jev_interaction import tasks as T
from jev_interaction.adapters.base import Segment
from jev_interaction.decisions.quiet import QUIET
from jev_interaction.testing import FakeExecutor, scripted_session

FRAME = b"\x00" * 6400


def make(answers=None, **config):
    ex = FakeExecutor()
    s, events, judge = scripted_session(answers, executors={"agent": ex}, **config)
    return s, events, judge, ex


async def settle():
    for _ in range(5):
        await asyncio.sleep(0)


async def idle(s, ago: float = 0.0):
    """The client finished playing; `ago`: that long ago."""
    await s.on_client({"type": "playback", "state": "idle"})
    s.idle_since = s.rest_since = time.monotonic() - ago


async def play_reply(s):
    gen = s.gen
    await s.on_client({"type": "playback", "state": "playing", "gen": gen})
    await s.on_client({"type": "playback", "state": "idle", "gen": gen})


def lines(events) -> list[str]:
    return [e["text"] for e in events if e["type"] == "line"]


def test_the_lines_that_are_actions():
    assert T.action("/task agent: fix the login test: the one in auth") == ("task", "agent", "fix the login test: the one in auth")
    assert T.action("/tell 2: yes, go ahead") == ("tell", "2", "yes, go ahead")
    assert T.action("  /stop 2") == ("stop", "2", "")
    assert T.action("On it.") is None and T.action("and/or task") is None and T.action("/tasks are fun") is None


async def test_a_call_without_executors_reads_as_before():
    s, _, _ = scripted_session()
    assert "/task" not in s.system and "tasks:" not in s.data_line("spoke")
    assert "background" not in QUIET.state(s, {"quiet_s": 3.0})["call"]


async def test_the_responder_starts_a_task_with_a_line_that_is_never_spoken():
    s, events, _, ex = make()
    assert "/task <kind>" in s.system and "- agent: anything that takes a while" in s.system
    s.llm.out = ("On it.", "/task agent: fix the login test")
    await s.on_segment(Segment("Can you fix the login test?"))
    await s.respond("spoke")
    await settle()
    assert lines(events) == ["On it."]                                   # the action is acted on, not said
    task = s.tasks[0]
    assert (task.id, task.kind, task.about, task.status) == (1, "agent", "fix the login test", "running")
    assert ex.started == [task] and [e["status"] for e in events if e["type"] == "task"] == ["running"]
    msgs = s.ledger.messages()
    assert msgs[-2] == {"role": "assistant", "content": "On it.\n/task agent: fix the login test"}   # its own, kept
    assert msgs[-1]["content"] == "(background task 1 started · agent: fix the login test)"
    assert s.ledger.last_agent().text == "On it."                        # what the user heard has no action in it


async def test_an_action_written_as_a_tool_call_is_still_done_and_markup_is_never_spoken():
    assert T.action('<parameter name="task">agent: count the files') == ("task", "agent", "count the files")
    assert T.action('<parameter name="tell">2: yes</parameter>') == ("tell", "2", "yes")
    assert T.written('<parameter name="task">agent: count the files') == "/task agent: count the files"
    assert T.action("</invoke>") is None and T.action('<invoke name="task">') is None
    s, events, _, ex = make()
    s.llm.out = ('<invoke name="task">', '<parameter name="task">agent: count the files', "</invoke>", "On it. <b>Now.</b>")
    await s.on_segment(Segment("How many files are here?"))
    await s.respond("spoke")
    await settle()
    assert len(ex.started) == 1 and ex.started[0].about == "count the files"
    assert lines(events) == ["On it. Now."]                               # no markup reaches the voice
    assert s.ledger.last_agent().acts == ["/task agent: count the files"]  # kept on the record in the plain form


async def test_an_action_written_twice_in_one_reply_is_done_once():
    s, events, _, ex = make()
    s.llm.out = ("/task agent: count the pictures", "/task agent: count the pictures", "On it.")
    await s.on_segment(Segment("How many pictures are on my desktop?"))
    await s.respond("spoke")
    await settle()
    assert len(ex.started) == 1 and len(s.tasks) == 1 and lines(events) == ["On it."]


async def test_a_reply_that_is_only_an_action_is_not_asked_for_twice():
    s, events, _, ex = make()
    s.llm.out = ("/task agent: look it up",)
    await s.on_segment(Segment("Look it up."))
    await s.respond("spoke")
    await settle()
    assert len(ex.started) == 1 and len(s.llm.seen) == 1
    assert lines(events) == ["One moment, I'm asking."]


async def test_a_running_task_is_in_front_of_the_responder_and_of_jev_until_it_comes_back():
    s, events, judge, ex = make()
    await s.start_task("agent", "fix the login test")
    await settle()
    await ex.tells[1].progress("running the suite")
    line = s.data_line("spoke")
    assert 'tasks: 1 agent "fix the login test" running' in line and 'so far: "running the suite"' in line
    assert "has going in the background: 1 agent" in QUIET.state(s, {"quiet_s": 3.0})["call"]
    assert "hang_up" not in QUIET.allowed(s, {"quiet_s": 60.0})          # something to wait for: the call is not ended
    assert not any("so far" in t.text for t in s.ledger.turns)           # how far it has got is no entry of the record


async def test_what_came_back_is_on_the_record_and_told_in_a_quiet():
    answers = {"task_report": {"still_waiting": 0.9, "moved_on": 0.1},
               "task_report__r": {"still_waiting": 0.9, "moved_on": 0.1}}
    s, events, judge, ex = make(answers)
    await s.start_task("agent", "fix the login test")
    await settle()
    await idle(s)
    ex.finish(1, "The test passes now: the token expiry was off by one.")
    await settle()
    assert s.tasks[0].status == "done" and s.tasks[0].news
    assert "has come back" in s.ledger.turns[-1].text and "off by one" in s.ledger.turns[-1].text
    await s.tick()                                                       # the line has only just gone quiet: not yet
    assert not lines(events)
    s.idle_since = time.monotonic() - 2.0
    s.llm.out = ("The test passes now: the token expiry was off by one.", "/reported 1")
    await s.tick()
    await settle()
    assert lines(events) == ["The test passes now: the token expiry was off by one."]
    assert s.tasks[0].news                         # generating a line is not proof the user heard it
    await play_reply(s)
    assert not s.tasks[0].news
    told = next(t for t in s.ledger.turns if "event: a background task of yours has news" in t.data_line)
    assert "has come back, not told yet" in told.data_line
    assert "off by one" in s.llm.seen[-1][-1]["content"]                 # the responder reads the result where it landed
    assert judge.asked[-1][0] == {"task_report", "task_report__r"}        # relevance is judged against the current topic
    assert "tasks:" not in s.data_line("spoke")                          # told: no longer in the line


async def test_a_finished_task_is_told_when_jev_says_the_user_is_still_waiting_for_it():
    answers = {"task_report": {"still_waiting": 0.9, "moved_on": 0.1},
               "task_report__r": {"still_waiting": 0.9, "moved_on": 0.1}}
    s, events, judge, ex = make(answers)
    await s.start_task("agent", "check the deployment")
    await settle()
    ex.finish(1, "The deployment is healthy.")
    await settle()
    s.llm.out = ("The deployment is healthy.", "/reported 1")
    s.idle_since = time.monotonic() - 2
    await s.tick()
    await settle()
    assert lines(events) == ["The deployment is healthy."]
    assert s.tasks[0].news
    await play_reply(s)
    assert not s.tasks[0].news
    assert judge.asked[-1][0] == {"task_report", "task_report__r"}


async def test_a_finished_task_waits_until_the_user_changes_context_after_jev_holds_it():
    answers = {"task_report": {"still_waiting": 0.05, "moved_on": 0.95},
               "task_report__r": {"still_waiting": 0.05, "moved_on": 0.95}}
    s, events, judge, ex = make(answers)
    await s.start_task("agent", "check the deployment")
    await settle()
    ex.finish(1, "The deployment is healthy.")
    await settle()
    s.idle_since = time.monotonic() - 2
    await s.tick()
    await settle()
    task = s.tasks[0]
    assert task.news and task.report_checked_turn == s.user_turns and not lines(events)
    await s.tick()                                                       # same topic: do not ask Jev again every tick
    await settle()
    assert len(judge.asked) == 1 and task.news

    task.news_at = time.monotonic() - 60
    s.idle_since = time.monotonic() - 60
    await s.tick()
    await settle()
    assert len(judge.asked) == 1 and not lines(events) and task.news

    s.llm.out = ("It's sunny today.",)
    await s.on_segment(Segment("What is the weather like?"))
    await s.respond("spoke")
    await idle(s)
    judge.answers = {"task_report": {"still_waiting": 0.95, "moved_on": 0.05},
                     "task_report__r": {"still_waiting": 0.95, "moved_on": 0.05}}
    s.llm.out = ("The deployment is healthy.", "/reported 1")
    s.idle_since = time.monotonic() - 2
    await s.tick()
    await settle()
    assert len([names for names, _ in judge.asked if "task_report" in names]) == 2
    assert lines(events) == ["It's sunny today.", "The deployment is healthy."]
    assert task.news
    await play_reply(s)
    assert not task.news


async def test_an_old_task_result_is_not_reannounced_during_the_same_silence():
    answers = {"task_report": {"still_waiting": 0.05, "moved_on": 0.95},
               "task_report__r": {"still_waiting": 0.05, "moved_on": 0.95}}
    s, events, judge, ex = make(answers)
    await s.start_task("agent", "check the deployment")
    await settle()
    ex.finish(1, "The deployment is healthy.")
    await settle()
    task = s.tasks[0]
    task.news_at = time.monotonic() - 31
    s.idle_since = time.monotonic() - 2
    await s.tick()
    await settle()
    assert judge.asked[-1][0] == {"task_report", "task_report__r"}
    assert not lines(events) and task.news
    task.news_at = time.monotonic() - 600
    s.idle_since = time.monotonic() - 600
    await s.tick()
    await settle()
    assert len(judge.asked) == 1 and not lines(events) and task.news


async def test_an_uncertain_jev_result_timing_decision_does_not_start_unsolicited_speech():
    s, events, _, ex = make()
    await s.start_task("agent", "check the deployment")
    await settle()
    ex.finish(1, "The deployment is healthy.")
    await settle()
    async def uncertain(*_):
        return {"task_report": {"still_waiting": 0.5, "moved_on": 0.5},
                "task_report__r": {"still_waiting": 0.5, "moved_on": 0.5}}
    s._ask = uncertain

    await s._task_report_check(s.tasks[0], s.gen)

    assert not lines(events) and s.tasks[0].news
    assert T.status_answer("帮我看一下任务进度", s.tasks, "zh") is not None


async def test_an_interrupted_result_waits_for_a_new_user_turn_before_another_timing_check():
    s, events, judge, ex = make()
    await s.start_task("agent", "check the deployment")
    await settle()
    ex.finish(1, "The deployment is healthy.")
    await settle()
    task = s.tasks[0]
    task.report_attempted_turn = s.user_turns
    task.report_checked_turn = s.user_turns
    s.idle_since = time.monotonic() - 2

    await s.tick()
    await settle()
    assert not judge.asked and not lines(events) and task.news

    s.user_turns += 1
    await s.tick()
    await settle()
    assert judge.asked and not lines(events) and task.news


async def test_a_task_result_is_not_repeated_in_the_same_quiet_when_the_voice_omits_reported():
    answers = {"task_report": {"still_waiting": 0.9, "moved_on": 0.1},
               "task_report__r": {"still_waiting": 0.9, "moved_on": 0.1}}
    s, events, _, ex = make(answers)
    await s.start_task("agent", "check the deployment")
    await settle()
    ex.finish(1, "The deployment is healthy.")
    await settle()
    s.llm.out = ("The deployment is healthy.",)                 # the result was spoken, but /reported was omitted
    s.idle_since = time.monotonic() - 2
    await s.tick()
    await settle()
    assert lines(events) == ["The deployment is healthy."] and s.tasks[0].news
    await idle(s, ago=10)
    await s.tick()
    await settle()
    assert lines(events) == ["The deployment is healthy."] and s.tasks[0].news


async def test_a_progress_question_can_read_completed_and_current_harness_actions():
    s, events, _, ex = make()
    await s.start_task("agent", "fix the search page")
    await settle()
    tell = ex.tells[1]
    await tell.activity("reading src/search.py")
    await tell.activity_done()
    await tell.activity("running the focused search tests")
    progress = s.tasks_line()
    assert '[x] reading src/search.py' in progress
    assert '[>] running the focused search tests' in progress
    assert '[ ]' not in progress                                        # observed actions are not invented future work
    await tell.steps("Implement and verify the search fix", [
        {"text": "Inspect the failing search path", "status": "completed"},
        {"text": "Update the search behavior", "status": "in_progress"},
        {"text": "Run the regression suite", "status": "pending"},
    ])
    assert s.tasks[0].progress == "Implement and verify the search fix"
    assert s.tasks[0].steps[-1] == {"text": "Run the regression suite", "status": "pending"}
    assert "steps" in T.prompt({"agent": ex.describe})


async def test_repeated_harness_progress_is_merged_into_one_current_step():
    s, events, _, ex = make()
    await s.start_task("agent", "verify the audio fix")
    await settle()
    tell = ex.tells[1]
    task_events = lambda: [event for event in events if event.get("type") == "task"]  # noqa: E731
    before = len(task_events())

    await tell.activity("running the focused audio tests")
    after_first = len(task_events())
    await tell.activity("running the focused audio tests")
    assert len(task_events()) == after_first
    assert after_first == before + 1

    await tell.activity("checking the interruption case")
    assert s.tasks[0].steps == [
        {"text": "running the focused audio tests", "status": "completed"},
        {"text": "checking the interruption case", "status": "in_progress"},
    ]
    after_change = len(task_events())
    await tell.activity_done()
    after_done = len(task_events())
    await tell.activity_done()

    assert len(task_events()) == after_done == after_change + 1
    assert s.tasks[0].steps[-1] == {"text": "checking the interruption case", "status": "completed"}


async def test_a_repeated_harness_action_after_tool_completion_reopens_the_same_step():
    s, _, _, ex = make()
    await s.start_task("agent", "inspect the search handler")
    await settle()
    tell = ex.tells[1]

    await tell.activity("reading src/search.py")
    await tell.activity_done()
    await tell.activity("reading src/search.py")

    assert s.tasks[0].steps == [{"text": "reading src/search.py", "status": "in_progress"}]


async def test_a_tool_name_is_not_reported_as_a_specific_progress_step():
    s, _, _, ex = make(language="zh")
    await s.start_task("agent", "record the current conversation position")
    await settle()
    tell = ex.tells[1]

    await tell.activity("using pwsh")
    await tell.activity_done()
    await tell.activity("using pwsh")

    assert s.tasks[0].progress == "working through the task"
    assert s.tasks[0].steps == []
    assert "pwsh" not in s.tasks_line()
    assert T.status_answer("嗯咱现在做到哪里啊", s.tasks, "zh") == (
        "还没完成。"
        "编程助手目前只报告仍在处理，没有提供具体步骤。")


@pytest.mark.parametrize("question", [
    "发现到哪一步了",
    "你在念什么呀",
    "具体到哪一步了",
    "他在干到哪里啊",
])
async def test_a_natural_progress_question_summarizes_the_task_goal_and_live_steps(question):
    s, events, _, ex = make(language="zh")
    await s.start_task("agent", "导出本次通话日志并检查记录生成脚本")
    await settle()
    await ex.tells[1].steps("editing 日志生成脚本", [
        {"text": "reading 通话原文", "status": "completed"},
        {"text": "reviewing 日志生成脚本", "status": "completed"},
        {"text": "editing 日志生成脚本", "status": "in_progress"},
    ])
    s.llm.out = ("已经查完了，没发现问题。",)
    calls = len(s.llm.seen)

    await s.on_segment(Segment(question))
    await s.respond("spoke")

    # the writer answers, with the recorded state in front of it (a canned status once replaced its line, and took
    # sentences that only looked like the question)
    assert len(s.llm.seen) == calls + 1
    assert ("还没完成，目标是导出本次通话日志并检查记录生成脚本。已完成查看相关资料。现在在修改相关内容。"
            in str(s.llm.seen[-1]))
    assert s.tasks[0].status == "running" and not s.tasks[0].result


async def test_a_running_task_is_never_reported_complete_when_the_user_asks_if_it_is_done():
    s, events, _, ex = make(language="zh")
    await s.start_task("agent", "check whether the duplicate reply back case is complete")
    await settle()
    await ex.tells[1].steps("Reviewing the regression", [
        {"text": "Read the existing case", "status": "completed"},
        {"text": "Check the current implementation", "status": "in_progress"},
    ])
    s.llm.out = ("已经完成，没发现问题。",)
    calls = len(s.llm.seen)

    await s.on_segment(Segment("这个 back case 翻好了吗？"))
    await s.respond("spoke")

    assert len(s.llm.seen) == calls + 1
    assert "还没完成。已完成查看相关资料。现在在核对当前结果。" in str(s.llm.seen[-1])
    assert s.tasks[0].status == "running" and not s.tasks[0].result
    assert T.status_answer("帮我完成新的搜索任务", s.tasks, "zh") is None


async def test_words_that_only_look_like_a_status_question_are_answered_by_the_writer():
    s, events, _, ex = make(language="zh")
    await s.start_task("agent", "check whether the deployment is healthy")
    await settle()
    s.llm.out = ("怎么了，没睡好吗？",)

    await s.on_segment(Segment("我今天状态不太好"))
    await s.respond("spoke")

    assert lines(events) == ["怎么了，没睡好吗？"]


async def test_a_finished_result_is_in_front_of_the_writer_when_asked_and_stays_news_until_it_is_told():
    s, events, _, ex = make(language="zh")
    await s.start_task("agent", "check whether the deployment is healthy")
    await settle()
    ex.finish(1, "The deployment is healthy.")
    await settle()
    s.llm.out = ("嗯。",)

    await s.on_segment(Segment("这个任务完成了吗？"))
    await s.respond("spoke")

    assert "已经完成。结果是：The deployment is healthy." in str(s.llm.seen[-1])
    assert s.tasks[0].news                        # "嗯。" told nothing: a status answer no longer marks it by itself


async def test_a_task_progress_answer_does_not_read_shell_commands_or_filenames():
    s, events, _, ex = make(language="zh")
    await s.start_task("agent", "inspect the deployment")
    await settle()
    await ex.tells[1].progress(
        'running: /bin/zsh -lc "kubectl get pods; rg -n timeout /home/alice/project/service.py"')
    assert s.tasks[0].progress == "searching the relevant code"
    await ex.tells[1].steps("Checking service health", [
        {"text": 'running: /bin/zsh -lc "git -C /home/alice/project status --short"', "status": "completed"},
        {"text": "reading C:\\Users\\Alice\\project\\health.py", "status": "in_progress"},
    ])

    assert s.tasks[0].progress == "Checking service health"
    assert s.tasks[0].steps == [
        {"text": "checking code changes and history", "status": "completed"},
        {"text": "reading health.py", "status": "in_progress"},
    ]
    assert "/bin/zsh" not in s.tasks_line() and "/home/alice" not in s.tasks_line()
    assert "C:\\Users\\Alice" not in s.tasks_line()
    assert "kubectl" not in s.tasks_line()
    answer = T.status_answer("现在进度怎么样？", s.tasks, "zh")
    assert answer == "还没完成。已完成核对代码变更。现在在查看相关资料。"
    assert "health.py" not in answer
    assert not lines(events)


async def test_a_task_result_arriving_during_user_speech_is_judged_after_the_reply():
    answers = {"task_report": {"still_waiting": 0.05, "moved_on": 0.95},
               "task_report__r": {"still_waiting": 0.05, "moved_on": 0.95}}
    s, events, judge, ex = make(answers)
    await s.start_task("agent", "fix the login test")
    await settle()
    await s.on_segment(Segment("By the way, how is the weather"))
    ex.finish(1, "Fixed.")
    await settle()
    s.idle_since = time.monotonic() - 30.0
    await s.tick()                                                       # they have the floor: nothing is said over them
    await settle()
    assert not lines(events) and s.tasks[0].news and not s.asleep
    s.llm.out = ("It's sunny today.",)
    await s.respond("spoke")
    assert "has come back, not told yet" in s.ledger.turns[-2].data_line   # it knows where its work stands,
    assert any("Fixed." in str(message) for message in s.llm.seen[-1])     # and chose to answer what was asked
    await play_reply(s)
    await idle(s, ago=2.0)
    await s.tick()
    await settle()
    assert judge.asked[-1][0] == {"task_report", "task_report__r"}
    assert lines(events) == ["It's sunny today."] and s.tasks[0].news


async def test_a_result_told_along_with_an_answer_is_told_once_it_was_heard():
    s, events, _, ex = make()
    await s.start_task("agent", "fix the login test")
    await settle()
    ex.finish(1, "Fixed.")
    await settle()
    await s.on_segment(Segment("How is the weather?"))
    s.llm.out = ("It's sunny today. And the login test is fixed.", "/reported 1")
    await s.respond("spoke")
    assert lines(events) == ["It's sunny today. And the login test is fixed."]
    assert any("Fixed." in str(message) for message in s.llm.seen[-1])
    assert s.tasks[0].news                        # not until they have heard it
    await play_reply(s)
    assert not s.tasks[0].news


async def test_a_task_report_only_receives_the_result_jev_approved_for_that_reply():
    s, events, _, ex = make()
    await s.start_task("agent", "first task")
    await s.start_task("agent", "second task")
    await settle()
    ex.finish(1, "First result.")
    ex.finish(2, "Second result.")
    await settle()
    s.llm.out = ("First result.", "/reported 1")

    await s.respond("task_back", task_ids={1})

    visible = "\n".join(str(message) for message in s.llm.seen[-1])
    assert "First result." in visible
    assert "Second result." not in visible
    assert lines(events) == ["First result."]
    assert s.tasks[1].news


async def test_a_task_result_interrupted_before_playback_finishes_is_not_marked_as_heard():
    s, events, _, ex = make()
    await s.start_task("agent", "check the deployment")
    await settle()
    ex.finish(1, "The deployment is healthy.")
    await settle()
    s.llm.out = ("The deployment is healthy.", "/reported 1")

    await s.respond("task_back", task_ids={1})
    gen = s.gen
    await s.on_client({"type": "playback", "state": "playing", "gen": gen})
    await s.on_client({"type": "playback", "state": "idle", "gen": gen, "complete": False})

    assert lines(events) == ["The deployment is healthy."]
    assert s.tasks[0].news


async def test_a_progress_answer_repeats_the_agents_latest_user_facing_update():
    s, _, _, ex = make(language="zh")
    task = await s.start_task("agent", "导出本次通话日志并检查记录生成脚本")
    await settle()
    await ex.tells[task.id].update("judge 已完成 4 次检查，全部通过，正在导出日志。")

    answer = T.status_answer("具体到哪一步了", s.tasks, "zh")

    assert answer and "还没完成" in answer
    assert "judge 已完成 4 次检查" in answer
    assert "正在导出日志" in answer


async def test_a_live_agent_update_replaces_file_by_file_tool_narration_in_a_progress_answer():
    task = T.Task(1, "agent", "导出并检查本次通话日志", 0.0)
    task.steps = [{"text": "reading 通话文字-20261208-1441.md", "status": "in_progress"}]
    task.update = "judge 完成 4 次检查，全部通过，正在导出日志。"

    answer = T.status_answer("具体到哪一步了", [task], "zh")

    assert answer == "还没完成，目标是导出并检查本次通话日志。编程助手最近汇报：judge 完成 4 次检查，全部通过，正在导出日志。"
    assert "通话文字-20261208-1441.md" not in answer


async def test_a_progress_answer_does_not_read_a_bare_filename_from_the_agents_update():
    task = T.Task(1, "agent", "检查本次通话记录", 0.0, update="正在查看 通话文字-20261208-1441.md")

    answer = T.status_answer("具体到哪一步了", [task], "zh")

    assert answer == "还没完成，目标是检查本次通话记录。编程助手最近汇报：正在查看 相关文件"
    assert "通话文字-20261208-1441.md" not in answer


async def test_a_running_task_does_not_repeat_a_harness_message_claiming_it_is_finished():
    task = T.Task(1, "agent", "检查本次通话日志", 0.0, update="任务已经全部完成，结果已整理。")

    answer = T.status_answer("具体到哪一步了", [task], "zh")

    assert answer == "还没完成，目标是检查本次通话日志。编程助手还没有回报具体进度。"
    assert "已经全部完成" not in answer


async def test_a_failed_harness_tool_step_is_not_reported_as_completed():
    s, _, _, ex = make()
    task = await s.start_task("agent", "verify the search fix")
    await settle()
    await ex.tells[task.id].activity("running the focused search tests")
    await ex.tells[task.id].activity_done(failed=True)

    assert task.steps[-1] == {"text": "running the focused search tests", "status": "blocked"}


async def test_a_task_that_fails_or_finds_nothing_says_so():
    s, _, _, ex = make()
    await s.start_task("agent", "one")
    await s.start_task("agent", "two")
    await settle()
    ex.fail(1, "no such repo")
    ex.finish(2, "")
    await settle()
    assert [t.status for t in s.tasks] == ["failed", "empty"]
    text = "\n".join(t.text for t in s.ledger.turns)
    assert "background task 1 failed · agent: one · RuntimeError: no such repo" in text
    assert "background task 2 came back with nothing" in text
    assert "1 agent \"one\" failed, not told yet" in s.tasks_line()


async def test_a_kind_nobody_does_is_said_on_the_record_and_starts_nothing():
    s, _, _, ex = make()
    s.llm.out = ("Sure.", "/task search: flights to Lisbon")
    await s.on_segment(Segment("Find me flights to Lisbon."))
    await s.respond("spoke")
    assert not s.tasks and "search is not a kind of task on this call; the kinds: agent" in s.ledger.turns[-1].text


async def test_a_task_asks_the_user_and_the_agent_passes_the_answer_on():
    answers = []

    async def work(about, tell):
        answers.append(await tell.ask("May I delete the build folder?"))
        return "Deleted and rebuilt."
    s, events, _ = scripted_session(executors={"agent": FunctionExecutor(work, "work on the code")})
    await s.start_task("agent", "clean build")
    await settle()
    task = s.tasks[0]
    assert task.status == "waiting" and task.news and "it asks: May I delete the build folder?" in s.ledger.turns[-1].text
    assert 'waits on their answer: "May I delete the build folder?", not asked yet' in s.tasks_line()
    s.llm.out = ("It wants to delete the build folder. Okay?",)
    await idle(s, ago=2.0)
    await s.tick()
    await settle()
    assert lines(events) == ["It wants to delete the build folder. Okay?"] and task.news and task.status == "waiting"
    await play_reply(s)
    assert not task.news
    await idle(s)
    s.llm.out = ("Okay.", "/tell 1: yes, go ahead")
    await s.on_segment(Segment("Yes, go ahead."))
    await s.respond("spoke")
    await settle()
    assert answers == ["yes, go ahead"] and task.status == "done" and task.result == "Deleted and rebuilt."


async def test_more_words_for_a_running_task_and_stopping_it():
    s, events, _, ex = make()
    await s.start_task("agent", "fix the login test")
    await settle()
    assert await s.tell_task(1, "use pnpm, not npm") and ex.steered == [(1, "use pnpm, not npm")]
    assert not await s.tell_task(7, "hello") and "no background task 7 is going" in s.ledger.turns[-1].text
    s.llm.out = ("Stopping it.", "/stop 1")
    await s.on_segment(Segment("Never mind, stop."))
    await s.respond("spoke")
    await settle()
    assert s.tasks[0].status == "stopped" and not s.open_tasks() and not s.tasks[0].news
    assert "background task 1 was stopped" in s.ledger.turns[-1].text


# ---------------------------------------------------------------------- sleep
async def asleep_with_a_task(**config):
    s, events, judge, ex = make(**config)
    heard = []

    async def send(pcm):
        heard.append(len(pcm))
    s.asr.send = send
    await s.start_task("agent", "fix the login test")
    await settle()
    await idle(s, ago=61.0)
    await s.tick()
    return s, events, judge, ex, heard


async def test_with_a_task_going_and_the_line_quiet_the_session_sleeps_and_asks_nothing():
    s, events, judge, ex, heard = await asleep_with_a_task()
    assert s.asleep and events[-1] == {"type": "sleep", "why": "task"}
    marks = list(s.quiet_marks)
    for _ in range(20):
        await s.tick()
        await s.on_audio(FRAME)
    await settle()
    assert not judge.asked and s.quiet_marks == marks                    # no question to Jev, no quiet mark used up
    assert not heard                                                     # and nothing went to the recognizer


async def test_it_does_not_sleep_without_a_task_or_when_told_never_to():
    s, events, judge = scripted_session()
    await idle(s, ago=300.0)
    s.quiet_marks = []
    await s.tick()
    assert not s.asleep
    s, events, judge, ex = make(sleep_after_s=None)
    await s.start_task("agent", "x")
    await idle(s, ago=300.0)
    s.quiet_marks = []
    await s.tick()
    assert not s.asleep


async def test_beside_them_all_day_it_never_asks_if_they_are_there_and_steps_back_where_a_call_would_end():
    gone = {"turn": {"theirs": 0.9, "ours": 0.1}, "busy": {"busy": 0.1, "not_busy": 0.9}, "bye": {"goodbye": 0.9, "going": 0.1},
            "gone": {"unanswered": 0.1, "answered": 0.9}}
    s, events, judge = scripted_session({**gone, **{k + "__r": v for k, v in gone.items()}}, sleep_when_idle=True)
    s.ledger.agent("Shall I run the tests?")
    assert "check" not in QUIET.allowed(s, {"quiet_s": 12.0})            # it is the one that stays: no "are you there?"
    s.spoke_into_quiet = 1
    await s.ask_quiet(30.0)                                              # goodbyes: a call would end here
    assert s.asleep and events[-1] == {"type": "sleep", "why": "quiet"} and not s.hanging_up
    assert not [e for e in events if e["type"] == "line"]                # no goodbye is said


async def test_beside_them_all_day_being_told_they_are_busy_steps_it_back_at_once_with_no_words():
    busy = {"turn": {"theirs": 0.2, "ours": 0.8}, "busy": {"busy": 0.9, "not_busy": 0.1}, "bye": {"goodbye": 0.1, "going": 0.9},
            "gone": {"unanswered": 0.1, "answered": 0.9}}
    s, events, judge = scripted_session({**busy, **{k + "__r": v for k, v in busy.items()}}, sleep_when_idle=True)
    s.ledger.agent("Sure, go ahead.")
    await s.ask_quiet(2.0)
    assert s.asleep and not [e for e in events if e["type"] == "line"]


async def test_leaving_a_conversation_it_says_a_few_words_once_then_goes_quiet():
    s, events, judge = scripted_session(sleep_when_idle=True, sleep_after_s=20.0)
    s.llm.out = ("I'm here when you want me.",)
    s.stretch_turns, s.quiet_marks = 2, []
    await idle(s, ago=21.0)
    await s.tick()
    await settle()
    assert lines(events) == ["I'm here when you want me."] and s.settled and not s.asleep
    await s.on_client({"type": "playback", "state": "playing", "gen": s.gen})
    await s.on_client({"type": "playback", "state": "idle", "gen": s.gen})
    s.quiet_marks = [0.0]
    await s.tick()                                                       # just said: they may still go on with it,
    assert not s.asleep and not judge.asked                              # and nothing more is said into this quiet
    s.idle_since = time.monotonic() - s.cfg.settle_grace_s - 0.1
    await s.tick()
    assert s.asleep and lines(events) == ["I'm here when you want me."]
    assert not s.settled and s.stretch_turns == 0


async def test_one_question_and_its_answer_or_a_user_at_the_keyboard_ends_without_those_words():
    s, events, judge = scripted_session(sleep_when_idle=True, sleep_after_s=20.0)
    s.stretch_turns, s.quiet_marks = 1, []
    await idle(s, ago=21.0)
    await s.tick()
    assert s.asleep and not lines(events)

    s, events, judge = scripted_session(sleep_when_idle=True, sleep_after_s=20.0)
    s.stretch_turns, s.quiet_marks = 3, []
    await s.on_client({"type": "typing"})
    assert QUIET.allowed(s, {"quiet_s": 12.0}) == ["wait"]               # at the keyboard: nothing of its own accord
    await idle(s, ago=21.0)
    await s.tick()
    assert s.asleep and not lines(events)


async def test_words_that_break_the_quiet_beside_them_may_be_for_someone_else_and_then_nothing_is_said():
    s, events, judge = scripted_session(sleep_when_idle=True)
    s.user_turns = 3
    assert s._offer_elsewhere()                   # it sits in a room: asked in a conversation as out of a quiet
    s.asleep = True
    await s.wake("voice")
    s._open_utterance()
    s.utt.segments.append((time.monotonic(), "Dinner is ready, come down."))
    await s._not_for_me("jev")
    assert s.asleep and events[-1] == {"type": "sleep", "why": "elsewhere"} and not lines(events)


async def test_the_sleep_clock_counts_from_the_last_exchange_not_from_a_line_said_into_the_quiet():
    s, events, judge = scripted_session(sleep_when_idle=True)
    await s.respond("spoke")                                             # an answer to the user: the count starts over
    await idle(s)
    assert time.monotonic() - s.rest_since < 1
    s.rest_since = time.monotonic() - 50.0
    await s.respond("check")                                             # its own line into the quiet: the count goes on
    await s.on_client({"type": "playback", "state": "idle"})
    assert time.monotonic() - s.rest_since >= 50 and time.monotonic() - s.idle_since < 1
    s.quiet_marks = []
    await s.tick()
    assert not s.asleep
    s.rest_since = time.monotonic() - 61.0
    await s.tick()
    assert s.asleep and events[-1] == {"type": "sleep", "why": "quiet"}


async def test_the_users_voice_wakes_it_and_the_words_that_woke_it_are_heard():
    s, events, judge, ex, heard = await asleep_with_a_task()
    await s.on_audio(FRAME)                                              # quiet frames while asleep: kept, not sent
    s.vad.voice = True
    await s.on_audio(FRAME)                                              # 200 ms of voice: not enough to wake
    assert s.asleep and not heard
    await s.on_audio(FRAME)                                              # 400 ms in a row: awake
    assert not s.asleep and {"type": "wake", "why": "voice"} in events
    # Audio reaches the recognizer on its own task; waking does not wait for the network send.
    async def frames_sent():
        while len(heard) < 3:
            await asyncio.sleep(0.001)

    await asyncio.wait_for(frames_sent(), timeout=1.0)
    assert heard == [6400, 6400, 6400] and s.utt is not None             # the kept audio went to the recognizer
    await s.on_segment(Segment("How is it going?"))
    assert s.woke == "" and s.utt.text == "How is it going?"


async def test_a_sound_that_wakes_it_with_no_words_goes_quiet_again_and_a_sentence_with_none_is_asked_again():
    s, events, judge, ex, heard = await asleep_with_a_task()
    s.speak_language = "zh"
    s.vad.voice = True
    await s.on_audio(FRAME)
    await s.on_audio(FRAME)
    assert not s.asleep
    s.vad.voice = False
    for _ in range(8):                                                   # 1.6 s of quiet: ASR may still be closing the words
        await s.on_audio(FRAME)
    assert not s.asleep and s.utt is None and s.woke == "voice" and not judge.asked
    s.woke_at = time.monotonic() - s.ASR_WAKE_GRACE_S - 0.1
    await s.tick()                                                       # a cough, a door: nothing was said to it
    assert s.asleep and events[-1] == {"type": "sleep", "why": "no words"} and not lines(events) and not judge.asked

    await s.wake("voice")
    s.voice_since_final = s.ASR_VOICE_MS + 1                             # a sentence's worth of voice, and no words
    s.woke_at = time.monotonic() - s.ASR_WAKE_GRACE_S - 0.1
    await s.tick()
    assert not s.asleep and lines(events) == ["刚才没听清，你再说一遍？"]


async def test_a_task_coming_back_wakes_it_but_jev_can_hold_the_result():
    s, events, judge, ex, heard = await asleep_with_a_task()
    judge.answers = {"task_report": {"still_waiting": 0.9, "moved_on": 0.1},
                     "task_report__r": {"still_waiting": 0.9, "moved_on": 0.1}}
    s.llm.out = ("Fixed.", "/reported 1")
    ex.finish(1, "Fixed.")
    await settle()
    assert not s.asleep and {"type": "wake", "why": "task"} in events
    await s.tick()
    await settle()
    assert judge.asked[-1][0] == {"task_report", "task_report__r"}
    assert lines(events) == ["Fixed."] and s.tasks[0].news


async def test_the_client_can_put_it_to_sleep_and_wake_it():
    s, events, judge = scripted_session()
    await s.on_client({"type": "sleep"})
    assert s.asleep and events[-1] == {"type": "sleep", "why": "client"}
    await s.tick()
    assert not judge.asked
    await s.on_client({"type": "wake"})
    assert not s.asleep and events[-1] == {"type": "wake", "why": "client"}
    s.speaking = True
    await s.on_client({"type": "sleep"})                                 # not while a line is playing
    assert not s.asleep


# ---------------------------------------------------------------------- no echo cancellation
async def test_without_echo_cancellation_its_own_line_coming_back_is_dropped_even_misheard_and_just_after():
    s, events, judge = scripted_session(echo_tail_s=3.0, echo_same=0.7)       # what the local call sets
    s.lines["a"] = "[excited] 收到！马上让编程助手去数。"
    s.lines["b"] = "七张，五张是截图。"
    s.played_until = time.monotonic() - 1.0                                # its line stopped playing a second ago
    await s.on_segment(Segment("收到，马上让编程助手去数。"))                  # ... and comes back through the microphone
    await s.on_segment(Segment("细张。 五张是截图。"))                       # misheard a little: still its own
    assert s.utt is None and not [e for e in events if e["type"] == "user"]
    await s.on_segment(Segment("阿黄，给我讲一个长一点的故事。"))               # the user's own words are heard
    assert s.utt is not None and s.utt.text == "阿黄，给我讲一个长一点的故事。"
    s.utt = None
    s.played_until = time.monotonic() - 10.0                               # long after: nothing of its own can be coming back
    await s.on_segment(Segment("七张，五张是截图。"))
    assert s.utt is not None


async def test_words_like_a_status_question_are_the_models_to_answer_once_nothing_is_going_or_untold():
    s, _, _, ex = make()
    await s.start_task("agent", "check the deployment")
    await settle()
    ex.finish(1, "The deployment is healthy.")
    await settle()
    assert T.status_answer("现在进度怎么样？", s.tasks, "zh") is not None      # news not told yet: answered from the record
    s.tasks[0].news = False

    assert T.status_targets("帮我查一下部署的状态", s.tasks) == []
    assert T.status_answer("帮我查一下部署的状态", s.tasks, "zh") is None


async def test_results_told_and_untold_are_both_in_front_of_the_responder():
    s, _, _, ex = make()
    await s.start_task("agent", "first")
    await s.start_task("agent", "second")
    await settle()
    ex.finish(1, "First result.")
    ex.finish(2, "Second result.")
    await settle()
    s.tasks[0].news = False                       # told; the second is still news
    s.llm.out = ("It was the first one.",)

    await s.respond("spoke")                      # an answer to them, about something else

    visible = "\n".join(str(message) for message in s.llm.seen[-1])
    assert "First result." in visible
    assert "Second result." in visible and '2 agent "second" has come back, not told yet' in visible   # where it stands


async def test_a_report_heard_to_its_end_is_told_even_when_its_idle_arrives_after_a_newer_reply_began():
    s, _, _, ex = make()
    await s.start_task("agent", "check the deployment")
    await settle()
    ex.finish(1, "The deployment is healthy.")
    await settle()
    s.llm.out = ("The deployment is healthy.", "/reported 1")
    await s.respond("task_back", task_ids={1})
    gen = s.gen
    await s.on_client({"type": "playback", "state": "playing", "gen": gen})
    s.gen += 1                                    # a newer reply has begun; the earlier line is still on the speakers

    await s.on_client({"type": "playback", "state": "idle", "gen": gen})

    assert not s.tasks[0].news
    assert gen not in s.pending_task_reports


# ---------------------------------------------------------------------- a word of its own about their session
WORTH = {"remark": {"worth_saying": 0.9, "routine": 0.1}, "remark__r": {"worth_saying": 0.9, "routine": 0.1}}
ROUTINE = {"remark": {"worth_saying": 0.1, "routine": 0.9}, "remark__r": {"worth_saying": 0.1, "routine": 0.9}}


async def beside(answers, said=()):
    s, events, judge = scripted_session(answers, sleep_when_idle=True)
    s.llm.out = tuple(said)
    s.quiet_marks = []
    await idle(s, ago=61.0)
    await s.tick()
    assert s.asleep
    return s, events, judge


async def test_beside_them_something_worth_saying_in_their_session_is_said_once_the_work_pauses():
    s, events, judge = await beside(WORTH, said=("The tests are red: two of them.",))
    s.observe('they typed to Claude Code: "run the tests"')
    await s.tick()
    await settle()
    assert not lines(events) and not judge.asked                         # work under way is not a moment for it
    s.observe('Claude Code finished and wrote: "2 of 40 tests fail."', pause=True)
    await s.tick()
    await settle()
    assert lines(events) == ["The tests are red: two of them."]
    assert "2 of 40 tests fail." in "\n".join(str(m) for m in s.llm.seen[-1])   # the responder read what happened
    assert not s.seen and s.remarks_unanswered == 1 and s.remark_at > time.monotonic() + 60


async def test_routine_work_in_their_session_is_left_for_them_to_read():
    s, events, judge = await beside(ROUTINE, said=("Never said.",))
    s.observe('Claude Code finished and wrote: "Renamed the variable."', pause=True)
    await s.tick()
    await settle()
    assert judge.asked and not lines(events) and s.asleep and s.remarks_unanswered == 0


async def test_the_responder_may_read_what_happened_and_say_nothing():
    s, events, judge = await beside(WORTH, said=())
    s.observe('Claude Code finished and wrote: "Done."', pause=True)
    await s.tick()
    await settle()
    assert not lines(events) and s.asleep and s.remarks_unanswered == 0
    assert not [e for e in events if e["type"] == "error"]


async def test_words_of_its_own_they_let_pass_come_less_often_and_then_not_at_all_until_they_speak():
    s, events, judge = await beside(WORTH, said=("One.",))
    for expected in (1, 2):
        s.observe(f'Claude Code finished and wrote: "result {expected}"', pause=True)
        s.remark_at = 0.0
        await s.tick()
        await settle()
        await s.on_client({"type": "playback", "state": "playing", "gen": s.gen})
        await s.on_client({"type": "playback", "state": "idle", "gen": s.gen})
        assert s.remarks_unanswered == expected
    assert s.remark_at > time.monotonic() + 2 * s.cfg.remark_gap_s - 5   # the second one doubled the wait
    said = len(lines(events))
    s.observe('Claude Code finished and wrote: "result 3"', pause=True)
    s.remark_at = 0.0
    await s.tick()
    await settle()
    assert len(lines(events)) == said                                    # two let pass: none until they speak


async def test_with_their_kept_print_a_colleagues_voice_does_not_wake_it_and_theirs_does(tmp_path):
    from jev_interaction.testing import FakeEmbedder
    from jev_interaction.voiceprint import Voiceprint
    emb = FakeEmbedder()
    mine, theirs = b"\x01" * 6400, b"\x05" * 6400                       # FakeEmbedder: the first byte is whose voice
    kept = Voiceprint()
    for k in range(3):
        kept.add(-1 - k, emb.embed(mine * 5), -20.0)
    kept.save(tmp_path / "voiceprint.npz")

    s, events, judge, ex, heard = await asleep_with_a_task()
    s.embedder = emb
    assert s.voiceprint.load(tmp_path / "voiceprint.npz") and s.voiceprint.owner
    s.vad.voice = True
    for _ in range(8):                                                   # a colleague talks beside them
        await s.on_audio(theirs)
    assert s.asleep and not heard and not any(e.get("type") == "wake" for e in events)
    s.vad.voice = False
    for _ in range(7):
        await s.on_audio(FRAME)
    s.vad.voice = True
    for _ in range(5):                                                   # a second of their own voice
        await s.on_audio(mine)
    assert not s.asleep and {"type": "wake", "why": "voice"} in events


async def test_a_voice_that_only_sounds_a_little_like_theirs_gets_a_second_look_before_it_wakes(tmp_path):
    import numpy as np

    from jev_interaction.voiceprint import Voiceprint

    class Alike:                                                         # every clip: halfway between theirs and not
        ready, same, other = True, 0.5, 0.3

        def warm(self): ...

        def embed(self, pcm):
            v = np.zeros(8, dtype=np.float32)
            v[0], v[1] = (1.0, 0.0) if pcm[0] == 1 else (0.4, 0.9)       # cosine with theirs about 0.41: unknown
            return v / np.linalg.norm(v)
    kept = Voiceprint(same=0.5, other=0.3)
    for k in range(3):
        kept.add(-1 - k, Alike().embed(b"\x01" * 32000), -20.0)
    kept.save(tmp_path / "voiceprint.npz")
    s, events, judge, ex, heard = await asleep_with_a_task()
    s.embedder = Alike()
    s.voiceprint = Voiceprint(same=0.5, other=0.3)
    assert s.voiceprint.load(tmp_path / "voiceprint.npz")
    s.vad.voice = True
    for _ in range(15):                                                  # three seconds of a colleague who sounds alike
        await s.on_audio(b"\x05" * 6400)
    checks = [r for r in s.rec.rows if r.get("what") == "wake check"] if hasattr(s.rec, "rows") else None
    assert checks is None or [c["again"] for c in checks][:2] == [False, True]
    assert not s.asleep                                                  # still unsure after two looks: it wakes, and
                                                                         # who the words are for is Jev's to say


def test_a_kept_print_is_not_pushed_out_or_taught_by_what_a_call_hears(tmp_path):
    import numpy as np

    from jev_interaction.voiceprint import ENROLL_MAX, Voiceprint
    a = np.eye(8, dtype=np.float32)
    kept = Voiceprint()
    kept.add(-1, a[0], -20.0)
    kept.add(-2, a[0], -20.0)
    kept.save(tmp_path / "v.npz")
    vp = Voiceprint()
    assert vp.load(tmp_path / "v.npz") and vp.owner
    for uid in range(1, ENROLL_MAX + 6):
        vp.add(uid, a[0], -20.0)
    assert [e[0] for e in vp.entries][:2] == [-1, -2] and len(vp.entries) == ENROLL_MAX + 2
    assert not Voiceprint().load(tmp_path / "missing.npz")


async def test_the_first_call_on_their_machine_asks_to_hear_them_and_keeps_the_voice_it_then_answers(tmp_path):
    from types import SimpleNamespace

    from jev_interaction.testing import FakeEmbedder, scripted_session
    from jev_interaction.voiceprint import Voiceprint
    path = tmp_path / "voiceprint.npz"
    s, events, judge = scripted_session(embedder=FakeEmbedder(), owner_print=path)
    assert s.meeting
    await s.start()
    await settle()
    assert any("do not know their voice yet" in t.text for t in s.ledger.turns)       # the greeting asks them to talk
    await s._meet(SimpleNamespace(audio=b"\x01" * 32000 * 5))                          # five seconds: not enough yet
    assert s.meeting and not path.exists()
    await s._meet(SimpleNamespace(audio=b"\x01" * 32000 * 4))
    assert not s.meeting and s.voiceprint.owner and {"type": "voiceprint", "state": "kept"} in events
    assert any("you know their voice now" in t.text for t in s.ledger.turns)
    again = Voiceprint()
    assert again.load(path) and again.owner                                            # the next call knows them at once
    s2, _, _ = scripted_session(embedder=FakeEmbedder(), owner_print=path)
    assert not s2.meeting


async def beside_owner_speaking(tmp_path):
    """A desk session with its owner's kept print (FakeEmbedder voice 1), in the middle of a line."""
    from jev_interaction.testing import FakeEmbedder, scripted_session
    from jev_interaction.voiceprint import Voiceprint
    emb = FakeEmbedder()
    kept = Voiceprint()
    for k in range(3):
        kept.add(-1 - k, emb.embed(b"\x01" * 32000), -20.0)
    kept.save(tmp_path / "voiceprint.npz")
    s, events, judge = scripted_session(embedder=emb, owner_print=tmp_path / "voiceprint.npz", sleep_when_idle=True,
                                         beside_stop_ms=600)
    stops = []

    async def stop_line():
        stops.append(s.utt.over_ms)
    s._stop_line = stop_line
    s.speaking, s.vad.voice = True, True
    return s, stops


async def test_beside_its_owner_their_voice_over_its_line_stops_it_before_any_words(tmp_path):
    s, stops = await beside_owner_speaking(tmp_path)
    for _ in range(2):
        await s.on_audio(b"\x01" * 6400)                                 # 400 ms of their voice: not yet
    await settle()
    assert not stops
    for _ in range(2):
        await s.on_audio(b"\x01" * 6400)                                 # enough of it to tell whose: stopped, with no
        await asyncio.sleep(0.03)                                        # words heard and Jev not asked
    assert stops and stops[0] <= 800 and s.stopping


async def test_beside_its_owner_a_colleagues_voice_over_its_line_does_not_stop_it(tmp_path):
    s, stops = await beside_owner_speaking(tmp_path)
    for _ in range(5):
        await s.on_audio(b"\x05" * 6400)                                 # a second of someone else's voice
    await asyncio.sleep(0.05)
    assert not stops and not s.stopping


async def test_whoever_speaks_sees_where_its_work_stands_and_can_mark_a_result_told_on_any_line():
    s, _, _, ex = make()
    await s.start_task("agent", "look at the background jobs")
    await settle()
    ex.finish(1, "Nine sessions, all idle.")
    await settle()
    s.llm.out = ("That is the story. And the check is back: nine sessions, all idle.", "/reported 1")
    await s.respond("lead", quiet_s=20.0)         # speaking into a quiet of its own accord, the result in front of it
    visible = "\n".join(str(message) for message in s.llm.seen[-1])
    assert "Nine sessions, all idle." in visible and "has come back, not told yet" in visible
    await play_reply(s)
    assert not s.tasks[0].news                    # told in its own words, marked, and not brought up again


async def test_a_result_told_without_being_marked_is_recognized_from_the_line_and_one_only_mentioned_is_not():
    for told, news in ((0.95, False), (0.1, True)):
        s, _, judge, ex = make({"told": {"told": told, "not_told": 1 - told}})
        await s.start_task("agent", "look at the background jobs")
        await settle()
        ex.finish(1, "Nine sessions, all idle.")
        await settle()
        s.llm.out = ("The check is back: nine sessions, all idle.",) if not news else ("Here is a story.",)
        await s.respond("lead", quiet_s=20.0)
        await play_reply(s)
        await settle()
        assert any(names == {"told"} for names, _ in judge.asked)
        assert s.tasks[0].news is news


def test_an_even_answer_does_not_hold_back_a_result_they_asked_for():
    from jev_interaction.decisions import report
    ask = lambda w, m: {"task_report": {"probabilities": {"still_waiting": w, "moved_on": m}}}
    assert report.should_report(ask(0.455, 0.545)) and not report.should_report(ask(0.02, 0.98))
    assert not report.should_report({})


async def test_meeting_for_the_first_time_they_introduce_themselves_and_the_name_is_kept_for_later_calls(tmp_path):
    from jev_interaction.testing import FakeEmbedder, scripted_session
    path = tmp_path / "voiceprint.npz"
    s, events, judge = scripted_session(embedder=FakeEmbedder(), owner_print=path)
    await s.start()
    await settle()
    assert any("ask what to call them" in t.text for t in s.ledger.turns)              # both sides of an introduction
    s.ledger.user("你好，叫我 Sam 就行。", "")
    s.llm.out = ("NONE",)
    await s._learn_name()
    assert not s.owner_name and not (tmp_path / "owner.json").exists()                 # nothing said yet: nothing kept
    s.llm.out = ("Sam",)
    await s._learn_name()
    assert s.owner_name == "Sam" and "asked to be called Sam" in s.system
    from jev_interaction.judge import state as S
    assert "The user is called Sam." in S.header(s.p, s.pace, s.ledger, 4, 200, "", s.owner_name)
    s2, _, _ = scripted_session(embedder=FakeEmbedder(), owner_print=path)
    assert s2.owner_name == "Sam" and "asked to be called Sam" in s2.system          # the next call knows who it is beside


def test_a_kept_print_keeps_learning_and_tells_apart_someone_who_sounds_alike(tmp_path):
    import numpy as np

    from jev_interaction.voiceprint import Voiceprint

    def v(*xs):
        a = np.array(xs + (0.0,) * (8 - len(xs)), dtype=np.float32)
        return a / np.linalg.norm(a)
    path = tmp_path / "voiceprint.npz"
    vp = Voiceprint(same=0.5, other=0.3)
    vp.owner = True
    for k in range(3):
        vp.add(-1 - k, v(1.0), -20.0)
    vp.save(path)

    alike = v(0.55, 0.83)                                    # a colleague: 0.55 with theirs, over the line
    assert vp.judge(alike, None, 3000)["label"] == "caller"
    vp.not_theirs(v(0.5, 0.86))                              # ... once heard saying words that were not for the agent
    assert vp.judge(alike, None, 3000)["label"] == "other"
    assert vp.judge(v(1.0, 0.3), None, 3000)["label"] == "caller"      # their own voice is still theirs
    mine_today = v(0.8, 0.0, 0.6)
    vp.learn(mine_today, 0.8)
    for _ in range(3):
        vp.learn(v(0.8, 0.0, 0.6), 0.45)                     # a thin print takes a voice nearer theirs than not ...
    assert len(vp.learned) == 3
    vp.learn(v(0.52, 0.0, 0.85), 0.45)                       # ... and with six voices it wants to be sure
    assert len(vp.learned) == 3
    vp.save(path)

    again = Voiceprint(same=0.5, other=0.3)
    assert again.load(path) and len(again.others) == 1 and len(again.entries) == 6
    assert again.judge(alike, None, 3000)["label"] == "other"
    again.not_theirs(mine_today)                             # their own voice put down as someone else's by mistake
    again.learn(v(0.82, 0.0, 0.57), 0.9)                     # ... is taken back by a sentence surely theirs
    assert len(again.others) == 1
