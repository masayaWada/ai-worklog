"""ai_worklog.py のテスト（標準ライブラリの unittest のみ）

  python -m unittest discover -s tests -v
"""
import json
import re
import shutil
import sys
import tempfile
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import ai_worklog as aw  # noqa: E402

BASE = datetime(2026, 11, 18, 1, 0, tzinfo=timezone.utc)


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def write_jsonl(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        for r in rows:
            f.write((r if isinstance(r, str) else json.dumps(r, ensure_ascii=False)) + "\n")


def claude_line(sid, cwd, t, typ="assistant", content="ok", **kw):
    o = {"parentUuid": None, "isSidechain": False, "userType": "external", "cwd": cwd, "sessionId": sid,
         "version": "2.1.0", "gitBranch": "main", "type": typ, "message": {"role": typ, "content": content},
         "uuid": str(uuid.uuid4()), "timestamp": iso(t)}
    o.update(kw)
    return o


def codex_rows(cid, cwd, start, minutes, prompt="作業して", originator="codex_cli_rs", source="cli"):
    rows = [
        {"timestamp": iso(start), "type": "session_meta", "payload": {
            "id": cid, "timestamp": iso(start), "cwd": cwd, "originator": originator, "source": source,
            "git": {"branch": "feature/x"}}},
        {"timestamp": iso(start), "type": "response_item", "payload": {"type": "message", "role": "user", "content": [
            {"type": "input_text", "text": "<environment_context><cwd>x</cwd></environment_context>"}]}},
        {"timestamp": iso(start), "type": "response_item", "payload": {"type": "message", "role": "user", "content": [
            {"type": "input_text", "text": "# AGENTS.md instructions for x\n\n<INSTRUCTIONS>…</INSTRUCTIONS>"}]}},
        {"timestamp": iso(start), "type": "event_msg", "payload": {"type": "user_message", "message": prompt}},
    ]
    for i in range(1, minutes):
        rows.append({"timestamp": iso(start + timedelta(minutes=i)), "type": "response_item",
                     "payload": {"type": "reasoning", "summary": []}})
    return rows


class TempHome(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self._app = aw.APP_DIR
        aw.APP_DIR = self.tmp / "app"

    def tearDown(self):
        aw.APP_DIR = self._app
        shutil.rmtree(self.tmp, ignore_errors=True)

    def scan(self, cfg=None, gap=10):
        roots = [("cl", self.tmp / "claude/projects"), ("cx", self.tmp / "codex/sessions")]
        records, sources = aw.Scanner().scan(roots)
        return aw.assemble(aw.merge_sessions(records), cfg or {}, gap, sources)

    @staticmethod
    def by_title(data):
        return {s["ti"]: s for s in data["sessions"]}

    @staticmethod
    def pname(data, s):
        return data["projects"][s["p"]]["n"]


class TestBasics(unittest.TestCase):
    def test_parse_ts(self):
        want = datetime(2026, 11, 17, 3, 0, tzinfo=timezone.utc).timestamp()
        for v in ["2026-11-17T03:00:00Z", "2026-11-17T03:00:00.000Z", "2026-11-17T03:00:00.123456789Z",
                  "2026-11-17T12:00:00+09:00", "2026-11-17T03:00:00.5Z"]:
            self.assertAlmostEqual(aw.parse_ts(v), want, delta=1, msg=v)
        self.assertEqual(aw.parse_ts(1763348400000), 1763348400.0)
        self.assertIsNone(aw.parse_ts("not a date"))
        self.assertIsNone(aw.parse_ts(None))

    def test_clean_prompt(self):
        self.assertEqual(aw.clean_prompt("<ide_opened_file>a.ts</ide_opened_file>\n 直して  ください"), "直して ください")
        self.assertEqual(aw.clean_prompt("<command-name>/clear</command-name>"), "")
        self.assertEqual(aw.clean_prompt("Caveat: The messages below"), "")
        self.assertEqual(len(aw.clean_prompt("あ" * 500)), 140)

    def test_intervals(self):
        self.assertEqual(aw.to_intervals({0, 1, 2, 10, 30}, 10), [[0, 11], [30, 31]])
        self.assertEqual(aw.to_intervals({5}, 10), [[5, 6]])

    def test_norm_path(self):
        self.assertEqual(aw.norm_path("c:\\Users\\you\\dev\\app\\"), "C:/Users/you/dev/app")
        self.assertEqual(aw.path_key("C:/Users/You/Dev"), "c:/users/you/dev")
        self.assertEqual(aw.basename("C:/Users/you/dev/app"), "app")

    def test_render_html_escapes(self):
        html = aw.render_html({"x": "</script><b>"}, live=True)
        self.assertNotIn("</script><b>", html)
        self.assertIn("const LIVE = true;", html)
        self.assertNotIn("/*__DATA__*/", html)

    def test_demo(self):
        d = aw.demo_data()
        self.assertTrue(d["demo"])
        self.assertGreater(len(d["sessions"]), 50)
        self.assertEqual(d["version"], aw.__version__)


class TestClaude(TempHome):
    def test_session_title_sidechain_gap(self):
        sid = str(uuid.uuid4())
        cwd = "C:\\Users\\you\\dev\\web-app"
        rows = [{"type": "summary", "summary": "Login validation fix", "leafUuid": "x"},
                claude_line(sid, cwd, BASE, "user", "<command-name>/clear</command-name>", isMeta=True),
                claude_line(sid, cwd, BASE, "user", [{"type": "text", "text": "<ide_opened_file>x</ide_opened_file>"},
                                                     {"type": "text", "text": "バリデーションを直して"}])]
        rows += [claude_line(sid, cwd, BASE + timedelta(minutes=i), content="a\"timestamp\":\"1999-01-01T00:00:00Z\"")
                 for i in range(1, 40)]
        rows.append(claude_line(sid, cwd, BASE + timedelta(minutes=5), "user", "サブエージェント", isSidechain=True))
        rows += [claude_line(sid, cwd, BASE + timedelta(minutes=i)) for i in range(85, 100)]
        rows += ['{"type":"user", broken', "[1,2]", ""]
        write_jsonl(self.tmp / "claude/projects/C--Users-you-dev-web-app" / f"{sid}.jsonl", rows)

        d = self.scan()
        self.assertEqual(len(d["sessions"]), 1)
        s = d["sessions"][0]
        self.assertEqual(s["t"], "cl")
        self.assertEqual(s["id"], sid)
        self.assertEqual(s["ti"], "Login validation fix")
        self.assertEqual(self.pname(d, s), "web-app")
        self.assertEqual(len(s["iv"]), 2)  # 45分の空白で分割
        self.assertEqual(s["iv"][0][1] - s["iv"][0][0], 40)

    def test_prompt_title_and_custom_title(self):
        a, b = str(uuid.uuid4()), str(uuid.uuid4())
        write_jsonl(self.tmp / "claude/projects/p" / f"{a}.jsonl",
                    [claude_line(a, "/x/proj", BASE, "user", "最初の依頼"), claude_line(a, "/x/proj", BASE, "user", "二番目")])
        write_jsonl(self.tmp / "claude/projects/p" / f"{b}.jsonl",
                    [claude_line(b, "/x/proj", BASE, "user", "依頼"), {"type": "custom-title", "customTitle": "名前を付けた", "sessionId": b}])
        titles = {s["id"]: s["ti"] for s in self.scan()["sessions"]}
        self.assertEqual(titles[a], "最初の依頼")
        self.assertEqual(titles[b], "名前を付けた")

    def test_windows_case_and_worktree_merge(self):
        rows = []
        for i, cwd in enumerate(["C:\\Users\\you\\dev\\web-app", "c:\\Users\\you\\dev\\web-app",
                                 "C:\\Users\\you\\dev\\web-app\\.claude\\worktrees\\feat-x"]):
            sid = str(uuid.uuid4())
            write_jsonl(self.tmp / f"claude/projects/d{i}" / f"{sid}.jsonl",
                        [claude_line(sid, cwd, BASE + timedelta(minutes=m)) for m in range(5)])
        d = self.scan()
        self.assertEqual(len(d["projects"]), 1)
        self.assertEqual(d["projects"][0]["n"], "web-app")
        self.assertEqual(len(d["sessions"]), 3)


class TestCodex(TempHome):
    def test_codex_session(self):
        cid = str(uuid.uuid4())
        write_jsonl(self.tmp / "codex/sessions/2026/11/18" / f"rollout-2026-11-18T10-00-00-{cid}.jsonl",
                    codex_rows(cid, "C:\\Users\\you\\dev\\api-server", BASE, 30, "キャッシュして",
                               originator="codex_vscode", source="vscode"))
        d = self.scan()
        s = d["sessions"][0]
        self.assertEqual((s["t"], s["id"], s["ti"], s["br"], s["o"]), ("cx", cid, "キャッシュして", "feature/x", "VS Code"))
        self.assertEqual(self.pname(d, s), "api-server")
        self.assertEqual(s["iv"], [[s["iv"][0][0], s["iv"][0][0] + 30]])

    def test_codex_worktree_merges_into_repo(self):
        a, b = str(uuid.uuid4()), str(uuid.uuid4())
        write_jsonl(self.tmp / "codex/sessions/2026/11/18" / f"rollout-a-{a}.jsonl",
                    codex_rows(a, "C:/Users/you/dev/api-server", BASE, 10, "本体"))
        write_jsonl(self.tmp / "codex/sessions/2026/11/18" / f"rollout-b-{b}.jsonl",
                    codex_rows(b, "C:/Users/you/.codex/worktrees/a1b2/api-server", BASE, 10, "並列"))
        d = self.scan()
        self.assertEqual([p["n"] for p in d["projects"]], ["api-server"])


class TestConfigAndCache(TempHome):
    def _two_projects(self):
        for name in ["web-app", "infra"]:
            sid = str(uuid.uuid4())
            write_jsonl(self.tmp / f"claude/projects/{name}" / f"{sid}.jsonl",
                        [claude_line(sid, f"C:\\Users\\you\\dev\\{name}", BASE + timedelta(minutes=m), "user", name)
                         for m in range(5)])

    def test_config_rules_and_ignore(self):
        self._two_projects()
        cfg = {"projects": [{"match": "c:/users/YOU/dev/web-app", "name": "Webアプリ", "color": "#123456"}],
               "ignore": ["C:\\Users\\you\\dev\\infra"]}
        d = self.scan(cfg)
        self.assertEqual([(p["n"], p["c"]) for p in d["projects"]], [("Webアプリ", "#123456")])
        self.assertEqual(len(d["sessions"]), 1)

    def test_colors_are_stable(self):
        self._two_projects()
        c1 = {p["k"]: p["c"] for p in self.scan()["projects"]}
        c2 = {p["k"]: p["c"] for p in self.scan()["projects"]}
        self.assertEqual(c1, c2)
        self.assertEqual(len(set(c1.values())), 2)
        self.assertTrue((aw.APP_DIR / "colors.json").exists())

    def test_cache_keeps_deleted_logs(self):
        self._two_projects()
        self.assertEqual(len(self.scan()["sessions"]), 2)
        for f in (self.tmp / "claude/projects/infra").glob("*.jsonl"):
            f.unlink()
        self.assertEqual(len(self.scan()["sessions"]), 2)  # 元ログが消えても履歴は残る
        records, _ = aw.Scanner(rebuild=True).scan([("cl", self.tmp / "claude/projects")])
        self.assertEqual(len(records), 1)

    def test_missing_dirs(self):
        d = self.scan()
        self.assertEqual(d["sessions"], [])
        self.assertTrue(all(not s["exists"] for s in d["sources"]))


class TestVersionLine(unittest.TestCase):
    def test_build_can_replace_version(self):
        src = (Path(__file__).resolve().parents[1] / "ai_worklog.py").read_text(encoding="utf-8")
        self.assertEqual(len(re.findall(r'^__version__ = "dev"', src, flags=re.M)), 1)


if __name__ == "__main__":
    unittest.main()
