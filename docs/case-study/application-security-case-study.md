# Application security case study: Football Hub v1.0.0

This case study describes how the security of a Django application was assessed,
threat-modelled, corrected and verified, and what is still open. It covers release
[v1.0.0](https://github.com/Babilalewis20004/football-hub-django/releases/tag/v1.0.0)
(commit `d937c64`, 30 December 2026).

> **Scope.** Football Hub is a portfolio project. It runs on one computer, with
> invented data. It is not hosted anywhere, not certified, and not claimed to be
> free of vulnerabilities.

**Short on time?** Read [the summary](#1-executive-summary), one of the
[fourteen examples](#10-implementation-of-security-controls) and
[what is still open](#14-residual-risks-and-risk-acceptance). Every number is
listed with its source in the
[assessment results](security-assessment-results.md).

**Contents**

1. [Executive summary](#1-executive-summary)
2. [Application context and business functionality](#2-application-context-and-business-functionality)
3. [Security objectives and assessment scope](#3-security-objectives-and-assessment-scope)
4. [Application architecture and trust boundaries](#4-application-architecture-and-trust-boundaries)
5. [Initial security assessment](#5-initial-security-assessment)
6. [STRIDE threat modelling](#6-stride-threat-modelling)
7. [Risk prioritisation](#7-risk-prioritisation)
8. [Secure design decisions](#8-secure-design-decisions)
9. [Consolidated remediation strategy](#9-consolidated-remediation-strategy)
10. [Implementation of security controls](#10-implementation-of-security-controls)
11. [Regression and integration testing](#11-regression-and-integration-testing)
12. [DevSecOps and CI/CD security](#12-devsecops-and-cicd-security)
13. [Post-remediation assessment](#13-post-remediation-assessment)
14. [Residual risks and risk acceptance](#14-residual-risks-and-risk-acceptance)
15. [Engineering trade-offs](#15-engineering-trade-offs)
16. [Lessons learned](#16-lessons-learned)
17. [Future improvements](#17-future-improvements)

## 1. Executive summary

Football Hub is an editorial platform for football articles. Authors write,
editors approve and publish, readers comment, and an optional AI assistant
answers questions from the published articles.

Between 21 and 30 December 2026 the application went through one complete
security cycle: code review, design review, threat model, five rounds of
corrections, checks on running containers and in a real browser, a second
assessment, and a release.

| | Before (21 December) | Release v1.0.0 (30 December) |
|---|---|---|
| Automated tests | 407 | 1,369 |
| AWS Security Agent, code review | 10 findings | 4 findings in the second review. The last round corrected those too, but AWS has not looked at the code since |
| Sign-in and second factor | Limited per name only, authenticator secrets stored in plain form | Limited per account and address, secrets encrypted, recovery codes stored as keyed hashes |
| Publishing | An editor could publish without an approval | Needs an approval of the exact revision, by somebody else |
| PostgreSQL and Redis | One superuser account, and no password on Redis | A separate account with few rights for every purpose |
| AI spending | Checked, then spent | Highest possible cost reserved before each call |

**What these numbers do not say:**

- No AWS assessment has been made of the released code. The last one was made
  before the final round of corrections.
- This version has not had a penetration test. It was planned and postponed.
- One check in the pipeline is red on purpose: Pillow 13.0.0 has a published
  advisory without a fixed version ([section 14](#14-residual-risks-and-risk-acceptance)).

## 2. Application context and business functionality

| Who | What they do |
|---|---|
| Visitor | Reads and searches published articles, sends feedback |
| Reader | Comments, likes, saves articles, asks the assistant if it is switched on |
| Author, contributor | Writes drafts and submits them for review |
| Editor | Reviews, approves, publishes, answers support chats |
| Admin | Manages everything in the application |
| Operator | Runs the computer: starts the containers, holds the secret files, makes backups |

![Editor dashboard with articles waiting for review, one of them marked "Unreviewed changes"](../screenshots/editor-dashboard.png)

*The editor's dashboard with invented data. The editor who changed an article
last cannot approve it.*

For a publisher, a false article under its own name is at least as bad as a stolen
database. This is what needs protection, in that order:

1. **Editorial integrity.** Nothing goes live unless somebody else approved
   exactly this text.
2. **Accounts of editors and administrators,** which can publish.
3. **Unpublished work and private conversations:** drafts, their pictures and
   support chats.
4. **Evidence:** who signed in, changed a role, or spent money.
5. **Money:** every question to a commercial AI model costs something.

## 3. Security objectives and assessment scope

| Objective | Meaning in this project |
|---|---|
| One set of rules | Web pages, admin pages and chat connections ask the same code who may do what |
| Fail closed | A missing setting, key or price stops the action or the start |
| Least privilege | Each container, database account and job has only what it uses |
| Evidence | Sign-ins, account changes and spending are recorded, and the site cannot rewrite these records |
| Proof | A correction counts only with a test or another recorded check |
| Honest limits | Known gaps are written down, with the event that reopens them |

**In scope:** the Django application, its containers, PostgreSQL, Redis, nginx,
the AI assistant, the build pipeline, and backup and recovery.

**Out of scope:** public hosting, a real AI provider, real users, load tests and
the security of the computer itself. The repository has guides for AWS and Google
Cloud. They have not been tested with this version, so this case study shows no
cloud infrastructure.

**How the work was divided.** I set the scope and the rules of each round, ran the
penetration test in August, commissioned the AWS assessments, and reviewed and
approved each round before it was committed. The decisions on remaining risks, the
merge and the release were mine too. An AI coding assistant (Claude Code) wrote
most of the code and tests of the December rounds to written briefs. All 24 commits
of [pull request #17](https://github.com/Babilalewis20004/football-hub-django/pull/17)
name it as co-author.

**Identifiers in the code.** Comments and test names contain short codes such as
`TM-03`, `FR-01`, `W1-A` or `Stage 12-E`. They refer to entries of a private risk
register and to the rounds in [section 9](#9-consolidated-remediation-strategy).

## 4. Application architecture and trust boundaries

One Django application serves the pages, the chat connections and the streamed
replies of the assistant. A separate worker runs background jobs.

```mermaid
flowchart TB
    browser["Browser on the<br/>same computer"]

    subgraph entry["One of two ways in"]
        demo["Local demo<br/>HTTP, port 8000"]
        nginx["Hardened start: nginx<br/>HTTPS, port 443"]
    end

    subgraph app["Application containers"]
        web["web<br/>pages, WebSockets,<br/>streamed replies"]
        worker["worker<br/>background jobs"]
        owner["migrate, ops<br/>one task, then stop"]
    end

    subgraph outside["Optional, off by default"]
        ai["AI model<br/>provider"]
        messages["Mail server,<br/>Telegram"]
    end

    subgraph data["Internal network"]
        redis[("Redis 7")]
        postgres[("PostgreSQL 16<br/>with pgvector")]
    end

    browser --> demo
    browser --> nginx
    demo --> web
    nginx --> web
    web --> postgres
    web --> redis
    worker --> postgres
    worker --> redis
    owner --> postgres
    web -.-> ai
    web -.-> messages
    worker -.-> ai
    worker -.-> messages

    classDef optional stroke-dasharray: 5 5
    class ai,messages optional
```

Solid lines exist in every installation. Dashed parts are optional and switched off
by default. All tests described here used local stand-ins for them.

| | Local demo | Hardened start |
|---|---|---|
| Purpose | Trying it out, development | The safest way to run it on one computer |
| Start | `docker compose up` | Four Compose files, named explicitly |
| Way in | HTTP on `127.0.0.1:8000`, straight to the application | HTTPS through nginx on `127.0.0.1`. HTTP only redirects |
| Container file systems | Source folder mounted | Read-only |
| Connection to PostgreSQL | Not required to be encrypted | Encryption required. The certificate is self-signed and not verified |
| Unsafe settings | Shown as warnings | [Refuse to start](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/docker/entrypoint.sh#L77) |

In both, every port is open on this computer only, PostgreSQL and Redis have no
port at all, and the application runs without root rights and without Linux
capabilities.

The second diagram shows where data crosses a trust boundary. The numbers refer to
the table below it.

```mermaid
flowchart TB
    subgraph people["Browsers: nothing they send is trusted"]
        browser["Visitors, readers, authors,<br/>editors, administrators"]
    end

    subgraph application["Application: decides who may do what"]
        nginx["nginx<br/>hardened start only"]
        web["web"]
        worker["worker"]
    end

    subgraph external["Outside services: optional"]
        ai["AI model<br/>provider"]
        other["Mail server,<br/>Telegram"]
    end

    subgraph data["Data services: separate accounts"]
        media[("Uploaded<br/>pictures")]
        postgres[("PostgreSQL")]
        redis[("Redis")]
    end

    operator["Operator of the computer:<br/>secret files, containers,<br/>backups"]

    browser -- "1" --> nginx
    browser -- "1" --> web
    nginx -- "2" --> web
    web -- "3" --> postgres
    web -- "4" --> redis
    web -- "5" --> media
    worker -- "3" --> postgres
    worker -- "4" --> redis
    web <-. "6" .-> ai
    worker <-. "6" .-> ai
    web -. "7" .-> other
    worker -. "7" .-> other
    operator -- "8" --> application

    classDef optional stroke-dasharray: 5 5
    class ai,other,nginx optional
```

| No. | Crossing | What could go wrong | Main controls |
|---|---|---|---|
| 1 | Browser to application | Guessed passwords, forged requests, harmful text and files | Sign-in limits, second factor, CSRF protection, a permission check for each object, cleaned HTML, re-encoded pictures |
| 2 | nginx to application | A made-up client address or HTTPS mark in a header | Both headers are believed only when they come from nginx, which overwrites them |
| 3 | Application to PostgreSQL | A fault in the site changes tables or rewrites evidence | Database account without schema rights, append-only records |
| 4 | Application to Redis | One part reads the data of another, or a job brings its own code | Separate accounts with their own key prefix, JSON jobs from a fixed list |
| 5 | Application to pictures | Somebody opens a draft's picture by its address | Each request is checked against the article |
| 6 | Application to AI provider and back | Personal data leaves, costs run away, an answer contains instructions or links | Masking, reserved budget, few read-only tools, cleaned answers |
| 7 | Application to mail and Telegram | A link with a token leads to the wrong place, a message is sent twice | Fixed link address, one-time tokens, a recorded queue |
| 8 | Operator to everything | Whoever controls the computer can change everything | Outside what the application can prevent. Recorded as an accepted risk |

More detail: [system architecture](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/docs/architecture/system-architecture.md)
and [security architecture](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/docs/architecture/security-architecture.md).

## 5. Initial security assessment

Several sources looked at the project from different sides:

| When (2026) | Source | Result |
|---|---|---|
| August | Dependency audit | 50 known vulnerabilities in Django and Pillow. Updates closed all of them |
| August | My own penetration test of an earlier version, on a temporary AWS test server and without signing in | Nothing critical or high. One medium finding, an outdated nginx, was updated and tested again |
| 21&nbsp;December | The project's own code review | 11 findings, corrected in [pull request #16](https://github.com/Babilalewis20004/football-hub-django/pull/16) |
| 21&nbsp;December | AWS Security Agent, code review | 10 findings: 3 high, 5 medium, 2 low |
| 22&nbsp;December | AWS Security Agent, two design reviews | 3 of 20 ratings non-compliant |
| 23&nbsp;December | AWS Security Agent, threat model | 22 scenarios: 15 high, 7 medium |

The AWS code review read the code before pull request #16, so some of its findings
repeat the project's own. Its other topics included a sign-in lock that could be kept
alive for ever, approvals that were not checked again at publication, and safe settings
that had to be switched on by hand.

**A finding is a claim, not a fact.** Each one was checked against the code before
anything was changed. Some were right, some described only half of a problem, and
some had already been solved. For example, the second code review reported that two
accounts could share one failure counter and named public registration as the way
in. Registration already refused such names, but the counter itself was wrong and
could be reached in other ways. Both facts went into the correction.

## 6. STRIDE threat modelling

The first threat model described 22 scenarios. The examples below are in my own
words; the report itself is not public.

| Category | Scenarios | Example in this application | Answered in |
|---|---|---|---|
| Spoofing | 4 | A stolen password is enough for an account that has not set up its second factor | [10.1](#101-authentication-and-login-throttling), [10.2](#102-mfa-and-account-recovery) |
| Tampering | 7 | Whoever reaches Redis can add a job. An article contains hidden instructions for the assistant (prompt injection) | [10.7](#107-redis-service-isolation), [10.12](#1012-ai-assistant-data-protection-and-spending-controls), [10.13](#1013-background-job-integrity) |
| Repudiation | 1 | Nobody can prove who changed a role | [10.10](#1010-audit-and-logging-integrity) |
| Information disclosure | 4 | Different answers reveal that a hidden article exists | [10.4](#104-role-based-access-control), [10.9](#109-secrets-management) |
| Denial of service | 2 | A slow outside service holds up publishing | [10.13](#1013-background-job-integrity) |
| Elevation of privilege | 4 | A staff account gives itself more rights. An open chat outlives a lost role | [10.3](#103-session-lifecycle-and-websocket-revocation), [10.4](#104-role-based-access-control) |

The model assumed a site that anybody on the network can reach. Nobody used the
project that way, but the assumption was fair: the code of that day had no HTTPS, no
password on Redis, and published its ports on every network interface. So the
scenarios were taken seriously, with a lower severity for use on one computer.

## 7. Risk prioritisation

All sources went into one private register, so that the same weakness was fixed
once and not once for each report. Every entry got:

- its source, the affected code and what was already in place;
- a **severity for the intended use,** and a conditional one if the application
  became reachable from a network;
- a **priority** from P0 to P2, which could differ from the severity;
- the planned correction and the **condition that proves it, both written down before
  the change.**

| Weakness | Severity | Priority | Reason |
|---|---|---|---|
| No HTTPS configuration at all | Critical, if reachable from a network | P0 | Harmless on one computer, but one changed setting away from being critical |
| Approval not tied to a text | High | P0 | Breaks the most important promise of a publisher |
| Uploaded pictures stored without checks on their content | Medium | P2 | Needs an account, and the size was already limited in front of the application |

P0 went to whatever gives control over accounts, publishing, service credentials or
spending. P1 went to limits, object permissions, evidence and dependencies, and P2 to
further hardening such as uploads and backups.

## 8. Secure design decisions

Eight decisions shaped most of the corrections:

1. **One rule, one place.** Pages, admin and chat connections share the same
   functions for permissions and sessions.
2. **The database enforces what the site must not undo.** Triggers protect
   records, keys and the last administrator, even if application code is wrong.
3. **An approval belongs to one exact revision.** Any change makes it invalid.
4. **Count first, then check.** Sign-in attempts and AI costs are booked before
   the action, so parallel requests cannot overtake a limit.
5. **Safe by default.** Without explicit settings, the application is strict. An
   incomplete hardened start stops and says what is missing.
6. **Secrets go only where they are used,** as files and not as environment
   variables.
7. **The model is an untrusted user.** It can suggest, but never act, and its
   answer is treated like text from a stranger.
8. **Record, then send.** Work for outside services is stored in the same
   transaction as the change that caused it.

## 9. Consolidated remediation strategy

Correcting report by report would have changed the same files several times. The
entries were therefore grouped by cause, and the groups became five rounds:

| Round | Date | Focus |
|---|---|---|
| W0 | 26 December | Foundation: database and Redis accounts, ports, container rights, secrets |
| W1 | 26 to 27&nbsp;December | Sign-in limits, chat sessions, account recovery, second factor |
| Consolidated | 28 December | Editorial workflow, assistant budget, jobs, pictures, logs, images, HTTPS |
| RFR-1 | 28 December | Gaps found by reading the earlier rounds again |
| Stage 12-E | 29 to 30&nbsp;December | The second code review and everything still open in the register |

The same rules applied to all of them:

- **No scanner, threshold or test was weakened** to get a green result.
- Corrections came with regression tests, written in the same step.
- Migrations keep existing data. Upgrade and rollback were tried on a filled test
  database.
- Each round ended with a written report and stopped until I had approved it.

The largest gain came from reading the surrounding code. In the last round, 66 of
129 corrections had not been reported by any tool or review.

## 10. Implementation of security controls

Fourteen examples, all in the same form. Every link in the examples leads to the code of
v1.0.0. The weakness classes in this table were assigned for this document.

| Example | Weakness before the correction |
|---|---|
| [10.1 Login throttling](#101-authentication-and-login-throttling) | [CWE-645](https://cwe.mitre.org/data/definitions/645.html) lockout as a denial of service, [CWE-307](https://cwe.mitre.org/data/definitions/307.html) unlimited attempts, [CWE-367](https://cwe.mitre.org/data/definitions/367.html) race between check and count |
| [10.2 MFA and recovery](#102-mfa-and-account-recovery) | [CWE-312](https://cwe.mitre.org/data/definitions/312.html) secrets in clear text, [CWE-640](https://cwe.mitre.org/data/definitions/640.html) weak account recovery |
| [10.3 Sessions and WebSockets](#103-session-lifecycle-and-websocket-revocation) | [CWE-1464](https://cwe.mitre.org/data/definitions/1464.html) session not ended everywhere |
| [10.4 Role-based access](#104-role-based-access-control) | [CWE-863](https://cwe.mitre.org/data/definitions/863.html) incomplete permission check, [CWE-204](https://cwe.mitre.org/data/definitions/204.html) answers that reveal hidden content |
| [10.5 Editorial approval](#105-editorial-approval-and-revision-integrity) | [CWE-841](https://cwe.mitre.org/data/definitions/841.html) steps of a workflow could be skipped, [CWE-367](https://cwe.mitre.org/data/definitions/367.html) text changed between approval and publication |
| [10.6 Private media](#106-private-media-authorisation) | [CWE-862](https://cwe.mitre.org/data/definitions/862.html) missing permission check, [CWE-212](https://cwe.mitre.org/data/definitions/212.html) metadata not removed, [CWE-409](https://cwe.mitre.org/data/definitions/409.html) decompression bomb |
| [10.7 Redis](#107-redis-service-isolation) | [CWE-306](https://cwe.mitre.org/data/definitions/306.html) missing authentication |
| [10.8 PostgreSQL](#108-postgresql-least-privilege) | [CWE-250](https://cwe.mitre.org/data/definitions/250.html) unnecessary rights |
| [10.9 Secrets](#109-secrets-management) | [CWE-526](https://cwe.mitre.org/data/definitions/526.html) secrets in environment variables, [CWE-321](https://cwe.mitre.org/data/definitions/321.html) fixed key |
| [10.10 Audit and logs](#1010-audit-and-logging-integrity) | [CWE-117](https://cwe.mitre.org/data/definitions/117.html) log injection, [CWE-732](https://cwe.mitre.org/data/definitions/732.html) records that the site could rewrite |
| [10.11 Containers](#1011-container-hardening) | [CWE-1188](https://cwe.mitre.org/data/definitions/1188.html) unsafe defaults, [CWE-250](https://cwe.mitre.org/data/definitions/250.html) unnecessary rights |
| [10.12 AI assistant](#1012-ai-assistant-data-protection-and-spending-controls) | [OWASP LLM Top 10](https://genai.owasp.org/llm-top-10/): LLM01 prompt injection, LLM02 disclosure of personal data, LLM06 excessive agency, LLM10 unbounded consumption |
| [10.13 Background jobs](#1013-background-job-integrity) | [CWE-502](https://cwe.mitre.org/data/definitions/502.html) unsafe deserialisation |
| [10.14 Dependencies](#1014-dependency-management) | [CWE-1395](https://cwe.mitre.org/data/definitions/1395.html) vulnerable components, [CWE-1104](https://cwe.mitre.org/data/definitions/1104.html) unmaintained components |

### 10.1 Authentication and login throttling

**Problem.** The lock on an account was calculated from its newest failed attempts.
When it ended, a single wrong guess started it again. There was no limit for one
network address, and parallel requests could all pass the check before the first
failure was stored.

**Impact.** Anybody who knew an editor's user name could keep that person out with one
request every two minutes: the protection itself was a denial of service. Trying one common
password on many accounts (password spraying) was not limited at all.

**Decision.** Count every attempt before the password is looked at, and give each lock
a fixed end that later attempts cannot move. Keep the counters in PostgreSQL, so that
they still work when Redis is down.

**Control.** [begin_attempt()](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/users/throttle.py#L250) counts under a row lock, and
[settle_success()](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/users/throttle.py#L291) takes the attempt back after a complete
sign-in. Five failures in 15 minutes lock an account for 2 minutes, and every further
lock doubles this up to 30. Twenty failures from one address block the address for 15
minutes. A CAPTCHA appears after two failures. A
[database trigger](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/users/migrations/0009_stage12e_username_and_key_guards.py#L26)
refuses new names that differ from an existing one only in upper and lower case.

**Evidence.** Tests show that [one guess per window no longer keeps an account locked](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/users/test_w1a_login_throttling.py#L119),
that [one address cannot try many names](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/users/test_w1a_login_throttling.py#L171),
that [parallel failures are counted exactly](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/users/test_w1a_login_throttling.py#L272)
and that [guesses at a similar name do not lock the real one](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/users/test_stage12e_identity.py#L126).

**Limits.** Somebody with many network addresses can still lock a known name for up to
30 minutes at a time. Without any lock, guessing would be unlimited.

### 10.2 MFA and account recovery

```mermaid
flowchart TB
    start(["Sign-in page"])
    check{"Name and<br/>password"}
    locked["Locked for<br/>a fixed time"]
    need{"Second<br/>factor"}
    enrol["Set up an authenticator:<br/>needs a one-time code<br/>from the operator too"]
    codes["Ten recovery codes,<br/>shown once"]
    verify["Enter a code, or an<br/>unused recovery code"]
    active(["Signed in"])
    fresh["Fresh code"]
    ended(["Session ended"])
    lost["Authenticator and<br/>recovery codes lost"]

    start --> check
    check -- "too many wrong tries" --> locked
    locked -- "time is over" --> start
    check -- "correct" --> need
    need -- "not needed" --> active
    need -- "needed, none yet" --> enrol
    need -- "set up" --> verify
    enrol --> codes --> active
    verify --> active
    active -- "sensitive change" --> fresh --> active
    active -- "sign-out, 5 idle minutes,<br/>new password or role,<br/>second factor reset" --> ended
    verify -.-> lost
    lost -. "reset by another<br/>superuser or the operator" .-> enrol
```

**Problem.** Authenticator secrets and recovery codes were stored in plain form. The
password alone was enough to set up the first authenticator of an editor's account.
Password reset wrote to an address that nobody had verified.

**Impact.** A copy of the database would have contained every second factor. A stolen
password for an account without an authenticator would have given the thief the
account and its second factor.

**Decision.** Treat the second factor as a life cycle with four steps that all need
their own proof: set up, use, lose, replace. Keep the keys outside the database.

**Control.** Secrets are [sealed with AES-256-GCM](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/users/mfa_secrets.py#L275) and
[bound to one account and one device](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/users/mfa_secrets.py#L249). Recovery codes are
stored as [keyed hashes](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/users/mfa_secrets.py#L322). A privileged account needs a
[one-time code from the operator](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/users/grants.py#L96) for its first authenticator. It
is valid for 15 minutes, in one session, and only its hash is stored. A
[database trigger](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/users/migrations/0008_rfr1_mfa_keys_and_superuser_guard.py#L22)
stops a process with an outdated key file from writing.

**Evidence.** Tests show that a sealed secret
[does not open for another account](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/users/test_consolidated_mfa_secrets.py#L70) or
[another device](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/users/test_rfr1_mfa_keys.py#L159), that a missing key
[never leads back to plain text](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/users/test_rfr1_mfa_keys.py#L58), that an operator's
code [works once](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/users/test_w1b_recovery_mfa.py#L781), and that a privileged account is
[never reset through an unverified address](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/users/test_w1b_recovery_mfa.py#L160).

**Limits.** Codes from an authenticator app can still be phished. Losing the key files
locks everybody out until the operator uses the documented emergency path. NIST
SP 800-63B-4 served as orientation; no conformity is claimed.

### 10.3 Session lifecycle and WebSocket revocation

**Problem.** Django checks the session with every page, but a chat connection stays open
for a long time. At first, a connection was checked only when it opened, and not for the
second factor. After the project's
[own review](../security/review-2026-12-21.md#1-chat-websockets-outlived-the-session-that-opened-them),
it was also checked when a message was sent or delivered. Two gaps remained: a silent
connection was never checked again, and another request of the same browser that was
still running could undo a sign-out by saving the session back.

**Impact.** At first, the stolen password of a staff member was enough to read and answer
support chats. After the review, an open chat could still deliver messages for up to
30 seconds after a sign-out or a lost role. In an unlucky moment, a sign-out had no
effect at all.

**Decision.** Put the rules into one module for pages and connections. End connections
in two independent ways: at once through an event, and without any event through a
regular check.

```mermaid
sequenceDiagram
    autonumber
    participant B as Browser
    participant H as web: pages
    participant S as web: chat socket
    participant P as PostgreSQL
    participant R as Redis

    B->>S: Open the socket
    S->>P: Session, second factor,<br/>access to this chat?
    alt No, or 10 sockets are already open
        S-->>B: Refused
    else Yes
        S-->>B: Accepted
    end

    loop Every message
        B->>S: Text
        S->>P: Same check again,<br/>then store the text
        S->>R: Pass it on
    end

    Note over B,R: Sign-out in another tab. A new password, role or second factor works the same way
    B->>H: Sign out
    H->>P: Delete the session
    H->>R: After the commit: revoked
    R->>S: Revoked
    S-->>B: Closed, code 4403

    Note over B,R: The event got lost, for example because Redis is down
    loop Every 30 seconds, even on a silent connection
        S->>P: Same check again
    end
    S-->>B: Closed, code 4403
```

**Control.** Pages and sockets share [session_user()](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/users/session_policy.py#L97).
The socket [closes on an event](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/chat/consumers.py#L235) and
[checks again every 30 seconds](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/chat/consumers.py#L208). The session store refuses to
[renew](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/users/session_store.py#L99) a session that was
[signed out](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/users/session_store.py#L134) in the meantime. An account can have ten open
connections.

**Evidence.** Tests cover [a silent connection after a sign-out](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/chat/test_w1a_socket_revocation.py#L137),
[the regular check](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/chat/test_w1a_socket_revocation.py#L212),
[an administrator's reset while Redis is down](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/chat/test_w1b_socket_revocation.py#L191)
and [the race between sign-out and renewal](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/users/test_stage12e_sessions.py#L58). On
running containers, connections closed in under a second with the event and after about
29 seconds without it (measured in round W1).

**Limits.** Without Redis, up to 30 seconds remain. The price is a fresh look into the
database for every message.

### 10.4 Role-based access control

**Problem.** The same rules were written in several places: pages, admin and chat. In the
admin, staff with the right to edit accounts could also change the fields that make
somebody an administrator. Hidden and missing articles gave different answers.

**Impact.** A staff account could have made itself an administrator. By trying addresses,
outsiders could have tested whether a certain unpublished article exists.

**Decision.** One function for each question, used everywhere. What somebody may not see
does not exist for them: the answer is always 404. Only a superuser gives out
administrator and staff rights, and every change of a role needs a fresh code.

**Control.** [can_view_post()](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/blog/permissions.py#L46), [can_edit_post()](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/blog/permissions.py#L55)
and [can_access_session()](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/chat/permissions.py#L44) decide for pages, admin and
connections. A [change of role](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/users/signals.py#L73) replaces the old rights in one
step. A [database trigger](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/users/migrations/0008_rfr1_mfa_keys_and_superuser_guard.py#L51)
keeps at least one active superuser.

**Evidence.** Tests show that [staff cannot make itself superuser](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/users/test_consolidated_admin_authz.py#L55),
that [a change of role needs a fresh code](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/users/test_consolidated_admin_authz.py#L79),
that [two superusers who demote each other at the same moment](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/users/test_rfr1_superusers.py#L87)
leave one, that [every way to a hidden article answers like a missing one](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/blog/tests/test_stage12e_editorial.py#L70),
and that [an assigned chat is closed to other agents](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/chat/test_consolidated_chat_authz.py#L54).

**Limits.** An administrator can open every support chat. This is recorded, not
prevented.

### 10.5 Editorial approval and revision integrity

**Problem.** Publishing worked from any state and marked the article as approved by
itself. An approval recorded neither who gave it nor for which text, and editors could
approve their own articles.

**Impact.** The text that went live could be different from the text that somebody had
read: a gap between the time of the check and the time of use.

**Decision.** An approval belongs to one person and one revision number. Every change to
the text raises the number, so an approval can never slip over to a new text.

**Control.** Every step [locks the article](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/blog/workflow.py#L76) and
[compares the revision number](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/blog/workflow.py#L93) of the form with the current one.
An outdated form gets a conflict, not a silent overwrite.
[can_publish()](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/blog/permissions.py#L116) demands that the approved revision is the
current one, and [may_review()](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/blog/permissions.py#L93) excludes the author and whoever
changed the text last.

**Evidence.** Tests show that [a change drops the approval](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/blog/tests/test_workflow_security.py#L102),
that [an unapproved revision cannot go live](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/blog/tests/test_workflow_security.py#L114),
that [an outdated approval is a conflict](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/blog/tests/test_workflow_security.py#L122),
that [two simultaneous clicks publish and announce once](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/blog/tests/test_workflow_security.py#L620),
and that [whoever changed the text last cannot approve it](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/blog/tests/test_stage12e_editorial.py#L191).

**Limits.** When an editor changes a live article, readers see the change at once. It
stays marked until another editor has approved it. This was a deliberate choice, because
an error in a live article should not wait for a second person.

### 10.6 Private media authorisation

**Problem.** nginx delivered every uploaded picture to anybody who knew its address. The
files were stored as they came, with their metadata.

**Impact.** The picture of an unpublished article could be opened before publication.
Photos can contain the place where they were taken, and a small file can unpack into a
picture that fills the memory (decompression bomb).

**Decision.** The application decides, nginx only delivers. An upload is never stored as
it was received.

**Control.** For each request, the application looks up
[which articles use the picture](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/blog/views/media.py#L57) and whether
[this person may see one of them](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/blog/views/media.py#L74). nginx has the folder only as
an [internal location](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/docker/nginx/default.conf#L102). Uploads are
[limited](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/core/media.py#L78) to 5 MB, 4,096 pixels a side and 16 megapixels, and
[saved anew](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/core/media.py#L98) without their metadata.

**Evidence.** Tests cover [the picture of a draft](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/blog/tests/test_stage12e_media.py#L65),
[access that follows the article](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/blog/tests/test_stage12e_media.py#L74) when it is
published or withdrawn, [removed metadata](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/core/tests/test_media.py#L44),
[a decompression bomb](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/core/tests/test_media.py#L178) and the rule that
[no upload field skips the checks](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/core/tests/test_media.py#L201).

**Limits.** Browsers may keep a public picture for five minutes, so a withdrawn one can
stay visible that long.

### 10.7 Redis service isolation

**Problem.** Redis carries chat messages, the cache and the job queue. It had no password.

**Impact.** Any process on the container network could have read chats, changed the
counters behind the limits, or added a job. With the job format of that time, a job
could run any code in the worker ([10.13](#1013-background-job-integrity)).

**Decision.** One account per purpose instead of one shared password, so that a stolen
password opens one part only.

**Control.** A [start script](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/docker/redis/start.sh#L51) switches the default account off
and creates separate accounts for chat, cache, jobs and health checks. Each has its own
key prefix and only the commands it needs. [Each container](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/docker-compose.yml#L28)
receives only the passwords it uses.

**Evidence.** Tests on the configuration: [no anonymous access](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/config/test_w0_hardening.py#L301),
[keys limited by prefix](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/config/test_w0_hardening.py#L320),
[no administrative or scripting commands](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/config/test_w0_hardening.py#L339),
[no password on a command line](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/config/test_w0_hardening.py#L364). Refused and allowed
commands were also tried on running containers.

**Limits.** The traffic inside the container network is not encrypted.

### 10.8 PostgreSQL least privilege

**Problem.** The example configuration used the administrator account of the database for
the website.

**Impact.** One fault in the application would have been enough to change the schema,
switch off protections or delete evidence.

**Decision.** Three accounts: an administrator for the first set-up only, an owner for
migrations, and an account for the site that can read and write rows but change no
structure.

**Control.** A [script](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/docker/postgres/initdb/10-football-hub-roles.sh#L34) creates the
accounts and [removes the administrator's password](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/docker/postgres/initdb/10-football-hub-roles.sh#L51)
at the end. Triggers protect [audit and spending records](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/core/migrations/0002_append_only_ledgers.py)
as well as [sign-in records and the list of migrations](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/core/migrations/0004_login_evidence_and_account_ids.py).
In the hardened start, the site connects only [with encryption](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/docker-compose.tls.yml#L27).

**Evidence.** Tests show that [web and worker use the limited account](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/config/test_w0_hardening.py#L753),
that it [cannot rewrite or delete records](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/core/tests/test_append_only.py#L77), and that
it [cannot mark a migration as done](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/core/tests/test_stage12e_records.py#L90).

**Limits.** The owner account can change everything. The certificate is self-signed and
not verified, so encryption protects against listening, not against a false server.

### 10.9 Secrets management

**Problem.** Every container received the complete `.env` file, with all passwords as
environment variables. The build pipeline used a fixed key that was visible in the
repository.

**Impact.** One compromised container, or one careless error report, would have revealed
every password at once.

**Decision.** Generate secrets instead of inventing them, keep each in its own file, and
give a container only the files it uses. Refuse to start with a known or weak key.

**Control.** [A helper](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/docker/init_local_secrets.py) creates the files without printing
them. [Compose](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/docker-compose.yml#L28) mounts each one read-only where it is needed.
[validate_secret_key()](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/config/secret_guard.py#L52) refuses published examples, and the
pipeline [creates a new key for every run](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/.github/workflows/security.yml#L76).

**Evidence.** Tests check [which service gets which secret](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/config/test_w0_hardening.py#L642),
that [no password is an environment value](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/config/test_w0_hardening.py#L652), that
[example keys are refused](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/config/test_w0_hardening.py#L487), and that
[a rotation prints no password](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/config/test_stage12e_deploy.py#L480).

**Limits.** The files lie on the computer of whoever runs it. The key of an optional AI
provider can still be passed as an environment variable, although a file is
recommended. A hosted version would need a secret manager.

### 10.10 Audit and logging integrity

**Problem.** User names and search texts went into the log as they were typed. The site's
database account could change the records of sign-ins.

**Impact.** A line break in a user name could have created a false log line (log
injection). Whoever took over the site could have removed the traces.

**Decision.** Separate logs, which help with diagnosis, from records, which are evidence.
Filter at the output, so that no single log call can forget it.

**Control.** Every log output passes [a filter for control characters](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/config/log_safety.py#L35)
and [a filter that masks tokens and secrets](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/config/log_redaction.py#L58). Security
events have [one format](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/core/security_events.py#L92) with action, result, account and
request number. Sign-in, account and spending records can be added by the site but not
changed.

**Evidence.** Tests check that [every output has the filters](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/config/test_stage12e_deploy.py#L354),
that [no line can be forged](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/users/test_w1a_login_throttling.py#L257),
that [addresses with tokens are masked](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/users/test_w1b_r1_hardening.py#L32),
and that [the site cannot change a sign-in record](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/core/tests/test_stage12e_records.py#L70).

**Limits.** A process can still change the log file that it writes itself. Real
protection needs a second system that only receives.

### 10.11 Container hardening

**Problem.** The ports were open on every network interface, containers kept the default
Linux capabilities, and the settings for HTTPS had to be switched on by hand.

**Impact.** Other devices in the same network could have reached a demo that was meant for
one computer. An attacker inside a container would have found more tools than necessary.

**Decision.** Strict without any setting. The comfortable demo is the exception that has
to be named, not the other way round.

**Control.** The application runs [without any Linux capability](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/docker-compose.yml#L180)
and as [a user without root rights](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/Dockerfile#L91). The database, Redis and nginx get
back only the few capabilities that they need to start. Every service has limits for
processes and memory, and the database and Redis are on
[a network without a way out](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/docker-compose.yml#L430). The hardened start has
[read-only file systems](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/docker-compose.prod.yml#L31). A server with an unsafe setting
[refuses to start](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/core/checks.py#L112) and names the setting.

**Evidence.** Tests on the Compose files:
[ports only on this computer](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/config/test_w0_hardening.py#L187),
[no capabilities for the application](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/config/test_w0_hardening.py#L243),
[an internal network](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/config/test_w0_hardening.py#L254),
[read-only file systems](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/config/test_stage12e_deploy.py#L390), and
[an incomplete hardened start does not start](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/config/test_stage12e_deploy.py#L137). The
same points were checked on running containers.

**Limits.** All containers share the kernel of the computer. The demo mounts the source
folder and is therefore less strict.

### 10.12 AI assistant: data protection and spending controls

```mermaid
flowchart TB
    question(["Reader's question"])

    subgraph before["Before the model is asked"]
        gate["Assistant on, reader<br/>allowed, text cleaned<br/>and not too long"]
        limits["Limits per minute, per day<br/>and in tokens"]
        reserve["Highest possible cost<br/>reserved under one lock"]
        mask["Email addresses and<br/>phone numbers masked"]
        gate --> limits --> reserve --> mask
    end

    model["AI model provider<br/>(optional)"]

    subgraph after["Answer on its way back"]
        canary["Blocked if it repeats<br/>the hidden marker"]
        clean["HTML cleaned, only links<br/>to articles that were found"]
        settle["Real cost recorded once"]
        canary --> clean --> settle
    end

    answer(["Answer with sources"])

    subgraph tools["What the model may call"]
        search["Search and read<br/>published articles"]
        own["Reader's saved articles<br/>and favourite team"]
        offer["Offer to fetch a person"]
        search ~~~ own ~~~ offer
    end

    subgraph index["Search index"]
        post["Article published<br/>or changed"]
        job["Job for the worker"]
        chunks[("Text pieces, each tied<br/>to one revision")]
        post --> job --> chunks
    end

    person["Support chat"]

    question --> gate
    mask --> model
    model <--> tools
    model --> canary
    settle --> answer
    chunks -- "current revision<br/>only" --> search
    offer -. "only if the reader<br/>presses the button" .-> person

    classDef optional stroke-dasharray: 5 5
    class model optional
```

**Problem.** The budget was read first and spent afterwards. A model without a known price
counted as free. The model itself could start a chat with the support team. Email
addresses and phone numbers in a question went to the provider.

**Impact.** Several questions at the same moment could pass the same check, and real costs
could pass the limit unnoticed. A sentence hidden in an article (prompt injection) could
have made the model call people.

**Decision.** Treat the model like an unknown user with a prepaid card. It may read what
the reader may read, spend what was reserved, and suggest, but not act.

**Control.**

- **Money:** [admit()](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/assistant/ledger.py#L211) reserves the highest possible cost under
  one lock, and [settle()](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/assistant/ledger.py#L275) records the real cost once. A model
  without a price is refused, and the provider's library
  [may not repeat a call by itself](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/assistant/agent.py#L260).
- **Data:** [redact_pii()](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/assistant/guardrails.py#L140) masks contact details in the
  question, the history, the summary and the search words.
- **Knowledge:** the search returns [published articles in their current revision](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/assistant/retrieval.py#L37) only.
- **Actions:** the tools read. The one exception
  [only offers](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/assistant/agent.py#L225) a person; the reader has to press the button.
- **Answers:** while it arrives, the answer is shown as plain text. The formatted version
  is [cleaned](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/assistant/guardrails.py#L473) and keeps only links to articles that were
  found, or to allowed sites. A [hidden marker](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/assistant/guardrails.py#L489) in the
  instructions blocks a reply that repeats them.

The defaults are 10 questions a minute, 100 a day and 100,000 tokens a day for each
person, and 50 US dollars a month for the site. The assistant is off by default, and for
staff only when it is switched on.

![The assistant answers a question with a link to an article of the site](../screenshots/assistant.png)

*The assistant with invented data. The answer comes from a simulated provider.*

**Evidence.** Tests show that [parallel questions never pass the limit](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/assistant/tests/test_consolidated_ledger.py#L208),
that [a crashed call is charged in full, once](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/assistant/tests/test_consolidated_ledger.py#L163),
that [a model without a price is refused](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/assistant/tests/test_consolidated_ledger.py#L68),
that [the model never receives typed contact details](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/assistant/tests/test_consolidated_ledger.py#L346),
that [links lead only to articles that were found](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/assistant/tests/test_consolidated_ledger.py#L319),
and that [an edited article is not used until it is indexed again](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/assistant/tests/test_consolidated_ledger.py#L404).

**Limits.** Masking knows patterns, not meaning: a name or an address in a sentence stays.
The application keeps the budget, so the provider's own limit is still necessary. All
tests used simulated providers. Prompt injection cannot be ruled out; the design limits
what it can achieve.

### 10.13 Background job integrity

**Problem.** Jobs were stored in Python's pickle format, which can run code when it is
read. The announcement on Telegram was sent while an article was being published, before
the article was saved.

**Impact.** Whoever could write to the queue could run code in the worker (unsafe
deserialisation). A slow outside
service held up publishing, and an error after the message left an announcement for an
article that was not published.

**Decision.** The queue contains data, never code. Messages are recorded together with the
change that caused them, and sent afterwards (transactional outbox).

**Control.** Jobs are JSON, and the worker runs only functions from
[a fixed list](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/core/jobs.py#L44) with [checked arguments](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/core/jobs.py#L61).
[record()](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/core/outbox.py#L77) stores a message in the same transaction as the article.
The worker [delivers](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/core/outbox.py#L166) it, and a
[regular search](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/core/outbox.py#L215) finds messages whose job was lost.

**Evidence.** Tests show that [other functions are refused](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/core/tests/test_jobs_outbox.py#L41),
that [a pickled job on the queue is never loaded](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/core/tests/test_stage12e_jobs.py#L440),
that [publishing never calls Telegram itself](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/blog/tests/test_workflow_security.py#L343),
and that [a lost message is found again](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/core/tests/test_stage12e_jobs.py#L402).

**Limits.** If the outside service does not answer, nobody can know whether the message
arrived. The application then [waits for a person](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/blog/tests/test_workflow_security.py#L394)
instead of sending it twice.

### 10.14 Dependency management

**Problem.** The audit in August found 50 known vulnerabilities in two outdated packages.
Images were named by tag, so the same file could bring a different image tomorrow. The
article editor, CKEditor 4, was no longer maintained.

**Impact.** Known vulnerabilities are the cheapest way in, because the instructions are
often public.

**Decision.** Pin what is built, let a robot suggest updates, and keep a known
vulnerability visible until it is fixed.

**Control.** Images are [pinned by digest](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/Dockerfile#L9), GitHub Actions by commit and
direct Python packages by version. [Dependabot](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/.github/dependabot.yml) looks for
updates every week. [pip-audit](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/.github/workflows/security.yml#L326) and
[Trivy](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/.github/workflows/security.yml#L477) check each change, and every run produces a
[list of components](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/.github/workflows/security.yml#L361) (SBOM). The finished image
contains [no package installer](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/Dockerfile#L66).

**Evidence.** Tests fail if [an image](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/config/test_consolidated_deploy.py#L105) or
[an action](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/config/test_consolidated_deploy.py#L140) is not pinned, or if
[pip is back in the image](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/config/test_consolidated_deploy.py#L92).

**Limits.** Python packages are pinned by version, not by hash. One known advisory has no
fix yet ([section 14](#14-residual-risks-and-risk-acceptance)).

## 11. Regression and integration testing

Each layer answers a question that the layer below cannot answer:

| Layer | Question | Result |
|---|---|---|
| Test suite with PostgreSQL and Redis | Do the rules hold, also with parallel requests? | 1,368 passed, none skipped |
| The same suite on GitHub, without Redis | Does it work on another machine? | 1,360 passed, 9 skipped that need Redis |
| Browser, Microsoft Edge over HTTPS | Can a person really use it with every protection on? | 95 of 95 checks |
| Running containers | Do limits, rights, logs and restarts behave as described? | 93 of 93 checks |
| Upgrade, rollback, backup, restore | Is the data still the same afterwards? | Passed |
| Odd and damaged input | Does anything break? | 7,634 requests and 49,326 damaged pictures without an unexpected error |

The [assessment results](security-assessment-results.md#4-tests-and-checks) name the
exact revision of every run.

**What the test suite had missed.** Several faults became visible only in operation:

- **A protection blocked another protection.** A strict `Referrer-Policy` made browsers
  send a form without its origin, and Django's CSRF protection refused exactly that.
  Nobody with a second factor could have signed in. Django's test client does not copy
  this behaviour of browsers, so all tests were green.
  [A new test](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/users/test_rfr1_browser_forms.py#L34) does.
- **The article editor never started.** Authors had got a plain text field.
- **A password alone could sign the owner out.** The rule "one session for each
  privileged account" ended the old session before the new one had passed the second
  factor. [Now it waits](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/users/test_stage12e_sessions.py#L193).
- **Small input, large effort.** A short text needed more than 40 seconds, and another
  more than 1 GB of memory.
- **A library kept what it should have removed.** The HTML filter leaves an attribute in
  place if the project's own check raises an error.
  [Now an error means no](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/core/html.py#L17).

In the last round alone, this step found 28 problems: 15 in the application or its
configuration, 9 in tests, 3 in documents and 1 in the test tools. All were corrected and
checked again.

## 12. DevSecOps and CI/CD security

```mermaid
flowchart TB
    dependabot["Dependabot, weekly:<br/>Python, Actions,<br/>base image"]
    change["Push or pull request"]

    subgraph required["Ten required checks, run side by side"]
        tests["Test suite with<br/>PostgreSQL"]
        django["Deployment checks,<br/>missing migrations"]
        zap["OWASP ZAP<br/>baseline scan"]
        bandit["Bandit"]
        semgrep["Semgrep"]
        codeql["CodeQL, two checks:<br/>Python, JavaScript"]
        gitleaks["Gitleaks,<br/>full history"]
        files["Trivy:<br/>files"]
        image["Trivy:<br/>application image"]
        tests ~~~ django ~~~ zap
        bandit ~~~ semgrep ~~~ codeql
        gitleaks ~~~ files ~~~ image
    end

    audit["pip-audit, SBOM<br/>red: no fix for Pillow yet"]
    person["Finding checked by hand<br/>before every merge"]
    rules["Ruleset on main:<br/>pull request, green checks,<br/>no bypass"]
    main(["Merge commit on main"])

    dependabot --> change
    change --> required
    change --> audit
    audit -- "not required" --> person
    required --> rules
    person --> rules
    rules --> main
```

- **What runs:** tests, Django's deployment checks, static analysis (Bandit, Semgrep,
  CodeQL), secret scanning of the complete history (Gitleaks), dependency and image
  scanning (pip-audit, Trivy), and a passive scan of a running copy (OWASP ZAP).
- **What protects the branch:** a ruleset without any exception for administrators. A
  merge needs a pull request, ten green checks and no open CodeQL alert of high severity
  or above.
- **What protects the pipeline:** actions are pinned by commit, jobs start with read
  access only, and [the token is not left in the working copy](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/config/test_consolidated_deploy.py#L151).
- **What it does not do:** there is no deployment job. The image is built, scanned and
  thrown away. The scan covers the application image that this project builds.

**Why one check is red.** pip-audit reports Pillow 13.0.0, and no fixed version exists.
There were three ways to deal with that: hide the finding with an exception, block every
merge, or leave the check red and look at it by hand. I chose the last one. The report
must name this one advisory and nothing else before anything is merged.

**Alerts were read, not counted.** Fifteen CodeQL alerts were dismissed as false positives
before the merge, each with a written reason.

The [pipeline documentation](../security.md) describes every job and its threshold.

## 13. Post-remediation assessment

On 29 December, after the fourth round, the AWS assessments were repeated:

| Assessment | First | Second | What the comparison means |
|---|---|---|---|
| Code review | 10 findings | 4 findings (1 high, 1 medium, 2 low) | 60 percent fewer reported findings |
| STRIDE model | 22 scenarios: 15 high, 7 medium | 20 scenarios: 17 high, 3 medium | Not a measure of closed weaknesses, see below |
| Design reviews | 3 non-compliant ratings | 12 non-compliant ratings | Not comparable, see below |

- **The four code review findings** concerned similar user names that shared a failure
  counter, unsafe defaults, an error caused by malformed reports, and different answers for
  hidden articles. The fifth round corrected all four.
- **The two threat models** are separate lists. A scenario is a hypothesis about what
  could happen, not a proven fault, so 20 scenarios are not "two better" than 22, and
  more of them were rated high. The second report also does not prove which commit it
  read.
- **The design reviews** rated different documents. The first pair included a proposed
  cloud installation that was never built, and several good ratings rested on it. The
  second pair described the local installation only. All twelve ratings were worked
  through in the fifth round. A few limits stay and are listed in
  [section 14](#14-residual-risks-and-risk-acceptance).

**What is missing.** AWS has not assessed the code after the fifth round. The 20 scenarios
have not been matched one by one with the final code. There is no confirmation by an
outside party, and a penetration test of this version has not taken place.

## 14. Residual risks and risk acceptance

I accepted these points for use on one computer with invented data, and for nothing else.

| Remaining risk | Why it is acceptable here | What changes the decision |
|---|---|---|
| Pillow 13.0.0, [GHSA-rr9w-vmjp-9cg9](https://github.com/advisories/GHSA-rr9w-vmjp-9cg9) | The application does not use the affected function | A fixed version |
| 53 findings of high severity in Debian packages of the application image, none with a fix | No root rights, no capabilities, no port to the outside | Fixed packages |
| Four OpenSSL advisories, [rated low by OpenSSL](https://openssl-library.org/news/secadv/20261229.txt) | They concern functions that the project's own code does not use | New base images |
| HTTP in the local demo | Reachable from this computer only | Any access from another device |
| No encryption between containers, except to PostgreSQL in the hardened start | All containers run on one computer | A second computer |
| Whoever controls the computer can change records and logs | The owner is trusted | Evidence that must convince somebody else |
| Inline styles allowed in the Content Security Policy | Scripts stay restricted, and styles can do less harm | A redesign of the pages |
| Tested in one browser and with simulated AI providers | No real users, assistant off by default | Real users or a real provider |
| Backups, maintenance and key custody need a person | One operator | Anything that must stay available |

**Everything has to be decided again** before other computers can reach the application,
before it stores data of real people, and before a real AI provider is connected.

## 15. Engineering trade-offs

| Decision | Gain | Price |
|---|---|---|
| Sessions and sign-in counters in PostgreSQL, not in Redis | Signing in and its limits keep working when Redis is down | More database queries |
| One lock for all AI spending | The limit is exact, even with parallel questions | Admission of questions happens one after the other |
| Highest possible cost reserved | The limit cannot be passed | Near the limit, a question may be refused that would have fitted |
| Changes to live articles are visible at once | Errors can be corrected quickly | A second person looks at them only afterwards |
| Privileged accounts have one session that ends after five idle minutes | A forgotten computer is a small risk | More sign-ins |
| Hidden equals missing | Nothing leaks through the answer | An author with a wrong link gets less help |
| Unclear messages wait for a person | No duplicate announcements | Somebody has to look |
| A red check instead of an exception | The finding cannot be forgotten | The project looks worse at first sight |

## 16. Lessons learned

1. **A finding is the start of an investigation.** One report named the right place but the
   wrong way in. In the last round, about half of the corrections came from reading the
   surrounding code and not from a report.
2. **Security controls can attack each other.** A lock that never ends, a sign-in rule that
   signs the owner out and a header that breaks a form were all added for security.
3. **Green tests prove what somebody thought of.** The most embarrassing faults appeared
   only when the application was used the way a person uses it.
4. **Correct the source, not the server.** After the penetration test in August, nginx was
   updated on the test server. The repository still named the old version in December, so
   the next installation would have brought it back. Now
   [a test](https://github.com/Babilalewis20004/football-hub-django/blob/v1.0.0/config/test_consolidated_deploy.py#L100) watches the version.
5. **Documents go out of date silently.** Reading the guides against the code found 13 wrong
   statements in 11 documents, some about security.
6. **An AI assistant is fast at writing, not at deciding.** It needed exact limits, a
   definition of proof and a stop after every round. Claims of success counted only with
   the output of a command.

## 17. Future improvements

- A penetration test of this version by somebody who did not build it.
- The AWS assessments once more, for the released commit, with each scenario matched to a
  control.
- Update Pillow as soon as a fix exists, and make pip-audit a required check.
- Include the images of the database, Redis and nginx in the scan, and let Dependabot
  watch the Compose files.
- Python packages locked by hash, and signed releases.
- Browser checks as a part of the pipeline, in more than one browser.
- Passkeys as a second factor that cannot be phished.
- Encrypted connections to Redis and a verified certificate for PostgreSQL.
- A copy of the security records on a second system.
- A Content Security Policy without inline styles.
- A trial with a real AI provider and a small limit on its side.

---

**Read on:** [assessment results with sources](security-assessment-results.md) ·
[security architecture](../architecture/security-architecture.md) ·
[testing guide](../../TESTING.md) ·
[release notes of v1.0.0](https://github.com/Babilalewis20004/football-hub-django/releases/tag/v1.0.0)
