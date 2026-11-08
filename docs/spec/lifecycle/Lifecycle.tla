---------------------------- MODULE Lifecycle ----------------------------
(***************************************************************************)
(* hostbox machine lifecycle.                                                *)
(*                                                                         *)
(* Two stores exist. The database holds mstate, op and slot. The runtime   *)
(* holds instances (rt), memory images (image) and disks (disk). No action *)
(* changes both stores, so every interleaving of a crash between a runtime *)
(* effect and its database commit is a reachable state.                    *)
(*                                                                         *)
(* The converger keeps no memory of its own. Each converger action reads   *)
(* both stores and makes one change. An API crash therefore loses only the *)
(* reaper's pending observation (watch).                                   *)
(*                                                                         *)
(* A restored guest is tracked from the moment it executes, not from the   *)
(* database commit. An instance restored from a memory image exists paused *)
(* first. Once its guest runs, any image still on disk is out of date.     *)
(***************************************************************************)
EXTENDS Naturals, FiniteSets

CONSTANTS
    Machines,       \* machine ids
    InstIds,        \* instance ids; an id is reused only after its instance is gone
    Capacity,       \* number of slots on the host
    MaxReboots,     \* bound on host reboots, keeps the model finite
    CanSuspend,     \* TRUE when the runtime can save memory to disk
    ReserveFirst,   \* TRUE: slot row is committed before the instance is created (the design)
    ReaperCAS,      \* TRUE: the reaper's write is refused if the machine changed since it looked (the design)
    ConsumeImage,   \* TRUE: a resume deletes the memory image before the machine counts as running (the design)
    RestorePaused   \* TRUE: a restored guest stays paused until its memory image is gone (the design)

NoM == "none"

VARIABLES
    mstate,     \* database: lifecycle state of each machine
    op,         \* database: the active operation of each machine, or "none"
    slot,       \* database: instance id that holds a slot for the machine, or 0
    rt,         \* runtime: instance id -> machine whose disk it has attached, or NoM
    image,      \* runtime: a memory image of the machine exists on disk
    disk,       \* runtime: the machine's data disk exists
    watch,      \* reaper memory: it saw this machine idle and has not acted yet
    touched,    \* ghost: the machine changed after the reaper looked
    reapedStale,\* ghost: the reaper acted on a machine that had changed since it looked
    paused,     \* runtime: the machine's instance was restored and its guest has not executed yet
    stale,      \* ghost: the guest has executed since the memory image was taken
    restoredStale, \* ghost: an instance was restored from an image its guest had already run past
    reboots     \* count of host reboots so far

vars == <<mstate, op, slot, rt, image, disk, paused, watch, touched, reapedStale, stale, restoredStale, reboots>>

Stable       == {"absent", "stopped", "running", "suspended", "error", "deleted"}
Transitional == {"creating", "starting", "stopping", "suspending", "resuming", "deleting"}
States       == Stable \cup Transitional
Ops          == {"none", "create", "start", "stop", "suspend", "resume", "delete"}

InstancesOf(m) == {i \in InstIds : rt[i] = m}
SlotsUsed      == Cardinality({m \in Machines : slot[m] # 0})
FreeIds        == {i \in InstIds : rt[i] = NoM /\ \A m \in Machines : slot[m] # i}

Init ==
    /\ mstate = [m \in Machines |-> "absent"]
    /\ op = [m \in Machines |-> "none"]
    /\ slot = [m \in Machines |-> 0]
    /\ rt = [i \in InstIds |-> NoM]
    /\ image = [m \in Machines |-> FALSE]
    /\ disk = [m \in Machines |-> FALSE]
    /\ watch = [m \in Machines |-> FALSE]
    /\ touched = [m \in Machines |-> FALSE]
    /\ reapedStale = FALSE
    /\ stale = [m \in Machines |-> FALSE]
    /\ paused = [m \in Machines |-> FALSE]
    /\ restoredStale = FALSE
    /\ reboots = 0

\* Every database write to a machine goes through here. It marks the machine as
\* changed for a reaper that is still holding an older observation.
Db(m, s, o, sl) ==
    /\ mstate' = [mstate EXCEPT ![m] = s]
    /\ op' = [op EXCEPT ![m] = o]
    /\ slot' = [slot EXCEPT ![m] = sl]
    /\ touched' = [touched EXCEPT ![m] = watch[m]]

DbOnly == UNCHANGED <<rt, image, disk, paused, watch, reapedStale, stale, restoredStale, reboots>>
RtOnly == UNCHANGED <<mstate, op, slot, watch, touched, reapedStale, reboots>>
Mem    == <<paused, stale, restoredStale>>

\* A new instance of m appears. A cold start executes at once. A restore executes at once
\* only in the mutant; in the design it waits, paused, for Unpause. Guest execution while an
\* image exists makes that image stale. Restoring from a stale image is the bug I13 forbids.
Boot(m) ==
    LET wait == mstate[m] = "resuming" /\ RestorePaused IN
    /\ paused' = [paused EXCEPT ![m] = wait]
    /\ stale' = [stale EXCEPT ![m] = IF wait THEN stale[m] ELSE image[m]]
    /\ restoredStale' = (restoredStale \/ (mstate[m] = "resuming" /\ stale[m]))

(***************************** API requests *******************************)

ReqCreate(m) ==
    /\ mstate[m] = "absent"
    /\ Db(m, "creating", "create", 0) /\ DbOnly

ReqStart(m) ==
    /\ mstate[m] = "stopped" /\ op[m] = "none"
    /\ Db(m, "starting", "start", 0) /\ DbOnly

ReqStop(m) ==
    /\ mstate[m] = "running" /\ op[m] = "none"
    /\ Db(m, "stopping", "stop", slot[m]) /\ DbOnly

ReqSuspend(m) ==
    /\ CanSuspend
    /\ mstate[m] = "running" /\ op[m] = "none"
    /\ Db(m, "suspending", "suspend", slot[m]) /\ DbOnly

ReqResume(m) ==
    /\ mstate[m] = "suspended" /\ op[m] = "none"
    /\ Db(m, "resuming", "resume", 0) /\ DbOnly

\* Delete wins over any other operation. The converger finishes it from wherever
\* the superseded operation stopped.
ReqDelete(m) ==
    /\ mstate[m] \notin {"absent", "deleting", "deleted"}
    /\ Db(m, "deleting", "delete", slot[m]) /\ DbOnly

\* A start or resume still waiting for a slot gives way to the operation that rests
\* the machine where it was. A token revoked with a stop does this.
Withdraw(m) ==
    /\ mstate[m] \in {"starting", "resuming"} /\ slot[m] = 0
    /\ IF mstate[m] = "starting"
       THEN Db(m, "stopping", "stop", 0)
       ELSE Db(m, "suspending", "suspend", 0)
    /\ DbOnly

(******************************* Converger ********************************)

MakeDisk(m) ==
    /\ mstate[m] = "creating" /\ ~disk[m]
    /\ disk' = [disk EXCEPT ![m] = TRUE]
    /\ UNCHANGED <<rt, image>> /\ UNCHANGED Mem /\ RtOnly

CommitCreated(m) ==
    /\ mstate[m] = "creating" /\ disk[m]
    /\ \/ Db(m, "starting", "create", 0)     \* desiredState running
       \/ Db(m, "stopped", "none", 0)        \* desiredState stopped
    /\ DbOnly

CreateFail(m) ==
    /\ mstate[m] = "creating"
    /\ Db(m, "error", "none", 0) /\ DbOnly

\* The slot row names the instance before the instance exists.
AcquireSlot(m) ==
    /\ ReserveFirst
    /\ mstate[m] \in {"starting", "resuming"} /\ slot[m] = 0
    /\ SlotsUsed < Capacity
    /\ \E i \in FreeIds : Db(m, mstate[m], op[m], i)
    /\ DbOnly

Launch(m) ==
    /\ mstate[m] \in {"starting", "resuming"} /\ slot[m] # 0
    /\ rt[slot[m]] = NoM
    /\ mstate[m] = "resuming" => image[m]
    /\ rt' = [rt EXCEPT ![slot[m]] = m]
    /\ Boot(m)
    /\ UNCHANGED <<image, disk>> /\ RtOnly

\* The runtime lets a restored guest run. In the design the image is gone by then.
Unpause(m) ==
    /\ mstate[m] = "resuming" /\ slot[m] # 0
    /\ rt[slot[m]] = m /\ paused[m]
    /\ ConsumeImage => ~image[m]
    /\ paused' = [paused EXCEPT ![m] = FALSE]
    /\ stale' = [stale EXCEPT ![m] = image[m]]
    /\ UNCHANGED <<rt, image, disk, restoredStale>> /\ RtOnly

\* Mutant, enabled only when ReserveFirst is FALSE: create the instance, record it later.
LaunchUnreserved(m) ==
    /\ ~ReserveFirst
    /\ mstate[m] \in {"starting", "resuming"} /\ slot[m] = 0
    /\ InstancesOf(m) = {}
    /\ mstate[m] = "resuming" => image[m]
    /\ \E i \in FreeIds : rt' = [rt EXCEPT ![i] = m]
    /\ Boot(m)
    /\ UNCHANGED <<image, disk>> /\ RtOnly

RecordSlot(m) ==
    /\ ~ReserveFirst
    /\ mstate[m] \in {"starting", "resuming"} /\ slot[m] = 0
    /\ \E i \in InstancesOf(m) : Db(m, mstate[m], op[m], i)
    /\ DbOnly

\* The guest is already executing here. Staleness was recorded when it began, in Boot or Unpause.
CommitRunning(m) ==
    /\ mstate[m] \in {"starting", "resuming"} /\ slot[m] # 0
    /\ rt[slot[m]] = m /\ ~paused[m]
    /\ ConsumeImage => ~image[m]
    /\ Db(m, "running", "none", slot[m]) /\ DbOnly

\* A start or a resume that cannot finish becomes a stop.
GiveUp(m) ==
    /\ mstate[m] \in {"starting", "resuming"}
    /\ Db(m, "stopping", "stop", slot[m]) /\ DbOnly

SnapImage(m) ==
    /\ mstate[m] = "suspending" /\ slot[m] # 0
    /\ rt[slot[m]] = m /\ ~image[m]
    /\ image' = [image EXCEPT ![m] = TRUE]
    /\ stale' = [stale EXCEPT ![m] = FALSE]
    /\ UNCHANGED <<rt, disk, paused, restoredStale>> /\ RtOnly

\* The instance died before its memory was saved. The suspend becomes a stop.
SuspendFail(m) ==
    /\ mstate[m] = "suspending" /\ ~image[m]
    /\ slot[m] # 0 => rt[slot[m]] = NoM
    /\ Db(m, "stopping", "stop", slot[m]) /\ DbOnly

Destroy(m) ==
    /\ slot[m] # 0 /\ rt[slot[m]] = m
    /\ \/ mstate[m] \in {"stopping", "deleting"}
       \/ mstate[m] = "suspending" /\ image[m]
    /\ rt' = [rt EXCEPT ![slot[m]] = NoM]
    /\ paused' = [paused EXCEPT ![m] = FALSE]
    /\ UNCHANGED <<image, disk, stale, restoredStale>> /\ RtOnly

\* A memory image is kept only while the machine is suspended or on its way in or out.
\* A resume deletes it once the restored instance exists and before its guest runs.
DropImage(m) ==
    /\ image[m]
    /\ \/ mstate[m] \in {"stopping", "deleting", "error"}
       \/ mstate[m] = "resuming" /\ slot[m] # 0 /\ rt[slot[m]] = m
       \/ mstate[m] = "running" /\ ~ConsumeImage
    /\ image' = [image EXCEPT ![m] = FALSE]
    /\ stale' = [stale EXCEPT ![m] = FALSE]
    /\ UNCHANGED <<rt, disk, paused, restoredStale>> /\ RtOnly

CommitStopped(m) ==
    /\ mstate[m] = "stopping"
    /\ InstancesOf(m) = {} /\ ~image[m]
    /\ Db(m, "stopped", "none", 0) /\ DbOnly

CommitSuspended(m) ==
    /\ mstate[m] = "suspending"
    /\ InstancesOf(m) = {} /\ image[m]
    /\ Db(m, "suspended", "none", 0) /\ DbOnly

RemoveDisk(m) ==
    /\ mstate[m] = "deleting" /\ disk[m]
    /\ InstancesOf(m) = {}
    /\ disk' = [disk EXCEPT ![m] = FALSE]
    /\ UNCHANGED <<rt, image>> /\ UNCHANGED Mem /\ RtOnly

CommitDeleted(m) ==
    /\ mstate[m] = "deleting"
    /\ InstancesOf(m) = {} /\ ~image[m] /\ ~disk[m]
    /\ Db(m, "deleted", "none", 0) /\ DbOnly

(******************************* Reconciler *******************************)

\* A running machine whose instance is gone, with no operation that asked for it.
ReconcileLost(m) ==
    /\ mstate[m] = "running" /\ op[m] = "none"
    /\ slot[m] # 0 /\ rt[slot[m]] = NoM /\ ~image[m]
    /\ Db(m, "stopped", "none", 0) /\ DbOnly

\* An instance that no slot row names is destroyed.
KillOrphan(i) ==
    /\ rt[i] # NoM /\ slot[rt[i]] # i
    /\ rt' = [rt EXCEPT ![i] = NoM]
    /\ paused' = [paused EXCEPT ![rt[i]] = FALSE]
    /\ UNCHANGED <<image, disk, stale, restoredStale>> /\ RtOnly

(********************************* Reaper *********************************)

ReaperLook(m) ==
    /\ mstate[m] = "running" /\ op[m] = "none" /\ ~watch[m]
    /\ watch' = [watch EXCEPT ![m] = TRUE]
    /\ touched' = [touched EXCEPT ![m] = FALSE]
    /\ UNCHANGED <<mstate, op, slot, rt, image, disk, paused, reapedStale, stale, restoredStale, reboots>>

ReaperAct(m) ==
    /\ watch[m]
    /\ watch' = [watch EXCEPT ![m] = FALSE]
    /\ IF mstate[m] = "running" /\ op[m] = "none" /\ (~ReaperCAS \/ ~touched[m])
       THEN /\ mstate' = [mstate EXCEPT ![m] = "stopping"]
            /\ op' = [op EXCEPT ![m] = "stop"]
            /\ reapedStale' = (reapedStale \/ touched[m])
       ELSE UNCHANGED <<mstate, op, reapedStale>>
    /\ touched' = [touched EXCEPT ![m] = FALSE]
    /\ UNCHANGED <<slot, rt, image, disk, paused, stale, restoredStale, reboots>>

(******************************** Failures ********************************)

\* The API process dies and starts again. It loses what the reaper remembered.
ApiCrash ==
    /\ \E m \in Machines : watch[m]
    /\ watch' = [m \in Machines |-> FALSE]
    /\ touched' = [m \in Machines |-> FALSE]
    /\ UNCHANGED <<mstate, op, slot, rt, image, disk, paused, reapedStale, stale, restoredStale, reboots>>

\* The host reboots. Every instance dies. Disks and memory images stay.
HostReboot ==
    /\ reboots < MaxReboots
    /\ \E i \in InstIds : rt[i] # NoM
    /\ rt' = [i \in InstIds |-> NoM]
    /\ watch' = [m \in Machines |-> FALSE]
    /\ touched' = [m \in Machines |-> FALSE]
    /\ paused' = [m \in Machines |-> FALSE]
    /\ reboots' = reboots + 1
    /\ UNCHANGED <<mstate, op, slot, image, disk, reapedStale, stale, restoredStale>>

\* Nothing is left to do: every machine is deleted, or nothing was ever created.
Done ==
    /\ \A m \in Machines : mstate[m] = "deleted"
    /\ UNCHANGED vars

Next ==
    \/ \E m \in Machines :
        \/ ReqCreate(m) \/ ReqStart(m) \/ ReqStop(m) \/ ReqSuspend(m) \/ ReqResume(m) \/ ReqDelete(m)
        \/ Withdraw(m)
        \/ MakeDisk(m) \/ CommitCreated(m) \/ CreateFail(m)
        \/ AcquireSlot(m) \/ Launch(m) \/ LaunchUnreserved(m) \/ RecordSlot(m)
        \/ Unpause(m) \/ CommitRunning(m) \/ GiveUp(m)
        \/ SnapImage(m) \/ SuspendFail(m) \/ Destroy(m) \/ DropImage(m)
        \/ CommitStopped(m) \/ CommitSuspended(m) \/ RemoveDisk(m) \/ CommitDeleted(m)
        \/ ReconcileLost(m) \/ ReaperLook(m) \/ ReaperAct(m)
    \/ \E i \in InstIds : KillOrphan(i)
    \/ ApiCrash \/ HostReboot \/ Done

Spec == Init /\ [][Next]_vars

(******************************* Invariants *******************************)

TypeOK ==
    /\ mstate \in [Machines -> States]
    /\ op \in [Machines -> Ops]
    /\ slot \in [Machines -> InstIds \cup {0}]
    /\ rt \in [InstIds -> Machines \cup {NoM}]
    /\ image \in [Machines -> BOOLEAN]
    /\ disk \in [Machines -> BOOLEAN]
    /\ stale \in [Machines -> BOOLEAN]
    /\ paused \in [Machines -> BOOLEAN]

\* I1. A disk is attached to at most one instance.
OneInstancePerDisk == \A m \in Machines : Cardinality(InstancesOf(m)) <= 1

\* I2. The slot rows never exceed the host's capacity.
SlotsWithinCapacity == SlotsUsed <= Capacity

\* I3. Every instance is named by its machine's slot row.
EveryInstanceHasSlot == \A i \in InstIds : rt[i] # NoM => slot[rt[i]] = i

\* I4. Two machines never share an instance id.
SlotsAreDistinct == \A m, n \in Machines : (m # n /\ slot[m] # 0) => slot[m] # slot[n]

\* I5. A machine at rest holds no slot.
RestHoldsNoSlot ==
    \A m \in Machines : mstate[m] \in {"absent", "stopped", "suspended", "error", "deleted", "creating"} => slot[m] = 0

\* I6. A machine has an operation exactly while it is between two resting states.
OpMatchesState == \A m \in Machines : (op[m] = "none") <=> (mstate[m] \in Stable)

\* I7. A suspended machine has its disk and a memory image taken from its latest run.
SuspendedIsRestorable == \A m \in Machines : mstate[m] = "suspended" => image[m] /\ disk[m] /\ ~stale[m]

\* I8. A stopped machine has its disk and no memory image, so a start can never boot old memory.
StoppedIsCold == \A m \in Machines : mstate[m] \in {"stopped", "starting"} => disk[m] /\ ~image[m]

\* I13. A resume never restores memory that is older than the machine's latest run.
\* Checked at the restore itself: Boot records every restore from a stale image.
ResumeUsesFreshImage == ~restoredStale

\* I9. A running machine has its disk.
RunningHasDisk == \A m \in Machines : mstate[m] \in {"running", "stopping", "suspending"} => disk[m]

\* I10. A deleted machine leaves nothing behind.
DeletedLeavesNothing ==
    \A m \in Machines : mstate[m] = "deleted" => ~disk[m] /\ ~image[m] /\ slot[m] = 0 /\ InstancesOf(m) = {}

\* I11. The reaper never stops a machine that changed after the reaper looked at it.
ReaperActsOnFreshRead == ~reapedStale

\* I12. A runtime without memory snapshots never holds an image or a suspended machine.
NoSuspendWithoutCapability ==
    ~CanSuspend => \A m \in Machines : ~image[m] /\ mstate[m] \notin {"suspending", "suspended", "resuming"}

=============================================================================
