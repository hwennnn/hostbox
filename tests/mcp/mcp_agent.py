import json
import subprocess
import sys
from queue import Queue
from threading import Thread

PATIENCE_SECONDS = 30


class Agent:
    def __init__(self, env, *flags):
        self.process = subprocess.Popen(
            [sys.executable, "-m", "hostbox", "mcp", *flags], env=env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        )  # fmt: skip
        self.lines, self.answers, self.last_id = Queue(), {}, 0
        Thread(target=self.read, daemon=True).start()

    def read(self):
        for line in self.process.stdout:
            self.lines.put(line)
        self.lines.put(None)

    def line(self):
        return self.lines.get(timeout=PATIENCE_SECONDS)

    def write(self, raw):
        self.process.stdin.write(raw + b"\n")
        self.process.stdin.flush()

    def send(self, method, **params):
        self.last_id += 1
        message = {"id": self.last_id, "method": method, "params": params}
        self.write(json.dumps({"jsonrpc": "2.0"} | message).encode())
        return self.last_id

    def answer(self, id):
        while id not in self.answers:
            message = json.loads(self.line())
            self.answers[message["id"]] = message
        return self.answers.pop(id)

    def ask(self, method, **params):
        return self.answer(self.send(method, **params))

    def call(self, tool, /, **arguments):
        result = self.ask("tools/call", name=tool, arguments=arguments)["result"]
        return result["isError"], json.loads(result["content"][0]["text"])

    def tool(self, name, /, **arguments):
        failed, value = self.call(name, **arguments)
        assert not failed, value
        return value

    def refusal(self, name, /, **arguments):
        failed, value = self.call(name, **arguments)
        assert failed, value
        return value

    def tools(self):
        return {t["name"]: t for t in self.ask("tools/list")["result"]["tools"]}

    def close(self):
        self.process.stdin.close()
        self.process.wait(PATIENCE_SECONDS)
        return self.process.returncode
