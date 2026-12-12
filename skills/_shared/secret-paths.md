# Secret-safety contract (shared)

Single source of truth for `/inspect`, `/domain-rules`, and `/docs-sync`. Each of those skills reads this file before touching the repository and aborts with an explicit error if it is missing. Change the list here only — never re-inline it into a skill.

## Never read

- Env files: `.env`, `.env.local`, `.env.*.local`, `.env.production`, `.env.prod`, and any other real (non-example) env file
- Keys & certificates: `*.key`, `*.pem`, `*.crt`, `*.p12`, `*.pfx`, `*.jks`, `*.keystore`, `id_rsa*`, `id_ed25519*`, `id_ecdsa*`, `.htpasswd`, `*.htpasswd`
- Package-manager / tool credentials: `auth.json` (Composer), `.npmrc`, `.yarnrc.yml`, `.pypirc`, `.netrc`, `.git-credentials`, `.dockercfg`, `.docker/config.json`
- Cloud & infra state: `.aws/`, `.azure/`, `.gcloud/`, `*credentials*.json`, `service-account*.json`, `*.tfstate`, `*.tfstate.backup`, `*.tfvars` (except `*.tfvars.example`), `kubeconfig`, `.kube/`
- Directories: `secrets/`, `credentials/`, `private/`, `config/secrets/`, `.secrets/`
- Encrypted-secret stores: `config/credentials/*.key`, `config/master.key`, `*.enc` keys, `.vault-token`
- Any file containing tokens, passwords, or production credentials

## May read

- `.env.example`, `.env.dist`, `.env.sample`, `*.tfvars.example`

## Readable files that may embed secrets

`docker-compose*.yml`, CI configs (`.github/workflows/*.yml`, `.gitlab-ci.yml`, `.circleci/config.yml`), `Dockerfile*`, `config/*.yaml`, and similar may be read for structure (service names, job names, commands, variable **names**). **Never copy a value** of an env var, `environment:`/`env:`/`variables:` entry, build arg, or connection string into any generated file, report, or quote — document the key name only (e.g. "`DATABASE_URL` required"), never its value.

## Git history

Never quote diff content from history — diffs may contain leaked secrets even when the working copy is clean. Only metadata (filenames, change frequency) is allowed.
