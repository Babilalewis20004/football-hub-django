# Deployment Documentation

This folder covers **cloud deployment** of Football Hub. It complements —
does not replace — the existing local/manual deployment documentation:

| Guide | Covers |
|---|---|
| [../deployment.md](../deployment.md) | Full local setup walkthrough (clone → Docker Compose → running site) |
| [../docker.md](../docker.md) | The local demo and the hardened start with HTTPS on one machine, credentials, networking, health checks, and platform-portability notes |
| [../architecture/deployment-architecture.md](../architecture/deployment-architecture.md) | *Why* the Docker/Nginx/Daphne architecture is shaped the way it is — read this first if you want the reasoning behind the choices these cloud guides build on |
| **[aws.md](aws.md)** | Production deployment to **Amazon Web Services** — ECS Fargate, RDS PostgreSQL, ElastiCache Redis, ECR, ALB, Route 53, ACM |
| **[gcp.md](gcp.md)** | Production deployment to **Google Cloud Platform** — Cloud Run, Cloud SQL, Memorystore, Artifact Registry, Cloud DNS |

## Which guide do I want?

- **Just running the app locally?** → [../deployment.md](../deployment.md)
- **Running it on one machine with HTTPS and the hardened settings?** → [../docker.md](../docker.md#hardened-start)
- **Deploying to AWS as a managed, scalable service?** → [aws.md](aws.md)
- **Deploying to GCP as a managed, scalable service?** → [gcp.md](gcp.md)

## What has changed since the cloud guides were written

The guides describe the release of August 2026 and have not been tried since.
Football Hub is a portfolio project for one machine; production use would need
its own review. Whoever follows them has to add at least:

- **Authenticator keys.** The app does not start without `MFA_SEED_KEYS_FILE`
  and `MFA_CODE_PEPPERS_FILE`
  ([mfa-key-management.md](../security/mfa-key-management.md)).
- **HTTPS settings** are on by default (`PRODUCTION`), and the app refuses to
  start if one is weakened or `ACCOUNT_EMAIL_ORIGIN` is missing.
- **Two database roles.** Migrations run as the owner of the tables, the site
  as a role with fewer rights; only then are the audit records protected
  ([docker.md](../docker.md#credentials)). Migrate in a job of its own
  (`DJANGO_MIGRATE=0` for the site).
- **A worker**, with exactly the command in `docker-compose.yml`. Without it
  nothing is indexed, summarised or announced.
- **Uploaded images** are never served straight from storage: Django decides
  who may see one (`MEDIA_ACCEL_REDIRECT` hands the transfer to Nginx, as
  `docker/nginx/default.conf` shows).
- **The client's address** has to come from a proxy listed in
  `TRUSTED_PROXY_IPS`, in a header that proxy overwrites.
- **Maintenance and backups**: sections 7 and 10 of
  [operations-security.md](../security/operations-security.md).

## Baseline this documentation assumes

Both cloud guides deploy the **same Docker image** built from this
repository's `Dockerfile` — nothing about the application, its container
image, or its startup sequence (`docker/entrypoint.sh`: wait for DB →
migrate → `setup_roles` → `backfill_user_roles` → conditionally
`collectstatic` → serve) changes between local Docker Compose and either
cloud. What changes is *what runs the container* (Fargate vs. Cloud Run),
*what provides Postgres/Redis* (managed services instead of sibling
containers), and *where uploaded files are kept* (see each guide's Static and
Media Files section — this is the one place both guides ask you to make a
deliberate choice, because the current codebase has no S3/Cloud Storage
integration built in; see [Known limitations](#known-limitations-carried-into-both-guides)).

Both guides assume you've already read [../deployment.md §1–§4](../deployment.md)
(project overview, prerequisites, environment variables) — they don't
repeat that material, only what's different in the cloud.

## Known limitations carried into both guides

These are gaps in the *current application code*, not gaps in this
documentation. Both guides call them out explicitly at the point they
matter, rather than silently working around them:

1. **No object-storage integration.** `requirements.txt` does not include
   `django-storages` (or `boto3`/`google-cloud-storage`), and
   `config/settings.py` has no `STORAGES`/`DEFAULT_FILE_STORAGE` override.
   `ImageField`/`FileField` uploads (`Post.featured_image`,
   `CustomUser.avatar`) always write to the local filesystem
   (`MEDIA_ROOT`) via Django's default storage backend. Both guides
   document the no-code-change option (a shared network filesystem — EFS
   on AWS, a Cloud Storage FUSE volume mount on GCP — reusing the same
   Nginx-serves-`/media/` pattern `docker-compose.prod.yml` already uses)
   and name direct S3/Cloud Storage object-storage integration as a
   **future application change**, not something silently added here.
2. **No application health-check endpoint.** The `web` service's Docker
   healthcheck is a bare TCP connect (see [../docker.md](../docker.md)).
   Both guides use that same shallow check for ALB/Cloud Run health
   checks — it confirms the process is listening, not that it can reach
   the database.
3. **`CSRF_TRUSTED_ORIGINS` is empty** by default. This is usually fine for a
   single domain served over HTTPS with a correctly configured proxy; it is
   an environment variable if another origin is needed.
4. **Migrations run automatically on every container start**
   (`docker/entrypoint.sh`). This is safe with exactly one running
   instance (true for local Docker Compose today). Both cloud guides flag
   where this needs a deliberate decision once more than one task/instance
   can start concurrently — see each guide's Database Migration Strategy
   section.
