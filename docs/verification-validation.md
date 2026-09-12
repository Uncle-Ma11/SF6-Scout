# SF6 Scout verification and validation

Status: release procedure backed by GitHub Actions and an offline evidence runner.
See [CI/CD setup and operation](ci-cd.md) for activation and release instructions.
Applies to bug fixes, features, dependency updates, packaging changes and maintenance.
An automated PASS is not a release approval. The live website, real Windows windows,
capture hardware and packaged OCR/browser assets require validation on the release ZIP.

## Findings in this checkout

The product path is login/session -> capture -> VS trigger -> OCR -> opponent selection
-> Buckler search/resolution -> profile extraction -> database -> overlay. The battle-log
poller is a second path into the same browser session, database and overlay.

`tests/test_core.py` already exercises these areas with unit tests, fakes, Qt construction
and image fixtures. In particular, login tests simulate a clock, page, cookies and native
window operations. They prove specific state-machine behavior, not actual Capcom login.
The module's introductory claim that all tests are dependency-free is out of date.

The current login changes in `session.py`, `winctl.py`, `cli.py` and associated tests are
uncommitted at inspection time. Record a committed candidate before release approval.
GitHub Actions were added after this initial inspection.

Detection corpus tests skip when local `tests/corpus/detection/cases.json` is absent.
They replay recorded recognizer results; they do not rerun the real OCR engine. Some
labels originate from application output, so independently review them against screenshots
and known CFN identities before treating them as ground truth. Trigger image tests are
separate and are checked in. Do not publish private detection crops or browser profiles.

## Workflow for every update

1. Open a change record using `release-validation-template.md`. Record affected requirements,
   the released baseline, candidate commit, reproduction steps and acceptance criteria.
2. Reproduce the defect on the old version in an isolated test profile. Add a deterministic
   regression test that fails for the old behavior and passes for the fix. Retain both
   results. If the old version cannot reproduce an intermittent issue, record that limit;
   do not claim a demonstrated before/after correction.
3. Review the impact across callers and shared state. Login changes require session,
   identity, fetch, resolver, poller, account switching and controller checks because
   those components share the browser thread and cookies.
4. Run `python tools/verify_release.py` on every candidate, including small changes.
   This executes the whole offline suite and records XML, console output, dependency
   versions, commit, working-tree status and a JSON summary under `data/validation/`.
5. On the prepared release machine run `python tools/verify_release.py --strict`.
   Any failure, collection error, missing report, zero tests or skipped test blocks this
   gate. Install required test dependencies and provision the private reviewed detection
   corpus first. Do not silently weaken the gate to accommodate missing fixtures.
6. Build with the existing packaging process. Record the ZIP SHA-256 and installed
   dependencies. Test that exact ZIP on a clean Windows user/VM without developer caches,
   then test an upgrade using a copy of previous-version settings and history.
7. Execute the live cases below. Record PASS, FAIL, BLOCKED or NOT RUN for each case,
   with actual results and evidence. A missing CAPTCHA/OTP challenge is NOT EXERCISED,
   not proof that its path passed. Keep credentials and verification codes out of evidence.
8. Approve only after offline, packaged and required live gates pass. Retain known issues,
   reviewer, date, tested artifact hash and deployment/recovery instructions. For a solo
   maintainer, explicitly record self-review. Publish the tested ZIP without rebuilding.

GitHub Actions use the runner with `--ci --browser --coverage` for pull requests and
release candidates. Only the two named absent-private-corpus skips are permitted in CI;
every other skip fails. Local `--strict` validation remains required before publication.
The browser tests execute actual Chromium against synthetic, network-isolated documents.
They exercise DOM visibility, preservation of typed code, and bounded finalization failure.
Branch protection and the release environment must be configured in repository settings.

## Requirements and existing automated evidence

Test names below refer to `tests/test_core.py`; use them as traceability anchors.

| ID | Required behavior | Existing test evidence / remaining evidence |
|---|---|---|
| AUTH-01 | A required human verification window is usable, or login fails with an actionable message | `test_reveal_refinds_the_window_the_startup_park_missed`, `test_login_never_waits_on_a_window_it_cannot_show`; packaged doctor and live challenge still required |
| AUTH-02 | Do not navigate away from an active code/CAPTCHA step | `test_a_human_step_is_never_navigated_away`; actual provider challenge required |
| AUTH-03 | Human verification can exceed the normal 180-second budget, but is bounded | `test_a_human_step_does_not_spend_the_login_budget`, `test_login_job_timeouts_outlast_the_wait_they_submit`; current hard cap 900 seconds |
| AUTH-04 | Ordinary login, bad-password handling, manual login and account switching still work | `test_an_ordinary_sign_in_still_never_shows_a_window`, `test_a_visible_code_field_outranks_an_unrecognised_message`, `test_login_gate_paths`; real persistence and account separation required |
| CAP-01 | Capture survives calibration; triggers distinguish VS from menus | `test_dxcam_capturer_shares_the_singleton_and_releases_on_the_last_close`, `test_trigger_corpus`, `test_trigger_corpus_holds_at_every_resolution`; actual dxcam/mss capture required |
| OCR-01 | Correct opponent side/name/MR; no scouting self or inventing MR for LP | `test_pick_opponent_will_not_scout_you`, `test_parse_rating_refuses_to_invent_an_mr_for_a_sub_master_screen`, `test_detection_corpus`; real OCR on reviewed pixels required |
| DATA-01 | Resolve the correct CFN identity and extract the correct profile statistics | `test_resolver_parses_live_search_schema`, `test_resolver_disambiguates_by_rating`, `test_flatten_play_real_schema`; compare with current Buckler profile |
| DATA-02 | Polling corrects missed/unresolved opponents without corrupting history | `test_poll_once_distinguishes_its_three_outcomes`, `test_claim_unresolved_heals_the_orphaned_row`; live fallback journey required |
| UI-01 | Preview, overlay, settings and controls remain functional | `test_controller_emits_detected_preview_before_resolve`, `test_overlay_scale_and_auto_hide`, `test_control_window_constructs_and_syncs_scouting`; real game focus/hotkey checks required |
| REL-01 | Fresh install and upgrade use correct writable state and bundled assets | `test_writable_paths_follow_the_install_kind`; packaged selftest and clean-machine journey required |

## Login-loop validation protocol

Use a dedicated Windows test user or VM snapshot for clean state. Merely extracting the
ZIP to a new directory does not reset `%LOCALAPPDATA%/sf6-scout`. Never purge the operator's
normal profile to prepare a test. Keep baseline and candidate runs isolated.

Proposed minimum for an authentication release: five fresh-profile attempts and five
returning-profile launches, including at least one actual human challenge and one delayed
completion. These are pragmatic release checks, not statistical proof that an intermittent
defect is eliminated. If Capcom does not present a challenge, retain deterministic evidence
but leave live challenge validation blocked. Do not automate solving or repeatedly forcing
provider challenges.

| Case | Steps | Acceptance |
|---|---|---|
| L01 Fresh login | Start exact ZIP in fresh test profile; sign in and complete any verification | Challenge window is visible and accepts input; no repeated page reset; app reaches usable control window; own identity and an authenticated lookup succeed |
| L02 Slow human step | When prompted, wait beyond 180 seconds but less than 900, then complete verification | No premature password rejection or hidden window; input is not discarded; login completes |
| L03 Abandoned challenge | Leave the challenge unfinished | Attempt ends near the 900-second cap (allow one polling interval plus in-flight browser-operation time); no permanently busy dialog; retry/manual path remains usable |
| L04 Window handling | Run `SF6Scout-selftest.exe doctor`; exercise challenge with hidden browser enabled and with `SF6_HIDE_BROWSER=false` | Diagnostic passes and actual window is usable; an unshowable window produces actionable failure rather than silent waiting |
| L05 Returning user | Exit normally; relaunch same profile five times | Remembered session works; no unnecessary login loop; authenticated lookup works each time |
| L06 Invalid/manual | Try one incorrect password, then correct credentials; exercise manual browser login | Clear rejection for wrong password; retry succeeds; manual flow completes without frozen controls |
| L07 Account switch | Switch between two authorized test accounts | Own CFN/name changes correctly; old session does not silently sign back in; subsequent lookup and polling use the selected account |
| L08 Expired/network | In isolated profile expire session; separately disconnect/reconnect network during login and lookup | Failure is visible and bounded; user can recover through available sign-in/restart flow; no false success or indefinitely busy worker |
| L09 Post-login chain | Immediately start scouting after a fresh challenged login | Run R01 and R02 below; no stale queued login operation interrupts lookup or poller |

The current code retries Buckler finalization at most four times. The browser contract
suite now tests exhausted finalization and preservation of input on a verification page.
Native window handling and provider-controlled redirects remain live validation cases.

## Full-product release smoke cases

| Case | Exercise | Acceptance |
|---|---|---|
| R01 Complete scouting | Borderless SF6 on primary monitor; observe a known opponent on each side of a real VS screen | Capture -> trigger -> OCR -> correct CFN -> fetched stats -> overlay -> history completes. Compare name, CFN, MR and displayed stats to Buckler for the same mode/time window |
| R02 Poller recovery | Arrange a missed VS capture, then finish a match and await its availability on Buckler | Correct opponent appears/corrects after the replay becomes available; no unrelated history row is overwritten. Record website publication delay separately |
| R03 Negative detection | Training/menu screens, weak/unreadable name, ambiguous same-name candidates and LP-only screen | No confident stranger/self identification; unsupported/uncertain reads follow intended fallback |
| R04 Controls | Start/stop repeatedly, tray reopen, hotkey, history selection, overlay options, calibration while running | No crash, stuck capture, duplicate workers or blocked controls; saved settings survive restart |
| R05 Failures | Network outage during scouting; local fixture for 403/429, missing pageProps and changed schema | No fabricated stats; existing backoff/breaker behavior observed; failure recorded and recovery possible. Never generate traffic to force a live rate limit |
| R06 Package/upgrade | Run packaged selftest; clean launch; upgrade with copied settings/history; switch back to old ZIP with backed-up state | Bundled OCR/browser work without downloads; state remains readable; recovery works. Do not assume older binaries can read future schemas |

Run the core journey on Windows 10 and 11 while both are advertised as supported. Cover
dxcam and mss, English/Chinese UI, and 720p/1080p/1440p/4K across a rotating matrix; for
capture/OCR changes cover all advertised resolutions and calibrated non-16:9 explicitly.
Every release covers at least the primary supported configuration and an upgrade.

Measure time from VS detection to correct card, failures per attempt and incorrect-player
count. Separate cached/uncached lookup and network time. Initial proposed comparison gate:
zero incorrect-player cards in the reviewed scenarios and no >20% p95 time-to-card
regression against the previous release on the same fixture set/machine (at least 20
samples); record and justify a different target before running tests. This is a proposed
budget, not a performance result or an existing product guarantee.

## Release decision and maintenance

Block release for login loops, crashes, incorrect-player stats, data loss, missing required
tests or an unvalidated critical authentication path. Skips and unavailable website
conditions remain explicit incomplete evidence. Track lesser issues with a written scope
and acceptance decision. Changes to code, dependencies or bundled assets after validation
invalidate affected evidence and require retesting the new artifact.

Retain the prior ZIP and backed-up compatible test state. After release, review reports of
login timeout/window failure, unresolved lookups and wrong-player cards, using redacted
local diagnostics voluntarily supplied by users. This does not add telemetry. A provider
change may require a new compatibility validation even when your code has not changed.
