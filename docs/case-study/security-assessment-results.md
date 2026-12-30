# Security assessment results

The numbers behind the
[application security case study](application-security-case-study.md) of Football
Hub v1.0.0: what was measured, on which version, and how good the source is.

> **The most important limit.** The latest AWS assessments were made on 29 December
> 2026, **before** the final round of corrections. AWS has not verified the released
> version. This version has also not had a penetration test, and the project holds no
> security certificate.

## 1. At a glance

| | Before | After | Source |
|---|---|---|---|
| AWS code review, reported findings | 10 | 4, before the final round | Report, then record |
| AWS threat model, scenarios | 22 | 20, before the final round | Report, then record |
| Automated tests | 407 | 1,369 | Public |
| Test suite on GitHub, release commit | | 1,360 passed, 0 failed, 9 skipped | Public |
| Test suite with Redis, on my computer | | 1,368 passed, 0 failed, 0 skipped | Record |
| Required checks on GitHub, release commit | | 10 of 10 passed | Public |
| pip-audit, release commit | | Fails: one advisory without a fix | Public |

**How good is the source?**

- **Public:** anybody can check it on GitHub.
- **Report:** compared with the original report for this document. The report is not
  part of this release.
- **Record:** taken from the project's private notes. For the assessments of 29
  December, the original reports were not at hand when this document was written.

## 2. AWS Security Agent, two passes

The first pass took place from 21 to 23 December, before the corrections. The second
followed on 29 December, after the fourth of five rounds.

### Code review

| Severity | 21 December | 29 December |
|---|---:|---:|
| Critical | 0 | 0 |
| High | 3 | 1 |
| Medium | 5 | 1 |
| Low | 2 | 2 |
| **Total** | **10** | **4** |

The number of reported findings fell by 60 percent. This compares two reports. It does
not say that 60 percent of the risk is gone, because findings differ in weight and a
review does not find everything.

The four findings of the second review, and what the fifth round did about them:

| Finding | Severity | Correction in v1.0.0 |
|---|---|---|
| Similar user names shared a counter of failed sign-ins | High | [Each account has its own counter](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/users/test_stage12e_identity.py#L126), and the database refuses new names that differ only in upper and lower case |
| Unsafe settings by default | Medium | Strict without any setting. [An incomplete hardened start stops](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/config/test_stage12e_deploy.py#L137) |
| Malformed reports of the content policy caused an error | Low | [Ignored without an error](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/config/tests.py#L20) |
| Hidden articles could be told from missing ones | Low | [The same answer everywhere](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/blog/tests/test_stage12e_editorial.py#L70) |

The project tested these corrections itself. AWS has not looked at them.

### STRIDE threat model

| Severity | 23 December | 29 December |
|---|---:|---:|
| High | 15 | 17 |
| Medium | 7 | 3 |
| **Total** | **22** | **20** |

**Read this table with care.** A scenario describes what could happen under certain
assumptions. It is not a proven weakness. Going from 22 to 20 does not mean that two
weaknesses were closed, and 17 instead of 15 does not mean that the application became
less safe.

| | First model | Second model |
|---|---|---|
| Code it describes | After pull request #16, before the five rounds | After four rounds. The report does not prove which commit was read |
| Assumptions | nginx open to the network without HTTPS, HTTPS settings off, Redis without a password | Not on record here |
| By category | Spoofing 4, tampering 7, repudiation 1, information disclosure 4, denial of service 2, elevation of privilege 4 | Not on record here |
| Areas | Accounts, permissions, transport, secrets, availability, Redis, outside services, assistant, records | Accounts and recovery, safe defaults and secrets, articles and uploads, records, availability, chat, Redis and jobs, assistant and outside services |
| Link between the lists | None. The scenarios have their own numbers and texts in each model | |

The fifth round worked through all areas of the second model. Whether that answers each
of the 20 scenarios has not been established one by one.

### Design reviews

| Rating | Architecture,<br>22&nbsp;December | Accounts, chat, AI,<br>22&nbsp;December | Architecture,<br>29&nbsp;December | Accounts, chat, AI,<br>29&nbsp;December |
|---|---:|---:|---:|---:|
| Compliant | 5 | 9 | | |
| **Non-compliant** | **3** | **0** | **7** | **5** |
| Not enough information | 1 | 1 | | |
| Not applicable | 1 | 0 | | |

Empty cells are not on record here. The number of non-compliant ratings went **up from 3
to 12.** The two passes rated different documents: the first pair included a proposed
cloud installation that was never built, and several good ratings rested on its services.
The second pair described only the local installation. The twelve ratings concerned
sign-in, protection of information and logs, safe defaults and secrets, and for the
architecture also audit records and privileged access. The fifth round worked through all
of them. What remains is part of [section 6](#6-residual-risks).

## 3. Other assessments

| When (2026) | Assessment | Result | Source |
|---|---|---|---|
| August | Dependency audit | 50 known vulnerabilities, 31 in Django and 19 in Pillow. None left after the updates | [Public](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/SECURITY_AUDIT_2026-08-10.md) |
| August | My own penetration test of an earlier version on a temporary AWS test server, from outside and without signing in | 15 entries: 0 critical, 0 high, 1 medium, 1 low, 13 for information. The medium one, an outdated nginx, was corrected and tested again. The low one was accepted | Report |
| 21&nbsp;December | The project's own code review | 11 findings: 3 high, 4 medium, 4 low. All corrected | [Public](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/docs/security/review-2026-12-21.md) |
| 28&nbsp;December | Review after the fourth round | 5 open points. The fifth round corrected four and reduced one | [Public](https://github.com/Babilalewis20004/football-hub-django/pull/17) |

## 4. Tests and checks

### Growth of the test suite

| Date | Revision | Tests collected | Source |
|---|---|---:|---|
| 21 December | `517e78b`, the base of pull request #17 | 407 | [Review of that day](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/docs/security/review-2026-12-21.md?plain=1#L118) |
| 26 December | First round (W0) | 478 | [Record of the round](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/docs/security/w0-local-hardening-2026-12-26.md?plain=1#L345) |
| 28 December | `e7b04da`, fourth round | 1,047 | [Run on GitHub](https://github.com/Babilalewis20004/football-hub-django/actions/runs/52382631969) |
| 30 December | `d937c64`, release v1.0.0 | 1,369 | [Run on GitHub](https://github.com/Babilalewis20004/football-hub-django/actions/runs/52754732122) |

A higher number is not proof of security. It shows how many rules are checked with every
change.

### On GitHub, for the release commit

| Check | Result |
|---|---|
| Test suite with PostgreSQL, without Redis | 1,360 passed, 0 failed, 9 skipped |
| Django deployment checks, Bandit, Semgrep, Gitleaks, Trivy (files), Trivy (application image), OWASP ZAP | Passed |
| CodeQL for Python and for JavaScript | Passed |
| pip-audit | **Failed:** Pillow 13.0.0, the only advisory in 87 packages |
| Security Pipeline Result, the summary of all jobs | **Failed** because of pip-audit |

Runs: [Security Pipeline](https://github.com/Babilalewis20004/football-hub-django/actions/runs/52754732122),
[CodeQL](https://github.com/Babilalewis20004/football-hub-django/actions/runs/52754732132).
The nine skipped tests need Redis. All of them passed in the local run.

### On my computer

These runs used Docker on one Windows computer with invented data. The versions are
identified by the Git hash of their complete content (tree), because the first two were
never committed.

| Version | Tree | What followed |
|---|---|---|
| A | `a7727c7e10480920c75e17d2f8291dc6e6729aad` | Limits for costly and damaged input |
| B | `bf09743a3d625d8257949e928efff7b1db66497f` | One corrected function with one new test |
| C | `2f657d6ac73f9bc006abccda2e168d8f2c28a55d`, public as commit [`a818d3d`](https://github.com/Babilalewis20004/football-hub-django/commit/a818d3d) | The release differs from it only in documents |

| Check | Version | Result |
|---|---|---|
| **Complete test suite with PostgreSQL and Redis** | **B** | **1,368 passed, 0 failed, 0 skipped** |
| The one test that was added after that | C | Passed |
| Browser, Microsoft Edge over HTTPS | C | 95 of 95 |
| Hardened start: containers, end of sessions, worker, logs | C | 93 of 93 |
| Longer run: sign-in, editorial rules, WebSockets, limits, assistant, Redis outage | B | 250 of 251. One failed because of a mistake in the test script and passed when repeated |
| Upgrade from `e7b04da`, rollback, and forward again | B | 88 of 88. Old data was identical after every step |
| Hardened start with database accounts, maintenance, encrypted backup and a restore drill | A | 142 of 142 |
| Restore of this backup into an empty installation | A | 26 of 26 |
| Odd, empty and damaged input | C | 7,634 requests and 49,326 damaged pictures without an unexpected error |

The release has 16 new database migrations compared with `517e78b`.

**Limits of these results:** they are the project's own, and no outside party has repeated
them on record. The scripts for the browser and the running containers are not in the
repository. The AI provider, the mail server and Telegram were local stand-ins.

## 5. Documented exceptions in the pipeline

No scanner, threshold or test was relaxed for the release. These rules decide what
"passed" means:

| Rule | Reason |
|---|---|
| **pip-audit is red and not required for a merge** | Pillow 13.0.0 has the advisory [GHSA-rr9w-vmjp-9cg9](https://github.com/advisories/GHSA-rr9w-vmjp-9cg9) and no fixed version. There is no ignore entry. Before each merge, a person checks that this is the only advisory |
| Trivy counts critical and high findings **with a fix** | A finding without a fix cannot be corrected here. All findings stay visible in the full report. The application image has 53 of high severity in Debian packages |
| Bandit counts medium and above, Semgrep its highest level | Lower findings stay visible and were read one by one before the merge |
| Bandit skips two rules about passwords in the code (B105, B106) | They react to invented passwords in tests |
| OWASP ZAP fails for six types of serious alerts | It is a passive scan of a running copy over HTTP, not a penetration test |
| 15 CodeQL alerts dismissed as false positives | Read one by one before the merge. The reason is recorded with each alert |

## 6. Residual risks

Accepted for use on one computer with invented data only:

- Pillow 13.0.0, one advisory without a fixed version. The application does not use the
  affected function.
- 53 findings of high severity in Debian packages of the application image, none with a
  fix.
- Four OpenSSL advisories, [rated low by OpenSSL](https://openssl-library.org/news/secadv/20261229.txt).
- HTTP in the local demo. No encryption between containers, except to PostgreSQL in the
  hardened start.
- Whoever controls the computer can change records and logs.
- Inline styles are allowed in the Content Security Policy.
- Tested in one browser, and with simulated AI providers only.
- Backups, maintenance and the custody of keys need a person.

They have to be decided again before other computers can reach the application, before it
stores data of real people, and before a real AI provider is connected. Reasons and
conditions are in the
[case study](application-security-case-study.md#14-residual-risks-and-risk-acceptance).

## 7. What has not been established

- A result of AWS for the released code.
- Whether each of the 20 scenarios of the second threat model is answered.
- A penetration test of this version.
- A confirmation by an outside party.
- Behaviour with many users, in other browsers, or on a public server.
