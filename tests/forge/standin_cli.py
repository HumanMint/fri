"""A scripted stand-in for the Claude Code CLI: reads a JSON script, makes the scripted calls through the
proxy with the job token, applies the scripted edits to the working directory, and prints its summary.

script = {"reproduce": step, "build": [step, ...]}; step = {"calls": n, "edits": {path: text | null},
"summary": text, "exit": code}. The attempt number picks the step (the last one repeats).
"""

import http.client
import json
import os
import socket
import sys
import urllib.parse

script = json.load(open(sys.argv[1]))
stage, attempt = os.environ["FORGE_STAGE"], int(os.environ["FORGE_ATTEMPT"])
steps = script.get(stage)
step = steps if isinstance(steps, dict) else steps[min(attempt, len(steps)) - 1]
sys.stdin.read()


class Connection(http.client.HTTPConnection):
    """Over the test proxy's Unix socket when STANDIN_SOCKET is set (the offline check denies TCP)."""

    def connect(self):
        if os.environ.get("STANDIN_SOCKET"):
            self.sock = socket.socket(socket.AF_UNIX)
            self.sock.connect(os.environ["STANDIN_SOCKET"])
        else:
            super().connect()


base = urllib.parse.urlsplit(os.environ["ANTHROPIC_BASE_URL"])
for _ in range(step.get("calls", 1)):
    body = json.dumps({"model": "claude-sonnet-5-5", "max_tokens": step.get("max_tokens", 100),
                       "messages": [{"role": "user", "content": "hi"}], **step.get("body_extra", {})})
    connection = Connection(base.netloc)
    connection.request("POST", base.path + "/v1/messages" + step.get("query", ""), body, {
        "Authorization": "Bearer " + os.environ["ANTHROPIC_AUTH_TOKEN"],
        "Content-Type": "application/json", "anthropic-version": "2023-06-01"})
    reply = connection.getresponse()
    reply.read()
    if reply.status >= 300 and not step.get("tolerate"):
        sys.exit(1)
if step.get("home_log"):  # what this stage's HOME looked like when the stage began
    json.dump({"home": os.environ["HOME"], "tmpdir": os.environ.get("TMPDIR"),
               "listing": sorted(os.listdir(os.environ["HOME"]))}, open(step["home_log"], "w"))
if step.get("touch_home"):
    open(os.path.join(os.environ["HOME"], step["touch_home"]), "w").write("x")
if step.get("orphan"):  # a grandchild that outlives its parent, and the file that holds its pid
    import subprocess
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    open(step["orphan"], "w").write(str(child.pid))
if step.get("sleep"):
    import time
    time.sleep(step["sleep"])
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
