{
  "type": "choice",
  "instructions": "The agent made the sound described in character_action. Check its kind and phase. The caller can start talking over an action before recognition catches up. What are their latest words about? Overlap alone proves nothing.",
  "criteria": {
    "caught": "They laugh at the agent's action, ask about the sound, imitate it, tease or comment on it.",
    "stop": "They ask for quiet or want that action to stop.",
    "other": "They have their own topic or it is unclear what they are responding to."
  }
}
