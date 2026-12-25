# 14. From one host to Kubernetes

One of ten hosts stops answering. If you start another copy of its workload, you might end up with two copies writing to the same disk. If you wait, the service might stay down. What can the other nine hosts actually know?

Each `hostboxd` manages a single host. You choose one with `--host`. There is no shared pool or automatic migration. To see how a cluster places work and responds to failures, you'll use Kubernetes in the lab. hostbox itself does not use Kubernetes.

**Allow about 15 minutes.** You'll need chapter [3](/hostbox/guide/03-desired-and-actual/) and [the lab](/hostbox/how-to/make-a-lab/), steps 1 to 3 only. [Glossary](/hostbox/guide/glossary/)

## Who chooses the next host?

Your host has 4 slots, and you need 40. So you rent nine more. Now somebody has to answer, all day long:

| Question | With one host | With ten |
|---|---|---|
| Where does the next one go? | Here | Somebody has to choose |
| Where is the one I made? | Here | It has to be written down |
| What if the host dies? | Everything stops, and you know it | A tenth stops. Which tenth? Start it elsewhere? |
| How do others reach it? | One address | An address that may change every hour |

## Kubernetes controllers, scheduling and Services

**One store holds the truth.** In hostbox it is a SQLite file. In Kubernetes it is usually a database called etcd (the small k3s below [uses SQLite too](https://docs.k3s.io/datastore)), and everything talks to it through one API server.

**Each controller closes one gap.** The Kubernetes docs use [a thermostat](https://kubernetes.io/docs/concepts/architecture/controller/): you set a temperature, it looks at the room, it turns the heating on or off. A *Deployment* says "three copies of version 7". A controller counts, and adds or removes.

| hostbox | Kubernetes | Its job |
|---|---|---|
| Machine | **Pod**: one or more containers that live and die together | The thing that runs |
| SQLite and `hostboxd`'s API | etcd and the API server | What should exist |
| Converger | Controllers | Make it so |
| Admission to a slot | **Scheduler** | May it run, and *where* |
| The runtime on this host | **kubelet**, one on each *node* (computer) | Start it and report |

**Requests are promises, not measurements.** A pod says "I need 1,500 MiB". The scheduler first drops every node without that much unpromised room, then scores the rest ([filtering and scoring](https://kubernetes.io/docs/concepts/scheduling-eviction/kube-scheduler/)). A node can be idle and still be full. hostbox's slots work the same way.

**Names replace addresses.** Pods come and go, and so do their addresses. A *Service* is one address that stays, and it sends each connection to some pod that says it is *ready*.

## Try it: ask for three

This is k3s, a small Kubernetes in one program. **Use a fresh Docker lab from [steps 1 to 3](/hostbox/how-to/make-a-lab/#1-make-the-virtual-machine).** Chapter 3 restarts the daemon and changes its PID. If you ran it, make a new lab. Keep the original startup record intact.

In a fresh Mac Bash, [restore its private Lima home and run `enter_lab`](/hostbox/how-to/make-a-lab/#return-to-this-lab). Stop if identity verification fails. Continue only inside that guest as the original ordinary user. It needs about 640 MB of disk and as much memory.

First get the SHA-256 of the reviewed k3s installer independently from the owner. Stop if unavailable. Run `read -r installer_sha` separately and enter the digest. This check covers the installer script. It will download k3s itself.

**Stay in the verified guest shell throughout.** On a Mac, exiting the guest returns you to the Mac. If the shell exits, stop there. Never run the remaining commands at the Mac prompt. Check the exact wrapper and the running daemon against the records from step 2. Stop on any failure. Leave an unexpected installation alone.

```bash
cd "$HOME/hostbox" && test "$(pwd -P)" = "$HOME/hostbox" &&
unset HOSTBOX_HOST HOSTBOX_URL HOSTBOX_TOKEN HOSTBOX_CONFIG_DIR HOSTBOX_DATA_DIR HOSTBOX_RUN_DIR HOSTBOX_PORT &&
[[ $installer_sha =~ ^[0-9a-f]{64}$ ]] &&
test ! -e /etc/hostbox && test ! -e /usr/local/bin/k3s &&
test ! -e /etc/rancher/k3s || exit 1

same_lab() {
  test "$(command -v hostbox-lab)" = /usr/local/bin/hostbox-lab &&
  test ! -L /usr/local/bin/hostbox-lab && test -x /usr/local/bin/hostbox-lab &&
  test -x .venv/bin/hostbox && test ! -L .venv/bin/hostbox &&
  cmp -s lab-wrapper /usr/local/bin/hostbox-lab &&
  .venv/bin/python -c '
import json, sys
from hostbox.client.client import daemon_identity
from hostbox.dirs import dirs
started = json.load(open("lab-start.json"))
url = "http://127.0.0.1:8817"
live = daemon_identity(dirs(), url)
sys.exit(0 if live and started["url"] == url and live[:2] == (url, started["pid"]) else 1)'
}
same_lab && /usr/local/bin/hostbox-lab stop --host . demo &&
same_lab && sg docker '/usr/local/bin/hostbox-lab down --keep' || exit 1

(
  installer=$(mktemp /tmp/k3s.XXXXXXXX) || exit 1
  trap 'rm -f -- "$installer"' EXIT
  curl -qfsSL --proto '=https' --proto-redir '=https' --max-time 60 -o "$installer" https://get.k3s.io &&
  printf '%s  %s\n' "$installer_sha" "$installer" | sha256sum --check --status &&
  sudo sh "$installer" --disable traefik --disable metrics-server
) || exit 1
k() { sudo k3s kubectl "$@"; }
```

Save this as `web.yaml`: three copies of a tiny web server that answers with its own name, and one address for them.

```yaml
apiVersion: apps/v1
kind: Deployment
metadata: {name: web}
spec:
  replicas: 3
  selector: {matchLabels: {app: web}}
  template:
    metadata: {labels: {app: web}}
    spec:
      terminationGracePeriodSeconds: 1
      containers:
      - name: web
        image: busybox:1.37
        command: [sh, -c, 'mkdir /w; hostname > /w/index.html; exec httpd -f -p 8080 -h /w']
        resources: {requests: {cpu: 100m, memory: 32Mi}}
        readinessProbe: {httpGet: {path: /, port: 8080}}
---
apiVersion: v1
kind: Service
metadata: {name: web}
spec:
  selector: {app: web}
  ports: [{port: 80, targetPort: 8080}]
```

```console
$ k apply -f web.yaml
deployment.apps/web created
service/web created
$ k rollout status deployment/web | tail -1
deployment "web" successfully rolled out
$ at=$(k get service web -o jsonpath='{.spec.clusterIP}'); sleep 2
$ for i in 1 2 3 4; do curl -s http://$at; done
web-7c94868b46-n28rr
web-7c94868b46-n28rr
web-7c94868b46-8h98s
web-7c94868b46-n28rr
```

One address, and different pods behind it. (Without the `sleep`, the first calls may fail: "ready" has to travel to the network rules too.)

## Try it: break it two ways

Delete one of the web pods in this disposable cluster. Then compare the captured result below from a crash inside another pod.

```console
$ pod=$(k get pods -l app=web -o name | head -1) && k delete "${pod:?check web pods}" && k get pods
pod "web-7c94868b46-8h98s" deleted from default namespace
NAME                   READY   STATUS    RESTARTS   AGE
web-7c94868b46-fsj7m   1/1     Running   0          3s
web-7c94868b46-lqkvv   1/1     Running   0          18s
web-7c94868b46-n28rr   1/1     Running   0          18s
```

Here is what the same list looked like three seconds after the web server in the second pod was killed.

```console
$ k get pods
NAME                   READY   STATUS    RESTARTS     AGE
web-7c94868b46-fsj7m   1/1     Running   0            7s
web-7c94868b46-lqkvv   1/1     Running   1 (3s ago)   22s
web-7c94868b46-n28rr   1/1     Running   0            22s
```

**Two different loops fixed those.** The deleted pod was replaced by a *new* one with a new name: a controller counted two, and wanted three. The killed program came back in the *same* pod, with `RESTARTS 1`: that was the kubelet, on the spot, with no scheduler involved.

A hostbox machine that dies becomes `stopped`, and stays so. (Only after a restart of the whole host can it start again, if you asked for that.) Its disk is somebody's work, so there is no "just make another".

## Try it: a bad version, and a full node

```console
$ k set image deployment/web web=busybox:no-such-tag; sleep 5; k get pods
deployment.apps/web image updated
NAME                   READY   STATUS         RESTARTS     AGE
web-778c45d59-plxk8    0/1     ErrImagePull   0            5s
web-7c94868b46-fsj7m   1/1     Running        0            12s
web-7c94868b46-lqkvv   1/1     Running        1 (8s ago)   27s
web-7c94868b46-n28rr   1/1     Running        0            27s
$ curl -s http://$at
web-7c94868b46-lqkvv
```

The new version can't even start, and nobody notices. **One new pod is tried first, and no old one goes until it is ready.** Here it never got as far as running. The readiness check matters for the worse case: a version that starts and then answers nothing. Without the check, a pod counts as ready as soon as its program runs.

Now go back, and ask for more memory than the node has:

```console
$ k rollout undo deployment/web 2>/dev/null; sleep 3
deployment.apps/web rolled back
$ k set resources deployment/web --requests=memory=1500Mi; sleep 10; k get pods
deployment.apps/web resource requirements updated
NAME                   READY   STATUS    RESTARTS   AGE
web-745bd9f85d-5gtp5   0/1     Pending   0          9s
web-745bd9f85d-h86rt   1/1     Running   0          9s
web-745bd9f85d-vd5tr   1/1     Running   0          10s
web-7c94868b46-n28rr   1/1     Running   0          40s
$ k get events --field-selector reason=FailedScheduling -o custom-columns=WHY:.message | tail -1
0/1 nodes are available: 1 Insufficient memory. preemption: 0/1 nodes are available: 1 No preemption victims found for incoming pod.
```

(If all three run, your lab has more memory than the 4 GiB one here. Ask for `3000Mi`.) Two fit. The third waits, as a machine waits for a slot in hostbox. These pods use almost no memory. It is the *promise* that filled the node.

Take it all away again:

```sh
/usr/local/bin/k3s-uninstall.sh
```

## The hard part: a silent computer

Each node renews a small record, its *lease*, to say "I am here". When it stops, the control plane waits, marks the node unreachable, and [after five minutes by default](https://kubernetes.io/docs/concepts/architecture/nodes/) starts to evict its pods, so that they are made elsewhere.

But what does silence mean?

```mermaid
flowchart TD
    S[node 3 stopped answering] --> D[it is dead]
    S --> N[only its network is cut]
    D --> A[start its work elsewhere:<br/>correct]
    N --> B[start its work elsewhere:<br/>now two copies run]
    B --> W[web server: fine]
    B --> X[two databases that write<br/>to one disk: data lost]
```

No timeout can tell the two apart. A longer one only makes you wrong later. So for work that must exist once, the old copy must be *stopped for certain* first. That is called **fencing**. There are two ways: something outside cuts it off (its power, or its disk), or it ends itself when it can't renew its lease. This is why Kubernetes gives a *StatefulSet* pod no replacement while its node is silent, and why its docs warn that [deleting one by force](https://kubernetes.io/docs/tasks/run-application/force-delete-stateful-set-pod/) can leave two.

## How a guest detects a dead daemon

hostbox uses the second way inside one host. Process 1 in every guest watches a file that `hostboxd` touches on each round. After five minutes without a touch, the guest ends itself ([the dead-man lease](/hostbox/spec/ops/#crash-recovery)). So a dead `hostboxd` can't leave machines running for ever, with nobody able to stop them.

**It covers a dead `hostboxd`, not a cut-off host.** If only the network of the host is cut, `hostboxd` there is well, and goes on renewing. So "many hosts" would need one more lease: each host stops renewing its guests when *it* can't reach the central store. You would also need a store that survives any one host, a scheduler, a way to reach a machine that moved, and the hardest one: its **disk**, which is on the old host.

## Why a Firecracker guest outlived its lease

**The lease that nobody watched.** The rule said that every guest ends within five minutes. On Docker it did. On Firecracker, a guest was still running 345 seconds after `hostboxd` stopped. The watcher lived in the containers' process 1, and a microVM has a different one, which had never heard of the lease.

There had been a sign: a warning, "renewing the lease exited 1", on healthy machines. It had been read as a harmless race. It was every renewal, failing, every time.

| Before | Now |
|---|---|
| The lease is watched on Docker only | Process 1 watches it on both |
| After `hostboxd` stops: still there at 345 s | Gone after 293 s |

A lease has two sides. The one that renews can't tell whether anybody is at the other end.

## When is it safe to restart work elsewhere?

**Why not Kubernetes from the start?** The smallest one here took 640 MB before it ran anything. You also get a second system that can be down, with its own upgrades. For one host and one owner, a loop you can read wins. It starts to pay when you have many computers, many services, and people whose job is to run it.

**Could Kubernetes run machines like hostbox's?** Partly. A pod is a container, with chapter 2's wall, and a [RuntimeClass](https://kubernetes.io/docs/concepts/containers/runtime-class/) can put a stronger one round it. Suspend, a disk that outlives each run, and "stop when idle" are not what a Deployment is for. You would write your own controller.

**Why not just retry on another host after ten seconds?** Then every slow network becomes a duplicate. Five minutes is a choice between two harms: being down, and being double.

## Check yourself

1. What happens, step by step, between `kubectl apply` and a running pod?
2. A pod is `Pending`, and the node's CPU is 5% busy. How can that be?
3. A node goes silent. Why not start its database elsewhere at once?
4. What does a readiness probe protect, and how is it different from a liveness probe?
5. **A trade-off.** A team has one server and six services, and wants Kubernetes "to be ready to grow". What do you say?

<details>
<summary>Answers</summary>

1. The API server checks the object and stores it. The Deployment controller makes a ReplicaSet, and that one's controller makes pods with no node. The scheduler picks a node for each and writes it down. That node's kubelet sees it, pulls the image, starts the containers, and reports. No part calls the next one: each watches the API server, the only door to the store.
2. The scheduler counts requests, not use. The room is promised to pods that aren't using it. Fix the requests, or add a node.
3. Silent isn't dead. If only the network failed, two copies would write. Fence the old one first, or use a database where most of the copies must agree before a write counts. A copy that is cut off is alone, so it can't commit.
4. Readiness decides whether traffic goes there, and whether a rollout may go on. [Liveness](https://kubernetes.io/docs/concepts/configuration/liveness-readiness-startup-probes/) decides whether to restart the container. A liveness probe that checks the database restarts every copy when the database is slow, which makes a bad day worse.
5. On one server it can't survive the loss of that server, which is its main gift, and it adds a system to run. What they do get is rollouts, restarts, and a common way to describe services. A fair answer: containers with a process manager now, configuration kept as files, and move when a second server is needed for real. The other side is fair too: if the team already knows Kubernetes, or can rent a managed one, the cost is much smaller.

</details>

**Next:** [15. Databases](/hostbox/guide/15-databases/): the store that every one of these loops trusts.
