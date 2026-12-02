# Reuse synthetic credential setup in native qualification

The independently triggered P176 main workflow reached the unchanged
900-second PostgreSQL process cap on all three attempts. The second
attempt's worker receipts matched all 7,772 case and skip identities from
the qualified PR, but its controller did not produce the final JUnit
report. These attempts remain failed.

The project-authority and assistant-approval fixtures reuse a real encoded
synthetic credential per test account and configured hasher instance.
Each case still creates its own database users, project assignments and
sessions. Login and CSRF handling continue through the same real server
paths, including credential verification. This removes redundant hash
generation during fixture setup without changing the password verifier,
test assertions, production behavior, or any application credential.

All 47 test function syntax trees in the two changed files are unchanged.
A focused local comparison kept the exact same 150 cases and zero skips:
43.882 seconds before and 11.386 seconds after. These Mac timings establish
only the setup improvement. Full native qualification requires the
original 7,772 cases, six skips, branch coverage, two loadfile workers,
zero worker restarts, and all original process and job limits. The
independent main run must publish complete passing reports.

## Django metadata after a disposable database flush

During the first D26-T02 PR run, both PostgreSQL workers finished their cases. Their receipts recorded 7,986 passes and six skips. The controller reached the 900-second limit before it produced the combined report. [PR CI run](https://github.com/caglarsubas/auto_ml/actions/runs/46947471333)

The native fixture creates two fresh, migrated PostgreSQL worker databases. Django still truncates the tables after every transaction test that requests a flush. On an eligible worker, the first ordinary flush records the ordered content-type and permission names that Django creates. Later identical flushes insert those names in two batches, allocating new database IDs and linking permissions to the new content types.

The optimization applies only to ordinary teardown on the disposable fixture. Changes to the app or permission definitions, custom signals or database rules, and nonstandard flush options use Django's regular handlers. A failed batch fails the test. The suite retains its original workload, two workers, coverage gate and 900-second controller limit. The [equivalence test](../backend/tests/unit/test_native_flush_metadata.py) exercises real permissions, identity allocation, fallback and database errors.

On a disposable PostgreSQL 17 installation, the same 236 cases took 32.44 seconds with the ordinary flush and 26.51 seconds with metadata batching. Both runs used two workers and branch coverage. The workers recorded 129 and 87 eligible batches. These measurements apply to that cohort.
