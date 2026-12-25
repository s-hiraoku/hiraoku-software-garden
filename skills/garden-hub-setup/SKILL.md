---
name: garden-hub-setup
description: Takes a person from nothing to the first pull request made by a Software Garden worker in the cloud. Creates the Control Plane and the private state store, sets up the first garden with its specs and checks, guides the person through accounts and secrets, and resumes where it stopped. Use when someone wants to introduce the garden (nursery), set up a Control Plane or garden-state, or continue a setup that stopped halfway.
---

# From nothing to the first pull request (`garden-hub-setup`)

You set up a Software Garden for a person who may know nothing about it. You are finished when a worker in the cloud has opened a pull request for a real Issue in their repository, not when a check is green. Speak the person's language, and explain a garden term the first time you use it.

Three repositories are involved, all in the person's account or organization:

| Repository | What it is | Visibility |
| --- | --- | --- |
| Target (for example `app`) | Their product. It gets pull requests, and one small workflow if they want fast wake-ups | As it is |
| Control Plane (`garden-control-plane`) | Specs, checks and limits for every target, and the workflow that runs the worker | Private |
| State store (`garden-state`) | The worker's ledger of runs and costs | Private, always |

The nursery (`s-hiraoku/hiraoku-software-garden`) is public and is only read. Nobody needs a copy of it.

## Rules

- **Never see a secret value.** The person types each one into their own terminal or browser. Do not ask for one in the chat, and do not read one from a file, the clipboard or the environment.
- **Ask before each step that others can see or that starts work**: creating a repository, inviting an account, the push in step 6, running the worker. One yes can cover a list you showed.
- **The person decides** the spec, the paths an agent may change, the limits, and every merge.
- Never overwrite an existing repository, file, label or secret. Reuse what is there, and ask when it is not what you expected.

## 1. Choose the size

Ask which one fits, and recommend the first for someone who only wants to try:

- **On their own machine**: one repository, no second account, no Control Plane. Do step 2, follow `garden-setup` as you read it there, and ignore the rest of this skill.
- **In the cloud**: the worker picks up Issues by itself while the machine is off. Continue. It takes about ten steps from the person, and a second GitHub account.

For a company repository, ask whether the company allows its code to be given to an AI, whether the Claude contract is the company's, and whether its organization allows classic personal access tokens. Stop at the first no.

## 2. Get the tools

Check `git`, Python 3.11 or later, `uv`, `gh` 2.48.0 or later, `gh auth status`, and `garden --version`. Report only what is missing. Install the CLI from the latest release if it is missing or older:

```sh
GARDEN_VERSION=$(gh api repos/s-hiraoku/hiraoku-software-garden/releases/latest --jq .tag_name)
uv tool install --force "git+https://github.com/s-hiraoku/hiraoku-software-garden@$GARDEN_VERSION"
```

Then read these two at the same version. They are part of your instructions:

```sh
for path in skills/garden-setup/SKILL.md docs/guides/worker-cloud.md; do
  gh api -H 'Accept: application/vnd.github.raw' \
    "repos/s-hiraoku/hiraoku-software-garden/contents/$path?ref=$GARDEN_VERSION"
done
```

## 3. Find where to start

People leave this setup halfway, because accounts and tokens take time. So start every time by looking at what exists, and never rely on memory or on notes. Agree on the names first (`OWNER`, `CP`, `STATE`, the target `OWNER/APP`, and `ID`, its lower-case name in the Control Plane), then check from the top and continue at the first row that is not done:

| Done when | How to see it | Step |
| --- | --- | --- |
| Both private repositories exist | `gh repo view OWNER/CP --json visibility`, the same for `STATE` | 4 |
| The settings are written | a clone of `CP` has `garden.toml` and `gardens/ID/garden.toml` | 5 |
| Second account can write | `gh api repos/OWNER/APP/collaborators/BOT/permission --jq .permission`, the same for `STATE` | 6 |
| Secrets and variables exist | `gh secret list --repo OWNER/CP`, `gh variable list --repo OWNER/CP` (names only) | 6 |
| The settings are live | `gh api repos/OWNER/CP/contents/garden.toml` answers | 7 |
| The worker made a pull request | `gh pr list --repo OWNER/APP --state all --search 'head:garden/'` | 8 |

Tell the person in one line what is done and what comes next. Settings that are written but not pushed exist only on this machine, so say where the clone is whenever you stop.

## 4. Create the two repositories

```sh
gh repo create OWNER/STATE --private
gh repo create OWNER/CP --private
```

Leave both empty. If a name exists, look at it: an empty private repository, or one that already plays this role, is reused. If `STATE` is public, stop and ask, because the ledger must not be public. If creating is refused, give the person <https://github.com/new> with the exact name and "Private", and continue when they say it is done.

## 5. Write the settings

Clone `CP` next to the target, make sure its branch is `main` (`git symbolic-ref HEAD refs/heads/main` while it is empty), and work there. **Do not push yet**: the workflows start on a schedule as soon as they are on `main`, and would fail without the secrets.

```sh
garden hub init --target . --hub-id HUB_ID --with-worker-workflow --state-repository OWNER/STATE
garden hub add --hub . --id ID --type TYPE https://github.com/OWNER/APP.git
```

`HUB_ID` is a short lower-case name, such as the owner's. `TYPE` is `cli`, `web-frontend`, `http-api` or `library`. Propose lower daily limits than the generated ones for a first trial (`daily_max_runs`, `daily_cost_usd` under `[worker]`).

### 5.1 The garden

Follow sections 2 and 3 of `garden-setup` to read the target and decide the conditions, the checks and the paths with the person. The place differs: **the worker reads only `gardens/ID/` in the Control Plane.** Do not run `garden init` in the target. If the target already has `.garden/garden.toml`, carry its agreed content over, and say that from now on the copy in the Control Plane counts for the worker.

- `gardens/ID/specs/ID.md`: the agreed conditions. Set `status: approved` only after the person says that the spec is right.
- `gardens/ID/garden.toml`: replace the placeholder check, and allow the work. The example is for npm:

  ```toml
  [delegation]
  mode = "propose_pr"
  allowed_paths = ["src/**", "test/**"]
  forbidden_paths = [".garden/**", ".github/workflows/**"]
  max_retries = 1
  max_duration_sec = 1200
  max_cost_usd = 3.0
  require_checks = ["tests"]

  [checks.tests]
  kind = "check"
  command = ["sh", "-c", "\"$GARDEN_DIR/harness/check.sh\""]
  timeout_sec = 600
  covers = ["AC-001"]
  status = "active"

  [agents.claude]
  adapter = "claude"
  command = [
    "claude", "-p", "--output-format", "json",
    "--permission-mode", "acceptEdits",
    "--allowedTools", "Read,Edit,Write,Glob,Grep,Bash(npm ci:*),Bash(npm test:*),Bash(git diff:*),Bash(git status:*)",
    "--append-system-prompt", "Run `npm ci` before the tests if node_modules is missing.",
    "--max-turns", "40",
  ]
  timeout_sec = 900
  max_cost_usd = 1.5

  [workflow]
  default_agent = "claude"
  ```

### 5.2 Make the target's tests run on the worker

The runner is a fresh machine. It has Python 3.12 and the agent, and nothing the target depends on. When the worker looks after an open pull request, it also runs the checks **without a network** and with everything outside the working copy read-only. A target without dependencies needs only its test command in `check.sh`. Otherwise fetch the dependencies beforehand with two executable scripts (`chmod +x`).

`gardens/ID/harness/prepare.sh` takes a checkout of the target and fills a cache under the home directory:

```sh
#!/bin/sh
# Fetches the dependencies, so that check.sh can restore them without a network.
set -eu
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
cp "$1/package.json" "$1/package-lock.json" "$work"
cd "$work"
npm ci --ignore-scripts --no-audit --no-fund --cache "$HOME/.cache/garden/ID-npm"
```

`gardens/ID/harness/check.sh` runs in the working copy:

```sh
#!/bin/sh
set -eu
if [ ! -d node_modules ]; then
  npm ci --offline --no-audit --no-fund --cache "$HOME/.cache/garden/ID-npm" ||
    npm ci --no-audit --no-fund
fi
npm test
```

Adapt both to the target. For Python packages, `prepare.sh` creates a virtual environment in `$HOME/.cache/garden/ID-venv`, and `check.sh` creates it only if it is missing and then calls its `python`. Anything the checks write must go into the working copy, under a path the target's `.gitignore` covers, or into `$TMPDIR`.

In `.github/workflows/worker.yml`, add this to the **`lane`** job, after "Sync pinned pstack skills":

```yaml
      - name: Prepare target dependencies (ID)
        if: ${{ contains(format(' {0} ', matrix.lane.repo || inputs.repo || vars.GARDEN_WORKER_REPOS || 'ID'), ' ID ') }}
        continue-on-error: true
        env:
          GH_TOKEN: ${{ secrets.GARDEN_TARGET_TOKEN }}
        run: |
          gh repo clone OWNER/APP "$RUNNER_TEMP/ID" -- --quiet --depth 1
          env -u GH_TOKEN gardens/ID/harness/prepare.sh "$RUNNER_TEMP/ID"
```

If the target needs a certain Node.js version, set it as `node-version` in the `lane` job, and add the same `actions/setup-node` step to `hub-watch.yml`, which runs the checks every hour. From npm 12 on, "Install agent CLIs" also needs `--allow-scripts=@anthropic-ai/claude-code`. For another language, add its setup action to both files. Tell the person that `garden hub worker-workflow --force` drops these lines, so they have to be put back after it.

### 5.3 Prove it here

Commit on `main` in the Control Plane clone without pushing, then run the garden against a clean checkout of the target:

```sh
gh repo clone OWNER/APP /tmp/ID-trial
gardens/ID/harness/prepare.sh /tmp/ID-trial
garden run verify --target /tmp/ID-trial --garden-dir "$PWD/gardens/ID"
```

Go on only with `SATISFIED`. `INCONCLUSIVE` means a condition without a check, or a check that could not run: read `garden report` for the run it names. On Linux with `bwrap`, also prove the restore without a network, in a fresh checkout:

```sh
gh repo clone OWNER/APP /tmp/ID-offline && cd /tmp/ID-offline
GARDEN_DIR=<Control Plane>/gardens/ID bwrap --ro-bind / / --dev /dev --proc /proc --bind "$PWD" "$PWD" \
  --setenv TMPDIR "$PWD" --unshare-net -- sh -c '"$GARDEN_DIR/harness/check.sh"'
```

## 6. What only the person can do

Set these variables yourself:

```sh
gh variable set GARDEN_AGENT_NPM_PACKAGES --repo OWNER/CP --body '@anthropic-ai/claude-code'
gh variable set GARDEN_PSTACK_ADAPTER --repo OWNER/CP --body claude
```

Then hand over one item at a time, wait, and check it with the table in step 3 before the next one:

1. **A second GitHub account for the worker (`BOT`)**, made at <https://github.com/signup>. The worker refuses Issues that its own account marked as ready, so their own account does not work. In a company, an administrator may have to create it.
2. **Access for it.** With a yes, you invite it with write permission to the target and the state store, and not to the Control Plane: `gh api -X PUT repos/OWNER/APP/collaborators/BOT -f permission=push`. The person accepts both invitations while signed in as `BOT`, at `https://github.com/OWNER/APP/invitations`.
3. **Its token.** Signed in as `BOT`, they create a classic token with the `repo` scope and an expiry date at <https://github.com/settings/tokens/new>. Fine-grained tokens do not work for a collaborator on a personal repository.
4. **The secrets.** The person runs these in their own terminal, one at a time, and pastes the value at the prompt. Pasting several lines at once stores the next command as the secret.

   ```sh
   gh secret set GARDEN_TARGET_TOKEN --repo OWNER/CP       # the token of BOT
   gh secret set GARDEN_STATE_TOKEN --repo OWNER/CP        # the same token
   gh secret set CLAUDE_CODE_OAUTH_TOKEN --repo OWNER/CP   # shown by `claude setup-token`
   ```

   With an API key they set `ANTHROPIC_API_KEY` instead. Never both: the key would win, and be billed per use. A subscription is for the person's own repositories; a company uses its own contract or key.
5. **Protection of `main` in the target**, so that only pull requests change it: `https://github.com/OWNER/APP/settings/branches`. Private repositories on a free plan cannot do this; say so and go on.

## 7. Go live

Show the person the spec, the allowed paths and the limits once more. After a yes, push `main` of the Control Plane. From now on the worker runs on a schedule, but it touches only Issues labelled `garden:ready`.

```sh
garden doctor --target . --all
```

Fix every finding under "すぐ直す" (fix now) before you go on. Then create the label in the target, and leave it alone if it exists:

```sh
gh label create garden:ready --repo OWNER/APP --description 'The garden worker may start this Issue'
```

**Wake-ups.** GitHub starts scheduled runs late, often by hours. To start as soon as the label is set, install the sender in a clone of the target, on a branch, and open a pull request for the person to merge:

```sh
garden hub wake-workflow --target . --hub <Control Plane> --repository OWNER/CP
```

If the target is public, use `--repository-from-variable` instead of `--repository`, so that the name of the Control Plane stays private, and set the variable `GARDEN_CONTROL_PLANE` to `OWNER/CP` in the target. The person creates a fine-grained token with their own account, for the Control Plane only, with Contents: Read and write, at <https://github.com/settings/personal-access-tokens/new>, and stores it with `gh secret set GARDEN_WAKE_TOKEN --repo OWNER/APP`. This can wait until after the first pull request, because step 8 starts the worker by hand.

## 8. The first pull request

1. Rehearse without writing: `gh workflow run worker.yml --repo OWNER/CP -f repo=ID -f dry_run=true`, then `gh run watch` on that run. Read the log of a failed step before you change anything.
2. Agree on one small Issue: one behavior, conditions that a test can check, inside the allowed paths. With a yes, create it and add `garden:ready` **with the person's own account**.
3. Start the worker: `gh workflow run worker.yml --repo OWNER/CP -f repo=ID`. Watch the run. Expect several minutes.
4. No pull request? Look at the comment on the Issue and at the end of the log of the `lane` job.

   | What you see | What to do |
   | --- | --- |
   | No `lane` job, nothing selected | Check the label, who set it, and `skipped` in the `plan` log |
   | `agent_blocked` | The agent needed a command that is missing in `--allowedTools` |
   | `INCONCLUSIVE` | The check could not run on the runner: read "Prepare target dependencies" and step 5.2 |
   | An error about signing in | The Claude secret is wrong or expired. The person sets it again |
   | `garden:needs-human` on the Issue | Fix the cause, remove the label with the person's yes, and start again |

   A change to the Control Plane counts once it is on its `main`.

You are done when the pull request is there. Show the link. The person reviews and merges it. Then say in a few lines how to go on: write an Issue, label it `garden:ready`, review the pull request; stop everything by disabling "Garden Cloud Worker" under Actions in the Control Plane; check the health with `garden doctor --target . --all`; add another repository by coming back to this skill at step 5 with a new `ID`.
