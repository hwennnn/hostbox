# 18. GPUs and serving models

A model's weights take up 16.38 GB on an 80 GB GPU. How many conversations fit in the remaining memory? The answer changes as people type.

You'll estimate how much memory each conversation uses and simulate a server that handles several requests together. The calculations use published hardware specifications. None of the results are GPU measurements.

hostbox agents call models over the network. hostbox runs no models and gives guests no GPUs. Firecracker supports [only a few devices](https://github.com/firecracker-microvm/firecracker/blob/v1.17.0/FAQ.md), and a GPU is absent from that list.

**Allow about 15 minutes.** You'll need chapters [7](/hostbox/guide/07-memory-sleep-and-waking-up/) and [13](/hostbox/guide/13-measuring/), and Python 3. No lab or GPU required. [Glossary](/hostbox/guide/glossary/)

## How conversation length affects memory use

hostbox's rule for memory is simple: never promise more than there is. A machine asks for 2,048 MiB, and if that isn't free, it waits ([the rules](/hostbox/spec/ops/#1000-agents-and-4-slots)). You know the size before you start.

Now compare two people using the same model. One asks a short question. The other pastes a book. Their conversations already need different amounts of memory, and both can grow.

| | A hostbox machine | A conversation with a model |
|---|---|---|
| Its size is known at the start | Yes | No. It grows with every word |
| It can be given less | It is slower, or it is refused | It stops |
| Sharing helps | A little: idle memory comes back | Very much: everybody uses the same weights |

## Model weights, the KV cache and batching

**A GPU can perform many similar calculations in parallel.** Much of the work in a language model is matrix multiplication. Thousands of operations can multiply and add different numbers at the same time.

**A model generates one token at a time.** A token can represent part of a word, a whole word or punctuation. Each new token depends on the prompt and the tokens generated so far.

**Each conversation needs its own cache.** Each attention layer saves a *key* and a *value* for each token. The model can reuse these values as it generates the next token. This **KV cache** grows with the conversation and takes up space alongside the model weights.

**The conversations share one set of weights.** A dense model uses all its weights for each step. When the server groups requests into a batch, it can read the weights once and use them for several conversations. The estimates below assume a dense model. A *mixture of experts* model uses only a subset of its weights for each token.

**There are two phases, with different limits:**

| Phase | What happens | Limited by | You feel it as |
|---|---|---|---|
| **Prefill** | Read the question, all tokens at once | Arithmetic | The wait for the first word |
| **Decode** | Write the answer, one token at a time | Memory speed | How fast the words come |

## Work it out: how many fit?

The model is Qwen3-8B. Its [config](https://huggingface.co/Qwen/Qwen3-8B/blob/main/config.json) says 36 layers, 8 key-value heads of 128 numbers, 2 bytes a number. Its weights are 16.38 GB. The card is an H100 with [80 GB, read at 3.35 TB a second](https://www.nvidia.com/en-us/data-center/h100/). Save as `fits.py` in a new private directory (run `work=$(mktemp -d) && echo "$work"` first and keep this shell open):

```python
GB = 1e9
weights = 16.38 * GB                     # Qwen3-8B, 2 bytes for each number
card, speed = 80 * GB, 3350 * GB         # H100 SXM: memory, and memory read in a second
layers, kv_heads, head_size, number = 36, 8, 128, 2
per_token = 2 * layers * kv_heads * head_size * number   # a key and a value
print(f"KV cache: {per_token / 1024:.0f} KiB a token, {per_token * 8192 / GB:.2f} GB for 8,192 tokens")
print(f"Conversations that fit: {(card * 0.9 - weights) / (per_token * 8192):.0f}")
for users in 1, 16, 46:
    read = weights + users * per_token * 8192
    steps = speed / read
    print(f"{users:3} at once: at most {steps:4.0f} tokens/s each, {steps * users:5.0f} in all")
```

```console
$ python3 "${work:?make the directory first}/fits.py"
KV cache: 144 KiB a token, 1.21 GB for 8,192 tokens
Conversations that fit: 46
  1 at once: at most  190 tokens/s each,   190 in all
 16 at once: at most   94 tokens/s each,  1501 in all
 46 at once: at most   47 tokens/s each,  2142 in all
```

**Read the last two columns against each other.** Sixteen people each get half the speed, and the card does eight times the work. That is why every model service batches, and why "tokens per second" means nothing until you ask *for one person or for all?*

These are upper limits from memory speed alone. Real numbers are lower. They are still useful: they tell you which claims can't be true, and what to change. Try `number = 1` (one byte for each number, called *quantization*; halve `weights` too) and see what moves.

## Try it: who gets the next seat?

Answers have very different lengths. The old way takes a batch of 8, and waits until *all* are finished. The newer way looks after every token: somebody finished, so somebody new sits down. Save as `batch.py` in the same directory:

```python
import random
random.seed(1)
SEATS, STEP = 8, 0.02      # 8 requests at once, 20 ms for each step of the model
jobs = [(n * 0.05, random.choice([20, 40, 80, 400])) for n in range(200)]  # arrival, tokens

def serve(join_any_time):
    waiting, seated, now, waits, work = list(jobs), [], 0.0, [], 0
    while waiting or seated:
        if join_any_time or not seated:
            while waiting and waiting[0][0] <= now and len(seated) < SEATS:
                came, tokens = waiting.pop(0)
                waits.append(now - came)
                seated.append(tokens)
        work += len(seated)
        seated = [left - 1 for left in seated if left > 1]
        now += STEP
    waits.sort()
    return now, work / (now / STEP * SEATS), waits[len(waits) // 2]

for name, rule in ("whole batches", False), ("join any step", True):
    took, busy, wait = serve(rule)
    print(f"{name}: done in {took:.0f} s, seats {busy:.0%} busy, median wait {wait:.0f} s")
```

```console
$ python3 "${work:?make the directory first}/batch.py"
whole batches: done in 194 s, seats 37% busy, median wait 92 s
join any step: done in 78 s, seats 92% busy, median wait 34 s
```

Same card, same requests, 2.5 times faster. With whole batches, a person who wanted 20 tokens keeps a seat until their neighbour's 400 are done. This is **continuous batching**. It comes from a 2022 paper, [Orca](https://www.usenix.org/conference/osdi22/presentation/yu), which calls it iteration-level scheduling.

The second big step was the memory of the notes. Reserve room for the longest possible answer, and most of it stays empty. [PagedAttention](https://arxiv.org/abs/2309.06180) cuts the KV cache into small pages and hands them out as needed. It is [chapter 7's](/hostbox/guide/07-memory-sleep-and-waking-up/) virtual memory, again. The paper reports 2 to 4 times more work from the same card. Pages can also be shared: a thousand chats that begin with the same instructions can [keep one copy](https://docs.vllm.ai/en/latest/features/automatic_prefix_caching.html) of that part.

```mermaid
flowchart LR
    Q[requests] --> A{pages free for<br/>its notes?}
    A -- no --> W[wait]
    W --> A
    A -- yes --> S[take a seat]
    S --> T[one step: a token<br/>for every seat]
    T --> D{finished?}
    D -- no --> T
    D -- yes --> F[free the seat<br/>and its pages]
    F --> A
```

Compare it with hostbox's line for a slot. It is the same drawing. The difference is that a seat's memory grows, so a server can run out in the *middle*. Then it must throw somebody's notes away and compute them again later.

## Sharing a card between strangers

A CPU can be shared safely because it was built for that, over 50 years ([chapter 4](/hostbox/guide/04-what-a-microvm-is/)). A GPU is a large device with its own memory and a large driver in the host's kernel. The ways to share one:

| Way | What it is | The wall |
|---|---|---|
| Give a container the device ([Docker's `--gpus`](https://docs.docker.com/engine/containers/gpu/)) | Programs talk to the host's driver | Weak: chapter 2's wall, plus a big driver behind it |
| Give a VM the whole card ([VFIO](https://docs.kernel.org/driver-api/vfio.html)) | The guest has the driver. The *IOMMU*, a page table for devices, lets the card touch only that guest's memory | Strong, one card for one guest |
| [Take turns](https://docs.nvidia.com/datacenter/cloud-native/gpu-operator/latest/gpu-sharing.html) on one card (*time-slicing*) | Several programs, each for a short time | Weak: no separate memory, and one can use it all |
| Cut the card in hardware ([MIG](https://docs.nvidia.com/datacenter/tesla/mig-user-guide/)) | Up to 7 slices on an H100, each with its own memory and cores | Good, in fixed sizes |
| Don't share the card, share the *service* | Everybody asks one model server | None needed around the card. The server must keep people apart |

The last fits agents well. Their untrusted code stays in a machine with no GPU. The model stays in a service that runs no stranger's code.

In Kubernetes, a GPU is a thing that a node says it has, through [a device plugin](https://kubernetes.io/docs/concepts/extend-kubernetes/compute-storage-net/device-plugins/), and a pod asks for a whole number of them. The scheduler from [chapter 14](/hostbox/guide/14-many-hosts/) then counts them like memory.

## Why Chromium loaded a renderer on a machine without a GPU

**The GPU that wasn't there.** A hostbox desktop has no GPU. But Chromium starts a "GPU process" anyway, and that loaded a whole software renderer in place of the missing card: 72 MiB of libraries, read from disk at each first start. And it bought nothing. Pages got no WebGL either way.

The surprise was the limiter. The guess for a slow start is the CPU, and Chromium used only 4 CPU seconds in 6.5, on two CPUs. What held it back was *reading*: a microVM's disk is limited to 50 MiB a second, so that no guest starves the others.

| First screen of a new desktop, median of 5 | Before | With `--disable-gpu` |
|---|---|---|
| Firecracker (disk limited) | 6.70 s | 5.42 s |
| Docker (files already in the host's memory) | 1.00 s | 1.02 s |

([The runs](/hostbox/perf/first-frame/), in a virtual machine on a Mac.) The same change is worth 1.3 seconds in one place and nothing in the other. It is the lesson of this chapter in a small case: **find what you are waiting for, bytes or sums, before you buy a faster one.**

## Batch size, latency and the cost of a cold start

**Why not a card with more arithmetic?** For decode, look at memory speed first. More arithmetic helps prefill, and training.

**Why not always the largest batch?** Each person gets slower words, and one long question makes everybody wait during its prefill. You choose a limit for the wait, and then fill up to it. It is an SLO, as in [chapter 13](/hostbox/guide/13-measuring/#the-idea-look-at-the-shape).

**Why not start a card only when somebody asks?** Sixteen gigabytes must first come from disk to the card. At 2 GB a second that is 8 seconds, before the first word. hostbox can wake a machine on demand because its memory is small.

**Why not run the model inside each agent's machine?** Then each agent needs its own 16 GB of weights, mostly idle. Shared, one copy serves 46.

## Check yourself

1. A GPU shows 100% busy, and the tokens come slowly. What do you look at?
2. What is in a KV cache, and what makes it grow?
3. Why does batching help so much with models, and what does it cost?
4. Users say the *first* word is slow, and then it flows. Which phase is that, and what could help?
5. **A trade-off.** Your product calls a hosted model. Somebody proposes to rent GPUs and run an open model instead. How do you decide?

<details>
<summary>Answers</summary>

1. "Busy" only says that some work was running. Look at the batch size, at memory speed, at how full the KV cache is, and at how many requests wait. Decode is usually held by memory, and a batch of one wastes the read.
2. A key and a value for each token, at each layer. It grows with the length of each conversation, and with the number of them.
3. The weights are read once for a step, however many people share it. The cost is a slower step for each, and more memory for notes.
4. Prefill, or the line in front of it. Shorter prompts, a shared cache for a common beginning, or prefill on other cards than decode.
5. Work out the tokens you use per second at the *busy hour* and at night. Rented cards cost the same when idle, so they need steady load. Add the people who keep it running, and a spare card. Then the things that aren't price: where the data may go, how good the open model is at *your* task, and how fast you must change models. Low or uneven use speaks for the hosted one. Large steady use, or data that may not leave, speaks for your own.

</details>

**Next:** [19. Observability](/hostbox/guide/19-observability/): how you find out which of these limits you have hit, on a system you can't stop.
