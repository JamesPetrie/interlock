# Isolating the Compute Node: What to Ask the Cluster's Admins

Status: generated

For the real experiment the node that runs the model has one network path,
and that path is the interlock. This lists what stands in the way of that on
the cluster today and what we need from the admins. It is written from our
scripts and docs; what a node has beyond those is asked as a question.

## What reaches the node today

- **The engine is on another node.** Compute runs on the VM behind the
  board and calls the engine on a GPU node over the cluster's network. The
  model therefore runs on a node with no interlock in front of it.
- **The scheduler.** Both halves of the stack are Slurm jobs.
- **Shared storage.** The code, the Python environment, the keys, the run
  directory and the model are read from the shared home and scratch.
- **Logins.** We reach a node by SSH over the cluster's network.
- **The rest of the network:** name lookups, the route to the internet, and
  whatever services the node runs that talk outward.

## What we ask for

The node meant here is the GPU node that will run the model.

1. **Cabling.** The board's one port to a 1 Gbit/s copper port of the GPU
   node, the other to the frontend node, as the board's two VMs are wired
   today.
2. **That port for our frames only.** No address on it, no IPv6, no link
   discovery. Our user needs to send and receive raw Ethernet frames there:
   either the raw-socket capability on that interface, or a tap device
   bridged to it and owned by our user, as on the board's VMs today.
3. **Every other path closed for the length of a run:**
   - the node's other network interfaces, the storage network among them,
     with the shared file systems unmounted first;
   - any high-speed fabric between GPU nodes;
   - the management controller and its console;
   - if the node is a VM, the host's channels into it: further virtual
     network devices, shared folders, a guest agent, the console;
   - services on the node that talk outward: the scheduler's daemon, time
     sync, monitoring and log shipping, directory lookups.
4. **Local disk** for what can no longer be fetched: the model, the Python
   environment with its GPU libraries, the stack's code, the key directory,
   the run and log directories, and the caches that default to the home.
5. **A way to start our process on the node without the scheduler and
   without a login over the network,** a user service that starts at boot
   for example, and our user known to the node without a directory lookup.
   The connection we use for everything else rides inside that process, so
   it cannot be what starts it.
6. **An emergency console** for when the board or our process is down, with
   its use logged. The time such a path is connected counts against the
   experiment at the link's full rate, so we need to know when it was open.
7. **A core of its own for one process,** and real-time priority for it
   if that can be granted, as the earlier location did. On the board's VMs
   the stack's sender manages without; on the GPU node that is untried.

## Questions

- Can a node be taken out of the scheduler for a run, or is there a way
  for a job to survive its network being cut?
- Does the GPU node have a free 1 Gbit/s copper port, and local disk for a
  model of a few hundred GB?
- Which of the points in 3 exist on that node at all, and which of them can
  be switched off without a visit to the machine?
- What does the node need a time source for? The stack does not: compute
  takes its clock from the interlock.
- On the board's VMs, is a core given back to the host when its process
  goes idle, and how long does waking it take? Our frontend process there
  runs at about a third of its speed when its load comes in bursts, and
  at full speed once one core of the node is kept busy
  (`stack_measurements.md`, Timing, 2026-12-16). Can those VMs keep
  their cores awake (the host's idle and frequency settings), or should
  our process keep itself awake?

## What stays ours

- Staging everything on the node's disk before the cut.
- The connection for control: SSH carried through the interlock in the
  stack's own packets ([stack_milestones.md](stack_milestones.md), The
  node's other traffic). It needs nothing from the admins.
- Handing the session's key to the node over that connection.
- Proofs: they are made outside the node, from the frontend's log and a
  copy of the weights of their own.

## Not solved by any of this

- The board's design stops a few hours after it is programmed, which ends
  the node's only path with it. A run has to fit that time, or use the
  console of point 6.
- Whatever the node sends that is not inference is charged in full, the
  control connection included. The asks above do not change that; they
  only make sure that nothing leaves unmeasured.
