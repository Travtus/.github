# .github

This is a repository for Travtus' workflow templates.

To include a new template, add it to the workflow-templates directory. This repository also has its own workflows
in its .github directory. This is for PR automation around the workflows themselves (e.g., automated comments). 

If you update this repository's template for automatic comments, then you should also update this repository's workflow
for automatic comments.

## Contents

- [Project configuration file](#project-configuration-file)
- [Reusable workflows](#reusable-workflows)
  - [`cdk-deploy.yml`](#cdk-deploy)
  - [`auto_assign_round_robin.yml`](#auto-assign-round-robin)
  - [`pr_size_check.yml`](#pr-size-check)
  - [`release_source_check.yml`](#release-source-check)
  - [`release_approval_check.yml`](#release-approval-check)
  - [`run-alembic-migrations.yml`](#run-alembic-migrations)
  - [`deploy_ecs_service_to_env.yaml`](#deploy-ecs-service-to-env)
  - [`check_promptlayer_labels.yaml`](#check-promptlayer-labels)
  - [`ai_review.yaml`](#ai-review)

## Project configuration file

If you use `uv` to manage your Python projects, please copy `pyproject-uv.toml` to your project root and rename it to `pyproject.toml`.
This file contains the configuration for the `uv` tool, which is used to manage Python projects.

For other package management tools, like `pip`, `poetry`, you can use the `pyproject.toml` file as a reference to create your own configuration file.

## Reusable workflows

<a id="cdk-deploy"></a>
### `cdk-deploy.yml` — Provision infrastructure with CDK

Runs `uv sync --all-groups --frozen`, `cdk synth`, and `cdk deploy` for a
consumer repository CDK app. Use this when a service repo owns its deployable
`cdk.json` and stack code but wants the shared Travtus OIDC/CDK workflow shape.

**Triggers:** `workflow_call`

**Inputs:**

| Name | Required | Default | Description |
|---|---|---|---|
| `ENV` | yes | — | One of `dev`, `qa`, `uat`, or `prod`; passed as `-c env=<ENV>`. |
| `CDK_STACKS` | no | `--all` | `--all` or space-separated stack names for `cdk deploy`. |
| `WORKING_DIRECTORY` | no | `.` | Directory containing `cdk.json`. |
| `PYTHON_VERSION` | no | `3.13` | Python version for `uv`. |
| `NODE_VERSION` | no | `20` | Node version for the CDK CLI. |
| `CDK_VERSION` | no | `2.1128.0` | `aws-cdk` CLI version. |
| `AWS_REGION` | no | `us-east-2` | AWS region for OIDC and CDK. |
| `IMAGE_TAG` | no | empty | Optional full 40-character lowercase hex commit SHA passed as `-c imageTag=<IMAGE_TAG>`. |
| `PRIVATE_DEPENDENCY_REPOSITORIES` | no | `platform-infra-toolkit` | Newline-separated private Travtus repositories available to the install step. |
| `DEPLOYMENT_ID` | no | `cdk` | Safe stable id used to name the reviewed cloud-assembly artifact; callers with multiple deploy jobs must use a unique value per job. |
| `PLAN_ONLY` | no | `false` | Run synth and diff without running the provision job. Use this for pull-request plans. |

**Secrets:** `PLATFORM_ADMIN_APP_PRIVATE_KEY`, `AWS_OIDC_ROLE_ARN` (required).

**Variables:** `PLATFORM_ADMIN_APP_ID` (required; the App client ID).

The workflow mints a short-lived GitHub App token scoped to
`PRIVATE_DEPENDENCY_REPOSITORIES`. The App installation needs `Contents: Read`
for each listed repository. Checkout credentials are not persisted, private
repository access is verified with bounded exponential backoff before `uv sync`
to absorb transient GitHub 404s, persistent failures still stop the job, and
temporary Git URL rewriting is removed when the install step exits.

The workflow synthesizes and runs `cdk diff` in a preview job, then uploads the
resulting cloud assembly. A second job targets the GitHub Environment named by
`ENV`, waits for its native protection rules, and deploys that exact assembly.
Configure required reviewers and deployment-branch rules on every deployment
environment; keep the caller pinned to an immutable workflow commit or release.

With `PLAN_ONLY: true`, the preview uses a template-only `cdk diff`, publishes
the result in the Actions job summary, and skips only the provision job. Normal
deployment calls still preview, wait for environment approval, and deploy.

**Example:**
```yaml
jobs:
  deploy-warehouse:
    uses: Travtus/.github/.github/workflows/cdk-deploy.yml@main
    secrets:
      PLATFORM_ADMIN_APP_PRIVATE_KEY: ${{ secrets.PLATFORM_ADMIN_APP_PRIVATE_KEY }}
      AWS_OIDC_ROLE_ARN: ${{ secrets.AWS_OIDC_ROLE_ARN }}
    with:
      ENV: uat
      CDK_STACKS: data-platform-warehouse-uat
      WORKING_DIRECTORY: .
      IMAGE_TAG: ${{ github.sha }}
      PRIVATE_DEPENDENCY_REPOSITORIES: platform-infra-toolkit
      DEPLOYMENT_ID: warehouse-uat
```

<a id="auto-assign-round-robin"></a>
### `auto_assign_round_robin.yml` — PR reviewer assignment

Assigns PR reviewers from the `Platform` and `frontend` GitHub teams based on changed file extensions. The workflow is intended to be selected as an organization ruleset required workflow, so individual repositories do not need caller workflows.

**Routing:**
- `Platform`: `.py`, `.yaml`, `.yml`, `.sql`
- `frontend`: `.ts`, `.tsx`, `.js`, `.jsx`, `.css`, `.scss`

Mixed PRs receive one reviewer from each matching team. Reviewer selection is round-robin and tracked in one bot-managed issue comment in `Travtus/.github`; `counts` are audit-only and do not drive assignment. The workflow uses GitHub Actions `concurrency` with `cancel-in-progress: false` so simultaneous PRs queue instead of racing the same state comment.

**Secrets and variables:**
- `PLATFORM_ADMIN_APP_ID` repository or organization variable
- `PLATFORM_ADMIN_APP_PRIVATE_KEY` repository or organization secret
- `SLACK_BOT_TOKEN` repository or organization secret

`PLATFORM_ADMIN_APP_ID` must contain the GitHub App **client ID** because `actions/create-github-app-token@v3` uses `client-id`.

The GitHub App must be able to read team members, request PR reviewers, read issue comments, and update the state issue comment. Required permissions:
- Repository `Pull requests`: read/write
- Repository `Issues`: read/write
- Organization `Members`: read-only

Slack mentions use the selected GitHub user's public email from `GET /users/{username}` and Slack `users.lookupByEmail`. If the GitHub public email is not set, the GitHub reviewer is still assigned and Slack is skipped with a workflow warning.

Before enabling the workflow:
- Confirm Slack channel IDs in `.github/auto_reviewer_config.json`.
- Use the configured state issue: `https://github.com/Travtus/.github/issues/70`.
- If the workflow does not find the state comment, it creates one automatically.
- To create it manually, add one comment containing:

````markdown
<!-- auto-reviewer-state -->
```json
{
  "Platform": {
    "cursor": -1,
    "last_reviewer": null,
    "previous_order": [],
    "counts": {}
  },
  "frontend": {
    "cursor": -1,
    "last_reviewer": null,
    "previous_order": [],
    "counts": {}
  }
}
```
````

<a id="release-source-check"></a>
### `release_source_check.yml` — Release branch source enforcement

Fails a pull request into a long-lived release branch unless it comes from the stage before it in **`develop` → `qa` → `uat` → `main`**. A repository without a stage skips it, so the allowed source is the nearest existing branch before the target:

| Repository branches | `qa` accepts | `uat` accepts | `main` accepts |
| --- | --- | --- | --- |
| `develop`, `qa`, `uat`, `main` | `develop` | `qa` | `uat`, `hotfix/*` |
| `develop`, `uat`, `main` | — | `develop` | `uat`, `hotfix/*` |
| `develop`, `main` | — | — | `develop`, `hotfix/*` |

Pull requests into any other branch pass without a check, and pull requests from forks into a release branch fail. This stops feature branches from skipping `develop`, which leaves release branches with work `develop` never receives.

**Triggers:** `pull_request` (`opened`, `synchronize`, `reopened`, `edited`, so a retargeted pull request is re-checked)

**Permissions:** `contents: read`. It lists the repository's branches with the workflow's own `GITHUB_TOKEN`; if that lookup fails, the check fails.

**Enabling it.** This is a required workflow, enforced through an organization ruleset rather than called from each repository:

1. Organization → Settings → Repository → Rulesets → New branch ruleset, named `_product-release-source`, with no bypass list.
2. Target repositories: include `product-*`, and exclude `product-sanity-cms` and `product-gateway-embedded-script`, whose feature branches merge straight into `main`.
3. Target branches: `qa`, `uat` and `main`.
4. Rules: **Require workflows to pass before merging** → repository `Travtus/.github`, path `.github/workflows/release_source_check.yml`, pinned to a tag or commit SHA so later edits here do not change enforcement until the ruleset is updated.
5. Start in **Evaluate** mode, review the rule insights, then switch to **Active**.

<a id="release-approval-check"></a>
### `release_approval_check.yml` — Release approval check

Replaces a human approval on release pull requests with a check that every change in the release was already approved. It is the approval gate for the branches it runs on, so the rulesets for those branches can require zero approvals.

- **Release pull request** (the stage before the target in `develop` → `qa` → `uat` → `main`, the same order as [`release_source_check.yml`](#release-source-check)): every commit is traced to the merged pull request that introduced it (`GET /repos/{owner}/{repo}/commits/{sha}/pulls`), whether that pull request was squashed or merged. The merge commits of earlier releases and back-merges (one stage branch into another) are skipped. A commit that only reached an earlier stage some other way, such as a direct push or cherry-pick, has no pull request of its own and fails.
- **Any other pull request** (such as `hotfix/*` → `main`), and a release whose commits do not all trace to an approved pull request, needs approvals on the pull request itself.

An approval counts when it is the reviewer's latest decision, comes from a person who is not the author (not a bot), and, for a merged pull request, was submitted before the merge. Each pull request is held to its base branch's rulesets (read from `GET /repos/{owner}/{repo}/rules/branches/{branch}`): it needs as many approvals as they require, and never fewer than one. An approval on an earlier commit counts, so fixing review comments after approval is fine, unless those rulesets dismiss stale approvals or require approval of the most recent push. Then only an approval of the final head commit counts. A team sets this on its own `develop` ruleset.

The job summary is the change-management record: the decision, the head commit, and a row for every commit with its source pull request, author, approver and approval time.

**Triggers:** `pull_request`. A ruleset only runs this workflow on `opened`, `synchronize` and `reopened`, and never on `pull_request_review`. After approving a pull request that failed this check, re-run the failed job: the script reads reviews when it runs, so a re-run sees the new approval. No push is needed.

**Permissions:** `contents: read`, `pull-requests: read`, with the workflow's own `GITHUB_TOKEN`. It never approves, comments or pushes. If GitHub cannot be read, the check fails.

**Slack (optional):** set the organization secret `SLACK_RELEASE_WEBHOOK` to an incoming webhook to get a one-line result per run. Without it, nothing is sent.

**Limits:**
- A release with 250 or more commits is not traced. GitHub lists at most 250 commits of a pull request, and tracing takes about two API calls a commit against the `GITHUB_TOKEN` limit of 1,000 an hour. Such a release needs an approval of its own.
- `commits/{sha}/pulls` only returns merged pull requests for commits on the repository's default branch. In a repository whose default branch is not `develop` (for example `main`), release commits do not trace, so releases there fall back to an approval of the release itself.
- Required approvals are read from the rulesets as they are now, not as they were when a source pull request merged.

**Enabling it.** This is a required workflow, enforced through an organization ruleset:

1. Organization → Settings → Repository → Rulesets, and open the ruleset that already covers the release branches to gate, or create one with no bypass list. Repositories without release stages work too: every pull request there is checked on its own approvals.
2. Add **Require workflows to pass before merging** → repository `Travtus/.github`, path `.github/workflows/release_approval_check.yml`, pinned to a commit SHA.
3. Leave the existing approval rules in place at first. The check falls back to a human approval, so it blocks nothing those rules allow, except an approval made on an older commit. Once its job summaries look right, set the approval count to 0 in the rulesets for those branches.

<a id="pr-size-check"></a>
### `pr_size_check.yml` — PR size enforcement

Fails a PR when the number of changed lines exceeds **750** (configurable in the workflow). Designed to keep PRs reviewable and aligned with trunk-based development.

**Triggers:** `pull_request`, `pull_request_review`

Add the `large-pr-exception` label only when a PR cannot reasonably be split. When the label is present, the size failure is skipped. The workflow requests review from the Platform Admin team and fails until the PR has an approval from a member of that team.
The exception path does not wait or poll for approval, so it does not extend workflow runtime. If a later Platform Admin approval does not retrigger the required workflow, rerun the check or use a separate GitHub App/per-repo `pull_request_review` workflow to retrigger it.
Platform Admin approval is PR-scoped, not commit-scoped, so a subsequent rebase or synchronize event does not require a fresh approval unless that approval is dismissed or superseded by a later change-requested review from the same admin.

Configure the repository variable `PLATFORM_ADMIN_APP_ID` with the GitHub App client ID and secret `PLATFORM_ADMIN_APP_PRIVATE_KEY` for a GitHub App installation that can read org team membership and request PR reviewers.

**Excluded from the line count:**
- `**/*.md`
- `**/test/**`, `**/tests/**`, `**/unit_test/**`, `**/unit_tests/**`
- `**/alembic*/**`
- `**/open_api.yaml`
- `**/requirements*.txt`
- Lockfiles such as `uv.lock`, `poetry.lock`, `Pipfile.lock`, `package-lock.json`, `npm-shrinkwrap.json`, `yarn.lock`, `pnpm-lock.yaml`, `bun.lock`, `bun.lockb`, `Cargo.lock`, `Gemfile.lock`, `go.sum`, and `composer.lock`
- `pyproject.toml`
- `.github/workflows/**`
- Binary files (Git reports `-` in numstat)


<a id="run-alembic-migrations"></a>
### `run-alembic-migrations.yml` — Run Alembic migrations on ECS

Runs an Alembic command as a one-shot Fargate task using an existing ECS task definition (with a `containerOverrides` command). Waits for the task to finish, prints a CloudWatch log URL, and fails on non-zero exit.

**Triggers:** `workflow_call`, `workflow_dispatch`

**Inputs:**

| Name | Required | Default | Description |
|---|---|---|---|
| `ECS_CLUSTER_NAME` | yes | — | ECS cluster name |
| `TASK_DEF` | yes | — | Task definition family or ARN |
| `CONTAINER_NAME` | yes | — | Container name within the task definition |
| `SUBNET_IDS` | yes | — | Comma-separated private subnet IDs |
| `SECURITY_GROUP_ID` | no | `""` | Security group ID (omit to use VPC default) |
| `MIGRATION_COMMAND` | no | `upgrade head` | One of `upgrade head`, `downgrade -1`, `downgrade base` |
| `AWS_REGION` | no | `us-east-2` | AWS region |

**Secrets:** `AWS_OIDC_ROLE_ARN` (required) — IAM role assumed via OIDC.

**Example:**
```yaml
jobs:
  migrate:
    uses: Travtus/.github/.github/workflows/run-alembic-migrations.yml@main
    secrets:
      AWS_OIDC_ROLE_ARN: ${{ secrets.AWS_OIDC_ROLE_ARN }}
    with:
      ECS_CLUSTER_NAME: my-cluster
      TASK_DEF: my-service
      CONTAINER_NAME: app
      SUBNET_IDS: subnet-aaa,subnet-bbb
      SECURITY_GROUP_ID: sg-123
      MIGRATION_COMMAND: upgrade head
```

---

<a id="deploy-ecs-service-to-env"></a>
### `deploy_ecs_service_to_env.yaml` — Deploy ECS service (build → migrate → restart)

Orchestrates a full ECS service deploy for one environment by chaining three reusable workflows:

1. **build** — `build_and_deploy_docker_to_ecr.yaml` builds and pushes the Docker image to ECR.
2. **migrate** — `run-alembic-migrations.yml` runs Alembic migrations as a one-shot ECS task. Skipped if `RUN_MIGRATIONS: false`.
3. **restart** — `restart-ecs-services-template.yaml` forces a new deployment of the ECS service. Runs only if `build` succeeded and `migrate` succeeded or was skipped.

**Triggers:** `workflow_call`

**Inputs:**

| Name | Required | Default | Description |
|---|---|---|---|
| `ECR_REPO_NAME` | yes | — | ECR repository name |
| `DOCKER_CONTEXT` | no | `.` | Docker build context path |
| `ECS_CLUSTER_NAME` | yes | — | ECS cluster name |
| `TASK_DEF` | yes | — | Task definition family or ARN (used by migration) |
| `CONTAINER_NAME` | yes | — | Container name within the task definition |
| `SUBNET_IDS` | yes | — | Comma-separated private subnet IDs |
| `SECURITY_GROUP_ID` | no | `""` | Security group ID (omit to use VPC default) |
| `RUN_MIGRATIONS` | no | `true` | Whether to run Alembic migrations before restart |
| `MIGRATION_COMMAND` | no | `upgrade head` | One of `upgrade head`, `downgrade -1`, `downgrade base` |
| `AWS_REGION` | no | `us-east-2` | AWS region |

**Secrets:** `PAT_GITHUB`, `AWS_OIDC_ROLE_ARN`, `AWS_ACCOUNT` (all required).

**Example:**
```yaml
jobs:
  deploy-staging:
    uses: Travtus/.github/.github/workflows/deploy_ecs_service_to_env.yaml@main
    secrets:
      PAT_GITHUB: ${{ secrets.PAT_GITHUB }}
      AWS_OIDC_ROLE_ARN: ${{ secrets.AWS_OIDC_ROLE_ARN }}
      AWS_ACCOUNT: ${{ secrets.AWS_ACCOUNT }}
    with:
      ECR_REPO_NAME: my-service
      ECS_CLUSTER_NAME: staging-cluster
      TASK_DEF: my-service
      CONTAINER_NAME: app
      SUBNET_IDS: subnet-aaa,subnet-bbb
      SECURITY_GROUP_ID: sg-123
      RUN_MIGRATIONS: true
```

<a id="check-promptlayer-labels"></a>
### `check_promptlayer_labels.yaml` — PromptLayer label release gate

Fails when any prompt listed in the calling repo has its `uat` and `prod` PromptLayer labels pointing to different versions. Use it as a gate on prod deploys so a release cannot go out while a prompt change is still only on `uat`.

**Triggers:** `workflow_call`

List the prompts the repo fetches from PromptLayer in `promptlayer-prompts.txt` at the repo root, one name per line. Blank lines and lines starting with `#` are ignored.

```text
# promptlayer-prompts.txt
conversation_summary
alerts_agent
```

Every prompt is checked before the job fails, so one run reports every mismatch. A prompt with a missing label, an unknown name, or a PromptLayer API error also fails the job. `name==version` lines are rejected: version pinning is not supported yet.

| Input | Default | Description |
| --- | --- | --- |
| `PROMPTS_FILE` | `promptlayer-prompts.txt` | Path to the prompt list in the calling repo |
| `LABEL_A` | `uat` | Label whose version is the reference |
| `LABEL_B` | `prod` | Label that must point to the same version |

**Secret:** `PROMPTLAYER_API_KEY`

The check itself is `.github/scripts/check_promptlayer_labels.py`, which the workflow checks out from this repository at the workflow's own commit, so callers need no Python setup.

```yaml
jobs:
  prompt-labels:
    uses: Travtus/.github/.github/workflows/check_promptlayer_labels.yaml@main
    secrets:
      PROMPTLAYER_API_KEY: ${{ secrets.PROMPTLAYER_API_KEY }}

  deploy:
    needs: prompt-labels
    # ...
```

<a id="ai-review"></a>
### `ai_review.yaml` — AI pull request review

Runs a Claude review of a pull request and posts a sticky summary comment with inline comments. The `review` job reads the PR with no write access and holds the Claude token. The `publish` job holds `pull-requests: write` and sees neither the token nor the PR code. The agent is limited to reading the PR checkout, the pinned `travtus-apm` checkout and the prepared review inputs.

**Triggers:** `workflow_call`, from a caller on `pull_request_target` (`opened`, `synchronize`, `reopened`, `ready_for_review`)

| Input | Default | Description |
| --- | --- | --- |
| `AGENT` | `claude` | Review agent. Any other value fails the review job |
| `RUNS_ON` | `travtus-ci` | Runner label for the `review` job. A rerun uses `ubuntu-latest` |
| `APM_REF` | a pinned `travtus-apm` commit | Commit that supplies the review rules and knowledge |

**Secret:** `PLATFORM_ADMIN_APP_PRIVATE_KEY`, plus the repository variable `PLATFORM_ADMIN_APP_ID`. The Claude token is not passed by the caller: it is the `CLAUDE_CODE_OAUTH_TOKEN` secret of the `ai-review` environment.

Before the first run in a repository:

1. Create the `ai-review` environment. Restrict it to the default branch, add no required reviewers, and store `CLAUDE_CODE_OAUTH_TOKEN` there.
2. Protect the default branch with a ruleset that has no bypass, so a PR cannot change the reviewed workflow.
3. Install the Platform Admin App on `travtus-apm`.
4. Add the repository to runner group 3, or pass `RUNS_ON: ubuntu-latest`. See the `travtus-ci` fleet in `platform-shared-infra`. Runners need git 2.40 or newer.

Pin the caller to a commit, as `@<sha>`: the scripts are checked out at the workflow's own commit.

```yaml
on:
  pull_request_target:
    types: [opened, synchronize, reopened, ready_for_review]

permissions:
  contents: read
  pull-requests: write

jobs:
  ai-review:
    uses: Travtus/.github/.github/workflows/ai_review.yaml@<sha>
    secrets:
      PLATFORM_ADMIN_APP_PRIVATE_KEY: ${{ secrets.PLATFORM_ADMIN_APP_PRIVATE_KEY }}
```

Nothing is reviewed or posted for drafts, forks, bot authors, PRs whose base is not the default branch (the `ai-review` environment only admits the default branch, so stacked PRs are skipped), PRs with no reviewable changes, or PRs over 1,000 changed lines (same exclusions as `pr_size_check.yml`).

**Known limits**

- Put no `concurrency:` with `cancel-in-progress` at workflow level or on the caller's `uses:` job. Cancelling the whole run skips `publish`, so no sticky is posted. The workflow has its own job-level groups.
- A PR that was reviewed and later becomes a skip (for example it grows past the line limit) keeps its old sticky comment.
