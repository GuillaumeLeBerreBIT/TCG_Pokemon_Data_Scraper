# Finish the Pokémon Shorts publishing desk

## Problem Statement

I can see which Pokémon set is up next, but I still cannot choose one in the local rehearsal, watch its run advance and play the finished Short from my phone. The end-to-end dry-run test writes a few placeholder bytes. It passes even if the worker cannot encode video, find music or serve the resulting MP4. Before I move publishing to the homelab, I also need to control when scheduled work starts, resolve historical set names and prove I can recover the publishing records.

## Solution

Deliver a playable preview first. From the publishing desk, choose a recorded set, create its video, follow the run and play or download the MP4 with sound. For a supervised rollout, add controls to pause scheduled publishing and resolve imported names. Finish with a staging rehearsal and a tested database restore. The actual switch to live publishing is a separate operator action.

## User Stories

1. As an operator, I want to see which sets have recorded preview inputs, so that I can choose a set whose cards I will actually see.
2. As an operator, I want to start a Short for that set without supplying provider credentials, so that I can rehearse on a local machine.
3. As an operator, I want an explanation when my chosen set has too few usable cards or missing assets, so that I can decide what to try next.
4. As an operator, I want to see the run advance from selection through rendering without refreshing the page, so that I can tell when the Short is ready.
5. As an operator, I want to play the result with sound on my phone, so that I can judge card legibility, pacing and music together.
6. As an operator, I want to reopen the run and download the same MP4, so that I can review it later without another render.
7. As an operator, I want the run to show its rehearsal status, so that I know whether a video was published and whether the set counts toward coverage.
8. As an operator, I want a failed render to show a reason and a retry action, so that I can recover using inputs already fetched.
9. As an operator, I want to pause scheduled publishing while keeping my Brussels-time slots, so that I can run a supervised rehearsal or upload.
10. As an operator, I want Home to show the pause and any work already in flight, so that I know what can still finish.
11. As an operator, I want to resume at the next scheduled slot, so that missed slots do not produce a burst of runs.
12. As an operator, I want the history alert to list each unmatched name and let me choose its catalog expansion, so that I can clear the live-run blocker.
13. As an operator, I want resolving a name to preserve the imported monthly totals and current-cycle coverage, so that a previously published set is not picked a second time.
14. As a homelab maintainer, I want to restore a staging database backup into a fresh database and inspect it through the desk, so that I know which publishing records I can recover.
15. As a homelab maintainer, I want a rehearsed handover with a rollback order, so that exactly one scheduler owns live publishing.

## Implementation Decisions

- **Playable preview comes first.** Use the existing manual set selection, run queue, single worker and run detail. Use the manual-oversight proposal's **Create video** action for render-only work. In dry run, identify it as a preview. A specific selection either renders that set or reports its eligibility or asset problem. Keep automatic fallback for automatic queue selection.
- **Make recorded inputs truthful.** The recorded client currently returns the same Crown Zenith card response for every set and one placeholder image for every URL. Support at least one named sample with matching set metadata, recognizable card artwork, logo and locally available audio suitable for redistribution or supplied on a documented local mount. Identify sample assets in the rehearsal. Use the normal video encoder and existing Short layout. The running rehearsal must work with external network access disabled.
- **Serve the worker's output through the private dashboard.** Link the run to a durable MP4 on the shared media volume. Support browser playback, seeking and download. Show an unavailable state if the file has expired or is missing. Refresh active stage, log and outcome while the run advances and stop refreshing on completion. Preserve the existing dry-run budget and coverage rules.
- **Store a schedule pause separately from the slot list.** The pause survives a worker restart. It prevents new scheduled publishing runs, including scheduled retries. It allows a deliberately submitted manual run and lets work already underway finish. On resume, wait for the next due Brussels slot. This control is separate from the broader manual-oversight proposal's pause on all new uploads.
- **Complete history resolution through the desk.** Reuse the history importer and its live-run blocker. Link the existing alert to a form, validate the catalog selection and make repeated submissions safe. Preserve enough import information to distinguish the current cycle from older months. Only a name used in the current cycle can add current-cycle coverage. Keep the blocker until the final unmatched name is resolved.
- **Rehearse recovery and handover.** Use separate rehearsal and live databases. Document how to create a Postgres backup, restore into an isolated database and verify records. Record which media volumes must be preserved separately for playback. At cutover, disable legacy cron and its state writes, perform one authorized manual live upload with the homelab schedule paused, verify the YouTube link and coverage, then enable the new schedule. Rollback begins by pausing homelab scheduling and settling any in-flight or uncertain upload before re-enabling legacy publishing.

## Testing Decisions

- Use the dashboard as the acceptance boundary. Submit the operator's action over HTTP, let the worker claim the job against real Postgres and inspect the resulting screen and media. Follow the existing end-to-end dry-run, run detail, scheduler and history-import tests. Assert visible results and external effects.
- In one Docker acceptance run, seed a supported set and render with the real encoder, recorded card inputs and local audio. Use no live credentials or external network. Verify that the MP4 decodes, has portrait video, a non-empty audio stream and positive duration, and plays and seeks through the dashboard. Reopen the run after a restart and download the same file. Expect zero provider calls, zero confirmed uploads and no new published coverage.
- Use the existing injected renderer and controlled clock for fast tests of missing assets, insufficient cards, retry, missing output, pause across restart and resume across a missed slot. Verify that the selected set never silently changes, a paused slot creates no publishing work, and an explicit manual run still works.
- Rehearse history import with a current-cycle name and an older name that both require mapping. Follow the alert, resolve each, repeat a submission and verify the blocker, monthly totals and next eligible set from the desk.
- Restore a staging backup into an empty database and compare the catalog, queue order, coverage, confirmed and uncertain upload records, mappings and schedule settings. With its media volume mounted, open a retained preview. Record the result before the live handover.

## Out of Scope

The broader manual-oversight design covers editing draft metadata, uploading an approved version, separate render windows and upload slots, version comparison and notifications. Those can build on the saved MP4 after this milestone. This issue also excludes changes to the ranking algorithm and execution of the production cutover.

## Further Notes

The dashboard layout, queue controls, run stages, API budget accounting and uncertain-upload reconciliation already exist. The first demo is complete when someone can open the local desk, choose the recorded set and watch its Short with sound. The release-readiness milestone additionally requires the operator controls, a staging run and restore evidence. The runbook proposes nightly backups with 14-day retention. The operator still needs to confirm that policy before live use.
