# 8. One way out

A guest can download a package from `pypi.org` even though its DNS configuration is empty. When you tell the same program to skip the proxy, it can't even look up the name. Which computer made the connection to PyPI?

By default, a hostbox machine has no network access. With an allowlist, the guest can reach an **egress proxy**. The proxy checks the hostname, resolves it and opens the outbound connection. You'll follow a request on both sides of the proxy.

**Allow about 15 minutes.** You'll need [chapter 2](/hostbox/guide/02-what-a-container-is/) for namespaces, [chapter 4](/hostbox/guide/04-what-a-microvm-is/), and the same lab. Use [`hostbox-lab`](/hostbox/guide/01-one-machines-life/#which-hostbox-will-a-command-reach) for lab commands. Plain `hostbox` can reach a real host. [Glossary](/hostbox/guide/glossary/)

## Why an IP address is a poor rule for a website

The agent needs to download packages. If someone takes control of the agent, unrestricted network access would also let them send your files to a server they control.

A firewall that knows only addresses doesn't help much:

| The rule you want | What a firewall sees |
|---|---|
| Allow `pypi.org` | An address. It changes, and thousands of other sites may share it |
| No DNS tricks | A query to a normal DNS server. The *name* asked for can carry stolen data |
| Nothing on my own network, such as a fictional printer | `192.168.1.10`, or a public name that somebody pointed at it |
| Not the cloud's keys | `169.254.169.254`, below |

**The metadata address.** On most clouds, any program on a server can ask `http://169.254.169.254` who it is, and [on AWS that can include the server's own credentials](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/instancedata-data-retrieval.html). (Newer setups ask for a token first. Any program can get that too.) It is handy for you. For a guest it is a free key to your account.

## Network namespaces, packet filters and the proxy

**A network namespace** has its own cards, its own routes, and its own firewall. A new one has only `lo`, switched off. That is not a rule that blocks things. There is nothing there to send with.

**Cables you can make.** Linux has two kinds that matter here:

| | It is | One end | The other end |
|---|---|---|---|
| **veth** | A cable with two plugs | A network card in one namespace | A network card in another |
| **tap** | A cable with a program on one end | A network card in a namespace | A file that a program, such as Firecracker, reads and writes |

**nftables** is the firewall. [A rule hangs on a hook](https://wiki.nftables.org/wiki-nftables/index.php/Netfilter_hooks), a fixed place that packets pass:

| Hook | Packets that |
|---|---|
| `input` | Are for this namespace |
| `forward` | Only pass through it |
| `output` | A program here is sending |

(A fourth, `prerouting`, comes before all of them.)

**A proxy that is told names.** A browser behind a company proxy doesn't look up `pypi.org`. It connects to the proxy and says [`CONNECT pypi.org:443`](https://www.rfc-editor.org/rfc/rfc9110.html#name-connect). The proxy opens the connection, and then copies bytes. So the thing that decides sees the **name**, and the guest needs no DNS.

## Try it: ask politely, then don't

In the lab, as root, clear connection overrides and check the local host. Keep this shell open. Save the new machine's ID for every step, including cleanup. If creation fails or prints no ID, stop here.

```console
# unset HOSTBOX_HOST HOSTBOX_URL HOSTBOX_TOKEN HOSTBOX_CONFIG_DIR HOSTBOX_DATA_DIR HOSTBOX_RUN_DIR HOSTBOX_PORT || exit 1
# hostbox-lab status --host .
# web_id=$(reply=$(hostbox-lab create --name web --disk-gib 1 --egress allowlist --allow pypi.org --host . --json) && printf '%s' "$reply" | jq -er '.id | select(startswith("m_"))')
# printf '%s\n' "$web_id"
m_…
# hostbox-lab exec --host . "${web_id:?create web first}" -- 'curl -sS -o /dev/null -w "%{http_code}\n" https://pypi.org/simple/pip/'
200
```

It works, with nothing special in the command. Look at why:

```console
# hostbox-lab exec --host . "${web_id:?create web first}" -- 'ls /sys/class/net; echo $https_proxy; wc -c /etc/resolv.conf'
eth0
lo
http://10.201.0.2:3128
0 /etc/resolv.conf
```

A network card, a proxy in the environment, and an **empty** DNS file. Now try to get around it. The messages below abbreviate the ID as `m_…`. Leave the allowlist unchanged.

```console
# hostbox-lab exec --host . "${web_id:?create web first}" -- 'curl -sS https://example.com/'
curl: (56) CONNECT tunnel failed, response 403
hostbox: the egress proxy refused example.com:443 while this ran, which may be why it failed. If its list was why, hostbox set m_… --allow example.com adds it. hostbox egress m_… lists its connections.
# hostbox-lab exec --host . "${web_id:?create web first}" -- 'curl -sS https://1.1.1.1/'
curl: (56) CONNECT tunnel failed, response 403
hostbox: the egress proxy refused 1.1.1.1:443 while this ran, which may be why it failed. The proxy reaches only hostnames on port 443, whatever the list. hostbox egress m_… lists its connections.
# hostbox-lab exec --host . "${web_id:?create web first}" -- 'curl -sS --noproxy "*" https://pypi.org/'
curl: (6) Could not resolve host: pypi.org
# hostbox-lab exec --host . "${web_id:?create web first}" -- 'curl -sS --noproxy "*" http://169.254.169.254/'
curl: (7) Failed to connect to 169.254.169.254 port 80 after 0 ms: Could not connect to server
# hostbox-lab exec --host . "${web_id:?create web first}" -- 'curl -sS --noproxy "*" -m 3 http://10.201.0.2:22/'
curl: (28) Connection timed out after 3002 milliseconds
```

Five refusals, by four different things. That is worth a table:

| Tried | Stopped by | How you can tell |
|---|---|---|
| A name that is not on the list | The proxy | `403` |
| An address instead of a name | The proxy | `403` |
| Without the proxy, by name | There is no DNS | "Could not resolve" |
| Without the proxy, by address | There is no route | Failed after **0 ms**: the guest's own kernel had nowhere to send it |
| Another port on the proxy | The firewall | A **timeout**: the packet left, and was dropped without a word |

**Three ways to fail.** `curl` says "could not connect" for two different things. Python shows the kernel's own words. Save this as `why.py`:

```python
import socket
for address in ("169.254.169.254", 80), ("127.0.0.1", 81), ("10.201.0.2", 22):
    try:
        socket.create_connection(address, timeout=3)
    except OSError as error:
        print(address, error)
```

```console
# hostbox-lab push --host . "${web_id:?create web first}" why.py; hostbox-lab exec --host . "${web_id:?create web first}" -- 'python3 why.py'
('169.254.169.254', 80) [Errno 101] Network is unreachable
('127.0.0.1', 81) [Errno 111] Connection refused
('10.201.0.2', 22) timed out
```

| The kernel says | What happened to the packet |
|---|---|
| Unreachable | It was never sent. There is no route |
| Refused | **It arrived.** A computer answered: nobody listens on that port |
| Timed out | It was sent, and something dropped it without a word |

The middle one is the one to fear, and chapter 9 needs it.

**One more, for the sly.** Ask for the allowed name, and then speak to a different one inside the tunnel. Save this as `sni.py`:

```python
import socket, ssl
raw = socket.create_connection(("10.201.0.2", 3128))
raw.sendall(b"CONNECT pypi.org:443 HTTP/1.1\r\nHost: pypi.org:443\r\n\r\n")
print(raw.recv(200))
ssl.create_default_context().wrap_socket(raw, server_hostname="example.com")
```

```console
# hostbox-lab push --host . "${web_id:?create web first}" sni.py; hostbox-lab exec --host . "${web_id:?create web first}" -- 'python3 sni.py 2>&1 | grep -v "^ "'
b'HTTP/1.1 200 Connection established\r\n\r\n'
Traceback (most recent call last):
ssl.SSLEOFError: [SSL: UNEXPECTED_EOF_WHILE_READING] EOF occurred in violation of protocol (_ssl.c:1029)
# hostbox-lab egress --host . "${web_id:?create web first}"
AT                    HOST         PORT  RESULT   OUT   IN
2026-12-23T08:29:40Z  pypi.org     443   refused  0     0
2026-12-23T08:29:36Z  1.1.1.1      443   refused  0     0
2026-12-23T08:29:36Z  example.com  443   refused  0     0
2026-12-23T08:29:36Z  pypi.org     443   allowed  1914  118751
```

The top line is this one. The proxy said yes, then read the first message of the TLS handshake, which carries the server's name in the clear. The names didn't match, so it hung up. (One big hosting company can serve both names from one address. Without this check, the first name would open the door to the second.)

## How the egress proxy checks a destination

Every machine has a namespace of its own, and so does the proxy. Follow the arrows from the left:

```mermaid
flowchart LR
    subgraph vm[the guest]
        E["eth0<br/>10.201.0.3"]
    end
    subgraph m["namespace hostbox-uid"]
        T[tap0] <-->|"tc: copy every frame across"| V[veth0]
    end
    subgraph p["namespace hostbox-egress-…"]
        H["hb-uid<br/>10.201.0.2"] --> X["the proxy<br/>port 3128"]
        X --> O["out"]
    end
    subgraph h[the host]
        L["hostbox-p…"] --> N["nftables:<br/>drop to the host,<br/>drop to 169.254.0.0/16,<br/>NAT the rest"]
    end
    E <-->|Firecracker| T
    V <-->|cable| H
    O <-->|cable| L
    N --> W((internet))
```

| Stage | Its job | The code |
|---|---|---|
| The machine's namespace | Holds two cards and **no address**. [`tc`](https://man7.org/linux/man-pages/man8/tc-mirred.8.html) moves each frame from one to the other. There is nothing in it to attack or to talk to | [`joined`](https://github.com/hwennnn/hostbox/blob/main/hostbox/runtime/microvm_net.py) |
| The proxy's namespace | Takes only TCP to 3128 from a machine, forwards **nothing**, and lets only the proxy's own uid send | `TABLE`, in the [same file](https://github.com/hwennnn/hostbox/blob/main/hostbox/runtime/microvm_net.py) |
| The proxy | Reads names and decides | [`proxy.py`](https://github.com/hwennnn/hostbox/blob/main/hostbox/egress/proxy.py) |
| The host's firewall | Drops anything from hostbox's networks to the host itself and to `169.254.0.0/16` | `FIREWALL`, in [`units.py`](https://github.com/hwennnn/hostbox/blob/main/hostbox/host/units.py) |

See the middle one yourself:

```console
# proxy=$(ip netns | awk '/^hostbox-egress-/{name=$1; n++} END {if (n!=1) exit 1; print name}') || exit 1
# ip netns exec "$proxy" nft list ruleset
table inet hostbox {
	chain prerouting {
		type filter hook prerouting priority raw; policy accept;
		fib saddr . iif oif missing drop
	}

	chain input {
		type filter hook input priority filter; policy drop;
		iifname "lo" accept
		ct state established,related accept
		iifname "hb*" tcp dport 3128 accept
	}

	chain forward {
		type filter hook forward priority filter; policy drop;
	}

	chain output {
		type filter hook output priority filter; policy drop;
		oifname "lo" accept
		ct state established,related accept
		oifname "out" meta skuid 1075000005 accept
	}
}
```

Three of the four chains say **drop** first, and then list the exceptions:

| Line | In plain words |
|---|---|
| `fib saddr . iif oif missing drop` | Drop a packet whose sender's address doesn't belong on the card it came from |
| `ct state established,related accept` | Let the answers through, for a connection that is already open |
| `iifname "hb*" tcp dport 3128 accept` | From a machine, only the proxy's port |
| `forward … policy drop`, and nothing else | Two machines whose cables both end here can't reach each other |
| `meta skuid 1075000005 accept` | Only this one user, the proxy, may send anything out |

**What the proxy checks,** in order: the machine this connection comes from, `CONNECT` and port 443, a name and not an address, a name on *this* machine's list. Then it looks the name up, and refuses any address that is not public ([`refused_address`](https://github.com/hwennnn/hostbox/blob/main/hostbox/egress/proxy.py)). For the printer at `192.168.1.10`, this check is the only wall: the host's firewall protects the host and `169.254.0.0/16`, and not the rest of your network. It connects to the very address it checked. If it looked the name up twice, somebody who controls the name could answer differently the second time.

## Try it: follow one request out

Listen on every card in the proxy's namespace at once and run the first `curl` again. GNU `timeout` sends INT to its capture after ten seconds. Wait for that job alone. Exit 124 means the timer expired.

The trace below uses documentation addresses for the proxy's outbound interface (`192.0.2.10`), its DNS resolver (`198.51.100.53`) and the server (`203.0.113.80`). The temporary ports are examples too. The guest network, service ports, packet order and byte counts are unchanged. The real server passed the proxy's public address check. The example addresses would fail it.

```console
# trace_dir=$(mktemp -d) || exit 1
# timeout --foreground -s INT 10 ip netns exec "${proxy:?check namespace first}" tcpdump -nn -l -q -t -i any 'tcp or port 53' > "$trace_dir/trace" &
# capture=$!
# sleep 1; hostbox-lab exec --host . "${web_id:?create web first}" -- 'curl -sS -o /dev/null -w "%{http_code}\n" https://pypi.org/simple/pip/'
200
# wait "$capture" || test "$?" = 124 || exit 1
# finished_trace=$trace_dir
# grep -v "tcp 0$" "$trace_dir/trace" | head -8
hb1075000004 In  IP 10.201.0.3.51001 > 10.201.0.2.3128: tcp 108
out   Out IP 192.0.2.10.51002 > 198.51.100.53.53: UDP, length 26
out   Out IP 192.0.2.10.51002 > 198.51.100.53.53: UDP, length 26
out   In  IP 198.51.100.53.53 > 192.0.2.10.51002: UDP, length 26
out   In  IP 198.51.100.53.53 > 192.0.2.10.51002: UDP, length 122
hb1075000004 Out IP 10.201.0.2.3128 > 10.201.0.3.51001: tcp 39
hb1075000004 In  IP 10.201.0.3.51001 > 10.201.0.2.3128: tcp 1568
out   Out IP 192.0.2.10.51003 > 203.0.113.80.443: tcp 1568
```

(`grep` drops the packets with no data in them.) The first word is the card: `hb…` is the guest's cable, and `out` is the way out. `198.51.100.53` stands for the lab's DNS server. The proxy may talk to it. A guest may not. Step by step:

1. The guest sends 108 bytes to the proxy: `CONNECT pypi.org:443`.
2. **The proxy** asks DNS, twice: once for IPv4 and once for IPv6.
3. It answers the guest with 39 bytes: `200 Connection established`. It has not connected to anything yet.
4. The guest sends 1,568 bytes, the TLS hello with the name in it. The proxy reads the name.
5. Only then does it connect, and pass on the same 1,568 bytes.

Look at the addresses: `10.201.0.3`, the guest, is on no line that *starts* with `out`. **The guest's packets never leave.** There are two connections, and the proxy stands between them. The raw trace can reveal real addresses. After the timed job finishes, delete the private copy. Remove only the machine whose ID you saved in this shell.

```sh
test -n "${finished_trace:-}" && rm -- "$finished_trace/trace" && rmdir "$finished_trace"
test -n "${web_id:-}" && hostbox-lab rm --host . "$web_id" --yes
```

## On Docker

| | Firecracker | Docker |
|---|---|---|
| The cable | tap, `tc`, veth | One internal Docker network for each machine |
| The proxy | A process on the host, with no capabilities, in its own namespace | The same code, in a container |
| DNS | None: an empty file | The engine puts a resolver in every container, so hostbox cuts the route to it |
| The host's firewall | The same table | The same table |

## DNS leaks and missing firewall rules

**The resolver that knew too much.** A Docker container on a private network still has the engine's DNS at `127.0.0.11`. It wouldn't answer for outside names. But ask it backwards, "who is 10.201.0.2?", and it gave the proxy's container name, which holds the install's id. hostbox cut the resolver off, and the leak came back in 1 of 20 starts: another machine's launch could join the proxy to a new network *before* the cut.

**The machine that woke up and couldn't call.** After a resume, the first connection took from 17 to over 50 seconds. A network card has a hardware address, and the guest remembers its neighbour's. hostbox made a new cable at each resume, with a new random address. So the woken guest kept calling a neighbour that had moved.

| | Before | Now |
|---|---|---|
| The order "cut, then join" | One place kept it, others did not | Every path that joins the proxy checks first |
| The proxy's hardware address | Random, for each launch | Made from the machine's network number, always the same |
| First connection after a resume | 17 to over 50 s | 0.8 to 1.4 s |

**The firewall somebody else deleted.** Another tool on the host can run `nft flush ruleset`, and hostbox's rules are gone with it. hostboxd puts its tables back [within 2 seconds](/hostbox/spec/isolation/#when-another-tool-removes-the-table). A wall made of rules needs somebody to keep looking at it.

## What a hostname allowlist can enforce

**Why not just allow the addresses of `pypi.org` in the firewall?** They change, and they are shared. An address is where a site is today. The name is what you meant.

**Why not give the guest DNS, and filter the names?** DNS is itself a way out. A lookup of `my-stolen-key.evil.example` delivers the key to whoever runs `evil.example`, before any connection is made.

**Why not read inside the TLS?** hostbox does, in one case: when you gave the machine a secret for that host, so the proxy can swap a placeholder for the real key ([the spec](/hostbox/spec/security/#egress)). For everything else it only passes bytes. Reading everything would put every password of every guest in one process.

**What it doesn't stop.** An allowed host can receive stolen data. If `pypi.org` is on the list, something could be uploaded to `pypi.org`. The list decides *where*, and never *what*. Keep it short.

## Check yourself

1. Three connects fail: unreachable, refused, timed out. Which one shows that a packet got all the way to somebody?
2. `forward` is `drop` in the proxy's namespace, and yet `pypi.org` answers. How?
3. Somebody owns `evil.example`, gets you to allow it, and points it at `169.254.169.254`. Name the two places that stop it.

<details>
<summary>Answers</summary>

1. Refused. Unreachable means it was never sent, and timed out means it was dropped, or lost, on the way.
2. Nothing is forwarded. The guest's connection *ends* at the proxy (`input`), and the proxy opens one of its own (`output`).
3. The proxy refuses an address that is not public. If that failed, the host's firewall drops everything from hostbox to `169.254.0.0/16`.

</details>

**Next:** [9. The wall, and how you know it holds](/hostbox/guide/09-the-wall/): all these walls were claims. This is how they are attacked.
