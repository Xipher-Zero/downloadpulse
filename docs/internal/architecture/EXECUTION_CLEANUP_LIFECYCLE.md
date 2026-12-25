# External execution cleanup lifecycle

DownloadPulse treats logical transfer terminality and already-launched external execution cleanup as separate durable facts.
A transfer can become `CANCELLED` or `DELETED` immediately while an executor job remains uncertain. Logical terminality never depends on a successful remote cancellation RPC, and later executor observations cannot revive the logical transfer.

## Durable reconciliation authority

Once external executor work has launched under a durable execution handle, DownloadPulse retains cleanup/reconciliation responsibility until that execution is authoritatively terminal or absent, or the executor contract returns an authoritative termination acknowledgement. Persistence alone is not sufficient: an unresolved cleanup obligation must remain automatically discoverable after process restart.

The execution attempt's existing `authorized` flag continues to mean that the core owns observation and mutation authority for that launched external execution. Authorization remains true while external state is uncertain. Cleanup completion clears authorization only after authoritative terminality, absence, or a termination acknowledgement.

## Destructive cancellation pressure

Destructive executor `cancel` calls use the normal finite retry policy. Their retry budget may be exhausted, and permanent adapter failures may stop further destructive calls. Exhausting destructive retry pressure does **not** end reconciliation ownership.

After destructive cancellation is no longer eligible, the same durable cleanup obligation remains `pending` and switches to throttled observation-only reconciliation. The retry timestamp provides bounded polling cadence. A legacy `blocked` cleanup row is a degraded unresolved obligation, not completion; it remains discoverable and is reclaimed into the live reconciliation path.

## Scheduling, leases, and restart

Cleanup reconciliation runs in the universal execution reconciliation cadence. A durable claim moves the obligation behind a lease before executor I/O, so concurrent workers cannot issue duplicate uncontrolled cleanup pressure. Failed observation or missing executor availability schedules a future reconciliation opportunity instead of hot-looping or abandoning ownership.

No second cleanup scheduler or provider-specific retry architecture exists. Restart reads the same persisted execution handle, cleanup state, retry timestamp, diagnostic, and destructive-attempt count and continues from that state.

## External terminal outcomes

`ABSENT`, `CANCELLED`, `FAILED`, and `SUCCEEDED` are authoritative external terminal observations for cleanup settlement. A successful/cancelled/skipped executor cancellation acknowledgement is also treated as authoritative termination according to the executor contract.

A late external `SUCCEEDED` observation after logical cancellation or deletion settles external uncertainty only. It does not publish delivery, materialize logical success, or resurrect the terminal parent transfer.

## Delete and filesystem safety

Delete persists the tombstone and any outstanding execution cleanup responsibility in the same repository transaction before executor I/O. Deletion therefore cannot erase responsibility for a launched external writer.

While an execution remains authorized and externally nonterminal/unknown, its target path remains conservatively reserved even if the logical transfer is deleted. Once cleanup reaches authoritative terminality or absence, authorization is cleared and that reservation can converge and be released for future work.

**Deleting the downloaded files is a separate, explicit consent (DP 1.0.19).** An ordinary Delete never touches completed material. `delete_files=true` (`DELETE /api/torrents/{id}`, or `delete_files` in a bulk delete) needs that Delete's authority and, unless the caller is an Admin, one more: every request ever recorded for the files must be the caller's own (`auth.permissions.destruction_precondition(files=True)`, AUDIT-1.0.19 A-1). The claims are every demand row, withdrawn or not, of the transfer and of each transfer whose work went into its files, followed to any depth through consolidations, candidate origins and requests settled onto a file without a proof ("unverified", `equivalence_target_artifact_id`), one that has since been cleared included: a trigger records it (`db.database.ASSOCIATION_ENDED_TRIGGER`), so a Retry, a new proof, or the failure or withdrawal of the associated file ends the association but not the claim (`TransferRepository.file_claims_many`); an account is resolved through its merges, a row with no account belongs to nobody, and a transfer among them with no row at all is itself a claim nobody owns. The tombstone's transaction reads the claims again and refuses one that was not authorized. A refusal changes nothing, the transfer's record included. The consent is written in the tombstone's own transaction, on the exact execution attempts that wrote the transfer's completed files (`execution_attempts.cleanup_state`, `_repository_base.PAYLOAD_DELETE`), so a restart continues it and nothing else can gain it. `discharge_payload_deletion` then removes a file only when it is still the regular file that attempt recorded (its whole recorded identity, filesystem and file number, and its size), under the download root and reached through no symbolic link, and no other transfer uses it: none was consolidated onto it, none has material planned there, and none is still associated with it unproven ("Consolidated · Unverified", AUDIT-1.0.19 A-M1), directly or through a file since merged into it. That holds for an Admin too, and is asked again at every stage; the association stays unproven, and once it has ended, or its transfer is deleted or cancelled, it keeps nothing. Windows checks and deletes through one handle of the file. POSIX can unlink only a name, so there it works in four stages (`filesystem.PayloadDeletion`), each committed on its own and each proving the authorization again: *take* creates a new private quarantine directory with a random name beside the files and records its name and identity with the consent; *hold* moves each file in and identifies it there; *delete* unlinks only files recorded as held; *settle* puts back whatever else is in it, never over another entry, and removes the directory. A directory is DownloadPulse's only by that recorded name and identity together: any other, whatever its name, owner or permissions, is left alone. **Accepted limits:** POSIX can neither create a directory and learn its identity in one step nor remove one on condition of its identity. Between creation and identification, another process could put a different directory under the new random name; it is accepted as the quarantine only if it is empty, owned by the same user and not writable by others. And the quarantine is identified immediately before `rmdir`, which itself refuses a directory that is not empty; another process that puts a different empty directory under that random name in between loses that empty directory, never content. Where the storage cannot keep the directory private, or its device number has changed since the download, the files are kept; directories that this leaves empty follow the ordinary retirement rules. Anything else on disk is kept. Every file, also each file of a collection, has its own recorded outcome (`deleted`, `missing`, `kept`, `failed`, `pending`; one letter per file in the same `cleanup_state` text, in the order the completion recorded them). After an interruption the quarantine is looked at before a file's own path, whose folder may be gone; a file that is, or may still be, in a quarantine is never reported missing. A decided file is never looked at again, so what its path holds later changes neither it nor the report. The caller and the Activity Log receive counts, never paths. A failed removal is retried a bounded number of times. An external client's `deleteFiles` flag is still never this consent.

These rules are provider- and executor-neutral and are part of the universal transfer-core lifecycle contract.

## Accepted limit: links lost before 1.0.19 (audit finding R1-D3, Low)

Before 1.0.19 the link between a combined download and its file was not kept when it ended without proof. The precaution for
such old downloads is by name only. It keeps some unrelated files, and in three cases it ends although the file may have
been shared, so that one account's deletion can remove another's file. Both are described for users in
`docs/authentication.md` ("Requests and withdrawal"). The three cases were found by reading; none was tested.

The operator accepted this on 2026-12-25 as a standing limit. It is decided again when new evidence widens it (downloads added
since 1.0.19, deletion by an account without that right, disclosure) or when the rules for such old downloads change.
