"""检查 Git 提交中的手册和 API 参考。规则随仓库版本维护；不读取环境凭据。"""
import argparse
from fnmatch import fnmatchcase
from functools import lru_cache
from html.parser import HTMLParser
from io import BytesIO
import json
import os
from pathlib import Path
import posixpath
import re
import subprocess
import sys
from urllib.parse import unquote, urlsplit


ROOT = Path(__file__).resolve().parents[1]
RULES = json.loads(Path(__file__).with_name("doc-review-rules.json").read_text(encoding="utf-8"))
RECEIPT = "deploy/doc-review.json"  # 仅存在于过滤后的 Codeup 发布提交。
SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
LINK = re.compile(r"\]\(([^)\s]+)\)")


class ReviewError(ValueError):
    pass


def checkout_env():
    # Git 钩子可能导出当前业务仓的定位变量。跨仓核验必须按 -C 指定的工作树读取。
    local = {"GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE", "GIT_PREFIX",
             "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_SHALLOW_FILE"}
    return {k: v for k, v in os.environ.items() if k not in local}


def git(repo, *args, data=None):
    return subprocess.run(["git", "-C", str(repo), *args], input=data, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, check=True, env=checkout_env()).stdout


def rev(repo, name):
    return git(repo, "rev-parse", "--verify", "--end-of-options", f"{name}^{{commit}}").decode().strip()


@lru_cache(maxsize=2048)
def blob(repo, commit, path):
    return git(repo, "show", f"{commit}:{path}")


def changed(repo, before, after):
    return {p.decode("utf-8", "surrogateescape") for p in
            git(repo, "diff", "--name-only", "-z", "--no-renames", before, after).split(b"\0") if p}


def matches(paths, patterns):
    return {p for p in paths if any(fnmatchcase(p, pattern) for pattern in patterns)}


class ApiPage(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids, self.links, self.examples = set(), [], []
        self.pre, self.title = None, False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if attrs.get("id"):
            self.ids.add(attrs["id"])
        if tag == "a" and attrs.get("href"):
            self.links.append(attrs["href"])
        if tag == "pre":
            self.pre = []
        if tag == "h1":
            self.title = True

    def handle_data(self, data):
        if self.pre is not None:
            self.pre.append(data)

    def handle_endtag(self, tag):
        if tag == "pre" and self.pre is not None:
            self.examples.append("".join(self.pre).strip())
            self.pre = None


def local_link(repo, commit, doc, href, anchors):
    url = urlsplit(href)
    if url.scheme or url.netloc:
        return None
    if not url.path:
        if url.fragment and unquote(url.fragment) not in anchors:
            raise ReviewError(f"{doc}: 找不到锚点 {href}")
        return None
    dest = posixpath.normpath(posixpath.join(posixpath.dirname(doc), unquote(url.path)))
    if dest.startswith(("../", "/")):
        raise ReviewError(f"{doc}: 非仓库内链接 {href}")
    try:
        return dest, blob(repo, commit, dest)
    except subprocess.CalledProcessError as exc:
        raise ReviewError(f"{doc}: 找不到引用 {href}") from exc


def validate(repo, commit, key):
    path = RULES[key]["path"]
    text = blob(repo, commit, path).decode("utf-8")
    if key == "api":
        page = ApiPage()
        page.feed(text)
        if not page.title:
            raise ReviewError(f"{path}: 缺少页面标题")
        for href in page.links:
            local_link(repo, commit, path, href, page.ids)
        for example in page.examples:
            if example.startswith(("{", "[")):
                try:
                    json.loads(example)
                except json.JSONDecodeError as exc:
                    raise ReviewError(f"{path}: JSON 示例无效（行 {exc.lineno}，列 {exc.colno}）") from exc
    else:
        from PIL import Image
        anchors = {re.sub(r"[^\w -]", "", title.lower()).replace(" ", "-")
                   for title in re.findall(r"^#{1,6} +(.+)$", text, re.M)}
        if not anchors:
            raise ReviewError(f"{path}: 缺少手册标题")
        image_count = 0
        for href in sorted(set(LINK.findall(text))):
            item = local_link(repo, commit, path, href, anchors)
            if item and item[0].startswith("doc/images/user-manual/"):
                with Image.open(BytesIO(item[1])) as image:
                    if image.format != "JPEG" or image.size != (1920, 1080):
                        raise ReviewError(f"{item[0]}: 须为 1920×1080 JPEG")
                    image.load()
                image_count += 1
        if not image_count:
            raise ReviewError(f"{path}: 未引用任何手册截图")


def chronological_changes(repo, base, head):
    """用每个提交与第一父提交的差异判断先后；合并一次算入被引入的最终变化。"""
    for line in git(repo, "rev-list", "--first-parent", "--reverse", "--parents", f"{base}..{head}").splitlines():
        commit, *parents = line.decode().split()
        parent = parents[0] if parents else git(repo, "hash-object", "-t", "tree", "--stdin", data=b"").decode().strip()
        yield commit, changed(repo, parent, commit)


def resolve_docs_update(docs_repo, value, rule):
    """跨仓库的更新须指向确实更改了目标文档/截图的可解析源码提交。"""
    if not SHA.fullmatch(value):
        raise ReviewError(f'{rule["trailer"]}: updated 后须给出完整的文档源码提交 SHA')
    commit = rev(docs_repo, value)
    paths = {p.decode("utf-8", "surrogateescape") for p in git(
        docs_repo, "diff-tree", "--root", "-m", "--no-commit-id", "-r", "--no-renames",
        "--name-only", "-z", commit).split(b"\0") if p}
    if not matches(paths, rule["updates"]):
        raise ReviewError(f'{commit} 没有修改 {rule["path"]}')
    return commit


def review(repo, base, head, project="runtime", docs_repo=None):
    head = rev(repo, head)
    docs_repo = repo if project == "runtime" else (docs_repo or ROOT)
    docs_head = head if project == "runtime" else rev(docs_repo, "HEAD")
    # 没有旧 ref/强推到另一条历史时，不能拿 HEAD^ 当发布基线；要求在目标提交明确复核两份。
    initial = not base or not base.strip("0")
    if not initial:
        base = rev(repo, base)
        code = subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", base, head],
                              env=checkout_env()).returncode
        if code not in (0, 1):
            raise ReviewError("无法确定推送基线")
        initial = code == 1
    net = set() if initial else changed(repo, base, head)
    impacted = {key: matches(net, rule["sources"][project]) for key, rule in RULES.items()}
    pending = {key: (initial or bool(files)) for key, files in impacted.items()}
    statuses = {key: "not-triggered" for key in RULES}
    references = {key: docs_head for key in RULES}
    history = [(head, set())] if initial else chronological_changes(repo, base, head) if any(pending.values()) else []
    for commit, files in history:
        trailers = git(repo, "show", "-s", "--format=%(trailers:only,unfold)", commit).decode("utf-8", "replace")
        for key, rule in RULES.items():
            if not initial and not impacted[key]:
                continue
            if files & impacted[key]:
                pending[key], statuses[key], references[key] = True, "pending", docs_head
            if project == "runtime" and not initial and matches(files & net, rule["updates"]):
                pending[key], statuses[key] = False, "updated"
            for match in re.finditer(rf'^{rule["trailer"]}:[ \t]*(.+)$', trailers, re.M | re.I):
                reason = match[1].strip()
                if reason.startswith("updated "):
                    reviewed = resolve_docs_update(docs_repo, reason[8:].strip(), rule)
                    if project != "runtime":
                        references[key] = reviewed  # 在文档本仓永远核验实际推送的 head。
                elif not reason or reason.lower() in {"ok", "skip", "n/a", "-", "updated", "无需修改", "已核对"}:
                    continue
                pending[key], statuses[key] = False, reason

    errors, decisions = [], {}
    for key, rule in RULES.items():
        try:
            validate(docs_repo, references[key], key)
        except (ValueError, OSError, subprocess.CalledProcessError) as exc:
            errors.append(f'{rule["path"]}: {exc}')
        if pending[key]:
            errors.append(f'{rule["path"]}: {rule["when"]}\n  未发现对应更新；在触发提交或其后的提交末尾写 '
                          f'「{rule["trailer"]}: <无需改的具体理由>」，跨仓更新用「{rule["trailer"]}: updated <文档提交 SHA>」。')
        else:
            decisions[key] = {"status": statuses[key], "docs": references[key]}
            print(f'{rule["path"]}: {statuses[key]} | docs={references[key]}')
        if impacted[key]:
            print("  命中：" + "、".join(sorted(impacted[key])[:12]))
    if errors:
        raise ReviewError("\n".join(errors))
    return decisions


def filtered_tree(repo, head):
    """读取快照除检查回执外的真实 Git 树，不改工作区/索引。"""
    import tempfile
    with tempfile.TemporaryDirectory() as directory:
        env = {**checkout_env(), "GIT_INDEX_FILE": str(Path(directory) / "index")}
        def index(*args):
            return subprocess.check_output(["git", "-C", str(repo), *args], env=env).decode().strip()
        index("read-tree", head)
        index("update-index", "--force-remove", "--", RECEIPT)
        return index("write-tree")


def snapshot(repo, head):
    head = rev(repo, head)
    try:
        receipt = json.loads(blob(repo, head, RECEIPT))
    except (ValueError, subprocess.CalledProcessError) as exc:
        raise ReviewError("Codeup 快照缺少有效文档回执；请用 scripts/publish-codeup.py 从完整源码发布") from exc
    if (not isinstance(receipt, dict) or not SHA.fullmatch(str(receipt.get("source", "")))
            or not isinstance(receipt.get("reviews"), dict) or set(receipt["reviews"]) != set(RULES)
            or receipt.get("tree") != filtered_tree(repo, head)
            or git(repo, "ls-tree", "--name-only", head, "--", "doc", "docs").strip()):
        raise ReviewError("发布树或两份文档的回执不匹配")
    for key, decision in receipt["reviews"].items():
        if (not isinstance(decision, dict) or not isinstance(decision.get("status"), str)
                or not decision["status"].strip() or decision["status"] == "pending"
                or not SHA.fullmatch(str(decision.get("docs", "")))):
            raise ReviewError(f"文档回执无效：{key}")
    print("发布快照与双文档检查回执一致：" + receipt["source"])
    return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="action", required=True)
    for name in ("check", "pre-push", "snapshot"):
        sub = subs.add_parser(name)
        if name != "snapshot":
            sub.add_argument("--project", choices=("runtime", "web", "java"), default="runtime")
            sub.add_argument("--docs-repo", type=Path)
        if name != "pre-push":
            sub.add_argument("--head", default="HEAD")
        if name == "check":
            sub.add_argument("--base", required=True)
        elif name == "pre-push":
            sub.add_argument("--remote", required=True)
    args = parser.parse_args()
    repo = Path.cwd()
    if args.action == "snapshot":
        snapshot(repo, args.head)
    elif args.action == "check":
        review(repo, args.base, args.head, args.project, args.docs_repo)
    else:
        for line in sys.stdin:
            _, head, _, base = line.split()
            if not head.strip("0"):
                continue  # 删除 ref 没有待发布内容。
            if args.project == "runtime" and args.remote == "codeup":
                snapshot(repo, head)
            else:
                review(repo, base, head, args.project, args.docs_repo)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, subprocess.CalledProcessError, OSError, ImportError) as error:
        sys.exit(f"文档检查未通过：{error}")
