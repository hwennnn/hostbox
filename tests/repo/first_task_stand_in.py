"""hostbox and ssh for scripts/first-task.py: logs each call, answers MCP on stdio."""

import json
import os
import re
import sys

REFUSED = {"code": "start_failed", "message": "hba_standin", "operationId": "op_1"}


def answer(name: str, args: dict, files: dict, fail: str) -> dict:
    said = {
        "create_machine": {"id": f"m-{args.get('name')}", "state": "running"},
        "get_operation": {"id": "op_1", "machineId": "m-made"},
        "read_file": {"guestOutput": {"content": files.get(args.get("path"), "")}},
    }.get(name, {})
    if name == "exec":
        written, path = args["cmd"].split(" && ")[0][5:].split(" > ")
        files[path] = written + "\n" if fail != "read" else "other\n"
        said = {"guestOutput": {"stdout": written + "\n"}}
    if name == "desktop_screenshot":
        return {"type": "image", "data": "iVBORw0KGgo=", "mimeType": "image/png"}
    return {"type": "text", "text": json.dumps(said)}


def main() -> None:
    program, argv, fail = sys.argv[1], sys.argv[2:], os.environ["STAND_IN_FAIL"]
    log = open(os.environ["STAND_IN_LOG"], "a+", buffering=1)
    log.write(" ".join([program, *argv]) + "\n")
    if program == "ssh" and fail == "install" and "install.sh" in argv[-1]:
        sys.exit(print("me@host.example: Permission denied", file=sys.stderr) or 255)
    if program == "ssh" and fail == "build" and "template build" in argv[-1]:
        sys.exit(print("hostbox: template build needs Docker", file=sys.stderr) or 1)
    if program == "ssh" and argv[-1].endswith("token ls --json"):
        said = log.seek(0) or log.read()
        names = ["paired-old"] + ["paired-new"] * ("hostbox connect" in said)
        tokens = names + re.findall(r"token create (\S+)", said)
        print(json.dumps({"tokens": [{"name": x} for x in tokens]}))
    if argv[:2] == ["token", "create"]:
        print(json.dumps({"name": argv[2], "token": "hba_standin"}))
    files, refuses = {}, {"start_failed": "create_machine"}.get(fail, fail)
    for line in sys.stdin if argv[:1] == ["mcp"] else ():
        asked = json.loads(line)
        params = asked.get("params", {})
        name, args = params.get("name", asked["method"]), params.get("arguments", {})
        log.write(f"mcp {name} {json.dumps(args)}\n")
        if name == "exec" and fail == "die":
            sys.exit(1)
        said = answer(name, args, files, fail)
        if name == refuses:
            said["text"] = json.dumps(REFUSED if refuses != fail else {"code": "x"})
        result = {"content": [said], "isError": name == refuses}
        if "id" in asked:
            print(json.dumps({"jsonrpc": "2.0", "id": asked["id"], "result": result}))
            sys.stdout.flush()


if __name__ == "__main__":
    main()
