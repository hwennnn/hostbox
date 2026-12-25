# Lifecycle model

`Lifecycle.tla` is a TLA+ model of how a machine moves between states. TLC checked it, and the design passes every rule. Four deliberately broken variants each break the rule they should.

## What the model contains

The model has two stores, as the real system does. The database holds each machine's state, its active operation, and its slot row. The runtime holds instances, memory images, and disks. No action changes both stores. A crash between a runtime effect and its database commit is therefore an ordinary reachable state, and TLC visits all of them.

The converger keeps no memory. Each converger action reads both stores and makes one change. An API crash loses only what the reaper remembered.

| Scenario | Where it is in the model |
|---|---|
| API crash mid-transition | Every converger step is its own action, so every partial sequence is reachable. `ApiCrash` also clears the reaper's memory |
| Host reboot | `HostReboot` kills every instance and keeps disks and memory images |
| Reaper racing a resume | `ReaperLook` and `ReaperAct` are two actions. Any request can run between them |
| Slot accounting | `AcquireSlot`, `Launch`, `Destroy`, and the commit actions. Rules I2 to I5 |
| A restored guest running before its image is gone | `Launch` makes a restored instance that is `paused`. `Unpause` is the moment its guest executes. The ghost `stale` is set there, and not at the database commit |
| A disk attached to two instances | Rule I1, `OneInstancePerDisk` |

## Results

TLC version 2.19 with `tla2tools.jar` 1.7.4 and OpenJDK 21. `run.sh` re-runs every config.

| Config | Constants | Distinct states | Depth | Result |
|---|---|---|---|---|
| `Lifecycle.cfg` | 2 machines, 1 slot, 1 reboot, suspend available | 13,884 | 32 | All 14 rules hold. No deadlock |
| `LifecycleDocker.cfg` | Same, suspend not available | 3,444 | 27 | All 14 rules hold. No deadlock |
| `LifecycleLarge.cfg` | 3 machines, 2 slots, 2 reboots, suspend available | 5,787,288 | 50 | No error. Plain TLC, 6 workers, 91 seconds |
| `LifecycleChart.cfg` | 1 machine, 1 slot, 1 reboot | 157 | 19 | All 14 rules hold. Draws the chart below |
| `MutantRecordLater.cfg` | `ReserveFirst = FALSE` | | | Breaks I3 in 4 steps and I2 in 10 steps |
| `MutantReaperNoCAS.cfg` | `ReaperCAS = FALSE` | | | Breaks I11 in 14 steps |
| `MutantKeepImage.cfg` | `ConsumeImage = FALSE` | | | Breaks I13 in 16 steps and I7 in 18 steps |
| `MutantRunBeforeDrop.cfg` | `RestorePaused = FALSE` | | | Breaks I13 in 15 steps |

## What each broken variant shows

**Record the slot after the instance exists.** Create the container, then record its name, with a grace period in the reaper to cover the gap. In the model, an instance exists with no slot row after 4 steps, and two machines run on one slot after 10. hostbox commits the slot row first. The instance id is chosen in that same transaction, so a crash leaves a slot without an instance, which the converger finishes, and never an instance without a slot.

**A reaper that writes without checking the revision.** The shortest failure has a host reboot in it: the reaper reads a machine as idle, the host reboots, the reconciler marks the machine stopped, a person starts it again, and the reaper then stops the fresh run. hostbox's reaper submits its stop with the revision it read. The store refuses the write when the revision moved.

**A resume that leaves the memory image in place.** Two rules break. I13 breaks in 16 steps: the machine resumes, its guest runs, the host reboots before `running` is committed, and the converger restores again from the image the guest had already run past. I7 breaks in 18 steps: the machine resumes, runs, and is suspended again. The second suspend finds an image already there, skips the save, and the machine is `suspended` with memory from the previous run. This bug was in the first draft of the model, and the rule that catches it, I13, was added because of it.

**A restored guest that runs before its image is deleted.** The order here is: restore, let the guest run, delete the image, commit `running`. The model marked the image stale at the database commit, so it never saw the gap, and that order passed all 14 rules. The model now marks the image stale when the guest executes. The old order then breaks I13 in 15 steps: the machine is suspended and resumed, the restored guest runs and writes to its disk, the host reboots before the image is deleted, and the converger launches again from the same image. Old memory is restored over a newer disk. The reviewer's probe found this sequence by hand, and steps 13 to 15 of the report (`Launch`, `HostReboot`, `Launch`) are that sequence.

hostbox now restores with the guest paused, removes the image, and only then lets the guest run. All three steps are inside the runtime's `ensure_instance` ([runtime](/hostbox/spec/runtime/#the-rules-every-runtime-keeps) rule 8). The cost is one window: a host reboot after the removal and before the guest runs loses the suspended memory. The disk is then exactly as the suspend left it, and the resume ends as a stop with `image_missing`. The model reaches that state and it breaks no rule.

## The chart

One machine, one slot. Delete is accepted in every state. The chart draws it from the two resting states only, to stay readable. The chart also hides steps that do not change the label, such as making the disk or saving memory.

```mermaid
---
title: "hostbox machine lifecycle, one machine, one slot"
---
stateDiagram-v2
  s0: No machine
  s1: Creating the disk
  s2: Deleting
  s3: Error, no usable disk
  s4: Deleted
  s5: Starting, waiting for a slot
  s6: Stopped, disk kept
  s7: Starting, slot held
  s8: Stopping
  s9: Running
  s10: Running on record, instance gone
  s11: Suspending
  s12: Suspended, memory on disk
  s13: Resuming, waiting for a slot
  s14: Resuming, slot held
  [*] --> s0
  s0 --> s1: you create
  s1 --> s3: the disk cannot be made
  s1 --> s5: the disk is ready
  s1 --> s6: the disk is ready [create asked for stopped]
  s2 --> s4: nothing is left
  s5 --> s7: a slot is free
  s5 --> s8: the start or resume fails
  s5 --> s8: a token is revoked with a stop
  s6 --> s2: you delete
  s6 --> s5: you start
  s7 --> s8: the start or resume fails
  s8 --> s6: the instance is gone
  s7 --> s9: the instance is ready
  s9 --> s8: you stop or the reaper finds it idle
  s9 --> s10: the host reboots
  s9 --> s11: you suspend
  s10 --> s8: you stop or the reaper finds it idle
  s10 --> s6: the reconciler sees the instance is gone
  s10 --> s11: you suspend
  s11 --> s8: the instance dies before memory is saved
  s11 --> s12: memory is saved, the instance is gone
  s12 --> s2: you delete
  s12 --> s13: you resume
  s13 --> s14: a slot is free
  s13 --> s8: the start or resume fails
  s13 --> s11: a token is revoked with a stop
  s14 --> s8: the start or resume fails
  s14 --> s9: the instance is ready
```

Three things in the chart are design decisions and not accidents.

- A failed start or resume becomes a stop. The machine ends `stopped` with `lastError` set. It never ends half-started.
- A failed suspend becomes a stop. If the instance dies before its memory is saved, the processes are lost and the API says so.
- "Running on record, instance gone" is a real state the system passes through after a host reboot or an OOM kill. The reconciler moves it to `stopped`. Nothing restarts it, because nothing runs unattended, unless the owner set `startOnBoot`: the reconciler then asks for an ordinary start after the reboot. That is `ReconcileLost` followed by `ReqStart`, two actions the model already has, so it needs no action of its own. `test_model_conformance.py` takes both steps on the real reducer.

## What the model leaves out

- **Snapshots.** A `snapshot` operation holds a `stopped` machine and copies its disk. It does not change the lifecycle state. A listing that fails is not read as a missing disk: the copy waits, and a `start` is refused with `operation_conflict` meanwhile. At the 120-second attempt deadline it ends `failed` with `disk_failed` whether or not the runtime answers, because the machine is already at rest, and its snapshot row goes to `deleting` to be swept. An `update_egress` ends the same way at its deadline. A lifecycle operation does not: it shows a transitional state until the runtime agrees ([ops](/hostbox/spec/ops/#crash-recovery)), and a `delete` replaces it.
- **Egress changes.** An `update_egress` operation holds a `running` machine while the proxy takes its new hosts. It does not change the lifecycle state. It never makes or starts an instance: one that is gone or not running ends it `egress_failed`, and the reconciler then stops the machine as for any lost instance. A `stop` or a `delete` replaces it, whoever sends the stop: the API, a token revoked with `stopMachines`, the reaper's idle or maximum-runtime stop, or a drain. The `update_egress` ends `failed` with `superseded`, as a `snapshot` does under a delete, and the stop goes on once the runtime call under way returns. The hosts stay in the row for the next start. A `suspend` does not replace it and waits.
- **Runtime calls that finish late.** A call made by an API process that then crashed can finish after the new process starts. For instances, the runtime refuses a second instance of one machine (rule I1), and the reconciler destroys any instance that no slot row names. For disks, the reconciler reports the orphan and does not delete it (rule I17).
- **Queue order and priority.** The model lets any waiting machine take a free slot. Order is checked by property tests on `hostbox.domain.admission`.
- **Memory size.** A slot is one unit. The real pool counts MiB and vCPUs.
- **Exec, files, desktop control, and secrets.**
- **A disk or a memory image lost outside hostbox.** Disks vanish only through `RemoveDisk` and images only through `DropImage`. The model could carry a loss action, but I7, I8, and I9 would then be false between the loss and the next reconciler tick, so they would have to become rules about what the reconciler restores. They stay as they are, and the claim is narrower: they hold while nothing outside hostbox removes a disk or an image. The reconciler's `disk_missing` and `image_missing` repairs are tested with the reconciler.
- **Whether a removal is durable.** `DropImage` is final in the model. A runtime whose removal a power loss could undo would bring a stale image back. Runtime rule 8 asks for the removal to be synced, and the contract suite cannot test a power loss.
- **The reaper's delete.** The model's reaper only stops. A deadline delete is `ReqDelete` with the reaper's revision check in front of it, and the reaper's tests cover it.
- **`remove_disk` under a live instance, and a start with no disk.** `RemoveDisk` waits until no instance of the machine is left, and `Launch` assumes the disk. The runtime enforces both with `DiskBusy` and `DiskMissing` ([runtime](/hostbox/spec/runtime/#the-rules-every-runtime-keeps) rule 10), and the contract suite tests them.
- **Liveness.** The model checks safety rules and deadlock. It does not prove that every operation ends, because a start can wait for a slot forever if nobody stops anything.

## Replaying the model against code

The reducer has a conformance test that runs random actions with injected crashes and checks rules I1 to I13 after every step. The converger's tests replay each mutant's bug path as a named test: the test must pass on the real converger and fail when the guard is removed. For `MutantRunBeforeDrop` the guard is in the runtime, so the test runs against the fake runtime with a fault between the restore and the image removal.

## Run it again

```sh
TLA2TOOLS=/path/to/tla2tools.jar JAVA=/path/to/java docs/spec/lifecycle/run.sh /tmp/hostbox-lifecycle-out
```

The script prints one exit code per config. `Lifecycle`, `LifecycleDocker`, and `LifecycleChart` exit 0. The four mutant configs exit 1.
