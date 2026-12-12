"""The fixed replies to voice commands, and the notes sent with them to the local language model. Fixed
text, because after its first use Home Assistant has its speech cached, so it plays at once."""

# Replies to a quick voice question, one picked at random. The answer's spoken line follows as soon as
# Claude has written it. Keep them short: the answer waits for the satellite to finish
ACKNOWLEDGEMENTS = [
    "On it.",
    "Will do, sir.",
    "I'll get onto it, sir.",
    "Right away, sir.",
    "Leave it with me.",
    "Checking now, sir.",
    "One moment, sir."
]

# Said while the satellite gets ready to ask which project a question is about
HOLD_ON = "Hold on."

# Said, and sent to the local language model, when a question would go to Claude while local only is on
LOCAL_ONLY = "Local only is on, so Claude wasn't asked."
LOCAL_NOTE = "Nothing was sent to Claude, because it is switched off. Answer the question yourself instead of saying this."

# Said when a plugin's voice action fails
PLUGIN_FAILED = "Sorry, that didn't work."

# Sent to the local language model with the reply to a queued question, never spoken. Without them it
# often fetched Claude's answer or asked again straight after, then answered itself over Claude.
QUICK_NOTE = ("Claude has the question and will say its answer aloud by itself in a moment. "
              "Say only the speech above, then stop: no other tools.")
THINK_NOTE = ("Claude has the question and will say its answer aloud by itself once it has thought it over. "
              "Say only the speech above, then stop: no other tools.")


def spoken_list(items: list[str], last: str = "and") -> str:
    """"a", "a and b", "a, b and c"; or with last="or", "a, b or c"."""
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + f" {last} " + items[-1]

# Sent to the local language model with what one of its tools returned, which is text to answer from
TOOL_NOTE = ("That is for you to answer from, not to read out. Answer what the user asked from it, briefly and "
             "in plain speech, without lists or markdown.")
TOOL_FAILED_NOTE = "Tell the user briefly that it didn't work, and why."
# Sent instead when the tool is destructive: the satellite asks for a yes once the model has spoken
CONFIRM_NOTE = ("Nothing has been done yet. The satellite will ask the user to confirm it once you've spoken, and it's "
                "done only if they say yes to that question, which you won't hear. Say only the speech above, then "
                "stop: no other tools, and never say it was done.")