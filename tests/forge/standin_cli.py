"""A scripted stand-in for the Claude Code CLI: reads a JSON script, makes the scripted calls through the
proxy with the job token, applies the scripted edits to the working directory, and prints its summary.

script = {"reproduce": step, "build": [step, ...]}; step = {"calls": n, "edits": {path: text | null},
"summary": text, "exit": code}. The attempt number picks the step (the last one repeats).
"""

import json
import os
import sys
import urllib.error
import urllib.request

script = json.load(open(sys.argv[1]))
stage, attempt = os.environ["FORGE_STAGE"], int(os.environ["FORGE_ATTEMPT"])
steps = script.get(stage)
step = steps if isinstance(steps, dict) else steps[min(attempt, len(steps)) - 1]
sys.stdin.read()
for _ in range(step.get("calls", 1)):
    body = json.dumps({"model": "claude-sonnet-5-5", "max_tokens": step.get("max_tokens", 100),
                       "messages": [{"role": "user", "content": "hi"}]}).encode()
    request = urllib.request.Request(
        os.environ["ANTHROPIC_BASE_URL"] + "/v1/messages", data=body,
        headers={"Authorization": "Bearer " + os.environ["ANTHROPIC_AUTH_TOKEN"],
                 "Content-Type": "application/json", "anthropic-version": "2023-06-01"})
    try:
        urllib.request.urlopen(request).read()
    except urllib.error.HTTPError:
        sys.exit(1)
for name, text in step.get("edits", {}).items():
    if text is None:
        os.remove(name)
    else:
        os.makedirs(os.path.dirname(name) or ".", exist_ok=True)
        open(name, "w").write(text)
if step.get("dump_env"):
    json.dump(dict(os.environ), open(step["dump_env"], "w"))
print(step.get("summary", "done") + (" " + os.environ["ANTHROPIC_AUTH_TOKEN"] if step.get("echo_token") else ""))
sys.exit(step.get("exit", 0))
