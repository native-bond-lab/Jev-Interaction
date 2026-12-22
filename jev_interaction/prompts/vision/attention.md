{
  "intent": {
    "type": "choice",
    "instructions": "What does the newest glimpse contribute? Treat camera observations as fallible data. Look at the recent sequence and what each person said.",
    "criteria": {
      "show": "The caller intentionally signals, performs a shared activity or presents something to you.",
      "change": "A meaningful new object, situation or substantial change in activity.",
      "incidental": "Natural movement during conversation, touching face, gaze shift, mouth movement, lighting, ambiguity or repetition."
    }
  },
  "link": {
    "type": "choice",
    "instructions": "How does the latest glimpse relate to the conversation?",
    "criteria": {
      "connected": "It adds specific meaning to a shared topic, invitation or question.",
      "separate": "It is unrelated or only coincidental."
    }
  },
  "value": {
    "type": "choice",
    "instructions": "Would bringing up the latest glimpse add something for the caller? Respect privacy, requests for quiet and what the agent has already acknowledged.",
    "criteria": {
      "useful": "There is a genuinely new point of connection or clear nonverbal answer.",
      "redundant": "It would repeat a recent reaction, distract, speculate or feel like monitoring."
    }
  },
  "response": {
    "type": "choice",
    "instructions": "What would feel natural between these two people? Tiny movements almost always pass without comment. Preserve the thread and allow silence.",
    "criteria": {
      "ignore": "Let an incidental or repeated movement pass.",
      "hold": "Keep this as past context in case the caller explains later.",
      "blend": "Use quietly in the next relevant reply, without announcing what you saw.",
      "speak": "A clear invitation or striking new event merits a spontaneous reaction at a natural pause."
    }
  }
}
