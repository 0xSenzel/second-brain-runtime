# Queue worker and permission recovery

## When to Use

Use when queue status, worker identity, or retry state needs diagnosis.

Separate work-item access from capture/identity failures; fixing one layer does not prove
the other is healthy.

## 1. Preserve the work item and identify the failure

- Keep the original item ID. Do not submit the URL again just to recover status.
- Record the exact status error. `PermissionError` is not a capture result; a host,
  HTTPS, or post-identity validation error is not a filesystem-permission error.
- Inspect the item record's owner, group, and mode, and the worker's UID, GID, parent,
  and command. In a Linux container, for example:

  ```bash
  python -c 'import os,stat,sys; s=os.stat(sys.argv[1]); print(f"uid={s.st_uid} gid={s.st_gid} mode={stat.S_IMODE(s.st_mode):04o} path={sys.argv[1]}")' \
    /opt/data/social-video-work/ITEM_ID/item.json
  ps -o uid=,gid=,ppid=,args= -p PID
  ```

A private JSON record written with mode `0600` is readable only by its owner. If the
worker runs under a different UID from the process checking status, correct the identity
mismatch; do not replace it with broad read permissions.

## 2. Trace the actual launcher before changing services

- Match the live PID and command to its receipt, installer, service definition, or other
  launch record. Inspect the source that actually ran; a backup file is not automatically
  the canonical launcher.
- Check the queue implementation's existing `submit`, `retry`, and `resume` paths before
  adding a persistent service. They may already spawn the worker under the caller's UID.
- A detached process reparented to PID 1 is not proof that a persistent supervisor owns
  it. Find the actual launch source and its execution UID before editing service files.
- Stop a worker only after confirming its PID still has the expected command and UID and
  that stopping it will not leave duplicate workers.

## 3. Repair only the confirmed mismatch

- If work-item ownership is wrong, use an authorized host/container context to repair
  ownership only for the affected item directories, setting the intended service UID/GID
  while preserving the private file modes. Do not run a global `chown` or `chmod`.
- Correct the actual launch source so the worker runs as the intended service account.
  Prefer the existing queue command path over adding an unmanaged daemon. If no valid
  launch path exists, report that gap rather than inventing one.
- Start or resume the worker as the intended account, verify the live process UID/GID,
  then read the same item status back before claiming recovery.

## 4. Retry by state, not by URL resubmission

| Verified state | Action |
| --- | --- |
| Status inaccessible due to permissions | Repair the confirmed access mismatch first; do not retry or resubmit yet. |
| `queued`, worker inactive | Run the supported `resume` path as the intended account. |
| `failed` or `partial` | Diagnose the recorded error, then run `retry ITEM_ID` once on that item. If the same error recurs, stop retrying and inspect `artifacts.result` plus the current status before reporting the outcome. A job-lookup or queue error such as `capture job not found` does not prove the source is inaccessible; request forwarded media only when evidence indicates the source itself could not be retrieved, otherwise report the workflow failure and preserve the item. |
| `completed` | Do not rerun it. |
| Host, HTTPS, or post-identity validation failure | Do not weaken the guard. Verify the original/canonical source and retry only when the failure is understood; stop if the same validation error recurs. |

When several failed items need retries, process them serially: retry one item, let its worker finish and release the shared worker lock, read that item's status, then retry the next. The retry path acquires this lock non-blockingly, so overlapping retry commands can fail even when both items are eligible. On lock contention, inspect the active worker and item states; do not resubmit URLs or loop retries. If a retry has just returned `queued` with no active worker, read status again after worker startup before calling `resume`; an immediate inactive snapshot may be transient.

Retrying authorizes processing, not proposal creation or staging. Keep proposal work
separate unless the user explicitly requests it.
