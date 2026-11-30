"""用独立 Git 仓库验证推送区间、文档引用和过滤发布，不访问远程服务。"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from PIL import Image


ROOT = Path(__file__).resolve().parents[2]
CHECK = ROOT / "scripts/check_docs.py"


class DocPushTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = self.root / "source"
        self.repo.mkdir()
        self.init(self.repo)
        (self.repo / "doc/images/user-manual").mkdir(parents=True)
        Image.new("RGB", (1920, 1080)).save(self.repo / "doc/images/user-manual/home.jpg")
        self.put("doc/user-manual.md", "# 手册\n\n[首页](images/user-manual/home.jpg)\n")
        self.put("doc/python-api.html", '<html><h1>API</h1><section id="routes"><pre>{"ok":true}</pre></section></html>')
        self.put("python/runtime/protocol.py", "VALUE = 1\n")
        self.base = self.commit("initial")

    def git(self, *args, repo=None):
        return subprocess.check_output(["git", *args], cwd=repo or self.repo,
                                       stderr=subprocess.PIPE).decode().strip()

    def init(self, repo):
        self.git("init", "-q", "-b", "dev", repo=repo)
        self.git("config", "user.name", "Fixture", repo=repo)
        self.git("config", "user.email", "fixture@example.test", repo=repo)
        self.git("config", "core.hooksPath", ".no-hooks", repo=repo)

    def put(self, path, text, repo=None):
        file = (repo or self.repo) / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text, encoding="utf-8")

    def commit(self, message, repo=None):
        self.git("add", ".", repo=repo)
        self.git("commit", "--allow-empty", "-qm", message, repo=repo)
        return self.git("rev-parse", "HEAD", repo=repo)

    def run_gate(self, *args, repo=None, stdin=None, extra_env=None):
        self.assertTrue(CHECK.exists(), "还没有可执行的双文档推送检查")
        return subprocess.run([sys.executable, str(CHECK), *args], cwd=repo or self.repo,
                              input=stdin, capture_output=True, encoding="utf-8",
                              env={**os.environ, "PYTHONIOENCODING": "utf-8", **(extra_env or {})})

    def check(self, *, base=None, project="runtime", repo=None):
        return self.run_gate("check", "--base", base or self.base, "--head", "HEAD", "--project", project,
                             "--docs-repo", str(self.repo), repo=repo)

    def test_earlier_doc_edit_cannot_cover_later_protocol_change(self):
        self.put("doc/python-api.html", "<html><h1>API v2</h1></html>")
        self.commit("update API first")
        self.put("python/runtime/protocol.py", "VALUE = 2\n")
        self.commit("change input later")
        result = self.check()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Docs-API", result.stdout + result.stderr)
        self.commit("review contract\n\nDocs-API: 仅重构输入校验，字段和错误均未改变")
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_correct_docs_changed_after_code_and_dirty_files_cannot_mask_broken_link(self):
        self.put("python/runtime/protocol.py", "VALUE = 3\n")
        self.commit("modify API")
        self.put("doc/python-api.html", '<html><h1>API</h1><pre>{"value":3}</pre></html>')
        clean = self.commit("document new value")
        self.assertEqual(self.check().returncode, 0)
        self.put("doc/user-manual.md", "# 手册\n\n[入口](images/user-manual/missing.jpg)")
        self.commit("broken screenshot")
        self.put("doc/user-manual.md", "# 工作区中的修复还没有提交")
        r = self.check(base=clean)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("missing.jpg", r.stdout + r.stderr)

    def test_unrelated_change_still_checks_api_examples_and_screenshot_dimensions(self):
        self.put("doc/python-api.html", '<html><h1>API</h1><pre>{"broken":}</pre></html>')
        Image.new("RGB", (1280, 720)).save(self.repo / "doc/images/user-manual/home.jpg")
        self.commit("bad artifacts")
        output = self.check()
        self.assertNotEqual(output.returncode, 0)
        self.assertIn("JSON", output.stdout + output.stderr)
        self.assertIn("1920", output.stdout + output.stderr)

    def test_external_ui_change_needs_manual_only_and_can_reference_a_real_docs_commit(self):
        web = self.root / "web"
        web.mkdir()
        self.init(web)
        first = self.commit("init web", repo=web)
        self.put("src/shared/ai/components/chat/ChatInputBar.vue", "<button>暂停</button>", repo=web)
        self.commit("change interaction", repo=web)
        failed = self.check(base=first, repo=web, project="web")
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("Docs-Manual", failed.stderr)
        self.assertNotIn("Docs-API:", failed.stderr)
        self.put("doc/user-manual.md", "# 手册\n\n[暂停](images/user-manual/home.jpg)\n")
        docs = self.commit("document pause button")
        self.commit("point to updated guide\n\nDocs-Manual: updated " + docs, repo=web)
        checked = self.check(base=first, repo=web, project="web")
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertIn(docs, checked.stdout)
        under_hook = self.run_gate("check", "--base", first, "--head", "HEAD", "--project", "web",
                                   "--docs-repo", str(self.repo), repo=web,
                                   extra_env={"GIT_DIR": str(web / ".git"), "GIT_WORK_TREE": str(web)})
        self.assertEqual(under_hook.returncode, 0, under_hook.stderr)

    def test_first_push_requires_both_reviews_and_deletion_has_no_candidate(self):
        zero = "0" * 40
        result = self.check(base=zero)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Docs-Manual:", result.stderr)
        self.assertIn("Docs-API:", result.stderr)
        head = self.commit("bootstrap\n\nDocs-Manual: 首次核对交互\nDocs-API: 首次核对 HTTP 契约")
        self.assertEqual(self.check(base=zero).returncode, 0)
        deleted = self.run_gate("pre-push", "--remote", "origin", stdin=f"(delete) {zero} refs/heads/old {head}\n")
        self.assertEqual(deleted.returncode, 0, deleted.stderr)

    def test_dual_impact_and_multi_ref_hook_checks_refs_independently(self):
        self.put("python/runtime/event_display.py", "LABEL = '已收到'\n")
        changed = self.commit("rename state\n\nDocs-Manual: 用户界面已经使用这条状态名称")
        self.put("doc/python-api.html", "<html><h1>API：已收到</h1></html>")
        fixed = self.commit("document event")
        good = f"refs/heads/good {fixed} refs/heads/good {self.base}\n"
        bad = f"refs/heads/other {changed} refs/heads/other {self.base}\n"
        self.assertEqual(self.run_gate("pre-push", "--remote", "origin", stdin=good).returncode, 0)
        result = self.run_gate("pre-push", "--remote", "origin", stdin=good+bad)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Docs-API:", result.stderr)

    def test_review_reference_must_not_hide_broken_api_in_the_actual_push(self):
        self.put("doc/python-api.html", "<html><h1>Earlier good version</h1></html>")
        good = self.commit("earlier correct API")
        self.put("doc/python-api.html", '<html><h1>API</h1><pre>{"broken":}</pre></html>')
        self.put("python/runtime/protocol.py","VALUE = 22\n")
        self.commit("point to earlier version\n\nDocs-API: updated " + good)
        result = self.check(base=good)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("JSON", result.stderr)

    def test_codeup_snapshot_is_checked_before_push_and_tampering_fails_on_ci(self):
        # 仅对临时本地 bare 仓库推送，真实 origin/codeup 不参与测试。
        remote = self.root / "remote.git"
        self.git("init", "--bare", "-q", str(remote))
        self.git("remote", "add", "codeup", str(remote))
        self.git("push", "-q", "codeup", "HEAD:dev")
        for name in ("publish-codeup.py", "check_docs.py", "doc-review-rules.json"):
            src = ROOT / "scripts" / name
            self.assertTrue(src.is_file(), f"发布入口尚未具备 {name}")
            dest = self.repo / "scripts" / name
            dest.parent.mkdir(exist_ok=True)
            shutil.copyfile(src, dest)
        # 发布入口必须实际执行候选源码的契约测试，而不仅检查 JSON 可读。
        self.put("python/tests/__init__.py", "")
        self.put("python/tests/test_api_reference.py",
                 "import unittest\nclass Contract(unittest.TestCase):\n def test_contract(self): self.fail('contract mismatch')\n")
        self.commit("new release")
        publish = [sys.executable, str(self.repo / "scripts/publish-codeup.py"), "--push"]
        def release():
            return subprocess.run(publish, cwd=self.repo, capture_output=True, encoding="utf-8",
                                  env={**os.environ, "PYTHONIOENCODING":"utf-8"})
        old = self.git("--git-dir", str(remote), "rev-parse", "dev")
        self.assertNotEqual(release().returncode, 0)
        self.assertEqual(self.git("--git-dir", str(remote), "rev-parse", "dev"), old)
        self.commit("first complete review\n\nDocs-Manual: 已核对操作\nDocs-API: 已核对契约")
        self.assertNotEqual(release().returncode, 0, "不符合真实 API 的示例不得发布")
        self.assertEqual(self.git("--git-dir", str(remote), "rev-parse", "dev"), old)
        self.put("python/tests/test_api_reference.py",
                 "import unittest\nclass Contract(unittest.TestCase):\n def test_contract(self): self.assertEqual(1, 1)\n")
        template = "python/capability_packs/document-writing/templates/example"
        self.put(template + "/template.json", '{"assets":{"writing_guide":"writing-guide.md"}}')
        self.put(template + "/writing-guide.md", "runtime instructions\n")
        self.put(template + "/notes.md", "review only\n")
        source = self.commit("verify actual API\n\nDocs-Manual: 已核对操作\nDocs-API: 已核对契约")
        ok = release()
        self.assertEqual(ok.returncode, 0, ok.stderr)
        snapshot = self.git("--git-dir", str(remote), "rev-parse", "dev")
        files = self.git("ls-tree", "-r", "--name-only", snapshot).splitlines()
        self.assertIn(template + "/writing-guide.md", files)
        self.assertNotIn(template + "/notes.md", files)
        self.assertNotIn("doc/user-manual.md", files)
        receipt = json.loads(self.git("show", snapshot + ":deploy/doc-review.json"))
        self.assertEqual(receipt["source"], source)
        self.assertEqual(self.run_gate("snapshot", "--head", snapshot).returncode, 0)
        self.put("python/runtime/protocol.py","VALUE = 9\n")
        self.commit("later incompatible change")
        self.assertNotEqual(release().returncode,0)
        self.git("switch","-qc","tamper",snapshot)
        self.put("python/runtime/protocol.py","VALUE = 777\n")
        self.commit("tamper with snapshot after review")
        self.assertNotEqual(self.run_gate("snapshot","--head","HEAD").returncode,0)
