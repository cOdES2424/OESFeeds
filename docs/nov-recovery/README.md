# NOV feed audit and release review

Audit checkpoint [453aee15](https://github.com/cOdES2424/OESFeeds/commit/453aee15244383dec7fb3b74c75366d6c2f4149b), December 2, 2026. The audit covers the Violation Search workflow from November 9 through December 2 Central time. Its actual search dates span October 25 through November 17 because production searches one UTC calendar date 15 days back. [Workflow audit CSV](workflow-audit.csv) records all 46 runs, actual search dates, counts, page gaps and correlated RSS commits. The [November evidence baseline](november-recovery-baseline.json) contains the 64 already-published document IDs, dates, descriptions, GUIDs and commit evidence for November 9–17, plus the unresolved dates.

## Historical findings

- GitHub Actions listed 46 completed scheduled runs and no failed, cancelled, push or manual runs in the audit results. All 46 search logs were retrieved and correlated to distinct RSS commits by their run-summary and commit timestamps. A passing workflow confirms execution and an RSS write. It does not establish OCC coverage or subscriber delivery.
- OCC returned zero document rows on 30 runs. Seven runs retrieved other document rows with no keyword matches. Nine runs retrieved matching rows, including one with a persistent interior blank. No run reported a skipped page or reached the page limit. October 26 page index 0 remained blank before later pages delivered 32 matches. Every run stopped on the retried blank-page heuristic. No logs supplied an authoritative OCC record count or terminal page.
- The eight search dates with matching rows were October 26–29 and November 2, 5, 9 and 17. At least one other-rows-only run occurred for October 25, October 31 and November 7, 8 and 11. Dates that returned only empty responses during the audit were October 30 and November 1, 3, 4, 6, 10 and 12–16. Several dates with matches also had empty executions.
- On December 2, both runs searched November 17. At 4:00 a.m. Central OCC returned zero document rows after retries. At 9:27 a.m. the workflow retrieved 172 rows and published 35 matching documents. Older empty status entries used definitive wording. Feed replacement also shortened the exposure window for existing documents. For example, the 29 November 9 items were visible for about 5 hours 3 minutes before an empty November 10 search replaced them.
- November 9 had 29 matches published on November 24. The available Git history shows no document items for the next seven search dates. The November 17 run published all 35 unique matches it reported. Git history establishes an item was in RSS. Subscriber polling times, mail delivery and the set of documents missing from OCC responses remain unknown.

| November date searched | Observed production results | Unique documents in RSS history |
| --- | --- | ---: |
| 9 | 0 rows, then 232 rows with 29 matches | 29 |
| 10 | Two empty runs | 0 |
| 11 | 11 other rows with zero matches, then an empty run | 0 |
| 12–14 | Two empty runs per date | 0 |
| 15 | One empty run | 0 |
| 16 | Two empty runs | 0 |
| 17 | 0 rows, then 172 rows with 35 matches | 35 |

## Decisions in the release candidate

- The twice-daily schedule and 15-day UTC offset are retained. A normal manual run is still available through Auto with blank inputs. The main push trigger was removed so unrelated pushes and merging this candidate do not initiate an extra NOV run.
- The feed keeps its original date and GUID for each document. Legacy discovery timestamps come from the first available RSS Git commit, with migration time as the fallback for an item absent from available history. The live XML keeps up to 200 document items and one fixed-GUID status item. Temporary discovery receipts cover recent overflow without holding extra RSS items or creating a separate publication archive. Existing Git snapshots supply deduplication evidence for expired items.
- A recognized table by itself does not establish pagination completeness. Each row is validated. An explicit, consistent page count can close pagination. Where the portal provides no recognized page count, the fallback needs document rows followed by three consecutive retried blank pages without an interior gap, skipped page or repeated page. A fully blank sequence stays unverified. Verified matching rows may still be included in a routine production feed update when the search status is incomplete. Historical publishing requires an eligible complete search for each approved ID.
- Scheduled and historical writers share one Actions concurrency group. A push race triggers a fresh read and rebuild against the newest RSS without forcing or rebasing a generated feed commit. A change to the workflow or scraper during a run aborts the write and requires a fresh run.

## Authenticated recovery and release

1. Review the draft pull request and authorize **only the read-only authenticated test**. Use the existing Violation Search workflow on the review branch, with the existing `login` environment secrets. Run `mode=test`, `start_date=2026-11-09`, `end_date=2026-11-17`, and leave `approved_ids` blank. The run requires repository Actions dispatch access and any approval configured on `login`. If the environment restricts the review branch, a repository owner must choose whether to allow it or perform the read-only run after explicitly approving the merge. Run a single-date test first if the repository owner wants to verify live OCC markup or secret access before running the range.
2. Download the `nov-recovery` artifact. Compare document IDs and historical Git matches with the baseline. An item without publication evidence is a candidate. Repeat empty or incomplete dates as a read-only test so new evidence can distinguish portal inconsistency from a genuine absence. The highest priority dates are November 10 and 12–16, followed by November 11. Complete-day candidates from November 9 or 17 can also be reviewed.
3. Approve the merge separately. Check the first regular run's searched date, pagination evidence, retained GUIDs and RSS item count. Merging changes future scheduled behavior. The old feed XML is unchanged by the pull request itself.
4. If recovery is warranted, approve a short list of exact unpublished IDs separately. Use `mode=publish` on `main` with the relevant dates and reviewed IDs. The workflow reruns those dates, requires complete evidence for each approved ID, and checks current RSS and existing Git history again before pushing. Verify the resulting IDs and unchanged original document dates in the RSS commit before queuing another batch. Monitor delivery through the subscriber's own reader or mail service. No historical documents are queued or published by default.

## Validation

Local validation used Python compilation, Bash syntax validation, YAML parsing and workflow contract checks, XML parsing for the current and generated RSS, and 18 automated tests. The tests use simulated OCC responses and temporary RSS files. The push-race test used two real local Git clones and a competing RSS commit, then verified that both sets of documents survived in the remote fixture. Authenticated OCC, actual portal pagination markup, GitHub environment approvals and GitHub-hosted execution of the candidate remain pending. The historical run logs were actual production evidence.

## Final release review — December 2, 2026

A local migration rehearsal used the actual production RSS snapshot from `453aee15` and the first next-day scheduled time. All 35 document items retained their exact GUID, publication date, title, description and link. The rehearsal added only the discovery metadata to those items, preserved them during an incomplete search inside the retention window, and removed them after expiration. An item absent from the current feed stays absent when existing Git history establishes prior publication. A legacy item already outside its first-seen 72-hour window expires on migration. Expiration is applied on a writer run, so the feed may carry an expired item until the next successful update.

The rolling status keeps its GUID and a fixed title. It retains its existing publication date or the last recorded legacy status date when migrating a snapshot without a status item. An entirely new status has no publication date. Search summaries remain in the status description. Identical feed content leaves the file and channel build date alone. These choices preserve the document identity used by GUID-aware readers. Notification behavior for an edited description or a reappearing status item still depends on the reader.

The review-branch Actions runs authenticated through the existing `login` environment and skipped the write job. The [single-date diagnostic](https://github.com/cOdES2424/OESFeeds/actions/runs/46972640197) and [range backfill](https://github.com/cOdES2424/OESFeeds/actions/runs/46974027140) returned unverified empty responses even on dates with known historical documents. The Image Date fix is covered by a regression test. A live non-empty result, including any difference between search date and Image Date, remains unverified. The release review did not dispatch another search.

The schedule remains 12:00 and 19:00 UTC on the default branch, currently `main`. Ordinary pushes do not run this workflow. Only the main-branch writer has `contents: write`. Running writers are serialized. GitHub's default concurrency queue can replace an older pending writer if multiple writes are queued, so avoid stacking manual writers around scheduled runs. The local competing-push test verified that the later writer rebuilds from the latest feed. The first scheduled run after an approved merge still needs to confirm the live token can push and the feed is served as expected. The review passed 22 automated tests, including the migration, status update and no-op regressions.

## Subscriber status and six daily searches

The updated production schedule is `17 2,6,10,14,18,22 * * *` UTC. Every scheduled search uses the existing 15-day UTC offset. Additional attempts give OCC more chances to return documents for the same date. The existing pacing, retries, retention, deduplication and writer controls still apply.

The companion RSS item is titled **OCC Violation Feed — Search Status**. It shows the search date in long form, explains why an empty or interrupted search is inconclusive, and distinguishes matching documents retrieved from new document items actually added after deduplication, retention, and the document cap. GitHub Actions logs retain the technical outcome and diagnostics. The status GUID and publication date stay fixed. Some readers may send a one-time notification for the title change.

A repeat search that retrieves the same documents adds zero new items. The first such repeat updates the status if the preceding run added items. Further equivalent runs leave the RSS file and build date alone unless the document set, retention or status changes.
