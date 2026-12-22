{
  "type": "choice",
  "instructions": "Use agent_last_line and visual_response. Has the caller given the agent a natural opening now? A nonverbal answer can complete their turn. If they asked for quiet, are busy, still showing something or need time to answer, wait.",
  "criteria": {
    "ours": "The gesture completes an answer or clearly invites a reaction to something shared now.",
    "theirs": "They still have the floor. A reaction would interrupt or put pressure on them."
  }
}
