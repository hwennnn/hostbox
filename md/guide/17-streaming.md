# 17. Streaming: from a screen to a video call

You reconnect after five seconds offline. You want to read every log entry you missed. Do you also want to watch the last five seconds of mouse movements before you can use the screen?

An event stream can resume from the last event you saw. A live viewer needs a current picture. The hostbox viewer sends changes to the screen over a WebSocket on TCP. You'll compare that design with WebRTC for live calls. hostbox itself uses no WebRTC, UDP or video codec and carries no audio.

**Allow about 15 minutes.** You'll need chapters [11](/hostbox/guide/11-the-desktop/) and [16](/hostbox/guide/16-services/), `curl` and a fresh Bash with the setup from [chapter 1](/hostbox/guide/01-one-machines-life/#try-it). The second exercise needs [the lab](/hostbox/how-to/make-a-lab/), steps 1 to 3. Use [`hostbox-lab`](/hostbox/guide/01-one-machines-life/#which-hostbox-will-a-command-reach) for lab commands. Plain `hostbox` can reach a real host. [Glossary](/hostbox/guide/glossary/)

## From polling to a persistent connection

A page wants to show what is happening *now*. The web was built for a question and an answer. So people build up from there:

| How | What happens | Good for |
|---|---|---|
| **Polling**: ask every 2 seconds | News is up to 2 seconds late. Most answers say "nothing new" | Things that change rarely |
| **Long polling**: ask, and the server answers only when there is news | Quick, with plain HTTP | One value, such as "who holds control?" |
| **Server-sent events** (SSE): one answer that never ends | Server to page only. The browser reconnects by itself | Logs, events, words from a model |
| **WebSocket**: one connection, both ways | You build the rest: reconnecting, order, limits | Screens, games, chat |
| **WebRTC**: media and data, often straight between two browsers | Fast, may drop old data, much to set up | Voice, video, remote control |

Pick the first row that is good enough.

## Try it: leave, and come back

hostbox sends its events as SSE. Each one has a number. Start from an empty lab:

```console
$ lab-start
hostboxd running on http://127.0.0.1:8931
$ hostbox-lab create --name demo
demo running
$ KEY="Authorization: Bearer $(cat "$LAB_DIR/token")"
$ events() { curl -q --noproxy "*" -sN -m 2 -H "$KEY" "$@" "$LAB"/v1/events/stream | grep -E '^(id|event)'; }
$ events
id: 5
id: 5
id: 5
```

You listened for two seconds. Nothing happened, and the stream said so each second, with the number of the last event. Now something happens while nobody listens. Then come back, and say where you were:

```console
$ hostbox-lab stop demo
demo stopped
$ events -H 'Last-Event-ID: 5'
id: 5
id: 6
event: machine_state
id: 7
event: machine_state
id: 7
id: 7
```

You missed nothing, as long as the rows are still kept. hostbox keeps them for up to 7 days. A browser sends [`Last-Event-ID`](https://html.spec.whatwg.org/multipage/server-sent-events.html) by itself when it reconnects. This works because the events are rows in a database first and a stream second. **A stream you can resume is a table with a tail.**

Stop it: `lab-finish`.

## Packet loss, ordering and slow readers

**TCP keeps every byte, in order.** If one packet is lost, the ones behind it have arrived but must wait in the kernel until the lost one is sent again. That is **head-of-line blocking**. For a file it is perfect. For a voice, 200 ms of silence is followed by a burst of words nobody needs any more.

**UDP keeps nothing.** A packet arrives, or it doesn't. The program decides what a gap means.

**A slow reader needs a rule.** You make 40 MB a second and the network takes 4. What happens to the rest?

| Rule | Result |
|---|---|
| Keep it in memory | The server runs out of memory, for one bad phone |
| Stop producing until there is room (**backpressure**) | Right for a file or a log |
| Throw the old away, send the newest | Right for a live picture |

## Try it: lose three packets in a hundred

This sends 50 small frames a second for ten seconds, over a pretend bad network, and measures how old each one is when it arrives. **In the lab**, save it as `play.py` in a new private directory (run `work=$(mktemp -d) && echo "$work"` first and keep this shell open):

```python
import asyncio, socket, struct, sys, time

FRAMES, GAP, SIZE = 500, 0.02, 1000  # 50 small frames a second, for 10 seconds
late = {}

def seen(data):
    number, sent = struct.unpack("!Id", data[:12])
    late[number] = (time.time() - sent) * 1000

async def tcp_server(reader, writer):
    while True:
        try: seen(await reader.readexactly(SIZE))
        except asyncio.IncompleteReadError: return

class Udp(asyncio.DatagramProtocol):
    def datagram_received(self, data, _): seen(data)

async def main(kind):
    loop = asyncio.get_running_loop()
    if kind == "tcp":
        await asyncio.start_server(tcp_server, "10.9.0.2", 9000)
        _, writer = await asyncio.open_connection("10.9.0.2", 9000, local_addr=("10.9.0.1", 0))
        writer.get_extra_info("socket").setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        send = writer.write
    else:
        await loop.create_datagram_endpoint(Udp, ("10.9.0.2", 9000))
        out = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        send = lambda data: out.sendto(data, ("10.9.0.2", 9000))
    start = loop.time()
    for number in range(FRAMES):
        await asyncio.sleep(start + number * GAP - loop.time())
        send(struct.pack("!Id", number, time.time()).ljust(SIZE, b"."))
    await asyncio.sleep(2)
    ages = sorted(late.values())
    behind = sum(age > 100 for age in ages)
    print(f"{kind}: {len(ages)} of {FRAMES} arrived, p50 {ages[len(ages)//2]:.0f} ms, "
          f"worst {ages[-1]:.0f} ms, {behind} more than 100 ms late")
asyncio.run(main(sys.argv[1]))
```

Then make a private network, 40 ms each way, that loses 3% of its packets. It is a network namespace, as in [chapter 2](/hostbox/guide/02-what-a-container-is/), so nothing else notices:

```sh
test -f "${work:?make the directory first}/play.py" || exit 1
wire="wire-${work##*/}"
sudo ip netns add "$wire" || exit 1
run() { sudo ip netns exec "$wire" "$@"; }
run ip link set lo up
run ip addr add 10.9.0.1/32 dev lo; run ip addr add 10.9.0.2/32 dev lo
run tc qdisc add dev lo root netem delay 40ms loss 3%
```

```console
$ for i in 1 2 3; do run python3 "${work:?make the directory first}/play.py" tcp; run python3 "${work:?make the directory first}/play.py" udp; done
tcp: 500 of 500 arrived, p50 41 ms, worst 181 ms, 38 more than 100 ms late
udp: 486 of 500 arrived, p50 40 ms, worst 47 ms, 0 more than 100 ms late
tcp: 500 of 500 arrived, p50 41 ms, worst 244 ms, 45 more than 100 ms late
udp: 483 of 500 arrived, p50 40 ms, worst 49 ms, 0 more than 100 ms late
tcp: 500 of 500 arrived, p50 41 ms, worst 178 ms, 34 more than 100 ms late
udp: 480 of 500 arrived, p50 41 ms, worst 46 ms, 0 more than 100 ms late
```

Read the middle first: the p50 is the same. **The difference is all in the tail.** TCP lost nothing, and about 40 frames came too late to be useful. About 15 packets were lost, so each loss held up two or three frames. UDP lost 14 to 20 frames, and every other one was on time. (A busy Mac ran this, and the shape held in all three pairs.)

Clean up: `sudo ip netns del "${wire:?create the namespace first}"`.

## How the desktop viewer requests updates

```mermaid
sequenceDiagram
    participant P as viewer page
    participant H as hostboxd
    participant X as Xvnc in the machine
    P->>H: WebSocket: "send me what is new"
    H->>X: the same, without any keys or<br/>mouse this page may not send
    X-->>H: the changed parts, compressed
    H-->>P: the same bytes back
    P->>P: draw
    P->>H: only now, and at most 10 times a second:<br/>"send me what is new"
```

**The page pulls. The machine doesn't push.** It asks for the next picture only after it has drawn the last one, and never sooner than 100 ms after its last request. So a slow page gets *fewer* pictures, not older ones. Nothing can pile up, because only one update is ever on its way. This one choice, built into the RFB protocol, gives you "throw the old away" on top of TCP.

**The relay holds almost nothing.** It reads up to 64 KiB, sends it, and waits until it is taken before it reads again ([`relay`](https://github.com/hwennnn/hostbox/blob/main/hostbox/api/ports.py)). If the browser is slow, the relay is slow, and then the machine's display server waits. That is backpressure, passed along a chain.

**Still pictures cost nothing.** The first frame of a 1280 × 800 screen is 4,096,016 bytes as plain pixels. After that only changes are sent, and a screen that doesn't move sends 0 bytes ([measured](/hostbox/spec/desktop/#watching)).

The price is the round trip. "Ask, then get" can't show more than one picture per trip. For a person who watches an agent, ten a second is plenty. For a game it would be hopeless.

## From here to WebRTC

Say you want what a video call has: 30 pictures a second, sound, and under 200 ms on a phone. You need four new things, and WebRTC ([RFC 8825](https://www.rfc-editor.org/rfc/rfc8825.html)) is the box they come in.

| Piece | What it solves |
|---|---|
| **A video codec** | Pictures are mostly like the one before. A codec sends the difference, many times smaller. But a lost difference spoils the ones after it, until a full picture comes |
| **RTP over UDP** | Each packet has a number and a time. The receiver holds a few in a **jitter buffer**, plays them evenly, and skips what is too late |
| **ICE, STUN, TURN** | Two computers behind home routers can't just connect. **ICE** tries every path it can find ([RFC 8445](https://www.rfc-editor.org/rfc/rfc8445.html)). **STUN** tells you how the outside sees you. **TURN** is a relay for when nothing else works, and you pay for all its traffic ([RFC 8656](https://www.rfc-editor.org/rfc/rfc8656.html)) |
| **Congestion control** | The sender guesses what the path can carry, and lowers the *quality*, not the speed |

### Data, and the first hello

Beside the video there are **data channels**. Each can be reliable or not, ordered or not ([RFC 8831](https://www.rfc-editor.org/rfc/rfc8831.html)). Mouse positions fit an unreliable one, because only the last matters. A key press needs a reliable one.

What WebRTC does *not* give you is the first hello. The two sides must exchange a description of themselves over some other channel, often a WebSocket. That is **signalling**, and you build it.

### A newer road

It runs between a WebSocket and WebRTC. **QUIC** has many streams in one connection over UDP, and a loss [holds up only its own stream](https://www.rfc-editor.org/rfc/rfc9000.html). **WebTransport** gives that to web pages, with packets that may be lost too. [MDN lists it](https://developer.mozilla.org/en-US/docs/Web/API/WebTransport_API) as working in all current browsers since March 2026.

## Why the viewer showed the wrong person in control

**Two seconds of "who has the mouse?"** The viewer shows who holds control. It asked every 2 seconds. So after you pressed "Take control", another watcher's page could be wrong for that long, just when it matters.

| 20 changes of control, on the fake runtime | Median | Worst |
|---|---|---|
| Ask every 2 seconds | 914 ms | 1,961 ms |
| Ask once, and be answered at the change | 4 ms | 9 ms |

The new question carries what the page last saw: "answer when it is no longer *this*". That detail matters. Without it, a change that falls between two questions is never told. It is `Last-Event-ID` again, for one value.

[Chapter 11](/hostbox/guide/11-the-desktop/#what-went-wrong) has the other story: a viewer that sent 22 MB a second, and nobody noticed on one computer.

## WebSockets, WebRTC and buffer size

**Why not WebRTC for the hostbox viewer?** It would give sound and smoother motion. It needs an encoder in each machine, which costs CPU there all the time somebody watches, and UDP paths that must be let through a wall built to be shut. The viewer's traffic now is one WebSocket on the port that is already open.

**Why not a WebSocket for everything?** An SSE stream is plain HTTP, so proxies, logs, and `curl` understand it, and coming back is built in. Use the smaller tool when news goes one way.

**Why not bigger buffers, against the stutter?** A buffer turns stutter into delay. A film can wait 10 seconds. A call can't wait half of one.

## Check yourself

1. A live video over TCP is fine at home and awful on a train, though the train's speed test looks good. Why?
2. How do you make a stream survive a reconnect, with nothing lost and nothing shown twice?
3. A server sends updates to 10,000 pages. A few phones are very slow. What protects the server?
4. In WebRTC, what do STUN and TURN each do, and which one costs you money?
5. **A trade-off.** You build a remote desktop for support staff. WebSocket with changed parts, as here, or WebRTC with video?

<details>
<summary>Answers</summary>

1. Loss, not speed. Each lost packet holds up all behind it until it is sent again, which takes at least one round trip. A speed test averages that away.
2. Number every event, and keep them for a while on the server. The client says the last number it handled, and the server goes on from there. The client ignores a number it has seen, for the case where it handled one and died before noting it. If its number is older than what the server kept, the server must say so, and the client reads the whole state again.
3. A bounded queue for each page, and a rule for when it is full: drop to the newest state, or close the connection and let it come back with its last number. Never an unbounded list.
4. STUN tells a computer its outside address, once, and is cheap. TURN carries all the media when no direct path works, so you pay for its bandwidth.
5. Changed parts are sharp, cost nothing when still, work through any web proxy, and are simple. They are poor at video and have no sound. WebRTC handles motion, sound, and bad networks, and brings codecs, TURN servers, and a much larger thing to debug. For forms and text, the first. If staff must see a video play, or work over mobile networks, the second.

</details>

**Next:** [18. GPUs and serving models](/hostbox/guide/18-gpus/): the most expensive queue you will ever run.
