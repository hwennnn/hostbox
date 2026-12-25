# How Hostbox works

An agent saves two files, stops its machine and starts it again. Only one file comes back. [Chapter 1](guide/01-one-machines-life.md) traces that difference from a shell command through SQLite to the guest disk.

You can read the transcripts without running Hostbox. To install or operate it, use the [Hostbox manual](README.md).

## One host

- **Mac or Linux with [the checked source](../SETUP.md#check-the-source).** Start with chapter 1. Use the simulated runtime for the queue exercise in 3, chapters 10–13, 16 and the event stream in 17. Start a fresh Bash for each chapter and repeat the [lab setup](guide/01-one-machines-life.md#try-it).
- **Disposable Linux host.** Chapter 2 and the rest of 3 need a [Linux lab](how-to/make-a-lab.md). For 4–9, prepare [Firecracker](how-to/make-a-lab.md#5-add-firecracker). Keep these experiments off a host that runs other work.
- **Python alone.** Skip ahead to 18 or 20 to try the scheduling and signed-link examples without a GPU or a cloud account.

| Chapter | Question |
|---|---|
| [1. One machine's life](guide/01-one-machines-life.md) | Which parts of a machine survive a restart? |
| [2. What a container really is](guide/02-what-a-container-is.md) | How can one process have two different process IDs? |
| [3. Desired and actual](guide/03-desired-and-actual.md) | How does the daemon resume a request after a crash? |
| [4. What a microVM is](guide/04-what-a-microvm-is.md) | Which kernel runs guest code? Where do KVM, Firecracker and the jailer fit? |
| [5. Talking to a guest](guide/05-talking-to-a-guest.md) | How does a command reach a guest without a network interface? |
| [6. Disks that share](guide/06-disks-that-share.md) | How can a 605 MB disk take 2 ms to copy? |
| [7. Memory, sleep, and waking up](guide/07-memory-sleep-and-waking-up.md) | What happens to guest memory during suspend and resume? |
| [8. One way out](guide/08-one-way-out.md) | Where can a network policy block an outbound packet? |
| [9. The wall](guide/09-the-wall.md) | How do you tell whether an isolation test actually exercised the boundary? |
| [10. The host](guide/10-the-host.md) | What can the installer recover after a power cut or a failed upgrade? |
| [11. The desktop](guide/11-the-desktop.md) | What can an agent see when a person takes control of the desktop? |
| [12. The API](guide/12-the-api.md) | When can a client retry a create request without creating a second machine? |
| [13. Measuring](guide/13-measuring.md) | How do you distinguish an improvement from measurement noise? |

### Beyond one host

The remaining exercises take one Hostbox problem and change the scale or the environment. You’ll try Kubernetes and PostgreSQL in a disposable lab and simulate GPU scheduling in Python. Hostbox itself requires none of these.

| Chapter | Question | You need |
|---|---|---|
| [14. From one host to Kubernetes](guide/14-many-hosts.md) | What should a scheduler do when a worker stops responding? | Fresh Docker lab |
| [15. Databases](guide/15-databases.md) | How can two transactions lose an update? | Linux lab |
| [16. Services that fail well](guide/16-services.md) | When do retries prolong an outage? | Mac or Linux with a checkout |
| [17. Streaming](guide/17-streaming.md) | Why can one lost packet freeze a video stream? | Mac or Linux with a checkout, plus Linux lab for the second exercise |
| [18. GPUs and serving models](guide/18-gpus.md) | How does memory bandwidth limit inference throughput? | Python 3, no GPU |
| [19. Observability](guide/19-observability.md) | Which metrics, logs and traces explain a slow request? | Fresh Docker lab |
| [20. Cloud basics](guide/20-cloud.md) | How does a server prove its identity without storing a permanent key? | Python 3, no cloud account |

For the Linux lab, follow [steps 1–3 of the lab setup](how-to/make-a-lab.md). Chapters 14 and 19 each need a fresh Docker lab with the original daemon and `demo` still running. Chapter 14 stops both.

[Glossary](guide/glossary.md) · [Start chapter 1](guide/01-one-machines-life.md)
