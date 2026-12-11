"""Work the agent sets going in the background while the call carries on.

The agent on the line is the voice: it listens, talks and picks its moments. Anything that takes longer than a breath
is handed to an executor (a memory service, a model that thinks longer, a search, a coding agent in another window) as
a task. The call does not wait for it:

    the task is on the call's record     started, come back, failed, waiting on the user: each is an entry of the ledger
                                         where it happened, read by the responder and by Jev like every other line
    what is still going is always shown  the bracketed line lists the tasks that are running or need an answer
    the result is told at a moment       chosen by Jev, or in answer to a direct question about task status

An executor is anything with `run(task, tell) -> str`: it returns what came back ("" for nothing) or raises; `tell`
reports how far it has got and asks the user what only they can answer. Being cancelled is how it is stopped. One that
can take more words while it runs has `steer(task, text)` as well.

The responder starts and steers tasks with lines of their own that start with a slash (`action`); such a line is acted
on, kept in the record as the agent's own, and never spoken.
"""
from __future__ import annotations

import asyncio
import pathlib
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from .session import Session

RUNNING, WAITING, DONE, EMPTY, FAILED, STOPPED = "running", "waiting", "done", "empty", "failed", "stopped"
OPEN = (RUNNING, WAITING)            # not finished: the call has something to wait for

PROMPT = (pathlib.Path(__file__).parent / "prompts" / "tasks.md").read_text(encoding="utf-8")
_SHELL = re.compile(
    r"(?i)(?:^|\s)(?:/bin/(?:ba)?sh|/usr/bin/env\s+(?:bash|zsh)|powershell(?:\.exe)?|pwsh(?:\.exe)?|"
    r"cmd(?:\.exe)?|bash|zsh)\s+(?:-lc|-c|/c|--command)\b"
)
_COMMAND = re.compile(
    r"(?i)^(?:running:\s*)?(?:git|rg|grep|find|sed|cat|ls|dir|kubectl|pytest|python(?:3)?|npm|pnpm|"
    r"cargo|go|curl|ssh)\s"
)
_WINDOWS_PATH = re.compile(r"(?i)\b[A-Z]:[\\/][^\s\"'<>|]+")
_POSIX_PATH = re.compile(r"(?<![\w:])/(?:home|Users|tmp|workspace|workspaces|mnt|private)/[^\s\"'<>|]+")
_SPOKEN_FILE = re.compile(
    r"(?i)(?<![\w.-])[\w\u3400-\u9fff][\w\u3400-\u9fff.-]*\."
    r"(?:py|pyi|js|jsx|ts|tsx|json|jsonl|ya?ml|toml|md|txt|log|html|css|sh|mjs|cjs)\b"
)
_STATUS_QUESTION = re.compile(
    r"(?i)(?:进度|状态|做到哪|做到什么|到哪一步|发现.{0,8}到哪|进展.{0,8}到哪|"
    r"(?:做完|做好|完成|弄好|翻好|查好)(?:了)?(?:没有|没|吗|吧)|"
    r"好了(?:没有|没|吗|吧)|具体.{0,6}(?:到哪|到什么).{0,4}(?:步|阶段)|"
    r"现在.{0,5}(?:干什么|做什么|做啥|干嘛)|任务.{0,5}(?:怎么样|咋样|进展)|"
    r"(?:你|他|它|助手|编程助手).{0,5}(?:在|正在).{0,5}(?:看|念|读|查|做|弄|干).{0,8}(?:什么|哪)|"
    r"(?:他|助手|编程助手).{0,8}(?:怎么说|说了什么|有什么消息)|"
    r"\b(?:status|progress|how(?:'s| is).{0,12}going|where.{0,12}(?:up to|at)|what.{0,12}(?:doing|working on)|"
    r"(?:is|are).{0,18}(?:done|finished|complete))\b)"
)

_ZH_PROGRESS = {
    "running the relevant tests": "运行相关测试",
    "searching the relevant code": "搜索相关代码",
    "reviewing the relevant files": "查看相关文件",
    "checking code changes and history": "核对代码变更",
    "checking service state": "检查服务状态",
    "working through the task": "继续处理任务",
}
_GENERIC_PROGRESS = "working through the task"
_TOOL_LABEL_PROGRESS = re.compile(r"(?i)^(?:using|calling|invoking)\s+[a-z0-9_.:/-]+$")
_TASK_DONE_CLAIM = re.compile(
    r"(?i)^\s*(?:done\b|finished\b|completed\b|all done\b|everything is (?:done|complete|finished)\b|"
    r"(?:the )?(?:task|requested work|requested changes|implementation)\s+(?:is\s+)?"
    r"(?:done|complete|completed|finished|ready)\b|"
    r"(?:任务|工作|需求|修改)(?:已经|已)?(?:全部)?(?:完成|做完|搞定|结束))"
)


@dataclass
class Task:
    id: int              # 1, 2, ... within the call: what the responder calls it
    kind: str            # the executor's name: "memory", "think", "search", "agent", ...
    about: str           # what to do, in the words it was given
    started: float       # seconds into the call
    status: str = RUNNING
    ended: float | None = None
    progress: str = ""   # the last thing it reported
    question: str = ""   # what it is waiting on the user for
    result: str = ""     # what came back, or why it failed
    news: bool = False   # it came back or asked something, and no line of the agent's has carried that yet
    given: dict = field(default_factory=dict)   # anything else its starter passed for the executor (Session.start_task)
    steps: list[dict] = field(default_factory=list)  # observed Harness activities or an explicit plan snapshot
    news_at: float | None = None
    report_checked_turn: int = -1
    report_attempted_turn: int = -1
    update: str = ""      # the latest user-facing update from the coding agent, separate from tool activity

    @property
    def open(self) -> bool:
        return self.status in OPEN

    def public(self) -> dict:
        """What a client is told about it (the `task` event)."""
        return {"id": self.id, "kind": self.kind, "about": self.about, "status": self.status, "progress": self.progress,
                "steps": [dict(step) for step in self.steps], "question": self.question, "update": self.update}


class Tell:
    """An executor's line back to the call while its task runs."""

    def __init__(self, session: Session, task: Task):
        self._s, self._t = session, task
        self._answer: asyncio.Future | None = None

    async def progress(self, text: str) -> None:
        """How far it has got, in a few words. Shown to the agent with its next line; nothing is said for it."""
        await self._s._task_progress(self._t, text)

    async def steps(self, summary: str, steps: list[dict]) -> None:
        """An explicit progress snapshot from an executor that has a plan; never inferred from tool calls."""
        await self._s._task_progress(self._t, summary, steps=steps)

    async def activity(self, text: str) -> None:
        """A concrete action the Harness is performing, distinct from a high-level plan step."""
        await self._s._task_activity(self._t, text)

    async def activity_done(self, *, failed: bool = False) -> None:
        """The Harness confirmed its current tool/action has ended."""
        await self._s._task_activity_done(self._t, failed=failed)

    async def update(self, text: str) -> None:
        """A user-facing update from the coding agent, without inferring a new task state from it."""
        await self._s._task_update(self._t, text)

    async def ask(self, question: str) -> str:
        """Something only the user can answer (may I run this, which of the two). The agent asks them at a moment of
        its choosing and passes the answer on; this returns it."""
        mine = self._answer = asyncio.get_running_loop().create_future()     # a new question replaces one still open
        await self._s._task_asks(self._t, question)
        try:
            return await mine
        finally:
            if self._answer is mine:
                self._answer = None
                self._s._task_resumed(self._t)     # answered, or the question fell away (answered somewhere else)

    def answer(self, text: str) -> bool:
        if self._answer is None or self._answer.done():
            return False
        self._answer.set_result(text)
        return True


class Executor(Protocol):
    describe: str        # one sentence for the responder: what this kind of task is for

    async def run(self, task: Task, tell: Tell) -> str:
        """Do it. Returns what came back ("" when nothing did); raises when it failed."""
        ...


class FunctionExecutor:
    """An executor from one async function: `fn(about, tell) -> str`."""

    def __init__(self, fn: Callable[[str, Tell], Awaitable[str]], describe: str):
        self.fn, self.describe = fn, describe

    async def run(self, task: Task, tell: Tell) -> str:
        return await self.fn(task.about, tell)


# ---------------------------------------------------------------------- what the responder writes
_ACTION = re.compile(r"^/(task|tell|stop|reported|任务|告诉|停|停止)(?=$|[ \t:：])[ \t:：]*(.*)$", re.I)   # a model that writes the verb in
                                                                                     # its own language is still obeyed
VERB = {"任务": "task", "告诉": "tell", "停": "stop", "停止": "stop"}
# the same action written as a tool call's argument, which a model trained to call tools sometimes does instead of the
# plain line it was asked for (Claude, 11-23: <parameter name="task">agent: count the files)
_AS_CALL = re.compile(r"""^<parameter\s+name=["'](task|tell|stop)["']\s*>[ \t]*(.*?)(?:</parameter>)?[ \t]*$""", re.I)


def action(line: str) -> tuple[str, str, str] | None:
    """A line of the responder's that is an action, not words: ("task", kind, about), ("tell", number, text) or
    ("stop", number, ""). None for anything else."""
    m = _ACTION.match((line or "").strip()) or _AS_CALL.match((line or "").strip())
    if not m:
        return None
    verb, rest = m.group(1).lower(), m.group(2).strip()
    verb = VERB.get(verb, verb)                    # /任务 agent: ... is a task, not something to say out loud
    head, _, tail = rest.replace("：", ":").partition(":")   # a full-width colon splits the kind just as well
    return verb, head.strip().lower(), tail.strip()


def written(line: str) -> str:
    """An action line as it is kept on the record: the plain form, however the responder wrote it."""
    verb, head, tail = action(line)
    return f"/{verb} {head}" + (f": {tail}" if tail else "")


# ---------------------------------------------------------------------- what the responder and Jev read
def _short(text: str, n: int = 80) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[:n - 1].rstrip() + "…"


def progress_text(text: str, n: int = 160) -> str:
    """Keep task progress useful to the voice without forwarding shell commands or machine-local paths."""
    text = " ".join((text or "").split())
    if not text:
        return ""
    if _TOOL_LABEL_PROGRESS.fullmatch(text):
        return _GENERIC_PROGRESS
    lowered = text.lower()
    if _SHELL.search(text) or _COMMAND.search(text) or any(
            marker in lowered for marker in (" -lc ", " --max-columns ", "git_terminal_prompt", "&&", "kubectl ")):
        if (any(word in lowered for word in ("test suite", "run tests", "test failure"))
                or re.search(r"\b(?:test|tests|pytest|jest|vitest)\b", lowered)):
            return "running the relevant tests"
        if any(word in lowered for word in ("rg ", "grep ", "search", "find ")):
            return "searching the relevant code"
        if any(word in lowered for word in ("sed ", "cat ", "get-content", "reading ")):
            return "reviewing the relevant files"
        if any(word in lowered for word in ("git ", "git_terminal_prompt")):
            return "checking code changes and history"
        if "kubectl " in lowered:
            return "checking service state"
        return "working through the task"

    def basename(match: re.Match) -> str:
        raw = match.group(0)
        value = raw.rstrip(".,;:)")
        suffix = raw[len(value):]
        return pathlib.PurePosixPath(value.replace("\\", "/")).name + suffix

    text = _WINDOWS_PATH.sub(basename, text)
    text = _POSIX_PATH.sub(basename, text)
    return _short(text, n)


def spoken_update(text: str, limit: int = 240) -> str:
    """Keep short narration, leaving code, filenames and local paths out of speech."""
    text = re.sub(r"```[\s\S]*?(?:```|$)", "", text or "")
    rows = []
    for row in text.splitlines():
        if row.lstrip().startswith("/"):
            continue
        row = re.sub(r"`[^`\n]*`", "", row)
        row = _WINDOWS_PATH.sub("相关文件", row)
        row = _POSIX_PATH.sub("相关文件", row)
        row = _SPOKEN_FILE.sub("相关文件", row)
        rows.append(progress_text(row, limit))
    return _short(" ".join(row for row in rows if row and row != _GENERIC_PROGRESS), limit)


def _spoken_activity(text: str, language: str) -> str:
    """Turn tool-level actions into a useful spoken phase without reading out filenames."""
    value = progress_text(text, 120)
    if not value:
        return ""
    lowered = value.lower()
    chinese = (language or "").lower().startswith("zh")
    if chinese and value in _ZH_PROGRESS:
        return _ZH_PROGRESS[value]
    choices = (
        (("reading ", "read ", "reviewing ", "review ", "inspecting ", "inspect "),
         ("查看相关资料", "reviewing the relevant material")),
        (("editing ", "edit ", "writing ", "write ", "patching ", "patch "),
         ("修改相关内容", "updating the relevant files")),
        (("running ", "run ", "testing ", "test "),
         ("运行相关检查", "running the relevant checks")),
        (("searching ", "search ", "finding ", "find "),
         ("搜索相关内容", "searching the relevant code")),
        (("checking ", "check ", "validating ", "validate "),
         ("核对当前结果", "checking the current result")),
        (("exporting ", "export ", "generating ", "generate "),
         ("整理并导出结果", "preparing and exporting the result")),
    )
    for prefixes, labels in choices:
        if lowered.startswith(prefixes):
            if "test" in lowered or "regression" in lowered:
                return "运行相关测试" if chinese else "running the relevant tests"
            return labels[0] if chinese else labels[1]
    if chinese:
        return value if re.search(r"[\u3400-\u9fff]", value) else ""
    return value


def status_targets(words: str, tasks: list[Task]) -> list[Task]:
    """The tasks a clear status question can refer to: open work or news not yet carried to the user."""
    if not _STATUS_QUESTION.search(words or ""):
        return []
    # Nothing going and nothing untold: the words are about something else ("the status of the deploy"), and the
    # reply is the model's to write, with the told results in front of it.
    return [task for task in tasks if task.open or task.news][-3:]


def status_answer(words: str, tasks: list[Task], language: str = "en") -> str | None:
    """Answer a clear status question from recorded task state, never from a model's guess."""
    current = status_targets(words, tasks)
    if not current:
        return None

    chinese = (language or "").lower().startswith("zh")

    answers = []
    for task in current[-3:]:
        if task.status == RUNNING:
            goal = progress_text(task.about, 100)
            if goal == _GENERIC_PROGRESS:
                goal = ""
            if chinese and goal and not re.search(r"[\u3400-\u9fff]", goal):
                goal = ""
            update = spoken_update(task.update)
            if task.open and _TASK_DONE_CLAIM.match(update):
                update = ""                       # a narrative cannot override the executor's running state
            if update:
                recent = spoken_update(task.update)
                if chinese:
                    opening = f"还没完成，目标是{goal}。" if goal else "还没完成。"
                    answers.append(f"{opening}编程助手最近汇报：{recent}")
                else:
                    opening = f"It is not finished yet. The task is to {goal}." if goal else "It is not finished yet."
                    answers.append(f"{opening} The coding agent's latest update: {recent}")
                continue
            completed = list(dict.fromkeys(
                step["text"] for step in task.steps
                if step.get("status") == "completed" and step["text"] != _GENERIC_PROGRESS
            ))[-3:]
            active = next((step["text"] for step in reversed(task.steps)
                           if step.get("status") == "in_progress" and step["text"] != _GENERIC_PROGRESS), "")
            blocked = next((step["text"] for step in reversed(task.steps)
                            if step.get("status") == "blocked" and step["text"] != _GENERIC_PROGRESS), "")
            if chinese:
                active = _spoken_activity(active, language)
                completed = [_spoken_activity(item, language) for item in completed]
                completed = list(dict.fromkeys(item for item in completed if item))
                blocked = _spoken_activity(blocked, language)
                progress = _spoken_activity(task.progress, language)
                opening = f"还没完成，目标是{goal}。" if goal else "还没完成。"
                done = f"已完成{'、'.join(completed)}。" if completed else ""
                if blocked:
                    answers.append(f"{opening}{done}目前卡在{blocked}。")
                elif active:
                    answers.append(f"{opening}{done}现在在{active}。")
                elif task.progress == _GENERIC_PROGRESS:
                    if completed:
                        answers.append(f"{opening}{done}编程助手还没有报告新的当前步骤。")
                    else:
                        answers.append(f"{opening}编程助手目前只报告仍在处理，没有提供具体步骤。")
                elif progress:
                    answers.append(f"{opening}{done}最新进度是：{progress}。")
                elif completed:
                    answers.append(f"{opening}{done}还没有收到新的当前步骤。")
                else:
                    answers.append(f"{opening}编程助手还没有回报具体进度。")
            else:
                opening = f"It is not finished yet. The task is to {goal}." if goal else "It is not finished yet."
                done = ", ".join(filter(None, (_spoken_activity(item, language) for item in completed)))
                if blocked:
                    answers.append(f"{opening} It is blocked on {_spoken_activity(blocked, language)}.")
                elif active:
                    answers.append(f"{opening}{' Completed: ' + done + '.' if done else ''} Now {_spoken_activity(active, language)}.")
                elif completed:
                    answers.append(f"{opening} Completed: {done}. No newer current step has been reported.")
                elif task.progress and task.progress != _GENERIC_PROGRESS:
                    answers.append(f"{opening} Latest progress: {_spoken_activity(task.progress, language)}.")
                else:
                    answers.append(f"{opening} The coding agent has not reported a specific step yet.")
        elif task.status == WAITING:
            question = progress_text(task.question, 200) or "a decision"
            answers.append(f"任务在等你确认：{question}。" if chinese else f"It is waiting for your answer: {question}.")
        elif task.status == DONE:
            result = spoken_update(task.result)
            if chinese:
                answers.append(f"已经完成。结果是：{result}" if result else "已经完成。")
            else:
                answers.append(f"It is finished. The result is: {result}" if result else "It is finished.")
        elif task.status == FAILED:
            result = spoken_update(task.result)
            answers.append((f"任务失败了。{result}" if chinese else f"The task failed. {result}").strip())
        elif task.status == EMPTY:
            answers.append("任务结束了，但没有返回结果。" if chinese else "It finished without returning a result.")
        else:
            answers.append("任务已停止。" if chinese else "It was stopped.")
    return " ".join(answers)


def progress_steps(steps: list[dict]) -> list[dict]:
    """Keep a bounded, display-safe snapshot using only states the executor explicitly reported."""
    if not isinstance(steps, (list, tuple)):
        return []
    out = []
    for step in steps:
        if not isinstance(step, dict):
            continue
        text = progress_text(str(step.get("text") or ""))
        status = step.get("status")
        if text and text != _GENERIC_PROGRESS and status in ("pending", "in_progress", "completed", "blocked"):
            out.append({"text": text, "status": status})
    return out[-12:]


def activity(steps: list[dict], text: str) -> list[dict]:
    """Append a Harness-observed action without inventing planned work or completion."""
    text = progress_text(text)
    if not text or text == _GENERIC_PROGRESS:
        return steps
    updated = [dict(step) for step in steps]
    if updated and updated[-1]["text"] == text:
        if updated[-1]["status"] == "completed":
            updated[-1]["status"] = "in_progress"
        return updated
    for step in reversed(updated):
        if step["status"] == "in_progress":
            step["status"] = "completed"   # a new observed action supersedes the previous active one
            break
    updated.append({"text": text, "status": "in_progress"})
    return updated[-12:]


def activity_done(steps: list[dict], *, failed: bool = False) -> list[dict]:
    """Mark only the latest explicitly active Harness action complete."""
    updated = [dict(step) for step in steps]
    for step in reversed(updated):
        if step["status"] == "in_progress":
            step["status"] = "blocked" if failed else "completed"
            break
    return updated


def entry(task: Task, limit: int = 1200) -> str:
    """The task's line on the call's record for what has just happened to it."""
    head = f"background task {task.id}"
    what = f"{task.kind}: {_short(task.about, 160)}"
    if task.status == RUNNING:
        return f"({head} started · {what})"
    if task.status == WAITING:
        return f"({head} is waiting on the user · {what} · it asks: {task.question})"
    if task.status == DONE:
        result = task.result if len(task.result) <= limit else task.result[:limit].rstrip() + " …"
        return f"({head} has come back · {what}\n{result})"
    if task.status == EMPTY:
        return f"({head} came back with nothing · {what})"
    if task.status == FAILED:
        return f"({head} failed · {what} · {_short(task.result, 200)})"
    return f"({head} was stopped · {what})"


def line(tasks: list[Task], clock: float, news: bool = True) -> str:
    """The tasks worth a place in the bracketed line: the ones still going, and — when `news` — the ones whose result is
    not told yet."""
    out = []
    for t in tasks:
        name = f'{t.id} {t.kind} "{_short(t.about)}"'
        if t.status == RUNNING:
            steps = ("; steps: " + "; ".join(
                f'{"[x]" if step["status"] == "completed" else "[>]" if step["status"] == "in_progress" else "[ ]" if step["status"] == "pending" else "[!]"} {_short(step["text"], 100)}'
                for step in t.steps[-6:])) if t.steps else ""
            out.append(f"{name} running {max(0, clock - t.started):.0f} s"
                       + (f', so far: "{_short(t.progress)}"' if t.progress else "") + steps
                       + (f', agent update: "{_short(t.update, 180)}"' if t.update else ""))
        elif t.status == WAITING:
            out.append(f'{name} waits on their answer: "{_short(t.question, 160)}"' + (", not asked yet" if t.news else ""))
        elif t.news and news:
            came = {DONE: "has come back", EMPTY: "came back with nothing", FAILED: "failed"}.get(t.status, t.status)
            out.append(f"{name} {came}, not told yet")
        elif t.news:                              # a line about something else: the truth of where it stands, no more
            out.append(f"{name} has finished; its result is not in front of you yet and you will tell it next, so do "
                       "not say it is still running and do not guess what it found")
    return "; ".join(out)


def prompt(executors: dict[str, Executor]) -> str:
    """What the system prompt says about tasks, for the kinds this call has."""
    kinds = "\n".join(f"- {name}: {getattr(e, 'describe', '') or name}" for name, e in executors.items())
    return PROMPT.format(kinds=kinds)
