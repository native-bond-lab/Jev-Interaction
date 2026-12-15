"""The `jev-interaction` command.

    jev-interaction serve [--host 127.0.0.1] [--port 8080] [--preset recommended] [--home .]
    jev-interaction init [--reference global|china]   write .env (empty, or a reference setup's values) and profiles/
    jev-interaction replay runs/*.jsonl --purpose floor [--edit my_questions.py]
    jev-interaction connect claude-code [--cwd .]     Claude Code's side of voice interaction: started by its plugin,
                                                      not by hand (docs/harness.md)
"""
from __future__ import annotations

import argparse
import os
import pathlib
import sys


def _serve(a: argparse.Namespace) -> int:
    try:
        import uvicorn
    except ImportError:
        print('The server needs its extras:  pip install "jev-interaction[server]"', file=sys.stderr)
        return 1
    if a.home:
        os.environ["JEV_HOME"] = str(pathlib.Path(a.home).resolve())
    if a.preset:
        os.environ["JEV_PRESET"] = a.preset
    os.environ["JEV_SERVE_PORT"] = str(a.port)
    from jev_interaction.server import paths
    if not paths.env_file().exists():
        print(f"No .env in {paths.home()} yet: the page walks you through the providers and keys.")
    print(f"Jev-Interaction on http://{'localhost' if a.host in ('127.0.0.1', '0.0.0.0') else a.host}:{a.port}")
    uvicorn.run("jev_interaction.server.app:app", host=a.host, port=a.port, log_level="warning" if a.quiet else "info")
    return 0


def _init(a: argparse.Namespace) -> int:
    from jev_interaction.server import paths, settings
    home = pathlib.Path(a.home or os.getcwd()).resolve()
    os.environ["JEV_HOME"] = str(home)
    env = paths.env_file()
    if env.exists():
        print(f"{env} already exists; leaving it alone.")
    else:
        t = settings.TEMPLATES[a.reference] if a.reference else {}
        keys = sorted(settings.SECRETS)
        body = ["# Jev-Interaction settings. Fill them in here, or follow the setup steps on the page."]
        body += [f"{k}=" for k in keys] + [f"{k}={v}" for k, v in t.items()]
        env.write_text("\n".join(body) + "\n", encoding="utf-8")
        env.chmod(0o600)
        print(f"Wrote {env}")
    (home / "profiles").mkdir(exist_ok=True)
    print(f"Your own personas go in {home / 'profiles'} (copy one from {paths.PACKAGE / 'profiles'} to start).")
    return 0


def _voiceprint(a: argparse.Namespace) -> int:
    """Read aloud for a few seconds: the print (embeddings, never the audio) is kept in the home folder."""
    import pathlib
    import time
    home = pathlib.Path(a.home or os.getenv("JEV_HOME") or pathlib.Path.home() / ".jev-interaction")
    path = home / "voiceprint.npz"
    if a.forget:
        path.unlink(missing_ok=True)
        print("Forgotten.")
        return 0
    try:
        import miniaudio
    except ImportError:
        print('Needs the microphone: pip install "jev-interaction[local]"')
        return 1
    from jev_interaction.adapters import registry
    from jev_interaction.local import device
    from jev_interaction.utterance import frame_db
    from jev_interaction.voiceprint import MIN_ENROLL, Voiceprint, voiced_parts
    embedder = registry.create("voiceprint", registry.selected("voiceprint") or "sherpa")
    if embedder is None:
        print('No speaker model: pip install "jev-interaction[speaker]"')
        return 1
    embedder.warm()
    print("Loading the speaker model...", flush=True)
    while not embedder.ready and not embedder.error:
        time.sleep(0.2)
    if not embedder.ready:
        print(f"The speaker model did not load: {embedder.error}")
        return 1
    heard = bytearray()

    def microphone():
        while True:
            heard.extend((yield))

    mic = microphone()
    next(mic)
    capture = miniaudio.CaptureDevice(input_format=miniaudio.SampleFormat.SIGNED16, nchannels=1, sample_rate=16000,
                                      buffersize_msec=100, device_id=device("capture", a.mic))
    print(f"Talk as you would to it, anything at all, in the languages you use, until it has heard {a.seconds:.0f} "
          "seconds of your voice (pauses do not count). Go.", flush=True)
    capture.start(mic)
    started, seconds = time.monotonic(), 0.0
    while seconds < a.seconds and time.monotonic() - started < max(60.0, a.seconds * 5):
        time.sleep(0.5)                           # it used to stop after twelve seconds by the clock: talking as people
        seconds = voiced_parts(bytes(heard))[2]   # do, with pauses, that held five of voice, and nothing was kept
        level = frame_db(bytes(heard[-6400:])) if heard else -120.0
        print(f"\r  {min(seconds, a.seconds):4.1f} / {a.seconds:.0f} s   level {level:6.1f} dB ", end="", flush=True)
        if time.monotonic() - started > 3 and frame_db(bytes(heard)) < -90:   # digital silence: not a quiet room
            names = ", ".join(d["name"] for d in miniaudio.Devices().get_captures())
            print("\nThe microphone gives pure silence. Either this terminal has no permission for it (System Settings > "
                  "Privacy & Security > Microphone), or the system input is one that is not live.\n"
                  f"Inputs here: {names}\nPick one with --mic, e.g.  jev-interaction voiceprint --mic MacBook")
            capture.close()
            return 1
    print()
    capture.close()
    parts, level, seconds = voiced_parts(bytes(heard))
    if seconds < 6 or frame_db(bytes(heard)) < -60:
        print(f"Only {seconds:.0f} s of voice was heard (check the microphone, and its permission for this program). Nothing kept.")
        return 1
    vp = Voiceprint()
    for k, part in enumerate(parts):
        emb = embedder.embed(part)
        if emb is not None:
            vp.add(-1 - k, emb, level)
    if len(vp.entries) < MIN_ENROLL:
        print("Too little voice to tell you by. Nothing kept.")
        return 1
    home.mkdir(parents=True, exist_ok=True)
    vp.save(path)
    agree = min(float(a_[1] @ b_[1]) for a_ in vp.entries for b_ in vp.entries)
    print(f"Kept ({seconds:.0f} s of voice, pieces agree at {agree:.2f}): {path}. Only numbers that describe the voice; no audio.")
    return 0


def no_proxy() -> None:
    """An IPv6 address written in brackets in NO_PROXY (`[::1]`: DeepSeek Harness adds it to what it hands the programs
    it starts) is one the HTTP client cannot read: every client it makes fails, so no call starts. Written bare it
    means the same, and that it reads."""
    for name in ("NO_PROXY", "no_proxy"):
        if name in os.environ:
            hosts = [h.strip() for h in os.environ[name].split(",")]
            hosts = [h[1:-1] if h.startswith("[") and h.endswith("]") else h for h in hosts]
            os.environ[name] = ",".join(dict.fromkeys(hosts))


def main(argv: list[str] | None = None) -> int:
    no_proxy()
    ap = argparse.ArgumentParser(prog="jev-interaction", description="Full-duplex voice calls, turn-taking judged by Jev.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve", help="run the call server and its page")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=int(os.getenv("PORT", "8080")))
    s.add_argument("--preset", help="recommended | tested | default (overrides JEV_PRESET)")
    s.add_argument("--home", help="working folder for .env, runs/ and profiles/ (default: here)")
    s.add_argument("--quiet", action="store_true")
    s.set_defaults(run=_serve)
    i = sub.add_parser("init", help="write a .env template and a profiles/ folder")
    i.add_argument("--reference", choices=["global", "china"], help="start from a reference setup (what we run / mainland China)")
    i.add_argument("--home")
    i.set_defaults(run=_init)
    r = sub.add_parser("replay", help="re-ask the decisions recorded in call logs, as asked or reworded")
    from jev_interaction import replay as R
    R.add_arguments(r)
    r.set_defaults(run=lambda a: __import__("asyncio").run(R.run(a)))
    v = sub.add_parser("voiceprint", help="keep your voice on this machine, so the desk companion answers only you")
    v.add_argument("--seconds", type=float, default=12.0, help="how long to listen (default 12)")
    v.add_argument("--mic", default=os.getenv("JEV_LOCAL_MIC") or "", help="a part of the microphone's name (default: the system input)")
    v.add_argument("--home")
    v.add_argument("--forget", action="store_true", help="delete the kept print")
    v.set_defaults(run=_voiceprint)
    c = sub.add_parser("connect", help="a harness's side of voice interaction (an MCP server on stdio), started by its plugin")
    c.add_argument("harness", choices=["claude-code"])
    c.add_argument("--hub", help="a call server's hub to join as it is (a test); by default one is found or started")
    c.add_argument("--cwd", help="the project folder of the harness's session")
    c.set_defaults(run=lambda a: __import__("jev_interaction.connectors.claude_code", fromlist=["main"]).main(a.hub, a.cwd))
    g = sub.add_parser("agent", help="voice interaction for a coding agent that only runs commands: listen, say, setup, stop")
    g.add_argument("tool", choices=["listen", "say", "setup", "stop", "serve"])
    g.add_argument("words", nargs="*", help='say: what to tell the user; setup: NAME=value ...')
    g.add_argument("--task", help="say: the number of the task this answers, as listen gave it")
    g.add_argument("--cwd", help="the project folder of the agent's session (default: where the command runs)")
    g.add_argument("--wait", type=float, default=0, help="listen: give up after this many seconds (default: wait until asked)")
    g.set_defaults(run=lambda a: __import__("jev_interaction.connectors.agent", fromlist=["main"]).main(a))
    a = ap.parse_args(argv)
    return a.run(a)


if __name__ == "__main__":
    sys.exit(main())
