# 20. Cloud basics: rented, and gone in the morning

A server restarts overnight for a kernel update. All the owner's services come back, but the machine an agent was working on stays stopped. Where is the agent's work, and who is supposed to restart the machine?

A cloud server is a virtual machine like the one in [chapter 4](/hostbox/guide/04-what-a-microvm-is/). Its disk, address and permissions can each have a different lifetime. You'll use AWS examples to work out which resources survive a restart or deletion and which failures can affect several copies at once.

hostbox runs on one Linux server and stores its data on that server's disk. It doesn't provision servers, scale a fleet or use cloud storage. The [systems tested so far](/hostbox/spec/hosts/#supported-systems) are all arm64 virtual machines.

**Allow about 13 minutes.** You'll need chapters [8](/hostbox/guide/08-one-way-out/), [10](/hostbox/guide/10-the-host/), and [15](/hostbox/guide/15-databases/), and Python 3. No lab or cloud account required. [Glossary](/hostbox/guide/glossary/)

## What survives when a server disappears?

You put your service on a rented server. It works. Then you learn, one at a time:

| What happened | What was lost |
|---|---|
| The provider restarted the server for maintenance | Whatever was only in memory |
| You deleted the server, and its disk went with it | Everything |
| The building lost power | Every copy, because all three were in that building |
| A key in your code ended up in a public repository | The account |

None of these is an accident of one provider. They are the terms of the rental.

## Cloud regions, storage, permissions, networks and costs

**1. Places.** A **region** is a part of the world. In it are several **availability zones**: separate buildings, or groups of them, close enough to work together ([AWS](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/using-regions-availability-zones.html)). Two copies in two zones survive a fire. Two in one zone don't. Another region also survives a bad day of a whole region, but it is far, so a copy there lags or slows each write.

**2. Disks, three kinds.** Mixing them up is the classic way to lose data:

| | Local disk | Network disk ([EBS](https://docs.aws.amazon.com/ebs/latest/userguide/ebs-volumes.html)) | Object store ([S3](https://docs.aws.amazon.com/AmazonS3/latest/userguide/DataDurability.html)) |
|---|---|---|---|
| Looks like | A disk | A disk | Whole files, over HTTP |
| Server deleted | Gone | Stays, if you said so | Not connected to any server |
| Reached from | That server | A server in the *same zone* | Anywhere |
| Good for | Caches, scratch | Databases | Backups, uploads, images |

Durable and available are two promises. S3 is designed to *keep* an object with eleven nines in a year, and to *answer* with four. "I can't get it now" is not "it is lost".

**3. Who are you?** An **IAM role** is a set of permissions that a server can put on. The cloud hands the server [short-lived keys](https://docs.aws.amazon.com/IAM/latest/UserGuide/id_roles.html), which change by themselves. So no key is in your code, and none can be found there.

**4. The network.** A **VPC** is your private network in the cloud. A **subnet** is a part of it in one zone. It is *public* if it has a road to the internet, and *private* if not. A **security group** is a firewall round each server. It is [stateful](https://docs.aws.amazon.com/vpc/latest/userguide/vpc-security-groups.html): if it lets a question out, the answer may come back in.

**5. The bill.** You pay for time, not only for use. An idle server costs the same as a busy one. Data that *leaves* the cloud usually costs, and data that comes in usually doesn't. You can rent spare computers for much less, as **spot**, if you accept being thrown out [with two minutes' notice](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/spot-instance-termination-notices.html).

## The address that hands out keys

How does a program on the server get the role's keys? It asks a fixed address, `169.254.169.254` on AWS and most other clouds, the **metadata service**. No password: being on the server is the proof.

Now put an agent's machine on that server, one that runs text from strangers. If it can reach that address, it *is* your server, with every permission of the server's role. The same trick works on a web service that will "fetch any address you give it" (this attack is called **SSRF**).

AWS's newer version, [IMDSv2](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/configuring-instance-metadata-service.html), asks for a `PUT` first, to get a token, which most tricked programs can't send. hostbox doesn't count on it. A machine with no network has no road there. With an allowlist, the proxy refuses such addresses, and the host's firewall drops them as well. It is [attack 9](/hostbox/spec/isolation/#the-attacks), tested with a control that must get through.

## Try it: a link that is a key

Somebody must download one private file from storage. You don't want to make them an account, or pass 2 GB through your server. So you sign a link: "this file, until this time". Storage can check it with no database at all. Save as `link.py` in a new private directory (run `work=$(mktemp -d) && echo "$work"` first and keep this shell open):

```python
import hashlib, hmac, time
SECRET = b"only the server knows this"

def sign(path, until):
    return hmac.new(SECRET, f"{path}?until={until}".encode(), hashlib.sha256).hexdigest()[:16]

def check(path, until, signature):
    if not hmac.compare_digest(sign(path, until), signature):
        return "403, the signature does not match"
    return "403, too late" if time.time() > until else f"200, here is {path}"

until = int(time.time()) + 2
signature = sign("/report.pdf", until)
print("the link:      ", check("/report.pdf", until, signature))
print("another file:  ", check("/salaries.pdf", until, signature))
print("a later 'until':", check("/report.pdf", until + 3600, signature))
time.sleep(3)
print("3 seconds later:", check("/report.pdf", until, signature))
```

```console
$ python3 "${work:?make the directory first}/link.py"
the link:       200, here is /report.pdf
another file:   403, the signature does not match
a later 'until': 403, the signature does not match
3 seconds later: 403, too late
```

The file and the time are both *inside* the signature, so changing either one breaks it. This is the idea of a [presigned URL](https://docs.aws.amazon.com/AmazonS3/latest/userguide/ShareObjectPreSignedURL.html). (The real one signs more: the method, the server's name, the region.)

**See what is missing.** You can't take *one* link back. Nothing is stored, so there is nothing to delete. You can only end the key that signed it, and then [every link from that key](https://docs.aws.amazon.com/AmazonS3/latest/userguide/using-presigned-url.html) ends too. Until then, whoever holds the link can use it, again and again. Keep the time short.

(The signature is cut to 16 characters to fit the screen. Real code keeps all of it.) hostbox chose the other way for its [screen tickets](/hostbox/guide/11-the-desktop/#how-hostbox-does-it): kept by the server, in memory, and good once. That costs a lookup, and a restart of the server ends them all. *Signed or stored* is a choice you will meet again and again.

## Running hostbox on a rented server

```mermaid
flowchart TD
    I((internet)) -. no way in .-x S
    L[your laptop] -- SSH, or your private<br/>tailnet --> S[a rented Linux server<br/>with hostboxd]
    S --> M[machines]
    M -- only names on<br/>the allowlist --> P[egress proxy] --> I
    M -. never .-x K[169.254.169.254]
    S --> D[(its own disk:<br/>database and machines)]
```

**No public port.** You reach it over SSH or a private network, and never over an open address. The [private access rule](/hostbox/spec/decisions/) limits who can reach a bug before the password check.

**Nothing secret in the install's output.** On a cloud server, that text goes into a boot log that the cloud shows to anybody with access to the account. So the installer never prints the token. With no terminal, it doesn't print a pairing code either. For Tailscale it tells you to run `sudo hostbox pair --host=.` on the server for a code. For SSH, `hostbox connect` runs that command for you.

**The disk is your job.** Lose that one server's disk, and the machines on it are gone. hostbox takes no copies to another place. If a machine's work matters, push it somewhere else, as you would from a laptop.

**MicroVMs in the cloud** need hardware help for a virtual machine inside a virtual machine. On AWS, that long meant renting a whole physical server. It now offers it on [some virtual ones](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/amazon-ec2-nested-virtualization.html). Without it, hostbox picks Docker, and says that the wall is the weaker one.

## Why a guest stayed stopped after a reboot

The overnight kernel update exposed a difference between starting the host and starting its guests. The host's service manager restarted `hostboxd`. The daemon deliberately left every guest stopped. On a laptop that saves resources. On a server it can leave an agent waiting for someone to notice.

| Before | Now |
|---|---|
| After a restart of the host, every machine that was running is `stopped` | The same, unless you made it with `--start-on-boot` |
| | One that *you* had stopped stays stopped |
| | No free slot: it stays stopped, and says why |

Two small cases show how much "just start it again" hides. A machine whose time limit ran out while the host was down must not be stopped before it is started. And one that died *alone*, of too little memory, must not be started, or it would die in a loop.

**In the cloud, a restart is an ordinary Tuesday.** Test it like any other feature.

## Trade-offs in redundancy, access and provisioning

**Why not put everything in two regions, to be safe?** You pay twice, and every write must now cross the world or risk being lost. Most services are down because of their own changes, and a second region gets the same bad change. Start with two zones and a tested backup.

**Why not open the port, and rely on the password?** Then every bug before the password check is open to everybody who scans addresses, and they scan all of them, all day.

**Why not a big permission for now, and tidy it later?** Later doesn't come, and a stolen key can do whatever it was allowed to do. Start with nothing, and add what fails.

**Why not click it together in the console?** You can't review a click, repeat it, or undo it. Write the servers, networks, and permissions as files (*infrastructure as code*), and let a tool make it so. It is [chapter 3](/hostbox/guide/03-desired-and-actual/), one last time: desired, actual, and the difference.

## Check yourself

1. A server in a private subnet must download updates, but nobody may reach it from outside. How?
2. Your database's disk is a network disk in one zone. What survives if the server dies? If the zone does?
3. Why is a role better than an access key in a config file?
4. What is the difference between durability and availability?
5. **A trade-off.** One large server with backups, or a managed database and three small servers in two zones. A small team, 50 paying customers. Which?

<details>
<summary>Answers</summary>

1. Send its traffic out through a NAT gateway in a public subnet, which lets answers in and nothing else. Or through a proxy with a list of names, as hostbox does for its machines.
2. If the server dies, the disk stays: attach it to a new one in the same zone. If the zone dies, you need a copy elsewhere: a snapshot, which is as old as when you took it, or a replica in another zone.
3. Its keys last hours, change by themselves, and are never in a file you could publish. You can see and change what it may do in one place.
4. Durability: is the data still there? Availability: can I get it *now*? A backup in a safe is very durable and hardly available.
5. Ask what an hour down costs them, and how much data they may lose. One server with *tested* restores can be right: cheap, easy to understand, perhaps an hour down once a year. The second costs more each month, and saves you from running a database at 3 a.m. Many teams split the difference: a managed database, since that is where the data is, and one or two plain servers that can be made again from a file.

</details>

**Next:** you have reached the end of the guide. Go back to question 5 of [chapter 14](/hostbox/guide/14-many-hosts/#check-yourself), and argue the *other* side aloud for two minutes. Then do the same with the next chapter's. The [glossary](/hostbox/guide/glossary/) has every word in one place.
