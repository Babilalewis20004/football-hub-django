# Football Hub

[![Security Pipeline](https://github.com/Babilalewis20004/football-hub-django/actions/workflows/security.yml/badge.svg)](https://github.com/Babilalewis20004/football-hub-django/actions/workflows/security.yml)
[![CodeQL](https://github.com/Babilalewis20004/football-hub-django/actions/workflows/codeql.yml/badge.svg)](https://github.com/Babilalewis20004/football-hub-django/actions/workflows/codeql.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

Football Hub is a publishing platform for football articles, built with Django.
Authors write, editors approve and publish, readers comment, and an optional AI
assistant answers questions from the published articles.

It is also an application security project. The application was reviewed,
threat-modelled, corrected in five rounds and tested again before its first
release. The work, the evidence and the remaining risks are documented.

**Start here:**
[Security case study](docs/case-study/application-security-case-study.md) ·
[Results and their sources](docs/case-study/security-assessment-results.md) ·
[Release v1.0.0](https://github.com/Babilalewis20004/football-hub-django/releases/tag/v1.0.0)

| | |
|---|---|
| **Security** | Two-factor sign-in, approval of exact revisions, least privilege for every service, a spending limit for the AI assistant |
| **Assessments** | The AWS code review reported 10 findings before the corrections and 4 after four rounds. The fifth round corrected these too, but AWS has not looked at the code since |
| **Tests** | 1,369 automated tests. On GitHub, 1,360 pass and 9 are skipped because they need Redis. Those pass locally |
| **Pipeline** | Ten checks must pass before a merge, from static analysis to a scan of the running site |
| **Technology** | Python 3.12, Django 5.2, PostgreSQL 16, Redis 7, Docker Compose, nginx, PydanticAI |
| **Scope** | Runs on one computer, with invented data. Not hosted and not certified. This version has not had a penetration test |

> **Why the Security Pipeline badge is red:** one check, pip-audit, reports a
> published advisory for Pillow 13.0.0. On 30 December 2026 there was no fixed
> version. The finding stays visible instead of being ignored. The ten required
> checks passed for the release.

[Objectives](#objectives) · [Screenshots](#screenshots) · [Features](#features) ·
[Security](#security-engineering-highlights) · [Architecture](#architecture) ·
[Testing](#testing-and-verification) · [Installation](#installation) ·
[Limitations](#limitations-and-deployment-scope) · [Documentation](#documentation)

## Objectives

- **Engineering:** build a complete web application with roles, an editorial
  workflow, live chat, background jobs and an AI assistant, in a form that
  others can run and check.
- **Security:** find its weaknesses, rank them, correct their causes, and check
  the corrections with tests and on running containers.
- **Evidence:** say what was tested, on which version, and what is still open.

## Screenshots

People, clubs and articles are invented. The assistant's answer comes from a
simulated provider.

| Homepage | Article |
|---|---|
| ![Homepage with a lead article and editors' picks](docs/screenshots/homepage.png) | ![Article page with author, category and text](docs/screenshots/post-detail.png) |
| **Editorial workflow** | **AI assistant** |
| ![Editor dashboard with columns for draft, in review, approved and published](docs/screenshots/editor-dashboard.png) | ![The assistant answers a question with a link to an article](docs/screenshots/assistant.png) |

<details>
<summary>More: author dashboard, support inbox, sign-in and second factor</summary>

| Author dashboard | Support inbox |
|---|---|
| ![Author dashboard with the author's own articles by status](docs/screenshots/author-dashboard.png) | ![Support inbox with waiting and assigned chats](docs/screenshots/support-inbox.png) |
| **Sign-in** | **Second factor** |
| ![Sign-in form](docs/screenshots/login.png) | ![Page that asks for the code of the authenticator app](docs/screenshots/two-factor.png) |

</details>

## Features

- **Editorial workflow.** Five roles, from Reader to Admin. An article moves from
  draft through review and approval to publication, and by default nobody approves
  their own text. [Who may do what](docs/security/authorization-matrix.md)
- **AI assistant.** It searches the published articles, answers with links to them
  and streams its replies. It works with Anthropic, OpenAI or a local Ollama model,
  and is off by default. [Design and limits](docs/architecture/ai-football-assistant.md)
- **Support chat.** The assistant can offer to fetch a person. Staff answer from a
  live inbox. [How it works](docs/architecture/realtime-chat-flow.md)
- **For readers:** comments, likes, saved articles, search, categories and tags.
- **Telegram announcements** for new articles, optional. [Setup](TELEGRAM.md)

It is not a live data service: there are no scores, fixtures or league tables.

## Security engineering highlights

I set the scope and the rules, reviewed and approved every round, and decided on
the remaining risks. An AI coding assistant wrote most of the code and tests of the
five rounds.
[How the work was divided](docs/case-study/application-security-case-study.md#3-security-objectives-and-assessment-scope)

| Topic | What the release does | Case study |
|---|---|---|
| Accounts | Limits sign-in attempts for each account and each address. A lock has a fixed end that further guesses cannot move. Authenticator secrets are encrypted | [10.1](docs/case-study/application-security-case-study.md#101-authentication-and-login-throttling), [10.2](docs/case-study/application-security-case-study.md#102-mfa-and-account-recovery) |
| Sessions | Closes open WebSockets when a session ends, even if Redis is down | [10.3](docs/case-study/application-security-case-study.md#103-session-lifecycle-and-websocket-revocation) |
| Publishing | Lets only the exact revision go live that another person has approved | [10.5](docs/case-study/application-security-case-study.md#105-editorial-approval-and-revision-integrity) |
| Least privilege | Gives each service its own database and Redis account and only the secrets it uses | [10.7](docs/case-study/application-security-case-study.md#107-redis-service-isolation), [10.8](docs/case-study/application-security-case-study.md#108-postgresql-least-privilege), [10.9](docs/case-study/application-security-case-study.md#109-secrets-management) |
| Records | Keeps sign-in, account and spending records that the site itself cannot change | [10.10](docs/case-study/application-security-case-study.md#1010-audit-and-logging-integrity) |
| AI assistant | Reserves the highest possible cost before each call, masks contact details, and lets the model suggest but not act | [10.12](docs/case-study/application-security-case-study.md#1012-ai-assistant-data-protection-and-spending-controls) |
| Background jobs | Stores jobs as data for a fixed list of functions, never as code | [10.13](docs/case-study/application-security-case-study.md#1013-background-job-integrity) |

The complete list of controls, with the files behind them, is in the
[security architecture](docs/architecture/security-architecture.md#controls-at-a-glance).

## Architecture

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

Solid lines exist in every installation. Dashed parts are optional and off by
default. No cloud infrastructure belongs to this release, so none is shown.

| Layer | Technology |
|---|---|
| Web | Django 5.2.20, Django Channels 4.3, Daphne 4.2 (ASGI), WhiteNoise |
| Data | PostgreSQL 16 with pgvector, Redis 7 |
| AI assistant and jobs | PydanticAI 2.80, django-rq |
| Pages | Django templates, Bootstrap 5.3, HTMX 1.9, plain JavaScript without a build step |
| Security | django-otp, django-simple-captcha, django-csp 4.0, nh3, cryptography |
| Runtime | Python 3.12, Docker Compose, nginx 1.30 in the hardened start |

More: [system architecture](docs/architecture/system-architecture.md) ·
[data flows](docs/architecture/data-flow.md) ·
[database design](docs/database/README.md) ·
[all dependencies](docs/architecture/technology-stack.md)

## Testing and verification

| Check | Result |
|---|---|
| Test suite on GitHub, release commit | 1,360 passed, 0 failed, 9 skipped |
| Test suite with PostgreSQL and Redis, local | 1,368 passed, 0 failed, 0 skipped. One corrected function with one new test followed |
| Browser, Microsoft Edge over HTTPS, local | 95 of 95 checks |
| Running containers, local | 93 of 93 checks |
| Upgrade, rollback, backup and restore, local | Passed |

The local results are the project's own.
[Exact revisions, sources and limits](docs/case-study/security-assessment-results.md#4-tests-and-checks)

**Pipeline.** Every push runs the tests, Django's deployment checks, Bandit,
Semgrep, pip-audit, Gitleaks, Trivy and an OWASP ZAP baseline scan. CodeQL runs for
`main` and once a week. A ruleset on `main` demands a pull request and ten green
checks, without an exception for administrators.
[What each job does](docs/security.md)

**Run the tests yourself:**

```bash
pip install -r requirements-dev.txt
python -m pytest
```

They need PostgreSQL with pgvector, and nine of them Redis. Do not run them inside
the Compose `web` container, because they would empty the site's keys in Redis.
[TESTING.md](TESTING.md) has the settings.

## Installation

You need Git, Python 3 and Docker with Compose 2.24.4 or newer.

```bash
git clone https://github.com/Babilalewis20004/football-hub-django.git
cd football-hub-django
cp .env.example .env

# Prints a random value. Put it after SECRET_KEY= in .env
python -c "import secrets; print(secrets.token_urlsafe(50))"

# Creates the passwords and keys in ./.secrets
python docker/init_local_secrets.py

docker compose up --build -d
docker compose exec web python manage.py createsuperuser

# Replace <name> with the user name from the previous step
docker compose exec web python manage.py mfa_enrollment issue --user <name> --reason "first administrator"
```

1. Sign in at <http://localhost:8000/admin/>. The last command printed the code with
   which the new administrator sets up the authenticator app. It is valid for 15
   minutes.
2. A new installation is empty. Create the categories of the menu first: Champions
   League, La Liga, Premier League, Serie A, Transfers and Predictions. Every article
   needs a category, and the menu answers "not found" until they exist.
3. Readers register themselves. The administrator makes them authors or editors. Both
   need an authenticator app, and a code issued like the first one.

This is the **local demo:** plain HTTP, reachable from this computer only. The
[hardened start](docs/docker.md#hardened-start) adds HTTPS, read-only containers and
a check that refuses unsafe settings. The [deployment guide](docs/deployment.md)
covers a setup without Docker and troubleshooting.

Settings come from `.env`. [.env.example](.env.example) explains each one, and
[this list](docs/architecture/deployment-architecture.md#environment-variables-from-envexample--the-authoritative-list-of-what-this-app-expects)
shows the defaults.

### Trying the AI assistant

The assistant is off by default. To see it without an account at a provider, set
these values in `.env`:

```ini
ASSISTANT_ENABLED=True
ASSISTANT_STAFF_ONLY=False
ASSISTANT_MODEL=loadtest:stream
ASSISTANT_ALLOW_LOADTEST_MODEL=True
ASSISTANT_ALLOW_ZERO_PRICE=True
```

Then run `docker compose up -d --force-recreate web worker` and sign in. This
offline model gives canned replies, so it shows the interface, not the quality.
[Choosing a model provider](docs/architecture/ai-football-assistant.md#choosing-a-model-provider)
explains a local model with Ollama and the paid providers.

## Limitations and deployment scope

Football Hub is a portfolio project for one computer. It has not been approved for
production use.

- **No outside confirmation.** The latest AWS assessments came before the final
  corrections. This version has not had a penetration test.
- **Pillow 13.0.0 has a published advisory**
  ([GHSA-rr9w-vmjp-9cg9](https://github.com/advisories/GHSA-rr9w-vmjp-9cg9)) without a
  fixed version. The application does not use the affected function.
- **The local demo speaks plain HTTP.** Traffic between the containers is not
  encrypted either, except to PostgreSQL in the hardened start.
- **Whoever runs the computer can change everything,** including records and logs.
- **Inline styles are allowed** in the Content Security Policy. Bootstrap and HTMX
  come from public CDNs, pinned by hash.
- **Without a mail server nobody can reset a password by email.** The
  [operator commands](docs/security/operations-security.md#12-when-you-are-locked-out)
  cover that.
- **No deployment automation, monitoring or failover.** The guides for
  [AWS and Google Cloud](docs/deployment/README.md) describe an earlier version and
  have not been tried with this one.
- **Some links lead nowhere yet:** a few in the footer and the "Get notified" button.

Reasons, and what would reopen each decision:
[residual risks](docs/case-study/application-security-case-study.md#14-residual-risks-and-risk-acceptance)

## Project structure

```text
config/       settings, URLs, ASGI entry point, start-up and log safety
core/         shared parts: jobs, outbox, media, limits, audit records
users/        accounts, roles, sign-in limits, second factor, sessions
blog/         articles, comments, editorial workflow
chat/         support chat and inbox over WebSockets
assistant/    AI assistant: agent, tools, guardrails, search, spending ledger
pages/        static pages, feedback and newsletter forms
templates/    Django templates
static/       CSS and JavaScript
docker/       entry point, secrets, nginx, PostgreSQL, Redis, backup scripts
docs/         case study, architecture, database, security and operation
.github/      pipeline, CodeQL, Dependabot
```

## Documentation

| Topic | Documents |
|---|---|
| Security case study | [Case study](docs/case-study/application-security-case-study.md), [results and sources](docs/case-study/security-assessment-results.md) |
| Security design | [Security architecture](docs/architecture/security-architecture.md), [who may do what](docs/security/authorization-matrix.md), [Content Security Policy](docs/security/csp/CSP_NOTES.md) |
| Pipeline and tests | [Security pipeline](docs/security.md), [testing](TESTING.md) |
| Running it | [Docker](docs/docker.md), [deployment guide](docs/deployment.md), [operations](docs/security/operations-security.md), [authenticator keys](docs/security/mfa-key-management.md) |
| Dated records | [Dependency audit, August 2026](SECURITY_AUDIT_2026-08-10.md), [code review, 21 December 2026](docs/security/review-2026-12-21.md) |
| Everything else | [Documentation index](docs/README.md) |

## License

[MIT](LICENSE)
