# What the limits hold

Choose a runtime by what a guest could do if its code went wrong. Docker Desktop is for development. Firecracker's isolation is designed, not shown. Its attacks have run only under nested virtualization on one arm64 Mac. No outside security review has been done.

| Question | Docker on Linux | Firecracker | Fake |
|---|---|---|---|
| What runs the command? | A container sharing the host kernel | A microVM with its own kernel under KVM | A test double with simulated effects |
| What bounds memory, CPU and processes? | Host cgroups | The microVM and host limits | Simulated accounting only |
| Can a guest fill the host disk? | Yes without a qualifying XFS mount and project quotas | The guest disk image has a fixed size. Host storage can still run out. | No real guest filesystem to test |
| Can a stopped machine keep processes? | No | Stop ends them. Suspend saves memory instead. | Tests can simulate suspend |
| What can you conclude from a pass? | The tested limits held on that kernel | The tested limits held on that KVM setup | The control path worked in the model |

Run only code on Docker that you would run as an unprivileged user on the host. A reachable kernel bug can give a guest root. A disk budget controls admission. For Docker, check that the installer actually set up project quotas before relying on a size limit.

## What remains in the owner's hands

- An owner token controls the hostbox install. The installed daemon runs as root.
- An agent can use every tool its token allows, including after a prompt injection. The database keeps each machine's last 200 command lines in plain text.
- By default guests have no network. An allowlisted destination can receive anything the guest can read. Proxy credentials can spend real quota.

See the [runtime comparison](/hostbox/spec/runtime/#what-each-runtime-can-do), [threat model](/hostbox/spec/security/) and [attacks](/hostbox/spec/isolation/#the-attacks). [Run a host](/hostbox/how-to/run-a-host/#look-first) explains how to check a particular install.
