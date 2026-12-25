---
name: garden-setup
description: Sets up a Software Garden in a repository through a short conversation. Reads the repository, helps the person decide the spec, the checks and what an agent may change, writes the settings, and finishes with a health check. Use when someone wants to introduce the garden (nursery) into their repository.
---

# Setting up a garden (`garden-setup`)

You take a person from nothing to a working garden in one repository, where `garden work --issue N` turns an Issue into a pull request on their own machine. The existing commands do the work. You read the repository, ask what only the person can decide, and write the settings. Speak the person's language.

This covers one repository run by hand. For a worker that runs in the cloud, use the `garden-hub-setup` skill instead: its settings live in a Control Plane, not in the target.

## 1. Check the starting point

Check these yourself and report only what is missing:

- `garden --version`, `git`, Python 3.11 or later, `gh auth status`, `claude --version`, and on Linux `bwrap`. Install steps are in steps 1 and 2 of the nursery's `docs/guides/quickstart.md`.
- The current directory is the root of the target repository, its `origin` is on GitHub, and there are no uncommitted changes. Stop if there are, and ask what to do with them.
- `.garden/garden.toml` does not exist yet. If it does, do not run `garden init`; use the `garden-doctor` skill instead.

If this is a company repository, ask whether the company allows its code to be given to an AI and whether the Claude contract is the company's. Stop if either is unclear.

## 2. Read the repository

Find out before asking: what the software does (README, entry points), the test, lint and type-check commands (package files, CI workflows), where source and tests live, and which files are risky (deployment, migrations, secrets, lock files). Run the test command once. If it fails now, tell the person: a garden cannot judge a change with tests that are already red.

## 3. Decide with the person

Propose an answer from what you read, and ask one thing at a time:

1. **What must stay true.** Three to five acceptance criteria (`AC-001`…) and one or two invariants (`INV-001`…), in the person's words. Prefer those that an existing test already covers.
2. **Which check proves each one.** Name the test. If no test covers a condition, say so. Then either add a test, or leave the condition out for now. Never list a condition under `covers` that the check does not test.
3. **What the agent may change.** Suggest the source and test directories for `allowed_paths`. Keep `.garden/**`, `docs/specs/**`, `.github/workflows/**` and the risky files in `forbidden_paths`.
4. **How far to go.** `propose_pr` lets the agent open a pull request, and the person always merges. `observe_only` only judges. Suggest `observe_only` when the tests are thin.

## 4. Write the settings

On a new branch:

1. Run `garden init --target .`. Add `--type cli`, `web-frontend`, `http-api` or `library` if it cannot tell the type.
2. Fill in `docs/specs/<repository>.md` with the agreed conditions. Leave `status: draft`.
3. Edit `.garden/garden.toml`. For `propose_pr`, start from the complete example in step 4 of the quick start for the installed version, and change the paths, commands and `covers`:

   ```sh
   VERSION=$(garden --version | grep -oE '[0-9]+\.[0-9]+\.[0-9]+')
   gh api -H 'Accept: application/vnd.github.raw' \
     "repos/s-hiraoku/hiraoku-software-garden/contents/docs/guides/quickstart.md?ref=v$VERSION"
   ```

   Keep `--permission-mode` and `--allowedTools` in the Claude command, and allow only the commands the checks need. Without them `claude -p` cannot edit files or run the tests.
4. Show the person the spec and the settings. Change `status` to `approved` only after they say that the spec is right.
5. Run `garden harness sync --target . --adapter claude --apply`. It puts skills in `~/.claude/skills`, so say so first.
6. Commit, push the branch and open a pull request. The person merges it. The garden trusts only what is on the approved branch.

## 5. Finish with the health check

After the merge, update the local `main` and run:

```sh
garden doctor --target . --all
```

Explain and fix what it finds as the `garden-doctor` skill describes. Then suggest one small Issue as the first job, and give the command `garden work --target . --issue <number>`. Run it only if the person asks, because it uses their Claude quota and opens a pull request.

End with what was set up, what is not covered by a check yet, and the first Issue to try.
