# Manual oversight for Pokémon TCG Shorts

Feature proposal for the homelab dashboard · 25 November 2026

## Problem Statement

When I choose a set today, the worker can fetch its cards, render a Short and immediately upload it to YouTube. I cannot stop at the finished MP4, watch it on my phone, and come back tomorrow to publish that exact version. If the selected set has too few usable cards, the worker can even move on to a different set. The time I enter in Budget starts the whole job, so I also cannot plan an overnight render and a daytime upload independently.

## Solution

Give the operator three explicit actions. **Create video** ends with a saved draft. **Upload draft** starts with a specific saved MP4. **Run full pipeline** takes a chosen set or the next queued set through confirmed upload automatically. Put draft review on the Videos page under **Drafts**, alongside **Published**. Start with independent upload pausing. A subsequent **Schedule** screen adds separate render windows and upload slots. Keep these workflows usable from the existing private, phone-friendly dashboard.

A draft is a Short being prepared for a set. A version identifies one rendered MP4. A run records an attempt to perform work. The operator should be able to find the draft from its run and see all render and upload attempts from the draft.

## User Stories

### First release — create, review and upload

1. As an operator, I want to choose **Create video** for a catalog set, so that I can generate a Short for review.
2. As an operator, I want a manual selection that fails eligibility to show the reason and actual usable card count when known, so that I decide whether to choose another set.
3. As an operator, I want to find a completed render in Drafts after closing the dashboard, so that I can review it the next day.
4. As an operator, I want to play the MP4 with sound on my phone or download it, so that I can check artwork, price legibility, pacing and music.
5. As an operator, I want to see the set, card count, music credit and proposed YouTube text together, so that I know what the viewer will see.
6. As an operator, I want to edit the proposed title and description without rendering again, so that a wording fix takes seconds.
7. As an operator, I want to upload the version I just reviewed, so that the worker uses that MP4 and my saved text.
8. As an operator, I want to see the upload attempt and resulting YouTube link, so that I can verify delivery and monthly coverage.
9. As an operator, I want to reconcile an uncertain upload from the draft, so that I can recover from a lost response without publishing twice.
10. As an operator, I want to run the full pipeline manually or on the existing schedule, so that routine Shorts can still publish unattended.
11. As an operator, I want to pause new uploads and see which drafts are waiting, so that I can keep preparing material while publishing is on hold.
12. As an operator, I want dry-run output clearly identified, so that I can rehearse the workflow with recorded data.

### Scheduling and editorial controls

13. As an operator, I want to set Brussels-time render windows, weekdays and a target number of ready drafts, so that overnight generation stops when I have enough material.
14. As an operator, I want separate upload slots with a visible assigned draft and version, so that I can see which Short will be sent at each time.
15. As an operator, I want to select automatic publishing or approval before upload, so that the amount of oversight fits my workflow.
16. As an operator, I want a seven-day schedule with renders, uploads and maintenance, so that I can replace a draft or skip one occurrence without rewriting the recurring rule.
17. As an operator, I want to see why a slot was skipped when no approved draft was ready, so that a gap in the calendar has an explanation.
18. As an operator, I want to pause scheduled renders, pause uploads, or finish the current job and then pause the worker, so that I can plan homelab maintenance.
19. As an operator, I want to inspect the ranked cards, artwork, price used and any PSA 10 badge before rendering, so that I can catch an incorrect input early.
20. As an operator, I want to re-render from saved inputs with a different background or music track and compare versions, so that I can choose which MP4 to approve.

### Additional oversight options

21. As an operator, I want Home to show the current set, stage, elapsed time, latest progress and next job, so that I can tell whether a long render is advancing.
22. As an operator, I want to resolve an unmapped historical set name directly from its alert, so that I can unblock live runs.
23. As an operator, I want to see local file size, availability and cleanup date, pin a draft, or discard an unused version, so that I can manage disk space and preserve files awaiting review.
24. As an operator, I want an optional notification linking me to a draft awaiting approval, an uncertain upload or an empty upcoming slot, so that I can act from my phone.

## Implementation Decisions

- Reuse the existing FastAPI dashboard, Postgres job queue, single worker, renderer and uploader. The dashboard submits commands and displays their recorded outcome. The worker owns rendering and provider calls.
- End **Create video** after persisting the rendered file and its draft version. Save the expansion ID, source run, available input snapshot, MP4 reference, song credit, card count and generated upload text. Serve previews and downloads through the private dashboard. Show when a file is unavailable.
- Use the same render and upload operations for the full pipeline. Existing scheduled set jobs retain their full-pipeline behavior until the operator selects a split schedule. Explicit set selection ends with an actionable reason if unusable. Automatic queue selection may continue to the next eligible set.
- Bind each upload attempt to one version and a snapshot of its upload text. Claim the version before calling YouTube. Double submissions, concurrent manual and scheduled requests, and worker restarts must resolve to one delivery or one uncertain outcome. Reconciliation must use the submitted metadata and support edited titles. An ambiguous match stays uncertain for review.
- Count coverage at confirmed delivery according to the existing cycle rules. Creating, reviewing or re-rendering a draft earns no coverage. Keep its queue reservation visible while a draft awaits publication, and release it if the draft is abandoned. Preserve the existing history and YouTube links for uploads created before drafts existed.
- Enforce an upload pause in the worker immediately before starting an upload, including the upload stage of a full-pipeline run. Let an upload already in flight finish and show that distinction in the UI. Resuming makes waiting work eligible again. Preserve the existing dry-run and TCG budget protections.
- For split scheduling, interpret windows and slots in Europe/Brussels. A slot is the requested time to start uploading. Display worker delays, pauses and empty slots. Reserve queued or in-progress renders against the draft target. Skip missed occurrences without a catch-up burst. Show maintenance timing alongside publishing activity.
- Approval applies to one version and its upload text. Changing either requires a fresh approval under a review policy. Preserve earlier versions during comparison. If source images have expired, show which inputs must be fetched again before the operator requests a re-render. Keep MP4s required for pending or uncertain uploads through cleanup.

## Testing Decisions

- **Agreed acceptance boundary.** Drive operator actions through dashboard HTTP requests, let the real scheduler and worker claim and process the resulting jobs, then assert what the operator sees and what reaches the fake uploader. Use the existing real test database, controlled clock, recorded TCG inputs, temporary storage and injected renderer. This follows the existing end-to-end dry-run, dashboard, scheduling and upload-recovery tests. Assert observable behavior and provider calls.
- **First-release acceptance.** Create a video for one set, observe a playable-media link and downloadable bytes, close and reopen the dashboard, edit the title, and upload the same version. Assert that the uploader receives those bytes and that title exactly once, with no second card fetch or render. Verify the confirmed link and one coverage update. Exercise full-pipeline and dry-run flows alongside the new flow.
- **Recovery.** Exercise an unusable manual selection, a missing MP4, a double click, a scheduled and manual claim of one draft, and a lost upload response after submission. Reconcile the edited title after restart. Confirmed, ambiguous and missing matches must produce distinguishable operator outcomes.
- **Scheduling.** Advance the clock across render windows, upload slots, a pause, a busy worker, a missed slot and a Brussels daylight-saving transition. Check the worker action, the selected draft and the reason displayed for each skip. Unapproved versions must remain pending under a review policy.
- **Follow-on controls.** Verify that re-rendering preserves the reviewed version, cleanup protects reserved media, mapping a history name clears its blocker, and a notification links to the affected item. Use recorded inputs and test doubles for external services.

## Out of Scope

The first release covers stories 1–12. Independent render windows, approval-based scheduling, version comparison and card inspection are follow-on work. Worker progress, history mapping, storage controls and notifications are independently selectable additions. Production cutover, other video formats, changes to ranking or pricing, multiple worker processes and a general homelab dashboard are outside this proposal.

## Further Notes

The existing dashboard design remains the baseline for catalog, queue, runs, coverage and API budgets. The schedule page would take over the publishing-time editor currently under Budget. Overnight hours, target draft counts and weekday upload times discussed so far were examples. Notification delivery channel and reminder timing are open choices if that option is selected.
