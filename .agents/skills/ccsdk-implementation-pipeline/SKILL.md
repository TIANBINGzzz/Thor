---
name: ccsdk-implementation-pipeline
description: Use when implementing, debugging, reviewing, or validating changes in the CCSDKScribe repository.
---

# CCSDKScribe implementation pipeline

This is a repository-scoped Codex development workflow. It does not define a Runtime Capability Skill or change behavior outside CCSDKScribe. Keep product, engineering, and deployment requirements in their existing authority documents; link to them instead of copying them here.

## Establish scope before editing

1. Read [AGENTS.md](../../../AGENTS.md) and [ARCHITECTURE.md](../../../ARCHITECTURE.md). Inspect the current branch, worktree, staged diff, unstaged diff, and relevant untracked files before choosing files to edit. Preserve existing user changes and local commits; stage only this task's files.
2. Trace the relevant implementation, tests, and contract or execution asset. Read only the requirements that bear on the change, including applicable [engineering requirements](../../../doc/specs/engineering-requirements.md). Ask boundary questions when their answers would materially change scope, authorization, data meaning, acceptance, or release target; otherwise state a reasonable assumption and continue.
3. Before implementation, state the acceptance criteria and the oracle for each one (test, CI job, API result, or browser-observed behavior). If the expected result or validator is unclear, agree on how to verify it before writing code.

## Choose the implementation path

- Before choosing, compare viable approaches with the existing project workflow, architecture boundaries, acceptance oracle, relevant CI, and publishing steps. Resolve conflicts against the authoritative project documents, prefer the smallest approach that fits, and surface any conflict that changes scope or release target before implementation.
- CCSDKScribe product implementation is limited to the Python side; do not modify Java or frontend repositories. For every solution assessment, check cross-end dependencies and conflicts with existing workflows, architecture, and contracts. If requirements or acceptance need Java or frontend changes, explain in the main conversation which repository owns them, the affected interfaces or files, dependency order, coordination steps, and joint acceptance method; do not make those changes.
- When Java or frontend source is needed for analysis, first fetch the latest implementation from that repository's remote branch. Prefer `git fetch <remote> <branch>`, then inspect the verified commit SHA read-only or use an isolated checkout. Do not treat a possibly stale workspace as current and do not run `git pull` into another person's workspace. If fetching the latest source fails, report that the current implementation could not be confirmed and identify the known commit SHA.
- When using the `AgentResources` index referenced by `AGENTS.md`, read only the entry and material relevant to this task. Do not expose private credentials or environment files.
- Every requested feature implementation or fix must be carried out in a new ordinary Codex conversation created by the managing conversation. The managing conversation tracks it by thread ID and reviews and integrates its result. The implementation conversation is a peer task, not a child agent; a subagent must not replace it.
- If one approach is clearly best, have the new conversation implement it in the project's local/shared workspace without creating a new branch or worktree.
- If multiple materially viable approaches remain, create a separate ordinary Codex conversation and worktree for each approach. The managing conversation tracks them by thread ID, compares results, and integrates the selected implementation.
- Keep the change focused. Do not add explanatory documents when code, tests, or a concise link can express the required knowledge.

## Implement and verify

- Follow the repository's ownership and security boundaries. Treat the linked project documents as authoritative and do not restate their product or deployment rules in this Skill.
- Run the relevant tests and CI for the changed area. For Python Runtime changes, use the repository's `npm test`; use deployment checks for deployment changes. A passing unit test does not prove a real model, authorization, or document result.
- If acceptance criteria include a user-visible page, state, or workflow, sign in to the target test environment in Codex's in-app browser and check those criteria, even when the code change is backend-only. Follow [the test-environment and login entry](../../../deploy/README.md#测试环境与登录入口). Mark browser verification not applicable only when no page can exercise the criteria; explain why and use the relevant API or tests as the oracle instead.
- After validation, remove temporary plans, test/validation outputs, generated files, and extra worktrees created by this task once they are no longer needed. Verify each cleanup target was created by this task; preserve preexisting user files and resources belonging to other tasks. Keep final deliverables and requested artifacts, and keep added architecture and documentation minimal.
- Then inspect the final diff and staged file list, report verification evidence and any requirement gaps, and create the required local Git commit containing only this task. Do not overwrite, stage, or commit unrelated user changes.

## Codeup release path

After an ordinary feature or fix passes its checks, completing the task includes the default Codeup development snapshot push unless the user explicitly excludes remote publishing. Use the repository's existing `scripts/publish-codeup.py` path, which publishes to `dev`; do not wait for a separate release request. Read the latest dev release metadata and current product version before selecting the next version. If the release baseline cannot be established, state that gap instead of inventing a version. Apply the project's version rule: fixes increment patch, features increment the middle component and reset patch to `1`, and major changes increment the major component. Set `--version` and `--product-version` to the same selected `vX.Y.Z` and write a specific, accurate `--changes` summary; pass all three explicitly instead of relying on the publisher's placeholder defaults.

Commit the source changes first; the publisher requires a clean worktree. After local checks pass and the source commit is ready, show the following in the current conversation, with identical version values, then invoke the publisher with `--push`:

```text
版本编号:[vX.Y.Z]
产品版本:[vX.Y.Z]
更新内容：<本次更新摘要>
```

For this ordinary `dev` snapshot, proceed with the push after showing the details; do not ask for duplicate confirmation. The publisher runs its release checks before pushing; if a check fails, fix the issue and rerun it. Follow [the deployment release and push checks](../../../deploy/README.md#推送前的文档检查). A `dev` snapshot push does not deploy the main Flow. Use the main Flow only when the user explicitly requests it; the user may trigger it themselves or explicitly ask for that separate deployment.

Pass the selected values to the existing publisher, for example: `python scripts/publish-codeup.py --version vX.Y.Z --product-version vX.Y.Z --changes "<本次更新摘要>" --push`.

## Report

Briefly report the changed files, checks actually run, local commit SHA, applicable engineering-requirement statuses and gaps, and whether browser or remote release actions applied. Never claim an unrun check or deployment succeeded.
