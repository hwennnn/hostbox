# 11. The desktop

A keystroke arrives in two pieces. The agent has control when the first piece arrives. You take over before the second. Should the desktop receive the keystroke?

You'll feed those two pieces to the same filter hostbox uses. Then you'll take control of a simulated desktop and check that the agent can neither send input nor see the screen while you have control.

**Allow about 14 minutes.** You'll need chapters [2](/hostbox/guide/02-what-a-container-is/) and [5](/hostbox/guide/05-talking-to-a-guest/), a fresh Bash with the setup from [chapter 1](/hostbox/guide/01-one-machines-life/#try-it), `jq`, `uuidgen`, `xxd` and `curl` 7.82 or newer. No Linux lab required. Use [`hostbox-lab`](/hostbox/guide/01-one-machines-life/#which-hostbox-will-a-command-reach) for lab commands. Plain `hostbox` can reach a real host. [Glossary](/hostbox/guide/glossary/)

## What can go wrong during a handoff?

An agent is filling in a form in a browser. The site asks for a passkey, so a person has to step in. Now two parties share one mouse, one keyboard, and one screen:

| Moment | What can go wrong |
|---|---|
| The person clicks "Password" | The agent is still typing, into the same field |
| The person types a password | The agent takes a screenshot and has it |
| The person closes the laptop and walks off | Nobody has the controls, and the agent waits for ever |
| The agent asks "may I act?", hears yes, then acts | The person took over in between |

You could ask both sides to be polite. A program that sends keys straight to the screen has never heard of your rule.

## Filtering screen updates and keyboard input

**There is no monitor.** On Linux, programs draw by talking to a *display server*. One kind, `Xvnc`, keeps the picture in memory and offers it over a protocol called RFB, the one VNC uses ([RFC 6143](https://www.rfc-editor.org/rfc/rfc6143)). A viewer connects, and the talk is short:

| The viewer says | First byte | Is it input? |
|---|---|---|
| Send me the parts that are new | 3 | No |
| This key went down (or up) | 4 | Yes |
| The mouse is here, with this button | 5 | Yes |
| Here is my clipboard | 6 | Yes |

So "watching" and "controlling" are the same connection. The difference is which messages you let through.

**A relay that reads can enforce.** If every viewer goes through one program, and that program understands the messages, it can drop types 4, 5, and 6 (and two rarer ones) from anyone who doesn't hold control. This is stronger than a view-only button in the page. A page can be changed by whoever runs it.

**The relay must be the only door.** If a command in the machine can reach the display directly, the rule is a suggestion. File permissions close that door: the display runs as a user named `desktop`, and commands run as another, `agent`.

## Try it: filter the keys yourself

hostbox's filter is [80 lines of plain Python](https://github.com/hwennnn/hostbox/blob/main/hostbox/desktop/rfb.py), with no network in it. Save this as `rfb_try.py` in the directory printed by the chapter 1 setup:

```python
from hostbox.desktop.rfb import Inbound

hello = b"RFB 003.008\n" + b"\x01" + b"\x01"          # version, no password, shared
frame = bytes([3, 0, 0, 0, 0, 0, 5, 0, 3, 32])          # 3: send me the picture
key = bytes([4, 1, 0, 0, 0, 0, 0, ord("a")])            # 4: the key "a", down

viewer = Inbound()
viewer.feed(hello, may_act=False)
print("watching:", viewer.feed(frame + key, may_act=False).hex(" "))
print("holding: ", viewer.feed(frame + key, may_act=True).hex(" "))
print("half a key:", viewer.feed(key[:3], may_act=True).hex(" ") or "(nothing yet)")
print("the rest, after losing control:", viewer.feed(key[3:], may_act=False).hex(" ") or "(nothing)")
```

```console
$ uv run python "$LAB_DIR/rfb_try.py"
watching: 03 00 00 00 00 00 05 00 03 20
holding:  03 00 00 00 00 00 05 00 03 20 04 01 00 00 00 00 00 61
half a key: (nothing yet)
the rest, after losing control: (nothing)
```

A watcher's request for a picture passes, and their key vanishes. The last two lines are the subtle part. A message can arrive in two pieces, and control can change between them. So the filter holds the pieces, and decides **once, when the message is whole**. If it can't read a message at all, it ends the connection, because it can no longer tell where the next one starts.

## Try it: take the controls

The fake runtime has a stand-in desktop, so the rules are real and the picture is not. Start clean, and make two short helpers:

```console
$ lab-start
hostboxd running on http://127.0.0.1:8931
$ KEY="Authorization: Bearer $(cat "$LAB_DIR/token")"; AT=$LAB/v1/machines/screen
$ get() { curl -q --noproxy "*" -s -H "$KEY" "$AT/$1"; }
$ post() { curl -q --noproxy "*" -s -H "$KEY" -H "Idempotency-Key: $(uuidgen)" --json "$2" "$AT/$1"; }
$ hostbox-lab create --name screen --template desktop
screen running
$ hostbox-lab desktop start screen
screen: the desktop runs at 1280x800; agent holds the controls
```

**Be the agent.** It has two ways to use a screen: by picture and x/y, or by reading the browser's page as text, where each thing it can click has a name:

```console
$ get browser/snapshot | jq -r .snapshot
- heading "Sign in"
- textbox "Email" [e1]
- textbox [e2] (password)
- button "Next" [e3]

$ post desktop/actions '{"type": "click", "x": 640, "y": 400}'; echo
{"ok":true}
```

Text is cheaper than pictures, and `e3` stays the same button if the page scrolls. The password field shows that it is one, and never its content.

**Ask for a person, then be that person:**

```console
$ post desktop '{"action": "request_human", "reason": "a passkey"}' | jq -c '{controller, humanRequested}'
{"controller":"agent","humanRequested":{"reason":"a passkey","at":"2026-12-23T08:58:57Z"}}
$ post desktop '{"action": "takeover"}' | jq -c '{controller, humanRequested}'
{"controller":"human","humanRequested":{"reason":"a passkey","at":"2026-12-23T08:58:57Z"}}
```

**Be the agent again.** Try to act, and try to look:

```console
$ post desktop/actions '{"type": "click", "x": 640, "y": 400}' | jq .error.code,.error.message
"control_held"
"a person took the controls after your request_human (a passkey) at 2026-12-23T08:58:57Z; the screen is theirs until they hand back or close their viewer for 30 seconds"
$ get desktop/screenshot | jq .error.code
"control_held"
```

Refused twice, with a sentence that tells the agent what happened and what ends it. Hand back, and the picture returns (`PNG` is in its first bytes):

```console
$ post desktop '{"action": "handback"}' | jq -c '{controller, humanRequested}'
{"controller":"agent","humanRequested":null}
$ get desktop/screenshot | head -c 8 | xxd
00000000: 8950 4e47 0d0a 1a0a                      .PNG....
```

**Now walk away.** Take control and do nothing more:

```console
$ post desktop '{"action": "takeover"}' | jq .controller
"human"
$ hostbox-lab desktop status screen
screen: the desktop runs at 1280x800; human holds the controls
$ sleep 30
$ hostbox-lab desktop status screen
screen: the desktop runs at 1280x800; agent holds the controls
```

Nobody had a viewer open for 30 seconds, so control went back by itself.

(You sent everything with the owner's token, so you could play both parts. An agent's token may not take over: it gets `permission_denied`.)

## How hostbox does it

```mermaid
flowchart LR
    P[a person's browser] -- viewer --> F{holder?}
    A[an agent] -- actions, screenshots --> C{agent holds<br/>control?}
    subgraph hostboxd
        F
        C
    end
    subgraph machine
        X[Xvnc and Chromium<br/>as user desktop]
        G[the agent's commands<br/>as user agent]
    end
    F -- keys, mouse --> X
    C -- xdotool, scrot,<br/>browser broker --> X
    G -. no permission .-x X
```

| Piece | What it does |
|---|---|
| [`control.py`](https://github.com/hwennnn/hostbox/blob/main/hostbox/desktop/control.py) | Who holds control, in memory. Nothing else may change it |
| [`rfb.py`](https://github.com/hwennnn/hostbox/blob/main/hostbox/desktop/rfb.py) | The filter you just ran |
| [`api/desktop.py`](https://github.com/hwennnn/hostbox/blob/main/hostbox/api/desktop.py) | The agent's path: actions, screenshots, taking over |
| [`web/screen.js`](https://github.com/hwennnn/hostbox/blob/main/hostbox/web/screen.js), [`web/rfb.js`](https://github.com/hwennnn/hostbox/blob/main/hostbox/web/rfb.js) | The viewer page: state, and the decoder that draws |
| [`templates/desktop`](https://github.com/hwennnn/hostbox/tree/main/templates/desktop) | What runs in the guest: `xdotool` types and clicks, `scrot` takes the picture, and the *browser broker* is a small program that passes requests to Chromium |

**A takeover is four steps, in this order:**

1. Set the controller to `human`. From here, the agent's new calls are refused.
2. Kill the agent's call that is running now, if there is one.
3. Ask the guest to end any leftover typing, and wait until it confirms.
4. Only then let the person's keys through.

If step 3 can't be confirmed, the takeover fails and says so. Then **neither** side can type. Two blocked parties are annoying. Two parties typing into a password field are worse.

**The screen connection never carries a long-lived secret.** The page asks for a *ticket*: good for 60 seconds, for one machine, once. An agent can hand its owner a link to watch. That link is good for one use within five minutes, and its code sits after the `#`, the part of an address a browser never sends to a server. Opening it leaves a cookie for that one machine, good for 12 hours.

**No port is open**, in the machine or on it. `Xvnc` listens on a file at `/run/hostbox-desktop/vnc.sock`, and `hostboxd` reaches it through the runtime, like the exec in [chapter 5](/hostbox/guide/05-talking-to-a-guest/).

**It isn't small.** A desktop gets 2 vCPUs and 2,048 MiB by default. Chromium also runs there without its own sandbox, since the locked-down guest can't provide what that sandbox needs. So a page that breaks Chromium has the `desktop` user: its cookies, its screen. The machine's wall still stands ([the exact words](/hostbox/spec/desktop/#what-runs-in-the-guest)).

## What went wrong

**The agent was gone, and its key was still down.** To type text, hostbox runs `xdotool type` in the guest. Each letter is a press and a release. A takeover killed that program, sometimes between the two. The display server had seen a press and no release, so it did what a keyboard does when you hold a key: it repeated the letter, under the person's typing. On a real engine this spoiled 3 of 4 takeovers.

| Before | Now |
|---|---|
| Kill the typing program | Kill it, check that none is left, then **release every key and button** |
| 3 of 4 takeovers disturbed | 0 of 7 |

Killing a process ends the process. It doesn't undo what it told somebody else.

**Watching sent 22 MB a second.** The first viewer asked for plain pixels, the simplest thing to draw. On one computer nobody noticed. Over a real network, an animation would lag badly. Now the page asks for a compressed form first:

| Watching a full-screen animation | Plain pixels | Compressed (ZRLE) |
|---|---|---|
| Bytes a second | 22.4 million | 1.44 million |
| CPU seconds a minute, in `hostboxd` | 10.0 | 6.0 |
| CPU seconds a minute, in the machine | 15.0 | 23.3 |

Nothing was free. The compressing now happens in the guest, and the guest pays for it.

## Why the agent loses sight of the screen

**Why not a lock that both sides respect?** It works until one side doesn't look. The agent's code may be anything, and tools that send keys don't check for a lock. A permission needs nobody's good will.

**Why not let the agent keep watching?** It would be handy: the agent could see when you finish. But the usual reason to take over is to type a secret. So the agent waits for a signal instead: one call that answers when control changes.

**Why not video, as in a call?** A video stream is smooth for films, but it needs an encoder and more moving parts. A desktop mostly stands still, and RFB sends only the parts that are new: a still screen costs almost nothing.

**Why not send a password through the agent?** You can, and typing it is allowed. But then the agent has it. Taking over is for the secrets it should never hold.

## Check yourself

1. The viewer page has a "view only" mode. Why does `hostboxd` still filter keys?
2. Control is kept in memory only. `hostboxd` crashes while a person is typing a password. Who holds control after the restart, and why is that safe?
3. Why does a takeover wait for the guest to confirm, when it has already killed the agent's call?

<details>
<summary>Answers</summary>

1. The page runs on the viewer's computer, and they can change it. The filter runs on the host.
2. The agent. The person's viewer went through the old process, so their keys stopped with it. But the agent can now take a screenshot of what is on the screen, so the person should take control again before going on.
3. Killing the call on the host doesn't prove that the program in the guest ended, or that it let go of its keys.

</details>

**Next:** [12. The API](/hostbox/guide/12-the-api/): the door that every one of these requests came through. Run `lab-finish` when you are done.
