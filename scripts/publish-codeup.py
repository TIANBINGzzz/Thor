"""Build a filtered Codeup snapshot; pass --push to publish it."""

import argparse
import json
import os
from pathlib import Path, PurePosixPath
import subprocess
import sys
import tempfile
from check_docs import RECEIPT, ReviewError, review, snapshot


ROOT = Path(__file__).resolve().parents[1]
RELEASE_REF = "refs/heads/dev"


def git(*args, env=None, input=None):
    return subprocess.run(
        ["git", *args], cwd=ROOT, env=env, input=input,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True,
    ).stdout


def template_guides(source, paths):
    guides = set()
    for name in paths:
        path = PurePosixPath(name)
        if not path.match("python/capability_packs/*/templates/*/template.json") or len(path.parts) != 6:
            continue
        assets = json.loads(git("show", f"{source}:{name}")).get("assets", {})
        if assets.get("writing_guide") == "writing-guide.md":
            guide = (path.parent / "writing-guide.md").as_posix()
            if guide not in paths:
                raise SystemExit(f"模板声明的写作指南未提交：{guide}")
            guides.add(guide)
    return guides


def excluded(name, guides=()):
    path = PurePosixPath(name)
    if path.parts[0] in {".github", ".githooks"} or name.startswith("scripts/tests/"):
        return True  # 完整源码的 CI、钩子和文档测试不随运行代码交付。
    if name == RECEIPT:
        return True  # 回执由发布器生成，不接受源码树中预置的版本。
    if path.parts[0].lower() in {"doc", "docs"}:
        return True
    if any(part.lower().endswith(".local") or ".local." in part.lower()
           for part in path.parts):
        return True
    if path.name.lower() in {"agent.md", "agents.md", "claude.md"}:
        return True
    if path.name.lower() == "readme.md":
        return True
    if name in guides or name == 'python/capability_packs/doublehigh-report/writing-guide.md':
        return False
    return path.suffix.lower() in {".md", ".mdx", ".rst"} and not name.startswith(".claude/")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--push", action="store_true")
    parser.add_argument("--version", default="V1.0.0")
    parser.add_argument("--product-version", default="v1.0.0")
    parser.add_argument("--changes", default="sdk调用测试")
    args = parser.parse_args()
    # 发布说明保持三行；版本和更新内容可由每次发布传入。
    for value in (args.version, args.product_version, args.changes):
        if not value.strip() or any(c in value for c in "\r\n"):
            parser.error("Release fields must be nonempty single-line values.")
    message = f"版本编号:[{args.version}]\n产品版本:[{args.product_version}]\n更新内容：{args.changes}"
    if git("status", "--porcelain").strip():
        raise SystemExit("Commit local changes before building the Codeup snapshot.")
    source = git("rev-parse", "HEAD").decode().strip()
    git("fetch", "codeup", RELEASE_REF)
    parent = git("rev-parse", "FETCH_HEAD").decode().strip()
    parent_files = git("ls-tree", "--name-only", parent, "--", RECEIPT)
    previous = snapshot(ROOT, parent) if parent_files.strip() else None
    base = previous["source"] if previous else None
    if base and subprocess.run(["git", "cat-file", "-e", base + "^{commit}"], cwd=ROOT,
                               stderr=subprocess.DEVNULL).returncode:
        base = None  # 无上次完整源码历史时要求显式基线复核。
    decisions = review(ROOT, base, source)
    # 工作区已要求干净；在过滤 doc/ 之前验证同一提交的真实路由、字段、鉴权和 SSE 示例。
    suite = ROOT / "python/tests/test_api_reference.py"
    if not suite.is_file():
        raise ReviewError("缺少完整源码中的 API 契约测试，不能发布")
    subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", "python/tests",
                    "-t", "python", "-p", suite.name], cwd=ROOT, check=True)
    if previous and previous["source"] == source:
        decisions = previous["reviews"]  # 相同源码重发，保留原核对结论。
    paths = git("ls-tree", "-r", "--name-only", "-z", source).decode().split("\0")
    guides = template_guides(source, paths)
    removed = [name for name in paths if name and excluded(name, guides)]
    # A separate index leaves the source checkout and its staging area intact.
    with tempfile.TemporaryDirectory(prefix="codeup-publish-") as directory:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(directory) / "index")}
        git("read-tree", source, env=env)
        if removed:
            git("update-index", "--force-remove", "-z", "--stdin", env=env,
                input=("\0".join(removed) + "\0").encode())
        release_tree = git("write-tree", env=env).decode().strip()
        receipt = {"source": source, "tree": release_tree, "reviews": decisions}
        payload = (json.dumps(receipt, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode()
        blob = git("hash-object", "-w", "--stdin", input=payload).decode().strip()
        git("update-index", "--add", "--cacheinfo", f"100644,{blob},{RECEIPT}", env=env)
        tree = git("write-tree", env=env).decode().strip()
    remaining = git("ls-tree", "-r", "--name-only", "-z", tree).decode().split("\0")
    if not guides.issubset(remaining) or any(excluded(name, guides) for name in remaining if name and name != RECEIPT):
        raise SystemExit("Filtered snapshot validation failed.")
    if (tree == git("rev-parse", f"{parent}^{{tree}}").decode().strip()
            and git("show", "-s", "--format=%B", parent).decode("utf-8").strip() == message):
        commit = parent
    else:
        commit = git("commit-tree", tree, "-p", parent, "-F", "-",
                     input=message.encode("utf-8")).decode().strip()
    snapshot(ROOT, commit)
    print(f"Source: {source}\nRelease: {commit}\nExcluded: {len(removed)} files")
    for name in removed:
        print(f"  {name}")
    if args.push:
        # A normal fast-forward push rejects concurrent remote changes.
        git("push", "codeup", f"{commit}:{RELEASE_REF}")
        remote = git("ls-remote", "codeup", RELEASE_REF).decode().split()[0]
        if remote != commit:
            raise SystemExit("Remote verification failed.")
        print("Published and verified Codeup dev.")
    else:
        print("Release snapshot prepared. Use --push to publish.")


if __name__ == "__main__":
    try:
        main()
    except ReviewError as error:
        raise SystemExit(f"文档检查未通过：{error}") from error
