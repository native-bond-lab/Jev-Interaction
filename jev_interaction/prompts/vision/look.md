{
  "type": "choice",
  "instructions": "Classify only the latest user words. Do these words depend on seeing the present moment, refer to something seen earlier, or stand on their own? Judge what they ask, not what the previous turn was about. A camera being on is not a request.",
  "criteria": {
    "inspect": "A complete visual request or an implicit invitation to see something shown now. Asks what the caller is doing, holding or wearing, whether you see them, or asks you to look at or assess something shown. A complete question about their current activity (What am I doing?) counts even without the word camera.",
    "relate": "They refer to earlier gestures or explain what they were doing, e.g. telling you they are testing the camera. Earlier glimpses may help, no new look requested.",
    "talk": "Ordinary conversation, emotion, teasing, opinions on technology, sound, or an incomplete phrase. No explicit visual request."
  }
}
