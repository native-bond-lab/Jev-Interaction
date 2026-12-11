# Whose voice it is

A desk companion sits in a room with other people in it. Without knowing its owner's voice it answers a colleague who
talks beside them, and their talk wakes it from its quiet.

## It gets to know you on the first call

Nothing to run. The first time voice interaction starts on a machine, the companion says it does not know your voice
yet and asks you to just talk to it for a little while. What you say is answered as usual; once it has heard about
eight seconds of your voice it keeps the print and tells you so. From the next call on it knows you from the first word.

What is kept is `voiceprint.npz` in the home folder (`~/.jev-interaction/`): a few vectors that describe the voice and
how loud it was. No audio is written anywhere. So start it the first time when the voice in the room is yours.

    jev-interaction voiceprint --forget      # forget it: the next call gets to know you again
    jev-interaction voiceprint               # or record it yourself: talk until it has 12 seconds of your voice

The speaker model's runtime comes with `pip install "jev-interaction[local]"` (sherpa-onnx, no torch).

With a kept print, on a call server started for a harness:

- **Waking.** In its quiet, a second of a voice is heard before it wakes; a voice that is clearly someone else's leaves
  it as it was, with nothing said. The words that woke it are still heard: the audio is kept and replayed.
- **Answering and cutting in.** As on any call with a print: words in a voice that is clearly someone else's are not
  answered and do not stop its line.
- **Learning.** The kept entries are never pushed out, and a call adds to the print only a voice it already takes for
  the owner's. Without a kept print the first voice of the call is the caller, as before.

A short or doubtful voice ("unknown") is treated as if there were no print: whether those words were meant for it stays
Jev's question (`elsewhere`, docs/tasks.md).

## It keeps learning

The print is not fixed at the first call. A sentence the agent answered in a voice that is surely yours (similarity 0.60
or more) is kept with the print, the newest twelve, so it follows your voice as it is on other days and other
microphones. And words that were not for the agent, in a voice it did not know as yours, are kept as a voice that is
not yours (the newest 24): someone who sounds like you is then told apart by which is nearer, their voice or yours,
where one line would not separate you. A voice put down as someone else's that later matches a sentence surely yours
is dropped from that list. Still vectors only, never audio; `--forget` forgets all of it.

## The model and its lines

`JEV_VOICEPRINT=sherpa` (the default where sherpa-onnx is installed and speechbrain is not): 3D-Speaker CAM++ for
Chinese and English, 28 MB, downloaded once from the sherpa-onnx releases to `~/.jev-interaction/models/`; about 30 ms
for a clip on a laptop CPU. `JEV_VOICEPRINT=ecapa` is the speechbrain model (`[voiceprint]`, with torch).

Each model has its own cosines. CAM++ is read at 0.50 (theirs) and 0.30 (someone else's). Checked on four synthesized
voices, each kept from two sentences and compared with the others' sentences, whole and their first second: the kept
voice scored 0.47 to 0.62, the others 0.01 to 0.46; 41 of 48 other-voice clips were called someone else's, 7 doubtful,
none the owner's. Synthesized voices are not a room: the lines want checking on real ones.

## Introductions

The first call on a machine is a meeting, so both sides introduce themselves: the agent says who it is and what it is
for, and asks what to call the user. The name is read from the user's own lines by the responder's model and kept
beside the voiceprint in `owner.json` (the name only). From then on the responder and Jev are both told what the user
is called, which also helps tell a colleague calling the user by name from the user talking to the agent. A machine
that already has a voiceprint and no name is asked once, at the next greeting. Delete `owner.json` to be asked again.
