---
name: ccsdk-implementation-pipeline
description: Use when implementing, debugging, reviewing, or validating code, documents, or deployment assets in the CCSDKScribe repository; follow this repository's implementation and release workflow.
---

# CCSDKScribe implementation pipeline

This is a repository-scoped Codex development workflow. It does not define a Runtime Capability Skill or change behavior outside CCSDKScribe. Keep product, engineering, and deployment requirements in their existing authority documents; link to them instead of copying them here.

## Establish scope before editing

1. Read [AGENTS.md](../../../AGENTS.md) and [ARCHITECTURE.md](../../../ARCHITECTURE.md). Inspect the current branch, worktree, staged diff, unstaged diff, and relevant untracked files before choosing files to edit. Preserve existing user changes and local commits; stage only this task's files.
2. Trace the relevant implementation, tests, and contract or execution asset. Read only the requirements that bear on the change, including applicable [engineering requirements](../../../doc/specs/engineering-requirements.md). Ask boundary questions when their answers would materially change scope, authorization, data meaning, acceptance, or release target; otherwise state a reasonable assumption and continue.
3. Before implementation, state the acceptance criteria and the oracle for each one (test, CI job, API result, or browser-observed behavior). If the expected result or validator is unclear, agree on how to verify it before writing code.

## Choose the implementation path

- Compare the materially viable approaches. If one is clearly best against the existing architecture and acceptance criteria, implement it in the current conversation and branch; do not create a comparison branch or worktree by default.
- If multiple materially viable approaches remain, use separate ordinary Codex conversations and worktrees to compare implementations. The managing conversation creates and tracks each peer conversation by thread ID, then reviews and integrates the result. These are peer tasks, not child agents; do not substitute subagents for a requested ordinary Codex conversation.
- Keep the change focused. Do not add explanatory documents when code, tests, or a concise link can express the required knowledge.

## Implement and verify

- Follow the repository's ownership and security boundaries. Treat the linked project documents as authoritative and do not restate their product or deployment rules in this Skill.
- Run the relevant tests and CI for the changed area. For Python Runtime changes, use the repository's `npm test`; use deployment checks for deployment changes. A passing unit test does not prove a real model, authorization, or document result.
- For observable page or interaction changes, sign in to the target test environment in Codex's in-app browser and check the agreed criteria. Follow [the test-environment and login entry](../../../deploy/README.md#测试环境与登录入口). If no relevant page can be operated, state that browser verification does not apply and use the appropriate tests or API oracle instead.
- Before completion, inspect the final diff and staged file list, report verification evidence and any requirement gaps, then create the required local Git commit containing only this task. Do not overwrite, stage, or commit unrelated user changes.

## Codeup release path

When a task calls for an ordinary Cloud Effect release, use the repository's existing Codeup development snapshot path, `scripts/publish-codeup.py`, which targets `dev`. Read its latest release metadata and the current product version before selecting the next version; if the release baseline cannot be established, state that gap instead of inventing a version. Apply the project's version rule: fixes increment patch, features increment the middle component and reset patch to `1`, and major changes increment the major component. Set `--version` and `--product-version` to the same selected `vX.Y.Z` and write a specific, accurate `--changes` summary; pass all three explicitly instead of relying on the publisher's placeholder defaults.

Commit the source changes first; the publisher requires a clean worktree. After the required checks pass and the source commit is ready, show the following in the current conversation, with identical version values:

```text
版本编号:[vX.Y.Z]
产品版本:[vX.Y.Z]
更新内容：<本次更新摘要>
```

For this ordinary `dev` snapshot, proceed with the authorized push after showing the details; do not ask for a duplicate confirmation. Follow [the deployment release and push checks](../../../deploy/README.md#推送前的文档检查), including the publisher's checks. A `dev` snapshot push does not deploy the main Flow. Use the main Flow only when the user explicitly requests it; the user may trigger it themselves or explicitly ask for that separate deployment.

Pass the selected values to the existing publisher, for example: `python scripts/publish-codeup.py --version vX.Y.Z --product-version vX.Y.Z --changes "<本次更新摘要>" --push`.

## Report

Briefly report the changed files, checks actually run, local commit SHA, applicable engineering-requirement statuses and gaps, and whether browser or remote release actions applied. Never claim an unrun check or deployment succeeded.
